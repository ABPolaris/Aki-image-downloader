"""扫描：按扫描范围找文件，读取拍摄时间（4.1、6）。

扫描分两步，各有进度和取消：① 查找文件；② 并行读取拍摄时间。
每次选择设备都重新遍历目录（很快），把结果与扫描缓存比对：路径、大小、mtime 都没变的文件
复用缓存里的原始时间戳，不重读元数据；新增的或变了的读取元数据并更新缓存；
缓存里有而本次没遇到的丢弃。force=True（"重新扫描"）忽略缓存，全部重读。
"""

from __future__ import annotations

from collections.abc import Callable, Sequence
from dataclasses import dataclass
from enum import Enum
from typing import TYPE_CHECKING

from .cancel import CancelToken
from .models import DeviceCacheMode, FileEntry, MediaFile, ScanScope, SourceDevice
from .scan_cache import ScanCache

if TYPE_CHECKING:
    from ..metadata import TimeReader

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
        raise NotImplementedError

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
        raise NotImplementedError


class ScopeStore:
    """扫描范围的兜底选择（4.1）：不保存，重启后恢复为常见目录。

    按跨会话身份记住，重新插拔或重新选择设备都沿用。
    两张同身份的卡同时在线时各自按块设备隔离、互不影响；之后重新插拔的卡如果仍有同身份的
    设备在线，回到常见目录，不沿用之前的兜底选择。
    """

    def get(self, source: SourceDevice, online: Sequence[SourceDevice]) -> ScanScope:
        raise NotImplementedError

    def set(self, source: SourceDevice, online: Sequence[SourceDevice], scope: ScanScope) -> None:
        raise NotImplementedError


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
