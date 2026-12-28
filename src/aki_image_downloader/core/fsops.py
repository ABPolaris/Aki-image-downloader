"""底层文件操作。

全部基于目录句柄（*at 系列），不跟随符号链接；落盘前 fsync。
导入对目标目录的所有写入都经过这里，保证"不覆盖、不写源盘"。
"""

from __future__ import annotations

from collections.abc import Callable
from pathlib import Path

from .cancel import CancelToken

COPY_CHUNK_SIZE = 4 * 1024 * 1024  # 流式复制的固定缓冲区大小（6）


def open_dir_nofollow(path: Path) -> int:
    """打开目录，返回 fd。path 的最后一级是符号链接时抛 OSError（ELOOP）。"""
    raise NotImplementedError


def open_subdir_nofollow(parent_fd: int, name: str) -> int:
    """在 parent_fd 下按名字打开子目录（O_DIRECTORY | O_NOFOLLOW | O_CLOEXEC）。

    name 不是目录、是符号链接或不存在时抛 OSError。
    """
    raise NotImplementedError


def mkdir_at(parent_fd: int, name: str) -> None:
    """在 parent_fd 下创建子目录。已存在且是目录时不做任何事；已存在但不是目录时抛 FileExistsError。"""
    raise NotImplementedError


def same_filesystem(fd: int, st_dev: int) -> bool:
    """fd 指向的对象是否位于 st_dev 这个文件系统上。"""
    raise NotImplementedError


def fsync_dir(fd: int) -> None:
    raise NotImplementedError


def create_file_at(dir_fd: int, name: str, mode: int = 0o600) -> int:
    """在 dir_fd 下独占创建文件（O_CREAT | O_EXCL | O_WRONLY | O_NOFOLLOW），返回可写 fd。

    同名条目已存在时抛 FileExistsError，不覆盖。
    """
    raise NotImplementedError


def set_mtime(fd: int, mtime_ns: int) -> None:
    """设置 fd 指向文件的 atime/mtime。"""
    raise NotImplementedError


def rename_noreplace_at(dir_fd: int, src: str, dst: str) -> None:
    """在同一个目录内把 src 改名为 dst，目标已存在时抛 FileExistsError 且不覆盖（4.6）。

    依次尝试：renameat2(RENAME_NOREPLACE) → link + unlink → "先检查再改名"。
    最后一种只在目标文件系统不支持前两种时使用，是"不覆盖"唯一的例外。
    """
    raise NotImplementedError


def unlink_at(dir_fd: int, name: str) -> None:
    raise NotImplementedError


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
    raise NotImplementedError


def hash_file(
    path: Path,
    *,
    cancel: CancelToken | None = None,
    on_bytes: Callable[[int], None] | None = None,
) -> str:
    """整读文件算内容哈希（xxh3_128，十六进制），用于哈希校验（4.6、4.7）。"""
    raise NotImplementedError
