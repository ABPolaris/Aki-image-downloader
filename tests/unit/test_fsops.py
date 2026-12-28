"""底层文件操作（core/fsops.py）的单元测试。"""

from __future__ import annotations

import errno
import os
import stat
from pathlib import Path

import pytest
import xxhash

from aki_image_downloader.core import fsops
from aki_image_downloader.core.cancel import Cancelled, CancelToken


def _dir_fd(path: Path) -> int:
    return fsops.open_dir_nofollow(path)


# ---------------------------------------------------------------- 打开目录


def test_open_dir_nofollow_opens_directory(tmp_path: Path) -> None:
    fd = fsops.open_dir_nofollow(tmp_path)
    try:
        assert stat.S_ISDIR(os.fstat(fd).st_mode)
    finally:
        os.close(fd)


def test_open_dir_nofollow_rejects_symlink(tmp_path: Path) -> None:
    real = tmp_path / "real"
    real.mkdir()
    link = tmp_path / "link"
    link.symlink_to(real)

    with pytest.raises(OSError) as excinfo:
        fsops.open_dir_nofollow(link)
    assert excinfo.value.errno == errno.ELOOP


def test_open_dir_nofollow_rejects_file_and_missing(tmp_path: Path) -> None:
    file_path = tmp_path / "file"
    file_path.write_bytes(b"x")
    with pytest.raises(OSError):
        fsops.open_dir_nofollow(file_path)
    with pytest.raises(FileNotFoundError):
        fsops.open_dir_nofollow(tmp_path / "missing")


def test_open_subdir_nofollow(tmp_path: Path) -> None:
    child = tmp_path / "child"
    child.mkdir()
    parent_fd = _dir_fd(tmp_path)
    try:
        child_fd = fsops.open_subdir_nofollow(parent_fd, "child")
        try:
            assert stat.S_ISDIR(os.fstat(child_fd).st_mode)
        finally:
            os.close(child_fd)

        with pytest.raises(FileNotFoundError):
            fsops.open_subdir_nofollow(parent_fd, "missing")

        (tmp_path / "file").write_bytes(b"x")
        with pytest.raises(OSError):
            fsops.open_subdir_nofollow(parent_fd, "file")

        (tmp_path / "link").symlink_to(child)
        with pytest.raises(OSError) as excinfo:
            fsops.open_subdir_nofollow(parent_fd, "link")
        assert excinfo.value.errno == errno.ELOOP
    finally:
        os.close(parent_fd)


# ---------------------------------------------------------------- mkdir


def test_mkdir_at_creates_and_accepts_existing_directory(tmp_path: Path) -> None:
    (tmp_path / "a").mkdir()
    parent_fd = _dir_fd(tmp_path)
    try:
        fsops.mkdir_at(parent_fd, "a")
        fsops.mkdir_at(parent_fd, "b")
        assert (tmp_path / "b").is_dir()
    finally:
        os.close(parent_fd)


def test_mkdir_at_rejects_file_and_symlink(tmp_path: Path) -> None:
    (tmp_path / "file").write_bytes(b"keep")
    real_dir = tmp_path / "real"
    real_dir.mkdir()
    (tmp_path / "link").symlink_to(real_dir)
    parent_fd = _dir_fd(tmp_path)
    try:
        with pytest.raises(FileExistsError):
            fsops.mkdir_at(parent_fd, "file")
        assert (tmp_path / "file").read_bytes() == b"keep"
        # 指向目录的符号链接也不能当作已存在的目录
        with pytest.raises(FileExistsError):
            fsops.mkdir_at(parent_fd, "link")
    finally:
        os.close(parent_fd)


def test_same_filesystem_and_fsync_dir(tmp_path: Path) -> None:
    fd = _dir_fd(tmp_path)
    try:
        dev = os.stat(tmp_path).st_dev
        assert fsops.same_filesystem(fd, dev)
        assert not fsops.same_filesystem(fd, dev + 1)
        fsops.fsync_dir(fd)
    finally:
        os.close(fd)


# ---------------------------------------------------------------- 文件创建与时间


def test_create_file_at_is_exclusive_and_no_follow(tmp_path: Path) -> None:
    (tmp_path / "outside").write_bytes(b"outside")
    (tmp_path / "symlink").symlink_to(tmp_path / "outside")
    parent_fd = _dir_fd(tmp_path)
    try:
        fd = fsops.create_file_at(parent_fd, "new")
        os.write(fd, b"data")
        os.close(fd)
        assert (tmp_path / "new").read_bytes() == b"data"

        with pytest.raises(FileExistsError):
            fsops.create_file_at(parent_fd, "new")
        assert (tmp_path / "new").read_bytes() == b"data"

        with pytest.raises(FileExistsError):
            fsops.create_file_at(parent_fd, "symlink")
        assert (tmp_path / "outside").read_bytes() == b"outside"
    finally:
        os.close(parent_fd)


def test_set_mtime_and_unlink_at(tmp_path: Path) -> None:
    parent_fd = _dir_fd(tmp_path)
    try:
        fd = fsops.create_file_at(parent_fd, "f")
        try:
            fsops.set_mtime(fd, 1_700_000_123_456_789_000)
            assert os.fstat(fd).st_mtime_ns == 1_700_000_123_456_789_000
        finally:
            os.close(fd)
        fsops.unlink_at(parent_fd, "f")
        assert not (tmp_path / "f").exists()
        with pytest.raises(FileNotFoundError):
            fsops.unlink_at(parent_fd, "f")
    finally:
        os.close(parent_fd)


# ---------------------------------------------------------------- 不覆盖改名


def _renameat2_supported(root: Path) -> bool:
    if fsops._get_renameat2_impl() is None:
        return False
    (root / "probe-src").write_bytes(b"")
    fd = _dir_fd(root)
    try:
        return fsops._renameat2(fd, "probe-src", "probe-dst")
    except OSError:
        return False
    finally:
        os.close(fd)
        for name in ("probe-src", "probe-dst"):
            try:
                os.unlink(root / name)
            except FileNotFoundError:
                pass


def test_rename_noreplace_basic_and_target_exists(tmp_path: Path) -> None:
    (tmp_path / "src").write_bytes(b"source")
    (tmp_path / "dst").write_bytes(b"target")
    (tmp_path / "dir").mkdir()
    parent_fd = _dir_fd(tmp_path)
    try:
        with pytest.raises(FileExistsError):
            fsops.rename_noreplace_at(parent_fd, "src", "dst")
        assert (tmp_path / "dst").read_bytes() == b"target"
        assert (tmp_path / "src").read_bytes() == b"source"

        with pytest.raises(FileExistsError):
            fsops.rename_noreplace_at(parent_fd, "src", "dir")
        assert (tmp_path / "src").exists()

        fsops.rename_noreplace_at(parent_fd, "src", "new")
        assert not (tmp_path / "src").exists()
        assert (tmp_path / "new").read_bytes() == b"source"
    finally:
        os.close(parent_fd)


def test_rename_noreplace_target_dangling_symlink(tmp_path: Path) -> None:
    (tmp_path / "src").write_bytes(b"source")
    (tmp_path / "dangling").symlink_to(tmp_path / "missing")
    parent_fd = _dir_fd(tmp_path)
    try:
        with pytest.raises(FileExistsError):
            fsops.rename_noreplace_at(parent_fd, "src", "dangling")
        assert (tmp_path / "dangling").is_symlink()
        assert (tmp_path / "src").exists()
    finally:
        os.close(parent_fd)


def test_renameat2_path_is_used_when_supported(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    if not _renameat2_supported(tmp_path):
        pytest.skip("当前文件系统或内核不支持 renameat2(RENAME_NOREPLACE)")
    (tmp_path / "src").write_bytes(b"source")
    (tmp_path / "dst").write_bytes(b"target")

    def _must_not_fallback(*args: object) -> bool:
        pytest.fail("renameat2 可用时不应回退到 link 或先检查再改名")

    monkeypatch.setattr(fsops, "_link_unlink_at", _must_not_fallback)
    monkeypatch.setattr(fsops, "_check_then_rename", _must_not_fallback)
    parent_fd = _dir_fd(tmp_path)
    try:
        with pytest.raises(FileExistsError):
            fsops.rename_noreplace_at(parent_fd, "src", "dst")
        assert (tmp_path / "dst").read_bytes() == b"target"
        assert (tmp_path / "src").read_bytes() == b"source"

        fsops.rename_noreplace_at(parent_fd, "src", "new")
        assert (tmp_path / "new").read_bytes() == b"source"
        assert not (tmp_path / "src").exists()
    finally:
        os.close(parent_fd)


def test_rename_noreplace_link_fallback(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    (tmp_path / "src").write_bytes(b"source")
    (tmp_path / "dst").write_bytes(b"target")
    calls: list[tuple[object, ...]] = []
    real_link = fsops._link_unlink_at

    def spy(*args: object) -> bool:
        calls.append(args)
        return real_link(*args)  # type: ignore[arg-type]

    monkeypatch.setattr(fsops, "_renameat2", lambda *args: False)
    monkeypatch.setattr(fsops, "_link_unlink_at", spy)
    parent_fd = _dir_fd(tmp_path)
    try:
        with pytest.raises(FileExistsError):
            fsops.rename_noreplace_at(parent_fd, "src", "dst")
        assert (tmp_path / "dst").read_bytes() == b"target"
        assert (tmp_path / "src").read_bytes() == b"source"

        fsops.rename_noreplace_at(parent_fd, "src", "new")
        assert calls
        assert (tmp_path / "new").read_bytes() == b"source"
        assert not (tmp_path / "src").exists()
    finally:
        os.close(parent_fd)


def test_rename_noreplace_check_then_rename_fallback(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    (tmp_path / "src").write_bytes(b"source")
    (tmp_path / "dst").write_bytes(b"target")
    monkeypatch.setattr(fsops, "_renameat2", lambda *args: False)
    monkeypatch.setattr(fsops, "_link_unlink_at", lambda *args: False)
    parent_fd = _dir_fd(tmp_path)
    try:
        with pytest.raises(FileExistsError):
            fsops.rename_noreplace_at(parent_fd, "src", "dst")
        assert (tmp_path / "dst").read_bytes() == b"target"
        assert (tmp_path / "src").read_bytes() == b"source"

        fsops.rename_noreplace_at(parent_fd, "src", "new")
        assert (tmp_path / "new").read_bytes() == b"source"
        assert not (tmp_path / "src").exists()
    finally:
        os.close(parent_fd)


# ---------------------------------------------------------------- copy_fd


def _open_for_copy(src: Path, dst: Path) -> tuple[int, int]:
    src_fd = os.open(src, os.O_RDONLY | os.O_CLOEXEC)
    dst_fd = os.open(dst, os.O_WRONLY | os.O_CREAT | os.O_EXCL | os.O_CLOEXEC, 0o600)
    return src_fd, dst_fd


def test_copy_fd_streams_and_calls_hooks(tmp_path: Path) -> None:
    content = bytes(range(256)) * 20
    src = tmp_path / "src"
    dst = tmp_path / "dst"
    src.write_bytes(content)
    src_fd, dst_fd = _open_for_copy(src, dst)
    chunks: list[int] = []
    blocks: list[bytes] = []
    hasher = xxhash.xxh3_128()
    try:
        copied = fsops.copy_fd(
            src_fd,
            dst_fd,
            on_bytes=chunks.append,
            hasher=lambda block: (blocks.append(block), hasher.update(block)),
            chunk_size=7,
        )
    finally:
        os.close(src_fd)
        os.close(dst_fd)
    assert copied == len(content)
    assert dst.read_bytes() == content
    assert sum(chunks) == len(content)
    assert all(0 < size <= 7 for size in chunks)
    # hasher 收到的就是源文件的每个块，拼起来等于原内容
    assert b"".join(blocks) == content
    assert hasher.hexdigest() == xxhash.xxh3_128(content).hexdigest()


def test_copy_fd_handles_short_writes(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    content = b"abcdefghij" * 50
    src = tmp_path / "src"
    dst = tmp_path / "dst"
    src.write_bytes(content)
    real_write = os.write

    def short_write(fd: int, data: object) -> int:
        view = memoryview(data)  # type: ignore[arg-type]
        return real_write(fd, bytes(view[: max(1, len(view) // 2)]))

    monkeypatch.setattr(os, "write", short_write)
    src_fd, dst_fd = _open_for_copy(src, dst)
    try:
        copied = fsops.copy_fd(src_fd, dst_fd, chunk_size=5)
    finally:
        os.close(src_fd)
        os.close(dst_fd)
    assert copied == len(content)
    assert dst.read_bytes() == content


def test_copy_fd_handles_empty_file(tmp_path: Path) -> None:
    src = tmp_path / "src"
    dst = tmp_path / "dst"
    src.write_bytes(b"")
    src_fd, dst_fd = _open_for_copy(src, dst)
    try:
        assert fsops.copy_fd(src_fd, dst_fd) == 0
    finally:
        os.close(src_fd)
        os.close(dst_fd)
    assert dst.read_bytes() == b""


def test_copy_fd_cancel_before_start(tmp_path: Path) -> None:
    src = tmp_path / "src"
    dst = tmp_path / "dst"
    src.write_bytes(b"x" * 100)
    token = CancelToken()
    token.cancel()
    src_fd, dst_fd = _open_for_copy(src, dst)
    try:
        with pytest.raises(Cancelled):
            fsops.copy_fd(src_fd, dst_fd, cancel=token)
    finally:
        os.close(src_fd)
        os.close(dst_fd)
    assert dst.read_bytes() == b""


def test_copy_fd_cancel_midway(tmp_path: Path) -> None:
    src = tmp_path / "src"
    dst = tmp_path / "dst"
    src.write_bytes(b"x" * 100)
    token = CancelToken()
    src_fd, dst_fd = _open_for_copy(src, dst)
    try:
        with pytest.raises(Cancelled):
            fsops.copy_fd(
                src_fd,
                dst_fd,
                cancel=token,
                on_bytes=lambda n: token.cancel(),
                chunk_size=10,
            )
    finally:
        os.close(src_fd)
        os.close(dst_fd)
    size = dst.stat().st_size
    assert 0 < size < 100


def test_copy_fd_rejects_bad_chunk_size(tmp_path: Path) -> None:
    src = tmp_path / "src"
    dst = tmp_path / "dst"
    src.write_bytes(b"x")
    src_fd, dst_fd = _open_for_copy(src, dst)
    try:
        with pytest.raises(ValueError):
            fsops.copy_fd(src_fd, dst_fd, chunk_size=0)
    finally:
        os.close(src_fd)
        os.close(dst_fd)


# ---------------------------------------------------------------- hash_file


def test_hash_file_matches_xxhash_and_reports_bytes(tmp_path: Path) -> None:
    content = os.urandom(10_000)
    path = tmp_path / "data"
    path.write_bytes(content)
    seen: list[int] = []
    digest = fsops.hash_file(path, on_bytes=seen.append)
    assert digest == xxhash.xxh3_128(content).hexdigest()
    assert sum(seen) == len(content)
    assert all(0 < size <= fsops.COPY_CHUNK_SIZE for size in seen)


def test_hash_file_is_streaming(tmp_path: Path) -> None:
    content = b"a" * (fsops.COPY_CHUNK_SIZE + 123)
    path = tmp_path / "big"
    path.write_bytes(content)
    seen: list[int] = []
    assert fsops.hash_file(path, on_bytes=seen.append) == xxhash.xxh3_128(
        content
    ).hexdigest()
    assert sum(seen) == len(content)
    assert all(0 < size <= fsops.COPY_CHUNK_SIZE for size in seen)
    assert len(seen) >= 2


def test_hash_file_cancel(tmp_path: Path) -> None:
    path = tmp_path / "data"
    path.write_bytes(b"x" * 100)
    token = CancelToken()
    token.cancel()
    with pytest.raises(Cancelled):
        fsops.hash_file(path, cancel=token)

    token = CancelToken()
    with pytest.raises(Cancelled):
        fsops.hash_file(path, cancel=token, on_bytes=lambda n: token.cancel())


def test_hash_file_errors_and_no_follow(tmp_path: Path) -> None:
    with pytest.raises(FileNotFoundError):
        fsops.hash_file(tmp_path / "missing")

    target = tmp_path / "target"
    target.write_bytes(b"data")
    link = tmp_path / "link"
    link.symlink_to(target)
    with pytest.raises(OSError) as excinfo:
        fsops.hash_file(link)
    assert excinfo.value.errno == errno.ELOOP
