"""Advanced settings window helpers for SettingsUI."""

import json
from copy import deepcopy
import logging
import math
import os
import re
import threading
import time
import tkinter as tk
from datetime import date
from tkinter import filedialog, messagebox, simpledialog, ttk, font as tkfont
from typing import Any

from model.anki_activity import RANGE_OPTIONS, build_activity_series, migrate_daily_history
from view.annotation_tab import ANNOTATION_SPECS, AnnotationTab
from view.voice_tab import VoiceTab
from utils import dispatch_to_tk, get_monitor_rects, show_normal_window_no_activate

logger = logging.getLogger(__name__)


class _SettingsTooltip:
    def __init__(self, widget, text: str, delay_ms: int = 0) -> None:
        self.widget = widget
        self.text = str(text or "")
        self.window = None
        self.delay_ms = delay_ms
        self.job = None
        widget.bind("<Enter>", self._schedule, add="+")
        widget.bind("<Leave>", self._hide, add="+")
        widget.bind("<ButtonPress>", self._hide, add="+")

    def _schedule(self, _event=None):
        self._hide()
        self.job = self.widget.after(self.delay_ms, self._show)

    def _show(self, _event=None) -> None:
        self.job = None
        if self.window is not None or not self.text:
            return
        try:
            win = tk.Toplevel(self.widget)
            win.overrideredirect(True)
            win.attributes("-topmost", True)
            x = int(self.widget.winfo_rootx()) + 18
            y = int(self.widget.winfo_rooty()) + int(self.widget.winfo_height()) + 6
            tk.Label(
                win,
                text=self.text,
                justify="left",
                background="#ffffe0",
                relief="solid",
                borderwidth=1,
                padx=6,
                pady=3,
                wraplength=380,
            ).pack()
            win.geometry(f"+{x}+{y}")
            self.window = win
        except Exception:
            self.window = None

    def _hide(self, _event=None) -> None:
        if self.job is not None:
            self.widget.after_cancel(self.job)
            self.job = None
        win, self.window = self.window, None
        if win is not None:
            try:
                win.destroy()
            except Exception:
                pass


class _SettingsUIProxy:
    def __init__(self, settings_ui):
        object.__setattr__(self, "settings_ui", settings_ui)

    def __getattr__(self, name):
        return getattr(self.settings_ui, name)

    def __setattr__(self, name, value):
        if name == "settings_ui":
            object.__setattr__(self, name, value)
        else:
            setattr(self.settings_ui, name, value)  


class SettingsAdvancedUI(_SettingsUIProxy):
    """Advanced settings window logic extracted from SettingsUI."""

    _ACTIVITY_LOCAL_LABEL = "Current settings"

    _GENERAL_FILL_ENTRY_SECTIONS = {
        "Playback / Overlay",
        "Download / Search",
        "Subtitle / Popup Style",
        "Startup Defaults",
    }
    _GENERAL_NO_ENTRY_PAD_SECTIONS = {
        "Subtitle / Popup Style",
        "Startup Defaults",
    }
    _GENERAL_RIGHT_LABEL_ALIGN_SECTIONS = {
        "Subtitle / Popup Style",
        "Startup Defaults",
    }
    _GENERAL_LABEL_WIDTHS = {}
    _GENERAL_DOUBLE_WIDTH_EXCLUDED_KEYS = {
        "SUBTITLE_FONT",
        "SUBTITLE_COLOR",
        "GLOW_COLOR",
        "GLOW_RADIUS",
        "POPUP_FONT",
        "POPUP_FONT_COLOR",
        "POPUP_BG_COLOR",
    }
    _GENERAL_DOUBLE_WIDTH_EXCLUDED_SECTIONS = {"Subtitle Cleaning"}
    _GENERAL_DOUBLE_WIDTH_SECTIONS = {
        "Playback / Overlay",
        "Download / Search",
        "Kanji / Ruby",
        "Subtitle / Popup Style",
        "Startup Defaults",
    }
    _ANKI_DOUBLE_WIDTH_SECTIONS = {
        "Anki Connection",
        "Deck / Model",
        "Tags",
        "Audio Clip Timing",
        "Language",
        "Anki Fields",
    }
    _ANKI_FILL_ENTRY_SECTIONS = {
        "Anki Connection",
        "Deck / Model",
        "Tags",
        "Audio Clip Timing",
        "Language",
        "Anki Fields",
    }
    _OCR_FILL_ENTRY_SECTIONS = {
        "OCR Settings",
    }
    _SHORTCUT_ENTRY_SECTIONS = {
        "Mode 1 (Arrows)",
        "Mode 2 (Numpad)",
        "Other shortcuts",
        "Popup Functions",
        "Post-Add Capture",
    }

    def __init__(self, settings_ui: Any) -> None:
        super().__init__(settings_ui)

    def _set_modal_input_active(self, active: bool) -> None:
        """Share native file-dialog state with the global hotkey input gate."""
        try:
            root = getattr(self, "root", None)
            if root is None:
                return
            count = int(getattr(root, "_subtitleplayer_modal_input_open_count", 0) or 0)
            setattr(
                root,
                "_subtitleplayer_modal_input_open_count",
                count + 1 if active else max(0, count - 1),
            )
        except Exception:
            logger.debug("Failed to update modal input state for native file dialog", exc_info=True)

    @staticmethod
    def _is_text_input_widget(widget) -> bool:
        if widget is None:
            return False
        try:
            cls = str(widget.winfo_class() or "").lower()
        except Exception:
            return False
        if cls in {
            "entry",
            "tentry",
            "ttk::entry",
            "combobox",
            "tcombobox",
            "ttk::combobox",
            "spinbox",
            "ttk::spinbox",
        }:
            return True
        if cls == "text":
            try:
                state = str(widget.cget("state") or "").lower()
            except Exception:
                state = ""
            return state not in {"disabled", "readonly"}
        return False

    def _install_app_entry_focus_clear_binding(self) -> None:
        if getattr(self, "_app_entry_focus_clear_bound", False):
            return
        try:
            self.root.bind_all("<Button-1>", self._on_app_click_clear_entry_focus, add="+")
            self._app_entry_focus_clear_bound = True
        except Exception:
            logger.debug("Failed to install app entry focus clear binding", exc_info=True)

    def _focused_text_input_widget(self):
        for owner in (
            getattr(self, "root", None),
            getattr(self, "control_window", None),
            getattr(self, "advanced_window", None),
            getattr(getattr(self, "popup", None), "_popup", None),
            getattr(getattr(self, "overlay", None), "sub_window", None),
        ):
            if owner is None:
                continue
            try:
                widget = owner.focus_get()
            except Exception:
                continue
            if self._is_text_input_widget(widget):
                return widget
        return None

    def _clear_current_entry_focus(self, target=None) -> None:
        if self._focused_text_input_widget() is None:
            return
        focus_target = None
        if target is not None:
            try:
                focus_target = target.winfo_toplevel()
            except Exception:
                focus_target = None
        if focus_target is None:
            focus_target = getattr(self, "advanced_window", None) or getattr(self, "root", None)
        try:
            focus_target.focus_set()
        except Exception:
            pass

    def _on_app_click_clear_entry_focus(self, event=None):
        widget = getattr(event, "widget", None)
        if self._is_text_input_widget(widget):
            return None
        self._clear_current_entry_focus(widget)
        return None

    def _apply_advanced_settings_from_enter(self, _event=None):
        self._apply_advanced_settings(persist=True)
        return "break"

    def _sync_advanced_startup_vars_from_runtime(self) -> None:
        vars_map = getattr(self, "_advanced_vars", None)
        if not isinstance(vars_map, dict):
            return
        offset_var = vars_map.get("EXTRA_OFFSET")
        if offset_var is not None:
            offset_var.set(self._format_number(float(self._last_offset_value)))
        skip_var = vars_map.get("DEFAULT_SKIP")
        if skip_var is not None:
            skip_var.set(self._format_number(float(self._last_skip_value)))

    def _flush_pending_entry_changes(self):
        """Force any pending changes in offset/skip entry fields to be saved to config."""
        for entry, attr_name, apply_method in [
            (self.offset_entry, "_last_offset_value", self._apply_offset_change),
            (self.skip_entry, "_last_skip_value", self._apply_skip_change),
        ]:
            text = entry.get().replace(",", ".").strip()
            parsed = self._parse_number(text)
            if parsed is not None and hasattr(self, attr_name):
                current_value = getattr(self, attr_name)
                if abs(parsed - current_value) > 0.001:  # Value has changed
                    setattr(self, attr_name, parsed)
                    if entry is self.offset_entry:
                        apply_method(parsed, persist=True, previous_value=current_value)
                    elif entry is self.skip_entry:
                        apply_method(parsed, persist=True)
        self._sync_advanced_startup_vars_from_runtime()

    def _open_advanced_settings_window(self):
        opened_at = time.perf_counter()
        # Flush any pending changes in the main UI before opening the advanced window
        self._flush_pending_entry_changes()
        self._install_app_entry_focus_clear_binding()
        
        if self.advanced_window is not None and self.advanced_window.winfo_exists():
            try:
                state = str(self.advanced_window.state() or "").lower()
            except Exception:
                state = ""
            if bool(getattr(self, "_advanced_hidden_by_minimize", False)) or state in {"iconic", "withdrawn"}:
                self._clear_advanced_filter()
                if getattr(self, "_advanced_closed", False):
                    baseline = getattr(self, "_advanced_closed_config", {})
                    if any(self.config.get(key) != value for key, value in baseline.items()):
                        self._load_advanced_values_into_vars()
                    self._advanced_closed = False
                self._show_advanced_window(self.advanced_window)
                return
            try:
                self._close_advanced_settings()
            except Exception:
                logger.debug("Failed to close advanced settings window", exc_info=True)
            return

        win = tk.Toplevel(self.root)
        win.withdraw()
        self.advanced_window = win
        win.title("Advanced Settings")
        try:
            win.transient(self.root)
        except Exception:
            pass
        win.resizable(True, True)
        win.grab_release()

        body = tk.Frame(win, padx=12, pady=12)
        body.pack(fill="both", expand=True)
        body.grid_columnconfigure(0, weight=1)
        body.grid_rowconfigure(2, weight=1)

        title_label = tk.Label(
            body,
            text="Tune runtime behavior, subtitle style, Anki integration, and shortcuts.",
            font=("Arial", 11, "bold"),
            anchor="w",
            justify="left",
        )
        title_label.grid(row=0, column=0, sticky="ew", pady=(0, 8))

        self._advanced_vars = {}
        self._advanced_meta = {}
        self._advanced_entry_widgets = {}
        self._advanced_status_var = tk.StringVar(value="")
        self._advanced_filter_var = tk.StringVar(value="")
        self._advanced_filter_sections = []
        self._advanced_scroll_canvases = {}
        self._advanced_scroll_contents = {}
        self._advanced_tab_min_widths = {}
        self._advanced_layout_cache = {}
        self._advanced_scroll_refresh = {}
        self._advanced_anki_entry_groups = []
        self._advanced_layout_signature = None
        self._advanced_layout_job = None
        self._advanced_filter_applied = None
        self._advanced_tab_original_text = {}
        self._advanced_tab_key_map = {}
        self._advanced_label_align_groups = {}
        self._ocr_region_count_trace_var = None
        self._ocr_region_count_refresh_job = None

        filter_row = tk.Frame(body)
        filter_row.grid(row=1, column=0, sticky="ew", pady=(0, 8))
        filter_row.grid_columnconfigure(1, weight=1)
        tk.Label(filter_row, text="Search").pack(side="left")
        filter_entry = tk.Entry(filter_row, textvariable=self._advanced_filter_var)
        filter_entry.pack(side="left", fill="x", expand=True, padx=(8, 0))
        filter_entry.bind("<Escape>", self._clear_advanced_filter)
        self._advanced_filter_var.trace_add("write", self._on_advanced_filter_changed)

        notebook = ttk.Notebook(body)
        notebook.grid(row=2, column=0, sticky="nsew", pady=(0, 8))
        self._advanced_notebook = notebook

        general_tab = tk.Frame(notebook)
        anki_tab = tk.Frame(notebook)
        annotation_tab = tk.Frame(notebook)
        controls_tab = tk.Frame(notebook)
        keyboard_tab = tk.Frame(notebook)
        notebook.add(general_tab, text="General")
        notebook.add(anki_tab, text="Anki")
        notebook.add(annotation_tab, text="Annotation")
        notebook.add(controls_tab, text="Controls")
        notebook.add(keyboard_tab, text="Keyboard / Modes")
        self._performance_tab = None
        if bool(self.config.get("DEBUGGING") or False):
            self._add_performance_tab()
        self._remember_advanced_tab_labels()
        notebook.bind("<<NotebookTabChanged>>", self._on_advanced_tab_changed, add="+")

        logger.debug('Advanced Settings window shell: %.1f ms', (time.perf_counter() - opened_at) * 1000)
        general_started = time.perf_counter()
        general_content = self._build_advanced_tab(general_tab, self._advanced_general_columns())
        logger.info('Advanced Settings built General in %.1f ms', (time.perf_counter() - general_started) * 1000)
        self._advanced_general_min_width = int(getattr(general_content, "_advanced_min_width", 0) or 0)
        # Register all primitive settings before widgets exist. Unopened tabs
        # participate in saving/profiles/reset without triggering construction.
        for tab, columns in ((anki_tab, self._advanced_anki_columns()), (keyboard_tab, self._advanced_shortcut_columns())):
            for column in columns:
                for title, specs in column:
                    self._build_advanced_section(tab, title, [dict(spec, hidden=True) for spec in specs], str(tab))
        self._build_advanced_section(annotation_tab, "Annotation",
                                     [dict(spec, hidden=True) for spec in ANNOTATION_SPECS],
                                     str(annotation_tab))
        self._annotation_tab_ui = None
        self._controls_tab_id = self._voice_tab_id = str(controls_tab)
        self._voice_tab_ui = VoiceTab(self.settings_ui, controls_tab, str(controls_tab), build=False)
        self._voice_tab_ui._combined = True
        self._voice_views = {str(controls_tab): self._voice_tab_ui}
        self._advanced_lazy_builders = {
            str(anki_tab): lambda: self._build_advanced_tab(anki_tab, self._advanced_anki_columns()),
            str(annotation_tab): lambda: setattr(self, '_annotation_tab_ui', AnnotationTab(self.settings_ui, annotation_tab, str(annotation_tab))),
            str(controls_tab): self._voice_tab_ui.build_view,
            str(keyboard_tab): lambda: self._build_advanced_tab(keyboard_tab, self._advanced_shortcut_columns()),
        }
        self._build_opening_settings(general_content)

        self._build_general_actions(general_content)
        self._sync_performance_tab_visibility()

        self._load_advanced_values_into_vars()

        footer = tk.Frame(body)
        footer.grid(row=3, column=0, sticky="ew")
        footer.grid_columnconfigure(0, weight=1)

        profiles_row = self._build_profiles_row(footer)
        self._advanced_profiles_row = profiles_row
        profiles_row.pack(fill="x", pady=(0, 6))

        status_row = tk.Frame(footer)
        status_row.pack(fill="x", pady=(0, 6))
        tk.Label(
            status_row,
            textvariable=self._advanced_status_var,
            fg="#1a4d1a",
            anchor="w",
            justify="left",
        ).pack(fill="x")

        btn_row = tk.Frame(footer)
        btn_row.pack(fill="x", pady=(4, 0))
        tk.Button(
            btn_row,
            text="Apply Now",
            width=12,
            command=lambda: self._apply_advanced_settings(persist=True),
        ).pack(side="left")
        tk.Button(
            btn_row,
            text="Reload from Config",
            width=16,
            command=self._load_advanced_values_into_vars,
        ).pack(side="left", padx=(6, 0))
        tk.Button(
            btn_row,
            text="Reset to Defaults",
            width=14,
            command=self._reset_selected_advanced_tab_to_defaults,
        ).pack(side="left", padx=(6, 0))
        tk.Button(btn_row, text="Close", width=10, command=self._close_advanced_settings).pack(side="right")

        self._set_advanced_footer_minsize(win, title_label, filter_row, footer)
        self._restore_advanced_window_position(win)
        self._show_advanced_window(win)
        logger.info('Advanced Settings usable in %.1f ms', (time.perf_counter() - opened_at) * 1000)
        win.protocol("WM_DELETE_WINDOW", self._close_advanced_settings)
        win.bind("<Configure>", self._on_advanced_window_configure, add="+")
        win.bind("<Unmap>", self._on_advanced_window_unmap, add="+")
        win.bind("<Return>", self._apply_advanced_settings_from_enter, add="+")
        win.bind("<KP_Enter>", self._apply_advanced_settings_from_enter, add="+")

        def _on_destroy(_event):
            if _event.widget is not win:
                return
            self._save_advanced_window_position(win)
            job = getattr(self, "_advanced_position_save_job", None)
            if job is not None:
                try:
                    win.after_cancel(job)
                except Exception:
                    pass
                self._advanced_position_save_job = None
            if self._ocr_region_count_refresh_job is not None:
                win.after_cancel(self._ocr_region_count_refresh_job)
                self._ocr_region_count_refresh_job = None
            layout_job = getattr(self, "_advanced_layout_job", None)
            if layout_job is not None:
                try:
                    win.after_cancel(layout_job)
                except tk.TclError:
                    pass
            self._advanced_layout_job = None
            self.advanced_window = None
            self._advanced_notebook = None
            self._advanced_tab_key_map = {}
            self._advanced_filter_sections = []
            self._advanced_scroll_canvases = {}
            self._advanced_scroll_contents = {}
            self._advanced_tab_min_widths = {}
            self._advanced_tab_original_text = {}
            self._phone_mode_toggle_btn = None
            self._performance_tab = None
            self._performance_text = None
            self._annotation_tab_ui = None
            self._voice_tab_ui = None
            self._voice_tab_id = None
            self._advanced_label_align_groups = {}
            self._ocr_region_count_trace_var = None
            self._advanced_hidden_by_minimize = False

        win.bind("<Destroy>", _on_destroy)

    def _profiles_dir(self) -> str:
        config_path = getattr(self.config, "local_path", None) or getattr(self.config, "path", "config.json")
        base_dir = os.path.dirname(os.path.abspath(config_path)) or os.getcwd()
        return os.path.join(base_dir, "settings_profiles")

    @staticmethod
    def _sanitize_profile_name(name: str) -> str:
        value = re.sub(r"[^A-Za-z0-9_. -]+", "_", str(name or "").strip())
        value = re.sub(r"\s+", " ", value).strip(" .")
        return value or "Profile"

    def _profile_path(self, name: str) -> str:
        return os.path.join(self._profiles_dir(), f"{self._sanitize_profile_name(name)}.json")

    def _list_profile_names(self) -> list[str]:
        folder = self._profiles_dir()
        if not os.path.isdir(folder):
            return []
        names = []
        for filename in os.listdir(folder):
            if filename.lower().endswith(".json"):
                names.append(os.path.splitext(filename)[0])
        return sorted(set(names), key=str.casefold)

    def _current_local_config_snapshot(self, profile_name: str | None = None) -> dict:
        data = dict(getattr(self.config, "local_config", {}) or {})
        data.pop("BROWSER_PAIRING_TOKEN", None)
        data.pop("BROWSER_TRUSTED_EXTENSION_ORIGINS", None)
        if profile_name:
            data["ACTIVE_SETTINGS_PROFILE"] = self._sanitize_profile_name(profile_name)
        return data

    def _refresh_profile_values(self) -> None:
        combo = getattr(self, "_profile_combo", None)
        if combo is None:
            return
        names = self._list_profile_names()
        try:
            combo.configure(values=names)
        except Exception:
            pass
        var = getattr(self, "_profile_var", None)
        if var is not None and not str(var.get() or "").strip():
            active = str(self.config.get("ACTIVE_SETTINGS_PROFILE") or "").strip()
            if active:
                var.set(active)
        self._refresh_activity_profile_options()
        self.refresh_anki_activity_chart()

    def _build_profiles_row(self, parent) -> tk.Frame:
        row = tk.LabelFrame(parent, text="Profiles", padx=6, pady=5)
        row.grid_columnconfigure(1, weight=1)
        self._profile_var = tk.StringVar(value=str(self.config.get("ACTIVE_SETTINGS_PROFILE") or ""))
        tk.Label(row, text="Profile").grid(row=0, column=0, sticky="w")
        self._profile_combo = ttk.Combobox(row, textvariable=self._profile_var, values=self._list_profile_names(), width=24)
        self._profile_combo.grid(row=0, column=1, sticky="ew", padx=(6, 6))
        tk.Button(row, text="New", width=7, command=self._new_profile).grid(row=0, column=2, padx=(0, 4))
        tk.Button(row, text="Save", width=7, command=self._save_profile).grid(row=0, column=3, padx=(0, 4))
        tk.Button(row, text="Load", width=7, command=self._load_profile).grid(row=0, column=4, padx=(0, 4))
        tk.Button(row, text="Delete", width=7, command=self._delete_profile).grid(row=0, column=5, padx=(0, 4))
        tk.Button(row, text="Import", width=7, command=self._import_profile).grid(row=0, column=6, padx=(0, 4))
        tk.Button(row, text="Export", width=7, command=self._export_profile).grid(row=0, column=7)
        return row

    def _selected_profile_name(self, *, prompt: bool = False) -> str:
        var = getattr(self, "_profile_var", None)
        name = self._sanitize_profile_name(var.get() if var is not None else "")
        if prompt and (not name or name == "Profile"):
            entered = simpledialog.askstring("Profile name", "Profile name:", parent=getattr(self, "advanced_window", None))
            if not entered:
                return ""
            name = self._sanitize_profile_name(entered or "")
            if var is not None:
                var.set(name)
        return name

    def _write_profile_file(self, name: str, data: dict) -> str:
        from model.native_settings import migrate
        data = migrate(data)
        folder = self._profiles_dir()
        os.makedirs(folder, exist_ok=True)
        path = self._profile_path(name)
        tmp_path = f"{path}.tmp"
        with open(tmp_path, "w", encoding="utf-8") as handle:
            json.dump(data, handle, indent=4, ensure_ascii=False)
        os.replace(tmp_path, path)
        return path

    @staticmethod
    def _activity_history_from_data(data: dict | None) -> dict[str, int]:
        source = data if isinstance(data, dict) else {}
        return migrate_daily_history(
            source.get("ANKI_ADD_HISTORY"),
            source.get("ANKI_ADD_COUNT_DATE"),
            source.get("ANKI_ADD_COUNT_TODAY"),
        )

    @staticmethod
    def _set_activity_fields(data: dict, history: dict, today: str = "", today_count: int = 0) -> None:
        normalized = migrate_daily_history(history, today, today_count)
        current_day = str(today or date.today().isoformat())
        data["ANKI_ADD_HISTORY"] = normalized
        data["ANKI_ADD_COUNT_DATE"] = current_day
        data["ANKI_ADD_COUNT_TODAY"] = max(0, int(normalized.get(current_day, 0) or 0))

    def persist_anki_add_history(self, history: dict, today: str, today_count: int) -> None:
        normalized = migrate_daily_history(history, today, today_count)
        active_raw = str(self.config.get("ACTIVE_SETTINGS_PROFILE") or "").strip()
        if active_raw:
            name = self._sanitize_profile_name(active_raw)
            path = self._profile_path(name)
            try:
                data = self._read_profile_file(path) if os.path.exists(path) else self._current_local_config_snapshot(name)
                data["ACTIVE_SETTINGS_PROFILE"] = name
                self._set_activity_fields(data, normalized, today, today_count)
                self._write_profile_file(name, data)
            except Exception:
                logger.exception("Failed to persist Anki activity for profile %s", name)
        self.refresh_anki_activity_chart()

    def persist_active_profile_fields(self, updates: dict) -> None:
        """Write runtime-owned values through to the active profile snapshot."""
        if not isinstance(updates, dict) or not updates:
            return
        active_raw = str(self.config.get("ACTIVE_SETTINGS_PROFILE") or "").strip()
        if not active_raw:
            return
        name = self._sanitize_profile_name(active_raw)
        path = self._profile_path(name)
        try:
            data = self._read_profile_file(path) if os.path.exists(path) else self._current_local_config_snapshot(name)
            data["ACTIVE_SETTINGS_PROFILE"] = name
            data.update(updates)
            self._write_profile_file(name, data)
        except Exception:
            logger.exception("Failed to persist runtime fields for profile %s", name)

    def _activity_profile_values(self) -> list[str]:
        values = [self._ACTIVITY_LOCAL_LABEL]
        for name in self._list_profile_names():
            if name not in values:
                values.append(name)
        active = str(self.config.get("ACTIVE_SETTINGS_PROFILE") or "").strip()
        if active and active not in values:
            values.append(active)
        return values

    def _activity_history_for_selection(self, selected: str) -> tuple[str, dict[str, int]]:
        selected = str(selected or "").strip()
        active = str(self.config.get("ACTIVE_SETTINGS_PROFILE") or "").strip()
        if not selected or selected == self._ACTIVITY_LOCAL_LABEL or selected == active:
            label = active or self._ACTIVITY_LOCAL_LABEL
            data = dict(getattr(self.config, "config", {}) or {})
            return label, self._activity_history_from_data(data)
        path = self._profile_path(selected)
        if os.path.exists(path):
            try:
                return selected, self._activity_history_from_data(self._read_profile_file(path))
            except Exception:
                logger.exception("Failed to read activity for profile %s", selected)
        return selected or self._ACTIVITY_LOCAL_LABEL, {}

    def _open_anki_activity_window(self) -> None:
        existing = getattr(self, "_activity_window", None)
        try:
            if existing is not None and existing.winfo_exists():
                self._refresh_activity_profile_options()
                existing.deiconify()
                existing.lift()
                existing.attributes("-topmost", True)
                self.refresh_anki_activity_chart()
                return
        except Exception:
            pass

        parent = getattr(self, "advanced_window", None) or self.root
        win = tk.Toplevel(parent)
        self._activity_window = win
        win.title("Anki Add Activity")
        win.configure(bg="#f4f6f5")
        win.resizable(True, True)
        try:
            win.transient(parent)
            win.attributes("-topmost", True)
        except Exception:
            pass

        outer = tk.Frame(win, bg="#f4f6f5", padx=14, pady=12)
        outer.pack(fill="both", expand=True)
        outer.grid_columnconfigure(0, weight=1)
        outer.grid_rowconfigure(3, weight=1)

        header = tk.Frame(outer, bg="#f4f6f5")
        header.grid(row=0, column=0, sticky="ew")
        header.grid_columnconfigure(1, weight=1)
        tk.Label(
            header,
            text="Words added to Anki",
            bg="#f4f6f5",
            fg="#202724",
            font=("Segoe UI", 15, "bold"),
        ).grid(row=0, column=0, sticky="w")
        self._activity_profile_var = tk.StringVar()
        self._activity_profile_combo = ttk.Combobox(
            header,
            textvariable=self._activity_profile_var,
            values=self._activity_profile_values(),
            state="readonly",
            width=24,
        )
        self._activity_profile_combo.grid(row=0, column=2, sticky="e")
        self._activity_profile_combo.bind("<<ComboboxSelected>>", lambda _event: self.refresh_anki_activity_chart())

        range_row = tk.Frame(outer, bg="#f4f6f5")
        range_row.grid(row=1, column=0, sticky="ew", pady=(10, 8))
        self._activity_range_var = tk.StringVar(value="30D")
        for index, range_name in enumerate(RANGE_OPTIONS):
            tk.Radiobutton(
                range_row,
                text=range_name,
                value=range_name,
                variable=self._activity_range_var,
                command=self.refresh_anki_activity_chart,
                indicatoron=False,
                width=7,
                bd=1,
                relief="flat",
                bg="#e6eae8",
                fg="#27312c",
                activebackground="#d7e5dd",
                selectcolor="#cfe5d8",
                highlightthickness=0,
                padx=2,
                pady=4,
            ).grid(row=0, column=index, padx=(0, 3))

        stats = tk.Frame(outer, bg="#f4f6f5")
        stats.grid(row=2, column=0, sticky="ew", pady=(0, 8))
        for column in range(3):
            stats.grid_columnconfigure(column, weight=1)
        self._activity_total_var = tk.StringVar(value="0")
        self._activity_average_var = tk.StringVar(value="0")
        self._activity_best_var = tk.StringVar(value="0")
        for column, label, variable in (
            (0, "Total", self._activity_total_var),
            (1, "Average", self._activity_average_var),
            (2, "Best period", self._activity_best_var),
        ):
            block = tk.Frame(stats, bg="#f4f6f5")
            block.grid(row=0, column=column, sticky="ew", padx=(0 if column == 0 else 8, 0))
            tk.Label(block, text=label, bg="#f4f6f5", fg="#68716d", font=("Segoe UI", 9)).pack(anchor="w")
            tk.Label(block, textvariable=variable, bg="#f4f6f5", fg="#202724", font=("Segoe UI", 12, "bold")).pack(anchor="w")

        canvas = tk.Canvas(
            outer,
            bg="white",
            highlightbackground="#cfd6d2",
            highlightthickness=1,
            bd=0,
            width=780,
            height=360,
        )
        canvas.grid(row=3, column=0, sticky="nsew")
        self._activity_canvas = canvas
        self._activity_bar_hits = []
        self._activity_hover_index = None
        canvas.bind("<Configure>", self._schedule_activity_chart_redraw, add="+")
        canvas.bind("<Motion>", self._on_activity_chart_motion, add="+")
        canvas.bind("<Leave>", self._clear_activity_tooltip, add="+")

        def _close() -> None:
            job = getattr(self, "_activity_redraw_job", None)
            if job is not None:
                try:
                    win.after_cancel(job)
                except Exception:
                    pass
            self._activity_redraw_job = None
            self._activity_window = None
            self._activity_canvas = None
            win.destroy()

        win.protocol("WM_DELETE_WINDOW", _close)
        self._refresh_activity_profile_options()
        self._center_activity_window(win, width=840, height=520)
        win.after_idle(self.refresh_anki_activity_chart)

    def _refresh_activity_profile_options(self) -> None:
        combo = getattr(self, "_activity_profile_combo", None)
        variable = getattr(self, "_activity_profile_var", None)
        if combo is None or variable is None:
            return
        values = self._activity_profile_values()
        combo.configure(values=values)
        current = str(variable.get() or "").strip()
        if current in values:
            return
        profile_var = getattr(self, "_profile_var", None)
        selected = str(profile_var.get() if profile_var is not None else "").strip()
        active = str(self.config.get("ACTIVE_SETTINGS_PROFILE") or "").strip()
        variable.set(selected if selected in values else active if active in values else self._ACTIVITY_LOCAL_LABEL)

    def _center_activity_window(self, win, *, width: int, height: int) -> None:
        monitors = get_monitor_rects(self.root) or [(0, 0, 1920, 1080)]
        try:
            pointer_x = int(self.root.winfo_pointerx())
            pointer_y = int(self.root.winfo_pointery())
        except Exception:
            pointer_x = pointer_y = 0
        monitor = next(
            (
                rect
                for rect in monitors
                if rect[0] <= pointer_x < rect[0] + rect[2]
                and rect[1] <= pointer_y < rect[1] + rect[3]
            ),
            monitors[0],
        )
        mx, my, mw, mh = monitor
        available_width = max(240, int(mw) - 40)
        available_height = max(240, int(mh) - 40)
        width = min(max(560, int(width)), available_width)
        height = min(max(380, int(height)), available_height)
        x = int(mx + (mw - width) / 2)
        y = int(my + (mh - height) / 2)
        win.geometry(f"{width}x{height}+{x}+{y}")
        win.minsize(min(620, width), min(420, height))

    def _schedule_activity_chart_redraw(self, _event=None) -> None:
        canvas = getattr(self, "_activity_canvas", None)
        if canvas is None:
            return
        job = getattr(self, "_activity_redraw_job", None)
        if job is not None:
            try:
                canvas.after_cancel(job)
            except Exception:
                pass
        self._activity_redraw_job = canvas.after(60, self.refresh_anki_activity_chart)

    def refresh_anki_activity_chart(self) -> None:
        canvas = getattr(self, "_activity_canvas", None)
        if canvas is None:
            return
        try:
            if not canvas.winfo_exists():
                return
        except Exception:
            return
        self._activity_redraw_job = None
        profile_var = getattr(self, "_activity_profile_var", None)
        range_var = getattr(self, "_activity_range_var", None)
        profile_name, history = self._activity_history_for_selection(profile_var.get() if profile_var else "")
        points, unit = build_activity_series(history, range_var.get() if range_var else "30D")
        total = sum(int(point.get("count", 0) or 0) for point in points)
        average = total / max(1, len(points))
        best = max(points, key=lambda point: int(point.get("count", 0) or 0), default=None)
        unit_label = {"day": "day", "week": "week", "month": "month"}.get(unit, unit)
        self._activity_total_var.set(str(total))
        self._activity_average_var.set(f"{average:.1f} / {unit_label}")
        if best and int(best.get("count", 0) or 0) > 0:
            self._activity_best_var.set(f"{best['count']} · {best['tooltip']}")
        else:
            self._activity_best_var.set("0")
        self._draw_activity_chart(canvas, points, profile_name)

    @staticmethod
    def _activity_axis_step(maximum: int) -> int:
        if maximum <= 4:
            return 1
        raw = maximum / 4.0
        magnitude = 10 ** int(math.floor(math.log10(raw)))
        for factor in (1, 2, 5, 10):
            candidate = int(factor * magnitude)
            if candidate >= raw:
                return max(1, candidate)
        return max(1, int(math.ceil(raw)))

    def _draw_activity_chart(self, canvas, points: list[dict], profile_name: str) -> None:
        canvas.delete("all")
        self._activity_hover_index = None
        width = max(320, int(canvas.winfo_width() or 780))
        height = max(220, int(canvas.winfo_height() or 360))
        left, right, top, bottom = 54, 18, 30, 48
        plot_left, plot_right = left, max(left + 20, width - right)
        plot_top, plot_bottom = top, max(top + 20, height - bottom)
        plot_width = plot_right - plot_left
        plot_height = plot_bottom - plot_top
        maximum = max((int(point.get("count", 0) or 0) for point in points), default=0)
        step = self._activity_axis_step(maximum)
        axis_max = max(step, int(math.ceil(maximum / step) * step)) if maximum else 4

        canvas.create_text(plot_left, 13, text=profile_name, anchor="w", fill="#4f5954", font=("Segoe UI", 9, "bold"))
        tick = 0
        while tick <= axis_max:
            y = plot_bottom - (tick / axis_max) * plot_height
            canvas.create_line(plot_left, y, plot_right, y, fill="#e5e9e7", width=1)
            canvas.create_text(plot_left - 8, y, text=str(tick), anchor="e", fill="#6d7672", font=("Segoe UI", 8))
            tick += step
        canvas.create_line(plot_left, plot_top, plot_left, plot_bottom, fill="#aeb7b2", width=1)
        canvas.create_line(plot_left, plot_bottom, plot_right, plot_bottom, fill="#aeb7b2", width=1)

        count = max(1, len(points))
        slot = plot_width / count
        bar_width = max(2.0, min(24.0, slot * 0.68))
        self._activity_bar_hits = []
        label_every = max(1, int(math.ceil(count / 7)))
        for index, point in enumerate(points):
            value = max(0, int(point.get("count", 0) or 0))
            center_x = plot_left + (index + 0.5) * slot
            y = plot_bottom - (value / axis_max) * plot_height
            x1 = center_x - bar_width / 2
            x2 = center_x + bar_width / 2
            bar_y = y if value > 0 else plot_bottom - 1
            canvas.create_rectangle(
                x1,
                bar_y,
                x2,
                plot_bottom,
                fill="#3f8a62" if value > 0 else "#dce4df",
                outline="",
                tags=(f"activity_bar_{index}", "activity_bar"),
            )
            self._activity_bar_hits.append((center_x - slot / 2, plot_top, center_x + slot / 2, plot_bottom, point, index))
            if index % label_every == 0 or index == len(points) - 1:
                canvas.create_line(center_x, plot_bottom, center_x, plot_bottom + 4, fill="#aeb7b2")
                canvas.create_text(
                    center_x,
                    plot_bottom + 9,
                    text=str(point.get("label") or ""),
                    anchor="n",
                    fill="#68716d",
                    font=("Segoe UI", 8),
                )
        if maximum <= 0:
            canvas.create_text(
                (plot_left + plot_right) / 2,
                (plot_top + plot_bottom) / 2,
                text="No words added in this range",
                fill="#7b8580",
                font=("Segoe UI", 10),
            )

    def _on_activity_chart_motion(self, event) -> None:
        hit = next(
            (
                item
                for item in getattr(self, "_activity_bar_hits", [])
                if item[0] <= event.x <= item[2] and item[1] <= event.y <= item[3]
            ),
            None,
        )
        if hit is None:
            self._clear_activity_tooltip()
            return
        point, index = hit[4], hit[5]
        if index == getattr(self, "_activity_hover_index", None):
            return
        canvas = event.widget
        self._clear_activity_tooltip()
        self._activity_hover_index = index
        canvas.itemconfigure(f"activity_bar_{index}", fill="#286f4b")
        count = int(point.get("count", 0) or 0)
        text = f"{point.get('tooltip', '')}\n{count} {'word' if count == 1 else 'words'}"
        text_id = canvas.create_text(
            event.x + 12,
            max(12, event.y - 12),
            text=text,
            anchor="sw",
            justify="left",
            fill="white",
            font=("Segoe UI", 9),
            tags=("activity_tooltip",),
        )
        bbox = canvas.bbox(text_id)
        if bbox:
            canvas_width = int(canvas.winfo_width() or 1)
            dx = min(0, canvas_width - 6 - bbox[2])
            dy = max(0, 6 - bbox[1])
            if dx or dy:
                canvas.move(text_id, dx, dy)
                bbox = canvas.bbox(text_id)
            rect = canvas.create_rectangle(
                bbox[0] - 6,
                bbox[1] - 4,
                bbox[2] + 6,
                bbox[3] + 4,
                fill="#26332d",
                outline="",
                tags=("activity_tooltip",),
            )
            canvas.tag_raise(text_id, rect)

    def _clear_activity_tooltip(self, _event=None) -> None:
        canvas = getattr(self, "_activity_canvas", None)
        if canvas is None:
            return
        previous = getattr(self, "_activity_hover_index", None)
        if previous is not None:
            try:
                previous_hit = next(
                    (item for item in getattr(self, "_activity_bar_hits", []) if item[5] == previous),
                    None,
                )
                previous_count = int(previous_hit[4].get("count", 0) or 0) if previous_hit else 0
                canvas.itemconfigure(
                    f"activity_bar_{previous}",
                    fill="#3f8a62" if previous_count > 0 else "#dce4df",
                )
            except Exception:
                pass
        self._activity_hover_index = None
        try:
            canvas.delete("activity_tooltip")
        except Exception:
            pass

    def _new_profile(self) -> None:
        entered = simpledialog.askstring("New profile", "Profile name:", parent=getattr(self, "advanced_window", None))
        if not entered:
            return
        name = self._sanitize_profile_name(entered)
        try:
            data = self._current_local_config_snapshot(name)
            self._set_activity_fields(data, {}, date.today().isoformat(), 0)
            data["ANIME_EPISODE_PROGRESS"] = {}
            self._write_profile_file(name, data)
            if getattr(self, "_profile_var", None) is not None:
                self._profile_var.set(name)
            self._apply_loaded_profile(name, data)
            self._advanced_status_var.set(f'Profile "{name}" created and loaded.')
        except Exception as exc:
            logger.exception("Failed to create settings profile")
            messagebox.showerror("Profile creation failed", str(exc), parent=getattr(self, "advanced_window", None))

    def _save_profile(self) -> None:
        name = self._selected_profile_name(prompt=True)
        if not name:
            return
        try:
            data = self._current_local_config_snapshot(name)
            active = str(self.config.get("ACTIVE_SETTINGS_PROFILE") or "").strip()
            switching_profiles = bool(active and name != active)
            if switching_profiles:
                path = self._profile_path(name)
                target_data = self._read_profile_file(path) if os.path.exists(path) else {}
                target_history = self._activity_history_from_data(target_data)
                target_day = date.today().isoformat()
                target_today = int(target_history.get(target_day, 0) or 0)
                self._set_activity_fields(data, target_history, target_day, target_today)
                target_progress = target_data.get("ANIME_EPISODE_PROGRESS")
                data["ANIME_EPISODE_PROGRESS"] = (
                    dict(target_progress) if isinstance(target_progress, dict) else {}
                )
            self._write_profile_file(name, data)
            if switching_profiles:
                self._apply_loaded_profile(name, data)
            else:
                self.config.set("ACTIVE_SETTINGS_PROFILE", name)
            self._refresh_profile_values()
            self._advanced_status_var.set(f'Profile "{name}" saved.')
        except Exception as exc:
            logger.exception("Failed to save settings profile")
            messagebox.showerror("Profile save failed", str(exc), parent=getattr(self, "advanced_window", None))

    def _read_profile_file(self, path: str) -> dict:
        with open(path, "r", encoding="utf-8-sig") as handle:
            data = json.load(handle)
        if not isinstance(data, dict):
            raise ValueError("Profile file must contain a JSON object.")
        return data

    def _apply_loaded_profile(self, name: str, data: dict) -> None:
        from model.native_settings import migrate
        data = migrate(data)
        token = self.config.get("BROWSER_PAIRING_TOKEN")
        if token:
            data["BROWSER_PAIRING_TOKEN"] = token
        origins = self.config.get("BROWSER_TRUSTED_EXTENSION_ORIGINS")
        if origins:
            data["BROWSER_TRUSTED_EXTENSION_ORIGINS"] = origins
        data.setdefault("POST_CAPTURE_PLAYBACK", "play")
        data["ACTIVE_SETTINGS_PROFILE"] = name
        replacer = getattr(self.config, "replace_local_config", None)
        if callable(replacer):
            replacer(data)
        else:
            for key, value in data.items():
                self.config.set(key, value)
        self._load_advanced_values_into_vars()
        callback = getattr(self, "_on_advanced_apply", None)
        if callable(callback):
            callback(dict(getattr(self.config, "config", {}) or {}), False)
        self._refresh_profile_values()

    def _load_profile(self) -> None:
        name = self._selected_profile_name(prompt=False)
        path = self._profile_path(name)
        if not name or not os.path.exists(path):
            messagebox.showwarning("Profile not found", "Choose a saved profile first.", parent=getattr(self, "advanced_window", None))
            return
        try:
            self._apply_loaded_profile(name, self._read_profile_file(path))
            self._advanced_status_var.set(f'Profile "{name}" loaded and applied.')
        except Exception as exc:
            logger.exception("Failed to load settings profile")
            messagebox.showerror("Profile load failed", str(exc), parent=getattr(self, "advanced_window", None))

    def _delete_profile(self) -> None:
        name = self._selected_profile_name(prompt=False)
        path = self._profile_path(name)
        if not name or not os.path.exists(path):
            messagebox.showwarning("Profile not found", "Choose a saved profile first.", parent=getattr(self, "advanced_window", None))
            return
        if not messagebox.askyesno("Delete profile", f'Delete profile "{name}"?', parent=getattr(self, "advanced_window", None)):
            return
        try:
            os.remove(path)
            if str(self.config.get("ACTIVE_SETTINGS_PROFILE") or "") == name:
                self.config.set("ACTIVE_SETTINGS_PROFILE", "")
            if getattr(self, "_profile_var", None) is not None:
                self._profile_var.set("")
            self._refresh_profile_values()
            self._advanced_status_var.set(f'Profile "{name}" deleted.')
        except Exception as exc:
            logger.exception("Failed to delete settings profile")
            messagebox.showerror("Profile delete failed", str(exc), parent=getattr(self, "advanced_window", None))

    def _import_profile(self) -> None:
        self._set_modal_input_active(True)
        try:
            path = filedialog.askopenfilename(
                title="Import settings profile",
                filetypes=[("JSON files", "*.json"), ("All files", "*.*")],
                parent=getattr(self, "advanced_window", None),
            )
        finally:
            self._set_modal_input_active(False)
        if not path:
            return
        try:
            data = self._read_profile_file(path)
            default_name = self._sanitize_profile_name(data.get("ACTIVE_SETTINGS_PROFILE") or os.path.splitext(os.path.basename(path))[0])
            name = simpledialog.askstring("Import profile", "Profile name:", initialvalue=default_name, parent=getattr(self, "advanced_window", None))
            if not name:
                return
            name = self._sanitize_profile_name(name)
            data["ACTIVE_SETTINGS_PROFILE"] = name
            self._write_profile_file(name, data)
            if getattr(self, "_profile_var", None) is not None:
                self._profile_var.set(name)
            self._refresh_profile_values()
            self._advanced_status_var.set(f'Profile "{name}" imported.')
        except Exception as exc:
            logger.exception("Failed to import settings profile")
            messagebox.showerror("Profile import failed", str(exc), parent=getattr(self, "advanced_window", None))

    def _export_profile(self) -> None:
        name = self._selected_profile_name(prompt=True)
        if not name:
            return
        self._set_modal_input_active(True)
        try:
            path = filedialog.asksaveasfilename(
                title="Export settings profile",
                initialfile=f"{name}.json",
                defaultextension=".json",
                filetypes=[("JSON files", "*.json"), ("All files", "*.*")],
                parent=getattr(self, "advanced_window", None),
            )
        finally:
            self._set_modal_input_active(False)
        if not path:
            return
        try:
            profile_path = self._profile_path(name)
            active = str(self.config.get("ACTIVE_SETTINGS_PROFILE") or "").strip()
            if name != active and os.path.exists(profile_path):
                data = self._read_profile_file(profile_path)
            else:
                data = self._current_local_config_snapshot(name)
            with open(path, "w", encoding="utf-8") as handle:
                json.dump(data, handle, indent=4, ensure_ascii=False)
            self._refresh_profile_values()
            self._advanced_status_var.set(f'Profile "{name}" exported.')
        except Exception as exc:
            logger.exception("Failed to export settings profile")
            messagebox.showerror("Profile export failed", str(exc), parent=getattr(self, "advanced_window", None))

    def _show_advanced_window(self, win) -> None:
        self._advanced_hidden_by_minimize = False
        try:
            if not show_normal_window_no_activate(win, topmost=True):
                win.deiconify()
                win.attributes("-topmost", True)
                win.lift()
        except Exception:
            logger.debug("Failed to show advanced settings window", exc_info=True)

    def _on_advanced_window_unmap(self, event=None) -> None:
        win = getattr(self, "advanced_window", None)
        if win is None or event is None or getattr(event, "widget", None) is not win:
            return

        def _hide_if_minimized() -> None:
            try:
                if not win.winfo_exists() or str(win.state() or "").lower() != "iconic":
                    return
                self._advanced_hidden_by_minimize = True
                win.withdraw()
            except Exception:
                logger.debug("Failed to hide minimized advanced settings window", exc_info=True)

        try:
            win.after_idle(_hide_if_minimized)
        except Exception:
            _hide_if_minimized()

    def _set_advanced_footer_minsize(self, win, title_label, filter_row, footer) -> None:
        try:
            win.update_idletasks()
            fixed_h = (
                int(title_label.winfo_reqheight())
                + int(filter_row.winfo_reqheight())
                + int(footer.winfo_reqheight())
                + 56
            )
            self._advanced_footer_min_width = int(footer.winfo_reqwidth())
            self._advanced_fixed_window_height = int(fixed_h)
            min_h = max(240, fixed_h + 100)
            self._advanced_footer_min_height = min_h
            self._apply_advanced_selected_tab_width(resize=True)
        except Exception:
            logger.debug("Failed to set advanced settings footer minimum size", exc_info=True)

    def _selected_advanced_tab_min_width(self) -> int:
        notebook = getattr(self, "_advanced_notebook", None)
        if notebook is None:
            return int(getattr(self, "_advanced_general_min_width", 0) or 0)
        try:
            selected = str(notebook.select() or "")
        except Exception:
            selected = ""
        widths = getattr(self, "_advanced_tab_min_widths", {}) or {}
        return int(widths.get(selected) or getattr(self, "_advanced_general_min_width", 0) or 0)

    def _apply_advanced_selected_tab_width(self, resize: bool = False) -> None:
        win = getattr(self, "advanced_window", None)
        if win is None:
            return
        try:
            if not win.winfo_exists():
                return
            content_min_w = self._selected_advanced_tab_min_width()
            min_w = max(int(getattr(self, "_advanced_footer_min_width", 420) or 420), content_min_w + 60)
            monitor_key = (int(win.winfo_x()), int(win.winfo_y()), float(win.tk.call("tk", "scaling")))
            cached_monitor = getattr(self, "_advanced_monitor_height", None)
            if cached_monitor is None or cached_monitor[0] != monitor_key:
                cached_monitor = (monitor_key, self._advanced_max_window_height())
                self._advanced_monitor_height = cached_monitor
            max_h = cached_monitor[1]
            min_h = min(int(getattr(self, "_advanced_footer_min_height", 240) or 240), max_h)
            if tuple(win.minsize()) != (min_w, min_h):
                win.minsize(min_w, min_h)
            if resize:
                cur_w = max(1, int(win.winfo_width()))
                target_h = self._selected_advanced_tab_window_height(min_h, max_h=max_h)
                if abs(cur_w - min_w) > 2 or abs(int(win.winfo_height() or 0) - target_h) > 2:
                    win.geometry(f"{min_w}x{target_h}+{int(win.winfo_x())}+{int(win.winfo_y())}")
        except Exception:
            logger.debug("Failed to apply advanced tab width", exc_info=True)

    def _selected_advanced_tab_window_height(self, min_h: int, max_h: int | None = None) -> int:
        fixed_h = int(getattr(self, "_advanced_fixed_window_height", 0) or 0)
        content_h = self._selected_advanced_tab_content_height()
        desired_h = max(int(min_h), fixed_h + content_h + 36)
        if max_h is None:
            max_h = self._advanced_max_window_height()
        return max(int(min_h), min(int(desired_h), int(max_h)))

    def _selected_advanced_tab_content_height(self) -> int:
        notebook = getattr(self, "_advanced_notebook", None)
        if notebook is None:
            return 100
        try:
            selected = str(notebook.select() or "")
        except Exception:
            selected = ""
        content = (getattr(self, "_advanced_scroll_contents", {}) or {}).get(selected)
        try:
            if content is not None and content.winfo_exists():
                cache = self._advanced_layout_cache
                key = (selected, tuple(self._advanced_filter_terms()))
                if key not in cache:
                    cache[key] = max(100, int(content.winfo_reqheight()))
                return cache[key]
        except Exception:
            logger.debug("Failed to measure advanced tab content height", exc_info=True)
        try:
            tab = notebook.nametowidget(selected)
            tab.update_idletasks()
            return max(100, int(tab.winfo_reqheight()))
        except Exception:
            return 100

    def _advanced_max_window_height(self) -> int:
        win = getattr(self, "advanced_window", None)
        try:
            monitors = list(get_monitor_rects(self.root) or [])
        except Exception:
            monitors = []
        if not monitors:
            try:
                return max(240, int(self.root.winfo_screenheight() or 1080) - 200)
            except Exception:
                return 880

        try:
            target = win if win is not None and win.winfo_exists() else self.root
            target.update_idletasks()
            px = int(target.winfo_x() + max(1, target.winfo_width()) // 2)
            py = int(target.winfo_y() + max(1, target.winfo_height()) // 2)
        except Exception:
            px = py = 0

        for mx, my, mw, mh in monitors:
            if mx <= px < mx + mw and my <= py < my + mh:
                return max(240, int(mh) - 200)
        _mx, _my, _mw, mh = monitors[0]
        return max(240, int(mh) - 200)

    def _restore_advanced_window_position(self, win) -> None:
        try:
            x = self.config.get("LAST_ADV_SETTINGS_WINDOW_X")
            y = self.config.get("LAST_ADV_SETTINGS_WINDOW_Y")
            if not isinstance(x, int) or not isinstance(y, int):
                return
            win.update_idletasks()
            width = int(win.winfo_reqwidth())
            height = int(win.winfo_reqheight())
            x, y = self._clamp_advanced_window_position(int(x), int(y), width, height)
            win.geometry(f"+{x}+{y}")
        except Exception:
            logger.debug("Failed to restore advanced settings window position", exc_info=True)

    def _clamp_advanced_window_position(self, x: int, y: int, width: int, height: int) -> tuple[int, int]:
        try:
            monitors = list(get_monitor_rects(self.root) or [])
        except Exception:
            monitors = []
        if not monitors:
            try:
                monitors = [(0, 0, int(self.root.winfo_screenwidth() or 1920), int(self.root.winfo_screenheight() or 1080))]
            except Exception:
                monitors = [(0, 0, 1920, 1080)]

        for mx, my, mw, mh in monitors:
            if x < mx + mw and x + width > mx and y < my + mh and y + height > my:
                return x, y

        def _distance(rect):
            mx, my, mw, mh = rect
            cx = mx + mw // 2
            cy = my + mh // 2
            wx = x + width // 2
            wy = y + height // 2
            return abs(wx - cx) + abs(wy - cy)

        mx, my, mw, mh = min(monitors, key=_distance)
        return max(mx, min(x, mx + max(0, mw - width))), max(my, min(y, my + max(0, mh - height)))

    def _on_advanced_window_configure(self, event=None) -> None:
        win = getattr(self, "advanced_window", None)
        try:
            if win is None or event is None or event.widget is not win or not win.winfo_exists():
                return
            if str(win.state()) in {"withdrawn", "iconic"}:
                return
            self._last_advanced_window_position = (int(win.winfo_x()), int(win.winfo_y()))
            signature = getattr(self, "_advanced_layout_signature", None)
            if signature and float(win.tk.call("tk", "scaling")) != signature[0][0]:
                self._schedule_advanced_layout()
            job = getattr(self, "_advanced_position_save_job", None)
            if job is not None:
                win.after_cancel(job)

            def _save_later(w=win):
                self._advanced_position_save_job = None
                self._save_advanced_window_position(w)

            self._advanced_position_save_job = win.after(500, _save_later)
        except Exception:
            logger.debug("Failed to track advanced settings window position", exc_info=True)

    def _save_advanced_window_position(self, win=None) -> None:
        try:
            if win is None:
                win = getattr(self, "advanced_window", None)
            if win is not None and win.winfo_exists():
                # The mapped window already has its current position. Flushing
                # idle tasks here also runs unrelated settings layout callbacks.
                x, y = int(win.winfo_x()), int(win.winfo_y())
            else:
                x, y = getattr(self, "_last_advanced_window_position", (None, None))
            if not isinstance(x, int) or not isinstance(y, int):
                return
            self._last_advanced_window_position = (x, y)
            updates = {}
            if self.config.get("LAST_ADV_SETTINGS_WINDOW_X") != x:
                updates["LAST_ADV_SETTINGS_WINDOW_X"] = x
            if self.config.get("LAST_ADV_SETTINGS_WINDOW_Y") != y:
                updates["LAST_ADV_SETTINGS_WINDOW_Y"] = y
            if updates:
                if hasattr(self.config, "set_many"):
                    self.config.set_many(updates)
                else:
                    for key, value in updates.items():
                        self.config.set(key, value)
        except Exception:
            logger.debug("Failed to save advanced settings window position", exc_info=True)

    def _remember_advanced_tab_labels(self) -> None:
        notebook = getattr(self, "_advanced_notebook", None)
        if notebook is None:
            return
        labels = getattr(self, "_advanced_tab_original_text", None)
        if not isinstance(labels, dict):
            labels = {}
            self._advanced_tab_original_text = labels
        try:
            for tab_id in notebook.tabs():
                labels.setdefault(str(tab_id), str(notebook.tab(tab_id, "text") or ""))
        except Exception:
            logger.debug("Failed to remember advanced tab labels", exc_info=True)

    def _on_advanced_tab_changed(self, _event=None):
        win = self.advanced_window
        if win is None:
            return
        selected = str(self._advanced_notebook.select())
        self._ensure_advanced_tab_built(selected)
        view = getattr(self, '_voice_views', {}).get(selected)
        if view is not None:
            self._voice_tab_ui = view
            view.set_status(getattr(self.settings_ui, '_voice_status', {}))
        elif selected == str(self._advanced_notebook.tabs()[0]):
            details = self._opening_context() or {}
            if details.get('key') != (getattr(self, '_opening_edit_context', None) or {}).get('key'):
                self._refresh_opening_settings()
        self._apply_advanced_filter()
        self._schedule_advanced_layout()

    def _ensure_advanced_tab_built(self, tab_id):
        builder = getattr(self, '_advanced_lazy_builders', {}).pop(str(tab_id), None)
        if builder is not None:
            start = time.perf_counter()
            builder()
            self._advanced_layout_signature = None
            self._advanced_filter_applied = None
            logger.info('Advanced Settings built %s in %.1f ms',
                        self._advanced_notebook.tab(tab_id, 'text'), (time.perf_counter() - start) * 1000)

    def _create_scrollable_advanced_tab(self, tab_parent):
        tab_id = str(tab_parent)
        outer = tk.Frame(tab_parent)
        outer.pack(fill="both", expand=True)
        canvas = tk.Canvas(outer, highlightthickness=0)
        scrollbar = ttk.Scrollbar(outer, orient="vertical", command=canvas.yview)
        content = tk.Frame(canvas, padx=0, pady=8)
        content_id = canvas.create_window((0, 0), window=content, anchor="nw")
        canvas.configure(yscrollcommand=scrollbar.set)
        canvas.pack(side="left", fill="both", expand=True)
        scrollbar.pack(side="right", fill="y")

        region_cache = [None]
        def _refresh_region(_event=None):
            try:
                min_width = int(getattr(content, "_advanced_min_width", 0) or content.winfo_reqwidth())
                window_width = max(min_width, canvas.winfo_width())
                height = max(int(content.winfo_reqheight()), int(canvas.winfo_height()))
                dimensions = (window_width, height)
                if region_cache[0] != dimensions:
                    canvas.itemconfigure(content_id, width=window_width)
                    canvas.configure(scrollregion=(0, 0, window_width, height))
                    region_cache[0] = dimensions
            except tk.TclError:
                pass
        self._advanced_scroll_refresh[tab_id] = _refresh_region

        wheel = {"delta": 0, "job": None}
        def flush_wheel():
            wheel['job'] = None
            units = int(wheel['delta'] / 120)
            wheel['delta'] -= units * 120
            if units and canvas.winfo_exists():
                canvas.yview_scroll(-units, 'units')
        def _on_mousewheel(event):
            wheel['delta'] += int(getattr(event, 'delta', 0) or 0)
            if wheel['job'] is None:
                wheel['job'] = canvas.after(16, flush_wheel)
            return 'break'

        def _on_button4(_event):
            canvas.yview_scroll(-1, "units")
            return "break"

        def _on_button5(_event):
            canvas.yview_scroll(1, "units")
            return "break"

        content.bind("<Configure>", _refresh_region)
        canvas.bind("<Configure>", _refresh_region)
        canvas.after_idle(lambda: (canvas.yview_moveto(0), _refresh_region()))
        canvas.bind("<Enter>", lambda _event: (
            canvas.bind_all("<MouseWheel>", _on_mousewheel),
            canvas.bind_all("<Button-4>", _on_button4),
            canvas.bind_all("<Button-5>", _on_button5),
        ))
        canvas.bind("<Leave>", lambda _event: (
            canvas.unbind_all("<MouseWheel>"),
            canvas.unbind_all("<Button-4>"),
            canvas.unbind_all("<Button-5>"),
        ))

        self._advanced_scroll_canvases[tab_id] = canvas
        self._advanced_scroll_contents[tab_id] = content
        return content

    def _refresh_advanced_scroll_regions(self) -> None:
        notebook = getattr(self, "_advanced_notebook", None)
        if notebook is not None:
            refresh = getattr(self, "_advanced_scroll_refresh", {}).get(str(notebook.select()))
            if refresh is not None:
                refresh()

    def _schedule_advanced_layout(self):
        win = getattr(self, "advanced_window", None)
        if win is None or not win.winfo_exists() or getattr(self, "_advanced_layout_job", None) is not None:
            return
        self._advanced_layout_job = win.after_idle(self._update_advanced_layout)

    def _update_advanced_layout(self):
        layout_started = time.perf_counter()
        self._advanced_layout_job = None
        win = getattr(self, "advanced_window", None)
        if win is None or not win.winfo_exists():
            return
        signature = (float(win.tk.call("tk", "scaling")),
                     tuple(tkfont.nametofont("TkDefaultFont").actual().items()),
                     tuple(tkfont.nametofont("TkTextFont").actual().items()))
        input_signature = tuple(tuple((str(var.get()), tuple(spec.get("choices", {}).values()))
                                      for entry, frame, var, spec in group if entry.winfo_exists())
                                for group in self._advanced_anki_entry_groups)
        size_signature = (signature, input_signature)
        if size_signature != getattr(self, "_advanced_layout_signature", None):
            self._advanced_layout_signature = size_signature
            self._advanced_layout_cache.clear()
            for group in self._advanced_anki_entry_groups:
                live = [(entry, frame, var, spec) for entry, frame, var, spec in group if entry.winfo_exists()]
                width = 80
                for entry, frame, var, spec in live:
                    font = tkfont.Font(font=entry.cget("font"))
                    values = [str(var.get()), *spec.get("choices", {}).values()]
                    width = max(width, max(font.measure(value) for value in values) + 24)
                for entry, frame, var, spec in live:
                    frame.grid_columnconfigure(0, minsize=width)
            win.update_idletasks()
            for tab_id, content in self._advanced_scroll_contents.items():
                if content.winfo_exists():
                    columns = getattr(content, "_advanced_columns", content)
                    content._advanced_min_width = max(int(columns.winfo_reqwidth()), int(content.winfo_reqwidth()))
                    self._advanced_tab_min_widths[tab_id] = content._advanced_min_width
        self._apply_advanced_selected_tab_width(resize=True)
        self._refresh_advanced_scroll_regions()
        logger.debug('Advanced Settings layout: %.1f ms', (time.perf_counter() - layout_started) * 1000)

    def _build_advanced_tab(self, tab_parent, column_sections, *, content=None):
        from model.native_settings import retired
        column_sections = [[(name, [spec for spec in specs if not retired(spec.get("key", ""))])
            for name, specs in sections if any(not retired(spec.get("key", "")) for spec in specs)]
            for sections in column_sections]
        tab_id = str(tab_parent)
        if not hasattr(self, "_advanced_tab_key_map"):
            self._advanced_tab_key_map = {}
        if tab_id not in self._advanced_tab_key_map:
            self._advanced_tab_key_map[tab_id] = []

        if content is None:
            content = self._create_scrollable_advanced_tab(tab_parent)
        columns_frame = tk.Frame(content)
        content._advanced_columns = columns_frame
        columns_frame.pack(fill="x", expand=True, anchor="n")
        single_column = len(column_sections) == 1
        for col_idx in range(len(column_sections)):
            columns_frame.grid_columnconfigure(col_idx, weight=1 if single_column else 0)

        for col_idx, sections in enumerate(column_sections):
            col = tk.Frame(columns_frame)
            padx = (0, 6) if col_idx == 0 else (6, 0)
            col.grid(row=0, column=col_idx, sticky="nsew", padx=padx)
            is_anki = any(name == "Browser Recording" for column in column_sections for name, _ in column)
            self._building_anki_entries = [] if is_anki else None
            built_sections = []
            for section_idx, (section_name, specs) in enumerate(sections):
                built = self._build_advanced_section(
                    col,
                    section_name,
                    specs,
                    tab_id=tab_id,
                    is_last=(section_idx == len(sections) - 1),
                )
                if built is not None:
                    built_sections.append((section_name, built))
            self._align_shortcut_column_entries(built_sections)
            if is_anki:
                self._advanced_anki_entry_groups.append(self._building_anki_entries)
            self._building_anki_entries = None
        try:
            self._align_advanced_label_groups()
            # General establishes the initial window width. Lazy tabs wait
            # for their final layout, including Controls' keyboard column.
            if str(tab_parent) == str(self._advanced_notebook.tabs()[0]):
                columns_frame.update_idletasks()
            measured_width = int(columns_frame.winfo_reqwidth())
            content._advanced_min_width = measured_width
            self._advanced_tab_min_widths[str(tab_parent)] = int(content._advanced_min_width)
        except Exception:
            logger.debug("Failed to measure advanced tab minimum width", exc_info=True)
        return content

    def _refresh_advanced_content_min_width(self, content: tk.Frame) -> None:
        try:
            content.update_idletasks()
            min_width = max(int(getattr(content, "_advanced_min_width", 0) or 0), int(content.winfo_reqwidth()))
            content._advanced_min_width = min_width
            for tab_id, registered_content in dict(getattr(self, "_advanced_scroll_contents", {}) or {}).items():
                if registered_content is content:
                    self._advanced_tab_min_widths[str(tab_id)] = min_width
                    break
        except Exception:
            logger.debug("Failed to refresh advanced content minimum width", exc_info=True)

    def _build_advanced_section(self, parent, section_name, specs, tab_id: str, is_last: bool = False):
        from model.native_settings import retired
        specs = [spec for spec in specs if not retired(spec.get('key', ''))]
        if not specs:
            return
        visible_specs = [spec for spec in specs if not spec.get("hidden")]

        def _register_var(spec):
            key = spec["key"]
            if key in self._advanced_vars:
                keys = self._advanced_tab_key_map.setdefault(tab_id, [])
                if key not in keys:
                    keys.append(key)
                return
            self._advanced_meta[key] = spec
            if spec["type"] == "bool":
                self._advanced_vars[key] = tk.BooleanVar(value=False)
            else:
                self._advanced_vars[key] = tk.StringVar(value="")
            keys = self._advanced_tab_key_map.setdefault(tab_id, [])
            if key not in keys:
                keys.append(key)

        # If everything is hidden, just register vars without rendering a UI section.
        if not visible_specs:
            for spec in specs:
                _register_var(spec)
                if isinstance(spec.get('inline_entry'), dict):
                    _register_var(spec['inline_entry'])
            return

        section = tk.LabelFrame(parent, text=section_name, padx=10, pady=8)
        pack_info = {"fill": "x", "pady": (0, 0 if is_last else 10)}
        section.pack(**pack_info)
        section.grid_columnconfigure(1, weight=1)
        filter_info = {
            "parent": parent,
            "tab_id": str(tab_id),
            "section": section,
            "section_text": str(section_name or "").casefold(),
            "pack": pack_info,
            "rows": [],
        }
        self._advanced_filter_sections.append(filter_info)

        row = 0
        for spec in specs:
            _register_var(spec)
            if spec.get("hidden"):
                continue
            key = spec["key"]
            var = self._advanced_vars.get(key)
            if spec["type"] == "bool":
                fill_entry = self._advanced_section_fills_entry(section_name)
                chk_frame = tk.Frame(section)
                aligned_inline = bool(spec.get("aligned_inline") and isinstance(spec.get("inline_entry"), dict))
                chk_frame.grid(
                    row=row,
                    column=0,
                    columnspan=1 if aligned_inline else 2,
                    sticky=("ew" if fill_entry else "w"),
                    pady=2,
                )
                chk_frame.grid_columnconfigure(0, weight=1 if fill_entry and spec.get("button_text") else 0)
                chk_frame.grid_columnconfigure(1, weight=0)
                
                chk = tk.Checkbutton(chk_frame, text=spec["label"], variable=var, anchor="w")
                if spec.get("inline_label_width"):
                    chk.configure(width=int(spec["inline_label_width"]))
                chk.grid(row=0, column=0, sticky="w")
                if spec.get("tooltip"):
                    _SettingsTooltip(chk, spec["tooltip"])
                inline_spec = spec.get("inline_entry")
                inline_widgets = []
                inline_text = ""
                next_inline_column = 1
                if isinstance(inline_spec, dict):
                    _register_var(inline_spec)
                    inline_key = inline_spec["key"]
                    inline_var = self._advanced_vars.get(inline_key)
                    inline_parent = section if aligned_inline else chk_frame
                    inline_entry = tk.Entry(
                        inline_parent,
                        textvariable=inline_var,
                        width=self._advanced_entry_width(section_name, inline_spec),
                    )
                    if aligned_inline:
                        inline_entry.grid(row=row, column=1, sticky="ew", padx=(8, 0), pady=2)
                    else:
                        inline_entry.grid(row=0, column=next_inline_column, sticky="w", padx=(8, 0))
                    if inline_spec.get("tooltip"):
                        _SettingsTooltip(inline_entry, inline_spec["tooltip"])
                    inline_widgets.append(inline_entry)
                    inline_text = f" {inline_spec.get('label', '')} {inline_key}"
                    next_inline_column += 1
                
                # Add button if spec has button_text
                if spec.get("button_text"):
                    btn_text = spec["button_text"]
                    btn_callback = spec.get("button_callback")
                    btn = tk.Button(
                        chk_frame,
                        text=btn_text,
                        padx=10,
                        command=btn_callback if btn_callback else self._handle_anki_check
                    )
                    btn.grid(row=0, column=next_inline_column, sticky=("e" if fill_entry else "w"), padx=(8, 0))
                    if key == "ANKI_ENABLED":
                        self._anki_check_btn = btn
                        self._remember_anki_check_defaults(self._anki_check_btn)
                        self._set_anki_check_button_state(None)
                filter_info["rows"].append({
                    "widgets": [chk_frame, *inline_widgets],
                    "text": f"{section_name} {spec.get('label', '')} {key}{inline_text}".casefold(),
                })
            else:
                label_width = self._advanced_label_width(section_name)
                label_kwargs = {"text": spec["label"], "anchor": "w"}
                if label_width:
                    label_kwargs["width"] = label_width
                label = tk.Label(section, **label_kwargs)
                label.grid(row=row, column=0, sticky="w", pady=2)
                self._register_advanced_label_alignment(section_name, section, label)
                # Create a frame for entry and optional button
                entry_frame = tk.Frame(section)
                fill_entry = self._advanced_section_fills_entry(section_name)
                if getattr(self, "_building_anki_entries", None) is not None:
                    fill_entry = False
                entry_padx = self._advanced_entry_frame_padx(section_name)
                entry_frame.grid(row=row, column=1, sticky=("ew" if fill_entry else "w"), padx=entry_padx, pady=2)
                entry_frame.grid_columnconfigure(0, weight=1 if fill_entry else 0)
                
                entry_width = self._advanced_entry_width(section_name, spec)
                if spec.get("choices"):
                    entry = ttk.Combobox(entry_frame, textvariable=var, width=entry_width,
                                         values=list(spec["choices"].values()), state="readonly")
                else:
                    entry = tk.Entry(entry_frame, textvariable=var, width=entry_width)
                self._advanced_entry_widgets[key] = entry
                entry.grid(row=0, column=0, sticky=("ew" if fill_entry else "w"))
                group = getattr(self, "_building_anki_entries", None)
                if group is not None:
                    group.append((entry, entry_frame, var, spec))
                    entry.configure(width=1)
                    entry.grid_configure(sticky="ew")
                    var.trace_add("write", lambda *_: self._schedule_advanced_layout())
                if key == "CAPTURE_BACKEND":
                    self._asb_settings_gear = ttk.Button(entry_frame, text="⚙", width=3, command=self._open_asb_settings)
                    self._asb_settings_gear.grid(row=0, column=1, padx=(4, 0))
                    var.trace_add("write", lambda *_: self._refresh_recorder_widgets())
                if key in ("CAPTURE_PADDING_BEFORE_MS", "AUDIO_PADDING", "CAPTURE_SCREENSHOT_POSITION"):
                    self._native_padding_widgets = getattr(self, "_native_padding_widgets", []) + [entry]
                    _SettingsTooltip(entry, "Native recording only. asbplayer uses its own padding and screenshot timing settings.")
                if spec.get("tooltip"):
                    _SettingsTooltip(entry, spec["tooltip"])
                
                # Add button if spec has button_text
                if spec.get("button_text"):
                    btn_text = spec["button_text"]
                    btn_callback = spec.get("button_callback")
                    btn = tk.Button(
                        entry_frame,
                        text=btn_text,
                        width=6,
                        command=btn_callback if btn_callback else self._toggle_phone_mode
                    )
                    btn.grid(row=0, column=1, sticky="ew", padx=(4, 0))
                    if key == "PHONEMODE_WINDOWS_HIDE_DELAY_MS":
                        self._phone_mode_toggle_btn = btn
                        self._refresh_phone_toggle_button()
                filter_info["rows"].append({
                    "widgets": [label, entry_frame],
                    "value": var,
                    "text": f"{section_name} {spec.get('label', '')} {key}".casefold(),
                })
            row += 1
        if section_name == "Untertitel-Synchronisierung":
            ttk.Button(section, text="ⓘ", width=3, command=lambda: messagebox.showinfo(
                "Untertitel-Synchronisierung", self.alignment_detail_var.get(), parent=self.advanced_window)).grid(
                    row=0, column=2, padx=5)
        if section_name == "AniList":
            tk.Label(section, textvariable=getattr(self, "anilist_status_var", None),
                     justify="left", anchor="nw", width=36, wraplength=265).grid(row=row, column=0, columnspan=2, sticky="w")
            buttons = ttk.Frame(section)
            buttons.grid(row=row+1, column=0, columnspan=2, sticky="w", pady=4)
            ttk.Button(buttons, text="Mit AniList verbinden", command=lambda: getattr(self, "_on_anilist_connect", lambda: None)()).pack(side="left")
            ttk.Button(buttons, text="Trennen", command=lambda: getattr(self, "_on_anilist_disconnect", lambda: None)()).pack(side="left", padx=4)
            gear = ttk.Button(buttons, text="⚙", width=3, command=lambda: getattr(self, "_on_anilist_setup", lambda: None)())
            gear.pack(side="left")
            _SettingsTooltip(gear, "Einmalige AniList-App-Einrichtung oder öffentliche Client-ID korrigieren.")
        return section

    def _align_shortcut_column_entries(self, sections) -> None:
        if not any(name in self._SHORTCUT_ENTRY_SECTIONS or name == "Hover Hotkeys" for name, _section in sections):
            return
        max_label_width = 0
        for _name, section in sections:
            for child in section.winfo_children():
                if isinstance(child, tk.Label):
                    try:
                        max_label_width = max(max_label_width, int(child.winfo_reqwidth()))
                    except Exception:
                        pass
        if max_label_width <= 0:
            return
        for _name, section in sections:
            try:
                section.grid_columnconfigure(0, minsize=max_label_width)
            except Exception:
                pass

    def _advanced_entry_width(self, section_name: str, spec: dict) -> int:
        base = int(spec.get("width") or (8 if spec["type"] in {"int", "float"} else 14))
        key = str(spec.get("key") or "")
        if key == "OCR_CHAR_WHITELIST":
            return base * 2
        if "entry_width" in spec:
            return int(spec["entry_width"])
        layout_width = self._general_section_entry_width(section_name, key)
        if layout_width is not None:
            return layout_width
        if section_name in self._ANKI_DOUBLE_WIDTH_SECTIONS:
            return base
        if (
            section_name in self._GENERAL_DOUBLE_WIDTH_SECTIONS
            and section_name not in self._GENERAL_DOUBLE_WIDTH_EXCLUDED_SECTIONS
            and key not in self._GENERAL_DOUBLE_WIDTH_EXCLUDED_KEYS
        ):
            return base * 2
        return base

    def _advanced_label_width(self, section_name: str) -> int | None:
        width = self._GENERAL_LABEL_WIDTHS.get(section_name)
        return int(width) if width else None

    def _general_section_entry_width(self, section_name: str, key: str) -> int | None:
        if section_name == "Playback / Overlay":
            if key == "PHONEMODE_WINDOWS_HIDE_DELAY_MS":
                return 8
            return 14
        if section_name == "Download / Search":
            return 14
        if section_name in {"Subtitle / Popup Style", "Startup Defaults"}:
            return 14
        return None

    def _advanced_section_fills_entry(self, section_name: str) -> bool:
        return (
            section_name in self._GENERAL_FILL_ENTRY_SECTIONS
            or section_name in self._ANKI_FILL_ENTRY_SECTIONS
            or section_name in self._OCR_FILL_ENTRY_SECTIONS
            or section_name in self._SHORTCUT_ENTRY_SECTIONS
        )

    def _advanced_entry_frame_padx(self, section_name: str) -> tuple[int, int]:
        if section_name in self._GENERAL_NO_ENTRY_PAD_SECTIONS:
            return (0, 0)
        return (8, 0)

    def _register_advanced_label_alignment(self, section_name: str, section, label) -> None:
        if section_name not in self._GENERAL_RIGHT_LABEL_ALIGN_SECTIONS:
            return
        groups = getattr(self, "_advanced_label_align_groups", None)
        if not isinstance(groups, dict):
            return
        bucket = groups.setdefault("general_right", {"sections": set(), "labels": []})
        bucket["sections"].add(section)
        bucket["labels"].append(label)

    def _align_advanced_label_groups(self) -> None:
        groups = getattr(self, "_advanced_label_align_groups", None)
        if not isinstance(groups, dict):
            return
        for group in groups.values():
            labels = [label for label in group.get("labels", []) if label is not None]
            sections = [section for section in group.get("sections", set()) if section is not None]
            max_width = 0
            for label in labels:
                try:
                    if label.winfo_exists():
                        max_width = max(max_width, int(label.winfo_reqwidth()))
                except Exception:
                    continue
            if max_width <= 0:
                continue
            for section in sections:
                try:
                    if section.winfo_exists():
                        section.grid_columnconfigure(0, minsize=max_width)
                except Exception:
                    continue

    def _on_advanced_filter_changed(self, *_args) -> None:
        self._apply_advanced_filter()

    def _clear_advanced_filter(self, _event=None):
        var = getattr(self, "_advanced_filter_var", None)
        if var is not None:
            var.set("")
        return "break"

    def _advanced_filter_terms(self) -> list[str]:
        var = getattr(self, "_advanced_filter_var", None)
        try:
            text = str(var.get() if var is not None else "")
        except Exception:
            text = ""
        return [term for term in text.casefold().split() if term]

    @staticmethod
    def _advanced_filter_matches(text: str, terms: list[str]) -> bool:
        if not terms:
            return True
        return all(term in text for term in terms)

    def _set_advanced_row_visible(self, row_info: dict, visible: bool) -> None:
        for widget in row_info.get("widgets", []):
            try:
                widget._filter_row_visible = visible
                global_toggle = getattr(widget, "_global_visibility_var", None)
                if visible and (global_toggle is None or global_toggle.get()):
                    widget.grid()
                else:
                    widget.grid_remove()
            except Exception:
                logger.debug("Failed to update advanced filter row visibility", exc_info=True)

    def _apply_advanced_filter(self) -> None:
        if self._advanced_filter_terms():
            for tab_id in list(getattr(self, '_advanced_lazy_builders', {})):
                self._ensure_advanced_tab_built(tab_id)
        sections = list(getattr(self, "_advanced_filter_sections", []) or [])
        if not sections:
            return
        terms = self._advanced_filter_terms()
        by_parent = {}
        notebook = getattr(self, "_advanced_notebook", None)
        try:
            active_tab = str(notebook.select() or "") if notebook is not None else ""
        except Exception:
            active_tab = ""
        signature = (tuple(terms), active_tab if terms else None)
        if signature == getattr(self, "_advanced_filter_applied", None):
            return
        self._advanced_filter_applied = signature
        getattr(self, "_advanced_layout_cache", {}).clear()
        for info in sections:
            by_parent.setdefault(info.get("parent"), []).append(info)

        for infos in by_parent.values():
            for info in infos:
                section = info.get("section")
                try:
                    section.pack_forget()
                except Exception:
                    pass

            for info in infos:
                tab_id = str(info.get("tab_id") or "")
                filter_this_tab = not active_tab or tab_id == active_tab
                section = info.get("section")
                rows = list(info.get("rows", []) or [])
                section_match = filter_this_tab and self._advanced_filter_matches(str(info.get("section_text") or ""), terms)
                visible_rows = 0
                for row_info in rows:
                    row_visible = (not terms) or not filter_this_tab or section_match or self._advanced_filter_matches(
                        " ".join([str(row_info.get("text") or ""), *(
                            str(var.get()).casefold() for var in (
                                row_info.get("value"),
                                *(getattr(widget, "_binding_search_var", None) for widget in row_info["widgets"]),
                            ) if var is not None
                        )]),
                        terms,
                    )
                    self._set_advanced_row_visible(row_info, row_visible)
                    if row_visible:
                        visible_rows += 1

                section_visible = (not terms) or not filter_this_tab or section_match or visible_rows > 0
                if section_visible:
                    try:
                        section.pack(**dict(info.get("pack") or {}))
                    except Exception:
                        logger.debug("Failed to update advanced section visibility", exc_info=True)

        self._update_advanced_filter_tab_labels({}, [])
        self._schedule_advanced_layout()

    def _update_advanced_filter_tab_labels(self, tab_counts: dict[str, int], terms: list[str]) -> None:
        notebook = getattr(self, "_advanced_notebook", None)
        if notebook is None:
            return
        self._remember_advanced_tab_labels()
        labels = dict(getattr(self, "_advanced_tab_original_text", {}) or {})
        try:
            tabs = list(notebook.tabs())
        except Exception:
            return

        first_match = ""
        for tab_id in tabs:
            original = labels.get(str(tab_id), str(notebook.tab(tab_id, "text") or ""))
            count = int(tab_counts.get(str(tab_id), 0) or 0)
            text = original
            if terms and count > 0:
                text = f"{original} ({count})"
                if not first_match:
                    first_match = str(tab_id)
            try:
                notebook.tab(tab_id, text=text)
            except Exception:
                logger.debug("Failed to update advanced search tab label", exc_info=True)

        if terms and first_match:
            try:
                selected = str(notebook.select() or "")
                if int(tab_counts.get(selected, 0) or 0) <= 0:
                    notebook.select(first_match)
            except Exception:
                logger.debug("Failed to select first advanced search result tab", exc_info=True)

        if terms and hasattr(self, "_advanced_status_var"):
            summary = []
            for tab_id in tabs:
                count = int(tab_counts.get(str(tab_id), 0) or 0)
                if count > 0:
                    summary.append(f"{labels.get(str(tab_id), 'Tab')} {count}")
            self._advanced_status_var.set("Search matches: " + (", ".join(summary) if summary else "none"))
        elif hasattr(self, "_advanced_status_var"):
            try:
                if str(self._advanced_status_var.get() or "").startswith("Search matches:"):
                    self._advanced_status_var.set("")
            except Exception:
                pass




    def _advanced_general_columns(self):
        left = [
            (
                "Playback / Overlay",
                [
                    {"key": "SKIP_NAVIGATION_MODE", "label": "Back/forward buttons", "type": "str", "default": "time",
                     "choices": {"time": "Skip seconds", "segments": "Next / previous subtitle start"},
                     "tooltip": "Normal Back/Forward buttons and their shortcuts: use Skip seconds, or the beginning of the next/previous subtitle segment. Explicit voice time skips still use the Skip field."},
                    {"key": "UPDATE_INTERVAL_MS", "label": "Update interval (ms)", "type": "int", "default": 100, "min": 15, "max": 5000},
                    {"key": "SUBTITLE_TIMEOUT_MS", "label": "Subtitle hide delay (ms)", "type": "int", "default": 7000, "min": 0, "max": 120000},
                    {"key": "POPUP_CLOSE_TIMER", "label": "Popup hide delay (ms)", "type": "int", "default": 1000, "min": 0, "max": 60000},
                    {"key": "POPUP_HOVER_CLEAR_DELAY_MS", "label": "Popup tooltip hide delay (ms)", "type": "int", "default": 500, "min": 0, "max": 60000},
                    {"key": "SUBTITLE_HOVER_CLEAR_DELAY_MS", "label": "Subtitle tooltip hide delay (ms)", "type": "int", "default": 700, "min": 0, "max": 60000},
                    {"key": "WINDOWS_HIDE_DELAY_MS", "label": "Control hide delay desktop (ms)", "type": "int", "default": 7000, "min": 0, "max": 120000},
                    {"key": "PHONEMODE_WINDOWS_HIDE_DELAY_MS", "label": "Control hide delay phone (ms)", "type": "int", "default": 6000, "min": 0, "max": 120000, "button_text": "Phone"},
                    {"key": "FAST_FORWARD_DISABLED", "label": "Disable speed display and run normal speed", "type": "bool", "default": False},
                    {"key": "FAST_FORWARD_SPEED", "label": "Fast-forward speed", "type": "float", "default": 1.5, "min": 0.1, "max": 8.0, "round": 1},
                ],
            ),
            (
                "Download / Search",
                [
                    {"key": "REMOTE_CACHE_CLEANUP_ON_EXIT", "label": "Delete downloaded subtitles on exit (Jimaku + GitHub)", "type": "bool", "default": False},
                    {"key": "DOWNLOAD_WINDOW", "label": "Prefetch radius (episodes)", "type": "int", "default": 2, "min": 1, "max": 50},
                    {"key": "DOWNLOAD_MAX_WORKERS", "label": "Max parallel downloads", "type": "int", "default": 2, "min": 1, "max": 10},
                    {"key": "DOWNLOAD_PREFETCH_DELAY_MS", "label": "Prefetch start delay (ms)", "type": "int", "default": 1000, "min": 0, "max": 600000},
                    {"key": "DOWNLOAD_THROTTLE_MS", "label": "Delay after each download (ms)", "type": "int", "default": 0, "min": 0, "max": 60000},
                    {"key": "EPISODE_PRELOAD_RADIUS", "label": "Prepared episode radius", "type": "int", "default": 1, "min": 0, "max": 5},
                    {"key": "EPISODE_PRELOAD_THROTTLE_MS", "label": "Delay after preparing episode (ms)", "type": "int", "default": 1000, "min": 0, "max": 60000},
                    {"key": "SUBTITLE_GEOMETRY_CANDIDATE_LINES", "label": "Subtitle lines sampled for window size", "type": "int", "default": 32, "min": 0, "max": 500},
                    {
                        "key": "SEASON_PROVIDER_EARLY_STOP_ENABLED",
                        "label": "Stop after season",
                        "type": "bool",
                        "default": False,
                        "aligned_inline": True,
                        "inline_entry": {
                            "key": "SEASON_PROVIDER_EARLY_STOP_MIN_FOUND_SEASONS",
                            "label": "",
                            "type": "int",
                            "default": 1,
                            "min": 1,
                            "max": 20,
                            "entry_width": 14,
                        },
                    },
                ],
            ),
            (
                "Kanji / Ruby",
                [
                    {"key": "SUBTITLE_AUTO_RUBY", "label": "Add rubies for Kanji/katakana lines", "type": "bool", "default": False},
                    {"key": "ANKI_SPLIT_KANJI_MORAS", "label": "Split all-kanji ruby per kanji", "type": "bool", "default": False},
                    {
                        "key": "HOVER_DEFAULT_RUBY",
                        "label": "Subtitle hover: ruby",
                        "type": "bool",
                        "default": True,
                        "tooltip": "When unticked, rubies are always shown.",
                    },
                    {"key": "HOVER_DEFAULT_DICTIONARY", "label": "Subtitle hover: dictionary", "type": "bool", "default": False},
                    {"key": "HOVER_DEFAULT_TRANSLATION", "label": "Subtitle hover: translation", "type": "bool", "default": False},
                    {"key": "HOVER_DEFAULT_STATUS", "label": "Subtitle hover: Anki/database status", "type": "bool", "default": False},
                    {"key": "HOVER_POPUP_DEFAULT_RUBY", "label": "Popup hover: ruby", "type": "bool", "default": True},
                    {"key": "HOVER_POPUP_DEFAULT_DICTIONARY", "label": "Popup hover: dictionary", "type": "bool", "default": False},
                    {"key": "HOVER_POPUP_DEFAULT_TRANSLATION", "label": "Popup hover: translation", "type": "bool", "default": False},
                    {"key": "HOVER_POPUP_DEFAULT_STATUS", "label": "Popup hover: Anki/database status", "type": "bool", "default": False},
                    {"key": "HOVER_LAYER_DELAY_MS", "label": "Other hover delay (ms)", "type": "int", "default": 500, "min": 0, "max": 10000},
                ],
            ),
        ]
        right = [
            (
                "Subtitle / Popup Style",
                [
                    {"key": "SUBTITLE_FONT", "label": "Subtitle font", "type": "str", "default": "meiryo.ttc"},
                    {"key": "SUBTITLE_FONT_SIZE", "label": "Subtitle font size", "type": "int", "default": 50, "min": 10, "max": 140},
                    {"key": "SUBTITLE_COLOR", "label": "Subtitle color", "type": "str", "default": "white"},
                    {"key": "SUBTITLE_WRAP_LIMIT_PX", "label": "Subtitle wrap limit px", "type": "int", "default": 1500, "min": 0, "max": 5000},
                    {"key": "GLOW_COLOR", "label": "Glow color", "type": "str", "default": "black"},
                    {"key": "GLOW_RADIUS", "label": "Glow radius", "type": "int", "default": 5, "min": 0, "max": 20},
                    {"key": "POPUP_FONT", "label": "Popup font", "type": "str", "default": "Arial"},
                    {"key": "POPUP_FONT_SIZE", "label": "Popup font size", "type": "int", "default": 20, "min": 8, "max": 96},
                    {"key": "POPUP_FONT_COLOR", "label": "Popup font color", "type": "str", "default": "white"},
                    {"key": "POPUP_BG_COLOR", "label": "Popup background color", "type": "str", "default": "black"},
                    {"key": "SUBTITLE_CENTER_SNAP_ENABLED", "label": "Snap subtitle window to screen center", "type": "bool", "default": False},
                    {"key": "SUBTITLE_CENTER_SNAP_THRESHOLD_PX", "label": "Center snap distance (px)", "type": "int", "default": 32, "min": 1, "max": 500},
                ],
            ),
            (
                "Startup Defaults",
                [
                    {"key": "START_EPISODES_AT_DEFAULT_TIME", "label": "Always use default start time", "type": "bool", "default": False},
                    {"key": "DEFAULT_START_TIME", "label": "Start time (s)", "type": "float", "default": 120.0, "min": 0.0, "max": 604800.0},
                    {"key": "EXTRA_OFFSET", "label": "Default offset (s)", "type": "float", "default": 0.0, "min": -600.0, "max": 600.0},
                    {"key": "DEFAULT_SKIP", "label": "Default skip (s)", "type": "float", "default": 1.0, "min": 0.01, "max": 600.0},
                ],
            ),
            (
                "Subtitle Cleaning",
                [
                    {"key": "SUBTITLE_SPEAKER_MODE", "label": "Speaker mode: hide, anime, template", "type": "str", "default": "hide"},
                    {"key": "SUBTITLE_SPEAKER_TEMPLATE", "label": "Speaker template ({name})", "type": "str", "default": "{name}: ", "preserve_whitespace": True},
                    {"key": "SUBTITLE_STRIP_PAREN_NOTES", "label": "Remove sound/action notes in (...) / （...）", "type": "bool", "default": False},
                ],
            ),
            (
                "Extra Functions",
                [
                    {"key": "CONTROL_SHOW_ON_SUBTITLE_HOVER", "label": "Show controls when subtitle is hovered", "type": "bool", "default": True},
                    {"key": "PHONEMODE_SUBTITLE_HANDLE_ENABLED", "label": "Show subtitle drag handle in phone mode", "type": "bool", "default": True},
                    {"key": "SUBTITLE_HOVER_PAUSE_VIDEO", "label": "Pause background video while subtitle hovered", "type": "bool", "default": False},
                ],
            ),
        ]
        right.extend([
            ("AniList", [
                {"key": "ANILIST_SYNC_PROGRESS", "label": "Fortschritt synchronisieren", "type": "bool", "default": True},
            ]),
            ("Untertitel-Synchronisierung", [
                {"key": "ALIGNMENT_MODE_RUNTIME", "label": "Ausrichtung", "type": "str", "default": "captions", "runtime": True,
                 "choices": {"captions": "Website-Untertitel", "audio": "Dialog/Audio"}},
            ]),
        ])
        left.append(('Playback Automation', self._automation_specs()))
        return [left, right]

    def _advanced_anki_columns(self):
        left = [
            (
                "Anki Connection",
                [
                    {"key": "ANKI_ENABLED", "label": "Enable Anki integration", "type": "bool", "default": True, "button_text": "Check Connection"},
                    {"key": "ANKI_AUTO_START", "label": "Start Anki automatically when needed", "type": "bool", "default": False},
                    {"key": "ANKI_START_WITH_APP", "label": "Start Anki with SubtitlePlayer", "type": "bool", "default": False,
                     "inline_entry": {"key": "ANKI_EXECUTABLE_PATH", "label": "", "type": "str", "default": "", "allow_empty": True, "entry_width": 16,
                                      "tooltip": "Anki executable path. Leave empty for automatic detection."},
                     "button_text": "Browse", "button_callback": self._browse_anki_executable},
                    {"key": "ANKI_PREVIEW_BEFORE_ADD", "label": "Preview note before adding", "type": "bool", "default": False},
                    {"key": "ANKI_CONNECT_URL", "label": "AnkiConnect URL", "type": "str", "default": "http://127.0.0.1:8765"},
                    {"key": "ANKI_HTTP_TIMEOUT_SEC", "label": "HTTP timeout (sec)", "type": "float", "default": 4.0, "min": 0.5, "max": 120.0},
                ],
            ),
            (
                "Deck / Model",
                [
                    {"key": "ANKI_DECK", "label": "Main deck", "type": "str", "default": "Japanese"},
                    {"key": "ANKI_READING_DECK", "label": "Reading deck", "type": "str", "default": "Japanese::Reading"},
                    {"key": "ANKI_REVERSE_DECK", "label": "Reverse deck", "type": "str", "default": "Japanese::DE -> JA"},
                    {"key": "ANKI_MODEL", "label": "Note type", "type": "str", "default": "Standard (und umgekehrte Karte) Japanese"},
                ],
            ),
            (
                "Tags",
                [
                    {"key": "ANKI_TAGS", "label": "Custom tags", "type": "str", "default": "", "allow_empty": True},
                    {"key": "ANKI_TAG_SURU_VERBS", "label": "Add する-Verb marker tag", "type": "bool", "default": True},
                    {"key": "ANKI_TAG_I_ADJECTIVES", "label": "Add い-Adj marker tag", "type": "bool", "default": True},
                    {"key": "ANKI_TAG_NA_ADJECTIVES", "label": "Add な-Adj marker tag", "type": "bool", "default": True},
                ],
            ),
        ]
        right = [
            (
                "Browser Recording",
                [
                    {"key": "CAPTURE_BACKEND", "label": "Recorder", "type": "str", "default": "native", "width": 36,
                     "choices": {"native": "Native", "asbplayer": "asbplayer"}},
                    {"hidden": True, "key": "ASBPLAYER_CAPTURE_HOTKEY", "label": "asbplayer capture shortcut", "type": "str", "default": "ctrl+shift+y", "width": 36},
                    {"hidden": True, "key": "ASBPLAYER_TARGET_TITLE", "label": "asbplayer window title", "type": "str", "default": "ABSPlayer, Google Chrome, Chrome", "width": 36},
                    {"hidden": True, "key": "ASBPLAYER_CAPTURE_DELAY_MS", "label": "asbplayer wait after card creation (ms)", "type": "int", "default": 0, "min": 0, "max": 60000},
                    {"hidden": True, "key": "ASBPLAYER_MEDIA_POLL_MS", "label": "asbplayer media check interval (ms)", "type": "int", "default": 1500, "min": 250, "max": 10000},
                    {"key": "POST_CAPTURE_PLAYBACK", "label": "Post mining playback state — Capture", "type": "str", "default": "play", "width": 25,
                     "choices": {"restore": "Keep previous state", "play": "Always play", "paused": "Always pause"},
                     "tooltip": "Applied at the recording boundary. Play continues while Anki finishes in the background. Add only stays paused."},
                    {"key": "POST_CAPTURE_ONLY_PLAYBACK", "label": "Post mining playback state — Capture-only", "type": "str", "default": "play", "width": 25,
                     "choices": {"restore": "Keep previous state", "play": "Always play", "paused": "Always pause"}},
                    {"key": "CAPTURE_SCREENSHOT_POSITION", "label": "Screenshot position (ms or fraction)", "type": "str", "default": "500 ms",
                     "tooltip": "500 ms after subtitle start, or 1/2 at its midpoint, or 1/3 after its first third. Audio padding is excluded. Clamped to the recorded clip."},
                    {"key": "AUDIO_PADDING", "label": "Audio padding after subtitle (ms)", "type": "float", "default": 100, "min": 0, "max": 10000},
                    {"key": "CAPTURE_PADDING_BEFORE_MS", "label": "Audio padding before subtitle (ms)", "type": "float", "default": 200, "min": 0, "max": 10000},
                    {"key": "CAPTURE_SENTENCE_MAX_GAP_SEC", "label": "Auto sentence: maximum subtitle gap (s)", "type": "float", "default": 1.5, "min": 0, "max": 10,
                     "tooltip": "Automatic sentence grouping stops when the gap from one subtitle's end to the next start exceeds this value. Explicit segment recording keys keep their requested range. Subtitle timing is used, not audio silence detection."},
                ],
            ),
            (
                "Language",
                [
                    {"key": "ANKI_WORD_TARGET_LANG", "label": "Word target language", "type": "str", "default": "de"},
                    {"key": "ANKI_SENTENCE_TARGET_LANG", "label": "Sentence target language", "type": "str", "default": "de"},
                ],
            ),
            (
                "Anki Fields",
                [
                    {"key": "ANKI_FIELD_ADD_RUBIES_FRONT", "label": "Add rubies front field", "type": "str", "default": "AddRubiesToFront"},
                    {"key": "ANKI_FIELD_FRONT", "label": "Front field", "type": "str", "default": "Front"},
                    {"key": "ANKI_FIELD_BACK", "label": "Back field", "type": "str", "default": "Back"},
                    {"key": "ANKI_FIELD_SENTENCE_JA", "label": "Sentence JA field", "type": "str", "default": "SentenceJA"},
                    {"key": "ANKI_FIELD_SENTENCE_DE", "label": "Sentence translation field", "type": "str", "default": "SentenceDE"},
                    {"key": "ANKI_FIELD_SOUND", "label": "Sound field", "type": "str", "default": "Sound"},
                    {"key": "ANKI_FIELD_IMAGE", "label": "Image field", "type": "str", "default": "Image"},
                    {"key": "ANKI_FIELD_ADD_RUBIES_SENTENCE_JA", "label": "Add rubies sentence field", "type": "str", "default": "AddRubiesToSentenceJA"},
                    {"key": "ANKI_FIELD_DEFINITION", "label": "Definition field", "type": "str", "default": "Definition"},
                ],
            ),
        ]
        sections = dict(left + right)
        recording = sections["Browser Recording"]
        # Keep padding in reading order after the two playback policies.
        before = next(spec for spec in recording if spec["key"] == "CAPTURE_PADDING_BEFORE_MS")
        recording.remove(before)
        screenshot = next(spec for spec in recording if spec["key"] == "CAPTURE_SCREENSHOT_POSITION")
        recording.remove(screenshot)
        recording.append(screenshot)
        recording.insert(next(i for i, spec in enumerate(recording) if spec["key"] == "AUDIO_PADDING"), before)
        return [[(name, sections[name]) for name in ("Anki Connection", "Deck / Model", "Tags")],
                [(name, sections[name]) for name in ("Language", "Browser Recording", "Anki Fields")]]

    def _refresh_recorder_widgets(self):
        var = getattr(self, "_advanced_vars", {}).get("CAPTURE_BACKEND")
        native = var is None or var.get() in ("native", "Native", "")
        gear = getattr(self, "_asb_settings_gear", None)
        if gear is not None and gear.winfo_exists():
            gear.grid_remove() if native else gear.grid()
        for widget in getattr(self, "_native_padding_widgets", []):
            if widget.winfo_exists():
                widget.configure(state="normal" if native else "disabled")

    def _open_asb_settings(self):
        dialog = tk.Toplevel(self.advanced_window)
        dialog.withdraw()
        dialog.title("asbplayer recording settings")
        dialog.transient(self.advanced_window)
        draft = {}
        for row, key in enumerate(("ASBPLAYER_CAPTURE_HOTKEY", "ASBPLAYER_TARGET_TITLE", "ASBPLAYER_CAPTURE_DELAY_MS", "ASBPLAYER_MEDIA_POLL_MS")):
            spec = self._advanced_meta[key]
            tk.Label(dialog, text=spec["label"], anchor="w").grid(row=row, column=0, sticky="w", padx=10, pady=6)
            draft[key] = tk.StringVar(dialog, value=self._advanced_vars[key].get())
            tk.Entry(dialog, textvariable=draft[key], width=40).grid(row=row, column=1, sticky="ew", padx=10, pady=6)
        status = tk.StringVar(dialog)
        tk.Label(dialog, textvariable=status, fg="red").grid(row=4, column=0, columnspan=2)
        def accept():
            for key in ("ASBPLAYER_CAPTURE_DELAY_MS", "ASBPLAYER_MEDIA_POLL_MS"):
                spec = self._advanced_meta[key]
                try:
                    value = int(draft[key].get())
                    if not spec["min"] <= value <= spec["max"]:
                        raise ValueError()
                except ValueError:
                    status.set(f"{spec['label']}: {spec['min']} - {spec['max']}")
                    return
            for key, var in draft.items():
                self._advanced_vars[key].set(var.get())
            dialog.destroy()
        buttons = tk.Frame(dialog)
        buttons.grid(row=5, column=0, columnspan=2, sticky="e", padx=10, pady=10)
        ttk.Button(buttons, text="Cancel", command=dialog.destroy).pack(side="right", padx=4)
        ttk.Button(buttons, text="OK", command=accept).pack(side="right")
        dialog.update_idletasks()
        parent = self.advanced_window
        px, py = parent.winfo_rootx(), parent.winfo_rooty()
        monitors = get_monitor_rects(self.root) or [(px, py, parent.winfo_width(), parent.winfo_height())]
        cx, cy = px + parent.winfo_width()//2, py + parent.winfo_height()//2
        mx, my, mw, mh = next((m for m in monitors if m[0] <= cx < m[0]+m[2] and m[1] <= cy < m[1]+m[3]), monitors[0])
        dialog.geometry(f"+{mx+(mw-dialog.winfo_reqwidth())//2}+{my+(mh-dialog.winfo_reqheight())//2}")
        dialog.deiconify()
        self._set_modal_input_active(True)
        try:
            dialog.wait_window()
        finally:
            self._set_modal_input_active(False)

    def _browse_anki_executable(self) -> None:
        var = self._advanced_vars.get("ANKI_EXECUTABLE_PATH")
        current = str(var.get() or "").strip() if var is not None else ""
        initial_dir = os.path.dirname(os.path.expandvars(os.path.expanduser(current))) if current else ""
        if not initial_dir or not os.path.isdir(initial_dir):
            initial_dir = os.environ.get("LOCALAPPDATA") or os.environ.get("ProgramFiles") or os.getcwd()
        self._set_modal_input_active(True)
        try:
            path = filedialog.askopenfilename(
                title="Select Anki executable",
                initialdir=initial_dir,
                filetypes=[("Anki executable", "anki.exe"), ("Executable files", "*.exe"), ("All files", "*.*")],
                parent=getattr(self, "advanced_window", None),
            )
        finally:
            self._set_modal_input_active(False)
        if path and var is not None:
            var.set(os.path.normpath(path))

    def _build_general_actions(self, general_tab: tk.Frame) -> None:
        # Actions section is now integrated with PHONEMODE_WINDOWS_HIDE_DELAY_MS as a button
        # This method now only exists for compatibility but doesn't create the Actions button
        pass

    def _build_opening_settings(self, content):
        tab_id = str(self._advanced_notebook.tabs()[0])
        keys = ('INTRO_OPENING_INTERVALS', 'INTRO_MAL_IDS', 'INTRO_FIXED_SERIES_ENABLED', 'INTRO_SKIP_TARGETS')
        self._build_advanced_section(content, 'Opening data', [dict(key=key, label=key,
            type='json', default={}, hidden=True) for key in keys], tab_id)
        # Keep compatibility state for existing profiles without exposing
        # technical identifiers or per-episode recording work in the normal UI.
        self._opening_status = tk.StringVar(value='')
        self._opening_fields = {key: tk.StringVar(value='') for key in ('mal', 'start', 'end')}
        self._opening_fixed = tk.BooleanVar(value=False)

    def _opening_context(self):
        callback = getattr(self.settings_ui, '_on_intro_target', None)
        details = callback('details') if callable(callback) else None
        return details if isinstance(details, dict) else None

    def _refresh_opening_settings(self):
        if not hasattr(self, '_opening_fields'):
            return
        details = self._opening_context()
        self._opening_edit_context = details
        if not details:
            self._opening_status.set('Connect a browser video with episode information first.')
            return
        maps = {key: json.loads(self._advanced_vars[key].get() or '{}') for key in
                ('INTRO_OPENING_INTERVALS', 'INTRO_MAL_IDS', 'INTRO_FIXED_SERIES_ENABLED', 'INTRO_SKIP_TARGETS')}
        saved = maps['INTRO_OPENING_INTERVALS'].get(details['key']) or {}
        self._opening_fields['mal'].set(str(maps['INTRO_MAL_IDS'].get(details['series']) or ''))
        for key in ('start', 'end'):
            self._opening_fields[key].set(str(saved.get(key, '')))
        self._opening_fixed.set(bool(maps['INTRO_FIXED_SERIES_ENABLED'].get(details['series'])))
        self._opening_fields_baseline = tuple(var.get() for var in self._opening_fields.values()) + (self._opening_fixed.get(),)
        legacy = maps['INTRO_SKIP_TARGETS'].get(details['series'])
        self._opening_status.set(f"{details['series']} · episode {details['episode']} · {details['duration']:.3f} s" +
                                 (f' · legacy target {legacy} s' if legacy else ''))

    def _edit_opening_settings(self, action):
        details = self._opening_context()
        if not details or details.get('key') != (getattr(self, '_opening_edit_context', None) or {}).get('key'):
            self._refresh_opening_settings()
            self._opening_status.set('Episode changed. Review its values before saving.')
            return
        if action in {'start', 'end'}:
            self._opening_fields[action].set(f"{details['time']:.3f}")
            return
        try:
            from model.opening_times import validate_opening
            fields = {key: value.get().strip() for key, value in self._opening_fields.items()}
            if fields['mal'] and (not fields['mal'].isdigit() or int(fields['mal']) <= 0):
                raise ValueError('MAL ID must be a positive integer.')
            saved = json.loads(self._advanced_vars['INTRO_OPENING_INTERVALS'].get() or '{}')
            if action == 'clear':
                saved.pop(details['key'], None)
                self._opening_fields['start'].set('')
                self._opening_fields['end'].set('')
            elif fields['start'] or fields['end']:
                interval = validate_opening(fields['start'], fields['end'], details['duration'], details['duration'])
                if not interval:
                    raise ValueError('Enter opening start < end within this video, in seconds.')
                saved[details['key']] = dict(start=interval[0], end=interval[1], duration=details['duration'])
            mal = json.loads(self._advanced_vars['INTRO_MAL_IDS'].get() or '{}')
            mal.pop(details['series'], None)
            if fields['mal']:
                mal[details['series']] = int(fields['mal'])
            fixed = json.loads(self._advanced_vars['INTRO_FIXED_SERIES_ENABLED'].get() or '{}')
            fixed[details['series']] = self._opening_fixed.get()
            for key, value in (('INTRO_OPENING_INTERVALS', saved), ('INTRO_MAL_IDS', mal), ('INTRO_FIXED_SERIES_ENABLED', fixed)):
                self._advanced_vars[key].set(json.dumps(value))
            self._apply_advanced_settings(persist=True)
            self._refresh_opening_settings()
        except ValueError as exc:
            self._opening_status.set(str(exc))

    def _collect_opening_settings(self, values, errors):
        fields = getattr(self, '_opening_fields', {})
        if not fields or not getattr(self, '_opening_edit_context', None):
            return
        current = tuple(var.get() for var in fields.values()) + (self._opening_fixed.get(),)
        if current == getattr(self, '_opening_fields_baseline', current):
            return
        details = self._opening_context()
        if not details or details['key'] != self._opening_edit_context['key']:
            errors.append('Opening data: episode changed; refresh and review the values.')
            return
        from model.opening_times import validate_opening
        mal, start, end = (fields[key].get().strip() for key in ('mal', 'start', 'end'))
        if mal and (not mal.isdigit() or int(mal) <= 0):
            errors.append('Opening data: MAL ID must be a positive integer.')
            return
        if start or end:
            interval = validate_opening(start, end, details['duration'], details['duration'])
            if not interval:
                errors.append('Opening data: enter opening start < end within this video, in seconds.')
                return
            values['INTRO_OPENING_INTERVALS'][details['key']] = dict(start=interval[0], end=interval[1], duration=details['duration'])
        else:
            values['INTRO_OPENING_INTERVALS'].pop(details['key'], None)
        values['INTRO_MAL_IDS'].pop(details['series'], None)
        if mal:
            values['INTRO_MAL_IDS'][details['series']] = int(mal)
        values['INTRO_FIXED_SERIES_ENABLED'][details['series']] = self._opening_fixed.get()

    def _remember_anki_check_defaults(self, btn: tk.Button) -> None:
        if btn is None:
            return
        if hasattr(self, "_anki_check_defaults"):
            return
        try:
            self._anki_check_defaults = {
                "bg": btn.cget("bg"),
                "fg": btn.cget("fg"),
                "activebackground": btn.cget("activebackground"),
                "activeforeground": btn.cget("activeforeground"),
            }
        except Exception as e:
            logger.debug("Failed to remember Anki check button defaults: %s", e, exc_info=True)
            self._anki_check_defaults = None

    def _set_anki_check_button_state(self, connected):
        btn = getattr(self, "_anki_check_btn", None)
        if btn is None:
            return
        if connected is True:
            btn.configure(bg="#2f8f4e", fg="white", activebackground="#2f8f4e", activeforeground="white")
            return
        if connected is False:
            btn.configure(bg="#b33939", fg="white", activebackground="#b33939", activeforeground="white")
            return
        defaults = getattr(self, "_anki_check_defaults", None)
        if not defaults:
            return
        btn.configure(
            bg=defaults.get("bg"),
            fg=defaults.get("fg"),
            activebackground=defaults.get("activebackground"),
            activeforeground=defaults.get("activeforeground"),
        )

    def _handle_anki_check(self) -> None:
        btn = getattr(self, "_anki_check_btn", None)
        if btn is not None:
            btn.configure(state=tk.DISABLED, text="Checking...")

        def worker():
            connected = False
            try:
                connected = bool(self._on_anki_check())
            except Exception as e:
                logger.debug("Anki connection worker failed: %s", e, exc_info=True)
                connected = False

            def _finish():
                target = getattr(self, "_anki_check_btn", None)
                if target is None or not target.winfo_exists():
                    return
                target.configure(state=tk.NORMAL, text="Check Connection")
                self._set_anki_check_button_state(connected)
                if hasattr(self, "_advanced_status_var"):
                    self._advanced_status_var.set(
                        "AnkiConnect reachable." if connected else "AnkiConnect not reachable."
                    )
            dispatch_to_tk(self.root, _finish)

        threading.Thread(target=worker, daemon=True).start()

    def _advanced_shortcut_columns(self):
        left = [
            (
                "Mode 1 (Arrows)",
                [
                    {"key": "SHORTCUT_TOGGLE_PLAY", "label": "Play/Pause", "type": "str", "default": "space", "allow_empty": True},
                    {"key": "SHORTCUT_GO_BACK", "label": "Back (seconds)", "type": "str", "default": "left", "allow_empty": True},
                    {"key": "SHORTCUT_GO_FORWARD", "label": "Forward (seconds)", "type": "str", "default": "right", "allow_empty": True},
                    {"key": "SHORTCUT_SUBTITLE_BACK", "label": "Back (subtitle segment)", "type": "str", "default": "shift+left", "allow_empty": True},
                    {"key": "SHORTCUT_SUBTITLE_FORWARD", "label": "Forward (subtitle segment)", "type": "str", "default": "shift+right", "allow_empty": True},
                ],
            ),
            (
                "Mode 2 (Numpad)",
                [
                    {"key": "SHORTCUT_MODE2_TOGGLE_PLAY", "label": "Play/Pause", "type": "str", "default": "numpad0", "allow_empty": True},
                    {"key": "SHORTCUT_MODE2_GO_BACK", "label": "Back (seconds)", "type": "str", "default": "4", "allow_empty": True},
                    {"key": "SHORTCUT_MODE2_GO_FORWARD", "label": "Forward (seconds)", "type": "str", "default": "6", "allow_empty": True},
                    {"key": "SHORTCUT_MODE2_SUBTITLE_BACK", "label": "Back (subtitle segment)", "type": "str", "default": "alt+4", "allow_empty": True},
                    {"key": "SHORTCUT_MODE2_SUBTITLE_FORWARD", "label": "Forward (subtitle segment)", "type": "str", "default": "alt+6", "allow_empty": True},
                ],
            ),
            (
                "Keyboard marking",
                [
                    {"key": "SHORTCUT_MARK_TOGGLE", "label": "Toggle marking", "type": "str", "default": "m, alt+space", "allow_empty": True},
                    {"key": "SHORTCUT_MARK_LEFT", "label": "Move left", "type": "str", "default": "left", "allow_empty": True},
                    {"key": "SHORTCUT_MARK_RIGHT", "label": "Move right", "type": "str", "default": "right", "allow_empty": True},
                    {"key": "SHORTCUT_MARK_UP", "label": "Move up a line", "type": "str", "default": "up", "allow_empty": True},
                    {"key": "SHORTCUT_MARK_DOWN", "label": "Move down a line", "type": "str", "default": "down", "allow_empty": True},
                    {"key": "SHORTCUT_MARK_SPACE", "label": "Add or remove word", "type": "str", "default": "space", "allow_empty": True},
                    {"key": "SHORTCUT_MARK_EXIT", "label": "Exit marking", "type": "str", "default": "esc", "allow_empty": True},
                    {"key": "SHORTCUT_MARK_DICTIONARY", "label": "Toggle dictionary", "type": "str", "default": "d", "allow_empty": True},
                    {"key": "SHORTCUT_MARK_TRANSLATION", "label": "Toggle translation", "type": "str", "default": "t", "allow_empty": True},
                ],
            ),
            (
                "Other shortcuts",
                [
                    {"key": "SHORTCUT_BRING_TO_FRONT", "label": "Bring app to front", "type": "str", "default": "alt+x", "allow_empty": True},
                    {"key": "SHORTCUT_EPISODE_INC", "label": "Episode +", "type": "str", "default": "alt+c", "allow_empty": True},
                    {"key": "SHORTCUT_EPISODE_DEC", "label": "Episode -", "type": "str", "default": "alt+y", "allow_empty": True},
                    {"key": "SHORTCUT_TOGGLE_SUBTITLES", "label": "Show/Hide subtitles", "type": "str", "default": "s", "allow_empty": True},
                    {"key": "SHORTCUT_JUMP_SUB_END", "label": "Jump to subtitle end / capture", "type": "str", "default": "ctrl+shift+y", "allow_empty": True},
                    {"key": "SHORTCUT_FAST_FORWARD_SPEED_UP", "label": "Fast-forward speed up", "type": "str", "default": "shift+.", "allow_empty": True},
                    {"key": "SHORTCUT_FAST_FORWARD_SPEED_DOWN", "label": "Fast-forward speed down", "type": "str", "default": "shift+comma", "allow_empty": True},
                    {"key": "SHORTCUT_TOGGLE_DEBUGGING", "label": "Toggle debugging", "type": "str", "default": "ctrl+shift+d", "allow_empty": True},
                    {"key": "SHORTCUT_TOGGLE_VOICE", "label": "Start/stop voice listening", "type": "str", "default": "shift+l", "allow_empty": True},
                ],
            ),
            (
                "Popup Functions",
                [
                    {"key": "SHORTCUT_POPUP_DEEPL_TRANSLATE", "label": "DeepL selection translation", "type": "str", "default": "t", "allow_empty": True},
                    {"key": "SHORTCUT_POPUP_GOOGLE_TRANSLATE", "label": "Google selection translation", "type": "str", "default": "g", "allow_empty": True},
                ],
            ),
            (
                "Subtitle Hover Add",
                [
                    {"key": "SHORTCUT_POPUP_ADD_ANKI", "label": "Add hovered word to Anki", "type": "str", "default": "a", "allow_empty": True},
                    {"key": "SHORTCUT_POPUP_ADD_ANKI_CAPTURE", "label": "Add hovered word + capture", "type": "str", "default": "v", "allow_empty": True},
                    {"key": "SHORTCUT_CAPTURE_ONLY", "label": "Capture media for last SubtitlePlayer card", "type": "str", "default": "z, shift+v", "allow_empty": True},
                ],
            ),
        ]
        right = [
            (
                "Hover Hotkeys",
                [
                    {
                        "key": "HOVER_DICTIONARY_ENABLED",
                        "label": "Enable dictionary",
                        "inline_label_width": 30,
                        "type": "bool",
                        "default": False,
                        "inline_entry": {
                            "key": "HOVER_DICTIONARY_HOTKEY",
                            "label": "",
                            "type": "str",
                            "default": "shift",
                            "allow_empty": True,
                            "width": 14,
                        },
                    },
                    {
                        "key": "HOVER_STATUS_ENABLED",
                        "label": "Enable Anki/database status",
                        "inline_label_width": 30,
                        "type": "bool",
                        "default": True,
                        "inline_entry": {
                            "key": "HOVER_STATUS_HOTKEY",
                            "label": "",
                            "type": "str",
                            "default": "ctrl",
                            "allow_empty": True,
                            "width": 14,
                        },
                    },
                    {
                        "key": "HOVER_TRANSLATION_ENABLED",
                        "label": "Enable translation",
                        "inline_label_width": 30,
                        "type": "bool",
                        "default": True,
                        "inline_entry": {
                            "key": "HOVER_TRANSLATION_HOTKEY",
                            "label": "",
                            "type": "str",
                            "default": "alt",
                            "allow_empty": True,
                            "width": 14,
                        },
                    },
                ],
            ),
            (
                "Disable Hotkeys",
                [
                    {"key": "SHORTCUTS_DISABLED", "label": "Disable all hotkeys", "type": "bool", "default": False},
                    {"key": "DISABLE_SPACE_HOTKEY", "label": "Disable space play/pause", "type": "bool", "default": False},
                    {"key": "DISABLE_HOTKEY_TOGGLE_PLAY", "label": "Disable play/pause hotkey", "type": "bool", "default": False},
                    {"key": "DISABLE_HOTKEY_GO_BACK", "label": "Disable back hotkey", "type": "bool", "default": False},
                    {"key": "DISABLE_HOTKEY_GO_FORWARD", "label": "Disable forward hotkey", "type": "bool", "default": False},
                    {"key": "DISABLE_HOTKEY_SUBTITLE_BACK", "label": "Disable subtitle-back hotkey", "type": "bool", "default": False},
                    {"key": "DISABLE_HOTKEY_SUBTITLE_FORWARD", "label": "Disable subtitle-forward hotkey", "type": "bool", "default": False},
                    {"key": "DISABLE_HOTKEY_JUMP_SUB_END", "label": "Disable jump-sub-end hotkey", "type": "bool", "default": False},
                    {"key": "DISABLE_HOTKEY_FAST_FORWARD_SPEED_UP", "label": "Disable speed-up hotkey", "type": "bool", "default": False},
                    {"key": "DISABLE_HOTKEY_FAST_FORWARD_SPEED_DOWN", "label": "Disable speed-down hotkey", "type": "bool", "default": False},
                    {"key": "DISABLE_HOTKEY_TOGGLE_SUBTITLES", "label": "Disable subtitle-toggle hotkeys", "type": "bool", "default": False},
                    {"key": "DISABLE_HOTKEY_POPUP_ADD_ANKI_CAPTURE", "label": "Disable add+capture hotkey", "type": "bool", "default": False},
                    {"key": "DISABLE_HOTKEY_CAPTURE_ONLY", "label": "Disable capture-only hotkey", "type": "bool", "default": False},
                ],
            ),
            (
                "Post-Add Capture",
                [
                    {"key": "POST_ADD_CAPTURE_TARGET_TITLE", "label": "Target window title contains", "type": "str", "default": "ABSPlayer, Google Chrome, Chrome", "allow_empty": True, "width": 28},
                    {"key": "POST_ADD_CAPTURE_EXTERNAL_HOTKEY", "label": "External capture hotkey", "type": "str", "default": "ctrl+shift+y", "allow_empty": True, "width": 16},
                    {
                        "key": "POST_ADD_CAPTURE_DELAY_MS",
                        "label": "External capture delay",
                        "type": "str",
                        "default": "",
                        "allow_empty": True,
                        "width": 16,
                        "tooltip": "Leave blank to capture after the Anki add finishes. Use a negative value such as -500 to start capture 500 ms earlier.",
                    },
                    {"key": "POST_ADD_CAPTURE_MEDIA_COPY_DELAY_MS", "label": "Media copy check interval (ms)", "type": "int", "default": 1500, "min": 250, "max": 60000, "width": 16},
                    {
                        "key": "POST_ADD_CAPTURE_RESUME_PLAYBACK",
                        "label": "Resume playback after add+capture",
                        "type": "bool",
                        "default": False,
                        "tooltip": "After Sound and Image appear in the captured Anki note, jump to the subtitle end and then resume the external video and SubtitlePlayer together.",
                    },
                    {
                        "key": "CAPTURE_ONLY_RESUME_PLAYBACK",
                        "label": "Resume playback after capture-only",
                        "type": "bool",
                        "default": False,
                        "tooltip": "After capture-only writes Sound and Image to Anki, jump to the subtitle end and then resume the external video and SubtitlePlayer together.",
                    },
                    {
                        "key": "POST_ADD_CAPTURE_MOVE_MOUSE_TO_BOTTOM",
                        "label": "Move mouse to screen bottom",
                        "type": "bool",
                        "default": False,
                        "tooltip": "After add+capture accepts a popup selection, keep the horizontal position and move the mouse to the bottom edge of its current monitor.",
                    },
                ],
            ),
        ]
        hover_add = next(section for section in left if section[0] == 'Subtitle Hover Add')
        left.remove(hover_add)
        right.insert(1, hover_add)
        return [left, right]

    @staticmethod
    def _automation_specs():
        return [
            dict(key='AUTO_NEXT_EPISODE', label='Automatically play the next website episode', type='bool', default=False),
            dict(key='AUTO_SKIP_INTRO', label='Automatically skip confirmed openings', type='bool', default=False,
                 tooltip='Uses an actual website Skip Intro control or a confirmed opening interval for this episode and edition.'),
        ]

    @staticmethod
    def _coerce_bool(value) -> bool:
        if isinstance(value, bool):
            return value
        if value is None:
            return False
        text = str(value).strip().lower()
        return text in ("1", "true", "yes", "on")
    
    # @staticmethod
    # def _coerce_int(value, default: int = 0, min_v=None, max_v=None) -> int:
    #     try:
    #         num = int(float(str(value).strip().replace(",", ".")))
    #     except Exception as e:
    #         print("coerce int", e)
    #         num = int(default)
    #     if min_v is not None and num < int(min_v):
    #         num = int(min_v)
    #     if max_v is not None and num > int(max_v):
    #         num = int(max_v)
    #     return int(num)

    @staticmethod
    def _coerce_int(value, default: int = 0, min_v=None, max_v=None) -> int:
        text = str(value).strip().replace(",", ".")
        if not text:
            num = int(default)
        else:
            try:
                num = int(float(text))
            except Exception:
                logger.debug("coerce_int failed: %r", value, stack_info=True)
                num = int(default)

        if min_v is not None and num < int(min_v):
            num = int(min_v)
        if max_v is not None and num > int(max_v):
            num = int(max_v)
        return int(num)



    def _sync_performance_tab_visibility(self) -> None:
        notebook = getattr(self, "_advanced_notebook", None)
        if notebook is None:
            return
        try:
            if not notebook.winfo_exists():
                return
        except Exception:
            return

        if bool(self.config.get("DEBUGGING") or False):
            self._add_performance_tab()
        else:
            self._remove_performance_tab()

        self._refresh_advanced_scroll_regions()

    def _add_performance_tab(self) -> None:
        notebook = getattr(self, "_advanced_notebook", None)
        if notebook is None:
            return
        existing = getattr(self, "_performance_tab", None)
        try:
            if existing is not None and existing.winfo_exists():
                return
        except Exception:
            pass

        performance_tab = tk.Frame(notebook)
        self._performance_tab = performance_tab
        notebook.add(performance_tab, text="Performance")
        self._remember_advanced_tab_labels()
        self._build_performance_tab(performance_tab)

    def _remove_performance_tab(self) -> None:
        notebook = getattr(self, "_advanced_notebook", None)
        performance_tab = getattr(self, "_performance_tab", None)
        if notebook is None or performance_tab is None:
            self._performance_text = None
            self._performance_tab = None
            return

        tab_id = str(performance_tab)
        try:
            if notebook.select() == tab_id:
                tabs = [tab for tab in notebook.tabs() if tab != tab_id]
                if tabs:
                    notebook.select(tabs[0])
            notebook.forget(performance_tab)
        except Exception as e:
            logger.debug("Failed to remove Performance tab: %s", e, exc_info=True)
        try:
            performance_tab.destroy()
        except Exception:
            pass
        try:
            self._advanced_tab_original_text.pop(tab_id, None)
        except Exception:
            pass
        self._performance_tab = None
        self._performance_text = None

    def _build_performance_tab(self, performance_tab: tk.Frame) -> None:
        content = tk.Frame(performance_tab, padx=10, pady=10)
        content.pack(fill="both", expand=True)

        actions = tk.Frame(content)
        actions.pack(fill="x", pady=(0, 8))
        tk.Button(actions, text="Refresh", command=self._refresh_performance_text).pack(side="left")
        tk.Button(actions, text="Reset", command=self._reset_performance_stats).pack(side="left", padx=(6, 0))
        tk.Button(actions, text="Copy", command=self._copy_performance_text).pack(side="left", padx=(6, 0))

        text = tk.Text(content, width=78, height=18, wrap="none", font=("Consolas", 9))
        text.pack(fill="both", expand=True)
        self._performance_text = text
        self._refresh_performance_text()

    def _refresh_performance_text(self) -> None:
        text = getattr(self, "_performance_text", None)
        if text is None:
            return
        try:
            snapshot = str(self._on_performance_snapshot() or "")
        except Exception as e:
            logger.debug("Failed to read performance snapshot: %s", e, exc_info=True)
            snapshot = f"Failed to read performance snapshot: {e}"
        try:
            text.configure(state="normal")
            text.delete("1.0", tk.END)
            text.insert("1.0", snapshot)
            text.configure(state="disabled")
        except Exception as e:
            logger.debug("Failed to refresh performance text: %s", e, exc_info=True)

    def _reset_performance_stats(self) -> None:
        try:
            self._on_performance_reset()
        except Exception as e:
            logger.debug("Failed to reset performance stats: %s", e, exc_info=True)
        self._refresh_performance_text()

    def _copy_performance_text(self) -> None:
        text = getattr(self, "_performance_text", None)
        if text is None:
            return
        try:
            snapshot = text.get("1.0", "end-1c")
            self.root.clipboard_clear()
            self.root.clipboard_append(snapshot)
        except Exception as e:
            logger.debug("Failed to copy performance snapshot: %s", e, exc_info=True)




















    def _load_advanced_values_into_vars(self):
        values_started = time.perf_counter()
        if not hasattr(self, "_advanced_vars") or not hasattr(self, "_advanced_meta"):
            return
        for key, spec in self._advanced_meta.items():
            if key not in self._advanced_vars:
                continue
            cfg_val = self.config.get(key)
            if key == "ALIGNMENT_MODE_RUNTIME":
                cfg_val = self.alignment_mode_var.get()
            if cfg_val is None:
                cfg_val = spec.get("default")
            var = self._advanced_vars[key]
            if spec["type"] == "json":
                var.set(json.dumps(cfg_val or {}))
            elif spec["type"] == "bool":
                var.set(self._coerce_bool(cfg_val))
            elif spec["type"] == "int":
                try:
                    val = int(float(str(cfg_val)))
                except Exception as e:
                    logger.debug("Invalid advanced int value for %s: %s", key, e, exc_info=True)
                    val = int(spec.get("default", 0))
                var.set(str(val))
            elif spec["type"] == "float":
                try:
                    val = float(str(cfg_val).replace(",", "."))
                except Exception as e:
                    logger.debug("Invalid advanced float value for %s: %s", key, e, exc_info=True)
                    val = float(spec.get("default", 0.0))
                var.set(self._format_number(val))
            else:
                if isinstance(cfg_val, list):
                    if bool(spec.get("preserve_whitespace", False)):
                        text = ", ".join(str(v) for v in cfg_val if str(v))
                    else:
                        text = ", ".join(str(v).strip() for v in cfg_val if str(v).strip())
                else:
                    text = str(cfg_val) if bool(spec.get("preserve_whitespace", False)) and cfg_val is not None else (
                        str(cfg_val).strip() if cfg_val is not None else ""
                    )
                allow_empty = bool(spec.get("allow_empty", False))
                if (not text) and ((cfg_val is None) or (not allow_empty)):
                    text = str(spec.get("default", ""))
                var.set(spec.get("choices", {}).get(text, text))
        self._sync_advanced_startup_vars_from_runtime()
        self._sync_input_mode_runtime_flags()
        self._refresh_input_mode_button()
        if hasattr(self, "_advanced_status_var"):
            self._advanced_status_var.set("Loaded values from config.")
        self._refresh_phone_toggle_button()
        self._refresh_recorder_widgets()
        self._schedule_advanced_layout()
        annotation_tab = getattr(self, "_annotation_tab_ui", None)
        if annotation_tab is not None:
            try:
                annotation_tab.load_style_vars()
                annotation_tab.refresh_sync_status_labels()
            except Exception:
                logger.debug("Failed to refresh annotation tab after config load", exc_info=True)
        voice_tab = getattr(self, "_voice_tab_ui", None)
        if voice_tab is not None:
            try:
                voice_tab.load_values()
            except Exception:
                logger.debug("Failed to refresh Voice tab after config load", exc_info=True)
        self._refresh_opening_settings()
        self._remember_advanced_settings_baseline()
        from model.control_actions import binding_conflicts
        baseline = self._collect_advanced_values() or {}
        self._control_binding_conflicts_baseline = binding_conflicts(baseline.get('values', {}))
        logger.debug('Advanced Settings model values: %.1f ms', (time.perf_counter() - values_started) * 1000)

    def _remember_advanced_settings_baseline(self):
        collected = self._collect_advanced_values()
        if collected and "values" in collected:
            self._advanced_settings_baseline = dict(collected["values"])
        mode = self._advanced_vars.get("ALIGNMENT_MODE_RUNTIME")
        self._advanced_mode_baseline = mode.get() if mode is not None else None

    def _collect_advanced_values(self):
        if not hasattr(self, "_advanced_vars") or not hasattr(self, "_advanced_meta"):
            return None
        values = {}
        errors = []
        for key, spec in self._advanced_meta.items():
            if spec.get("runtime"):
                continue
            var = self._advanced_vars.get(key)
            if var is None:
                continue
            if spec['type'] == 'json':
                try:
                    parsed = json.loads(var.get() or '{}')
                    if not isinstance(parsed, dict):
                        raise ValueError('Expected a settings map')
                    values[key] = parsed
                except ValueError:
                    errors.append(f'{key}: invalid saved opening data.')
                continue
            if spec["type"] == "bool":
                values[key] = bool(var.get())
                continue
            if spec["type"] == "str":
                text = str(var.get()) if bool(spec.get("preserve_whitespace", False)) else str(var.get()).strip()
                if key == "CAPTURE_SCREENSHOT_POSITION":
                    from model.screenshot_position import ScreenshotPosition
                    try:
                        text = ScreenshotPosition.parse(text).canonical()
                    except ValueError as exc:
                        errors.append(f"{spec['label']}: {exc}")
                        continue
                choices = spec.get("choices", {})
                if choices:
                    value = next((key for key, label in choices.items() if text == label or text == key), None)
                    if value is None:
                        errors.append(f"{spec['label']}: choose an available option.")
                    else:
                        values[key] = value
                    continue
                allow_empty = bool(spec.get("allow_empty", False))
                if not text and not allow_empty:
                    text = str(spec.get("default", ""))
                if var.get() != text:
                    var.set(text)
                values[key] = text
                continue
            if spec["type"] == "int":
                raw = str(var.get()).strip().replace(",", ".")
                try:
                    num = int(float(raw))
                except Exception:#
                    errors.append(spec["label"])
                    continue
                min_v = spec.get("min")
                max_v = spec.get("max")
                if min_v is not None and num < int(min_v):
                    num = int(min_v)
                if max_v is not None and num > int(max_v):
                    num = int(max_v)
                values[key] = num
                if var.get() != str(num):
                    var.set(str(num))
                continue
            if spec["type"] == "float":
                raw = str(var.get()).strip().replace(",", ".")
                try:
                    num = float(raw)
                    if not math.isfinite(num):
                        raise ValueError("Use a finite number")
                except Exception:#
                    errors.append(spec["label"])
                    continue
                min_v = spec.get("min")
                max_v = spec.get("max")
                if min_v is not None and num < float(min_v):
                    num = float(min_v)
                if max_v is not None and num > float(max_v):
                    num = float(max_v)
                if spec.get("round") is not None:
                    try:
                        num = round(num, int(spec.get("round")))
                    except Exception:
                        pass
                values[key] = float(num)
                formatted = self._format_number(num)
                if var.get() != formatted:
                    var.set(formatted)
                continue
        voice_tab = getattr(self, "_voice_tab_ui", None)
        if voice_tab is not None:
            try:
                voice_result = voice_tab.collect_values()
                values.update(dict(voice_result.get("values") or {}))
                errors.extend(str(error) for error in (voice_result.get("errors") or []) if str(error))
                from model.control_actions import binding_conflicts
                baseline = getattr(self, '_control_binding_conflicts_baseline', None)
                if baseline is not None:
                    errors.extend('Keyboard conflict: ' + error for error in binding_conflicts(values) if error not in baseline)
            except Exception as exc:
                logger.exception("Failed to collect Voice tab settings")
                errors.append(f"Voice settings ({exc})")
        if all(key in values for key in ('INTRO_OPENING_INTERVALS', 'INTRO_MAL_IDS', 'INTRO_FIXED_SERIES_ENABLED')):
            self._collect_opening_settings(values, errors)
        if errors:
            return {"errors": errors}
        return {"values": values}

    def _get_selected_advanced_tab_keys(self):
        notebook = getattr(self, "_advanced_notebook", None)
        if notebook is None:
            return []
        try:
            tab_id = notebook.select()
        except Exception as e:
            logger.debug("Failed to read selected advanced tab: %s", e, exc_info=True)
            tab_id = ""
        if not tab_id:
            return []
        keys = getattr(self, "_advanced_tab_key_map", {}).get(str(tab_id), [])
        return list(keys or [])

    def _reset_selected_advanced_tab_to_defaults(self):
        notebook = getattr(self, "_advanced_notebook", None)
        try:
            selected_tab = str(notebook.select() or "") if notebook is not None else ""
        except Exception:
            selected_tab = ""
        voice_tab = getattr(self, "_voice_tab_ui", None)
        if voice_tab is not None and selected_tab in {str(getattr(self, "_voice_tab_id", "") or ""), str(getattr(self, '_controls_tab_id', ''))}:
            voice_tab.reset_defaults()
            if selected_tab == str(getattr(self, '_controls_tab_id', '')):
                self._reset_advanced_values_to_defaults(self._advanced_tab_key_map.get(selected_tab, []))
            self._apply_advanced_settings(persist=True)
            if hasattr(self, "_advanced_status_var"):
                label = 'Controls' if selected_tab == str(getattr(self, '_controls_tab_id', '')) else 'Voice'
                self._advanced_status_var.set(f'Reset {label} tab to defaults and saved.')
            return
        keys = self._get_selected_advanced_tab_keys()
        if not keys:
            if hasattr(self, "_advanced_status_var"):
                self._advanced_status_var.set("No tab selected to reset.")
            return
        self._reset_advanced_values_to_defaults(keys=keys)
        self._apply_advanced_settings(persist=True)
        if hasattr(self, "_advanced_status_var"):
            self._advanced_status_var.set("Reset current tab to defaults and saved.")

    def _reset_advanced_values_to_defaults(self, keys=None):
        if not hasattr(self, "_advanced_vars") or not hasattr(self, "_advanced_meta"):
            return
        if keys:
            target_keys = [k for k in keys if k in self._advanced_meta]
        else:
            target_keys = list(self._advanced_meta.keys())
        for key in target_keys:
            spec = self._advanced_meta.get(key)
            if spec is None:
                continue
            if key not in self._advanced_vars:
                continue
            default = spec.get("default")
            var = self._advanced_vars[key]
            if spec["type"] == "json":
                var.set(json.dumps(default or {}))
            elif spec["type"] == "bool":
                var.set(bool(default))
            elif spec["type"] == "int":
                try:
                    var.set(str(int(default)))
                except Exception as e:
                    logger.debug("Invalid default int for %s: %s", key, e, exc_info=True)
                    var.set("0")
            elif spec["type"] == "float":
                try:
                    var.set(self._format_number(float(default)))
                except Exception as e:
                    logger.debug("Invalid default float for %s: %s", key, e, exc_info=True)
                    var.set("0")
            else:
                var.set(spec.get("choices", {}).get(default, str(default or "")))
        if any(key.startswith('INTRO_') for key in target_keys):
            self._refresh_opening_settings()

    @staticmethod
    def _normalize_hotkey_token(token: str) -> str:
        value = str(token or "").strip().lower().replace(" ", "")
        aliases = {
            "arrowleft": "left",
            "arrowright": "right",
            "spacebar": "space",
            "ins": "insert",
            "num0": "numpad0",
            "np0": "numpad0",
            "num4": "numpad4",
            "np4": "numpad4",
            "num6": "numpad6",
            "np6": "numpad6",
            ".": "period",
            "dot": "period",
            ">": "period",
            ":": "period",
            ",": "comma",
            "<": "comma",
            ";": "comma",
            "altgraph": "altgr",
            "rightalt": "altgr",
        }
        return aliases.get(value, value)

    @classmethod
    def _split_hotkey_binding(cls, binding: str):
        text = str(binding or "").strip().lower().replace(" ", "")
        if not text:
            return set(), None, False
        mods = set()
        key_token = None
        invalid = False
        for part in [p for p in text.split("+") if p]:
            token = cls._normalize_hotkey_token(part)
            if token == "altgr":
                mods.update({"ctrl", "alt"})
            elif token in {"shift", "alt", "ctrl"}:
                mods.add(token)
            elif key_token is None:
                key_token = token
            else:
                invalid = True
        return mods, key_token, invalid

    @staticmethod
    def _format_hotkey_binding(mods: set[str], key_token: str | None) -> str:
        ordered = [token for token in ("ctrl", "alt", "shift") if token in mods]
        if key_token:
            ordered.append(str(key_token))
        return "+".join(ordered)

    def _hotkey_disabled_for_warning(self, key: str, binding_label: str, values: dict) -> bool:
        disable_keys = {
            "SHORTCUT_TOGGLE_PLAY": "DISABLE_HOTKEY_TOGGLE_PLAY",
            "SHORTCUT_GO_BACK": "DISABLE_HOTKEY_GO_BACK",
            "SHORTCUT_GO_FORWARD": "DISABLE_HOTKEY_GO_FORWARD",
            "SHORTCUT_SUBTITLE_BACK": "DISABLE_HOTKEY_SUBTITLE_BACK",
            "SHORTCUT_SUBTITLE_FORWARD": "DISABLE_HOTKEY_SUBTITLE_FORWARD",
            "SHORTCUT_JUMP_SUB_END": "DISABLE_HOTKEY_JUMP_SUB_END",
            "SHORTCUT_FAST_FORWARD_SPEED_UP": "DISABLE_HOTKEY_FAST_FORWARD_SPEED_UP",
            "SHORTCUT_FAST_FORWARD_SPEED_DOWN": "DISABLE_HOTKEY_FAST_FORWARD_SPEED_DOWN",
            "SHORTCUT_TOGGLE_SUBTITLES": "DISABLE_HOTKEY_TOGGLE_SUBTITLES",
            "SHORTCUT_POPUP_ADD_ANKI_CAPTURE": "DISABLE_HOTKEY_POPUP_ADD_ANKI_CAPTURE",
            "SHORTCUT_CAPTURE_ONLY": "DISABLE_HOTKEY_CAPTURE_ONLY",
        }
        disable_key = disable_keys.get(key)
        if disable_key and bool(values.get(disable_key)):
            return True
        if key == "SHORTCUT_TOGGLE_PLAY" and bool(values.get("DISABLE_SPACE_HOTKEY")) and binding_label == "space":
            return True
        return False

    @staticmethod
    def _hover_hotkey_enabled_for_warning(key: str, values: dict) -> bool:
        if key == "HOVER_DICTIONARY_HOTKEY":
            return bool(values.get("HOVER_DICTIONARY_ENABLED") or values.get("SHIFT_HOVER_KANJI_DICTIONARY"))
        if key == "HOVER_STATUS_HOTKEY":
            return bool(values.get("HOVER_STATUS_ENABLED"))
        if key == "HOVER_TRANSLATION_HOTKEY":
            return bool(values.get("HOVER_TRANSLATION_ENABLED"))
        return True

    @staticmethod
    def _hotkey_conflict_scope(key: str) -> str:
        if str(key).startswith("SHORTCUT_MODE2_"):
            return "mode2"
        if key in {
            "SHORTCUT_TOGGLE_PLAY",
            "SHORTCUT_GO_BACK",
            "SHORTCUT_GO_FORWARD",
            "SHORTCUT_SUBTITLE_BACK",
            "SHORTCUT_SUBTITLE_FORWARD",
        }:
            return "mode1"
        return "global"

    @staticmethod
    def _hotkey_scopes_can_conflict(left: str, right: str) -> bool:
        return left == "global" or right == "global" or left == right

    def _advanced_hotkey_conflict_warning(self, values: dict) -> str:
        meta = getattr(self, "_advanced_meta", {}) if hasattr(self, "_advanced_meta") else {}
        bindings: dict[str, list[tuple[str, str]]] = {}
        for key, value in values.items():
            if not (str(key).startswith("SHORTCUT_") or str(key).startswith("HOVER_") and str(key).endswith("_HOTKEY")):
                continue
            if key.startswith("HOVER_") and not self._hover_hotkey_enabled_for_warning(key, values):
                continue
            allow_modifier_only = key.startswith("HOVER_")
            label = str((meta.get(key) or {}).get("label") or key)
            raw = str(value or "")
            for raw_binding in re.split(r"[,;]", raw):
                mods, key_token, invalid = self._split_hotkey_binding(raw_binding)
                if invalid or (not allow_modifier_only and not key_token) or (allow_modifier_only and not mods and not key_token):
                    continue
                binding_label = self._format_hotkey_binding(mods, key_token)
                if not binding_label:
                    continue
                if self._hotkey_disabled_for_warning(key, binding_label, values):
                    continue
                bindings.setdefault(binding_label, []).append(
                    (f"{label} ({key})", self._hotkey_conflict_scope(key))
                )

        conflicts = {}
        for binding, entries in bindings.items():
            conflicting_names = []
            for idx, (name, scope) in enumerate(entries):
                if any(
                    other_name != name and self._hotkey_scopes_can_conflict(scope, other_scope)
                    for other_name, other_scope in entries[idx + 1:]
                ) or any(
                    other_name != name and self._hotkey_scopes_can_conflict(scope, other_scope)
                    for other_name, other_scope in entries[:idx]
                ):
                    conflicting_names.append(name)
            unique_names = list(dict.fromkeys(conflicting_names))
            if len(unique_names) > 1:
                conflicts[binding] = unique_names
        if not conflicts:
            return ""
        parts = []
        for binding, names in sorted(conflicts.items()):
            unique_names = list(dict.fromkeys(names))
            parts.append(f"{binding}: {', '.join(unique_names[:3])}" + ("..." if len(unique_names) > 3 else ""))
            if len(parts) >= 3:
                break
        extra = len(conflicts) - len(parts)
        suffix = f" (+{extra} more)" if extra > 0 else ""
        return "Hotkey conflict warning: " + "; ".join(parts) + suffix

    def _close_advanced_settings(self):
        win = getattr(self, "advanced_window", None)
        if win is None or not win.winfo_exists():
            return
        try:
            if not self._apply_advanced_settings(persist=True):
                return
            self._save_advanced_window_position(win)
            self._advanced_closed_config = {key: deepcopy(self.config.get(key))
                for key in getattr(self, "_advanced_settings_baseline", {})}
            self._advanced_closed = True
            win.withdraw()
        except Exception as exc:
            logger.exception("Could not save/close Advanced Settings")
            self._advanced_status_var.set("Could not save settings: " + str(exc))

    def _apply_advanced_settings(self, persist: bool):
        self._clear_current_entry_focus()
        result = self._collect_advanced_values()
        if not result:
            return False
        if "errors" in result:
            if hasattr(self, "_advanced_status_var"):
                self._advanced_status_var.set("Invalid values: " + ", ".join(result["errors"]))
            if any(str(error).startswith(('Opening data', 'INTRO_')) for error in result['errors']):
                self._advanced_notebook.select(self._advanced_notebook.tabs()[0])
            if any(str(error).startswith("Voice") for error in result["errors"]):
                voice_tab = getattr(self, "_voice_tab_id", None)
                if voice_tab:
                    self._advanced_notebook.select(voice_tab)
            for key, spec in self._advanced_meta.items():
                if any(str(error).startswith(spec.get("label", key)) for error in result["errors"]):
                    widget = getattr(self, "_advanced_entry_widgets", {}).get(key)
                    if widget is not None:
                        tab = next((tab for tab, keys in self._advanced_tab_key_map.items() if key in keys), None)
                        if tab:
                            self._advanced_notebook.select(tab)
                        self._advanced_filter_var.set("")
                        widget.focus_set()
                        widget.selection_range(0, tk.END)
                        def reveal(widget=widget, tab=tab):
                            canvas = self._advanced_scroll_canvases.get(tab)
                            content = self._advanced_scroll_contents.get(tab)
                            if canvas is not None and content is not None and widget.winfo_exists():
                                y = widget.winfo_rooty() - content.winfo_rooty()
                                canvas.yview_moveto(max(0, y-25)/max(1, content.winfo_reqheight()))
                        self.advanced_window.after_idle(reveal)
                        break
            self.root.bell()
            return False

        values = result["values"]
        from model.control_actions import new_global_typing_keys
        if "CONTROL_GLOBAL_BINDINGS" in values:
            key = "CONTROL_GLOBAL_BINDINGS"
            previous = getattr(self, "_advanced_settings_baseline", {}).get(key, self.config.get(key))
            keys = new_global_typing_keys(previous, values[key])
            if keys and not messagebox.askyesno(
                "Use global typing keys?",
                f"{', '.join(keys)} will trigger shortcuts even while you type in other apps. Continue?",
                parent=self.advanced_window, default="no",
            ):
                return False
        mode_var = self._advanced_vars.get("ALIGNMENT_MODE_RUNTIME")
        mode = {"Website-Untertitel": "captions", "Dialog/Audio": "audio"}.get(mode_var.get()) if mode_var is not None else None
        if mode is not None and mode_var.get() != getattr(self, "_advanced_mode_baseline", None):
            label = {"captions": "Website-Untertitel", "audio": "Dialog/Audio"}[mode]
            if label != self.alignment_mode_var.get():
                self._on_alignment_mode(label)
        hotkey_warning = self._advanced_hotkey_conflict_warning(values)
        all_values = dict(values)
        baseline = getattr(self, "_advanced_settings_baseline", {})
        values = {key: value for key, value in values.items() if baseline.get(key, self.config.get(key)) != value}
        if values:
            self._on_advanced_apply(dict(values), bool(persist))

        if persist and values:
            try:
                if hasattr(self.config, "set_many"):
                    self.config.set_many(values)
                else:
                    for key, value in values.items():
                        self.config.set(key, value)
            except Exception as e:
                logger.debug("set_many failed; falling back to individual config writes: %s", e, exc_info=True)
                for key, value in values.items():
                    self.config.set(key, value)
            if hasattr(self, "_advanced_status_var"):
                message = "Saved and applied."
                if hotkey_warning:
                    message = f"{message} {hotkey_warning}"
                self._advanced_status_var.set(message)
        else:
            if hasattr(self, "_advanced_status_var"):
                message = "No changes." if persist else "Applied for current session (not saved)."
                if hotkey_warning:
                    message = f"{message} {hotkey_warning}"
                self._advanced_status_var.set(message)
        self._advanced_settings_baseline = all_values
        self._advanced_mode_baseline = mode_var.get() if mode_var is not None else None
        return True
