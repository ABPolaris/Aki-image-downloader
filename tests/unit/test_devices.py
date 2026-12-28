"""源设备枚举与热插拔（core/devices.py）的单元测试。

真实 udisks2 相关的测试只用构造数据；另有一个可在 udisks2 可用时跑的冒烟测试。
"""

from __future__ import annotations

import os
import time
from pathlib import Path

import pytest

gi = pytest.importorskip("gi")
gi.require_version("GLib", "2.0")
from gi.repository import GLib  # noqa: E402

from aki_image_downloader.core import devices, mounts  # noqa: E402
from aki_image_downloader.core.devices import (  # noqa: E402
    DeviceMonitor,
    _BlockInfo,
    _blocks_from_managed_objects,
    _clean_uuid,
    _decode_ay,
    _decode_nul_terminated,
    _sources_from_blocks,
    has_unmounted_removable,
    list_sources,
    volume_identity,
)
from aki_image_downloader.core.models import SourceDevice  # noqa: E402


def _ay(text: str) -> list[int]:
    return list(text.encode("utf-8") + b"\0")


def _block(
    device: str,
    mount_points: tuple[str, ...] = (),
    *,
    removable: bool = True,
    uuid: str | None = "1111-2222",
    label: str = "CARD",
    fs_type: str = "exfat",
    size: int = 123456,
    has_filesystem: bool = True,
) -> _BlockInfo:
    return _BlockInfo(
        device=device,
        mount_points=mount_points,
        fs_type=fs_type,
        label=label,
        uuid=uuid,
        size=size,
        has_filesystem=has_filesystem,
        removable=removable,
    )


def _statfs_free(path: Path) -> int:
    info = os.statvfs(path)
    return int(info.f_bavail * info.f_frsize)


# ---------------------------------------------------------------- 字节与 UUID 解码


def test_decode_ay_accepts_bytes_list_and_memoryview() -> None:
    assert _decode_ay(b"abc\0") == b"abc\0"
    assert _decode_ay(bytearray(b"xyz")) == b"xyz"
    assert _decode_ay(memoryview(b"m")) == b"m"
    assert _decode_ay([104, 105, 0]) == b"hi\0"
    assert _decode_ay(None) == b""
    assert _decode_ay("not bytes") == b""


def test_decode_nul_terminated_preserves_invalid_utf8() -> None:
    raw = b"/media/bad\xffcard\0ignored"
    decoded = _decode_nul_terminated(list(raw))
    assert decoded == os.fsdecode(b"/media/bad\xffcard")
    assert _decode_nul_terminated(_ay("/media/card")) == "/media/card"


def test_clean_uuid() -> None:
    assert _clean_uuid("1111-2222") == "1111-2222"
    assert _clean_uuid("") is None
    assert _clean_uuid("   ") is None
    assert _clean_uuid("0000-0000") is None
    assert _clean_uuid("00000000-0000-0000-0000-000000000000") is None
    assert _clean_uuid(None) is None
    assert _clean_uuid(123) is None


# ---------------------------------------------------------------- 从 D-Bus 数据提取块设备


def _managed_objects(drive_flags: dict[str, bool]) -> dict[str, dict[str, dict[str, object]]]:
    drive_path = "/org/freedesktop/UDisks2/drives/CARD_READER"
    return {
        "/org/freedesktop/UDisks2/block_devices/sdb1": {
            "org.freedesktop.UDisks2.Block": {
                "Device": _ay("/dev/sdb1"),
                "Drive": drive_path,
                "IdUUID": "1234-ABCD",
                "IdLabel": "CARD",
                "IdType": "exfat",
                "IdUsage": "filesystem",
                "Size": 64 << 30,
            },
            "org.freedesktop.UDisks2.Filesystem": {
                "MountPoints": [_ay("/media/card"), _ay("/media/alias")],
                "Size": 64 << 30,
            },
        },
        drive_path: {"org.freedesktop.UDisks2.Drive": dict(drive_flags)},
    }


@pytest.mark.parametrize("flag", ["Removable", "MediaRemovable", "Ejectable"])
def test_blocks_from_managed_objects_reads_removable_flags(flag: str) -> None:
    objects = _managed_objects({flag: True, "MediaAvailable": True})

    blocks = _blocks_from_managed_objects(objects)

    assert len(blocks) == 1
    block = blocks[0]
    assert block.device == "/dev/sdb1"
    assert block.mount_points == ("/media/card", "/media/alias")
    assert block.fs_type == "exfat"
    assert block.label == "CARD"
    assert block.uuid == "1234-ABCD"
    assert block.size == 64 << 30
    assert block.removable is True
    assert block.has_filesystem is True


def test_blocks_from_managed_objects_without_drive_is_not_removable() -> None:
    objects = _managed_objects({"Removable": False, "MediaRemovable": False, "Ejectable": False})
    objects["/org/freedesktop/UDisks2/block_devices/sdb1"][
        "org.freedesktop.UDisks2.Block"
    ]["Drive"] = "/org/freedesktop/UDisks2/drives/UNKNOWN"

    blocks = _blocks_from_managed_objects(objects)

    assert blocks[0].removable is False


def test_blocks_from_managed_objects_zero_uuid_missing_label_and_fs_size_fallback() -> None:
    objects = {
        "/org/freedesktop/UDisks2/block_devices/sdc": {
            "org.freedesktop.UDisks2.Block": {
                "Device": _ay("/dev/sdc"),
                "PreferredDevice": _ay("/dev/sdc"),
                "IdUUID": "0000-0000",
                "Size": 0,
                "IdType": "",
            },
            "org.freedesktop.UDisks2.Filesystem": {
                "MountPoints": [],
                "Size": 4096,
            },
        },
        # 只有块设备、没有文件系统接口的盘（比如未分区的裸盘）
        "/org/freedesktop/UDisks2/block_devices/sdd": {
            "org.freedesktop.UDisks2.Block": {
                "Device": _ay("/dev/sdd"),
                "IdUsage": "",
                "Size": 100,
            },
        },
    }

    blocks = {block.device: block for block in _blocks_from_managed_objects(objects)}

    assert blocks["/dev/sdc"].uuid is None
    assert blocks["/dev/sdc"].label == ""
    assert blocks["/dev/sdc"].fs_type == ""
    assert blocks["/dev/sdc"].size == 4096
    assert blocks["/dev/sdc"].has_filesystem is True
    assert blocks["/dev/sdd"].has_filesystem is False
    assert blocks["/dev/sdd"].mount_points == ()


def test_blocks_from_managed_objects_decodes_preferred_device_and_mount_padding() -> None:
    objects = {
        "/org/freedesktop/UDisks2/block_devices/sde": {
            "org.freedesktop.UDisks2.Block": {
                "PreferredDevice": _ay("/dev/mapper/crypt"),
                "IdUsage": "filesystem",
                "IdType": "ext4",
                "Size": 10,
            },
            "org.freedesktop.UDisks2.Filesystem": {
                "MountPoints": [list(b"/mnt/with space\0extra")],
            },
        }
    }

    blocks = _blocks_from_managed_objects(objects)

    assert blocks[0].device == "/dev/mapper/crypt"
    assert blocks[0].mount_points == ("/mnt/with space",)


# ---------------------------------------------------------------- list_sources


def test_list_sources_filters_and_builds_entries(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    first_mount = tmp_path / "card1"
    second_mount = tmp_path / "card2"
    internal_mount = tmp_path / "internal"
    missing = tmp_path / "missing"
    for path in (first_mount, second_mount, internal_mount):
        path.mkdir()

    blocks = [
        _block(
            "/dev/sdb1",
            (str(missing), str(first_mount)),
            removable=True,
            uuid="1111-2222",
            label="CARD",
            size=1000,
        ),
        # 内置分区：默认不出现
        _block(
            "/dev/sda1",
            (str(internal_mount),),
            removable=False,
            uuid="9999-8888",
            label="SYSTEM",
            fs_type="ext4",
            size=2000,
        ),
        # 可移动但挂载点都不存在：跳过
        _block("/dev/sdc1", (str(missing),), removable=True, uuid="3333-4444"),
        # 与第一项跨会话身份相同：仍是独立的一项
        _block(
            "/dev/sdd1",
            (str(second_mount),),
            removable=True,
            uuid="1111-2222",
            label="CARD",
            size=1000,
        ),
        # 没有可用的 UUID
        _block("/dev/sde1", (str(tmp_path),), removable=True, uuid="0000-0000"),
    ]
    monkeypatch.setattr(devices, "_read_udisks_blocks", lambda: blocks)

    sources = list_sources()

    by_device = {source.block_device: source for source in sources}
    assert set(by_device) == {"/dev/sdb1", "/dev/sdd1", "/dev/sde1"}
    assert len(sources) == 3
    # 两张同身份的卡是两项
    assert by_device["/dev/sdb1"].identity_key() == by_device["/dev/sdd1"].identity_key()

    first = by_device["/dev/sdb1"]
    assert isinstance(first, SourceDevice)
    assert first.mount_point == first_mount
    assert first.mount_points == (missing, first_mount)
    assert first.label == "CARD"
    assert first.fs_type == "exfat"
    assert first.uuid == "1111-2222"
    assert first.total_bytes == 1000
    assert first.free_bytes == _statfs_free(first_mount)
    assert first.removable is True

    assert by_device["/dev/sde1"].uuid is None


def test_list_sources_include_internal(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    mount = tmp_path / "internal"
    mount.mkdir()
    blocks = [
        _block(
            "/dev/sda1",
            (str(mount),),
            removable=False,
            uuid="9999-8888",
            label="SYSTEM",
            fs_type="ext4",
            size=2000,
        )
    ]
    monkeypatch.setattr(devices, "_read_udisks_blocks", lambda: blocks)

    assert list_sources() == []
    sources = list_sources(include_internal=True)

    assert len(sources) == 1
    assert sources[0].block_device == "/dev/sda1"
    assert sources[0].removable is False


def test_list_sources_exclude_block_device_normalizes_realpath(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    mount = tmp_path / "card"
    mount.mkdir()
    real_device = tmp_path / "dev" / "sdb1"
    real_device.parent.mkdir()
    real_device.write_bytes(b"")
    alias = tmp_path / "by-id" / "card-part1"
    alias.parent.mkdir()
    alias.symlink_to(real_device)

    blocks = [_block(str(alias), (str(mount),))]
    monkeypatch.setattr(devices, "_read_udisks_blocks", lambda: blocks)

    sources = list_sources(exclude_block_device=str(real_device))
    assert sources == []

    # 用别名或带 .. 的路径传进来也一样。
    sources = list_sources(exclude_block_device=str(alias))
    assert sources == []
    sources = list_sources(
        exclude_block_device=str(tmp_path / "dev" / ".." / "dev" / "sdb1")
    )
    assert sources == []

    sources = list_sources()
    assert len(sources) == 1
    assert sources[0].block_device == os.path.realpath(real_device)


def test_list_sources_returns_empty_when_udisks_unavailable(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(devices, "_read_udisks_blocks", lambda: None)

    assert list_sources() == []
    assert list_sources(include_internal=True) == []
    assert has_unmounted_removable() is False


def test_read_udisks_blocks_returns_none_without_bus(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(devices, "_system_bus", lambda: None)

    assert devices._read_udisks_blocks() is None


# ---------------------------------------------------------------- 未挂载的可移动设备


def test_has_unmounted_removable(monkeypatch: pytest.MonkeyPatch) -> None:
    def check(blocks: list[_BlockInfo]) -> bool:
        monkeypatch.setattr(devices, "_read_udisks_blocks", lambda: blocks)
        return has_unmounted_removable()

    assert check([_block("/dev/sdb1", (), removable=True, has_filesystem=True)]) is True
    assert check([_block("/dev/sdb1", ("/media/card",), removable=True)]) is False
    assert check([_block("/dev/sda1", (), removable=False)]) is False
    # 可移动盘已插入但还没有文件系统（例如空读卡器）
    assert check([_block("/dev/sdb", (), removable=True, has_filesystem=False)]) is False
    # 有文件系统、挂载点列表非空但目录不在当前环境：udisks2 认为已挂载，不算未挂载
    assert check([_block("/dev/sdb1", ("/no/such/dir",), removable=True)]) is False


# ---------------------------------------------------------------- 目标卷标识


def _mount_entry(
    mount_point: Path,
    *,
    source: str = "/dev/fake",
    fs_type: str = "exfat",
    uuid: str | None = "MNT-UUID",
    label: str = "MNT-LABEL",
) -> mounts.MountEntry:
    return mounts.MountEntry(
        mount_point=mount_point,
        source=source,
        fs_type=fs_type,
        uuid=uuid,
        label=label,
    )


def test_volume_identity_prefers_udisks(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    entry = _mount_entry(tmp_path)
    monkeypatch.setattr(devices.mounts, "find_mount", lambda path: entry)
    monkeypatch.setattr(
        devices,
        "_read_udisks_blocks",
        lambda: [
            _block(
                "/dev/fake",
                (str(tmp_path),),
                uuid="UDISKS-UUID",
                label="UDISKS-LABEL",
            )
        ],
    )

    identity = volume_identity(tmp_path / "target")

    assert identity is not None
    assert identity.mount_point == str(tmp_path)
    assert identity.fs_type == "exfat"
    assert identity.uuid == "UDISKS-UUID"
    assert identity.label == "UDISKS-LABEL"
    assert identity.total_bytes is None


def test_volume_identity_matches_udisks_by_mount_point(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    entry = _mount_entry(tmp_path, source="none", uuid="MNT-UUID", label="MNT-LABEL")
    monkeypatch.setattr(devices.mounts, "find_mount", lambda path: entry)
    monkeypatch.setattr(
        devices,
        "_read_udisks_blocks",
        lambda: [
            _block(
                "/dev/other",
                (str(tmp_path),),
                uuid="UDISKS-UUID",
                label="UDISKS-LABEL",
            )
        ],
    )

    identity = volume_identity(tmp_path)

    assert identity is not None
    assert identity.uuid == "UDISKS-UUID"
    assert identity.label == "UDISKS-LABEL"


def test_volume_identity_prefers_udisks_fs_type(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    entry = _mount_entry(tmp_path, fs_type="fuseblk")
    monkeypatch.setattr(devices.mounts, "find_mount", lambda path: entry)

    monkeypatch.setattr(
        devices,
        "_read_udisks_blocks",
        lambda: [
            _block(
                "/dev/fake",
                (str(tmp_path),),
                fs_type="ntfs",
            )
        ],
    )
    identity = volume_identity(tmp_path)
    assert identity is not None
    assert identity.fs_type == "ntfs"

    # udisks2 没给出类型时退回 mounts 的结果
    monkeypatch.setattr(
        devices,
        "_read_udisks_blocks",
        lambda: [
            _block(
                "/dev/fake",
                (str(tmp_path),),
                fs_type="",
            )
        ],
    )
    identity = volume_identity(tmp_path)
    assert identity is not None
    assert identity.fs_type == "fuseblk"

    # udisks2 不可用时同样退回 mounts 的结果
    monkeypatch.setattr(devices, "_read_udisks_blocks", lambda: None)
    identity = volume_identity(tmp_path)
    assert identity is not None
    assert identity.fs_type == "fuseblk"


def test_volume_identity_falls_back_to_mounts(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    entry = _mount_entry(tmp_path, uuid="MNT-UUID", label="MNT-LABEL")
    monkeypatch.setattr(devices.mounts, "find_mount", lambda path: entry)
    monkeypatch.setattr(
        devices,
        "_read_udisks_blocks",
        lambda: [
            _block(
                "/dev/fake",
                (str(tmp_path),),
                uuid=None,
                label="",
            )
        ],
    )

    identity = volume_identity(tmp_path)

    assert identity is not None
    assert identity.uuid == "MNT-UUID"
    assert identity.label == "MNT-LABEL"
    assert identity.total_bytes is None


def test_volume_identity_without_udisks_uses_mounts(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    entry = _mount_entry(tmp_path, uuid="MNT-UUID", label="MNT-LABEL")
    monkeypatch.setattr(devices.mounts, "find_mount", lambda path: entry)
    monkeypatch.setattr(devices, "_read_udisks_blocks", lambda: None)

    identity = volume_identity(tmp_path)

    assert identity is not None
    assert identity.uuid == "MNT-UUID"
    assert identity.label == "MNT-LABEL"


def test_volume_identity_without_uuid_records_total_bytes(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    entry = _mount_entry(tmp_path, uuid=None, label="MNT-LABEL")
    monkeypatch.setattr(devices.mounts, "find_mount", lambda path: entry)
    monkeypatch.setattr(
        devices,
        "_read_udisks_blocks",
        lambda: [
            _block(
                "/dev/other",
                (str(tmp_path),),
                uuid=None,
                label="UDISKS-LABEL",
            )
        ],
    )

    identity = volume_identity(tmp_path / "not" / "created" / "yet")

    assert identity is not None
    assert identity.uuid is None
    # 卷标优先取 udisks2
    assert identity.label == "UDISKS-LABEL"
    info = os.statvfs(tmp_path)
    assert identity.total_bytes == int(info.f_blocks * info.f_frsize)


def test_volume_identity_returns_none_without_mount(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(devices.mounts, "find_mount", lambda path: None)
    monkeypatch.setattr(devices, "_read_udisks_blocks", lambda: [])

    assert volume_identity(tmp_path) is None


# ---------------------------------------------------------------- DeviceMonitor


class _FakeBus:
    def __init__(self) -> None:
        self.subscriptions: dict[int, tuple[object, ...]] = {}
        self._next_id = 1

    def signal_subscribe(
        self,
        sender: str,
        interface_name: str,
        member: str,
        object_path: str | None,
        arg0: str | None,
        flags: object,
        callback: object,
    ) -> int:
        subscription_id = self._next_id
        self._next_id += 1
        self.subscriptions[subscription_id] = (
            sender,
            interface_name,
            member,
            object_path,
            arg0,
            flags,
            callback,
        )
        return subscription_id

    def signal_unsubscribe(self, subscription_id: int) -> None:
        self.subscriptions.pop(subscription_id, None)


def _wait_until(predicate: object, timeout: float = 2.0) -> bool:
    context = GLib.MainContext.default()
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        while context.pending():
            context.iteration(False)
        if predicate():  # type: ignore[operator]
            return True
        time.sleep(0.005)
    while context.pending():
        context.iteration(False)
    return bool(predicate())  # type: ignore[operator]


def _pump(seconds: float) -> None:
    context = GLib.MainContext.default()
    deadline = time.monotonic() + seconds
    while time.monotonic() < deadline:
        while context.pending():
            context.iteration(False)
        time.sleep(0.005)


def _callback(fake: _FakeBus, member: str) -> object:
    for subscription in fake.subscriptions.values():
        if subscription[2] == member:
            return subscription[6]
    raise AssertionError(f"没有订阅 {member}")


def _interfaces_added(interfaces: dict[str, dict[str, object]]) -> GLib.Variant:
    return GLib.Variant("(oa{sa{sv}})", ("/x", interfaces))


def _interfaces_removed(interfaces: list[str]) -> GLib.Variant:
    return GLib.Variant("(oas)", ("/x", interfaces))


def _properties_changed(
    interface: str, changed: dict[str, GLib.Variant]
) -> GLib.Variant:
    return GLib.Variant("(sa{sv}as)", (interface, changed, []))


def _started_monitor(
    monkeypatch: pytest.MonkeyPatch,
) -> tuple[DeviceMonitor, _FakeBus, list[int]]:
    fake = _FakeBus()
    monkeypatch.setattr(devices, "_system_bus", lambda: fake)
    monkeypatch.setattr(devices, "_CHANGE_DEBOUNCE_MS", 20)
    calls: list[int] = []
    monitor = DeviceMonitor(lambda: calls.append(1))
    monitor.start()
    return monitor, fake, calls


def test_monitor_subscribes_and_debounces(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monitor, fake, calls = _started_monitor(monkeypatch)
    assert len(fake.subscriptions) == 3
    members = {subscription[2] for subscription in fake.subscriptions.values()}
    assert members == {"InterfacesAdded", "InterfacesRemoved", "PropertiesChanged"}

    added = _callback(fake, "InterfacesAdded")
    removed = _callback(fake, "InterfacesRemoved")
    changed = _callback(fake, "PropertiesChanged")
    filesystem = "org.freedesktop.UDisks2.Filesystem"

    added(  # type: ignore[operator]
        None, "org.freedesktop.UDisks2", "/x", "org.freedesktop.DBus.ObjectManager",
        "InterfacesAdded", _interfaces_added({filesystem: {}}),
    )
    removed(  # type: ignore[operator]
        None, "org.freedesktop.UDisks2", "/x", "org.freedesktop.DBus.ObjectManager",
        "InterfacesRemoved", _interfaces_removed([filesystem]),
    )
    changed(  # type: ignore[operator]
        None, "org.freedesktop.UDisks2", "/x", "org.freedesktop.DBus.Properties",
        "PropertiesChanged",
        _properties_changed(filesystem, {"MountPoints": GLib.Variant("aay", [])}),
    )

    # 信号到达时不会同步回调，而是在主循环里合并后回调一次。
    assert calls == []
    assert _wait_until(lambda: len(calls) == 1)
    _pump(0.08)
    assert calls == [1]

    # 无关的事件不触发回调。
    added(  # type: ignore[operator]
        None, "org.freedesktop.UDisks2", "/x", "org.freedesktop.DBus.ObjectManager",
        "InterfacesAdded", _interfaces_added({"org.freedesktop.UDisks2.Block": {}}),
    )
    changed(  # type: ignore[operator]
        None, "org.freedesktop.UDisks2", "/x", "org.freedesktop.DBus.Properties",
        "PropertiesChanged",
        _properties_changed("org.freedesktop.UDisks2.Block", {"Size": GLib.Variant("t", 1)}),
    )
    changed(  # type: ignore[operator]
        None, "org.freedesktop.UDisks2", "/x", "org.freedesktop.DBus.Properties",
        "PropertiesChanged",
        _properties_changed(filesystem, {"Size": GLib.Variant("t", 1)}),
    )
    _pump(0.08)
    assert calls == [1]

    # 之后再有变化会再次回调。
    added(  # type: ignore[operator]
        None, "org.freedesktop.UDisks2", "/x", "org.freedesktop.DBus.ObjectManager",
        "InterfacesAdded", _interfaces_added({filesystem: {}}),
    )
    assert _wait_until(lambda: len(calls) == 2)
    monitor.stop()
    assert fake.subscriptions == {}


def test_monitor_stop_after_event_prevents_callback(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monitor, fake, calls = _started_monitor(monkeypatch)
    added = _callback(fake, "InterfacesAdded")
    filesystem = "org.freedesktop.UDisks2.Filesystem"
    added(  # type: ignore[operator]
        None, "org.freedesktop.UDisks2", "/x", "org.freedesktop.DBus.ObjectManager",
        "InterfacesAdded", _interfaces_added({filesystem: {}}),
    )

    monitor.stop()
    _pump(0.1)

    assert calls == []
    # stop 之后即使再收到信号也不再回调。
    added(  # type: ignore[operator]
        None, "org.freedesktop.UDisks2", "/x", "org.freedesktop.DBus.ObjectManager",
        "InterfacesAdded", _interfaces_added({filesystem: {}}),
    )
    _pump(0.1)
    assert calls == []


def test_monitor_start_twice_is_idempotent(monkeypatch: pytest.MonkeyPatch) -> None:
    monitor, fake, _calls = _started_monitor(monkeypatch)
    monitor.start()
    assert len(fake.subscriptions) == 3
    monitor.stop()
    monitor.stop()


def test_monitor_without_bus_does_nothing(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(devices, "_system_bus", lambda: None)
    calls: list[int] = []
    monitor = DeviceMonitor(lambda: calls.append(1))
    monitor.start()
    monitor.stop()
    assert calls == []


# ---------------------------------------------------------------- 真实系统总线冒烟


def test_real_udisks_smoke() -> None:
    if devices._read_udisks_blocks() is None:
        pytest.skip("udisks2 / 系统 D-Bus 不可用")
    sources = list_sources(include_internal=True)
    assert isinstance(sources, list)
    for source in sources:
        assert isinstance(source, SourceDevice)
        assert isinstance(source.mount_point, Path)
        assert isinstance(source.removable, bool)
    assert isinstance(has_unmounted_removable(), bool)


def test_real_monitor_start_stop_smoke() -> None:
    if devices._system_bus() is None:
        pytest.skip("系统 D-Bus 不可用")
    monitor = DeviceMonitor(lambda: None)
    monitor.start()
    monitor.stop()
