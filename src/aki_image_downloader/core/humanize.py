"""给用户看的数值格式。"""

from __future__ import annotations


def format_size(n: int) -> str:
    """文件大小（3.1 状态栏）：≥ 1 GB 显示 "X.X GB"，否则显示 "X MB"，不足 1 MB 显示 "X KB"。"""
    raise NotImplementedError

