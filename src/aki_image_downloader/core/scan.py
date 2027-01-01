"""扫描：按扫描范围找文件，读取拍摄时间（4.1、6）。

扫描分两步，各有进度和取消：① 查找文件；② 并行读取拍摄时间。
每次选择设备都重新遍历目录（很快），把结果与扫描缓存比对：路径、大小、mtime 都没变的文件
复用缓存里的原始时间戳，不重读元数据；新增的或变了的读取元数据并更新缓存；
缓存里有而本次没遇到的丢弃。force=True（"重新扫描"）忽略缓存，全部重读。
"""

from __future__ import annotations

import logging
import os
import stat as stat_module
from collections.abc import Callable, Mapping, Sequence
from dataclasses import dataclass
from enum import Enum
from pathlib import Path
from typing import TYPE_CHECKING

from . import capture_time, formats, sidecars as sidecars_module
from .cancel import Cancelled, CancelToken
from .models import (
    DeviceCacheMode,
    FileEntry,
    MediaFile,
    MediaKind,
    RawTime,
    ScanScope,
    ScanScopeKind,
    SourceDevice,
)
from .scan_cache import CacheEntry, ScanCache

if TYPE_CHECKING:
    from ..metadata import TimeReader

logger = logging.getLogger(__name__)

# 常见目录（4.1）：目录名不区分大小写，命中即完整递归其内容
CAMERA_DIRS: tuple[str, ...] = ("DCIM", "M4ROOT", "MP_ROOT", "AVCHD", "BDMV", "PRIVATE")
COMMON_DIRS: tuple[str, ...] = (
    "PICTURES", "PICTURE", "PHOTOS", "PHOTO", "IMAGES", "MOVIES", "MOVIE", "VIDEO", "VIDEOS",
    "CAMERA", "照片", "图片", "视频", "相机",
)
# 任意深度都要跳过的目录（4.1）
SKIP_DIRS: tuple[str, ...] = (
    ".Trashes", ".Spotlight-V100", ".fseventsd", "System Volume Information", "LOST.DIR",
    "$RECYCLE.BIN", "node_modules", ".git",
)
# 只在来源是内置根分区时按根路径跳过的系统目录（4.1）
SYSTEM_DIRS: tuple[str, ...] = (
    "/usr", "/lib", "/lib64", "/var", "/opt", "/snap", "/nix", "/boot", "/efi", "/proc",
    "/sys", "/dev", "/run", "/tmp", "/srv",
)

_COMMON_DIR_NAMES = frozenset(name.casefold() for name in (*CAMERA_DIRS, *COMMON_DIRS))
_SKIP_DIR_NAMES = frozenset(name.casefold() for name in SKIP_DIRS)
_SYSTEM_DIR_PATHS = frozenset(Path(item) for item in SYSTEM_DIRS)

_FIND_PROGRESS_EVERY = 64
_CANCEL_CHECK_EVERY = 256
_PHOTO_CHUNK_SIZE = 512


class ScanPhase(Enum):
    FIND = "find"  # 查找文件
    READ_TIME = "read_time"  # 读取拍摄时间


@dataclass(frozen=True, slots=True)
class ScanProgress:
    phase: ScanPhase
    done: int
    total: int  # FIND 阶段还不知道总数时为 0


@dataclass(frozen=True, slots=True)
class ScanResult:
    files: list[MediaFile]  # 主文件，未排序
    sidecars: list[FileEntry]  # 扫描到的附属文件（扩展名在 4.2 附属清单内）
    non_media_count: int  # 非媒体文件数（含没有主文件的孤立附属文件）
    dirs_scanned: int = 0
    reused_from_cache: int = 0
    read_metadata: int = 0
    cancelled: bool = False


@dataclass(frozen=True, slots=True)
class _FoundMain:
    path: Path
    rel_path: str
    name: str
    size: int
    mtime_ns: int
    kind: MediaKind


def _entry_stat(entry: os.DirEntry[str]) -> os.stat_result:
    """对目录项做不跟随符号链接的 stat；抽成函数便于测试模拟挂载点。"""
    return entry.stat(follow_symlinks=False)


def _join_rel(rel_dir: str, name: str) -> str:
    return name if not rel_dir else f"{rel_dir}/{name}"


def _system_dir_paths(source: SourceDevice) -> frozenset[Path]:
    """SYSTEM_DIRS 只在来源是内置根分区（挂载点为 "/"）时按根路径跳过（4.1）。"""
    if os.path.abspath(os.fspath(source.mount_point)) == os.sep:
        return _SYSTEM_DIR_PATHS
    return frozenset()


def _emit(on_progress: Callable[[ScanProgress], None] | None, progress: ScanProgress) -> None:
    if on_progress is None:
        return
    try:
        on_progress(progress)
    except Exception:
        logger.exception("扫描进度回调出错")


class _Finder:
    """第一步：按扫描范围遍历，收集主文件、附属文件和非媒体数量。"""

    def __init__(
        self,
        source: SourceDevice,
        on_progress: Callable[[ScanProgress], None] | None,
        cancel: CancelToken | None,
    ) -> None:
        self._mount = Path(os.path.abspath(os.fspath(source.mount_point)))
        self._system_dirs = _system_dir_paths(source)
        self._on_progress = on_progress
        self._cancel = cancel
        self._root_dev = 0
        self._mains: list[_FoundMain] = []
        self._sidecars: list[FileEntry] = []
        self._non_media = 0
        self._dirs_scanned = 0
        self._seen_files: set[str] = set()
        self._included_dirs: set[str] = set()
        self._last_find_emitted = -1

    @property
    def mains(self) -> list[_FoundMain]:
        return self._mains

    @property
    def sidecars(self) -> list[FileEntry]:
        return self._sidecars

    @property
    def non_media(self) -> int:
        return self._non_media

    @property
    def dirs_scanned(self) -> int:
        return self._dirs_scanned

    def run(self, scope: ScanScope) -> bool:
        """执行遍历；挂载点不可访问时返回 False。"""
        try:
            root_info = os.stat(self._mount)
        except OSError:
            return False
        if not stat_module.S_ISDIR(root_info.st_mode):
            return False
        self._root_dev = root_info.st_dev

        if scope.kind in (ScanScopeKind.COMMON, ScanScopeKind.COMMON_PLUS):
            self._traverse(self._mount, "", include_all=False)
        if scope.kind == ScanScopeKind.WHOLE:
            self._traverse(self._mount, "", include_all=True)
        elif scope.kind in (ScanScopeKind.COMMON_PLUS, ScanScopeKind.FOLDER_ONLY):
            extra = self._resolve_extra(scope.extra_rel_path)
            if extra is not None:
                self._traverse(extra[0], extra[1], include_all=True)

        self._emit_find(final=True)
        return True

    def _emit_find(self, *, final: bool = False) -> None:
        count = len(self._mains)
        if not final:
            if count % _FIND_PROGRESS_EVERY != 0 or count == self._last_find_emitted:
                return
        elif count == self._last_find_emitted:
            return
        self._last_find_emitted = count
        _emit(self._on_progress, ScanProgress(ScanPhase.FIND, count, 0))

    def _resolve_extra(self, extra_rel_path: str | None) -> tuple[Path, str] | None:
        """把相对挂载点的子路径解析成实际目录；不合法、是符号链接或跨文件系统时返回 None。"""
        if extra_rel_path is None:
            return None
        raw = extra_rel_path
        if raw in ("", "."):
            return self._mount, ""
        candidate = Path(raw)
        if candidate.is_absolute():
            return None
        parts = [part for part in candidate.parts if part not in ("", ".")]
        if not parts or any(part == ".." for part in parts):
            return None
        current = self._mount
        for part in parts:
            # 隐藏目录和 SKIP_DIRS 在任意深度跳过，用户选中的路径也不例外。
            if part.startswith(".") or part.casefold() in _SKIP_DIR_NAMES:
                return None
            current = current / part
            if self._system_dirs and current in self._system_dirs:
                return None
            try:
                info = os.lstat(current)
            except OSError:
                return None
            if stat_module.S_ISLNK(info.st_mode) or not stat_module.S_ISDIR(info.st_mode):
                return None
            if info.st_dev != self._root_dev:
                return None
        return current, "/".join(parts)

    def _traverse(self, start: Path, start_rel: str, *, include_all: bool) -> None:
        start_key = os.fspath(start)
        if start_key in self._included_dirs:
            return
        if include_all:
            self._included_dirs.add(start_key)
        stack: list[tuple[Path, str, bool]] = [(start, start_rel, include_all)]
        while stack:
            dir_path, rel_dir, include = stack.pop()
            if self._cancel is not None:
                self._cancel.check()
            try:
                with os.scandir(dir_path) as entries:
                    self._dirs_scanned += 1
                    for index, entry in enumerate(entries, 1):
                        if (
                            self._cancel is not None
                            and index % _CANCEL_CHECK_EVERY == 0
                        ):
                            self._cancel.check()
                        self._visit_entry(entry, rel_dir, include, stack)
            except OSError:
                # 单个目录读不了只跳过它，不影响其余部分。
                continue

    def _visit_entry(
        self,
        entry: os.DirEntry[str],
        rel_dir: str,
        include: bool,
        stack: list[tuple[Path, str, bool]],
    ) -> None:
        name = entry.name
        try:
            is_dir = entry.is_dir(follow_symlinks=False)
        except OSError:
            return
        if is_dir:
            if name.startswith(".") or name.casefold() in _SKIP_DIR_NAMES:
                return
            path = Path(entry.path)
            if self._system_dirs and path in self._system_dirs:
                return
            try:
                info = _entry_stat(entry)
            except OSError:
                return
            # 遇到挂载点（st_dev 变化）即停，不跨文件系统。
            if info.st_dev != self._root_dev:
                return
            child_include = include or name.casefold() in _COMMON_DIR_NAMES
            key = os.fspath(path)
            if key in self._included_dirs:
                return
            if child_include:
                self._included_dirs.add(key)
            stack.append((path, _join_rel(rel_dir, name), child_include))
            return

        if not include:
            return
        try:
            is_file = entry.is_file(follow_symlinks=False)
        except OSError:
            return
        if not is_file:
            # 符号链接、特殊文件：跳过，不计数。
            return
        if formats.is_ignored_name(name):
            return
        rel_path = _join_rel(rel_dir, name)
        if rel_path in self._seen_files:
            return
        self._seen_files.add(rel_path)

        kind = formats.classify(name)
        if kind is not None:
            try:
                info = _entry_stat(entry)
            except OSError:
                return
            if info.st_dev != self._root_dev:
                return
            self._mains.append(
                _FoundMain(
                    path=Path(entry.path),
                    rel_path=rel_path,
                    name=name,
                    size=info.st_size,
                    mtime_ns=info.st_mtime_ns,
                    kind=kind,
                )
            )
            self._emit_find()
            return

        if formats.is_sidecar_name(name):
            try:
                info = _entry_stat(entry)
            except OSError:
                return
            if info.st_dev != self._root_dev:
                return
            self._sidecars.append(
                FileEntry(
                    path=Path(entry.path),
                    rel_path=rel_path,
                    name=name,
                    size=info.st_size,
                    mtime_ns=info.st_mtime_ns,
                )
            )
            return

        self._non_media += 1


class Scanner:
    """一台设备的扫描会话。

    mode.persistent=False 时只用会话内（内存）缓存，不读写持久缓存。
    reader 缺省用 metadata.default_reader()。
    扫描只读源设备，绝不写入。
    """

    def __init__(
        self,
        source: SourceDevice,
        mode: DeviceCacheMode,
        *,
        cache: ScanCache | None = None,
        reader: TimeReader | None = None,
    ) -> None:
        self._source = source
        self._mode = mode
        self._cache_store = cache if mode.persistent else None
        self._reader = reader
        self._memory_cache: dict[str, CacheEntry] = {}

    def _reader_or_default(self) -> TimeReader | None:
        if self._reader is None:
            try:
                from ..metadata import default_reader

                self._reader = default_reader()
            except Exception:
                logger.debug("初始化时间读取器失败", exc_info=True)
                return None
        return self._reader

    def scan(
        self,
        scope: ScanScope,
        *,
        force: bool = False,
        on_progress: Callable[[ScanProgress], None] | None = None,
        cancel: CancelToken | None = None,
    ) -> ScanResult:
        """执行一次扫描。取消时抛 core.cancel.Cancelled。

        遍历规则见 4.1：常见目录任意深度匹配；跳过隐藏目录、SKIP_DIRS、符号链接和特殊文件；
        系统目录只在来源是内置根分区时按根路径跳过；遇到挂载点（st_dev 变化）即停，不跨文件系统；
        跳过 formats.is_ignored_name 的文件。原始时间戳的来源顺序见 4.3。
        """
        if cancel is not None:
            cancel.check()

        store: ScanCache | None = None
        if self._mode.persistent:
            store = self._cache_store
            if store is None:
                store = ScanCache()
                self._cache_store = store
            old = {} if force else store.load(self._mode.key)
        else:
            old = {} if force else dict(self._memory_cache)

        finder = _Finder(self._source, on_progress, cancel)
        if not finder.run(scope):
            return ScanResult(files=[], sidecars=[], non_media_count=0, cancelled=False)

        mains = finder.mains
        total = len(mains)
        raw_times: list[RawTime | None] = [None] * total
        needs: list[tuple[int, _FoundMain]] = []
        reused = 0
        for index, item in enumerate(mains):
            entry = old.get(item.rel_path)
            if (
                not force
                and entry is not None
                and entry.size == item.size
                and entry.mtime_ns == item.mtime_ns
            ):
                raw_times[index] = entry.raw_time
                reused += 1
            else:
                needs.append((index, item))

        last_read_emitted = -1

        def emit_read(done: int) -> None:
            nonlocal last_read_emitted
            done = max(0, min(total, done))
            if done == last_read_emitted:
                return
            last_read_emitted = done
            _emit(on_progress, ScanProgress(ScanPhase.READ_TIME, done, total))

        if total > 0:
            emit_read(reused)

        if needs:
            reader = self._reader_or_default()
            photo_needs = [(i, item) for i, item in needs if item.kind != MediaKind.VIDEO]
            video_needs = [(i, item) for i, item in needs if item.kind == MediaKind.VIDEO]
            done = reused

            for start in range(0, len(photo_needs), _PHOTO_CHUNK_SIZE):
                if cancel is not None:
                    cancel.check()
                chunk = photo_needs[start : start + _PHOTO_CHUNK_SIZE]
                paths = [item.path for _index, item in chunk]
                result: Mapping[Path, RawTime] = {}
                if reader is not None:
                    try:
                        result = reader.read_photo_times(paths)
                    except Cancelled:
                        raise
                    except Exception:
                        logger.debug("读取照片时间失败，按无元数据处理", exc_info=True)
                        result = {}
                    if not isinstance(result, Mapping):
                        result = {}
                for index, item in chunk:
                    raw = result.get(item.path)
                    if not isinstance(raw, RawTime):
                        raw = capture_time.fallback_raw_time(item.name)
                    raw_times[index] = raw
                done += len(chunk)
                emit_read(done)

            if video_needs:
                if cancel is not None:
                    cancel.check()
                base = done
                paths = [item.path for _index, item in video_needs]
                result = {}
                if reader is not None:
                    def on_video_progress(processed: int, _video_total: int) -> None:
                        emit_read(base + processed)

                    try:
                        result = reader.read_video_times(
                            paths,
                            on_progress=on_video_progress,
                            cancel=cancel,
                        )
                    except Cancelled:
                        raise
                    except Exception:
                        logger.debug("读取视频时间失败，按无元数据处理", exc_info=True)
                        result = {}
                    if not isinstance(result, Mapping):
                        result = {}
                for index, item in video_needs:
                    raw = result.get(item.path)
                    if not isinstance(raw, RawTime):
                        raw = capture_time.fallback_raw_time(item.name)
                    raw_times[index] = raw
                done += len(video_needs)
                emit_read(done)

        if total == 0:
            emit_read(0)
        elif last_read_emitted != total:
            emit_read(total)

        if cancel is not None:
            cancel.check()

        # raw_times 里每个主文件都应该有值：缓存命中或读取/兜底都已写入。
        # 这里再兜底一次，避免出现 None。
        for index, item in enumerate(mains):
            if raw_times[index] is None:
                raw_times[index] = capture_time.fallback_raw_time(item.name)

        media_files: list[MediaFile] = []
        cache_entries: list[CacheEntry] = []
        for index, item in enumerate(mains):
            raw = raw_times[index]
            assert raw is not None
            media_files.append(
                MediaFile(
                    path=item.path,
                    rel_path=item.rel_path,
                    name=item.name,
                    size=item.size,
                    mtime_ns=item.mtime_ns,
                    kind=item.kind,
                    raw_time=raw,
                )
            )
            cache_entries.append(
                CacheEntry(
                    rel_path=item.rel_path,
                    size=item.size,
                    mtime_ns=item.mtime_ns,
                    raw_time=raw,
                )
            )

        sidecar_entries = list(finder.sidecars)
        non_media_count = finder.non_media + sidecars_module.count_orphans(
            media_files, sidecar_entries
        )

        if self._mode.persistent:
            assert store is not None
            try:
                store.save(self._mode.key, cache_entries)
                store.enforce_limits()
            except Exception:
                logger.warning("保存扫描缓存失败", exc_info=True)
        else:
            self._memory_cache = {
                entry.rel_path: entry for entry in cache_entries
            }

        return ScanResult(
            files=media_files,
            sidecars=sidecar_entries,
            non_media_count=non_media_count,
            dirs_scanned=finder.dirs_scanned,
            reused_from_cache=reused,
            read_metadata=len(needs),
            cancelled=False,
        )


class ScopeStore:
    """扫描范围的兜底选择（4.1）：不保存，重启后恢复为常见目录。

    按跨会话身份记住，重新插拔或重新选择设备都沿用。
    两张同身份的卡同时在线时各自按块设备隔离、互不影响；之后重新插拔的卡如果仍有同身份的
    设备在线，回到常见目录，不沿用之前的兜底选择。
    """

    def __init__(self) -> None:
        self._identity_scopes: dict[str, ScanScope] = {}
        self._block_scopes: dict[str, ScanScope] = {}

    def _sync(self, source: SourceDevice, online: Sequence[SourceDevice]) -> dict[str, SourceDevice]:
        current: dict[str, SourceDevice] = {
            device.block_device: device for device in online
        }
        current.setdefault(source.block_device, source)

        # 不在线的卡丢掉按块设备的临时范围，重新插入时才能按规则回到常见目录。
        for block_device in list(self._block_scopes):
            if block_device not in current:
                del self._block_scopes[block_device]

        for block_device, device in current.items():
            if block_device in self._block_scopes:
                continue
            identity = device.identity_key()
            has_twin = any(
                other.block_device != block_device
                and other.identity_key() == identity
                for other in current.values()
            )
            if has_twin:
                self._block_scopes[block_device] = ScanScope()
            else:
                self._block_scopes[block_device] = self._identity_scopes.get(
                    identity, ScanScope()
                )
        return current

    def _has_twin(self, source: SourceDevice, current: Mapping[str, SourceDevice]) -> bool:
        identity = source.identity_key()
        return any(
            other.block_device != source.block_device
            and other.identity_key() == identity
            for other in current.values()
        )

    def get(self, source: SourceDevice, online: Sequence[SourceDevice]) -> ScanScope:
        self._sync(source, online)
        return self._block_scopes.get(source.block_device, ScanScope())

    def set(self, source: SourceDevice, online: Sequence[SourceDevice], scope: ScanScope) -> None:
        current = self._sync(source, online)
        self._block_scopes[source.block_device] = scope
        # 同身份双卡同时在线期间不写跨会话身份的兜底范围，避免互相影响。
        if not self._has_twin(source, current):
            self._identity_scopes[source.identity_key()] = scope


__all__ = [
    "CAMERA_DIRS",
    "COMMON_DIRS",
    "SKIP_DIRS",
    "SYSTEM_DIRS",
    "ScanPhase",
    "ScanProgress",
    "ScanResult",
    "Scanner",
    "ScopeStore",
]
