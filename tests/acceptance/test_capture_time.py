"""验收 10、11、26：拍摄时间来源、时间偏移与视频容器时间。"""

from __future__ import annotations

from datetime import datetime
from pathlib import Path

from aki_image_downloader.core import capture_time, naming
from aki_image_downloader.core.models import (
    DateFormat,
    SubfolderMode,
    SubfolderSetting,
    TimeOffsetSetting,
    TimeSource,
)


def test_video_without_container_time_uses_mtime_and_date_subfolder(
    tmp_path: Path, make_source, make_video, scan_source
) -> None:
    """验收 10：没有容器时间、文件名也不含日期时间的视频按 mtime 归入子文件夹，来源标为 mtime。"""
    root = tmp_path / "source"
    mtime = datetime(2024, 6, 15, 12, 0, 0)
    video = make_video(
        root / "DCIM" / "clip.MP4",
        strip_metadata=True,
        mtime_ns=int(mtime.timestamp() * 1_000_000_000),
    )
    source = make_source(root)
    scan_result = scan_source(source)  # 使用真实的时间读取器

    assert len(scan_result.files) == 1
    media = scan_result.files[0]
    assert media.raw_time.source is TimeSource.NONE

    capture = capture_time.resolve_file(media, TimeOffsetSetting())
    assert capture.source is TimeSource.MTIME
    assert capture.value == mtime
    # 预览里的时间来源标记在核心层就是 CaptureTime.source
    folder = naming.subfolder_rel_dir(
        SubfolderSetting(mode=SubfolderMode.BY_DATE, date_format=DateFormat.YMD_DASH),
        capture,
    )
    assert folder == "2024-06-15"
    assert video.stat().st_mtime_ns == int(mtime.timestamp() * 1_000_000_000)


def test_offset_moves_photo_to_next_day_and_preserves_mtime(
    tmp_path: Path, make_source, make_jpeg, scan_source, run_import
) -> None:
    """验收 11：偏移 +1h 后 23:30 的照片进入次日文件夹，解析出的拍摄时间也是补正后的。

    首页的偏移标记与重启后恢复为关闭属于界面状态，未在此断言；导入应保留源文件 mtime（4.4）。
    """
    root = tmp_path / "source"
    mtime_ns = 1_700_000_000_000_000_000
    photo = make_jpeg(
        root / "DCIM" / "IMG_0001.JPG",
        exif_time="2024:12:27 23:30:00",
        mtime_ns=mtime_ns,
    )
    source = make_source(root)
    source_mtime_ns = photo.stat().st_mtime_ns
    offset = TimeOffsetSetting(enabled=True, hours=1.0)

    scan_result = scan_source(source)  # 真实 EXIF 读取
    assert len(scan_result.files) == 1
    media = scan_result.files[0]
    assert media.raw_time.source is TimeSource.EXIF

    capture = capture_time.resolve_file(media, offset)
    assert capture.offset_applied is True
    assert capture.source is TimeSource.EXIF
    assert capture.value == datetime(2024, 12, 28, 0, 30, 0)
    subfolder = SubfolderSetting(
        mode=SubfolderMode.BY_DATE, date_format=DateFormat.YMD_DASH
    )
    assert (
        naming.subfolder_rel_dir(subfolder, capture) == "2024-12-28"
    )

    target_root = tmp_path / "target"
    target_root.mkdir()
    _scan, summary, _events = run_import(
        source,
        target_root,
        time_offset=offset,
        subfolder=subfolder,
    )
    assert summary.counts.copied == 1
    copied = target_root / "2024-12-28" / "IMG_0001.JPG"
    assert copied.is_file()
    # 时间偏移只影响日期计算，不改复制后保留的 mtime
    assert copied.stat().st_mtime_ns == source_mtime_ns
    assert copied.read_bytes() == photo.read_bytes()


def test_video_local_time_with_offset_tag_ignores_shifted_mtime(
    tmp_path: Path, make_source, make_video, scan_source
) -> None:
    """验收 26：P1013814.MP4 的容器时间是本地 00:01:06、带 +08:00 偏移、mtime 偏 8 小时，仍取 12 月 28 日。"""
    root = tmp_path / "source"
    wrong_mtime = datetime(2024, 12, 27, 16, 1, 6)
    video = make_video(
        root / "DCIM" / "P1013814.MP4",
        local_time="2024:12:28 00:01:06",
        offset="+08:00",
        mtime_ns=int(wrong_mtime.timestamp() * 1_000_000_000),
    )
    source = make_source(root)
    scan_result = scan_source(source)  # 真实 exiftool 读取

    assert len(scan_result.files) == 1
    media = scan_result.files[0]
    assert media.raw_time.source is TimeSource.CONTAINER
    # 容器带偏移信息，00:01:06 是相机本地时间，不是 UTC
    assert media.raw_time.offset is not None

    capture = capture_time.resolve_file(media, TimeOffsetSetting())
    assert capture.source is TimeSource.CONTAINER
    assert capture.value == datetime(2024, 12, 28, 0, 1, 6)
    # 若错误地使用了 mtime，日期会是 12 月 27 日
    assert datetime.fromtimestamp(video.stat().st_mtime).date().day == 27
    assert (
        naming.subfolder_rel_dir(
            SubfolderSetting(mode=SubfolderMode.BY_DATE, date_format=DateFormat.YMD_DASH),
            capture,
        )
        == "2024-12-28"
    )
