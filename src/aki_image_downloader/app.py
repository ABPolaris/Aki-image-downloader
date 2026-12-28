"""应用入口与装配。

这里把各模块接起来：单实例、AppContext、主题、启动时的目标卷校验。
界面模块（ui/）只通过 AppContext 取依赖。
"""

from __future__ import annotations

import logging
import sys
import threading
from collections.abc import Callable
from dataclasses import dataclass
from pathlib import Path

import gi

gi.require_version("Gtk", "4.0")
gi.require_version("Adw", "1")

from gi.repository import Adw, GLib  # noqa: E402

from . import APP_ID  # noqa: E402
from . import ui  # noqa: E402
from .core import inflight, target  # noqa: E402
from .core.devices import DeviceMonitor  # noqa: E402
from .core.models import TargetStatus, TimeOffsetSetting  # noqa: E402
from .core.scan import ScopeStore  # noqa: E402
from .core.scan_cache import ScanCache  # noqa: E402
from .core.settings import SettingsStore  # noqa: E402
from .thumbnails.cache import ThumbnailCache  # noqa: E402
from .thumbnails.service import ThumbnailService  # noqa: E402
from .ui.import_controller import ImportController  # noqa: E402
from .ui.window import APP_NAME, MainWindow, apply_theme  # noqa: E402

__all__ = ["APP_ID", "APP_NAME", "AppContext", "RuntimeState", "main"]

logger = logging.getLogger(__name__)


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


def _startup_worker(settings: SettingsStore) -> None:
    """启动时的后台任务：清理上次异常退出的残留临时文件，并校验一次目标卷（4.5、4.7）。"""
    try:
        cleaned = inflight.cleanup_residues()
        if cleaned:
            logger.info("启动时清理了残留临时文件：%s", ", ".join(cleaned))
    except Exception:
        logger.warning("启动时清理残留临时文件失败", exc_info=True)
    try:
        saved = settings.settings
        if saved.last_target_dir:
            status = target.check_target(
                Path(saved.last_target_dir), saved.last_target_volume, None
            )
            if status is not TargetStatus.OK:
                logger.info("启动时目标目录校验未通过：%s", status.value)
    except Exception:
        logger.warning("启动时校验目标目录失败", exc_info=True)


def main(argv: list[str] | None = None) -> int:
    """启动应用，返回退出码。

    单实例：重复启动只激活已有窗口（4.7）。同一时间最多一个导入任务。
    """
    GLib.set_application_name(APP_NAME)

    settings = SettingsStore()
    runtime = RuntimeState()
    scan_cache = ScanCache()
    scopes = ScopeStore()
    thumbnail_cache = ThumbnailCache(
        limit_bytes=settings.settings.thumbnail_cache_limit_bytes
    )
    thumbnails = ThumbnailService(
        cache=thumbnail_cache,
        photo_workers=settings.settings.thumbnail_threads,
    )
    controller = ImportController()

    # DeviceMonitor 的 on_changed 在构造时还没有窗口：回调里取 ctx.main_window，判空后再转发。
    context_holder: dict[str, AppContext] = {}

    def on_devices_changed() -> None:
        ctx = context_holder.get("ctx")
        if ctx is None:
            return
        window = ctx.main_window
        if window is not None:
            window.refresh_devices()

    devices = DeviceMonitor(on_devices_changed)
    ctx = AppContext(
        settings=settings,
        runtime=runtime,
        devices=devices,
        scan_cache=scan_cache,
        scopes=scopes,
        thumbnails=thumbnails,
        controller=controller,
    )
    context_holder["ctx"] = ctx

    app = Adw.Application(application_id=APP_ID)

    def on_startup(_application: Adw.Application) -> None:
        try:
            # GTK 已经初始化（有默认显示）之后注册图标搜索路径
            ui.register_icon_theme()
        except Exception:
            logger.warning("注册图标主题失败", exc_info=True)
        apply_theme(settings.settings.theme)
        try:
            devices.start()
        except Exception:
            logger.warning("启动设备监视失败", exc_info=True)
        try:
            threading.Thread(
                target=_startup_worker,
                args=(settings,),
                name="aki-startup",
                daemon=True,
            ).start()
        except Exception:
            logger.warning("启动后台清理线程失败", exc_info=True)

    def on_activate(_application: Adw.Application) -> None:
        window = ctx.main_window
        if window is None:
            window = MainWindow(_application, ctx)
            # 窗口自己会填入 ctx.main_window；这里再写一次，兼容替身窗口
            ctx.main_window = window
        # 重复启动（单实例）时只激活已有窗口
        window.present()

    def on_shutdown(_application: Adw.Application) -> None:
        try:
            thumbnails.shutdown()
        finally:
            devices.stop()

    app.connect("startup", on_startup)
    app.connect("activate", on_activate)
    app.connect("shutdown", on_shutdown)

    result = app.run(sys.argv if argv is None else argv)
    return int(result) if isinstance(result, int) else 0
