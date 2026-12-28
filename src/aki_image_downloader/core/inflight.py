"""残留清理记录（4.7）。

每批一条 $XDG_STATE_HOME/aki-image-downloader/inflight/<批次号>.json：批次号、目标卷标识、
本批实际写入的所有目录（含目标根）。在创建第一个临时文件之前写好并 fsync；
导入正常结束后删除；启动时和每次导入开始前按记录清理残留的临时文件。
"""

from __future__ import annotations

from collections.abc import Callable
from dataclasses import dataclass
from pathlib import Path

from .models import VolumeIdentity

TEMP_PREFIX = ".aki-image-downloader."
TEMP_SUFFIX = ".part"


def temp_name(batch_id: str, seq: int) -> str:
    """临时文件名：.aki-image-downloader.<批次号>.<序号>.part（不拼原文件名，避免超长）。"""
    return f"{TEMP_PREFIX}{batch_id}.{seq}{TEMP_SUFFIX}"


def is_temp_of(name: str, batch_id: str) -> bool:
    """name 是否是批次号为 batch_id 的临时文件（只删本批的，绝不误删别的程序或别的批次）。"""
    raise NotImplementedError


@dataclass(frozen=True, slots=True)
class InflightRecord:
    batch_id: str
    target_root: str
    volume: VolumeIdentity
    dirs: tuple[str, ...] = ()  # 相对目标根，含 ""（目标根本身）


def write_record(record: InflightRecord) -> None:
    """写入并 fsync；首次创建 inflight/ 目录时对其父目录也 fsync。"""
    raise NotImplementedError


def read_records() -> list[InflightRecord]:
    """读出所有还存在的记录；损坏的记录原样保留并跳过。"""
    raise NotImplementedError


def remove_record(batch_id: str) -> None:
    """删除记录，删除后对父目录 fsync。"""
    raise NotImplementedError


def cleanup_residues(
    *,
    on_progress: Callable[[str], None] | None = None,
) -> list[str]:
    """清理所有还存在的记录（启动时和每次导入开始前调用）。

    对每条记录：先核对目标卷标识，再在记录里的目录中只删文件名以
    `.aki-image-downloader.<该批次号>.` 开头、以 `.part` 结尾的文件。
    目标卷暂时访问不到时保留记录，等可访问时再清理；全部清完才删除该记录。
    返回已清理并删除记录的批次号。
    """
    raise NotImplementedError

