"""目标路径的校验与写入时绑定（4.5）。

三条防线：
- 逐级校验：从目标根开始逐级打开目录（不跟随符号链接），每打开一级都校验它与目标卷是同一个文件系统，
  通过后才创建下一级。
- 写入时绑定：导入全程持有目标根目录的句柄；每次创建目录、创建临时文件、改名之前再校验一次，
  不一致立即中止整批。
- 目标卷标识：设置目标时记下，导入开始前、启动时、目标卷挂载或拔出时重新解析并比对。
"""

from __future__ import annotations

import errno
import os
import stat
from pathlib import Path

from . import fsops, mounts
from .models import SourceDevice, TargetStatus, VolumeIdentity

# 这些错误通常意味着目标卷已经不可访问（设备拔出、文件系统失效），按"中止整批"处理。
_TARGET_LOST_ERRNOS = frozenset(
    errno
    for errno in (
        getattr(errno, "ENODEV", None),
        getattr(errno, "ENXIO", None),
        getattr(errno, "ENOMEDIUM", None),
        getattr(errno, "ESTALE", None),
        getattr(errno, "EIO", None),
    )
    if errno is not None
)


class TargetError(Exception):
    """目标目录相关的错误基类。"""


class TargetLostError(TargetError):
    """目标卷不可访问，或当前目录与目标卷不在同一个文件系统：导入应立即中止整批（4.5、4.7）。"""


class TargetDirError(TargetError):
    """某一级目录是符号链接、嵌套挂载点或与目标卷不在同一个文件系统：要写入该目录的文件按失败处理（4.5）。"""


class NameOccupiedError(TargetError):
    """落盘时目标名已被别的程序占用：该文件按失败处理，删除临时文件，不临时改名（4.6）。"""


def identify_volume(path: Path) -> VolumeIdentity | None:
    """path 所在文件系统的标识：取最深的已存在祖先目录所在的文件系统（mounts.find_mount）。

    UUID 缺失或全 0 时 total_bytes 记总容量，否则为 None。
    实现上委托给 devices.volume_identity（在里面按需延迟导入 devices，测试里可以
    monkeypatch devices.volume_identity）。
    """
    # 延迟导入：devices 依赖 udisks2，测试里替换掉时不需要加载它。
    from . import devices

    return devices.volume_identity(path)


def volume_matches(expected: VolumeIdentity, actual: VolumeIdentity) -> bool:
    """比较两个目标卷标识（挂载点、文件系统类型、UUID、卷标；UUID 缺失时再比总容量）。"""
    if os.path.normpath(expected.mount_point) != os.path.normpath(actual.mount_point):
        return False
    if expected.fs_type.casefold() != actual.fs_type.casefold():
        return False
    if expected.label != actual.label:
        return False
    if (expected.uuid is None) != (actual.uuid is None):
        return False
    if expected.uuid is not None:
        return expected.uuid.casefold() == actual.uuid.casefold()
    # UUID 缺失或全 0：再比总容量，区分同卷标、同类型但容量不同的盘
    return expected.total_bytes == actual.total_bytes


def _deepest_existing_dir(path: Path) -> Path | None:
    """path 本身或最深的已存在祖先是目录时返回它；某一级已存在的组件不是目录时返回 None。"""
    candidate = Path(os.path.abspath(os.fspath(path)))
    while True:
        if os.path.lexists(candidate):
            return candidate if os.path.isdir(candidate) else None
        parent = candidate.parent
        if parent == candidate:
            return None
        candidate = parent


def _is_writable_dir(path: Path) -> bool:
    kwargs: dict[str, object] = {}
    if os.access in os.supports_effective_ids:
        kwargs["effective_ids"] = True
    return os.access(path, os.W_OK | os.X_OK, **kwargs)  # type: ignore[arg-type]


def check_target(
    path: Path,
    expected: VolumeIdentity | None,
    source: SourceDevice | None = None,
) -> TargetStatus:
    """校验目标目录（4.5）。用于设置目标时、导入开始前、启动时、目标卷挂载或拔出时。

    依次判断：目录本身是符号链接 → IS_SYMLINK；与来源同一分区（按块设备）→ SAME_AS_SOURCE；
    卷标识与 expected 不一致 → NOT_MOUNTED（当前路径不在任何有效卷上）或 CHANGED（换了盘）；
    不可写 → NOT_WRITABLE。expected 为 None 表示还没设置过目标，不比较卷标识。
    本函数不创建任何目录。
    """
    path = Path(path)
    try:
        st: os.stat_result | None = os.lstat(path)
    except (FileNotFoundError, NotADirectoryError):
        st = None
    except OSError:
        st = None
    if st is not None and stat.S_ISLNK(st.st_mode):
        return TargetStatus.IS_SYMLINK

    if source is not None and source.block_device:
        target_block = mounts.block_device_of(path)
        if target_block and os.path.realpath(target_block) == os.path.realpath(
            source.block_device
        ):
            return TargetStatus.SAME_AS_SOURCE

    if expected is not None:
        actual = identify_volume(path)
        if actual is None:
            return TargetStatus.NOT_MOUNTED
        if not volume_matches(expected, actual):
            return TargetStatus.CHANGED

    if st is not None:
        if not stat.S_ISDIR(st.st_mode):
            return TargetStatus.NOT_WRITABLE
        writable_dir: Path | None = path
    else:
        writable_dir = _deepest_existing_dir(path)
        if writable_dir is None:
            return TargetStatus.NOT_WRITABLE
    if not _is_writable_dir(writable_dir):
        return TargetStatus.NOT_WRITABLE
    return TargetStatus.OK


class TargetRoot:
    """导入期间持有的目标根目录（4.5 写入时绑定）。

    用作上下文管理器：open() 打开目标根句柄并校验它与 volume 是同一个文件系统，
    close() 关闭。list_dir / stat / path_of 只读，不创建任何东西；
    ensure_dir / create_temp / finalize 是写入，每次操作前都重新校验当前目录与目标卷是同一文件系统；
    ensure_dir 返回绝对路径，不保留目录句柄。
    """

    def __init__(self, root: Path, volume: VolumeIdentity) -> None:
        self.root = Path(os.path.abspath(os.fspath(root)))
        self.volume = volume
        self._fd: int | None = None
        self._dev: int | None = None

    def __enter__(self) -> TargetRoot:
        self.open()
        return self

    def __exit__(self, *exc: object) -> None:
        self.close()

    def open(self) -> None:
        """打开目标根目录句柄。目标根不存在时连同父目录一起创建；是符号链接、不在 volume 上或不可写时抛 TargetError。"""
        if self._fd is not None:
            return
        root = self.root
        try:
            st: os.stat_result | None = os.lstat(root)
        except FileNotFoundError:
            st = None
        except OSError as exc:
            raise TargetError(f"无法访问目标目录：{exc}") from exc
        if st is not None:
            if stat.S_ISLNK(st.st_mode):
                raise TargetError("目标目录是符号链接，不能作为目标")
            if not stat.S_ISDIR(st.st_mode):
                raise TargetError("目标路径不是目录")

        self._check_volume(root)

        if st is None:
            try:
                fd = self._open_missing_root()
            except TargetError:
                raise
            except OSError as exc:
                raise TargetError(f"无法创建目标目录：{exc}") from exc
            try:
                # 创建后再确认一次：避免校验后目标卷被拔掉，目录建到了别的文件系统上
                self._check_volume(root)
            except BaseException:
                os.close(fd)
                raise
        else:
            try:
                fd = fsops.open_dir_nofollow(root)
            except OSError as exc:
                raise TargetError(f"无法打开目标目录：{exc}") from exc
        try:
            writable = _is_writable_dir(root)
        except OSError:
            writable = False
        if not writable:
            os.close(fd)
            raise TargetError("目标目录不可写")
        try:
            dev = os.fstat(fd).st_dev
        except OSError as exc:
            os.close(fd)
            raise TargetError(f"无法读取目标目录信息：{exc}") from exc
        self._fd = fd
        self._dev = dev

    def _open_missing_root(self) -> int:
        """目标根不存在时，从文件系统根逐级用 *at 打开/创建它，返回打开目标的 fd。

        不跟随任何符号链接：已有组件里的符号链接、非目录都会抛 TargetError，且不创建任何东西。
        从第一个缺失的层级开始逐级 mkdir + open，并校验新目录与最深已存在祖先的 st_dev 一致。
        """
        anchor = self.root.anchor or "/"
        try:
            current = fsops.open_dir_nofollow(Path(anchor))
        except OSError as exc:
            raise TargetError(f"无法打开目标路径的根目录：{exc}") from exc
        creation_dev: int | None = None
        try:
            for part in self.root.parts[1:]:
                try:
                    child = fsops.open_subdir_nofollow(current, part)
                except FileNotFoundError:
                    if creation_dev is None:
                        creation_dev = os.fstat(current).st_dev
                    try:
                        fsops.mkdir_at(current, part)
                    except FileExistsError as exc:
                        raise TargetError(
                            f"目标路径被非目录条目占用：{part}"
                        ) from exc
                    except OSError as exc:
                        raise TargetError(f"无法创建目标目录：{exc}") from exc
                    try:
                        child = fsops.open_subdir_nofollow(current, part)
                    except OSError as exc:
                        raise TargetError(f"无法打开目标目录：{exc}") from exc
                except OSError as exc:
                    raise TargetError(
                        f"目标路径不是目录或包含符号链接：{part}"
                    ) from exc

                if creation_dev is not None and not fsops.same_filesystem(
                    child, creation_dev
                ):
                    os.close(child)
                    raise TargetError(
                        "新建的目标目录不在目标卷上（进入了其他文件系统）"
                    )
                os.close(current)
                current = child
            return current
        except BaseException:
            try:
                os.close(current)
            except OSError:
                pass
            raise

    def _check_volume(self, path: Path) -> None:
        try:
            actual = identify_volume(path)
        except OSError as exc:
            raise TargetError(f"无法识别目标卷：{exc}") from exc
        if actual is None:
            raise TargetError("目标目录不在任何已挂载的文件系统上")
        if not volume_matches(self.volume, actual):
            raise TargetError("目标目录不在目标卷上（目标盘未挂载或已更换）")

    def close(self) -> None:
        if self._fd is not None:
            try:
                os.close(self._fd)
            except OSError:
                pass
            self._fd = None
        self._dev = None

    def is_valid(self) -> bool:
        """目标根是否仍在、且与目标卷是同一个文件系统（供界面轮询）。"""
        if self._fd is None or self._dev is None:
            return False
        try:
            opened = os.fstat(self._fd)
            path_stat = os.lstat(self.root)
        except OSError:
            return False
        if not stat.S_ISDIR(path_stat.st_mode):
            return False
        # 以打开时的目标根为准：同一个 st_dev 且还是同一个目录（未被删除后重建）
        return (
            opened.st_dev == self._dev
            and path_stat.st_dev == self._dev
            and opened.st_ino == path_stat.st_ino
        )

    # ---------------------------------------------------------------- 只读操作

    def _rel_parts(self, rel_dir: str) -> list[str]:
        if rel_dir in ("", "."):
            return []
        if rel_dir.startswith("/") or "\0" in rel_dir:
            raise TargetDirError(f"目标子目录不合法：{rel_dir!r}")
        parts = rel_dir.split("/")
        if any(part in ("", ".", "..") for part in parts):
            raise TargetDirError(f"目标子目录不合法：{rel_dir!r}")
        return parts

    @staticmethod
    def _check_single_name(name: str) -> None:
        if not name or name in (".", "..") or "/" in name or "\0" in name:
            raise TargetDirError(f"目标文件名不合法：{name!r}")

    def list_dir(self, rel_dir: str) -> dict[str, os.stat_result] | None:
        """列出子目录里的条目：{实际文件名: lstat 结果}（目录、符号链接、特殊文件也在内）。

        目录不存在时返回 None。rel_dir 的任何一级是符号链接或不在目标卷上时也返回 None，
        绝不跟随、绝不进入别的文件系统。
        """
        if self._fd is None or not self.is_valid():
            return None
        try:
            parts = self._rel_parts(rel_dir)
        except TargetDirError:
            return None
        try:
            fd = self._resolve_dir(parts, create=False)
        except TargetError:
            return None
        result: dict[str, os.stat_result] = {}
        try:
            with os.scandir(fd) as entries:
                for entry in entries:
                    try:
                        result[entry.name] = entry.stat(follow_symlinks=False)
                    except FileNotFoundError:
                        # 列目录和 stat 之间条目消失：跳过
                        continue
                    except OSError:
                        return None
        except OSError:
            return None
        finally:
            os.close(fd)
        return result

    def stat(self, rel_dir: str, name: str) -> os.stat_result | None:
        """子目录里某个名字的 lstat 结果；不存在时返回 None。"""
        if self._fd is None or not self.is_valid():
            return None
        try:
            self._check_single_name(name)
            parts = self._rel_parts(rel_dir)
        except TargetDirError:
            return None
        try:
            fd = self._resolve_dir(parts, create=False)
        except TargetError:
            return None
        try:
            return os.stat(name, dir_fd=fd, follow_symlinks=False)
        except FileNotFoundError:
            return None
        except OSError:
            return None
        finally:
            os.close(fd)

    def path_of(self, rel_dir: str, name: str) -> Path:
        """子目录里某个名字的绝对路径（只用于读取目标里已有的文件：EXIF、哈希）。"""
        if rel_dir:
            return self.root / rel_dir / name
        return self.root / name

    # ---------------------------------------------------------------- 目录遍历

    def _require_open(self) -> None:
        if self._fd is None or self._dev is None:
            raise TargetError("目标根尚未打开")

    def _require_alive(self) -> None:
        if not self.is_valid():
            raise TargetLostError("目标卷不可访问")

    @staticmethod
    def _lost_error(exc: OSError) -> TargetLostError | None:
        if exc.errno in _TARGET_LOST_ERRNOS:
            return TargetLostError(f"目标卷不可访问：{exc}")
        return None

    def _resolve_dir(self, parts: list[str], *, create: bool) -> int:
        """从目标根逐级打开目录，返回拥有所有权的 fd。

        每一级都不跟随符号链接，并校验与打开时的目标根是同一个文件系统。
        create=True 时逐级创建不存在的目录（每级创建前重新校验）。
        """
        self._require_open()
        assert self._fd is not None
        assert self._dev is not None
        current = os.dup(self._fd)
        try:
            for part in parts:
                # 当前目录绑定校验（写入时绑定）
                if not fsops.same_filesystem(current, self._dev):
                    raise TargetLostError("当前目录与目标卷不在同一个文件系统")
                try:
                    child = fsops.open_subdir_nofollow(current, part)
                except FileNotFoundError:
                    if not create:
                        raise TargetDirError(f"目标子目录不存在：{part}") from None
                    # 创建任何一级之前再校验一次目标根和目标卷
                    if not self.is_valid():
                        raise TargetLostError("目标卷不可访问") from None
                    if not fsops.same_filesystem(current, self._dev):
                        raise TargetLostError("当前目录与目标卷不在同一个文件系统")
                    try:
                        fsops.mkdir_at(current, part)
                    except FileExistsError as exc:
                        raise TargetDirError(
                            f"目标子目录的路径被非目录条目占用：{part}"
                        ) from exc
                    except OSError as exc:
                        lost = self._lost_error(exc)
                        if lost is not None:
                            raise lost from exc
                        raise
                    try:
                        child = fsops.open_subdir_nofollow(current, part)
                    except OSError as exc:
                        lost = self._lost_error(exc)
                        if lost is not None:
                            raise lost from exc
                        raise TargetDirError(
                            f"无法打开目标子目录：{part}"
                        ) from exc
                except OSError as exc:
                    lost = self._lost_error(exc)
                    if lost is not None:
                        raise lost from exc
                    raise TargetDirError(
                        f"无法打开目标子目录（不是目录、是符号链接或已更换）：{part}"
                    ) from exc

                # 新打开的目录必须与目标根在同一个文件系统（嵌套挂载点/符号链接在这里被拒绝）
                if not fsops.same_filesystem(child, self._dev):
                    os.close(child)
                    raise TargetDirError(
                        f"目标子目录不在目标卷上（嵌套挂载点或符号链接）：{part}"
                    )
                os.close(current)
                current = child
            if not fsops.same_filesystem(current, self._dev):
                raise TargetLostError("当前目录与目标卷不在同一个文件系统")
            return current
        except BaseException:
            try:
                os.close(current)
            except OSError:
                pass
            raise

    # ---------------------------------------------------------------- 写操作

    def ensure_dir(self, rel_dir: str) -> Path:
        """逐级校验并创建子目录，返回该目录的绝对路径（目录句柄在返回前关闭）。

        从目标根开始逐级打开（不跟随符号链接），每级校验与目标卷同一文件系统，通过后才创建下一级。
        任何一级是符号链接、嵌套挂载点或与目标卷不在同一个文件系统时抛 TargetDirError；
        目标卷整体不可访问时抛 TargetLostError。
        """
        self._require_open()
        self._require_alive()
        parts = self._rel_parts(rel_dir)
        fd = self._resolve_dir(parts, create=True)
        os.close(fd)
        return self.root / rel_dir if rel_dir else self.root

    def create_temp(self, rel_dir: str, temp_name: str) -> int:
        """在子目录里独占创建临时文件，返回可写 fd。rel_dir 必须已经 ensure_dir 过。"""
        self._require_open()
        self._require_alive()
        self._check_single_name(temp_name)
        parts = self._rel_parts(rel_dir)
        fd = self._resolve_dir(parts, create=False)
        try:
            return fsops.create_file_at(fd, temp_name)
        except OSError as exc:
            lost = self._lost_error(exc)
            if lost is not None:
                raise lost from exc
            raise
        finally:
            os.close(fd)

    def remove_temp(self, rel_dir: str, temp_name: str) -> None:
        """删除临时文件；不存在时忽略。"""
        self._require_open()
        self._require_alive()
        self._check_single_name(temp_name)
        try:
            parts = self._rel_parts(rel_dir)
        except TargetDirError:
            return
        try:
            fd = self._resolve_dir(parts, create=False)
        except TargetDirError:
            # 目录不存在或路径已不是目标卷上的目录：没有可删的临时文件，也绝不跟随
            return
        try:
            try:
                fsops.unlink_at(fd, temp_name)
            except FileNotFoundError:
                return
            except OSError as exc:
                lost = self._lost_error(exc)
                if lost is not None:
                    raise lost from exc
                raise
        finally:
            os.close(fd)

    def finalize(self, rel_dir: str, temp_name: str, final_name: str) -> None:
        """把临时文件用不覆盖的原子操作改成正式文件名，然后对所在目录 fsync（4.6、4.7）。

        目标名已被占用时抛 NameOccupiedError，临时文件保持原样，由调用方删除。
        """
        self._require_open()
        self._require_alive()
        self._check_single_name(temp_name)
        self._check_single_name(final_name)
        parts = self._rel_parts(rel_dir)
        fd = self._resolve_dir(parts, create=False)
        try:
            try:
                fsops.rename_noreplace_at(fd, temp_name, final_name)
            except FileExistsError as exc:
                raise NameOccupiedError(
                    f"目标名已被占用：{final_name}"
                ) from exc
            except OSError as exc:
                lost = self._lost_error(exc)
                if lost is not None:
                    raise lost from exc
                raise
            try:
                fsops.fsync_dir(fd)
            except OSError as exc:
                lost = self._lost_error(exc)
                if lost is not None:
                    raise lost from exc
                raise
        finally:
            os.close(fd)

    def free_bytes(self) -> int:
        """目标卷的剩余空间。"""
        self._require_open()
        assert self._fd is not None
        try:
            st = os.fstatvfs(self._fd)
        except OSError as exc:
            lost = self._lost_error(exc)
            if lost is not None:
                raise lost from exc
            raise TargetError(f"无法读取目标卷剩余空间：{exc}") from exc
        return st.f_bavail * st.f_frsize
