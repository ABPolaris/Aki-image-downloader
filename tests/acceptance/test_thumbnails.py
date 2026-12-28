"""验收 12、34：缩略图失败不影响导入；PNG 缩略图生成与损坏 PNG 不重试。"""

from __future__ import annotations

import io
import time
from pathlib import Path

import pytest
from PIL import Image

gi = pytest.importorskip("gi")
gi.require_version("GLib", "2.0")
from gi.repository import GLib  # noqa: E402

from aki_image_downloader.core.models import (  # noqa: E402
    MediaKind,
    RawTime,
    TimeSource,
)
from aki_image_downloader.thumbnails import generator  # noqa: E402
from aki_image_downloader.thumbnails.cache import ThumbnailCache  # noqa: E402
from aki_image_downloader.thumbnails.service import ThumbnailService  # noqa: E402

PNG_MAGIC = b"\x89PNG\r\n\x1a\n"


def _wait_for(results: list[object], expected: int, timeout: float = 5.0) -> None:
    """运行 GLib 主循环，直到收到 expected 个回调或超时。"""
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


def test_thumbnail_failure_does_not_affect_import(
    tmp_path: Path,
    make_source,
    write_file,
    constant_reader,
    run_import,
) -> None:
    """验收 12：缩略图生成失败（这里用人为损坏的 JPEG）时导入不受影响；关闭缩略图开关属界面设置。"""
    source_root = tmp_path / "source"
    broken = write_file(
        source_root / "DCIM" / "BROKEN.JPG", b"this is not a valid jpeg"
    )
    assert generator.generate(broken, MediaKind.PHOTO, edge=64) is None

    source = make_source(source_root)
    reader = constant_reader(RawTime(TimeSource.EXIF, "2024:01:01 12:00:00"))
    target = tmp_path / "target"
    target.mkdir()
    _scan, summary, _events = run_import(source, target, reader=reader)

    assert summary.counts.copied == 1
    assert summary.counts.failed == 0
    assert (target / "BROKEN.JPG").read_bytes() == broken.read_bytes()


def test_png_thumbnail_generated_and_corrupt_png_not_retried(
    tmp_path: Path, make_png, monkeypatch: pytest.MonkeyPatch
) -> None:
    """验收 34：没有内嵌缩略图的 PNG 能生成缩略图；人为损坏的 PNG 生成失败（显示类型图标），不重试。"""
    good = make_png(tmp_path / "good.png")
    data = generator.generate(good, MediaKind.PHOTO, edge=64)
    assert data is not None
    assert data.startswith(PNG_MAGIC)
    with Image.open(io.BytesIO(data)) as image:
        assert max(image.size) <= 64

    corrupt = tmp_path / "corrupt.png"
    corrupt.write_bytes(PNG_MAGIC + b"definitely-not-a-valid-png")
    assert generator.generate(corrupt, MediaKind.PHOTO, edge=64) is None

    # 同一个损坏文件第二次请求：服务应记住失败，不再启动解码流程
    calls: list[int] = []
    original = generator.generate

    def counting(*args, **kwargs):
        calls.append(1)
        return original(*args, **kwargs)

    monkeypatch.setattr(generator, "generate", counting)
    cache = ThumbnailCache(directory=tmp_path / "thumbnail-cache", limit_bytes=1 << 20)
    service = ThumbnailService(cache=cache, photo_workers=1)
    try:
        seen: list[bytes | None] = []

        def request() -> None:
            stat = corrupt.stat()
            service.request(
                corrupt,
                MediaKind.PHOTO,
                size=stat.st_size,
                mtime_ns=stat.st_mtime_ns,
                device_key="acceptance-device",
                persistent=True,
                callback=seen.append,
                edge=64,
            )

        request()
        _wait_for(seen, 1)
        assert seen == [None]
        assert len(calls) == 1

        seen.clear()
        request()
        _wait_for(seen, 1)
        assert seen == [None]
        assert len(calls) == 1, "失败后不应对同一文件重新启动解码流程"
    finally:
        service.shutdown()
