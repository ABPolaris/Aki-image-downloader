"""主窗口（3.1）。

布局（docs/index.png）：顶行是来源设备下拉框、设置按钮、关于按钮；中间是媒体文件预览
（ui/preview.py 的 PreviewPane，自带工具栏和状态栏）；下面是目标路径预览和子文件夹设置按钮；
底部是导入按钮和退出按钮。时间偏移标记在来源设备下拉框下方、预览上方。

主窗口负责：
- 来源设备下拉框、设备热插拔刷新、"设备已插入但未挂载"提示、时间偏移标记。
- 目标路径预览：设置目标目录、目标卷校验、目标盘未挂载时的禁用。
- 导入按钮（文案随选择变化、未选时二次确认）、导入期间锁定（3.1"导入期间锁定"）、取消导入。
- 退出按钮和关闭窗口：导入进行中要先确认，取消后等临时文件清理完（finished 信号）再退出。
- 打开设置窗口（ui/settings_window.py）、关于页面（ui/about.py）、子文件夹设置（ui/subfolder_dialog.py）。
- 订阅 ctx.settings.connect 和 ctx.runtime.connect，响应设置和时间偏移的变化。

导入本身交给 ctx.controller（ui/import_controller.py）：start() 发起，cancel() 取消，
started / finished 信号用来加锁和解锁。
"""

from __future__ import annotations

from typing import TYPE_CHECKING

from gi.repository import Adw

if TYPE_CHECKING:
    from ..app import AppContext


class MainWindow(Adw.ApplicationWindow):
    def __init__(self, application: Adw.Application, ctx: AppContext) -> None:
        super().__init__(application=application)
        raise NotImplementedError
