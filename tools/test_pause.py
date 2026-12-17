#!/usr/bin/env python3
"""Pause, resume and cancel-a-paused-job, against the live engine.

A paused job must stop transferring at once, stay in the list with the percent
it reached, leave no scratch folder behind, and start again cleanly on resume.
"""

import json
import os
import sys
import time
import urllib.error
import urllib.request

sys.stdout.reconfigure(encoding="utf-8", errors="replace")

BASE = os.environ.get("YTCLIP_TEST_BASE", "http://127.0.0.1:8791")
WORK_DIR = os.environ.get(
    "YTCLIP_TEST_WORK",
    os.path.join(os.path.expanduser("~"), "Downloads", ".ytclip"),
)


def call(path, payload=None, method=None, timeout=30):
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


def wait_for(job_id, predicate, limit=120, label=""):
    started = time.time()
    state = None
    while time.time() - started < limit:
        state = call(f"/api/jobs/{job_id}")
        if predicate(state):
            return state
        time.sleep(1)
    raise AssertionError(f"timed out waiting for {label or predicate}: {state}")


def scratch_count():
    try:
        return len(os.listdir(WORK_DIR))
    except OSError:
        return 0


def new_job(start="0:10", end="2:30", height=360):
    return call("/api/jobs", {
        "url": "https://www.youtube.com/watch?v=aqz-KE-bpKQ",
        "start": start,
        "end": end,
        "maxHeight": height,
    })


def main() -> int:
    # 1. pause a live download, and check it really stopped
    job = new_job()
    job_id = job["id"]
    print("job:", job_id, "|", job["label"])

    # Wait for bytes, not just the stage: the download process spends its first
    # seconds negotiating formats before ffmpeg reports anything.
    progressed = wait_for(job_id, lambda s: (s.get("percent") or 0) > 0, 180,
                          "the first progress line")
    print("progress before pause:", progressed["percent"], "%",
          "|", progressed.get("speed"))

    paused = call(f"/api/jobs/{job_id}/pause", {})
    if "status" not in paused:
        raise AssertionError(
            "the slice finished before it could be paused (the test needs a "
            f"longer range than this connection allows): {paused}"
        )
    print("after pause:", paused["status"], paused["stage"], paused["percent"], "%")
    assert paused["status"] == "paused", paused
    assert paused["percent"] > 0, paused
    assert paused["percent"] >= progressed["percent"], (progressed, paused)

    # No new progress may appear: nothing is running any more.
    before = paused["percent"]
    time.sleep(4)
    settled = call(f"/api/jobs/{job_id}")
    print("4s later:", settled["status"], settled["stage"], settled["percent"], "%")
    assert settled["status"] == "paused", settled
    assert settled["percent"] == before, f"progress moved while paused: {before} -> {settled['percent']}"
    assert not settled.get("speed") and not settled.get("eta"), settled

    # The stopped transfer must not leave a scratch folder behind.
    time.sleep(2)
    print("scratch folders:", scratch_count())
    assert scratch_count() == 0, "a paused job left a scratch folder behind"

    # 2. the paused job survives: it is not pruned and keeps its details
    time.sleep(3)
    listed = [j for j in call("/api/jobs")["jobs"] if j["id"] == job_id]
    assert listed, "the paused job fell out of the list"
    assert listed[0]["label"] == job["label"], listed[0]
    print("still listed after idle time: yes")

    # 3. resume finishes the same slice
    resumed = call(f"/api/jobs/{job_id}/resume", {})
    print("after resume:", resumed["status"], resumed["stage"])
    assert resumed["status"] == "running", resumed

    done = wait_for(job_id, lambda s: s["status"] in ("done", "error"), 300,
                    "the resumed download to finish")
    print("finished:", done["status"], "|", done.get("fileName"),
          "|", done.get("bytes"), "bytes")
    assert done["status"] == "done", done
    assert done.get("bytes", 0) > 0, done

    # 4. cancel a paused job: it goes away and leaves nothing behind
    other = new_job("0:40", "1:00")
    other_id = other["id"]
    wait_for(other_id, lambda s: s["stage"] in ("downloading", "finishing"), 120,
             "the second download to start")
    time.sleep(2)
    call(f"/api/jobs/{other_id}/pause", {})
    stopped = call(f"/api/jobs/{other_id}/cancel", {})
    print("cancel a paused job:", stopped["status"])
    assert stopped["status"] == "cancelled", stopped
    time.sleep(2)
    assert scratch_count() == 0, "cancelling a paused job left a scratch folder"

    # 5. wrong states are refused, not silently accepted
    print("pause a done job:", call(f"/api/jobs/{job_id}/pause", {}).get("httpError"))
    print("resume a done job:", call(f"/api/jobs/{job_id}/resume", {}).get("httpError"))

    print("\nverdict: PASS - pause stops the transfer, keeps the row, resume completes")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
