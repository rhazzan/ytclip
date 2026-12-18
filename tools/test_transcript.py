#!/usr/bin/env python3
"""Caption transcripts, speech-to-text fallback, cancel and save.

Captions come from whatever the site publishes, on any site yt-dlp can read;
when there are none, the audio is transcribed locally. Both paths return text
for the requested range, and a finished transcript can be saved as a .txt.
"""

import json
import os
import sys
import time
import urllib.error
import urllib.request

sys.stdout.reconfigure(encoding="utf-8", errors="replace")

BASE = os.environ.get("YTCLIP_TEST_BASE", "http://127.0.0.1:8791")
DOWNLOADS = os.environ.get(
    "YTCLIP_TEST_DOWNLOADS", os.path.join(os.path.expanduser("~"), "Downloads")
)
WORK_DIR = os.environ.get(
    "YTCLIP_TEST_WORK", os.path.join(DOWNLOADS, ".ytclip")
)

# A 19 s YouTube video with real manual subtitles in English and German.
ZOO = "https://www.youtube.com/watch?v=jNQXAC9IVRw"
# A direct audio URL on another site: no captions at all, only speech.
SPEECH = "https://archive.org/download/Theodore_Roosevelt_Speech/TheodoreRooseveltSpeech.mp3"


def call(path, payload=None, method=None, timeout=60):
    body = json.dumps(payload).encode() if payload is not None else None
    request = urllib.request.Request(
        BASE + path, data=body,
        headers={"Content-Type": "application/json"} if body else {},
        method=method or ("POST" if body is not None else "GET"),
    )
    try:
        with urllib.request.urlopen(request, timeout=timeout) as response:
            return json.loads(response.read().decode())
    except urllib.error.HTTPError as error:
        return {"httpError": error.code, "body": error.read().decode()[:200]}


def wait_transcript(task_id, predicate, limit=300, label=""):
    started = time.time()
    state = None
    while time.time() - started < limit:
        state = call(f"/api/transcripts/{task_id}")
        if predicate(state):
            return state
        time.sleep(0.7)
    raise AssertionError(f"timed out waiting for {label or predicate}: {state}")


def finished(state):
    return state.get("status") != "running"


def scratch_count():
    try:
        return len(os.listdir(WORK_DIR))
    except OSError:
        return 0


def main() -> int:
    # 0. the engine advertises the feature
    health = call("/api/health")
    assert "transcript" in health.get("features", []), health
    print("health features:", health["features"], "| whisper:", health.get("whisper"))

    # 1. bad input is refused cleanly
    bad_url = call("/api/transcripts", {"url": "not a url"})
    assert bad_url.get("httpError") == 400, bad_url
    bad_range = call("/api/transcripts", {"url": ZOO, "start": "0:30", "end": "0:10"})
    assert bad_range.get("httpError") == 400, bad_range
    missing = call("/api/transcripts/000000000000")
    assert missing.get("httpError") == 404, missing
    print("bad url / bad range / unknown id -> 400, 400, 404")

    # 2. the site's own captions, whole video: manual English is preferred
    started = time.time()
    created = call("/api/transcripts", {"url": ZOO})
    assert created.get("id"), created
    print("created:", created["id"], created["status"], created["stage"])
    done = wait_transcript(created["id"], finished, 300, "the captions transcript")
    print("captions:", done["status"], "|", done["language"],
          "| auto:", done["auto"], "| words:", done["words"], "| %.1fs" % (time.time() - started))
    assert done["status"] == "done", done
    assert done["source"] == "captions", done
    assert done["language"] == "en" and done["auto"] is False, done
    assert "in front of the elephants" in (done["text"] or ""), done["text"]
    assert done["words"] and done["words"] > 20, done["words"]
    assert done["segments"], done
    codes = [entry["code"] for entry in done["languages"]]
    assert "en" in codes and "de" in codes, codes
    print("languages offered:", len(codes), "| first:", codes[:4])

    # 3. another language, and the From/To filter on the same cached video
    other = call("/api/transcripts", {"url": ZOO, "lang": "de"})
    german = wait_transcript(other["id"], finished, 120, "the German track")
    assert german["status"] == "done" and german["language"] == "de", german
    assert "Elefanten" in (german["text"] or ""), german["text"]
    print("german track:", german["words"], "words |", german["text"][:60])

    ranged = call("/api/transcripts", {"url": ZOO, "lang": "en", "start": "0:05", "end": "0:12"})
    part = wait_transcript(ranged["id"], finished, 120, "the ranged transcript")
    assert part["status"] == "done", part
    starts = [seg["start"] for seg in part["segments"]]
    ends = [seg["end"] for seg in part["segments"]]
    print("range 5-12s:", part["words"], "words | segments", starts, "->", ends)
    assert part["words"] < done["words"], (part["words"], done["words"])
    assert min(starts) >= 5 and max(ends) <= 12, part["segments"]
    assert "All right" not in (part["text"] or ""), part["text"]

    # 4. a site with no captions: reported plainly, then transcribed on request
    silent = call("/api/transcripts", {"url": SPEECH, "start": "0:00", "end": "0:20"})
    empty = wait_transcript(silent["id"], finished, 300, "the no-captions probe")
    print("no captions:", empty["status"], "|", empty.get("error"))
    assert empty["status"] == "empty", empty
    assert empty["canTranscribe"] is True, empty
    assert "no captions" in (empty.get("error") or "").lower(), empty
    refused = call(f"/api/transcripts/{empty['id']}/save", {})
    assert refused.get("httpError") == 409, refused

    started = time.time()
    spoken = call("/api/transcripts", {
        "url": SPEECH, "start": "0:00", "end": "0:20", "transcribe": True,
    })
    voice = wait_transcript(spoken["id"], finished, 600, "the speech-to-text transcript")
    print("whisper:", voice["status"], "|", voice["source"], "| lang:", voice["language"],
          "| words:", voice["words"], "| %.1fs" % (time.time() - started))
    if voice["status"] != "done" and "faster-whisper" in (voice.get("error") or ""):
        print("SKIP whisper assertions: faster-whisper is not installed on this machine")
    else:
        assert voice["status"] == "done", voice
        assert voice["source"] == "whisper", voice
        assert voice["language"] == "en", voice
        assert voice["words"] and voice["words"] > 5, voice["words"]
        assert voice["segments"], voice
        assert max(seg["end"] for seg in voice["segments"]) <= 20.5, voice["segments"]
        print("whisper text:", (voice["text"] or "")[:90].replace("\n", " "))

    # 5. saving writes a readable .txt and never overwrites an older one
    saved = call(f"/api/transcripts/{created['id']}/save", {})
    assert saved.get("ok") and saved.get("file"), saved
    path = saved["file"]
    with open(path, encoding="utf-8") as handle:
        body = handle.read()
    print("saved:", os.path.basename(path), "|", len(body), "chars")
    assert os.path.dirname(os.path.abspath(path)) == os.path.abspath(DOWNLOADS), path
    assert body.startswith("Me at the zoo\n"), body[:80]
    assert ZOO in body and "in front of the elephants" in body, body[:200]
    assert "Range: whole video" in body, body[:400]
    assert "Language: en" in body, body[:400]

    again = call(f"/api/transcripts/{created['id']}/save", {})
    second = again.get("file") or ""
    print("second save:", os.path.basename(second))
    assert second and second != path and second.endswith(".txt"), again
    assert os.path.exists(second), second
    for leftover in (path, second):
        try:
            os.remove(leftover)
            print("cleaned up:", os.path.basename(leftover))
        except OSError as exc:
            print("could not remove", leftover, exc)

    # 6. cancel a running transcript: stops at once, leaves nothing behind
    long_task = call("/api/transcripts", {
        "url": SPEECH, "start": "0:00", "end": "0:30", "transcribe": True,
    })
    wait_transcript(long_task["id"], lambda s: s["stage"] == "audio", 120, "audio stage")
    stopped = call(f"/api/transcripts/{long_task['id']}/cancel", {})
    print("cancel during audio:", stopped["status"], stopped["stage"])
    assert stopped["status"] == "cancelled", stopped
    time.sleep(2.5)
    after = call(f"/api/transcripts/{long_task['id']}")
    assert after["status"] == "cancelled", after
    remaining = scratch_count()
    print("scratch folders after cancel:", remaining)
    assert remaining == 0, "cancel left a scratch folder behind"

    print("\nverdict: PASS - captions, language choice, range filter, whisper fallback, save and cancel")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
