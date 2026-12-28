"""目标路径校验与写入时绑定（core/target.py）的单元测试。"""

from __future__ import annotations

import os
import stat
from pathlib import Path

import pytest

from aki_image_downloader.core import devices, fsops, mounts
from aki_image_downloader.core import target as target_module
from aki_image_downloader.core.models import (
    SourceDevice,
    TargetStatus,
    VolumeIdentity,
)
from aki_image_downloader.core.target import (
    NameOccupiedError,
    TargetDirError,
    TargetError,
    TargetLostError,
    TargetRoot,
)


@pytest.fixture
def volume() -> VolumeIdentity:
    return VolumeIdentity(
        mount_point="/mnt/target",
        fs_type="ext4",
        uuid="11111111-2222-3333-4444-555555555555",
        label="TARGET",
    )


@pytest.fixture
def open_target(monkeypatch: pytest.MonkeyPatch):
    opened: list[TargetRoot] = []

    def _open(root: Path, volume: VolumeIdentity) -> TargetRoot:
        monkeypatch.setattr(target_module, "identify_volume", lambda path: volume)
        instance = TargetRoot(root, volume)
        instance.open()
        opened.append(instance)
        return instance

    yield _open
    for instance in opened:
        instance.close()


def _source(block_device: str = "/dev/sdb1") -> SourceDevice:
    return SourceDevice(block_device=block_device, mount_point=Path("/mnt/source"))


def _open_fds_under(path: Path) -> set[int]:
    """当前进程里指向 path 之下（含 path）的 fd 集合；没有 /proc 时跳过。"""
    try:
        names = os.listdir("/proc/self/fd")
    except OSError:
        pytest.skip("没有 /proc/self/fd")
    base = os.path.realpath(path)
    result: set[int] = set()
    for name in names:
        try:
            target = os.readlink(f"/proc/self/fd/{name}")
        except OSError:
            continue
        if target == base or target.startswith(base + os.sep):
            result.add(int(name))
    return result


# ---------------------------------------------------------------- 卷标识


def test_identify_volume_delegates_to_devices(monkeypatch: pytest.MonkeyPatch) -> None:
    sentinel = VolumeIdentity(
        mount_point="/mnt/t", fs_type="exfat", uuid="u", label="L"
    )
    seen: list[Path] = []

    def fake(path: Path) -> VolumeIdentity:
        seen.append(path)
        return sentinel

    monkeypatch.setattr(devices, "volume_identity", fake)
    assert target_module.identify_volume(Path("/mnt/t/x")) is sentinel
    assert seen == [Path("/mnt/t/x")]


def _replace(volume: VolumeIdentity, **changes: object) -> VolumeIdentity:
    values = {
        "mount_point": volume.mount_point,
        "fs_type": volume.fs_type,
        "uuid": volume.uuid,
        "label": volume.label,
        "total_bytes": volume.total_bytes,
    }
    values.update(changes)
    return VolumeIdentity(**values)  # type: ignore[arg-type]


def test_volume_matches(volume: VolumeIdentity) -> None:
    assert target_module.volume_matches(volume, volume)
    assert target_module.volume_matches(
        _replace(volume, mount_point="/mnt/target/"),
        _replace(volume, mount_point="/mnt/target"),
    )
    assert target_module.volume_matches(
        _replace(volume, fs_type="EXT4"), _replace(volume, fs_type="ext4")
    )
    assert target_module.volume_matches(
        _replace(volume, uuid=volume.uuid.upper()), volume
    )
    assert not target_module.volume_matches(
        _replace(volume, mount_point="/mnt/other"), volume
    )
    assert not target_module.volume_matches(
        _replace(volume, fs_type="btrfs"), volume
    )
    assert not target_module.volume_matches(_replace(volume, label="OTHER"), volume)
    assert not target_module.volume_matches(_replace(volume, uuid="other"), volume)
    assert not target_module.volume_matches(_replace(volume, uuid=None), volume)
    assert not target_module.volume_matches(volume, _replace(volume, uuid=None))
    # UUID 缺失时用总容量兜底
    no_uuid_a = _replace(volume, uuid=None, total_bytes=1000)
    no_uuid_b = _replace(volume, uuid=None, total_bytes=1000)
    no_uuid_c = _replace(volume, uuid=None, total_bytes=2000)
    assert target_module.volume_matches(no_uuid_a, no_uuid_b)
    assert not target_module.volume_matches(no_uuid_a, no_uuid_c)


# ---------------------------------------------------------------- check_target


def test_check_target_ok_and_does_not_create_missing(
    tmp_path: Path, volume: VolumeIdentity
) -> None:
    existing = tmp_path / "existing"
    existing.mkdir()
    assert target_module.check_target(existing, None) is TargetStatus.OK

    missing = tmp_path / "not-created" / "deep"
    assert target_module.check_target(missing, None) is TargetStatus.OK
    assert not missing.exists()
    assert not (tmp_path / "not-created").exists()


def test_check_target_symlink(tmp_path: Path) -> None:
    real = tmp_path / "real"
    real.mkdir()
    link = tmp_path / "link"
    link.symlink_to(real)
    assert target_module.check_target(link, None) is TargetStatus.IS_SYMLINK

    dangling = tmp_path / "dangling"
    dangling.symlink_to(tmp_path / "missing")
    assert target_module.check_target(dangling, None) is TargetStatus.IS_SYMLINK


def test_check_target_same_as_source(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    root = tmp_path / "target"
    root.mkdir()
    monkeypatch.setattr(mounts, "block_device_of", lambda path: "/dev/./sdb1")
    status = target_module.check_target(root, None, _source("/dev/sdb1"))
    assert status is TargetStatus.SAME_AS_SOURCE


def test_check_target_same_as_source_precedes_volume_check(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, volume: VolumeIdentity
) -> None:
    root = tmp_path / "target"
    root.mkdir()
    monkeypatch.setattr(mounts, "block_device_of", lambda path: "/dev/sdb1")

    def _must_not_call(path: Path) -> VolumeIdentity | None:
        pytest.fail("同一分区时不应再比较卷标识")

    monkeypatch.setattr(target_module, "identify_volume", _must_not_call)
    status = target_module.check_target(root, volume, _source("/dev/sdb1"))
    assert status is TargetStatus.SAME_AS_SOURCE


def test_check_target_does_not_flag_other_source(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    root = tmp_path / "target"
    root.mkdir()
    monkeypatch.setattr(mounts, "block_device_of", lambda path: "/dev/sdc1")
    assert (
        target_module.check_target(root, None, _source("/dev/sdb1"))
        is TargetStatus.OK
    )
    # 来源块设备未知时不比较
    assert (
        target_module.check_target(root, None, _source(""))
        is TargetStatus.OK
    )


def test_check_target_expected_volume(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, volume: VolumeIdentity
) -> None:
    root = tmp_path / "target"
    root.mkdir()
    monkeypatch.setattr(target_module, "identify_volume", lambda path: volume)
    assert target_module.check_target(root, volume) is TargetStatus.OK

    monkeypatch.setattr(target_module, "identify_volume", lambda path: None)
    assert (
        target_module.check_target(root, volume) is TargetStatus.NOT_MOUNTED
    )

    other = _replace(volume, uuid="00000000-0000-0000-0000-000000000001")
    monkeypatch.setattr(target_module, "identify_volume", lambda path: other)
    assert target_module.check_target(root, volume) is TargetStatus.CHANGED


def test_check_target_not_writable(tmp_path: Path) -> None:
    if os.geteuid() == 0:
        pytest.skip("root 下权限位测试无效")
    root = tmp_path / "target"
    root.mkdir()
    root.chmod(0o500)
    try:
        assert (
            target_module.check_target(root, None)
            is TargetStatus.NOT_WRITABLE
        )
    finally:
        root.chmod(0o700)

    as_file = tmp_path / "file"
    as_file.write_bytes(b"x")
    assert (
        target_module.check_target(as_file, None)
        is TargetStatus.NOT_WRITABLE
    )

    parent_file = tmp_path / "parent-file"
    parent_file.write_bytes(b"x")
    assert (
        target_module.check_target(parent_file / "child", None)
        is TargetStatus.NOT_WRITABLE
    )


def test_check_target_missing_with_expected_volume(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, volume: VolumeIdentity
) -> None:
    root = tmp_path / "missing" / "target"
    monkeypatch.setattr(target_module, "identify_volume", lambda path: volume)
    assert target_module.check_target(root, volume) is TargetStatus.OK
    assert not root.exists()


# ---------------------------------------------------------------- 打开目标根


def test_open_creates_root_and_closes(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, volume: VolumeIdentity
) -> None:
    root = tmp_path / "a" / "b" / "target"
    monkeypatch.setattr(target_module, "identify_volume", lambda path: volume)
    instance = TargetRoot(root, volume)
    assert not instance.is_valid()
    with instance as handle:
        assert handle is instance
        assert root.is_dir()
        assert handle.is_valid()
        assert handle.free_bytes() > 0
    assert not instance.is_valid()
    assert instance.list_dir("") is None


def test_open_rejects_symlink_and_file(
    tmp_path: Path, volume: VolumeIdentity
) -> None:
    real = tmp_path / "real"
    real.mkdir()
    link = tmp_path / "link"
    link.symlink_to(real)
    with pytest.raises(TargetError):
        TargetRoot(link, volume).open()
    assert link.is_symlink()

    dangling = tmp_path / "dangling"
    dangling.symlink_to(tmp_path / "missing")
    with pytest.raises(TargetError):
        TargetRoot(dangling, volume).open()

    file_path = tmp_path / "file"
    file_path.write_bytes(b"x")
    with pytest.raises(TargetError):
        TargetRoot(file_path, volume).open()
    assert file_path.read_bytes() == b"x"


def test_open_wrong_volume_creates_nothing(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, volume: VolumeIdentity
) -> None:
    other = _replace(volume, uuid="other")
    monkeypatch.setattr(target_module, "identify_volume", lambda path: other)
    root = tmp_path / "x" / "target"
    with pytest.raises(TargetError):
        TargetRoot(root, volume).open()
    assert not (tmp_path / "x").exists()


def test_open_not_writable(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, volume: VolumeIdentity
) -> None:
    if os.geteuid() == 0:
        pytest.skip("root 下权限位测试无效")
    root = tmp_path / "target"
    root.mkdir()
    root.chmod(0o500)
    monkeypatch.setattr(target_module, "identify_volume", lambda path: volume)
    try:
        with pytest.raises(TargetError):
            TargetRoot(root, volume).open()
    finally:
        root.chmod(0o700)


def test_open_creation_rejects_symlink_ancestor_without_creating(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, volume: VolumeIdentity
) -> None:
    outside = tmp_path / "outside"
    (outside / "sub").mkdir(parents=True)
    link = tmp_path / "link"
    link.symlink_to(outside)
    monkeypatch.setattr(target_module, "identify_volume", lambda path: volume)
    # 最深已存在祖先 tmp_path/link/sub 的路径中间经过符号链接
    root = link / "sub" / "new"
    with pytest.raises(TargetError):
        TargetRoot(root, volume).open()
    assert not (outside / "sub" / "new").exists()


def test_open_creation_rejects_file_component_without_creating(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, volume: VolumeIdentity
) -> None:
    (tmp_path / "file").write_bytes(b"x")
    monkeypatch.setattr(target_module, "identify_volume", lambda path: volume)
    with pytest.raises(TargetError):
        TargetRoot(tmp_path / "file" / "new", volume).open()
    assert (tmp_path / "file").read_bytes() == b"x"


def test_open_creation_checks_filesystem_of_new_levels(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    volume: VolumeIdentity,
) -> None:
    root = tmp_path / "new" / "deeper"
    monkeypatch.setattr(target_module, "identify_volume", lambda path: volume)
    monkeypatch.setattr(fsops, "same_filesystem", lambda fd, dev: False)
    with pytest.raises(TargetError):
        TargetRoot(root, volume).open()
    assert not root.exists()


def test_open_existing_root_under_symlink_ancestor_keeps_working(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, volume: VolumeIdentity
) -> None:
    outside = tmp_path / "outside"
    (outside / "target").mkdir(parents=True)
    link = tmp_path / "link"
    link.symlink_to(outside)
    monkeypatch.setattr(target_module, "identify_volume", lambda path: volume)
    instance = TargetRoot(link / "target", volume)
    with instance:
        assert instance.is_valid()
        assert (outside / "target").is_dir()


def test_close_is_idempotent_and_closes_root_fd(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    volume: VolumeIdentity,
) -> None:
    root = tmp_path / "target"
    root.mkdir()
    monkeypatch.setattr(target_module, "identify_volume", lambda path: volume)
    instance = TargetRoot(root, volume)
    instance.open()
    root_fd = instance._fd
    assert root_fd is not None
    instance.ensure_dir("d")
    instance.close()
    with pytest.raises(OSError):
        os.fstat(root_fd)
    instance.close()
    assert not instance.is_valid()


# ---------------------------------------------------------------- 只读操作


def test_list_dir_returns_lstat_entries(
    tmp_path: Path, open_target, volume: VolumeIdentity
) -> None:
    root = tmp_path / "target"
    root.mkdir()
    tr = open_target(root, volume)
    (root / "regular").write_bytes(b"x")
    (root / "sub").mkdir()
    (root / "sub" / "inner").write_bytes(b"y")
    (root / "link-file").symlink_to(root / "regular")
    (root / "dangling").symlink_to(root / "missing")
    os.mkfifo(root / "fifo")

    entries = tr.list_dir("")
    assert entries is not None
    assert set(entries) == {
        "regular",
        "sub",
        "link-file",
        "dangling",
        "fifo",
    }
    assert stat.S_ISREG(entries["regular"].st_mode)
    assert stat.S_ISDIR(entries["sub"].st_mode)
    assert stat.S_ISLNK(entries["link-file"].st_mode)
    assert stat.S_ISLNK(entries["dangling"].st_mode)
    assert stat.S_ISFIFO(entries["fifo"].st_mode)

    nested = tr.list_dir("sub")
    assert nested is not None
    assert set(nested) == {"inner"}


def test_list_dir_none_for_missing_and_symlink_without_creating(
    tmp_path: Path, open_target, volume: VolumeIdentity
) -> None:
    root = tmp_path / "target"
    root.mkdir()
    tr = open_target(root, volume)
    outside = tmp_path / "outside"
    outside.mkdir()
    (outside / "secret").write_bytes(b"secret")
    (root / "link").symlink_to(outside)

    assert tr.list_dir("missing/deeper") is None
    assert tr.list_dir("link") is None
    assert tr.list_dir("link/deeper") is None
    assert not (root / "missing").exists()
    assert list(outside.iterdir()) == [outside / "secret"]


def test_stat_is_lstat_and_does_not_follow_symlinks(
    tmp_path: Path, open_target, volume: VolumeIdentity
) -> None:
    root = tmp_path / "target"
    root.mkdir()
    tr = open_target(root, volume)
    outside = tmp_path / "outside"
    outside.mkdir()
    (outside / "file").write_bytes(b"secret")
    (root / "link").symlink_to(outside)
    (root / "link-file").symlink_to(outside / "file")
    (root / "regular").write_bytes(b"x")

    link_stat = tr.stat("", "link")
    assert link_stat is not None and stat.S_ISLNK(link_stat.st_mode)
    file_link_stat = tr.stat("", "link-file")
    assert file_link_stat is not None and stat.S_ISLNK(file_link_stat.st_mode)
    regular_stat = tr.stat("", "regular")
    assert regular_stat is not None and stat.S_ISREG(regular_stat.st_mode)
    assert tr.stat("", "missing") is None
    # 经由符号链接目录查找：返回 None，不进入别处
    assert tr.stat("link", "file") is None
    assert tr.stat("missing", "file") is None


def test_path_of(tmp_path: Path, open_target, volume: VolumeIdentity) -> None:
    root = tmp_path / "target"
    root.mkdir()
    tr = open_target(root, volume)
    assert tr.path_of("2024/01", "IMG.JPG") == root / "2024" / "01" / "IMG.JPG"
    assert tr.path_of("", "IMG.JPG") == root / "IMG.JPG"


# ---------------------------------------------------------------- ensure_dir


def test_ensure_dir_creates_nested_and_returns_path(
    tmp_path: Path, open_target, volume: VolumeIdentity
) -> None:
    root = tmp_path / "target"
    root.mkdir()
    tr = open_target(root, volume)
    result = tr.ensure_dir("2024/01/02")
    target_dir = root / "2024" / "01" / "02"
    assert target_dir.is_dir()
    assert result == target_dir
    assert result.is_absolute()

    again = tr.ensure_dir("2024/01/02")
    assert again == target_dir


def test_ensure_dir_does_not_keep_directory_fds(
    tmp_path: Path, open_target, volume: VolumeIdentity
) -> None:
    root = tmp_path / "target"
    root.mkdir()
    tr = open_target(root, volume)
    before = _open_fds_under(root)
    for index in range(20):
        path = tr.ensure_dir(f"d{index}/sub")
        assert path.is_dir()
    assert _open_fds_under(root) == before


def test_ensure_dir_rejects_symlink_without_creating(
    tmp_path: Path, open_target, volume: VolumeIdentity
) -> None:
    root = tmp_path / "target"
    root.mkdir()
    tr = open_target(root, volume)
    outside = tmp_path / "outside"
    outside.mkdir()
    (root / "2024").symlink_to(outside)

    with pytest.raises(TargetDirError):
        tr.ensure_dir("2024/01/02")
    assert list(outside.iterdir()) == []
    assert not (root / "2024" / "01").exists()


def test_ensure_dir_rejects_file_component(
    tmp_path: Path, open_target, volume: VolumeIdentity
) -> None:
    root = tmp_path / "target"
    root.mkdir()
    tr = open_target(root, volume)
    (root / "a").write_bytes(b"x")
    with pytest.raises(TargetDirError):
        tr.ensure_dir("a/b")
    assert (root / "a").read_bytes() == b"x"
    assert not (root / "a" / "b").exists()


def test_ensure_dir_rejects_nested_filesystem(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    open_target,
    volume: VolumeIdentity,
) -> None:
    root = tmp_path / "target"
    root.mkdir()
    tr = open_target(root, volume)
    special = root / "a"
    special.mkdir()
    special_ino = special.stat().st_ino
    real_same = fsops.same_filesystem

    def fake_same(fd: int, dev: int) -> bool:
        if os.fstat(fd).st_ino == special_ino:
            return False
        return real_same(fd, dev)

    monkeypatch.setattr(fsops, "same_filesystem", fake_same)
    with pytest.raises(TargetDirError):
        tr.ensure_dir("a/new/deeper")
    assert not (special / "new").exists()


def test_ensure_dir_target_lost_when_baseline_dev_changes(
    tmp_path: Path, open_target, volume: VolumeIdentity
) -> None:
    root = tmp_path / "target"
    root.mkdir()
    tr = open_target(root, volume)
    tr._dev = (tr._dev or 0) + 1  # 模拟打开后目标根所在文件系统变化
    assert not tr.is_valid()
    with pytest.raises(TargetLostError):
        tr.ensure_dir("x")
    assert not (root / "x").exists()


def test_ensure_dir_target_lost_when_binding_check_fails(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    open_target,
    volume: VolumeIdentity,
) -> None:
    root = tmp_path / "target"
    root.mkdir()
    tr = open_target(root, volume)
    monkeypatch.setattr(fsops, "same_filesystem", lambda fd, dev: False)
    with pytest.raises(TargetLostError):
        tr.ensure_dir("x")
    assert not (root / "x").exists()


def test_ensure_dir_target_lost_after_root_removed(
    tmp_path: Path, open_target, volume: VolumeIdentity
) -> None:
    root = tmp_path / "target"
    root.mkdir()
    tr = open_target(root, volume)
    root.rmdir()
    with pytest.raises(TargetLostError):
        tr.ensure_dir("x")


# ---------------------------------------------------------------- create_temp


def test_create_temp_and_collision(
    tmp_path: Path, open_target, volume: VolumeIdentity
) -> None:
    root = tmp_path / "target"
    root.mkdir()
    tr = open_target(root, volume)
    tr.ensure_dir("d")
    fd = tr.create_temp("d", "t.part")
    os.write(fd, b"data")
    os.close(fd)
    assert (root / "d" / "t.part").read_bytes() == b"data"

    with pytest.raises(FileExistsError):
        tr.create_temp("d", "t.part")
    assert (root / "d" / "t.part").read_bytes() == b"data"

    with pytest.raises(TargetDirError):
        tr.create_temp("missing", "t.part")


def test_create_temp_rejects_symlink_directory_and_temp_name(
    tmp_path: Path, open_target, volume: VolumeIdentity
) -> None:
    root = tmp_path / "target"
    root.mkdir()
    tr = open_target(root, volume)
    tr.ensure_dir("d")
    (root / "d").rmdir()
    outside = tmp_path / "outside"
    outside.mkdir()
    (root / "d").symlink_to(outside)
    with pytest.raises(TargetDirError):
        tr.create_temp("d", "t.part")
    assert list(outside.iterdir()) == []

    outside_file = outside / "precious"
    outside_file.write_bytes(b"keep")
    (root / "link-temp").symlink_to(outside_file)
    with pytest.raises(FileExistsError):
        tr.create_temp("", "link-temp")
    assert outside_file.read_bytes() == b"keep"


def test_create_temp_target_lost(
    tmp_path: Path, open_target, volume: VolumeIdentity
) -> None:
    root = tmp_path / "target"
    root.mkdir()
    tr = open_target(root, volume)
    root.rmdir()
    with pytest.raises(TargetLostError):
        tr.create_temp("", "t.part")


# ---------------------------------------------------------------- remove_temp


def test_remove_temp_ignores_missing_and_symlink(
    tmp_path: Path, open_target, volume: VolumeIdentity
) -> None:
    root = tmp_path / "target"
    root.mkdir()
    tr = open_target(root, volume)
    tr.ensure_dir("d")
    fd = tr.create_temp("d", "t.part")
    os.close(fd)
    tr.remove_temp("d", "t.part")
    assert not (root / "d" / "t.part").exists()
    tr.remove_temp("d", "t.part")  # 已不存在
    tr.remove_temp("missing", "t.part")

    outside = tmp_path / "outside"
    outside.mkdir()
    (outside / "t.part").write_bytes(b"keep")
    (root / "link").symlink_to(outside)
    tr.remove_temp("link", "t.part")
    assert (outside / "t.part").read_bytes() == b"keep"


# ---------------------------------------------------------------- finalize


def test_finalize_renames_and_fsyncs_directory(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    open_target,
    volume: VolumeIdentity,
) -> None:
    root = tmp_path / "target"
    root.mkdir()
    tr = open_target(root, volume)
    tr.ensure_dir("d")
    fd = tr.create_temp("d", "t.part")
    os.write(fd, b"payload")
    os.close(fd)

    synced: list[int] = []
    real_fsync = fsops.fsync_dir

    def spy(fd: int) -> None:
        synced.append(fd)
        real_fsync(fd)

    monkeypatch.setattr(fsops, "fsync_dir", spy)
    tr.finalize("d", "t.part", "IMG.JPG")
    assert (root / "d" / "IMG.JPG").read_bytes() == b"payload"
    assert not (root / "d" / "t.part").exists()
    assert len(synced) == 1


@pytest.mark.parametrize("target_kind", ["regular", "symlink", "directory"])
def test_finalize_occupied_leaves_temp_and_target(
    tmp_path: Path,
    open_target,
    volume: VolumeIdentity,
    target_kind: str,
) -> None:
    root = tmp_path / "target"
    root.mkdir()
    tr = open_target(root, volume)
    tr.ensure_dir("")
    if target_kind == "regular":
        (root / "FINAL").write_bytes(b"existing")
    elif target_kind == "symlink":
        (root / "FINAL").symlink_to(root / "missing")
    else:
        (root / "FINAL").mkdir()
    fd = tr.create_temp("", "t.part")
    os.write(fd, b"new")
    os.close(fd)

    with pytest.raises(NameOccupiedError):
        tr.finalize("", "t.part", "FINAL")
    assert (root / "t.part").read_bytes() == b"new"
    if target_kind == "regular":
        assert (root / "FINAL").read_bytes() == b"existing"
    elif target_kind == "symlink":
        assert (root / "FINAL").is_symlink()
    else:
        assert (root / "FINAL").is_dir()


def test_finalize_rejects_symlink_directory(
    tmp_path: Path, open_target, volume: VolumeIdentity
) -> None:
    root = tmp_path / "target"
    root.mkdir()
    tr = open_target(root, volume)
    tr.ensure_dir("d")
    fd = tr.create_temp("d", "t.part")
    os.write(fd, b"payload")
    os.close(fd)
    real_dir = root / "d-real"
    (root / "d").rename(real_dir)
    outside = tmp_path / "outside"
    outside.mkdir()
    (root / "d").symlink_to(outside)

    with pytest.raises(TargetDirError):
        tr.finalize("d", "t.part", "FINAL")
    assert list(outside.iterdir()) == []
    assert (real_dir / "t.part").read_bytes() == b"payload"


def test_finalize_target_lost_keeps_temp(
    tmp_path: Path, open_target, volume: VolumeIdentity
) -> None:
    root = tmp_path / "target"
    root.mkdir()
    tr = open_target(root, volume)
    tr.ensure_dir("")
    fd = tr.create_temp("", "t.part")
    os.write(fd, b"payload")
    os.close(fd)
    tr._dev = (tr._dev or 0) + 1
    with pytest.raises(TargetLostError):
        tr.finalize("", "t.part", "FINAL")
    assert (root / "t.part").read_bytes() == b"payload"
    assert not (root / "FINAL").exists()


# ---------------------------------------------------------------- is_valid


def test_is_valid_false_after_root_replaced_by_symlink(
    tmp_path: Path, open_target, volume: VolumeIdentity
) -> None:
    root = tmp_path / "target"
    root.mkdir()
    tr = open_target(root, volume)
    root.rmdir()
    outside = tmp_path / "outside"
    outside.mkdir()
    root.symlink_to(outside)
    assert not tr.is_valid()


def test_is_valid_false_after_root_recreated(
    tmp_path: Path, open_target, volume: VolumeIdentity
) -> None:
    root = tmp_path / "target"
    root.mkdir()
    tr = open_target(root, volume)
    root.rmdir()
    root.mkdir()
    assert not tr.is_valid()
    with pytest.raises(TargetLostError):
        tr.ensure_dir("x")
    assert not (root / "x").exists()
