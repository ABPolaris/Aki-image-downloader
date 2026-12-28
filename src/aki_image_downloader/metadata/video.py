"""视频容器创建时间（4.3）。

用 exiftool 读：DateTimeOriginal、CreateDate、MediaCreateDate 依次取第一个有且合法的。
偏移信息看与选中字段对应的标签（DateTimeOriginal→OffsetTimeOriginal，
CreateDate→OffsetTimeDigitized，MediaCreateDate→OffsetTime）；这些都没有时再看自带偏移的
QuickTime ©day。

RawTime 的约定：
- text：选中字段的原始时间字符串（可能自带偏移后缀，如 "+08:00"）。
- offset：容器带偏移信息时为偏移值（非 None）；没有任何偏移信息时为 None，
  此时 text 是按 UTC 标注的时间。不要用 mtime 去判别属于哪一种。
- field：选中的标签名。
其他容器（MTS、AVI、MKV、MXF 等）按同一条规则取 exiftool 能读到的时间字段和偏移标签；
读不到就返回 None，由调用方走文件名日期、mtime。
"""

from __future__ import annotations

import logging
import re
from collections.abc import Callable, Mapping, Sequence
from datetime import datetime
from pathlib import Path

from ..core.cancel import Cancelled, CancelToken
from ..core.capture_time import is_valid_capture_time, parse_exif_datetime
from ..core.models import RawTime, TimeSource

logger = logging.getLogger(__name__)

# 创建时间字段及对应的偏移标签，按尝试顺序
_VIDEO_TIME_FIELDS: tuple[tuple[str, str], ...] = (
    ("DateTimeOriginal", "OffsetTimeOriginal"),
    ("CreateDate", "OffsetTimeDigitized"),
    ("MediaCreateDate", "OffsetTime"),
)
_OFFSET_FIELD: dict[str, str] = dict(_VIDEO_TIME_FIELDS)
# exiftool 批量读取时请求的标签（ContentCreateDate 即 QuickTime ©day）
_VIDEO_TAGS: tuple[str, ...] = (
    "-DateTimeOriginal",
    "-CreateDate",
    "-MediaCreateDate",
    "-OffsetTimeOriginal",
    "-OffsetTimeDigitized",
    "-OffsetTime",
    "-ContentCreateDate",
)

_NUMERIC_OFFSET_SUFFIX_RE = re.compile(r"([+-]\d{2}:?\d{2})\s*$")


def _text_offset(text: str) -> str | None:
    """字段文本自带的数字偏移后缀（如 "+08:00"）；"Z" 不算本地偏移。"""
    match = _NUMERIC_OFFSET_SUFFIX_RE.search(text)
    return match.group(1) if match is not None else None


def _tag_offset(value: object) -> str | None:
    """OffsetTime* 标签的值；空或 "Z" 表示没有本地偏移信息。"""
    if not isinstance(value, str):
        return None
    stripped = value.strip()
    if not stripped or stripped in ("Z", "z"):
        return None
    return stripped


def _day_offset(value: object) -> str | None:
    """QuickTime ©day（ContentCreateDate）自带数字偏移时返回它。"""
    if not isinstance(value, str):
        return None
    match = _NUMERIC_OFFSET_SUFFIX_RE.search(value)
    return match.group(1) if match is not None else None


def _raw_time_from_record(
    record: Mapping[str, object],
    *,
    now: datetime | None = None,
) -> RawTime | None:
    """从一条 exiftool 记录里按 4.3 取出容器时间。"""
    if now is None:
        now = datetime.now()
    field: str | None = None
    text: str | None = None
    for candidate, _offset_tag in _VIDEO_TIME_FIELDS:
        value = record.get(candidate)
        if not isinstance(value, str) or not value:
            continue
        parsed = parse_exif_datetime(value)
        if parsed is None:
            continue
        if not is_valid_capture_time(parsed, now):
            continue
        field = candidate
        text = value
        break
    if field is None or text is None:
        return None

    offset = _text_offset(text)
    if offset is None:
        offset = _tag_offset(record.get(_OFFSET_FIELD[field]))
    if offset is None:
        offset = _day_offset(record.get("ContentCreateDate"))
    if offset is None:
        # 少数 exiftool 版本/输出模式会把 ©day 原样作为键名
        offset = _day_offset(record.get("©day"))
    return RawTime(source=TimeSource.CONTAINER, text=text, offset=offset, field=field)


def read_video_time(path: Path) -> RawTime | None:
    """读单个视频文件的容器创建时间。"""
    try:
        from . import exiftool_records

        records = exiftool_records([path], _VIDEO_TAGS)
        record = records.get(0)
        if record is None:
            return None
        return _raw_time_from_record(record)
    except Exception:
        logger.debug("读取视频时间失败：%s", path, exc_info=True)
        return None


def read_video_times(
    paths: Sequence[Path],
    *,
    on_progress: Callable[[int, int], None] | None = None,
    cancel: CancelToken | None = None,
) -> Mapping[Path, RawTime]:
    """用 exiftool 的批量模式读多个视频文件；读不到的文件不出现在结果里。

    文件很多时仍要有进度和取消。取消时抛 core.cancel.Cancelled。
    """
    unique = list(dict.fromkeys(paths))
    if not unique:
        return {}
    from . import exiftool_records

    try:
        records = exiftool_records(
            unique,
            _VIDEO_TAGS,
            cancel=cancel,
            on_batch=on_progress,
        )
    except Cancelled:
        raise
    except Exception:
        logger.debug("批量读取视频时间失败", exc_info=True)
        return {}

    now = datetime.now()
    result: dict[Path, RawTime] = {}
    for index, record in records.items():
        if not 0 <= index < len(unique):
            continue
        try:
            raw = _raw_time_from_record(record, now=now)
        except Exception:
            logger.debug("解析视频时间失败：%s", unique[index], exc_info=True)
            continue
        if raw is not None:
            result[unique[index]] = raw
    return {path: result[path] for path in unique if path in result}
