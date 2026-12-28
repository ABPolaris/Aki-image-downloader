"""验收 15、16、17、22、33、40：附属文件的开关、跳过、跟随改名与同批重名。"""

from __future__ import annotations

import os
import shutil
from pathlib import Path

from aki_image_downloader.core.models import RawTime, TimeSource


def test_include_sidecars_switch_on_imports_xmp_off_skips_it(
    tmp_path: Path, make_source, make_cr3, write_file, constant_reader, run_import
) -> None:
    """验收 15：附属文件开关开时 IMG_1234.CR3 与 IMG_1234.XMP 一起导入；关时只导入 CR3。"""
    root = tmp_path / "source"
    make_cr3(root / "DCIM" / "IMG_1234.CR3")
    xmp = write_file(root / "DCIM" / "IMG_1234.XMP", b"<xmp>source</xmp>")
    source = make_source(root)
    reader = constant_reader(RawTime(TimeSource.EXIF, "2024:01:01 12:00:00"))

    target_on = tmp_path / "target_on"
    target_on.mkdir()
    _scan_on, summary_on, _events_on = run_import(
        source, target_on, reader=reader, include_sidecars=True
    )
    assert summary_on.counts.copied == 1
    assert summary_on.counts.sidecar_copied == 1
    assert sorted(path.name for path in target_on.iterdir()) == [
        "IMG_1234.CR3",
        "IMG_1234.XMP",
    ]
    assert (target_on / "IMG_1234.XMP").read_bytes() == xmp.read_bytes()

    target_off = tmp_path / "target_off"
    target_off.mkdir()
    _scan_off, summary_off, _events_off = run_import(
        source, target_off, reader=reader, include_sidecars=False
    )
    assert summary_off.counts.copied == 1
    assert summary_off.counts.sidecar_copied == 0
    assert sorted(path.name for path in target_off.iterdir()) == ["IMG_1234.CR3"]


def test_existing_sidecar_target_is_skipped_and_reported(
    tmp_path: Path, make_source, make_cr3, write_file, constant_reader, run_import
) -> None:
    """验收 16：目标已有 IMG_1234.XMP 时 CR3 正常导入，XMP 跳过，汇总记附属文件跳过 1，报告列出。"""
    root = tmp_path / "source"
    make_cr3(root / "DCIM" / "IMG_1234.CR3")
    source_xmp = write_file(root / "DCIM" / "IMG_1234.XMP", b"<xmp>source</xmp>")
    source = make_source(root)
    reader = constant_reader(RawTime(TimeSource.EXIF, "2024:01:01 12:00:00"))
    target = tmp_path / "target"
    target.mkdir()
    existing_xmp = write_file(target / "IMG_1234.XMP", b"<xmp>existing</xmp>")

    _scan, summary, _events = run_import(
        source, target, reader=reader, include_sidecars=True
    )

    assert summary.counts.copied == 1
    assert summary.counts.renamed == 0
    assert summary.counts.sidecar_skipped == 1
    assert summary.counts.sidecar_copied == 0
    assert summary.counts.failed == 0
    assert (target / "IMG_1234.CR3").is_file()
    assert (target / "IMG_1234.XMP").read_bytes() == existing_xmp.read_bytes()
    assert len(summary.sidecar_skips) == 1
    skip = summary.sidecar_skips[0]
    assert skip.source_path == os.fspath(source_xmp)
    assert skip.name == "IMG_1234.XMP"
    assert skip.reason
    assert summary.report_path is not None
    report = summary.report_path.read_text(encoding="utf-8")
    assert os.fspath(source_xmp) in report
    assert skip.reason in report


def test_existing_main_is_skipped_but_missing_sidecar_still_imports(
    tmp_path: Path, make_source, make_cr3, write_file, run_import
) -> None:
    """验收 17：目标已有同大小同拍摄时间的 IMG_1234.CR3，CR3 判为已存在，XMP 仍导入。"""
    root = tmp_path / "source"
    main = make_cr3(
        root / "DCIM" / "IMG_1234.CR3", exif_time="2024:01:01 12:00:00"
    )
    xmp = write_file(root / "DCIM" / "IMG_1234.XMP", b"<xmp>source</xmp>")
    source = make_source(root)
    target = tmp_path / "target"
    target.mkdir()
    shutil.copyfile(main, target / "IMG_1234.CR3")
    existing_main_bytes = (target / "IMG_1234.CR3").read_bytes()

    # 用真实的时间读取器读源与目标上的 EXIF
    _scan, summary, _events = run_import(source, target, include_sidecars=True)

    assert summary.counts.exists == 1
    assert summary.counts.copied == 0
    assert summary.counts.sidecar_copied == 1
    assert summary.counts.sidecar_skipped == 0
    assert summary.counts.failed == 0
    assert sorted(path.name for path in target.iterdir()) == [
        "IMG_1234.CR3",
        "IMG_1234.XMP",
    ]
    assert (target / "IMG_1234.XMP").read_bytes() == xmp.read_bytes()
    assert (target / "IMG_1234.CR3").read_bytes() == existing_main_bytes


def test_sidecar_follows_renamed_cr3_and_is_imported_once(
    tmp_path: Path, make_source, make_cr3, make_jpeg, write_file, run_import
) -> None:
    """验收 22：CR3、JPG、XMP 同时导入；XMP 只导入一次；CR3 冲突改名 IMG_1234_1.CR3 时 XMP 改名 IMG_1234_1.XMP。"""
    root = tmp_path / "source"
    make_cr3(root / "DCIM" / "IMG_1234.CR3", exif_time="2024:01:01 12:00:00")
    make_jpeg(root / "DCIM" / "IMG_1234.JPG", exif_time="2024:01:01 12:00:00")
    xmp = write_file(root / "DCIM" / "IMG_1234.XMP", b"<xmp>source</xmp>")
    source = make_source(root)
    target = tmp_path / "target"
    target.mkdir()
    # 目标已有同名 CR3，内容不同 -> 冲突
    make_cr3(
        target / "IMG_1234.CR3",
        exif_time="2024:01:02 12:00:00",
        dimensions=(96, 72),
        color=(5, 6, 7),
    )

    _scan, summary, _events = run_import(source, target, include_sidecars=True)

    assert summary.counts.copied == 2
    assert summary.counts.renamed == 1
    assert summary.counts.sidecar_copied == 1
    assert summary.counts.sidecar_skipped == 0
    assert summary.counts.failed == 0
    names = sorted(path.name for path in target.iterdir())
    assert names == [
        "IMG_1234.CR3",
        "IMG_1234.JPG",
        "IMG_1234_1.CR3",
        "IMG_1234_1.XMP",
    ]
    assert (target / "IMG_1234.XMP").exists() is False
    assert (target / "IMG_1234_1.XMP").read_bytes() == xmp.read_bytes()
    assert len([name for name in names if name.lower().endswith(".xmp")]) == 1


def test_hash_verify_existing_xmp_is_skipped_not_renamed(
    tmp_path: Path, make_source, make_cr3, write_file, constant_reader, run_import
) -> None:
    """验收 33：哈希校验开启、目标已有内容不同的同名 XMP 时，XMP 跳过并报告，不改名。"""
    root = tmp_path / "source"
    make_cr3(root / "DCIM" / "IMG_1234.CR3")
    source_xmp = write_file(root / "DCIM" / "IMG_1234.XMP", b"<xmp>source-different</xmp>")
    source = make_source(root)
    reader = constant_reader(RawTime(TimeSource.EXIF, "2024:01:01 12:00:00"))
    target = tmp_path / "target"
    target.mkdir()
    existing = write_file(target / "IMG_1234.XMP", b"<xmp>target</xmp>")

    _scan, summary, _events = run_import(
        source,
        target,
        reader=reader,
        include_sidecars=True,
        hash_verify=True,
    )

    assert summary.counts.copied == 1
    assert summary.counts.sidecar_copied == 0
    assert summary.counts.sidecar_skipped == 1
    assert summary.counts.failed == 0
    assert (target / "IMG_1234.XMP").read_bytes() == existing.read_bytes()
    assert not (target / "IMG_1234_1.XMP").exists()
    assert sorted(path.name for path in target.iterdir()) == [
        "IMG_1234.CR3",
        "IMG_1234.XMP",
    ]
    assert summary.sidecar_skips[0].source_path == os.fspath(source_xmp)
    assert summary.report_path is not None


def test_two_source_dirs_sidecars_with_same_target_name_second_skipped(
    tmp_path: Path, make_source, make_cr3, make_jpeg, write_file, constant_reader, run_import
) -> None:
    """验收 40：同批两个不同源目录的附属文件派生出同名目标，后一个跳过并报告，目标里只有一个该名字的文件。"""
    root = tmp_path / "source"
    make_cr3(root / "DCIM" / "1" / "IMG_1234.CR3")
    xmp_first = write_file(root / "DCIM" / "1" / "IMG_1234.XMP", b"<xmp>first</xmp>")
    make_jpeg(root / "DCIM" / "2" / "IMG_1234.JPG")
    xmp_second = write_file(root / "DCIM" / "2" / "IMG_1234.XMP", b"<xmp>second</xmp>")
    source = make_source(root)
    reader = constant_reader(RawTime(TimeSource.EXIF, "2024:01:01 12:00:00"))
    target = tmp_path / "target"
    target.mkdir()

    _scan, summary, _events = run_import(
        source, target, reader=reader, include_sidecars=True
    )

    assert summary.counts.copied == 2
    assert summary.counts.sidecar_copied == 1
    assert summary.counts.sidecar_skipped == 1
    assert summary.counts.failed == 0
    names = sorted(path.name for path in target.iterdir())
    assert names == ["IMG_1234.CR3", "IMG_1234.JPG", "IMG_1234.XMP"]
    assert (target / "IMG_1234.XMP").read_bytes() == xmp_first.read_bytes()
    assert len(summary.sidecar_skips) == 1
    skip = summary.sidecar_skips[0]
    assert skip.source_path == os.fspath(xmp_second)
    assert skip.name == "IMG_1234.XMP"
    assert "本批内" in skip.reason
    assert summary.report_path is not None
    report = summary.report_path.read_text(encoding="utf-8")
    assert os.fspath(xmp_second) in report
