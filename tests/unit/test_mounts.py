"""挂载表查询（core/mounts.py）的单元测试。

解析部分用构造的 mountinfo 文本；find_mount / block_device_of 用临时目录和 monkeypatch，
不依赖本机真实的挂载表内容。
"""

from __future__ import annotations

from pathlib import Path

import pytest

from aki_image_downloader.core import mounts
from aki_image_downloader.core.mounts import MountEntry


def _line(mount_point: str, fs_type: str, source: str, entry_id: int = 1) -> str:
    """拼一行 mountinfo：左侧 5 个必需字段 + 可选字段，右侧 fstype、source、super options。"""
    return f"{entry_id} 1 8:17 / {mount_point} rw,relatime shared:1 - {fs_type} {source} rw"


def _entry(mount_point: Path, source: str = "/dev/aki-test-sda1") -> MountEntry:
    return MountEntry(mount_point=mount_point, source=source, fs_type="ext4", uuid=None, label="")


# ---------------------------------------------------------------- 解析


def test_decode_mountinfo_field_handles_octal_escapes() -> None:
    assert mounts._decode_mountinfo_field(r"a\040b\011c\012d\134e") == "a b\tc\nd\\e"
    assert mounts._decode_mountinfo_field("plain") == "plain"


def test_decode_udev_escape() -> None:
    assert mounts._decode_udev_escape(r"My\x20Card") == "My Card"
    assert mounts._decode_udev_escape(r"\xe7\x85\xa7\xe7\x89\x87") == "照片"
    assert mounts._decode_udev_escape("CARD") == "CARD"


@pytest.mark.parametrize(
    ("raw", "expected"),
    [
        ("00000000-0000-0000-0000-000000000000", None),
        ("0000-0000", None),
        ("", None),
        ("   ", None),
        ("11111111-2222-3333-4444-555555555555", "11111111-2222-3333-4444-555555555555"),
        ("  ABCD-1234  ", "ABCD-1234"),
    ],
)
def test_clean_uuid(raw: str, expected: str | None) -> None:
    assert mounts._clean_uuid(raw) == expected


def test_parse_mountinfo_decodes_fields_and_strips_btrfs_subvolume() -> None:
    text = (
        "\n".join(
            [
                _line(r"/media/My\040Card", "exfat", "/dev/aki-test-sdb1", 1),
                _line("/mnt/btrfs", "btrfs", "/dev/aki-test-sdb2[/@home]", 2),
                _line("/run", "tmpfs", "tmpfs", 3),
            ]
        )
        + "\n"
    )
    entries = mounts._parse_mountinfo(
        text,
        uuid_by_device={
            "/dev/aki-test-sdb1": "1111-2222",
            "/dev/aki-test-sdb2": "00000000-0000-0000-0000-000000000000",
        },
        label_by_device={"/dev/aki-test-sdb1": "My Card"},
    )

    assert [entry.mount_point for entry in entries] == [
        Path("/media/My Card"),
        Path("/mnt/btrfs"),
        Path("/run"),
    ]
    first, second, third = entries
    assert first.source == "/dev/aki-test-sdb1"
    assert first.fs_type == "exfat"
    assert first.uuid == "1111-2222"
    assert first.label == "My Card"
    # btrfs 的子卷后缀已剥掉；全 0 的 UUID 视为缺失。
    assert second.source == "/dev/aki-test-sdb2"
    assert second.fs_type == "btrfs"
    assert second.uuid is None
    # 没有卷标时是空串。
    assert second.label == ""
    assert third.source == "tmpfs"
    assert third.uuid is None
    assert third.label == ""


def test_parse_mountinfo_skips_malformed_lines() -> None:
    text = "\n".join(
        [
            "",
            "not mountinfo",
            "1 1 8:17 / /mnt/x rw - ext4",  # 右侧缺挂载源
            "2 1 8:17 / /mnt/y rw - ",  # 右侧什么都没有
            _line("/mnt/ok", "ext4", "/dev/aki-test-sdc1", 3),
        ]
    )
    entries = mounts._parse_mountinfo(text)
    assert [entry.mount_point for entry in entries] == [Path("/mnt/ok")]


# ---------------------------------------------------------------- read_mounts


def test_read_mounts_resolves_identity_from_disk_symlinks(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    dev_dir = tmp_path / "dev"
    dev_dir.mkdir()
    dev1 = dev_dir / "sdb1"
    dev2 = dev_dir / "sdb2"
    dev1.write_bytes(b"")
    dev2.write_bytes(b"")

    by_uuid = tmp_path / "by-uuid"
    by_uuid.mkdir()
    (by_uuid / "11111111-2222-3333-4444-555555555555").symlink_to(dev1)
    (by_uuid / "00000000-0000-0000-0000-000000000000").symlink_to(dev2)

    by_label = tmp_path / "by-label"
    by_label.mkdir()
    (by_label / r"My\x20Card").symlink_to(dev1)
    (by_label / "ZERO").symlink_to(dev2)

    mountinfo = tmp_path / "mountinfo"
    mountinfo.write_text(
        "\n".join(
            [
                _line(r"/media/My\040Card", "exfat", str(dev1), 1),
                _line("/mnt/btrfs", "btrfs", f"{dev2}[/@home]", 2),
                _line("/run", "tmpfs", "tmpfs", 3),
            ]
        )
        + "\n",
        encoding="utf-8",
    )
    monkeypatch.setattr(mounts, "MOUNTINFO_PATH", mountinfo)
    monkeypatch.setattr(mounts, "BY_UUID_DIR", by_uuid)
    monkeypatch.setattr(mounts, "BY_LABEL_DIR", by_label)

    entries = mounts.read_mounts()

    assert len(entries) == 3
    assert entries[0].mount_point == Path("/media/My Card")
    assert entries[0].source == str(dev1.resolve())
    assert entries[0].uuid == "11111111-2222-3333-4444-555555555555"
    assert entries[0].label == "My Card"
    # btrfs 子卷后缀被剥掉，且该卡 UUID 全 0，所以 uuid 为 None；卷标照常解析。
    assert entries[1].source == str(dev2.resolve())
    assert entries[1].uuid is None
    assert entries[1].label == "ZERO"
    assert entries[2].source == "tmpfs"
    assert entries[2].uuid is None
    assert entries[2].label == ""


def test_read_mounts_without_disk_links(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    mountinfo = tmp_path / "mountinfo"
    mountinfo.write_text(
        _line("/media/card", "ext4", "/dev/aki-test-sdz1") + "\n",
        encoding="utf-8",
    )
    monkeypatch.setattr(mounts, "MOUNTINFO_PATH", mountinfo)
    monkeypatch.setattr(mounts, "BY_UUID_DIR", tmp_path / "no-uuid-dir")
    monkeypatch.setattr(mounts, "BY_LABEL_DIR", tmp_path / "no-label-dir")

    entries = mounts.read_mounts()

    assert len(entries) == 1
    assert entries[0].uuid is None
    assert entries[0].label == ""


def test_read_mounts_missing_mountinfo_returns_empty(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(mounts, "MOUNTINFO_PATH", tmp_path / "no-mountinfo")
    assert mounts.read_mounts() == []


# ---------------------------------------------------------------- find_mount


def test_find_mount_picks_deepest_existing_ancestor(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    root = tmp_path / "fs"
    deep = root / "a" / "b"
    deep.mkdir(parents=True)
    entries = [_entry(root), _entry(deep, "/dev/aki-test-sdb2")]
    monkeypatch.setattr(mounts, "read_mounts", lambda: entries)

    # 路径末尾几级还不存在，只能看到 deep 这一层。
    found = mounts.find_mount(deep / "missing" / "deeper")

    assert found is not None
    assert found == entries[1]


def test_find_mount_ignores_deeper_mounts_elsewhere(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    root = tmp_path / "fs"
    card = root / "card"
    card.mkdir(parents=True)
    elsewhere = tmp_path / "elsewhere" / "very" / "deep" / "mount"
    elsewhere.mkdir(parents=True)
    entries = [
        _entry(root, "/dev/aki-test-sda1"),
        _entry(card, "/dev/aki-test-sdb1"),
        _entry(elsewhere, "/dev/aki-test-sdc1"),
    ]
    monkeypatch.setattr(mounts, "read_mounts", lambda: entries)

    # 临时目录都在同一个文件系统上，st_dev 相同；elsewhere 的挂载点路径更长但不是祖先。
    found = mounts.find_mount(card / "photos")

    assert found is not None
    assert found.mount_point == card


def test_find_mount_resolves_relative_path(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    root = tmp_path / "fs"
    nested = root / "a" / "b"
    nested.mkdir(parents=True)
    entries = [_entry(root), _entry(nested, "/dev/aki-test-sdb2")]
    monkeypatch.setattr(mounts, "read_mounts", lambda: entries)
    monkeypatch.chdir(root)

    found = mounts.find_mount(Path("a") / "b" / "new")

    assert found == entries[1]


def test_find_mount_uses_parent_directory_for_file(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    root = tmp_path / "fs"
    sub = root / "a"
    sub.mkdir(parents=True)
    media_file = sub / "IMG_0001.JPG"
    media_file.write_bytes(b"x")
    entries = [_entry(root), _entry(sub, "/dev/aki-test-sdb2")]
    monkeypatch.setattr(mounts, "read_mounts", lambda: entries)

    found = mounts.find_mount(media_file)

    assert found is not None
    assert found.mount_point == sub


def test_find_mount_returns_none_without_matching_mount(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    root = tmp_path / "fs"
    root.mkdir()
    # 挂载点不存在，stat 失败，不能参与匹配。
    monkeypatch.setattr(mounts, "read_mounts", lambda: [_entry(tmp_path / "not-mounted")])

    assert mounts.find_mount(root / "x") is None


# ---------------------------------------------------------------- block_device_of


def test_block_device_of_returns_partition_node(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    root = tmp_path / "fs"
    (root / "a").mkdir(parents=True)
    entries = [_entry(root, "/dev/aki-test-sdb1")]
    monkeypatch.setattr(mounts, "read_mounts", lambda: entries)

    assert mounts.block_device_of(root / "a" / "file") == "/dev/aki-test-sdb1"


def test_block_device_of_returns_none_for_pseudo_filesystem(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    root = tmp_path / "fs"
    root.mkdir()
    entries = [_entry(root, "tmpfs")]
    monkeypatch.setattr(mounts, "read_mounts", lambda: entries)

    assert mounts.block_device_of(root) is None


def test_block_device_of_returns_none_without_mount(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    root = tmp_path / "fs"
    root.mkdir()
    monkeypatch.setattr(mounts, "read_mounts", lambda: [])

    assert mounts.block_device_of(root) is None
