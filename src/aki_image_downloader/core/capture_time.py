"""拍摄时间的判定与时间偏移补正（4.3、4.4）。

扫描阶段只保存原始时间戳（RawTime）；这里按当前设置把它解析成 CaptureTime：
合法性检查、容器时间的时区换算、时间偏移。改了系统时区或时间偏移后重新 resolve 即可，不必重新扫描。
所有函数都是纯函数，不读文件。
"""

from __future__ import annotations

import re
from collections.abc import Iterable
from datetime import datetime, timedelta, timezone, tzinfo

from .formats import extension_of
from .models import (
    CaptureTime,
    MediaFile,
    MediaKind,
    OffsetScope,
    RawTime,
    TimeOffsetSetting,
    TimeSource,
)

MIN_CAPTURE_TIME = datetime(1980, 1, 1)


def _add_one_year(value: datetime) -> datetime:
    year = value.year + 1
    if year > datetime.max.year:
        return datetime.max
    try:
        return value.replace(year=year)
    except ValueError:  # 2 月 29 日加一年
        return value.replace(year=year, day=28)


def is_valid_capture_time(value: datetime, now: datetime | None = None) -> bool:
    """合法范围：1980-01-01 至 当前时间 + 1 年；范围外（含 0、1970-01-01）视为非法（4.3）。"""
    if value.tzinfo is not None:
        value = value.replace(tzinfo=None)
    if now is None:
        now = datetime.now()
    elif now.tzinfo is not None:
        now = now.replace(tzinfo=None)
    return MIN_CAPTURE_TIME <= value <= _add_one_year(now)


# EXIF / 容器时间文本：日期可用 : - / . 分隔，日期与时间用空白、T 或 _ 分隔，
# 时间可用 : . - 分隔；允许小数秒（忽略）和尾随时区后缀（忽略）。
_DATETIME_TEXT_RE = re.compile(
    r"^\s*"
    r"(?P<y>[0-9]{4})[:/\-.](?P<mo>[0-9]{1,2})[:/\-.](?P<d>[0-9]{1,2})"
    r"[ T_]+"
    r"(?P<h>[0-9]{1,2})[:.\-](?P<mi>[0-9]{1,2})[:.\-](?P<s>[0-9]{1,2})"
    r"(?:[.,][0-9]+)?"
    r"\s*(?:[Zz]|[+-][0-9]{2}(?::?[0-9]{2})?)?\s*$"
)


def _datetime_from_match(match: re.Match[str]) -> datetime | None:
    try:
        return datetime(
            int(match["y"]),
            int(match["mo"]),
            int(match["d"]),
            int(match["h"]),
            int(match["mi"]),
            int(match["s"]),
        )
    except ValueError:
        return None


def parse_exif_datetime(text: str) -> datetime | None:
    """解析 EXIF 时间（"YYYY:MM:DD HH:MM:SS"），非法返回 None。

    忽略 EXIF 的时区标签，一律按相机本地时间解释。
    """
    if not isinstance(text, str):
        return None
    match = _DATETIME_TEXT_RE.fullmatch(text)
    if match is None:
        return None
    return _datetime_from_match(match)


# 文件名中的日期时间。前面的 (?<![0-9]) 保证不会从一串数字中间截出日期；
# 时间后面允许继续跟数字，以容纳 PXL_20240101_123456789 这类毫秒后缀。
_COMPACT_FILENAME_RE = re.compile(
    r"(?<![0-9])(?P<y>[0-9]{4})(?P<mo>[0-9]{2})(?P<d>[0-9]{2})"
    r"[_-]?(?P<h>[0-9]{2})(?P<mi>[0-9]{2})(?P<s>[0-9]{2})"
)
_DASHED_FILENAME_RE = re.compile(
    r"(?<![0-9])(?P<y>[0-9]{4})-(?P<mo>[0-9]{2})-(?P<d>[0-9]{2})"
    r"[ _](?P<h>[0-9]{2})[-.](?P<mi>[0-9]{2})[-.](?P<s>[0-9]{2})"
)


def _filename_match(name: str) -> tuple[datetime, str] | None:
    candidates: list[tuple[int, datetime, str]] = []
    for regex in (_COMPACT_FILENAME_RE, _DASHED_FILENAME_RE):
        for match in regex.finditer(name):
            value = _datetime_from_match(match)
            if value is not None:
                candidates.append((match.start(), value, match.group(0)))
    if not candidates:
        return None
    candidates.sort(key=lambda item: item[0])
    _, value, text = candidates[0]
    return value, text


def filename_datetime(name: str) -> datetime | None:
    """文件名里的日期时间（4.3 第 4 条）：仅当文件名同时含日期和时间时采用。

    识别 YYYYMMDD[_-]?HHMMSS、YYYY-MM-DD[ _]HH[-.]MM[-.]SS；
    纯 8 位数字（如 12345678.jpg）不采用。非法返回 None。
    """
    found = _filename_match(name)
    return found[0] if found is not None else None


def fallback_raw_time(name: str) -> RawTime:
    """EXIF / 容器时间缺失时的原始时间：文件名里有日期时间 → FILENAME，否则 NONE。

    mtime 不在这里记录：resolve 按文件当前的 mtime 取。
    """
    found = _filename_match(name)
    if found is None:
        return RawTime(source=TimeSource.NONE)
    return RawTime(source=TimeSource.FILENAME, text=found[1])


def offset_applies(offset: TimeOffsetSetting, name: str, kind: MediaKind) -> bool:
    """时间偏移是否作用于这个文件（3.2）：所有 / 图片（含 RAW）/ 视频 / 自定义扩展名。"""
    if offset.scope == OffsetScope.ALL:
        return True
    if offset.scope == OffsetScope.IMAGE:
        return kind in (MediaKind.PHOTO, MediaKind.RAW)
    if offset.scope == OffsetScope.VIDEO:
        return kind == MediaKind.VIDEO
    if offset.scope == OffsetScope.CUSTOM:
        ext = extension_of(name)
        if not ext:
            return False
        custom = {
            item.lower().lstrip(".")
            for item in offset.custom_exts
            if item and item.lstrip(".")
        }
        return ext in custom
    return False


def _filename_values(text: str | None, name: str) -> list[datetime]:
    values: list[datetime] = []
    if text:
        value = filename_datetime(text)
        if value is not None:
            values.append(value)
    value = filename_datetime(name)
    if value is not None:
        values.append(value)
    return values


def _mtime_value(mtime_ns: int, local_tz: tzinfo) -> datetime | None:
    seconds, nanoseconds = divmod(mtime_ns, 1_000_000_000)
    try:
        value = datetime.fromtimestamp(seconds, tz=timezone.utc)
    except (OverflowError, OSError, ValueError):
        return None
    value += timedelta(microseconds=nanoseconds // 1000)
    return value.astimezone(local_tz).replace(tzinfo=None)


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
    if now is None:
        now = datetime.now()
    elif now.tzinfo is not None:
        now = now.replace(tzinfo=None)
    if local_tz is None:
        local_tz = datetime.now().astimezone().tzinfo

    value: datetime | None = None
    source = TimeSource.NONE

    if raw.source == TimeSource.EXIF:
        value = parse_exif_datetime(raw.text) if raw.text else None
        if value is not None and is_valid_capture_time(value, now):
            source = TimeSource.EXIF
        else:
            value = None
    elif raw.source == TimeSource.CONTAINER:
        value = parse_exif_datetime(raw.text) if raw.text else None
        if value is not None:
            if raw.offset is None:
                # 没有偏移信息：按规范是 UTC，换算到系统时区
                value = (
                    value.replace(tzinfo=timezone.utc)
                    .astimezone(local_tz)
                    .replace(tzinfo=None)
                )
            # 有偏移信息：直接用年月日时分秒，偏移标签本身忽略
            if is_valid_capture_time(value, now):
                source = TimeSource.CONTAINER
            else:
                value = None
    elif raw.source == TimeSource.FILENAME:
        for candidate in _filename_values(raw.text, name):
            if is_valid_capture_time(candidate, now):
                value = candidate
                source = TimeSource.FILENAME
                break

    # EXIF / 容器时间缺失或非法时，按 4.3 的顺序退到文件名
    if value is None and raw.source in (TimeSource.EXIF, TimeSource.CONTAINER):
        candidate = filename_datetime(name)
        if candidate is not None and is_valid_capture_time(candidate, now):
            value = candidate
            source = TimeSource.FILENAME

    # mtime 兜底；raw.source 为 NONE / MTIME 时也走这里
    if value is None:
        candidate = _mtime_value(mtime_ns, local_tz)
        if candidate is not None and is_valid_capture_time(candidate, now):
            value = candidate
            source = TimeSource.MTIME
        else:
            return CaptureTime(value=None, source=TimeSource.NONE, offset_applied=False)

    if offset_applies(offset, name, kind):
        hours = offset.effective_hours
        if hours != 0:
            shifted = value + timedelta(hours=hours)
            if is_valid_capture_time(shifted, now):
                return CaptureTime(value=shifted, source=source, offset_applied=True)
            # 偏移把时间推到合法范围外：按未知日期处理
            return CaptureTime(value=None, source=TimeSource.NONE, offset_applied=False)

    return CaptureTime(value=value, source=source, offset_applied=False)


def resolve_file(
    file: MediaFile,
    offset: TimeOffsetSetting,
    *,
    now: datetime | None = None,
    local_tz: tzinfo | None = None,
) -> CaptureTime:
    """resolve 的便捷封装：按文件的 raw_time、name、mtime_ns、kind 解析。"""
    return resolve(
        file.raw_time,
        name=file.name,
        mtime_ns=file.mtime_ns,
        kind=file.kind,
        offset=offset,
        now=now,
        local_tz=local_tz,
    )


def resolve_many(
    files: Iterable[MediaFile],
    offset: TimeOffsetSetting,
    *,
    now: datetime | None = None,
    local_tz: tzinfo | None = None,
) -> list[CaptureTime]:
    """按 files 的顺序逐个 resolve_file。"""
    return [
        resolve_file(file, offset, now=now, local_tz=local_tz)
        for file in files
    ]


_CUSTOM_EXT_SPLIT_RE = re.compile(r"[,，\s]+")
_CUSTOM_EXT_RE = re.compile(r"[a-z0-9][a-z0-9+_-]*")


def parse_custom_exts(text: str) -> tuple[str, ...]:
    """解析"自定义使用时间戳补正的媒体类型"文本框（3.2）。

    逗号（中英文）或空白分隔，忽略点号前缀和大小写，结果去重、保持输入顺序。
    格式不对时抛 ValueError，消息可直接显示给用户。
    """
    result: list[str] = []
    seen: set[str] = set()
    for raw_token in _CUSTOM_EXT_SPLIT_RE.split(text.strip()):
        if not raw_token:
            continue
        token = raw_token[1:] if raw_token.startswith(".") else raw_token
        token = token.lower()
        if not token:
            raise ValueError(
                f"自定义媒体类型格式错误：“{raw_token}”不是有效的扩展名。"
                "请填写以逗号分隔的扩展名，例如 jpg, cr3, mp4。"
            )
        if _CUSTOM_EXT_RE.fullmatch(token) is None:
            raise ValueError(
                f"自定义媒体类型格式错误：“{raw_token}”不是有效的扩展名。"
                "扩展名只能包含字母、数字、连字符、下划线和加号，例如 jpg, cr3, mp4。"
            )
        if token not in seen:
            seen.add(token)
            result.append(token)
    return tuple(result)


__all__ = [
    "MIN_CAPTURE_TIME",
    "TimeSource",
    "fallback_raw_time",
    "filename_datetime",
    "is_valid_capture_time",
    "offset_applies",
    "parse_custom_exts",
    "parse_exif_datetime",
    "resolve",
    "resolve_file",
    "resolve_many",
]
