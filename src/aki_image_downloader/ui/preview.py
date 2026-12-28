"""媒体文件预览区（3.1）。

筛选与排序工具栏、按天分组的虚拟化列表、选择、单项信息、状态栏、扫描进度与取消、
"扫描范围"入口、找不到媒体文件时的提示。
列表必须虚拟化（只为可见项创建控件）；缩略图在后台加载，不阻塞界面。

主窗口通过下面的接口使用预览区，不接触它的内部结构。
"""

from __future__ import annotations

from collections.abc import Callable, Sequence
from dataclasses import dataclass
from typing import TYPE_CHECKING

from gi.repository import Adw

from ..core.models import FileEntry, MediaFile, ScanScope, SourceDevice, SubfolderSetting

if TYPE_CHECKING:
    from ..app import AppContext


@dataclass(frozen=True, slots=True)
class ImportScope:
    """导入按钮和目标路径预览要用的范围（3.1）。"""

    files: tuple[MediaFile, ...]  # 本批要导入的主文件，按快照顺序（拍摄时间、文件名；未知日期最后）
    sidecars: tuple[FileEntry, ...]  # 最近一次扫描到的全部附属文件（导入时按归属只取主文件在本批内的）
    from_selection: bool  # True：来自选择；False：当前筛选结果的全部
    total_files: int  # 当前筛选结果的文件数（状态栏"共 M 个"）
    hidden_selected: int  # 已选但不在当前筛选结果中的个数
    photo_count: int
    raw_count: int
    video_count: int
    main_bytes: int  # 主文件合计大小
    sidecar_count: int  # 随主文件导入的附属文件数
    sidecar_bytes: int  # 附属文件合计大小
    non_media_count: int  # 扫描范围内的非媒体文件数

    def file_count(self, include_sidecars: bool) -> int:
        """导入按钮上的文件数；附属文件开关打开时含附属文件。"""
        return len(self.files) + (self.sidecar_count if include_sidecars else 0)

    def total_bytes(self, include_sidecars: bool) -> int:
        """导入按钮上的合计大小；附属文件开关打开时含附属文件。"""
        return self.main_bytes + (self.sidecar_bytes if include_sidecars else 0)


@dataclass(frozen=True, slots=True)
class SubfolderSummary:
    """目标路径预览里的子文件夹部分（3.1）。"""

    earliest: str | None  # 范围内最早拍摄日期对应的子目录（相对目标根）；全是未知日期时为 None
    count: int  # 子文件夹个数
    per_dir: tuple[tuple[str, int], ...]  # (子目录, 文件数)，按子目录名排序


class PreviewPane(Adw.Bin):
    """预览区控件。

    所有方法都只能在 GTK 主线程调用；扫描在后台线程里跑。
    """

    def __init__(self, ctx: AppContext, on_changed: Callable[[], None] = lambda: None) -> None:
        """on_changed：选择、筛选、排序、扫描状态或扫描结果变化时调用。
        主窗口据此刷新目标路径预览和导入按钮。"""
        super().__init__()
        raise NotImplementedError

    # ---- 设备与扫描

    def set_source(self, source: SourceDevice | None, online: Sequence[SourceDevice]) -> None:
        """切换来源设备并开始扫描；None 表示没有设备（显示"请插入存储设备"）。

        online 是当前全部在线设备：扫描范围的兜底选择（ScopeStore）和缓存模式
        （scan_cache.cache_mode_for）都要用它。
        """
        raise NotImplementedError

    def refresh_devices(self, online: Sequence[SourceDevice]) -> None:
        """设备列表变化（热插拔）但所选设备没变时调用：更新扫描范围和缓存模式。"""
        raise NotImplementedError

    def rescan(self, *, force: bool = False) -> None:
        """重新扫描当前设备；force=True 是工具栏的"重新扫描"（忽略缓存，全部重读）。"""
        raise NotImplementedError

    @property
    def scanning(self) -> bool:
        raise NotImplementedError

    def cancel_scan(self) -> None:
        raise NotImplementedError

    @property
    def scope(self) -> ScanScope:
        """当前的扫描范围。"""
        raise NotImplementedError

    # ---- 范围与选择

    def import_scope(self) -> ImportScope:
        """已选则所选文件，未选则当前筛选结果的全部。"""
        raise NotImplementedError

    def subfolder_summary(self, subfolder: SubfolderSetting) -> SubfolderSummary:
        """按给定的子文件夹设置，算出本批导入范围会落在哪些子文件夹。"""
        raise NotImplementedError

    # ---- 外部变化

    def set_locked(self, locked: bool) -> None:
        """导入期间锁定（3.1）：工具栏、扫描范围入口和选择都不可用；解锁后恢复。"""
        raise NotImplementedError

    def refresh_dates(self) -> None:
        """时间偏移变化：重新解析拍摄时间、重建分组和筛选，不重新扫描（3.2）。"""
        raise NotImplementedError

    def refresh_settings(self) -> None:
        """设置变化（显示缩略图、导入附属文件等）后刷新显示。"""
        raise NotImplementedError
