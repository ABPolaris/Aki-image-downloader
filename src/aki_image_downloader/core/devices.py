"""源设备：udisks2 已挂载的文件系统与热插拔（4.1）。

程序不负责挂载，也不列出未挂载设备。

D-Bus 访问集中在这一层：`_read_udisks_blocks` 把 udisks2 的 GetManagedObjects 结果转成普通的
`_BlockInfo` 列表，`_sources_from_blocks` 再根据这些普通数据构造 `SourceDevice`。
这样测试可以不依赖真实硬件或系统总线。
"""

from __future__ import annotations

import logging
import os
from collections.abc import Callable, Iterable, Mapping
from dataclasses import dataclass
from pathlib import Path
from typing import Any

from . import mounts
from .models import SourceDevice, VolumeIdentity

logger = logging.getLogger(__name__)

UDISKS_BUS_NAME = "org.freedesktop.UDisks2"
UDISKS_OBJECT_PATH = "/org/freedesktop/UDisks2"

_BLOCK_IFACE = "org.freedesktop.UDisks2.Block"
_FILESYSTEM_IFACE = "org.freedesktop.UDisks2.Filesystem"
_DRIVE_IFACE = "org.freedesktop.UDisks2.Drive"
_OBJECT_MANAGER_IFACE = "org.freedesktop.DBus.ObjectManager"
_PROPERTIES_IFACE = "org.freedesktop.DBus.Properties"

# 主循环里合并短时间内的多次设备事件的等待时间
_CHANGE_DEBOUNCE_MS = 150
# 同步 D-Bus 调用的超时，避免 udisks2 卡住时拖住界面
_BUS_TIMEOUT_MS = 1000

_gio_cache: tuple[Any, Any] | None = None


def _load_gio() -> tuple[Any, Any]:
    """延迟导入 Gio / GLib；core 的其他模块导入时不依赖 GI。"""
    global _gio_cache
    if _gio_cache is None:
        import gi

        gi.require_version("Gio", "2.0")
        from gi.repository import Gio, GLib

        _gio_cache = (Gio, GLib)
    return _gio_cache


def _system_bus() -> Any | None:
    """系统总线连接；不可用时返回 None（不抛异常）。"""
    try:
        gio, _glib = _load_gio()
        return gio.bus_get_sync(gio.BusType.SYSTEM, None)
    except Exception:
        logger.debug("连接系统 D-Bus 失败", exc_info=True)
        return None


@dataclass(frozen=True, slots=True)
class _BlockInfo:
    """从一个 udisks2 块设备对象里挑出来的普通数据。"""

    device: str  # 如 /dev/sdb1
    drive: str | None = None  # 所属磁盘的对象路径
    mount_points: tuple[str, ...] = ()
    fs_type: str = ""
    label: str = ""
    uuid: str | None = None
    size: int = 0
    id_usage: str = ""
    has_filesystem: bool = False
    removable: bool = False


def _decode_ay(value: object) -> bytes:
    """把 D-Bus 的 ay（字节数组）解成 bytes。

    Gio 的 unpack 在不同版本里可能给 bytes、bytearray 或 int 列表，这里都接受。
    """
    if isinstance(value, (bytes, bytearray, memoryview)):
        return bytes(value)
    if isinstance(value, (list, tuple)):
        try:
            return bytes(int(item) & 0xFF for item in value)
        except (TypeError, ValueError):
            return b""
    return b""


def _decode_nul_terminated(value: object) -> str:
    """把以 NUL 结尾的 ay 路径解成 str（非法 UTF-8 用 surrogateescape 保留）。"""
    raw = _decode_ay(value)
    raw = raw.split(b"\0", 1)[0]
    return os.fsdecode(raw)


def _clean_uuid(value: object) -> str | None:
    """UUID 缺失或全 0 时返回 None。"""
    if not isinstance(value, str):
        return None
    uuid = value.strip()
    if not uuid or set(uuid) <= {"0", "-"}:
        return None
    return uuid


def _as_int(value: object) -> int:
    if isinstance(value, bool) or not isinstance(value, int):
        return 0
    return value


def _blocks_from_managed_objects(
    objects: Mapping[str, Mapping[str, Mapping[str, object]]],
) -> list[_BlockInfo]:
    """从 GetManagedObjects 的解包结果里挑出块设备信息（纯数据，便于测试）。"""
    drives: dict[str, Mapping[str, object]] = {}
    for path, interfaces in objects.items():
        drive = interfaces.get(_DRIVE_IFACE)
        if isinstance(drive, Mapping):
            drives[path] = drive

    blocks: list[_BlockInfo] = []
    for _path, interfaces in objects.items():
        block = interfaces.get(_BLOCK_IFACE)
        if not isinstance(block, Mapping):
            continue
        filesystem = interfaces.get(_FILESYSTEM_IFACE)
        device = _decode_nul_terminated(block.get("Device"))
        if not device:
            device = _decode_nul_terminated(block.get("PreferredDevice"))
        if not device:
            continue

        mount_points: tuple[str, ...] = ()
        if isinstance(filesystem, Mapping):
            raw_points = filesystem.get("MountPoints") or []
            if isinstance(raw_points, (list, tuple)):
                points = []
                for item in raw_points:
                    mount_point = _decode_nul_terminated(item)
                    if mount_point:
                        points.append(mount_point)
                mount_points = tuple(points)

        drive_path = block.get("Drive")
        if not isinstance(drive_path, str) or drive_path in ("", "/"):
            drive_path = None
        drive_props = drives.get(drive_path) if drive_path else None
        removable = bool(
            drive_props
            and any(
                bool(drive_props.get(name, False))
                for name in ("Removable", "MediaRemovable", "Ejectable")
            )
        )

        id_usage = block.get("IdUsage")
        if not isinstance(id_usage, str):
            id_usage = ""
        fs_type = block.get("IdType")
        if not isinstance(fs_type, str):
            fs_type = ""
        label = block.get("IdLabel")
        if not isinstance(label, str):
            label = ""
        size = _as_int(block.get("Size"))
        if size <= 0 and isinstance(filesystem, Mapping):
            size = _as_int(filesystem.get("Size"))

        blocks.append(
            _BlockInfo(
                device=device,
                drive=drive_path,
                mount_points=mount_points,
                fs_type=fs_type,
                label=label,
                uuid=_clean_uuid(block.get("IdUUID")),
                size=size,
                id_usage=id_usage,
                has_filesystem=isinstance(filesystem, Mapping) or id_usage == "filesystem",
                removable=removable,
            )
        )
    return blocks


def _read_udisks_blocks() -> list[_BlockInfo] | None:
    """读取 udisks2 管理的块设备；udisks2 不可用时返回 None。"""
    bus = _system_bus()
    if bus is None:
        return None
    try:
        gio, glib = _load_gio()
        reply = bus.call_sync(
            UDISKS_BUS_NAME,
            UDISKS_OBJECT_PATH,
            _OBJECT_MANAGER_IFACE,
            "GetManagedObjects",
            None,
            glib.VariantType.new("(a{oa{sa{sv}}})"),
            gio.DBusCallFlags.NONE,
            _BUS_TIMEOUT_MS,
            None,
        )
        objects = reply.unpack()[0]
        if not isinstance(objects, Mapping):
            return None
        return _blocks_from_managed_objects(objects)
    except Exception:
        logger.debug("读取 udisks2 块设备信息失败", exc_info=True)
        return None


def _free_bytes(mount_point: Path) -> int:
    try:
        stats = os.statvfs(mount_point)
    except OSError:
        return 0
    return int(stats.f_bavail * stats.f_frsize)


def _filesystem_total_bytes(path: Path) -> int | None:
    """path 所在文件系统的总容量；不存在时取最深的已存在祖先目录。"""
    candidate = Path(os.path.abspath(os.fspath(path)))
    while not os.path.isdir(candidate):
        parent = candidate.parent
        if parent == candidate:
            break
        candidate = parent
    try:
        stats = os.statvfs(candidate)
    except OSError:
        return None
    return int(stats.f_blocks * stats.f_frsize)


def _sources_from_blocks(
    blocks: Iterable[_BlockInfo],
    *,
    include_internal: bool = False,
    exclude_block_device: str | None = None,
) -> list[SourceDevice]:
    """用普通块设备数据构造来源列表（不访问 D-Bus）。"""
    exclude = os.path.realpath(exclude_block_device) if exclude_block_device else None
    seen: set[str] = set()
    sources: list[SourceDevice] = []
    for block in blocks:
        if not block.mount_points:
            continue
        if not include_internal and not block.removable:
            continue
        if not block.device:
            continue
        device = os.path.realpath(block.device)
        if device in seen:
            continue
        if exclude is not None and device == exclude:
            continue
        existing = [Path(point) for point in block.mount_points if os.path.isdir(point)]
        if not existing:
            continue
        seen.add(device)
        mount_points = tuple(Path(point) for point in block.mount_points)
        try:
            mount_point = existing[0]
            free_bytes = _free_bytes(mount_point)
        except OSError:
            continue
        sources.append(
            SourceDevice(
                block_device=device,
                mount_point=mount_point,
                label=block.label,
                fs_type=block.fs_type,
                uuid=_clean_uuid(block.uuid),
                total_bytes=block.size,
                free_bytes=free_bytes,
                removable=block.removable,
                mount_points=mount_points,
            )
        )
    return sources


def list_sources(
    *,
    include_internal: bool = False,
    exclude_block_device: str | None = None,
) -> list[SourceDevice]:
    """列出可作为来源的已挂载文件系统。

    - 只处理 udisks2 已挂载的文件系统。
    - 每个分区一项；同一分区挂在多个挂载点只算一个源。
    - include_internal=False 时只列可移动设备；True 时也列内置分区。
    - exclude_block_device 指定的分区（目标所在分区）永远不出现。
    - 两张跨会话身份相同的卡是两项（会话内按块设备区分）。
    """
    blocks = _read_udisks_blocks()
    if blocks is None:
        return []
    return _sources_from_blocks(
        blocks,
        include_internal=include_internal,
        exclude_block_device=exclude_block_device,
    )


def has_unmounted_removable() -> bool:
    """是否有可移动设备已插入但未挂载（3.1 下拉框下方的提示）。"""
    blocks = _read_udisks_blocks()
    if blocks is None:
        return False
    return any(
        block.removable and block.has_filesystem and not block.mount_points
        for block in blocks
    )


def _match_udisks_block(
    entry: mounts.MountEntry, blocks: Iterable[_BlockInfo]
) -> _BlockInfo | None:
    """给挂载表里的一项找对应的 udisks2 块设备（先按设备节点，再按挂载点）。"""
    block_list = list(blocks)
    if entry.source.startswith("/"):
        source_real = os.path.realpath(entry.source)
        for block in block_list:
            if block.device and os.path.realpath(block.device) == source_real:
                return block

    target_mount = os.path.normpath(os.fspath(entry.mount_point))
    try:
        target_real = os.path.realpath(entry.mount_point)
    except OSError:
        target_real = target_mount
    for block in block_list:
        for point in block.mount_points:
            if os.path.normpath(point) == target_mount:
                return block
            try:
                if os.path.realpath(point) == target_real:
                    return block
            except OSError:
                continue
    return None


def volume_identity(path: Path) -> VolumeIdentity | None:
    """path 所在文件系统的标识（4.5），供 target.identify_volume 使用。

    取最深的已存在祖先目录所在的文件系统：挂载点来自 mounts.find_mount；
    文件系统类型、UUID、卷标优先取 udisks2，取不到时用 mounts 的结果（mounts 依赖
    /dev/disk/by-uuid，在没有这些链接的环境里会是 None / 空串，这时必须以 udisks2 为准）。
    文件系统类型用 udisks2 的 IdType 可避免把 ntfs 等报成 fuseblk（naming 依赖它判断
    目标文件系统的命名限制）。
    UUID 缺失或全 0 时 total_bytes 记总容量（os.statvfs），否则为 None。
    path 不在任何文件系统上时返回 None。
    """
    entry = mounts.find_mount(path)
    if entry is None:
        return None
    fs_type = entry.fs_type
    uuid = entry.uuid
    label = entry.label
    blocks = _read_udisks_blocks()
    if blocks:
        block = _match_udisks_block(entry, blocks)
        if block is not None:
            if block.fs_type:
                fs_type = block.fs_type
            udisks_uuid = _clean_uuid(block.uuid)
            if udisks_uuid is not None:
                uuid = udisks_uuid
            if block.label:
                label = block.label
    total_bytes = None
    if uuid is None:
        total_bytes = _filesystem_total_bytes(path)
    return VolumeIdentity(
        mount_point=os.fspath(entry.mount_point),
        fs_type=fs_type,
        uuid=uuid,
        label=label,
        total_bytes=total_bytes,
    )


class DeviceMonitor:
    """设备热插拔监视：挂载、卸载、插入、拔出时在主线程调用 on_changed。

    订阅 udisks2 的 ObjectManager.InterfacesAdded / InterfacesRemoved，以及 Filesystem 接口的
    PropertiesChanged（MountPoints 变化）。短时间内的多次事件合并成一次回调；
    stop() 之后不再回调。
    """

    def __init__(self, on_changed: Callable[[], None]) -> None:
        self._on_changed = on_changed
        self._bus: Any | None = None
        self._subscriptions: list[int] = []
        self._timeout_id: int | None = None
        self._started = False

    def start(self) -> None:
        if self._started:
            return
        bus = _system_bus()
        if bus is None:
            return
        try:
            gio, _glib = _load_gio()
        except Exception:
            logger.debug("加载 Gio 失败", exc_info=True)
            return

        subscriptions: list[int] = []
        try:
            subscriptions.append(
                bus.signal_subscribe(
                    UDISKS_BUS_NAME,
                    _OBJECT_MANAGER_IFACE,
                    "InterfacesAdded",
                    UDISKS_OBJECT_PATH,
                    None,
                    gio.DBusSignalFlags.NONE,
                    self._on_interfaces_added,
                )
            )
            subscriptions.append(
                bus.signal_subscribe(
                    UDISKS_BUS_NAME,
                    _OBJECT_MANAGER_IFACE,
                    "InterfacesRemoved",
                    UDISKS_OBJECT_PATH,
                    None,
                    gio.DBusSignalFlags.NONE,
                    self._on_interfaces_removed,
                )
            )
            subscriptions.append(
                bus.signal_subscribe(
                    UDISKS_BUS_NAME,
                    _PROPERTIES_IFACE,
                    "PropertiesChanged",
                    None,
                    _FILESYSTEM_IFACE,
                    gio.DBusSignalFlags.NONE,
                    self._on_properties_changed,
                )
            )
        except Exception:
            logger.debug("订阅 udisks2 信号失败", exc_info=True)
            for subscription in subscriptions:
                try:
                    bus.signal_unsubscribe(subscription)
                except Exception:
                    pass
            return

        self._bus = bus
        self._subscriptions = subscriptions
        self._started = True

    def stop(self) -> None:
        self._started = False
        if self._timeout_id is not None:
            try:
                _gio, glib = _load_gio()
                glib.source_remove(self._timeout_id)
            except Exception:
                pass
            self._timeout_id = None
        bus = self._bus
        self._bus = None
        if bus is not None:
            for subscription in self._subscriptions:
                try:
                    bus.signal_unsubscribe(subscription)
                except Exception:
                    pass
        self._subscriptions = []

    def _schedule(self) -> None:
        """把一个变更事件排进主循环；等待窗口内的后续事件会重置计时。"""
        if not self._started:
            return
        try:
            _gio, glib = _load_gio()
        except Exception:
            return
        if self._timeout_id is not None:
            try:
                glib.source_remove(self._timeout_id)
            except Exception:
                pass
            self._timeout_id = None
        self._timeout_id = glib.timeout_add(_CHANGE_DEBOUNCE_MS, self._fire)

    def _fire(self) -> bool:
        self._timeout_id = None
        if not self._started:
            return False
        try:
            self._on_changed()
        except Exception:
            logger.exception("设备变更回调出错")
        return False

    def _on_interfaces_added(
        self,
        _connection: object,
        _sender: object,
        _path: object,
        _iface: object,
        _signal: object,
        params: Any,
    ) -> None:
        try:
            _object_path, interfaces = params.unpack()
        except Exception:
            return
        if isinstance(interfaces, Mapping) and _FILESYSTEM_IFACE in interfaces:
            self._schedule()

    def _on_interfaces_removed(
        self,
        _connection: object,
        _sender: object,
        _path: object,
        _iface: object,
        _signal: object,
        params: Any,
    ) -> None:
        try:
            _object_path, interfaces = params.unpack()
        except Exception:
            return
        if isinstance(interfaces, (list, tuple)) and _FILESYSTEM_IFACE in interfaces:
            self._schedule()

    def _on_properties_changed(
        self,
        _connection: object,
        _sender: object,
        _path: object,
        _iface: object,
        _signal: object,
        params: Any,
    ) -> None:
        try:
            interface_name, changed, invalidated = params.unpack()
        except Exception:
            return
        if interface_name != _FILESYSTEM_IFACE:
            return
        if isinstance(changed, Mapping) and "MountPoints" in changed:
            self._schedule()
            return
        if isinstance(invalidated, (list, tuple)) and "MountPoints" in invalidated:
            self._schedule()
