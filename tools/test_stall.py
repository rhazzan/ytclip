"""End-to-end test of the stall watchdog, without touching the live engine.

Starts a real section download on the isolated engine, then freezes the ffmpeg
child with NtSuspendProcess. That is a true dead-stream: the socket delivers
nothing and ffmpeg prints nothing. Within STALL_SECONDS the watchdog must close
the transfer and the job must end with a clear error, not hang forever.
"""

import ctypes
import json
import os
import time
import urllib.request
from ctypes import wintypes

BASE = os.environ.get("YTCLIP_TEST_BASE", "http://127.0.0.1:8791")
STALL = int(os.environ.get("YTCLIP_STALL_SECONDS", "90"))


def call(path, payload=None, timeout=30):
    body = json.dumps(payload).encode() if payload is not None else None
    req = urllib.request.Request(
        BASE + path,
        data=body,
        headers={"Content-Type": "application/json"} if body else {},
        method="POST" if body is not None else "GET",
    )
    return json.load(urllib.request.urlopen(req, timeout=timeout))


def ffmpeg_pids():
    """All ffmpeg process ids, via tasklist so no extra dependency is needed."""
    out = os.popen('tasklist /FI "IMAGENAME eq ffmpeg.exe" /FO CSV /NH').read()
    pids = set()
    for line in out.splitlines():
        parts = [p.strip('"') for p in line.split('","')]
        if len(parts) > 1 and parts[0].lower() == "ffmpeg.exe":
            try:
                pids.add(int(parts[1]))
            except ValueError:
                pass
    return pids


def suspend(pid: int) -> bool:
    PROCESS_SUSPEND_RESUME = 0x0800
    k32 = ctypes.WinDLL("kernel32", use_last_error=True)
    k32.OpenProcess.restype = wintypes.HANDLE
    handle = k32.OpenProcess(PROCESS_SUSPEND_RESUME, False, pid)
    if not handle:
        return False
    try:
        ntdll = ctypes.WinDLL("ntdll")
        return ntdll.NtSuspendProcess(wintypes.HANDLE(handle)) == 0
    finally:
        k32.CloseHandle(wintypes.HANDLE(handle))


def main() -> int:
    before = ffmpeg_pids()
    job = call("/api/jobs", {
        "url": "https://www.youtube.com/watch?v=aqz-KE-bpKQ",
        "start": "0:10",
        "end": "2:00",
        "maxHeight": 360,
    })
    job_id = job["id"]
    print("job:", job_id, job["stage"])

    deadline = time.time() + 180
    progressed = None
    while time.time() < deadline:
        state = call(f"/api/jobs/{job_id}")
        if (state.get("percent") or 0) > 2:
            progressed = state
            break
        time.sleep(1)
    if not progressed:
        raise SystemExit("FAIL - the download never started")
    print("progress before freeze:", progressed["percent"], "% |", progressed.get("speed"))

    new = ffmpeg_pids() - before
    if len(new) != 1:
        raise SystemExit(f"FAIL - expected one new ffmpeg, saw {new}")
    pid = new.pop()
    print("freezing ffmpeg pid", pid, "-> dead stream")
    if not suspend(pid):
        raise SystemExit("FAIL - could not suspend the process")

    frozen_at = time.time()
    ended = None
    while time.time() - frozen_at < STALL + 45:
        state = call(f"/api/jobs/{job_id}")
        if state.get("status") != "running":
            ended = state
            break
        time.sleep(2)
    waited = time.time() - frozen_at

    if ended is None:
        call(f"/api/jobs/{job_id}/cancel", {})
        raise SystemExit(f"FAIL - still running after {waited:.0f}s with a dead stream")

    print(f"ended after {waited:.1f}s:", ended["status"], "|", ended.get("error"))
    assert ended["status"] == "error", ended
    assert "stopped sending data" in (ended.get("error") or ""), ended
    assert str(STALL) in (ended.get("error") or ""), (
        "the message should name the watchdog timeout", ended
    )
    assert waited < STALL + 40, f"watchdog was late: {waited:.0f}s"
    assert ffmpeg_pids() - before == set(), "the stuck ffmpeg was left running"

    jobs = call("/api/jobs")["jobs"]
    leftover = [j for j in jobs if j.get("status") == "running"]
    print("other running jobs:", len(leftover))
    print(f"\nverdict: PASS - a dead stream is closed after ~{STALL}s with a message")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
