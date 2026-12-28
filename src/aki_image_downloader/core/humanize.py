"""给用户看的数值格式。"""

from __future__ import annotations

_KB = 1024
_MB = 1024 * 1024
_GB = 1024 * 1024 * 1024


def format_size(n: int) -> str:
    """文件大小（3.1 状态栏）：≥ 1 GB 显示 "X.X GB"，否则显示 "X MB"，不足 1 MB 显示 "X KB"。"""
    if n < 0:
        n = 0
    if n >= _GB:
        return f"{n / _GB:.1f} GB"
    # MB / KB 向下取整，避免不足 1 GB 时显示成 "1024 MB"
    if n >= _MB:
        return f"{n // _MB} MB"
    return f"{n // _KB} KB"
