"""缩略图服务：后台生成、并发控制、缓存、把结果送回主线程（4.8）。

并发：照片缩略图的并发数受设置限制；RAW 兜底解码和视频抽帧固定并发为 1，不受该设置影响。
"""

from __future__ import annotations

from collections.abc import Callable
from pathlib import Path

from .. import __version__
from ..core.models import MediaKind
from .cache import ThumbnailCache
from .generator import DEFAULT_EDGE


class ThumbnailService:
    """缩略图的后台服务。

    persistent=False（两张同身份的卡同时在线）时只用按块设备隔离的内存缓存，不读写磁盘缓存。
    同一个键失败后记下来，再次请求直接回调 None，不重试。
    """

    def __init__(
        self,
        cache: ThumbnailCache | None = None,
        *,
        photo_workers: int | None = None,
        version: str = __version__,
    ) -> None:
        raise NotImplementedError

    def request(
        self,
        path: Path,
        kind: MediaKind | None,
        *,
        size: int,
        mtime_ns: int,
        device_key: str,
        persistent: bool,
        callback: Callable[[bytes | None], None],
        edge: int = DEFAULT_EDGE,
    ) -> None:
        """异步生成缩略图。callback 在 GTK 主线程被调用，参数是 PNG 字节（失败为 None）。

        命中缓存时很快回调。调用方负责把字节转成图片控件要的东西。
        """
        raise NotImplementedError

    def set_photo_workers(self, n: int | None) -> None:
        """设置照片缩略图并发数；None 表示自动（CPU 核心数）。RAW 兜底和视频抽帧不受影响。"""
        raise NotImplementedError

    def set_limit_bytes(self, n: int) -> None:
        raise NotImplementedError

    def cache_size_bytes(self) -> int:
        raise NotImplementedError

    def clear(self) -> None:
        """清除缩略图缓存（设置页的"清除缩略图"）。"""
        raise NotImplementedError

    def shutdown(self) -> None:
        """停止工作线程（应用退出时）。"""
        raise NotImplementedError

