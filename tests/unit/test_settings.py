"""设置持久化（core/settings.py）的单元测试。"""

from __future__ import annotations

import json
import os
from pathlib import Path

import pytest

from aki_image_downloader.core import paths
from aki_image_downloader.core.models import (
    DateFormat,
    SubfolderMode,
    SubfolderSetting,
    Theme,
    VolumeIdentity,
)
from aki_image_downloader.core.settings import (
    DEFAULT_THUMBNAIL_CACHE_LIMIT,
    THUMBNAIL_CACHE_LIMITS,
    Settings,
    SettingsStore,
)


def _write_raw(content: str | bytes) -> None:
    path = paths.settings_path()
    path.parent.mkdir(parents=True, exist_ok=True)
    if isinstance(content, bytes):
        path.write_bytes(content)
    else:
        path.write_text(content, encoding="utf-8")


def test_defaults_when_file_missing(xdg: Path) -> None:
    store = SettingsStore()

    assert store.settings == Settings()
    assert store.settings.thumbnail_cache_limit_bytes == DEFAULT_THUMBNAIL_CACHE_LIMIT
    assert store.settings.thumbnail_cache_limit_bytes in THUMBNAIL_CACHE_LIMITS
    assert not paths.settings_path().exists()


def test_constructor_loads_existing_file(xdg: Path) -> None:
    _write_raw(json.dumps({"theme": "dark", "window_width": 900}))

    store = SettingsStore()

    assert store.settings.theme == Theme.DARK
    assert store.settings.window_width == 900
    assert store.settings.window_height == 760


def test_set_saves_immediately_and_notifies_listeners(xdg: Path) -> None:
    store = SettingsStore()
    calls: list[str] = []
    store.connect(lambda name: calls.append(f"first:{name}"))
    store.connect(lambda name: calls.append(f"second:{name}"))

    store.set("theme", Theme.DARK)

    # 所有监听者都收到，参数是字段名。
    assert calls == ["first:theme", "second:theme"]
    assert store.settings.theme == Theme.DARK
    data = json.loads(paths.settings_path().read_text(encoding="utf-8"))
    assert data["theme"] == "dark"


def test_set_unknown_field_raises_attribute_error(xdg: Path) -> None:
    store = SettingsStore()
    calls: list[str] = []
    store.connect(calls.append)

    with pytest.raises(AttributeError):
        store.set("time_offset", 1)

    assert calls == []
    assert not paths.settings_path().exists()


def test_all_fields_roundtrip(xdg: Path) -> None:
    store = SettingsStore()
    volume = VolumeIdentity(
        mount_point="/media/card",
        fs_type="exfat",
        uuid=None,
        label="CARD",
        total_bytes=64 << 30,
    )
    subfolder = SubfolderSetting(
        mode=SubfolderMode.FIXED,
        fixed_name="Trip",
        date_format=DateFormat.YMD_SLASH,
    )
    updates: dict[str, object] = {
        "show_thumbnails": False,
        "thumbnail_threads": 4,
        "import_sidecars": True,
        "thumbnail_cache_limit_bytes": 2 << 30,
        "theme": Theme.DARK,
        "include_internal_devices": True,
        "hash_verify": True,
        "subfolder": subfolder,
        "last_target_dir": "/home/user/Pictures",
        "last_target_volume": volume,
        "window_width": 1300,
        "window_height": 800,
    }
    for name, value in updates.items():
        store.set(name, value)

    reloaded = SettingsStore().settings

    for name, value in updates.items():
        assert getattr(reloaded, name) == value, name


def test_volume_identity_with_uuid_roundtrip(xdg: Path) -> None:
    store = SettingsStore()
    volume = VolumeIdentity(
        mount_point="/media/card",
        fs_type="vfat",
        uuid="1234-ABCD",
        label="",
        total_bytes=None,
    )

    store.set("last_target_volume", volume)
    assert SettingsStore().settings.last_target_volume == volume

    store.set("last_target_volume", None)
    assert SettingsStore().settings.last_target_volume is None


def test_theme_values_roundtrip(xdg: Path) -> None:
    store = SettingsStore()
    for theme in Theme:
        store.set("theme", theme)
        assert SettingsStore().settings.theme == theme


def test_subfolder_values_roundtrip(xdg: Path) -> None:
    store = SettingsStore()
    for mode in SubfolderMode:
        for date_format in DateFormat:
            value = SubfolderSetting(
                mode=mode,
                fixed_name="按日期",
                date_format=date_format,
            )
            store.set("subfolder", value)
            assert SettingsStore().settings.subfolder == value


def test_file_is_readable_json_and_has_no_time_offset(xdg: Path) -> None:
    store = SettingsStore()
    store.set("theme", Theme.LIGHT)

    data = json.loads(paths.settings_path().read_text(encoding="utf-8"))

    assert set(data) == set(Settings.__dataclass_fields__)
    assert data["theme"] == "light"
    assert data["subfolder"] == {
        "mode": "none",
        "fixed_name": "",
        "date_format": "YYYY-MM-DD",
    }
    # 时间页的设置（TimeOffsetSetting）不保存。
    assert "time_offset" not in data


@pytest.mark.parametrize(
    "content",
    [b"", b"{", b"[]", b"null", b'"text"', b"123", b"\xff\xfe{"],
)
def test_corrupt_file_uses_defaults(xdg: Path, content: bytes) -> None:
    _write_raw(content)

    assert SettingsStore().settings == Settings()


def test_missing_fields_use_defaults(xdg: Path) -> None:
    _write_raw(
        json.dumps(
            {
                "theme": "dark",
                "subfolder": {"mode": "by_date"},
                "last_target_volume": {"mount_point": "/media/card"},
            }
        )
    )

    settings = SettingsStore().settings

    assert settings == Settings(
        theme=Theme.DARK,
        subfolder=SubfolderSetting(mode=SubfolderMode.BY_DATE),
        last_target_volume=VolumeIdentity(
            mount_point="/media/card",
            fs_type="",
            uuid=None,
            label="",
            total_bytes=None,
        ),
    )


def test_wrong_types_use_defaults(xdg: Path) -> None:
    _write_raw(
        json.dumps(
            {
                "show_thumbnails": "no",
                "thumbnail_threads": "many",
                "import_sidecars": 1,
                "thumbnail_cache_limit_bytes": "1 GB",
                "theme": "neon",
                "include_internal_devices": [],
                "hash_verify": "false",
                "subfolder": "2026",
                "last_target_dir": 123,
                "last_target_volume": "CARD",
                "window_width": True,
                "window_height": None,
            }
        )
    )

    assert SettingsStore().settings == Settings()


def test_out_of_range_numbers_use_defaults(xdg: Path) -> None:
    _write_raw(
        json.dumps(
            {
                "thumbnail_threads": 0,
                "thumbnail_cache_limit_bytes": 0,
                "window_width": -1,
                "window_height": 0,
            }
        )
    )

    assert SettingsStore().settings == Settings()


def test_nested_wrong_types_use_defaults(xdg: Path) -> None:
    _write_raw(
        json.dumps(
            {
                "subfolder": {"mode": "whatever", "fixed_name": 5, "date_format": 7},
                "last_target_volume": {
                    "mount_point": 1,
                    "fs_type": None,
                    "uuid": 3,
                    "label": [],
                    "total_bytes": "large",
                },
            }
        )
    )

    settings = SettingsStore().settings

    assert settings.subfolder == SubfolderSetting()
    assert settings.last_target_volume == VolumeIdentity(
        mount_point="", fs_type="", uuid=None, label="", total_bytes=None
    )


def test_unknown_keys_are_ignored(xdg: Path) -> None:
    _write_raw(
        json.dumps(
            {
                "theme": "dark",
                "unknown": {"nested": 1},
                "subfolder": {
                    "mode": "fixed",
                    "fixed_name": "Backup",
                    "date_format": "YYYY/MM",
                    "extra": "ignored",
                },
                "last_target_volume": {
                    "mount_point": "/media/card",
                    "fs_type": "exfat",
                    "uuid": None,
                    "label": "CARD",
                    "total_bytes": None,
                    "extra": 1,
                },
            }
        )
    )

    settings = SettingsStore().settings

    assert settings.theme == Theme.DARK
    assert settings.subfolder == SubfolderSetting(
        mode=SubfolderMode.FIXED,
        fixed_name="Backup",
        date_format=DateFormat.YM_SLASH,
    )
    assert settings.last_target_volume == VolumeIdentity(
        mount_point="/media/card", fs_type="exfat", uuid=None, label="CARD"
    )


def test_load_rereads_file_and_returns_current_settings(xdg: Path) -> None:
    store = SettingsStore()
    assert store.settings.window_width == 1100

    _write_raw(json.dumps({"window_width": 999, "theme": "dark"}))
    loaded = store.load()

    assert loaded is store.settings
    assert loaded.window_width == 999
    assert loaded.theme == Theme.DARK


def test_explicit_path_creates_parent_directories(tmp_path: Path) -> None:
    path = tmp_path / "nested" / "config" / "settings.json"

    store = SettingsStore(path)
    assert store.settings == Settings()
    store.set("window_width", 900)

    assert path.exists()
    assert SettingsStore(path).settings.window_width == 900


def test_save_leaves_only_settings_file(xdg: Path) -> None:
    store = SettingsStore()

    store.set("window_width", 1234)

    config_dir = paths.settings_path().parent
    assert sorted(item.name for item in config_dir.iterdir()) == ["settings.json"]


def test_failed_replace_keeps_old_file_and_cleans_temp(
    xdg: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    store = SettingsStore()
    store.set("window_width", 1111)
    before = paths.settings_path().read_text(encoding="utf-8")

    def fail_replace(src: str, dst: str) -> None:
        raise OSError("模拟写入失败")

    monkeypatch.setattr(os, "replace", fail_replace)

    with pytest.raises(OSError):
        store.set("window_width", 2222)

    # 原子替换失败时，旧文件完整保留，临时文件被清掉。
    assert paths.settings_path().read_text(encoding="utf-8") == before
    config_dir = paths.settings_path().parent
    assert sorted(item.name for item in config_dir.iterdir()) == ["settings.json"]
    assert SettingsStore().settings.window_width == 1111


def test_listener_exception_does_not_stop_other_listeners(xdg: Path) -> None:
    store = SettingsStore()
    seen: list[str] = []

    def broken(name: str) -> None:
        raise RuntimeError("boom")

    store.connect(broken)
    store.connect(seen.append)

    store.set("window_width", 1200)

    assert seen == ["window_width"]
