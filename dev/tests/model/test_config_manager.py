import json
from concurrent.futures import ThreadPoolExecutor

import pytest

from SubtitlePlayer.model.config_manager import ConfigManager


@pytest.fixture(autouse=True)
def isolate_config_storage(monkeypatch):
    # Playback migrations add real app settings to these synthetic profiles.
    monkeypatch.setattr("model.native_settings.migrate", dict)


def test_concurrent_updates_and_unchanged_save(tmp_path, monkeypatch):
    defaults = tmp_path / "config.json"
    defaults.write_text("{}", encoding="utf-8")
    config = ConfigManager(str(defaults))
    with ThreadPoolExecutor(4) as workers:
        list(workers.map(lambda index: config.set(str(index), index), range(24)))
    config.reload()
    assert config.local_config == {str(index): index for index in range(24)}
    monkeypatch.setattr(config, "_save", lambda: pytest.fail("Unchanged value was saved"))
    config.set("7", 7)


def test_local_config_overrides_defaults_and_writes_local_only(tmp_path):
    defaults = tmp_path / "config.json"
    local = tmp_path / "config.local.json"
    defaults.write_text('{"A": 1, "B": 2}', encoding="utf-8")
    local.write_text('{"B": 20, "C": 30}', encoding="utf-8")

    config = ConfigManager(str(defaults), local_path=str(local))

    assert config.get("A") == 1
    assert config.get("B") == 20
    assert config.get("C") == 30

    config.set("A", 10)

    assert json.loads(defaults.read_text(encoding="utf-8")) == {"A": 1, "B": 2}
    assert json.loads(local.read_text(encoding="utf-8")) == {"B": 20, "C": 30, "A": 10}


def test_missing_local_config_is_allowed_and_created_on_write(tmp_path):
    defaults = tmp_path / "config.json"
    local = tmp_path / "config.local.json"
    defaults.write_text('{"A": 1}', encoding="utf-8")

    config = ConfigManager(str(defaults), local_path=str(local))
    assert config.get("A") == 1
    assert not local.exists()

    config.set("B", 2)

    assert local.exists()
    assert json.loads(local.read_text(encoding="utf-8")) == {"B": 2}


def test_set_many_preserves_existing_local_key_order(tmp_path):
    defaults = tmp_path / "config.json"
    local = tmp_path / "config.local.json"
    defaults.write_text('{"A": 1}', encoding="utf-8")
    local.write_text('{"C": 3}', encoding="utf-8")

    config = ConfigManager(str(defaults), local_path=str(local))
    config.set_many({"B": 2, "C": 30, "D": 4})

    data = json.loads(local.read_text(encoding="utf-8"))
    assert list(data.keys()) == ["C", "B", "D"]
    assert data == {"C": 30, "B": 2, "D": 4}


def test_replace_local_config_writes_full_profile_snapshot(tmp_path):
    defaults = tmp_path / "config.json"
    local = tmp_path / "config.local.json"
    defaults.write_text('{"A": 1, "B": 2}', encoding="utf-8")
    local.write_text('{"B": 20}', encoding="utf-8")

    config = ConfigManager(str(defaults), local_path=str(local))
    config.replace_local_config({"C": 30, "ACTIVE_SETTINGS_PROFILE": "User 1"})

    assert config.get("A") == 1
    assert config.get("B") == 2
    assert config.get("C") == 30
    assert config.get("ACTIVE_SETTINGS_PROFILE") == "User 1"
    assert json.loads(local.read_text(encoding="utf-8")) == {
        "C": 30,
        "ACTIVE_SETTINGS_PROFILE": "User 1",
    }
