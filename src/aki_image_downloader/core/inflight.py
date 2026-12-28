"""残留清理记录（4.7）。

每批一条 $XDG_STATE_HOME/aki-image-downloader/inflight/<批次号>.json：批次号、目标卷标识、
本批实际写入的所有目录（含目标根）。在创建第一个临时文件之前写好并 fsync；
导入正常结束后删除；启动时和每次导入开始前按记录清理残留的临时文件。
"""

from __future__ import annotations

import json
import os
import stat
from collections.abc import Callable
from dataclasses import dataclass
from pathlib import Path

from . import paths, target
from .models import VolumeIdentity

TEMP_PREFIX = ".aki-image-downloader."
TEMP_SUFFIX = ".part"


def temp_name(batch_id: str, seq: int) -> str:
    """临时文件名：.aki-image-downloader.<批次号>.<序号>.part（不拼原文件名，避免超长）。"""
    return f"{TEMP_PREFIX}{batch_id}.{seq}{TEMP_SUFFIX}"


def is_temp_of(name: str, batch_id: str) -> bool:
    """name 是否是批次号为 batch_id 的临时文件（只删本批的，绝不误删别的程序或别的批次）。"""
    prefix = f"{TEMP_PREFIX}{batch_id}."
    return name.startswith(prefix) and name.endswith(TEMP_SUFFIX)


@dataclass(frozen=True, slots=True)
class InflightRecord:
    batch_id: str
    target_root: str
    volume: VolumeIdentity
    dirs: tuple[str, ...] = ()  # 相对目标根，含 ""（目标根本身）


def _fsync_dir(path: Path) -> None:
    """fsync 一个目录（目录项变化的持久化）。"""
    fd = os.open(path, os.O_RDONLY | os.O_DIRECTORY | os.O_CLOEXEC)
    try:
        os.fsync(fd)
    finally:
        os.close(fd)


def _ensure_inflight_dir() -> Path:
    """确保 inflight/ 存在；首次创建时对它的父目录（状态目录）fsync。"""
    directory = paths.inflight_dir()
    parent = directory.parent
    if not os.path.isdir(parent):
        parent.mkdir(parents=True, exist_ok=True)
    created = False
    try:
        os.mkdir(directory)
        created = True
    except FileExistsError:
        if not directory.is_dir():
            raise
    if created:
        # 4.7：首次创建 inflight/ 时对其父目录也 fsync
        _fsync_dir(parent)
    return directory


def _record_path(batch_id: str) -> Path:
    return paths.inflight_dir() / f"{batch_id}.json"


def write_record(record: InflightRecord) -> None:
    """写入并 fsync；首次创建 inflight/ 目录时对其父目录也 fsync。"""
    directory = _ensure_inflight_dir()
    payload = {
        "batch_id": record.batch_id,
        "target_root": record.target_root,
        "volume": {
            "mount_point": record.volume.mount_point,
            "fs_type": record.volume.fs_type,
            "uuid": record.volume.uuid,
            "label": record.volume.label,
            "total_bytes": record.volume.total_bytes,
        },
        "dirs": list(record.dirs),
    }
    # ensure_ascii=True：目标路径可能含非法 UTF-8 字节（surrogateescape），不能直接编码成 UTF-8
    data = json.dumps(payload, ensure_ascii=True, separators=(",", ":")).encode("ascii")
    final_path = directory / f"{record.batch_id}.json"
    temp_path = directory / f".{record.batch_id}.json.{os.getpid()}.tmp"
    fd = os.open(
        temp_path,
        os.O_WRONLY | os.O_CREAT | os.O_TRUNC | os.O_CLOEXEC,
        0o600,
    )
    try:
        try:
            view = memoryview(data)
            while view:
                written = os.write(fd, view)
                if written <= 0:
                    raise OSError("写入残留清理记录失败")
                view = view[written:]
            os.fsync(fd)
        finally:
            os.close(fd)
        os.replace(temp_path, final_path)
        _fsync_dir(directory)
    except BaseException:
        try:
            os.unlink(temp_path)
        except OSError:
            pass
        raise


def _parse_record(data: object) -> InflightRecord | None:
    if not isinstance(data, dict):
        return None
    try:
        batch_id = data["batch_id"]
        target_root = data["target_root"]
        volume_data = data["volume"]
        dirs_data = data.get("dirs", [])
        if not isinstance(batch_id, str) or not isinstance(target_root, str):
            return None
        if not isinstance(volume_data, dict) or not isinstance(dirs_data, list):
            return None
        mount_point = volume_data["mount_point"]
        fs_type = volume_data["fs_type"]
        uuid = volume_data.get("uuid")
        label = volume_data["label"]
        total_bytes = volume_data.get("total_bytes")
        if not isinstance(mount_point, str) or not isinstance(fs_type, str):
            return None
        if uuid is not None and not isinstance(uuid, str):
            return None
        if not isinstance(label, str):
            return None
        if total_bytes is not None and not isinstance(total_bytes, int):
            return None
        if not all(isinstance(item, str) for item in dirs_data):
            return None
        volume = VolumeIdentity(
            mount_point=mount_point,
            fs_type=fs_type,
            uuid=uuid,
            label=label,
            total_bytes=total_bytes,
        )
    except (KeyError, TypeError, ValueError):
        return None
    return InflightRecord(
        batch_id=batch_id,
        target_root=target_root,
        volume=volume,
        dirs=tuple(dirs_data),
    )


def read_records() -> list[InflightRecord]:
    """读出所有还存在的记录；损坏的记录原样保留并跳过。"""
    directory = paths.inflight_dir()
    try:
        names = sorted(os.listdir(directory))
    except OSError:
        return []
    records: list[InflightRecord] = []
    for name in names:
        if name.startswith(".") or not name.endswith(".json"):
            continue
        record_file = directory / name
        try:
            with record_file.open("r", encoding="utf-8") as handle:
                data = json.load(handle)
        except (OSError, ValueError, UnicodeError):
            continue
        record = _parse_record(data)
        if record is not None:
            records.append(record)
    return records


def remove_record(batch_id: str) -> None:
    """删除记录，删除后对父目录 fsync。"""
    record_file = _record_path(batch_id)
    try:
        os.unlink(record_file)
    except FileNotFoundError:
        return
    _fsync_dir(record_file.parent)


def _cleanup_record(
    record: InflightRecord,
    *,
    on_progress: Callable[[str], None] | None,
) -> bool:
    """清理一条记录的残留临时文件；返回是否已全部清完并删除记录。"""
    if on_progress is not None:
        try:
            on_progress(record.batch_id)
        except Exception:
            pass

    # 先核对目标卷标识；目标卷访问不到或换了盘时保留记录
    try:
        actual = target.identify_volume(Path(record.target_root))
    except Exception:
        return False
    if actual is None or not target.volume_matches(record.volume, actual):
        return False

    root_path = Path(record.target_root)
    # 先判断存在性：绝不用 TargetRoot.open() 把缺失的目标根重新建出来
    try:
        root_stat = os.lstat(root_path)
    except FileNotFoundError:
        # 卷标识已核对过，目标根不存在意味着记录里的目录也都不存在
        try:
            remove_record(record.batch_id)
        except OSError:
            return False
        return True
    except OSError:
        return False
    if stat.S_ISLNK(root_stat.st_mode) or not stat.S_ISDIR(root_stat.st_mode):
        # 不跟随符号链接；不明情况保留记录
        return False

    handle = target.TargetRoot(root_path, record.volume)
    try:
        try:
            handle.open()
        except Exception:
            return False
        if not handle.is_valid():
            return False

        # 记录里含目标根本身；兼容旧记录没写 dirs 时至少检查目标根
        dirs = record.dirs if record.dirs else ("",)
        complete = True
        for rel_dir in dict.fromkeys(dirs):
            if not handle.is_valid():
                complete = False
                break
            entries = handle.list_dir(rel_dir)
            if entries is None:
                # 目标卷在列目录期间变得不可访问时保留记录；目录不存在或不是安全目录时视为没有可清理
                if not handle.is_valid():
                    complete = False
                    break
                continue
            for name, entry_stat in entries.items():
                if not is_temp_of(name, record.batch_id):
                    continue
                if not stat.S_ISREG(entry_stat.st_mode):
                    # 只删普通文件；符号链接等绝不跟随、也不动
                    continue
                try:
                    handle.remove_temp(rel_dir, name)
                except target.TargetLostError:
                    complete = False
                    break
                except (OSError, target.TargetError):
                    complete = False
                    break
            if not complete:
                break

        if not complete or not handle.is_valid():
            return False
        try:
            remove_record(record.batch_id)
        except OSError:
            return False
        return True
    finally:
        handle.close()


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
    cleaned: list[str] = []
    for record in read_records():
        try:
            if _cleanup_record(record, on_progress=on_progress):
                cleaned.append(record.batch_id)
        except Exception:
            # 单条记录清理失败只保留它，不影响其他记录和导入流程
            continue
    return cleaned


__all__ = [
    "InflightRecord",
    "TEMP_PREFIX",
    "TEMP_SUFFIX",
    "cleanup_residues",
    "is_temp_of",
    "read_records",
    "remove_record",
    "temp_name",
    "write_record",
]
