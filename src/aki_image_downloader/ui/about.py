"""关于页面（3.3）。

显示本程序的图标、名称、版本号、许可证、项目地址，以及"打开项目发布页"按钮
（用系统默认浏览器打开 https://github.com/ABPolaris/Aki-image-downloader/releases）。
"""

from __future__ import annotations

from gi.repository import Gtk


def show_about(parent: Gtk.Window) -> None:
    """显示关于页面。"""
    raise NotImplementedError

