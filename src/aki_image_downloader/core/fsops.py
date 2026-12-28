"""底层文件操作。

全部基于目录句柄（*at 系列），不跟随符号链接；落盘前 fsync。
导入对目标目录的所有写入都经过这里，保证"不覆盖、不写源盘"。
"""

from __future__ import annotations

import ctypes
import errno
import os
import platform
import stat
from collections.abc import Callable
from pathlib import Path

import xxhash

from .cancel import CancelToken

COPY_CHUNK_SIZE = 4 * 1024 * 1024  # 流式复制的固定缓冲区大小（6）

_RENAME_NOREPLACE = 1  # linux/fs.h 的 RENAME_NOREPLACE

# renameat2 的系统调用号（libc 没有 renameat2 符号时使用）
_RENAMEAT2_SYSCALLS: dict[str, int] = {
    "x86_64": 316,
    "amd64": 316,
    "aarch64": 276,
    "arm64": 276,
    "riscv64": 276,
    "i386": 353,
    "i686": 353,
    "armv6l": 382,
    "armv7l": 382,
    "ppc64": 357,
    "ppc64le": 357,
    "s390x": 347,
    "loongarch64": 437,
}

# renameat2 返回这些错误说明内核或文件系统不支持 RENAME_NOREPLACE，可以回退。
_RENAMEAT2_UNSUPPORTED = frozenset(
    {errno.ENOSYS, errno.EINVAL, errno.EOPNOTSUPP, errno.ENOTSUP}
)
# link 返回这些错误说明目标文件系统不支持硬链接（FAT/exFAT 等），可以回退。
_LINK_UNSUPPORTED = frozenset(
    {
        errno.EPERM,
        errno.ENOSYS,
        errno.EINVAL,
        errno.EOPNOTSUPP,
        errno.ENOTSUP,
        errno.EMLINK,
    }
)

_UNSET = object()
_renameat2_impl: object = _UNSET


def _load_renameat2_impl() -> Callable[[int, bytes, bytes], int] | None:
    """找到 libc 的 renameat2；没有符号时用 syscall 按系统调用号调用。

    返回 callable(dir_fd, src_bytes, dst_bytes) -> int（成功 0，失败 -1 并设置 errno）。
    找不到任何实现时返回 None。
    """
    try:
        libc = ctypes.CDLL(None, use_errno=True)
    except OSError:
        return None

    symbol = getattr(libc, "renameat2", None)
    if symbol is not None:
        symbol.argtypes = [
            ctypes.c_int,
            ctypes.c_char_p,
            ctypes.c_int,
            ctypes.c_char_p,
            ctypes.c_uint,
        ]
        symbol.restype = ctypes.c_int

        def _call_symbol(dir_fd: int, src: bytes, dst: bytes) -> int:
            # glibc 的 renameat2 有两个目录 fd（旧路径和新路径各一个），同一目录内传两次
            return int(
                symbol(dir_fd, src, dir_fd, dst, _RENAME_NOREPLACE)
            )

        return _call_symbol

    syscall = getattr(libc, "syscall", None)
    sysno = _RENAMEAT2_SYSCALLS.get(platform.machine().lower())
    if syscall is None or sysno is None:
        return None
    syscall.restype = ctypes.c_long

    def _call_syscall(dir_fd: int, src: bytes, dst: bytes) -> int:
        # 显式包装每个参数，避免变参函数的默认 c_int 转换截断指针。
        return int(
            syscall(
                ctypes.c_long(sysno),
                ctypes.c_int(dir_fd),
                ctypes.c_char_p(src),
                ctypes.c_int(dir_fd),
                ctypes.c_char_p(dst),
                ctypes.c_uint(_RENAME_NOREPLACE),
            )
        )

    return _call_syscall


def _get_renameat2_impl() -> Callable[[int, bytes, bytes], int] | None:
    global _renameat2_impl
    if _renameat2_impl is _UNSET:
        _renameat2_impl = _load_renameat2_impl()
    return _renameat2_impl  # type: ignore[return-value]


def _renameat2(dir_fd: int, src: str, dst: str) -> bool:
    """尝试 renameat2(RENAME_NOREPLACE)。

    成功返回 True；内核或文件系统不支持返回 False；目标已存在抛 FileExistsError；
    其他错误抛 OSError。
    """
    impl = _get_renameat2_impl()
    if impl is None:
        return False
    ctypes.set_errno(0)
    result = impl(dir_fd, os.fsencode(src), os.fsencode(dst))
    if result == 0:
        return True
    error = ctypes.get_errno() or errno.EINVAL
    if error == errno.EEXIST:
        raise FileExistsError(error, os.strerror(error), src)
    if error in _RENAMEAT2_UNSUPPORTED:
        return False
    raise OSError(error, os.strerror(error), src)


def _link_unlink_at(dir_fd: int, src: str, dst: str) -> bool:
    """尝试 link + unlink。不支持硬链接时返回 False；目标已存在抛 FileExistsError。"""
    try:
        os.link(
            src,
            dst,
            src_dir_fd=dir_fd,
            dst_dir_fd=dir_fd,
            follow_symlinks=False,
        )
    except FileExistsError:
        raise
    except OSError as exc:
        if exc.errno in _LINK_UNSUPPORTED:
            return False
        raise
    try:
        os.unlink(src, dir_fd=dir_fd)
    except OSError:
        # 回滚刚建立的硬链接，避免同一个文件留下两个名字
        try:
            os.unlink(dst, dir_fd=dir_fd)
        except OSError:
            pass
        raise
    return True


def _check_then_rename(dir_fd: int, src: str, dst: str) -> None:
    """最后的回退：先 lstat 检查，再 rename。检查和改名之间存在极短窗口。"""
    try:
        os.stat(dst, dir_fd=dir_fd, follow_symlinks=False)
    except FileNotFoundError:
        pass
    else:
        raise FileExistsError(errno.EEXIST, os.strerror(errno.EEXIST), dst)
    os.rename(src, dst, src_dir_fd=dir_fd, dst_dir_fd=dir_fd)


def open_dir_nofollow(path: Path) -> int:
    """打开目录，返回 fd。path 的最后一级是符号链接时抛 OSError（ELOOP）。"""
    try:
        return os.open(
            path,
            os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW | os.O_CLOEXEC,
        )
    except OSError as exc:
        # 同时带 O_DIRECTORY 和 O_NOFOLLOW 时 Linux 对符号链接可能返回 ENOTDIR，
        # 这里统一成合同约定的 ELOOP。
        if exc.errno == errno.ENOTDIR:
            try:
                st = os.lstat(path)
            except OSError:
                pass
            else:
                if stat.S_ISLNK(st.st_mode):
                    raise OSError(
                        errno.ELOOP, os.strerror(errno.ELOOP), os.fspath(path)
                    ) from None
        raise


def open_subdir_nofollow(parent_fd: int, name: str) -> int:
    """在 parent_fd 下按名字打开子目录（O_DIRECTORY | O_NOFOLLOW | O_CLOEXEC）。

    name 不是目录、是符号链接或不存在时抛 OSError。
    """
    try:
        return os.open(
            name,
            os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW | os.O_CLOEXEC,
            dir_fd=parent_fd,
        )
    except OSError as exc:
        if exc.errno == errno.ENOTDIR:
            try:
                st = os.stat(name, dir_fd=parent_fd, follow_symlinks=False)
            except OSError:
                pass
            else:
                if stat.S_ISLNK(st.st_mode):
                    raise OSError(
                        errno.ELOOP, os.strerror(errno.ELOOP), name
                    ) from None
        raise


def mkdir_at(parent_fd: int, name: str) -> None:
    """在 parent_fd 下创建子目录。已存在且是目录时不做任何事；已存在但不是目录时抛 FileExistsError。"""
    while True:
        try:
            os.mkdir(name, dir_fd=parent_fd)
            return
        except FileExistsError:
            try:
                st = os.stat(name, dir_fd=parent_fd, follow_symlinks=False)
            except FileNotFoundError:
                # 竞态：刚消失，重试创建
                continue
            if stat.S_ISDIR(st.st_mode):
                return
            raise FileExistsError(
                errno.EEXIST, os.strerror(errno.EEXIST), name
            ) from None


def same_filesystem(fd: int, st_dev: int) -> bool:
    """fd 指向的对象是否位于 st_dev 这个文件系统上。"""
    return os.fstat(fd).st_dev == st_dev


def fsync_dir(fd: int) -> None:
    os.fsync(fd)


def create_file_at(dir_fd: int, name: str, mode: int = 0o600) -> int:
    """在 dir_fd 下独占创建文件（O_CREAT | O_EXCL | O_WRONLY | O_NOFOLLOW），返回可写 fd。

    同名条目已存在时抛 FileExistsError，不覆盖。
    """
    return os.open(
        name,
        os.O_CREAT | os.O_EXCL | os.O_WRONLY | os.O_NOFOLLOW | os.O_CLOEXEC,
        mode,
        dir_fd=dir_fd,
    )


def set_mtime(fd: int, mtime_ns: int) -> None:
    """设置 fd 指向文件的 atime/mtime。"""
    os.utime(fd, ns=(mtime_ns, mtime_ns))


def rename_noreplace_at(dir_fd: int, src: str, dst: str) -> None:
    """在同一个目录内把 src 改名为 dst，目标已存在时抛 FileExistsError 且不覆盖（4.6）。

    依次尝试：renameat2(RENAME_NOREPLACE) → link + unlink → "先检查再改名"。
    最后一种只在目标文件系统不支持前两种时使用，是"不覆盖"唯一的例外。
    """
    if _renameat2(dir_fd, src, dst):
        return
    if _link_unlink_at(dir_fd, src, dst):
        return
    _check_then_rename(dir_fd, src, dst)


def unlink_at(dir_fd: int, name: str) -> None:
    os.unlink(name, dir_fd=dir_fd)


def copy_fd(
    src_fd: int,
    dst_fd: int,
    *,
    cancel: CancelToken | None = None,
    on_bytes: Callable[[int], None] | None = None,
    hasher: Callable[[bytes], None] | None = None,
    chunk_size: int = COPY_CHUNK_SIZE,
) -> int:
    """把 src_fd 的内容流式复制到 dst_fd，返回复制的字节数。

    不在内存里缓存完整文件。取消时抛 core.cancel.Cancelled。
    on_bytes(本次新增的字节数) 用来报告进度。
    hasher(从源读到的每个数据块) 用来边读边算源文件的哈希（4.7：这一步不额外读源盘）。
    """
    if chunk_size <= 0:
        raise ValueError("chunk_size 必须大于 0")
    total = 0
    while True:
        if cancel is not None:
            cancel.check()
        data = os.read(src_fd, chunk_size)
        if not data:
            break
        if hasher is not None:
            hasher(data)
        view = memoryview(data)
        while view:
            written = os.write(dst_fd, view)
            if written <= 0:
                raise OSError(errno.EIO, "写入目标文件失败")
            view = view[written:]
        total += len(data)
        if on_bytes is not None:
            on_bytes(len(data))
    return total


def hash_file(
    path: Path,
    *,
    cancel: CancelToken | None = None,
    on_bytes: Callable[[int], None] | None = None,
) -> str:
    """整读文件算内容哈希（xxh3_128，十六进制），用于哈希校验（4.6、4.7）。"""
    hasher = xxhash.xxh3_128()
    fd = os.open(
        path,
        os.O_RDONLY | os.O_NOFOLLOW | os.O_CLOEXEC,
    )
    try:
        while True:
            if cancel is not None:
                cancel.check()
            data = os.read(fd, COPY_CHUNK_SIZE)
            if not data:
                break
            hasher.update(data)
            if on_bytes is not None:
                on_bytes(len(data))
    finally:
        os.close(fd)
    return hasher.hexdigest()
