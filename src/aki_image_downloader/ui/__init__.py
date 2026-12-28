"""GTK4 界面（3）。只通过 AppContext 取依赖。"""

from __future__ import annotations

from pathlib import Path

import gi

gi.require_version("Gdk", "4.0")
gi.require_version("GdkPixbuf", "2.0")
gi.require_version("Gtk", "4.0")
from gi.repository import Gdk, GdkPixbuf, Gtk  # noqa: E402

from .. import APP_ID  # noqa: E402

_REPO_ROOT = Path(__file__).resolve().parents[3]
_ICON_DIR = _REPO_ROOT / "data" / "icons"
_ICON_FILE = _ICON_DIR / "hicolor" / "scalable" / "apps" / f"{APP_ID}.svg"

__all__ = ["APP_ID", "app_icon", "register_icon_theme"]


def register_icon_theme() -> None:
    """把仓库里的 data/icons 加进图标主题搜索路径：没安装也能按 APP_ID 找到图标。

    需要 GTK 已经初始化（有默认显示）；还没有显示时什么也不做，调用方应在
    Adw.Application 的 startup 或 activate 里再调用一次。
    """
    display = Gdk.Display.get_default()
    if display is None:
        return
    Gtk.IconTheme.get_for_display(display).add_search_path(str(_ICON_DIR))


def app_icon(size: int = 128) -> GdkPixbuf.Pixbuf | None:
    """本程序的图标；读不到时返回 None。"""
    try:
        return GdkPixbuf.Pixbuf.new_from_file_at_scale(str(_ICON_FILE), size, size, True)
    except Exception:
        return None
