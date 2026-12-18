# ytclip

Download **just a slice** of a video — say 4:00 to 7:00 — without pulling the
whole file first. Or grab a **transcript** of that stretch: the captions the
site publishes, and when there are none, speech to text of the audio. Works on
YouTube and anywhere else `yt-dlp` can read. Chrome popup on the front, your
existing `yt-dlp` + `ffmpeg` engine behind it.

```
Chrome popup  ──HTTP──▶  127.0.0.1:8791  ──▶  yt-dlp + ffmpeg  ──▶  ~/Downloads
   (UI)                  (Python server)        (the engine)
```

Chrome extensions cannot launch `.exe` files, so the popup only drives a small
local server. That server does the actual work, which is why cuts are fast and
server-side rather than "download 2 hours, then trim".

---

## Requirements

- Google Chrome (or another Chromium browser that can load unpacked MV3 extensions)
- Python 3.10 or newer
- [`yt-dlp`](https://github.com/yt-dlp/yt-dlp) and `ffmpeg` on your `PATH`
- Optional: [Deno](https://deno.com/) on `PATH` — `yt-dlp` uses it to solve YouTube's JavaScript challenge; without it YouTube may withhold some formats
- Optional, for videos with no captions: `faster-whisper` (speech-to-text fallback)

## One-time setup

Clone the repo and install the Python pieces:

```
git clone https://github.com/rhazzan/ytclip.git
cd ytclip
python -m pip install -r requirements.txt
```

`ffmpeg` is not a pip package — install it separately and reopen your terminal:

| Platform | Install |
| --- | --- |
| Windows | `winget install Gyan.FFmpeg` (Deno: `winget install --id DenoLand.Deno -e --source winget`) |
| macOS | `brew install ffmpeg deno` |
| Debian / Ubuntu | `sudo apt install ffmpeg` (Deno: see <https://deno.com/>) |

Speech to text is optional and only needed for the **Transcribe audio instead**
fallback: `python -m pip install faster-whisper`.

### 1. Start the engine

The launchers live in the repo root and find `server/ytclip_server.py` relative
to themselves, so the repo can be cloned anywhere:

- **Windows** (PowerShell or `cmd`): `.\start-engine.cmd`
- **macOS / Linux** (including Git Bash): `./start-engine` (or `bash start-engine`)

It prints a banner and stays running. Leave it open while you download.
Developed on Windows; the engine is plain Python and launchers for the other
platforms are included too.

> To have it start automatically at login on Windows: press `Win+R`, run
> `shell:startup`, and put a shortcut to `start-engine-silent.vbs` (in your
> clone) in that folder. It runs with no console window. On macOS/Linux, add
> `./start-engine` to your login item / startup method of choice.

### 2. Load the extension

1. Go to `chrome://extensions`
2. Turn on **Developer mode** (top right)
3. Click **Load unpacked**
4. Select the `extension` folder inside your clone (for example
   `ytclip\extension` on Windows or `ytclip/extension` on macOS/Linux)
5. Pin **ytclip** to the toolbar

Because it is loaded unpacked, it never goes to the Web Store and Chrome will
not ask you to pay, review, or publish anything. Chrome may show a "disable
developer mode extensions" notice on startup — dismiss it, or ignore it.

---

## Using it

Click the toolbar icon. If you are on a YouTube video, the URL is filled in for
you (and a `?t=` timestamp becomes the start time).

1. Paste or keep the **URL**
2. Set **From** and **To** - `240`, `4:00` or `1:02:03` all work. Once the
   video's length is known, the **Trim range** timeline appears underneath:
   drag its two handles (or click the bar, or use the arrow keys on a focused
   handle) to pick the slice visually; the From/To fields stay in sync
3. Pick a quality, optionally **Audio only** or **Exact cut**
4. The estimated size of the cut appears under the options
5. **Download slice**

The file lands in `Downloads` named like:

```
Some Video Title [4m00s-7m00s].mp4
```

**Show in folder** opens your file manager (Explorer on Windows, Finder on
macOS, `xdg-open` on Linux) with the file selected.

### Transcript

Click **Transcript** next to **Download slice**. It uses the same URL and
From/To range as a download and opens a panel under the form:

1. If the site publishes captions for the video, the panel fills with the text
   for your range, **no download involved**. It prefers the site's own
   subtitles and falls back to the automatic ones, using the video's own
   language first. If the video has captions in several languages a picker
   appears; switching it fetches that track.
2. If the site has no captions at all, the panel says so and offers
   **Transcribe audio instead**. That pulls only the audio of the range and
   reads it on your computer with `faster-whisper` — slower (a long video can
   take a few minutes), but it is what makes any site work, not just YouTube.

The result shows the language and where the text came from (published
captions, auto-generated captions, or transcribed locally), the word count, the
text itself, and three actions: **Copy text**, **Save .txt** (writes
`<title> [transcript].txt` into `Downloads`, with a `(2)` suffix rather than
overwriting) and **Show in folder**. **Cancel** stops a running fetch or
transcription; **Close** does the same and puts the panel away. Reopening the
popup brings the last transcript back, or shows it still running.

The caption fast path needs nothing extra. Speech to text is optional — enable
it once:

```
pip install faster-whisper
```

The first transcription downloads a small model (about 150 MB) into the
Hugging Face cache; after that it runs offline. Set `YTCLIP_WHISPER_MODEL` to
`tiny`, `base` (default), `small` or `medium` before starting the engine, and
`YTCLIP_WHISPER_DIR` to store models somewhere other than the default cache.

Speech to text checks the spoken language on a short sample before reading the
whole video, so an accent cannot be mistaken for a language it is not, then
decodes several windows at once. On a 4-core laptop `base` runs around ten
times faster than playback. `YTCLIP_WHISPER_THREADS` sets how many CPU threads
to use (default: every core) and `YTCLIP_WHISPER_BATCH` how many windows are
decoded together (default: 4; lower it if the computer feels busy).

### Options

| Option | What it does |
| --- | --- |
| **To** left empty | downloads from **From** to the end of the video; the length is known, so progress and ETA still work |
| **Audio only** | saves an `.mp3` of just that stretch |
| **Exact cut** | frame-exact cut; slower because it re-encodes |

### Behaviour worth knowing

- The engine checks the real video length first. If your start is past the end
  you get *"That video is only 10m35s long, so there is no '20:00' in it."*
  instead of an ffmpeg crash. An end past the video is trimmed automatically.
- **The size is shown before you download.** As soon as there is a URL and a
  range, the line under the options reads something like `≈ 11.3 MB · 1080p ·
  30s · estimated`. It comes from the same single check that reads the video
  length, so a fresh video takes a few seconds the first time and nothing after
  that. The last word says where the number came from: **estimated** is the
  site's own per-format size divided by the video length, while **from your last
  clip** is a rate learned from a slice you actually downloaded of this video at
  this quality — more accurate, because a 30-second stretch can be much heavier
  or lighter than the video's average. Either way it is an average, so a quiet
  still shot can land well under it and a fast pan well over. Close enough to
  decide whether to wait.
- **Up to 3 slices download at once.** Start as many as you like; the rest sit
  as *queued* and start on their own. Every slice is its own row showing its
  title, range, speed, percentage and ETA, so you can see exactly which one is
  downloading.
- **Cancel works at any stage** — queued, checking length, downloading or
  cutting. The row flips to *stopped* immediately and any partial file is
  cleaned up. Closing the popup does not cancel anything; reopen it and the
  list is still there.
- **Pause instead of cancel.** **Pause** stops the transfer immediately and
  keeps the row, so a long slice can be put aside without losing its URL, range
  and quality. The row freezes at the percentage it reached, and **Resume**
  starts the same slice again — from the beginning, because the half-written
  file has no finished container to continue from. A paused job never starts on
  its own and is never swept away by **Clear finished**; it sits there until you
  resume or cancel it, even across popup reopens. Paused jobs live in memory, so
  restarting the engine forgets them (the partial file is discarded either way).
- **Transcripts do not occupy download slots** and never touch files in
  `Downloads` unless you press **Save .txt**. The caption list is read in one
  extraction per video and remembered for six hours, so trying another
  language or the same range again is quick. A cue counts as inside the range
  when its middle is, so a caption straddling the cut is not counted twice.
  Speech to text runs one job at a time on the CPU; a second transcription
  waits its turn and can still be cancelled while it waits. It reads a short
  sample to confirm the spoken language first, then batches the rest, so a
  long talk takes a couple of minutes of decoding rather than tens of minutes.
- Downloading the same video and range twice is fine — the second file gets a
  `(2)` suffix instead of overwriting the first.
- Slices of the same video share one length check, so only the first one waits
  for it. The answer is remembered for six hours in
  `%LOCALAPPDATA%\ytclip\probe-cache.json` on Windows
  (`~/Library/Caches/ytclip/probe-cache.json` on macOS,
  `~/.cache/ytclip/probe-cache.json` on Linux), so reopening the popup or
  restarting the engine does not pay that ten-second check again.
- Progress comes from ffmpeg as it pulls the section, so the percentage is real
  download progress. A slice from deep inside a long video downloads only that
  stretch, but it streams it from the source at whatever speed YouTube gives
  you — a 2-minute 1080p slice is roughly 130 MB, so on a slow line expect a
  couple of minutes. Speed and ETA are shown on the row.
- **A dropped connection is reopened, not waited on.** Each slice is one long
  HTTP read, and by default ffmpeg sits on a dead socket forever — the row then
  shows a stuck percentage while the line is idle. Slices now run with
  `-reconnect 1 -reconnect_streamed 1 -reconnect_on_network_error 1
  -rw_timeout 20s`, and a watchdog closes any transfer that stops moving for 90
  seconds with *"the connection stopped sending data"* instead of pretending to
  work. If you see that message, start the slice again — the line is fine, the
  source dropped the stream.
- Leaving `?t=` in the URL does not change anything; the times come from the
  From/To fields.

### Looking at the popup without loading it

```
cd ytclip/server
$env:YTCLIP_DEV = "1"        # Windows PowerShell
python ytclip_server.py
```

In bash the same is `YTCLIP_DEV=1 python ytclip_server.py`.

Then open <http://127.0.0.1:8791/preview/> — the real popup markup, styles and
script, running against the real engine. Handy for tweaking the UI. Start the
engine normally (`start-engine.cmd` on Windows, `./start-engine` on macOS/Linux)
for everyday use; dev mode also accepts same-machine browser origins for that
preview page.

---

## Troubleshooting

**Popup says "Engine not running"**
The server is not up. Run `start-engine.cmd` (Windows) or `./start-engine`
(macOS/Linux). Check nothing else holds port 8791.

**The popup opens but looks empty or does not react**
It should paint the last list it saw straight away and then refresh. If it is
stuck: click **Recheck** in the header, or stop the engine and run the launcher
(`start-engine.cmd` or `./start-engine`) again. A slice that is downloading does
not block the popup — the engine answers the popup in milliseconds even with
several downloads running.

**A download sits at 0% and looks frozen**
Fixed for ranges that run to the end of the video ("To" left empty): the row now
reports real percent, speed and ETA. If a row still does not move, check whether
it says *Waiting for a free slot* (three other slices are already downloading)
or *Checking video length* (the first read of a fresh video takes a few seconds).
A running job always has a **Cancel** button; cancelling and starting it again is
safe and does not need an engine restart. Remember that a long range is a big
file: use the estimate line and the ETA to judge it.

**No Pause button on a row**
Pause needs the current engine; an engine started before this feature was added
does not advertise it, so the button stays hidden. Restart the engine
(`start-engine.cmd` or `./start-engine`) when nothing is downloading —
restarting stops whatever is in flight.

**No Transcript button in the popup**
Transcripts need the current engine; an older one does not advertise the
feature, so the button stays hidden. Restart the engine (`start-engine.cmd` or
`./start-engine`) when nothing is downloading, then reopen the popup.

**"This site publishes no captions for this video"**
The video has no subtitles, neither published nor automatic. Use **Transcribe
audio instead** to read the audio locally. If that button is missing,
`faster-whisper` is not installed in the Python the engine runs on:
`pip install faster-whisper`, then restart the engine.

**Transcription is slow, or the first run stalls before starting**
Speech to text runs on the CPU, one job at a time. `base` (the default) is
several times faster than playback on a 4-core machine; set
`YTCLIP_WHISPER_MODEL=tiny` before starting the engine for more speed, `small`
for better accuracy. `YTCLIP_WHISPER_THREADS` and `YTCLIP_WHISPER_BATCH` tune
the CPU use if the machine feels busy. The very first transcription downloads
the model (about 150 MB), so it needs an internet connection once; if that
download fails the panel says so. If another transcription is already running,
a new one waits for it to finish. The progress bar says whether it is still
downloading the audio or already decoding it. Cancel and transcribe a shorter
range if you only need part of it.

**The first transcript takes a while before the text appears**
Reading a video's list of captions is one extraction, just like the size
estimate; on a slow connection that can take tens of seconds for a video that
was not checked recently. It is remembered for six hours after that.

**Resuming starts the slice from 0% again**
Expected. ffmpeg writes the cut straight to the output file and only finishes
the file's container at the end, so a partial file cannot be picked up where it
stopped. The saved bytes are discarded; the range, quality and title are kept.

**A 2-minute slice takes minutes, not seconds**
The cut is only that stretch, but it still has to be pulled from the source at
whatever speed the source gives you. A 2-minute 1080p slice is around 130 MB;
at 500 KiB/s that is a few minutes. Watch the speed and ETA on the row — they
are measured, not guessed. Lower the quality for a much faster download.

**The row sits at one percentage and the network looks idle**
That used to be a dead connection ffmpeg refused to give up on. It now reopens
dropped streams and, failing that, stops after 90 seconds of no movement and
tells you so. If you still see a frozen row, cancel it and start the slice
again; check the engine window for the `watchdog:` line.

**"That video is only 16s long"**
You asked for a range the video does not have. Shorts are often under a minute.

**`-t value must be non-negative`** *(should no longer appear)*
Always meant "range does not fit inside the video". The length check now
catches this before the download starts.

**Formats look limited / "no JS runtime" in the header**
Deno is missing from PATH. On Windows the server looks in the winget package
folder automatically; on any platform install Deno
(`winget install --id DenoLand.Deno -e --source winget`, `brew install deno`,
or <https://deno.com/>) and restart the engine.

**YouTube breaks something**
Update the engine — that is usually the whole fix:

```
pip install -U yt-dlp
```

**Port already in use**
Set `YTCLIP_PORT=8792` in the environment before starting (same syntax as
below), and change `host_permissions` in `extension/manifest.json` plus `API`
in `extension/popup.js` to match.

**Too many downloads at once / want more**
Set `YTCLIP_PARALLEL=5` in the environment before starting the engine
(`$env:YTCLIP_PARALLEL = "5"` in PowerShell, `YTCLIP_PARALLEL=5` in bash);
default 3. Higher values compete for bandwidth, so more is not automatically
faster.

---

## Files

```
ytclip/
  server/ytclip_server.py      the engine (stdlib only; speech to text optional)
  extension/                   load this folder as the unpacked Chrome extension
  start-engine.cmd             starts the engine (Windows cmd / PowerShell)
  start-engine                 starts the engine (macOS / Linux / Git Bash)
  start-engine-silent.vbs      hidden Windows autostart launcher
  requirements.txt             pip requirements (yt-dlp; faster-whisper optional)
  tools/make_icons.py          regenerates the icons
  tools/test_lifecycle.py      one slice end to end
  tools/test_cancel.py         cancel at queued / probing / downloading
  tools/test_parallel.py       three slices at once
  tools/test_probe_cache.py    second slice skips the length check
  tools/test_estimate.py       size estimate at several qualities and ranges
  tools/test_open_ended.py     "from here to the end" reports percent and ETA
  tools/test_pause.py          pause stops it, resume finishes the same slice
  tools/test_stall.py          a frozen stream is closed instead of hanging
  tools/test_transcript.py     captions, languages, range, whisper, save, cancel
  tools/test_popup_responsive.py  popup stays instant during a download
  tools/test_pipe_title.py     1080p slice of a video whose title has "|"
```

The `tools/` scripts talk to a running engine (on port 8791 by default) and
print what they saw:

```
python tools/test_lifecycle.py
```

Set `YTCLIP_TEST_BASE=http://127.0.0.1:<port>` for the scripts that support it
if your engine listens somewhere else.

---

## Security notes

- The server binds to `127.0.0.1` only, so it is not reachable from your network.
- It accepts requests only when `Origin` is absent or starts with
  `chrome-extension://`, so ordinary websites cannot drive it.
- `/api/reveal` only opens files that really exist inside `~/Downloads`.
- Nothing is uploaded anywhere. Network traffic is `yt-dlp` fetching the media
  or captions from the source site, plus — only if you use speech to text and
  the model is not cached yet — one model download from Hugging Face.
  Transcription itself runs on your computer; the audio is never sent anywhere.
