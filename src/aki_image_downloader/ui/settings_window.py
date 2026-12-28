"""设置窗口：媒体 / 时间 / 其他三页（3.2）。

修改后立即生效；时间页的改动只需重新计算日期，不必重新扫描。
时间页的设置不保存，页面顶部注明"以下设置仅本次运行有效，关闭程序后恢复默认"。
"""

from __future__ import annotations

from typing import TYPE_CHECKING

from gi.repository import Adw, Gtk

if TYPE_CHECKING:
    from ..app import AppContext


class SettingsWindow(Adw.PreferencesWindow):
    """设置窗口。

    改设置一律通过 ctx.settings.set(字段名, 值)：SettingsStore 会保存并通知监听者，主窗口自己
    订阅 ctx.settings.connect 来刷新设备列表、主题、缩略图等，这里不用管主窗口。
    时间页的设置通过 ctx.runtime.set_time_offset(...) 替换，主窗口订阅 ctx.runtime.connect。
    按钮直接调用服务：ctx.thumbnails.clear()、ctx.scan_cache.clear()、reports.clear_logs()、
    reports.open_log_dir()。
    """

    def __init__(self, parent: Gtk.Window, ctx: AppContext, page: str = "media") -> None:
        """page：打开时显示哪一页，取 "media"（媒体）、"time"（时间）、"other"（其他）。"""
        super().__init__(transient_for=parent)
        raise NotImplementedError
