"""
SubtitleManager (model) handles:
- Loading local or cached subtitle files (.srt / .ass / .ssa)
- Parsing and building display data used by the renderer/controller
- Building episode maps (local directory + remote GitHub search results)
- Downloading missing remote episodes into a runtime cache
"""

import os
from pathlib import Path
import re
import shutil
import requests
import json
import time
import datetime
import atexit
import bisect
import queue
from urllib.parse import urlparse, unquote
from typing import List, Optional, Tuple, Dict
import threading
from collections import defaultdict, Counter, OrderedDict
import heapq
import unicodedata

import regex
import srt
import tkinter as tk
from tkinter import font as tkFont
from tkinter import filedialog, messagebox, simpledialog

from model.anki_ruby import AddonRubyGenerator
from model.text_spacing import normalize_ruby_spacing
try:
    from SubtitlePlayer.furigana_splitter import split_furigana
except ImportError:
    from furigana_splitter import split_furigana

from model.config_manager import ConfigManager
from model.jimaku_library import JimakuLibrary
from model.remote_search_cache import (
    REMOTE_SEARCH_CACHE_SCHEMA_VERSION,
    build_remote_search_cache_payload,
    load_remote_search_cache_payload,
    remote_search_cache_items,
    remote_search_cache_plan_matches,
    remote_search_cache_repo_matches,
)
from model.remote_search_plan import (
    RemoteSearchProfileError,
    build_remote_search_query_plan,
    normalize_remote_search_profiles,
    remote_search_plan_fingerprint,
    remote_search_plan_metadata,
)
from model.subtitle_geometry import (
    freeze_segments_for_cache,
    subtitle_geometry_from_measured_width,
)
from model.subtitle_parsing import parse_subtitle_file
from utils import dispatch_to_tk_sync, format_time, get_monitor_rects
from view.overlays import LoadingOverlay, get_startup_overlay, hide_startup_overlay, show_startup_overlay

import logging
logger = logging.getLogger(__name__)
logging.Formatter.converter = time.gmtime

class SubtitleManager:

    ANIME_EPISODE_PROGRESS_KEY = "ANIME_EPISODE_PROGRESS"

    CLEAN_PATTERN = re.compile(r'\{\\an\d+\}')
    TAG_PATTERN = re.compile(r'<[^>]*>')
    TAG_NAME_PATTERN = re.compile(r'<\s*/?\s*([A-Za-z0-9:_-]+)')
    SPEAKER_PATTERN = re.compile(
        r'^\s*(?P<dash>[-\u2010-\u2015\u2212\uff0d]\s*)?'
        r'[\uFF08(]\s*(?P<name>[^)\uFF09]{1,60})\s*[\uFF09)]\s*'
        r'[:\uFF1A]?\s*(?P<rest>.*)$'
    )
    FULLWIDTH_SPEAKER_PATTERN = re.compile(
        r'^\s*(?P<dash>[-\u2010-\u2015\u2212\uff0d]\s*)?'
        r'\uFF08\s*(?P<name>(?:[^\uFF08\uFF09]|\([^)]*\)){1,80})\s*\uFF09\s*'
        r'[:\uFF1A]?\s*(?P<rest>.*)$'
    )
    NON_SPEAKER_HINTS = (
        "音",
        "物音",
        "声",
        "効果音",
        "足音",
        "息",
        "拍手",
        "ざわめき",
        "雑音",
        "心の声",
        "モノローグ",
        "\u96c4\u305f\u3051\u3073",
        "\u53eb\u3073",
        "\u30d7\u30ed\u30da\u30e9",
        "\u7d9a\u304f",
    )
    SEASON_PATTERN = re.compile(r'S(\d+)', re.IGNORECASE)
    EPISODE_PATTERN = re.compile(r'E(\d+)', re.IGNORECASE)
    RUBY_PATTERN = regex.compile(
        r'((?:[0-9\uFF10-\uFF19]+|[一二三四五六七八九十]+)[ \t\u3000]*(?:匹|本|杯|人|枚|個|回|階|円|歳|才|時|分)|\p{Han}+)'
        r'[(\uFF08]([^\)\uFF09]+)[)\uFF09]'
    )
    # Source readings can be nested inside SDH notes: （錦(きん)えもんの力み声）.
    # Consume the outer note rather than stopping at the reading's closing bracket.
    PAREN_NOTE_PATTERN = regex.compile(r'(?P<note>[(\uFF08](?:[^()\uFF08\uFF09]|(?&note))*[)\uFF09])')
    PAREN_NOTE_EXACT = (
        "\u97f3",
        "\u58f0",
        "\u606f",
    )
    PAREN_NOTE_HINTS = (
        "\u8db3\u97f3",
        "\u6b53\u58f0",
        "\u62cd\u624b",
        "\u7b11\u3044",
        "\u7b11",
        "\u97f3\u58f0\u306a\u3057",
        "\u7121\u97f3",
        "\u7269\u97f3",
        "\u52b9\u679c\u97f3",
        "\u96d1\u97f3",
        "\u60b2\u9cf4",
        "\u9283\u58f0",
        "\u5fc3\u306e\u58f0",
        "\u30e2\u30ce\u30ed\u30fc\u30b0",
        "\u3056\u308f\u3081\u304d",
        "\u96c4\u305f\u3051\u3073",
        "\u53eb\u3073",
        "\u30d7\u30ed\u30da\u30e9",
        "\u7d9a\u304f",
    )
    PAREN_NOTE_SUFFIXES = (
        "\u97f3",
        "\u58f0",
        "\u606f",
    )

    RESOLUTION_RE = re.compile(r'^\d{3,4}p$', re.IGNORECASE)
    RESOLUTION_X_RE = re.compile(r'^\d{3,4}x\d{3,4}$', re.IGNORECASE)
    VIDEO_CODEC_RE = re.compile(r'^(x265|h264|av1|hevc|x264)$', re.IGNORECASE)
    NOISE_TOKENS = {'bd','web','webrip','bluray','bdrip','dvd','x264','x265','av1','hevc',
                    'aac','flac','hdtv','bdrip','bs8','netflix','amazon', 'fansub','group','copy','complete','ja[cc]'}
    AUTO_RUBY_CACHE_LIMIT = 20000
    LINE_WIDTH_CACHE_LIMIT = 20000
    GEOMETRY_CACHE_LIMIT = 64
    _AUTO_RUBY_CACHE_MISS = object()

    def __init__(self, config: ConfigManager) -> None:
        self.config = config
        # Cancellation/network failure may leave the app with no selected source.
        # Keep a valid empty model so the source picker remains usable.
        self.subtitles, self.display_data = [], []
        self.display_start_times, self.display_end_times = [], []
        self._auto_ruby_ready_indices = set()
        self.srt_file = None
        self.current_season = self.current_episode = None
        self.anime_folder_name = self.config.get("LAST_ANIME_NAME") or ""
        self.display_anime_name = self.config.get("LAST_DISPLAY_ANIME_NAME") or self.anime_folder_name
        self.is_movie = False
        self.local_srt_files = []
        self.github_owner = self.config.get("GITHUB_OWNER") or "Ajatt-Tools"
        self.github_repo = self.config.get("GITHUB_REPO") or "kitsunekko-mirror"
        self.github_ref = self.config.get("GITHUB_REF") or "main"
        self.remote_path = self.remote_url = self.file_name = None
        self.github_token = os.environ.get("GITHUB_TOKEN")
        self.remote_flag = self.config.get("REMOTE_FLAG")
        self.source_kind = "github" if self.remote_flag else "local"
        self.source_descriptor = None
        self.jimaku = JimakuLibrary(os.path.join(os.path.dirname(os.path.dirname(os.path.abspath(__file__))), "cache_jimaku"),
                                   os.path.dirname(os.path.abspath(self.config.local_path)))
        self.jimaku.config = self.config
        self.jimaku.prepare_display = self.prepare_subtitle_display
        self.jimaku_radius_migrated = not bool(self.config.get("JIMAKU_PRIMARY_MIGRATED"))
        if self.jimaku_radius_migrated:
            self.config.set_many({"DOWNLOAD_WINDOW": 2, "JIMAKU_PRIMARY_MIGRATED": True})
        self._ruby_generator = None
        self._ruby_generator_failed = False
        self._auto_ruby_cache: Dict[str, object] = {}
        self._auto_ruby_lock = threading.Lock()
        # Profiling stats
        self._ruby_stats = {
            "cache_hits": 0,
            "cache_misses": 0,
            "generator_calls": 0,
            "generator_time": 0.0,
            "episode_load_times": [],
        }
        self._search_dialog_open_count = 0
        self._font_cache_key = None
        self._cached_font = None
        self._cached_ruby_font = None
        self._line_width_cache: "OrderedDict[tuple, int]" = OrderedDict()
        self._geometry_cache: "OrderedDict[tuple, tuple[int, int]]" = OrderedDict()
        self._prepared_episode_cache: "OrderedDict[tuple, dict]" = OrderedDict()
        self._prepared_episode_lock = threading.Lock()
        self._episode_prepare_seen: set[tuple] = set()
        self._episode_prepare_worker_started = False
        self._search_dialog_lock = threading.Lock()
        self._shutdown_event = threading.Event()
        self._register_cache_cleanup()
        self.startup_needs_source = True
        self.remote_search_query = self.config.get("LAST_REMOTE_SEARCH_QUERY") or ""
        self.all_results_items = []
        # Startup is disk-only. Searches/downloads require a choice after the UI
        # is visible, rather than trapping startup in an obsolete remote query.
        local_srt_path = self.config.get("LAST_LOCAL_SRT_FILE")
        if self.remote_flag:
            url = self.config.get("LAST_GITHUB_URL")
            if url:
                try:
                    self._extract_and_set_remote_episode_metadata(url)
                    expected_name = self.sanitize_filename(os.path.basename(self.remote_path or ""))
                    if local_srt_path and os.path.basename(local_srt_path) != expected_name:
                        local_srt_path = None
                    if not local_srt_path or not os.path.isfile(local_srt_path):
                        local_srt_path = self._remote_item_cache_path({"path": self.remote_path,
                            "season": self.current_season})
                except Exception:
                    logger.info("Saved remote source needs user selection", exc_info=True)
                    local_srt_path = None
            try:
                record = next((row for row in self._list_cached_github_search_records()
                               if row.get("query", "").casefold() == self.remote_search_query.casefold()), None)
                if record:
                    self.all_results_items = remote_search_cache_items(load_remote_search_cache_payload(record["path"]))
                    self.build_remote_episode_maps()
            except Exception:
                logger.info("Saved episode map unavailable; no startup search performed")
        if local_srt_path and os.path.isfile(local_srt_path):
            try:
                self._load_local_and_process(local_srt_path, allow_eager_auto=False)
            except Exception:
                logger.exception("Saved subtitles could not be loaded; opening source selection after startup")
                self.srt_file = None
                self.subtitles, self.display_data = [], []
                self.display_start_times, self.display_end_times = [], []
                self.startup_needs_source = True
        if self.startup_needs_source:
            self.current_season = self.current_episode = None
            logger.info("No usable local subtitle source; waiting for user choice after startup")

    def _config_bool(self, key: str, default: bool = False) -> bool:
        try:
            value = self.config.get(key)
        except Exception:
            return bool(default)
        if value is None:
            return bool(default)
        if isinstance(value, str):
            return value.strip().lower() in {"1", "true", "yes", "on"}
        return bool(value)

    def _config_int(self, key: str, default: int, minimum: Optional[int] = None, maximum: Optional[int] = None) -> int:
        try:
            value = int(float(self.config.get(key)))
        except Exception:
            value = int(default)
        if minimum is not None:
            value = max(int(minimum), value)
        if maximum is not None:
            value = min(int(maximum), value)
        return value

    def _config_float(self, key: str, default: float, minimum: Optional[float] = None, maximum: Optional[float] = None) -> float:
        try:
            value = float(self.config.get(key))
        except Exception:
            value = float(default)
        if minimum is not None:
            value = max(float(minimum), value)
        if maximum is not None:
            value = min(float(maximum), value)
        return value
    
    def _register_cache_cleanup(self) -> None:
        if getattr(self, "_cache_cleanup_registered", False):
            return
        self._cache_cleanup_registered = True

        def _cleanup():
            # Read the current setting at exit, including changes made during
            # this session. Keep maps, account state and title catalogs intact.
            if not self._config_bool("REMOTE_CACHE_CLEANUP_ON_EXIT", False):
                return
            module_dir = Path(__file__).absolute().parent
            roots = (module_dir / "cache_github", module_dir.parent / "cache_jimaku")
            for root in roots:
                try:
                    if not root.exists() or root.is_symlink() or root.is_junction():
                        continue
                    resolved_root = root.resolve()
                    for child in root.iterdir():
                        if root.name == "cache_jimaku" and child.name in {
                                "catalog_anime.json", "catalog_drama.json",
                                "catalog_anime.tmp", "catalog_drama.tmp"}:
                            continue
                        # Never follow a redirected cache directory outside its
                        # intended root. Only provider-owned cache children qualify.
                        if child.is_symlink() or child.is_junction():
                            continue
                        resolved = child.resolve()
                        if not resolved.is_relative_to(resolved_root) or resolved == resolved_root:
                            continue
                        try:
                            if child.is_dir():
                                shutil.rmtree(child)
                            else:
                                child.unlink(missing_ok=True)
                        except OSError:
                            logger.warning("Could not remove downloaded subtitle cache: %s", child)
                    logger.debug("Cleaned downloaded subtitle cache: %s", root)
                except OSError:
                    logger.debug("Failed to clean cache on exit: %s", root, exc_info=True)
        atexit.register(_cleanup)

    def shutdown(self) -> None:
        self.jimaku.prefetch_epoch += 1
        try:
            self._shutdown_event.set()
        except Exception:
            pass

        generator = getattr(self, "_ruby_generator", None)
        if generator is not None:
            try:
                generator.close()
            except Exception:
                pass
            self._ruby_generator = None

        timer = getattr(self, "_prefetch_timer", None)
        if timer is not None:
            try:
                timer.cancel()
            except Exception:
                pass
            self._prefetch_timer = None

        q = getattr(self, "_dl_q", None)
        if q is not None:
            try:
                while True:
                    raw_url, local_path = q.get_nowait()
                    try:
                        with self._dl_seen_lock:
                            self._dl_seen.discard(local_path)
                    except Exception:
                        pass
                    try:
                        q.task_done()
                    except Exception:
                        pass
            except queue.Empty:
                pass
            except Exception:
                pass

        prepare_q = getattr(self, "_episode_prepare_q", None)
        if prepare_q is not None:
            try:
                while True:
                    local_path, _rec, key = prepare_q.get_nowait()
                    try:
                        with self._prepared_episode_lock:
                            self._episode_prepare_seen.discard(key)
                    except Exception:
                        pass
                    try:
                        prepare_q.task_done()
                    except Exception:
                        pass
            except queue.Empty:
                pass
            except Exception:
                pass

    def save_state(self):
        if getattr(self, "startup_needs_source", False):
            return  # No new source was chosen; retain the previous source settings.
        if bool(self.config.get("REMOTE_FLAG")) != bool(self.remote_flag):
            self.config.set("REMOTE_FLAG", bool(self.remote_flag))
        #save all the variables to config on close:
        #LAST_LOCAL_SRT_FILE, LAST_ANIME_NAME, LAST_REMOTE_SEARCH_QUERY, LAST_GITHUB_URL,
        if getattr(self, "remote_flag", False):
            try:
                self._sync_remote_url_to_current_episode()
            except Exception:
                logger.exception("Failed to sync remote URL to current episode before save_state")

        if getattr(self, "srt_file", None) != self.config.get("LAST_LOCAL_SRT_FILE"):
            self.config.set("LAST_LOCAL_SRT_FILE", self.srt_file)
        if getattr(self, "anime_folder_name", None) != self.config.get("LAST_ANIME_NAME"):
            self.config.set("LAST_ANIME_NAME", self.anime_folder_name)
        display_name = self._normalize_search_query_text(getattr(self, "display_anime_name", None) or "")
        if display_name and display_name != self.config.get("LAST_DISPLAY_ANIME_NAME"):
            self.config.set("LAST_DISPLAY_ANIME_NAME", display_name)
        if getattr(self, "remote_flag", False):
            query = self._normalize_search_query_text(
                getattr(self, "remote_search_query", None)
                or self.config.get("LAST_REMOTE_SEARCH_QUERY")
                or getattr(self, "anime_folder_name", None)
            )
            if query and query != self.config.get("LAST_REMOTE_SEARCH_QUERY"):
                self.config.set("LAST_REMOTE_SEARCH_QUERY", query)
        remote_url = getattr(self, "remote_url", None)
        if remote_url and remote_url != self.config.get("LAST_GITHUB_URL"):
            self.config.set("LAST_GITHUB_URL", remote_url)
            
#region --------------------------------local handling-----------------------------------
    def _load_local_and_process(self, local_srt_path: str, *, allow_eager_auto: bool = True) -> bool:
        if not (local_srt_path and os.path.isfile(local_srt_path)):
            logger.error("Local SRT path not found: \n%s\n -> Manual selection", local_srt_path)
            local_srt_path = self._choose_new_file_on_tk_thread()
            if local_srt_path is None:
                return False
        # Keep the currently loaded file path in sync so helpers like get_current_global()
        # can always parse the active filename.
        self.srt_file = local_srt_path
        self._extract_and_set_local_episode_metadata(local_srt_path)
        self.set_subtitle_display_data(local_srt_path, allow_eager_auto=allow_eager_auto)
        self.startup_needs_source = False
        descriptor = self.jimaku.descriptor_for_path(local_srt_path, self.config.get("JIMAKU_SOURCES"))
        if descriptor:
            descriptor = self.jimaku.series.describe_path(local_srt_path, descriptor, self.extract_season_episode_global)
        self.source_kind = "github" if self.remote_flag else ("jimaku" if descriptor else "local")
        self.source_descriptor = descriptor if self.source_kind == "jimaku" else None
        if self.source_kind == "jimaku":
            self.anime_folder_name = self.display_anime_name = descriptor["title"]
            season, episode, _absolute = self.jimaku.episode_for_path(
                local_srt_path, descriptor, self.extract_season_episode_global)
            if episode is not None:
                self.current_season, self.current_episode = season, episode
                self.is_movie = False
            if descriptor.get("episode_key") and self.jimaku.series.get(descriptor):
                selected = self.jimaku.series.resolve(descriptor)
                self.current_season, self.current_episode = selected["season"], selected["episode"]
            if descriptor.get("movie"):
                self.current_season = self.current_episode = None
                self.is_movie = True
        self.config.set_many({"LAST_SUBTITLE_SOURCE_KIND": self.source_kind,
                              "LAST_SUBTITLE_SOURCE_DESCRIPTOR": self.source_descriptor})
        sources = self.config.get("JIMAKU_SOURCES") or []
        source = next((row for row in sources if isinstance(row, dict)
                       and os.path.normcase(str(row.get("directory", ""))) == os.path.normcase(os.path.dirname(os.path.abspath(local_srt_path)))), None)
        if source and not self.remote_flag and not (descriptor and descriptor.get("series_id")):
            self.anime_folder_name = self.display_anime_name = source["title"]
            if source.get("movie"):
                self.current_season = self.current_episode = None
                self.is_movie = True
            self.config.set("LAST_ANIME_NAME", self.anime_folder_name)
            self.config.set("LAST_DISPLAY_ANIME_NAME", self.display_anime_name)
        if self.is_movie:
            logger.info(f"Loaded subtitle: Movie | {local_srt_path}")
        else:
            # Prefer global numbering if that's all we have (common for long-running shows).
            g = self.get_current_global()
            if self.current_season is not None and self.current_episode is not None:
                logger.info(f"Loaded subtitle: S{self.current_season}E{self.current_episode} | {local_srt_path}")
            elif g is not None:
                logger.info(f"Loaded subtitle: G{g} | {local_srt_path}")
            else:
                logger.info(f"Loaded subtitle: Episode | {local_srt_path}")

    def _choose_new_file_on_tk_thread(self) -> Optional[str]:
        root = getattr(tk, "_default_root", None)
        dispatcher = getattr(root, "_tk_main_thread_dispatcher", None) if root is not None else None
        if (
            root is not None
            and dispatcher is not None
            and threading.get_ident() != getattr(dispatcher, "owner_thread_id", None)
        ):
            return dispatch_to_tk_sync(root, self.choose_new_file)
        if threading.current_thread() is not threading.main_thread():
            raise RuntimeError("Cannot open the subtitle source dialog outside Tk's owner thread")
        return self.choose_new_file()

# -------------------------helpers-----------------------------
    def _extract_and_set_local_episode_metadata(self, local_path):
        if not self.remote_flag: #hardcoded certain local folder when not using cached files
            parts = local_path.replace("\\", "/").split("/")
            if "subs" in parts:
                self.anime_folder_name = parts[parts.index("subs") + 1]
            else:
                stem = os.path.splitext(os.path.basename(local_path))[0]
                name = re.sub(r"[._]+", " ", stem)
                name = re.split(r"\b(?:(?:19|20)\d{2}|\d{3,4}p|S\d+\s*E\d+|BluRay|WEBRip)\b", name, maxsplit=1, flags=re.I)[0]
                self.anime_folder_name = name.strip(" -[]") or stem
        if not getattr(self, "remote_flag", False):
            self.display_anime_name = self.anime_folder_name
        self.config.set("LAST_LOCAL_SRT_FILE", local_path)

        # Always parse from the filename (works for both fixed subs folder and runtime cache).
        s, e, g = self.extract_season_episode_global(os.path.basename(local_path))
        # If the file only has global numbering, treat that as the current "episode"
        # so the UI/controller doesn't label it as "Movie".
        if s is None and e is None and g is not None:
            self.current_season, self.current_episode = None, int(g)
        else:
            self.current_season, self.current_episode = s, e

        # Only treat as "movie" if we couldn't parse *any* episodic identifier.
        # (Global-only numbering like "- 123" is still episodic.)
        self.is_movie = (s is None and e is None and g is None)
        self._build_local_episode_map(local_path)

    def _build_local_episode_map(self, local_path=None):
        if local_path is None:
            # Allow callers to refresh the map without explicitly passing a path.
            local_path = getattr(self, "srt_file", None)
            if not local_path:
                return

        self.local_srt_dir = os.path.dirname(local_path)
        self.local_srt_files = []
        for fn in os.listdir(self.local_srt_dir):
            if not fn.lower().endswith(('.srt', '.ass', '.ssa')):
                continue
            path = os.path.join(self.local_srt_dir, fn)
            s, e, g = self.extract_season_episode_global(fn)
            if s is None and e is None and g is None:
                self._log_unparsed_filename(name=fn, path=path, reason="local_dir_scan")
            # Normalize global-only files so they behave like episodes in the UI.
            if s is None and e is None and g is not None:
                e = int(g)
            rec = {"name": fn, "path": path, "season": s, "episode": e, "global": g}
            self.local_srt_files.append(rec)
        def _sort_key(rec):
            g = rec.get("global")
            if g is not None:
                return (0, int(g), (rec.get("name") or ""))
            return (1, int(rec.get("season") or 0), int(rec.get("episode") or 0), rec.get("name") or "")
        self.local_srt_files.sort(key=_sort_key)

    def _subtitle_parse_config_signature(self) -> tuple:
        return (
            self._config_bool("SUBTITLE_AUTO_RUBY", False),
            str(self.config.get("SUBTITLE_SPEAKER_MODE") or ""),
            str(self.config.get("SUBTITLE_SPEAKER_TEMPLATE") or ""),
            self._config_bool("SUBTITLE_STRIP_PAREN_NOTES", True),
            self._config_bool("ANKI_SPLIT_KANJI_MORAS", False),
            self._config_float("DEFAULT_START_TIME", 0.0, minimum=0.0),
            self._config_float("AUTO_RUBY_EAGER_WINDOW_SEC", 180.0, minimum=0.0),
        )

    @staticmethod
    def _subtitle_file_identity_for_path(path: str) -> tuple:
        abs_path = os.path.abspath(str(path or ""))
        try:
            st = os.stat(abs_path)
            return (abs_path, int(st.st_mtime_ns), int(st.st_size))
        except Exception:
            return (abs_path, 0, 0)

    def _prepared_episode_key(self, local_path: str) -> tuple:
        return self._subtitle_file_identity_for_path(local_path) + self._subtitle_parse_config_signature()

    def _take_prepared_episode_payload(self, local_path: str) -> Optional[dict]:
        key = self._prepared_episode_key(local_path)
        with self._prepared_episode_lock:
            payload = self._prepared_episode_cache.get(key)
            if payload is not None:
                self._prepared_episode_cache.move_to_end(key)
            self._episode_prepare_seen.discard(key)
        return payload

    def prepare_subtitle_display(self, local_path):
        """Background callers reuse the same bounded, settings-scoped payload cache."""
        key = self._prepared_episode_key(local_path)
        payload = self._take_prepared_episode_payload(local_path)
        if payload is None:
            payload = self._build_subtitle_display_payload(local_path, allow_eager_auto=False)
            if key != self._prepared_episode_key(local_path):
                raise ValueError("Subtitle file or display settings changed while preparing it; try again")
            self._store_prepared_episode_payload(local_path, payload, key)
        return key, payload

    def _store_prepared_episode_payload(self, local_path: str, payload: dict, key: tuple) -> None:
        if self._shutdown_event.is_set():
            return
        if key != self._prepared_episode_key(local_path):
            return
        with self._prepared_episode_lock:
            self._prepared_episode_cache[key] = payload
            self._prepared_episode_cache.move_to_end(key)
            self._episode_prepare_seen.discard(key)
            while len(self._prepared_episode_cache) > 4:
                self._prepared_episode_cache.popitem(last=False)

    def _build_subtitle_display_payload(self, local_path: str, allow_eager_auto: bool = True) -> dict:
        from hashlib import sha256
        identity = self._subtitle_file_identity_for_path(local_path)
        raw = Path(local_path).read_bytes()
        source_hash = sha256(raw).hexdigest()
        subtitles = self.load_subtitles(local_path, raw=raw)

        auto_ruby_enabled = self._auto_ruby_enabled()
        # Cache repeated line parses inside one file load.
        # Keyed by (line_text, allow_auto) so source-only and auto-ruby variants can coexist.
        line_segment_cache: Dict[Tuple[str, bool], List[tuple[str, Optional[str]]]] = {}

        def _segments_for_line(line_text: str, allow_auto: bool) -> List[tuple[str, Optional[str]]]:
            cache_key = (line_text, bool(allow_auto))
            cached = line_segment_cache.get(cache_key)
            if cached is not None:
                return cached
            result = self._parse_ruby_segments(line_text, allow_auto=allow_auto)
            line_segment_cache[cache_key] = result if result else []
            return line_segment_cache[cache_key]

        display_data = []
        display_start_times = []
        display_end_times = []
        auto_ruby_ready_indices = set()
        
        # Use start time as a warm area for eager auto-ruby, lazy-load everything else on demand.
        try:
            start_time_threshold = float(self.config.get("DEFAULT_START_TIME") or 120.0)
        except Exception:
            start_time_threshold = 120.0
        try:
            eager_window_sec = float(self.config.get("AUTO_RUBY_EAGER_WINDOW_SEC") or 180.0)
        except Exception:
            eager_window_sec = 180.0
        eager_start = max(0.0, float(start_time_threshold) - 30.0)
        eager_end = float(start_time_threshold) + max(0.0, float(eager_window_sec))

        episode_start = time.time()

        speaker_inputs = self._join_split_speaker_labels(subtitles)
        for idx, sub in enumerate(subtitles):
            clean = self._clean_text(speaker_inputs.get(idx, sub.content))
            if not clean.strip():
                continue
            start_times = sub.start.total_seconds()
            lines = [l for l in clean.splitlines() if l.strip()]
            display_start_times.append(start_times)
            display_end_times.append(sub.end.total_seconds())
            allow_auto_for_idx = (not auto_ruby_enabled) or (
                bool(allow_eager_auto) and eager_start <= start_times <= eager_end
            )
            if not lines:
                top, bottom = [], []
            elif len(lines) == 1:
                top, bottom = [], _segments_for_line(lines[0], allow_auto=allow_auto_for_idx)
            else:
                top = _segments_for_line(lines[0], allow_auto=allow_auto_for_idx)
                # Keep the two-row overlay without discarding third/further
                # source lines (common in movie SRTs).
                bottom = _segments_for_line(" ".join(lines[1:]), allow_auto=allow_auto_for_idx)
            display_idx = len(display_data)
            display_data.append((clean, start_times, top, bottom))
            if allow_auto_for_idx:
                auto_ruby_ready_indices.add(int(display_idx))
        
        episode_time = time.time() - episode_start
        if identity != self._subtitle_file_identity_for_path(local_path):
            raise ValueError("Subtitle file changed while loading it; try again")
        return {
            "subtitles": subtitles,
            "display_data": display_data,
            "display_start_times": display_start_times,
            "display_end_times": display_end_times,
            "auto_ruby_ready_indices": auto_ruby_ready_indices,
            "episode_time": episode_time,
            "source_file_identity": identity,
            "source_content_hash": source_hash,
        }

    def _apply_subtitle_display_payload(self, payload: dict) -> None:
        self.subtitles = payload["subtitles"]
        self.display_data = payload["display_data"]
        self.display_start_times = payload["display_start_times"]
        self.display_end_times = payload.get("display_end_times") or self._display_end_times_from_subtitles()
        self._auto_ruby_ready_indices = payload["auto_ruby_ready_indices"]
        self.display_revision = getattr(self, "display_revision", 0) + 1
        self.display_file_identity = payload.get("source_file_identity")
        self.display_source_hash = payload.get("source_content_hash")
        episode_time = float(payload.get("episode_time", 0.0))
        if hasattr(self, '_ruby_stats'):
            self._ruby_stats["episode_load_times"].append(episode_time)
            # Reset stats for next episode
            self._ruby_stats["cache_hits"] = 0
            self._ruby_stats["cache_misses"] = 0
            self._ruby_stats["generator_calls"] = 0
            self._ruby_stats["generator_time"] = 0.0

    def _display_end_times_from_subtitles(self) -> List[float]:
        ends_by_start: Dict[float, List[float]] = defaultdict(list)
        for sub in getattr(self, "subtitles", []) or []:
            try:
                ends_by_start[sub.start.total_seconds()].append(sub.end.total_seconds())
            except Exception:
                continue
        end_times: List[float] = []
        for item in getattr(self, "display_data", []) or []:
            try:
                start_time = float(item[1])
            except Exception:
                continue
            values = ends_by_start.get(start_time)
            if values:
                end_times.append(values.pop(0))
        return end_times

    def set_subtitle_display_data(self, local_path, *, allow_eager_auto=True):
        local_path = self._ensure_subtitle_file_available(local_path)
        payload = self._take_prepared_episode_payload(local_path)
        if payload is None:
            payload = self._build_subtitle_display_payload(local_path, allow_eager_auto=allow_eager_auto)
            self._store_prepared_episode_payload(local_path, payload, self._prepared_episode_key(local_path))
        self._apply_subtitle_display_payload(payload)

    def load_subtitles(self, local_path: str, *, raw=None) -> List[srt.Subtitle]:
        return parse_subtitle_file(local_path, self._parse_ass_subtitles, raw=raw)

    def _ensure_subtitle_file_available(self, local_path: str) -> str:
        if not local_path or os.path.isfile(local_path):
            return local_path
        if not getattr(self, "remote_flag", False):
            return local_path

        item = self._find_remote_item_for_cache_path(local_path)
        if not item or not item.get("path"):
            logger.warning("Remote subtitle cache file is missing and no remote item matched it: %s", local_path)
            return local_path

        cache_path = self._remote_item_cache_path(
            item,
            fallback_season=item.get("season") if item.get("season") is not None else getattr(self, "current_season", None),
        ) or local_path
        if os.path.isfile(cache_path):
            if cache_path != getattr(self, "srt_file", None):
                self.srt_file = cache_path
            return cache_path

        try:
            logger.info("Remote subtitle cache file missing; redownloading: %s", cache_path)
            self._download_file(self._get_raw_url(item["path"]), cache_path)
        except Exception:
            logger.exception("Failed to redownload missing remote subtitle cache file: %s", cache_path)

        if os.path.isfile(cache_path):
            self.srt_file = cache_path
            return cache_path
        return local_path

    def _find_remote_item_for_cache_path(self, local_path: str) -> Optional[Dict]:
        if not getattr(self, "remote_flag", False):
            return None
        self._ensure_remote_episode_maps_available()

        basename = os.path.basename(str(local_path or ""))
        parsed_s, parsed_e, parsed_g = self.extract_season_episode_global(basename)
        remote_map = getattr(self, "remote_episode_map_global", None) or {}
        if parsed_g is not None:
            item = remote_map.get(int(parsed_g))
            if item:
                return item

        season_map = getattr(self, "remote_episode_map_season", None) or {}
        if parsed_s is not None and parsed_e is not None:
            for item in season_map.get(int(parsed_s), []):
                if item.get("episode") == int(parsed_e):
                    return item

        current_s = getattr(self, "current_season", None)
        current_e = getattr(self, "current_episode", None)
        if current_s is not None and current_e is not None:
            for item in season_map.get(int(current_s), []):
                if item.get("episode") == int(current_e):
                    return item

        try:
            current_g = self.get_current_global()
        except Exception:
            current_g = None
        if current_g is not None:
            item = remote_map.get(int(current_g))
            if item:
                return item

        normalized_basename = self.sanitize_filename(basename)
        remote_path = getattr(self, "remote_path", None)
        for item in self._iter_known_remote_items():
            item_path = item.get("path") or ""
            item_name = item.get("name") or os.path.basename(item_path)
            if remote_path and item_path == remote_path:
                return item
            if self.sanitize_filename(os.path.basename(item_path)) == normalized_basename:
                return item
            if self.sanitize_filename(item_name) == normalized_basename:
                return item

        if remote_path:
            return {
                "season": current_s,
                "episode": current_e,
                "global": current_g,
                "path": remote_path,
                "name": os.path.basename(remote_path),
            }
        return None

    def _ensure_remote_episode_maps_available(self) -> None:
        if getattr(self, "remote_episode_map_global", None) or getattr(self, "all_results_items", None):
            return
        try:
            self.build_remote_episode_maps()
        except Exception:
            logger.debug("Failed to build existing remote episode maps", exc_info=True)
        if getattr(self, "remote_episode_map_global", None) or getattr(self, "all_results_items", None):
            return
        try:
            self._create_remote_episode_map_per_season()
            self.build_remote_episode_maps()
        except Exception:
            logger.debug("Failed to rebuild remote episode maps for missing cache file", exc_info=True)

    def _iter_known_remote_items(self) -> List[Dict]:
        items: List[Dict] = []
        seen: set[str] = set()

        def add(item):
            if not isinstance(item, dict):
                return
            key = str(item.get("path") or item.get("name") or id(item))
            if key in seen:
                return
            seen.add(key)
            items.append(item)

        for item in (getattr(self, "remote_episode_map_global", None) or {}).values():
            add(item)
        for season_items in (getattr(self, "remote_episode_map_season", None) or {}).values():
            for item in season_items:
                add(item)
        for item in getattr(self, "all_results_items", None) or []:
            add(item)
        return items

    def _clean_text(self, text: str) -> str:
        # Some SRT exports retain ASS line/space escapes, including doubled
        # backslashes. Decode these before speaker/note cleanup and analysis.
        text = re.sub(r"\\+[Nn]", "\n", text or "")
        text = re.sub(r"\\+h", " ", text)
        cleaned = self.CLEAN_PATTERN.sub('', text)
        cleaned = normalize_ruby_spacing(self._clean_html_tags(cleaned))
        # Speaker labels can wrap before their closing bracket. Preserve the
        # following dialogue line breaks, joining only the leading label.
        prefix = re.match(r'^\s*([（(])([^（）()]{1,160})[）)]', cleaned)
        if prefix and '\n' in prefix.group(2) and self._looks_like_speaker_name(prefix.group(2)):
            cleaned = '(' + re.sub(r'\s+', ' ', prefix.group(2)).strip() + ')' + cleaned[prefix.end():]

        speaker_mode = str(self.config.get("SUBTITLE_SPEAKER_MODE") or "").strip().lower()
        if not speaker_mode:
            speaker_mode = "hide"
        elif speaker_mode in {"off", "none", "false", "0"}:
            speaker_mode = "hide"
        elif speaker_mode in {"source", "original"}:
            speaker_mode = "anime"
        elif speaker_mode not in {"hide", "anime", "template"}:
            speaker_mode = "hide"
        strip_paren_notes = self.config.get("SUBTITLE_STRIP_PAREN_NOTES")
        strip_paren_notes = True if strip_paren_notes is None else bool(strip_paren_notes)
        speaker_template = str(self.config.get("SUBTITLE_SPEAKER_TEMPLATE") or "{name}: ")

        out_lines = []
        for raw_line in cleaned.splitlines():
            line = (raw_line or "").strip()
            if not line:
                continue
            if strip_paren_notes and self._is_parenthetical_note_only(line):
                continue
            name, rest, anime_prefix = self._find_leading_speaker_label(line)
            if name is not None:
                if speaker_mode == "template" and name:
                    prefix = self._format_speaker_template(speaker_template, name)
                    separator = "" if prefix.endswith((" ", "\t", "\u3000")) else " "
                    line = f"{prefix}{separator}{rest}".strip() if rest else prefix.strip()
                elif speaker_mode == "anime" and anime_prefix:
                    line = f"{anime_prefix}{rest}".strip() if rest else anime_prefix
                else:
                    line = rest
            if strip_paren_notes and line:
                before_strip = line
                stripped = self._strip_parenthetical_notes(line, keep_ruby=True)
                if stripped != before_strip and self._is_residual_note_punctuation(stripped):
                    line = ""
                else:
                    line = stripped.strip()
            # Drop note-only lines after speaker normalization so line context stays aligned.
            if line and not (strip_paren_notes and self._is_parenthetical_note_only(line.strip())):
                out_lines.append(line)

        cleaned = "\n".join(out_lines)
        cleaned = cleaned.replace('«', '(').replace('»', ')')
        return cleaned.replace('&lrm;', '').replace('\u200e', '').strip()

    def _join_split_speaker_labels(self, subtitles):
        """Repair bounded, explicitly opened labels spanning adjacent cues."""
        replacements = {}
        for index, subtitle in enumerate(subtitles):
            if index in replacements:
                continue
            text = re.sub(r'\\+[Nn]', '\n', subtitle.content or '').lstrip()
            if not text.startswith(('（', '(')) or re.search(r'[）)]', text):
                continue
            name = text[1:]
            for following in range(index+1, min(index+4, len(subtitles))):
                cue = subtitles[following]
                if (cue.start-subtitles[following-1].end).total_seconds() > 2 or len(name) > 100:
                    break
                content = re.sub(r'\\+[Nn]', '\n', cue.content or '')
                if re.search(r'[（(]', content):
                    break
                closing = re.search(r'[）)]', content)
                if not closing:
                    name += ' ' + content
                    continue
                name += ' ' + content[:closing.start()]
                if self._looks_like_speaker_name(name):
                    for empty in range(index, following):
                        replacements[empty] = ''
                    replacements[following] = '(' + re.sub(r'\s+', ' ', name).strip() + ')' + content[closing.end():]
                break
        return replacements

    def _strip_parenthetical_notes(self, line: str, keep_ruby: bool) -> str:
        if not line:
            return ""
        parts = []
        cursor = 0
        for match in self.PAREN_NOTE_PATTERN.finditer(line):
            start, end = match.span()
            if start > cursor:
                parts.append(line[cursor:start])
            if keep_ruby and start > 0:
                prev_char = line[start - 1]
                if regex.match(r"\p{Han}", prev_char):
                    parts.append(match.group(0))
            cursor = end
        if cursor < len(line):
            parts.append(line[cursor:])
        return "".join(parts)

    @classmethod
    def _is_parenthetical_note_only(cls, text: str) -> bool:
        value = (text or "").strip()
        return bool(cls.PAREN_NOTE_PATTERN.fullmatch(value) and cls._is_parenthetical_note_text(value))

    @staticmethod
    def _is_residual_note_punctuation(text: str) -> bool:
        value = (text or "").strip()
        if not value:
            return False
        return bool(regex.fullmatch(r"[\p{P}\p{S}\s\u3000]+", value))

    @classmethod
    def _is_parenthetical_note_text(cls, text: str) -> bool:
        value = (text or "").strip()
        if not value:
            return False
        if len(value) >= 2 and value[0] in "(\uFF08" and value[-1] in ")\uFF09":
            value = value[1:-1].strip()
        if not value:
            return False
        compact = re.sub(r"[\s\u3000]+", "", value).casefold()
        if not compact:
            return False
        if compact in cls.PAREN_NOTE_EXACT:
            return True
        for hint in cls.PAREN_NOTE_HINTS:
            if hint and hint in compact:
                return True
        for suffix in cls.PAREN_NOTE_SUFFIXES:
            if suffix and len(compact) > len(suffix) and compact.endswith(suffix):
                return True
        return False

    def _clean_html_tags(self, text: str) -> str:
        return self.TAG_PATTERN.sub('', text)

    @staticmethod
    def _format_speaker_template(template: str, name: str) -> str:
        text = str(template or "{name}: ")
        if "{name}" not in text:
            text = text + "{name}"
        try:
            return text.format(name=name)
        except Exception:
            return f"{name}: "

    def _find_leading_speaker_label(self, line: str) -> Tuple[Optional[str], str, str]:
        current = (line or "").strip()
        if not current:
            return None, "", ""

        # Some subtitle lines have multiple leading (...) tags; we only treat tags
        # that look like an actual speaker label as speaker names.
        for _ in range(6):
            m = self.FULLWIDTH_SPEAKER_PATTERN.match(current) or self.SPEAKER_PATTERN.match(current)
            if not m:
                break
            candidate = (m.group("name") or "").strip()
            rest = (m.group("rest") or "").strip()
            if self._looks_like_speaker_name(candidate):
                dash = "-" if (m.group("dash") or "").strip() else ""
                return candidate, rest, f"{dash}\uFF08{candidate}\uFF09"
            if not rest or rest == current:
                break
            current = rest
        return None, (line or "").strip(), ""

    @classmethod
    def _looks_like_speaker_name(cls, text: str) -> bool:
        value = (text or "").strip()
        if not value:
            return False

        # Remove ruby placeholders from the name check (e.g. 刃牙«バキ»).
        normalized = regex.sub(r'«[^»]*»', '', value)
        normalized = re.sub(r'\s+', '', normalized)
        if not normalized:
            return False

        if len(normalized) > (64 if normalized.count('と') >= 2 or '・' in normalized else 30):
            return False

        lower = normalized.lower()
        if any(token in lower for token in ("sfx", "se", "bgm", "voice", "sound", "noise")):
            return False

        if any(hint in normalized for hint in cls.NON_SPEAKER_HINTS):
            return False

        return bool(regex.search(r'[\p{Han}\p{Hiragana}\p{Katakana}A-Za-z]', normalized))

    # ---------------------- ASS parsing (minimal) ----------------------
    ASS_OVERRIDE_TAG_RE = re.compile(r'\{[^}]*\}')

    def _ass_time_to_timedelta(self, ts: str) -> datetime.timedelta:
        """
        ASS timestamps are usually H:MM:SS.CS (centiseconds), but some files use 3-digit fractions.
        """
        ts = (ts or "").strip()
        # e.g. 0:01:23.45
        hms, dot, frac = ts.partition(".")
        parts = hms.split(":")
        if len(parts) != 3:
            raise ValueError(f"Invalid ASS timestamp: {ts!r}")
        h = int(parts[0]); m = int(parts[1]); s = int(parts[2])
        frac_val = 0.0
        if dot:
            frac = (frac or "").strip()
            if frac.isdigit():
                if len(frac) <= 2:
                    frac_val = int(frac) / 100.0
                else:
                    frac_val = int(frac) / 1000.0
        return datetime.timedelta(hours=h, minutes=m, seconds=s + frac_val)

    def _clean_ass_dialogue_text(self, text: str) -> str:
        """
        Strip ASS override tags and convert common escape sequences to plain text.
        """
        t = text or ""
        # Remove override tags like "{\\i1}" / "{\\pos(...)}"
        t = self.ASS_OVERRIDE_TAG_RE.sub("", t)
        # Line breaks and non-breaking spaces
        t = t.replace("\\N", "\n").replace("\\n", "\n").replace("\\h", " ")
        return t.strip()

    def _parse_ass_subtitles(self, text: str) -> List[srt.Subtitle]:
        """
        Parse an .ass/.ssa file into a list of srt.Subtitle objects.
        We only extract Start/End/Text from [Events] -> Dialogue lines.
        """
        if not text:
            return []

        in_events = False
        fmt_cols: List[str] = []
        idx_map: Dict[str, int] = {}
        subs: List[srt.Subtitle] = []
        out_idx = 1

        for raw_line in text.splitlines():
            line = raw_line.strip()
            if not line or line.startswith(";"):
                continue
            low = line.lower()
            if low.startswith("[events]"):
                in_events = True
                fmt_cols = []
                idx_map = {}
                continue
            if not in_events:
                continue

            if low.startswith("format:"):
                fmt = line.split(":", 1)[1]
                fmt_cols = [c.strip().lower() for c in fmt.split(",") if c.strip()]
                idx_map = {name: i for i, name in enumerate(fmt_cols)}
                continue

            if low.startswith("dialogue:") or low.startswith("comment:"):
                # Ignore Comment lines (same shape as Dialogue in many files).
                if low.startswith("comment:"):
                    continue

                payload = line.split(":", 1)[1].lstrip()

                # If the file didn't provide a Format line, fall back to the common V4+ format.
                if not idx_map:
                    fmt_cols = ["layer", "start", "end", "style", "name", "marginl", "marginr", "marginv", "effect", "text"]
                    idx_map = {name: i for i, name in enumerate(fmt_cols)}

                maxsplit = max(len(fmt_cols) - 1, 1)
                parts = payload.split(",", maxsplit=maxsplit)
                if len(parts) < len(fmt_cols):
                    # Malformed line; skip
                    continue

                try:
                    start_s = parts[idx_map["start"]].strip()
                    end_s = parts[idx_map["end"]].strip()
                    txt = parts[idx_map["text"]]
                except Exception:
                    continue

                try:
                    start = self._ass_time_to_timedelta(start_s)
                    end = self._ass_time_to_timedelta(end_s)
                except Exception:
                    continue

                content = self._clean_ass_dialogue_text(txt)
                if not content:
                    continue

                # Ensure ordering for duration computations; skip inverted cues.
                if end <= start:
                    continue

                subs.append(srt.Subtitle(index=out_idx, start=start, end=end, content=content))
                out_idx += 1

        subs.sort(key=lambda s: (s.start, s.end, s.index))
        return subs
     
    def _parse_ruby_segments(self, text: str, allow_auto: bool = True) -> List[tuple[str, Optional[str]]]:
        text = normalize_ruby_spacing(text)
        segments: List[tuple[str, Optional[str]]] = []
        last = 0
        found_ruby = False

        def append_plain(plain_text: str) -> None:
            if not plain_text:
                return
            auto = self._auto_ruby_segments(plain_text) if allow_auto else None
            if auto:
                segments.extend(auto)
            else:
                segments.append((plain_text, None))

        def source_ruby_segments(base_text: str, ruby_text: str) -> List[tuple[str, Optional[str]]]:
            generator = self._get_ruby_generator() if allow_auto else None
            reader = getattr(generator, "single_kanji_reading", None) if generator is not None else None
            if callable(reader):
                try:
                    split = split_furigana(
                        base_text,
                        ruby_text,
                        reader,
                        split_kanji_compounds=self._split_kanji_moras_enabled(),
                    )
                    if split:
                        return split
                except Exception:
                    logger.debug("Failed to split source ruby: %s[%s]", base_text, ruby_text, exc_info=True)
            return [(base_text, ruby_text)]

        for m in self.RUBY_PATTERN.finditer(text):
            found_ruby = True
            plain = text[last:m.start()]
            append_plain(plain)
            segments.extend(source_ruby_segments(m.group(1), m.group(2)))
            last = m.end()
        tail = text[last:]
        append_plain(tail)
        if found_ruby:
            return segments

        auto = self._auto_ruby_segments(text) if allow_auto else None
        if auto:
            return auto
        return segments

    def _auto_ruby_enabled(self) -> bool:
        try:
            return bool(self.config.get("SUBTITLE_AUTO_RUBY") or False)
        except Exception:
            return False

    def _split_kanji_moras_enabled(self) -> bool:
        try:
            return bool(self.config.get("ANKI_SPLIT_KANJI_MORAS") or False)
        except Exception:
            return False

    def _get_ruby_generator(self) -> Optional[AddonRubyGenerator]:
        if self._ruby_generator is not None or self._ruby_generator_failed:
            return self._ruby_generator
        try:
            self._ruby_generator = AddonRubyGenerator()
        except Exception:
            self._ruby_generator_failed = True
        return self._ruby_generator

    def _auto_ruby_segments(self, text: str) -> Optional[List[tuple[str, Optional[str]]]]:
        if not self._auto_ruby_enabled():
            return None
        if not text or ("[" in text and "]" in text):
            return None
        if not regex.search(r"\p{Han}|[\u30A0-\u30FF\u30FC]", text or ""):
            return None

        lock = getattr(self, "_auto_ruby_lock", None)
        if lock is None:
            lock = threading.Lock()
            self._auto_ruby_lock = lock
        with lock:
            return self._auto_ruby_segments_locked(text)

    def _auto_ruby_segments_locked(self, text: str) -> Optional[List[tuple[str, Optional[str]]]]:
        cache = getattr(self, "_auto_ruby_cache", None)
        if cache is None:
            cache = {}
            self._auto_ruby_cache = cache
        cache_key = (text, self._split_kanji_moras_enabled())
        cached = cache.get(cache_key)
        if cached is self._AUTO_RUBY_CACHE_MISS:
            self._ruby_stats["cache_misses"] += 1
            return None
        if cached is not None:
            self._ruby_stats["cache_hits"] += 1
            return [tuple(seg) for seg in cached]

        generator = self._get_ruby_generator()
        if generator is None:
            return None
        
        # Time the generator call
        gen_start = time.time()
        try:
            segments = generator.segments(
                text,
                split_kanji_compounds=self._split_kanji_moras_enabled(),
            )
        except Exception:
            return None
        gen_end = time.time()
        
        self._ruby_stats["generator_calls"] += 1
        self._ruby_stats["generator_time"] += (gen_end - gen_start)
        
        if not segments:
            cache[cache_key] = self._AUTO_RUBY_CACHE_MISS
            return None
        if any(ruby for _base, ruby in segments):
            cached_segments = tuple((base, ruby) for base, ruby in segments)
            cache[cache_key] = cached_segments
            while len(cache) > int(self.AUTO_RUBY_CACHE_LIMIT):
                try:
                    cache.pop(next(iter(cache)))
                except Exception:
                    break
            return [tuple(seg) for seg in cached_segments]
        cache[cache_key] = self._AUTO_RUBY_CACHE_MISS
        return None

    def ensure_auto_ruby_for_index(self, idx: int) -> None:
        """
        Lazily enrich one subtitle cue with auto-ruby.
        Used by the controller right before rendering to avoid full-episode MeCab work on episode switch.
        """
        if not self._auto_ruby_enabled():
            return
        if idx is None:
            return
        try:
            i = int(idx)
        except Exception:
            return
        if i < 0 or i >= len(getattr(self, "display_data", [])):
            return

        ready = getattr(self, "_auto_ruby_ready_indices", None)
        if ready is None:
            ready = set()
            self._auto_ruby_ready_indices = ready
        if i in ready:
            return

        source_data = self.display_data
        source_ready = ready
        clean, start_times, top, bottom = source_data[i]
        lines = [l for l in (clean or "").splitlines() if l.strip()]
        if not lines:
            ready.add(i)
            return

        if len(lines) == 1:
            new_top, new_bottom = [], self._parse_ruby_segments(lines[0], allow_auto=True)
        else:
            new_top = self._parse_ruby_segments(lines[0], allow_auto=True)
            new_bottom = self._parse_ruby_segments(lines[1], allow_auto=True)

        if self.display_data is not source_data or self._auto_ruby_ready_indices is not source_ready:
            return  # An old episode's background result cannot replace the new one.
        source_data[i] = (clean, start_times, new_top, new_bottom)
        self._invalidate_geometry_cache()
        ready.add(i)

    def _process_ruby_batch(self, line_texts: List[str], line_segment_cache: Dict[str, List[tuple[str, Optional[str]]]]) -> List[List[tuple[str, Optional[str]]]]:
        """
        Process multiple lines with caching. This is NOT used with threading anymore
        but kept for any potential future use.
        """
        results = []
        for line_text in line_texts:
            # Check cache first
            cached = line_segment_cache.get(line_text)
            if cached is not None:
                results.append(cached)
                continue
            
            # Parse ruby
            parsed = self._parse_ruby_segments(line_text)
            line_segment_cache[line_text] = parsed
            results.append(parsed)
        
        return results

    def _process_all_ruby_async(self, sub_metadata: List[Dict], 
                                 line_segment_cache: Dict[str, List[tuple[str, Optional[str]]]],
                                 start_time_threshold: float,
                                 load_id: int) -> None:
        """
        Process ruby for all subtitles asynchronously in background.
        Prioritizes lines >= start_time_threshold, then processes others.
        This runs in a separate thread so it doesn't block the main thread.
        """
        from concurrent.futures import ThreadPoolExecutor, as_completed
        
        # Exit early if outdated
        if load_id != self._ruby_load_id:
            return
        
        def _process_line(line_text: str) -> List[tuple[str, Optional[str]]]:
            """Process a single line through ruby generator."""
            # Check if we're still the current load
            if load_id != self._ruby_load_id:
                return []
            
            cached = line_segment_cache.get(line_text)
            if cached is not None:
                return cached
            
            try:
                parsed = self._parse_ruby_segments(line_text)
                line_segment_cache[line_text] = parsed
                return parsed
            except Exception:
                return []
        
        # Collect all lines with priority markers
        priority_tasks = []  # (line_text, sub_idx, position) for lines >= start_time
        background_tasks = []  # (line_text, sub_idx, position) for lines < start_time
        
        for idx, metadata in enumerate(sub_metadata):
            if load_id != self._ruby_load_id:
                return
            
            lines = metadata['lines']
            start_times = metadata['start_times']
            
            if not lines:
                continue
            
            # Split by priority based on start time
            is_priority = start_times >= start_time_threshold
            task_list = priority_tasks if is_priority else background_tasks
            
            if len(lines) >= 1:
                task_list.append((lines[0], idx, 'top'))
            if len(lines) >= 2:
                task_list.append((lines[1], idx, 'bottom'))
        
        # Use thread pool (4 workers) - process priority first, then background
        with ThreadPoolExecutor(max_workers=4) as executor:
            all_tasks = priority_tasks + background_tasks
            future_map = {
                executor.submit(_process_line, line_text): (sub_idx, position)
                for line_text, sub_idx, position in all_tasks
            }
            
            for future in as_completed(future_map):
                # Check if load is outdated
                if load_id != self._ruby_load_id:
                    return
                
                try:
                    sub_idx, position = future_map[future]
                    segments = future.result()
                    # Update display_data directly
                    if 0 <= sub_idx < len(self.display_data):
                        clean, start_times, top, bottom = self.display_data[sub_idx]
                        if position == 'top':
                            self.display_data[sub_idx] = (clean, start_times, segments, bottom)
                        else:
                            self.display_data[sub_idx] = (clean, start_times, top, segments)
                except Exception:
                    pass  # Silently handle errors in background thread
# -------------------------helpers-----------------------------

# ---------------------- get data -------------------------
    def get_anime_name(self)-> Optional[str]: return self.anime_folder_name
    def get_display_anime_name(self) -> Optional[str]:
        return getattr(self, "display_anime_name", None) or self.anime_folder_name
    def get_subtitle_display_data(self): return self.display_data
    def get_subtitle_geometry(self): return self.calculate_geometry()

    @staticmethod
    def _freeze_segments_for_cache(segments) -> tuple:
        return freeze_segments_for_cache(segments)

    def _subtitle_geometry_style_key(self) -> tuple:
        return (
            self.config.get("SUBTITLE_FONT") or "Arial",
            self._config_int("SUBTITLE_FONT_SIZE", 18, minimum=1),
            self._config_int("SUBTITLE_WRAP_LIMIT_PX", 0, minimum=0),
            self._config_bool("SUBTITLE_AUTO_RUBY", False),
            self._config_bool("ANKI_SPLIT_KANJI_MORAS", False),
            str(self.config.get("SUBTITLE_SPEAKER_MODE") or ""),
            str(self.config.get("SUBTITLE_SPEAKER_TEMPLATE") or ""),
            self._config_bool("SUBTITLE_STRIP_PAREN_NOTES", True),
        )

    def _current_subtitle_file_identity(self) -> tuple:
        path = os.path.abspath(str(getattr(self, "srt_file", "") or ""))
        try:
            st = os.stat(path)
            return (path, int(st.st_mtime_ns), int(st.st_size))
        except Exception:
            return (path, 0, 0)

    def _geometry_cache_key(self) -> tuple:
        return self._current_subtitle_file_identity() + self._subtitle_geometry_style_key()

    @staticmethod
    def _line_score(segments) -> int:
        return sum(len(base or "") + len(ruby or "") for base, ruby in (segments or ()))

    def _candidate_geometry_lines(self):
        try:
            candidate_limit = self._config_int("SUBTITLE_GEOMETRY_CANDIDATE_LINES", 32, minimum=0, maximum=500)
        except Exception:
            candidate_limit = 32

        lines = []
        for _clean, _time, top, bottom in getattr(self, "display_data", []) or []:
            for segments in (top, bottom):
                if segments:
                    lines.append((self._line_score(segments), segments))

        if candidate_limit <= 0 or len(lines) <= candidate_limit:
            return [segments for _score, segments in lines]
        return [segments for _score, segments in heapq.nlargest(candidate_limit, lines, key=lambda item: item[0])]

    def _remember_geometry(self, key: tuple, value: tuple[int, int]) -> tuple[int, int]:
        cache = getattr(self, "_geometry_cache", None)
        if cache is None:
            cache = OrderedDict()
            self._geometry_cache = cache
        cache[key] = value
        cache.move_to_end(key)
        while len(cache) > self.GEOMETRY_CACHE_LIMIT:
            cache.popitem(last=False)
        return value

    def _invalidate_geometry_cache(self) -> None:
        cache = getattr(self, "_geometry_cache", None)
        if cache is not None:
            cache.clear()

    def _get_cached_geometry(self, key: tuple):
        cache = getattr(self, "_geometry_cache", None)
        if not cache:
            return None
        value = cache.get(key)
        if value is not None:
            cache.move_to_end(key)
        return value

    def calculate_geometry_for_longest_lines(self, top_n: int = 10):

        def line_score(segments):
            return sum(len(base or "") + len(ruby or "") for base, ruby in segments)

        lines = []
        for clean, start_time, top, bottom in self.display_data:
            for segments in (top, bottom):
                if segments:
                    lines.append((line_score(segments), start_time, segments))

        if not lines:
            return self.calculate_geometry()

        top_lines = heapq.nlargest(top_n, lines, key=lambda item: item[0])
        font, ruby_font = self._get_subtitle_fonts()
        max_width = 0
        for _, _, segments in top_lines:
            if self._auto_ruby_enabled() and not any(ruby for _, ruby in segments):
                line_text = "".join(base for base, _ in segments)
                parsed = self._parse_ruby_segments(line_text, allow_auto=True)
                if parsed:
                    segments = parsed
            width = self._measure_line_width(segments, font, ruby_font)
            max_width = max(max_width, width)

        return self._geometry_from_measured_width(max_width)

    def _get_subtitle_fonts(self):
        family = self.config.get("SUBTITLE_FONT") or "Arial"
        size = self.config.get("SUBTITLE_FONT_SIZE") or 18
        try:
            size = int(size)
        except Exception:
            size = 18
        key = (family, size, "bold")
        if self._font_cache_key != key or self._cached_font is None or self._cached_ruby_font is None:
            self._cached_font = tkFont.Font(family=family, size=size, weight="bold")
            self._cached_ruby_font = tkFont.Font(
                family=self._cached_font.actual("family"),
                size=int(self._cached_font.actual("size") * 0.6),
                weight="bold",
            )
            self._font_cache_key = key
        return self._cached_font, self._cached_ruby_font

    def _measure_line_width(self, segments, font, ruby_font):
        font_key = self._font_cache_key or ("", 0, "")
        cache_key = (font_key, self._freeze_segments_for_cache(segments))
        cache = getattr(self, "_line_width_cache", None)
        if cache is None:
            cache = OrderedDict()
            self._line_width_cache = cache
        cached = cache.get(cache_key)
        if cached is not None:
            cache.move_to_end(cache_key)
            return cached

        width = 0
        for base, ruby in segments:
            base_w = font.measure(base)
            ruby_w = ruby_font.measure(ruby) if ruby else 0
            width += max(base_w, ruby_w)
        cache[cache_key] = width
        cache.move_to_end(cache_key)
        while len(cache) > self.LINE_WIDTH_CACHE_LIMIT:
            cache.popitem(last=False)
        return width

    def _geometry_from_measured_width(self, max_width):
        font, _ = self._get_subtitle_fonts()
        try:
            wrap_limit_px = int(self.config.get("SUBTITLE_WRAP_LIMIT_PX") or 0)
        except Exception:
            wrap_limit_px = 0
        return subtitle_geometry_from_measured_width(font, max_width, wrap_limit_px)

    def _calculate_geometry_from_line_segments(self, segments):
        font, ruby_font = self._get_subtitle_fonts()
        max_width = self._measure_line_width(segments, font, ruby_font)
        return self._geometry_from_measured_width(max_width)

    def calculate_geometry_for_display_lines(self, *lines):
        font, ruby_font = self._get_subtitle_fonts()
        max_width = 0
        for segments in lines:
            if segments:
                max_width = max(max_width, self._measure_line_width(segments, font, ruby_font))
        return self._geometry_from_measured_width(max_width)

    def get_episode_metadata(self): return (self.github_owner, self.github_repo, self.remote_path,
                                            self.anime_folder_name, self.file_name, self.current_season, self.current_episode)
    def get_total_duration(self) -> float:
        return max((subtitle.end.total_seconds() for subtitle in self.subtitles), default=0.0)
    def get_current_season(self) -> int: return self.current_season
    def get_current_episode(self) -> int: return self.current_episode
# ---------------------- get data -------------------------
#endregion ------------------------------local handling-----------------------------------

#region -------------------------episode / season switching-----------------------------
    def _load_local_record(self, rec: dict) -> bool:
        """
        Given a rec from self.local_srt_files, load it and update current state.
        Returns True on success.
        """
        if not rec or not rec.get("path") or not os.path.isfile(rec["path"]):
            return False
        try:
            self._load_local_and_process(rec["path"])
            # _load_local_and_process already parses the filename and sets current_season/current_episode.
            # Only override if the record provides concrete metadata (and normalize global-only files).
            if rec.get("season") is not None:
                self.current_season = rec.get("season")
            if rec.get("episode") is not None:
                self.current_episode = rec.get("episode")
            elif rec.get("global") is not None and self.current_episode is None:
                self.current_episode = int(rec.get("global"))
            self.srt_file = rec["path"]
            if getattr(self, "remote_flag", False):
                try:
                    self._sync_remote_url_to_current_episode(rec)
                except Exception:
                    logger.exception("Failed to sync remote URL after loading local record")
            return True
        except Exception:
            logger.exception("Failed to load local subtitle: %s", rec.get("path"))
            return False

    def _sync_remote_url_to_current_episode(self, rec: Optional[Dict] = None) -> None:
        """
        Keep remote_url/remote_path aligned with the currently loaded episode.
        This allows startup to resume the same episode via LAST_GITHUB_URL even when cache is cleared on exit.
        """
        if not getattr(self, "remote_flag", False):
            return

        owner = getattr(self, "github_owner", None)
        repo = getattr(self, "github_repo", None)
        ref = getattr(self, "github_ref", None)
        if not (owner and repo and ref):
            return

        item = None
        remote_map = getattr(self, "remote_episode_map_global", None) or {}

        g = None
        if isinstance(rec, dict):
            try:
                if rec.get("global") is not None:
                    g = int(rec.get("global"))
            except Exception:
                g = None
        if g is None:
            try:
                g = self.get_current_global()
            except Exception:
                g = None
        if g is not None:
            item = remote_map.get(int(g))

        if item is None:
            s = None
            e = None
            if isinstance(rec, dict):
                s = rec.get("season")
                e = rec.get("episode")
            if s is None:
                s = getattr(self, "current_season", None)
            if e is None:
                e = getattr(self, "current_episode", None)
            season_map = getattr(self, "remote_episode_map_season", None) or {}
            if s is not None and e is not None:
                for it in season_map.get(int(s), []):
                    if it.get("episode") == int(e):
                        item = it
                        break

        remote_path = None
        if item and item.get("path"):
            remote_path = item.get("path")
        elif getattr(self, "remote_path", None):
            remote_path = self.remote_path
        if not remote_path:
            return

        self.remote_path = remote_path
        self._update_display_anime_name_from_remote_path(remote_path)
        self.remote_url = f"https://github.com/{owner}/{repo}/blob/{ref}/{remote_path}"

    def change_episode(
        self,
        action: str,
        raw: Optional[int] = None,
        target_season: Optional[int] = None,
    ) -> Tuple[Optional[int], Optional[int]]:
        if self.source_kind == "jimaku":
            # Downloads are requested asynchronously by EpisodeController.
            return self.current_season, self.current_episode
        if self.remote_flag:
            return self.change_episode_remote(action, raw, target_season)
        return self.change_episode_local(action, raw, target_season)

    def change_episode_local(
        self,
        action: str,
        raw: Optional[int] = None,
        target_season: Optional[int] = None,
    ) -> Tuple[Optional[int], Optional[int]]:
        if not getattr(self, "local_srt_files", None):
            self._build_local_episode_map()

        cur_s = getattr(self, "current_season", None)
        cur_e = getattr(self, "current_episode", None)
        cur_g = None
        try:
            cur_g = self.get_current_global()
        except Exception:
            # fallback parsing from filename
            if getattr(self, "srt_file", None):
                _, _, cur_g = self.extract_season_episode_global(os.path.basename(self.srt_file))

        # helper to find by global or by (s,e)
        def find_by_global(g):
            if g is None:
                return None
            for rec in self.local_srt_files:
                if rec.get("global") == g:
                    return rec
            return None

        def find_by_local(s, e):
            for rec in self.local_srt_files:
                if rec.get("season") == s and rec.get("episode") == e:
                    return rec
            return None

        target_rec = None
        if action == "inc":
            # prefer global step if available
            if cur_g is not None:
                globals_sorted = sorted({int(r.get("global")) for r in self.local_srt_files if r.get("global") is not None})
                _, next_g = self._prev_next_in_sorted(globals_sorted, int(cur_g))
                if next_g is not None:
                    target_rec = find_by_global(next_g)
            if target_rec is None and cur_s is not None and cur_e is not None:
                season_eps = sorted({int(r.get("episode")) for r in self.local_srt_files if r.get("season") == cur_s and r.get("episode") is not None})
                _, next_e = self._prev_next_in_sorted(season_eps, int(cur_e))
                if next_e is not None:
                    target_rec = find_by_local(cur_s, next_e)

        elif action == "dec":
            if cur_g is not None:
                globals_sorted = sorted({int(r.get("global")) for r in self.local_srt_files if r.get("global") is not None})
                prev_g, _ = self._prev_next_in_sorted(globals_sorted, int(cur_g))
                if prev_g is not None:
                    target_rec = find_by_global(prev_g)
            if target_rec is None and cur_s is not None and cur_e is not None and cur_e > 1:
                season_eps = sorted({int(r.get("episode")) for r in self.local_srt_files if r.get("season") == cur_s and r.get("episode") is not None})
                prev_e, _ = self._prev_next_in_sorted(season_eps, int(cur_e))
                if prev_e is not None:
                    target_rec = find_by_local(cur_s, prev_e)

        elif action == "set":
            if not (isinstance(raw, int) and raw > 0):
                return self.current_season, self.current_episode
            if target_season is not None:
                target_rec = find_by_local(int(target_season), raw)
            # interpret as local episode in current season first
            if target_rec is None:
                if cur_s is not None:
                    target_rec = find_by_local(cur_s, raw)
            # if that failed, also check whether raw matches a global index
            if target_rec is None:
                target_rec = find_by_global(raw)

        else:
            return self.current_season, self.current_episode

        if target_rec:
            if self._load_local_record(target_rec):
                return self.current_season, self.current_episode
            # if load fails, fall through to warn

        # not found locally -> warn user (no downloads in local mode)
        message = f"Episode not found in local folder: action={action}, value={raw}"
        logger.info(message)

        return self.current_season, self.current_episode

    def _prev_next_in_sorted(self, sorted_values: List[int], current: int) -> Tuple[Optional[int], Optional[int]]:
        """
        Given a sorted list of ints and a current value, return (prev, next) values.
        If current is not in the list, we return neighbors around the insertion point.
        """
        if not sorted_values:
            return None, None
        cur = int(current)
        idx = bisect.bisect_left(sorted_values, cur)
        prev_val = sorted_values[idx - 1] if idx > 0 else None

        # If current exists in the list, "next" should be the element after it.
        if idx < len(sorted_values) and sorted_values[idx] == cur:
            idx += 1
        next_val = sorted_values[idx] if idx < len(sorted_values) else None
        return prev_val, next_val

    def get_episode_nav_state(self) -> Tuple[bool, bool, bool]:
        """
        Returns (can_dec, can_inc, is_movie) for UI.
        We only disable buttons when we *know* there is no prev/next episode from the current maps/index.
        """
        if self.source_kind == "jimaku" and not self.is_movie:
            if self.source_descriptor and self.source_descriptor.get("episode_key") and self.jimaku.series.get(self.source_descriptor):
                record = self.jimaku.series.get(self.source_descriptor)
                rows = self.jimaku.series.episodes(record)
                index = next((i for i, row in enumerate(rows) if row["key"] == self.source_descriptor["episode_key"]), 0)
                return index > 0, index < len(rows)-1 or not record["parts"][-1]["end_confirmed"], False
            values = self.get_episode_dropdown_values()
            current = self.get_current_global() or self.current_episode or 0
            return any(value < current for value in values), any(value > current for value in values), False
        if getattr(self, "is_movie", False):
            return False, False, True

        # Remote mode: prefer the remote global map if available.
        if getattr(self, "remote_flag", False):
            m = getattr(self, "remote_episode_map_global", None)
            if isinstance(m, dict) and m:
                cur_g = None
                try:
                    cur_g = self.get_current_global()
                except Exception:
                    cur_g = None
                if cur_g is not None:
                    keys = sorted(int(k) for k in m.keys())
                    prev_g, next_g = self._prev_next_in_sorted(keys, int(cur_g))
                    return (prev_g is not None), (next_g is not None), False
            # Unknown -> don't block UI.
            return True, True, False

        # Local mode: base decision on the local index if available.
        if not getattr(self, "local_srt_files", None):
            try:
                self._build_local_episode_map()
            except Exception:
                return True, True, False

        cur_g = None
        try:
            cur_g = self.get_current_global()
        except Exception:
            cur_g = None

        if cur_g is not None:
            globals_sorted = sorted({int(r.get("global")) for r in self.local_srt_files if r.get("global") is not None})
            prev_g, next_g = self._prev_next_in_sorted(globals_sorted, int(cur_g))
            return (prev_g is not None), (next_g is not None), False

        cur_s = getattr(self, "current_season", None)
        cur_e = getattr(self, "current_episode", None)
        if cur_s is not None and cur_e is not None:
            season_eps = sorted({int(r.get("episode")) for r in self.local_srt_files if r.get("season") == cur_s and r.get("episode") is not None})
            prev_e, next_e = self._prev_next_in_sorted(season_eps, int(cur_e))
            return (prev_e is not None), (next_e is not None), False

        return True, True, False

    def get_episode_dropdown_values(self) -> List[int]:
        """
        Values for the episode dropdown (combobox).

        Remote mode: show *all* global episodes from the remote episode map (even if not downloaded yet).
        Local mode: show global episodes if available, otherwise local episodes (prefer current season).
        """
        if self.source_kind == "jimaku":
            if (self.source_descriptor or {}).get("series_separate"):
                return sorted({row["episode"] for row in self.jimaku.cached_candidates(
                    self.source_descriptor, self.extract_season_episode_global)
                    if row["season"] == self.current_season and row["episode"] is not None})
            return sorted({row.get("global") or row["episode"] for row in self.jimaku.cached_candidates(
                self.source_descriptor, self.extract_season_episode_global)
                if row.get("global") or row.get("episode")})
        # Remote: prefer complete global map.
        if getattr(self, "remote_flag", False):
            m = getattr(self, "remote_episode_map_global", None)
            if not isinstance(m, dict) or not m:
                try:
                    self.build_remote_episode_maps()
                except Exception:
                    pass
                m = getattr(self, "remote_episode_map_global", None)
            if isinstance(m, dict) and m:
                try:
                    return sorted(int(k) for k in m.keys())
                except Exception:
                    pass

        # Local fallback: index available local/cache files.
        if not getattr(self, "local_srt_files", None):
            try:
                if getattr(self, "remote_flag", False):
                    self.update_local_srt_files()
                else:
                    self._build_local_episode_map()
            except Exception:
                pass

        lst = getattr(self, "local_srt_files", None) or []
        try:
            globals_sorted = sorted({int(r.get("global")) for r in lst if r.get("global") is not None})
        except Exception:
            globals_sorted = []
        if globals_sorted:
            return globals_sorted

        cur_s = getattr(self, "current_season", None)
        if cur_s is not None:
            try:
                eps = sorted({int(r.get("episode")) for r in lst if r.get("season") == cur_s and r.get("episode") is not None})
            except Exception:
                eps = []
            if eps:
                return eps

        try:
            return sorted({int(r.get("episode")) for r in lst if r.get("episode") is not None})
        except Exception:
            return []

    @staticmethod
    def _episode_dropdown_label(global_value, season, episode) -> str:
        try:
            display = int(global_value)
        except Exception:
            try:
                display = int(episode)
            except Exception:
                display = str(global_value or episode or "")
        if season is not None and episode is not None:
            try:
                return f"{display} (S{int(season)}E{int(episode)})"
            except Exception:
                return f"{display} (S{season}E{episode})"
        return str(display)

    def get_episode_dropdown_items(self) -> List[dict]:
        """
        Rich dropdown rows for UI display. The plain integer API above remains
        available for older callers/tests.
        """
        if self.source_kind == "jimaku":
            record = self.jimaku.series.get(self.source_descriptor)
            if record:
                return [{"label": row["label"], "value": row["key"]} for row in self.jimaku.series.episodes(record)]
            return [{"label": str(value), "value": value} for value in self.get_episode_dropdown_values()]
        items: List[dict] = []

        def add(global_value, season, episode, name=""):
            key = (
                int(global_value) if global_value is not None else None,
                int(season) if season is not None else None,
                int(episode) if episode is not None else None,
            )
            if key in seen:
                return
            seen.add(key)
            label = self._episode_dropdown_label(global_value, season, episode)
            items.append(
                {
                    "label": label,
                    "value": key[0] if key[0] is not None else key[2],
                    "global": key[0],
                    "season": key[1],
                    "episode": key[2],
                    "name": name or "",
                }
            )

        seen = set()
        if getattr(self, "remote_flag", False):
            m = getattr(self, "remote_episode_map_global", None)
            if not isinstance(m, dict) or not m:
                try:
                    self.build_remote_episode_maps()
                except Exception:
                    pass
                m = getattr(self, "remote_episode_map_global", None)
            if isinstance(m, dict) and m:
                for g in sorted(int(k) for k in m.keys()):
                    rec = m.get(g) or {}
                    add(g, rec.get("season"), rec.get("episode"), rec.get("name") or "")
                if items:
                    return items

        if not getattr(self, "local_srt_files", None):
            try:
                if getattr(self, "remote_flag", False):
                    self.update_local_srt_files()
                else:
                    self._build_local_episode_map()
            except Exception:
                pass

        for rec in getattr(self, "local_srt_files", None) or []:
            add(rec.get("global"), rec.get("season"), rec.get("episode"), rec.get("name") or "")

        if items:
            return sorted(
                items,
                key=lambda item: (
                    item.get("global") is None,
                    int(item.get("global") or item.get("episode") or 0),
                    int(item.get("season") or 0),
                    int(item.get("episode") or 0),
                ),
            )

        return [
            {
                "label": str(v),
                "value": int(v),
                "global": int(v),
                "season": None,
                "episode": None,
                "name": "",
            }
            for v in self.get_episode_dropdown_values()
        ]

    def get_current_episode_label(self) -> str:
        if (self.source_kind == "jimaku" and (self.source_descriptor or {}).get("episode_key")
                and self.jimaku.series.get(self.source_descriptor)):
            return self.jimaku.series.resolve(self.source_descriptor)["label"]
        if getattr(self, "current_episode", None) is None:
            return "Movie"
        season = getattr(self, "current_season", None)
        episode = getattr(self, "current_episode", None)
        global_value = None
        try:
            global_value = self.get_current_global()
        except Exception:
            global_value = None
        return self._episode_dropdown_label(global_value if global_value is not None else episode, season, episode)

    def change_episode_remote(
        self,
        action: str,
        raw: Optional[int] = None,
        target_season: Optional[int] = None,
    ) -> Tuple[Optional[int], Optional[int]]:
        """
        Remote switching: first try to find the file in the local index. If missing, trigger a
        focused windowed download around the target/global (synchronously), refresh local index,
        then load if available. If still missing, show a warning.
        """
        # local_srt_files is optional in remote mode; avoid expensive full-cache scans here.
        if not isinstance(getattr(self, "local_srt_files", None), list):
            self.local_srt_files = []

        # ensure remote maps exist (for global<->local mapping and download lists)
        if not getattr(self, "remote_episode_map_global", None):
            overlay = None
            try:
                root = getattr(tk, "_default_root", None)
                if root is not None:
                    overlay = LoadingOverlay(
                        root,
                        text="Searching GitHub...",
                        anchor_window=root,
                        y_offset=0,
                    )
                if not getattr(self, "all_results_items", None):
                    self._create_remote_episode_map_per_season()
                self.build_remote_episode_maps()
            except Exception:
                logger.exception("Failed to build remote maps in change_episode_remote")
            finally:
                if overlay:
                    overlay.close()

        cur_s = getattr(self, "current_season", None)
        cur_e = getattr(self, "current_episode", None)
        cur_g = self.get_current_global()

        # helpers to locate rec
        def find_by_global(g):
            for rec in self.local_srt_files:
                if rec.get("global") == g:
                    return rec
            return None

        def find_by_local(s, e):
            for rec in self.local_srt_files:
                if rec.get("season") == s and rec.get("episode") == e:
                    return rec
            return None

        # resolve intended target global/season/episode similar to local function
        target_global = None
        target_s = None
        target_e = None

        if action == "inc":
            if cur_g is not None:
                # Prefer stepping to the next *available* global episode in the remote map.
                target_global = None
                try:
                    keys = sorted(int(k) for k in getattr(self, "remote_episode_map_global", {}).keys())
                    _, next_g = self._prev_next_in_sorted(keys, int(cur_g))
                    target_global = next_g
                except Exception:
                    target_global = int(cur_g) + 1

                if target_global is None:
                    logger.info("No next episode available (global %s).", cur_g)
                    return self.current_season, self.current_episode

                target_rec = find_by_global(target_global)
                if target_rec:
                    if self._load_local_record(target_rec):
                        return self.current_season, self.current_episode
                # not found locally: compute target season/episode from remote map
                ts, te = self.global_to_local(target_global)
                target_s, target_e = ts, te
            else:
                if cur_s is None or cur_e is None:
                    return None, None
                # attempt local step
                target_rec = find_by_local(cur_s, cur_e + 1)
                if target_rec:
                    if self._load_local_record(target_rec):
                        return self.current_season, self.current_episode
                # map local->global if possible and fall through to download
                target_global = self.local_to_global(cur_s, cur_e + 1)
                target_s, target_e = cur_s, cur_e + 1

        elif action == "dec":
            if cur_g is not None:
                # Prefer stepping to the previous *available* global episode in the remote map.
                target_global = None
                try:
                    keys = sorted(int(k) for k in getattr(self, "remote_episode_map_global", {}).keys())
                    prev_g, _ = self._prev_next_in_sorted(keys, int(cur_g))
                    target_global = prev_g
                except Exception:
                    target_global = int(cur_g) - 1

                if target_global is None:
                    logger.info("No previous episode available (global %s).", cur_g)
                    return self.current_season, self.current_episode

                target_rec = find_by_global(target_global)
                if target_rec:
                    if self._load_local_record(target_rec):
                        return self.current_season, self.current_episode
                ts, te = self.global_to_local(target_global)
                target_s, target_e = ts, te
            else:
                if cur_s is None or cur_e is None:
                    return None, None
                target_rec = find_by_local(cur_s, cur_e - 1) if cur_e > 1 else None
                if target_rec:
                    if self._load_local_record(target_rec):
                        return self.current_season, self.current_episode
                target_global = self.local_to_global(cur_s, cur_e - 1) if cur_e > 1 else None
                target_s, target_e = cur_s, cur_e - 1

        elif action == "set":
            if not (isinstance(raw, int) and raw > 0):
                return self.current_season, self.current_episode
            if target_season is not None:
                ts = int(target_season)
                target_rec = find_by_local(ts, raw)
                if target_rec:
                    if self._load_local_record(target_rec):
                        return self.current_season, self.current_episode

                g = self.local_to_global(ts, raw)
                if g is not None:
                    target_global = int(g)
                    target_s, target_e = ts, raw
                else:
                    try:
                        if not getattr(self, "remote_episode_map_global", None):
                            if not getattr(self, "all_results_items", None):
                                self._create_remote_episode_map_per_season()
                            self.build_remote_episode_maps()
                    except Exception:
                        logger.exception("Failed to build remote maps for season-episode set")

                    season_items = getattr(self, "remote_episode_map_season", {}).get(ts, [])
                    chosen = None
                    for item in season_items:
                        if item.get("episode") == int(raw):
                            chosen = item
                            break
                    if chosen and chosen.get("global") is not None:
                        target_global = int(chosen.get("global"))
                        target_s, target_e = ts, raw
                    else:
                        logger.info("Episode not found for season set: S%sE%s", ts, raw)
                        return self.current_season, self.current_episode

            # prefer local interpretation: current season + episode raw
            elif cur_s is not None:
                target_rec = find_by_local(cur_s, raw)
                if target_rec:
                    if self._load_local_record(target_rec):
                        return self.current_season, self.current_episode
                # try to map to global if possible
                g = self.local_to_global(cur_s, raw)
                if g:
                    target_global = g
                    target_s, target_e = cur_s, raw
                else:
                    # treat raw as global if present in remote map
                    if raw in getattr(self, "remote_episode_map_global", {}):
                        target_global = raw
                        target_s, target_e = self.global_to_local(raw)
                    else:
                        # build remote maps and retry
                        try:
                            if not getattr(self, "all_results_items", None):
                                self._create_remote_episode_map_per_season()
                            self.build_remote_episode_maps()
                        except Exception:
                            logger.exception("Failed to build remote maps for 'set'")
                        if raw in getattr(self, "remote_episode_map_global", {}):
                            target_global = raw
                            target_s, target_e = self.global_to_local(raw)
                        else:
                            # fall back to trying a local file with that episode number
                            for rec in self.local_srt_files:
                                if rec.get("season") == cur_s and rec.get("episode") == raw:
                                    if self._load_local_record(rec):
                                        return self.current_season, self.current_episode
                            logger.info("Episode not found locally or remotely: %s", raw)
                            return self.current_season, self.current_episode
            else:
                # no cur season known -> try treat raw as global
                if raw in getattr(self, "remote_episode_map_global", {}):
                    target_global = raw
                    target_s, target_e = self.global_to_local(raw)
                else:
                    logger.info("Episode not found: %s", raw)
                    return self.current_season, self.current_episode
        else:
            return self.current_season, self.current_episode

        # At this point we have target_global (maybe None) and/or target_s/target_e
        # If the file is still not local, request windowed download around target_global (or current global)
        if target_global is None and target_s is not None and target_e is not None:
            target_global = self.local_to_global(target_s, target_e)

        if target_global is None:
            # If we still cannot derive a global index, warn user
            logger.info("Could not determine global index for requested episode.")
            return self.current_season, self.current_episode

        # Resolve the expected local cache path for this global episode.
        item = getattr(self, "remote_episode_map_global", {}).get(int(target_global))
        if not item or not item.get("path"):
            logger.info("Requested episode not available: no remote path for global %s.", target_global)
            return self.current_season, self.current_episode

        season = item.get("season") or self.current_season
        season_dir = self._season_cache_dir(season)
        filename = self.sanitize_filename(os.path.basename(item["path"]))
        local_path = os.path.join(season_dir, filename)

        # Always download the *requested* episode first (sync) if missing.
        if not os.path.exists(local_path):
            overlay = None
            try:
                root = getattr(tk, "_default_root", None)
                if root is not None:
                    overlay = LoadingOverlay(
                        root,
                        text=f"Downloading episode {target_global}...",
                        anchor_window=root,
                    )
                raw_url = self._get_raw_url(item["path"])
                self._download_file(raw_url, local_path)
            except Exception:
                logger.exception("Failed to download requested episode (global %s)", target_global)
            finally:
                if overlay:
                    overlay.close()

        # After download attempt, load directly from the expected cache path (no full cache scan).
        if os.path.exists(local_path):
            rec = {
                "season": item.get("season"),
                "episode": item.get("episode"),
                "global": int(target_global),
                "path": local_path,
                "name": os.path.basename(local_path),
            }
            # Normalize global-only episodes so they don't behave like "movies".
            if rec.get("season") is None and rec.get("episode") is None:
                rec["episode"] = int(target_global)

            if self._load_local_record(rec):
                # Now that the requested episode is loaded, download the rest of the window asynchronously.
                try:
                    self._schedule_prefetch_window(target_global)
                except Exception:
                    logger.exception("Failed to start background window download around global %s", target_global)
                return self.current_season, self.current_episode

        logger.info("Requested episode not available after download attempt (global %s).", target_global)
        return self.current_season, self.current_episode

    def set_new_file(self):
        """
        User action: prompt for a new subtitle source and immediately load it.

        Returns the selected local file path (including downloaded cache files) or None.
        """
        path = self.choose_new_file()
        if not path:
            return None
        try:
            self._load_local_and_process(path)
        except Exception:
            logger.exception("Failed to load selected subtitle: %s", path)
            return None
        return path

    @staticmethod
    def _fit_dialog_to_screen(
        dialog: tk.Toplevel,
        parent=None,
        min_w: int = 360,
        min_h: int = 180,
        max_w_ratio: float = 0.96,
        max_h_ratio: float = 0.94,
    ) -> None:
        if dialog is None:
            return
        try:
            dialog.update_idletasks()
        except Exception:
            pass

        try:
            req_w = int(dialog.winfo_reqwidth())
            req_h = int(dialog.winfo_reqheight())
        except Exception:
            req_w, req_h = min_w, min_h

        mon_x = 0
        mon_y = 0
        mon_w = 1920
        mon_h = 1080
        try:
            probe_x = int(dialog.winfo_pointerx())
            probe_y = int(dialog.winfo_pointery())
            if parent is not None:
                parent.update_idletasks()
                probe_x = int(parent.winfo_rootx() + (parent.winfo_width() // 2))
                probe_y = int(parent.winfo_rooty() + (parent.winfo_height() // 2))
            rects = list(get_monitor_rects(parent or dialog) or [])
            for rx, ry, rw, rh in rects:
                if rx <= probe_x < rx + rw and ry <= probe_y < ry + rh:
                    mon_x, mon_y, mon_w, mon_h = int(rx), int(ry), int(rw), int(rh)
                    break
            else:
                if rects:
                    rx, ry, rw, rh = min(
                        rects,
                        key=lambda r: abs(probe_x - (r[0] + (r[2] // 2))) + abs(probe_y - (r[1] + (r[3] // 2))),
                    )
                    mon_x, mon_y, mon_w, mon_h = int(rx), int(ry), int(rw), int(rh)
        except Exception:
            try:
                mon_w = int(dialog.winfo_screenwidth() or 1920)
                mon_h = int(dialog.winfo_screenheight() or 1080)
            except Exception:
                mon_w, mon_h = 1920, 1080
            mon_x, mon_y = 0, 0

        max_w = max(min_w, int(mon_w * max_w_ratio))
        max_h = max(min_h, int(mon_h * max_h_ratio))
        width = max(min_w, min(req_w, max_w))
        height = max(min_h, min(req_h, max_h))

        x = mon_x + max(0, (mon_w - width) // 2)
        y = mon_y + max(0, (mon_h - height) // 2)

        try:
            dialog.geometry(f"{width}x{height}+{x}+{y}")
        except Exception:
            pass

    def _set_modal_input_active(self, active: bool) -> None:
        """Mark an explicit subtitle search/file dialog as owning global input.

        The instance counter keeps the state queryable by the hotkey controller;
        the root counter lets other UI-owned native file dialogs participate in
        the same gate without importing the controller.
        """
        try:
            with self._search_dialog_lock:
                if active:
                    self._search_dialog_open_count += 1
                else:
                    self._search_dialog_open_count = max(0, self._search_dialog_open_count - 1)
        except Exception:
            pass

        try:
            root = getattr(tk, "_default_root", None)
            if root is None:
                return
            count = int(getattr(root, "_subtitleplayer_modal_input_open_count", 0) or 0)
            setattr(
                root,
                "_subtitleplayer_modal_input_open_count",
                count + 1 if active else max(0, count - 1),
            )
        except Exception:
            pass

    def _set_search_dialog_active(self, active: bool) -> None:
        """Backward-compatible name for the shared modal input gate."""
        self._set_modal_input_active(active)

    def is_modal_input_active(self) -> bool:
        try:
            with self._search_dialog_lock:
                return bool(self._search_dialog_open_count > 0)
        except Exception:
            return False

    def is_search_dialog_active(self) -> bool:
        return self.is_modal_input_active()

    @staticmethod
    def _normalize_search_query_text(text: str) -> str:
        return re.sub(r"\s+", " ", str(text or "").strip())

    @staticmethod
    def normalize_anime_progress_key(value) -> str:
        """Return the stable, profile-facing key used for anime progress."""
        try:
            text = unicodedata.normalize("NFKC", str(value or ""))
        except Exception:
            return ""
        return re.sub(r"\s+", " ", text.strip()).casefold()

    @staticmethod
    def _positive_episode_number(value) -> Optional[int]:
        """Coerce persisted episode metadata without accepting booleans/fractions."""
        if value is None or isinstance(value, bool):
            return None
        try:
            number = int(value)
        except (TypeError, ValueError, OverflowError):
            return None
        try:
            if float(value) != float(number):
                return None
        except (TypeError, ValueError, OverflowError):
            return None
        return number if number > 0 else None

    def _raw_anime_episode_progress(self) -> Dict:
        config = getattr(self, "config", None)
        getter = getattr(config, "get", None)
        if not callable(getter):
            return {}
        try:
            raw = getter(self.ANIME_EPISODE_PROGRESS_KEY)
        except Exception:
            return {}
        return dict(raw) if isinstance(raw, dict) else {}

    def get_anime_episode_progress(self, anime_name=None) -> Optional[Dict]:
        """Return validated progress for one anime, or ``None`` when unavailable."""
        if anime_name is None:
            anime_name = getattr(self, "anime_folder_name", None)
        key = self.normalize_anime_progress_key(anime_name)
        if not key:
            return None

        raw_progress = self._raw_anime_episode_progress()
        candidates = []
        if key in raw_progress:
            candidates.append(raw_progress.get(key))
        candidates.extend(
            value
            for raw_key, value in raw_progress.items()
            if raw_key != key and self.normalize_anime_progress_key(raw_key) == key
        )

        for raw_record in candidates:
            if not isinstance(raw_record, dict):
                continue
            season = self._positive_episode_number(raw_record.get("season"))
            episode = self._positive_episode_number(raw_record.get("episode"))
            global_episode = self._positive_episode_number(
                raw_record.get("global", raw_record.get("global_episode"))
            )
            if episode is None and global_episode is None:
                continue
            display_name = self._normalize_search_query_text(raw_record.get("anime") or anime_name)
            return {
                "anime": display_name or self._normalize_search_query_text(anime_name),
                "season": season,
                "episode": episode,
                "global": global_episode,
            }
        return None

    def record_anime_episode_progress(
        self,
        anime_name=None,
        *,
        season=None,
        episode=None,
        global_episode=None,
    ) -> Dict:
        """Persist one anime's current episode and return the complete updated map.

        Movies and other sources without an episodic identity leave the map untouched.
        Existing entries for all other anime are preserved verbatim.
        """
        if anime_name is None:
            anime_name = getattr(self, "anime_folder_name", None)
        key = self.normalize_anime_progress_key(anime_name)
        progress = self._raw_anime_episode_progress()
        if not key:
            return progress

        if season is None:
            season = getattr(self, "current_season", None)
        if episode is None:
            episode = getattr(self, "current_episode", None)
        if global_episode is None:
            try:
                global_episode = self.get_current_global()
            except Exception:
                global_episode = None

        season_number = self._positive_episode_number(season)
        episode_number = self._positive_episode_number(episode)
        global_number = self._positive_episode_number(global_episode)
        if episode_number is None and global_number is None:
            return progress

        # Collapse differently-cased/legacy spellings of this exact query into the
        # canonical key while leaving every other anime entry alone.
        for raw_key in list(progress):
            if raw_key != key and self.normalize_anime_progress_key(raw_key) == key:
                del progress[raw_key]

        record = {
            "anime": self._normalize_search_query_text(anime_name),
            "season": season_number,
            "episode": episode_number,
            "global": global_number,
        }
        progress[key] = record

        config = getattr(self, "config", None)
        setter = getattr(config, "set", None)
        if callable(setter):
            try:
                setter(self.ANIME_EPISODE_PROGRESS_KEY, progress)
            except Exception:
                logger.debug("Failed to persist anime episode progress", exc_info=True)
        return progress

    def record_current_anime_episode_progress(self) -> Dict:
        """Convenience wrapper for controllers after a successful episode load."""
        return self.record_anime_episode_progress()

    def _remote_item_for_episode(
        self,
        *,
        season=None,
        episode=None,
        global_episode=None,
    ) -> Optional[Dict]:
        """Find an item by exact season/episode, then by global episode."""
        season_number = self._positive_episode_number(season)
        episode_number = self._positive_episode_number(episode)
        global_number = self._positive_episode_number(global_episode)
        if season_number is not None and episode_number is not None:
            season_map = getattr(self, "remote_episode_map_season", {}) or {}
            for item in season_map.get(season_number, []):
                if self._positive_episode_number(item.get("episode")) == episode_number:
                    return item
        if global_number is not None:
            return (getattr(self, "remote_episode_map_global", {}) or {}).get(global_number)
        return None

    def _choose_initial_remote_item(
        self,
        *,
        hint: Optional[Tuple[Optional[int], Optional[int]]] = None,
        movie_mode: bool = False,
    ) -> Optional[Dict]:
        """Choose an explicit, remembered, or first available remote episode."""
        chosen_item = None
        if hint is not None:
            hint_season, hint_episode = hint
            chosen_item = self._remote_item_for_episode(
                season=hint_season,
                episode=hint_episode,
                global_episode=hint_episode,
            )
        elif not movie_mode:
            remembered = self.get_anime_episode_progress()
            if remembered:
                chosen_item = self._remote_item_for_episode(
                    season=remembered.get("season"),
                    episode=remembered.get("episode"),
                    global_episode=remembered.get("global"),
                )
                if chosen_item is not None:
                    logger.info(
                        "Resuming %s at season=%s episode=%s global=%s",
                        remembered.get("anime") or getattr(self, "anime_folder_name", ""),
                        remembered.get("season"),
                        remembered.get("episode"),
                        remembered.get("global"),
                    )

        if chosen_item is None:
            global_map = getattr(self, "remote_episode_map_global", {}) or {}
            if global_map:
                keys = sorted(global_map.keys())
                if keys:
                    chosen_item = global_map[keys[0]]

        if chosen_item is None and getattr(self, "all_results_items", None):
            try:
                chosen_item = max(
                    self.all_results_items,
                    key=lambda item: self._subtitle_candidate_score(item.get("name"), item.get("path")),
                )
            except Exception:
                chosen_item = None
        return chosen_item

    def _safe_search_query_name(self, query: str) -> str:
        normalized = self._normalize_search_query_text(query)
        safe = "".join(c if c.isalnum() or c in "._-" else "_" for c in normalized)
        safe = re.sub(r"_+", "_", safe).strip(" _.-")
        return (safe[:200] or "result")

    def _parse_episode_hint_text(self, text: str) -> Tuple[Optional[int], Optional[int]]:
        s = e = g = None
        hint_raw = (text or "").strip().lower()
        if hint_raw:
            s, e, g = self.extract_season_episode_global(hint_raw)
        if s is None and e is None and g is not None:
            e = int(g)
        return s, e

    def choose_jimaku_source(self, parent=None, *, query="", valid=None, expected=None, entry_id=None, anilist_id=None):
        from view.jimaku_search import choose_jimaku
        browser_context = dict(getattr(self, "_browser_source_context", {}) or {})
        if not query:
            from model.browser_titles import browser_search_title
            query = browser_search_title(browser_context.get("title"), browser_context.get("pageUrl"))
        if expected is None and browser_context.get("episode"):
            expected = {key: browser_context.get(key) for key in ("episode", "season", "scope")}
        path, entry = choose_jimaku(parent or getattr(tk, "_default_root", None), self.config,
            os.path.join(os.path.dirname(os.path.dirname(os.path.abspath(__file__))), "cache_jimaku"),
            initial_query=query, client=self.jimaku.client, parser=self.extract_season_episode_global,
            initial_entry_id=entry_id, initial_anilist_id=anilist_id)
        if entry and entry.get("_github_backup"):
            if valid is not None and not valid():
                return None
            return self.choose_new_file(backup_only=True)
        if not path or not entry or (valid is not None and not valid()):
            return None
        if self.source_kind == "jimaku" and self.source_descriptor and self.source_descriptor.get("entry_id") == entry["id"]:
            entry["display_name"] = self.display_anime_name or self.anime_folder_name
        elif self.jimaku.client.normalized(self.anime_folder_name) in {
                self.jimaku.client.normalized(alias) for alias in self.jimaku.aliases(entry)}:
            entry["display_name"] = self.display_anime_name or self.anime_folder_name
        expected = expected or getattr(self, "_jimaku_expected_context", None)
        mapping = None
        if expected and expected.get("episode") and not entry.get("flags", {}).get("movie"):
            selection = entry.get("_selection") or {}
            selected_file = selection.get("file") or {}
            original_name = selection.get("member_names", {}).get(path)
            if not original_name and not str(selected_file.get("name", "")).lower().endswith(".zip"):
                original_name = selected_file.get("name")
            s, e, g = self.extract_season_episode_global(original_name or os.path.basename(path))
            use_absolute = expected.get("scope") == "global" or (not expected.get("season") and g is not None)
            actual = (g or e) if use_absolute else (e or g)
            if actual is None:
                messagebox.showinfo("Jimaku episode", "Die Episodennummer dieser Datei ist nicht erkennbar. Bitte eine eindeutig nummerierte Datei wählen.", parent=parent)
                return None
            mismatch = actual != int(expected["episode"]) or (expected.get("season") and s and int(expected["season"]) != s)
            if mismatch and not messagebox.askyesno("Jimaku episode mapping",
                    f"Browser: Staffel {expected.get('season') or '?'} / Folge {expected['episode']}\n"
                    f"Datei: Staffel {s or '?'} / Folge {e or '?'}"
                    + (f" / Gesamtfolge {g}" if g is not None else "")
                    + "\n\nDiese Zuordnung für weitere Folgen verwenden?", parent=parent):
                return None
            if mismatch:
                mapping = {"scope": expected.get("scope") or "season", "browser_season": expected.get("season"),
                           "browser_base": int(expected["episode"]), "source_season": None if use_absolute else s,
                           "source_base": actual, "source_scope": "global" if use_absolute else "season"}
        descriptor = {"entry_id": int(entry["id"]), "title": entry.get("display_name") or entry.get("name") or "Jimaku",
                      "anime": bool(entry.get("flags", {}).get("anime", True)), "movie": bool(entry.get("flags", {}).get("movie"))}
        selected_info = entry.get("_selection") or {}
        selected_name = selected_info.get("member_names", {}).get(path) or (selected_info.get("file") or {}).get("name") or os.path.basename(path)
        separate = self.extract_season_episode_global(selected_name)[0] == 0
        if descriptor.get("anime", True) and not descriptor.get("movie") and not self.jimaku.series.get(descriptor):
            if not separate and not self.jimaku.series.excluded_entry(descriptor["entry_id"]):
                confirmation = self.confirm_jimaku_series(parent or tk._default_root, descriptor, valid=valid, seed=entry)
                if not confirmation:
                    return None
                separate = bool(confirmation.get("separate"))
        descriptor = self.jimaku.remember_selection(entry, path, self.extract_season_episode_global, mapping=mapping)
        if separate:
            descriptor["series_separate"] = True
        descriptor = self.jimaku.series.describe_path(path, descriptor, self.extract_season_episode_global)
        self.jimaku.remember_path(path, descriptor)
        # The explicit user selection binds the browser's stable series identity,
        # including when startup had no cached subtitle file to restore.
        current_context = getattr(self, "_browser_source_context", {}) or {}
        if (browser_context.get("pageKey") and
                browser_context.get("pageUrl") == current_context.get("pageUrl")):
            from model.timing_map import digest
            self.jimaku.bind(digest(browser_context["pageKey"].encode()), descriptor, browser_context.get("title", ""))
            self.jimaku.bind(browser_context.get("seriesKey"), descriptor, browser_context.get("title", ""))
        directory = os.path.dirname(os.path.abspath(path))
        sources = [row for row in (self.config.get("JIMAKU_SOURCES") or [])
                   if isinstance(row, dict) and row.get("directory") != directory]
        sources.append({"directory": directory, "title": descriptor.get("title") or entry.get("name") or "Jimaku",
                        "entry_id": entry["id"], "movie": bool(entry.get("flags", {}).get("movie"))})
        self.config.set("JIMAKU_SOURCES", sources[-50:])
        self.remote_flag = False
        self.config.set("REMOTE_FLAG", False)
        return path

    def confirm_jimaku_series(self, parent, descriptor=None, *, proposal=None, refresh=False, valid=None, seed=None):
        from view.jimaku_series import choose_series_map
        selected = descriptor or self.source_descriptor
        if not selected or selected.get("movie") or not selected.get("anime", True):
            return None
        result = choose_series_map(parent, self.jimaku, selected, self.extract_season_episode_global,
                                   proposal=proposal, refresh=refresh, valid=valid, seed=seed)
        if result and result.get("separate"):
            return result
        if result and self.source_descriptor and self.jimaku.series.get(self.source_descriptor):
            self.source_descriptor = self.jimaku.series.describe_path(self.srt_file, self.source_descriptor,
                                                                    self.extract_season_episode_global)
            if self.source_descriptor.get("episode_key"):
                row = self.jimaku.series.resolve(self.source_descriptor)
                self.current_season, self.current_episode = row["season"], row["episode"]
                record = self.jimaku.series.get(self.source_descriptor)
                self.anime_folder_name = self.display_anime_name = record["title"]
        if result:
            self._jimaku_map_changed = True
        return result

    def choose_new_file(self, *, backup_only=False) -> Optional[str]:
        """
        Prompt the user to select a new subtitle source.

        Returns a local path:
        - Local mode: chosen file path
        - Remote mode: downloaded cache path for the chosen episode
        """
        result = {"path": None}

        # If a startup splash is visible, hide it while the user interacts with dialogs.
        hide_startup_overlay()
        self._set_modal_input_active(True)
        try:
            popup = tk.Toplevel()
            popup.title("Choose Source")
            dialog_root = popup._root()
            previous_source_window = getattr(dialog_root, "_subtitleplayer_source_window", None)
            dialog_root._subtitleplayer_source_window = popup
            def restore_source_window(event):
                if event.widget is popup and getattr(dialog_root, "_subtitleplayer_source_window", None) is popup:
                    dialog_root._subtitleplayer_source_window = previous_source_window
            popup.bind("<Destroy>", restore_source_window, add="+")
            popup.attributes("-topmost", True)
            pass  # Keep the subtitle overlay draggable while this dialog is open.
            popup.resizable(True, True)

            tk.Label(popup, text="Select source for subtitle file:", font=("Arial", 12)).pack(pady=(12, 8))
            if self.startup_needs_source:
                context = getattr(self, "_browser_source_context", {}) or {}
                from model.browser_titles import browser_search_title
                current_title = browser_search_title(context.get("title"), context.get("pageUrl"))
                previous = current_title or self.config.get("LAST_ANIME_NAME") or ""
                tk.Label(popup, text="No downloaded subtitle file is available. Choose a source."
                         + (("\nBrowser anime: " if current_title else "\nLast anime: ")+previous if previous else ""),
                         wraplength=400, justify="left").pack(fill="x", padx=16, pady=(0, 8))
            button_frame = tk.Frame(popup)
            button_frame.pack(pady=8)

            def _done(path: Optional[str]):
                result["path"] = path
                try:
                    popup.destroy()
                except Exception:
                    pass

            def choose_local():
                path = self.ask_local_srt_file()
                if not path:
                    return
                self.remote_flag = False
                self.config.set("REMOTE_FLAG", False)
                # Bring the startup splash back while we parse/process the chosen file.
                show_startup_overlay()
                _done(path)

            def choose_jimaku_search():
                path = self.choose_jimaku_source(popup)
                if not path:
                    pass  # Keep the subtitle overlay draggable while this dialog is open.
                    return
                _done(path)

            def choose_personal_list():
                choose = getattr(self, "choose_anilist_list", None)
                path = choose(popup) if choose else None
                if path:
                    _done(path)
                elif popup.winfo_exists():
                    pass  # Keep the subtitle overlay draggable while this dialog is open.
            def refresh_jimaku_map():
                if self.source_kind != "jimaku" or not self.source_descriptor:
                    return
                if self.confirm_jimaku_series(popup, refresh=True):
                    self.source_descriptor = self.jimaku.series.describe_path(self.srt_file, self.source_descriptor,
                                                                            self.extract_season_episode_global)

            def choose_remote_url():
                url, s, e, is_movie_mode = self.ask_remote_srt_with_hint()
                if not url:
                    return
                hint = (s, e) if (s is not None or e is not None) else None

                # Close chooser. Show startup splash again while we do network work.
                try:
                    popup.destroy()
                except Exception:
                    pass
                show_startup_overlay()

                overlay = None
                try:
                    # If we already have the startup splash, don't stack another overlay.
                    root = getattr(tk, "_default_root", None)
                    if root is not None and get_startup_overlay() is None:
                        overlay = LoadingOverlay(
                            root,
                            text="Searching and downloading...",
                            anchor_window=root,
                            y_offset=0,
                        )
                    result["path"] = self._initialize_remote_path(
                        url,
                        hint=hint,
                        movie_mode=is_movie_mode,
                        preserve_search_query=False,
                    )
                    if not result["path"] or not os.path.isfile(result["path"]):
                        if overlay:
                            overlay.close()
                            overlay = None
                        hide_startup_overlay()
                        result["path"] = self.choose_jimaku_source(query=self.anime_folder_name or "")
                except Exception as exc:
                    logger.exception("Remote URL initialization failed")
                    try:
                        messagebox.showerror("Remote URL Error", str(exc))
                    except Exception:
                        pass
                finally:
                    if overlay:
                        overlay.close()

            def choose_remote_search():
                anime_query, s, e, is_movie_mode = self.ask_remote_search_query()
                if not anime_query:
                    return
                hint = (s, e) if (s is not None or e is not None) else None

                try:
                    popup.destroy()
                except Exception:
                    pass
                show_startup_overlay()

                overlay = None
                try:
                    root = getattr(tk, "_default_root", None)
                    if root is not None and get_startup_overlay() is None:
                        overlay = LoadingOverlay(
                            root,
                            text="Searching and downloading...",
                            anchor_window=root,
                            y_offset=0,
                        )
                    result["path"] = self._initialize_remote_from_search_query(
                        anime_query,
                        hint=hint,
                        movie_mode=is_movie_mode,
                    )
                    if not result["path"] or not os.path.isfile(result["path"]):
                        if overlay:
                            overlay.close()
                            overlay = None
                        hide_startup_overlay()
                        result["path"] = self.choose_jimaku_source(query=anime_query)
                except Exception as exc:
                    logger.exception("Remote search initialization failed")
                    try:
                        messagebox.showerror("Remote Search Error", str(exc))
                    except Exception:
                        pass
                finally:
                    if overlay:
                        overlay.close()

            def choose_saved_remote_search():
                record, s, e, is_movie_mode = self._ask_cached_github_search_selection(popup)
                if not record:
                    return
                hint = (s, e) if (s is not None or e is not None) else None

                try:
                    popup.destroy()
                except Exception:
                    pass
                show_startup_overlay()

                overlay = None
                try:
                    root = getattr(tk, "_default_root", None)
                    if root is not None and get_startup_overlay() is None:
                        overlay = LoadingOverlay(
                            root,
                            text="Loading saved search...",
                            anchor_window=root,
                            y_offset=0,
                        )
                    result["path"] = self._initialize_remote_from_saved_search(
                        record,
                        hint=hint,
                        movie_mode=is_movie_mode,
                    )
                    if not result["path"] or not os.path.isfile(result["path"]):
                        if overlay:
                            overlay.close()
                            overlay = None
                        hide_startup_overlay()
                        result["path"] = self.choose_jimaku_source(query=record.get("query") or "")
                except Exception as exc:
                    logger.exception("Saved remote search initialization failed")
                    try:
                        messagebox.showerror("Saved Search Error", str(exc))
                    except Exception:
                        pass
                finally:
                    if overlay:
                        overlay.close()

            def refresh_current_anime():
                if not getattr(self, "remote_flag", False):
                    messagebox.showinfo("Refresh Episodes", "The current subtitle source is not a remote anime search.", parent=popup)
                    return
                popup.configure(cursor="watch")
                popup.update_idletasks()
                try:
                    refresh_result = self.refresh_remote_episode_map(force=True)
                finally:
                    popup.configure(cursor="")
                if not refresh_result.get("ok"):
                    messagebox.showerror(
                        "Refresh Episodes",
                        str(refresh_result.get("reason") or "Could not refresh the current anime."),
                        parent=popup,
                    )
                    return
                added = int(refresh_result.get("added_count") or 0)
                messagebox.showinfo("Refresh Episodes", f"Episode map refreshed. Added {added} episode(s).", parent=popup)
                _done(getattr(self, "srt_file", None))

            tk.Button(button_frame, text="Jimaku Search", width=32, command=choose_jimaku_search).grid(
                row=0, column=0, columnspan=2, padx=6, pady=4, sticky="ew")
            if backup_only:
                for widget in button_frame.grid_slaves(row=0):
                    widget.destroy()
            else:
                tk.Button(button_frame, text="Local File", width=32, command=choose_local).grid(row=1, column=0, columnspan=2, padx=6, pady=4, sticky="ew")
            backup_frame = tk.LabelFrame(button_frame, text="GitHub — Backup")
            if not backup_only:
                tk.Button(button_frame, text="Meine AniList-Liste…", width=32, command=choose_personal_list).grid(
                    row=2, column=0, columnspan=2, padx=6, pady=4, sticky="ew")
                if self.source_kind == "jimaku":
                    saved_map = self.jimaku.series.get(self.source_descriptor)
                    additions = len((saved_map or {}).get("pending_parts", []))
                    label = f"Jimaku: Map aktualisieren (+{additions})…" if additions else "Jimaku: Map aktualisieren…"
                    tk.Button(button_frame, text=label, width=32, command=refresh_jimaku_map).grid(
                        row=3, column=0, columnspan=2, padx=6, pady=4, sticky="ew")
            backup_frame.grid(row=4 if not backup_only else 2, column=0, columnspan=2, padx=6, pady=(10, 4), sticky="ew")
            tk.Button(backup_frame, text="URL", width=15, command=choose_remote_url).grid(row=0, column=0, padx=4, pady=4)
            tk.Button(backup_frame, text="Search", width=15, command=choose_remote_search).grid(row=0, column=1, padx=4, pady=4)
            tk.Button(backup_frame, text="Saved searches", width=15, command=choose_saved_remote_search).grid(row=1, column=0, padx=4, pady=4)
            tk.Button(backup_frame, text="Refresh map", width=15, command=refresh_current_anime).grid(row=1, column=1, padx=4, pady=4)

            self._fit_dialog_to_screen(popup, min_w=440, min_h=180)
            popup.minsize(popup.winfo_width(), popup.winfo_height())
            popup.wait_window(popup)
            return result["path"]
        finally:
            # Ensure the splash returns even if the user cancels/closes the dialog.
            self._set_modal_input_active(False)
            show_startup_overlay()

    def ask_remote_srt_with_hint(self) -> Tuple[Optional[str], Optional[int], Optional[int], bool]:
        result = {"url": None, "season": None, "episode": None, "is_movie": False}
        hide_startup_overlay()
        self._set_search_dialog_active(True)
        try:
            dlg = tk.Toplevel()
            dlg.title("Remote subtitle (URL + sXeY)")
            dlg.attributes("-topmost", True)
            pass  # Keep the subtitle overlay draggable while this dialog is open.
            dlg.resizable(True, True)
            dlg.grid_columnconfigure(1, weight=1)

            tk.Label(dlg, text="GitHub URL:", anchor="w").grid(row=0, column=0, sticky="w", padx=(8, 6), pady=(8, 2))
            url_entry = tk.Entry(dlg, width=34)
            url_entry.grid(row=0, column=1, columnspan=2, sticky="ew", padx=(0, 8), pady=(8, 2))

            tk.Label(dlg, text="Episode:", anchor="w").grid(row=1, column=0, sticky="w", padx=(8, 6), pady=(6, 2))
            se_entry = tk.Entry(dlg, width=16)
            se_entry.grid(row=1, column=1, sticky="ew", padx=(0, 8), pady=(6, 2))
            movie_var = tk.BooleanVar(value=False)
            tk.Checkbutton(
                dlg,
                text="Movie mode",
                variable=movie_var,
                anchor="w",
            ).grid(row=1, column=2, sticky="w", padx=(0, 8), pady=(6, 2))

            btn_frame = tk.Frame(dlg)
            btn_frame.grid(row=2, column=0, columnspan=3, pady=(10, 8))

            def on_ok():
                u = url_entry.get().strip()
                s, e, global_e = self.extract_season_episode_global(se_entry.get().strip().lower())
                result["url"], result["season"], result["episode"] = (u or None, s, e)
                result["is_movie"] = bool(movie_var.get())
                dlg.destroy()
            def on_cancel():
                dlg.destroy()
            tk.Button(btn_frame, text="OK", width=10, command=on_ok).pack(side="left", padx=6)
            tk.Button(btn_frame, text="Cancel", width=10, command=on_cancel).pack(side="left", padx=6)

            self._fit_dialog_to_screen(dlg, min_w=330, min_h=125)
            dlg.wait_window(dlg)
            return result["url"], result["season"], result["episode"], bool(result.get("is_movie"))
        finally:
            self._set_search_dialog_active(False)
            show_startup_overlay()

    def _cached_github_search_dir(self) -> str:
        return os.path.join(os.path.dirname(os.path.dirname(os.path.abspath(__file__))), "github_search")

    @staticmethod
    def _dedupe_search_aliases(values) -> List[str]:
        aliases: List[str] = []
        seen = set()
        for value in values or []:
            text = SubtitleManager._normalize_search_query_text(value)
            if not text:
                continue
            key = text.casefold()
            if key in seen:
                continue
            seen.add(key)
            aliases.append(text)
        return aliases

    def _cached_github_record_from_file(self, path: str, safe_name: str) -> Optional[dict]:
        filename_query = self._normalize_search_query_text(safe_name.replace("_", " "))
        payload = None
        try:
            payload = load_remote_search_cache_payload(path)
        except Exception:
            logger.debug("Failed to read saved GitHub search cache: %s", path, exc_info=True)

        query = filename_query
        display = filename_query
        raw_aliases = []
        if isinstance(payload, dict):
            candidate = payload.get("anime_query")
            if isinstance(candidate, str) and candidate.strip():
                query = self._normalize_search_query_text(candidate)
            candidate = payload.get("display_name")
            if isinstance(candidate, str) and candidate.strip():
                display = self._normalize_search_query_text(candidate)
            elif query:
                display = query
            aliases = payload.get("aliases")
            if isinstance(aliases, list):
                raw_aliases.extend(aliases)

        query = self._normalize_search_query_text(query)
        display = self._normalize_search_query_text(display or query)
        if not query and not display:
            return None
        if not query:
            query = display

        aliases = self._dedupe_search_aliases([*raw_aliases, query, filename_query, safe_name])
        filter_text = " ".join(self._dedupe_search_aliases([display, query, *aliases, safe_name]))
        return {
            "query": query,
            "display": display,
            "aliases": aliases,
            "path": path,
            "safe_name": safe_name,
            "filter_text": filter_text.casefold(),
        }

    def _list_cached_github_search_records(self) -> List[dict]:
        folder_dir = self._cached_github_search_dir()
        if not os.path.isdir(folder_dir):
            return []

        prefix = "github_search_"
        suffix = ".json"
        records = []
        for fn in os.listdir(folder_dir):
            if not (fn.startswith(prefix) and fn.endswith(suffix)):
                continue
            safe_name = fn[len(prefix):-len(suffix)]
            if not safe_name:
                continue
            record = self._cached_github_record_from_file(os.path.join(folder_dir, fn), safe_name)
            if record is not None:
                records.append(record)

        records.sort(key=lambda item: (str(item.get("display") or "").casefold(), str(item.get("query") or "").casefold()))
        return records

    def _list_cached_github_search_queries(self) -> List[str]:
        queries = [record["query"] for record in self._list_cached_github_search_records() if record.get("query")]
        return sorted(set(queries), key=str.casefold)

    def _cached_search_query_for_remote_path(self, remote_path: Optional[str]) -> str:
        target = str(remote_path or "").replace("\\", "/").strip().casefold()
        if not target:
            return ""
        for record in self._list_cached_github_search_records():
            path = str(record.get("path") or "")
            if not path:
                continue
            try:
                payload = load_remote_search_cache_payload(path)
            except Exception:
                logger.debug("Failed to inspect saved GitHub search cache: %s", path, exc_info=True)
                continue
            for item in remote_search_cache_items(payload):
                item_path = str(item.get("path") or "").replace("\\", "/").strip().casefold()
                if item_path and item_path == target:
                    return self._normalize_search_query_text(record.get("query") or payload.get("anime_query") or "")
        return ""

    def _update_display_anime_name_from_remote_path(self, remote_path: Optional[str]) -> str:
        display_name = self._normalize_search_query_text(self._extract_anime_name_from_url(remote_path or "") or "")
        if display_name:
            self.display_anime_name = display_name
            try:
                self.config.set("LAST_DISPLAY_ANIME_NAME", display_name)
            except Exception:
                logger.debug("Failed to persist display anime name", exc_info=True)
        return display_name

    def _write_cached_github_search_payload(self, path: str, payload: dict) -> None:
        with open(path, "w", encoding="utf-8") as fh:
            json.dump(payload, fh, ensure_ascii=False, indent=2)

    def _rename_cached_github_search_record(self, record: dict, new_display_name: str) -> bool:
        path = str(record.get("path") or "")
        new_display = self._normalize_search_query_text(new_display_name)
        if not path or not new_display:
            return False

        try:
            payload = load_remote_search_cache_payload(path)
        except Exception:
            payload = OrderedDict()

        old_display = self._normalize_search_query_text(record.get("display") or "")
        query = self._normalize_search_query_text(record.get("query") or payload.get("anime_query") or old_display)
        safe_name = self._normalize_search_query_text(record.get("safe_name") or "")
        existing_aliases = payload.get("aliases") if isinstance(payload.get("aliases"), list) else []
        aliases = self._dedupe_search_aliases([*existing_aliases, old_display, query, safe_name])

        payload["schema_version"] = REMOTE_SEARCH_CACHE_SCHEMA_VERSION
        payload["display_name"] = new_display
        if query:
            payload["anime_query"] = query
        payload["aliases"] = aliases
        payload.setdefault("items", [])
        payload.setdefault("result_count", len(payload.get("items") or []))

        try:
            self._write_cached_github_search_payload(path, payload)
            return True
        except Exception:
            logger.exception("Failed to rename saved GitHub search cache: %s", path)
            return False

    def _ask_cached_github_search_query(self, parent) -> Optional[str]:
        records = self._list_cached_github_search_records()
        if not records:
            try:
                parent.bell()
            except Exception:
                pass
            return None

        chosen = {"query": None}
        self._set_search_dialog_active(True)
        try:
            chooser = tk.Toplevel(parent)
            chooser.title("Choose cached search")
            chooser.attributes("-topmost", True)
            chooser.transient(parent)
            pass  # Keep the subtitle overlay draggable while this dialog is open.
            chooser.resizable(True, True)

            tk.Label(chooser, text="Select a cached anime query:", anchor="w").pack(padx=8, pady=(8, 4), fill="x")

            filter_row = tk.Frame(chooser)
            filter_row.pack(padx=8, pady=(0, 6), fill="x")
            tk.Label(filter_row, text="Filter:", anchor="w").pack(side="left")
            filter_var = tk.StringVar()
            filter_entry = tk.Entry(filter_row, textvariable=filter_var)
            filter_entry.pack(side="left", fill="x", expand=True, padx=(6, 0))

            list_frame = tk.Frame(chooser)
            list_frame.pack(padx=8, pady=(0, 8), fill="both", expand=True)
            scrollbar = tk.Scrollbar(list_frame, orient="vertical")
            listbox = tk.Listbox(
                list_frame,
                width=56,
                height=min(12, len(records)),
                yscrollcommand=scrollbar.set,
                exportselection=False,
            )
            scrollbar.config(command=listbox.yview)
            listbox.pack(side="left", fill="both", expand=True)
            scrollbar.pack(side="right", fill="y")

            all_records = list(records)
            visible_records = []

            def _refresh_list(filtered):
                visible_records[:] = list(filtered)
                listbox.delete(0, tk.END)
                for record in visible_records:
                    listbox.insert(tk.END, record.get("display") or record.get("query") or "")
                if filtered:
                    listbox.selection_set(0)
                    listbox.activate(0)

            def _apply_filter(_event=None):
                term = (filter_var.get() or "").strip().casefold()
                if not term:
                    filtered = all_records
                else:
                    filtered = [record for record in all_records if term in str(record.get("filter_text") or "")]
                _refresh_list(filtered)

            def _reload_records():
                nonlocal all_records
                all_records = self._list_cached_github_search_records()
                _apply_filter()

            _refresh_list(all_records)
            try:
                filter_entry.focus_set()
            except Exception:
                listbox.focus_set()

            filter_entry.bind("<KeyRelease>", _apply_filter)

            btn_frame = tk.Frame(chooser)
            btn_frame.pack(pady=(0, 8))

            def on_ok(event=None):
                selection = listbox.curselection()
                if not selection:
                    try:
                        chooser.bell()
                    except Exception:
                        pass
                    return "break"
                try:
                    record = visible_records[int(selection[0])]
                except Exception:
                    record = {}
                chosen["query"] = self._normalize_search_query_text(record.get("query") or "") or None
                chooser.destroy()
                return "break"

            def on_rename():
                selection = listbox.curselection()
                if not selection:
                    try:
                        chooser.bell()
                    except Exception:
                        pass
                    return
                try:
                    record = visible_records[int(selection[0])]
                except Exception:
                    return
                current = self._normalize_search_query_text(record.get("display") or record.get("query") or "")
                new_name = simpledialog.askstring(
                    "Rename saved search",
                    "Saved search name:",
                    initialvalue=current,
                    parent=chooser,
                )
                if new_name is None:
                    return
                if self._rename_cached_github_search_record(record, new_name):
                    _reload_records()

            def on_cancel(event=None):
                chooser.destroy()
                return "break"

            tk.Button(btn_frame, text="Use Selected", width=12, command=on_ok).pack(side="left", padx=6)
            tk.Button(btn_frame, text="Rename", width=10, command=on_rename).pack(side="left", padx=6)
            tk.Button(btn_frame, text="Cancel", width=10, command=on_cancel).pack(side="left", padx=6)

            listbox.bind("<Double-Button-1>", on_ok)
            listbox.bind("<Return>", on_ok)
            listbox.bind("<KP_Enter>", on_ok)
            chooser.bind("<Escape>", on_cancel)

            self._fit_dialog_to_screen(chooser, parent=parent, min_w=430, min_h=300)

            chooser.wait_window(chooser)
            return chosen["query"]
        finally:
            self._set_search_dialog_active(False)

    def _ask_cached_github_search_selection(
        self,
        parent,
    ) -> Tuple[Optional[dict], Optional[int], Optional[int], bool]:
        records = self._list_cached_github_search_records()
        if not records:
            try:
                parent.bell()
            except Exception:
                pass
            return None, None, None, False

        chosen = {"record": None, "season": None, "episode": None, "is_movie": False}
        self._set_search_dialog_active(True)
        try:
            chooser = tk.Toplevel(parent)
            chooser.title("Use Saved Search")
            chooser.attributes("-topmost", True)
            chooser.transient(parent)
            pass  # Keep the subtitle overlay draggable while this dialog is open.
            chooser.resizable(True, True)
            chooser.grid_columnconfigure(0, weight=1)

            tk.Label(chooser, text="Select a saved anime query:", anchor="w").grid(
                row=0, column=0, sticky="ew", padx=8, pady=(8, 4)
            )

            filter_row = tk.Frame(chooser)
            filter_row.grid(row=1, column=0, sticky="ew", padx=8, pady=(0, 6))
            filter_row.grid_columnconfigure(1, weight=1)
            tk.Label(filter_row, text="Filter:", anchor="w").grid(row=0, column=0, sticky="w")
            filter_var = tk.StringVar()
            filter_entry = tk.Entry(filter_row, textvariable=filter_var)
            filter_entry.grid(row=0, column=1, sticky="ew", padx=(6, 0))

            list_frame = tk.Frame(chooser)
            list_frame.grid(row=2, column=0, sticky="nsew", padx=8, pady=(0, 8))
            chooser.grid_rowconfigure(2, weight=1)
            scrollbar = tk.Scrollbar(list_frame, orient="vertical")
            listbox = tk.Listbox(
                list_frame,
                width=48,
                height=min(10, len(records)),
                yscrollcommand=scrollbar.set,
                exportselection=False,
            )
            scrollbar.config(command=listbox.yview)
            listbox.pack(side="left", fill="both", expand=True)
            scrollbar.pack(side="right", fill="y")

            hint_frame = tk.Frame(chooser)
            hint_frame.grid(row=3, column=0, sticky="ew", padx=8, pady=(0, 4))
            hint_frame.grid_columnconfigure(1, weight=1)
            tk.Label(hint_frame, text="Episode:", anchor="w").grid(row=0, column=0, sticky="w")
            hint_entry = tk.Entry(hint_frame, width=18)
            hint_entry.grid(row=0, column=1, sticky="ew", padx=(6, 0))

            all_records = list(records)
            visible_records = []

            def _refresh_list(filtered):
                visible_records[:] = list(filtered)
                listbox.delete(0, tk.END)
                for record in visible_records:
                    listbox.insert(tk.END, record.get("display") or record.get("query") or "")
                if filtered:
                    listbox.selection_set(0)
                    listbox.activate(0)

            def _apply_filter(_event=None):
                term = (filter_var.get() or "").strip().casefold()
                filtered = all_records if not term else [
                    record for record in all_records if term in str(record.get("filter_text") or "")
                ]
                _refresh_list(filtered)

            def _reload_records():
                nonlocal all_records
                all_records = self._list_cached_github_search_records()
                _apply_filter()

            _refresh_list(all_records)
            try:
                filter_entry.focus_set()
            except Exception:
                listbox.focus_set()

            filter_entry.bind("<KeyRelease>", _apply_filter)

            status_var = tk.StringVar(value="")
            tk.Label(chooser, textvariable=status_var, anchor="w").grid(
                row=4, column=0, sticky="ew", padx=8, pady=(0, 4)
            )
            btn_frame = tk.Frame(chooser)
            btn_frame.grid(row=5, column=0, pady=(0, 8))

            def on_ok(event=None):
                selection = listbox.curselection()
                if not selection:
                    try:
                        chooser.bell()
                    except Exception:
                        pass
                    return "break"
                s, e = self._parse_episode_hint_text(hint_entry.get() or "")
                try:
                    record = visible_records[int(selection[0])]
                except Exception:
                    record = {}
                chosen["record"] = dict(record) if record else None
                chosen["season"] = s
                chosen["episode"] = e
                chosen["is_movie"] = False
                chooser.destroy()
                return "break"

            def on_rename():
                selection = listbox.curselection()
                if not selection:
                    try:
                        chooser.bell()
                    except Exception:
                        pass
                    return
                try:
                    record = visible_records[int(selection[0])]
                except Exception:
                    return
                current = self._normalize_search_query_text(record.get("display") or record.get("query") or "")
                new_name = simpledialog.askstring(
                    "Rename saved search",
                    "Saved search name:",
                    initialvalue=current,
                    parent=chooser,
                )
                if new_name is None:
                    return
                if self._rename_cached_github_search_record(record, new_name):
                    _reload_records()

            def on_refresh():
                selection = listbox.curselection()
                if not selection:
                    chooser.bell()
                    return
                try:
                    record = visible_records[int(selection[0])]
                except Exception:
                    return
                status_var.set("Refreshing selected anime...")
                chooser.configure(cursor="watch")
                chooser.update_idletasks()
                try:
                    refresh_result = self._refresh_cached_github_search_record(record)
                finally:
                    chooser.configure(cursor="")
                if refresh_result.get("ok"):
                    _reload_records()
                    status_var.set(f"Refreshed. Added {int(refresh_result.get('added_count') or 0)} episode(s).")
                else:
                    status_var.set(str(refresh_result.get("reason") or "Refresh failed."))

            def on_cancel(event=None):
                chooser.destroy()
                return "break"

            tk.Button(btn_frame, text="Use", width=10, command=on_ok).pack(side="left", padx=6)
            tk.Button(btn_frame, text="Refresh", width=10, command=on_refresh).pack(side="left", padx=6)
            tk.Button(btn_frame, text="Rename", width=10, command=on_rename).pack(side="left", padx=6)
            tk.Button(btn_frame, text="Cancel", width=10, command=on_cancel).pack(side="left", padx=6)

            listbox.bind("<Double-Button-1>", on_ok)
            listbox.bind("<Return>", on_ok)
            listbox.bind("<KP_Enter>", on_ok)
            hint_entry.bind("<Return>", on_ok)
            hint_entry.bind("<KP_Enter>", on_ok)
            chooser.bind("<Escape>", on_cancel)

            self._fit_dialog_to_screen(chooser, parent=parent, min_w=430, min_h=300)

            chooser.wait_window(chooser)
            return (
                chosen["record"],
                chosen["season"],
                chosen["episode"],
                bool(chosen.get("is_movie")),
            )
        finally:
            self._set_search_dialog_active(False)

    def _refresh_cached_github_search_record(self, record: dict) -> Dict[str, int | bool | str]:
        path = str(record.get("path") or "")
        query = self._normalize_search_query_text(record.get("query") or "")
        if not path or not query:
            return {"ok": False, "reason": "The selected saved search is invalid."}
        try:
            old_payload = load_remote_search_cache_payload(path)
            old_items = [dict(item) for item in remote_search_cache_items(old_payload)]
        except Exception as exc:
            return {"ok": False, "reason": str(exc)}

        saved_state = {
            name: getattr(self, name, None)
            for name in (
                "anime_folder_name",
                "remote_search_query",
                "all_results_items",
                "remote_flag",
                "local_srt_files",
            )
        }
        try:
            self.anime_folder_name = query
            self.remote_search_query = query
            self.remote_flag = True
            self.all_results_items = old_items
            result = self.refresh_remote_episode_map(force=True)
            if not result.get("ok"):
                return result

            generated_path = os.path.join(self._cached_github_search_dir(), f"github_search_{self._safe_search_query_name(query)}.json")
            if os.path.isfile(generated_path):
                payload = load_remote_search_cache_payload(generated_path)
            else:
                payload = build_remote_search_cache_payload(
                    anime_query=query,
                    last_search=f"refresh:{query}",
                    repo=f"{getattr(self, 'github_owner', '')}/{getattr(self, 'github_repo', '')}",
                    items=list(self.all_results_items or []),
                    **self._remote_search_plan_cache_fields(),
                )
            for key in ("display_name", "aliases"):
                if key in old_payload:
                    payload[key] = old_payload[key]
            self._write_cached_github_search_payload(path, payload)
            return result
        except Exception as exc:
            logger.exception("Failed to refresh saved anime search %s", query)
            return {"ok": False, "reason": str(exc)}
        finally:
            for name, value in saved_state.items():
                setattr(self, name, value)
            try:
                self.build_remote_episode_maps()
            except Exception:
                logger.debug("Failed to restore active episode maps after saved-search refresh", exc_info=True)

    def ask_remote_search_query(self) -> Tuple[Optional[str], Optional[int], Optional[int], bool]:
        """
        Ask the user for a GitHub search query (anime name) and an optional episode hint.

        Hint parsing uses extract_season_episode_global() so the user can enter:
        - "s2e1" (season+episode)
        - "130" (global episode)
        - "e254" (global episode)
        """
        result = {"query": None, "season": None, "episode": None, "is_movie": False}

        hide_startup_overlay()
        self._set_search_dialog_active(True)
        try:
            root = getattr(tk, "_default_root", None)
            dlg = tk.Toplevel(root) if root is not None else tk.Toplevel()
            dlg.title("Remote Subtitle Search")
            dlg.attributes("-topmost", True)
            if root is not None:
                try:
                    dlg.transient(root)
                except Exception:
                    pass
            pass  # Keep the subtitle overlay draggable while this dialog is open.
            dlg.resizable(True, True)
            dlg.grid_columnconfigure(0, weight=1)

            tk.Label(dlg, text="Anime search query (folder name / season 1 base):", anchor="w").grid(
                row=0, column=0, sticky="w", padx=8, pady=(8, 2)
            )
            query_row = tk.Frame(dlg)
            query_row.grid(row=1, column=0, sticky="ew", padx=8)
            query_row.grid_columnconfigure(0, weight=1)
            query_entry = tk.Entry(query_row, width=25)
            query_entry.grid(row=0, column=0, sticky="ew")
            query_entry.insert(0, self.config.get("LAST_REMOTE_SEARCH_QUERY") or "")
            query_entry.selection_range(0, "end")
            try:
                dlg.after(0, lambda: query_entry.focus_set())
            except Exception:
                try:
                    query_entry.focus_set()
                except Exception:
                    pass

            tk.Label(dlg, text="Episode hint (optional: s2e1 or 130):", anchor="w").grid(
                row=2, column=0, sticky="w", padx=8, pady=(8, 2)
            )
            hint_entry = tk.Entry(dlg, width=30)
            hint_entry.grid(row=3, column=0, sticky="w", padx=8)
            movie_var = tk.BooleanVar(value=False)
            tk.Checkbutton(
                dlg,
                text="Movie search (anime/drama movie folders first)",
                variable=movie_var,
                anchor="w",
            ).grid(row=4, column=0, sticky="w", padx=8, pady=(6, 0))

            btn_frame = tk.Frame(dlg)
            btn_frame.grid(row=5, column=0, pady=10)

            def on_ok():
                q = self._normalize_search_query_text(query_entry.get() or "")
                s, e = self._parse_episode_hint_text(hint_entry.get() or "")
                result["query"], result["season"], result["episode"] = (q or None, s, e)
                result["is_movie"] = bool(movie_var.get())
                dlg.destroy()

            def on_cancel():
                dlg.destroy()

            tk.Button(btn_frame, text="OK", width=10, command=on_ok).pack(side="left", padx=6)
            tk.Button(btn_frame, text="Cancel", width=10, command=on_cancel).pack(side="left", padx=6)

            def on_enter(event=None):
                on_ok()
                return "break"

            query_entry.bind("<Return>", on_enter)
            query_entry.bind("<KP_Enter>", on_enter)
            hint_entry.bind("<Return>", on_enter)
            hint_entry.bind("<KP_Enter>", on_enter)
            dlg.bind("<Return>", on_enter)
            dlg.bind("<KP_Enter>", on_enter)

            self._fit_dialog_to_screen(dlg, parent=root, min_w=360, min_h=210)
            dlg.wait_window(dlg)
            return result["query"], result["season"], result["episode"], bool(result.get("is_movie"))
        finally:
            self._set_search_dialog_active(False)
            show_startup_overlay()
    
    def ask_local_srt_file(self) -> Optional[str]:
        hide_startup_overlay()
        window = None
        self._set_modal_input_active(True)
        try:
            parent = getattr(tk, "_default_root", None)
            window = tk.Toplevel(parent) if parent is not None else tk.Toplevel()
            window.withdraw()
            window.attributes("-topmost", True)
            if parent is not None:
                try:
                    window.transient(parent)
                except Exception:
                    pass
            path = filedialog.askopenfilename(
                parent=window,
                title="Select Subtitle File",
                initialdir=self.local_srt_dir,
                filetypes=[
                    ("Subtitle files", "*.srt *.ass *.ssa"),
                    ("SubRip files", "*.srt"),
                    ("ASS/SSA files", "*.ass *.ssa"),
                    ("All Files", "*.*"),
                ]
            )
            if not path:
                return None
            return path
        except Exception:
            logger.exception("Subtitle file selection failed")
            return None
        finally:
            if window is not None:
                try:
                    window.destroy()
                except Exception:
                    pass
            self._set_modal_input_active(False)
            show_startup_overlay()

    def calculate_geometry(self):
        cache_key = self._geometry_cache_key()
        cached = self._get_cached_geometry(cache_key)
        if cached is not None:
            return cached

        font, ruby_font = self._get_subtitle_fonts()

        max_width = 0
        for segments in self._candidate_geometry_lines():
            width = self._measure_line_width(segments, font, ruby_font)
            if width > max_width:
                max_width = width

        return self._remember_geometry(cache_key, self._geometry_from_measured_width(max_width))
#endregion -------------------------episode / season switching-----------------------------


################ TODO: figure out the anime name of first season #################
##### workaround user gives always s1 when pasting URL##########
#look for same string in folder name and file name? Could work but not everytime


#region -------------------------remote handling-----------------------------
    def _schedule_prefetch_window(self, center_global: Optional[int]) -> None:
        """
        Schedule a background prefetch of the configured window around center_global.

        This never expands beyond one window. It can be delayed via DOWNLOAD_PREFETCH_DELAY_MS.
        """
        if center_global is None or self._shutdown_event.is_set():
            return
        try:
            window = self.config.get("DOWNLOAD_WINDOW")
        except Exception:
            window = 0
        if window <= 0:
            return

        # Cancel any pending prefetch (e.g. user quickly changed episodes).
        t = getattr(self, "_prefetch_timer", None)
        if t is not None:
            try:
                t.cancel()
            except Exception:
                pass
            self._prefetch_timer = None

        delay_ms = self.config.get("DOWNLOAD_PREFETCH_DELAY_MS")
        if delay_ms <= 0:
            self.download_window_around_global(int(center_global), window=int(window), async_download=True)
            return

        def _run():
            if self._shutdown_event.is_set():
                return
            try:
                self.download_window_around_global(int(center_global), window=int(window), async_download=True)
            except Exception:
                logger.exception("Prefetch window download failed (global %s)", center_global)

        timer = threading.Timer(delay_ms / 1000.0, _run)
        timer.daemon = True
        self._prefetch_timer = timer
        timer.start()

    def _ensure_download_workers(self) -> None:
        """
        Start a small fixed set of background downloader threads.

        This avoids spawning one thread per file (which can cause short CPU spikes).
        """
        if self._shutdown_event.is_set():
            return
        if getattr(self, "_dl_workers_started", False):
            return
        self._dl_workers_started = True

        self._dl_q: "queue.Queue[tuple[str, str]]" = queue.Queue()
        self._dl_seen_lock = threading.Lock()
        self._dl_seen: set[str] = set()  # local_path values currently queued/in-progress

        max_workers = self._config_int("DOWNLOAD_MAX_WORKERS", 1, minimum=1, maximum=10)
        self._dl_workers: list[threading.Thread] = []
        self._dl_prepare_after: dict[str, dict] = {}
        for i in range(int(max_workers)):
            t = threading.Thread(target=self._download_worker_loop, daemon=True, name=f"subtitle-dl-{i+1}")
            t.start()
            self._dl_workers.append(t)

    def _download_worker_loop(self) -> None:
        # Keep a session per worker to reuse TLS connections (less CPU than requests.get per file).
        try:
            session = requests.Session()
        except Exception:
            session = None
        while not self._shutdown_event.is_set():
            try:
                job = self._dl_q.get(timeout=0.5)
            except queue.Empty:
                continue
            try:
                raw_url, local_path = job
                if self._shutdown_event.is_set():
                    try:
                        with self._dl_seen_lock:
                            self._dl_seen.discard(local_path)
                    except Exception:
                        pass
                    continue
                try:
                    if not os.path.exists(local_path):
                        self._download_file(raw_url, local_path, session=session)
                except Exception:
                    logger.exception("Background download failed for %s", raw_url)
                finally:
                    prepare_rec = None
                    try:
                        with self._dl_seen_lock:
                            self._dl_seen.discard(local_path)
                            prepare_rec = getattr(self, "_dl_prepare_after", {}).pop(local_path, None)
                    except Exception:
                        pass
                    if prepare_rec is not None and os.path.exists(local_path):
                        self._enqueue_episode_prepare(local_path, prepare_rec)

                try:
                    throttle_ms = self._config_int("DOWNLOAD_THROTTLE_MS", 0, minimum=0)
                    if throttle_ms:
                        time.sleep(throttle_ms / 1000.0)
                except Exception:
                    pass
            finally:
                try:
                    self._dl_q.task_done()
                except Exception:
                    pass

    def _enqueue_download(self, raw_url: str, local_path: str, prepare_after: bool = False, prepare_rec: Optional[dict] = None) -> bool:
        if self._shutdown_event.is_set():
            return False
        if not raw_url or not local_path:
            return False
        if os.path.exists(local_path):
            if prepare_after:
                self._enqueue_episode_prepare(local_path, prepare_rec)
            return False

        self._ensure_download_workers()
        try:
            with self._dl_seen_lock:
                if local_path in self._dl_seen:
                    if prepare_after:
                        self._dl_prepare_after[local_path] = prepare_rec or {}
                    return False
                self._dl_seen.add(local_path)
                if prepare_after:
                    self._dl_prepare_after[local_path] = prepare_rec or {}
        except Exception:
            # If we can't de-dupe, still enqueue (worst case: duplicates).
            pass
        try:
            self._dl_q.put((raw_url, local_path))
            return True
        except Exception:
            try:
                with self._dl_seen_lock:
                    self._dl_seen.discard(local_path)
                    getattr(self, "_dl_prepare_after", {}).pop(local_path, None)
            except Exception:
                pass
            return False

    def _ensure_episode_prepare_worker(self) -> None:
        if self._shutdown_event.is_set() or self._episode_prepare_worker_started:
            return
        self._episode_prepare_worker_started = True
        self._episode_prepare_q: "queue.Queue[tuple[str, Optional[dict], tuple]]" = queue.Queue()
        thread = threading.Thread(
            target=self._episode_prepare_worker_loop,
            daemon=True,
            name="episode-preload",
        )
        self._episode_prepare_thread = thread
        thread.start()

    def _enqueue_episode_prepare(self, local_path: str, rec: Optional[dict] = None) -> bool:
        if self._shutdown_event.is_set() or not local_path or not os.path.exists(local_path):
            return False
        key = self._prepared_episode_key(local_path)
        with self._prepared_episode_lock:
            if key in self._prepared_episode_cache or key in self._episode_prepare_seen:
                return False
            self._episode_prepare_seen.add(key)

        self._ensure_episode_prepare_worker()
        try:
            self._episode_prepare_q.put((local_path, rec, key))
            return True
        except Exception:
            with self._prepared_episode_lock:
                self._episode_prepare_seen.discard(key)
            return False

    def _episode_prepare_worker_loop(self) -> None:
        while not self._shutdown_event.is_set():
            try:
                local_path, rec, key = self._episode_prepare_q.get(timeout=0.5)
            except queue.Empty:
                continue

            try:
                if self._shutdown_event.is_set() or not os.path.exists(local_path):
                    continue
                if key != self._prepared_episode_key(local_path):
                    continue
                payload = self._build_subtitle_display_payload(local_path, allow_eager_auto=False)
                self._store_prepared_episode_payload(local_path, payload, key)
            except Exception:
                logger.debug("Failed to prepare episode in background: %s", local_path, exc_info=True)
                with self._prepared_episode_lock:
                    self._episode_prepare_seen.discard(key)
            finally:
                try:
                    throttle_ms = self._config_int("EPISODE_PRELOAD_THROTTLE_MS", 1000, minimum=0, maximum=60000)
                    if throttle_ms:
                        time.sleep(throttle_ms / 1000.0)
                except Exception:
                    pass
                try:
                    self._episode_prepare_q.task_done()
                except Exception:
                    pass

    def _initialize_remote_path(
        self,
        init_url: Optional[str] = None,
        hint: Optional[Tuple[Optional[int], Optional[int]]] = None,
        movie_mode: bool = False,
        preserve_search_query: bool = True,
    ) -> Optional[str]:
        url = init_url
        prompt_hint = None
        prompt_movie_mode = bool(movie_mode)
        if not url:
            url, h_s, h_e, prompt_movie_mode = self.ask_remote_srt_with_hint()
            prompt_hint = (h_s, h_e) if (h_s is not None or h_e is not None) else None
            if not url:
                return None

        use_movie_mode = bool(movie_mode or prompt_movie_mode)

        # download/gather metadata for the chosen URL, then build maps once
        self._extract_and_set_remote_episode_metadata(url, preserve_search_query=preserve_search_query)

        remote_norm = (self.remote_path or "").replace("\\", "/")
        is_movie_url = (
            "/anime_movie/" in remote_norm
            or "/drama_movie/" in remote_norm
            or remote_norm.startswith("subtitles/anime_movie/")
            or remote_norm.startswith("subtitles/drama_movie/")
        )

        # For direct movie file URLs, load exactly that file (avoid season map rebuilds that can pick old anime state).
        try:
            parsed = self._parse_github_url(url)
        except Exception:
            parsed = {}
        if (use_movie_mode or is_movie_url) and parsed.get("is_file") and self.remote_path:
            try:
                season_dir = self._season_cache_dir(None)
                filename = self.sanitize_filename(os.path.basename(self.remote_path))
                local_path = os.path.join(season_dir, filename)
                raw_url = self._get_raw_url(self.remote_path)
                self._download_file(raw_url, local_path)
            except Exception:
                logger.exception("Failed to download direct movie URL: %s", self.remote_path)
                return None
            try:
                self.remote_url = url
                self.config.set("LAST_GITHUB_URL", url)
                if getattr(self, "anime_folder_name", None):
                    self.config.set("LAST_ANIME_NAME", self.anime_folder_name)
            except Exception:
                pass
            self.all_results_items = [{
                "name": os.path.basename(self.remote_path),
                "path": self.remote_path,
                "season": None,
                "episode": None,
                "global": None,
            }]
            self.build_remote_episode_maps()
            return local_path

        try:
            self._create_remote_episode_map_per_season()
        except Exception:
            logger.exception("Failed to build remote episode map from URL: %s", url)
            return None
        self.build_remote_episode_maps()

        # allow caller-provided hint (highest priority), otherwise prefer prompt hint
        chosen_item = None
        use_hint = hint if hint is not None else prompt_hint
        if use_hint:
            hint_season, hint_episode = use_hint
            if hint_season is not None and hint_episode is not None:
                lst = getattr(self, "remote_episode_map_season", {}).get(int(hint_season), [])
                for it in lst:
                    if it.get("episode") == int(hint_episode):
                        chosen_item = it
                        break
            if chosen_item is None and hint_episode is not None:
                chosen_item = getattr(self, "remote_episode_map_global", {}).get(int(hint_episode))
            if chosen_item:
                logger.info("Using explicit hint: season=%s episode=%s -> global=%s", hint_season, hint_episode, chosen_item.get("global"))

        # only try URL/filename matching if hint did not resolve
        if not chosen_item:
            basename = os.path.basename(self.remote_path or "")
            if getattr(self, "all_results_items", None):
                for it in self.all_results_items:
                    if it.get("path") == self.remote_path or it.get("name") == basename:
                        chosen_item = it
                        break

        # if still not chosen, try to infer from the parsed filename (global or season/episode)
        if not chosen_item:
            basename = os.path.basename(self.remote_path or "")
            s_parsed, e_parsed, g_parsed = self.extract_season_episode_global(basename)
            if g_parsed is not None:
                chosen_item = getattr(self, "remote_episode_map_global", {}).get(int(g_parsed))
            elif s_parsed is not None and e_parsed is not None:
                lst = getattr(self, "remote_episode_map_season", {}).get(int(s_parsed), [])
                for it in lst:
                    if it.get("episode") == int(e_parsed):
                        chosen_item = it
                        break

        # fallback: prefer first episode of current season
        if not chosen_item and getattr(self, "remote_episode_map_season", None) and getattr(self, "current_season", None) is not None:
            lst = self.remote_episode_map_season.get(self.current_season, [])
            if lst:
                chosen_item = lst[0]

        # final fallback: lowest global available
        if not chosen_item and getattr(self, "remote_episode_map_global", None):
            keys = sorted(self.remote_episode_map_global.keys())
            if keys:
                chosen_item = self.remote_episode_map_global[keys[0]]

        # If nothing has episode numbering (movies / standalone files), pick the best candidate by score.
        if not chosen_item and getattr(self, "all_results_items", None):
            try:
                chosen_item = max(
                    self.all_results_items,
                    key=lambda it: self._subtitle_candidate_score(it.get("name"), it.get("path")),
                )
                logger.info("No episode numbering found; treating as movie/standalone. Selected: %s", chosen_item.get("path") or chosen_item.get("name"))
            except Exception:
                chosen_item = None

        if not chosen_item:
            logger.error("No remote subtitle candidates found for URL: %s", url)
            return None

        # extract target properties and attempt to resolve season/episode if missing
        target_remote_path = chosen_item.get("path")
        target_season = chosen_item.get("season")
        target_episode = chosen_item.get("episode")
        target_global = chosen_item.get("global")
        if (target_season is None or target_episode is None) and target_global is not None:
            mapped = self.global_to_local(int(target_global))
            if mapped != (None, None):
                target_season, target_episode = mapped

        if not target_remote_path:
            logger.error("Chosen item has no path: %s", chosen_item)
            return None

        # synchronous download of chosen item so UI can load it immediately
        try:
            season_dir = self._season_cache_dir(target_season) if target_season is not None else self._season_cache_dir()
            filename = self.sanitize_filename(os.path.basename(target_remote_path))
            local_path = os.path.join(season_dir, filename)
            raw_url = self._get_raw_url(target_remote_path)
            self._download_file(raw_url, local_path)
        except Exception:
            logger.exception("Failed to download chosen remote episode: %s", target_remote_path)
            return None

        # Persist remote selection (do not load here; __init__ loads exactly once)
        try:
            self.remote_url = url
            try:
                self.config.set("LAST_GITHUB_URL", url)
                if getattr(self, "anime_folder_name", None):
                    self.config.set("LAST_ANIME_NAME", self.anime_folder_name)
            except Exception:
                logger.debug("Failed to persist LAST_GITHUB_URL/LAST_ANIME_NAME")
        except Exception:
            logger.exception("Failed to persist remote selection metadata for: %s", local_path)
            return None

        # kick off async windowed download around the chosen global (Â±20)
        try:
            center_global = target_global
            if center_global is None and target_season is not None and target_episode is not None:
                center_global = self.local_to_global(target_season, target_episode)
            if center_global is not None:
                self._schedule_prefetch_window(center_global)
        except Exception:
            logger.exception("Failed to start windowed background downloads")

        return local_path


     
    def _extract_and_set_remote_episode_metadata(self, remote_url, preserve_search_query: bool = True):
        self.config.set("LAST_GITHUB_URL", remote_url)
        github_dict = self._parse_github_url(remote_url)
        self.github_owner = github_dict["owner"]
        self.github_repo  = github_dict["repo"]
        self.github_ref   = github_dict["ref"]
        self.remote_path = github_dict["path"]

        s, e, global_e = self.extract_season_episode_global(os.path.basename(self.remote_path))
        if s is None and e is None and global_e is not None:
            self.current_season, self.current_episode = None, int(global_e)
        else:
            self.current_season, self.current_episode = s, e
        saved_search_query = self._normalize_search_query_text(self.config.get("LAST_REMOTE_SEARCH_QUERY") or "")
        cached_search_query = ""
        if not saved_search_query or not preserve_search_query:
            cached_search_query = self._cached_search_query_for_remote_path(self.remote_path)
        saved_anime_name = self.config.get("LAST_ANIME_NAME")
        url_anime_name = self._extract_anime_name_from_url(self.remote_path)
        self.display_anime_name = (
            self._normalize_search_query_text(url_anime_name or "")
            or self._normalize_search_query_text(self.config.get("LAST_DISPLAY_ANIME_NAME") or "")
            or self._normalize_search_query_text(saved_anime_name or "")
        )

        remote_norm = (self.remote_path or "").replace("\\", "/")
        is_movie_url = (
            "/anime_movie/" in remote_norm
            or "/drama_movie/" in remote_norm
            or remote_norm.startswith("subtitles/anime_movie/")
            or remote_norm.startswith("subtitles/drama_movie/")
        )

        if is_movie_url:
            self.anime_folder_name = url_anime_name or saved_anime_name
        else:
            if preserve_search_query:
                self.anime_folder_name = (
                    saved_search_query
                    or cached_search_query
                    or self._normalize_search_query_text(saved_anime_name or "")
                    or self._strip_remote_part_suffix(url_anime_name)
                    or url_anime_name
                )
            else:
                self.anime_folder_name = (
                    cached_search_query
                    or self._strip_remote_part_suffix(url_anime_name)
                    or url_anime_name
                    or saved_search_query
                    or self._normalize_search_query_text(saved_anime_name or "")
                )
        if getattr(self, "anime_folder_name", None):
            self.remote_search_query = self.anime_folder_name
            if not is_movie_url:
                self.config.set("LAST_REMOTE_SEARCH_QUERY", self.anime_folder_name)
            self.config.set("LAST_ANIME_NAME", self.anime_folder_name)
        if getattr(self, "display_anime_name", None):
            self.config.set("LAST_DISPLAY_ANIME_NAME", self.display_anime_name)
        return

    def _initialize_remote_from_saved_search(
        self,
        record: dict,
        hint: Optional[Tuple[Optional[int], Optional[int]]] = None,
        movie_mode: bool = False,
    ) -> Optional[str]:
        """Open a selected saved map without treating it as a cache miss.

        The explicit *Use Saved Search* choice means the JSON is authoritative.
        In particular, legacy schema versions and a changed provider-plan
        fingerprint must not cause a GitHub discovery request here.  Refresh is
        the only route that intentionally rebuilds this selected record.
        """
        path = str((record or {}).get("path") or "").strip()
        if not path:
            raise ValueError("The selected saved search has no JSON file.")
        try:
            payload = load_remote_search_cache_payload(path)
        except Exception as exc:
            raise ValueError(f"Could not read the selected saved search: {exc}") from exc
        items = remote_search_cache_items(payload)
        if not items:
            raise ValueError("The selected saved search contains no subtitle entries.")

        query = self._normalize_search_query_text(
            (record or {}).get("query") or payload.get("anime_query") or ""
        )
        if not query:
            raise ValueError("The selected saved search has no anime name.")

        self.github_owner = getattr(self, "github_owner", None) or self.config.get("GITHUB_OWNER") or "Ajatt-Tools"
        self.github_repo = getattr(self, "github_repo", None) or self.config.get("GITHUB_REPO") or "kitsunekko-mirror"
        self.github_ref = getattr(self, "github_ref", None) or self.config.get("GITHUB_REF") or "main"
        self.remote_flag = True
        self.anime_folder_name = query
        self.remote_search_query = query
        self.all_results_items = []
        for item in items:
            entry = dict(item)
            if not entry.get("name") and entry.get("path"):
                entry["name"] = os.path.basename(str(entry["path"]))
            if entry.get("path") or entry.get("name"):
                self.all_results_items.append(entry)
        if not self.all_results_items:
            raise ValueError("The selected saved search has no usable subtitle entries.")

        try:
            self.config.set("REMOTE_FLAG", True)
            self.config.set("LAST_REMOTE_SEARCH_QUERY", query)
            self.config.set("LAST_ANIME_NAME", query)
        except Exception:
            logger.debug("Could not persist the selected saved-search context", exc_info=True)

        logger.info("Loading saved remote subtitle map directly from %s", path)
        return self._initialize_remote_from_loaded_items(hint=hint, movie_mode=bool(movie_mode))

    def _initialize_remote_from_loaded_items(
        self,
        *,
        hint: Optional[Tuple[Optional[int], Optional[int]]] = None,
        movie_mode: bool = False,
    ) -> Optional[str]:
        """Choose and download an episode from the current in-memory remote map."""
        self.build_remote_episode_maps()
        chosen_item = self._choose_initial_remote_item(hint=hint, movie_mode=movie_mode)
        if not chosen_item:
            return None

        target_remote_path = chosen_item.get("path")
        target_season = chosen_item.get("season")
        target_episode = chosen_item.get("episode")
        target_global = chosen_item.get("global")
        if movie_mode and target_season is None and target_episode is None and target_global is None:
            self.current_season, self.current_episode = None, None
        elif target_season is None and target_episode is None and target_global is not None:
            self.current_season, self.current_episode = None, int(target_global)
        else:
            self.current_season, self.current_episode = target_season, target_episode
        if not target_remote_path:
            return None
        self._update_display_anime_name_from_remote_path(target_remote_path)

        try:
            season_dir = self._season_cache_dir(target_season) if target_season is not None else self._season_cache_dir()
            filename = self.sanitize_filename(os.path.basename(target_remote_path))
            local_path = os.path.join(season_dir, filename)
            self._download_file(self._get_raw_url(target_remote_path), local_path)
        except Exception:
            logger.exception("Failed to download the selected remote subtitle: %s", target_remote_path)
            return None
        try:
            blob_url = f"https://github.com/{self.github_owner}/{self.github_repo}/blob/{self.github_ref}/{target_remote_path}"
            self.remote_url = blob_url
            self.config.set("LAST_GITHUB_URL", blob_url)
        except Exception:
            logger.debug("Could not persist the selected remote subtitle URL", exc_info=True)
        if not movie_mode:
            try:
                center_global = target_global
                if center_global is None and target_season is not None and target_episode is not None:
                    center_global = self.local_to_global(target_season, target_episode)
                if center_global is not None:
                    self._schedule_prefetch_window(center_global)
            except Exception:
                logger.exception("Failed to start prefetch after loading the saved remote map")
        return local_path

    def _initialize_remote_from_search_query(
        self,
        anime_query: str,
        hint: Optional[Tuple[Optional[int], Optional[int]]] = None,
        movie_mode: bool = False,
    ) -> Optional[str]:
        """
        Remote "init" without a URL: use a user-provided anime query to build the episode map,
        pick an initial episode (hint > remembered progress > first global), download it to cache,
        then start window downloads.

        This stores a synthesized LAST_GITHUB_URL pointing to the chosen file so the next startup
        can resume in URL-based remote init.
        """
        anime_query = self._normalize_search_query_text(anime_query or "")
        if not anime_query:
            return None

        # Default repo/ref for kitsunekko mirror if nothing else is known yet.
        self.github_owner = getattr(self, "github_owner", None) or self.config.get("GITHUB_OWNER") or "Ajatt-Tools"
        self.github_repo = getattr(self, "github_repo", None) or self.config.get("GITHUB_REPO") or "kitsunekko-mirror"
        self.github_ref = getattr(self, "github_ref", None) or self.config.get("GITHUB_REF") or "main"

        self.anime_folder_name = anime_query
        self.remote_search_query = anime_query
        try:
            self.config.set("LAST_REMOTE_SEARCH_QUERY", self.remote_search_query)
            self.config.set("LAST_ANIME_NAME", self.anime_folder_name)
        except Exception:
            pass

        if movie_mode:
            search_paths = (
                "subtitles/anime_movie",
                "subtitles/drama_movie",
                "subtitles/anime_tv",
                "subtitles/drama_tv",
            )
            merged: List[Dict] = []
            seen_paths: set[str] = set()
            for sub_path in search_paths:
                for it in self._search_remote_candidates_in_path(anime_query, sub_path):
                    p = it.get("path")
                    if not p or p in seen_paths:
                        continue
                    seen_paths.add(p)
                    merged.append(it)
            self.all_results_items = merged
            if not self.all_results_items:
                logger.info("No movie-mode remote subtitle candidates found for search query: %s", anime_query)
                return None
            try:
                self.all_results_items.sort(key=self.sort_key_per_season)
            except Exception:
                pass
        else:
            # Build / load the remote episode listing and maps.
            try:
                self._create_remote_episode_map_per_season()
            except Exception:
                logger.exception("Failed to build remote episode map from search query: %s", anime_query)
                return None
        self.build_remote_episode_maps()
        chosen_item = self._choose_initial_remote_item(hint=hint, movie_mode=movie_mode)

        if not chosen_item:
            logger.info("No remote subtitle candidates found for search query: %s", anime_query)
            return None

        target_remote_path = chosen_item.get("path")
        target_season = chosen_item.get("season")
        target_episode = chosen_item.get("episode")
        target_global = chosen_item.get("global")

        if movie_mode and target_season is None and target_episode is None and target_global is None:
            self.current_season, self.current_episode = None, None
        elif target_season is None and target_episode is None and target_global is not None:
            # If the chosen item only has global numbering, keep current_episode set so UI doesn't treat it as a movie.
            self.current_season, self.current_episode = None, int(target_global)
        else:
            self.current_season, self.current_episode = target_season, target_episode

        if not target_remote_path:
            return None
        self._update_display_anime_name_from_remote_path(target_remote_path)

        # Download synchronously so we can load immediately.
        try:
            season_dir = self._season_cache_dir(target_season) if target_season is not None else self._season_cache_dir()
            filename = self.sanitize_filename(os.path.basename(target_remote_path))
            local_path = os.path.join(season_dir, filename)
            raw_url = self._get_raw_url(target_remote_path)
            self._download_file(raw_url, local_path)
        except Exception:
            logger.exception("Failed to download chosen remote episode for search query: %s", target_remote_path)
            return None

        # Persist a concrete URL for restart-resume behavior.
        try:
            blob_url = f"https://github.com/{self.github_owner}/{self.github_repo}/blob/{self.github_ref}/{target_remote_path}"
            self.remote_url = blob_url
            self.config.set("LAST_GITHUB_URL", blob_url)
        except Exception:
            pass

        # Start background download window around the chosen global if available.
        if not movie_mode:
            try:
                center_global = target_global
                if center_global is None and target_season is not None and target_episode is not None:
                    center_global = self.local_to_global(target_season, target_episode)
                if center_global is not None:
                    self._schedule_prefetch_window(center_global)
            except Exception:
                logger.exception("Failed to start windowed background downloads for search-query init")

        return local_path
    
    def _search_remote_candidates_in_path(self, anime_query: str, repo_sub_path: str) -> List[Dict]:
        """
        Search GitHub code API for subtitle files under a specific path.
        Returns normalized items with parsed season/episode/global metadata.
        """
        if time.time() < getattr(type(self), "_github_search_retry_until", 0):
            self._last_remote_search_failure = "GitHub search rate limit; existing map retained"
            return []
        anime_query = self._normalize_search_query_text(anime_query or "")
        repo_sub_path = (repo_sub_path or "").strip().strip("/")
        if not anime_query or not repo_sub_path:
            return []

        owner = getattr(self, "github_owner", None) or self.config.get("GITHUB_OWNER") or "Ajatt-Tools"
        repo = getattr(self, "github_repo", None) or self.config.get("GITHUB_REPO") or "kitsunekko-mirror"
        if not owner or not repo:
            return []

        api_url = "https://api.github.com/search/code"
        headers = {
            "Accept": "application/vnd.github.v3+json",
            "User-Agent": "subtitle-searcher",
        }
        if self.github_token:
            headers["Authorization"] = f"token {self.github_token}"

        per_page = 100
        out: List[Dict] = []
        seen_paths: set[str] = set()

        session = requests.Session()
        session.headers.update(headers)

        for ext in ("srt", "ass"):
            q = (f'repo:{owner}/{repo} '
                 f'path:{repo_sub_path} extension:{ext} in:path "{anime_query}"')
            page = 1
            while True:
                params = {"q": q, "per_page": per_page, "page": page}
                try:
                    resp = session.get(api_url, params=params, timeout=15)
                except requests.RequestException:
                    self._last_remote_search_failure = "GitHub network error; existing map retained"
                    logger.exception("GitHub path search failed: query=%s", q)
                    break

                if resp.status_code != 200:
                    if resp.status_code in (403, 429):
                        self._defer_github_search(resp.headers)
                        self._last_remote_search_failure = "GitHub search rate limit; existing map retained"
                        logger.warning("GitHub search paused after HTTP %s; existing map retained", resp.status_code)
                        return out
                    logger.error("GitHub path search failed (%s): %s", resp.status_code, resp.text)
                    self._last_remote_search_failure = f"GitHub search failed (HTTP {resp.status_code}); existing map retained"
                    break

                data = resp.json()
                items = data.get("items", [])
                if not items:
                    break

                for it in items:
                    path = it.get("path")
                    if not path or path in seen_paths:
                        continue
                    seen_paths.add(path)
                    name = os.path.basename(path or it.get("name") or "")
                    s, e, g = self.extract_season_episode_global(name)
                    if s is None and e is None and g is not None:
                        e = int(g)
                    out.append({
                        "name": name or it.get("name"),
                        "path": path,
                        "season": s,
                        "episode": e,
                        "global": g,
                    })

                if len(items) < per_page:
                    break
                page += 1
                time.sleep(0.1)

        try:
            out.sort(key=self.sort_key_per_season)
        except Exception:
            pass
        return out

    def search_remote_movie_candidates(self, anime_query: str) -> List[Dict]:
        """
        Search order for movie subtitles:
        1) subtitles/anime_movie
        2) subtitles/drama_movie (fallback only if #1 has zero results)
        """
        anime_query = self._normalize_search_query_text(anime_query or "")
        if not anime_query:
            return []

        results = self._search_remote_candidates_in_path(anime_query, "subtitles/anime_movie")
        if results:
            return results
        logger.info("No results in subtitles/anime_movie for '%s'; falling back to subtitles/drama_movie", anime_query)
        return self._search_remote_candidates_in_path(anime_query, "subtitles/drama_movie")

    def search_remote_drama_tv_candidates(self, anime_query: str) -> List[Dict]:
        """
        Search drama TV subtitles under subtitles/drama_tv.
        """
        anime_query = self._normalize_search_query_text(anime_query or "")
        if not anime_query:
            return []
        return self._search_remote_candidates_in_path(anime_query, "subtitles/drama_tv")
    

    def _trying_search_queries(self):
        #season and episode must be in the format of the github s02e0001 or e01 and so on
        url = self.config.get("LAST_GITHUB_URL")
        github_dict = self._parse_github_url(url)
        self.github_owner = github_dict["owner"]
        self.github_repo  = github_dict["repo"]
        self.anime_folder_name = self.config.get("LAST_ANIME_NAME")
        api_url = "https://api.github.com/search/code"
        headers = {"Accept": "application/vnd.github.v3+json",
                   "Authorization": f"token {self.github_token}",
                   "User-Agent": "subtitle-searcher"}
        per_page = 100
        search_query = f"{self.anime_folder_name}"
        q = (f'repo:{self.github_owner}/{self.github_repo}'
             f' path:subtitles/anime_tv extension:ass extension:srt in:path "{search_query}"')
        params = {"q": q, "per_page": per_page}
        all_results_items: List[Dict] = []
        page = 1
        logger.info(f"Building comprehensive episode map for {q}...")
        while True:
            params["page"] = page
            resp = requests.get(api_url, headers=headers, params=params, timeout=15)
            if resp.status_code == 200:
                data = resp.json()
                items = data.get("items", [])
                if not items and page == 1:
                    logger.info("GitHub search returned 0 items for query: %s", q)
                for it in items:
                    name = os.path.basename(it.get("path") or it.get("name") or "")
                    s, e, global_e = self.extract_season_episode_global(name)
                    if s is None and e is None and global_e is None:
                        self._log_unparsed_filename(name=name, path=it.get("path"), reason="github_search_debug")
                    all_results_items.append({
                        "name": name,
                        "path": it.get("path"),
                        "season": s,
                        "episode": e,
                        "global": global_e,
                    })
                if len(items) < per_page:
                    break
                page += 1
                time.sleep(0.1)
                continue
            else:
                logger.error("GitHub search failed: %s", resp.text)
                break
        self._apply_remote_part_folder_numbering(all_results_items)
        season_offset, local_numbering, season_len_est, season_len_density = self.compute_season_offsets_per_season(all_results_items)
        self.assign_globals_per_season(all_results_items, season_offset, local_numbering, season_len_est, season_len_density)
        all_results_items.sort(key=self.sort_key_per_season)
        sxexx_to_gxx = {}
        for it in all_results_items:
            s = it.get("season")
            e = it.get("episode")
            g = it.get("global")
            if s is not None and e is not None and g is not None:
                key = f"S{int(s):02d}E{int(e):02d}"
                # prefer lowest conflict-free mapping (but if duplicates exist we keep the first seen)
                if key not in sxexx_to_gxx:
                    sxexx_to_gxx[key] = int(g)

        if all_results_items:
            safe_name = self._safe_search_query_name(self.anime_folder_name or "")
            folder_dir = os.path.join(os.path.dirname(os.path.dirname(os.path.abspath(__file__))),"github_search")
            os.makedirs(folder_dir, exist_ok=True)
            json_path = os.path.join(folder_dir, f"github_search_{safe_name}.json")
            payload = build_remote_search_cache_payload(
                anime_query=self._normalize_search_query_text(self.anime_folder_name or ""),
                last_search=q,
                repo=f"{self.github_owner}/{self.github_repo}",
                items=all_results_items,
                sxexx_to_gxx=sxexx_to_gxx,
                **self._remote_search_plan_cache_fields(),
            )
            try:
                with open(json_path, "w", encoding="utf-8") as fh:
                    json.dump(payload, fh, ensure_ascii=False, indent=2)
                logger.info("Wrote GitHub search cache to %s", json_path)
            except Exception as e:
                logger.debug("Failed to write GitHub search cache JSON: %s", e, exc_info=True)
        self.all_results_items = all_results_items
        return

    def _specific_episode_search(self,s,e):
        #season and episode must be in the format of the github s02e0001 or e01 and so on
        api_url = "https://api.github.com/search/code"
        headers = {"Accept": "application/vnd.github.v3+json",
                   "Authorization": f"token {self.github_token}",
                   "User-Agent": "subtitle-searcher"}
        per_page = 100
        if s is not None and e is not None:
            logger.info(f"Searching [S{s}E{e}] for {self.anime_folder_name}...")
            search_query = f"{self.anime_folder_name} s{s}e{e}"
        elif e is not None:
            search_query = f"{self.anime_folder_name} e{e}"
        else: search_query = f"{self.anime_folder_name}"
        q = (f'repo:{self.github_owner}/{self.github_repo}'
             f' path:subtitles/anime_tv extension:srt in:path "{search_query}"')
        params = {"q": q, "per_page": per_page}
        results: List[Dict] = []
        page = 1
        while True:
            params["page"] = page
            resp = requests.get(api_url, headers=headers, params=params, timeout=15)
            if resp.status_code == 200:
                data = resp.json()
                items = data.get("items", [])
                if not items and page == 1:
                    logger.info("GitHub search returned 0 items for query: %s", q)
                for it in items:
                    results.append({
                        "name": it.get("name"),
                        "path": it.get("path")
                    })
                if len(items) < per_page:
                    break
                page += 1
                time.sleep(0.1)
                continue
            else:
                logger.error("GitHub search failed: %s", resp.text)
                break

    @staticmethod
    def _remote_item_merge_key(item: Dict) -> str:
        if not isinstance(item, dict):
            return ""
        path = str(item.get("path") or "").replace("\\", "/").strip().casefold()
        if path:
            return f"path:{path}"
        name = str(item.get("name") or "").strip().casefold()
        return f"name:{name}" if name else ""

    def _merge_remote_episode_items(self, old_items: List[Dict], new_items: List[Dict]) -> List[Dict]:
        """
        Merge remote search results incrementally.

        New search results win for matching paths, but old entries stay available when
        a later GitHub search misses them. Local downloaded subtitle files are not touched.
        """
        merged: "OrderedDict[str, Dict]" = OrderedDict()
        fallback_idx = 0

        def add_items(items: List[Dict], *, replace: bool) -> None:
            nonlocal fallback_idx
            for item in items or []:
                if not isinstance(item, dict):
                    continue
                key = self._remote_item_merge_key(item)
                if not key:
                    fallback_idx += 1
                    key = f"fallback:{fallback_idx}"
                if replace or key not in merged:
                    merged[key] = dict(item)

        add_items(old_items, replace=False)
        add_items(new_items, replace=True)
        out = list(merged.values())
        self._apply_remote_part_folder_numbering(out)
        try:
            out.sort(key=self.sort_key_per_season)
        except Exception:
            pass
        return out

    @staticmethod
    def _roman_part_number(value: str) -> Optional[int]:
        text = (value or "").strip().lower()
        named = {
            "one": 1,
            "two": 2,
            "three": 3,
            "four": 4,
            "five": 5,
            "ii": 2,
            "iii": 3,
            "iv": 4,
            "v": 5,
        }
        if text in named:
            return named[text]
        try:
            number = int(text)
            return number if number > 0 else None
        except Exception:
            return None

    @classmethod
    def _strip_remote_part_suffix(cls, name: Optional[str]) -> str:
        text = str(name or "").strip()
        if not text:
            return ""
        token = r"\d+|one|two|three|four|five|ii|iii|iv|v"
        match = re.match(rf"(?i)^(?P<base>.+?)[\s._-]*(?:part|pt)[\s._-]*(?P<num>{token})\s*$", text)
        if not match:
            return text
        part = cls._roman_part_number(match.group("num"))
        if part is None or part <= 1:
            return text
        base = match.group("base").strip(" ._-")
        return base or text

    def _series_folder_from_remote_path(self, path: str) -> str:
        parts = str(path or "").replace("\\", "/").split("/")
        for marker in ("anime_tv", "drama_tv"):
            if marker in parts:
                idx = parts.index(marker)
                if idx + 1 < len(parts):
                    return parts[idx + 1]
        return ""

    def _part_number_from_series_folder(self, folder: str) -> Optional[int]:
        folder = str(folder or "").strip()
        if not folder:
            return None
        anime_name = self._normalize_search_query_text(getattr(self, "anime_folder_name", "") or "")
        folder_norm = self._normalize_search_query_text(folder)
        if not anime_name or not folder_norm:
            return None
        if folder_norm == anime_name:
            return 1
        match = re.match(r"(?i)^(?P<base>.+?)[\s._-]*(?:part|pt)[\s._-]*(?P<num>\d+|one|two|three|four|five|ii|iii|iv|v)$", folder)
        if not match:
            return None
        base_norm = self._normalize_search_query_text(match.group("base"))
        if base_norm != anime_name:
            return None
        return self._roman_part_number(match.group("num"))

    def _apply_remote_part_folder_numbering(self, items: List[Dict]) -> None:
        """
        Treat sibling folders like "baki-dou" and "baki-dou part 2" as sequential
        seasons when the part folder restarts its filenames at episode 1.
        """
        part_eps: dict[int, set[int]] = defaultdict(set)
        item_parts: list[tuple[Dict, Optional[int]]] = []
        for item in items or []:
            if not isinstance(item, dict):
                continue
            part = self._part_number_from_series_folder(self._series_folder_from_remote_path(item.get("path") or ""))
            item_parts.append((item, part))
            if part and part > 1 and item.get("episode") is not None:
                try:
                    part_eps[int(part)].add(int(item.get("episode")))
                except Exception:
                    pass

        restart_parts = {part for part, eps in part_eps.items() if 1 in eps}
        if not restart_parts:
            return

        for item, part in item_parts:
            if not part or part <= 1 or part not in restart_parts:
                continue
            try:
                season = int(item.get("season")) if item.get("season") is not None else None
            except Exception:
                season = None
            if season not in (None, 1):
                continue
            item["season"] = int(part)
            if item.get("episode") is not None and item.get("global") == item.get("episode"):
                item["global"] = None
            item.setdefault("part_folder", int(part))

    @staticmethod
    def _remote_search_bool(value, default: bool) -> bool:
        """Read JSON/UI boolean settings without treating ``\"false\"`` as true."""
        if value is None:
            return bool(default)
        if isinstance(value, bool):
            return value
        if isinstance(value, (int, float)):
            return bool(value)
        if isinstance(value, str):
            normalized = value.strip().casefold()
            if normalized in ("1", "true", "yes", "on"):
                return True
            if normalized in ("0", "false", "no", "off", ""):
                return False
        return bool(value)

    def _remote_search_profile_settings(self):
        """Return validated provider profiles and fallback switches.

        Configuration defaults are intentionally owned by the settings layer.
        Until those keys exist, this model uses the built-in Netflix/Amazon/Hulu
        profiles and the historic season-one unseasoned fallback.
        """
        config = getattr(self, "config", None)
        get = getattr(config, "get", None)
        raw_profiles = get("REMOTE_SEARCH_PROFILES") if callable(get) else None
        generic_raw = get("REMOTE_SEARCH_GENERIC_SEASON_ENABLED") if callable(get) else None
        unseasoned_raw = get("REMOTE_SEARCH_UNSEASONED_ENABLED") if callable(get) else None
        try:
            profiles = normalize_remote_search_profiles(raw_profiles)
        except RemoteSearchProfileError as exc:
            logger.warning("Ignoring invalid remote search profiles: %s; using defaults.", exc)
            profiles = normalize_remote_search_profiles(None)
        generic_enabled = self._remote_search_bool(generic_raw, False)
        unseasoned_enabled = self._remote_search_bool(unseasoned_raw, True)
        return profiles, generic_enabled, unseasoned_enabled

    def _remote_search_plan_cache_fields(self) -> Dict:
        profiles, generic_enabled, unseasoned_enabled = self._remote_search_profile_settings()
        return {
            "search_plan_fingerprint": remote_search_plan_fingerprint(
                profiles,
                generic_enabled=generic_enabled,
                unseasoned_enabled=unseasoned_enabled,
            ),
            "search_plan": remote_search_plan_metadata(
                profiles,
                generic_enabled=generic_enabled,
                unseasoned_enabled=unseasoned_enabled,
            ),
        }

    def _write_remote_episode_search_cache(self, items: List[Dict], *, last_search: str = "") -> None:
        if not items:
            return
        sxexx_to_gxx = {}
        for it in items:
            s = it.get("season")
            e = it.get("episode")
            g = it.get("global")
            if s is not None and e is not None and g is not None:
                key = f"S{int(s):02d}E{int(e):02d}"
                if key not in sxexx_to_gxx:
                    sxexx_to_gxx[key] = int(g)

        safe_name = self._safe_search_query_name(self.anime_folder_name or "")
        folder_dir = os.path.join(os.path.dirname(os.path.dirname(os.path.abspath(__file__))), "github_search")
        os.makedirs(folder_dir, exist_ok=True)
        json_path = os.path.join(folder_dir, f"github_search_{safe_name}.json")
        plan_fields = self._remote_search_plan_cache_fields()
        payload = build_remote_search_cache_payload(
            anime_query=self._normalize_search_query_text(self.anime_folder_name or ""),
            last_search=last_search,
            repo=f"{getattr(self, 'github_owner', None)}/{getattr(self, 'github_repo', None)}",
            items=items,
            sxexx_to_gxx=sxexx_to_gxx,
            stop_reason="manual_refresh_merge",
            **plan_fields,
        )
        try:
            with open(json_path, "w", encoding="utf-8") as fh:
                json.dump(payload, fh, ensure_ascii=False, indent=2)
            logger.info("Wrote merged GitHub search cache to %s", json_path)
        except Exception:
            logger.debug("Failed to write merged GitHub search cache JSON", exc_info=True)

    def refresh_remote_episode_map(self, force: bool = True) -> Dict[str, int | bool | str]:
        """
        Re-query remote subtitles for the current anime and merge the result into the
        existing episode map. This is intentionally index-only: cached/downloaded files
        are kept, and missing episodes are still downloaded on demand.
        """
        if not getattr(self, "remote_flag", False):
            return {"ok": False, "reason": "not_remote"}
        if not getattr(self, "anime_folder_name", None):
            return {"ok": False, "reason": "missing_anime_name"}

        old_items = [dict(item) for item in (getattr(self, "all_results_items", None) or []) if isinstance(item, dict)]
        old_count = len(old_items)
        self._last_remote_search_failure = None

        try:
            self._create_remote_episode_map_per_season(force_refresh=bool(force))
            if self._last_remote_search_failure:
                self.all_results_items = old_items
                self.build_remote_episode_maps()
                return {"ok": False, "reason": self._last_remote_search_failure}
            new_items = [dict(item) for item in (getattr(self, "all_results_items", None) or []) if isinstance(item, dict)]

            # A forced manual/auto refresh should also search the base anime path. This
            # catches newly added folders like "baki-dou part 2" even when the strict
            # season/provider query would not run the broad fallback.
            if force:
                broad_items = self._search_remote_candidates_in_path(
                    self.anime_folder_name,
                    "subtitles/anime_tv",
                )
                if self._last_remote_search_failure:
                    self.all_results_items = old_items
                    self.build_remote_episode_maps()
                    return {"ok": False, "reason": self._last_remote_search_failure}
                if broad_items:
                    new_items = self._merge_remote_episode_items(new_items, broad_items)

            self._apply_remote_part_folder_numbering(new_items)
            season_offset, local_numbering, season_len_est, season_len_density = self.compute_season_offsets_per_season(new_items)
            self.assign_globals_per_season(new_items, season_offset, local_numbering, season_len_est, season_len_density)

            merged_items = self._merge_remote_episode_items(old_items, new_items)
            self.all_results_items = merged_items
            self.build_remote_episode_maps()
            self._write_remote_episode_search_cache(merged_items, last_search=f"refresh:{self.anime_folder_name}")
            try:
                self.update_local_srt_files()
            except Exception:
                logger.debug("Failed to refresh local remote cache index after remote episode refresh", exc_info=True)
            added = max(0, len(merged_items) - old_count)
            return {"ok": True, "old_count": old_count, "new_count": len(new_items), "merged_count": len(merged_items), "added_count": added}
        except Exception as exc:
            self.all_results_items = old_items
            try:
                self.build_remote_episode_maps()
            except Exception:
                logger.debug("Failed to restore previous remote episode map after refresh error", exc_info=True)
            logger.exception("Failed to refresh remote episode map")
            return {"ok": False, "reason": str(exc)}

    def _defer_github_search(self, headers):
        try:
            reset = float(headers.get("X-RateLimit-Reset") or 0) + 3
            retry = float(headers.get("Retry-After") or 60)
        except (ValueError, TypeError):
            reset, retry = 0, 60
        type(self)._github_search_retry_until = max(time.time() + max(60, retry), reset)

    def _create_remote_episode_map_per_season(self, force_refresh: bool = False):
        #add end_season and anime name searches in the gui
        end_season = 50
        # self.anime_folder_name = "Daini no Shokugyo"
        logger.info(f"Building comprehensive episode map for {self.anime_folder_name}...")
        profiles, generic_enabled, unseasoned_enabled = self._remote_search_profile_settings()
        plan_fingerprint = remote_search_plan_fingerprint(
            profiles,
            generic_enabled=generic_enabled,
            unseasoned_enabled=unseasoned_enabled,
        )
        plan_metadata = remote_search_plan_metadata(
            profiles,
            generic_enabled=generic_enabled,
            unseasoned_enabled=unseasoned_enabled,
        )
        stale_cached_items: List[Dict] = []

        # If we already have a cached episode map JSON for this anime, prefer it over
        # hitting the GitHub Search API again (avoids rate limits / repeat work).
        safe_name = self._safe_search_query_name(self.anime_folder_name or "")
        folder_dir = os.path.join(os.path.dirname(os.path.dirname(os.path.abspath(__file__))), "github_search")
        cache_path = os.path.join(folder_dir, f"github_search_{safe_name}.json")
        if not os.path.isfile(cache_path) and os.path.isdir(folder_dir):
            normalized_query = self._normalize_search_query_text(self.anime_folder_name or "")
            prefix = "github_search_"
            suffix = ".json"
            for fn in os.listdir(folder_dir):
                if not (fn.startswith(prefix) and fn.endswith(suffix)):
                    continue
                legacy_safe = fn[len(prefix):-len(suffix)]
                if not legacy_safe:
                    continue
                legacy_query = self._normalize_search_query_text(legacy_safe.replace("_", " "))
                if legacy_query == normalized_query:
                    cache_path = os.path.join(folder_dir, fn)
                    break
        if os.path.isfile(cache_path):
            try:
                expected_repo = f"{getattr(self, 'github_owner', None)}/{getattr(self, 'github_repo', None)}"
                payload = load_remote_search_cache_payload(cache_path)
                if not remote_search_cache_repo_matches(payload, expected_repo):
                    logger.info("Cached search exists but repo mismatch; ignoring: %s", cache_path)
                else:
                    cached_items = remote_search_cache_items(payload)
                    if cached_items and remote_search_cache_plan_matches(payload, plan_fingerprint) and not force_refresh:

                        # Rewriting a large JSON and re-running regex parsing can be noticeably CPU-heavy.
                        out_items: List[Dict] = []
                        for it in cached_items:
                            if not isinstance(it, dict):
                                continue
                            if not it.get("name") and it.get("path"):
                                it = dict(it)
                                it["name"] = os.path.basename(it["path"])
                            out_items.append(it)
                        self.all_results_items = out_items
                        return
                    if cached_items:
                        # A legacy cache or a changed profile plan is still valuable if
                        # GitHub is unavailable during this refresh.  Do not use it as a
                        # fresh result, because its coverage may no longer match.
                        stale_cached_items = [dict(it) for it in cached_items if isinstance(it, dict)]
                        logger.info(
                            "Remote search cache %s; refreshing: %s",
                            "forced refresh requested" if force_refresh else "plan changed",
                            cache_path,
                        )
            except Exception:
                logger.exception("Failed to load cached GitHub search results from: %s", cache_path)

        if time.time() < getattr(type(self), "_github_search_retry_until", 0):
            self._last_remote_search_failure = "GitHub search rate limit; existing map retained"
            if stale_cached_items:
                self.all_results_items = stale_cached_items
            return
        all_results_items: List[Dict] = []
        stop_reason = None
        last_rate_info = {}
        api_url = "https://api.github.com/search/code"
        headers = {
            "Accept": "application/vnd.github.v3+json",
            "Authorization": f"token {self.github_token}",
            "User-Agent": "subtitle-searcher",
        }
        per_page = 100  
        
        def _print_rate_info(hdr):
            limit = hdr.get("X-RateLimit-Limit")
            remaining = hdr.get("X-RateLimit-Remaining")
            reset = hdr.get("X-RateLimit-Reset")
            retry_after = hdr.get("Retry-After")
            reset_time = None
            if reset:
                try:
                    reset_time = datetime.datetime.utcfromtimestamp(int(reset)).isoformat() + "Z"
                except Exception:
                    reset_time = reset
            logger.debug("GitHub rate: limit=%s remaining=%s reset=%s", limit, remaining, reset_time)
            return {"limit": limit, "remaining": remaining, "reset": reset, "retry_after": retry_after}

        session = requests.Session()
        session.headers.update(headers)

        config_get = getattr(getattr(self, "config", None), "get", None)
        provider_early_stop_enabled = self._remote_search_bool(
            config_get("SEASON_PROVIDER_EARLY_STOP_ENABLED") if callable(config_get) else None,
            False,
        )
        try:
            raw_min_found = config_get("SEASON_PROVIDER_EARLY_STOP_MIN_FOUND_SEASONS") if callable(config_get) else None
            provider_early_stop_min_found_seasons = int(raw_min_found) if raw_min_found is not None else 1
        except Exception:
            provider_early_stop_min_found_seasons = 1
        provider_early_stop_min_found_seasons = max(1, provider_early_stop_min_found_seasons)

        # The provider ID that succeeded for season one.  IDs are stable across
        # profile renames/reordering, unlike the old numeric try values.
        primary_provider_id = None
        primary_provider_label = None
        primary_provider_found_seasons = 0
        executed_queries: List[Dict] = []
        last_search = ""

        season = 1
        while True: #search season until none found
            logger.info(f"\nSearching season {season:02d}")
            found_any_for_season = False
            old_length = len(all_results_items)
            season_searching = True
            stop_season_loop = False

            strict_provider_only = (
                provider_early_stop_enabled
                and primary_provider_id is not None
                and season > 1
                and primary_provider_found_seasons >= provider_early_stop_min_found_seasons
            )

            query_plan = build_remote_search_query_plan(
                self.anime_folder_name,
                season,
                profiles,
                generic_enabled=generic_enabled,
                unseasoned_enabled=unseasoned_enabled,
            )
            if strict_provider_only:
                query_plan = tuple(query for query in query_plan if query.profile_id == primary_provider_id)

            for query in query_plan:
                search_query = query.phrase
                season_searching = query.is_seasonal
                provider_found = False

                # Prefer .srt, but if nothing is found (ass-only anime) try .ass as a fallback.
                for ext in ("srt", "ass"):
                    q = (f'repo:{self.github_owner}/{self.github_repo}'
                         f' path:subtitles extension:{ext} in:path "{search_query}"')
                    last_search = q
                    query_diagnostic = query.to_dict()
                    query_diagnostic.update({"extension": ext, "github_query": q})
                    executed_queries.append(query_diagnostic)
                    params = {"q": q, "per_page": per_page}
                    page = 1
                    while True:
                        params["page"] = page
                        try: resp = session.get(api_url, params=params, timeout=15)
                        except requests.RequestException as e:# network error: retain stale cache where possible
                            self._last_remote_search_failure = "GitHub network error; existing map retained"
                            logger.error(f"network error: {e}")
                            if stale_cached_items:
                                logger.warning("Using stale remote search cache after GitHub network failure.")
                                self.all_results_items = stale_cached_items
                            else:
                                self.all_results_items = all_results_items
                            return
                        hdr = resp.headers
                        last_rate_info = _print_rate_info(hdr)
                        if resp.status_code == 200:
                            data = resp.json()
                            items = data.get("items", [])
                            if not items:
                                if page == 1:
                                    logger.info("GitHub search returned 0 items for query: %s", q)
                                break

                            provider_found = True
                            found_any_for_season = True
                            for it in items:
                                name = os.path.basename(it.get("path") or it.get("name") or "")
                                s, e, global_e = self.extract_season_episode_global(name)
                                if s is None and e is None and global_e is None:
                                    self._log_unparsed_filename(name=name, path=it.get("path"), reason="github_search")
                                all_results_items.append({
                                    "name": name,
                                    "path": it.get("path"),
                                    "season": s,
                                    "episode": e,
                                    "global": global_e,
                                    "search_provider_id": query.profile_id,
                                    "search_provider_label": query.profile_label,
                                    "search_provider_rank": query.rank,
                                    "search_fallback_kind": query.fallback_kind,
                                })

                            # stop when fewer than per_page items returned (no more pages)
                            if len(items) < per_page:
                                break

                            page += 1

                            # Only wait when we actually need another request.
                            rem = last_rate_info.get("remaining")
                            try:
                                rem_i = int(rem) if rem is not None else None
                            except Exception:
                                rem_i = None
                            if rem_i is not None and rem_i <= 0:
                                self._defer_github_search(hdr)
                                self._last_remote_search_failure = "GitHub search rate limit; existing map retained"
                                stop_reason, stop_season_loop = "rate_limit", True
                                break

                            time.sleep(0.1)
                            continue
                        # Rate-limited or retryable responses: 403 / 429
                        if resp.status_code == 403 or resp.status_code == 429:
                            self._defer_github_search(hdr)
                            self._last_remote_search_failure = "GitHub search unavailable/rate limited; existing map retained"
                            stop_reason, stop_season_loop = "rate_limit", True
                            break
                        # Search API 1000-results cap
                        if resp.status_code == 422:
                            logger.warning("GitHub search API 422 cap reached; returning partial results")
                            self._last_remote_search_failure = "GitHub search reached its 1000-result limit; existing map retained"
                            stop_reason = "search_api_1000_cap"
                            stop_season_loop = True
                            break
                        logger.error("GitHub search failed: %s, %s", resp.status_code, resp.text)
                        stop_reason = f"http_{resp.status_code}"
                        stop_season_loop = True
                        break

                    if provider_found or stop_season_loop:
                        break
                if provider_found:
                    # Remember which provider succeeded for season 1, and count how many seasons
                    # have results on that same provider (used for optional early stopping).
                    if season == 1 and query.is_provider and primary_provider_id is None:
                        primary_provider_id = query.profile_id
                        primary_provider_label = query.profile_label
                        primary_provider_found_seasons = 1
                        if provider_early_stop_enabled:
                            logger.info(
                                "Provider early stop enabled: season 01 succeeded with %s",
                                primary_provider_label,
                            )
                    elif query.profile_id == primary_provider_id:
                        primary_provider_found_seasons += 1
                    break
                if stop_season_loop:
                    break
            if stop_season_loop:
                if stale_cached_items and stop_reason:
                    logger.warning("Using stale remote search cache after GitHub failure: %s", stop_reason)
                    self.all_results_items = stale_cached_items
                    return
                break

            if strict_provider_only and not found_any_for_season and primary_provider_id is not None:
                provider_label = primary_provider_label or primary_provider_id
                stop_reason = f"provider_early_stop:{provider_label}:S{season:02d}"
                logger.info(
                    "Provider early stop: no results for %s season %02d (after %d seasons found on that provider). Stopping season search.",
                    provider_label,
                    season,
                    primary_provider_found_seasons,
                )
                break
            if not found_any_for_season:
                logger.info(f"No providers found results for season {season:02d}, stopping.")
                break  # stop season loop entirely
            logger.info("For season %s found %s files", season, len(all_results_items) - old_length)
            if not season_searching:
                if stop_reason is None:
                    stop_reason = "fallback_unseasoned_search"
                break
            season += 1
            if season == end_season:
                break
            if self.anime_folder_name == "HUNTERÃ—HUNTER" and season == 7:
                break
            if self.anime_folder_name == "Shingeki no Kyojin" and season == 8:
                break
            if self.anime_folder_name == "One Piece" and season == 40:
                break
        self._apply_remote_part_folder_numbering(all_results_items)
        season_offset, local_numbering, season_len_est, season_len_density = self.compute_season_offsets_per_season(all_results_items)
        self.assign_globals_per_season(all_results_items, season_offset, local_numbering, season_len_est, season_len_density)
        all_results_items.sort(key=self.sort_key_per_season)
        sxexx_to_gxx = {}
        for it in all_results_items:
            s = it.get("season")
            e = it.get("episode")
            g = it.get("global")
            if s is not None and e is not None and g is not None:
                key = f"S{int(s):02d}E{int(e):02d}"
                # prefer lowest conflict-free mapping (but if duplicates exist we keep the first seen)
                if key not in sxexx_to_gxx:
                    sxexx_to_gxx[key] = int(g)

        if all_results_items:
            safe_name = self._safe_search_query_name(self.anime_folder_name or "")
            folder_dir = os.path.join(os.path.dirname(os.path.dirname(os.path.abspath(__file__))),"github_search")
            os.makedirs(folder_dir, exist_ok=True)
            json_path = os.path.join(folder_dir, f"github_search_{safe_name}.json")
            payload = build_remote_search_cache_payload(
                anime_query=self._normalize_search_query_text(self.anime_folder_name or ""),
                last_search=last_search,
                repo=f"{self.github_owner}/{self.github_repo}",
                items=all_results_items,
                sxexx_to_gxx=sxexx_to_gxx,
                stop_reason=stop_reason,
                rate_info=last_rate_info,
                search_plan_fingerprint=plan_fingerprint,
                search_plan=plan_metadata,
                executed_queries=executed_queries,
            )
            try:
                with open(json_path, "w", encoding="utf-8") as fh:
                    json.dump(payload, fh, ensure_ascii=False, indent=2)
                logger.info("Wrote GitHub search cache to %s", json_path)
            except Exception as e:
                logger.debug("Failed to write GitHub search cache JSON: %s", e, exc_info=True)
        self.all_results_items = all_results_items
        return
    
    def sort_key_per_season(self, it):
        # 1) items with global first
        if it.get("global") is not None:
            return (0, it["global"])
        # 2) then season+episode
        if it.get("season") is not None and it.get("episode") is not None:
            return (1, it["season"], it["episode"])
        # 3) unknowns last
        return (2, it.get("name", ""))

    def compute_season_offsets_per_season(self, items):
        """
        Returns (season_offset, local_numbering, season_len_est, season_len_density)
        - season_offset: dict season -> offset (used when season uses local numbering)
        - local_numbering: dict season -> bool (True if season's episode numbers are local i.e. include E1)
        - season_len_est: dict season -> estimated local season length (robust against outliers like S02E074)
        - season_len_density: dict season -> density of observed episodes in [1..season_len_est]
        """
        season_eps = defaultdict(set)     # season -> set(episode numbers)
        season_eps_by_provider = defaultdict(lambda: defaultdict(set))  # season -> provider -> set(episode numbers)
        pairs = defaultdict(lambda: defaultdict(set))  # season -> episode -> set(globals)

        def _provider_token(s: str) -> str:
            s = (s or "").lower()
            if "netflix" in s:
                return "netflix"
            if "amazon" in s:
                return "amazon"
            if "hulu" in s:
                return "hulu"
            if "bandai" in s:
                return "bandai"
            if "TV" in s:
                return "TV"
            return "other"

        for it in items:
            s = it.get("season")
            e = it.get("episode")
            g = it.get("global")
            if s is None or e is None:
                continue
            season_eps[s].add(int(e))
            # Fresh profile-plan results carry provenance explicitly.  Older
            # caches and broad path searches retain the filename/path heuristic.
            prov = str(it.get("search_provider_id") or "").strip().casefold()
            if not prov:
                prov = _provider_token(it.get("name") or it.get("path") or "")
            season_eps_by_provider[s][prov].add(int(e))
            if g is not None:
                pairs[s][int(e)].add(int(g))

        # Decide whether seasons use local numbering (contain an episode 1) or not.
        local_numbering = {s: (1 in eps) for s, eps in season_eps.items()}

        # Estimate local season length (used for robust running offsets and per-item heuristics).
        # Some sources mix global numbering into "seasoned" files (e.g. S02E074 meaning global 74),
        # so using max(eps) overestimates the true local season length and breaks later season offsets.
        season_len_est = {}
        season_len_density = {}

        def _estimate_local_len(eps: set[int]) -> tuple[int, float]:
            eps = {int(x) for x in eps if x is not None and int(x) > 0}
            if not eps:
                return 0, 0.0
            mx = max(eps)
            # Not enough samples -> don't guess; treat as full span.
            if len(eps) < 10 or 1 not in eps:
                return mx, (len(eps) / mx) if mx else 0.0

            # Choose the largest k where observed density in [1..k] stays high.
            threshold = 0.80
            seen = 0
            best_k = 1
            best_density = 1.0
            for k in sorted(eps):
                seen += 1
                density = seen / k
                if density >= threshold:
                    best_k = k
                    best_density = density
            return best_k, float(best_density)

        preferred_provider_order = ("netflix", "amazon", "hulu")
        for s, eps in season_eps.items():
            if not local_numbering.get(s, False):
                continue

            eps_for_len = eps
            for prov in preferred_provider_order:
                cand = season_eps_by_provider.get(s, {}).get(prov)
                if cand and 1 in cand:
                    eps_for_len = cand
                    break

            k, dens = _estimate_local_len(eps_for_len)
            season_len_est[int(s)] = int(k)
            season_len_density[int(s)] = float(dens)

        # Compute offsets from explicit (season,episode)->global pairs (one vote per episode)
        offsets_votes = defaultdict(list)
        for s, ep_map in pairs.items():
            # For each episode in this season that has explicit global(s), create votes
            for e, gs in ep_map.items():
                # If multiple different global values exist for same (s,e), take them all once
                for gg in gs:
                    offsets_votes[s].append(int(gg) - int(e))

        season_offset = {}
        # Accept majority offsets for seasons that use local numbering
        for s, votes in offsets_votes.items():
            if not votes:
                continue
            cnt = Counter(votes)
            most_common, count = cnt.most_common(1)[0]
            # require at least one clear vote and either >=2 votes or >50% agreement
            if count >= max(1, len(votes) * 0.5):
                season_offset[s] = most_common

        # Fallback: compute cumulative running global using max episode (deduped) for previous seasons
        ordered = sorted(season_eps.keys())
        running = 0
        for s in ordered:
            if local_numbering.get(s, True):
                # If no computed offset, use running as fallback
                if s not in season_offset:
                    season_offset[s] = running
                # Use robust local season length estimate rather than max(eps) to avoid outliers
                # inflating later season offsets.
                est_len = season_len_est.get(int(s))
                if est_len is None:
                    est_len = max(season_eps[s]) if season_eps[s] else 0
                running = max(running, season_offset[s] + int(est_len))
            else:
                # season uses global numbering: update running to be at least the max global seen
                running = max(running, max(season_eps[s]) if season_eps[s] else running)

        return season_offset, local_numbering, season_len_est, season_len_density

    def assign_globals_per_season(self, items, season_offset, local_numbering, season_len_est, season_len_density):
        used_globals = set(it['global'] for it in items if it.get('global') is not None)
        season_item_counts = Counter()
        for it in items:
            s = it.get('season')
            e = it.get('episode')
            if s is None or e is None:
                continue
            season_item_counts[int(s)] += 1

        for it in items:
            if it.get('global') is not None:
                continue
            s = it.get('season')
            e = it.get('episode')
            if s is None or e is None:
                continue
            # If season uses global numbering already -> use episode value as global
            if not local_numbering.get(s, True):
                it['global'] = int(e)
            else:
                # Default mapping assumes local numbering within a season.
                # If we have strong evidence that this season has a dense low-episode range
                # (e.g. 1..50) and this particular item has an episode number far above that,
                # it's likely using global numbering despite having an Sxx prefix.
                local_len = season_len_est.get(int(s))
                dens = season_len_density.get(int(s), 0.0)
                if (local_len is not None
                        and season_item_counts.get(int(s), 0) >= 10
                        and int(local_len) >= 10
                        and float(dens) >= 0.85
                        and int(e) > int(local_len) + 2):
                    it['global'] = int(e)
                    it.setdefault('conflicts', []).append('season_mixed_numbering')
                else:
                    it['global'] = int(season_offset.get(s, 0)) + int(e)

            if it['global'] in used_globals:
                it.setdefault('conflicts', []).append('global_collision')
            used_globals.add(it['global'])

    @staticmethod
    def _remote_provider_rank(item: Dict) -> int:
        """Return a stable, lower-is-better configured provider rank."""
        try:
            rank = int(item.get("search_provider_rank"))
            return rank if rank >= 0 else 1000000
        except (TypeError, ValueError, AttributeError):
            return 1000000

    @staticmethod
    def _remote_item_stable_name(item: Dict) -> str:
        return str(item.get("path") or item.get("name") or "").replace("\\", "/").casefold()

    def build_remote_episode_maps(self):
        """
        Build convenient lookup maps from self.all_results_items:
        - self.remote_episode_map_global: global_index -> item
        - self.remote_episode_map_season: season -> list[item]
        Each item contains: season, episode, global, path, name.
        """
        self.remote_episode_map_global = {}
        self.remote_episode_map_season = defaultdict(list)
        if not getattr(self, "all_results_items", None):
            return
        for it in self.all_results_items:
            s = it.get("season")
            e = it.get("episode")
            g = it.get("global")
            path = it.get("path") or it.get("name")
            name = it.get("name")
            entry = {"season": s, "episode": e, "global": g, "path": path, "name": name}
            for key in (
                "search_provider_id",
                "search_provider_label",
                "search_provider_rank",
                "search_fallback_kind",
            ):
                if key in it:
                    entry[key] = it[key]
            entry["_provider_rank"] = self._remote_provider_rank(it)
            entry["_score"] = self._subtitle_candidate_score(
                name,
                path,
                include_provider_preference=not bool(it.get("search_provider_id")),
            )
            if g is not None:
                try:
                    gi = int(g)
                    prev = self.remote_episode_map_global.get(gi)
                    # Subtitle quality remains the primary decision.  Exact
                    # configured-provider provenance only resolves ties, then
                    # path makes old/broad results deterministic as well.
                    is_better = prev is None
                    if prev is not None:
                        candidate_score = int(entry["_score"])
                        previous_score = int(prev.get("_score") or 0)
                        if candidate_score != previous_score:
                            is_better = candidate_score > previous_score
                        else:
                            candidate_rank = int(entry.get("_provider_rank", 1000000))
                            previous_rank = int(prev.get("_provider_rank", 1000000))
                            if candidate_rank != previous_rank:
                                is_better = candidate_rank < previous_rank
                            else:
                                is_better = self._remote_item_stable_name(entry) < self._remote_item_stable_name(prev)
                    if is_better:
                        self.remote_episode_map_global[gi] = entry
                except Exception:
                    pass
            if s is not None:
                try:
                    self.remote_episode_map_season[int(s)].append(entry)
                except Exception:
                    pass
        # sort season lists by episode, but keep the "best" variant first for each episode
        for s, lst in self.remote_episode_map_season.items():
            lst.sort(
                key=lambda x: (
                    x.get("episode") or 0,
                    -(x.get("_score") or 0),
                    x.get("_provider_rank", 1000000),
                    x.get("global") or 0,
                    self._remote_item_stable_name(x),
                )
            )

    def global_to_local(self, global_idx: int) -> Tuple[Optional[int], Optional[int]]:
        """Return (season, episode) for a given global index, or (None, None)."""
        if global_idx is None:
            return None, None
        if not hasattr(self, "remote_episode_map_global"):
            self.build_remote_episode_maps()
        it = self.remote_episode_map_global.get(int(global_idx))
        if not it:
            return None, None
        return (int(it["season"]) if it.get("season") is not None else None,
                int(it["episode"]) if it.get("episode") is not None else None)

    def local_to_global(self, season: Optional[int], episode: Optional[int]) -> Optional[int]:
        """Return global index for given local season/episode if known, else None."""
        if season is None or episode is None:
            return None
        if not hasattr(self, "remote_episode_map_season"):
            self.build_remote_episode_maps()
        for it in self.remote_episode_map_season.get(int(season), []):
            if it.get("episode") == int(episode) and it.get("global") is not None:
                return int(it["global"])
        return None

    def get_current_global(self) -> Optional[int]:
        """Try to determine a global index for the currently loaded subtitle."""
        if self.source_kind == "jimaku":
            if (self.source_descriptor or {}).get("episode_key") and self.jimaku.series.get(self.source_descriptor):
                return self.jimaku.series.resolve(self.source_descriptor)["global"]
            if self.srt_file:
                _s, _e, absolute = self.jimaku.episode_for_path(
                    self.srt_file, self.source_descriptor, self.extract_season_episode_global)
                return absolute or self.current_episode
            return self.current_episode
        # 1) try to parse from the current filename
        if getattr(self, "srt_file", None):
            _, _, g = self.extract_season_episode_global(os.path.basename(self.srt_file))
            if g:
                return int(g)
        # 2) try mapping from current season/episode
        if getattr(self, "current_season", None) and getattr(self, "current_episode", None):
            g = self.local_to_global(self.current_season, self.current_episode)
            if g:
                return g
        # 3) last-resort: if remote path corresponds to an item with global
        if getattr(self, "remote_path", None) and getattr(self, "all_results_items", None):
            basename = os.path.basename(self.remote_path)
            for it in self.all_results_items:
                if it.get("name") == basename or it.get("path") == self.remote_path:
                    if it.get("global") is not None:
                        return int(it["global"])
        return None

    def download_window_around_global(self, center_global: int, window: int, async_download: bool = True):
        """
        Download files with global indices in [center_global - window, center_global + window].
        Creates season cache dirs and downloads missing subtitle files.

        If async_download is True, downloads are queued onto a small fixed set of daemon
        worker threads (smears CPU usage and avoids spawning one thread per file).
        """
        if center_global is None:
            return []
        if not hasattr(self, "remote_episode_map_global"):
            self.build_remote_episode_maps()

        got: List[str] = []
        lo = max(1, int(center_global) - int(window))
        hi = int(center_global) + int(window)

        # Prefer downloading "closest to the center" first (helps next/prev navigation).
        ordered_globals: List[int] = [int(center_global)]
        for d in range(1, int(window) + 1):
            ordered_globals.append(int(center_global) - d)
            ordered_globals.append(int(center_global) + d)
        # Clamp + de-dup while keeping order.
        seen_g: set[int] = set()
        ordered_globals = [g for g in ordered_globals if lo <= g <= hi and (g not in seen_g and not seen_g.add(g))]

        for g in ordered_globals:
            item = self.remote_episode_map_global.get(int(g))
            if not item or not item.get("path"):
                continue
            season = item.get("season") or self.current_season
            season_dir = self._season_cache_dir(season)
            filename = self.sanitize_filename(os.path.basename(item["path"]))
            local_path = os.path.join(season_dir, filename)
            if os.path.exists(local_path):
                got.append(local_path)
                continue
            raw_url = self._get_raw_url(item["path"])
            if not async_download:
                try:
                    self._download_file(raw_url, local_path)
                    got.append(local_path)
                except Exception:
                    pass
            else:
                self._enqueue_download(raw_url, local_path)
                got.append(local_path)

        # Only refresh local index for synchronous downloads where we know files exist now.
        if not async_download:
            try:
                self.update_local_srt_files()
            except Exception:
                logger.exception("Failed to refresh local_srt_files after synchronous window download")
        return got

    def _remote_item_cache_path(self, item: dict, fallback_season: Optional[int] = None) -> Optional[str]:
        if not item or not item.get("path"):
            return None
        try:
            season = item.get("season")
            if season is None:
                season = fallback_season if fallback_season is not None else self.current_season
            season_dir = self._season_cache_dir(season)
            filename = self.sanitize_filename(os.path.basename(item["path"]))
            return os.path.join(season_dir, filename)
        except Exception:
            return None

    def schedule_episode_preload_around_current(self, center_global: Optional[int] = None) -> None:
        """
        Low-priority preparation for adjacent remote episodes.

        Downloads use the normal throttled queue. Parsing runs on one background
        worker and stores a small prepared payload cache for near-instant switches.
        """
        if self.source_kind == "jimaku" and not self.startup_needs_source and self.current_episode is not None:
            _season, _episode, absolute = self.jimaku.episode_for_path(
                self.srt_file, self.source_descriptor, self.extract_season_episode_global)
            scope = "global" if absolute is not None or self.current_season is None else "season"
            self.jimaku.prefetch(self.source_descriptor, absolute or self.current_episode,
                None if scope == "global" else self.current_season, scope,
                self.extract_season_episode_global, self._config_int("DOWNLOAD_WINDOW", 2, minimum=0, maximum=50))
            return
        if (self._shutdown_event.is_set() or not getattr(self, "remote_flag", False)
                or getattr(self, "startup_needs_source", False)):
            return
        if not getattr(self, "remote_episode_map_global", None):
            return

        if center_global is None:
            try:
                center_global = self.get_current_global()
            except Exception:
                center_global = None
        if center_global is None:
            return

        radius = self._config_int("EPISODE_PRELOAD_RADIUS", 1, minimum=0, maximum=5)
        if radius <= 0:
            return

        remote_map = getattr(self, "remote_episode_map_global", None) or {}
        ordered_globals: list[int] = []
        for distance in range(1, radius + 1):
            ordered_globals.append(int(center_global) + distance)
            ordered_globals.append(int(center_global) - distance)

        for g in ordered_globals:
            item = remote_map.get(int(g))
            if not item or not item.get("path"):
                continue
            local_path = self._remote_item_cache_path(item)
            if not local_path:
                continue
            if os.path.exists(local_path):
                self._enqueue_episode_prepare(local_path, item)
                continue
            raw_url = self._get_raw_url(item["path"])
            self._enqueue_download(raw_url, local_path, prepare_after=True, prepare_rec=item)

    def update_local_srt_files(self):
        """
        Scan cache and build self.local_srt_files: list of dicts with keys:
        'season','episode','global','path','name'
        """
        self.local_srt_files = []
        base = self._get_cache_base_dir()
        anime_dir = os.path.join(base, self.anime_folder_name) if self.anime_folder_name else base
        if not os.path.isdir(anime_dir):
            return self.local_srt_files
        for root, _dirs, files in os.walk(anime_dir):
            for fn in files:
                if not fn.lower().endswith((".srt", ".ass", ".ssa")):
                    continue
                full = os.path.join(root, fn)
                s, e, g = self.extract_season_episode_global(fn)
                if s is None and e is None and g is None:
                    self._log_unparsed_filename(name=fn, path=full, reason="local_cache_scan")
                # Normalize global-only files so they behave like episodes in the UI/navigation.
                if s is None and e is None and g is not None:
                    e = int(g)
                # if file name had no explicit global, try to map via remote maps
                if g is None and s is not None and e is not None:
                    g = self.local_to_global(s, e)
                rec = {"season": s, "episode": e, "global": g, "path": full, "name": fn}
                # Used only for deterministic selection when multiple variants exist for one episode.
                rec["_score"] = self._subtitle_candidate_score(fn, full)
                self.local_srt_files.append(rec)
        # Keep selection deterministic: prefer higher-scored (JP, SxxExx) variants when duplicates exist.
        def _sort_key(x):
            g = x.get("global")
            s = x.get("season") or 0
            e = x.get("episode") or 0
            sc = x.get("_score") or 0
            if g is not None:
                return (0, int(g), -int(sc), x.get("name") or "")
            return (1, int(s), int(e), -int(sc), x.get("name") or "")
        self.local_srt_files.sort(key=_sort_key)
        return self.local_srt_files



    def _parse_github_url(self, url: str) -> Dict[str, Optional[str]]:  
        p = urlparse(url)
        path = unquote(p.path)
        parts = path.strip('/').split('/')
        out = {'owner': None, 'repo': None, 'ref': None, 'path': None, 'is_file': False, 'filename': None}
        if p.netloc.endswith('github.com'):
            if len(parts) >= 2:
                out['owner'] = parts[0]
                out['repo'] = parts[1]
            if len(parts) >= 3 and parts[2] in ('blob', 'tree'):
                mode = parts[2]
                if len(parts) >= 4:
                    out['ref'] = parts[3]
                    internal = parts[4:]
                    out['path'] = '/'.join(internal) if internal else ''
                    if mode == 'blob' and out['path']:
                        out['is_file'] = True
                        out['filename'] = os.path.basename(out['path'])
            else:
                out['path'] = '/'.join(parts[2:]) if len(parts) > 2 else ''
        elif p.netloc == 'raw.githubusercontent.com':
            if len(parts) >= 4:
                out['owner'], out['repo'], out['ref'] = parts[0], parts[1], parts[2]
                out['path'] = '/'.join(parts[3:])
                out['is_file'] = True
                out['filename'] = os.path.basename(out['path'])
        return out

    # ---------------------- Diagnostics: unparsed filenames ----------------------
    def _get_unparsed_log_path(self) -> str:
        folder_dir = os.path.join(os.path.dirname(os.path.dirname(os.path.abspath(__file__))), "github_search")
        os.makedirs(folder_dir, exist_ok=True)
        return os.path.join(folder_dir, "unparsed_episode_names.tsv")

    def _ensure_unparsed_seen_loaded(self) -> None:
        if getattr(self, "_unparsed_seen_loaded", False):
            return
        self._unparsed_seen_loaded = True
        self._unparsed_seen = set()
        log_path = self._get_unparsed_log_path()
        try:
            with open(log_path, "r", encoding="utf-8", errors="replace") as fh:
                for raw in fh:
                    line = raw.rstrip("\n")
                    if not line:
                        continue
                    parts = line.split("\t")
                    # expected: ts, anime, name, path, reason
                    key = None
                    if len(parts) >= 4:
                        key = parts[3] or parts[2]
                    elif len(parts) >= 3:
                        key = parts[2]
                    if key:
                        self._unparsed_seen.add(key)
        except FileNotFoundError:
            pass
        except Exception:
            logger.exception("Failed to read unparsed log file: %s", log_path)

    def _log_unparsed_filename(self, name: str, path: Optional[str] = None, reason: str = "") -> None:
        if not name:
            return
        lock = getattr(self, "_unparsed_log_lock", None)
        if lock is None:
            self._unparsed_log_lock = threading.Lock()
            lock = self._unparsed_log_lock

        with lock:
            self._ensure_unparsed_seen_loaded()
            log_path = self._get_unparsed_log_path()

            key = path or name
            if key in self._unparsed_seen:
                return
            self._unparsed_seen.add(key)

            def _clean(s: Optional[str]) -> str:
                s = s or ""
                return s.replace("\t", " ").replace("\r", " ").replace("\n", " ").strip()

            ts = datetime.datetime.utcnow().isoformat() + "Z"
            anime = getattr(self, "anime_folder_name", None) or ""
            line = f"{_clean(ts)}\t{_clean(anime)}\t{_clean(name)}\t{_clean(path)}\t{_clean(reason)}\n"
            try:
                with open(log_path, "a", encoding="utf-8") as fh:
                    fh.write(line)
            except Exception:
                logger.exception("Failed to append to unparsed log file: %s", log_path)

# ---------------------- helpers: cache dirs ----------------------base
    def _season_cache_dir(self, season: Optional[int] = None) -> str:
        base = self._get_cache_base_dir()
        season_num = season if season is not None else self.current_season
        # Avoid creating "SeasonNone" folders; use Season0 for global-only numbering.
        if season_num is None:
            season_num = 0
        season_dir = os.path.join(base, self.anime_folder_name,f"Season{season_num}")
        if not os.path.exists(season_dir):
            os.makedirs(season_dir, exist_ok=True)
        return season_dir
    
    def _get_cache_base_dir(self) -> str: #get current base directory
        project_root = os.path.dirname(os.path.abspath(os.path.join(__file__, "..")))
        base = os.path.join(project_root, "cache_github")
        os.makedirs(base, exist_ok=True)
        return base
# ---------------------- helpers: cache dirs ----------------------

# ---------------------- Helpers: parsing ----------------------
    def normalize_name(self, name: str) -> str:
        s = name.replace('\\','/').split('/')[-1]
        s = re.sub(r'\[.*?\]', '', s)
        s = re.sub(r'\{.*?\}', '', s)
        s = re.sub(r'\.(mkv|mp4|srt|ass|avi)$', '', s, flags=re.IGNORECASE)
        s = s.replace('â€“','-').replace('â€”','-')
        s = re.sub(r'\b\d{4}-\d{2}-\d{2}\b', '', s)
        tokens = re.split(r'([.\s_\-()\[\]]+)', s)
        filtered = []
        for t in tokens:
            if re.match(r'[.\s_\-()\[\]]+', t):
                filtered.append(t)
            else:
                if not self.is_noise_token(t):
                    filtered.append(t)
        s2 = ''.join(filtered).strip()
        s2 = re.sub(r'[._]+', ' ', s2)
        s2 = re.sub(r'\s+', ' ', s2).strip()
        return s2

    def _subtitle_candidate_score(
        self,
        name: Optional[str],
        path: Optional[str] = None,
        *,
        include_provider_preference: bool = True,
    ) -> int:
        """
        Heuristic score to prefer "better" subtitle variants when multiple files map to the same episode/global.

        Goals (user preference):
        - Prefer Japanese subs (ja/jpn/ja[cc]) over English.
        - Prefer filenames containing SxxExx when available.
        - Keep behavior deterministic (avoid "last one wins" overwrites).
        """
        text = f"{name or ''} {path or ''}"
        t = text.lower()
        score = 0

        # Language preference (strong)
        if re.search(r'(?i)(?:^|[^a-z0-9])(jpn|ja)(?:$|[^a-z0-9])', text) or "ja[cc]" in t:
            score += 200
        if re.search(r'(?i)(?:^|[^a-z0-9])(eng|english)(?:$|[^a-z0-9])', text):
            score -= 300
        # Common compact token " en" / ".en." / "_en_" etc.
        if re.search(r'(?i)(?:^|[^a-z0-9])en(?:$|[^a-z0-9])', text):
            score -= 150

        # Prefer explicit season/episode tags in filename.
        if re.search(r'(?i)\bS\d{1,2}[ ._\-]*E\d{1,4}\b', text):
            score += 120
        # Weak positive: other episode markers (still better than nothing)
        if re.search(r'(?i)\b(?:ep|episode)\s*\.?\s*\d{1,4}\b', text):
            score += 25
        if re.search(r'(?i)\bE\d{1,4}\b', text):
            score += 15
        if re.search(r'ç¬¬\s*\d{1,4}\s*è©±', text):
            score += 20
        if re.search(r'(?:ã‚·ãƒ¼ã‚ºãƒ³|ï½¼ï½°ï½½ï¾žï¾)\s*\d{1,2}\s*[-â€â€‘â€“â€”ãƒ¼]\s*\d{1,4}', text):
            score += 30

        # Legacy/broad searches have no structured provenance, so retain their
        # historical filename/path hint.  Configured provider-plan results use
        # their explicit rank after quality scoring instead.
        if include_provider_preference:
            if "netflix" in t:
                score += 10
            if "amazon" in t:
                score += 5

        return int(score)
    
    def is_noise_token(self, token: str) -> bool:
        t = token.lower().strip(" ._-()[]{}")
        if not t:
            return True
        if re.match(r'^\d{3,4}p$', t): return True
        if re.match(r'^\d{3,4}x\d{3,4}$', t): return True
        if t in self.NOISE_TOKENS: return True
        if re.match(r'^(x26[45]|av1|hevc|h264|aac|ac3|flac)$', t):
            return True
        if re.match(r'^(19|20)\d{2}$', t):
            return True
        return False

    def extract_season_episode_global(self, filename: str, folder_path: Optional[str] = None) -> Tuple[Optional[int], Optional[int], Optional[int]]:
        name = filename or ""
        s = e = g = None
        n = name.replace('\u2013', '-').replace('\u2014', '-')
        def is_probable_episode_number(num: int) -> bool:
            if 1 <= num <= 1600:
                return True
        # Regexes
        # Episode numbers can be up to 4 digits for long-running shows (e.g. One Piece E1135).
        #
        # IMPORTANT: We can't rely on \b boundaries for SxxEyy because many Japanese filenames are like:
        # "åæŽ¢åµã‚³ãƒŠãƒ³S10 E1 - ç¬¬384è©±..." (no separator before "S").
        # Use an ASCII-only "not preceded by [A-Za-z0-9]" guard instead.
        re_s_e_paren = re.compile(
            r'(?xi)(?<![A-Za-z0-9])S(?P<s>\d{1,2})[ ._\-]*E(?P<e>\d{1,4})(?!\d)'
            r'[^()\[\]]*[\(\[]\s*(?P<g>\d{1,4})\s*[\)\]]'
        )
        re_s_e = re.compile(r'(?xi)(?<![A-Za-z0-9])S(?P<s>\d{1,2})[ ._\-]*E(?P<e>\d{1,4})(?!\d)')
        re_s_paren = re.compile(r'(?xi)(?<![A-Za-z0-9])S(?P<s>\d{1,2})(?!\d)[ ._\-]*[\(\[]\s*(?P<g>\d{1,4})\s*[\)\]]')
        re_episode_number = re.compile(r'(?xi)\b(?:ep|episode|ep\.)[ ._\-#]*(?P<num>\d{1,4})\b')
        # Similar to SxxEyy: don't rely on \b because filenames can contain "_E60_" etc.
        re_e_token = re.compile(r'(?xi)(?<![A-Za-z0-9])E(?P<num>\d{1,4})(?!\d)')
        # Japanese "ç¬¬384è©±" style global episode markers.
        # Use explicit unicode escapes to avoid source-encoding / mojibake issues.
        re_jp_episode = re.compile(r'(?x)\u7b2c\s*(?P<num>\d{1,4})\s*\u8a71')
        re_jp_season_dash = re.compile(r'(?x)(?:ã‚·ãƒ¼ã‚ºãƒ³|ï½¼ï½°ï½½ï¾žï¾)\s*(?P<s>\d{1,2})\s*[-â€â€‘â€“â€”ãƒ¼]\s*(?P<e>\d{1,4})')
        re_bracket_number = re.compile(r'[\(\[]\s*(\d{1,4})\s*[\)\]]')
        re_trailing_number = re.compile(r'(?xi)(?:[_\-. ]|^)(?P<num>\d{1,4})(?:\.[a-z0-9]{1,6})?$')
        # Common fansub pattern: "Show Name - 123 [720p].srt" (no season info -> treat as global)
        re_dash_number = re.compile(r'(?x)\s-\s(?P<num>\d{1,4})\b')
        # Compact variant: "Kyojin-19[...].ass" / "Show-76(...).srt"
        # Avoid matching resolutions like "-1080p" by rejecting letters right after the digits.
        re_dash_number_compact = re.compile(r'(?x)-(?P<num>\d{1,4})(?![A-Za-z])')

        # 1) SxxEyy (GGG) -> explicit local + bracketed global
        m = re_s_e_paren.search(n)
        if m:
            try:
                s = int(m.group('s')); e = int(m.group('e')); gnum = int(m.group('g'))
                if is_probable_episode_number(gnum):
                    g = gnum
                else:
                    g = None
            except Exception:
                pass
            if s == 1 and e is not None:
                g = e
            return s, e, g

        # 2) SxxEyy -> local episode (conservative: do not treat as global unless we have
        # an explicit global marker like "ç¬¬384è©±" in the same filename).
        m = re_s_e.search(n)
        if m:
            try:
                s = int(m.group('s')); e = int(m.group('e'))
            except Exception:
                return None, None, None
            # If the filename contains an explicit global episode marker, prefer it.
            # Example: "åæŽ¢åµã‚³ãƒŠãƒ³S10 E1 - ç¬¬384è©±...srt" -> s=10,e=1,g=384.
            m_g = re_jp_episode.search(n)
            if m_g:
                try:
                    gnum = int(m_g.group("num"))
                    if is_probable_episode_number(gnum):
                        return s, e, gnum
                except Exception:
                    pass
            if s == 1:
                return s, e, e
            return s, e, None

        # 3) Sxx (GGG) -> season present, bracket likely a global index (no E present)
        m = re_s_paren.search(n)
        if m:
            try:
                s = int(m.group('s')); gnum = int(m.group('g'))
                if is_probable_episode_number(gnum):
                    g = gnum
            except Exception:
                pass
            if s == 1 and g is not None:
                return s, g, g
            return s, None, g

        # 4) textual "Season X Episode Y"
        re_season_episode_words = re.compile(r'(?xi)\bseason[ ._\-]*(?P<s>\d{1,2})[^\d]{0,12}episode[ ._\-]*(?P<e>\d{1,4})\b')
        m = re_season_episode_words.search(n)
        if m:
            try:
                s = int(m.group('s')); e = int(m.group('e'))
            except Exception:
                return None, None, None
            if s == 1:
                return s, e, e
            return s, e, None

        # 4b) Japanese "ã‚·ãƒ¼ã‚ºãƒ³X-Y" (common on some subtitle sources)
        m = re_jp_season_dash.search(n)
        if m:
            try:
                s = int(m.group('s')); e = int(m.group('e'))
            except Exception:
                return None, None, None
            if s == 1:
                return s, e, e
            return s, e, None

        # 5) "Ep 38" or "Episode 38" - if a season exists elsewhere treat as local episode; else treat as global
        m = re_episode_number.search(n)
        if m:
            try:
                num = int(m.group('num'))
                if not is_probable_episode_number(num):
                    raise ValueError
            except Exception:
                return None, None, None

            s_m = re.search(r"(?xi)\bS(?P<s>\d{1,2})\b", n)
            if s_m:
                s = int(s_m.group("s"))
                if s == 1:
                    return s, num, num
                return s, num, None

            return None, None, num

        # 5b) standalone "E254" token - if a season exists elsewhere treat as local; else treat as global
        m = re_e_token.search(n)
        if m:
            try:
                num = int(m.group('num'))
                if not is_probable_episode_number(num):
                    raise ValueError
            except Exception:
                return None, None, None

            s_m = re.search(r"(?xi)\bS(?P<s>\d{1,2})\b", n)
            if s_m:
                s = int(s_m.group("s"))
                if s == 1:
                    return s, num, num
                return s, num, None
            return None, None, num

        # 5c) Japanese "ç¬¬255è©±" -> global episode number
        m = re_jp_episode.search(n)
        if m:
            try:
                num = int(m.group('num'))
                if not is_probable_episode_number(num):
                    raise ValueError
            except Exception:
                return None, None, None
            return None, None, num

        # 6) bracketed numbers (general). If season present and no E present: bracket likely global.
        #    If season+E present we would have returned earlier; if both S and E exist earlier we prefer E as local and bracket as global.
        for br in re_bracket_number.findall(n):
            try:
                num = int(br)
                if not is_probable_episode_number(num):
                    continue
            except Exception:
                continue
            s_m = re.search(r'(?xi)\bS(?P<s>\d{1,2})\b', n)
            e_m = re.search(r'(?xi)\bS(?P<s2>\d{1,2})[ ._\-]*E(?P<e>\d{1,4})\b', n)
            if s_m and e_m:
                # filename contains SxxEyy and also bracket: treat bracket as global and return both
                s = int(s_m.group('s')); e = int(e_m.group('e')); g = num
                if s == 1:
                    return s, e, e
                return s, e, num
            if s_m:
                # season present but no explicit E -> bracket is probably the global index
                s = int(s_m.group('s'))
                if s == 1:
                    return s, num, num
                return s, None, num
            return None, None, num

        # 7) dash-number patterns (e.g. " - 123 " or "Kyojin-19[...]") as global index
        #    (or local if season is present)
        m = re_dash_number.search(n) or re_dash_number_compact.search(n)
        if m:
            try:
                num = int(m.group("num"))
                if not is_probable_episode_number(num):
                    raise ValueError
            except Exception:
                return None, None, None

            s_m = re.search(r"(?xi)\bS(?P<s>\d{1,2})\b", n)
            if s_m:
                s = int(s_m.group("s"))
                if s == 1:
                    return s, num, num
                return s, num, None

            return None, None, num

        # 8) trailing number heuristics:
        m = re_trailing_number.search(n)
        if m:
            try:
                num = int(m.group("num"))
                if not is_probable_episode_number(num):
                    raise ValueError
            except Exception:
                return None, None, None

            s_m = re.search(r"(?xi)\bS(?P<s>\d{1,2})\b", n)
            if s_m:
                s = int(s_m.group("s"))
                if s == 1:
                    return s, num, num
                return s, num, None

            return None, None, num

        # nothing confident
        return None, None, None

    def _extract_anime_name_from_url(self, remote_path: str) -> Optional[str]:
        parts = remote_path.split("/")
        try:
            idx = parts.index("subtitles")
            return parts[idx + 2]  # folder 2 under /subtitles/
        except ValueError:
            return None

    def _get_raw_url(self, filename: str) -> str:
        return f"https://raw.githubusercontent.com/{self.github_owner}/{self.github_repo}/{self.github_ref}/{filename}"
# ---------------------- Helpers: parsing ----------------------

# ---------------------- GitHub searching / downloading ----------------------
    def download_current_episode(self, remote_path):
        file_name = self.sanitize_filename(os.path.basename(remote_path))
        season_dir = self._season_cache_dir()  # Create directory when actually downloading
        local_path = os.path.join(season_dir, file_name)
        raw_url = self._get_raw_url(remote_path)
        self._download_file(raw_url, local_path)
        return local_path

    def sanitize_filename(self,filename: str) -> str:
        # Replace invalid Windows characters with underscore
        return re.sub(r'[<>:"/\\|?*]', '_', filename)

    def download_remaining_season_async(self, season_files: List[str], current_file: str, season_dir: str, window: int = 20):
        entries_map: Dict[int, Tuple[int, str, str]] = {}
        unknowns: List[Tuple[str, str]] = []  # (fname, remote_path) for files without episode number

        for file in season_files:
            fname = self.sanitize_filename(os.path.basename(file))
            s, e, global_e = self.extract_season_episode_global(os.path.basename(file))
            if e is None:
                unknowns.append((fname, file))
                continue
            if e in entries_map:
                # keep first seen for this episode (avoid downloading multiple variants for same epi)
                continue
            entries_map[e] = (e, fname, file)

        # create a sorted list of episodes
        entries = sorted(entries_map.values(), key=lambda x: x[0])

        # locate current index by matching filename
        idx = next((i for i, (_e, fname, _rp) in enumerate(entries) if fname == current_file), None)
        if idx is None:
            # fallback: find index by episode number of current_file
            cur_e = None
            for e, fname, rp in entries:
                if fname == current_file:
                    cur_e = e
                    idx = entries.index((e, fname, rp))
                    break

        if idx is None:
            start, end = 0, min(len(entries)-1, window-1)
        else:
            start = max(0, idx - window)
            end = min(len(entries)-1, idx + window)

        to_download = entries[start:end+1]
        keep_filenames = {fname for _e, fname, _rp in to_download}

        # For safety, also include the current_file in keep_filenames
        keep_filenames.add(current_file)
        # spawn download threads for the window
        for e, fname, remote_path in to_download:
            local_path = os.path.join(season_dir, fname)
            if os.path.exists(local_path):
                continue
            self._enqueue_download(self._get_raw_url(remote_path), local_path)

        # optionally consider unknowns (files without parsed episode) only if season_dir is empty
        if not entries and unknowns:
            for fname, remote_path in unknowns[:window]:
                local_path = os.path.join(season_dir, fname)
                if os.path.exists(local_path):
                    continue
                self._enqueue_download(self._get_raw_url(remote_path), local_path)

        # optional: evict files outside keep_filenames to limit disk usage
        try:
            self._evict_outside_window(season_dir, keep_filenames)
        except Exception:
            logger.exception("Failed to evict old episode files")

    def _evict_outside_window(self, season_dir: str, keep_filenames: set):
        """
        Remove files in season_dir that are not in keep_filenames.
        Safe-guards: only remove .srt and only when season_dir exists.
        """
        if not season_dir or not os.path.isdir(season_dir):
            return
        for fn in os.listdir(season_dir):
            if not fn.lower().endswith(".srt"):
                continue
            if fn in keep_filenames:
                continue
            try:
                path = os.path.join(season_dir, fn)
                os.remove(path)
                # logger.debug("Evicted old episode file: %s", path)
            except Exception:
                logger.debug("Failed to remove cached file: %s", fn, exc_info=True)

    def _download_file(self,remote_path, local_path, session=None, *, raise_errors=False):
        if os.path.exists(local_path):
            return
        os.makedirs(os.path.dirname(local_path), exist_ok=True)
        try:
            getter = session.get if session is not None else requests.get
            r = getter(remote_path, timeout=15)
            r.raise_for_status()
            content_type = r.headers.get("Content-Type", "")
            if "text/html" in content_type.lower():
                raise RuntimeError(f"Downloaded HTML instead of SRT from {remote_path}")
            with open(local_path, "wb") as f:
                f.write(r.content)
        except Exception as e:
            logger.error(f"Download failed for {remote_path}: {e}")
            if raise_errors:
                raise
# ---------------------- GitHub searching / downloading ----------------------
#endregion -------------------------remote handling-----------------------------

















