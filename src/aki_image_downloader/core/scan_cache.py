"""扫描缓存（4.1）。

存每个设备一份：媒体文件的相对路径、大小、mtime、原始时间戳字符串及其来源。
不存派生结果。位置：$XDG_CACHE_HOME/aki-image-downloader/scan/<设备键>.json。
"""

from __future__ import annotations

from collections.abc import Iterable, Sequence
from dataclasses import dataclass
from pathlib import Path

from .models import DeviceCacheMode, RawTime, SourceDevice

MAX_TOTAL_BYTES = 50 * 1024 * 1024
MAX_DEVICES = 10


@dataclass(frozen=True, slots=True)
class CacheEntry:
    rel_path: str
    size: int
    mtime_ns: int
    raw_time: RawTime


def cache_mode_for(source: SourceDevice, online: Sequence[SourceDevice]) -> DeviceCacheMode:
    """决定 source 当前用哪份缓存（4.1、4.8）。

    没有其他同身份（identity_key 相同）的设备在线：persistent=True，key=identity_key()。
    有：persistent=False，key=block_device（会话内隔离，不读写持久缓存）。
    """
    raise NotImplementedError


class ScanCache:
    """持久扫描缓存，按设备键存取。

    load 时逐条校验：路径、大小、mtime 都没变的条目由调用方复用；载入时无法校验的（缺字段、
    类型不对）条目丢弃。save 原子写入。enforce_limits 按最近使用时间淘汰：总量不超过 50 MB，
    最多保留最近用过的 10 个设备。
    """

    def __init__(self, directory: Path | None = None) -> None:
        raise NotImplementedError

    def load(self, key: str) -> dict[str, CacheEntry]:
        """返回 {rel_path: CacheEntry}；没有缓存时返回空字典。"""
        raise NotImplementedError

    def save(self, key: str, entries: Iterable[CacheEntry]) -> None:
        raise NotImplementedError

    def clear(self) -> None:
        """清除全部扫描缓存（设置页的"清除扫描缓存"）。"""
        raise NotImplementedError

    def enforce_limits(self) -> None:
        raise NotImplementedError

