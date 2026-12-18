#!/usr/bin/env python3
"""
ytclip local engine.

A small HTTP server bound to 127.0.0.1 that exposes the yt-dlp workflow to the
Chrome extension. Chrome cannot launch executables, so the real work lives
here: probe the video length, validate the requested range, then cut only the
requested slice with ffmpeg.

Run it with:  python ytclip_server.py
"""

from __future__ import annotations

import html
import json
import os
import queue
import re
import shutil
import subprocess
import sys
import threading
import time
import uuid
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from urllib import parse as urllib_parse
from urllib import request as urllib_request

HOST = "127.0.0.1"
PORT = int(os.environ.get("YTCLIP_PORT", "8791"))
VERSION = "1.0.0"

DOWNLOADS = os.path.join(os.path.expanduser("~"), "Downloads")

# Set YTCLIP_DEV=1 to also accept same-machine browser origins and to serve the
# extension folder at /preview/ - handy for trying the popup without loading it.
DEV_MODE = os.environ.get("YTCLIP_DEV") == "1"
EXTENSION_DIR = os.path.join(
    os.path.dirname(os.path.dirname(os.path.abspath(__file__))), "extension"
)

# Dev-only page that mounts the popup with stand-ins for the chrome.* APIs.
# Every id here must stay out of popup.html's namespace: an earlier version used
# "stage", which collided with the popup's own progress label.
PREVIEW_HARNESS = """<!DOCTYPE html>
<html lang="en">
<head>
  <meta charset="utf-8">
  <title>ytclip preview</title>
  <link rel="stylesheet" href="/preview/popup.css">
  <style>body { width: 376px; margin: 0; background: #0b0c0f; }</style>
</head>
<body>
  <div id="mount"></div>
  <script>
    const fakeTab = new URLSearchParams(location.search).get('tab')
      || 'https://www.youtube.com/watch?v=aqz-KE-bpKQ&t=30s';
    const prefs = {};
    window.chrome = {
      storage: { local: {
        get: async (key) => ({ [key]: prefs[key] }),
        set: async (obj) => { Object.assign(prefs, obj); },
      } },
      tabs: { query: async () => [{ url: fakeTab }] },
    };

    fetch('/preview/popup.html')
      .then((r) => r.text())
      .then((html) => {
        const parsed = new DOMParser().parseFromString(html, 'text/html');
        document.getElementById('mount').appendChild(parsed.querySelector('.app'));
        // ?start= / ?end= set the range explicitly; the fake tab only sets the
        // start from its ?t=, which is enough to preview a long tail of a video.
        const params = new URLSearchParams(location.search);
        if (params.get('start')) document.getElementById('start').value = params.get('start');
        if (params.get('end')) document.getElementById('end').value = params.get('end');
        const script = document.createElement('script');
        script.src = '/preview/popup.js';
        document.body.appendChild(script);
      });
  </script>
</body>
</html>
"""

CREATE_NO_WINDOW = 0x08000000 if os.name == "nt" else 0
CREATE_NEW_PROCESS_GROUP = 0x00000200 if os.name == "nt" else 0

# job id -> job dict. Small and short-lived; nothing is persisted.
JOBS: dict[str, dict] = {}
JOBS_LOCK = threading.Lock()

# How many slices may download at once. The rest wait their turn, and say so.
MAX_PARALLEL = max(1, int(os.environ.get("YTCLIP_PARALLEL", "3")))
SLOTS = threading.Semaphore(MAX_PARALLEL)

# A section download is a single long-lived HTTP read per stream. If the link
# drops (weak Wi-Fi, CDN closing the socket), ffmpeg's default behaviour is to
# wait on a dead connection forever: three slices once sat at 6 %, 4 % and 19 %
# for over half an hour while the line was idle and perfectly healthy. Two
# defences, both needed:
#
#   * ffmpeg reconnect options, so a dropped stream is reopened and resumed at
#     the same position instead of hanging
#   * a watchdog, so a stall that even ffmpeg cannot recover from ends with a
#     clear message instead of an eternal progress line
RECONNECT_ARGS = " ".join([
    "-reconnect 1",
    "-reconnect_streamed 1",
    "-reconnect_on_network_error 1",
    "-reconnect_delay_max 5",
    "-rw_timeout 20000000",   # microseconds: fail a read after 20s of silence
])
# Seconds of no forward movement before the watchdog closes the transfer. The
# env override exists so the behaviour can be tested without waiting 90s.
STALL_SECONDS = max(10, int(os.environ.get("YTCLIP_STALL_SECONDS", "90")))
# A section starts by negotiating formats and filling a buffer before the first
# byte count appears; on a slow link that easily takes a minute. The watchdog
# therefore stays silent until the transfer has produced progress once, and
# only after this grace does "never produced anything" count as a stall.
STALL_START_GRACE = 180

# Every job downloads into its own scratch folder on the same drive as
# Downloads. Two jobs can therefore never write the same filename, and the
# finished file is renamed into place at the end (instant, same volume).
WORK_DIR = os.path.join(DOWNLOADS, ".ytclip")

# Serialises the final rename so parallel jobs cannot pick the same free name.
NAME_LOCK = threading.Lock()

# Probing costs 20 seconds or more on a slow connection, and starting three
# slices of one video is the normal way to use this. The first probe is
# remembered, so siblings skip straight to downloading.
#
# key -> {"at", "duration", "title", "formats"}. "formats" is what makes a size
# estimate possible; it travels with the probe so a video is only ever extracted
# once, no matter which of the two questions comes first.
PROBE_CACHE: dict[str, dict] = {}
PROBE_INFLIGHT: dict[str, threading.Event] = {}
CACHE_LOCK = threading.Lock()

# "<video key>|<quality>" -> (timestamp, bytes per second of media time).
# Filled from real finished downloads, so a second slice of the same video and
# quality is estimated from what this connection actually pulled, not from an
# average bitrate quoted by the site. Real content varies enormously within one
# video: a 1080p skating routine came out at 5.3 Mbps in a video averaging 3.2.
RATE_CACHE: dict[str, tuple[float, float]] = {}

# Probing means a full YouTube extraction (player APIs + JS challenge), which
# costs 10-25 seconds on a slow line. Remembering answers across restarts means
# clipping several moments of one video only pays that once.
PROBE_CACHE_TTL = 6 * 3600
RATE_CACHE_TTL = 30 * 24 * 3600


def default_cache_dir() -> str:
    """Per-user cache folder for this tool."""
    home = os.path.expanduser("~")
    if os.name == "nt":
        return os.path.join(os.environ.get("LOCALAPPDATA") or home, "ytclip")
    if sys.platform == "darwin":
        return os.path.join(home, "Library", "Caches", "ytclip")
    return os.path.join(
        os.environ.get("XDG_CACHE_HOME") or os.path.join(home, ".cache"), "ytclip"
    )


PROBE_CACHE_FILE = os.path.join(default_cache_dir(), "probe-cache.json")


def load_probe_cache() -> None:
    try:
        with open(PROBE_CACHE_FILE, encoding="utf-8") as handle:
            stored = json.load(handle)
    except (OSError, ValueError):
        return
    if not isinstance(stored, dict):
        return

    # Version 1 was a flat {key: [at, duration, title]} map.
    probes = stored.get("probes") if "probes" in stored else stored
    rates = stored.get("rates") if isinstance(stored.get("rates"), dict) else {}
    cutoff = time.time() - PROBE_CACHE_TTL
    rate_cutoff = time.time() - RATE_CACHE_TTL

    if isinstance(probes, dict):
        for key, entry in probes.items():
            if not isinstance(entry, list) or len(entry) < 3:
                continue
            at, duration, title = entry[0], entry[1], entry[2]
            formats = entry[3] if len(entry) > 3 else None
            if not isinstance(at, (int, float)) or at < cutoff or not title:
                continue
            PROBE_CACHE[key] = {
                "at": float(at),
                "duration": float(duration) if isinstance(duration, (int, float)) else None,
                "title": str(title),
                "formats": formats if isinstance(formats, list) else None,
            }

    for key, entry in rates.items():
        if not isinstance(entry, list) or len(entry) != 2:
            continue
        at, rate = entry
        if isinstance(at, (int, float)) and isinstance(rate, (int, float)) and at >= rate_cutoff:
            RATE_CACHE[key] = (float(at), float(rate))


def save_probe_cache() -> None:
    with CACHE_LOCK:
        probes = {
            key: [value["at"], value["duration"], value["title"], value["formats"]]
            for key, value in PROBE_CACHE.items() if value.get("title")
        }
        rates = {key: [value[0], value[1]] for key, value in RATE_CACHE.items()}
    payload = {"version": 2, "probes": probes, "rates": rates}
    try:
        os.makedirs(os.path.dirname(PROBE_CACHE_FILE), exist_ok=True)
        with open(PROBE_CACHE_FILE, "w", encoding="utf-8") as handle:
            json.dump(payload, handle)
    except OSError:
        pass


class Cancelled(Exception):
    """Raised inside a job when the user cancelled it."""


class Paused(Exception):
    """Raised inside a job when the user paused it; the job stays in the list."""


# --------------------------------------------------------------------------- #
# helpers
# --------------------------------------------------------------------------- #

def sanitize_url(url: str) -> str:
    """
    Drop the player's own time parameters.

    yt-dlp can read ?t= / ?start= from the URL, which would stack on top of the
    From/To fields and silently move the cut. The form is the only source of
    truth, so those parameters are removed here.
    """
    try:
        parts = urllib_parse.urlsplit(url)
    except ValueError:
        return url
    if not parts.query:
        return url
    keep = [
        (key, value)
        for key, value in urllib_parse.parse_qsl(parts.query, keep_blank_values=True)
        if key.lower() not in {"t", "start", "end", "time_continue", "start_time"}
    ]
    query = urllib_parse.urlencode(keep)
    return urllib_parse.urlunsplit((parts.scheme, parts.netloc, parts.path, query, parts.fragment))


def parse_time(text: str, name: str) -> int:
    """Accept 240, 4:00 or 1:02:03 and return whole seconds."""
    value = str(text).strip()
    if re.fullmatch(r"\d+(\.\d+)?", value):
        return int(round(float(value)))
    match = re.fullmatch(r"(\d+):([0-5]?\d)", value)
    if match:
        return int(match.group(1)) * 60 + int(match.group(2))
    match = re.fullmatch(r"(\d+):([0-5]?\d):([0-5]?\d)", value)
    if match:
        return int(match.group(1)) * 3600 + int(match.group(2)) * 60 + int(match.group(3))
    raise ValueError(
        f"Could not read the {name} time '{text}'. Use 240, 4:00 or 1:02:03."
    )


def format_label(seconds: int) -> str:
    hours, remainder = divmod(int(seconds), 3600)
    minutes, secs = divmod(remainder, 60)
    if hours:
        return f"{hours}h{minutes:02d}m{secs:02d}s"
    return f"{minutes}m{secs:02d}s"


def probe_key(url: str) -> str:
    """A stable key per video, ignoring playlist and time parameters."""
    try:
        parts = urllib_parse.urlsplit(url)
    except ValueError:
        return url
    host = parts.netloc.lower().replace("www.", "")
    query = dict(urllib_parse.parse_qsl(parts.query))
    video_id = query.get("v")
    if host.endswith("youtu.be"):
        video_id = parts.path.strip("/").split("/")[0]
    if video_id:
        return f"youtube:{video_id}"
    return urllib_parse.urlunsplit((parts.scheme, host, parts.path, "", ""))


def video_info(job: dict, url: str, want_formats: bool = False) -> dict | None:
    """
    Everything we need from one extraction: length, title and format list.

    Runs as its own process so Cancel can actually stop it. The previous version
    used subprocess.run with no handle, so pressing Cancel during this stage did
    nothing at all and the download started anyway.

    One extraction serves both the length check and the size estimate, and it is
    cached, so asking "how big would that be?" before downloading also makes the
    download itself start instantly.

    ``want_formats`` refreshes a cache entry written before size estimates
    existed: it has a length and title but no format list, so it cannot price a
    slice. Those entries are upgraded once and then behave normally.
    """
    key = probe_key(url)
    with CACHE_LOCK:
        cached = PROBE_CACHE.get(key)
        if cached is not None:
            if not want_formats or cached.get("formats"):
                return dict(cached)
            PROBE_CACHE.pop(key, None)
        # One slice per video does the work; its siblings wait for the answer
        # instead of asking YouTube the same question twice.
        ready = PROBE_INFLIGHT.get(key)
        mine = ready is None
        if mine:
            ready = threading.Event()
            PROBE_INFLIGHT[key] = ready

    if not mine:
        while not ready.wait(0.5):
            if job.get("cancelled") or job.get("paused"):
                return None
        with CACHE_LOCK:
            cached = PROBE_CACHE.get(key)
        return dict(cached) if cached else None

    try:
        return _extract_info(job, url, key)
    finally:
        with CACHE_LOCK:
            PROBE_INFLIGHT.pop(key, None)
        ready.set()


def slim_format(fmt: dict) -> dict:
    """Keep only what an estimate needs; the full format dict is very large."""
    return {
        "id": fmt.get("format_id"),
        "height": fmt.get("height"),
        "vcodec": fmt.get("vcodec"),
        "acodec": fmt.get("acodec"),
        "ext": fmt.get("ext"),
        "tbr": fmt.get("tbr"),
        "abr": fmt.get("abr"),
        "filesize": fmt.get("filesize") or fmt.get("filesize_approx"),
    }


def _extract_info(job: dict, url: str, key: str) -> dict | None:
    args = [
        "yt-dlp", "--no-playlist", "--no-warnings", "--simulate",
        "--remote-components", "ejs:github",
        "--print", "%(duration)s", "--print", "%(title)s",
        "--print", "%(formats)j", url,
    ]
    try:
        process = subprocess.Popen(
            args, stdout=subprocess.PIPE, stderr=subprocess.DEVNULL,
            text=True, encoding="utf-8", errors="replace",
            creationflags=CREATE_NO_WINDOW | CREATE_NEW_PROCESS_GROUP,
        )
    except OSError:
        return None

    with JOBS_LOCK:
        job["pid"] = process.pid
    try:
        try:
            output, _ = process.communicate(timeout=180)
        except subprocess.TimeoutExpired:
            process.kill()
            process.communicate()
            return None
    finally:
        with JOBS_LOCK:
            job["pid"] = None

    if process.returncode != 0 or job.get("cancelled") or job.get("paused"):
        return None

    # Printed in order: duration, title, then one line of JSON. Reading them by
    # position avoids mistaking a title that itself starts with "[" for JSON.
    lines = [line.strip() for line in (output or "").splitlines() if line.strip()]
    duration = None
    if lines and re.fullmatch(r"\d+(\.\d+)?", lines[0]):
        duration = float(lines[0])
        lines = lines[1:]
    elif lines and lines[0] in ("NA", "None"):
        lines = lines[1:]
    if not lines or lines[0] in ("NA", "None"):
        return None
    title = lines[0]

    formats = None
    rest = "".join(lines[1:])
    if rest:
        try:
            parsed = json.loads(rest)
        except ValueError:
            parsed = None
        if isinstance(parsed, list):
            formats = [slim_format(item) for item in parsed if isinstance(item, dict)]

    entry = {
        "at": time.time(),
        "duration": duration,
        "title": title,
        "formats": formats,
    }
    with CACHE_LOCK:
        PROBE_CACHE[key] = entry
    save_probe_cache()
    return dict(entry)


def format_bytes_per_second(fmt: dict, duration: float | None) -> float | None:
    """Bytes per second of media this format costs, from an exact size if known."""
    size = fmt.get("filesize")
    if size and duration and duration > 0:
        return float(size) / duration
    tbr = fmt.get("tbr")
    if tbr:
        return float(tbr) * 125  # kilobits per second -> bytes per second
    return None


def choose_streams(
    formats: list, max_height: int, audio_only: bool
) -> tuple[dict | None, dict | None]:
    """
    Reproduce the choice yt-dlp makes for build_download_args().

    The download sorts with "-S res:<h>,vcodec:h264,acodec:m4a"; the estimate has
    to mirror that or it would price a different file than the one it downloads.
    """
    videos = [
        fmt for fmt in formats
        if (fmt.get("vcodec") or "none") != "none" and (fmt.get("height") or 0) > 0
    ]
    audios = [
        fmt for fmt in formats
        if (fmt.get("vcodec") or "none") == "none"
        and (fmt.get("acodec") or "none") != "none"
    ]

    if audio_only:
        audios.sort(key=lambda fmt: -(fmt.get("abr") or fmt.get("tbr") or 0))
        return None, (audios[0] if audios else None)

    def rank(fmt: dict) -> tuple:
        height = fmt.get("height") or 0
        return (
            abs(height - max_height),                            # res:<h>
            0 if "avc1" in (fmt.get("vcodec") or "") else 1,      # vcodec:h264
            0 if fmt.get("filesize") else 1,                      # exact size known
            -height,
        )

    videos.sort(key=rank)
    if not videos:
        return None, None
    best = videos[0]
    if (best.get("acodec") or "none") != "none":
        # Already carries sound, so nothing gets merged with it.
        return best, None

    audios.sort(
        key=lambda fmt: (
            0 if "mp4a" in (fmt.get("acodec") or "") else 1,      # acodec:m4a
            -(fmt.get("abr") or fmt.get("tbr") or 0),
        )
    )
    return best, (audios[0] if audios else None)


def size_estimate(
    entry: dict,
    start: float,
    end: float | None,
    max_height: int,
    audio_only: bool,
    key: str,
) -> dict | None:
    """
    Rough size of the slice, plus the quality it applies to.

    Two sources, in order of trust:

    * a rate measured from a download of this exact video and quality, because
      how much a section weighs depends on what happens in it, not on the
      video's average
    * otherwise the site's own per-format size divided by duration, which is an
      exact average for the whole video
    """
    duration = entry.get("duration") or 0
    span = (end - start) if end is not None else None
    if span is None:
        if not duration:
            return None
        span = duration - start
    if span is None or span <= 0:
        return None

    video, audio = choose_streams(entry.get("formats") or [], max_height, audio_only)
    shown = video or audio
    if not shown:
        return None

    quality = "mp3" if audio_only else f"{shown.get('height')}p"
    with CACHE_LOCK:
        measured = RATE_CACHE.get(f"{key}|{quality}")
    if measured and time.time() - measured[0] <= RATE_CACHE_TTL:
        per_second, basis = measured[1], "measured"
    else:
        per_second = 0.0
        for fmt in (video, audio):
            if not fmt:
                continue
            rate = format_bytes_per_second(fmt, duration)
            if not rate:
                return None
            per_second += rate
        basis = "estimated"
    if per_second <= 0:
        return None

    total = per_second * span
    return {
        "bytes": int(total),
        "human": human_bytes(total),
        "span": int(round(span)),
        "quality": quality,
        "basis": basis,
    }


def remember_rate(key: str, quality: str | None, size: int, span: float | None) -> None:
    """Learn this connection's real bytes-per-second for a video and quality."""
    if not quality or not size or not span or span <= 0:
        return
    with CACHE_LOCK:
        RATE_CACHE[f"{key}|{quality}"] = (time.time(), size / span)
    save_probe_cache()


def parse_clock(text: str) -> float | None:
    """Read ffmpeg's time= / elapsed= clock into seconds."""
    match = re.fullmatch(r"(-?\d+):([0-5]\d):([0-5]\d(?:\.\d+)?)", text.strip())
    if not match:
        return None
    return int(match.group(1)) * 3600 + int(match.group(2)) * 60 + float(match.group(3))


def human_bytes(amount: float) -> str:
    for unit in ("B", "KiB", "MiB", "GiB"):
        if amount < 1024 or unit == "GiB":
            return f"{amount:.0f} {unit}" if unit == "B" else f"{amount:.1f} {unit}"
        amount /= 1024
    return f"{amount:.1f} GiB"


def parse_ffmpeg_progress(line: str) -> dict | None:
    """
    Read one of ffmpeg's "frame=… time=… size=… elapsed=…" progress lines.

    Section downloads are handed to ffmpeg, which writes straight to the output
    file, so yt-dlp never prints a percentage - only these lines. Without this,
    a long cut showed no progress and claimed to be "cutting" the whole time.
    """
    if not line.startswith("frame="):
        return None
    result: dict = {}

    time_match = re.search(r"\btime=(-?\d+:\d\d:\d\d(?:\.\d+)?)", line)
    if time_match:
        result["time"] = parse_clock(time_match.group(1))
    size_match = re.search(r"\bsize=\s*(\d+(?:\.\d+)?)\s*([KMGT]?i?B)\b", line)
    if size_match:
        scale = {"B": 1, "KB": 1000, "KiB": 1024, "MB": 1000**2,
                 "MiB": 1024**2, "GB": 1000**3, "GiB": 1024**3}
        result["bytes"] = float(size_match.group(1)) * scale.get(size_match.group(2), 1)
    elapsed_match = re.search(r"\belapsed=(\d+:\d\d:\d\d(?:\.\d+)?)", line)
    if elapsed_match:
        result["elapsed"] = parse_clock(elapsed_match.group(1))
    return result or None


def apply_progress(
    job: dict, heard: dict, span: int | None
) -> None:
    """Turn a parsed ffmpeg progress line into percent, speed and ETA."""
    position = heard.get("time")
    if position is None or not span or span <= 0:
        return
    fraction = max(0.0, min(1.0, position / span))
    percent = min(99.0, fraction * 100.0)
    if percent > (job.get("percent") or 0.0):
        job["percent"] = round(percent, 1)

    size = heard.get("bytes")
    elapsed = heard.get("elapsed")
    if size and elapsed and elapsed > 0.5:
        job["speed"] = human_bytes(size / elapsed) + "/s"

    # ETA from the last few seconds, not from the whole transfer. Dividing the
    # media left by the average since start gave nonsense at the beginning
    # (a slice buffers before it really moves, so the first estimate read
    # "6:00:00") and dragged for minutes after the rate changed.
    samples = job.setdefault("rateSamples", [])
    if elapsed is not None:
        samples.append((elapsed, position))
        if len(samples) > 12:
            del samples[:len(samples) - 12]
    if len(samples) >= 4:
        first_elapsed, first_position = samples[0]
        last_elapsed, last_position = samples[-1]
        window = last_elapsed - first_elapsed
        if window >= 1.5 and last_position > first_position:
            rate = (last_position - first_position) / window
            if rate > 0:
                job["eta"] = format_eta((span - position) / rate)
    job["stage"] = "downloading"


def format_eta(seconds: float) -> str:
    seconds = max(0, int(round(seconds)))
    minutes, secs = divmod(seconds, 60)
    if minutes >= 60:
        hours, minutes = divmod(minutes, 60)
        return f"{hours}:{minutes:02d}:{secs:02d}"
    return f"{minutes}:{secs:02d}"


def ensure_deno_on_path() -> None:
    """
    Deno sits in a winget package folder that only reaches PATH in shells
    started after the install. Locate it directly so the engine behaves the
    same however it was launched (shortcut, startup folder, or terminal).
    """
    if shutil.which("deno"):
        return
    local = os.environ.get("LOCALAPPDATA")
    if not local:
        return
    packages = os.path.join(local, "Microsoft", "WinGet", "Packages")
    try:
        entries = os.listdir(packages)
    except OSError:
        return
    for entry in entries:
        if entry.lower().startswith("denoland.deno"):
            folder = os.path.join(packages, entry)
            if os.path.isfile(os.path.join(folder, "deno.exe")):
                os.environ["PATH"] = folder + os.pathsep + os.environ.get("PATH", "")
                return


def build_download_args(
    url: str,
    section: str,
    label: str,
    max_height: int,
    audio_only: bool,
    force_keyframes: bool,
    directory: str,
) -> list[str]:
    template = os.path.join(directory, f"%(title).100s [{label}].%(ext)s")
    args = [
        "yt-dlp",
        "--no-playlist",
        "--windows-filenames",
        "--download-sections", section,
        "--output", template,
        # Sections are pulled by ffmpeg, which by default waits forever on a
        # socket that has gone quiet. "ffmpeg_i:" puts these before -i, where
        # the HTTP protocol options belong, so a dropped stream is reopened at
        # the same position instead of stalling the whole job.
        "--downloader-args", f"ffmpeg_i:{RECONNECT_ARGS}",
        # Fetch the JS challenge-solver script; needs Deno on PATH.
        "--remote-components", "ejs:github",
        "--newline",
        "--no-colors",
    ]
    if force_keyframes:
        args.append("--force-keyframes-at-cuts")
    if audio_only:
        args += ["-f", "ba/b", "--extract-audio", "--audio-format", "mp3"]
    else:
        args += [
            "-S", f"res:{max_height},vcodec:h264,acodec:m4a",
            "--merge-output-format", "mp4",
        ]
    args.append(url)
    return args


def find_output_path(log_lines: list[str]) -> str | None:
    """Recover the final file path from yt-dlp's own output lines."""
    final = None
    for line in log_lines:
        match = re.match(r'^\[Merger\] Merging formats into "(.+)"', line)
        if match:
            final = match.group(1)
            continue
        match = re.match(r"^\[ExtractAudio\] Destination: (.+)$", line)
        if match:
            final = match.group(1)
            continue
        match = re.match(r"^\[download\] Destination: (.+)$", line)
        if match:
            final = match.group(1)
            continue
        match = re.match(r"^\[download\] (.+) has already been downloaded$", line)
        if match:
            final = match.group(1)
            continue
    if final and os.path.exists(final):
        return final
    return None


def find_finished_file(job_dir: str) -> str | None:
    """
    Return the one real file left in a finished job folder.

    yt-dlp's own "[download] Destination:" line is not reliable: it prints the
    sanitised name with illegal characters dropped, while the file it actually
    writes keeps yt-dlp's Windows-safe substitutes. A title containing "|" came
    out as "A  B" in the log and "A ｜ B" on disk, so trusting the log reported
    "the output file was not found" for a download that had worked.

    Listing the folder avoids that entirely. Partial and temporary files are
    skipped, so a half-written file can never be reported as finished. yt-dlp's
    per-format intermediates ("name.f137.mp4") are skipped too, so a merge that
    did not finish cannot be passed off as the result.
    """
    try:
        names = os.listdir(job_dir)
    except OSError:
        return None

    best = None
    for name in names:
        if name.endswith((".part", ".ytdl", ".temp", ".tmp")):
            continue
        if re.search(r"\.f[\w-]+\.(mp4|m4a|webm|mkv|opus|mp3)$", name):
            # e.g. "Title.f137.mp4" - one stream of a merge, not the result
            continue
        path = os.path.join(job_dir, name)
        try:
            if not os.path.isfile(path) or os.path.getsize(path) == 0:
                continue
        except OSError:
            continue
        if best is None or os.path.getsize(path) > os.path.getsize(best):
            best = path
    return best


def move_out(path: str) -> str:
    """
    Move a finished file out of the job's scratch folder into Downloads.

    Same volume, so this is a rename. If the name is taken (the same video and
    range downloaded twice), a counter is appended instead of overwriting.
    """
    name = os.path.basename(path)
    stem, extension = os.path.splitext(name)
    with NAME_LOCK:
        target = os.path.join(DOWNLOADS, name)
        counter = 2
        while os.path.exists(target):
            target = os.path.join(DOWNLOADS, f"{stem} ({counter}){extension}")
            counter += 1
        os.replace(path, target)
    return target


# --------------------------------------------------------------------------- #
# the job worker
# --------------------------------------------------------------------------- #

def run_job(job_id: str, request: dict, generation: int) -> None:
    """Wait for a download slot, then do the work for one run of a job."""
    job = JOBS[job_id]
    with SLOTS:
        # Paused or resumed while this thread waited for a slot: the run it was
        # queued for no longer exists, so it must not start downloading.
        if job.get("run") != generation:
            return
        if job.get("cancelled"):
            # Cancelled while queued: no work ran, so stamp it for pruning.
            with JOBS_LOCK:
                job["finishedAt"] = time.time()
            return
        if job.get("paused"):
            # Paused while queued: nothing ran, and the row must stay in the
            # list so it can be resumed later. No finishedAt, so no pruning.
            return
        _run_job(job, request, generation)


def _run_job(job: dict, request: dict, generation: int) -> None:
    job_dir = os.path.join(WORK_DIR, job["id"])

    def log(line: str) -> None:
        job["log"].append(line)
        if len(job["log"]) > 400:
            del job["log"][:200]

    try:
        os.makedirs(job_dir, exist_ok=True)
        job["stage"] = "probing"

        start = parse_time(request["start"], "start")
        job["startText"] = request["start"]
        end = None
        if request.get("end"):
            end = parse_time(request["end"], "end")
            if end <= start:
                raise ValueError(
                    f"End ({request['end']}) must be after start ({request['start']})."
                )

        entry = video_info(job, request["url"], want_formats=True) or {}
        duration = entry.get("duration")
        title = entry.get("title")
        if title:
            job["title"] = title
        if job.get("cancelled"):
            raise Cancelled
        if job.get("paused"):
            raise Paused
        if job.get("run") != generation:
            return  # superseded by a resume; the new worker owns this job
        if duration and duration > 0:
            total = int(duration)
            job["videoLength"] = format_label(total)
            if start >= total:
                raise ValueError(
                    f"That video is only {format_label(total)} long, "
                    f"so there is no '{request['start']}' in it."
                )
            if end is not None and end > total:
                job["note"] = (
                    f"The video ends at {format_label(total)}, "
                    f"so the cut is trimmed to that."
                )
                end = total

        height = int(request.get("maxHeight") or 1080)
        audio_only = bool(request.get("audioOnly"))
        job["estimate"] = size_estimate(
            entry, start, end, height, audio_only, probe_key(request["url"])
        )

        label = (
            f"{format_label(start)}-{format_label(end)}"
            if end is not None
            else f"{format_label(start)}-end"
        )
        job["label"] = label

        section = f"*{start}-{end}" if end is not None else f"*{start}-inf"
        args = build_download_args(
            request["url"],
            section,
            label,
            height,
            audio_only,
            bool(request.get("forceKeyframes")),
            job_dir,
        )

        job["stage"] = "downloading"
        # Progress needs a denominator. An open-ended range ("from here to the
        # end") used to leave this as None, which made apply_progress bail out:
        # the row sat at 0% with no speed and no ETA for the whole download, so
        # a perfectly healthy transfer looked frozen.
        if end is not None:
            span = end - start
        elif duration and duration > start:
            span = duration - start
        else:
            span = None
        job["span"] = span
        process = subprocess.Popen(
            args,
            stdout=subprocess.PIPE,
            stderr=subprocess.STDOUT,
            text=True,
            encoding="utf-8",
            errors="replace",
            bufsize=1,
            creationflags=CREATE_NO_WINDOW | CREATE_NEW_PROCESS_GROUP,
        )
        with JOBS_LOCK:
            if job.get("run") == generation:
                job["pid"] = process.pid

        assert process.stdout is not None

        # Watchdog: ffmpeg keeps printing the same progress line when a read
        # has stalled, so "no output" is not the symptom - "no change" is. The
        # heartbeat moves only when the media position or byte count does.
        job["stalled"] = False
        job["heartbeat"] = time.time()
        started = time.time()
        seen_progress = False
        stop_watch = threading.Event()

        def watch_stall() -> None:
            while not stop_watch.wait(5):
                quiet = time.time() - (job.get("heartbeat") or 0)
                if not seen_progress and time.time() - started < STALL_START_GRACE:
                    continue  # still negotiating formats and filling the buffer
                if quiet > STALL_SECONDS:
                    with JOBS_LOCK:
                        if job.get("run") != generation or not job.get("pid"):
                            return
                        job["stalled"] = True
                        pid = job["pid"]
                    log(f"watchdog: no data for {STALL_SECONDS}s, stopping the transfer")
                    kill_child(pid)
                    return

        threading.Thread(target=watch_stall, daemon=True).start()

        last_seen: tuple = ()
        try:
            for raw in process.stdout:
                line = raw.rstrip("\r\n")
                if not line:
                    continue
                log(line)

                match = re.search(r"\[download\]\s+([\d.]+)%", line)
                if match:
                    job["percent"] = float(match.group(1))
                    speed = re.search(r"at\s+([\d.]+\s*\w+/s)", line)
                    if speed:
                        job["speed"] = speed.group(1).strip()
                    eta = re.search(r"ETA\s+(\S+)", line)
                    if eta:
                        job["eta"] = eta.group(1)
                    job["stage"] = "downloading"
                    job["heartbeat"] = time.time()
                    seen_progress = True
                elif line.startswith("frame="):
                    # ffmpeg is pulling and cutting at the same time; it reports
                    # through its own progress line, not yt-dlp's percentage.
                    heard = parse_ffmpeg_progress(line)
                    if heard:
                        apply_progress(job, heard, span)
                        seen = (heard.get("time"), heard.get("bytes"))
                        if seen != last_seen:
                            last_seen = seen
                            job["heartbeat"] = time.time()
                            seen_progress = True
                elif line.startswith(("[Merger]", "[ExtractAudio]", "[FixupM")):
                    job["stage"] = "finishing"
                    job["heartbeat"] = time.time()
        finally:
            stop_watch.set()

        return_code = process.wait()
        with JOBS_LOCK:
            current = job.get("run") == generation
            if current:
                job["pid"] = None

        if not current:
            return  # a resumed run has taken over; this one is obsolete

        if job.get("cancelled"):
            raise Cancelled
        if job.get("paused"):
            raise Paused
        if job.get("stalled"):
            raise RuntimeError(
                f"The connection stopped sending data for {STALL_SECONDS} seconds, so "
                f"the stuck transfer was closed. The line itself was fine, so this is "
                f"the source dropping the stream. Start the slice again."
            )

        if return_code != 0:
            error_line = next(
                (line for line in reversed(job["log"]) if line.startswith("ERROR")),
                f"yt-dlp exited with code {return_code}.",
            )
            raise RuntimeError(error_line)

        # Prefer the folder listing: it cannot disagree with what is on disk.
        output = find_finished_file(job_dir) or find_output_path(job["log"])
        if not output:
            raise RuntimeError(
                "The download finished but no file was produced. "
                "See the log lines below."
            )

        final = move_out(output)
        job["file"] = final
        job["fileName"] = os.path.basename(final)
        job["percent"] = 100.0
        job["status"] = "done"
        job["stage"] = "done"
        try:
            size = os.path.getsize(final)
            job["bytes"] = size
            remember_rate(probe_key(request["url"]), job.get("quality"), size, span)
        except OSError:
            pass

    except Cancelled:
        job["status"] = "cancelled"
        job["stage"] = "cancelled"
        job["error"] = "Cancelled."
    except Paused:
        # The status was already flipped by pause_job; keep the row, and keep
        # the percent it reached so it is obvious where it stopped.
        job["status"] = "paused"
        job["stage"] = "paused"
        job["speed"] = None
        job["eta"] = None
    except ValueError as exc:
        job["status"] = "error"
        job["stage"] = "error"
        job["error"] = str(exc)
    except Exception as exc:  # noqa: BLE001 - surface anything to the UI
        job["status"] = "error"
        job["stage"] = "error"
        job["error"] = str(exc).strip() or exc.__class__.__name__
    finally:
        with JOBS_LOCK:
            current = job.get("run") == generation
            if current:
                job["pid"] = None
                # A paused job is not finished: no timestamp, so it is never
                # pruned and can be resumed however much later the popup is
                # reopened.
                if job.get("status") != "paused":
                    job["finishedAt"] = time.time()
        # A stale worker must not delete the scratch folder a resumed run has
        # already started writing into.
        if current:
            # A just-killed ffmpeg can hold its file for a moment; give it three
            # tries so a cancelled job never leaves a scratch folder behind.
            for attempt in range(3):
                shutil.rmtree(job_dir, ignore_errors=True)
                if not os.path.exists(job_dir):
                    break
                if attempt < 2:
                    time.sleep(0.4)


def kill_child(pid: int | None) -> None:
    """Stop a child process and anything it spawned."""
    if not pid:
        return
    try:
        if os.name == "nt":
            subprocess.run(
                ["taskkill", "/F", "/T", "/PID", str(pid)],
                capture_output=True, creationflags=CREATE_NO_WINDOW,
            )
        else:
            os.kill(pid, 15)
    except OSError:
        pass


def cancel_job(job: dict) -> bool:
    """
    Stop a job in any state: queued, probing, downloading or finishing.

    The status flips immediately so the popup updates on the next poll, whether
    or not a child process exists yet - the old version only killed a PID and
    did nothing at all while the job was queued or probing.
    """
    with JOBS_LOCK:
        if job.get("status") not in ("running", "paused"):
            return False
        job["cancelled"] = True
        job["paused"] = False
        job["status"] = "cancelled"
        job["stage"] = "cancelled"
        job["error"] = "Cancelled."
        # Cancelling a paused job runs no worker, so stamp it here for pruning.
        if not job.get("pid"):
            job["finishedAt"] = time.time()
        pid = job.get("pid")

    kill_child(pid)
    return True


def pause_job(job: dict) -> bool:
    """
    Stop a running slice but keep it in the list, ready to resume.

    ffmpeg writes the cut straight to its output file and only finishes the
    container at the end, so a half-written file cannot be picked up again.
    Pausing therefore stops the transfer now and Resume starts the same range
    again; the alternative - leaving it running - is not a pause at all.
    """
    with JOBS_LOCK:
        if job.get("status") != "running":
            return False
        job["paused"] = True
        job["status"] = "paused"
        job["stage"] = "paused"
        job["pausedAt"] = time.time()
        job["speed"] = None
        job["eta"] = None
        pid = job.get("pid")

    kill_child(pid)
    return True


def resume_job(job: dict) -> bool:
    """Put a paused job back in the queue, with its own original request."""
    with JOBS_LOCK:
        if job.get("status") != "paused":
            return False
        job["status"] = "running"
        job["stage"] = "queued"
        job["paused"] = False
        job["cancelled"] = False
        job["error"] = None
        job["finishedAt"] = None
        job["pausedAt"] = None
        job["percent"] = 0.0
        job["speed"] = None
        job["eta"] = None
        # Rate samples and the stall flag belong to the run that just ended; a
        # fresh run must not inherit its ETA history or a "stalled" verdict.
        job["rateSamples"] = []
        job["stalled"] = False
        job["note"] = None
        job["log"].append("-- resumed --")
        # A new run number retires the paused worker: if it is still unwinding,
        # it must not delete the scratch folder this run is about to write into.
        job["run"] = job.get("run", 0) + 1
        generation = job["run"]
        request = dict(job.get("request") or {})

    if not request:
        with JOBS_LOCK:
            job["status"] = "error"
            job["stage"] = "error"
            job["error"] = "This download cannot be resumed; start it again."
        return False

    threading.Thread(
        target=run_job, args=(job["id"], request, generation), daemon=True
    ).start()
    return True


def reveal_in_explorer(path: str) -> None:
    real = os.path.realpath(path)
    root = os.path.realpath(DOWNLOADS)
    if not real.startswith(root + os.sep) or not os.path.exists(real):
        raise ValueError("That path is not a finished file in your Downloads folder.")
    try:
        if os.name == "nt":
            subprocess.Popen(["explorer", f"/select,{real}"])
        elif sys.platform == "darwin":
            subprocess.Popen(["open", "-R", real])
        else:
            subprocess.Popen(
                ["xdg-open", os.path.dirname(real) or root],
                stdout=subprocess.DEVNULL,
                stderr=subprocess.DEVNULL,
            )
    except OSError as exc:
        raise ValueError(f"Could not open your file manager: {exc}") from exc


# --------------------------------------------------------------------------- #
# transcripts
# --------------------------------------------------------------------------- #
#
# Two sources, in this order of preference:
#
#   * the captions the site already publishes - manual first, then the
#     auto-generated ones. One extraction lists them, and the chosen track is
#     then fetched straight from the URL yt-dlp reported, because a second
#     extraction costs 30-60 s on a slow line.
#   * speech to text of the audio itself, for the many sites that publish no
#     captions at all. Slower, but local: the audio never leaves the machine.
#
# Nothing here is YouTube-specific. Whatever yt-dlp can read, this can read too.

TRANSCRIPTS: dict[str, dict] = {}
TRANSCRIPT_TTL = 3600
SUB_CACHE: dict[str, dict] = {}
SUB_CACHE_TTL = 6 * 3600

# Best first. json3 is YouTube's own caption JSON: clean per-cue timing and no
# markup to unpick. The rest are plain text formats handled further down.
SUBTITLE_FORMATS = ("json3", "srv3", "vtt", "srt", "ttml", "srv1")

# Speech to text is only used when asked for. "base" is the speed/accuracy
# compromise for a 4-core CPU; override with YTCLIP_WHISPER_MODEL=tiny|base|small|medium.
WHISPER_MODEL_NAME = os.environ.get("YTCLIP_WHISPER_MODEL", "base")
# Decoding a few 30 s windows at once is what keeps a long video down to
# minutes; four at a time still lets Cancel take effect quickly.
WHISPER_BATCH_SIZE = max(1, int(os.environ.get("YTCLIP_WHISPER_BATCH", "4") or 4))
WHISPER_MODELS: dict[str, object] = {}
# One model load and one transcription at a time: a 4-core CPU has nothing to
# gain from two at once, and it keeps memory flat when two are asked at once.
# Waiting tasks keep an eye on Cancel instead of blocking blindly.
WHISPER_LOCK = threading.Lock()
TRANSCRIBE_LOCK = threading.Lock()


def run_capture(
    task: dict, args: list[str], timeout: float = 300, on_line=None
) -> str | None:
    """
    Run a helper process, remembering its pid so Cancel can stop it.

    Output is read line by line so a caller can follow progress, and the wait
    is a poll rather than a blocking read, so a process that prints nothing at
    all still hits the timeout and Cancel still takes effect immediately.
    """
    if task.get("cancelled"):
        return None
    try:
        process = subprocess.Popen(
            args, stdout=subprocess.PIPE, stderr=subprocess.DEVNULL,
            text=True, encoding="utf-8", errors="replace",
            creationflags=CREATE_NO_WINDOW | CREATE_NEW_PROCESS_GROUP,
        )
    except OSError:
        return None

    with JOBS_LOCK:
        task["pid"] = process.pid

    lines: list[str] = []
    drained: queue.Queue = queue.Queue()

    def reader() -> None:
        try:
            for line in process.stdout:
                drained.put(line)
        finally:
            drained.put(None)

    threading.Thread(target=reader, daemon=True).start()

    started = time.time()
    try:
        while True:
            try:
                line = drained.get(timeout=0.5)
            except queue.Empty:
                line = ""
            if line is None:
                break
            if line:
                lines.append(line)
                if on_line:
                    on_line(line)
            if task.get("cancelled"):
                process.kill()
                break
            if time.time() - started > timeout:
                process.kill()
                break
        try:
            process.wait(timeout=20)
        except subprocess.TimeoutExpired:
            process.kill()
            process.wait()
    finally:
        with JOBS_LOCK:
            task["pid"] = None

    if process.returncode != 0 or task.get("cancelled"):
        return None
    return "".join(lines)


def json_line(lines: list[str], index: int):
    """Read one printed field, tolerating the "NA" yt-dlp prints for nothing."""
    if len(lines) <= index:
        return None
    raw = lines[index].strip()
    if raw in ("", "NA", "None", "null"):
        return None
    try:
        return json.loads(raw)
    except ValueError:
        return None


def slim_subs(tracks) -> dict:
    """{lang: {ext: url}} - the parts a transcript needs, and nothing else."""
    found: dict[str, dict[str, str]] = {}
    if not isinstance(tracks, dict):
        return found
    for lang, formats in tracks.items():
        if not isinstance(formats, list):
            continue
        best: dict[str, str] = {}
        for item in formats:
            if not isinstance(item, dict):
                continue
            ext = str(item.get("ext") or "").lower()
            link = item.get("url")
            if ext and link and ext not in best:
                best[ext] = link
        if best:
            found[lang] = best
    return found


def subtitle_tracks(task: dict, url: str) -> dict:
    """
    What captions exist for this video, in one extraction.

    Cached per video for six hours: switching language or asking twice must not
    pay the extraction again. This is the expensive call, so it is also the one
    Cancel has to be able to interrupt.
    """
    key = probe_key(url)
    with JOBS_LOCK:
        cached = SUB_CACHE.get(key)
        if cached and time.time() - cached["at"] < SUB_CACHE_TTL:
            return cached

    task["stage"] = "reading"
    task["percent"] = 10.0
    args = [
        "yt-dlp", "--no-playlist", "--no-warnings", "--simulate",
        "--remote-components", "ejs:github",
        "--print", "%(title)s",
        "--print", "%(language)s",
        "--print", "%(subtitles)j",
        "--print", "%(automatic_captions)j",
        url,
    ]
    # A dropped DNS lookup or reset connection is common on a home line and
    # yt-dlp reports it the same way as a video it cannot read, so a failed
    # read gets one more try before the user is told it could not be read.
    output = None
    for attempt in range(2):
        output = run_capture(task, args, timeout=300)
        if output is not None or task.get("cancelled") or attempt == 1:
            break
        time.sleep(1.2)
    if output is None:
        if task.get("cancelled"):
            raise Cancelled
        raise RuntimeError(
            "Could not read that video. yt-dlp returned no information about it."
        )

    lines = [line for line in output.splitlines() if line.strip()]
    title = lines[0].strip() if lines else None
    language = lines[1].strip() if len(lines) > 1 else None
    if language in ("", "NA", "None"):
        language = None

    entry = {
        "at": time.time(),
        "title": None if title in (None, "", "NA", "None") else title,
        "language": language,
        "manual": slim_subs(json_line(lines, 2)),
        "auto": slim_subs(json_line(lines, 3)),
    }
    with JOBS_LOCK:
        SUB_CACHE[key] = entry
    return entry


def language_menu(entry: dict) -> list[dict]:
    """Every language the video offers, manual tracks before generated ones."""
    manual = entry.get("manual") or {}
    auto = entry.get("auto") or {}
    codes = list(manual) + [code for code in auto if code not in manual]
    return [{"code": code, "auto": code not in manual} for code in codes]


def choose_track(entry: dict, want: str | None) -> tuple[str, bool] | None:
    """Pick (language, is_auto): what was asked for, else the video's own."""
    manual = entry.get("manual") or {}
    auto = entry.get("auto") or {}
    sources = ((manual, False), (auto, True))

    if want:
        for tracks, is_auto in sources:
            if want in tracks:
                return want, is_auto
        # A bare "en" should still find "en-US" and "en-GB".
        base = want.split("-")[0].lower()
        for tracks, is_auto in sources:
            for code in tracks:
                if code.split("-")[0].lower() == base:
                    return code, is_auto

    own = entry.get("language")
    if own:
        for tracks, is_auto in sources:
            if own in tracks:
                return own, is_auto
        base = own.split("-")[0].lower()
        for tracks, is_auto in sources:
            for code in tracks:
                if code.split("-")[0].lower() == base:
                    return code, is_auto

    # A translated track is better than nothing, but the original language is
    # what was actually said, so English only wins when there is no own track.
    for tracks, is_auto in sources:
        if "en" in tracks:
            return "en", is_auto
    for tracks, is_auto in sources:
        if tracks:
            return next(iter(tracks)), is_auto
    return None


def parse_subtitle_clock(text: str) -> float | None:
    """00:01:02.500, 01:02,500 and plain seconds all become float seconds."""
    value = (text or "").strip()
    if re.fullmatch(r"\d+(\.\d+)?", value):
        return float(value)
    match = re.search(r"(?:(\d+):)?(\d{1,2}):(\d{2})[.,](\d{1,3})", value)
    if not match:
        return None
    hours = int(match.group(1) or 0)
    fraction = float("0." + match.group(4))
    return hours * 3600 + int(match.group(2)) * 60 + int(match.group(3)) + fraction


def clean_caption_text(text: str) -> str:
    """Strip cue markup (<c>, <00:00:01.000>, <br>, entities) to plain words."""
    text = re.sub(r"<[^>]*>", "", text or "")
    text = html.unescape(text)
    text = text.replace("\u200b", "").replace("\ufeff", "")
    return re.sub(r"\s+", " ", text).strip()


def dedupe_cues(cues: list[tuple[float, float, str]]) -> list[tuple[float, float, str]]:
    """
    Drop the rolling repetition auto-captions are full of.

    YouTube's generated track repeats the previous line in every cue while it
    scrolls, so a naive join says everything two or three times.
    """
    out: list[tuple[float, float, str]] = []
    last = ""
    for start, end, text in cues:
        if not text or text == last:
            continue
        if last and text.startswith(last):
            extra = text[len(last):].strip()
            last = text
            if extra:
                out.append((start, end, extra))
            continue
        if last and last.endswith(text):
            last = text
            continue
        last = text
        out.append((start, end, text))
    return out


def parse_json3(raw: str) -> list[tuple[float, float, str]]:
    """YouTube's caption JSON: one event per caption, timings in milliseconds."""
    data = json.loads(raw)
    cues = []
    for event in data.get("events") or []:
        if not isinstance(event, dict) or event.get("aAppend"):
            continue
        pieces = event.get("segs") or []
        text = clean_caption_text("".join(
            piece.get("utf8", "") for piece in pieces if isinstance(piece, dict)
        ))
        if not text:
            continue
        start = (event.get("tStartMs") or 0) / 1000.0
        duration = (event.get("dDurationMs") or 0) / 1000.0
        cues.append((start, start + duration, text))
    return cues


def parse_vtt(raw: str) -> list[tuple[float, float, str]]:
    """WebVTT and SRT: the same cue shape, different decimal separators."""
    cues = []
    body = raw.replace("\r\n", "\n").replace("\r", "\n")
    for block in re.split(r"\n\s*\n", body):
        lines = [line for line in block.split("\n") if line.strip()]
        timing = next((i for i, line in enumerate(lines) if "-->" in line), None)
        if timing is None:
            continue  # WEBVTT header, NOTE, STYLE, REGION
        left, _, right = lines[timing].partition("-->")
        start = parse_subtitle_clock(left)
        if start is None:
            continue
        end = parse_subtitle_clock(right.split()[0]) if right.split() else None
        text = clean_caption_text(" ".join(lines[timing + 1:]))
        if text:
            cues.append((start, start if end is None else end, text))
    return cues


def parse_markup_cues(raw: str) -> list[tuple[float, float, str]]:
    """TTML / DFXP / srv1-3: <text start= dur=> and <p begin= end=|t= d=>."""
    cues = []
    for match in re.finditer(r"<(?:text|p)\b([^>]*)>(.*?)</(?:text|p)>", raw, re.S):
        attrs, inner = match.group(1), match.group(2)
        start = None
        for name in ("start", "begin", "t"):
            found = re.search(rf'\b{name}="([^"]+)"', attrs)
            if found:
                start = parse_subtitle_clock(found.group(1))
                if name == "t" and start is not None:
                    start /= 1000.0  # srv3 counts milliseconds
                break
        if start is None:
            continue
        end = None
        for name in ("end", "d", "dur"):
            found = re.search(rf'\b{name}="([^"]+)"', attrs)
            if found:
                value = parse_subtitle_clock(found.group(1))
                if value is not None:
                    if name == "d":
                        end = start + value / 1000.0
                    elif name == "dur":
                        end = start + value
                    else:
                        end = value
                break
        text = clean_caption_text(re.sub(r"<br\s*/?>", " ", inner))
        if text:
            cues.append((start, start if end is None else end, text))
    return cues


def parse_captions(raw: str, extension: str) -> list[tuple[float, float, str]]:
    """Turn one caption file into [(start, end, text)], whatever it is."""
    ext = (extension or "").lower().lstrip(".")
    try:
        if ext == "json3":
            return dedupe_cues(parse_json3(raw))
        if ext in ("vtt", "webvtt", "srt"):
            return dedupe_cues(parse_vtt(raw))
        if ext in ("ttml", "dfxp", "xml", "srv1", "srv2", "srv3"):
            return dedupe_cues(parse_markup_cues(raw))
    except ValueError:
        return []

    # Unknown extension: the content usually still says what it is.
    head = raw.lstrip()[:200]
    if head.startswith("{"):
        try:
            return dedupe_cues(parse_json3(raw))
        except ValueError:
            return []
    if "-->" in raw:
        return dedupe_cues(parse_vtt(raw))
    return dedupe_cues(parse_markup_cues(raw))


def http_get_text(link: str, referer: str | None = None) -> str | None:
    """Fetch a caption file the way a browser would, from a URL yt-dlp gave us."""
    headers = {
        "User-Agent": (
            "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 "
            "(KHTML, like Gecko) Chrome/153.0.0.0 Safari/537.36"
        ),
        "Accept": "*/*",
        "Accept-Language": "en-US,en;q=0.9",
    }
    if referer:
        headers["Referer"] = referer
    try:
        with urllib_request.urlopen(
            urllib_request.Request(link, headers=headers), timeout=45
        ) as response:
            return response.read(8 * 1024 * 1024).decode("utf-8", "replace")
    except (OSError, ValueError):
        return None


def fetch_captions(
    task: dict, page_url: str, entry: dict, lang: str, is_auto: bool
) -> list[tuple[float, float, str]]:
    """The cues of one track: straight from its URL, else through yt-dlp."""
    task["stage"] = "downloading"
    task["percent"] = 55.0
    formats = (entry.get("auto") if is_auto else entry.get("manual")) or {}
    track = formats.get(lang) or {}

    for ext in SUBTITLE_FORMATS + tuple(track):
        if ext in track:
            raw = http_get_text(track[ext], page_url)
            if task.get("cancelled"):
                raise Cancelled
            cues = parse_captions(raw, ext) if raw else []
            if cues:
                return cues
            break

    # Some sites only serve captions through their own player (cookies, signed
    # URLs that expired), so let yt-dlp ask for the track itself.
    folder = task["dir"]
    args = [
        "yt-dlp", "--no-playlist", "--no-warnings", "--skip-download",
        "--remote-components", "ejs:github",
        "--sub-langs", lang,
        "--sub-format", "/".join(SUBTITLE_FORMATS),
        "-o", os.path.join(folder, "captions.%(ext)s"),
        "--write-auto-subs" if is_auto else "--write-subs",
        page_url,
    ]
    run_capture(task, args, timeout=300)
    if task.get("cancelled"):
        raise Cancelled

    if os.path.isdir(folder):
        for name in sorted(os.listdir(folder)):
            if not name.startswith("captions."):
                continue
            ext = os.path.splitext(name)[1].lstrip(".")
            try:
                with open(os.path.join(folder, name), encoding="utf-8", errors="replace") as handle:
                    raw = handle.read()
            except OSError:
                continue
            cues = parse_captions(raw, ext)
            if cues:
                return cues
    return []


def build_transcript(cues, start=None, end=None) -> dict:
    """Cues -> segments, a readable body and a word count."""
    if start is not None or end is not None:
        low = start or 0
        high = end if end is not None else float("inf")
        kept = []
        for begin, finish, text in cues:
            # A cue belongs to the range its middle falls in, so a caption
            # straddling the cut is not counted twice, then it is clipped.
            middle = (begin + finish) / 2.0
            if low <= middle < high:
                kept.append((max(begin, low), min(finish, high), text))
        cues = kept

    segments = [
        {"start": round(begin, 2), "end": round(finish, 2), "text": text}
        for begin, finish, text in cues
    ]

    # Captions arrive as short fragments; paragraphs come from the gaps.
    paragraphs: list[str] = []
    current: list[str] = []
    previous_end = None
    for begin, finish, text in cues:
        if previous_end is not None and begin - previous_end > 2.5 and current:
            paragraphs.append(" ".join(current))
            current = []
        current.append(text)
        previous_end = finish
    if current:
        paragraphs.append(" ".join(current))

    body = "\n\n".join(paragraphs)
    return {
        "segments": segments,
        "text": body,
        "words": len(re.findall(r"\S+", body)),
    }


def whisper_available() -> bool:
    try:
        import faster_whisper  # noqa: F401
    except Exception:  # noqa: BLE001 - any failure means "not usable here"
        return False
    return True


def whisper_model():
    """Load (once) the local speech-to-text model, downloaded on first use."""
    with WHISPER_LOCK:
        if WHISPER_MODEL_NAME in WHISPER_MODELS:
            return WHISPER_MODELS[WHISPER_MODEL_NAME]
        try:
            from faster_whisper import WhisperModel
        except Exception as exc:  # noqa: BLE001 - reported as a readable message
            raise RuntimeError(
                "Speech to text needs the faster-whisper package "
                "(pip install faster-whisper)."
            ) from exc

        # No download_root means faster-whisper's own cache, which is where a
        # model installed earlier already lives - so this normally downloads
        # nothing.
        try:
            threads = int(os.environ.get("YTCLIP_WHISPER_THREADS") or 0)
        except ValueError:
            threads = 0
        if threads <= 0:
            threads = max(1, os.cpu_count() or 4)
        try:
            model = WhisperModel(
                WHISPER_MODEL_NAME,
                device="cpu",
                compute_type="int8",
                cpu_threads=threads,
                download_root=os.environ.get("YTCLIP_WHISPER_DIR") or None,
            )
        except Exception as exc:  # noqa: BLE001 - usually a failed model download
            raise RuntimeError(
                f"Could not load the '{WHISPER_MODEL_NAME}' speech model. The "
                "first run downloads it (about 150 MB), so this needs an "
                "internet connection once. Details: " + str(exc)
            ) from exc
        WHISPER_MODELS[WHISPER_MODEL_NAME] = model
        return model


def whisper_language_code(value) -> str | None:
    """A site's language tag as the base code faster-whisper uses ("en-US" -> "en")."""
    if not value:
        return None
    code = str(value).strip().lower().replace("_", "-").split("-")[0]
    try:
        from faster_whisper.tokenizer import _LANGUAGE_CODES
    except Exception:  # noqa: BLE001 - no package means no transcription anyway
        return code or None
    return code if code in _LANGUAGE_CODES else None


def whisper_probe_windows(wav: str) -> list:
    """
    Up to three 30 s samples spread through the audio.

    Read straight from the PCM wav so a two-hour video costs a few megabytes
    rather than the whole track in memory.
    """
    try:
        import wave

        import numpy as np
    except Exception:  # noqa: BLE001 - probing is an optimisation, not a must
        return []

    try:
        with wave.open(wav, "rb") as handle:
            if (
                handle.getnchannels() != 1
                or handle.getsampwidth() != 2
                or handle.getframerate() != 16000
            ):
                return []
            total = handle.getnframes()
            size = min(total, 30 * 16000)
            if size <= 0:
                return []
            starts = []
            for fraction in (0.15, 0.5, 0.0):
                begin = int(max(0, min(total - size, total * fraction - size / 2)))
                if all(abs(begin - other) > size // 2 for other in starts):
                    starts.append(begin)
            windows = []
            for begin in starts:
                handle.setpos(begin)
                raw = handle.readframes(min(size, total - begin))
                if len(raw) >= 16000:  # at least half a second of sound
                    windows.append(
                        np.frombuffer(raw, dtype=np.int16).astype(np.float32)
                        / 32768.0
                    )
            return windows
    except (OSError, EOFError, wave.Error):
        return []


def whisper_detect(model, sample) -> list[tuple[str, float]]:
    """Ordered language guesses for one sample, most likely first."""
    try:
        # A threshold above 1 asks faster-whisper for the whole ranked list
        # instead of stopping at the first confident-looking answer.
        _language, _probability, guesses = model.detect_language(
            audio=sample, vad_filter=True, language_detection_threshold=1.1
        )
    except Exception:  # noqa: BLE001 - a silent sample simply gives no guesses
        return []
    ordered: list[tuple[str, float]] = []
    for code, probability in guesses or []:
        if code not in [known for known, _ in ordered]:
            ordered.append((code, float(probability)))
    return ordered


def whisper_probe(model, sample, language: str) -> dict | None:
    """Decode one short sample in one language and judge how real it sounds."""
    try:
        pieces, _info = model.transcribe(
            sample,
            language=language,
            beam_size=1,
            temperature=[0.0],
            vad_filter=True,
            condition_on_previous_text=False,
        )
    except Exception:  # noqa: BLE001 - try the next guess instead
        return None

    weighted = 0.0
    weight = 0
    ratio = 0.0
    for piece in pieces:
        text = clean_caption_text(piece.text)
        if not text:
            continue
        size = max(1, len(text))
        weighted += float(piece.avg_logprob or 0.0) * size
        ratio = max(ratio, float(getattr(piece, "compression_ratio", 0) or 0))
        weight += size
    if not weight:
        return None

    average = weighted / weight
    # A wrong language tends to loop the same syllable, which compresses far
    # better than real speech; Whisper's own log-probability separates the
    # rest of the bad guesses.
    return {
        "language": language,
        "score": average,
        "usable": ratio <= 2.4,
    }


def whisper_pick_language(model, wav: str, hint, cancelled=None) -> str | None:
    """
    Work out what is actually spoken before reading the whole video.

    Auto-detection alone can be confidently wrong on accented speech, and a
    wrong language makes Whisper retry every window with hotter sampling -
    minutes of work versus tens of minutes. So a short sample is decoded in a
    few plausible languages and the one that reads like real speech wins. A
    wrong site tag can sound plausible too (English "translates" Spanish), so
    the site's tag never wins on its own unless the detector agrees with it.
    """
    hint = whisper_language_code(hint)
    windows = whisper_probe_windows(wav)
    if not windows:
        return hint

    first_guess = None
    for sample in windows:
        if cancelled and cancelled():
            raise Cancelled
        guesses = whisper_detect(model, sample)
        codes = [code for code, _probability in guesses]
        top = codes[0] if codes else None
        confidence = guesses[0][1] if guesses else 0.0
        if first_guess is None and top:
            first_guess = top

        if hint:
            if hint == top:
                candidates = [hint]
                if confidence < 0.8:
                    candidates += [code for code in codes[1:] if code != hint][:1]
                    if "en" not in candidates:
                        candidates.append("en")
            else:
                candidates = [hint]
                if top and top not in candidates:
                    candidates.append(top)
                if "en" not in candidates:
                    candidates.append("en")
        else:
            candidates = [top] if top else []
            if confidence < 0.8:
                if len(codes) > 1 and codes[1] not in candidates:
                    candidates.append(codes[1])
                if "en" not in candidates:
                    candidates.append("en")

        # Three probes are enough to separate a real language from a
        # translation of it; more would cost more than they can add.
        candidates = [code for code in candidates if code][:3]
        results = []
        for code in candidates:
            if cancelled and cancelled():
                raise Cancelled
            result = whisper_probe(model, sample, code)
            if result is not None:
                results.append(result)

        usable = [result for result in results if result["usable"]]
        if usable:
            winner = max(usable, key=lambda result: result["score"])
            # Speech was read, just not cleanly; another window is unlikely
            # to do better, so keep the least bad usable guess.
            return winner["language"]

    return hint or first_guess or "en"


def whisper_transcribe(model, wav: str, language: str | None):
    """Read the whole wav, batching windows when faster-whisper can."""
    try:
        from faster_whisper import BatchedInferencePipeline
    except Exception:  # noqa: BLE001 - older faster-whisper reads one window at a time
        return model.transcribe(
            wav,
            language=language,
            beam_size=1,
            vad_filter=True,
            condition_on_previous_text=False,
        )

    pipeline = BatchedInferencePipeline(model=model)
    return pipeline.transcribe(
        wav,
        language=language,
        beam_size=1,
        batch_size=WHISPER_BATCH_SIZE,
        vad_filter=True,
        condition_on_previous_text=False,
        # Timestamps are what make a transcript readable, and they cost little.
        without_timestamps=False,
    )


def transcribe_audio(task: dict, url: str, start: int, end: int | None):
    """Download just the audio of the range and read it with faster-whisper."""
    folder = task["dir"]
    task["stage"] = "audio"
    task["percent"] = 0.0

    args = [
        "yt-dlp", "--no-playlist", "--no-warnings",
        "--remote-components", "ejs:github",
        # Same reconnect settings as a download: an audio slice pulled by
        # ffmpeg must not hang on a socket that went quiet.
        "--downloader-args", f"ffmpeg_i:{RECONNECT_ARGS}",
        "-f", "bestaudio/best",
        "-o", os.path.join(folder, "audio.%(ext)s"),
    ]
    if end is not None:
        args += ["--download-sections", f"*{start}-{end}"]
    elif start:
        args += ["--download-sections", f"*{start}-inf"]
    args.append(url)

    def follow(line: str) -> None:
        # Audio is the first 70 % of the bar; the rest is decoding and speech.
        found = re.search(r"\[download\]\s+([\d.]+)%", line)
        if found:
            task["percent"] = round(min(70.0, float(found.group(1)) * 0.7), 1)

    run_capture(task, args, timeout=3600, on_line=follow)
    if task.get("cancelled"):
        raise Cancelled

    source = None
    if os.path.isdir(folder):
        for name in sorted(os.listdir(folder)):
            if name.startswith("audio.") and not name.endswith((".part", ".ytdl")):
                source = os.path.join(folder, name)
                break
    if not source:
        raise RuntimeError("Could not download the audio of that video.")

    wav = os.path.join(folder, "speech.wav")
    task["stage"] = "converting"
    task["percent"] = 71.0
    converted = run_capture(task, [
        "ffmpeg", "-y", "-hide_banner", "-loglevel", "error",
        "-i", source, "-vn", "-ac", "1", "-ar", "16000", wav,
    ], timeout=1800)
    if task.get("cancelled"):
        raise Cancelled
    if converted is None or not os.path.exists(wav):
        raise RuntimeError("Could not read the audio track of that video.")

    task["stage"] = "transcribing"
    task["percent"] = 72.0
    # One transcription at a time; a second request waits its turn, still
    # listening for Cancel while it waits.
    while not TRANSCRIBE_LOCK.acquire(timeout=0.25):
        if task.get("cancelled"):
            raise Cancelled
    try:
        if task.get("cancelled"):
            raise Cancelled
        model = whisper_model()
        # Checking the language on a short sample first is what keeps a long
        # video from spending all its time retrying a confidently wrong guess.
        language = whisper_pick_language(
            model, wav, task.get("language"), lambda: task.get("cancelled")
        )
        if language:
            task["language"] = language
        if task.get("cancelled"):
            raise Cancelled

        pieces, info = whisper_transcribe(model, wav, language)
        total = float(getattr(info, "duration", 0) or 0)
        detected = getattr(info, "language", None) or language
        if detected:
            task["language"] = detected

        cues = []
        for piece in pieces:
            if task.get("cancelled"):
                raise Cancelled
            text = clean_caption_text(piece.text)
            if text:
                cues.append((piece.start + start, piece.end + start, text))
            if total > 0:
                task["percent"] = round(
                    min(99.0, 72.0 + piece.end / total * 27.0), 1
                )
        return cues
    finally:
        TRANSCRIBE_LOCK.release()


def finish_transcript(task: dict, cues, source: str, language=None, is_auto=False) -> None:
    if task.get("cancelled"):
        raise Cancelled
    built = build_transcript(cues, task["start"], task["end"])
    with JOBS_LOCK:
        # Cancel may have arrived while the last track was being read.
        if task.get("cancelled"):
            raise Cancelled
        task["segments"] = built["segments"]
        task["text"] = built["text"]
        task["words"] = built["words"]
        task["source"] = source
        task["language"] = language or task.get("language")
        task["auto"] = bool(is_auto)
        task["percent"] = 100.0
        task["status"] = "done"
        task["stage"] = "done"
        task["finishedAt"] = time.time()


def run_transcript(task: dict) -> None:
    """Worker for one transcript request."""
    try:
        entry = subtitle_tracks(task, task["url"])
        if task.get("cancelled"):
            raise Cancelled
        task["title"] = task.get("title") or entry.get("title")
        task["language"] = entry.get("language")
        task["languages"] = language_menu(entry)

        if not task.get("transcribe"):
            chosen = choose_track(entry, task.get("wantLang"))
            if chosen:
                lang, is_auto = chosen
                cues = fetch_captions(task, task["url"], entry, lang, is_auto)
                if cues:
                    finish_transcript(task, cues, "captions", lang, is_auto)
                    return
            # Either the site publishes nothing, or the track came back empty.
            has_tracks = bool(entry.get("manual") or entry.get("auto"))
            with JOBS_LOCK:
                if task.get("cancelled"):
                    raise Cancelled
                task["status"] = "empty"
                task["stage"] = "empty"
                task["error"] = (
                    "That track came back empty - try another language."
                    if has_tracks
                    else "This site publishes no captions for this video."
                )
                task["canTranscribe"] = whisper_available()
                task["finishedAt"] = time.time()
            return

        cues = transcribe_audio(task, task["url"], task["start"], task["end"])
        if not cues:
            raise RuntimeError("The audio was transcribed but nothing was said in it.")
        finish_transcript(task, cues, "whisper", task.get("language"), False)
    except Cancelled:
        with JOBS_LOCK:
            task["status"] = "cancelled"
            task["stage"] = "cancelled"
            task["finishedAt"] = time.time()
    except Exception as exc:  # noqa: BLE001 - the panel must show what went wrong
        with JOBS_LOCK:
            task["status"] = "error"
            task["stage"] = "error"
            task["error"] = str(exc) or exc.__class__.__name__
            task["canTranscribe"] = whisper_available() and not task.get("transcribe")
            task["finishedAt"] = time.time()
    finally:
        shutil.rmtree(task["dir"], ignore_errors=True)


def prune_transcripts() -> None:
    """Called with JOBS_LOCK held: forget transcripts nobody can still want."""
    cutoff = time.time() - TRANSCRIPT_TTL
    for key in [
        key for key, task in TRANSCRIPTS.items()
        if task.get("finishedAt") and task["finishedAt"] < cutoff
    ]:
        TRANSCRIPTS.pop(key, None)


def new_transcript(
    url: str, start: int, end: int | None, want_lang: str | None, transcribe: bool
) -> dict:
    task_id = uuid.uuid4().hex[:12]
    task = {
        "id": task_id,
        "url": url,
        "start": start,
        "end": end,
        "wantLang": (want_lang or "").strip() or None,
        "transcribe": transcribe,
        "status": "running",
        "stage": "reading",
        "percent": 0.0,
        "pid": None,
        "cancelled": False,
        "createdAt": time.time(),
        "dir": os.path.join(WORK_DIR, f"t-{task_id}"),
        "canTranscribe": whisper_available(),
    }
    os.makedirs(task["dir"], exist_ok=True)
    with JOBS_LOCK:
        prune_transcripts()
        TRANSCRIPTS[task_id] = task
    threading.Thread(target=run_transcript, args=(task,), daemon=True).start()
    return task


def write_unique(folder: str, name: str, body: str) -> str:
    """Write a new file, appending " (2)" rather than overwriting an old one."""
    stem, extension = os.path.splitext(name)
    with NAME_LOCK:
        counter = 1
        while True:
            target = os.path.join(
                folder, name if counter == 1 else f"{stem} ({counter}){extension}"
            )
            try:
                with open(target, "x", encoding="utf-8") as handle:
                    handle.write(body)
                return target
            except FileExistsError:
                counter += 1
                if counter > 999:
                    raise


def save_transcript(task: dict) -> str:
    if task.get("status") != "done" or not task.get("text"):
        raise ValueError("There is no transcript to save yet.")

    title = task.get("title") or "Transcript"
    stem = re.sub(r'[<>:"/\\|?*\x00-\x1f]', "-", title).strip(" .") or "Transcript"
    whole = task["start"] == 0 and task.get("end") is None
    label = (
        f"{format_label(task['start'])}-{format_label(task['end'])}"
        if task.get("end") is not None
        else f"{format_label(task['start'])}-end"
    )
    name = f"{stem}{'' if whole else f' [{label}]'} [transcript].txt"

    source = {
        "captions": "captions published by the site",
        "whisper": "speech to text (faster-whisper, local)",
    }.get(task.get("source") or "", task.get("source") or "")
    header = [
        title,
        task["url"],
        f"Range: {'whole video' if whole else label}",
        f"Language: {task.get('language') or 'unknown'}"
        + (" (auto-generated)" if task.get("auto") else ""),
        f"Source: {source}",
        f"Words: {task.get('words') or 0}",
        "",
    ]
    body = "\n".join(header) + "\n" + (task.get("text") or "") + "\n"
    task["file"] = write_unique(DOWNLOADS, name, body)
    return task["file"]


def transcript_payload(task: dict) -> dict:
    return {
        "id": task["id"],
        "status": task["status"],
        "stage": task["stage"],
        "percent": round(task.get("percent") or 0.0, 1),
        "title": task.get("title"),
        "url": task.get("url"),
        "start": task.get("start"),
        "end": task.get("end"),
        "language": task.get("language"),
        "auto": task.get("auto"),
        "source": task.get("source"),
        "words": task.get("words"),
        "text": task.get("text"),
        "segments": task.get("segments"),
        "languages": task.get("languages"),
        "canTranscribe": task.get("canTranscribe"),
        "error": task.get("error"),
        "file": task.get("file"),
    }


# --------------------------------------------------------------------------- #
# HTTP layer
# --------------------------------------------------------------------------- #

class Handler(BaseHTTPRequestHandler):
    server_version = f"ytclip/{VERSION}"
    protocol_version = "HTTP/1.1"
    # Every popup open leaves an idle keep-alive socket behind. Without a
    # timeout those pile up as blocked threads until the engine stops answering
    # new connections, which is why the popup looked dead while a download ran.
    timeout = 15

    def log_message(self, fmt: str, *args) -> None:
        pass

    # -- plumbing ---------------------------------------------------------- #

    def _is_extension_origin(self) -> bool:
        """
        Only the extension may drive the engine. Browsers always label the
        caller, so ordinary websites are refused. In dev mode the engine's own
        preview page (and file:// pages) are allowed too.
        """
        origin = self.headers.get("Origin")
        if origin is None:
            return True
        if origin.startswith("chrome-extension://"):
            return True
        if DEV_MODE and (origin == "null" or origin.startswith(f"http://{HOST}:")):
            return True
        return False

    def _send_json(self, status: int, payload: dict) -> None:
        body = json.dumps(payload).encode("utf-8")
        self.send_response(status)
        self.send_header("Content-Type", "application/json; charset=utf-8")
        self.send_header("Content-Length", str(len(body)))
        self.send_header("Cache-Control", "no-store")
        origin = self.headers.get("Origin")
        if origin and origin.startswith("chrome-extension://"):
            self.send_header("Access-Control-Allow-Origin", origin)
            self.send_header("Vary", "Origin")
        self.end_headers()
        self.wfile.write(body)

    def _read_json(self) -> dict:
        length = int(self.headers.get("Content-Length") or 0)
        if not length:
            return {}
        return json.loads(self.rfile.read(length).decode("utf-8"))

    def _serve_static(self, relative: str) -> None:
        """
        Dev-only: serve the extension folder so the popup can be previewed at
        http://127.0.0.1:8791/preview/ without loading it into Chrome.

        The harness is generated here rather than shipped as a file, because a
        file starting with "_" inside an extension folder makes Chrome refuse
        to load the extension at all.
        """
        relative = relative.split("?")[0]
        if relative in ("", "/"):
            body = PREVIEW_HARNESS.encode("utf-8")
            self.send_response(200)
            self.send_header("Content-Type", "text/html; charset=utf-8")
            self.send_header("Content-Length", str(len(body)))
            self.send_header("Cache-Control", "no-store")
            self.end_headers()
            self.wfile.write(body)
            return

        root = os.path.realpath(EXTENSION_DIR)
        target = os.path.realpath(os.path.join(root, relative))
        if not target.startswith(root + os.sep) or not os.path.isfile(target):
            self._send_json(404, {"error": "Not found."})
            return
        content_types = {
            ".html": "text/html; charset=utf-8",
            ".css": "text/css; charset=utf-8",
            ".js": "text/javascript; charset=utf-8",
            ".json": "application/json; charset=utf-8",
            ".png": "image/png",
        }
        try:
            with open(target, "rb") as handle:
                body = handle.read()
        except OSError:
            self._send_json(404, {"error": "Not found."})
            return
        extension = os.path.splitext(target)[1].lower()
        self.send_response(200)
        self.send_header("Content-Type", content_types.get(extension, "application/octet-stream"))
        self.send_header("Content-Length", str(len(body)))
        self.send_header("Cache-Control", "no-store")
        self.end_headers()
        self.wfile.write(body)

    def _job_payload(self, job: dict) -> dict:
        return {
            "id": job["id"],
            "status": job["status"],
            "stage": job["stage"],
            "percent": round(job.get("percent") or 0.0, 1),
            "speed": job.get("speed"),
            "eta": job.get("eta"),
            "label": job.get("label"),
            "title": job.get("title"),
            "quality": job.get("quality"),
            "url": job.get("url"),
            "videoLength": job.get("videoLength"),
            "estimate": job.get("estimate"),
            "bytes": job.get("bytes"),
            "fileName": job.get("fileName"),
            "file": job.get("file"),
            "error": job.get("error"),
            "note": job.get("note"),
            "createdAt": job.get("createdAt"),
            "log": job["log"][-25:],
        }

    # -- verbs ------------------------------------------------------------- #

    def do_OPTIONS(self) -> None:  # noqa: N802
        self.send_response(204)
        if self._is_extension_origin():
            origin = self.headers.get("Origin")
            if origin:
                self.send_header("Access-Control-Allow-Origin", origin)
            self.send_header("Access-Control-Allow-Methods", "GET, POST, OPTIONS")
            self.send_header("Access-Control-Allow-Headers", "Content-Type")
            self.send_header("Access-Control-Max-Age", "600")
        self.send_header("Content-Length", "0")
        self.end_headers()

    def do_GET(self) -> None:  # noqa: N802
        if not self._is_extension_origin():
            self._send_json(403, {"error": "Forbidden"})
            return

        if DEV_MODE and self.path.startswith("/preview/"):
            self._serve_static(self.path[len("/preview/"):])
            return

        if self.path == "/api/health":
            self._send_json(200, {
                "ok": True,
                "version": VERSION,
                "downloads": DOWNLOADS,
                "parallel": MAX_PARALLEL,
                # The popup only offers a control when the engine says it has
                # it, so an older engine can never show a button that 404s.
                "features": ["estimate", "pause", "transcript"],
                "whisper": whisper_available(),
                "ytdlp": shutil.which("yt-dlp"),
                "ffmpeg": shutil.which("ffmpeg"),
                "deno": shutil.which("deno"),
            })
            return

        if self.path == "/api/jobs":
            # Finished jobs linger for a quarter of an hour so a reopened popup
            # can still show what just landed, then they are dropped.
            cutoff = time.time() - 900
            with JOBS_LOCK:
                for job_id in [
                    key for key, job in JOBS.items()
                    if job.get("finishedAt")
                    and job["finishedAt"] < cutoff
                    and job.get("status") != "running"
                ]:
                    JOBS.pop(job_id, None)
                snapshot = sorted(
                    JOBS.values(), key=lambda item: item["createdAt"], reverse=True
                )
            self._send_json(200, {
                "jobs": [self._job_payload(job) for job in snapshot],
                "parallel": MAX_PARALLEL,
            })
            return

        match = re.fullmatch(r"/api/jobs/([0-9a-f]+)", self.path)
        if match:
            job = JOBS.get(match.group(1))
            if not job:
                self._send_json(404, {"error": "No such job."})
                return
            self._send_json(200, self._job_payload(job))
            return

        match = re.fullmatch(r"/api/transcripts/([0-9a-f]+)", self.path)
        if match:
            with JOBS_LOCK:
                task = TRANSCRIPTS.get(match.group(1))
                if not task:
                    self._send_json(404, {"error": "No such transcript."})
                    return
                payload = transcript_payload(task)
            self._send_json(200, payload)
            return

        self._send_json(404, {"error": "Not found."})

    def _read_range(self, payload: dict) -> dict:
        """
        Validate a url/start/end/quality request, for both endpoints.

        Rejecting nonsense times here means the form can show the message
        straight away, instead of creating a job that fails a second later.
        """
        url = sanitize_url((payload.get("url") or "").strip())
        if not re.match(r"^https?://", url):
            raise ValueError("That does not look like a video URL.")
        if not payload.get("start"):
            raise ValueError("A start time is required.")

        start = parse_time(payload["start"], "start")
        end_text = str(payload.get("end") or "").strip()
        end = None
        if end_text:
            end = parse_time(end_text, "end")
            if end <= start:
                raise ValueError(
                    f"End ({end_text}) must be after start ({payload['start']})."
                )

        try:
            height = int(payload.get("maxHeight") or 1080)
        except (TypeError, ValueError):
            height = 1080

        label = (
            f"{format_label(start)}-{format_label(end)}"
            if end is not None
            else f"{format_label(start)}-end"
        )
        return {
            "url": url,
            "start": start,
            "end": end,
            "label": label,
            "height": height,
            "audioOnly": bool(payload.get("audioOnly")),
        }

    def do_POST(self) -> None:  # noqa: N802
        if not self._is_extension_origin():
            self._send_json(403, {"error": "Forbidden"})
            return

        try:
            payload = self._read_json()
        except (ValueError, json.JSONDecodeError):
            self._send_json(400, {"error": "Malformed JSON body."})
            return

        if self.path in ("/api/jobs", "/api/estimate"):
            try:
                spec = self._read_range(payload)
            except ValueError as exc:
                self._send_json(400, {"error": str(exc)})
                return

        if self.path == "/api/estimate":
            # A throwaway record: the extraction only needs somewhere to park
            # its pid while it runs.
            probe = {"pid": None, "cancelled": False, "log": []}
            entry = video_info(probe, spec["url"], want_formats=True)
            if not entry:
                self._send_json(502, {"error": "Could not read that video."})
                return

            duration = entry.get("duration")
            end = spec["end"]
            note = None
            if duration and end is not None and end > duration:
                end = float(int(duration))
                note = f"The video ends at {format_label(int(duration))}, so the cut stops there."
            estimate = size_estimate(
                entry, spec["start"], end, spec["height"],
                spec["audioOnly"], probe_key(spec["url"]),
            )
            self._send_json(200, {
                "title": entry.get("title"),
                "duration": duration,
                "start": spec["start"],
                "end": end,
                "label": spec["label"],
                "estimate": estimate,
                "note": note,
            })
            return

        if self.path == "/api/jobs":
            url = spec["url"]
            start_value = spec["start"]
            end_value = spec["end"]
            height = spec["height"]
            audio_only = spec["audioOnly"]

            job_id = uuid.uuid4().hex[:12]
            job = {
                "id": job_id,
                "status": "running",
                "stage": "queued",
                "percent": 0.0,
                "log": [],
                "createdAt": time.time(),
                "cancelled": False,
                "paused": False,
                "run": 1,
                "url": url,
                "quality": "mp3" if audio_only else f"{height}p",
                "label": spec["label"],
                "startText": payload["start"],
                "span": (end_value - start_value) if end_value is not None else None,
            }
            # Resume replays the same slice, so the job keeps its own copy of the
            # request rather than trusting the form to still say the same thing.
            request = {
                "url": url,
                "start": str(payload["start"]),
                "end": str(payload.get("end") or "").strip() or None,
                "maxHeight": height,
                "audioOnly": audio_only,
                "forceKeyframes": bool(payload.get("forceKeyframes")),
            }
            job["request"] = request
            # If this video was already read (for an estimate, or by an earlier
            # slice), the size can be shown on the new row straight away.
            with CACHE_LOCK:
                cached = PROBE_CACHE.get(probe_key(url))
                cached = dict(cached) if cached and cached.get("formats") else None
            if cached:
                job["estimate"] = size_estimate(
                    cached, start_value, end_value, height,
                    audio_only, probe_key(url),
                )
            with JOBS_LOCK:
                JOBS[job_id] = job
            threading.Thread(
                target=run_job, args=(job_id, request, job["run"]), daemon=True
            ).start()
            self._send_json(202, self._job_payload(job))
            return

        match = re.fullmatch(r"/api/jobs/([0-9a-f]+)/(cancel|pause|resume)", self.path)
        if match:
            job = JOBS.get(match.group(1))
            if not job:
                self._send_json(404, {"error": "No such job."})
                return
            action = match.group(2)
            if action == "cancel":
                cancel_job(job)
            elif action == "pause":
                if not pause_job(job):
                    self._send_json(
                        409, {"error": "Only a running download can be paused."}
                    )
                    return
            else:
                if not resume_job(job):
                    self._send_json(
                        409, {"error": "Only a paused download can be resumed."}
                    )
                    return
            self._send_json(200, self._job_payload(job))
            return

        if self.path == "/api/transcripts":
            url = sanitize_url((payload.get("url") or "").strip())
            if not re.match(r"^https?://", url):
                self._send_json(400, {"error": "That does not look like a video URL."})
                return
            try:
                start = parse_time(payload.get("start") or "0", "start")
                end = None
                if str(payload.get("end") or "").strip():
                    end = parse_time(payload["end"], "end")
                    if end <= start:
                        raise ValueError("The end must be after the start.")
            except ValueError as exc:
                self._send_json(400, {"error": str(exc)})
                return
            task = new_transcript(
                url, start, end, payload.get("lang"), bool(payload.get("transcribe"))
            )
            self._send_json(202, transcript_payload(task))
            return

        match = re.fullmatch(r"/api/transcripts/([0-9a-f]+)/(cancel|save)", self.path)
        if match:
            with JOBS_LOCK:
                task = TRANSCRIPTS.get(match.group(1))
            if not task:
                self._send_json(404, {"error": "No such transcript."})
                return
            action = match.group(2)
            if action == "cancel":
                with JOBS_LOCK:
                    if task.get("status") == "running":
                        task["cancelled"] = True
                        task["status"] = "cancelled"
                        task["stage"] = "cancelled"
                        task["finishedAt"] = time.time()
                    pid = task.get("pid")
                kill_child(pid)
                self._send_json(200, transcript_payload(task))
                return
            try:
                file_path = save_transcript(task)
            except ValueError as exc:
                self._send_json(409, {"error": str(exc)})
                return
            except OSError as exc:
                self._send_json(500, {"error": f"Could not write the file: {exc}"})
                return
            self._send_json(200, {"ok": True, "file": file_path})
            return

        if self.path == "/api/reveal":
            try:
                reveal_in_explorer(payload.get("file") or "")
            except ValueError as exc:
                self._send_json(400, {"error": str(exc)})
                return
            self._send_json(200, {"ok": True})
            return

        self._send_json(404, {"error": "Not found."})


class Engine(ThreadingHTTPServer):
    """Threaded server that stays quiet when the popup closes a poll connection."""

    daemon_threads = True
    allow_reuse_address = True
    request_queue_size = 128

    def handle_error(self, request, client_address):
        error = sys.exc_info()[1]
        if isinstance(error, (ConnectionResetError, ConnectionAbortedError, BrokenPipeError)):
            return
        super().handle_error(request, client_address)


def stop_children() -> None:
    """Kill any download still running when the engine itself stops."""
    with JOBS_LOCK:
        pids = [job.get("pid") for job in JOBS.values() if job.get("pid")]
        pids += [task.get("pid") for task in TRANSCRIPTS.values() if task.get("pid")]
    for pid in pids:
        kill_child(pid)


def main() -> int:
    ensure_deno_on_path()
    load_probe_cache()

    missing = [tool for tool in ("yt-dlp", "ffmpeg") if not shutil.which(tool)]
    if missing:
        print(f"Missing required tool(s) on PATH: {', '.join(missing)}", file=sys.stderr)
        return 1

    os.makedirs(DOWNLOADS, exist_ok=True)
    os.makedirs(WORK_DIR, exist_ok=True)

    # Anything left in the scratch folder belongs to a previous run that ended
    # abruptly, so clear it. Then keep the folder out of sight in Explorer.
    for entry in os.listdir(WORK_DIR):
        shutil.rmtree(os.path.join(WORK_DIR, entry), ignore_errors=True)
    if os.name == "nt":
        try:
            import ctypes
            ctypes.windll.kernel32.SetFileAttributesW(WORK_DIR, 0x02)  # hidden
        except Exception:  # noqa: BLE001 - cosmetic only
            pass

    try:
        server = Engine((HOST, PORT), Handler)
    except OSError as exc:
        print(f"Could not listen on {HOST}:{PORT} - {exc}", file=sys.stderr)
        print("Is another copy of the server already running?", file=sys.stderr)
        return 1

    deno_note = "found" if shutil.which("deno") else "MISSING - some formats may be withheld"
    print(f"ytclip engine v{VERSION}")
    print(f"  listening : http://{HOST}:{PORT}")
    print(f"  saving to : {DOWNLOADS}")
    print(f"  deno      : {deno_note}")
    print("Press Ctrl+C to stop.")
    try:
        server.serve_forever()
    except KeyboardInterrupt:
        print("\nstopped.")
    finally:
        stop_children()
        server.server_close()
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
