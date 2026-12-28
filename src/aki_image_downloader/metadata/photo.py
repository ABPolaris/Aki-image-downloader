"""照片的 EXIF 时间（4.3）。

GExiv2 为主（进程内，快），exiftool 兜底（格式覆盖最全）。
注意：GExiv2 要先 gi.require_version("GExiv2", "0.10") 再导入。
只读，不修改文件。
"""

from __future__ import annotations

import logging
import os
import warnings
from collections.abc import Iterable, Mapping, Sequence
from concurrent.futures import ThreadPoolExecutor
from datetime import datetime
from pathlib import Path

from ..core.capture_time import is_valid_capture_time, parse_exif_datetime
from ..core.models import RawTime, TimeSource

logger = logging.getLogger(__name__)

# GExiv2 的标签名，按尝试顺序；第二个是 EXIF 的 DateTimeDigitized（ExifTool 叫 CreateDate）
_GEXIVY_TAGS: tuple[tuple[str, str], ...] = (
    ("Exif.Photo.DateTimeOriginal", "DateTimeOriginal"),
    ("Exif.Photo.DateTimeDigitized", "CreateDate"),
)
# exiftool 兜底：只取 EXIF 组，与 GExiv2 看到的标签保持一致
_EXIFTOOL_TAGS: tuple[str, ...] = ("-EXIF:DateTimeOriginal", "-EXIF:CreateDate")
_EXIFTOOL_KEYS: tuple[tuple[str, str], ...] = (
    ("DateTimeOriginal", "DateTimeOriginal"),
    ("CreateDate", "CreateDate"),
)

_UNSET = object()
_gexivy_state: object = _UNSET


def _gexivy_module() -> object | None:
    """延迟加载 GExiv2；不可用时返回 None（结果缓存）。"""
    global _gexivy_state
    if _gexivy_state is not _UNSET:
        return _gexivy_state  # type: ignore[return-value]
    try:
        import gi

        gi.require_version("GExiv2", "0.10")
        from gi.repository import GExiv2

        _gexivy_state = GExiv2
    except Exception:
        logger.debug("GExiv2 不可用，改用 exiftool", exc_info=True)
        _gexivy_state = None
    return _gexivy_state  # type: ignore[return-value]


def _raw_from_values(
    values: Iterable[tuple[str, object]],
    now: datetime,
) -> RawTime | None:
    """第一个语法、日历、合法范围都通过的标签胜出（4.3）。"""
    for field, text in values:
        if not isinstance(text, str) or not text:
            continue
        parsed = parse_exif_datetime(text)
        if parsed is None:
            continue
        if not is_valid_capture_time(parsed, now):
            continue
        return RawTime(source=TimeSource.EXIF, text=text, field=field)
    return None


def _read_with_gexivy(path: Path, module: object) -> RawTime | None:
    try:
        metadata = module.Metadata.new()  # type: ignore[attr-defined]
    except Exception:
        return None
    try:
        metadata.open_path(os.fspath(path))
    except Exception:
        return None
    values: list[tuple[str, object]] = []
    # GExiv2 0.14 把取标签的接口都标成了 deprecated，这里只是读取，忽略警告。
    with warnings.catch_warnings():
        warnings.simplefilter("ignore", DeprecationWarning)
        for tag, field in _GEXIVY_TAGS:
            try:
                value = metadata.get_tag_string(tag)
            except Exception:
                continue
            values.append((field, value))
    return _raw_from_values(values, datetime.now())


def _photo_time_from_record(record: Mapping[str, object], now: datetime) -> RawTime | None:
    values = [(field, record.get(key)) for key, field in _EXIFTOOL_KEYS]
    return _raw_from_values(values, now)


def _read_photo_times_exiftool(paths: Sequence[Path]) -> Mapping[Path, RawTime]:
    if not paths:
        return {}
    from . import exiftool_records

    try:
        records = exiftool_records(paths, _EXIFTOOL_TAGS)
    except Exception:
        logger.debug("exiftool 读取照片时间失败", exc_info=True)
        return {}
    now = datetime.now()
    result: dict[Path, RawTime] = {}
    for index, record in records.items():
        if not 0 <= index < len(paths):
            continue
        raw = _photo_time_from_record(record, now)
        if raw is not None:
            result[paths[index]] = raw
    return result


def read_photo_time(path: Path) -> RawTime | None:
    """读单个照片文件的 EXIF 时间：DateTimeOriginal，其次 CreateDate（DateTimeDigitized）。

    没有可用标签时返回 None。不用 ModifyDate。RawTime.text 是原始字符串。
    """
    try:
        module = _gexivy_module()
        if module is not None:
            raw = _read_with_gexivy(path, module)
            if raw is not None:
                return raw
        fallback = _read_photo_times_exiftool([path])
        return fallback.get(path)
    except Exception:
        logger.debug("读取照片时间失败：%s", path, exc_info=True)
        return None


def _worker_count() -> int:
    cpus = os.cpu_count() or 1
    # 读卡器上主要是 I/O 等待，线程数比 CPU 核数放宽，但最多 32 个。
    return max(2, min(cpus, 32))


def read_photo_times(paths: Sequence[Path]) -> Mapping[Path, RawTime]:
    """并行读取多个照片文件；读不到的文件不出现在结果里。"""
    unique = list(dict.fromkeys(paths))
    if not unique:
        return {}

    results: dict[Path, RawTime] = {}
    module = _gexivy_module()
    if module is not None:
        try:
            with ThreadPoolExecutor(
                max_workers=_worker_count(), thread_name_prefix="aki-photo-time"
            ) as executor:
                for path, raw in zip(
                    unique,
                    executor.map(lambda item: _read_with_gexivy(item, module), unique),
                ):
                    if raw is not None:
                        results[path] = raw
        except Exception:
            logger.debug("并行读取照片时间出错，其余文件改用 exiftool", exc_info=True)

    failed = [path for path in unique if path not in results]
    if failed:
        try:
            results.update(_read_photo_times_exiftool(failed))
        except Exception:
            logger.debug("exiftool 兜底读取照片时间失败", exc_info=True)
    return {path: results[path] for path in unique if path in results}
