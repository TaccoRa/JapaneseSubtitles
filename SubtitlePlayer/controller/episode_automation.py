"""Opt-in episode/intro automation, tied to the exact connected media."""
import time
import uuid
import threading
from pathlib import Path
from urllib.parse import urlsplit
from model.opening_times import OpeningTimes, validate_opening
from utils import dispatch_to_tk


class EpisodeAutomation:
    def __init__(self, browser):
        self.browser = browser
        self.skipped = None
        self.next_requested = None
        self.pending = None
        self.last_probe = 0.0
        self.opening_results = {}
        self.opening_loading = set()
        self.return_guard = None
        self.positions = {}

    def media_key(self):
        b = self.browser
        return (b.identity, b.snapshot.fingerprint, getattr(b.snapshot, 'resource_fingerprint', ''),
                getattr(b.snapshot, 'player_fingerprint', '')) if b.identity and b.snapshot else None

    def series_key(self):
        b = self.browser
        context = b._last_episode_context or b._media_context or {}
        # Netflix watch IDs change every episode; title/season is the stable fallback.
        return str(context.get('seriesKey') or ('title:' + str(context.get('title') or '').strip().casefold()
            if context.get('title') else ''))

    def opening_context(self):
        b = self.browser
        context = b._last_episode_context or b._media_context or {}
        duration = float(b.snapshot.duration) if b.snapshot else 0
        episode = context.get('episode')
        series = self.series_key()
        page = urlsplit(str((b._media_context or {}).get('pageUrl') or context.get('pageUrl') or ''))
        edition = page.netloc + page.path
        key = f'{series}|{context.get("season", "")}|{episode}|{edition}|{duration:.3f}'
        return dict(series=series, episode=episode, duration=duration, key=key,
                    time=b.snapshot.current_time if b.snapshot else 0)

    def marker(self, action='status'):
        b = self.browser
        key = self.series_key()
        if not key:
            return 'Connect a video with series information first.'
        context = self.opening_context()
        if action == 'details':
            return context
        if action == 'remember':
            mapping = dict(b.controller.config.get('INTRO_OPENING_INTERVALS') or {})
            previous = mapping.get(context['key']) or {}
            start = previous.get('start')
            end = context['time']
            if validate_opening(start, end, context['duration'], context['duration']) is None:
                return 'Set the opening start under General → Playback Automation before saving its end.'
            mapping[context['key']] = dict(start=start, end=end, duration=context['duration'])
            b.controller.config.set('INTRO_OPENING_INTERVALS', mapping)
            persist = getattr(b.controller.settings, 'persist_active_profile_fields', None)
            if callable(persist):
                persist({'INTRO_OPENING_INTERVALS': mapping})
            return f'Opening saved for episode {context["episode"]}: {start:.1f}–{end:.1f} s.'
        mapping = dict(b.controller.config.get('INTRO_SKIP_TARGETS') or {})
        if action == 'clear':
            mapping.pop(key, None)
            b.controller.config.set('INTRO_SKIP_TARGETS', mapping)
        if action in {'remember', 'clear'}:
            persist = getattr(b.controller.settings, 'persist_active_profile_fields', None)
            if callable(persist):
                persist({'INTRO_SKIP_TARGETS': mapping})
        value = mapping.get(key)
        return f'This series: intro/title target {float(value):.1f} seconds.' if value else 'This series: website Skip Intro button only.'

    def _opening_interval(self, pending):
        b = self.browser
        context = self.opening_context()
        saved = (b.controller.config.get('INTRO_OPENING_INTERVALS') or {}).get(context['key'])
        if saved:
            value = validate_opening(saved.get('start'), saved.get('end'), saved.get('duration'), context['duration'])
            return value, 'Saved opening' if value else 'Saved opening does not match this edition.'
        if (b.controller.config.get('INTRO_FIXED_SERIES_ENABLED') or {}).get(context['series']):
            value = (b.controller.config.get('INTRO_SKIP_TARGETS') or {}).get(context['series'])
            interval = validate_opening(0, value, context['duration'], context['duration'])
            return interval, 'Explicitly enabled fixed series interval'
        binding = getattr(b, '_progress_binding', None) or {}
        # Only a confirmed series binding supplies metadata; no fuzzy title search.
        explicit = (b.controller.config.get('INTRO_MAL_IDS') or {}).get(context['series'])
        episode = context['episode'] if explicit else binding.get('progress')
        media_id = binding.get('media_id')
        request = (context['key'], explicit, media_id, episode)
        if request in self.opening_results:
            fetched, result = self.opening_results[request]
            if time.monotonic()-fetched < (86400 if result[0] else 3600):
                return result
            self.opening_results.pop(request, None)
        if not episode or not (explicit or media_id):
            return None, 'No confirmed series mapping for opening data. Website Skip Intro remains available.'
        if request not in self.opening_loading:
            self.opening_loading.add(request)
            media = self.media_key()
            def work():
                try:
                    mal = explicit or b.anilist.client.media(media_id).get('idMal')
                    if not mal:
                        result = (None, 'Confirmed AniList series has no MAL ID.')
                    else:
                        path = Path(getattr(b.controller.config, 'path', 'config.json')).resolve().parent / 'cache' / 'opening_times.json'
                        result = OpeningTimes(path).fetch(mal, episode, context['duration'])
                except Exception as exc:
                    result = (None, 'Opening lookup failed: ' + str(exc))
                def finish():
                    self.opening_loading.discard(request)
                    self.opening_results[request] = (time.monotonic(), result)
                    if pending['manual'] and media == self.media_key() and not b._capture and not getattr(b, '_episode_navigation', None):
                        self._apply_opening(pending, *result)
                dispatch_to_tk(b.controller.settings.root, finish)
            threading.Thread(target=work, daemon=True, name='opening-times').start()
        return None, 'Looking up opening data…'

    def _apply_opening(self, pending, interval, reason):
        b = self.browser
        if (pending['media'] != self.media_key() or pending.get('generation') != getattr(b, '_control_generation', 0)
                or b._capture or getattr(b, '_episode_navigation', None)):
            return
        if interval is None or not interval[0] <= b.snapshot.current_time < interval[1] - .25:
            if pending['manual']:
                b.report_error(reason if interval is None else 'The current position is outside the confirmed opening interval.')
            return
        target = interval[1]
        def finished(ok):
            if pending['media'] != self.media_key():
                return
            if ok:
                self.skipped = pending['media']
                b._set_status(f'{reason}: skipped to {target:.1f} s')
            elif pending['manual']:
                b.report_error('Could not seek to the confirmed opening end')
        b.command('seek', time=target, on_complete=finished)

    def episode_position_key(self, context=None):
        context = context or self.browser._last_episode_context or self.browser._media_context or {}
        return f'{context.get("seriesKey") or context.get("title", "")}|{context.get("season", "")}|{context.get("episode", "")}'

    def begin_return(self, operation):
        self.return_guard = dict(operation=operation, media=None, rewound=False, run=0,
                                 previous=None, restore=True, last_pause=0)

    def confirm_return(self, context):
        guard = self.return_guard
        if not guard:
            return
        b = self.browser
        guard['media'] = self.media_key()
        guard['context'] = self.episode_position_key(context)
        saved = (b.controller.config.get('BROWSER_EPISODE_POSITIONS') or {}).get(self.episode_position_key(context)) or {}
        target = saved.get('position')
        if saved.get('finished') and abs(float(saved.get('duration', 0))-b.snapshot.duration) <= 2:
            target = min(float(target), b.snapshot.duration)
            b.command('seek', time=target)
        b.command('pause')
        guard['restore'] = False
        self.next_requested = guard['media']
        b._set_status('Returned episode paused. Rewind and play for two seconds to re-enable auto-next.')

    def _guard_return(self, event):
        b, guard = self.browser, self.return_guard
        if not guard:
            return False
        snapshot = b.snapshot
        if guard['media'] != self.media_key():
            context = b._last_episode_context or b._media_context or {}
            if guard.get('context') == self.episode_position_key(context):
                guard['previous'], guard['run'], guard['rewound'] = None, 0, False
                self.confirm_return(context)
            return True
        now, position = getattr(snapshot, 'received', time.monotonic()), snapshot.current_time
        previous = guard['previous']
        # Only an observed backward seek to before the end can re-arm automation.
        if previous and event in {'seeking', 'seeked'} and position < previous[1] - 1 and position < snapshot.duration - 3:
            guard['rewound'], guard['run'] = True, 0
        if not guard['rewound']:
            if not snapshot.paused and time.monotonic() - guard['last_pause'] > .5:
                guard['last_pause'] = time.monotonic()
                b.command('pause')
        elif previous and not snapshot.paused and not snapshot.seeking and not snapshot.buffering:
            dt, advance = now - previous[0], position - previous[1]
            if 0 < dt <= 1 and 0 < advance <= dt * snapshot.rate + .25:
                guard['run'] += advance / snapshot.rate
            else:
                guard['run'] = 0
            if guard['run'] >= 2:
                self.return_guard = None
                self.next_requested = None
                b.bridge.send(dict(type='NavigationGuardRelease', operationId=guard['operation'], identity=b.identity.wire()))
                b._set_status('Auto-next re-enabled after rewind and playback')
                return False
        else:
            guard['run'] = 0
        guard['previous'] = (now, position)
        return True

    def skip_intro(self, *, manual=True):
        b = self.browser
        if not b.following or not self.media_key() or b._capture or getattr(b, '_episode_navigation', None):
            if manual:
                b.report_error('Intro skip unavailable: connect a video and finish any recording or episode change first')
            return False
        if self.pending:
            return False
        operation = uuid.uuid4().hex
        self.pending = dict(id=operation, media=self.media_key(), manual=manual,
                            before=b.snapshot.current_time, started=time.monotonic(), generation=getattr(b, '_control_generation', 0))
        try:
            b.bridge.send(dict(type='SkipIntro', operationId=operation, identity=b.identity.wire(), fingerprint=b.snapshot.fingerprint))
        except Exception as exc:
            self.pending = None
            if manual:
                b.report_error('Intro skip failed: ' + str(exc))
            return False
        b.controller.settings.root.after(3000, lambda: self.ack(dict(operationId=operation, ok=False,
            error='Website did not confirm an intro skip')))
        if manual:
            b._set_status('Looking for Skip Intro…')
        return True

    def ack(self, event):
        pending = self.pending
        if not pending or event.get('operationId') != pending['id']:
            return
        b = self.browser
        if self.media_key() != pending['media']:
            self.pending = None
            return
        if event.get('ok'):
            pending['accepted'] = True
            return
        self.pending = None
        error = str(event.get('error') or '')
        if (b._capture or getattr(b, '_episode_navigation', None)
                or error and 'No website Skip Intro control' not in error):
            if pending['manual']:
                b.report_error(error or 'Intro skip interrupted by recording or episode navigation')
            return
        self._apply_opening(pending, *self._opening_interval(pending))

    def tick(self, event=None):
        b = self.browser
        key = self.media_key()
        if not key or not b.following or b._capture or getattr(b, '_episode_navigation', None):
            return
        if self._guard_return(event):
            return
        positions = dict(b.controller.config.get('BROWSER_EPISODE_POSITIONS') or {})
        position_key = self.episode_position_key()
        old = positions.get(position_key) or {}
        valid_end = event == 'ended' and b.snapshot.duration > 0 and b.snapshot.current_time >= b.snapshot.duration - 1
        finished = valid_end or (old.get('finished') and b.snapshot.current_time >= b.snapshot.duration - 3)
        positions[position_key] = dict(position=b.snapshot.current_time, duration=b.snapshot.duration, finished=bool(finished))
        # Keep the in-memory map fresh, and persist only terminal observations.
        if event in {'ended', 'pause'}:
            b.controller.config.set('BROWSER_EPISODE_POSITIONS', positions)
        self.positions = positions
        pending = self.pending
        if pending and pending.get('accepted'):
            elapsed = max(0, time.monotonic() - pending['started'])
            natural = elapsed * max(1, getattr(b.snapshot, 'rate', 1))
            if key != pending['media']:
                self.pending = None
            elif b.snapshot.current_time > pending['before'] + natural + 1:
                self.skipped = key
                self.pending = None
                b._set_status('Skipped intro using the website control')
        config = b.controller.config
        if valid_end and config.get('AUTO_NEXT_EPISODE') and self.next_requested != key:
            self.next_requested = key
            b.navigate_episode('next', autoplay=True, source='automatic')
        if (config.get('AUTO_SKIP_INTRO') and self.skipped != key and not b.snapshot.paused
                and not b.snapshot.seeking and not b.snapshot.buffering and time.monotonic() - self.last_probe >= 2):
            self.last_probe = time.monotonic()
            self.skip_intro(manual=False)
