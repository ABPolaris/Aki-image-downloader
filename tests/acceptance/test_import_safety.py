"""验收 5、6、7、25、27、28、30、31、35、36、37：导入中断、校验与不覆盖。"""

from __future__ import annotations

import dataclasses
import errno
import os
from pathlib import Path

import pytest

from aki_image_downloader.core import fsops, inflight
from aki_image_downloader.core import target as target_module
from aki_image_downloader.core.cancel import CancelToken
from aki_image_downloader.core.models import (
    DateFormat,
    ImportFinished,
    ImportProgress,
    RawTime,
    SubfolderMode,
    SubfolderSetting,
    TargetStatus,
    TimeSource,
)
from aki_image_downloader.core.target import TargetLostError

EXIF_TIME = "2024:01:01 12:00:00"


def test_source_unplug_mid_import_aborts_cleanly_and_next_start_cleans_residue(
    tmp_path: Path,
    make_source,
    write_file,
    constant_reader,
    run_import,
    temp_files,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """验收 5：导入中拔出读卡器，程序不崩溃并给出汇总，目标除临时文件外没有半截文件；
    再次启动时（核心层为导入开始前）残留的 .aki-image-downloader.*.part 被清理。
    """
    source_root = tmp_path / "source"
    first = write_file(source_root / "DCIM" / "A.JPG", b"first")
    second = write_file(source_root / "DCIM" / "B.JPG", b"second")
    third = write_file(source_root / "DCIM" / "C.JPG", b"third")
    first_bytes = first.read_bytes()
    second_bytes = second.read_bytes()
    third_bytes = third.read_bytes()
    source = make_source(source_root)
    reader = constant_reader(RawTime(TimeSource.EXIF, EXIF_TIME))
    target = tmp_path / "target"
    target.mkdir()

    # 模拟上一次异常退出留下的临时文件与 inflight 记录
    volume = target_module.identify_volume(target)
    assert volume is not None
    stale_batch = "20260101000000-aaaa"
    stale_part = target / inflight.temp_name(stale_batch, 1)
    stale_part.write_bytes(b"stale")
    inflight.write_record(
        inflight.InflightRecord(
            batch_id=stale_batch,
            target_root=os.fspath(target),
            volume=volume,
            dirs=("",),
        )
    )
    assert len(inflight.read_records()) == 1

    source_gone = source_root.with_name("source-unplugged")
    calls = {"n": 0}
    real_copy = fsops.copy_fd

    def unplug_during_second_copy(src_fd, dst_fd, **kwargs):
        calls["n"] += 1
        if calls["n"] == 2:
            source_root.rename(source_gone)
            raise OSError(errno.EIO, "input/output error")
        return real_copy(src_fd, dst_fd, **kwargs)

    monkeypatch.setattr(fsops, "copy_fd", unplug_during_second_copy)

    _scan, summary, _events = run_import(source, target, reader=reader)

    assert summary.aborted is True
    assert summary.cancelled is False
    assert summary.pending_cleanup is False
    assert "源设备" in summary.aborted_reason
    assert summary.counts.copied == 1
    assert summary.counts.failed == 0
    assert summary.counts.unfinished == 2

    # 已完成的文件保留且内容完整；没有正式名字的半截文件
    assert sorted(path.name for path in target.iterdir()) == ["A.JPG"]
    assert (target / "A.JPG").read_bytes() == first_bytes
    assert temp_files(target) == []
    # 导入开始前已把上次留下的临时文件清理掉
    assert not stale_part.exists()
    assert inflight.read_records() == []
    assert not source_root.exists()
    assert (source_gone / "DCIM" / "B.JPG").read_bytes() == second_bytes
    assert (source_gone / "DCIM" / "C.JPG").read_bytes() == third_bytes
    assert source_gone.is_dir()


def test_simulated_power_loss_leaves_no_formal_partial_file_then_cleanup(
    tmp_path: Path,
    make_source,
    write_file,
    constant_reader,
    run_import,
    temp_files,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """验收 6：导入中模拟断电（抛 BaseException 而非 Exception），目标没有正式名字的空文件或半截文件；
    残留的临时文件和记录由 cleanup_residues 清理。
    """
    source_root = tmp_path / "source"
    source_file = write_file(
        source_root / "DCIM" / "IMG_0001.JPG", b"full-image-bytes"
    )
    source = make_source(source_root)
    reader = constant_reader(RawTime(TimeSource.EXIF, EXIF_TIME))
    target = tmp_path / "target"
    target.mkdir()
    real_copy = fsops.copy_fd

    def power_loss(src_fd, dst_fd, **kwargs):
        real_copy(src_fd, dst_fd, **kwargs)
        # BaseException 子类：导入器的普通异常处理不能吞掉它
        raise KeyboardInterrupt()

    monkeypatch.setattr(fsops, "copy_fd", power_loss)

    with pytest.raises(KeyboardInterrupt):
        run_import(source, target, reader=reader)

    assert not (target / "IMG_0001.JPG").exists()
    formal_files = [
        path
        for path in target.rglob("*")
        if path.is_file()
        and not (
            path.name.startswith(inflight.TEMP_PREFIX)
            and path.name.endswith(inflight.TEMP_SUFFIX)
        )
    ]
    assert formal_files == [], "断电后不能出现有正式名字的文件"
    parts = temp_files(target)
    assert len(parts) == 1
    records = inflight.read_records()
    assert len(records) == 1
    assert records[0].batch_id in parts[0].name
    assert records[0].dirs == ("",)

    cleaned = inflight.cleanup_residues()
    assert cleaned == [records[0].batch_id]
    assert temp_files(target) == []
    assert inflight.read_records() == []
    assert not (target / "IMG_0001.JPG").exists()
    # 源文件原样保留
    assert source_file.read_bytes() == b"full-image-bytes"


def test_space_precheck_refuses_before_writing_and_reports_needed_and_free(
    tmp_path: Path,
    make_source,
    write_file,
    constant_reader,
    run_import,
    temp_files,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """验收 7：扣除已存在文件后剩余空间仍不足（含 2% 余量）时，开始复制前拒绝并给出所需与剩余空间。"""
    source_root = tmp_path / "source"
    new_file = write_file(source_root / "DCIM" / "NEW.JPG", b"n" * 1000)
    existing = write_file(source_root / "DCIM" / "OLD.JPG", b"o" * 200)
    source = make_source(source_root)
    reader = constant_reader(RawTime(TimeSource.EXIF, EXIF_TIME))
    target = tmp_path / "target"
    target.mkdir()
    write_file(target / "OLD.JPG", existing.read_bytes())

    needed = new_file.stat().st_size
    # 剩余空间恰好等于要复制的字节数，但不满足 2% 余量
    monkeypatch.setattr(target_module.TargetRoot, "free_bytes", lambda self: needed)

    _scan, summary, _events = run_import(source, target, reader=reader)

    assert summary.refused is True
    assert summary.aborted is False
    assert summary.needed_bytes == needed
    assert summary.free_bytes == needed
    assert "空间不足" in summary.refused_reason
    assert f"需要 {needed} 字节" in summary.refused_reason
    assert f"剩余 {needed} 字节" in summary.refused_reason
    # 没有开始复制：新文件不存在、旧文件未改写、没有临时文件或记录
    assert sorted(path.name for path in target.iterdir()) == ["OLD.JPG"]
    assert not (target / "NEW.JPG").exists()
    assert (target / "OLD.JPG").read_bytes() == b"o" * 200
    assert temp_files(target) == []
    assert inflight.read_records() == []


def test_hash_verify_shows_verifying_state_on_success(
    tmp_path: Path,
    make_source,
    write_file,
    constant_reader,
    run_import,
) -> None:
    """验收 25：开启哈希校验时，每个文件复制后显示“校验中”，正常完成后落盘。"""
    source_root = tmp_path / "source"
    source_file = write_file(source_root / "DCIM" / "A.JPG", b"source-content")
    source = make_source(source_root)
    reader = constant_reader(RawTime(TimeSource.EXIF, EXIF_TIME))
    target = tmp_path / "target"
    target.mkdir()
    events: list = []

    _scan, summary, events = run_import(
        source, target, reader=reader, hash_verify=True, events=events
    )

    assert summary.counts.copied == 1
    assert summary.counts.failed == 0
    assert (target / "A.JPG").read_bytes() == source_file.read_bytes()
    verifying = [
        event
        for event in events
        if isinstance(event, ImportProgress)
        and event.current_state == "校验中"
        and event.current_name == "A.JPG"
    ]
    assert verifying, "哈希校验时复制后应发“校验中”子状态"


def test_hash_mismatch_fails_the_file_and_deletes_temp(
    tmp_path: Path,
    make_source,
    write_file,
    constant_reader,
    run_import,
    temp_files,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """验收 25：哈希不一致时该文件按失败处理并删除临时文件，不落盘。"""
    source_root = tmp_path / "source"
    write_file(source_root / "DCIM" / "A.JPG", b"source-content")
    source = make_source(source_root)
    reader = constant_reader(RawTime(TimeSource.EXIF, EXIF_TIME))
    target = tmp_path / "target"
    target.mkdir()

    monkeypatch.setattr(fsops, "hash_file", lambda path, **kwargs: "deliberately-wrong")

    _scan, summary, _events = run_import(
        source, target, reader=reader, hash_verify=True
    )

    assert summary.counts.failed == 1
    assert summary.counts.copied == 0
    assert summary.counts.renamed == 0
    assert "校验不一致" in summary.failures[0].reason
    assert list(target.iterdir()) == []
    assert temp_files(target) == []
    assert inflight.read_records() == []
    assert summary.report_path is not None


def test_windows_reserved_name_on_exfat_fails_and_is_reported(
    tmp_path: Path,
    make_source,
    write_file,
    constant_reader,
    run_import,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """验收 27：源文件名 CON.JPG 导入到 exFAT 目标时跳过、按失败报告并说明原因。"""
    source_root = tmp_path / "source"
    write_file(source_root / "DCIM" / "CON.JPG", b"reserved")
    source = make_source(source_root)
    reader = constant_reader(RawTime(TimeSource.EXIF, EXIF_TIME))
    target = tmp_path / "target"
    target.mkdir()
    real_volume = target_module.identify_volume(target)
    assert real_volume is not None
    # 目标实际是测试机的 ext4；把目标卷模拟成 exFAT，验证 4.6 的命名限制
    exfat_volume = dataclasses.replace(real_volume, fs_type="exfat")
    monkeypatch.setattr(target_module, "identify_volume", lambda path: exfat_volume)

    _scan, summary, _events = run_import(
        source, target, reader=reader, target_volume=exfat_volume
    )

    assert summary.counts.copied == 0
    assert summary.counts.failed == 1
    assert summary.failures[0].name == "CON.JPG"
    assert "保留名" in summary.failures[0].reason
    assert list(target.iterdir()) == []
    assert summary.report_path is not None
    report = summary.report_path.read_text(encoding="utf-8")
    assert "CON.JPG" in report
    assert summary.failures[0].reason in report


def test_target_on_same_block_device_is_refused(
    tmp_path: Path,
    make_source,
    write_file,
    constant_reader,
    run_import,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """验收 28（4.5）：目标与来源在同一分区（按块设备）时拒绝导入，保留原目标不做任何写入。"""
    source_root = tmp_path / "source"
    write_file(source_root / "DCIM" / "A.JPG", b"data")
    source = make_source(source_root, block_device="/dev/accept-source")
    reader = constant_reader(RawTime(TimeSource.EXIF, EXIF_TIME))
    target = tmp_path / "target"
    target.mkdir()
    (target / "keep.txt").write_text("old", encoding="utf-8")
    volume = target_module.identify_volume(target)
    assert volume is not None

    monkeypatch.setattr(
        target_module.mounts,
        "block_device_of",
        lambda path: source.block_device,
    )

    assert (
        target_module.check_target(target, volume, source)
        is TargetStatus.SAME_AS_SOURCE
    )
    _scan, summary, _events = run_import(
        source, target, reader=reader, target_volume=volume
    )

    assert summary.refused is True
    assert "同一分区" in summary.refused_reason
    assert sorted(path.name for path in target.iterdir()) == ["keep.txt"]
    assert (target / "keep.txt").read_text(encoding="utf-8") == "old"
    assert not (target / "A.JPG").exists()
    assert inflight.read_records() == []


def test_target_symlink_subfolder_fails_without_writing_source(
    tmp_path: Path,
    make_source,
    make_jpeg,
    constant_reader,
    run_import,
    temp_files,
) -> None:
    """验收 30：目标里的子文件夹是指向源盘的符号链接时，要写入该子文件夹的文件失败，源盘不新增文件。"""
    source_root = tmp_path / "source"
    make_jpeg(
        source_root / "DCIM" / "IMG_0001.JPG",
        exif_time="2024:01:02 12:00:00",
    )
    source = make_source(source_root)
    reader = constant_reader(RawTime(TimeSource.EXIF, "2024:01:02 12:00:00"))
    target = tmp_path / "target"
    target.mkdir()
    link = target / "2024-01-02"
    os.symlink(source_root, link)
    before = sorted(
        path.relative_to(source_root) for path in source_root.rglob("*")
    )

    _scan, summary, _events = run_import(
        source,
        target,
        reader=reader,
        subfolder=SubfolderSetting(
            mode=SubfolderMode.BY_DATE, date_format=DateFormat.YMD_DASH
        ),
    )

    assert summary.counts.failed == 1
    assert summary.counts.copied == 0
    assert link.is_symlink()
    after = sorted(
        path.relative_to(source_root) for path in source_root.rglob("*")
    )
    assert after == before, "符号链接目标上不应新增任何目录或文件"
    assert temp_files(target) == []
    assert inflight.read_records() == []
    assert summary.report_path is not None


def test_target_name_occupied_at_finalize_fails_without_suffix_copy(
    tmp_path: Path,
    make_source,
    write_file,
    constant_reader,
    run_import,
    temp_files,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """验收 31：落盘时目标名被别的程序占用，该文件失败并删除临时文件，目标目录没有多出 _N 副本。"""
    source_root = tmp_path / "source"
    write_file(source_root / "DCIM" / "A.JPG", b"source")
    source = make_source(source_root)
    reader = constant_reader(RawTime(TimeSource.EXIF, EXIF_TIME))
    target = tmp_path / "target"
    target.mkdir()
    real_copy = fsops.copy_fd

    def occupy_name_after_copy(src_fd, dst_fd, **kwargs):
        result = real_copy(src_fd, dst_fd, **kwargs)
        (target / "A.JPG").write_bytes(b"occupied-by-another-program")
        return result

    monkeypatch.setattr(fsops, "copy_fd", occupy_name_after_copy)

    _scan, summary, _events = run_import(source, target, reader=reader)

    assert summary.counts.copied == 0
    assert summary.counts.failed == 1
    assert "目标名被占用" in summary.failures[0].reason
    assert sorted(path.name for path in target.iterdir()) == ["A.JPG"]
    assert (target / "A.JPG").read_bytes() == b"occupied-by-another-program"
    assert not (target / "A_1.JPG").exists()
    assert temp_files(target) == []
    assert inflight.read_records() == []
    assert summary.report_path is not None


def test_user_cancel_keeps_completed_files_and_cleans_temp(
    tmp_path: Path,
    make_source,
    write_file,
    constant_reader,
    run_import,
    temp_files,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """验收 35（核心部分）：导入中点取消时，已完成的文件保留，临时文件清理完才结束；目标卷仍在。"""
    source_root = tmp_path / "source"
    first = write_file(source_root / "DCIM" / "A.JPG", b"first")
    second = write_file(source_root / "DCIM" / "B.JPG", b"second")
    source = make_source(source_root)
    reader = constant_reader(RawTime(TimeSource.EXIF, EXIF_TIME))
    target = tmp_path / "target"
    target.mkdir()
    token = CancelToken()
    real_copy = fsops.copy_fd
    calls = {"n": 0}

    def cancel_after_first(src_fd, dst_fd, **kwargs):
        calls["n"] += 1
        result = real_copy(src_fd, dst_fd, **kwargs)
        if calls["n"] == 1:
            token.cancel()
        return result

    monkeypatch.setattr(fsops, "copy_fd", cancel_after_first)

    _scan, summary, events = run_import(
        source, target, reader=reader, cancel=token
    )

    assert summary.aborted is True
    assert summary.cancelled is True
    assert summary.pending_cleanup is False
    assert summary.counts.copied == 1
    assert summary.counts.failed == 0
    assert summary.counts.unfinished == 1
    assert sorted(path.name for path in target.iterdir()) == ["A.JPG"]
    assert (target / "A.JPG").read_bytes() == first.read_bytes()
    assert not (target / "B.JPG").exists()
    assert temp_files(target) == []
    assert inflight.read_records() == []
    assert isinstance(events[-1], ImportFinished)
    assert events[-1].summary is summary
    assert second.read_bytes() == b"second"


def test_target_unplug_mid_import_enters_pending_cleanup_and_cleans_after_reattach(
    tmp_path: Path,
    make_source,
    write_file,
    constant_reader,
    run_import,
    temp_files,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """验收 36：导入中目标盘被拔掉，立即中止整批并进入“已中止、待清理”，目标无正式名字的半截文件；
    目标重新接入后临时文件与记录被清理。
    """
    source_root = tmp_path / "source"
    first = write_file(source_root / "DCIM" / "A.JPG", b"first")
    write_file(source_root / "DCIM" / "B.JPG", b"second")
    source = make_source(source_root)
    reader = constant_reader(RawTime(TimeSource.EXIF, EXIF_TIME))
    target = tmp_path / "target"
    target.mkdir()
    state = {"lost": False}
    calls = {"n": 0}
    real_copy = fsops.copy_fd

    def lose_on_second(src_fd, dst_fd, **kwargs):
        calls["n"] += 1
        if calls["n"] == 2:
            state["lost"] = True
            raise TargetLostError("目标卷不可访问")
        return real_copy(src_fd, dst_fd, **kwargs)

    real_is_valid = target_module.TargetRoot.is_valid

    def fake_is_valid(self):
        if state["lost"]:
            return False
        return real_is_valid(self)

    monkeypatch.setattr(fsops, "copy_fd", lose_on_second)
    monkeypatch.setattr(target_module.TargetRoot, "is_valid", fake_is_valid)

    _scan, summary, _events = run_import(source, target, reader=reader)

    assert summary.aborted is True
    assert summary.cancelled is False
    assert summary.pending_cleanup is True
    assert summary.counts.copied == 1
    assert summary.counts.failed == 0
    assert summary.counts.unfinished == 1
    # 已完成的文件完整；没有 B.JPG 这个正式名字的半截文件；临时文件与记录保留待清理
    assert (target / "A.JPG").read_bytes() == first.read_bytes()
    assert not (target / "B.JPG").exists()
    assert len(temp_files(target)) == 1
    records = inflight.read_records()
    assert len(records) == 1
    assert records[0].batch_id == summary.batch_id

    state["lost"] = False
    cleaned = inflight.cleanup_residues()
    assert cleaned == [summary.batch_id]
    assert temp_files(target) == []
    assert inflight.read_records() == []
    assert (target / "A.JPG").read_bytes() == first.read_bytes()


def test_target_year_symlink_fails_without_writing_source(
    tmp_path: Path,
    make_source,
    make_jpeg,
    constant_reader,
    run_import,
    temp_files,
) -> None:
    """验收 37：目标目录里的 2026 是指向源盘的符号链接、日期格式 YYYY/MM/DD 时，源盘不新增目录或文件，该批文件失败。"""
    source_root = tmp_path / "source"
    make_jpeg(
        source_root / "DCIM" / "IMG_0001.JPG",
        exif_time="2026:01:02 12:00:00",
    )
    source = make_source(source_root)
    reader = constant_reader(RawTime(TimeSource.EXIF, "2026:01:02 12:00:00"))
    target = tmp_path / "target"
    target.mkdir()
    link = target / "2026"
    os.symlink(source_root, link)
    before = sorted(
        path.relative_to(source_root) for path in source_root.rglob("*")
    )

    _scan, summary, _events = run_import(
        source,
        target,
        reader=reader,
        subfolder=SubfolderSetting(
            mode=SubfolderMode.BY_DATE, date_format=DateFormat.YMD_SLASH
        ),
    )

    assert summary.counts.failed == 1
    assert summary.counts.copied == 0
    assert link.is_symlink()
    assert sorted(path.name for path in target.iterdir()) == ["2026"]
    after = sorted(
        path.relative_to(source_root) for path in source_root.rglob("*")
    )
    assert after == before, "源盘上不应新增任何目录或文件"
    assert not (source_root / "01").exists()
    assert temp_files(target) == []
    assert inflight.read_records() == []
    assert summary.report_path is not None
