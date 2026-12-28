"""源设备：udisks2 已挂载的文件系统与热插拔（4.1）。

程序不负责挂载，也不列出未挂载设备。
"""

from __future__ import annotations

from collections.abc import Callable
from pathlib import Path

from .models import SourceDevice, VolumeIdentity


def list_sources(
    *,
    include_internal: bool = False,
    exclude_block_device: str | None = None,
) -> list[SourceDevice]:
    """列出可作为来源的已挂载文件系统。

    - 只处理 udisks2 已挂载的文件系统。
    - 每个分区一项；同一分区挂在多个挂载点只算一个源。
    - include_internal=False 时只列可移动设备；True 时也列内置分区。
    - exclude_block_device 指定的分区（目标所在分区）永远不出现。
    - 两张跨会话身份相同的卡是两项（会话内按块设备区分）。
    """
    raise NotImplementedError


def has_unmounted_removable() -> bool:
    """是否有可移动设备已插入但未挂载（3.1 下拉框下方的提示）。"""
    raise NotImplementedError


def volume_identity(path: Path) -> VolumeIdentity | None:
    """path 所在文件系统的标识（4.5），供 target.identify_volume 使用。

    取最深的已存在祖先目录所在的文件系统：挂载点、文件系统类型来自 mounts.find_mount；
    UUID、卷标优先取 udisks2，取不到时用 mounts 的结果（mounts 依赖 /dev/disk/by-uuid，
    在没有这些链接的环境里会是 None / 空串，这时必须以 udisks2 为准）。
    UUID 缺失或全 0 时 total_bytes 记总容量（os.statvfs），否则为 None。
    path 不在任何文件系统上时返回 None。
    """
    raise NotImplementedError


class DeviceMonitor:
    """设备热插拔监视：挂载、卸载、插入、拔出时在主线程调用 on_changed。"""

    def __init__(self, on_changed: Callable[[], None]) -> None:
        raise NotImplementedError

    def start(self) -> None:
        raise NotImplementedError

    def stop(self) -> None:
        raise NotImplementedError
