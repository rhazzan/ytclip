"""
Check the pre-download size estimate against a live engine.

Runs no downloads: it asks /api/estimate for one video at several qualities and
ranges, then asserts the numbers make sense. The first call pays for the video
extraction (10-25 s); the rest are instant because the engine caches the format
list with the length and title.
"""

import json
import os
import time
import urllib.error
import urllib.request

BASE = os.environ.get("YTCLIP_TEST_BASE", "http://127.0.0.1:8791")
API = BASE + "/api/estimate"
VIDEO = 'https://www.youtube.com/watch?v=dQw4w9WgXcQ'


def ask(payload: dict) -> tuple[dict, float]:
    request = urllib.request.Request(
        API,
        data=json.dumps(payload).encode(),
        headers={'Content-Type': 'application/json'},
        method='POST',
    )
    started = time.time()
    try:
        with urllib.request.urlopen(request, timeout=180) as response:
            data = json.load(response)
    except urllib.error.HTTPError as error:
        data = json.load(error)
    return data, time.time() - started


def show(label: str, data: dict, elapsed: float) -> dict:
    estimate = data.get('estimate') or {}
    size = estimate.get('bytes')
    shown = f'{size / 1e6:.2f} MB' if size else 'none'
    print(f'{label:<26} {elapsed:5.1f}s  {shown:>10}  {estimate.get("quality", "-")}  '
          f'{estimate.get("basis", "-")}  {data.get("error") or data.get("note") or ""}')
    return estimate


def main() -> None:
    print(f'engine: {API}\nvideo:  {VIDEO}\n')

    first, elapsed = ask({'url': VIDEO, 'start': '0:00', 'end': '0:10', 'maxHeight': 1080})
    hd = show('1080p 0:00-0:10', first, elapsed)
    assert hd.get('bytes'), 'no estimate for the first call'

    again, elapsed = ask({'url': VIDEO, 'start': '0:00', 'end': '0:10', 'maxHeight': 1080})
    show('same again (cached)', again, elapsed)
    assert again['estimate']['bytes'] == hd['bytes'], 'cached answer changed'
    assert elapsed < 2.0, f'cached answer took {elapsed:.1f}s'

    small, elapsed = ask({'url': VIDEO, 'start': '0:00', 'end': '0:10', 'maxHeight': 360})
    sd = show('360p 0:00-0:10', small, elapsed)
    assert sd['quality'] == '360p' and sd['bytes'] < hd['bytes'], '360p should be smaller than 1080p'

    longer, elapsed = ask({'url': VIDEO, 'start': '0:00', 'end': '0:30', 'maxHeight': 1080})
    ld = show('1080p 0:00-0:30', longer, elapsed)
    assert ld['bytes'] > hd['bytes'] * 2.5, 'a three-times-longer slice should be much bigger'

    raw, elapsed = ask({'url': VIDEO, 'start': '0:00', 'end': None, 'maxHeight': 720})
    whole = show('720p to the end', raw, elapsed)
    assert whole['quality'] == '720p' and whole['bytes'] > 0

    audio, elapsed = ask({
        'url': VIDEO, 'start': '0:00', 'end': '0:10',
        'maxHeight': 1080, 'audioOnly': True,
    })
    mp3 = show('audio only 0:00-0:10', audio, elapsed)
    assert mp3['quality'] == 'mp3' and 0 < mp3['bytes'] < sd['bytes'], 'audio should be smallest'

    clamped, elapsed = ask({'url': VIDEO, 'start': '3:00', 'end': '9:00', 'maxHeight': 480})
    show('end past the video', clamped, elapsed)
    assert clamped.get('note'), 'an end past the video should come back trimmed with a note'

    bad, elapsed = ask({'url': VIDEO, 'start': 'nope', 'end': '0:10', 'maxHeight': 1080})
    show('bad start time', bad, elapsed)
    assert 'error' in bad, 'a bad time should be a clean 400'

    print('\nverdict: PASS')


if __name__ == '__main__':
    main()
