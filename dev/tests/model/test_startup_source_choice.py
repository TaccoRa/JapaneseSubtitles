"""Empty startup waits for browser events or explicit user selection."""
from types import SimpleNamespace as NS

from model.browser_protocol import MediaIdentity
from app import SubtitlePlayerApp
from controller.browser_sync_controller import BrowserSyncController


def test_empty_startup_shows_controls_without_scheduling_a_source_dialog():
    app = SubtitlePlayerApp()
    shown = []
    app.root = NS(deiconify=lambda: shown.append("controls"))
    app.sub_manager = NS(startup_needs_source=True, jimaku_radius_migrated=False)
    app.sub_overlay_ui = NS(show=lambda: shown.append("overlay"))
    app._build_ui = app._build_renderer = app._build_controller = app._update_title = lambda: None
    app._finish_startup_ui()
    assert shown == ["controls", "overlay"]


def test_source_resolution_reuses_cached_map_until_user_requests_refresh():
    sync = object.__new__(BrowserSyncController)
    sync.identity, sync.following = 'browser-video', True
    sync._last_episode_context = dict(episode=2, season=1, seriesKey='series')
    sync._media_context = {}
    sync._source_selection_request = None
    sync._refreshing_source_request = None
    queued, statuses = [], []
    def queue(event, episode, season, **options):
        queued.append((episode, season, options))
        sync._source_selection_request = ('queued',)
    sync._queue_browser_selection = queue
    sync._set_status = statuses.append
    assert sync.resolve_browser_source()
    assert sync.resolve_browser_source()
    assert queued == [(2, 1, {'refresh': False})] and not statuses
    assert sync.refresh_browser_source()
    assert queued[-1] == (2, 1, {'refresh': True}) and len(queued) == 2
    assert statuses == ['Refreshing saved subtitle map in background']

def test_late_episode_event_starts_source_selection_for_the_bound_video():
    sync = object.__new__(BrowserSyncController)
    sync.identity = MediaIdentity(1, "document", 0, "video")
    sync._media_context = {}
    queued = []
    sync._queue_browser_selection = lambda event, episode, season: queued.append((episode, season))
    sync._event(dict(type="EpisodeContext", identity=sync.identity.wire(), episode=4, season=1))
    assert queued == [(4, 1)]
