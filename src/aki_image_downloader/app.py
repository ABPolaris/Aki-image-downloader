"""应用入口与装配。

这里把各模块接起来：单实例、AppContext、主题、启动时的目标卷校验。
界面模块（ui/）只通过 AppContext 取依赖。
"""

from __future__ import annotations

from collections.abc import Callable
from dataclasses import dataclass
from typing import TYPE_CHECKING

from . import APP_ID
from .core.devices import DeviceMonitor
from .core.models import TimeOffsetSetting
from .core.scan import ScopeStore
from .core.scan_cache import ScanCache
from .core.settings import SettingsStore
from .thumbnails.service import ThumbnailService
from .ui.import_controller import ImportController

if TYPE_CHECKING:
    from .ui.window import MainWindow

__all__ = ["APP_ID", "AppContext", "RuntimeState", "main"]


class RuntimeState:
    """不保存的运行期状态（3.2、4.4、5）。

    时间页的设置改完后通过 set_time_offset 替换，主窗口通过 connect 得知并刷新日期和偏移标记。
    """

    def __init__(self, time_offset: TimeOffsetSetting | None = None) -> None:
        self._time_offset = time_offset or TimeOffsetSetting()
        self._listeners: list[Callable[[], None]] = []

    @property
    def time_offset(self) -> TimeOffsetSetting:
        return self._time_offset

    def set_time_offset(self, value: TimeOffsetSetting) -> None:
        """替换时间偏移设置并通知监听者。"""
        self._time_offset = value
        for callback in list(self._listeners):
            callback()

    def connect(self, callback: Callable[[], None]) -> None:
        """注册监听：时间偏移设置变化时调用 callback()。"""
        self._listeners.append(callback)


@dataclass
class AppContext:
    """主窗口、设置窗口、导入窗口共用的依赖。"""

    settings: SettingsStore
    runtime: RuntimeState
    devices: DeviceMonitor
    scan_cache: ScanCache
    scopes: ScopeStore
    thumbnails: ThumbnailService
    controller: ImportController
    main_window: MainWindow | None = None  # 主窗口创建后由它自己填上


def main(argv: list[str] | None = None) -> int:
    """启动应用，返回退出码。

    单实例：重复启动只激活已有窗口（4.7）。同一时间最多一个导入任务。
    """
    raise NotImplementedError
