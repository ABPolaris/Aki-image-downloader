"""导入进度与汇总窗口（4.7）。

进度：总进度、当前文件及其子状态（复制中 / 校验中）、速度、预计剩余时间、已存在和冲突的计数。
汇总：成功、已存在跳过、冲突改名、附属文件跳过、失败（含文件和原因）；
有报告时提供"查看报告"按钮，没有时不显示；并提供"重试失败项"按钮。
订阅 ctx.controller 的信号，不直接接触 ImportJob。
"""

from __future__ import annotations

from typing import TYPE_CHECKING

from gi.repository import Adw, Gtk

if TYPE_CHECKING:
    from ..app import AppContext


class ImportWindow(Adw.Window):
    def __init__(self, parent: Gtk.Window, ctx: AppContext) -> None:
        super().__init__(transient_for=parent)
        raise NotImplementedError

