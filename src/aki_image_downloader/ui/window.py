"""主窗口（3.1）。

来源设备下拉框、时间偏移标记、设置/关于按钮、媒体文件预览（ui/preview.py）、
目标路径预览、子文件夹设置按钮、导入按钮、退出按钮。
导入期间锁定规则见 3.1"导入期间锁定"。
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

