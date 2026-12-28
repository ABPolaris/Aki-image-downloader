"""设置的保存（5）。

除时间页外都保存；时间页（TimeOffsetSetting）和扫描范围的兜底选择不保存，由调用方持有。
文件：$XDG_CONFIG_HOME/aki-image-downloader/settings.json（paths.settings_path）。
"""

from __future__ import annotations

from collections.abc import Callable
from dataclasses import dataclass, field
from pathlib import Path

from .models import SubfolderSetting, Theme, VolumeIdentity

DEFAULT_THUMBNAIL_CACHE_LIMIT = 1 << 30  # 1 GB
THUMBNAIL_CACHE_LIMITS = (256 << 20, 1 << 30, 2 << 30, 5 << 30, 10 << 30)


@dataclass
class Settings:
    """持久化的设置。字段名就是变更通知里的键名。"""

    show_thumbnails: bool = True
    thumbnail_threads: int | None = None  # None 表示自动（CPU 核心数）
    import_sidecars: bool = False
    thumbnail_cache_limit_bytes: int = DEFAULT_THUMBNAIL_CACHE_LIMIT
    theme: Theme = Theme.SYSTEM
    include_internal_devices: bool = False
    hash_verify: bool = False
    subfolder: SubfolderSetting = field(default_factory=SubfolderSetting)
    last_target_dir: str | None = None
    last_target_volume: VolumeIdentity | None = None
    window_width: int = 1100
    window_height: int = 760


class SettingsStore:
    """读取、保存并广播设置变更。修改一律通过 set()，改完立即保存并通知。"""

    def __init__(self, path: Path | None = None) -> None:
        raise NotImplementedError

    @property
    def settings(self) -> Settings:
        """当前设置。直接改这个对象不会保存，请用 set()。"""
        raise NotImplementedError

    def load(self) -> Settings:
        """读文件；文件不存在或损坏时用默认值，不抛异常。"""
        raise NotImplementedError

    def save(self) -> None:
        raise NotImplementedError

    def set(self, name: str, value: object) -> None:
        """改一项设置，保存，并通知监听者（参数是字段名）。"""
        raise NotImplementedError

    def connect(self, callback: Callable[[str], None]) -> None:
        """注册变更监听：callback(字段名)。"""
        raise NotImplementedError

