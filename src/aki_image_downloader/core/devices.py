"""源设备：udisks2 已挂载的文件系统与热插拔（4.1）。

程序不负责挂载，也不列出未挂载设备。
"""

from __future__ import annotations

from collections.abc import Callable

from .models import SourceDevice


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


class DeviceMonitor:
    """设备热插拔监视：挂载、卸载、插入、拔出时在主线程调用 on_changed。"""

    def __init__(self, on_changed: Callable[[], None]) -> None:
        raise NotImplementedError

    def start(self) -> None:
        raise NotImplementedError

    def stop(self) -> None:
        raise NotImplementedError

