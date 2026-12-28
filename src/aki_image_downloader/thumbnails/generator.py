"""缩略图生成（4.8）。

方案：
- 照片：优先取文件内嵌的 EXIF 缩略图/预览图（GExiv2）。
- 没有内嵌缩略图的普通图片（JPEG、PNG、TIFF、WEBP、GIF、BMP 等）：按目标边长解码一次，
  优先用加载器的缩放解码（如 GdkPixbuf 的 at-scale）；加载器不支持时先整图解码再缩小。
- 没有内嵌预览的 RAW：用半尺寸解码（GEGL 的 raw-load 或 libraw 的 dcraw_half）。
- 视频：用 ffmpeg 抽一帧，定位到第 1 秒处（不足 1 秒取中点）；失败时在同一任务内改为从开头解第一帧。
- HEIF/JXL/AVIF：用 GTK4 的图像加载（glycin）。
- 其他格式、任何失败：返回 None。

约束：结果缩到固定边长后用完即弃，不保留原图；按 EXIF Orientation 旋转；
每个文件最多启动一次解码流程，失败不重试。
"""

from __future__ import annotations

from pathlib import Path

from ..core.models import MediaKind

DEFAULT_EDGE = 256


def generate(path: Path, kind: MediaKind | None, edge: int = DEFAULT_EDGE) -> bytes | None:
    """生成缩略图，返回 PNG 字节；失败或不支持的格式返回 None。

    kind 为 None 时按扩展名判断（formats.classify）。本函数是同步的、可能很慢，
    由 ThumbnailService 在工作线程里调用；不依赖 GTK 主循环，便于测试。
    """
    raise NotImplementedError

