"""关于页面（3.3）。

显示本程序的图标、名称、版本号、许可证、项目地址，以及"打开项目发布页"按钮
（用系统默认浏览器打开 https://github.com/ABPolaris/Aki-image-downloader/releases）。
"""

from __future__ import annotations

import logging

import gi

gi.require_version("Adw", "1")
gi.require_version("Gtk", "4.0")
from gi.repository import Adw, Gio, Gtk  # noqa: E402

from .. import APP_ID, __version__
from . import app_icon

logger = logging.getLogger(__name__)

APP_NAME = "Aki 图片下载器"
LICENSE_NAME = "MIT"
PROJECT_URL = "https://github.com/ABPolaris/Aki-image-downloader"
RELEASES_URL = f"{PROJECT_URL}/releases"

# 已打开的关于窗口；保持引用，窗口关闭或销毁时移除。
_open_windows: set[AboutWindow] = set()


def _open_uri(uri: str) -> None:
    """用系统默认程序打开网址。"""
    try:
        Gio.AppInfo.launch_default_for_uri(uri, None)
    except Exception:
        logger.warning("用默认浏览器打开失败：%s", uri, exc_info=True)


class AboutWindow(Adw.Window):
    """关于窗口：图标、名称、版本号、许可证、项目地址和发布页按钮。"""

    def __init__(self, parent: Gtk.Window | None = None) -> None:
        super().__init__(transient_for=parent, modal=True)
        self.set_title("关于")
        self.set_default_size(420, 520)
        self.set_resizable(False)

        content = Gtk.Box(orientation=Gtk.Orientation.VERTICAL, spacing=12)
        content.set_halign(Gtk.Align.CENTER)
        content.set_valign(Gtk.Align.CENTER)
        content.set_margin_top(24)
        content.set_margin_bottom(24)
        content.set_margin_start(24)
        content.set_margin_end(24)

        pixbuf = app_icon(128)
        if pixbuf is not None:
            self.icon_widget: Gtk.Widget = Gtk.Picture.new_for_pixbuf(pixbuf)
            self.icon_widget.set_size_request(128, 128)
            self.icon_widget.set_halign(Gtk.Align.CENTER)
        else:
            fallback = Gtk.Image.new_from_icon_name(APP_ID)
            fallback.set_pixel_size(128)
            self.icon_widget = fallback
        content.append(self.icon_widget)

        self.name_label = Gtk.Label(label=APP_NAME)
        self.name_label.add_css_class("title-1")
        content.append(self.name_label)

        self.version_label = Gtk.Label(label=f"版本 {__version__}")
        self.version_label.add_css_class("dim-label")
        content.append(self.version_label)

        self.license_label = Gtk.Label(label=f"许可证：{LICENSE_NAME}")
        content.append(self.license_label)

        self.address_label = Gtk.Label(label=f"项目地址：{PROJECT_URL}")
        self.address_label.set_wrap(True)
        self.address_label.set_justify(Gtk.Justification.CENTER)
        self.address_label.set_max_width_chars(48)
        content.append(self.address_label)

        self.releases_button = Gtk.Button(label="打开项目发布页")
        self.releases_button.add_css_class("pill")
        self.releases_button.set_halign(Gtk.Align.CENTER)
        self.releases_button.connect("clicked", self._on_releases_clicked)
        content.append(self.releases_button)

        clamp = Adw.Clamp()
        clamp.set_maximum_size(420)
        clamp.set_child(content)
        clamp.set_valign(Gtk.Align.CENTER)

        toolbar = Adw.ToolbarView()
        header = Adw.HeaderBar()
        header.set_title_widget(Gtk.Label(label="关于"))
        toolbar.add_top_bar(header)
        toolbar.set_content(clamp)
        self.set_content(toolbar)

    def _on_releases_clicked(self, _button: Gtk.Button) -> None:
        _open_uri(RELEASES_URL)


def show_about(parent: Gtk.Window) -> None:
    """显示关于页面。"""
    window = AboutWindow(parent)
    _open_windows.add(window)

    def forget(*_args: object) -> None:
        _open_windows.discard(window)

    window.connect("close-request", forget)
    window.connect("destroy", forget)
    window.present()


__all__ = [
    "AboutWindow",
    "APP_NAME",
    "LICENSE_NAME",
    "PROJECT_URL",
    "RELEASES_URL",
    "show_about",
]
