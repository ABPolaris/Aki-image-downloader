"""应用入口与装配。

这里把各模块接起来：单实例、AppContext、主题、启动时的目标卷校验。
界面模块（ui/）只通过 AppContext 取依赖。
"""

from __future__ import annotations

from dataclasses import dataclass, field

from . import APP_ID
from .core.devices import DeviceMonitor
from .core.models import TimeOffsetSetting
from .core.scan import ScopeStore
from .core.scan_cache import ScanCache
from .core.settings import SettingsStore
from .thumbnails.service import ThumbnailService
from .ui.import_controller import ImportController

__all__ = ["APP_ID", "AppContext", "RuntimeState", "main"]


@dataclass
class RuntimeState:
    """不保存的运行期状态（3.2、4.4、5）。"""

    time_offset: TimeOffsetSetting = field(default_factory=TimeOffsetSetting)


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


def main(argv: list[str] | None = None) -> int:
    """启动应用，返回退出码。

    单实例：重复启动只激活已有窗口（4.7）。同一时间最多一个导入任务。
    """
    raise NotImplementedError

