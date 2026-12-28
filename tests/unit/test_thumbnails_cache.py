"""缩略图磁盘缓存测试（4.8）。"""

from __future__ import annotations

import shutil
from pathlib import Path

from aki_image_downloader import __version__
from aki_image_downloader.core import paths
from aki_image_downloader.thumbnails import cache as cache_module
from aki_image_downloader.thumbnails.cache import ThumbnailCache, make_key


def _cache(tmp_path: Path, limit: int = 1 << 20) -> ThumbnailCache:
    return ThumbnailCache(directory=tmp_path / "thumbs", limit_bytes=limit)


def test_make_key_is_stable_and_sensitive() -> None:
    fields = {
        "device_key": "device-a",
        "path": "/media/card/DCIM/IMG_0001.JPG",
        "size": 12345,
        "mtime_ns": 1_700_000_000_123_456_789,
        "edge": 256,
        "version": __version__,
    }
    key = make_key(**fields)
    assert make_key(**fields) == key
    assert len(key) == 64
    int(key, 16)
    for name, value in (
        ("device_key", "device-b"),
        ("path", "/media/card/DCIM/IMG_0002.JPG"),
        ("size", 12346),
        ("mtime_ns", 1),
        ("edge", 128),
        ("version", "9.9.9"),
    ):
        changed = dict(fields)
        changed[name] = value
        assert make_key(**changed) != key


def test_default_directory_uses_xdg_cache(xdg: Path) -> None:
    cache = ThumbnailCache()
    assert cache.directory == paths.thumbnail_cache_dir()
    cache.put("abc", b"123")
    assert cache.size_bytes() == 3
    assert (cache.directory / "abc.png").is_file()


def test_put_get_size_and_clear(tmp_path: Path) -> None:
    cache = _cache(tmp_path)
    assert cache.get("missing") is None
    assert cache.size_bytes() == 0

    cache.put("a", b"aaaa")
    cache.put("b", b"bbbbbb")
    assert cache.get("a") == b"aaaa"
    assert cache.get("b") == b"bbbbbb"
    assert cache.size_bytes() == 10

    cache.clear()
    assert cache.size_bytes() == 0
    assert cache.get("a") is None
    assert not [p for p in cache.directory.iterdir() if p.suffix == ".png"]


def test_evicts_least_recently_used(tmp_path: Path) -> None:
    cache = _cache(tmp_path, limit=10)
    cache.put("a", b"aaaaa")
    cache.put("b", b"bbbbb")
    # 访问 a 让它变成最近使用；随后放入 c 时应淘汰 b。
    assert cache.get("a") == b"aaaaa"
    cache.put("c", b"ccccc")
    assert cache.get("b") is None
    assert cache.get("a") == b"aaaaa"
    assert cache.get("c") == b"ccccc"
    assert cache.size_bytes() <= 10


def test_lru_order_survives_new_instance(tmp_path: Path) -> None:
    directory = tmp_path / "thumbs"
    first = ThumbnailCache(directory=directory, limit_bytes=10)
    first.put("a", b"aaaaa")
    first.put("b", b"bbbbb")
    assert first.get("a") == b"aaaaa"  # a 比 b 新

    second = ThumbnailCache(directory=directory, limit_bytes=10)
    second.put("c", b"ccccc")
    assert second.get("b") is None
    assert second.get("a") == b"aaaaa"
    assert second.get("c") == b"ccccc"


def test_set_limit_bytes_evicts_immediately(tmp_path: Path) -> None:
    cache = _cache(tmp_path, limit=100)
    cache.put("a", b"a" * 10)
    cache.put("b", b"b" * 10)
    cache.put("c", b"c" * 10)
    assert cache.size_bytes() == 30

    cache.set_limit_bytes(20)
    assert cache.size_bytes() <= 20
    assert cache.get("a") is None
    assert cache.get("b") == b"b" * 10
    assert cache.get("c") == b"c" * 10

    cache.set_limit_bytes(0)
    assert cache.size_bytes() == 0
    assert cache.get("b") is None
    assert cache.get("c") is None


def test_entry_larger_than_limit_is_not_cached(tmp_path: Path) -> None:
    cache = _cache(tmp_path, limit=4)
    cache.put("too-big", b"12345")
    assert cache.get("too-big") is None
    assert cache.size_bytes() == 0


def test_write_failure_is_ignored(tmp_path: Path, monkeypatch) -> None:
    cache = _cache(tmp_path)
    cache.put("a", b"123")
    assert cache.size_bytes() == 3

    def fail_replace(*_args, **_kwargs):
        raise OSError("disk full")

    monkeypatch.setattr(cache_module.os, "replace", fail_replace)
    cache.put("b", b"456")
    assert cache.size_bytes() == 3
    assert cache.get("b") is None
    # 失败时留下的临时文件也要清理掉。
    assert not [p for p in cache.directory.iterdir() if p.name.startswith(".tmp-")]


def test_clear_handles_missing_directory(tmp_path: Path) -> None:
    cache = _cache(tmp_path)
    cache.put("a", b"123")
    shutil.rmtree(cache.directory)
    cache.clear()
    assert cache.size_bytes() == 0
    assert cache.get("a") is None
