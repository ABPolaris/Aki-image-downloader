"""验收 39：异常退出后目标盘未挂载，残留记录保留；目标盘接入后残留临时文件被清理。"""

from __future__ import annotations

from pathlib import Path

import pytest

from aki_image_downloader.core import fsops, inflight
from aki_image_downloader.core import target as target_module
from aki_image_downloader.core.models import RawTime, TimeSource


def test_inflight_record_kept_while_target_unmounted_then_cleaned_after_attach(
    tmp_path: Path,
    make_source,
    write_file,
    constant_reader,
    run_import,
    temp_files,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """验收 39：上次导入异常退出、当时目标盘没挂载：记录保留；之后接入目标盘，残留临时文件被清理。"""
    source_root = tmp_path / "source"
    write_file(source_root / "DCIM" / "IMG_0001.JPG", b"image")
    source = make_source(source_root)
    reader = constant_reader(RawTime(TimeSource.EXIF, "2024:01:01 12:00:00"))
    target = tmp_path / "target"
    target.mkdir()
    real_identify = target_module.identify_volume
    real_copy = fsops.copy_fd

    def crash_after_copy(src_fd, dst_fd, **kwargs):
        real_copy(src_fd, dst_fd, **kwargs)
        raise KeyboardInterrupt()

    monkeypatch.setattr(fsops, "copy_fd", crash_after_copy)
    with pytest.raises(KeyboardInterrupt):
        run_import(source, target, reader=reader)

    records = inflight.read_records()
    parts = temp_files(target)
    assert len(records) == 1
    assert len(parts) == 1
    assert records[0].batch_id in parts[0].name

    # 目标盘此刻访问不到：记录和临时文件都必须保留
    monkeypatch.setattr(target_module, "identify_volume", lambda path: None)
    assert inflight.cleanup_residues() == []
    assert inflight.read_records() == records
    assert temp_files(target) == parts

    # 目标盘重新接入：清理临时文件并删除记录
    monkeypatch.setattr(target_module, "identify_volume", real_identify)
    cleaned = inflight.cleanup_residues()
    assert cleaned == [records[0].batch_id]
    assert inflight.read_records() == []
    assert temp_files(target) == []
