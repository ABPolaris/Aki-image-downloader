"""验收 32：子文件夹模式为“不使用”或“固定名称”时，未知日期文件不进入“未知日期”子文件夹。"""

from __future__ import annotations

from pathlib import Path

from aki_image_downloader.core import capture_time
from aki_image_downloader.core.models import (
    RawTime,
    SubfolderMode,
    SubfolderSetting,
    TimeOffsetSetting,
    TimeSource,
)
from aki_image_downloader.metadata import time_reader

EXIF_TIME = "2024:01:01 12:00:00"


def _mixed_reader():
    """已知文件返回 EXIF 时间，NODATE.JPG 返回 None（让它走文件名/mtime，最终因 mtime=0 成为未知日期）。"""
    raw = RawTime(TimeSource.EXIF, EXIF_TIME)

    def photo(paths):
        return {
            Path(path): raw
            for path in paths
            if Path(path).name != "NODATE.JPG"
        }

    def video(paths, *, on_progress=None, cancel=None):
        return {}

    def single(path):
        return None if Path(path).name == "NODATE.JPG" else raw

    return time_reader(photo, video, single)


def test_unknown_date_files_stay_with_others_in_none_and_fixed_modes(
    tmp_path: Path, make_source, write_file, run_import, scan_source
) -> None:
    """验收 32：不使用或固定名称模式下，未知日期的文件和其他文件放在同一目录，不出现“未知日期”子文件夹。"""
    source_root = tmp_path / "source"
    write_file(
        source_root / "DCIM" / "IMG_0001.JPG",
        b"known",
        mtime_ns=1_700_000_000_000_000_000,
    )
    write_file(source_root / "DCIM" / "NODATE.JPG", b"unknown", mtime_ns=0)
    source = make_source(source_root)
    reader = _mixed_reader()
    scan_result = scan_source(source, reader=reader)
    nodate = next(item for item in scan_result.files if item.name == "NODATE.JPG")
    assert capture_time.resolve_file(nodate, TimeOffsetSetting()).value is None

    target_none = tmp_path / "target_none"
    target_none.mkdir()
    _scan_none, summary_none, _events_none = run_import(
        source,
        target_none,
        reader=reader,
        subfolder=SubfolderSetting(mode=SubfolderMode.NONE),
    )
    assert summary_none.counts.copied == 2
    assert summary_none.counts.failed == 0
    assert sorted(path.name for path in target_none.iterdir()) == [
        "IMG_0001.JPG",
        "NODATE.JPG",
    ]
    assert not (target_none / "未知日期").exists()

    target_fixed = tmp_path / "target_fixed"
    target_fixed.mkdir()
    _scan_fixed, summary_fixed, _events_fixed = run_import(
        source,
        target_fixed,
        reader=reader,
        subfolder=SubfolderSetting(mode=SubfolderMode.FIXED, fixed_name="Trip"),
    )
    assert summary_fixed.counts.copied == 2
    assert summary_fixed.counts.failed == 0
    assert sorted(path.name for path in (target_fixed / "Trip").iterdir()) == [
        "IMG_0001.JPG",
        "NODATE.JPG",
    ]
    assert not (target_fixed / "未知日期").exists()
    assert sorted(path.name for path in target_fixed.iterdir()) == ["Trip"]
