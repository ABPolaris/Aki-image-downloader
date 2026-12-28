"""媒体文件预览区（3.1）。

筛选与排序工具栏、按天分组的虚拟化列表、选择、单项信息、状态栏、扫描进度与取消、
"扫描范围"入口、找不到媒体文件时的提示。
列表必须虚拟化（只为可见项创建控件）；缩略图在后台加载，不阻塞界面。
"""

from __future__ import annotations

from gi.repository import Adw


class PreviewPane(Adw.Bin):
    """预览区控件；内部结构由实现者决定。"""

