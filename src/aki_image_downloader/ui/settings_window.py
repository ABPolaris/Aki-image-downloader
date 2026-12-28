"""设置窗口：媒体 / 时间 / 其他三页（3.2）。

修改后立即生效；时间页的改动只需重新计算日期，不必重新扫描。
时间页的设置不保存，页面顶部注明"以下设置仅本次运行有效，关闭程序后恢复默认"。
"""

from __future__ import annotations

from collections.abc import Callable
from dataclasses import dataclass
from typing import TYPE_CHECKING

from gi.repository import Adw, Gtk

if TYPE_CHECKING:
    from ..app import AppContext


@dataclass
class SettingsHooks:
    """设置窗口里会改动主窗口状态的按钮和开关，由主窗口提供。"""

    # 设置项被修改，参数是 Settings 的字段名
    on_settings_changed: Callable[[str], None]
    # 时间页的设置被修改（主窗口据此刷新时间偏移标记和日期）
    on_time_offset_changed: Callable[[], None]
    clear_thumbnails: Callable[[], None]
    clear_scan_cache: Callable[[], None]
    open_log_dir: Callable[[], None]
    clear_logs: Callable[[], None]


class SettingsWindow(Adw.PreferencesWindow):
    def __init__(self, parent: Gtk.Window, ctx: AppContext, hooks: SettingsHooks) -> None:
        super().__init__(transient_for=parent)
        raise NotImplementedError

