"""导入流水线（core/importer.py）的单元测试。"""

from __future__ import annotations

import errno
import os
import re
import stat
from dataclasses import replace
from pathlib import Path
from types import SimpleNamespace

import pytest

from aki_image_downloader.core import formats, fsops, importer, inflight, paths
from aki_image_downloader.core import naming
from aki_image_downloader.core import target as target_module
from aki_image_downloader.core.cancel import CancelToken
from aki_image_downloader.core.importer import ImportJob, make_batch_id
from aki_image_downloader.core.models import (
    DateFormat,
    FileEntry,
    ImportCounts,
    ImportFinished,
    ImportPhase,
    ImportProgress,
    ImportRequest,
    ImportSummary,
    MediaFile,
    PlanAction,
    RawTime,
    SourceDevice,
    SubfolderMode,
    SubfolderSetting,
    TimeOffsetSetting,
    TimeSource,
)
from aki_image_downloader.core.target import TargetLostError

FIXED_MTIME_NS = 1_700_000_000_000_000_000
EXIF_A = RawTime(TimeSource.EXIF, "2024:01:01 12:00:00")
EXIF_B = RawTime(TimeSource.EXIF, "2024:01:01 12:00:05")


@pytest.fixture(autouse=True)
def _isolate_state(xdg):
    return xdg


@pytest.fixture
def source_root(tmp_path: Path) -> Path:
    path = tmp_path / "source"
    path.mkdir()
    return path


@pytest.fixture
def target_root(tmp_path: Path) -> Path:
    return tmp_path / "target"


@pytest.fixture
def volume(tmp_path: Path):
    result = target_module.identify_volume(tmp_path)
    assert result is not None
    return result


class FakeReader:
    def __init__(self, default: RawTime | None = None, by_name: dict[str, RawTime] | None = None) -> None:
        self.default = default if default is not None else EXIF_A
        self.by_name = dict(by_name or {})

    def read_time(self, path: Path) -> RawTime | None:
        return self.by_name.get(Path(path).name, self.default)


def _write_file(path: Path, data: bytes, mtime_ns: int = FIXED_MTIME_NS) -> Path:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_bytes(data)
    os.utime(path, ns=(mtime_ns, mtime_ns))
    return path


def _add_media(
    source_root: Path,
    rel_name: str,
    data: bytes = b"data",
    *,
    raw_time: RawTime | None = EXIF_A,
    kind=None,
) -> MediaFile:
    path = _write_file(source_root / rel_name, data)
    st = path.stat()
    resolved_kind = kind if kind is not None else formats.classify(path.name)
    assert resolved_kind is not None, f"不是媒体文件：{path.name}"
    return MediaFile(
        path=path,
        rel_path=rel_name,
        name=path.name,
        size=st.st_size,
        mtime_ns=st.st_mtime_ns,
        kind=resolved_kind,
        raw_time=raw_time if raw_time is not None else RawTime(TimeSource.NONE),
    )


def _file_entry(path: Path) -> FileEntry:
    st = path.stat()
    return FileEntry(
        path=path,
        rel_path=path.name,
        name=path.name,
        size=st.st_size,
        mtime_ns=st.st_mtime_ns,
    )


def _request(
    source_root: Path,
    target_root: Path,
    files: list[MediaFile] | tuple[MediaFile, ...],
    *,
    volume,
    sidecars: tuple[FileEntry, ...] = (),
    include_sidecars: bool = False,
    hash_verify: bool = False,
    subfolder: SubfolderSetting | None = None,
    time_offset: TimeOffsetSetting | None = None,
) -> ImportRequest:
    return ImportRequest(
        source=SourceDevice(
            block_device="/dev/sdb1",
            mount_point=source_root,
            label="CARD",
            fs_type="exfat",
            uuid="11111111-2222-3333-4444-555555555555",
            total_bytes=1024,
        ),
        files=tuple(files),
        sidecars=tuple(sidecars),
        target_root=target_root,
        target_volume=volume,
        subfolder=subfolder or SubfolderSetting(),
        time_offset=time_offset or TimeOffsetSetting(),
        include_sidecars=include_sidecars,
        hash_verify=hash_verify,
    )


def _temp_files(root: Path) -> list[Path]:
    if not root.exists():
        return []
    found: list[Path] = []
    for dirpath, _dirnames, filenames in os.walk(root, followlinks=False):
        for name in filenames:
            if name.startswith(inflight.TEMP_PREFIX) and name.endswith(inflight.TEMP_SUFFIX):
                found.append(Path(dirpath) / name)
    return found


def _summary_events(events: list) -> list[ImportFinished]:
    return [event for event in events if isinstance(event, ImportFinished)]


# ---------------------------------------------------------------- 基本流程


def test_second_import_all_exists_without_report(
    source_root: Path, target_root: Path, volume
) -> None:
    target_root.mkdir()
    media = _add_media(source_root, "DCIM/IMG_0001.JPG", b"hello-world", raw_time=EXIF_A)
    reader = FakeReader(EXIF_A)
    first = ImportJob(
        _request(source_root, target_root, [media], volume=volume), reader=reader
    ).run()

    assert not first.refused and not first.aborted
    assert first.counts.copied == 1
    assert first.counts.bytes_copied == len(b"hello-world")
    target_file = target_root / "IMG_0001.JPG"
    assert target_file.read_bytes() == b"hello-world"
    assert stat.S_IMODE(target_file.stat().st_mode) == 0o644
    assert target_file.stat().st_mtime_ns == FIXED_MTIME_NS
    assert first.report_path is None
    assert _temp_files(target_root) == []
    assert inflight.read_records() == []

    second = ImportJob(
        _request(source_root, target_root, [media], volume=volume), reader=reader
    ).run()

    assert second.counts.exists == 1
    assert second.counts.exists_size_only == 0
    assert second.counts.copied == 0
    assert second.counts.failed == 0
    assert second.report_path is None
    assert sorted(path.name for path in target_root.iterdir()) == ["IMG_0001.JPG"]
    assert _temp_files(target_root) == []
    assert inflight.read_records() == []


def test_conflict_rename_and_report_content(
    source_root: Path, target_root: Path, volume
) -> None:
    target_root.mkdir()
    (target_root / "DSC0001.JPG").write_bytes(b"old")
    media = _add_media(source_root, "DSC0001.JPG", b"new-content", raw_time=EXIF_A)
    reader = FakeReader(EXIF_A)

    summary = ImportJob(
        _request(source_root, target_root, [media], volume=volume), reader=reader
    ).run()

    assert summary.counts.copied == 1
    assert summary.counts.renamed == 1
    assert summary.counts.failed == 0
    assert (target_root / "DSC0001.JPG").read_bytes() == b"old"
    assert (target_root / "DSC0001_1.JPG").read_bytes() == b"new-content"
    assert len(summary.conflicts) == 1
    conflict = summary.conflicts[0]
    assert conflict.source_path == str(media.path)
    assert conflict.name == "DSC0001.JPG"
    assert "大小不同" in conflict.reason
    assert conflict.new_name == "DSC0001_1.JPG"
    assert conflict.dest_path == str(target_root / "DSC0001_1.JPG")

    assert summary.report_path is not None
    report = summary.report_path.read_text(encoding="utf-8")
    assert "DSC0001.JPG" in report
    assert str(media.path) in report
    assert "大小不同" in report
    assert "DSC0001_1.JPG" in report
    assert "冲突改名=1" in report


def test_conflict_rename_is_idempotent_on_second_import(
    source_root: Path, target_root: Path, volume
) -> None:
    target_root.mkdir()
    (target_root / "DSC0001.JPG").write_bytes(b"old")
    media = _add_media(source_root, "DSC0001.JPG", b"new-content", raw_time=EXIF_A)
    reader = FakeReader(EXIF_A)
    first = ImportJob(
        _request(source_root, target_root, [media], volume=volume), reader=reader
    ).run()
    assert first.counts.renamed == 1

    second = ImportJob(
        _request(source_root, target_root, [media], volume=volume), reader=reader
    ).run()

    assert second.counts.exists == 1
    assert second.counts.copied == 0
    assert second.counts.renamed == 0
    assert second.report_path is None
    assert sorted(path.name for path in target_root.iterdir()) == [
        "DSC0001.JPG",
        "DSC0001_1.JPG",
    ]


def test_same_name_only_case_differs_in_same_batch(
    source_root: Path, target_root: Path, volume
) -> None:
    target_root.mkdir()
    upper = _add_media(source_root, "DSC0001.JPG", b"upper", raw_time=EXIF_A)
    lower = _add_media(source_root, "dsc0001.jpg", b"lower", raw_time=EXIF_A)

    summary = ImportJob(
        _request(source_root, target_root, [lower, upper], volume=volume),
        reader=FakeReader(EXIF_A),
    ).run()

    assert summary.counts.copied == 2
    assert summary.counts.renamed == 1
    assert summary.counts.failed == 0
    names = sorted(path.name for path in target_root.iterdir())
    assert names == ["DSC0001.JPG", "dsc0001_1.jpg"]
    assert "本批内文件名重复" in summary.conflicts[0].reason
    assert summary.report_path is not None


# ---------------------------------------------------------------- 附属文件


def _sidecar_setup(source_root: Path):
    main = _add_media(source_root, "IMG_1234.CR3", b"raw-data", raw_time=EXIF_A)
    xmp_path = _write_file(source_root / "IMG_1234.XMP", b"xmp-data")
    return main, xmp_path, _file_entry(xmp_path)


def test_sidecars_import_with_main(
    source_root: Path, target_root: Path, volume
) -> None:
    target_root.mkdir()
    main, _xmp_path, xmp = _sidecar_setup(source_root)

    summary = ImportJob(
        _request(
            source_root,
            target_root,
            [main],
            volume=volume,
            sidecars=(xmp,),
            include_sidecars=True,
        ),
        reader=FakeReader(EXIF_A),
    ).run()

    assert summary.counts.copied == 1
    assert summary.counts.sidecar_copied == 1
    assert summary.counts.failed == 0
    assert (target_root / "IMG_1234.CR3").read_bytes() == b"raw-data"
    assert (target_root / "IMG_1234.XMP").read_bytes() == b"xmp-data"
    assert summary.report_path is None


def test_sidecars_not_imported_when_switch_off(
    source_root: Path, target_root: Path, volume
) -> None:
    target_root.mkdir()
    main, _xmp_path, xmp = _sidecar_setup(source_root)

    summary = ImportJob(
        _request(
            source_root,
            target_root,
            [main],
            volume=volume,
            sidecars=(xmp,),
            include_sidecars=False,
        ),
        reader=FakeReader(EXIF_A),
    ).run()

    assert summary.counts.copied == 1
    assert summary.counts.sidecar_copied == 0
    assert summary.counts.sidecar_skipped == 0
    assert (target_root / "IMG_1234.CR3").exists()
    assert not (target_root / "IMG_1234.XMP").exists()
    assert summary.report_path is None


def test_sidecar_skipped_when_target_has_same_name(
    source_root: Path, target_root: Path, volume
) -> None:
    target_root.mkdir()
    (target_root / "IMG_1234.XMP").write_bytes(b"existing")
    main, _xmp_path, xmp = _sidecar_setup(source_root)

    summary = ImportJob(
        _request(
            source_root,
            target_root,
            [main],
            volume=volume,
            sidecars=(xmp,),
            include_sidecars=True,
        ),
        reader=FakeReader(EXIF_A),
    ).run()

    assert summary.counts.copied == 1
    assert summary.counts.sidecar_copied == 0
    assert summary.counts.sidecar_skipped == 1
    assert (target_root / "IMG_1234.CR3").exists()
    assert (target_root / "IMG_1234.XMP").read_bytes() == b"existing"
    assert len(summary.sidecar_skips) == 1
    assert summary.sidecar_skips[0].name == "IMG_1234.XMP"
    assert "目标里已有同名条目" in summary.sidecar_skips[0].reason
    assert summary.report_path is not None
    report = summary.report_path.read_text(encoding="utf-8")
    assert "附属文件跳过明细" in report
    assert "IMG_1234.XMP" in report
    assert "目标里已有同名条目" in report


def test_sidecar_still_imported_when_main_exists(
    source_root: Path, target_root: Path, volume
) -> None:
    target_root.mkdir()
    (target_root / "IMG_1234.CR3").write_bytes(b"raw-data")
    main, _xmp_path, xmp = _sidecar_setup(source_root)

    summary = ImportJob(
        _request(
            source_root,
            target_root,
            [main],
            volume=volume,
            sidecars=(xmp,),
            include_sidecars=True,
        ),
        reader=FakeReader(EXIF_A),
    ).run()

    assert summary.counts.exists == 1
    assert summary.counts.copied == 0
    assert summary.counts.sidecar_copied == 1
    assert summary.counts.failed == 0
    assert (target_root / "IMG_1234.XMP").read_bytes() == b"xmp-data"
    assert summary.report_path is None


def test_sidecar_target_renamed_with_main(
    source_root: Path, target_root: Path, volume
) -> None:
    target_root.mkdir()
    (target_root / "IMG_1234.CR3").write_bytes(b"old")
    cr3 = _add_media(source_root, "IMG_1234.CR3", b"raw-data", raw_time=EXIF_A)
    jpg = _add_media(source_root, "IMG_1234.JPG", b"jpg-data", raw_time=EXIF_A)
    xmp_path = _write_file(source_root / "IMG_1234.XMP", b"xmp-data")
    xmp = _file_entry(xmp_path)

    summary = ImportJob(
        _request(
            source_root,
            target_root,
            [jpg, cr3],
            volume=volume,
            sidecars=(xmp,),
            include_sidecars=True,
        ),
        reader=FakeReader(EXIF_A),
    ).run()

    assert summary.counts.copied == 2
    assert summary.counts.renamed == 1
    assert summary.counts.sidecar_copied == 1
    assert summary.counts.failed == 0
    assert (target_root / "IMG_1234.CR3").read_bytes() == b"old"
    assert (target_root / "IMG_1234_1.CR3").read_bytes() == b"raw-data"
    assert (target_root / "IMG_1234_1.XMP").read_bytes() == b"xmp-data"
    assert (target_root / "IMG_1234.JPG").read_bytes() == b"jpg-data"
    assert len(summary.conflicts) == 1
    assert summary.conflicts[0].new_name == "IMG_1234_1.CR3"


def test_same_batch_sidecar_name_collision_skips_second(
    source_root: Path, target_root: Path, volume
) -> None:
    target_root.mkdir()
    arw = _add_media(source_root, "A/IMG_1234.ARW", b"arw-data", raw_time=EXIF_A)
    cr3 = _add_media(source_root, "B/IMG_1234.CR3", b"cr3-data", raw_time=EXIF_A)
    xmp_a_path = _write_file(source_root / "A/IMG_1234.XMP", b"xmp-a")
    xmp_b_path = _write_file(source_root / "B/IMG_1234.XMP", b"xmp-b")

    summary = ImportJob(
        _request(
            source_root,
            target_root,
            [cr3, arw],
            volume=volume,
            sidecars=(_file_entry(xmp_a_path), _file_entry(xmp_b_path)),
            include_sidecars=True,
        ),
        reader=FakeReader(EXIF_A),
    ).run()

    assert summary.counts.copied == 2
    assert summary.counts.sidecar_copied == 1
    assert summary.counts.sidecar_skipped == 1
    assert summary.counts.failed == 0
    assert (target_root / "IMG_1234.ARW").exists()
    assert (target_root / "IMG_1234.CR3").exists()
    assert (target_root / "IMG_1234.XMP").read_bytes() == b"xmp-a"
    assert len(summary.sidecar_skips) == 1
    assert "本批内已有同名目标" in summary.sidecar_skips[0].reason
    assert summary.report_path is not None


# ---------------------------------------------------------------- 空间预检


def test_space_shortage_before_target_exists_refuses_without_creating_dirs(
    tmp_path: Path,
    source_root: Path,
    volume,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    target_root = tmp_path / "new" / "target"
    media = _add_media(source_root, "IMG_0001.JPG", b"x" * 1000, raw_time=EXIF_A)
    monkeypatch.setattr(
        importer.ImportJob,
        "_free_bytes_on_ancestor",
        staticmethod(lambda path: 10),
    )

    summary = ImportJob(
        _request(source_root, target_root, [media], volume=volume),
        reader=FakeReader(EXIF_A),
    ).run()

    assert summary.refused
    assert not summary.aborted
    assert "空间不足" in summary.refused_reason
    assert summary.needed_bytes == 1000
    assert summary.free_bytes == 10
    assert not target_root.exists()
    assert not target_root.parent.exists()
    assert summary.report_path is None
    assert inflight.read_records() == []
    assert _temp_files(tmp_path) == []


def test_space_shortage_after_plan_refuses_before_copy(
    source_root: Path,
    target_root: Path,
    volume,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    target_root.mkdir()
    media = _add_media(source_root, "IMG_0001.JPG", b"x" * 100, raw_time=EXIF_A)
    monkeypatch.setattr(target_module.TargetRoot, "free_bytes", lambda self: 5)
    subfolder = SubfolderSetting(mode=SubfolderMode.BY_DATE, date_format=DateFormat.YMD_DASH)

    summary = ImportJob(
        _request(
            source_root,
            target_root,
            [media],
            volume=volume,
            subfolder=subfolder,
        ),
        reader=FakeReader(EXIF_A),
    ).run()

    assert summary.refused
    assert "空间不足" in summary.refused_reason
    assert summary.needed_bytes == 100
    assert summary.free_bytes == 5
    assert not (target_root / "2024-01-01").exists()
    assert list(target_root.iterdir()) == []
    assert summary.report_path is None


# ---------------------------------------------------------------- 哈希校验


def test_hash_mismatch_fails_and_deletes_temp(
    source_root: Path,
    target_root: Path,
    volume,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    target_root.mkdir()
    media = _add_media(source_root, "IMG_0001.JPG", b"abcdef", raw_time=EXIF_A)
    monkeypatch.setattr(fsops, "hash_file", lambda path, **kwargs: "definitely-wrong")
    events: list = []

    summary = ImportJob(
        _request(
            source_root,
            target_root,
            [media],
            volume=volume,
            hash_verify=True,
        ),
        reader=FakeReader(EXIF_A),
        on_event=events.append,
    ).run()

    assert summary.counts.failed == 1
    assert summary.counts.copied == 0
    assert not summary.aborted
    assert summary.failures[0].reason == "校验不一致"
    assert not (target_root / "IMG_0001.JPG").exists()
    assert _temp_files(target_root) == []
    assert inflight.read_records() == []
    assert summary.report_path is not None
    assert "校验不一致" in summary.report_path.read_text(encoding="utf-8")
    assert any(
        isinstance(event, ImportProgress)
        and event.phase is ImportPhase.COPY
        and event.current_state == "校验中"
        for event in events
    )
    assert isinstance(events[-1], ImportFinished)
    assert events[-1].summary is summary


# ---------------------------------------------------------------- 目标文件系统与子目录


def test_invalid_windows_name_on_exfat_fails_and_reports(
    source_root: Path,
    target_root: Path,
    volume,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    target_root.mkdir()
    fake_volume = replace(volume, fs_type="exfat")
    monkeypatch.setattr(target_module, "identify_volume", lambda path: fake_volume)
    media = _add_media(source_root, "CON.JPG", b"data", raw_time=EXIF_A)

    summary = ImportJob(
        _request(source_root, target_root, [media], volume=fake_volume),
        reader=FakeReader(EXIF_A),
    ).run()

    assert summary.counts.copied == 0
    assert summary.counts.failed == 1
    assert "保留名" in summary.failures[0].reason
    assert "CON" in summary.failures[0].reason
    assert not (target_root / "CON.JPG").exists()
    assert _temp_files(target_root) == []
    assert summary.report_path is not None
    report = summary.report_path.read_text(encoding="utf-8")
    assert "CON.JPG" in report
    assert "保留名" in report


def test_symlink_subfolder_fails_without_writing_to_source(
    source_root: Path, target_root: Path, volume
) -> None:
    target_root.mkdir()
    (target_root / "2024").symlink_to(source_root)
    media = _add_media(source_root, "IMG_0001.JPG", b"data", raw_time=EXIF_A)
    before = sorted(str(path.relative_to(source_root)) for path in source_root.rglob("*"))
    subfolder = SubfolderSetting(mode=SubfolderMode.BY_DATE, date_format=DateFormat.YMD_SLASH)

    summary = ImportJob(
        _request(
            source_root,
            target_root,
            [media],
            volume=volume,
            subfolder=subfolder,
        ),
        reader=FakeReader(EXIF_A),
    ).run()

    assert summary.counts.copied == 0
    assert summary.counts.failed == 1
    assert "符号链接" in summary.failures[0].reason
    after = sorted(str(path.relative_to(source_root)) for path in source_root.rglob("*"))
    assert after == before
    assert _temp_files(target_root) == []
    assert _temp_files(source_root) == []
    assert inflight.read_records() == []
    assert summary.report_path is not None


def test_dangling_symlink_occupying_target_name_fails(
    source_root: Path, target_root: Path, volume
) -> None:
    target_root.mkdir()
    (target_root / "IMG_0001.JPG").symlink_to(target_root / "missing")
    media = _add_media(source_root, "IMG_0001.JPG", b"data", raw_time=EXIF_A)

    summary = ImportJob(
        _request(source_root, target_root, [media], volume=volume),
        reader=FakeReader(EXIF_A),
    ).run()

    assert summary.counts.copied == 0
    assert summary.counts.failed == 1
    assert "目标名被占用" in summary.failures[0].reason
    link = target_root / "IMG_0001.JPG"
    assert link.is_symlink()
    assert not link.exists()
    assert _temp_files(target_root) == []
    assert summary.report_path is not None


def test_name_occupied_at_finalize_fails_and_deletes_temp(
    source_root: Path,
    target_root: Path,
    volume,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    target_root.mkdir()
    media = _add_media(source_root, "IMG_0001.JPG", b"new-data", raw_time=EXIF_A)
    real_copy = fsops.copy_fd

    def copy_then_occupy(src_fd, dst_fd, **kwargs):
        result = real_copy(src_fd, dst_fd, **kwargs)
        _write_file(target_root / "IMG_0001.JPG", b"occupied")
        return result

    monkeypatch.setattr(fsops, "copy_fd", copy_then_occupy)

    summary = ImportJob(
        _request(source_root, target_root, [media], volume=volume),
        reader=FakeReader(EXIF_A),
    ).run()

    assert summary.counts.copied == 0
    assert summary.counts.failed == 1
    assert summary.failures[0].reason == "目标名被占用"
    assert summary.counts.renamed == 0
    names = sorted(path.name for path in target_root.iterdir())
    assert names == ["IMG_0001.JPG"]
    assert (target_root / "IMG_0001.JPG").read_bytes() == b"occupied"
    assert _temp_files(target_root) == []
    assert inflight.read_records() == []
    assert summary.report_path is not None


# ---------------------------------------------------------------- 中止


def test_cancel_cleans_temp_and_returns_aborted_summary(
    source_root: Path,
    target_root: Path,
    volume,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    target_root.mkdir()
    media = _add_media(source_root, "IMG_0001.JPG", b"data", raw_time=EXIF_A)
    token = CancelToken()
    real_copy = fsops.copy_fd
    seen: list[str] = []

    def cancel_during_copy(src_fd, dst_fd, **kwargs):
        seen.extend(
            path.name
            for path in target_root.iterdir()
            if path.name.startswith(inflight.TEMP_PREFIX)
        )
        token.cancel()
        return real_copy(src_fd, dst_fd, **kwargs)

    monkeypatch.setattr(fsops, "copy_fd", cancel_during_copy)
    events: list = []

    summary = ImportJob(
        _request(source_root, target_root, [media], volume=volume),
        reader=FakeReader(EXIF_A),
        on_event=events.append,
    ).run(token)

    assert seen and all(name.endswith(".part") for name in seen)
    assert summary.aborted
    assert summary.cancelled
    assert not summary.refused
    assert "取消" in summary.aborted_reason
    assert summary.counts.copied == 0
    assert summary.counts.failed == 0
    assert summary.counts.unfinished == 1
    assert list(target_root.iterdir()) == []
    assert _temp_files(target_root) == []
    assert inflight.read_records() == []
    assert isinstance(events[-1], ImportFinished)
    assert events[-1].summary is summary
    assert any(
        isinstance(event, ImportProgress) and event.phase is ImportPhase.ABORTED
        for event in events
    )


def test_target_lost_keeps_record_until_reattached(
    source_root: Path,
    target_root: Path,
    volume,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    target_root.mkdir()
    first = _add_media(source_root, "A.JPG", b"first", raw_time=EXIF_A)
    second = _add_media(source_root, "B.JPG", b"second", raw_time=EXIF_A)
    state = {"lost": False}
    calls = {"n": 0}
    real_copy = fsops.copy_fd

    def lose_on_second(src_fd, dst_fd, **kwargs):
        calls["n"] += 1
        if calls["n"] == 2:
            state["lost"] = True
            raise TargetLostError("目标卷不可访问")
        return real_copy(src_fd, dst_fd, **kwargs)

    monkeypatch.setattr(fsops, "copy_fd", lose_on_second)
    real_is_valid = target_module.TargetRoot.is_valid

    def fake_is_valid(self):
        if state["lost"]:
            return False
        return real_is_valid(self)

    monkeypatch.setattr(target_module.TargetRoot, "is_valid", fake_is_valid)

    summary = ImportJob(
        _request(source_root, target_root, [first, second], volume=volume),
        reader=FakeReader(EXIF_A),
    ).run()

    assert summary.aborted
    assert not summary.cancelled
    assert summary.pending_cleanup
    assert "目标卷" in summary.aborted_reason
    assert summary.counts.copied == 1
    assert summary.counts.unfinished == 1
    assert (target_root / "A.JPG").read_bytes() == b"first"
    assert not (target_root / "B.JPG").exists()
    assert len(_temp_files(target_root)) == 1
    records = inflight.read_records()
    assert len(records) == 1
    assert records[0].batch_id == summary.batch_id
    assert not paths.reports_dir().exists() or list(paths.reports_dir().iterdir()) == []

    # 目标卷重新接入后由残留清理处理
    state["lost"] = False
    cleaned = inflight.cleanup_residues()
    assert cleaned == [summary.batch_id]
    assert _temp_files(target_root) == []
    assert inflight.read_records() == []
    assert (target_root / "A.JPG").read_bytes() == b"first"


def test_source_unplug_aborts_batch_and_keeps_completed_files(
    source_root: Path,
    target_root: Path,
    volume,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    target_root.mkdir()
    source_gone = source_root.with_name("source-gone")
    first = _add_media(source_root, "A.JPG", b"first", raw_time=EXIF_A)
    second = _add_media(source_root, "B.JPG", b"second", raw_time=EXIF_A)
    third = _add_media(source_root, "C.JPG", b"third", raw_time=EXIF_A)
    calls = {"n": 0}
    real_copy = fsops.copy_fd

    def unplug_during_second(src_fd, dst_fd, **kwargs):
        calls["n"] += 1
        if calls["n"] == 2:
            source_root.rename(source_gone)
            raise OSError(errno.EIO, "input/output error")
        return real_copy(src_fd, dst_fd, **kwargs)

    monkeypatch.setattr(fsops, "copy_fd", unplug_during_second)

    summary = ImportJob(
        _request(
            source_root,
            target_root,
            [first, second, third],
            volume=volume,
        ),
        reader=FakeReader(EXIF_A),
    ).run()

    assert summary.aborted
    assert not summary.cancelled
    assert not summary.pending_cleanup
    assert "源设备" in summary.aborted_reason
    assert summary.counts.copied == 1
    assert summary.counts.failed == 0
    assert summary.counts.unfinished == 2
    assert (target_root / "A.JPG").read_bytes() == b"first"
    assert not (target_root / "B.JPG").exists()
    assert not (target_root / "C.JPG").exists()
    assert _temp_files(target_root) == []
    assert inflight.read_records() == []
    assert not source_root.exists()


def test_source_lost_when_mountpoint_is_no_longer_mounted(
    source_root: Path,
    target_root: Path,
    volume,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    target_root.mkdir()
    first = _add_media(source_root, "A.JPG", b"first", raw_time=EXIF_A)
    second = _add_media(source_root, "B.JPG", b"second", raw_time=EXIF_A)
    state = {"mounted": True}

    def fake_ismount(path: Path) -> bool:
        return state["mounted"]

    monkeypatch.setattr(importer.os.path, "ismount", fake_ismount)
    calls = {"n": 0}
    real_copy = fsops.copy_fd

    def unmount_during_second(src_fd, dst_fd, **kwargs):
        calls["n"] += 1
        if calls["n"] == 2:
            # 开始时是挂载点，现在挂载点目录仍在但不再是挂载点
            state["mounted"] = False
            raise OSError(errno.EIO, "input/output error")
        return real_copy(src_fd, dst_fd, **kwargs)

    monkeypatch.setattr(fsops, "copy_fd", unmount_during_second)

    summary = ImportJob(
        _request(source_root, target_root, [first, second], volume=volume),
        reader=FakeReader(EXIF_A),
    ).run()

    assert summary.aborted
    assert not summary.cancelled
    assert not summary.pending_cleanup
    assert "源设备" in summary.aborted_reason
    assert summary.counts.copied == 1
    assert summary.counts.failed == 0
    assert summary.counts.unfinished == 1
    assert (target_root / "A.JPG").read_bytes() == b"first"
    assert not (target_root / "B.JPG").exists()
    assert _temp_files(target_root) == []
    assert inflight.read_records() == []


def _directory_on_other_filesystem(reference: Path) -> Path:
    reference_dev = reference.stat().st_dev
    for candidate in (
        Path("/proc"),
        Path("/sys"),
        Path("/dev/shm"),
        Path("/run"),
        Path("/"),
    ):
        try:
            if candidate.is_dir() and candidate.stat().st_dev != reference_dev:
                return candidate
        except OSError:
            continue
    pytest.skip("找不到位于另一个文件系统的目录")


def test_source_lost_when_mountpoint_st_dev_changes(
    source_root: Path,
    target_root: Path,
    volume,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    target_root.mkdir()
    first = _add_media(source_root, "A.JPG", b"first", raw_time=EXIF_A)
    second = _add_media(source_root, "B.JPG", b"second", raw_time=EXIF_A)
    backup = source_root.with_name("source-backup")
    other_dir = _directory_on_other_filesystem(source_root)
    calls = {"n": 0}
    real_copy = fsops.copy_fd

    def swap_source_during_second(src_fd, dst_fd, **kwargs):
        calls["n"] += 1
        if calls["n"] == 2:
            # 先成功复制一个文件；随后源目录被换成另一个文件系统上的目录
            source_root.rename(backup)
            source_root.symlink_to(other_dir, target_is_directory=True)
        return real_copy(src_fd, dst_fd, **kwargs)

    monkeypatch.setattr(fsops, "copy_fd", swap_source_during_second)

    summary = ImportJob(
        _request(source_root, target_root, [first, second], volume=volume),
        reader=FakeReader(EXIF_A),
    ).run()

    assert summary.aborted
    assert not summary.cancelled
    assert not summary.pending_cleanup
    assert "源设备" in summary.aborted_reason
    assert summary.counts.copied == 1
    assert summary.counts.failed == 0
    assert summary.counts.unfinished == 1
    assert (target_root / "A.JPG").read_bytes() == b"first"
    assert not (target_root / "B.JPG").exists()
    assert _temp_files(target_root) == []
    assert inflight.read_records() == []
    assert source_root.is_symlink()
    assert backup.is_dir()


def test_enospc_aborts_batch_and_deletes_temp(
    source_root: Path,
    target_root: Path,
    volume,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    target_root.mkdir()
    media = _add_media(source_root, "A.JPG", b"data", raw_time=EXIF_A)
    real_copy = fsops.copy_fd

    def full(src_fd, dst_fd, **kwargs):
        real_copy(src_fd, dst_fd, **kwargs)
        raise OSError(errno.ENOSPC, "no space left on device")

    monkeypatch.setattr(fsops, "copy_fd", full)

    summary = ImportJob(
        _request(source_root, target_root, [media], volume=volume),
        reader=FakeReader(EXIF_A),
    ).run()

    assert summary.aborted
    assert not summary.cancelled
    assert not summary.pending_cleanup
    assert "空间" in summary.aborted_reason
    assert summary.counts.copied == 0
    assert summary.counts.unfinished == 1
    assert list(target_root.iterdir()) == []
    assert _temp_files(target_root) == []
    assert inflight.read_records() == []
    assert summary.report_path is None


def test_simulated_crash_leaves_temp_and_record_for_cleanup(
    source_root: Path,
    target_root: Path,
    volume,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    target_root.mkdir()
    media = _add_media(source_root, "IMG_0001.JPG", b"data", raw_time=EXIF_A)
    real_copy = fsops.copy_fd

    def crash(src_fd, dst_fd, **kwargs):
        real_copy(src_fd, dst_fd, **kwargs)
        raise KeyboardInterrupt()

    monkeypatch.setattr(fsops, "copy_fd", crash)

    with pytest.raises(KeyboardInterrupt):
        ImportJob(
            _request(source_root, target_root, [media], volume=volume),
            reader=FakeReader(EXIF_A),
        ).run()

    # 崩溃后没有正式名字的半截文件，只有临时文件，记录还在
    assert not (target_root / "IMG_0001.JPG").exists()
    assert len(_temp_files(target_root)) == 1
    records = inflight.read_records()
    assert len(records) == 1
    assert records[0].dirs == ("",)

    cleaned = inflight.cleanup_residues()
    assert cleaned == [records[0].batch_id]
    assert _temp_files(target_root) == []
    assert inflight.read_records() == []
    assert list(target_root.iterdir()) == []


def test_unexpected_plan_error_returns_aborted_summary(
    source_root: Path,
    target_root: Path,
    volume,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    target_root.mkdir()
    media = _add_media(source_root, "IMG_0001.JPG", b"data", raw_time=EXIF_A)

    def boom(*args, **kwargs):
        raise RuntimeError("boom")

    monkeypatch.setattr(naming, "build_plan", boom)
    events: list = []

    summary = ImportJob(
        _request(source_root, target_root, [media], volume=volume),
        reader=FakeReader(EXIF_A),
        on_event=events.append,
    ).run()

    assert summary.aborted
    assert not summary.cancelled
    assert "内部错误" in summary.aborted_reason
    assert "boom" in summary.aborted_reason
    assert summary.report_path is None
    assert _temp_files(target_root) == []
    assert inflight.read_records() == []
    assert isinstance(events[-1], ImportFinished)
    assert events[-1].summary is summary


# ---------------------------------------------------------------- 进度与批次号


def test_progress_events_phases_and_hash_substate(
    source_root: Path, target_root: Path, volume
) -> None:
    target_root.mkdir()
    media = _add_media(source_root, "IMG_0001.JPG", b"data", raw_time=EXIF_A)
    events: list = []

    summary = ImportJob(
        _request(
            source_root,
            target_root,
            [media],
            volume=volume,
            hash_verify=True,
        ),
        reader=FakeReader(EXIF_A),
        on_event=events.append,
    ).run()

    assert summary.counts.copied == 1
    progress = [event for event in events if isinstance(event, ImportProgress)]
    phases = {event.phase for event in progress}
    assert {
        ImportPhase.SNAPSHOT,
        ImportPhase.CONFLICT,
        ImportPhase.PRECHECK,
        ImportPhase.COPY,
        ImportPhase.FINISHED,
    } <= phases
    assert any(
        event.phase is ImportPhase.COPY
        and event.current_name == "IMG_0001.JPG"
        and event.current_state == "复制中"
        for event in progress
    )
    assert any(
        event.phase is ImportPhase.COPY
        and event.current_name == "IMG_0001.JPG"
        and event.current_state == "校验中"
        for event in progress
    )
    last_progress = progress[-1]
    assert last_progress.phase is ImportPhase.FINISHED
    assert last_progress.files_done == 1
    assert last_progress.files_total == 1
    assert last_progress.bytes_done == len(b"data")
    assert last_progress.bytes_total == len(b"data")
    assert isinstance(events[-1], ImportFinished)
    assert events[-1].summary is summary


def test_byte_progress_events_are_throttled(
    source_root: Path,
    target_root: Path,
    volume,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    target_root.mkdir()
    media = _add_media(source_root, "IMG_0001.JPG", b"x" * 10000, raw_time=EXIF_A)

    def burst_copy(src_fd, dst_fd, *, cancel=None, on_bytes=None, hasher=None, chunk_size=1024):
        total = 0
        while True:
            data = os.read(src_fd, 1024)
            if not data:
                break
            if hasher is not None:
                hasher(data)
            os.write(dst_fd, data)
            total += len(data)
            if on_bytes is not None:
                on_bytes(len(data))
        return total

    monkeypatch.setattr(fsops, "copy_fd", burst_copy)
    events: list = []

    summary = ImportJob(
        _request(source_root, target_root, [media], volume=volume),
        reader=FakeReader(EXIF_A),
        on_event=events.append,
    ).run()

    assert summary.counts.copied == 1
    copy_events = [
        event
        for event in events
        if isinstance(event, ImportProgress) and event.phase is ImportPhase.COPY
    ]
    # 每块数据都回调 on_bytes，但事件被节流：不应明显多于文件数 × 常数
    assert len(copy_events) <= 10
    assert isinstance(events[-1], ImportFinished)


def test_make_batch_id_format_and_collision_checks(
    source_root: Path,
    target_root: Path,
    volume,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    target_root.mkdir()
    real_new_batch_id = importer._new_batch_id
    first = "20261228000000-aaaa"
    second = "20261228000000-bbbb"
    third = "20261228000000-cccc"
    reports_dir = paths.reports_dir()
    reports_dir.mkdir(parents=True, exist_ok=True)
    (reports_dir / f"{first}.txt").write_text("existing", encoding="utf-8")
    (target_root / inflight.temp_name(second, 1)).write_bytes(b"temp")
    candidates = iter([first, second, third])
    monkeypatch.setattr(importer, "_new_batch_id", lambda: next(candidates))

    assert make_batch_id(target_root) == third
    # 报告或临时文件占用时也会跳过
    candidates2 = iter([first, third])
    monkeypatch.setattr(importer, "_new_batch_id", lambda: next(candidates2))
    assert make_batch_id(target_root) == third
    # 正常格式：YYYYMMDDHHMMSS-4 位随机字符
    monkeypatch.setattr(importer, "_new_batch_id", real_new_batch_id)
    for _ in range(5):
        generated = make_batch_id(target_root)
        assert re.fullmatch(r"[0-9]{14}-[0-9a-z]{4}", generated)


def test_request_without_recorded_volume_identifies_volume(
    source_root: Path, target_root: Path, volume
) -> None:
    target_root.mkdir()
    media = _add_media(source_root, "IMG_0001.JPG", b"data", raw_time=EXIF_A)
    request = _request(source_root, target_root, [media], volume=None)

    summary = ImportJob(request, reader=FakeReader(EXIF_A)).run()

    assert not summary.refused and not summary.aborted
    assert summary.counts.copied == 1
    assert (target_root / "IMG_0001.JPG").read_bytes() == b"data"


def test_retry_files_includes_main_when_its_sidecar_fails(
    source_root: Path,
    target_root: Path,
    volume,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    target_root.mkdir()
    (target_root / "IMG_1234.CR3").write_bytes(b"raw-data")
    main, _xmp_path, xmp = _sidecar_setup(source_root)
    monkeypatch.setattr(fsops, "hash_file", lambda path, **kwargs: "wrong")

    summary = ImportJob(
        _request(
            source_root,
            target_root,
            [main],
            volume=volume,
            sidecars=(xmp,),
            include_sidecars=True,
            hash_verify=True,
        ),
        reader=FakeReader(EXIF_A),
    ).run()

    assert summary.counts.exists == 1
    assert summary.counts.failed == 1
    assert summary.failures[0].is_sidecar
    assert summary.failures[0].reason == "校验不一致"
    assert summary.retry_files == (main,)
    assert not (target_root / "IMG_1234.XMP").exists()
    assert summary.report_path is not None


def test_conflict_reason_analysis_is_linear_in_plan_size(
    source_root: Path, target_root: Path, volume
) -> None:
    counter = {"n": 0}

    class CountingName(str):
        def lower(self):
            counter["n"] += 1
            return super().lower()

    class FakeRoot:
        def list_dir(self, rel_dir: str):
            return {}

    def make_entry(index: int):
        file = SimpleNamespace(
            name=CountingName(f"IMG_{index:05d}.JPG"),
            size=1,
        )
        item = SimpleNamespace(
            is_sidecar=False,
            file=file,
            dest_rel_dir="",
        )
        return SimpleNamespace(
            item=item,
            action=PlanAction.COPY,
            renamed=True,
        )

    count = 2000
    plan = tuple(make_entry(index) for index in range(count))
    job = ImportJob(
        _request(source_root, target_root, [], volume=volume),
        reader=FakeReader(EXIF_A),
    )
    reasons = job._analyze_plan(plan, FakeRoot())  # type: ignore[arg-type]

    assert len(reasons) == count
    assert job._plan_conflict_count == count
    # 线性：每个文件名的 lower() 只在统计和查询时调用，总数约为 2n；
    # 如果又退回逐项遍历 plan 的 O(n²)，这里会远大于 n。
    assert counter["n"] < 10 * count
