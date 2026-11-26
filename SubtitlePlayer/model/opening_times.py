"""Strict opening-only intervals; no inference about recaps or story starts."""
import json
import math
from pathlib import Path
import time
import requests


def validate_opening(start, end, reference_duration, duration):
    try:
        start, end, reference, duration = map(float, (start, end, reference_duration, duration))
    except (TypeError, ValueError):
        return None
    if (not all(math.isfinite(v) for v in (start, end, reference, duration))
            or abs(reference-duration) > 2 or not 0 <= start < end < duration):
        return None
    return (start, end)


def opening_from_response(data, duration):
    if not isinstance(data, dict) or (data.get('found') is False and data.get('results')):
        return None, 'Contradictory opening response; no skip performed.'
    intervals = []
    for item in data.get('results') or []:
        if item.get('skipType') != 'op':
            continue
        value = item.get('interval') or {}
        interval = validate_opening(value.get('startTime'), value.get('endTime'), item.get('episodeLength'), duration)
        if interval is None:
            return None, 'Opening data does not match this video edition.'
        intervals.append(interval)
    if not intervals:
        return None, 'No opening data is available for this episode.'
    if any(abs(a-b) > .25 for interval in intervals[1:] for a, b in zip(interval, intervals[0])):
        return None, 'Conflicting opening intervals; no skip performed.'
    return intervals[0], 'AniSkip opening'


class OpeningTimes:
    def __init__(self, path):
        self.path = Path(path)

    def fetch(self, mal_id, episode, duration):
        key = f'{int(mal_id)}:{int(episode)}:{float(duration):.3f}'
        try:
            cache = json.loads(self.path.read_text('utf-8'))
        except (ValueError, OSError):
            cache = {}
        saved = cache.get(key)
        if saved and time.time()-saved['fetched'] < saved['ttl']:
            return opening_from_response(saved['data'], duration)
        try:
            response = requests.get(f'https://api.aniskip.com/v2/skip-times/{int(mal_id)}/{int(episode)}',
                params=[('types[]', 'op'), ('episodeLength', f'{float(duration):.3f}')], timeout=(4, 6))
            if response.status_code == 404:
                data = {'results': []}
            else:
                response.raise_for_status()
                data = response.json()
            interval, reason = opening_from_response(data, duration)
        except (requests.RequestException, ValueError, TypeError, AttributeError) as exc:
            return None, f'Opening lookup failed: {exc}'
        cache[key] = dict(fetched=time.time(), ttl=86400 if interval else 3600, data=data)
        try:
            self.path.parent.mkdir(parents=True, exist_ok=True)
            temporary = self.path.with_suffix('.tmp')
            temporary.write_text(json.dumps(cache), 'utf-8')
            temporary.replace(self.path)
        except OSError:
            pass
        return interval, reason
