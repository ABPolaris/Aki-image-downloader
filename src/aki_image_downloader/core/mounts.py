"""挂载表（/proc/self/mountinfo）的只读封装。

用来回答"某个路径在哪个文件系统上、属于哪个块设备"。来源列表走 devices.py（udisks2），
这里只提供不依赖 D-Bus 的基础查询。

实现说明：
- mountinfo 的字段用空格分隔，字段内的空格、制表、换行、反斜杠分别写成 \\040、\\011、\\012、\\134。
- btrfs 的挂载源可能带子卷后缀（如 /dev/sdb1[/@home]），这里剥掉，只保留块设备节点。
- UUID 和卷标从 /dev/disk/by-uuid、/dev/disk/by-label 的符号链接反查，不启动 lsblk、blkid。
"""

from __future__ import annotations

import os
import re
from collections.abc import Mapping
from dataclasses import dataclass
from pathlib import Path

# 供测试用 monkeypatch 替换；不要把临时值写回这些路径。
MOUNTINFO_PATH = Path("/proc/self/mountinfo")
BY_UUID_DIR = Path("/dev/disk/by-uuid")
BY_LABEL_DIR = Path("/dev/disk/by-label")

_MOUNTINFO_ESCAPE = re.compile(r"\\([0-7]{3})")


@dataclass(frozen=True, slots=True)
class MountEntry:
    mount_point: Path
    source: str  # 块设备节点，如 /dev/sdb1（已剥掉 btrfs 子卷后缀）；伪文件系统为 none 等
    fs_type: str
    uuid: str | None  # 缺失或全 0 时为 None
    label: str  # 没有卷标时为空串


def _decode_mountinfo_field(value: str) -> str:
    """还原 mountinfo 字段里的八进制转义。"""
    if "\\" not in value:
        return value
    return _MOUNTINFO_ESCAPE.sub(lambda match: chr(int(match.group(1), 8)), value)


def _strip_btrfs_subvolume(source: str) -> str:
    """去掉 btrfs 挂载源末尾的子卷后缀：/dev/sdb1[/@home] -> /dev/sdb1。"""
    if source.endswith("]"):
        bracket = source.rfind("[")
        if bracket > 0:
            return source[:bracket]
    return source


def _normalize_mount_source(source: str) -> str:
    """剥掉 btrfs 子卷后缀，并把设备节点的符号链接解析成真实节点。

    只有绝对路径才做 realpath，像 "tmpfs"、"none" 这样的伪文件系统名保持原样。
    """
    stripped = _strip_btrfs_subvolume(source)
    if stripped.startswith("/"):
        return os.path.realpath(stripped)
    return stripped


def _clean_uuid(value: str | None) -> str | None:
    """UUID 缺失或全 0 时返回 None。"""
    if value is None:
        return None
    uuid = value.strip()
    if not uuid or set(uuid) <= {"0", "-"}:
        return None
    return uuid


def _decode_udev_escape(name: str) -> str:
    """还原 udev 给 /dev/disk/by-label 链接名做的 \\xNN 转义。"""
    if "\\x" not in name:
        return name
    data = bytearray()
    index = 0
    while index < len(name):
        if (
            name[index] == "\\"
            and name[index + 1 : index + 2] == "x"
            and index + 4 <= len(name)
        ):
            try:
                data.append(int(name[index + 2 : index + 4], 16))
                index += 4
                continue
            except ValueError:
                pass
        data.extend(name[index].encode("utf-8", "surrogateescape"))
        index += 1
    return data.decode("utf-8", "surrogateescape")


def _device_index(directory: Path, *, decode_names: bool = False) -> dict[str, str]:
    """扫描 /dev/disk/by-* 目录，返回 {真实设备节点: 链接名}。

    目录不存在或没有权限时返回空表；不抛异常。
    """
    index: dict[str, str] = {}
    try:
        with os.scandir(directory) as entries:
            for entry in entries:
                try:
                    device = os.path.realpath(entry.path)
                except OSError:
                    continue
                name = _decode_udev_escape(entry.name) if decode_names else entry.name
                index[device] = name
    except OSError:
        return index
    return index


def _parse_mountinfo_line(
    line: str,
    uuid_by_device: Mapping[str, str],
    label_by_device: Mapping[str, str],
) -> MountEntry | None:
    """解析一行 mountinfo；格式不完整时返回 None。"""
    left, separator, right = line.partition(" - ")
    if not separator:
        return None
    left_fields = left.split(" ")
    right_fields = right.split(" ")
    # 左侧至少要有到挂载点（第 5 个字段），右侧至少要有文件系统类型和挂载源。
    if len(left_fields) < 5 or len(right_fields) < 2:
        return None

    mount_point = Path(_decode_mountinfo_field(left_fields[4]))
    fs_type = _decode_mountinfo_field(right_fields[0])
    source = _normalize_mount_source(_decode_mountinfo_field(right_fields[1]))
    uuid = _clean_uuid(uuid_by_device.get(source))
    label = label_by_device.get(source, "")
    return MountEntry(
        mount_point=mount_point,
        source=source,
        fs_type=fs_type,
        uuid=uuid,
        label=label,
    )


def _parse_mountinfo(
    text: str,
    uuid_by_device: Mapping[str, str] | None = None,
    label_by_device: Mapping[str, str] | None = None,
) -> list[MountEntry]:
    """解析 mountinfo 文本。设备身份表由调用方给出，便于测试用构造数据。"""
    uuids = uuid_by_device or {}
    labels = label_by_device or {}
    entries: list[MountEntry] = []
    for line in text.splitlines():
        if not line.strip():
            continue
        entry = _parse_mountinfo_line(line, uuids, labels)
        if entry is not None:
            entries.append(entry)
    return entries


def read_mounts() -> list[MountEntry]:
    """解析当前的挂载表。UUID 和卷标从 /dev/disk/by-uuid、/dev/disk/by-label 解析。"""
    try:
        text = MOUNTINFO_PATH.read_text(encoding="utf-8", errors="surrogateescape")
    except OSError:
        return []
    uuid_by_device = _device_index(BY_UUID_DIR)
    label_by_device = _device_index(BY_LABEL_DIR, decode_names=True)
    return _parse_mountinfo(text, uuid_by_device, label_by_device)


def _existing_ancestor_dir(path: Path) -> Path:
    """返回 path 本身或最深的已存在祖先目录（绝对路径，不解析符号链接）。"""
    candidate = Path(os.path.abspath(os.fspath(path)))
    while not os.path.isdir(candidate):
        parent = candidate.parent
        if parent == candidate:
            break
        candidate = parent
    return candidate


def find_mount(path: Path) -> MountEntry | None:
    """返回 path 所在文件系统的挂载项：取最深的已存在祖先目录，按 st_dev 匹配。

    同一文件系统挂在多处（btrfs 子卷、绑定挂载）时 st_dev 相同，
    优先取路径的祖先挂载点里最深的一个；没有祖先挂载点时再取全部候选里最深的。
    """
    target = _existing_ancestor_dir(path)
    try:
        target_dev = os.stat(target).st_dev
    except OSError:
        return None

    candidates: list[MountEntry] = []
    for entry in read_mounts():
        try:
            if os.stat(entry.mount_point).st_dev == target_dev:
                candidates.append(entry)
        except OSError:
            continue
    if not candidates:
        return None

    # 路径可能经过符号链接，词法路径和真实路径都拿来判断祖先关系。
    target_forms = [target]
    real_target = Path(os.path.realpath(target))
    if real_target != target:
        target_forms.append(real_target)
    ancestors = [
        entry
        for entry in candidates
        if any(form.is_relative_to(entry.mount_point) for form in target_forms)
    ]
    pool = ancestors or candidates
    return max(
        pool,
        key=lambda entry: (len(entry.mount_point.parts), len(os.fspath(entry.mount_point))),
    )


def block_device_of(path: Path) -> str | None:
    """path 所在分区的块设备节点（如 /dev/sdb1）；取最深的已存在祖先目录。"""
    entry = find_mount(path)
    if entry is None:
        return None
    source = _strip_btrfs_subvolume(entry.source)
    # 伪文件系统（tmpfs、overlay 等）的 source 不是 /dev 下的设备节点。
    if not source.startswith("/dev/"):
        return None
    # read_mounts 已经解析过符号链接；这里再解析一次，兼容测试或外部直接构造的 MountEntry。
    return os.path.realpath(source)
