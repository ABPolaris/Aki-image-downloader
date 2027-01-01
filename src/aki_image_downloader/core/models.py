"""跨模块共享的数据模型。

这里只有数据和枚举，不含业务逻辑；各模块围绕这些类型协作。
需求说明见 docs/requirements.md，注释里的"4.6"等指对应小节。
"""

from __future__ import annotations

import hashlib
from dataclasses import dataclass
from datetime import datetime
from enum import Enum
from pathlib import Path
from typing import ClassVar, TypeAlias


class MediaKind(Enum):
    """主文件的媒体类型（4.2）。"""

    PHOTO = "photo"
    RAW = "raw"
    VIDEO = "video"


class TimeSource(Enum):
    """拍摄时间的来源（4.3）。"""

    EXIF = "exif"  # 照片 EXIF DateTimeOriginal / CreateDate
    CONTAINER = "container"  # 视频容器创建时间
    FILENAME = "filename"  # 文件名里的日期时间
    MTIME = "mtime"  # 文件修改时间
    NONE = "none"  # 未知日期


class OffsetScope(Enum):
    """时间偏移适用的媒体类型（3.2）。"""

    ALL = "all"  # 所有
    IMAGE = "image"  # 图片（含 RAW）
    VIDEO = "video"  # 视频
    CUSTOM = "custom"  # 自定义扩展名


class SubfolderMode(Enum):
    """子文件夹模式（4.5）。"""

    NONE = "none"  # 不使用
    FIXED = "fixed"  # 固定名称
    BY_DATE = "by_date"  # 按日期


class DateFormat(Enum):
    """按日期模式的预设格式（4.5）。只用数字和 - /，不含本地化月份名。"""

    YMD_DASH = "YYYY-MM-DD"
    YMD_SLASH = "YYYY/MM/DD"
    YM_DASH = "YYYY-MM"
    YM_SLASH = "YYYY/MM"
    YEAR = "YYYY"


class ScanScopeKind(Enum):
    """扫描范围（4.1）。"""

    COMMON = "common"  # 常见目录
    WHOLE = "whole"  # 整个分区
    COMMON_PLUS = "common_plus"  # 常见目录 + 所选文件夹
    FOLDER_ONLY = "folder_only"  # 仅所选文件夹，不扫描常见目录


class Theme(Enum):
    LIGHT = "light"
    DARK = "dark"
    SYSTEM = "system"


class TargetStatus(Enum):
    """目标目录的校验结果（4.5）。"""

    OK = "ok"
    NOT_MOUNTED = "not_mounted"  # 目标盘没挂载
    CHANGED = "changed"  # 目标卷标识不一致（换了盘）
    IS_SYMLINK = "is_symlink"  # 目标目录本身是符号链接
    SAME_AS_SOURCE = "same_as_source"  # 与来源在同一分区
    NOT_WRITABLE = "not_writable"


class PlanAction(Enum):
    """执行计划里每个文件的动作（4.6、4.7）。"""

    COPY = "copy"  # 复制（dest_name 可能带 _N 后缀）
    SKIP_EXISTS = "skip_exists"  # 已存在：同名、同大小、同拍摄时间
    SKIP_EXISTS_SIZE_ONLY = "skip_exists_size_only"  # 已存在（仅大小相同）
    SKIP_SIDECAR = "skip_sidecar"  # 附属文件跳过：目标已有同名，或本批内重名
    FAIL = "fail"  # 按失败处理，reason 说明原因


class ImportPhase(Enum):
    """导入流水线阶段（4.7）：输入快照 → 检查冲突 → 空间预检 → 复制 → 汇总。"""

    SNAPSHOT = "snapshot"
    CONFLICT = "conflict"
    PRECHECK = "precheck"
    COPY = "copy"
    FINISHED = "finished"
    ABORTED = "aborted"


# ---------------------------------------------------------------- 扫描与拍摄时间


@dataclass(frozen=True, slots=True)
class RawTime:
    """扫描阶段读到的原始时间戳，可以原样存进扫描缓存（4.1）。

    不存派生结果：合法性、时区换算、时间偏移、分组日期每次按当前设置重算。
    """

    source: TimeSource
    text: str | None = None
    # 容器时间（CONTAINER）才有意义：非 None 表示容器带时区偏移信息（值仅供排查，不参与换算）；
    # None 表示没有偏移信息，text 是按 UTC 标注的时间。text 本身可能自带偏移后缀（如 +08:00）。
    offset: str | None = None
    # 取自哪个标签：DateTimeOriginal / CreateDate / MediaCreateDate / ©day 等
    field: str | None = None


@dataclass(frozen=True, slots=True)
class CaptureTime:
    """按当前设置解析出的拍摄时间（4.3、4.4）。"""

    value: datetime | None  # 本地时间，不带时区；None 表示未知日期
    source: TimeSource
    offset_applied: bool = False  # 是否叠加了非 0 的时间偏移


@dataclass(frozen=True, slots=True)
class FileEntry:
    """源设备上的一个文件（附属文件用它表示）。"""

    path: Path  # 绝对路径
    rel_path: str  # 相对挂载点的路径，用 "/" 分隔
    name: str  # 文件名；不是合法 UTF-8 时含 surrogateescape 字符
    size: int
    mtime_ns: int


@dataclass(frozen=True, slots=True)
class MediaFile:
    """一个主文件（照片、RAW 或视频）。"""

    path: Path
    rel_path: str
    name: str
    size: int
    mtime_ns: int
    kind: MediaKind
    raw_time: RawTime


def device_identity_key(uuid: str | None, label: str, fs_type: str, total_bytes: int) -> str:
    """跨会话设备身份键（第 2 节）。

    UUID + 卷标；UUID 缺失或全 0 时用卷标 + 文件系统类型 + 总容量。
    用作扫描缓存、缩略图缓存和兜底扫描范围的键。
    """
    if uuid:
        raw = f"uuid\x00{uuid}\x00{label}"
    else:
        raw = f"nouuid\x00{label}\x00{fs_type}\x00{total_bytes}"
    return hashlib.sha256(raw.encode("utf-8", "surrogateescape")).hexdigest()[:32]


@dataclass(frozen=True, slots=True)
class SourceDevice:
    """一个已挂载的文件系统（分区），即来源下拉框里的一项（第 2 节）。"""

    block_device: str  # 如 /dev/sdb1；会话内身份
    mount_point: Path  # 扫描用的挂载点
    label: str = ""
    fs_type: str = ""
    uuid: str | None = None  # 缺失或全 0 时为 None
    total_bytes: int = 0
    free_bytes: int = 0
    removable: bool = True  # False 表示内置设备
    mount_points: tuple[Path, ...] = ()  # 同一分区挂在多个挂载点时全部列出

    def identity_key(self) -> str:
        return device_identity_key(self.uuid, self.label, self.fs_type, self.total_bytes)


@dataclass(frozen=True, slots=True)
class DeviceCacheMode:
    """一台设备当前该用哪份缓存（4.1、4.8）。

    persistent=False 表示有另一张同身份（identity_key 相同）的卡同时在线：
    此时按块设备隔离，只用会话内缓存，不读写持久缓存。
    """

    key: str
    persistent: bool


@dataclass(frozen=True, slots=True)
class VolumeIdentity:
    """目标卷标识（4.5）。导入开始前、目标卷挂载或拔出时重新解析并比对。"""

    mount_point: str
    fs_type: str
    uuid: str | None
    label: str
    total_bytes: int | None = None  # 仅在 UUID 缺失或全 0 时参与比较


# ---------------------------------------------------------------- 设置


@dataclass(frozen=True, slots=True)
class SubfolderSetting:
    mode: SubfolderMode = SubfolderMode.NONE
    fixed_name: str = ""
    date_format: DateFormat = DateFormat.YMD_DASH


@dataclass(frozen=True, slots=True)
class TimeOffsetSetting:
    """时间页的设置（3.2、4.4）：只影响日期的计算和显示，不保存。"""

    enabled: bool = False
    hours: float = 0.0  # −12…+12，步进 0.5
    scope: OffsetScope = OffsetScope.ALL
    custom_exts: tuple[str, ...] = ()  # 自定义时的小写扩展名，不带点，如 ("jpg", "mp4")

    @property
    def effective_hours(self) -> float:
        """实际生效的偏移：开关关闭时为 0。"""
        return self.hours if self.enabled else 0.0


@dataclass(frozen=True, slots=True)
class ScanScope:
    kind: ScanScopeKind = ScanScopeKind.COMMON
    # 选中的、相对挂载点的子路径，只在 COMMON_PLUS 和 FOLDER_ONLY 时有意义
    extra_rel_path: str | None = None


# ---------------------------------------------------------------- 导入


@dataclass(frozen=True, slots=True)
class MainItem:
    """输入快照里的一个主文件。"""

    file: MediaFile
    capture: CaptureTime  # 快照时刻按当时的偏移设置解析出的拍摄时间
    dest_rel_dir: str  # 相对目标根的子目录，用 "/" 分隔；"" 表示目标根
    is_sidecar: ClassVar[bool] = False
    main: ClassVar[None] = None


@dataclass(frozen=True, slots=True)
class SidecarItem:
    """输入快照里的一个附属文件；它跟随 main，dest_rel_dir 与主文件相同。"""

    file: FileEntry
    main: MediaFile
    dest_rel_dir: str
    is_sidecar: ClassVar[bool] = True


SnapshotItem: TypeAlias = MainItem | SidecarItem


@dataclass(frozen=True, slots=True)
class InputSnapshot:
    """点击导入时的输入快照（4.7）。导入全程按它执行，之后界面设置再变也不影响。"""

    batch_id: str
    source: SourceDevice
    target_root: Path
    target_volume: VolumeIdentity
    subfolder: SubfolderSetting
    time_offset: TimeOffsetSetting
    include_sidecars: bool
    hash_verify: bool
    # 快照顺序：拍摄时间、文件名；附属文件紧随其主文件
    items: tuple[SnapshotItem, ...]


@dataclass(frozen=True, slots=True)
class PlanEntry:
    """执行计划里的一项（4.6、4.7）。"""

    item: SnapshotItem
    action: PlanAction
    dest_name: str | None = None  # 解析出的最终目标文件名（含可能的 _N 后缀）
    # 解析出的目标名是否带 _N 后缀。统计"冲突改名"时只数 action 为 COPY 的项；
    # 主文件在 _N 候选名上被判为已存在时也是 True。
    renamed: bool = False
    reason: str = ""  # 跳过或失败的原因（面向用户）


@dataclass(frozen=True, slots=True)
class ImportRequest:
    """一次导入的输入（4.7）。"""

    source: SourceDevice
    files: tuple[MediaFile, ...]  # 本批要导入的主文件
    sidecars: tuple[FileEntry, ...]  # 扫描到的全部附属文件；按归属只取主文件在本批内的
    target_root: Path
    # 设置目标目录时记下的目标卷标识；导入开始前据此重新校验（4.5）。None 表示没有记录过。
    target_volume: VolumeIdentity | None
    subfolder: SubfolderSetting
    time_offset: TimeOffsetSetting
    include_sidecars: bool
    hash_verify: bool


@dataclass(frozen=True, slots=True)
class ImportProgress:
    """导入进度事件（4.7）。"""

    phase: ImportPhase
    files_done: int = 0
    files_total: int = 0
    bytes_done: int = 0
    bytes_total: int = 0
    current_name: str | None = None
    current_state: str = ""  # "复制中" / "校验中" / ""
    speed_bps: float | None = None
    eta_seconds: float | None = None
    exists: int = 0
    conflicts: int = 0


@dataclass(frozen=True, slots=True)
class ConflictRecord:
    """冲突明细（4.6、4.9）。"""

    source_path: str
    name: str
    reason: str
    dest_path: str
    new_name: str


@dataclass(frozen=True, slots=True)
class SkipRecord:
    """附属文件跳过明细（4.2、4.9）。"""

    source_path: str
    name: str
    reason: str
    dest_path: str


@dataclass(frozen=True, slots=True)
class FailureRecord:
    """失败明细（4.7、4.9）。"""

    source_path: str
    name: str
    reason: str
    is_sidecar: bool = False


@dataclass(frozen=True, slots=True)
class ImportCounts:
    copied: int = 0  # 复制成功的主文件数（含冲突改名）
    renamed: int = 0  # 其中因冲突改名的
    sidecar_copied: int = 0
    exists: int = 0  # 已存在跳过（大小和拍摄时间都相同）
    exists_size_only: int = 0  # 已存在（仅大小相同）
    sidecar_skipped: int = 0
    failed: int = 0
    unfinished: int = 0  # 中止时尚未处理的文件数（已完成的文件保留）
    bytes_copied: int = 0


@dataclass(frozen=True, slots=True)
class ImportSummary:
    """导入汇总（4.7、4.9）。"""

    batch_id: str
    source: SourceDevice
    target_root: Path
    counts: ImportCounts
    conflicts: tuple[ConflictRecord, ...] = ()
    sidecar_skips: tuple[SkipRecord, ...] = ()
    failures: tuple[FailureRecord, ...] = ()
    report_path: Path | None = None  # 没有冲突、附属文件跳过和失败时不生成报告
    # 开始前被拒绝（目标卷校验不通过、目标不可写、空间不足）：没有复制任何文件，也没有创建任何目录
    refused: bool = False
    refused_reason: str = ""
    needed_bytes: int = 0  # 空间预检时实际要复制的总大小（含附属文件）
    free_bytes: int = 0  # 空间预检时目标卷的剩余空间
    aborted: bool = False  # 用户取消，或源/目标设备中途被拔出
    cancelled: bool = False  # aborted 且 cancelled：用户点了"取消导入"；否则是设备拔出、空间不足等中止
    aborted_reason: str = ""
    pending_cleanup: bool = False  # 目标卷不可访问，残留临时文件转为待清理
    started_at: datetime | None = None
    finished_at: datetime | None = None
    # "重试失败项"的范围：失败的主文件，以及有附属文件失败的主文件
    retry_files: tuple[MediaFile, ...] = ()

    @property
    def has_report(self) -> bool:
        return self.report_path is not None


@dataclass(frozen=True, slots=True)
class ImportFinished:
    """导入结束事件（完成、取消或出错），summary 是最终汇总。"""

    summary: ImportSummary


ImportEvent: TypeAlias = ImportProgress | ImportFinished
