"""验收 2、3、4、20、21、41、42：重复导入、冲突改名与报告。"""

from __future__ import annotations

import os
import shutil
from pathlib import Path

from aki_image_downloader.core import paths
from aki_image_downloader.core.models import (
    ImportProgress,
    RawTime,
    TimeSource,
)


def test_repeat_import_all_exists_without_duplicates(
    tmp_path: Path, make_source, make_jpeg, run_import
) -> None:
    """验收 2：同一张卡连续导入两次，第二次全部判为已存在并跳过，目标目录无重复、无覆盖。"""
    root = tmp_path / "source"
    for index, exif_time in enumerate(
        ("2024:01:01 12:00:00", "2024:01:02 12:00:00", "2024:01:03 12:00:00"),
        start=1,
    ):
        make_jpeg(
            root / "DCIM" / "100MSDCF" / f"IMG_{index:04d}.JPG",
            exif_time=exif_time,
        )
    source = make_source(root)
    target = tmp_path / "target"
    target.mkdir()

    _scan1, first, _events1 = run_import(source, target)
    assert first.counts.copied == 3
    assert first.counts.failed == 0
    before = {
        path.name: path.read_bytes() for path in target.iterdir() if path.is_file()
    }
    assert sorted(before) == ["IMG_0001.JPG", "IMG_0002.JPG", "IMG_0003.JPG"]

    _scan2, second, _events2 = run_import(source, target)
    assert second.counts.exists == 3
    assert second.counts.copied == 0
    assert second.counts.renamed == 0
    assert second.counts.failed == 0
    assert second.report_path is None

    after = {
        path.name: path.read_bytes() for path in target.iterdir() if path.is_file()
    }
    assert after == before, "第二次导入不应产生副本或改写已有文件"


def test_second_camera_same_name_becomes_suffix_and_report_has_details(
    tmp_path: Path, make_source, make_jpeg, run_import
) -> None:
    """验收 3：两台相机各有 DSC0001.JPG（大小不同），两张都保留，第二张改名 DSC0001_1.JPG；
    冲突数出现在进度里，报告有原始路径、原因和新文件名。
    """
    root_a = tmp_path / "camera_a"
    root_b = tmp_path / "camera_b"
    photo_a = make_jpeg(
        root_a / "DCIM" / "DSC0001.JPG",
        exif_time="2024:01:01 12:00:00",
        dimensions=(64, 48),
        color=(10, 20, 30),
    )
    photo_b = make_jpeg(
        root_b / "DCIM" / "DSC0001.JPG",
        exif_time="2024:01:02 12:00:00",
        dimensions=(96, 72),
        color=(200, 100, 50),
    )
    assert photo_a.stat().st_size != photo_b.stat().st_size
    card_a = make_source(root_a, block_device="/dev/accept-a")
    card_b = make_source(root_b, block_device="/dev/accept-b")
    target = tmp_path / "target"
    target.mkdir()

    _scan_a, first, _events_a = run_import(card_a, target)
    assert first.counts.copied == 1
    events_b: list = []
    _scan_b, second, events_b = run_import(card_b, target, events=events_b)

    assert second.counts.copied == 1
    assert second.counts.renamed == 1
    assert second.counts.exists == 0
    assert any(
        isinstance(event, ImportProgress) and event.conflicts == 1
        for event in events_b
    ), "冲突检测阶段应报告冲突数为 1"

    assert sorted(path.name for path in target.iterdir()) == [
        "DSC0001.JPG",
        "DSC0001_1.JPG",
    ]
    assert (target / "DSC0001.JPG").read_bytes() == photo_a.read_bytes()
    assert (target / "DSC0001_1.JPG").read_bytes() == photo_b.read_bytes()

    assert len(second.conflicts) == 1
    conflict = second.conflicts[0]
    assert conflict.source_path == os.fspath(photo_b)
    assert conflict.new_name == "DSC0001_1.JPG"
    assert conflict.reason
    assert second.report_path is not None
    report = second.report_path.read_text(encoding="utf-8")
    assert os.fspath(photo_b) in report
    assert conflict.reason in report
    assert "DSC0001_1.JPG" in report


def test_same_size_same_time_skips_but_different_time_keeps_both(
    tmp_path: Path, make_source, make_jpeg, run_import
) -> None:
    """验收 4：同名同大小同拍摄时间跳过；同名同大小但拍摄时间不同保留两者（后者改名）。"""
    root = tmp_path / "source"
    target = tmp_path / "target"
    target.mkdir()

    make_jpeg(root / "DCIM" / "SAME.JPG", exif_time="2024:01:01 12:00:00")
    shutil.copyfile(root / "DCIM" / "SAME.JPG", target / "SAME.JPG")

    # 两张 JPEG 只差 EXIF 里的拍摄时间；用同样的尺寸/颜色和等长的日期字符串保证文件大小相同。
    make_jpeg(
        tmp_path / "diff_target.jpg",
        exif_time="2024:01:02 12:00:00",
        color=(40, 50, 60),
    )
    shutil.copyfile(tmp_path / "diff_target.jpg", target / "DIFF.JPG")
    make_jpeg(
        root / "DCIM" / "DIFF.JPG",
        exif_time="2024:01:03 12:00:00",
        color=(40, 50, 60),
    )
    source_diff = root / "DCIM" / "DIFF.JPG"
    target_diff = target / "DIFF.JPG"
    assert source_diff.stat().st_size == target_diff.stat().st_size
    assert source_diff.read_bytes() != target_diff.read_bytes()

    same_before = (target / "SAME.JPG").read_bytes()
    diff_before = target_diff.read_bytes()
    source = make_source(root)
    _scan, summary, _events = run_import(source, target)

    assert summary.counts.exists == 1
    assert summary.counts.copied == 1
    assert summary.counts.renamed == 1
    assert summary.counts.failed == 0
    assert len(summary.conflicts) == 1
    assert "拍摄时间不同" in summary.conflicts[0].reason
    assert (target / "SAME.JPG").read_bytes() == same_before
    assert (target / "DIFF.JPG").read_bytes() == diff_before
    assert (target / "DIFF_1.JPG").read_bytes() == source_diff.read_bytes()


def test_conflict_rename_then_reimport_does_not_create_second_copy(
    tmp_path: Path, make_source, make_jpeg, run_import
) -> None:
    """验收 20：第一次导入有 1 个冲突文件改名为 DSC0001_1.JPG；再导入同一张卡全部判为已存在，不出现 DSC0001_2.JPG。"""
    root = tmp_path / "source"
    source_photo = make_jpeg(
        root / "DCIM" / "DSC0001.JPG",
        exif_time="2024:01:01 12:00:00",
        dimensions=(64, 48),
    )
    target = tmp_path / "target"
    target.mkdir()
    existing = make_jpeg(
        target / "DSC0001.JPG",
        exif_time="2024:01:02 12:00:00",
        dimensions=(96, 72),
        color=(1, 2, 3),
    )
    existing_bytes = existing.read_bytes()
    source = make_source(root)

    _scan1, first, _events1 = run_import(source, target)
    assert first.counts.copied == 1
    assert first.counts.renamed == 1
    assert sorted(path.name for path in target.iterdir()) == [
        "DSC0001.JPG",
        "DSC0001_1.JPG",
    ]
    assert (target / "DSC0001_1.JPG").read_bytes() == source_photo.read_bytes()

    _scan2, second, _events2 = run_import(source, target)
    assert second.counts.exists == 1
    assert second.counts.copied == 0
    assert second.counts.renamed == 0
    assert second.counts.failed == 0
    assert second.report_path is None
    assert sorted(path.name for path in target.iterdir()) == [
        "DSC0001.JPG",
        "DSC0001_1.JPG",
    ]
    assert not (target / "DSC0001_2.JPG").exists()
    assert (target / "DSC0001.JPG").read_bytes() == existing_bytes


def test_case_variant_source_names_keep_both_second_gets_suffix(
    tmp_path: Path, make_source, make_jpeg, constant_reader, run_import
) -> None:
    """验收 21：源盘上 DSC0001.JPG 与 dsc0001.jpg 一起导入，第二个改名为 dsc0001_1.jpg。"""
    root = tmp_path / "source"
    make_jpeg(root / "DCIM" / "DSC0001.JPG", color=(10, 20, 30))
    make_jpeg(root / "DCIM" / "dsc0001.jpg", color=(200, 100, 50))
    source = make_source(root)
    reader = constant_reader(RawTime(TimeSource.EXIF, "2024:01:01 12:00:00"))
    target = tmp_path / "target"
    target.mkdir()

    _scan, summary, _events = run_import(source, target, reader=reader)

    assert summary.counts.copied == 2
    assert summary.counts.renamed == 1
    assert sorted(path.name for path in target.iterdir()) == [
        "DSC0001.JPG",
        "dsc0001_1.jpg",
    ]
    assert (target / "DSC0001.JPG").read_bytes() == (root / "DCIM" / "DSC0001.JPG").read_bytes()
    assert (target / "dsc0001_1.jpg").read_bytes() == (root / "DCIM" / "dsc0001.jpg").read_bytes()


def test_dangling_symlink_target_name_fails_and_link_remains(
    tmp_path: Path, make_source, make_jpeg, constant_reader, run_import
) -> None:
    """验收 41：目标里已有同名悬空符号链接时，该文件按失败处理，符号链接还在。"""
    root = tmp_path / "source"
    make_jpeg(root / "DCIM" / "IMG_0001.JPG")
    source = make_source(root)
    reader = constant_reader(RawTime(TimeSource.EXIF, "2024:01:01 12:00:00"))
    target = tmp_path / "target"
    target.mkdir()
    link = target / "IMG_0001.JPG"
    os.symlink(target / "不存在.jpg", link)

    _scan, summary, _events = run_import(source, target, reader=reader)

    assert summary.counts.failed == 1
    assert summary.counts.copied == 0
    assert summary.counts.renamed == 0
    assert summary.failures[0].name == "IMG_0001.JPG"
    assert "占用" in summary.failures[0].reason
    assert link.is_symlink()
    assert os.readlink(link) == os.fspath(target / "不存在.jpg")
    assert sorted(path.name for path in target.iterdir()) == ["IMG_0001.JPG"]
    assert summary.report_path is not None


def test_successful_import_has_no_report(
    tmp_path: Path, make_source, make_jpeg, constant_reader, run_import
) -> None:
    """验收 42：全成功、无冲突的导入不生成报告（汇总的 report_path 为 None，界面据此不显示“查看报告”）。"""
    root = tmp_path / "source"
    make_jpeg(root / "DCIM" / "IMG_0001.JPG")
    source = make_source(root)
    reader = constant_reader(RawTime(TimeSource.EXIF, "2024:01:01 12:00:00"))
    target = tmp_path / "target"
    target.mkdir()

    _scan, summary, _events = run_import(source, target, reader=reader)

    assert summary.counts.copied == 1
    assert summary.counts.failed == 0
    assert summary.conflicts == ()
    assert summary.sidecar_skips == ()
    assert summary.failures == ()
    assert summary.report_path is None
    assert not paths.reports_dir().exists() or not any(paths.reports_dir().iterdir())
