"""EXIF / 容器时间读取（4.3、7）。

- 照片：GExiv2（进程内，快）为主，exiftool 兜底。
- 视频：exiftool 读创建时间和时区偏移标签；视频多时用 exiftool 的批量模式。
  ffprobe 和 pymediainfo 看不到偏移标签，不要用它们判断容器时间属于哪一种。
"""

from __future__ import annotations

from collections.abc import Callable, Mapping, Sequence
from pathlib import Path
from typing import Protocol

from ..core.cancel import CancelToken
from ..core.models import RawTime


class TimeReader(Protocol):
    """扫描器用的时间读取接口；测试里可以换成假实现。"""

    def read_photo_times(self, paths: Sequence[Path]) -> Mapping[Path, RawTime]:
        """读照片（普通图片和 RAW）的 EXIF 时间：DateTimeOriginal，其次 CreateDate。"""
        ...

    def read_video_times(
        self,
        paths: Sequence[Path],
        *,
        on_progress: Callable[[int, int], None] | None = None,
        cancel: CancelToken | None = None,
    ) -> Mapping[Path, RawTime]:
        """读视频容器创建时间。"""
        ...


def default_reader() -> TimeReader:
    """本机实现：photo.read_photo_times + video.read_video_times。"""
    raise NotImplementedError


def read_time(path: Path) -> RawTime | None:
    """读单个文件的时间：按扩展名走照片或视频路径。供冲突判定读目标里已有的文件用（4.6）。"""
    raise NotImplementedError


__all__ = ["TimeReader", "default_reader", "read_time"]

