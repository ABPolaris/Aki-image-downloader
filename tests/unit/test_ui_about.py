"""关于页面（3.3）。"""

from __future__ import annotations

import time

import pytest
import gi

gi.require_version("Adw", "1")
gi.require_version("Gtk", "4.0")
from gi.repository import Adw, GLib, Gtk  # noqa: E402

from aki_image_downloader import __version__
from aki_image_downloader.ui import about as about_module
from aki_image_downloader.ui.about import (
    AboutWindow,
    PROJECT_URL,
    RELEASES_URL,
    show_about,
)

pytestmark = pytest.mark.gui


@pytest.fixture(scope="module", autouse=True)
def _init_adw() -> None:
    Adw.init()


def _pump(seconds: float = 0.02) -> None:
    context = GLib.MainContext.default()
    deadline = time.monotonic() + seconds
    while True:
        while context.pending():
            context.iteration(False)
        if time.monotonic() >= deadline:
            return
        time.sleep(0.002)


def _wait_until(predicate, timeout: float = 5.0) -> bool:
    context = GLib.MainContext.default()
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        while context.pending():
            context.iteration(False)
        if predicate():
            return True
        time.sleep(0.005)
    return predicate()


def test_about_window_fields() -> None:
    parent = Gtk.Window()
    window = AboutWindow(parent)
    try:
        assert window.get_title() == "关于"
        assert window.get_transient_for() is parent
        assert window.name_label.get_text() == "Aki 图片下载器"
        assert window.version_label.get_text() == f"版本 {__version__}"
        assert window.license_label.get_text() == "许可证：MIT"
        assert window.address_label.get_text() == f"项目地址：{PROJECT_URL}"
        assert (
            window.releases_button.get_label() == "打开项目发布页"
        )
        assert window.icon_widget is not None
        if isinstance(window.icon_widget, Gtk.Picture):
            assert window.icon_widget.get_paintable() is not None
    finally:
        window.close()
        parent.close()
        _pump(0.02)


def test_about_uses_app_icon(monkeypatch) -> None:
    calls: list[int] = []
    real_app_icon = about_module.app_icon

    def spy(size: int = 128):
        calls.append(size)
        return real_app_icon(size)

    monkeypatch.setattr(about_module, "app_icon", spy)
    window = AboutWindow(None)
    try:
        assert calls == [128]
        assert window.icon_widget is not None
    finally:
        window.close()
        _pump(0.02)


def test_releases_button_opens_releases_page(monkeypatch) -> None:
    opened: list[str] = []
    monkeypatch.setattr(about_module, "_open_uri", opened.append)
    assert PROJECT_URL == "https://github.com/ABPolaris/Aki-image-downloader"
    assert RELEASES_URL == (
        "https://github.com/ABPolaris/Aki-image-downloader/releases"
    )

    window = AboutWindow(None)
    try:
        window.releases_button.emit("clicked")
        assert opened == [RELEASES_URL]
    finally:
        window.close()
        _pump(0.02)


def test_show_about_presents_window_and_keeps_reference() -> None:
    parent = Gtk.Window()
    parent.present()
    _pump(0.03)
    before = set(about_module._open_windows)
    show_about(parent)
    _pump(0.03)
    new_windows = [window for window in about_module._open_windows if window not in before]
    assert len(new_windows) == 1
    window = new_windows[0]
    try:
        assert window.get_title() == "关于"
        assert window.get_visible() is True
        assert window.get_transient_for() is parent
    finally:
        window.close()
    assert _wait_until(lambda: window not in about_module._open_windows)
    parent.close()
    _pump(0.02)
