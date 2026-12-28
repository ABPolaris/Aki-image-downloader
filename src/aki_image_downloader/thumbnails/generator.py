"""缩略图生成（4.8）。

方案：
- 照片：优先取文件内嵌的 EXIF 缩略图/预览图（GExiv2）。
- 没有内嵌缩略图的普通图片：JPEG 先用 Pillow 的 draft（libjpeg 的 DCT 缩放）做真正的
  缩放解码，再按 EXIF Orientation 转正并缩到目标边长；PNG、TIFF、WEBP、GIF、BMP 等用
  GdkPixbuf 的 at-scale，加载器不支持缩放解码时整图解码再缩小；最后 Pillow 整图兜底。
- 没有内嵌预览的 RAW：用半尺寸解码（GEGL 的 raw-load 或 libraw 的 dcraw_half）。
- 视频：用 ffmpeg 抽一帧，定位到第 1 秒处（不足 1 秒取中点）；失败时在同一任务内改为从开头解第一帧。
- HEIF/JXL/AVIF：优先用 Gly.Loader（glycin）解码；退路是 Gdk.Texture、GdkPixbuf、Pillow。
  glycin 2.2.6 的 FrameRequest.set_scale 对光栅格式无效（只有 SVG 加载器遵守），
  所以这几种格式仍各有一次整图解码的瞬时内存。
- 其他格式、任何失败：返回 None。

约束：结果缩到固定边长后用完即弃，不保留原图；按 EXIF Orientation 旋转；
每个文件最多启动一次解码流程，失败不重试。整图解码路径受 full_decode_gate 限流；
内嵌预览提取、JPEG draft 缩放解码、RAW 兜底解码和视频抽帧不套这个闸门；GdkPixbuf
路径（包括 JPEG draft 失败后的退路）都按整图解码进闸门。

实测记录（本机 gdk-pixbuf 2.44.8）：JPEG 的 GdkPixbuf at-scale 与整图解码的峰值内存
基本相同（6000x4000 约 104MB），并不是真正的缩放解码；format.is_scalable() 对除 SVG
外的格式全是 False，也不能用它判断加载器是否真的按缩小尺寸解码。因此 JPEG 的缩放解码
改走 Pillow draft（6000x4000 峰值约 34MB，进程基线约 29MB）。
"""

from __future__ import annotations

import io
import os
import shutil
import subprocess
import tempfile
import xml.sax.saxutils
from contextlib import nullcontext
from pathlib import Path

import gi

gi.require_version("GExiv2", "0.10")
gi.require_version("Gdk", "4.0")
gi.require_version("GdkPixbuf", "2.0")
gi.require_version("Gio", "2.0")
from gi.repository import Gdk, GdkPixbuf, GExiv2, Gio  # noqa: E402

try:
    # 本机 GI 命名空间是 Gly（glycin 的 GI 绑定）；缺失时退到 Gdk.Texture。
    gi.require_version("Gly", "2")
    from gi.repository import Gly  # noqa: E402
except Exception:  # pragma: no cover - 取决于本机安装
    Gly = None  # type: ignore[assignment]
from PIL import Image, ImageOps  # noqa: E402

from ..core import formats  # noqa: E402
from ..core.models import MediaKind

__all__ = [
    "DEFAULT_EDGE",
    "classify",
    "decode_heavy",
    "extract_preview",
    "generate",
]

DEFAULT_EDGE = 256

_PHOTO_EXTS = frozenset(formats.PHOTO_EXTS)
_RAW_EXTS = frozenset(formats.RAW_EXTS)
_VIDEO_EXTS = frozenset(formats.VIDEO_EXTS)
_JPEG_EXTS = frozenset({"jpg", "jpeg"})
# 这些格式交给 GTK4/Glycin 解码；本机的 GdkPixbuf 也带对应加载器，作为退路。
_GTK_IMAGE_EXTS = frozenset({"heic", "heif", "hif", "avif", "jxl"})

# PreviewImage 里超过这个边长的预览，除非没有更小的可选，否则不整张解码。
_PREVIEW_EDGE_CAP = 2048

# 外部解码器的单次超时，避免损坏文件把工作线程永远占住。
_DECODE_TIMEOUT = 60

# EXIF Orientation -> Pillow 的转置操作（1 为正常，不转置）。
_ORIENTATION_TRANSPOSE = {
    2: Image.Transpose.FLIP_LEFT_RIGHT,
    3: Image.Transpose.ROTATE_180,
    4: Image.Transpose.FLIP_TOP_BOTTOM,
    5: Image.Transpose.TRANSPOSE,
    6: Image.Transpose.ROTATE_270,
    7: Image.Transpose.TRANSVERSE,
    8: Image.Transpose.ROTATE_90,
}


def classify(path: Path, kind: MediaKind | None = None) -> str:
    """返回 "photo" 或 "heavy"（辅助函数；服务按 kind 路由，RAW 的预览在照片队列）。"""
    if kind is None:
        kind = formats.classify(Path(path).name)
    if kind in (MediaKind.RAW, MediaKind.VIDEO):
        return "heavy"
    return "photo"


def _gate(full_decode_gate: object | None):
    """整图解码闸门；None 时不限流。"""
    return nullcontext() if full_decode_gate is None else full_decode_gate


def extract_preview(
    path: Path,
    edge: int = DEFAULT_EDGE,
    full_decode_gate: object | None = None,
) -> bytes | None:
    """只取文件内嵌的 EXIF 缩略图/预览图（GExiv2）；没有或失败返回 None。

    内嵌预览通常很小，不属于整图解码，不使用 full_decode_gate（参数仅为统一接口）。
    """
    try:
        if edge is None or edge <= 0:
            return None
        return _embedded_preview(Path(path), edge)
    except Exception:
        return None


def decode_heavy(
    path: Path,
    kind: MediaKind | None,
    edge: int = DEFAULT_EDGE,
    full_decode_gate: object | None = None,
) -> bytes | None:
    """RAW 半尺寸解码 / 视频抽帧。由调度保证并发为 1，不使用 full_decode_gate。"""
    try:
        path = Path(path)
        if edge is None or edge <= 0:
            return None
        if kind is None:
            kind = formats.classify(path.name)
        ext = formats.extension_of(path.name)
        if kind is MediaKind.VIDEO:
            if ext not in _VIDEO_EXTS:
                return None
            return _video_frame(path, edge)
        if kind is MediaKind.RAW:
            if ext not in _RAW_EXTS:
                return None
            return _raw_half_decode(path, edge)
        return None
    except Exception:
        return None


def generate(
    path: Path,
    kind: MediaKind | None,
    edge: int = DEFAULT_EDGE,
    full_decode_gate: object | None = None,
) -> bytes | None:
    """生成缩略图，返回 PNG 字节；失败或不支持的格式返回 None。

    kind 为 None 时按扩展名判断（formats.classify）。本函数是同步的、可能很慢，
    由 ThumbnailService 在工作线程里调用；不依赖 GTK 主循环，便于测试。
    """
    try:
        path = Path(path)
        if edge is None or edge <= 0:
            return None
        if kind is None:
            kind = formats.classify(path.name)
        if kind is None:
            return None
        ext = formats.extension_of(path.name)

        if kind is MediaKind.VIDEO:
            if ext not in _VIDEO_EXTS:
                return None
            return decode_heavy(path, kind, edge, full_decode_gate)
        if kind is MediaKind.RAW:
            if ext not in _RAW_EXTS:
                return None
            data = extract_preview(path, edge, full_decode_gate)
            if data is not None:
                return data
            return decode_heavy(path, kind, edge, full_decode_gate)
        if kind is MediaKind.PHOTO:
            if ext not in _PHOTO_EXTS:
                return None
            data = extract_preview(path, edge, full_decode_gate)
            if data is not None:
                return data
            # JPEG 的缩放解码：Pillow draft 走 libjpeg 的 DCT 缩放，不是整图解码，不套闸门。
            if ext in _JPEG_EXTS:
                data = _pillow_draft_jpeg(path, edge)
                if data is not None:
                    return data
            if ext in _GTK_IMAGE_EXTS:
                data = _gly_decode(path, edge, full_decode_gate)
                if data is not None:
                    return data
                data = _gtk_texture_decode(path, edge, full_decode_gate)
                if data is not None:
                    return data
                data = _pixbuf_decode(path, edge, full_decode_gate)
                if data is not None:
                    return data
                return _pillow_from_file(path, edge, full_decode_gate)
            data = _pixbuf_decode(path, edge, full_decode_gate)
            if data is not None:
                return data
            return _pillow_from_file(path, edge, full_decode_gate)
        return None
    except Exception:
        # 任何异常都按失败处理；缩略图失败不影响导入（4.8）。
        return None


# ---------------------------------------------------------------- 通用小工具


def _fit(width: int, height: int, edge: int) -> tuple[int, int]:
    """等比缩到长边不超过 edge；不放大。"""
    long_edge = max(width, height)
    if long_edge <= edge:
        return width, height
    ratio = edge / long_edge
    return max(1, round(width * ratio)), max(1, round(height * ratio))


def _orientation_of(meta: GExiv2.Metadata) -> int:
    """读主文件的 EXIF Orientation，返回 1..8（缺失/异常时为 1）。"""
    try:
        orientation = meta.try_get_orientation()
        value = int(getattr(orientation, "value", orientation))
        return value if 1 <= value <= 8 else 1
    except Exception:
        return 1


def _orientation_for_file(path: Path) -> int:
    try:
        meta = GExiv2.Metadata()
        meta.open_path(str(path))
        return _orientation_of(meta)
    except Exception:
        return 1


def _pillow_to_png(image: Image.Image, edge: int, orientation: int) -> bytes | None:
    """按 EXIF Orientation 转正、缩到 edge 内，再编码为 PNG。"""
    try:
        if orientation != 1:
            transpose = _ORIENTATION_TRANSPOSE.get(orientation)
            if transpose is not None:
                image = image.transpose(transpose)
        if max(image.size) > edge:
            image.thumbnail((edge, edge), Image.Resampling.LANCZOS)
        if image.mode not in ("1", "L", "LA", "P", "RGB", "RGBA"):
            image = image.convert("RGB")
        out = io.BytesIO()
        image.save(out, "PNG")
        return out.getvalue()
    except Exception:
        return None


def _pillow_from_bytes(data: bytes, edge: int, orientation: int) -> bytes | None:
    try:
        image = Image.open(io.BytesIO(data))
        image.load()
        return _pillow_to_png(image, edge, orientation)
    except Exception:
        return None


def _pillow_from_file(
    path: Path, edge: int, full_decode_gate: object | None = None
) -> bytes | None:
    """Pillow 最后兜底：自己读 EXIF Orientation。"""
    try:
        with _gate(full_decode_gate):
            image = Image.open(path)
            image.load()
            image = ImageOps.exif_transpose(image)
            return _pillow_to_png(image, edge, 1)
    except Exception:
        return None


def _pillow_draft_jpeg(path: Path, edge: int) -> bytes | None:
    """JPEG 的缩放解码：Pillow draft 用 libjpeg 的 DCT 缩放，不做整图解码。

    draft 对非 JPEG 是 no-op，所以只在调用方确认是 JPEG 时使用；
    结果再按 EXIF Orientation 转正并缩到 edge。不走整图解码闸门。
    """
    try:
        image = Image.open(path)
        # 扩展名可能是 .jpg 但内容不是 JPEG；非 JPEG 的 draft 是 no-op，不能借此绕过闸门。
        if image.format != "JPEG":
            return None
        image.draft("RGB", (edge, edge))
        image.load()
        image = ImageOps.exif_transpose(image)
        return _pillow_to_png(image, edge, 1)
    except Exception:
        return None


# ---------------------------------------------------------------- 内嵌缩略图/预览图


def _choose_preview(
    properties: list[GExiv2.PreviewProperties], edge: int
) -> GExiv2.PreviewProperties | None:
    """在多个内嵌预览里挑一个适合解码的：优先能覆盖目标边长又不至于太大。"""
    entries: list[tuple[int, GExiv2.PreviewProperties]] = []
    for prop in properties:
        try:
            width = prop.get_width()
            height = prop.get_height()
        except Exception:
            continue
        if width > 0 and height > 0:
            entries.append((max(width, height), prop))
    if not entries:
        return None
    cap = max(_PREVIEW_EDGE_CAP, edge)
    in_range = [entry for entry in entries if edge <= entry[0] <= cap]
    if in_range:
        return min(in_range, key=lambda entry: entry[0])[1]
    below = [entry for entry in entries if entry[0] < edge]
    if below:
        return max(below, key=lambda entry: entry[0])[1]
    above = [entry for entry in entries if entry[0] > cap]
    if above:
        return min(above, key=lambda entry: entry[0])[1]
    return None


def _embedded_preview(path: Path, edge: int) -> bytes | None:
    """取文件内嵌的 EXIF 缩略图/预览图（GExiv2）；没有或解码失败时返回 None。"""
    try:
        meta = GExiv2.Metadata()
        meta.open_path(str(path))
        orientation = _orientation_of(meta)
    except Exception:
        return None

    data: bytes | None = None
    try:
        properties = meta.get_preview_properties() or []
        chosen = _choose_preview(properties, edge)
        if chosen is not None:
            image = meta.try_get_preview_image(chosen)
            if image is not None:
                data = bytes(image.get_data())
    except Exception:
        data = None

    if data:
        result = _pillow_from_bytes(data, edge, orientation)
        if result is not None:
            return result

    # 有些文件只有 EXIF 缩略图、不列在 preview properties 里。
    try:
        thumbnail = meta.get_exif_thumbnail()
        if thumbnail:
            return _pillow_from_bytes(bytes(thumbnail), edge, orientation)
    except Exception:
        pass
    return None


# ---------------------------------------------------------------- 普通图片


def _pixbuf_png(pixbuf: GdkPixbuf.Pixbuf) -> bytes | None:
    try:
        ok, data = pixbuf.save_to_bufferv("png", [], [])
        return bytes(data) if ok else None
    except Exception:
        return None


def _scale_pixbuf(pixbuf: GdkPixbuf.Pixbuf, edge: int) -> GdkPixbuf.Pixbuf:
    width, height = pixbuf.get_width(), pixbuf.get_height()
    if max(width, height) <= edge:
        return pixbuf
    new_width, new_height = _fit(width, height, edge)
    return pixbuf.scale_simple(
        new_width, new_height, GdkPixbuf.InterpType.BILINEAR
    )


def _pixbuf_get_file_info(path: Path):
    return GdkPixbuf.Pixbuf.get_file_info(str(path))


def _pixbuf_at_scale(path: Path, width: int, height: int):
    return GdkPixbuf.Pixbuf.new_from_file_at_scale(str(path), width, height, True)


def _pixbuf_from_file(path: Path):
    return GdkPixbuf.Pixbuf.new_from_file(str(path))


def _pixbuf_finalize(pixbuf: GdkPixbuf.Pixbuf, edge: int) -> bytes | None:
    """转正、兜底缩到 edge 内、编码 PNG。"""
    try:
        try:
            oriented = pixbuf.apply_embedded_orientation()
        except Exception:
            oriented = None
        if oriented is not None:
            pixbuf = oriented
        if max(pixbuf.get_width(), pixbuf.get_height()) > edge:
            pixbuf = _scale_pixbuf(pixbuf, edge)
        return _pixbuf_png(pixbuf)
    except Exception:
        return None


def _pixbuf_decode(
    path: Path, edge: int, full_decode_gate: object | None = None
) -> bytes | None:
    """普通图片的 GdkPixbuf 路径。

    本机实测 GdkPixbuf 的 at-scale 对常见照片格式都不是真正的缩放解码（is_scalable()
    也不可靠），所以这里统一按整图解码进闸门；JPEG 的真正缩放解码在更前面走 Pillow draft。
    """
    try:
        width = height = 0
        try:
            info = _pixbuf_get_file_info(path)
            width, height = int(info[1]), int(info[2])
        except Exception:
            width = height = 0

        with _gate(full_decode_gate):
            try:
                if width > 0 and height > 0:
                    try:
                        pixbuf = _pixbuf_at_scale(path, *_fit(width, height, edge))
                    except Exception:
                        pixbuf = _pixbuf_from_file(path)
                        pixbuf = _scale_pixbuf(pixbuf, edge)
                else:
                    pixbuf = _pixbuf_from_file(path)
                    pixbuf = _scale_pixbuf(pixbuf, edge)
                return _pixbuf_finalize(pixbuf, edge)
            except Exception:
                return None
    except Exception:
        return None


# ---------------------------------------------------------------- HEIF/JXL/AVIF（GTK4/Glycin）


def _gly_decode(
    path: Path, edge: int, full_decode_gate: object | None = None
) -> bytes | None:
    """用 Gly.Loader（Glycin）解码 HEIF/JXL/AVIF。

    2.2.6 的 Gly.FrameRequest.set_scale 对光栅格式暂时无效（只有 SVG 加载器遵守），
    这里仍然传上限，将来加载器支持后可以直接受益。整条路径都是整图解码，进闸门。
    """
    if Gly is None:
        return None
    try:
        with _gate(full_decode_gate):
            loader = Gly.Loader.new(Gio.File.new_for_path(str(path)))
            # 默认就会应用方向变换；显式写明，避免以后默认值变化。
            loader.set_apply_transformations(True)
            # 不透明图用 RGB、带 alpha 的用 RGBA，避免无谓多占 25% 内存。
            loader.set_accepted_memory_formats(
                Gly.MemoryFormatSelection.R8G8B8
                | Gly.MemoryFormatSelection.R8G8B8A8
            )
            image = loader.load()
            request = Gly.FrameRequest.new()
            request.set_scale(edge, edge)
            frame = image.get_specific_frame(request)
            width, height = frame.get_width(), frame.get_height()
            stride = frame.get_stride()
            memory_format = frame.get_memory_format()
            if memory_format == Gly.MemoryFormat.R8G8B8A8:
                has_alpha = True
            elif memory_format == Gly.MemoryFormat.R8G8B8:
                has_alpha = False
            else:
                return None
            # 直接把 Glycin 的共享帧缓冲交给 GdkPixbuf，不经过 Python bytes/Pillow 的二次拷贝。
            pixbuf = GdkPixbuf.Pixbuf.new_from_bytes(
                frame.get_buf_bytes(),
                GdkPixbuf.Colorspace.RGB,
                has_alpha,
                8,
                width,
                height,
                stride,
            )
            # Glycin 已经按方向变换转正。
            if max(width, height) > edge:
                pixbuf = _scale_pixbuf(pixbuf, edge)
            return _pixbuf_png(pixbuf)
    except Exception:
        return None


def _gtk_texture_decode(
    path: Path, edge: int, full_decode_gate: object | None = None
) -> bytes | None:
    """用 GTK4 的图像加载入口（内部走 Glycin）整图解码后缩小；整条路径进闸门。"""
    try:
        orientation = _orientation_for_file(path)
        with _gate(full_decode_gate):
            texture = Gdk.Texture.new_from_filename(str(path))
            width, height = texture.get_width(), texture.get_height()
            downloader = Gdk.TextureDownloader.new(texture)
            downloader.set_format(Gdk.MemoryFormat.R8G8B8A8)
            data, stride = downloader.download_bytes()
            pixels = data.get_data()
            image = Image.frombytes(
                "RGBA", (width, height), pixels, "raw", "RGBA", stride, 1
            )
            return _pillow_to_png(image, edge, orientation)
    except Exception:
        return None


# ---------------------------------------------------------------- RAW


def _load_ppm(path: Path) -> Image.Image:
    image = Image.open(path)
    image.load()
    return image


def _dcraw_half(path: Path, edge: int) -> bytes | None:
    """libraw 的 dcraw_half：半尺寸解码，输出 PPM；它自己会应用 EXIF Orientation。

    在系统临时目录里放一个指向源文件的符号链接再调用，确保不会往源目录写文件。
    """
    executable = shutil.which("dcraw_half")
    if executable is None:
        return None
    try:
        with tempfile.TemporaryDirectory(prefix="aki-thumb-raw-") as tmp:
            temp_dir = Path(tmp)
            link = temp_dir / path.name
            try:
                os.symlink(os.path.abspath(path), link)
            except OSError:
                return None
            try:
                result = subprocess.run(
                    [executable, os.path.join(".", link.name)],
                    cwd=temp_dir,
                    stdin=subprocess.DEVNULL,
                    capture_output=True,
                    timeout=_DECODE_TIMEOUT,
                )
            except (OSError, subprocess.SubprocessError):
                return None
            if result.returncode != 0:
                return None
            output = temp_dir / (link.name + ".ppm")
            if not output.is_file():
                candidates = sorted(temp_dir.glob("*.ppm"))
                if not candidates:
                    return None
                output = candidates[0]
            try:
                image = _load_ppm(output)
            except Exception:
                return None
            # dcraw_half 已按 Orientation 旋转，这里不再转置。
            return _pillow_to_png(image, edge, 1)
    except Exception:
        return None


def _gegl_raw_load(path: Path, edge: int) -> bytes | None:
    """GEGL 的 gegl:raw-load 兜底；它不自动旋转，需要自己按 EXIF Orientation 转正。"""
    executable = shutil.which("gegl")
    if executable is None:
        return None
    try:
        orientation = _orientation_for_file(path)
        with tempfile.TemporaryDirectory(prefix="aki-thumb-raw-") as tmp:
            output = Path(tmp) / "thumb.png"
            graph = (
                '<gegl><node operation="gegl:raw-load"><params><param name="path">'
                + xml.sax.saxutils.escape(os.path.abspath(path))
                + "</param></params></node></gegl>"
            )
            try:
                result = subprocess.run(
                    [executable, "-x", graph, "-o", str(output)],
                    stdin=subprocess.DEVNULL,
                    capture_output=True,
                    timeout=_DECODE_TIMEOUT,
                )
            except (OSError, subprocess.SubprocessError):
                return None
            if result.returncode != 0 or not output.is_file():
                return None
            try:
                image = Image.open(output)
                image.load()
            except Exception:
                return None
            return _pillow_to_png(image, edge, orientation)
    except Exception:
        return None


def _raw_half_decode(path: Path, edge: int) -> bytes | None:
    # 先走 libraw 的 dcraw_half（真正的半尺寸解码）；不可用时再退到 GEGL。
    data = _dcraw_half(path, edge)
    if data is not None:
        return data
    return _gegl_raw_load(path, edge)


# ---------------------------------------------------------------- 视频


def _probe_duration(path: Path) -> float | None:
    executable = shutil.which("ffprobe")
    if executable is None:
        return None
    try:
        result = subprocess.run(
            [
                executable,
                "-v",
                "error",
                "-show_entries",
                "format=duration",
                "-of",
                "default=noprint_wrappers=1:nokey=1",
                str(path),
            ],
            stdin=subprocess.DEVNULL,
            capture_output=True,
            text=True,
            timeout=30,
        )
        if result.returncode != 0:
            return None
        lines = [line.strip() for line in result.stdout.splitlines() if line.strip()]
        if not lines:
            return None
        duration = float(lines[0])
        return duration if duration > 0 else None
    except Exception:
        return None


def _ffmpeg_extract(path: Path, edge: int, timestamp: float | None) -> bytes | None:
    executable = shutil.which("ffmpeg")
    if executable is None:
        return None
    scale = (
        f"scale='min({edge},iw)':'min({edge},ih)':"
        "force_original_aspect_ratio=decrease"
    )
    command = [
        executable,
        "-hide_banner",
        "-loglevel",
        "error",
        "-nostdin",
    ]
    if timestamp is not None:
        command += ["-ss", f"{timestamp:.3f}"]
    command += [
        "-i",
        str(path),
        "-frames:v",
        "1",
        "-an",
        "-vf",
        scale,
        "-f",
        "image2pipe",
        "-vcodec",
        "png",
        "-",
    ]
    try:
        result = subprocess.run(
            command,
            stdin=subprocess.DEVNULL,
            capture_output=True,
            timeout=_DECODE_TIMEOUT,
        )
    except (OSError, subprocess.SubprocessError):
        return None
    if result.returncode != 0 or not result.stdout:
        return None
    return result.stdout


def _video_frame(path: Path, edge: int) -> bytes | None:
    """ffmpeg 抽一帧：优先第 1 秒（不足 1 秒取中点），定位/解码失败则从开头取第一帧。"""
    duration = _probe_duration(path)
    timestamp = duration / 2 if duration is not None and duration < 1 else 1.0
    data = _ffmpeg_extract(path, edge, timestamp)
    result = _pillow_from_bytes(data, edge, 1) if data else None
    if result is not None:
        return result
    data = _ffmpeg_extract(path, edge, None)
    return _pillow_from_bytes(data, edge, 1) if data else None
