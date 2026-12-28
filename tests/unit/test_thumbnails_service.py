"""缩略图服务测试（4.8、验收 12、34）。"""

from __future__ import annotations

import threading
import time
from pathlib import Path
from typing import Callable

import pytest
from gi.repository import GLib
from PIL import Image

from aki_image_downloader import __version__
from aki_image_downloader.core.models import MediaKind
from aki_image_downloader.thumbnails import generator, service as service_module
from aki_image_downloader.thumbnails.cache import ThumbnailCache, make_key
from aki_image_downloader.thumbnails.service import ThumbnailService

pytestmark = pytest.mark.filterwarnings("ignore::DeprecationWarning")

PNG_MAGIC = b"\x89PNG\r\n\x1a\n"


def _make_png(
    path: Path,
    size: tuple[int, int] = (64, 48),
    color: tuple[int, int, int] = (200, 20, 20),
) -> Path:
    Image.new("RGB", size, color).save(path)
    return path


def _wait_for(
    results: list[object], expected: int, timeout: float = 5.0
) -> None:
    """跑 GLib 主循环，直到收到 expected 个回调或超时。"""
    loop = GLib.MainLoop()
    deadline = time.monotonic() + timeout

    def check() -> bool:
        if len(results) >= expected or time.monotonic() >= deadline:
            loop.quit()
            return False
        return True

    GLib.timeout_add(10, check)
    loop.run()
    assert len(results) >= expected, f"等待回调超时：{len(results)}/{expected}"


def _key_for(
    path: Path,
    *,
    edge: int = 256,
    device_key: str = "device",
    version: str = __version__,
) -> str:
    stat = path.stat()
    return make_key(
        device_key=device_key,
        path=str(path),
        size=stat.st_size,
        mtime_ns=stat.st_mtime_ns,
        edge=edge,
        version=version,
    )


def _request(
    service: ThumbnailService,
    path: Path,
    callback: Callable[[bytes | None], None],
    *,
    kind: MediaKind | None = None,
    edge: int = 256,
    persistent: bool = True,
    device_key: str = "device",
) -> None:
    path = Path(path)
    stat = path.stat()
    service.request(
        path,
        kind,
        size=stat.st_size,
        mtime_ns=stat.st_mtime_ns,
        device_key=device_key,
        persistent=persistent,
        callback=callback,
        edge=edge,
    )


@pytest.fixture
def make_service():
    services: list[ThumbnailService] = []

    def factory(**kwargs) -> ThumbnailService:
        service = ThumbnailService(**kwargs)
        services.append(service)
        return service

    yield factory
    for service in services:
        service.shutdown()


def _cache(tmp_path: Path) -> ThumbnailCache:
    return ThumbnailCache(directory=tmp_path / "cache", limit_bytes=1 << 20)


def test_callback_runs_on_main_loop_thread(tmp_path: Path, make_service) -> None:
    path = _make_png(tmp_path / "a.png")
    service = make_service(cache=_cache(tmp_path), photo_workers=1)
    main_ident = threading.get_ident()
    seen: list[tuple[bytes | None, int]] = []

    def callback(data: bytes | None) -> None:
        seen.append((data, threading.get_ident()))

    _request(service, path, callback, edge=64)
    # 生成是异步的，回调只能由主循环里的 idle 源触发。
    assert seen == []
    _wait_for(seen, 1)
    data, ident = seen[0]
    assert data is not None and data.startswith(PNG_MAGIC)
    assert ident == main_ident


def test_cache_hit_calls_back_without_generation(
    tmp_path: Path, make_service, monkeypatch
) -> None:
    path = tmp_path / "cached.png"
    path.write_bytes(b"not read by the service")
    version = "test-version"
    cache = _cache(tmp_path)
    cache.put(
        _key_for(path, edge=64, version=version),
        b"cached-thumbnail",
    )
    service = make_service(cache=cache, version=version, photo_workers=1)

    def fail(*_args, **_kwargs):
        raise AssertionError("命中缓存时不应调用生成器")

    monkeypatch.setattr(generator, "generate", fail)
    seen: list[bytes | None] = []
    _request(service, path, seen.append, edge=64)
    _wait_for(seen, 1)
    assert seen == [b"cached-thumbnail"]


def test_persistent_cache_is_written_and_reused(
    tmp_path: Path, make_service, monkeypatch
) -> None:
    path = _make_png(tmp_path / "a.png")
    cache = _cache(tmp_path)
    service = make_service(cache=cache, photo_workers=1)
    first: list[bytes | None] = []
    _request(service, path, first.append, edge=64)
    _wait_for(first, 1)
    assert first[0] is not None
    assert cache.size_bytes() > 0
    assert cache.get(_key_for(path, edge=64)) == first[0]

    # 新的缓存对象和服务，模拟重启后从磁盘命中。
    cache2 = _cache(tmp_path)
    service2 = make_service(cache=cache2, photo_workers=1)

    def fail(*_args, **_kwargs):
        raise AssertionError("应从磁盘缓存命中，不应重新生成")

    monkeypatch.setattr(generator, "generate", fail)
    second: list[bytes | None] = []
    _request(service2, path, second.append, edge=64)
    _wait_for(second, 1)
    assert second == first


def test_persistent_false_uses_memory_only(
    tmp_path: Path, make_service, monkeypatch
) -> None:
    path = _make_png(tmp_path / "a.png")
    cache = _cache(tmp_path)
    service = make_service(cache=cache, photo_workers=1)
    calls: list[int] = []
    original = generator.generate

    def counting(*args, **kwargs):
        calls.append(1)
        return original(*args, **kwargs)

    monkeypatch.setattr(generator, "generate", counting)

    first: list[bytes | None] = []
    _request(service, path, first.append, edge=64, persistent=False)
    _wait_for(first, 1)
    assert first[0] is not None
    assert cache.size_bytes() == 0
    assert not list(cache.directory.iterdir())

    # 同一键再次请求：内存缓存命中，不再生成。
    second: list[bytes | None] = []
    _request(service, path, second.append, edge=64, persistent=False)
    _wait_for(second, 1)
    assert second == first
    assert len(calls) == 1


def test_persistent_false_does_not_read_existing_disk_entry(
    tmp_path: Path, make_service, monkeypatch
) -> None:
    path = _make_png(tmp_path / "a.png")
    cache = _cache(tmp_path)
    key = _key_for(path, edge=64)
    cache.put(key, b"from-disk")
    service = make_service(cache=cache, photo_workers=1)

    calls: list[int] = []

    def fake(*_args, **_kwargs):
        calls.append(1)
        return b"generated"

    monkeypatch.setattr(generator, "generate", fake)
    seen: list[bytes | None] = []
    _request(service, path, seen.append, edge=64, persistent=False)
    _wait_for(seen, 1)
    assert seen == [b"generated"]
    assert len(calls) == 1
    assert cache.get(key) == b"from-disk"

    # 另一个服务用 persistent=True 时应该读到磁盘里的旧条目。
    service2 = make_service(cache=cache, photo_workers=1)

    def fail(*_args, **_kwargs):
        raise AssertionError("应从磁盘缓存命中")

    monkeypatch.setattr(generator, "generate", fail)
    seen2: list[bytes | None] = []
    _request(service2, path, seen2.append, edge=64, persistent=True)
    _wait_for(seen2, 1)
    assert seen2 == [b"from-disk"]


def test_failed_thumbnail_is_not_retried_and_does_not_affect_others(
    tmp_path: Path, make_service, monkeypatch
) -> None:
    good = _make_png(tmp_path / "good.png")
    bad = tmp_path / "bad.png"
    bad.write_bytes(PNG_MAGIC + b"broken")
    cache = _cache(tmp_path)
    service = make_service(cache=cache, photo_workers=2)

    calls: list[str] = []
    original = generator.generate

    def counting(path, kind, edge=256, full_decode_gate=None):
        calls.append(Path(path).name)
        return original(path, kind, edge, full_decode_gate=full_decode_gate)

    monkeypatch.setattr(generator, "generate", counting)
    seen: list[tuple[str, bytes | None]] = []
    _request(
        service,
        bad,
        lambda data: seen.append(("bad", data)),
        edge=64,
        persistent=False,
    )
    _request(
        service,
        good,
        lambda data: seen.append(("good", data)),
        edge=64,
        persistent=False,
    )
    _wait_for(seen, 2)
    got = dict(seen)
    assert got["bad"] is None
    assert got["good"] is not None and got["good"].startswith(PNG_MAGIC)
    assert calls.count("bad.png") == 1
    assert calls.count("good.png") == 1

    # 同键再次请求：记住失败，不重试。
    again: list[bytes | None] = []
    _request(service, bad, again.append, edge=64, persistent=False)
    _wait_for(again, 1)
    assert again == [None]
    assert calls.count("bad.png") == 1


def test_photo_worker_limit(tmp_path: Path, make_service, monkeypatch) -> None:
    paths = [_make_png(tmp_path / f"p{i}.png", size=(16, 16)) for i in range(6)]
    service = make_service(cache=_cache(tmp_path), photo_workers=2)
    lock = threading.Lock()
    state = {"active": 0, "max": 0}

    def fake(_path, _kind, edge=256, full_decode_gate=None):
        with lock:
            state["active"] += 1
            state["max"] = max(state["max"], state["active"])
        time.sleep(0.08)
        with lock:
            state["active"] -= 1
        return b"thumb"

    monkeypatch.setattr(generator, "generate", fake)
    seen: list[bytes | None] = []
    for path in paths:
        _request(
            service, path, seen.append, edge=64, persistent=False
        )
    _wait_for(seen, 6)
    assert seen == [b"thumb"] * 6
    assert state["max"] == 2


def test_video_worker_limit_is_one(tmp_path: Path, make_service, monkeypatch) -> None:
    paths: list[Path] = []
    for index in range(4):
        path = tmp_path / f"v{index}.mp4"
        path.write_bytes(b"")
        paths.append(path)
    # 照片并发设大也不影响视频抽帧的固定并发 1。
    service = make_service(cache=_cache(tmp_path), photo_workers=8)
    lock = threading.Lock()
    state = {"active": 0, "max": 0}

    def fake(_path, _kind, edge=256, full_decode_gate=None):
        with lock:
            state["active"] += 1
            state["max"] = max(state["max"], state["active"])
        time.sleep(0.05)
        with lock:
            state["active"] -= 1
        return b"heavy"

    monkeypatch.setattr(generator, "generate", fake)
    seen: list[bytes | None] = []
    for path in paths:
        _request(
            service,
            path,
            seen.append,
            kind=MediaKind.VIDEO,
            edge=64,
            persistent=False,
        )
    _wait_for(seen, 4)
    assert seen == [b"heavy"] * 4
    assert state["max"] == 1


def test_raw_preview_follows_photo_worker_limit(
    tmp_path: Path, make_service, monkeypatch
) -> None:
    paths: list[Path] = []
    for index in range(6):
        path = tmp_path / f"r{index}.dng"
        path.write_bytes(b"")
        paths.append(path)
    service = make_service(cache=_cache(tmp_path), photo_workers=2)
    lock = threading.Lock()
    state = {"active": 0, "max": 0}
    heavy_calls: list[int] = []

    def fake_preview(_path, _edge=256, full_decode_gate=None):
        with lock:
            state["active"] += 1
            state["max"] = max(state["max"], state["active"])
        time.sleep(0.08)
        with lock:
            state["active"] -= 1
        return b"preview"

    def fake_heavy(*_args, **_kwargs):
        heavy_calls.append(1)
        return b"raw"

    monkeypatch.setattr(generator, "extract_preview", fake_preview)
    monkeypatch.setattr(generator, "decode_heavy", fake_heavy)
    seen: list[bytes | None] = []
    for path in paths:
        _request(
            service,
            path,
            seen.append,
            kind=MediaKind.RAW,
            edge=64,
            persistent=False,
        )
    _wait_for(seen, 6)
    assert seen == [b"preview"] * 6
    assert state["max"] == 2
    assert heavy_calls == []


def test_raw_without_preview_falls_back_to_single_heavy_worker(
    tmp_path: Path, make_service, monkeypatch
) -> None:
    paths: list[Path] = []
    for index in range(4):
        path = tmp_path / f"r{index}.dng"
        path.write_bytes(b"")
        paths.append(path)
    # 照片并发设大也不影响 RAW 兜底解码的固定并发 1。
    service = make_service(cache=_cache(tmp_path), photo_workers=8)
    lock = threading.Lock()
    state = {"active": 0, "max": 0}
    preview_calls: list[int] = []

    def fake_preview(_path, _edge=256, full_decode_gate=None):
        preview_calls.append(1)
        return None

    def fake_heavy(_path, _kind, _edge=256, full_decode_gate=None):
        with lock:
            state["active"] += 1
            state["max"] = max(state["max"], state["active"])
        time.sleep(0.05)
        with lock:
            state["active"] -= 1
        return b"raw"

    def fail_generate(*_args, **_kwargs):
        raise AssertionError("RAW 不应走 generate 的全链路")

    monkeypatch.setattr(generator, "extract_preview", fake_preview)
    monkeypatch.setattr(generator, "decode_heavy", fake_heavy)
    monkeypatch.setattr(generator, "generate", fail_generate)
    seen: list[bytes | None] = []
    for path in paths:
        _request(
            service,
            path,
            seen.append,
            kind=MediaKind.RAW,
            edge=64,
            persistent=False,
        )
    _wait_for(seen, 4)
    assert seen == [b"raw"] * 4
    assert len(preview_calls) == 4
    assert state["max"] == 1


def test_raw_preview_failure_releases_photo_worker_without_early_callback(
    tmp_path: Path, make_service, monkeypatch
) -> None:
    raw = tmp_path / "r.dng"
    raw.write_bytes(b"")
    photo = _make_png(tmp_path / "p.png", size=(16, 16))
    service = make_service(cache=_cache(tmp_path), photo_workers=1)
    heavy_started = threading.Event()
    release = threading.Event()
    preview_calls: list[int] = []
    decode_calls: list[int] = []

    def fake_preview(_path, _edge=256, full_decode_gate=None):
        preview_calls.append(1)
        return None

    def fake_heavy(_path, _kind, _edge=256, full_decode_gate=None):
        decode_calls.append(1)
        heavy_started.set()
        assert release.wait(5)
        return b"raw"

    def fake_generate(_path, _kind, _edge=256, full_decode_gate=None):
        return b"photo"

    monkeypatch.setattr(generator, "extract_preview", fake_preview)
    monkeypatch.setattr(generator, "decode_heavy", fake_heavy)
    monkeypatch.setattr(generator, "generate", fake_generate)
    raw_seen: list[bytes | None] = []
    photo_seen: list[bytes | None] = []

    _request(
        service,
        raw,
        raw_seen.append,
        kind=MediaKind.RAW,
        edge=64,
        persistent=False,
    )
    assert heavy_started.wait(2), "预览失败后没有转进 heavy 队列"
    # 交接时不能提前回调；同一任务仍算在途，重复请求共用它。
    assert raw_seen == []
    _request(
        service,
        raw,
        raw_seen.append,
        kind=MediaKind.RAW,
        edge=64,
        persistent=False,
    )
    # 照片工作线程已经释放，可以处理别的照片，即使 heavy 还堵着。
    _request(service, photo, photo_seen.append, edge=64, persistent=False)
    _wait_for(photo_seen, 1, timeout=2.0)
    assert photo_seen == [b"photo"]
    assert raw_seen == []

    release.set()
    _wait_for(raw_seen, 2)
    assert raw_seen == [b"raw", b"raw"]
    assert len(preview_calls) == 1
    assert len(decode_calls) == 1


def test_service_full_decode_gate_limits_concurrency(
    tmp_path: Path, make_service, monkeypatch
) -> None:
    assert service_module.MAX_FULL_DECODES == 2
    paths = [_make_png(tmp_path / f"g{i}.png", size=(16, 16)) for i in range(6)]
    service = make_service(cache=_cache(tmp_path), photo_workers=8)
    lock = threading.Lock()
    state = {"active": 0, "max": 0}

    def fake(_path, _kind, _edge=256, full_decode_gate=None):
        assert full_decode_gate is service_module.FULL_DECODE_GATE
        with full_decode_gate:
            with lock:
                state["active"] += 1
                state["max"] = max(state["max"], state["active"])
            time.sleep(0.08)
            with lock:
                state["active"] -= 1
        return b"gated"

    monkeypatch.setattr(generator, "generate", fake)
    seen: list[bytes | None] = []
    for path in paths:
        _request(service, path, seen.append, edge=64, persistent=False)
    _wait_for(seen, 6)
    assert seen == [b"gated"] * 6
    assert state["max"] == 2


def test_set_photo_workers_changes_concurrency(
    tmp_path: Path, make_service, monkeypatch
) -> None:
    paths = [_make_png(tmp_path / f"s{i}.png", size=(16, 16)) for i in range(12)]
    service = make_service(cache=_cache(tmp_path), photo_workers=1)
    lock = threading.Lock()
    state = {"active": 0, "max": 0}

    def fake(_path, _kind, edge=256, full_decode_gate=None):
        with lock:
            state["active"] += 1
            state["max"] = max(state["max"], state["active"])
        time.sleep(0.05)
        with lock:
            state["active"] -= 1
        return b"thumb"

    monkeypatch.setattr(generator, "generate", fake)

    seen: list[bytes | None] = []
    for path in paths[:4]:
        _request(service, path, seen.append, edge=64, persistent=False)
    _wait_for(seen, 4)
    assert state["max"] == 1

    state["max"] = 0
    service.set_photo_workers(2)
    for path in paths[4:8]:
        _request(service, path, seen.append, edge=64, persistent=False)
    _wait_for(seen, 8)
    assert state["max"] == 2

    state["max"] = 0
    service.set_photo_workers(1)
    for path in paths[8:]:
        _request(service, path, seen.append, edge=64, persistent=False)
    _wait_for(seen, 12)
    assert state["max"] == 1


def test_memory_cache_is_isolated_by_device_key(
    tmp_path: Path, make_service, monkeypatch
) -> None:
    path = _make_png(tmp_path / "a.png")
    service = make_service(cache=_cache(tmp_path), photo_workers=2)
    calls: list[int] = []

    def fake(*_args, **_kwargs):
        calls.append(1)
        return b"thumb"

    monkeypatch.setattr(generator, "generate", fake)
    seen: list[bytes | None] = []
    _request(
        service, path, seen.append, edge=64, persistent=False, device_key="dev-a"
    )
    _wait_for(seen, 1)
    _request(
        service, path, seen.append, edge=64, persistent=False, device_key="dev-b"
    )
    _wait_for(seen, 2)
    assert len(calls) == 2

    _request(
        service, path, seen.append, edge=64, persistent=False, device_key="dev-a"
    )
    _wait_for(seen, 3)
    assert len(calls) == 2


def test_shutdown_does_not_block_and_callbacks_still_arrive(
    tmp_path: Path, make_service, monkeypatch
) -> None:
    first = tmp_path / "a.png"
    first.write_bytes(b"")
    second = tmp_path / "b.png"
    second.write_bytes(b"")
    service = make_service(cache=_cache(tmp_path), photo_workers=1)
    started = threading.Event()
    release = threading.Event()

    def fake(path, _kind, edge=256, full_decode_gate=None):
        if Path(path) == first:
            started.set()
            assert release.wait(5)
        return b"done"

    monkeypatch.setattr(generator, "generate", fake)
    seen: list[tuple[str, bytes | None]] = []
    _request(
        service,
        first,
        lambda data: seen.append(("first", data)),
        edge=64,
        persistent=False,
    )
    assert started.wait(2), "工作线程没有开始生成"
    _request(
        service,
        second,
        lambda data: seen.append(("second", data)),
        edge=64,
        persistent=False,
    )

    begin = time.monotonic()
    service.shutdown()
    assert time.monotonic() - begin < 1.0

    release.set()
    _wait_for(seen, 2)
    got = dict(seen)
    # 正在跑的任务完成后仍会回调；排队的任务在 shutdown 时以 None 结束。
    assert got["first"] == b"done"
    assert got["second"] is None

    # 退出后再请求：直接回调 None。
    after: list[bytes | None] = []
    _request(service, first, after.append, edge=64, persistent=False)
    _wait_for(after, 1)
    assert after == [None]


def test_cache_management_methods(tmp_path: Path, make_service) -> None:
    cache = ThumbnailCache(directory=tmp_path / "cache", limit_bytes=100)
    service = make_service(cache=cache)
    cache.put("a", b"12345")
    assert service.cache_size_bytes() == 5

    service.set_limit_bytes(4)
    assert service.cache_size_bytes() == 0

    service.set_limit_bytes(100)
    cache.put("b", b"xyz")
    assert service.cache_size_bytes() == 3
    service.clear()
    assert service.cache_size_bytes() == 0
    assert cache.get("b") is None


def test_clear_forgets_memory_cache(
    tmp_path: Path, make_service, monkeypatch
) -> None:
    path = _make_png(tmp_path / "a.png")
    service = make_service(cache=_cache(tmp_path), photo_workers=1)
    calls: list[int] = []

    def fake(*_args, **_kwargs):
        calls.append(1)
        return b"thumb"

    monkeypatch.setattr(generator, "generate", fake)
    seen: list[bytes | None] = []
    _request(service, path, seen.append, edge=64, persistent=False)
    _wait_for(seen, 1)
    service.clear()
    _request(service, path, seen.append, edge=64, persistent=False)
    _wait_for(seen, 2)
    assert len(calls) == 2
