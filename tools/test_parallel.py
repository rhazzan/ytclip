#!/usr/bin/env python3
"""Three slices of one video at once: does the probe get reused?

Run against a live engine:  python test_parallel.py
"""

import json
import os
import time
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
    print("parallel:", call("/api/health")["parallel"])
    started = time.time()
    jobs = [
        call("/api/jobs", {"url": URL, "start": s, "end": e, "maxHeight": 360})["id"]
        for s, e in (("0:10", "0:13"), ("0:20", "0:23"), ("0:30", "0:33"))
    ]
    print("jobs:", jobs)

    first_stage = {job_id: None for job_id in jobs}
    probe_seen = {}
    peak = 0
    while time.time() - started < 240:
        snap = call("/api/jobs")["jobs"]
        live = [j for j in snap if j["id"] in jobs]
        down = sum(1 for j in live if j["stage"] == "downloading")
        peak = max(peak, down)
        for job in live:
            stage = job["stage"]
            if first_stage[job["id"]] is None:
                first_stage[job["id"]] = (round(time.time() - started, 1), stage)
            if stage == "downloading" and job["id"] not in probe_seen:
                probe_seen[job["id"]] = round(time.time() - started, 1)
        if all(j["status"] != "running" for j in live):
            break
        time.sleep(0.25)

    for job in sorted(call("/api/jobs")["jobs"], key=lambda j: j["createdAt"]):
        if job["id"] not in jobs:
            continue
        at, stage = first_stage[job["id"]] or (None, None)
        print(
            f"  {job['id'][:6]} first={stage:<12} reached-download={probe_seen.get(job['id'])}"
            f"  {job['status']:<8} {job['label']}  {os.path.basename(job.get('file') or '')}"
        )
    print("peak simultaneous downloads:", peak)
    print("left in Downloads/.ytclip:", os.listdir(os.path.join(DOWNLOADS, ".ytclip")) or "none")


if __name__ == "__main__":
    main()
