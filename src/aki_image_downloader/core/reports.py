"""导入记录与冲突报告（4.9）。

位置：$XDG_STATE_HOME/aki-image-downloader/（paths.state_dir）。
只用于排查问题；去重以目标目录的实际情况为准。
"""

from __future__ import annotations

import json
import os
import shutil
import subprocess
from datetime import datetime
from pathlib import Path

from . import paths
from .models import ImportSummary

IMPORT_LOG_MAX_BYTES = 10 * 1024 * 1024


def escape(text: str) -> str:
    """把非法 UTF-8 字节（surrogateescape 字符）和换行等控制字符写成 \\xNN 转义（4.6）。

    保证报告能写出、每行一个条目、路径可辨认。
    """
    out: list[str] = []
    for char in text:
        code = ord(char)
        if char == "\\":
            # 反斜杠本身也转义，避免与 \xNN 混淆
            out.append("\\\\")
        elif 0xDC80 <= code <= 0xDCFF:
            # surrogateescape 表示的一个非法 UTF-8 字节
            out.append(f"\\x{code - 0xDC00:02x}")
        elif 0xD800 <= code <= 0xDFFF:
            # 其他孤立代理项：不能编码成 UTF-8
            out.append(f"\\u{code:04x}")
        elif code < 0x20 or 0x7F <= code <= 0x9F or char in ("\u2028", "\u2029"):
            # 控制字符、DEL、C1 控制字符、Unicode 行分隔符
            if code <= 0xFF:
                out.append(f"\\x{code:02x}")
            else:
                out.append(f"\\u{code:04x}")
        else:
            out.append(char)
    return "".join(out)


def _summary_line(summary: ImportSummary) -> str:
    counts = summary.counts
    return (
        f"复制成功={counts.copied} | 已存在={counts.exists} | "
        f"已存在（仅大小相同）={counts.exists_size_only} | 冲突改名={counts.renamed} | "
        f"附属文件复制={counts.sidecar_copied} | 附属文件跳过={counts.sidecar_skipped} | "
        f"失败={counts.failed} | 复制字节={counts.bytes_copied} | 未完成={counts.unfinished}"
    )


def _report_text(summary: ImportSummary) -> str:
    source = summary.source
    lines: list[str] = [
        "导入报告",
        f"批次号: {summary.batch_id}",
        f"开始时间: {summary.started_at.isoformat() if summary.started_at else ''}",
        f"结束时间: {summary.finished_at.isoformat() if summary.finished_at else ''}",
        (
            "源设备: "
            f"块设备={escape(source.block_device)} | "
            f"UUID={escape(source.uuid or '')} | "
            f"卷标={escape(source.label)}"
        ),
        f"目标目录: {escape(os.fspath(summary.target_root))}",
        f"汇总: {_summary_line(summary)}",
    ]
    if summary.aborted:
        lines.append(f"中止: {escape(summary.aborted_reason)}")
    if summary.refused:
        lines.append(f"拒绝: {escape(summary.refused_reason)}")

    lines.append("冲突明细:")
    if summary.conflicts:
        for conflict in summary.conflicts:
            lines.append(
                " - "
                f"原始路径={escape(conflict.source_path)} | "
                f"文件名={escape(conflict.name)} | "
                f"原因={escape(conflict.reason)} | "
                f"目标路径={escape(conflict.dest_path)} | "
                f"新文件名={escape(conflict.new_name)}"
            )
    else:
        lines.append(" （无）")

    lines.append("附属文件跳过明细:")
    if summary.sidecar_skips:
        for skip in summary.sidecar_skips:
            lines.append(
                " - "
                f"原始路径={escape(skip.source_path)} | "
                f"文件名={escape(skip.name)} | "
                f"原因={escape(skip.reason)} | "
                f"目标路径={escape(skip.dest_path)}"
            )
    else:
        lines.append(" （无）")

    lines.append("失败明细:")
    if summary.failures:
        for failure in summary.failures:
            kind = "附属文件" if failure.is_sidecar else "主文件"
            lines.append(
                " - "
                f"文件={escape(failure.source_path)} | "
                f"文件名={escape(failure.name)} | "
                f"类型={kind} | "
                f"原因={escape(failure.reason)}"
            )
    else:
        lines.append(" （无）")
    return "\n".join(lines) + "\n"


def write_report(summary: ImportSummary) -> Path | None:
    """本次导入有冲突、附属文件跳过或失败时写 reports/<批次号>.txt 并返回路径；
    没有这些情况时不生成，返回 None（4.9）。

    内容：汇总、冲突明细（原始路径、文件名、原因、目标路径和新文件名）、
    附属文件跳过明细、失败明细（文件、原因）。
    """
    if not (summary.conflicts or summary.sidecar_skips or summary.failures):
        return None
    directory = paths.reports_dir()
    directory.mkdir(parents=True, exist_ok=True)
    report_path = directory / f"{summary.batch_id}.txt"
    report_path.write_text(_report_text(summary), encoding="utf-8", newline="\n")
    return report_path


def _rotated_log_path(log_path: Path) -> Path:
    return log_path.with_name(log_path.name + ".1")


def append_import_log(summary: ImportSummary) -> None:
    """往 imports.jsonl 追加一行：时间、源设备（块设备、UUID、卷标）、目标目录、文件数、字节数、
    成功/已存在/冲突/附属文件跳过/失败数。单文件超过 10 MB 时轮转。"""
    counts = summary.counts
    source = summary.source
    total_files = (
        counts.copied
        + counts.sidecar_copied
        + counts.exists
        + counts.exists_size_only
        + counts.sidecar_skipped
        + counts.failed
        + counts.unfinished
    )
    timestamp = summary.finished_at or summary.started_at or datetime.now()
    uuid_value = escape(source.uuid) if source.uuid is not None else None
    entry = {
        "time": timestamp.isoformat(),
        "started_at": summary.started_at.isoformat() if summary.started_at else None,
        "finished_at": summary.finished_at.isoformat() if summary.finished_at else None,
        "batch_id": escape(summary.batch_id),
        "source": {
            "block_device": escape(source.block_device),
            "uuid": uuid_value,
            "label": escape(source.label),
        },
        "block_device": escape(source.block_device),
        "source_uuid": uuid_value,
        "source_label": escape(source.label),
        "target_dir": escape(os.fspath(summary.target_root)),
        "files": total_files,
        "files_total": total_files,
        "bytes": counts.bytes_copied,
        "bytes_copied": counts.bytes_copied,
        "success": counts.copied + counts.sidecar_copied,
        "copied": counts.copied,
        "sidecar_copied": counts.sidecar_copied,
        "renamed": counts.renamed,
        "conflicts": counts.renamed,
        "exists": counts.exists + counts.exists_size_only,
        "exists_exact": counts.exists,
        "exists_size_only": counts.exists_size_only,
        "sidecar_skipped": counts.sidecar_skipped,
        "failed": counts.failed,
        "unfinished": counts.unfinished,
        "refused": summary.refused,
        "aborted": summary.aborted,
    }
    data = (
        json.dumps(entry, ensure_ascii=False, separators=(",", ":")) + "\n"
    ).encode("utf-8")
    log_path = paths.imports_log_path()
    log_path.parent.mkdir(parents=True, exist_ok=True)

    # 追加后会超过上限时先轮转；轮转文件只保留一份（imports.jsonl.1）
    try:
        current_size = log_path.stat().st_size
    except FileNotFoundError:
        current_size = 0
    if current_size > 0 and current_size + len(data) > IMPORT_LOG_MAX_BYTES:
        os.replace(log_path, _rotated_log_path(log_path))

    fd = os.open(
        log_path,
        os.O_WRONLY | os.O_CREAT | os.O_APPEND | os.O_CLOEXEC,
        0o600,
    )
    try:
        view = memoryview(data)
        while view:
            written = os.write(fd, view)
            if written <= 0:
                raise OSError("写入导入记录失败")
            view = view[written:]
        os.fsync(fd)
    finally:
        os.close(fd)


def _unlink_tree(path: Path) -> None:
    """删除应用自己的报告文件/目录，不跟随符号链接。"""
    try:
        if path.is_symlink() or not path.is_dir():
            path.unlink()
        else:
            shutil.rmtree(path)
    except FileNotFoundError:
        pass


def clear_logs() -> None:
    """删除导入记录和所有冲突报告，不动 inflight/ 里未清理的记录（3.2、4.9）。"""
    state = paths.state_dir()
    try:
        entries = list(state.iterdir())
    except OSError:
        entries = []
    for entry in entries:
        if entry.name == "imports.jsonl" or entry.name.startswith("imports.jsonl."):
            _unlink_tree(entry)

    reports = paths.reports_dir()
    try:
        children = list(reports.iterdir())
    except OSError:
        children = []
    for child in children:
        _unlink_tree(child)
    # 报告目录本身也可以删掉；下次有需要时 write_report 会重新创建
    try:
        reports.rmdir()
    except OSError:
        pass


def open_log_dir() -> None:
    """在文件管理器里打开状态目录（3.2 的"查看日志所在路径"）。"""
    directory = paths.state_dir()
    directory.mkdir(parents=True, exist_ok=True)
    try:
        subprocess.Popen(
            ["xdg-open", os.fspath(directory)],
            stdin=subprocess.DEVNULL,
            stdout=subprocess.DEVNULL,
            stderr=subprocess.DEVNULL,
            start_new_session=True,
        )
    except OSError:
        # 没有 xdg-open 或启动失败时不影响设置页面
        pass


__all__ = [
    "IMPORT_LOG_MAX_BYTES",
    "append_import_log",
    "clear_logs",
    "escape",
    "open_log_dir",
    "write_report",
]
