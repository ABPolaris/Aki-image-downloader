"""子文件夹设置窗口（3.1、4.5）。

用户可设置：是否存入子文件夹、存入固定的子文件夹、存入按特定规则命名的子文件夹。
固定名称用 naming.validate_fixed_subfolder 校验。
"""

from __future__ import annotations

from collections.abc import Callable

from gi.repository import Gtk

from ..core.models import SubfolderSetting


def choose_subfolder(
    parent: Gtk.Window,
    current: SubfolderSetting,
    on_done: Callable[[SubfolderSetting | None], None],
) -> None:
    """弹出子文件夹设置窗口。用户确认时 on_done(新设置)，取消时 on_done(None)。"""
    raise NotImplementedError

