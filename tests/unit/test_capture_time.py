"""拍摄时间判定、时间偏移与自定义扩展名解析的单元测试。"""

from __future__ import annotations

from datetime import datetime, timedelta, timezone
from pathlib import Path

import pytest

from aki_image_downloader.core.capture_time import (
    MIN_CAPTURE_TIME,
    fallback_raw_time,
    filename_datetime,
    is_valid_capture_time,
    offset_applies,
    parse_custom_exts,
    parse_exif_datetime,
    resolve,
    resolve_file,
    resolve_many,
)
from aki_image_downloader.core.models import (
    CaptureTime,
    MediaFile,
    MediaKind,
    OffsetScope,
    RawTime,
    TimeOffsetSetting,
    TimeSource,
)

# 所有 resolve 测试都用固定的 now / local_tz，避免依赖运行时的系统时间和时区。
NOW = datetime(2026, 12, 28, 12, 0, 0)
UTC = timezone.utc
TZ8 = timezone(timedelta(hours=8))


def _ns(value: datetime) -> int:
    """带时区的 datetime → 纳秒时间戳。"""
    return int(value.timestamp()) * 1_000_000_000


MTIME_2024_06_01 = _ns(datetime(2024, 6, 1, 12, 0, 0, tzinfo=UTC))


def _offset(
    *,
    enabled: bool = True,
    hours: float = 1.0,
    scope: OffsetScope = OffsetScope.ALL,
    custom_exts: tuple[str, ...] = (),
) -> TimeOffsetSetting:
    return TimeOffsetSetting(
        enabled=enabled,
        hours=hours,
        scope=scope,
        custom_exts=custom_exts,
    )


def _resolve(
    raw: RawTime,
    *,
    name: str = "IMG_0001.JPG",
    mtime_ns: int = MTIME_2024_06_01,
    kind: MediaKind = MediaKind.PHOTO,
    offset: TimeOffsetSetting | None = None,
    now: datetime = NOW,
    local_tz: timezone = UTC,
) -> CaptureTime:
    return resolve(
        raw,
        name=name,
        mtime_ns=mtime_ns,
        kind=kind,
        offset=offset or TimeOffsetSetting(),
        now=now,
        local_tz=local_tz,
    )


def _media(
    name: str,
    kind: MediaKind,
    raw_time: RawTime,
    *,
    mtime_ns: int = MTIME_2024_06_01,
    directory: str = "/dev/DCIM",
) -> MediaFile:
    return MediaFile(
        path=Path(directory) / name,
        rel_path=f"DCIM/{name}",
        name=name,
        size=123,
        mtime_ns=mtime_ns,
        kind=kind,
        raw_time=raw_time,
    )


# ---------------------------------------------------------------- 合法性


def test_min_capture_time_constant():
    assert MIN_CAPTURE_TIME == datetime(1980, 1, 1)


@pytest.mark.parametrize(
    "value",
    [
        datetime(1980, 1, 1, 0, 0, 0),
        datetime(2000, 1, 1),
        datetime(2026, 12, 28, 12, 0, 0),
        datetime(2027, 12, 28, 12, 0, 0),  # 正好是 now + 1 年
    ],
)
def test_valid_capture_times(value):
    assert is_valid_capture_time(value, NOW)


@pytest.mark.parametrize(
    "value",
    [
        datetime(1, 1, 1),
        datetime(1970, 1, 1),
        datetime(1979, 12, 31, 23, 59, 59),
        datetime(2027, 12, 28, 12, 0, 1),  # 超过 now + 1 年 1 秒
        datetime(9999, 12, 31),
    ],
)
def test_invalid_capture_times(value):
    assert not is_valid_capture_time(value, NOW)


def test_valid_capture_time_is_inclusive_at_upper_bound():
    assert is_valid_capture_time(datetime(2027, 12, 28, 12, 0, 0), NOW)
    assert not is_valid_capture_time(datetime(2027, 12, 28, 12, 0, 1), NOW)


def test_add_one_year_on_feb_29_clamps_to_feb_28():
    now = datetime(2024, 2, 29, 12, 0, 0)
    assert is_valid_capture_time(datetime(2025, 2, 28, 12, 0, 0), now)
    assert not is_valid_capture_time(datetime(2025, 2, 28, 12, 0, 1), now)


def test_valid_capture_time_default_now_is_current_year():
    now = datetime.now()
    assert is_valid_capture_time(now)
    assert not is_valid_capture_time(now + timedelta(days=400))


# ---------------------------------------------------------------- EXIF 时间


@pytest.mark.parametrize(
    "text",
    [
        "2024:06:01 12:34:56",
        "2024:06:01 12:34:56   ",
        "  2024:06:01 12:34:56",
        "2024:06:01 12:34:56\n",
        "2024-06-01 12:34:56",
        "2024/06/01 12:34:56",
        "2024.06.01 12.34.56",
        "2024-06-01T12:34:56",
        "2024-06-01T12:34:56.789Z",
        "2024:06:01 12:34:56+08:00",
        "2024:06:01 12:34:56 +08:00",
        "2024:06:01 12:34:56-0500",
    ],
)
def test_parse_exif_datetime_accepts_common_variants(text):
    # 时区后缀被忽略：EXIF 一律按相机本地时间解释
    assert parse_exif_datetime(text) == datetime(2024, 6, 1, 12, 34, 56)


def test_parse_exif_datetime_ignores_fractional_seconds():
    assert parse_exif_datetime("2024-06-01T12:34:56.999Z") == datetime(
        2024, 6, 1, 12, 34, 56
    )


def test_parse_exif_datetime_accepts_leap_day():
    assert parse_exif_datetime("2024:02:29 00:00:00") == datetime(2024, 2, 29)


@pytest.mark.parametrize(
    "text",
    [
        "",
        "   ",
        "2024:06:01",
        "2024:06:01 12:34",
        "not a date",
        "2024:13:01 00:00:00",
        "2024:00:01 00:00:00",
        "2024:06:32 00:00:00",
        "2023:02:29 00:00:00",
        "2024:06:01 24:00:00",
        "2024:06:01 00:60:00",
        "2024:06:01 00:00:60",
        "0000:00:00 00:00:00",
        "    :  :     :  :  ",
        "2024-06-01T12:34:56garbage",
        "20240101 123456",
    ],
)
def test_parse_exif_datetime_rejects_invalid(text):
    assert parse_exif_datetime(text) is None


def test_parse_exif_datetime_does_not_apply_range_check():
    # 1970 语法上能解析，合法性范围由 is_valid_capture_time / resolve 判定
    value = parse_exif_datetime("1970:01:01 00:00:00")
    assert value == datetime(1970, 1, 1)
    assert not is_valid_capture_time(value, NOW)


# ---------------------------------------------------------------- 文件名时间


@pytest.mark.parametrize(
    "name",
    [
        "20240101_123456.jpg",
        "IMG_20240101_123456.JPG",
        "Screenshot_20240101-123456.png",
        "20240101-123456.mp4",
        "DJI_20240101123456_0001_D.MP4",
        "PXL_20240101_123456789.jpg",
        "x20240101_123456.jpg",
        "2024-01-01 12.34.56.mp4",
        "2024-01-01_12-34-56.mp4",
        "before_2024-01-01 12-34-56_after.mov",
    ],
)
def test_filename_datetime_accepts_supported_patterns(name):
    assert filename_datetime(name) == datetime(2024, 1, 1, 12, 34, 56)


def test_filename_datetime_accepts_leap_day():
    assert filename_datetime("20240229_000000.jpg") == datetime(2024, 2, 29)


@pytest.mark.parametrize(
    "name",
    [
        "12345678.jpg",  # 纯 8 位数字，不当作日期
        "123456789.jpg",  # 9 位数字
        "IMG_20240101.jpg",  # 只有日期
        "IMG_20240101_1234.jpg",  # 只有日期加 4 位
        "2024-01-01.jpg",
        "2024-01-01 12.34.jpg",
        "202401011.jpg",  # 9 位：日期后紧跟 1 位，不是完整日期时间
        "20241301_123456.jpg",  # 13 月
        "20240001_123456.jpg",  # 0 月
        "20240230_123456.jpg",  # 2 月 30 日
        "20240431_123456.jpg",  # 4 月 31 日
        "20240101_246000.jpg",  # 24 时
        "20240101_126000.jpg",  # 60 分
        "20240101_123460.jpg",  # 60 秒
        "README.txt",
    ],
)
def test_filename_datetime_rejects_unsupported_or_invalid(name):
    assert filename_datetime(name) is None


def test_filename_datetime_requires_boundary_before_digits():
    # 日期前面紧挨着数字时不从数字串中间截取
    assert filename_datetime("120240101_123456.jpg") is None
    assert filename_datetime("12024-01-01 12.34.56.mp4") is None
    assert filename_datetime("000020240101_123456.jpg") is None
    # 前面是字母或分隔符则可以
    assert filename_datetime("x20240101_123456.jpg") == datetime(2024, 1, 1, 12, 34, 56)


def test_filename_datetime_allows_trailing_digits_for_milliseconds():
    # PXL_20240101_123456789 中的 789 是毫秒，时间部分后面允许继续跟数字
    assert filename_datetime("PXL_20240101_123456789.jpg") == datetime(
        2024, 1, 1, 12, 34, 56
    )
    assert filename_datetime("VID_20240101123456789.mp4") == datetime(
        2024, 1, 1, 12, 34, 56
    )


def test_filename_datetime_returns_leftmost_valid_match():
    name = "20241301_123456_20240102_010203.jpg"
    assert filename_datetime(name) == datetime(2024, 1, 2, 1, 2, 3)


def test_filename_datetime_handles_undecodable_bytes_in_name():
    name = "IMG_\udcff_20240101_123456.jpg"
    assert filename_datetime(name) == datetime(2024, 1, 1, 12, 34, 56)


def test_fallback_raw_time_records_matched_text():
    raw = fallback_raw_time("DJI_20240101123456_0001_D.MP4")
    assert raw == RawTime(source=TimeSource.FILENAME, text="20240101123456")
    assert raw.offset is None


def test_fallback_raw_time_without_filename_datetime_is_none_source():
    assert fallback_raw_time("IMG_1234.MP4") == RawTime(source=TimeSource.NONE)
    assert fallback_raw_time("12345678.jpg") == RawTime(source=TimeSource.NONE)


# ---------------------------------------------------------------- 偏移适用范围


@pytest.mark.parametrize(
    ("scope", "kind", "expected"),
    [
        (OffsetScope.ALL, MediaKind.PHOTO, True),
        (OffsetScope.ALL, MediaKind.RAW, True),
        (OffsetScope.ALL, MediaKind.VIDEO, True),
        (OffsetScope.IMAGE, MediaKind.PHOTO, True),
        (OffsetScope.IMAGE, MediaKind.RAW, True),
        (OffsetScope.IMAGE, MediaKind.VIDEO, False),
        (OffsetScope.VIDEO, MediaKind.PHOTO, False),
        (OffsetScope.VIDEO, MediaKind.RAW, False),
        (OffsetScope.VIDEO, MediaKind.VIDEO, True),
    ],
)
def test_offset_applies_by_scope(scope, kind, expected):
    offset = _offset(scope=scope)
    assert offset_applies(offset, "IMG_0001.JPG", kind) is expected


def test_offset_applies_is_scope_only_not_enabled_flag():
    # 开关是否打开由调用方用 effective_hours 判断；这里只看媒体类型
    assert offset_applies(_offset(enabled=False, scope=OffsetScope.ALL), "a.jpg", MediaKind.PHOTO)


def test_offset_applies_custom_extension():
    offset = _offset(scope=OffsetScope.CUSTOM, custom_exts=("jpg", "mp4"))
    assert offset_applies(offset, "A.JPG", MediaKind.PHOTO)
    assert offset_applies(offset, "A.mp4", MediaKind.VIDEO)
    assert not offset_applies(offset, "A.PNG", MediaKind.PHOTO)
    assert not offset_applies(offset, "A.CR3", MediaKind.RAW)
    assert not offset_applies(offset, "NOEXT", MediaKind.PHOTO)


def test_offset_applies_custom_extension_is_case_insensitive_and_tolerates_dots():
    offset = _offset(scope=OffsetScope.CUSTOM, custom_exts=(".JPG", "MP4"))
    assert offset_applies(offset, "a.jpg", MediaKind.PHOTO)
    assert offset_applies(offset, "a.MP4", MediaKind.VIDEO)


def test_offset_applies_custom_empty_matches_nothing():
    offset = _offset(scope=OffsetScope.CUSTOM, custom_exts=())
    assert not offset_applies(offset, "A.JPG", MediaKind.PHOTO)


# ---------------------------------------------------------------- resolve


def test_resolve_uses_exif_and_ignores_filename_and_mtime():
    raw = RawTime(
        source=TimeSource.EXIF,
        text="2024:06:01 12:00:00",
        field="DateTimeOriginal",
    )
    result = _resolve(
        raw,
        name="IMG_20240102_010203.JPG",
        mtime_ns=_ns(datetime(2025, 1, 1, tzinfo=UTC)),
    )
    assert result == CaptureTime(
        value=datetime(2024, 6, 1, 12, 0, 0),
        source=TimeSource.EXIF,
        offset_applied=False,
    )


def test_resolve_exif_ignores_timezone_suffix_in_text():
    raw = RawTime(source=TimeSource.EXIF, text="2024:06:01 12:00:00+08:00")
    result = _resolve(raw, local_tz=TZ8)
    assert result.value == datetime(2024, 6, 1, 12, 0, 0)
    assert result.source is TimeSource.EXIF


def test_resolve_invalid_exif_falls_back_to_filename():
    raw = RawTime(source=TimeSource.EXIF, text="0000:00:00 00:00:00")
    result = _resolve(raw, name="IMG_20240101_123456.JPG")
    assert result == CaptureTime(
        value=datetime(2024, 1, 1, 12, 34, 56),
        source=TimeSource.FILENAME,
    )


def test_resolve_out_of_range_exif_falls_back_to_filename():
    raw = RawTime(source=TimeSource.EXIF, text="1970:01:01 00:00:00")
    result = _resolve(raw, name="IMG_20240101_123456.JPG")
    assert result.value == datetime(2024, 1, 1, 12, 34, 56)
    assert result.source is TimeSource.FILENAME


def test_resolve_out_of_range_exif_without_other_source_is_mtime():
    raw = RawTime(source=TimeSource.EXIF, text="1970:01:01 00:00:00")
    result = _resolve(raw, name="IMG_0001.JPG", local_tz=UTC)
    assert result.value == datetime(2024, 6, 1, 12, 0, 0)
    assert result.source is TimeSource.MTIME


def test_resolve_none_source_uses_mtime_not_filename():
    # raw.source 为 NONE 时按约定用 mtime，即使文件名里恰好有日期
    result = _resolve(
        RawTime(source=TimeSource.NONE),
        name="IMG_20240101_123456.JPG",
        mtime_ns=MTIME_2024_06_01,
        local_tz=UTC,
    )
    assert result == CaptureTime(
        value=datetime(2024, 6, 1, 12, 0, 0),
        source=TimeSource.MTIME,
    )


def test_resolve_mtime_is_converted_to_local_tz():
    result = _resolve(
        RawTime(source=TimeSource.NONE),
        mtime_ns=_ns(datetime(2024, 6, 1, 12, 0, 0, tzinfo=UTC)),
        local_tz=TZ8,
    )
    assert result.value == datetime(2024, 6, 1, 20, 0, 0)
    assert result.source is TimeSource.MTIME


def test_resolve_mtime_source_uses_mtime():
    result = _resolve(
        RawTime(source=TimeSource.MTIME, text="ignored"),
        mtime_ns=MTIME_2024_06_01,
    )
    assert result.value == datetime(2024, 6, 1, 12, 0, 0)
    assert result.source is TimeSource.MTIME


@pytest.mark.parametrize("mtime", [0, _ns(datetime(1970, 1, 1, tzinfo=UTC))])
def test_resolve_invalid_mtime_gives_unknown(mtime):
    result = _resolve(RawTime(source=TimeSource.NONE), mtime_ns=mtime)
    assert result == CaptureTime(value=None, source=TimeSource.NONE, offset_applied=False)


def test_resolve_future_mtime_beyond_limit_gives_unknown():
    future = _ns(datetime(2030, 1, 1, tzinfo=UTC))
    result = _resolve(RawTime(source=TimeSource.NONE), mtime_ns=future)
    assert result.value is None
    assert result.source is TimeSource.NONE


def test_resolve_filename_source_uses_raw_text():
    result = _resolve(
        RawTime(source=TimeSource.FILENAME, text="20240101_123456"),
        name="IMG_0001.JPG",
    )
    assert result == CaptureTime(
        value=datetime(2024, 1, 1, 12, 34, 56),
        source=TimeSource.FILENAME,
    )


def test_resolve_filename_source_without_text_uses_name():
    result = _resolve(
        RawTime(source=TimeSource.FILENAME),
        name="IMG_20240101_123456.JPG",
    )
    assert result.value == datetime(2024, 1, 1, 12, 34, 56)
    assert result.source is TimeSource.FILENAME


def test_resolve_invalid_filename_source_falls_back_to_mtime():
    result = _resolve(
        RawTime(source=TimeSource.FILENAME, text="20241301_123456"),
        name="IMG_1234.JPG",
        local_tz=UTC,
    )
    assert result.value == datetime(2024, 6, 1, 12, 0, 0)
    assert result.source is TimeSource.MTIME


def test_resolve_out_of_range_filename_falls_back_to_mtime():
    result = _resolve(
        RawTime(source=TimeSource.FILENAME, text="19700101_000000"),
        name="IMG_1234.JPG",
        local_tz=UTC,
    )
    assert result.value == datetime(2024, 6, 1, 12, 0, 0)
    assert result.source is TimeSource.MTIME


def test_resolve_invalid_filename_text_tries_name_before_mtime():
    result = _resolve(
        RawTime(source=TimeSource.FILENAME, text="19700101_000000"),
        name="IMG_20240101_123456.JPG",
    )
    assert result == CaptureTime(
        value=datetime(2024, 1, 1, 12, 34, 56),
        source=TimeSource.FILENAME,
    )


# ---------------------------------------------------------------- 容器时间


def test_resolve_container_with_offset_uses_local_wall_clock():
    # 验收 26：text 是本地时间并带 +08:00，结果与系统时区无关
    raw = RawTime(
        source=TimeSource.CONTAINER,
        text="2026:12:28 00:01:06",
        offset="+08:00",
        field="DateTimeOriginal",
    )
    for local_tz in (UTC, TZ8, timezone(timedelta(hours=-5))):
        result = _resolve(
            raw,
            name="P1013814.MP4",
            kind=MediaKind.VIDEO,
            local_tz=local_tz,
        )
        assert result == CaptureTime(
            value=datetime(2026, 12, 28, 0, 1, 6),
            source=TimeSource.CONTAINER,
        )


def test_resolve_container_with_offset_ignores_mtime():
    # mtime 被偏移过也不影响判断
    raw = RawTime(
        source=TimeSource.CONTAINER,
        text="2026:12:28 00:01:06",
        offset="+08:00",
    )
    result = _resolve(
        raw,
        name="P1013814.MP4",
        kind=MediaKind.VIDEO,
        mtime_ns=_ns(datetime(2026, 12, 27, 16, 1, 6, tzinfo=UTC)),
        local_tz=TZ8,
    )
    assert result.value == datetime(2026, 12, 28, 0, 1, 6)


def test_resolve_container_with_offset_ignores_zone_suffix_in_text():
    raw = RawTime(
        source=TimeSource.CONTAINER,
        text="2026-12-28T00:01:06+08:00",
        offset="+08:00",
    )
    result = _resolve(
        raw,
        name="P1013814.MP4",
        kind=MediaKind.VIDEO,
        local_tz=UTC,
    )
    assert result.value == datetime(2026, 12, 28, 0, 1, 6)


def test_resolve_container_without_offset_treats_text_as_utc():
    raw = RawTime(
        source=TimeSource.CONTAINER,
        text="2026:12:27 16:01:06",
        offset=None,
    )
    utc_result = _resolve(
        raw, name="P1013814.MP4", kind=MediaKind.VIDEO, local_tz=UTC
    )
    tz8_result = _resolve(
        raw, name="P1013814.MP4", kind=MediaKind.VIDEO, local_tz=TZ8
    )
    assert utc_result.value == datetime(2026, 12, 27, 16, 1, 6)
    assert tz8_result.value == datetime(2026, 12, 28, 0, 1, 6)


def test_resolve_container_without_offset_handles_z_suffix():
    raw = RawTime(
        source=TimeSource.CONTAINER,
        text="2026-12-27T16:01:06Z",
        offset=None,
    )
    result = _resolve(raw, name="P1013814.MP4", kind=MediaKind.VIDEO, local_tz=TZ8)
    assert result.value == datetime(2026, 12, 28, 0, 1, 6)


def test_resolve_container_without_offset_ignores_text_zone_suffix():
    # 没有偏移标签时 text 被当作 UTC 标注，即使字符串自带了后缀
    raw = RawTime(
        source=TimeSource.CONTAINER,
        text="2026:12:27 16:01:06+08:00",
        offset=None,
    )
    result = _resolve(raw, name="P1013814.MP4", kind=MediaKind.VIDEO, local_tz=TZ8)
    assert result.value == datetime(2026, 12, 28, 0, 1, 6)


def test_resolve_invalid_container_falls_back_to_filename():
    raw = RawTime(
        source=TimeSource.CONTAINER,
        text="0000:00:00 00:00:00",
        offset="+08:00",
    )
    result = _resolve(
        raw,
        name="VID_20240101_123456.MP4",
        kind=MediaKind.VIDEO,
    )
    assert result.value == datetime(2024, 1, 1, 12, 34, 56)
    assert result.source is TimeSource.FILENAME


def test_resolve_container_range_is_checked_after_utc_conversion():
    raw = RawTime(
        source=TimeSource.CONTAINER,
        text="1979:12:31 23:00:00",
        offset=None,
    )
    result = _resolve(
        raw,
        name="P1013814.MP4",
        kind=MediaKind.VIDEO,
        local_tz=TZ8,
    )
    assert result.value == datetime(1980, 1, 1, 7, 0, 0)
    assert result.source is TimeSource.CONTAINER


# ---------------------------------------------------------------- 时间偏移


def test_resolve_offset_crosses_day():
    raw = RawTime(source=TimeSource.EXIF, text="2024:01:01 23:30:00")
    result = _resolve(raw, offset=_offset(hours=1.0))
    assert result == CaptureTime(
        value=datetime(2024, 1, 2, 0, 30, 0),
        source=TimeSource.EXIF,
        offset_applied=True,
    )


def test_resolve_offset_half_hour():
    raw = RawTime(source=TimeSource.EXIF, text="2024:01:01 23:45:00")
    result = _resolve(raw, offset=_offset(hours=0.5))
    assert result.value == datetime(2024, 1, 2, 0, 15, 0)
    assert result.offset_applied is True


def test_resolve_negative_offset():
    raw = RawTime(source=TimeSource.EXIF, text="2024:01:01 00:30:00")
    result = _resolve(raw, offset=_offset(hours=-1.0))
    assert result.value == datetime(2023, 12, 31, 23, 30, 0)
    assert result.offset_applied is True


def test_resolve_offset_disabled_has_no_effect():
    raw = RawTime(source=TimeSource.EXIF, text="2024:01:01 23:30:00")
    result = _resolve(raw, offset=_offset(enabled=False, hours=1.0))
    assert result.value == datetime(2024, 1, 1, 23, 30, 0)
    assert result.offset_applied is False


def test_resolve_offset_zero_hours_has_no_effect():
    raw = RawTime(source=TimeSource.EXIF, text="2024:01:01 23:30:00")
    result = _resolve(raw, offset=_offset(enabled=True, hours=0.0))
    assert result.value == datetime(2024, 1, 1, 23, 30, 0)
    assert result.offset_applied is False


def test_resolve_offset_respects_media_scope():
    raw = RawTime(source=TimeSource.EXIF, text="2024:01:01 23:30:00")
    # 视频作用域不作用于照片
    result = _resolve(raw, offset=_offset(scope=OffsetScope.VIDEO, hours=1.0))
    assert result.value == datetime(2024, 1, 1, 23, 30, 0)
    assert result.offset_applied is False

    # 图片作用域作用于 RAW
    raw_raw = RawTime(source=TimeSource.EXIF, text="2024:01:01 23:30:00")
    result = _resolve(
        raw_raw,
        name="IMG_0001.CR3",
        kind=MediaKind.RAW,
        offset=_offset(scope=OffsetScope.IMAGE, hours=1.0),
    )
    assert result.value == datetime(2024, 1, 2, 0, 30, 0)
    assert result.offset_applied is True


def test_resolve_offset_custom_scope():
    raw = RawTime(source=TimeSource.EXIF, text="2024:01:01 23:30:00")
    matching = _resolve(
        raw,
        name="IMG_0001.JPG",
        offset=_offset(scope=OffsetScope.CUSTOM, custom_exts=("jpg",), hours=1.0),
    )
    not_matching = _resolve(
        raw,
        name="IMG_0001.PNG",
        offset=_offset(scope=OffsetScope.CUSTOM, custom_exts=("jpg",), hours=1.0),
    )
    assert matching.value == datetime(2024, 1, 2, 0, 30, 0)
    assert matching.offset_applied is True
    assert not_matching.value == datetime(2024, 1, 1, 23, 30, 0)
    assert not_matching.offset_applied is False


def test_resolve_offset_applies_to_mtime_fallback():
    result = _resolve(
        RawTime(source=TimeSource.NONE),
        name="VID_0001.MP4",
        kind=MediaKind.VIDEO,
        mtime_ns=_ns(datetime(2024, 6, 1, 23, 30, 0, tzinfo=UTC)),
        offset=_offset(hours=1.0),
        local_tz=UTC,
    )
    assert result == CaptureTime(
        value=datetime(2024, 6, 2, 0, 30, 0),
        source=TimeSource.MTIME,
        offset_applied=True,
    )


def test_resolve_offset_that_leaves_valid_range_gives_unknown():
    # 偏移前合法、偏移后落到 1980 年以前
    raw = RawTime(source=TimeSource.EXIF, text="1980:01:01 00:30:00")
    result = _resolve(raw, offset=_offset(hours=-1.0))
    assert result == CaptureTime(value=None, source=TimeSource.NONE, offset_applied=False)


def test_resolve_offset_that_exceeds_upper_bound_gives_unknown():
    now = datetime(2024, 1, 1, 0, 0, 0)
    raw = RawTime(source=TimeSource.EXIF, text="2024:12:31 20:00:00")
    result = _resolve(raw, offset=_offset(hours=12.0), now=now)
    assert result.value is None
    assert result.source is TimeSource.NONE


def test_resolve_offset_does_not_rescue_out_of_range_source():
    # 偏移前的值就必须合法；1979-12-31 23:30 不会因为 +1h 而被采用
    raw = RawTime(source=TimeSource.EXIF, text="1979:12:31 23:30:00")
    result = _resolve(
        raw,
        offset=_offset(hours=1.0),
        mtime_ns=0,
    )
    assert result == CaptureTime(value=None, source=TimeSource.NONE, offset_applied=False)


# ---------------------------------------------------------------- 封装函数


def test_resolve_file_forwards_fields():
    file = _media(
        "IMG_0001.JPG",
        MediaKind.PHOTO,
        RawTime(source=TimeSource.EXIF, text="2024:06:01 12:00:00"),
    )
    result = resolve_file(file, TimeOffsetSetting(), now=NOW, local_tz=UTC)
    assert result == CaptureTime(
        value=datetime(2024, 6, 1, 12, 0, 0),
        source=TimeSource.EXIF,
    )


def test_resolve_many_preserves_order():
    first = _media(
        "A.JPG",
        MediaKind.PHOTO,
        RawTime(source=TimeSource.EXIF, text="2024:06:01 12:00:00"),
    )
    second = _media(
        "B.CR3",
        MediaKind.RAW,
        RawTime(source=TimeSource.EXIF, text="2024:06:02 13:00:00"),
    )
    result = resolve_many([first, second], TimeOffsetSetting(), now=NOW, local_tz=UTC)
    assert [item.value for item in result] == [
        datetime(2024, 6, 1, 12, 0, 0),
        datetime(2024, 6, 2, 13, 0, 0),
    ]


# ---------------------------------------------------------------- 自定义扩展名


@pytest.mark.parametrize(
    ("text", "expected"),
    [
        ("", ()),
        ("   ", ()),
        ("jpg", ("jpg",)),
        ("jpg,mp4", ("jpg", "mp4")),
        ("jpg，mp4", ("jpg", "mp4")),
        (" .JPG , mp4 ", ("jpg", "mp4")),
        ("jpg png", ("jpg", "png")),
        ("jpg,,mp4,", ("jpg", "mp4")),
        (".JPG,.Jpg,jpg", ("jpg",)),
        ("3gp,m2ts,nks-c", ("3gp", "m2ts", "nks-c")),
    ],
)
def test_parse_custom_exts(text, expected):
    assert parse_custom_exts(text) == expected


@pytest.mark.parametrize(
    "text",
    [
        ".",
        "jpg.",
        "jpg/png",
        "jp*g",
        "jpg;png",
        "jpg..png",
        "..jpg",
        "图片",
    ],
)
def test_parse_custom_exts_rejects_invalid_tokens(text):
    with pytest.raises(ValueError) as excinfo:
        parse_custom_exts(text)
    # 错误信息可直接展示给用户
    assert "自定义媒体类型" in str(excinfo.value)


def test_parse_custom_exts_error_mentions_offending_token():
    with pytest.raises(ValueError, match="jpg/png"):
        parse_custom_exts("mp4, jpg/png")
