"""验收 9、38：目标卷未挂载与目标卷标识（无 UUID 时比较总容量）。"""

from __future__ import annotations

import dataclasses
import os
from pathlib import Path

import pytest

from aki_image_downloader.core import target as target_module
from aki_image_downloader.core.models import (
    RawTime,
    TargetStatus,
    TimeSource,
    VolumeIdentity,
)


def test_target_unmounted_refused_without_creating_dirs_then_recovers(
    tmp_path: Path,
    make_source,
    write_file,
    constant_reader,
    run_import,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """验收 9：目标盘未挂载时导入被拒绝、挂载点下不产生任何目录；重新接入后校验通过、导入恢复。

    下拉框/导入按钮的禁用与恢复属于界面，核心层验证 check_target 的 NOT_MOUNTED/OK 与导入拒绝/恢复。
    """
    source_root = tmp_path / "source"
    write_file(source_root / "DCIM" / "A.JPG", b"data")
    source = make_source(source_root)
    reader = constant_reader(RawTime(TimeSource.EXIF, "2024:01:01 12:00:00"))
    mount_point = tmp_path / "mnt"
    mount_point.mkdir()
    target_root = mount_point / "target"
    volume = VolumeIdentity(
        mount_point=os.fspath(mount_point),
        fs_type="ext4",
        uuid="11111111-2222-3333-4444-555555555555",
        label="TARGET",
        total_bytes=None,
    )

    monkeypatch.setattr(target_module, "identify_volume", lambda path: None)
    assert target_module.check_target(target_root, volume, None) is TargetStatus.NOT_MOUNTED
    _scan1, first, _events1 = run_import(
        source, target_root, reader=reader, target_volume=volume
    )
    assert first.refused is True
    assert "目标盘未挂载" in first.refused_reason
    assert not target_root.exists()
    assert list(mount_point.iterdir()) == []

    # 目标盘接入：目标卷标识重新可解析
    monkeypatch.setattr(target_module, "identify_volume", lambda path: volume)
    assert target_module.check_target(target_root, volume, None) is TargetStatus.OK
    _scan2, second, _events2 = run_import(
        source, target_root, reader=reader, target_volume=volume
    )
    assert second.refused is False
    assert second.counts.copied == 1
    assert (target_root / "A.JPG").is_file()


def test_uuidless_target_volume_with_different_capacity_is_refused(
    tmp_path: Path,
    make_source,
    write_file,
    constant_reader,
    run_import,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """验收 38：目标盘没有有效 UUID，换成同卷标、同类型但容量不同的盘挂到同一挂载点时，导入被拒绝并提示重新设置。"""
    source_root = tmp_path / "source"
    write_file(source_root / "DCIM" / "A.JPG", b"data")
    source = make_source(source_root)
    reader = constant_reader(RawTime(TimeSource.EXIF, "2024:01:01 12:00:00"))
    target_root = tmp_path / "target"
    target_root.mkdir()
    (target_root / "keep.txt").write_text("old", encoding="utf-8")
    expected = VolumeIdentity(
        mount_point=os.fspath(target_root),
        fs_type="exfat",
        uuid=None,
        label="CARD",
        total_bytes=1000,
    )
    actual = dataclasses.replace(expected, total_bytes=2000)

    assert target_module.volume_matches(expected, actual) is False
    monkeypatch.setattr(target_module, "identify_volume", lambda path: actual)
    assert target_module.check_target(target_root, expected, None) is TargetStatus.CHANGED

    _scan, summary, _events = run_import(
        source, target_root, reader=reader, target_volume=expected
    )

    assert summary.refused is True
    assert "目标盘未挂载，请重新设置目标目录" in summary.refused_reason
    assert sorted(path.name for path in target_root.iterdir()) == ["keep.txt"]
    assert (target_root / "keep.txt").read_text(encoding="utf-8") == "old"
    assert not (target_root / "A.JPG").exists()
