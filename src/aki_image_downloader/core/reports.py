"""导入记录与冲突报告（4.9）。

位置：$XDG_STATE_HOME/aki-image-downloader/（paths.state_dir）。
只用于排查问题；去重以目标目录的实际情况为准。
"""

from __future__ import annotations

from pathlib import Path

from .models import ImportSummary

IMPORT_LOG_MAX_BYTES = 10 * 1024 * 1024


def escape(text: str) -> str:
    """把非法 UTF-8 字节（surrogateescape 字符）和换行等控制字符写成 \\xNN 转义（4.6）。

    保证报告能写出、每行一个条目、路径可辨认。
    """
    raise NotImplementedError


def write_report(summary: ImportSummary) -> Path | None:
    """本次导入有冲突、附属文件跳过或失败时写 reports/<批次号>.txt 并返回路径；
    没有这些情况时不生成，返回 None（4.9）。

    内容：汇总、冲突明细（原始路径、文件名、原因、目标路径和新文件名）、
    附属文件跳过明细、失败明细（文件、原因）。
    """
    raise NotImplementedError


def append_import_log(summary: ImportSummary) -> None:
    """往 imports.jsonl 追加一行：时间、源设备（块设备、UUID、卷标）、目标目录、文件数、字节数、
    成功/已存在/冲突/附属文件跳过/失败数。单文件超过 10 MB 时轮转。"""
    raise NotImplementedError


def clear_logs() -> None:
    """删除导入记录和所有冲突报告，不动 inflight/ 里未清理的记录（3.2、4.9）。"""
    raise NotImplementedError


def open_log_dir() -> None:
    """在文件管理器里打开状态目录（3.2 的"查看日志所在路径"）。"""
    raise NotImplementedError

