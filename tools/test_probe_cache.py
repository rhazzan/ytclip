#!/usr/bin/env python3
"""Prove the length check is remembered, on disk, across engine restarts.

Two jobs at once:

* a video already in the engine's probe cache - must never enter the "probing"
  stage (the answer is already known, for free)
* a video that is not in the cache - must enter "probing", which proves the
  test is capable of seeing a probe at all

Run against a live engine:  python test_probe_cache.py
"""

import json
import os
import sys
import time
import urllib.request

BASE = os.environ.get("YTCLIP_TEST_BASE", "http://127.0.0.1:8791")
CACHED = "https://www.youtube.com/watch?v=aqz-KE-bpKQ"
FRESH = "https://www.youtube.com/watch?v=jNQXAC9IVRw"


def default_cache_file():
    home = os.path.expanduser("~")
    if os.name == "nt":
        return os.path.join(os.environ.get("LOCALAPPDATA") or home, "ytclip", "probe-cache.json")
    if sys.platform == "darwin":
        return os.path.join(home, "Library", "Caches", "ytclip", "probe-cache.json")
    return os.path.join(
        os.environ.get("XDG_CACHE_HOME") or os.path.join(home, ".cache"),
        "ytclip",
        "probe-cache.json",
    )


CACHE_FILE = default_cache_file()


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


def keys():
    try:
        with open(CACHE_FILE, encoding="utf-8") as handle:
            stored = json.load(handle)
    except (OSError, ValueError):
        return []
    # Version 2 groups the entries; version 1 was a flat {key: [...]} map.
    probes = stored.get("probes", stored) if isinstance(stored, dict) else {}
    return list(probes) if isinstance(probes, dict) else []


def main():
    print("cache file:", CACHE_FILE)
    print("cached videos:", keys() or "none")

    started = time.time()
    jobs = {
        call("/api/jobs", {"url": CACHED, "start": "1:00", "end": "1:05", "maxHeight": 360})["id"]: "cached",
        call("/api/jobs", {"url": FRESH, "start": "0:00", "end": "0:05", "maxHeight": 360})["id"]: "fresh",
    }
    print("jobs:", jobs)

    timeline = {job_id: [] for job_id in jobs}
    seen = {job_id: None for job_id in jobs}
    while time.time() - started < 240:
        live = {job["id"]: job for job in call("/api/jobs")["jobs"] if job["id"] in jobs}
        for job_id, job in live.items():
            if job["stage"] != seen[job_id]:
                seen[job_id] = job["stage"]
                timeline[job_id].append((round(time.time() - started, 1), job["stage"]))
        if all(job["status"] != "running" for job in live.values()):
            break
        time.sleep(0.2)

    probed = {}
    for job_id, kind in jobs.items():
        probed[kind] = any(stage == "probing" for _, stage in timeline[job_id])
        spans = " -> ".join(f"{at}s {stage}" for at, stage in timeline[job_id])
        print(f"{kind:<7}: {spans}")

    print()
    for job_id, kind in jobs.items():
        job = call(f"/api/jobs/{job_id}")
        print(f"{kind:<7} ended: {job['status']}", "-", job.get("error") or job.get("fileName"))
    print("cached video probed:", probed["cached"], "(want False)")
    print("fresh video probed: ", probed["fresh"], "(want True)")
    print("verdict:", "PASS" if (not probed["cached"] and probed["fresh"]) else "CHECK")


if __name__ == "__main__":
    main()
