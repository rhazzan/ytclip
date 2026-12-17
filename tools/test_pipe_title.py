#!/usr/bin/env python3
"""A 1080p section of a video whose title contains "|" - the case that failed.

Checks that progress actually moves and that the finished file is found and
moved into Downloads.
"""

import json
import os
import sys
import time
import urllib.request

# Windows consoles are cp1252 by default; the whole point of this test is a
# title containing "|", which cannot be printed in that code page.
sys.stdout.reconfigure(encoding="utf-8", errors="replace")

BASE = os.environ.get("YTCLIP_TEST_BASE", "http://127.0.0.1:8791")
URL = "https://www.youtube.com/watch?v=cN7T03X-_SQ"
DOWNLOADS = os.path.join(os.path.expanduser("~"), "Downloads")


def call(path, payload=None, timeout=30):
    data = None if payload is None else json.dumps(payload).encode()
    request = urllib.request.Request(
        BASE + path,
        data=data,
        headers={"Content-Type": "application/json"} if data else {},
        method="POST" if data is not None else "GET",
    )
    with urllib.request.urlopen(request, timeout=timeout) as response:
        return json.loads(response.read().decode())


def main():
    started = time.time()
    job = call("/api/jobs", {
        "url": URL, "start": "37:00", "end": "37:10", "maxHeight": 1080,
    })
    job_id = job["id"]
    print("job:", job_id, job.get("quality"))

    percents = []
    speeds = set()
    stages = []
    while time.time() - started < 300:
        job = call(f"/api/jobs/{job_id}")
        percents.append(job.get("percent") or 0.0)
        if job.get("speed"):
            speeds.add(job["speed"])
        if not stages or stages[-1] != job["stage"]:
            stages.append(job["stage"])
        if job["status"] != "running":
            break
        time.sleep(0.4)

    print("stages:", " -> ".join(stages))
    print("max percent seen:", max(percents))
    print("speed samples:", sorted(speeds)[:5])
    print("status:", job["status"])
    print("title:", job.get("title"))
    print("file:", job.get("file"))
    print("exists:", bool(job.get("file")) and os.path.exists(job["file"]))
    print("error:", job.get("error"))
    print("left in scratch:", os.listdir(os.path.join(DOWNLOADS, ".ytclip")) or "none")


if __name__ == "__main__":
    main()
