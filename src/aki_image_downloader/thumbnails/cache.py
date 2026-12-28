"""缩略图缓存（4.8）。

放在 $XDG_CACHE_HOME/aki-image-downloader/thumbnails，绝不写到源设备。
键：跨会话设备身份 + 路径 + 大小 + mtime + 缩略图边长 + 程序版本。
有上限，超出按 LRU 淘汰。
"""

from __future__ import annotations

from pathlib import Path

from .. import __version__


def make_key(
    *,
    device_key: str,
    path: str,
    size: int,
    mtime_ns: int,
    edge: int,
    version: str = __version__,
) -> str:
    """缓存键（十六进制摘要）。"""
    raise NotImplementedError


class ThumbnailCache:
    """磁盘上的 LRU 缩略图缓存。"""

    def __init__(self, directory: Path | None = None, limit_bytes: int = 1 << 30) -> None:
        raise NotImplementedError

    def get(self, key: str) -> bytes | None:
        """取出 PNG 字节并刷新最近使用时间；没有时返回 None。"""
        raise NotImplementedError

    def put(self, key: str, data: bytes) -> None:
        """写入并淘汰超出上限的条目。写入失败（磁盘满等）时静默忽略。"""
        raise NotImplementedError

    def size_bytes(self) -> int:
        """当前占用（设置页只读显示）。"""
        raise NotImplementedError

    def clear(self) -> None:
        raise NotImplementedError

    def set_limit_bytes(self, n: int) -> None:
        """改上限并立即淘汰超出部分。"""
        raise NotImplementedError

