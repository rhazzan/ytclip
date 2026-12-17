#!/usr/bin/env python3
"""Does the engine still answer instantly while a download runs?

Reproduces the "popup looks dead until you restart the engine" report: Chrome
leaves keep-alive connections behind whenever the popup closes, and a thread
server without a socket timeout keeps a thread blocked on each one. Once enough
pile up, new connections stop being served.

This opens a pile of abandoned keep-alive sockets during a live download and
then measures how long /api/jobs takes to answer.
"""

import json
import os
import socket
import statistics
import time
import urllib.parse
import urllib.request

BASE = os.environ.get("YTCLIP_TEST_BASE", "http://127.0.0.1:8791")
_parsed = urllib.parse.urlsplit(BASE)
HOST = _parsed.hostname or "127.0.0.1"
PORT = _parsed.port or 8791
URL = "https://www.youtube.com/watch?v=aqz-KE-bpKQ"


def call(path, payload=None, timeout=30):
    data = None if payload is None else json.dumps(payload).encode()
    request = urllib.request.Request(
        BASE + path,
        data=data,
        headers={"Content-Type": "application/json", "Connection": "close"} if data else {},
        method="POST" if data is not None else "GET",
    )
    with urllib.request.urlopen(request, timeout=timeout) as response:
        return json.loads(response.read().decode())


def abandoned_sockets(count):
    """Open keep-alive connections, use them once, then never close them."""
    held = []
    for _ in range(count):
        try:
            sock = socket.create_connection((HOST, PORT), timeout=5)
            sock.sendall(b"GET /api/jobs HTTP/1.1\r\nHost: 127.0.0.1\r\n\r\n")
            sock.recv(65536)
            held.append(sock)  # deliberately left open and idle
        except OSError as exc:
            print("  could not open socket:", exc)
            break
    return held


def measure(rounds=8):
    times = []
    for _ in range(rounds):
        started = time.time()
        try:
            call("/api/jobs", timeout=10)
            times.append((time.time() - started) * 1000)
        except Exception as exc:  # noqa: BLE001
            times.append(float("inf"))
            print("  request failed:", exc)
        time.sleep(0.1)
    return times


def main():
    job = call("/api/jobs", {
        "url": URL, "start": "1:00", "end": "1:30", "maxHeight": 480,
    })
    job_id = job["id"]
    print("job:", job_id, job.get("quality"))

    # let it get into the download so the engine is genuinely busy
    for _ in range(60):
        current = call(f"/api/jobs/{job_id}")
        if current["stage"] in ("downloading", "finishing"):
            break
        time.sleep(0.5)
    print("stage while testing:", current["stage"])

    print("baseline latency (engine busy, no extra sockets):")
    base = measure()
    print("  median %.0f ms, max %.0f ms" % (statistics.median(base), max(base)))

    print("opening 60 abandoned keep-alive sockets…")
    held = abandoned_sockets(60)
    print("  holding", len(held), "idle connections")

    print("latency with those sockets still open:")
    loaded = measure(rounds=10)
    print("  median %.0f ms, max %.0f ms" % (statistics.median(loaded), max(loaded)))

    for sock in held:
        sock.close()
    time.sleep(0.5)

    print("latency after closing them:")
    after = measure()
    print("  median %.0f ms, max %.0f ms" % (statistics.median(after), max(after)))

    verdict = "PASS" if max(loaded) < 2000 else "FAIL"
    print("verdict:", verdict, "(every request answered under 2 s)")

    call(f"/api/jobs/{job_id}/cancel", {}, timeout=15)
    print("job cancelled")


if __name__ == "__main__":
    main()
