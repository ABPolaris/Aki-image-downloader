"""挂载表（/proc/self/mountinfo）的只读封装。

用来回答"某个路径在哪个文件系统上、属于哪个块设备"。来源列表走 devices.py（udisks2），
这里只提供不依赖 D-Bus 的基础查询。
"""

from __future__ import annotations

from dataclasses import dataclass
from pathlib import Path


@dataclass(frozen=True, slots=True)
class MountEntry:
    mount_point: Path
    source: str  # 块设备节点，如 /dev/sdb1；btrfs 子卷形如 /dev/sdb1[/@home]；伪文件系统为 none 等
    fs_type: str
    uuid: str | None  # 缺失或全 0 时为 None
    label: str  # 没有卷标时为空串


def read_mounts() -> list[MountEntry]:
    """解析当前的挂载表。UUID 和卷标从 /dev/disk/by-uuid、/dev/disk/by-label 解析。"""
    raise NotImplementedError


def find_mount(path: Path) -> MountEntry | None:
    """返回 path 所在文件系统的挂载项：取最深的已存在祖先目录，按 st_dev 匹配。"""
    raise NotImplementedError


def block_device_of(path: Path) -> str | None:
    """path 所在分区的块设备节点（如 /dev/sdb1）；取最深的已存在祖先目录。"""
    raise NotImplementedError

