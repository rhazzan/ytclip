#!/usr/bin/env python3
"""Exercise Cancel at all three stages, plus parallel behaviour.

Run against a live engine:  python test_cancel.py
"""

import json
import os
import time
import urllib.error
import urllib.request

BASE = os.environ.get("YTCLIP_TEST_BASE", "http://127.0.0.1:8791")
URL = "https://www.youtube.com/watch?v=aqz-KE-bpKQ"
# A different video, so the shared length-check cache cannot answer it for us
# and the probing stage really happens.
PROBE_URL = "https://www.youtube.com/watch?v=BaW_jenozKc"
DOWNLOADS = os.path.join(os.path.expanduser("~"), "Downloads")


def call(path, payload=None, timeout=10):
    data = None if payload is None else json.dumps(payload).encode()
    request = urllib.request.Request(
        BASE + path,
        data=data,
        headers={"Content-Type": "application/json"} if data else {},
        method="POST" if data is not None else "GET",
    )
    try:
        with urllib.request.urlopen(request, timeout=timeout) as response:
            return json.loads(response.read().decode())
    except urllib.error.HTTPError as error:
        return {"httpError": error.code, "body": error.read().decode()}


def create(start, end, height=1080, url=URL):
    job = call("/api/jobs", {"url": url, "start": start, "end": end, "maxHeight": height})
    assert "id" in job, job
    return job["id"]


def fetch(job_id):
    return call(f"/api/jobs/{job_id}")


def wait_for(job_id, field, value, limit=60):
    deadline = time.time() + limit
    while time.time() < deadline:
        job = fetch(job_id)
        if job.get(field) == value:
            return job
        time.sleep(0.2)
    return fetch(job_id)


def leftover_work_dirs():
    work = os.path.join(DOWNLOADS, ".ytclip")
    try:
        return [name for name in os.listdir(work)]
    except OSError:
        return []


def leftovers():
    parts = [n for n in os.listdir(DOWNLOADS) if n.endswith(".part") or n.endswith(".ytdl")]
    return parts


def main():
    print("parallel limit:", call("/api/health").get("parallel"))

    a = create("0:00", "1:30")
    b = create("2:00", "3:30")
    c = create("4:00", "5:30")
    print(f"A={a} B={b} C={c}")

    time.sleep(1.5)

    print("\n1. cancel a QUEUED job")
    call(f"/api/jobs/{c}/cancel", {})
    job = fetch(c)
    print("   C ->", job.get("status"), job.get("stage"))

    print("\n2. cancel a DOWNLOADING job")
    job = wait_for(a, "stage", "downloading")
    print("   A before ->", job.get("stage"), f"{job.get('percent')}%")
    call(f"/api/jobs/{a}/cancel", {})
    time.sleep(3)
    job = fetch(a)
    print("   A after  ->", job.get("status"), job.get("stage"), "file:", job.get("file"))
    print("   C still  ->", fetch(c).get("status"))

    print("\n3. cancel a PROBING job")
    d = create("0:00", "0:05", height=360, url=PROBE_URL)
    job = wait_for(d, "stage", "probing", limit=90)
    print("   D reached ->", job.get("status"), job.get("stage"))
    if job.get("status") == "running" and job.get("stage") == "probing":
        call(f"/api/jobs/{d}/cancel", {})
        time.sleep(3)
    else:
        print("   SKIPPED - length check was answered before we could cancel")
    job = fetch(d)
    print("   D after  ->", job.get("status"), job.get("stage"))

    print("\n4. after everything")
    jobs = call("/api/jobs")["jobs"]
    for job in jobs:
        print(f"   {job['id'][:6]} {job['status']:<10} {job['label']}")
    print("   work dirs left:", leftover_work_dirs() or "none")
    print("   .part/.ytdl left:", leftovers() or "none")


if __name__ == "__main__":
    main()
