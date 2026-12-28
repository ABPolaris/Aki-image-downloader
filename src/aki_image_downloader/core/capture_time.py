"""拍摄时间的判定与时间偏移补正（4.3、4.4）。

扫描阶段只保存原始时间戳（RawTime）；这里按当前设置把它解析成 CaptureTime：
合法性检查、容器时间的时区换算、时间偏移。改了系统时区或时间偏移后重新 resolve 即可，不必重新扫描。
所有函数都是纯函数，不读文件。
"""

from __future__ import annotations

from collections.abc import Iterable
from datetime import datetime, tzinfo

from .models import CaptureTime, MediaFile, MediaKind, RawTime, TimeOffsetSetting, TimeSource

MIN_CAPTURE_TIME = datetime(1980, 1, 1)


def is_valid_capture_time(value: datetime, now: datetime | None = None) -> bool:
    """合法范围：1980-01-01 至 当前时间 + 1 年；范围外（含 0、1970-01-01）视为非法（4.3）。"""
    raise NotImplementedError


def parse_exif_datetime(text: str) -> datetime | None:
    """解析 EXIF 时间（"YYYY:MM:DD HH:MM:SS"），非法返回 None。

    忽略 EXIF 的时区标签，一律按相机本地时间解释。
    """
    raise NotImplementedError


def filename_datetime(name: str) -> datetime | None:
    """文件名里的日期时间（4.3 第 4 条）：仅当文件名同时含日期和时间时采用。

    识别 YYYYMMDD[_-]?HHMMSS、YYYY-MM-DD[ _]HH[-.]MM[-.]SS；
    纯 8 位数字（如 12345678.jpg）不采用。非法返回 None。
    """
    raise NotImplementedError


def fallback_raw_time(name: str) -> RawTime:
    """EXIF / 容器时间缺失时的原始时间：文件名里有日期时间 → FILENAME，否则 NONE。

    mtime 不在这里记录：resolve 按文件当前的 mtime 取。
    """
    raise NotImplementedError


def offset_applies(offset: TimeOffsetSetting, name: str, kind: MediaKind) -> bool:
    """时间偏移是否作用于这个文件（3.2）：所有 / 图片（含 RAW）/ 视频 / 自定义扩展名。"""
    raise NotImplementedError


def resolve(
    raw: RawTime,
    *,
    name: str,
    mtime_ns: int,
    kind: MediaKind,
    offset: TimeOffsetSetting,
    now: datetime | None = None,
    local_tz: tzinfo | None = None,
) -> CaptureTime:
    """按 4.3 的顺序解析出拍摄时间，再按 4.4 叠加时间偏移。

    - EXIF：按相机本地时间解析，忽略时区标签。
    - CONTAINER：raw.offset 非 None → 存的是相机本地时间，直接用年月日时分秒，偏移本身忽略；
      否则按 UTC 换算到系统时区（local_tz，默认取系统时区）。不用 mtime 判别属于哪一种。
    - FILENAME / MTIME：按来源取值；raw.source 为 NONE 时用 mtime。
    - 全部缺失或非法 → value=None（未知日期），source=NONE。
    - 偏移只在 offset_applies(...) 为真且生效偏移不为 0 时叠加；offset_applied 相应置位。
    """
    raise NotImplementedError


def resolve_file(
    file: MediaFile,
    offset: TimeOffsetSetting,
    *,
    now: datetime | None = None,
    local_tz: tzinfo | None = None,
) -> CaptureTime:
    """resolve 的便捷封装：按文件的 raw_time、name、mtime_ns、kind 解析。"""
    raise NotImplementedError


def resolve_many(
    files: Iterable[MediaFile],
    offset: TimeOffsetSetting,
    *,
    now: datetime | None = None,
    local_tz: tzinfo | None = None,
) -> list[CaptureTime]:
    """按 files 的顺序逐个 resolve_file。"""
    raise NotImplementedError


__all__ = [
    "MIN_CAPTURE_TIME",
    "TimeSource",
    "fallback_raw_time",
    "filename_datetime",
    "is_valid_capture_time",
    "offset_applies",
    "parse_exif_datetime",
    "resolve",
    "resolve_file",
    "resolve_many",
]

