"""测试公共夹具。"""

from __future__ import annotations

import os
from pathlib import Path

import pytest


def pytest_collection_modifyitems(config: pytest.Config, items: list[pytest.Item]) -> None:
    """没有图形显示时跳过 gui 标记的测试。"""
    if os.environ.get("DISPLAY") or os.environ.get("WAYLAND_DISPLAY"):
        return
    skip = pytest.mark.skip(reason="没有图形显示")
    for item in items:
        if "gui" in item.keywords:
            item.add_marker(skip)


@pytest.fixture
def xdg(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    """把 XDG 目录指到临时路径，避免测试碰到真实的配置、缓存和状态目录。"""
    for var, sub in (
        ("XDG_CONFIG_HOME", "config"),
        ("XDG_CACHE_HOME", "cache"),
        ("XDG_STATE_HOME", "state"),
    ):
        path = tmp_path / sub
        path.mkdir()
        monkeypatch.setenv(var, str(path))
    return tmp_path


@pytest.fixture
def make_files(tmp_path: Path):
    """按 {相对路径: (大小, mtime_ns)} 在临时目录里建文件，返回根目录。

    值为 int 时只指定大小，mtime 取固定值；值为 None 时建空文件。
    """
    fixed_mtime_ns = 1_700_000_000 * 1_000_000_000

    def _make(spec: dict[str, tuple[int, int] | int | None], root: Path | None = None) -> Path:
        base = root or tmp_path / "tree"
        for rel, value in spec.items():
            path = base / rel
            path.parent.mkdir(parents=True, exist_ok=True)
            size, mtime_ns = fixed_mtime_ns, fixed_mtime_ns
            if isinstance(value, tuple):
                size, mtime_ns = value
            elif isinstance(value, int):
                size = value
            path.write_bytes(b"\0" * size)
            os.utime(path, ns=(mtime_ns, mtime_ns))
        return base

    return _make

