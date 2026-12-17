"""An open-ended range ("from here to the end") must show real progress.

This is the case that looked frozen: span was None, so apply_progress bailed out
and the row sat at 0% with no speed and no ETA while ffmpeg was working fine.
"""

import json
import os
import time
import urllib.request

BASE = os.environ.get("YTCLIP_TEST_BASE", "http://127.0.0.1:8791")


def call(path, payload=None, method=None):
    body = json.dumps(payload).encode() if payload is not None else None
    request = urllib.request.Request(
        BASE + path, data=body,
        headers={'Content-Type': 'application/json'} if body else {},
        method=method or ('POST' if body else 'GET'),
    )
    with urllib.request.urlopen(request, timeout=30) as response:
        return json.load(response)


job = call('/api/jobs', {
    'url': 'https://www.youtube.com/watch?v=aqz-KE-bpKQ',
    'start': '0:10',
    'end': None,
    'maxHeight': 360,
})
print('job:', job['id'], '| span:', job.get('span'), '| label:', job['label'])

seen = []
started = time.time()
while time.time() - started < 90:
    state = call(f'/api/jobs/{job["id"]}')
    seen.append((round(time.time() - started, 1), state['stage'], state['percent'],
                 state.get('speed'), state.get('eta')))
    if state['status'] != 'running':
        break
    if state['percent'] > 3:
        # Enough proof; do not sit through a six-minute slice.
        call(f'/api/jobs/{job["id"]}/cancel', {})
        break
    time.sleep(1)

for row in seen:
    print(f'  {row[0]:5.1f}s  {row[1]:<11} {row[2]:5.1f}%  speed={row[3]}  eta={row[4]}')

progressed = [row for row in seen if row[2] > 0]
assert progressed, 'percent never moved for an open-ended range'
assert any(row[3] for row in progressed), 'no speed was reported'
assert any(row[4] for row in progressed), 'no ETA was reported'
print('\nverdict: PASS - open-ended ranges now report percent, speed and ETA')
