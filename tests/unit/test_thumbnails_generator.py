"""缩略图生成测试（4.8、验收 12、34）。"""

from __future__ import annotations

import io
import os
import shutil
import subprocess
from pathlib import Path

import pytest
from PIL import Image

from aki_image_downloader.core.models import MediaKind
from aki_image_downloader.thumbnails import generator

pytestmark = pytest.mark.filterwarnings("ignore::DeprecationWarning")

PNG_MAGIC = b"\x89PNG\r\n\x1a\n"
VIDEO_AVAILABLE = bool(shutil.which("ffmpeg") and shutil.which("ffprobe"))


def _make_image(
    path: Path,
    size: tuple[int, int] = (800, 600),
    color: tuple[int, int, int] = (200, 20, 20),
) -> Path:
    Image.new("RGB", size, color).save(path)
    return path


def _open_png(data: bytes | None) -> Image.Image:
    assert data is not None
    assert data.startswith(PNG_MAGIC)
    image = Image.open(io.BytesIO(data))
    image.load()
    return image


def _add_exif(
    path: Path,
    *,
    orientation: int | None = None,
    thumbnail: bytes | None = None,
) -> None:
    """给 JPEG 写入 DateTimeOriginal、Orientation 和内嵌缩略图。"""
    import gi

    gi.require_version("GExiv2", "0.10")
    from gi.repository import GExiv2

    meta = GExiv2.Metadata()
    meta.open_path(str(path))
    meta.set_tag_string("Exif.Photo.DateTimeOriginal", "2026:12:28 12:00:00")
    if orientation is not None:
        meta.set_orientation(GExiv2.Orientation(orientation))
    if thumbnail is not None:
        meta.set_exif_thumbnail_from_buffer(list(thumbnail))
    meta.save_file(str(path))


def _make_video(path: Path, parts: list[tuple[str, float]]) -> None:
    command = ["ffmpeg", "-hide_banner", "-loglevel", "error"]
    for color, duration in parts:
        command += [
            "-f",
            "lavfi",
            "-i",
            f"color=c={color}:s=320x240:d={duration}",
        ]
    if len(parts) > 1:
        inputs = "".join(f"[{index}:v]" for index in range(len(parts)))
        command += [
            "-filter_complex",
            f"{inputs}concat=n={len(parts)}:v=1:a=0",
        ]
    command += ["-c:v", "mpeg4", "-y", str(path)]
    subprocess.run(command, check=True, capture_output=True, timeout=60)


def _center_rgb(image: Image.Image) -> tuple[int, int, int]:
    return image.convert("RGB").getpixel((image.width // 2, image.height // 2))


def test_classify_photo_raw_video() -> None:
    assert generator.classify(Path("a.jpg"), MediaKind.PHOTO) == "photo"
    assert generator.classify(Path("a.HEIC"), None) == "photo"
    assert generator.classify(Path("a.dng"), MediaKind.RAW) == "heavy"
    assert generator.classify(Path("a.mp4"), None) == "heavy"


def test_png_without_embedded_thumbnail_generates(tmp_path: Path) -> None:
    path = _make_image(tmp_path / "plain.png")
    before = sorted(item.name for item in tmp_path.iterdir())
    image = _open_png(generator.generate(path, MediaKind.PHOTO, edge=64))
    assert image.size == (64, 48)
    # 只读源文件，不在源目录留下任何东西。
    assert sorted(item.name for item in tmp_path.iterdir()) == before


def test_kind_inferred_when_none(tmp_path: Path) -> None:
    path = _make_image(tmp_path / "inferred.png")
    image = _open_png(generator.generate(path, None, edge=32))
    assert image.size == (32, 24)


def test_small_image_is_not_upscaled(tmp_path: Path) -> None:
    path = _make_image(tmp_path / "small.png", size=(100, 80))
    image = _open_png(generator.generate(path, MediaKind.PHOTO, edge=256))
    assert image.size == (100, 80)


def test_corrupt_png_returns_none(tmp_path: Path) -> None:
    path = tmp_path / "corrupt.png"
    path.write_bytes(PNG_MAGIC + b"not a real image")
    assert generator.generate(path, MediaKind.PHOTO) is None
    assert generator.generate(path, None) is None


def test_unsupported_or_missing_file_returns_none(tmp_path: Path) -> None:
    text = tmp_path / "not-media.txt"
    text.write_text("x", encoding="utf-8")
    assert generator.generate(text, None) is None
    assert generator.generate(text, MediaKind.PHOTO) is None
    assert generator.generate(tmp_path / "missing.png", MediaKind.PHOTO) is None


def test_exif_orientation_without_embedded_thumbnail(tmp_path: Path) -> None:
    path = _make_image(tmp_path / "rotated.jpg")
    _add_exif(path, orientation=6)
    image = _open_png(generator.generate(path, MediaKind.PHOTO, edge=100))
    assert image.size == (75, 100)


def test_embedded_thumbnail_is_preferred_and_rotated(tmp_path: Path) -> None:
    main = _make_image(tmp_path / "main.jpg", color=(10, 20, 200))
    thumbnail = _make_image(
        tmp_path / "thumb.jpg", size=(160, 120), color=(255, 0, 0)
    )
    _add_exif(main, orientation=6, thumbnail=thumbnail.read_bytes())

    image = _open_png(generator.generate(main, MediaKind.PHOTO, edge=256))
    # 用的是内嵌缩略图（红），不是主图（蓝）；且按 Orientation 6 转成 120x160。
    assert image.size == (120, 160)
    red, green, blue = _center_rgb(image)
    assert red > 200 and green < 60 and blue < 60


def test_avif_generates_thumbnail(tmp_path: Path) -> None:
    path = tmp_path / "sample.avif"
    try:
        Image.new("RGB", (800, 600), (1, 100, 1)).save(path)
    except Exception:
        pytest.skip("当前 Pillow 不支持写入 AVIF")
    image = _open_png(generator.generate(path, MediaKind.PHOTO, edge=64))
    assert image.size == (64, 48)


def test_avif_with_alpha_keeps_alpha(tmp_path: Path) -> None:
    path = tmp_path / "alpha.avif"
    try:
        Image.new("RGBA", (400, 300), (255, 0, 0, 128)).save(path)
    except Exception:
        pytest.skip("当前 Pillow 不支持写入带 alpha 的 AVIF")
    image = _open_png(generator.generate(path, MediaKind.PHOTO, edge=64))
    assert image.mode == "RGBA"
    assert image.getpixel((0, 0))[3] == 128


@pytest.mark.skipif(not shutil.which("heif-enc"), reason="需要 heif-enc")
def test_heif_generates_thumbnail(tmp_path: Path) -> None:
    source = _make_image(tmp_path / "source.png", size=(320, 240))
    path = tmp_path / "sample.heif"
    subprocess.run(
        ["heif-enc", str(source), "-o", str(path)],
        check=True,
        capture_output=True,
        timeout=60,
    )
    image = _open_png(generator.generate(path, MediaKind.PHOTO, edge=64))
    assert image.size == (64, 48)


@pytest.mark.skipif(not shutil.which("cjxl"), reason="需要 cjxl")
def test_jxl_generates_thumbnail(tmp_path: Path) -> None:
    source = _make_image(tmp_path / "source.png", size=(320, 240))
    path = tmp_path / "sample.jxl"
    subprocess.run(
        ["cjxl", str(source), str(path)],
        check=True,
        capture_output=True,
        timeout=60,
    )
    image = _open_png(generator.generate(path, MediaKind.PHOTO, edge=64))
    assert image.size == (64, 48)


@pytest.mark.skipif(not VIDEO_AVAILABLE, reason="需要 ffmpeg/ffprobe")
def test_video_frame_at_one_second(tmp_path: Path) -> None:
    path = tmp_path / "two.mp4"
    _make_video(path, [("red", 0.5), ("blue", 1.5)])
    image = _open_png(generator.generate(path, MediaKind.VIDEO, edge=64))
    assert image.size == (64, 48)
    red, _green, blue = _center_rgb(image)
    # 第 1 秒是蓝色；如果退成第一帧则是红色。
    assert blue > red + 100


@pytest.mark.skipif(not VIDEO_AVAILABLE, reason="需要 ffmpeg/ffprobe")
def test_short_video_uses_midpoint(tmp_path: Path) -> None:
    path = tmp_path / "short.mp4"
    _make_video(path, [("red", 0.2), ("blue", 0.4)])
    image = _open_png(generator.generate(path, MediaKind.VIDEO, edge=64))
    red, _green, blue = _center_rgb(image)
    # 时长 0.6 秒，取中点 0.3 秒（蓝）；不是第 1 秒失败后的第一帧（红）。
    assert blue > red + 100


def test_invalid_raw_returns_none_without_touching_source(tmp_path: Path) -> None:
    path = tmp_path / "broken.dng"
    path.write_bytes(b"not a raw file")
    before = sorted(item.name for item in tmp_path.iterdir())
    assert generator.generate(path, MediaKind.RAW, edge=64) is None
    assert sorted(item.name for item in tmp_path.iterdir()) == before


def test_raw_half_decode_optional(monkeypatch) -> None:
    """本机没有可用的 RAW 样本时跳过；设置 AKI_TEST_RAW 可手动跑真实样本。"""
    if not shutil.which("dcraw_half") and not shutil.which("gegl"):
        pytest.skip("没有可用的 RAW 解码工具")
    raw = os.environ.get("AKI_TEST_RAW")
    if not raw:
        pytest.skip("未提供 RAW 样本（设置 AKI_TEST_RAW 指向本地 RAW 文件）")
    path = Path(raw)
    if not path.is_file():
        pytest.skip("AKI_TEST_RAW 指向的文件不存在")
    image = _open_png(generator.generate(path, MediaKind.RAW, edge=128))
    assert max(image.size) <= 128

    if shutil.which("gegl"):
        # 强制走 GEGL 的 raw-load 兜底，确认该路径也能出图。
        monkeypatch.setattr(generator, "_dcraw_half", lambda _path, _edge: None)
        fallback = _open_png(generator.generate(path, MediaKind.RAW, edge=128))
        assert max(fallback.size) <= 128
