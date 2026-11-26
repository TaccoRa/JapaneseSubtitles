"""
JSON-backed configuration wrapper.

`config.json` is the tracked defaults file. Runtime/user changes are written to
`config.local.json` next to it, then merged over the defaults at load time.
"""

import json
import os
import threading
import time
from collections import OrderedDict


class ConfigManager:
    def __init__(self, path="config.json", local_path=None):
        self._lock = threading.RLock()
        self.path = path
        self.local_path = local_path or self._default_local_path(path)
        self.defaults = {}
        self.local_config = {}
        self.config = {}
        self._default_key_order = []
        self._local_key_order = []
        self._key_order = []
        self._load()

    @staticmethod
    def _default_local_path(path: str) -> str:
        base_dir = os.path.dirname(os.path.abspath(path)) or os.getcwd()
        return os.path.join(base_dir, "config.local.json")

    @staticmethod
    def _read_json(path: str, *, required: bool) -> OrderedDict:
        if not os.path.exists(path):
            if required:
                raise FileNotFoundError(f"Config file not found: {path}")
            return OrderedDict()
        try:
            with open(path, "r", encoding="utf-8-sig") as f:
                data = json.load(f, object_pairs_hook=OrderedDict)
        except json.JSONDecodeError as e:
            raise ValueError(f"Failed to parse config file {path}: {e}")
        if not isinstance(data, dict):
            raise ValueError(f"Config file must contain a JSON object: {path}")
        return data

    def _load(self):
        self.defaults = self._read_json(self.path, required=True)
        self.local_config = self._read_json(self.local_path, required=False)
        self._default_key_order = list(self.defaults.keys())
        from model.native_settings import migrate
        self.local_config = OrderedDict(migrate(self.local_config))
        self._local_key_order = list(self.local_config.keys())
        self._rebuild_merged_config()

    def _rebuild_merged_config(self):
        merged = OrderedDict()
        for key in self._default_key_order:
            if key in self.defaults:
                merged[key] = self.defaults[key]
        for key, value in self.local_config.items():
            merged[key] = value
        from model.native_settings import retired
        self.config = OrderedDict((key, value) for key, value in merged.items() if not retired(key))
        self._key_order = list(merged.keys())

    def get(self, key):
        return self.config.get(key)

    def set(self, key, value):
        self.set_many({key: value})

    def set_many(self, updates):
        if not isinstance(updates, dict) or not updates:
            return
        with self._lock:
            updated = self.local_config.copy()
            updated.update(updates)
            self._replace_if_changed(updated)

    def _replace_if_changed(self, updated):
        if updated == self.local_config:
            return
        previous = self.local_config
        self.local_config = updated
        self._local_key_order = list(updated)
        try:
            self._save()
        except Exception:
            self.local_config = previous
            self._local_key_order = list(previous)
            raise
        self._rebuild_merged_config()

    def replace_local_config(self, data):
        if not isinstance(data, dict):
            raise ValueError("Local config replacement must be a JSON object.")
        from model.native_settings import migrate
        with self._lock:
            self._replace_if_changed(OrderedDict(migrate({str(k): v for k, v in data.items()})))

    def reload(self):
        with self._lock:
            self._load()

    def _save(self):
        ordered = OrderedDict()
        for key in list(getattr(self, "_local_key_order", [])):
            if key in self.local_config:
                ordered[key] = self.local_config[key]
        for key, value in self.local_config.items():
            if key not in ordered:
                ordered[key] = value
                self._local_key_order.append(key)
        self.local_config = ordered

        base_dir = os.path.dirname(os.path.abspath(self.local_path))
        if base_dir:
            os.makedirs(base_dir, exist_ok=True)
        tmp_path = f"{self.local_path}.tmp"
        with open(tmp_path, "w", encoding="utf-8") as f:
            json.dump(self.local_config, f, indent=4, ensure_ascii=False)
        for attempt in range(4):
            try:
                os.replace(tmp_path, self.local_path)
                break
            except PermissionError:
                if os.name != "nt" or attempt == 3:
                    raise
                time.sleep(0.01 * (attempt + 1))
