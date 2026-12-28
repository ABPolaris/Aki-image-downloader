"""验收 8、18：来源设备列表（目标分区不出现；同 UUID 两张卡是两项）。"""

from __future__ import annotations

import os
from pathlib import Path
from types import SimpleNamespace

import pytest

from aki_image_downloader.core import devices


def _block(
    device: str,
    mount_point: Path,
    *,
    removable: bool,
    label: str = "CARD",
    fs_type: str = "exfat",
    uuid: str | None = "11111111-2222-3333-4444-555555555555",
    size: int = 64 << 30,
):
    # 模拟 devices._read_udisks_blocks 的普通数据输出，不访问 D-Bus
    return SimpleNamespace(
        device=device,
        drive=None,
        mount_points=(os.fspath(mount_point),),
        fs_type=fs_type,
        label=label,
        uuid=uuid,
        size=size,
        id_usage="filesystem",
        has_filesystem=True,
        removable=removable,
    )


def test_target_partition_is_never_a_source_even_with_internal_devices(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """验收 8：打开“识别内置存储设备”后，目标所在分区仍不出现在来源列表里。"""
    target_mount = tmp_path / "target"
    card_mount = tmp_path / "card"
    target_mount.mkdir()
    card_mount.mkdir()
    target_device = "/dev/accept-target"
    card_device = "/dev/accept-card"
    blocks = [
        _block(
            target_device,
            target_mount,
            removable=False,
            label="SYSTEM",
            fs_type="ext4",
            uuid="root-uuid",
        ),
        _block(card_device, card_mount, removable=True),
    ]
    monkeypatch.setattr(devices, "_read_udisks_blocks", lambda: blocks)

    # 不排除时目标分区本来会在内置设备里出现（证明排除参数确实生效）
    without_exclude = devices.list_sources(include_internal=True)
    assert os.path.realpath(target_device) in {
        source.block_device for source in without_exclude
    }

    sources = devices.list_sources(
        include_internal=True, exclude_block_device=target_device
    )
    assert [source.block_device for source in sources] == [
        os.path.realpath(card_device)
    ]
    assert all(
        source.block_device != os.path.realpath(target_device) for source in sources
    )


def test_two_cards_with_same_uuid_are_two_source_items(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """验收 18：两张 UUID 相同的卡同时在线时，来源列表里是两项（会话内按块设备区分）。"""
    mount_a = tmp_path / "card_a"
    mount_b = tmp_path / "card_b"
    mount_a.mkdir()
    mount_b.mkdir()
    device_a = "/dev/accept-a"
    device_b = "/dev/accept-b"
    shared = dict(
        removable=True,
        label="CARD",
        fs_type="exfat",
        uuid="SAME-UUID",
        size=64 << 30,
    )
    blocks = [
        _block(device_a, mount_a, **shared),
        _block(device_b, mount_b, **shared),
    ]
    monkeypatch.setattr(devices, "_read_udisks_blocks", lambda: blocks)

    sources = devices.list_sources(include_internal=False)

    assert len(sources) == 2
    assert {source.block_device for source in sources} == {
        os.path.realpath(device_a),
        os.path.realpath(device_b),
    }
    assert len({source.identity_key() for source in sources}) == 1
