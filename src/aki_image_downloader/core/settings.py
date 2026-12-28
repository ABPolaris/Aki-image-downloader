"""设置的保存（5）。

除时间页外都保存；时间页（TimeOffsetSetting）和扫描范围的兜底选择不保存，由调用方持有。
文件：$XDG_CONFIG_HOME/aki-image-downloader/settings.json（paths.settings_path）。

文件格式是可读的 JSON：枚举存成值字符串，SubfolderSetting 和 VolumeIdentity 存成对象。
加载时逐项校验，缺字段、类型不对、未知键、枚举值不认识或文件损坏都退回默认值，不抛异常。
"""

from __future__ import annotations

import json
import logging
import os
import tempfile
from collections.abc import Callable
from dataclasses import dataclass, field, fields
from enum import Enum
from pathlib import Path
from typing import TypeVar

from . import paths
from .models import DateFormat, SubfolderMode, SubfolderSetting, Theme, VolumeIdentity

DEFAULT_THUMBNAIL_CACHE_LIMIT = 1 << 30  # 1 GB
THUMBNAIL_CACHE_LIMITS = (256 << 20, 1 << 30, 2 << 30, 5 << 30, 10 << 30)

logger = logging.getLogger(__name__)
_E = TypeVar("_E", bound=Enum)
_MISSING = object()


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


_FIELD_NAMES = frozenset(item.name for item in fields(Settings))


def _settings_to_dict(settings: Settings) -> dict[str, object]:
    """Settings -> 可读的 JSON 数据（枚举转成值字符串）。"""
    volume = settings.last_target_volume
    return {
        "show_thumbnails": settings.show_thumbnails,
        "thumbnail_threads": settings.thumbnail_threads,
        "import_sidecars": settings.import_sidecars,
        "thumbnail_cache_limit_bytes": settings.thumbnail_cache_limit_bytes,
        "theme": settings.theme.value,
        "include_internal_devices": settings.include_internal_devices,
        "hash_verify": settings.hash_verify,
        "subfolder": {
            "mode": settings.subfolder.mode.value,
            "fixed_name": settings.subfolder.fixed_name,
            "date_format": settings.subfolder.date_format.value,
        },
        "last_target_dir": settings.last_target_dir,
        "last_target_volume": (
            None
            if volume is None
            else {
                "mount_point": volume.mount_point,
                "fs_type": volume.fs_type,
                "uuid": volume.uuid,
                "label": volume.label,
                "total_bytes": volume.total_bytes,
            }
        ),
        "window_width": settings.window_width,
        "window_height": settings.window_height,
    }


def _read_bool(data: dict[str, object], key: str, default: bool) -> bool:
    value = data.get(key, _MISSING)
    return value if isinstance(value, bool) else default


def _read_int(
    data: dict[str, object],
    key: str,
    default: int | None,
    *,
    minimum: int | None = None,
    allow_none: bool = False,
) -> int | None:
    value = data.get(key, _MISSING)
    if allow_none and value is None:
        return None
    # bool 是 int 的子类，要单独排除，否则 true/false 会被当成 1/0。
    if isinstance(value, bool) or not isinstance(value, int):
        return default
    if minimum is not None and value < minimum:
        return default
    return value


def _read_optional_str(data: dict[str, object], key: str) -> str | None:
    value = data.get(key, _MISSING)
    if isinstance(value, str):
        return value
    return None


def _read_enum(enum_type: type[_E], value: object, default: _E) -> _E:
    if isinstance(value, str):
        try:
            return enum_type(value)
        except ValueError:
            return default
    return default


def _read_subfolder(value: object) -> SubfolderSetting:
    if not isinstance(value, dict):
        return SubfolderSetting()
    mode = _read_enum(SubfolderMode, value.get("mode"), SubfolderMode.NONE)
    fixed_name = value.get("fixed_name")
    if not isinstance(fixed_name, str):
        fixed_name = ""
    date_format = _read_enum(DateFormat, value.get("date_format"), DateFormat.YMD_DASH)
    return SubfolderSetting(mode=mode, fixed_name=fixed_name, date_format=date_format)


def _read_volume(value: object) -> VolumeIdentity | None:
    if not isinstance(value, dict):
        return None
    mount_point = value.get("mount_point")
    fs_type = value.get("fs_type")
    uuid = value.get("uuid")
    label = value.get("label")
    total_bytes = value.get("total_bytes")
    if not isinstance(total_bytes, int) or isinstance(total_bytes, bool) or total_bytes < 0:
        total_bytes = None
    return VolumeIdentity(
        mount_point=mount_point if isinstance(mount_point, str) else "",
        fs_type=fs_type if isinstance(fs_type, str) else "",
        uuid=uuid if isinstance(uuid, str) else None,
        label=label if isinstance(label, str) else "",
        total_bytes=total_bytes,
    )


def _settings_from_dict(data: dict[str, object]) -> Settings:
    defaults = Settings()
    return Settings(
        show_thumbnails=_read_bool(data, "show_thumbnails", defaults.show_thumbnails),
        thumbnail_threads=_read_int(
            data,
            "thumbnail_threads",
            defaults.thumbnail_threads,
            minimum=1,
            allow_none=True,
        ),
        import_sidecars=_read_bool(data, "import_sidecars", defaults.import_sidecars),
        thumbnail_cache_limit_bytes=_read_int(
            data,
            "thumbnail_cache_limit_bytes",
            defaults.thumbnail_cache_limit_bytes,
            minimum=1,
        ),
        theme=_read_enum(Theme, data.get("theme"), defaults.theme),
        include_internal_devices=_read_bool(
            data, "include_internal_devices", defaults.include_internal_devices
        ),
        hash_verify=_read_bool(data, "hash_verify", defaults.hash_verify),
        subfolder=_read_subfolder(data.get("subfolder")),
        last_target_dir=_read_optional_str(data, "last_target_dir"),
        last_target_volume=_read_volume(data.get("last_target_volume")),
        window_width=_read_int(data, "window_width", defaults.window_width, minimum=1),
        window_height=_read_int(data, "window_height", defaults.window_height, minimum=1),
    )


def _read_settings_text(text: str) -> Settings:
    """把 settings.json 的文本解析成 Settings；任何异常内容都退回默认值。"""
    try:
        raw = json.loads(text)
    except (ValueError, TypeError):
        return Settings()
    if not isinstance(raw, dict):
        return Settings()
    try:
        return _settings_from_dict(raw)
    except Exception:  # 理论上不会走到；损坏的文件也不应该让程序起不来
        logger.exception("解析设置文件失败，使用默认值")
        return Settings()


class SettingsStore:
    """读取、保存并广播设置变更。修改一律通过 set()，改完立即保存并通知。"""

    def __init__(self, path: Path | None = None) -> None:
        self._path = Path(path) if path is not None else paths.settings_path()
        self._listeners: list[Callable[[str], None]] = []
        self._settings = Settings()
        self.load()

    @property
    def settings(self) -> Settings:
        """当前设置。直接改这个对象不会保存，请用 set()。"""
        return self._settings

    def load(self) -> Settings:
        """读文件；文件不存在或损坏时用默认值，不抛异常。"""
        try:
            text = self._path.read_text(encoding="utf-8")
        except (OSError, ValueError):
            # 文件不存在、没权限、不是合法 UTF-8 都按损坏处理。
            self._settings = Settings()
            return self._settings
        self._settings = _read_settings_text(text)
        return self._settings

    def save(self) -> None:
        """原子写入：先写同目录下的临时文件，再改名到目标位置。"""
        text = json.dumps(_settings_to_dict(self._settings), ensure_ascii=False, indent=2) + "\n"
        self._path.parent.mkdir(parents=True, exist_ok=True)
        fd, temp_name = tempfile.mkstemp(
            prefix=f".{self._path.name}.",
            suffix=".tmp",
            dir=self._path.parent,
        )
        try:
            with os.fdopen(fd, "w", encoding="utf-8") as handle:
                handle.write(text)
                handle.flush()
                os.fsync(handle.fileno())
            os.replace(temp_name, self._path)
        except BaseException:
            try:
                os.unlink(temp_name)
            except OSError:
                pass
            raise

    def set(self, name: str, value: object) -> None:
        """改一项设置，保存，并通知监听者（参数是字段名）。"""
        if name not in _FIELD_NAMES:
            raise AttributeError(f"Settings 没有字段 {name!r}")
        setattr(self._settings, name, value)
        self.save()
        for callback in list(self._listeners):
            try:
                callback(name)
            except Exception:
                # 一个监听者出错不能影响其他监听者收到通知。
                logger.exception("设置变更监听器出错：%s", name)

    def connect(self, callback: Callable[[str], None]) -> None:
        """注册变更监听：callback(字段名)。"""
        self._listeners.append(callback)
