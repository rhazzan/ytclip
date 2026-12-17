#!/usr/bin/env python3
"""One real job start to finish, with per-stage timings.

Run against a live engine:  python test_lifecycle.py
"""

import json
import os
import time
import urllib.error
import urllib.request

BASE = os.environ.get("YTCLIP_TEST_BASE", "http://127.0.0.1:8791")
URL = "https://www.youtube.com/watch?v=aqz-KE-bpKQ"
DOWNLOADS = os.path.join(os.path.expanduser("~"), "Downloads")


def call(path, payload=None, timeout=15):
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
    job = call(
        "/api/jobs",
        {"url": URL, "start": "0:10", "end": "0:13", "maxHeight": 360},
    )
    job_id = job["id"]
    print("job:", job_id, job.get("quality"))

    last = None
    timeline = []
    while time.time() - started < 240:
        job = call(f"/api/jobs/{job_id}")
        stage = (job.get("stage"), job.get("status"))
        if stage != last:
            timeline.append((round(time.time() - started, 1), stage[1], stage[0], job.get("percent")))
            last = stage
        if job.get("status") != "running":
            break
        time.sleep(0.3)

    for at, status, stage, percent in timeline:
        print(f"  {at:>6}s  {status:<9} {stage:<12} {percent:.0f}%")

    print("title:", job.get("title"))
    print("label:", job.get("label"))
    print("quality:", job.get("quality"))
    print("file exists:", bool(job.get("file")) and os.path.exists(job["file"]))
    if job.get("file"):
        print("file:", job["file"])
        print("bytes:", os.path.getsize(job["file"]))
    print("error:", job.get("error"))


if __name__ == "__main__":
    main()
