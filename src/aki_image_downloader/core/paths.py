"""XDG 目录（4.1、4.8、4.9、5）。

每次调用都重新读环境变量，测试里改 XDG_* 即可把目录指到临时路径。
未设置或不是绝对路径时用默认值：~/.config、~/.cache、~/.local/state。
"""

from __future__ import annotations

import os
from pathlib import Path

APP_DIR = "aki-image-downloader"


def _xdg(var: str, default: str) -> Path:
    value = os.environ.get(var, "")
    if value and os.path.isabs(value):
        return Path(value)
    return Path.home() / default


def config_dir() -> Path:
    """设置：$XDG_CONFIG_HOME/aki-image-downloader"""
    return _xdg("XDG_CONFIG_HOME", ".config") / APP_DIR


def cache_dir() -> Path:
    """缓存：$XDG_CACHE_HOME/aki-image-downloader"""
    return _xdg("XDG_CACHE_HOME", ".cache") / APP_DIR


def state_dir() -> Path:
    """状态：$XDG_STATE_HOME/aki-image-downloader"""
    return _xdg("XDG_STATE_HOME", ".local/state") / APP_DIR


def settings_path() -> Path:
    return config_dir() / "settings.json"


def scan_cache_dir() -> Path:
    return cache_dir() / "scan"


def thumbnail_cache_dir() -> Path:
    return cache_dir() / "thumbnails"


def imports_log_path() -> Path:
    return state_dir() / "imports.jsonl"


def reports_dir() -> Path:
    return state_dir() / "reports"


def inflight_dir() -> Path:
    return state_dir() / "inflight"

