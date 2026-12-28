"""扫描缓存（core/scan_cache.py）的单元测试。"""

from __future__ import annotations

import json
import os
from pathlib import Path

import pytest

from aki_image_downloader.core import paths, scan_cache
from aki_image_downloader.core.models import (
    DeviceCacheMode,
    RawTime,
    SourceDevice,
    TimeSource,
)
from aki_image_downloader.core.scan_cache import (
    CacheEntry,
    ScanCache,
    cache_mode_for,
)


def _source(
    block_device: str = "/dev/sdb1",
    *,
    uuid: str | None = "1111-2222",
    label: str = "CARD",
    fs_type: str = "exfat",
    total_bytes: int = 64 << 30,
) -> SourceDevice:
    return SourceDevice(
        block_device=block_device,
        mount_point=Path("/media/card"),
        label=label,
        fs_type=fs_type,
        uuid=uuid,
        total_bytes=total_bytes,
        removable=True,
    )


def _entry(rel_path: str = "DCIM/IMG_0001.JPG", **raw: object) -> CacheEntry:
    raw_time = RawTime(
        source=raw.get("source", TimeSource.EXIF),  # type: ignore[arg-type]
        text=raw.get("text", "2024:12:28 00:01:06"),  # type: ignore[arg-type]
        offset=raw.get("offset"),  # type: ignore[arg-type]
        field=raw.get("field", "DateTimeOriginal"),  # type: ignore[arg-type]
    )
    return CacheEntry(
        rel_path=rel_path,
        size=raw.get("size", 1234),  # type: ignore[arg-type]
        mtime_ns=raw.get("mtime_ns", 1_700_000_000_000_000_000),  # type: ignore[arg-type]
        raw_time=raw_time,
    )


def test_cache_mode_for_alone_is_persistent() -> None:
    source = _source()
    mode = cache_mode_for(source, [source])
    assert mode == DeviceCacheMode(key=source.identity_key(), persistent=True)


def test_cache_mode_for_empty_online_is_persistent() -> None:
    source = _source()
    mode = cache_mode_for(source, [])
    assert mode.persistent is True
    assert mode.key == source.identity_key()


def test_cache_mode_for_same_identity_is_session_only() -> None:
    first = _source("/dev/sda1")
    second = _source("/dev/sdb1")

    assert first.identity_key() == second.identity_key()

    for source in (first, second):
        mode = cache_mode_for(source, [first, second])
        assert mode.persistent is False
        assert mode.key == source.block_device


def test_cache_mode_for_different_identity_stays_persistent() -> None:
    first = _source("/dev/sda1")
    other = _source("/dev/sdb1", uuid="3333-4444", label="OTHER")

    mode = cache_mode_for(first, [first, other])
    assert mode == DeviceCacheMode(key=first.identity_key(), persistent=True)


def test_default_directory_uses_xdg_cache(xdg: Path) -> None:
    assert ScanCache().directory == paths.scan_cache_dir()


def test_save_load_roundtrip_including_all_raw_time_fields(tmp_path: Path) -> None:
    cache = ScanCache(tmp_path / "scan")
    entries = [
        _entry("DCIM/IMG_0001.JPG"),
        _entry(
            "DCIM/视频/Clip.MP4",
            source=TimeSource.CONTAINER,
            text="2024:12:28 00:01:06",
            offset="+08:00",
            field="CreateDate",
        ),
        _entry("DCIM/no_time.PNG", source=TimeSource.NONE, text=None, offset=None, field=None),
        _entry(
            "DCIM/bad\udcffname.JPG",
            source=TimeSource.FILENAME,
            text="20240101_123456",
            offset=None,
            field=None,
        ),
    ]

    cache.save("abc123", entries)
    loaded = ScanCache(tmp_path / "scan").load("abc123")

    assert loaded == {entry.rel_path: entry for entry in entries}

    file_path = tmp_path / "scan" / "abc123.json"
    text = file_path.read_text(encoding="utf-8")
    # 含 surrogateescape 的文件名也要能写出：文件本身是纯 ASCII。
    assert text.isascii()
    data = json.loads(text)
    assert len(data["entries"]) == 4


def test_save_is_atomic_and_leaves_no_temp_files(tmp_path: Path) -> None:
    cache = ScanCache(tmp_path / "scan")
    cache.save("key", [_entry()])

    assert [item.name for item in (tmp_path / "scan").iterdir()] == ["key.json"]


def test_save_cleans_up_temp_file_on_replace_failure(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    cache = ScanCache(tmp_path / "scan")

    def fail_replace(src: str, dst: str) -> None:
        raise OSError("模拟写入失败")

    monkeypatch.setattr(scan_cache.os, "replace", fail_replace)

    with pytest.raises(OSError):
        cache.save("key", [_entry()])

    assert list((tmp_path / "scan").iterdir()) == []


@pytest.mark.parametrize(
    "content",
    [
        "",
        "not json",
        "[]",
        "{",
        '{"entries": "not-a-list"}',
        '{"other": []}',
        '["not-a-dict"]',
    ],
)
def test_load_corrupt_file_returns_empty(tmp_path: Path, content: str) -> None:
    cache = ScanCache(tmp_path / "scan")
    (tmp_path / "scan").mkdir()
    (tmp_path / "scan" / "key.json").write_text(content, encoding="utf-8")

    assert cache.load("key") == {}


def test_load_missing_key_returns_empty(tmp_path: Path) -> None:
    assert ScanCache(tmp_path / "scan").load("missing") == {}


def test_load_drops_entries_with_missing_or_wrong_fields(tmp_path: Path) -> None:
    cache = ScanCache(tmp_path / "scan")
    (tmp_path / "scan").mkdir()
    good = {
        "rel_path": "DCIM/good.jpg",
        "size": 10,
        "mtime_ns": 123,
        "raw_time": {
            "source": "exif",
            "text": "2024:12:28 00:01:06",
            "offset": None,
            "field": "DateTimeOriginal",
        },
    }
    good_none = {
        "rel_path": "DCIM/none.jpg",
        "size": 0,
        "mtime_ns": 0,
        "raw_time": {"source": "none", "text": None, "offset": None, "field": None},
    }
    bad_entries: list[object] = [
        "not a dict",
        {"size": 1, "mtime_ns": 1, "raw_time": good["raw_time"]},
        {**good, "rel_path": 3},
        {**good, "size": "10"},
        {**good, "size": True},
        {**good, "size": -1},
        {**good, "mtime_ns": "123"},
        {**good, "mtime_ns": False},
        {**good, "raw_time": "nope"},
        {**good, "raw_time": {**good["raw_time"], "source": "bogus"}},
        {**good, "raw_time": {"text": "x", "offset": None, "field": None}},
        {**good, "raw_time": {"source": "exif", "offset": None, "field": None}},
        {**good, "raw_time": {"source": "exif", "text": 3, "offset": None, "field": None}},
        {**good, "raw_time": {"source": "exif", "text": "x", "offset": 3, "field": None}},
        {**good, "raw_time": {"source": "exif", "text": "x", "offset": None, "field": 3}},
    ]
    payload = {"version": 1, "entries": [good, *bad_entries, good_none]}
    (tmp_path / "scan" / "key.json").write_text(
        json.dumps(payload), encoding="utf-8"
    )

    loaded = cache.load("key")

    assert set(loaded) == {"DCIM/good.jpg", "DCIM/none.jpg"}
    assert loaded["DCIM/good.jpg"] == _entry("DCIM/good.jpg", size=10, mtime_ns=123)
    assert loaded["DCIM/none.jpg"].raw_time == RawTime(source=TimeSource.NONE)


def test_load_accepts_bare_entry_list(tmp_path: Path) -> None:
    cache = ScanCache(tmp_path / "scan")
    (tmp_path / "scan").mkdir()
    entry = _entry()
    payload = [
        {
            "rel_path": entry.rel_path,
            "size": entry.size,
            "mtime_ns": entry.mtime_ns,
            "raw_time": {
                "source": entry.raw_time.source.value,
                "text": entry.raw_time.text,
                "offset": entry.raw_time.offset,
                "field": entry.raw_time.field,
            },
        }
    ]
    (tmp_path / "scan" / "key.json").write_text(json.dumps(payload), encoding="utf-8")

    assert cache.load("key") == {entry.rel_path: entry}


def test_clear_removes_all_files(tmp_path: Path) -> None:
    cache = ScanCache(tmp_path / "scan")
    cache.save("a", [_entry("a.jpg")])
    cache.save("b", [_entry("b.jpg")])
    (tmp_path / "scan" / "leftover.tmp").write_text("x", encoding="utf-8")

    cache.clear()

    assert list((tmp_path / "scan").iterdir()) == []
    # 目录不存在时也不报错。
    ScanCache(tmp_path / "missing").clear()


def test_enforce_limits_keeps_newest_ten_devices(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    cache = ScanCache(tmp_path / "scan")
    for index in range(12):
        cache.save(f"key{index:02d}", [_entry(f"img{index}.jpg")])
    base = 1_700_000_000_000_000_000
    for index in range(12):
        path = tmp_path / "scan" / f"key{index:02d}.json"
        stamp = base + index * 1_000_000_000
        os.utime(path, ns=(stamp, stamp))

    cache.enforce_limits()

    remaining = {path.stem for path in (tmp_path / "scan").glob("*.json")}
    assert remaining == {f"key{index:02d}" for index in range(2, 12)}


def test_enforce_limits_total_bytes(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    cache = ScanCache(tmp_path / "scan")
    cache.save("newest", [_entry("newest.jpg")])
    cache.save("older", [_entry("older.jpg")])
    newest = tmp_path / "scan" / "newest.json"
    older = tmp_path / "scan" / "older.json"
    os.utime(older, ns=(1_000_000_000, 1_000_000_000))
    os.utime(newest, ns=(2_000_000_000, 2_000_000_000))
    newest_size = newest.stat().st_size

    monkeypatch.setattr(scan_cache, "MAX_TOTAL_BYTES", newest_size)
    cache.enforce_limits()

    assert [path.name for path in (tmp_path / "scan").glob("*.json")] == ["newest.json"]

    # 单个文件就超过上限时也会被淘汰。
    monkeypatch.setattr(scan_cache, "MAX_TOTAL_BYTES", 0)
    cache.enforce_limits()
    assert list((tmp_path / "scan").glob("*.json")) == []


def test_enforce_limits_uses_recent_use_time(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    cache = ScanCache(tmp_path / "scan")
    for name in ("oldest", "middle", "newest"):
        cache.save(name, [_entry(f"{name}.jpg")])
    base = 1_700_000_000_000_000_000
    for index, name in enumerate(("oldest", "middle", "newest")):
        path = tmp_path / "scan" / f"{name}.json"
        stamp = base + index * 1_000_000_000
        os.utime(path, ns=(stamp, stamp))

    # 读取 oldest 后它变成最近使用的设备。
    cache.load("oldest")
    monkeypatch.setattr(scan_cache, "MAX_DEVICES", 2)
    cache.enforce_limits()

    remaining = {path.stem for path in (tmp_path / "scan").glob("*.json")}
    assert remaining == {"oldest", "newest"}


def test_enforce_limits_ignores_missing_directory(tmp_path: Path) -> None:
    ScanCache(tmp_path / "missing").enforce_limits()


def test_key_with_path_separator_is_escaped(tmp_path: Path) -> None:
    cache = ScanCache(tmp_path / "scan")
    cache.save("/dev/sdb1", [_entry()])

    files = list((tmp_path / "scan").iterdir())
    assert len(files) == 1
    assert files[0].parent == tmp_path / "scan"
    assert cache.load("/dev/sdb1") == {"DCIM/IMG_0001.JPG": _entry()}
