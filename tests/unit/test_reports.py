"""导入记录与冲突报告（core/reports.py）的单元测试。"""

from __future__ import annotations

import json
from datetime import datetime
from pathlib import Path

import pytest

from aki_image_downloader.core import paths, reports
from aki_image_downloader.core.models import (
    ConflictRecord,
    FailureRecord,
    ImportCounts,
    ImportSummary,
    SkipRecord,
    SourceDevice,
)


@pytest.fixture(autouse=True)
def _isolate_state(xdg):
    return xdg


def _source() -> SourceDevice:
    return SourceDevice(
        block_device="/dev/sdb1",
        mount_point=Path("/media/card"),
        label="CARD",
        fs_type="exfat",
        uuid="11111111-2222-3333-4444-555555555555",
    )


def _summary(
    tmp_path: Path,
    *,
    conflicts: tuple[ConflictRecord, ...] = (),
    sidecar_skips: tuple[SkipRecord, ...] = (),
    failures: tuple[FailureRecord, ...] = (),
    counts: ImportCounts | None = None,
    target_root: Path | None = None,
    source: SourceDevice | None = None,
) -> ImportSummary:
    return ImportSummary(
        batch_id="20261228001230-a3f9",
        source=source or _source(),
        target_root=target_root or tmp_path / "target",
        counts=counts or ImportCounts(),
        conflicts=conflicts,
        sidecar_skips=sidecar_skips,
        failures=failures,
        started_at=datetime(2026, 12, 28, 0, 12, 30),
        finished_at=datetime(2026, 12, 28, 0, 13, 0),
    )


# ---------------------------------------------------------------- escape


def test_escape_illegal_bytes_controls_and_backslash() -> None:
    raw = b"bad\xffname\n\r\t\x1b\\x".decode("utf-8", "surrogateescape")
    escaped = reports.escape(raw)
    assert "\n" not in escaped
    assert "\r" not in escaped
    assert "\t" not in escaped
    assert "\udcff" not in escaped
    assert "\\xff" in escaped
    assert "\\x0a" in escaped
    assert "\\x0d" in escaped
    assert "\\x09" in escaped
    assert "\\x1b" in escaped
    # 原始反斜杠转义成两个反斜杠，与 \xNN 区分开
    assert escaped.endswith("\\\\x")
    # 合法 UTF-8 中文不转义
    assert reports.escape("中文.jpg") == "中文.jpg"
    # C1 控制字符与行分隔符也转义
    assert reports.escape("a\x85b") == "a\\x85b"
    assert reports.escape("a\u2028b") == "a\\u2028b"
    # 其他孤立代理项也能安全写出
    assert reports.escape("a\ud800b") == "a\\ud800b"


# ---------------------------------------------------------------- write_report


def _conflict(path: str = "/card/IMG_0001.JPG", reason: str = "大小不同") -> ConflictRecord:
    return ConflictRecord(
        source_path=path,
        name="IMG_0001.JPG",
        reason=reason,
        dest_path="/target/IMG_0001_1.JPG",
        new_name="IMG_0001_1.JPG",
    )


def test_write_report_conflict_content_escaped_and_one_line_per_entry(tmp_path: Path) -> None:
    conflict = _conflict(
        path="/card/bad\xff\nname.jpg".replace("\xff", "\udcff"),
        reason="大小不同\n第二行",
    )
    summary = _summary(tmp_path, conflicts=(conflict,))
    report_path = reports.write_report(summary)

    assert report_path is not None
    assert report_path.parent == paths.reports_dir()
    assert report_path.name == "20261228001230-a3f9.txt"
    text = report_path.read_text(encoding="utf-8")
    assert "导入报告" in text
    assert "20261228001230-a3f9" in text
    assert "/dev/sdb1" in text
    assert "11111111-2222-3333-4444-555555555555" in text
    assert "CARD" in text
    assert "冲突明细" in text
    assert "原始路径=" in text
    assert "文件名=IMG_0001.JPG" in text
    assert "原因=大小不同\\x0a第二行" in text
    assert "目标路径=/target/IMG_0001_1.JPG" in text
    assert "新文件名=IMG_0001_1.JPG" in text
    assert "bad\\xff\\x0aname.jpg" in text
    # 转义后每条明细只占一行，不会因路径或原因里的换行多出行
    conflict_lines = [line for line in text.splitlines() if "原始路径=" in line]
    assert len(conflict_lines) == 1


def test_write_report_sidecar_skip_and_failure_sections(tmp_path: Path) -> None:
    skip = SkipRecord(
        source_path="/card/IMG_1234.XMP",
        name="IMG_1234.XMP",
        reason="目标里已有同名条目",
        dest_path="/target/IMG_1234.XMP",
    )
    failure = FailureRecord(
        source_path="/card/CON.JPG",
        name="CON.JPG",
        reason="文件名使用了 Windows 保留名“CON”",
        is_sidecar=False,
    )
    sidecar_failure = FailureRecord(
        source_path="/card/IMG_1234.XMP",
        name="IMG_1234.XMP",
        reason="主文件导入失败",
        is_sidecar=True,
    )
    summary = _summary(
        tmp_path,
        sidecar_skips=(skip,),
        failures=(failure, sidecar_failure),
    )
    path = reports.write_report(summary)
    assert path is not None
    text = path.read_text(encoding="utf-8")
    assert "附属文件跳过明细" in text
    assert "IMG_1234.XMP" in text
    assert "目标里已有同名条目" in text
    assert "失败明细" in text
    assert "CON.JPG" in text
    assert "Windows 保留名" in text
    assert "类型=主文件" in text
    assert "类型=附属文件" in text
    assert "冲突明细:\n （无）" in text


def test_write_report_none_when_no_problem(tmp_path: Path) -> None:
    summary = _summary(
        tmp_path,
        counts=ImportCounts(copied=2, bytes_copied=20),
    )
    assert reports.write_report(summary) is None
    assert not paths.reports_dir().exists() or list(paths.reports_dir().iterdir()) == []


# ---------------------------------------------------------------- append_import_log


def test_append_import_log_fields_and_escaping(tmp_path: Path) -> None:
    source = SourceDevice(
        block_device="/dev/sdb1",
        mount_point=Path("/media/card"),
        label="CARD\udcff\n",
        fs_type="exfat",
        uuid="11111111-2222-3333-4444-555555555555",
    )
    target = tmp_path / "target\udcff\n"
    counts = ImportCounts(
        copied=2,
        renamed=1,
        sidecar_copied=1,
        exists=3,
        exists_size_only=1,
        sidecar_skipped=2,
        failed=4,
        bytes_copied=12345,
    )
    summary = _summary(
        tmp_path,
        source=source,
        target_root=target,
        counts=counts,
        conflicts=(_conflict(),),
    )
    reports.append_import_log(summary)

    log_path = paths.imports_log_path()
    lines = log_path.read_text(encoding="utf-8").splitlines()
    assert len(lines) == 1
    entry = json.loads(lines[0])
    assert entry["time"] == "2026-12-28T00:13:00"
    assert entry["batch_id"] == "20261228001230-a3f9"
    assert entry["source"]["block_device"] == "/dev/sdb1"
    assert entry["source"]["uuid"] == "11111111-2222-3333-4444-555555555555"
    assert entry["source"]["label"] == "CARD\\xff\\x0a"
    assert entry["target_dir"] == f"{tmp_path}/target\\xff\\x0a"
    assert entry["copied"] == 2
    assert entry["renamed"] == 1
    assert entry["conflicts"] == 1
    assert entry["exists"] == 4
    assert entry["exists_exact"] == 3
    assert entry["exists_size_only"] == 1
    assert entry["sidecar_copied"] == 1
    assert entry["sidecar_skipped"] == 2
    assert entry["failed"] == 4
    assert entry["bytes"] == 12345
    assert entry["files"] == 2 + 1 + 3 + 1 + 2 + 4


def test_append_import_log_rotates_when_over_limit(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(reports, "IMPORT_LOG_MAX_BYTES", 10)
    summary = _summary(tmp_path, counts=ImportCounts(copied=1, bytes_copied=1))
    reports.append_import_log(summary)
    assert paths.imports_log_path().exists()
    assert not (paths.imports_log_path().with_name("imports.jsonl.1")).exists()

    reports.append_import_log(summary)
    main = paths.imports_log_path()
    rotated = main.with_name("imports.jsonl.1")
    assert rotated.exists()
    assert len(main.read_text(encoding="utf-8").splitlines()) == 1
    assert len(rotated.read_text(encoding="utf-8").splitlines()) == 1
    # 再写一次时仍只保留一份轮转文件
    reports.append_import_log(summary)
    assert len(main.read_text(encoding="utf-8").splitlines()) == 1
    assert len(rotated.read_text(encoding="utf-8").splitlines()) == 1


# ---------------------------------------------------------------- clear_logs


def test_clear_logs_keeps_inflight_and_other_state(tmp_path: Path) -> None:
    state = paths.state_dir()
    state.mkdir(parents=True, exist_ok=True)
    (state / "imports.jsonl").write_text("{}\n", encoding="utf-8")
    (state / "imports.jsonl.1").write_text("{}\n", encoding="utf-8")
    (state / "keep.txt").write_text("keep", encoding="utf-8")
    reports_dir = paths.reports_dir()
    (reports_dir / "nested").mkdir(parents=True)
    (reports_dir / "a.txt").write_text("a", encoding="utf-8")
    (reports_dir / "nested" / "b.txt").write_text("b", encoding="utf-8")
    inflight_dir = paths.inflight_dir()
    inflight_dir.mkdir(parents=True)
    inflight_record = inflight_dir / "20261228001230-a3f9.json"
    inflight_record.write_text("{}", encoding="utf-8")

    reports.clear_logs()

    assert not (state / "imports.jsonl").exists()
    assert not (state / "imports.jsonl.1").exists()
    assert (state / "keep.txt").read_text(encoding="utf-8") == "keep"
    assert not (reports_dir / "a.txt").exists()
    assert not (reports_dir / "nested").exists()
    assert inflight_record.exists()


# ---------------------------------------------------------------- open_log_dir


def test_open_log_dir_uses_xdg_open(monkeypatch: pytest.MonkeyPatch) -> None:
    calls: list[tuple[list[str], dict]] = []

    class FakePopen:
        def __init__(self, args, **kwargs):
            calls.append((list(args), dict(kwargs)))

    monkeypatch.setattr(reports.subprocess, "Popen", FakePopen)
    reports.open_log_dir()
    assert len(calls) == 1
    args, kwargs = calls[0]
    assert args[0] == "xdg-open"
    assert args[1] == str(paths.state_dir())
    assert paths.state_dir().is_dir()
    assert kwargs.get("stdin") is reports.subprocess.DEVNULL


def test_open_log_dir_ignores_missing_xdg_open(monkeypatch: pytest.MonkeyPatch) -> None:
    def fail(*args, **kwargs):
        raise FileNotFoundError("xdg-open")

    monkeypatch.setattr(reports.subprocess, "Popen", fail)
    reports.open_log_dir()
