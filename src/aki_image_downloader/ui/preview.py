"""媒体文件预览区（3.1）。

筛选与排序工具栏、按天分组的虚拟化列表、选择、单项信息、状态栏、扫描进度与取消、
"扫描范围"入口、找不到媒体文件时的提示。
列表必须虚拟化（只为可见项创建控件）；缩略图在后台加载，不阻塞界面。

主窗口通过下面的接口使用预览区，不接触它的内部结构。
"""

from __future__ import annotations

import logging
import os
import threading
from collections.abc import Callable, Sequence
from dataclasses import dataclass
from datetime import date, datetime
from pathlib import Path
from typing import TYPE_CHECKING

import gi

gi.require_version("Adw", "1")
gi.require_version("Gdk", "4.0")
gi.require_version("Gtk", "4.0")
from gi.repository import Adw, Gdk, Gio, GLib, GObject, Gtk, Pango  # noqa: E402

from ..core import capture_time, humanize, naming, scan_cache, sidecars  # noqa: E402
from ..core.cancel import Cancelled, CancelToken  # noqa: E402
from ..core.models import (  # noqa: E402
    CaptureTime,
    DateFormat,
    FileEntry,
    MediaFile,
    MediaKind,
    ScanScope,
    ScanScopeKind,
    SourceDevice,
    SubfolderMode,
    SubfolderSetting,
    TimeSource,
)
from ..core.scan import ScanPhase, ScanProgress, Scanner, ScanResult  # noqa: E402

if TYPE_CHECKING:
    from ..app import AppContext

logger = logging.getLogger(__name__)

_SORT_TIME = "time"
_SORT_NAME = "name"

# 类型筛选下拉框的顺序：全部 / 照片 / RAW / 视频
_KIND_CHOICES: tuple[MediaKind | None, ...] = (
    None,
    MediaKind.PHOTO,
    MediaKind.RAW,
    MediaKind.VIDEO,
)

_TIME_SOURCE_LABELS: dict[TimeSource, str] = {
    TimeSource.EXIF: "EXIF",
    TimeSource.CONTAINER: "容器",
    TimeSource.FILENAME: "文件名",
    TimeSource.MTIME: "修改时间",
    TimeSource.NONE: "未知",
}

_ICON_BY_KIND: dict[MediaKind, str] = {
    MediaKind.PHOTO: "image-x-generic-symbolic",
    MediaKind.RAW: "camera-photo-symbolic",
    MediaKind.VIDEO: "video-x-generic-symbolic",
}

_CSS = """
.preview-row {
    padding: 4px 6px;
    border-radius: 6px;
}
.preview-row.selected {
    background-color: rgba(53, 132, 228, 0.20);
}
.preview-thumb {
    background-color: rgba(128, 128, 128, 0.12);
    border-radius: 6px;
}
.preview-group-header {
    padding: 8px 6px 2px 6px;
}
"""

_CSS_LOADED = False


def _ensure_css() -> None:
    """把预览区自己的几条样式加进默认显示（每个进程只加一次）。"""
    global _CSS_LOADED
    if _CSS_LOADED:
        return
    display = Gdk.Display.get_default()
    if display is None:
        return
    provider = Gtk.CssProvider()
    try:
        if hasattr(provider, "load_from_string"):
            provider.load_from_string(_CSS)
        else:  # 老一些的 GTK 4
            provider.load_from_data(_CSS.encode("utf-8"), -1)
    except Exception:
        logger.debug("加载预览区样式失败", exc_info=True)
        _CSS_LOADED = True
        return
    Gtk.StyleContext.add_provider_for_display(
        display, provider, Gtk.STYLE_PROVIDER_PRIORITY_APPLICATION
    )
    _CSS_LOADED = True


def _display_text(text: str) -> str:
    """把文件名里非法的 UTF-8 字节替换成占位符再给界面（4.6）。"""
    try:
        return text.encode("utf-8", "surrogateescape").decode("utf-8", "replace")
    except UnicodeError:
        return text


def _glib_date(value: date) -> GLib.DateTime:
    return GLib.DateTime.new_local(value.year, value.month, value.day, 0, 0, 0)


def _set_calendar_date(calendar: Gtk.Calendar, value: date) -> None:
    moment = _glib_date(value)
    if hasattr(calendar, "set_date"):
        calendar.set_date(moment)
    else:  # 老一些的 GTK 4
        calendar.select_day(moment)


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


class _RowItem(GObject.Object):
    """列表模型里的行：分组头或文件（两类共用一个 Gio.ListStore）。"""


class _FileRowItem(_RowItem):
    def __init__(self, file: MediaFile, capture: CaptureTime) -> None:
        super().__init__()
        self.file = file
        self.capture = capture


class _GroupRowItem(_RowItem):
    def __init__(
        self,
        key: date | None,
        title: str,
        files: Sequence[MediaFile],
        *,
        collapsed: bool = False,
    ) -> None:
        super().__init__()
        self.key = key
        self.title = title
        self.files = tuple(files)
        self.rel_paths = tuple(file.rel_path for file in self.files)
        self.total_count = len(self.files)
        self.total_size = sum(file.size for file in self.files)
        self.collapsed = collapsed


@dataclass(slots=True)
class _FilteredStats:
    photo: int = 0
    raw: int = 0
    video: int = 0
    main_bytes: int = 0
    sidecar_count: int = 0
    sidecar_bytes: int = 0
    non_media: int = 0


@dataclass
class _FileWidgets:
    root: Gtk.Box
    stack: Gtk.Stack
    icon: Gtk.Image
    picture: Gtk.Picture
    name_label: Gtk.Label
    time_label: Gtk.Label
    size_label: Gtk.Label
    thumb_key: tuple[str, int, int] | None = None


@dataclass
class _HeaderWidgets:
    item: _GroupRowItem
    root: Gtk.Box
    check: Gtk.CheckButton
    toggle_button: Gtk.Button
    arrow: Gtk.Image
    title_label: Gtk.Label
    count_label: Gtk.Label


class PreviewPane(Adw.Bin):
    """预览区控件。

    所有方法都只能在 GTK 主线程调用；扫描在后台线程里跑。
    """

    def __init__(self, ctx: AppContext, on_changed: Callable[[], None] = lambda: None) -> None:
        """on_changed：选择、筛选、排序、扫描状态或扫描结果变化时调用。
        主窗口据此刷新目标路径预览和导入按钮。"""
        super().__init__()
        _ensure_css()
        self._ctx = ctx
        self._on_changed = on_changed

        self._source: SourceDevice | None = None
        self._online: tuple[SourceDevice, ...] = ()
        self._scope = ScanScope()
        self._cache_mode = None

        self._result: ScanResult | None = None
        self._captures: dict[str, CaptureTime] = {}
        self._files_by_rel: dict[str, MediaFile] = {}

        self._selected: set[str] = set()
        self._anchor: str | None = None

        self._filter_kind: MediaKind | None = None
        self._date_start: date | None = None
        self._date_end: date | None = None
        self._sort_by = _SORT_TIME
        self._group = True
        self._locked = False
        self._collapsed_groups: set[date | None] = set()

        self._filtered: list[MediaFile] = []
        self._filtered_set: set[str] = set()
        self._filtered_stats = _FilteredStats()

        # 扫描状态：_scanning 是界面上"正在扫描"的状态；_worker_active 表示后台线程还在跑。
        self._scanning = False
        self._worker_active = False
        self._worker_id = 0
        self._worker_token: CancelToken | None = None
        self._worker_thread: threading.Thread | None = None
        self._worker_cancelling = False
        self._worker_source_key: tuple[str, str] | None = None
        self._pending_scan = False
        self._pending_force = False
        self._pulse_source_id = 0
        self._pulsing = False
        self._empty_reason: str | None = None
        self._empty_error = ""

        self._syncing_checks = False
        self._syncing_controls = False
        self._syncing_date = False

        self._bound_file_rows: dict[str, _FileWidgets] = {}
        self._bound_headers: dict[date | None, _HeaderWidgets] = {}
        self._file_chooser: Gtk.FileChooserNative | None = None
        self._alert_dialog: Adw.AlertDialog | None = None
        self._destroyed = False

        self._store = Gio.ListStore.new(_RowItem)
        self._build_ui()
        self._content_stack.set_visible_child_name("message")

        self._update_date_button_label()
        self._update_scope_label()
        self._update_controls()
        self._update_message()
        self._update_status()

        self.connect("destroy", self._on_destroy)
        try:
            # 主窗口负责大部分设置的刷新；子文件夹设置会改变组头里的"归入 …"，
            # 主窗口目前不会因此调用 refresh_settings，这里自己接一下。
            self._ctx.settings.connect(self._on_setting_changed)
        except Exception:
            logger.debug("订阅设置变化失败", exc_info=True)

    # ---------------------------------------------------------------- 界面搭建

    def _build_ui(self) -> None:
        self.set_vexpand(True)
        self.set_hexpand(True)

        root = Gtk.Box(orientation=Gtk.Orientation.VERTICAL, spacing=0)
        root.set_vexpand(True)
        root.set_hexpand(True)
        self.set_child(root)

        # 工具栏（预览区上沿）
        toolbar = Gtk.Box(orientation=Gtk.Orientation.HORIZONTAL, spacing=8)
        toolbar.set_margin_top(10)
        toolbar.set_margin_bottom(8)
        toolbar.set_margin_start(12)
        toolbar.set_margin_end(12)

        type_label = Gtk.Label(label="类型")
        type_label.add_css_class("dim-label")
        self._kind_dropdown = Gtk.DropDown.new_from_strings(["全部", "照片", "RAW", "视频"])
        self._kind_dropdown.set_selected(0)
        self._kind_dropdown.set_tooltip_text("按类型筛选")
        self._kind_dropdown.connect("notify::selected", self._on_kind_changed)

        self._date_button = Gtk.MenuButton()
        self._date_button.set_popover(self._build_date_popover())
        self._date_button.set_label("日期：全部")
        self._date_button.set_always_show_arrow(True)
        self._date_button.set_tooltip_text("按拍摄日期范围筛选")

        sort_label = Gtk.Label(label="排序")
        sort_label.add_css_class("dim-label")
        self._sort_dropdown = Gtk.DropDown.new_from_strings(["按拍摄时间", "按文件名"])
        self._sort_dropdown.set_selected(0)
        self._sort_dropdown.set_tooltip_text("按拍摄时间或文件名排序")
        self._sort_dropdown.connect("notify::selected", self._on_sort_changed)

        self._group_switch = Gtk.Switch()
        self._group_switch.set_active(True)
        self._group_switch.set_valign(Gtk.Align.CENTER)
        self._group_switch.set_tooltip_text("按拍摄日期分组（开启时只能按拍摄时间排序）")
        self._group_switch.connect("notify::active", self._on_group_toggled)
        group_label = Gtk.Label(label="分组")

        spacer = Gtk.Box()
        spacer.set_hexpand(True)

        self._rescan_button = Gtk.Button()
        rescan_content = Gtk.Box(orientation=Gtk.Orientation.HORIZONTAL, spacing=6)
        rescan_icon = Gtk.Image.new_from_icon_name("view-refresh-symbolic")
        rescan_content.append(rescan_icon)
        rescan_content.append(Gtk.Label(label="重新扫描"))
        self._rescan_button.set_child(rescan_content)
        self._rescan_button.set_tooltip_text("忽略扫描缓存，重新读取全部文件的拍摄时间")
        self._rescan_button.connect("clicked", self._on_rescan_clicked)

        toolbar.append(type_label)
        toolbar.append(self._kind_dropdown)
        toolbar.append(self._date_button)
        toolbar.append(sort_label)
        toolbar.append(self._sort_dropdown)
        toolbar.append(self._group_switch)
        toolbar.append(group_label)
        toolbar.append(spacer)
        toolbar.append(self._rescan_button)

        # 扫描进度与取消
        self._progress_box = Gtk.Box(orientation=Gtk.Orientation.HORIZONTAL, spacing=8)
        self._progress_box.set_margin_start(12)
        self._progress_box.set_margin_end(12)
        self._progress_box.set_margin_bottom(6)
        self._progress_label = Gtk.Label(xalign=0)
        self._progress_label.set_ellipsize(Pango.EllipsizeMode.END)
        self._progress_bar = Gtk.ProgressBar()
        self._progress_bar.set_hexpand(True)
        self._progress_bar.set_valign(Gtk.Align.CENTER)
        self._cancel_button = Gtk.Button(label="取消")
        self._cancel_button.set_tooltip_text("取消扫描")
        self._cancel_button.connect("clicked", self._on_cancel_clicked)
        self._progress_box.append(self._progress_label)
        self._progress_box.append(self._progress_bar)
        self._progress_box.append(self._cancel_button)
        self._progress_box.set_visible(False)

        # 内容：虚拟化列表 / 提示
        self._content_stack = Gtk.Stack()
        self._content_stack.set_vexpand(True)
        self._content_stack.set_hexpand(True)

        self._list_view = Gtk.ListView()
        self._list_view.set_model(Gtk.NoSelection.new(self._store))
        self._list_view.set_factory(self._make_factory())
        self._list_view.set_focusable(True)
        self._list_view.set_vexpand(True)
        self._list_view.set_hexpand(True)
        key_controller = Gtk.EventControllerKey.new()
        key_controller.connect("key-pressed", self._on_key_pressed)
        self._list_view.add_controller(key_controller)

        scrolled = Gtk.ScrolledWindow()
        scrolled.set_policy(Gtk.PolicyType.NEVER, Gtk.PolicyType.AUTOMATIC)
        scrolled.set_vexpand(True)
        scrolled.set_hexpand(True)
        scrolled.set_child(self._list_view)
        self._content_stack.add_named(scrolled, "list")

        message_box = Gtk.Box(orientation=Gtk.Orientation.VERTICAL, spacing=10)
        message_box.set_halign(Gtk.Align.CENTER)
        message_box.set_valign(Gtk.Align.CENTER)
        message_box.set_margin_top(24)
        message_box.set_margin_bottom(24)
        message_box.set_margin_start(24)
        message_box.set_margin_end(24)
        self._message_title = Gtk.Label()
        self._message_title.add_css_class("title-3")
        self._message_title.set_justify(Gtk.Justification.CENTER)
        self._message_title.set_wrap(True)
        self._message_title.set_max_width_chars(60)
        self._message_body = Gtk.Label()
        self._message_body.add_css_class("dim-label")
        self._message_body.set_justify(Gtk.Justification.CENTER)
        self._message_body.set_wrap(True)
        self._message_body.set_max_width_chars(60)
        self._message_actions_box = Gtk.Box(orientation=Gtk.Orientation.HORIZONTAL, spacing=8)
        self._message_actions_box.set_halign(Gtk.Align.CENTER)
        self._message_buttons: list[Gtk.Button] = []
        message_box.append(self._message_title)
        message_box.append(self._message_body)
        message_box.append(self._message_actions_box)
        self._content_stack.add_named(message_box, "message")

        # 状态栏（下沿）
        status_bar = Gtk.Box(orientation=Gtk.Orientation.HORIZONTAL, spacing=8)
        status_bar.set_margin_top(6)
        status_bar.set_margin_bottom(8)
        status_bar.set_margin_start(12)
        status_bar.set_margin_end(12)
        self._status_label = Gtk.Label(xalign=0)
        self._status_label.set_hexpand(True)
        self._status_label.set_ellipsize(Pango.EllipsizeMode.END)
        self._scope_button = Gtk.MenuButton()
        self._scope_button.set_popover(self._build_scope_popover())
        self._scope_button.set_label("扫描范围")
        self._scope_button.set_always_show_arrow(True)
        self._scope_button.set_tooltip_text("当前扫描范围")
        status_bar.append(self._status_label)
        status_bar.append(self._scope_button)

        root.append(toolbar)
        root.append(self._progress_box)
        root.append(Gtk.Separator(orientation=Gtk.Orientation.HORIZONTAL))
        root.append(self._content_stack)
        root.append(Gtk.Separator(orientation=Gtk.Orientation.HORIZONTAL))
        root.append(status_bar)

    def _build_date_popover(self) -> Gtk.Popover:
        popover = Gtk.Popover()
        self._date_popover = popover
        box = Gtk.Box(orientation=Gtk.Orientation.VERTICAL, spacing=8)
        box.set_margin_top(12)
        box.set_margin_bottom(12)
        box.set_margin_start(12)
        box.set_margin_end(12)

        columns = Gtk.Box(orientation=Gtk.Orientation.HORIZONTAL, spacing=16)
        start_column = Gtk.Box(orientation=Gtk.Orientation.VERTICAL, spacing=4)
        self._date_start_check = Gtk.CheckButton(label="起始日期")
        self._start_calendar = Gtk.Calendar()
        self._start_calendar.set_halign(Gtk.Align.CENTER)
        today = date.today()
        _set_calendar_date(self._start_calendar, today)
        start_column.append(self._date_start_check)
        start_column.append(self._start_calendar)

        end_column = Gtk.Box(orientation=Gtk.Orientation.VERTICAL, spacing=4)
        self._date_end_check = Gtk.CheckButton(label="结束日期")
        self._end_calendar = Gtk.Calendar()
        self._end_calendar.set_halign(Gtk.Align.CENTER)
        _set_calendar_date(self._end_calendar, today)
        end_column.append(self._date_end_check)
        end_column.append(self._end_calendar)

        columns.append(start_column)
        columns.append(end_column)
        box.append(columns)

        clear_button = Gtk.Button(label="清除日期筛选")
        clear_button.set_halign(Gtk.Align.CENTER)
        clear_button.connect("clicked", self._on_clear_date_filter_clicked)
        box.append(clear_button)
        popover.set_child(box)

        # 初始值已经设好，再接信号，避免构造时触发筛选。
        self._date_start_check.connect("toggled", self._on_start_check_toggled)
        self._date_end_check.connect("toggled", self._on_end_check_toggled)
        self._start_calendar.connect("day-selected", self._on_start_calendar_selected)
        self._end_calendar.connect("day-selected", self._on_end_calendar_selected)
        return popover

    def _build_scope_popover(self) -> Gtk.Popover:
        popover = Gtk.Popover()
        self._scope_popover = popover
        box = Gtk.Box(orientation=Gtk.Orientation.VERTICAL, spacing=4)
        box.set_margin_top(8)
        box.set_margin_bottom(8)
        box.set_margin_start(8)
        box.set_margin_end(8)

        self._scope_whole_button = Gtk.Button(label="扫描整个分区")
        self._scope_extra_button = Gtk.Button(label="额外扫描文件夹")
        self._scope_extra_button.set_tooltip_text("保留常见目录，再扫描所选文件夹")
        self._scope_only_button = Gtk.Button(label="扫描指定文件夹")
        self._scope_only_button.set_tooltip_text("不扫描常见目录，只扫描所选文件夹")
        self._scope_common_button = Gtk.Button(label="恢复为常见目录")
        for button, handler in (
            (self._scope_whole_button, self._on_scope_whole_clicked),
            (self._scope_extra_button, self._on_scope_extra_clicked),
            (self._scope_only_button, self._on_scope_only_clicked),
            (self._scope_common_button, self._on_scope_common_clicked),
        ):
            button.add_css_class("flat")
            button.connect("clicked", handler)
            box.append(button)
        popover.set_child(box)
        return popover

    def _make_factory(self) -> Gtk.SignalListItemFactory:
        factory = Gtk.SignalListItemFactory()
        factory.connect("setup", self._on_row_setup)
        factory.connect("bind", self._on_row_bind)
        factory.connect("unbind", self._on_row_unbind)
        return factory

    # ---------------------------------------------------------------- 公开接口：设备与扫描

    def set_source(self, source: SourceDevice | None, online: Sequence[SourceDevice]) -> None:
        """切换来源设备并开始扫描；None 表示没有设备（显示"请插入存储设备"）。

        online 是当前全部在线设备：扫描范围的兜底选择（ScopeStore）和缓存模式
        （scan_cache.cache_mode_for）都要用它。
        """
        online_tuple = tuple(online)
        self._online = online_tuple
        previous = self._source
        same_device = (
            previous is not None
            and source is not None
            and previous.block_device == source.block_device
            and previous.mount_point == source.mount_point
        )
        self._source = source

        if source is None:
            self._pending_scan = False
            self._pending_force = False
            self._scanning = False
            token = self._worker_token
            if token is not None:
                self._worker_cancelling = True
                token.cancel()
            self._hide_progress()
            self._scope = ScanScope()
            self._cache_mode = None
            self._clear_result()
            self._clear_selection()
            self._reset_filters()
            self._update_scope_label()
            self._update_controls()
            self._update_message()
            self._update_status()
            self._notify_changed()
            return

        self._scope = self._ctx.scopes.get(source, online_tuple)
        self._cache_mode = scan_cache.cache_mode_for(source, online_tuple)
        if not same_device:
            self._clear_result()
            self._clear_selection()
            self._empty_reason = None
            self._empty_error = ""
            self._reset_filters()
            self._anchor = None
        self._update_scope_label()
        self._request_scan(force=False)
        self._update_controls()
        self._update_message()
        self._update_status()
        self._notify_changed()

    def refresh_devices(self, online: Sequence[SourceDevice]) -> None:
        """设备列表变化（热插拔）但所选设备没变时调用：更新扫描范围和缓存模式。"""
        self._online = tuple(online)
        source = self._source
        if source is None:
            # 没有选中的设备时，在线设备集合可能变化（插入/拔出），提示要随之更新。
            self._update_message()
            return
        old_scope = self._scope
        old_mode = self._cache_mode
        self._scope = self._ctx.scopes.get(source, self._online)
        self._cache_mode = scan_cache.cache_mode_for(source, self._online)
        self._update_scope_label()
        if self._scope != old_scope:
            self._request_scan(force=False)
            self._update_controls()
            self._update_message()
            self._notify_changed()
        elif self._cache_mode != old_mode:
            # 缓存模式变了：缩略图要用新的设备键，重建一下可见行（选择不变）。
            self._rebuild()
            self._update_controls()

    def rescan(self, *, force: bool = False) -> None:
        """重新扫描当前设备；force=True 是工具栏的"重新扫描"（忽略缓存，全部重读）。"""
        if self._locked or self._source is None:
            return
        self._request_scan(force=force)
        self._update_controls()
        self._update_message()
        self._notify_changed()

    @property
    def scanning(self) -> bool:
        return self._scanning

    def cancel_scan(self) -> None:
        if not self._worker_active and not self._pending_scan:
            if self._scanning:
                self._scanning = False
                self._hide_progress()
                self._update_controls()
                self._notify_changed()
            return
        self._pending_scan = False
        self._pending_force = False
        token = self._worker_token
        if token is not None and not token.cancelled:
            token.cancel()
        if self._worker_active:
            self._worker_cancelling = True
            self._pulsing = False
            self._progress_label.set_text("正在取消扫描…")
        else:
            self._scanning = False
            self._hide_progress()
        self._update_controls()
        self._notify_changed()

    @property
    def scope(self) -> ScanScope:
        """当前的扫描范围。"""
        return self._scope

    # ---------------------------------------------------------------- 公开接口：范围与选择

    def import_scope(self) -> ImportScope:
        """已选则所选文件，未选则当前筛选结果的全部。"""
        result = self._result
        if result is None:
            return ImportScope(
                files=(),
                sidecars=(),
                from_selection=bool(self._selected),
                total_files=0,
                hidden_selected=0,
                photo_count=0,
                raw_count=0,
                video_count=0,
                main_bytes=0,
                sidecar_count=0,
                sidecar_bytes=0,
                non_media_count=0,
            )
        from_selection = bool(self._selected)
        if from_selection:
            batch = [file for file in result.files if file.rel_path in self._selected]
        else:
            batch = list(self._filtered)
        batch.sort(key=self._snapshot_sort_key)

        hidden_selected = sum(
            1 for rel_path in self._selected if rel_path not in self._filtered_set
        )
        photo_count = sum(1 for file in batch if file.kind is MediaKind.PHOTO)
        raw_count = sum(1 for file in batch if file.kind is MediaKind.RAW)
        video_count = sum(1 for file in batch if file.kind is MediaKind.VIDEO)
        main_bytes = sum(file.size for file in batch)
        matches = sidecars.assign_sidecars(
            result.files, result.sidecars, in_scope=set(batch)
        )
        return ImportScope(
            files=tuple(batch),
            sidecars=tuple(result.sidecars),
            from_selection=from_selection,
            total_files=len(self._filtered),
            hidden_selected=hidden_selected,
            photo_count=photo_count,
            raw_count=raw_count,
            video_count=video_count,
            main_bytes=main_bytes,
            sidecar_count=len(matches),
            sidecar_bytes=sum(match.sidecar.size for match in matches),
            non_media_count=result.non_media_count,
        )

    def subfolder_summary(self, subfolder: SubfolderSetting) -> SubfolderSummary:
        """按给定的子文件夹设置，算出本批导入范围会落在哪些子文件夹。"""
        scope = self.import_scope()
        counts: dict[str, int] = {}
        earliest_value: datetime | None = None
        earliest_dir: str | None = None
        for file in scope.files:
            capture = self._captures.get(file.rel_path)
            if capture is None:
                continue
            rel_dir = naming.subfolder_rel_dir(subfolder, capture)
            if rel_dir == "":
                continue
            counts[rel_dir] = counts.get(rel_dir, 0) + 1
            # 未知日期的文件虽然有自己的子文件夹，但不参与"最早拍摄日期"。
            if capture.value is not None and (
                earliest_value is None or capture.value < earliest_value
            ):
                earliest_value = capture.value
                earliest_dir = rel_dir
        per_dir = tuple(sorted(counts.items(), key=lambda item: item[0]))
        return SubfolderSummary(
            earliest=earliest_dir,
            count=len(per_dir),
            per_dir=per_dir,
        )

    # ---------------------------------------------------------------- 公开接口：外部变化

    def set_locked(self, locked: bool) -> None:
        """导入期间锁定（3.1）：工具栏、扫描范围入口和选择都不可用；解锁后恢复。"""
        self._locked = bool(locked)
        self._update_controls()

    def refresh_dates(self) -> None:
        """时间偏移变化：重新解析拍摄时间、重建分组和筛选，不重新扫描（3.2）。"""
        if self._result is None:
            return
        self._recompute_captures()
        self._prime_date_calendars()
        self._rebuild()
        self._notify_changed()

    def refresh_settings(self) -> None:
        """设置变化（显示缩略图、导入附属文件等）后刷新显示。"""
        self._rebuild()
        self._update_controls()

    # ---------------------------------------------------------------- 扫描

    def _request_scan(self, *, force: bool) -> None:
        if self._source is None:
            return
        if self._worker_active:
            self._pending_scan = True
            self._pending_force = force
            self._scanning = True
            token = self._worker_token
            if token is not None and not token.cancelled:
                self._worker_cancelling = True
                token.cancel()
            self._show_pending_progress()
            self._update_controls()
            self._update_message()
            return
        self._launch_scan(force)

    def _launch_scan(self, force: bool) -> None:
        source = self._source
        if source is None:
            return
        self._pending_scan = False
        self._pending_force = False
        self._worker_id += 1
        scan_id = self._worker_id
        token = CancelToken()
        self._worker_token = token
        self._worker_active = True
        self._worker_cancelling = False
        self._scanning = True
        self._worker_source_key = (source.block_device, os.fspath(source.mount_point))
        mode = self._cache_mode
        if mode is None:
            mode = scan_cache.cache_mode_for(source, self._online)
            self._cache_mode = mode
        scanner = Scanner(source, mode, cache=self._ctx.scan_cache)

        self._show_progress()
        self._pulsing = True
        self._progress_bar.set_fraction(0)
        self._progress_label.set_text("正在查找文件…")
        self._start_pulse_timer()
        self._update_controls()
        self._update_message()

        thread = threading.Thread(
            target=self._scan_thread_main,
            args=(scan_id, scanner, self._scope, bool(force), token),
            name="aki-preview-scan",
            daemon=True,
        )
        self._worker_thread = thread
        thread.start()

    def _scan_thread_main(
        self,
        scan_id: int,
        scanner: Scanner,
        scope: ScanScope,
        force: bool,
        token: CancelToken,
    ) -> None:
        result: ScanResult | None = None
        cancelled = False
        error: Exception | None = None
        try:
            result = scanner.scan(
                scope,
                force=force,
                on_progress=lambda progress: GLib.idle_add(
                    self._on_scan_progress, scan_id, progress
                ),
                cancel=token,
            )
            if token.cancelled:
                cancelled = True
        except Cancelled:
            cancelled = True
        except Exception as exc:  # 扫描失败不能把程序带崩；在主线程显示原因
            logger.exception("扫描来源设备失败")
            error = exc
        try:
            GLib.idle_add(
                self._on_scan_worker_done, scan_id, result, cancelled, error
            )
        except Exception:
            logger.debug("投递扫描结果失败", exc_info=True)

    def _on_scan_progress(self, scan_id: int, progress: ScanProgress) -> bool:
        if self._destroyed or scan_id != self._worker_id or not self._worker_active:
            return False
        if self._worker_cancelling:
            return False
        if progress.phase is ScanPhase.FIND:
            self._pulsing = True
            self._progress_bar.set_fraction(0)
            self._progress_label.set_text(f"正在查找文件… 已找到 {progress.done} 个")
            self._start_pulse_timer()
        else:
            self._pulsing = False
            total = max(0, progress.total)
            fraction = progress.done / total if total else 0.0
            self._progress_bar.set_fraction(min(1.0, max(0.0, fraction)))
            self._progress_label.set_text(
                f"读取拍摄时间：{progress.done} / {total}"
            )
        return False

    def _on_scan_worker_done(
        self,
        scan_id: int,
        result: ScanResult | None,
        cancelled: bool,
        error: Exception | None,
    ) -> bool:
        if self._destroyed or scan_id != self._worker_id:
            return False
        token = self._worker_token
        if token is not None and token.cancelled:
            cancelled = True

        self._worker_active = False
        self._worker_token = None
        self._worker_thread = None
        self._worker_cancelling = False

        if self._pending_scan:
            force = self._pending_force
            self._pending_scan = False
            self._pending_force = False
            if self._source is not None:
                self._launch_scan(force)
                self._notify_changed()
                return False
            self._scanning = False
        self._scanning = False
        self._hide_progress()

        current_key: tuple[str, str] | None = None
        if self._source is not None:
            current_key = (
                self._source.block_device,
                os.fspath(self._source.mount_point),
            )
        source_ok = current_key is not None and current_key == self._worker_source_key

        if cancelled:
            if self._result is None and self._source is not None:
                self._empty_reason = "cancel"
                self._empty_error = ""
        elif error is not None:
            if self._result is None and self._source is not None:
                self._empty_reason = "error"
                self._empty_error = str(error) or type(error).__name__
        elif result is not None and source_ok:
            self._apply_scan_result(result)

        self._update_controls()
        self._update_message()
        self._update_status()
        self._notify_changed()
        return False

    def _apply_scan_result(self, result: ScanResult) -> None:
        self._result = result
        self._empty_reason = None
        self._empty_error = ""
        self._files_by_rel = {file.rel_path: file for file in result.files}
        self._recompute_captures()
        valid = set(self._files_by_rel)
        self._selected.intersection_update(valid)
        if self._anchor not in valid:
            self._anchor = None
        self._prime_date_calendars()
        self._rebuild()

    def _recompute_captures(self) -> None:
        if self._result is None:
            self._captures = {}
            return
        offset = self._ctx.runtime.time_offset
        self._captures = {
            file.rel_path: capture_time.resolve_file(file, offset)
            for file in self._result.files
        }

    def _show_progress(self) -> None:
        self._progress_box.set_visible(True)

    def _hide_progress(self) -> None:
        self._progress_box.set_visible(False)
        self._pulsing = False
        self._stop_pulse_timer()
        self._progress_bar.set_fraction(0)
        self._progress_label.set_text("")

    def _show_pending_progress(self) -> None:
        self._progress_box.set_visible(True)
        self._progress_bar.set_fraction(0)
        self._progress_label.set_text("正在准备扫描…")
        self._pulsing = True
        self._start_pulse_timer()

    def _start_pulse_timer(self) -> None:
        if self._pulse_source_id:
            return
        self._pulse_source_id = GLib.timeout_add(120, self._on_pulse_tick)

    def _stop_pulse_timer(self) -> None:
        source_id = self._pulse_source_id
        self._pulse_source_id = 0
        if source_id:
            try:
                GLib.source_remove(source_id)
            except Exception:
                pass

    def _on_pulse_tick(self) -> bool:
        if self._destroyed or not self._scanning or not self._pulsing:
            self._pulse_source_id = 0
            return False
        if self._worker_active:
            self._progress_bar.pulse()
        return True

    # ---------------------------------------------------------------- 筛选、排序、分组

    def _on_kind_changed(self, dropdown: Gtk.DropDown, _pspec: object) -> None:
        if self._syncing_controls or self._locked:
            return
        index = dropdown.get_selected()
        if 0 <= index < len(_KIND_CHOICES):
            self._filter_kind = _KIND_CHOICES[index]
        else:
            self._filter_kind = None
        self._rebuild()
        self._notify_changed()

    def _on_sort_changed(self, dropdown: Gtk.DropDown, _pspec: object) -> None:
        if self._syncing_controls or self._locked:
            return
        self._sort_by = _SORT_NAME if dropdown.get_selected() == 1 else _SORT_TIME
        if self._group:
            self._sort_by = _SORT_TIME
        self._rebuild()
        self._notify_changed()

    def _on_group_toggled(self, switch: Gtk.Switch, _pspec: object) -> None:
        if self._syncing_controls:
            return
        if self._locked:
            # 控件本应禁用；保险起见把开关恢复原状。
            self._syncing_controls = True
            try:
                switch.set_active(self._group)
            finally:
                self._syncing_controls = False
            return
        self._group = bool(switch.get_active())
        if self._group:
            self._sort_by = _SORT_TIME
            if self._sort_dropdown.get_selected() != 0:
                self._syncing_controls = True
                try:
                    self._sort_dropdown.set_selected(0)
                finally:
                    self._syncing_controls = False
        self._update_controls()
        self._rebuild()
        self._notify_changed()

    def _on_start_check_toggled(self, check: Gtk.CheckButton) -> None:
        if self._syncing_date or self._syncing_controls:
            return
        if self._locked:
            self._sync_date_controls()
            return
        start = self._calendar_date(self._start_calendar) if check.get_active() else None
        end = (
            self._calendar_date(self._end_calendar)
            if self._date_end_check.get_active()
            else None
        )
        if start is not None and end is not None and start > end:
            end = start
        self._apply_date_bounds(start, end)

    def _on_end_check_toggled(self, check: Gtk.CheckButton) -> None:
        if self._syncing_date or self._syncing_controls:
            return
        if self._locked:
            self._sync_date_controls()
            return
        start = (
            self._calendar_date(self._start_calendar)
            if self._date_start_check.get_active()
            else None
        )
        end = self._calendar_date(self._end_calendar) if check.get_active() else None
        if start is not None and end is not None and start > end:
            start = end
        self._apply_date_bounds(start, end)

    def _on_start_calendar_selected(self, _calendar: Gtk.Calendar) -> None:
        if self._syncing_date or self._syncing_controls or self._locked:
            return
        self._syncing_date = True
        try:
            self._date_start_check.set_active(True)
            start = self._calendar_date(self._start_calendar)
            end = (
                self._calendar_date(self._end_calendar)
                if self._date_end_check.get_active()
                else None
            )
            if end is not None and start > end:
                end = start
        finally:
            self._syncing_date = False
        self._apply_date_bounds(start, end)

    def _on_end_calendar_selected(self, _calendar: Gtk.Calendar) -> None:
        if self._syncing_date or self._syncing_controls or self._locked:
            return
        self._syncing_date = True
        try:
            self._date_end_check.set_active(True)
            start = (
                self._calendar_date(self._start_calendar)
                if self._date_start_check.get_active()
                else None
            )
            end = self._calendar_date(self._end_calendar)
            if start is not None and start > end:
                start = end
        finally:
            self._syncing_date = False
        self._apply_date_bounds(start, end)

    def _on_clear_date_filter_clicked(self, _button: Gtk.Button) -> None:
        if self._locked:
            return
        self._date_popover.popdown()
        self._apply_date_bounds(None, None)

    def _calendar_date(self, calendar: Gtk.Calendar) -> date:
        value = calendar.get_date()
        return date(value.get_year(), value.get_month(), value.get_day_of_month())

    def _apply_date_bounds(self, start: date | None, end: date | None) -> None:
        if start is not None and end is not None and start > end:
            start, end = end, start
        self._date_start = start
        self._date_end = end
        self._sync_date_controls()
        self._update_date_button_label()
        if self._locked:
            return
        self._rebuild()
        self._notify_changed()

    def _sync_date_controls(self) -> None:
        self._syncing_date = True
        try:
            self._date_start_check.set_active(self._date_start is not None)
            self._date_end_check.set_active(self._date_end is not None)
            if self._date_start is not None:
                _set_calendar_date(self._start_calendar, self._date_start)
            if self._date_end is not None:
                _set_calendar_date(self._end_calendar, self._date_end)
        finally:
            self._syncing_date = False

    def _update_date_button_label(self) -> None:
        start = self._date_start
        end = self._date_end
        if start is None and end is None:
            text = "日期：全部"
        elif start is not None and end is not None:
            text = f"日期：{start.isoformat()} 至 {end.isoformat()}"
        elif start is not None:
            text = f"日期：{start.isoformat()} 起"
        else:
            text = f"日期：截至 {end.isoformat()}"
        self._date_button.set_label(text)

    def _prime_date_calendars(self) -> None:
        """日期筛选还没启用时，把两个日历先放到数据的最早和最晚日期。"""
        if self._date_start is not None or self._date_end is not None:
            return
        dates = sorted(
            {
                capture.value.date()
                for capture in self._captures.values()
                if capture.value is not None
            }
        )
        if not dates:
            return
        self._syncing_date = True
        try:
            _set_calendar_date(self._start_calendar, dates[0])
            _set_calendar_date(self._end_calendar, dates[-1])
        finally:
            self._syncing_date = False

    def _reset_filters(self) -> None:
        self._syncing_controls = True
        try:
            self._filter_kind = None
            self._kind_dropdown.set_selected(0)
            self._date_start = None
            self._date_end = None
            self._sync_date_controls()
            self._update_date_button_label()
        finally:
            self._syncing_controls = False

    def _clear_filters_from_message(self) -> None:
        if self._locked:
            return
        self._reset_filters()
        self._rebuild()
        self._update_controls()
        self._notify_changed()

    # ---------------------------------------------------------------- 扫描范围

    def _on_scope_whole_clicked(self, _button: Gtk.Button) -> None:
        self._scope_popover.popdown()
        self._set_scope_whole()

    def _on_scope_extra_clicked(self, _button: Gtk.Button) -> None:
        self._scope_popover.popdown()
        self._choose_folder(include_common=True)

    def _on_scope_only_clicked(self, _button: Gtk.Button) -> None:
        self._scope_popover.popdown()
        self._choose_folder(include_common=False)

    def _on_scope_common_clicked(self, _button: Gtk.Button) -> None:
        self._scope_popover.popdown()
        self._set_scope_common()

    def _set_scope_whole(self) -> None:
        self._change_scope(ScanScope(kind=ScanScopeKind.WHOLE))

    def _set_scope_common(self) -> None:
        self._change_scope(ScanScope(kind=ScanScopeKind.COMMON))

    def _change_scope(self, scope: ScanScope) -> None:
        if self._locked or self._source is None:
            return
        self._scope = scope
        self._ctx.scopes.set(self._source, self._online, scope)
        self._update_scope_label()
        self._request_scan(force=False)
        self._update_controls()
        self._update_message()
        self._notify_changed()

    def _scope_for_folder(
        self, folder: Path, *, include_common: bool = True
    ) -> ScanScope | None:
        """把选中的文件夹换算成扫描范围；不在来源挂载点之内时返回 None。

        include_common=True：常见目录 + 所选文件夹；False：仅所选文件夹。
        """
        source = self._source
        if source is None:
            return None
        mount_real = os.path.realpath(os.fspath(source.mount_point))
        folder_real = os.path.realpath(os.fspath(folder))
        if not os.path.isdir(folder_real):
            return None
        try:
            if os.path.commonpath([mount_real, folder_real]) != mount_real:
                return None
        except ValueError:
            return None
        rel = os.path.relpath(folder_real, mount_real)
        if rel == ".":
            # 选了挂载点本身，等于扫描整个分区。
            return ScanScope(kind=ScanScopeKind.WHOLE)
        rel_text = rel.replace(os.sep, "/")
        if rel_text == ".." or rel_text.startswith("../"):
            return None
        kind = (
            ScanScopeKind.COMMON_PLUS if include_common else ScanScopeKind.FOLDER_ONLY
        )
        return ScanScope(kind=kind, extra_rel_path=rel_text)

    def _apply_folder_choice(
        self, folder: Path, *, include_common: bool = True
    ) -> bool:
        if self._locked or self._source is None:
            return False
        scope = self._scope_for_folder(folder, include_common=include_common)
        if scope is None:
            self._show_invalid_folder_dialog()
            return False
        self._change_scope(scope)
        return True

    def _choose_folder(self, *, include_common: bool = True) -> None:
        source = self._source
        if self._locked or source is None:
            return
        if self._scope_popover.get_visible():
            self._scope_popover.popdown()
        root = self.get_root()
        parent = root if isinstance(root, Gtk.Window) else None
        try:
            chooser = Gtk.FileChooserNative.new(
                "选择扫描文件夹",
                parent,
                Gtk.FileChooserAction.SELECT_FOLDER,
                "选择",
                "取消",
            )
            chooser.set_current_folder(Gio.File.new_for_path(os.fspath(source.mount_point)))
            chooser.connect("response", self._on_folder_response, include_common)
        except Exception:
            logger.exception("打开文件夹选择器失败")
            return
        self._file_chooser = chooser
        chooser.show()

    def _on_folder_response(
        self,
        chooser: Gtk.FileChooserNative,
        response_id: int,
        include_common: bool = True,
    ) -> None:
        try:
            if response_id == Gtk.ResponseType.ACCEPT:
                chosen = chooser.get_file()
                if chosen is not None:
                    path = chosen.get_path()
                    if path:
                        self._apply_folder_choice(
                            Path(path), include_common=include_common
                        )
        finally:
            if self._file_chooser is chooser:
                self._file_chooser = None
            try:
                chooser.destroy()
            except Exception:
                pass

    def _show_invalid_folder_dialog(self) -> None:
        source = self._source
        mount = os.fspath(source.mount_point) if source is not None else ""
        try:
            dialog = Adw.AlertDialog(
                heading="所选文件夹不在来源设备内",
                body=f"只能选择来源设备挂载点（{_display_text(mount)}）之内的文件夹。",
            )
            dialog.add_response("ok", "确定")
            dialog.connect("response", self._on_alert_response)
            self._alert_dialog = dialog
            root = self.get_root()
            parent = root if isinstance(root, Gtk.Widget) else self
            dialog.present(parent)
        except Exception:
            logger.debug("显示文件夹提示失败", exc_info=True)

    def _on_alert_response(self, dialog: Adw.AlertDialog, _response: str) -> None:
        if self._alert_dialog is dialog:
            self._alert_dialog = None

    def _update_scope_label(self) -> None:
        source = self._source
        if source is None:
            self._scope_button.set_label("扫描范围")
            self._scope_button.set_tooltip_text("请先选择来源设备")
            return
        scope = self._scope
        if scope.kind is ScanScopeKind.WHOLE:
            self._scope_button.set_label("扫描范围：整个分区")
            self._scope_button.set_tooltip_text("扫描整个分区（仍不跨文件系统）")
        elif scope.kind is ScanScopeKind.COMMON_PLUS:
            self._scope_button.set_label("扫描范围：常见目录 + 所选文件夹")
            extra = scope.extra_rel_path
            if extra:
                self._scope_button.set_tooltip_text(
                    f"扫描范围：常见目录 + 所选文件夹\n所选文件夹：{_display_text(extra)}"
                )
            else:
                self._scope_button.set_tooltip_text("扫描范围：常见目录 + 所选文件夹")
        elif scope.kind is ScanScopeKind.FOLDER_ONLY:
            self._scope_button.set_label("扫描范围：仅所选文件夹")
            extra = scope.extra_rel_path
            if extra:
                self._scope_button.set_tooltip_text(
                    f"只扫描所选文件夹（不扫描常见目录）\n所选文件夹：{_display_text(extra)}"
                )
            else:
                self._scope_button.set_tooltip_text("只扫描所选文件夹（不扫描常见目录）")
        else:
            self._scope_button.set_label("扫描范围：常见目录")
            self._scope_button.set_tooltip_text("扫描常见目录（DCIM、Pictures 等）")

    # ---------------------------------------------------------------- 选择

    def _on_file_click(
        self,
        gesture: Gtk.GestureClick,
        _n_press: int,
        _x: float,
        _y: float,
        rel_path: str,
    ) -> None:
        if self._locked:
            return
        state = gesture.get_current_event_state()
        ctrl = bool(state & Gdk.ModifierType.CONTROL_MASK)
        shift = bool(state & Gdk.ModifierType.SHIFT_MASK)
        self._list_view.grab_focus()
        self._handle_file_click(rel_path, ctrl=ctrl, shift=shift)

    def _handle_file_click(
        self, rel_path: str, *, ctrl: bool = False, shift: bool = False
    ) -> None:
        if self._locked or rel_path not in self._filtered_set:
            return
        if shift:
            order = [file.rel_path for file in self._filtered]
            try:
                target_index = order.index(rel_path)
            except ValueError:
                return
            if self._anchor is not None and self._anchor in self._filtered_set:
                anchor_index = order.index(self._anchor)
            else:
                anchor_index = target_index
                self._anchor = rel_path
            low, high = sorted((anchor_index, target_index))
            range_paths = set(order[low : high + 1])
            if ctrl:
                self._selected.update(range_paths)
            else:
                self._selected = range_paths
        elif ctrl:
            if rel_path in self._selected:
                self._selected.discard(rel_path)
            else:
                self._selected.add(rel_path)
            self._anchor = rel_path
        else:
            self._selected = {rel_path}
            self._anchor = rel_path
        self._selection_changed()

    def _on_key_pressed(
        self,
        _controller: Gtk.EventControllerKey,
        keyval: int,
        _keycode: int,
        state: Gdk.ModifierType,
    ) -> bool:
        if self._locked:
            return False
        if keyval not in (Gdk.KEY_a, Gdk.KEY_A):
            return False
        if not (state & Gdk.ModifierType.CONTROL_MASK):
            return False
        if state & (
            Gdk.ModifierType.SHIFT_MASK
            | Gdk.ModifierType.ALT_MASK
            | Gdk.ModifierType.SUPER_MASK
        ):
            return False
        self._select_all_filtered()
        return True

    def _select_all_filtered(self) -> None:
        if self._locked:
            return
        self._selected = {file.rel_path for file in self._filtered}
        self._anchor = None
        self._selection_changed()

    def _on_group_check_toggled(
        self, _check: Gtk.CheckButton, item: _GroupRowItem
    ) -> None:
        if self._syncing_checks:
            return
        if self._locked:
            self._refresh_header_checks()
            return
        paths = item.rel_paths
        all_selected = all(path in self._selected for path in paths)
        if all_selected:
            self._selected.difference_update(paths)
        else:
            self._selected.update(paths)
        self._selection_changed()

    def _on_group_toggle_clicked(
        self, _button: Gtk.Button, item: _GroupRowItem
    ) -> None:
        """点击组头收起或展开该组；收起只隐藏文件行，不改变筛选和选择。"""
        if self._locked:
            return
        if item.key in self._collapsed_groups:
            self._collapsed_groups.discard(item.key)
        else:
            self._collapsed_groups.add(item.key)
        self._rebuild()

    def _selection_changed(self) -> None:
        self._sync_file_selection_visuals()
        self._refresh_header_checks()
        self._update_status()
        self._notify_changed()

    def _sync_file_selection_visuals(self) -> None:
        for rel_path, widgets in self._bound_file_rows.items():
            self._sync_one_file_row(widgets, rel_path)

    def _sync_one_file_row(self, widgets: _FileWidgets, rel_path: str) -> None:
        if rel_path in self._selected:
            widgets.root.add_css_class("selected")
        else:
            widgets.root.remove_css_class("selected")

    def _refresh_header_checks(self) -> None:
        if not self._bound_headers:
            return
        self._syncing_checks = True
        try:
            for widgets in list(self._bound_headers.values()):
                selected = sum(
                    1 for path in widgets.item.rel_paths if path in self._selected
                )
                self._set_check_state(
                    widgets.check, selected, widgets.item.total_count
                )
        finally:
            self._syncing_checks = False

    @staticmethod
    def _set_check_state(check: Gtk.CheckButton, selected: int, total: int) -> None:
        if selected <= 0:
            check.set_active(False)
            check.set_inconsistent(False)
        elif selected >= total:
            check.set_active(True)
            check.set_inconsistent(False)
        else:
            check.set_active(True)
            check.set_inconsistent(True)

    def _clear_selection(self) -> None:
        self._selected.clear()
        self._anchor = None

    # ---------------------------------------------------------------- 列表数据与刷新

    def _sort_files(self, files: list[MediaFile], by: str) -> list[MediaFile]:
        if by == _SORT_NAME:
            return sorted(
                files, key=lambda file: (file.name.casefold(), file.name, file.rel_path)
            )
        return sorted(files, key=self._snapshot_sort_key)

    def _snapshot_sort_key(self, file: MediaFile) -> tuple[bool, datetime, str, str]:
        capture = self._captures.get(file.rel_path)
        value = capture.value if capture is not None else None
        return (value is None, value or datetime.min, file.name, file.rel_path)

    def _matches_filter(self, file: MediaFile) -> bool:
        if self._filter_kind is not None and file.kind is not self._filter_kind:
            return False
        if self._date_start is None and self._date_end is None:
            return True
        capture = self._captures.get(file.rel_path)
        if capture is None or capture.value is None:
            return False
        day = capture.value.date()
        if self._date_start is not None and day < self._date_start:
            return False
        if self._date_end is not None and day > self._date_end:
            return False
        return True

    def _group_title(self, key: date | None, files: list[MediaFile]) -> str:
        if key is None:
            return "未知日期"
        base = f"{key.year:04d}-{key.month:02d}-{key.day:02d}"
        subfolder = self._ctx.settings.settings.subfolder
        if subfolder.mode is SubfolderMode.BY_DATE:
            capture = self._captures.get(files[0].rel_path)
            if capture is not None:
                rel_dir = naming.subfolder_rel_dir(subfolder, capture)
                if subfolder.date_format in (DateFormat.YMD_DASH, DateFormat.YMD_SLASH):
                    return rel_dir
                return f"{base} · 归入 {rel_dir}"
        return base

    def _rebuild(self) -> None:
        files = self._result.files if self._result is not None else []
        filtered = [file for file in files if self._matches_filter(file)]
        if self._group:
            ordered = self._sort_files(filtered, _SORT_TIME)
        else:
            ordered = self._sort_files(filtered, self._sort_by)

        items: list[_RowItem] = []
        if self._group:
            groups: dict[date | None, list[MediaFile]] = {}
            for file in ordered:
                capture = self._captures.get(file.rel_path)
                key = (
                    capture.value.date()
                    if capture is not None and capture.value is not None
                    else None
                )
                groups.setdefault(key, []).append(file)
            keys = sorted(groups, key=lambda key: (key is None, key or date.min))
            for key in keys:
                group_files = groups[key]
                collapsed = key in self._collapsed_groups
                items.append(
                    _GroupRowItem(
                        key,
                        self._group_title(key, group_files),
                        group_files,
                        collapsed=collapsed,
                    )
                )
                if not collapsed:
                    for file in group_files:
                        items.append(_FileRowItem(file, self._captures[file.rel_path]))
        else:
            for file in ordered:
                items.append(_FileRowItem(file, self._captures[file.rel_path]))

        self._filtered = ordered
        self._filtered_set = {file.rel_path for file in ordered}
        self._compute_stats()

        # 旧行可能还在等下一次布局才被解除绑定；先清掉映射，新行自己会重新登记。
        self._bound_file_rows.clear()
        self._bound_headers.clear()
        self._store.splice(0, self._store.get_n_items(), items)
        self._update_message()
        self._update_status()

    def _compute_stats(self) -> None:
        stats = _FilteredStats()
        result = self._result
        if result is not None:
            stats.non_media = result.non_media_count
            for file in self._filtered:
                if file.kind is MediaKind.PHOTO:
                    stats.photo += 1
                elif file.kind is MediaKind.RAW:
                    stats.raw += 1
                elif file.kind is MediaKind.VIDEO:
                    stats.video += 1
                stats.main_bytes += file.size
            if self._filtered:
                matches = sidecars.assign_sidecars(
                    result.files, result.sidecars, in_scope=set(self._filtered)
                )
                stats.sidecar_count = len(matches)
                stats.sidecar_bytes = sum(match.sidecar.size for match in matches)
        self._filtered_stats = stats

    def _clear_result(self) -> None:
        self._result = None
        self._captures = {}
        self._files_by_rel = {}
        self._collapsed_groups.clear()
        self._filtered = []
        self._filtered_set = set()
        self._filtered_stats = _FilteredStats()
        self._empty_reason = None
        self._empty_error = ""
        self._bound_file_rows.clear()
        self._bound_headers.clear()
        self._store.splice(0, self._store.get_n_items(), [])

    # ---------------------------------------------------------------- 行工厂

    def _on_row_setup(self, _factory: Gtk.SignalListItemFactory, _list_item: Gtk.ListItem) -> None:
        pass

    def _on_row_bind(self, _factory: Gtk.SignalListItemFactory, list_item: Gtk.ListItem) -> None:
        # 构造预览区时窗口可能还没接上显示；等真正绑定行时再确保样式已加载。
        _ensure_css()
        existing = list_item.get_child()
        if existing is not None:
            self._detach_row_child(list_item, existing)
        item = list_item.get_item()
        if not isinstance(item, _RowItem):
            list_item.set_child(None)
            return
        if isinstance(item, _GroupRowItem):
            widgets = self._build_header_widgets(item)
            root = widgets.root
            root._header_widgets = widgets  # type: ignore[attr-defined]
            root._group_key = item.key  # type: ignore[attr-defined]
            list_item.set_child(root)
            self._bound_headers[item.key] = widgets
            widgets.check.set_sensitive(not self._locked and self._source is not None)
            widgets.toggle_button.set_sensitive(
                not self._locked and self._source is not None
            )
            return
        if isinstance(item, _FileRowItem):
            widgets = self._build_file_widgets(item)
            root = widgets.root
            root._file_widgets = widgets  # type: ignore[attr-defined]
            root._rel_path = item.file.rel_path  # type: ignore[attr-defined]
            list_item.set_child(root)
            self._bound_file_rows[item.file.rel_path] = widgets
            self._sync_one_file_row(widgets, item.file.rel_path)
            self._request_thumbnail(list_item, item, widgets)

    def _on_row_unbind(self, _factory: Gtk.SignalListItemFactory, list_item: Gtk.ListItem) -> None:
        child = list_item.get_child()
        if child is not None:
            self._detach_row_child(list_item, child)

    def _detach_row_child(self, list_item: Gtk.ListItem, child: Gtk.Widget) -> None:
        widgets = getattr(child, "_file_widgets", None)
        if isinstance(widgets, _FileWidgets):
            rel_path = getattr(child, "_rel_path", None)
            if self._bound_file_rows.get(rel_path) is widgets:
                del self._bound_file_rows[rel_path]
            widgets.thumb_key = None
        header = getattr(child, "_header_widgets", None)
        if isinstance(header, _HeaderWidgets):
            key = getattr(child, "_group_key", None)
            if self._bound_headers.get(key) is header:
                del self._bound_headers[key]
        if list_item.get_child() is child:
            list_item.set_child(None)

    def _build_file_widgets(self, item: _FileRowItem) -> _FileWidgets:
        file = item.file
        root = Gtk.Box(orientation=Gtk.Orientation.HORIZONTAL, spacing=10)
        root.add_css_class("preview-row")
        root.set_margin_top(2)
        root.set_margin_bottom(2)

        stack = Gtk.Stack()
        stack.add_css_class("preview-thumb")
        stack.set_size_request(56, 56)
        stack.set_halign(Gtk.Align.CENTER)
        stack.set_valign(Gtk.Align.CENTER)
        icon_name = _ICON_BY_KIND.get(file.kind, "image-x-generic-symbolic")
        icon = Gtk.Image.new_from_icon_name(icon_name)
        icon.set_pixel_size(32)
        icon.set_halign(Gtk.Align.CENTER)
        icon.set_valign(Gtk.Align.CENTER)
        stack.add_named(icon, "icon")
        picture = Gtk.Picture()
        picture.set_content_fit(Gtk.ContentFit.CONTAIN)
        picture.set_can_shrink(True)
        picture.set_halign(Gtk.Align.CENTER)
        picture.set_valign(Gtk.Align.CENTER)
        stack.add_named(picture, "picture")
        stack.set_visible_child_name("icon")

        text_box = Gtk.Box(orientation=Gtk.Orientation.VERTICAL, spacing=2)
        text_box.set_hexpand(True)
        display_name = _display_text(file.name)
        name_label = Gtk.Label(label=display_name)
        name_label.set_xalign(0)
        name_label.set_hexpand(True)
        name_label.set_ellipsize(Pango.EllipsizeMode.MIDDLE)
        name_label.set_tooltip_text(display_name)

        time_text, weak = self._time_label_info(item.capture)
        time_label = Gtk.Label(label=time_text)
        time_label.set_xalign(0)
        time_label.set_hexpand(True)
        time_label.set_ellipsize(Pango.EllipsizeMode.END)
        if weak:
            time_label.add_css_class("dim-label")
        time_label.set_tooltip_text(f"拍摄时间来源：{self._source_label(item.capture)}")
        size_label = Gtk.Label(label=humanize.format_size(file.size))
        size_label.set_xalign(1)
        size_label.add_css_class("dim-label")
        meta_box = Gtk.Box(orientation=Gtk.Orientation.HORIZONTAL, spacing=8)
        meta_box.append(time_label)
        meta_box.append(size_label)
        text_box.append(name_label)
        text_box.append(meta_box)
        root.append(stack)
        root.append(text_box)

        gesture = Gtk.GestureClick.new()
        gesture.set_button(1)
        gesture.connect("pressed", self._on_file_click, file.rel_path)
        root.add_controller(gesture)
        return _FileWidgets(
            root=root,
            stack=stack,
            icon=icon,
            picture=picture,
            name_label=name_label,
            time_label=time_label,
            size_label=size_label,
        )

    def _build_header_widgets(self, item: _GroupRowItem) -> _HeaderWidgets:
        root = Gtk.Box(orientation=Gtk.Orientation.HORIZONTAL, spacing=8)
        root.add_css_class("preview-group-header")
        root.set_margin_top(6)
        root.set_margin_bottom(2)

        check = Gtk.CheckButton()
        check.set_valign(Gtk.Align.CENTER)
        check.set_tooltip_text(f"选择 {item.title} 的全部文件")
        selected = sum(1 for path in item.rel_paths if path in self._selected)
        self._set_check_state(check, selected, item.total_count)
        check.connect("toggled", self._on_group_check_toggled, item)

        title_label = Gtk.Label(label=_display_text(item.title))
        title_label.set_xalign(0)
        title_label.add_css_class("heading")
        count_label = Gtk.Label(
            label=f"{item.total_count} 个文件 · {humanize.format_size(item.total_size)}"
        )
        count_label.set_xalign(0)
        count_label.add_css_class("dim-label")
        count_label.set_hexpand(True)

        arrow = Gtk.Image.new_from_icon_name(
            "pan-end-symbolic" if item.collapsed else "pan-down-symbolic"
        )
        arrow.set_pixel_size(16)
        arrow.set_valign(Gtk.Align.CENTER)

        toggle_button = Gtk.Button()
        toggle_button.add_css_class("flat")
        toggle_button.set_hexpand(True)
        toggle_button.set_halign(Gtk.Align.FILL)
        toggle_button.set_tooltip_text(
            f"{'展开' if item.collapsed else '收起'} {_display_text(item.title)}"
        )
        toggle_content = Gtk.Box(orientation=Gtk.Orientation.HORIZONTAL, spacing=8)
        toggle_content.set_hexpand(True)
        toggle_content.append(arrow)
        toggle_content.append(title_label)
        toggle_content.append(count_label)
        toggle_button.set_child(toggle_content)
        toggle_button.connect("clicked", self._on_group_toggle_clicked, item)

        root.append(check)
        root.append(toggle_button)
        return _HeaderWidgets(
            item=item,
            root=root,
            check=check,
            toggle_button=toggle_button,
            arrow=arrow,
            title_label=title_label,
            count_label=count_label,
        )

    def _time_label_info(self, capture: CaptureTime) -> tuple[str, bool]:
        source = capture.source
        if capture.value is None:
            return "未知日期 · 未知", True
        label = _TIME_SOURCE_LABELS.get(source, "未知")
        text = f"{capture.value:%Y-%m-%d %H:%M:%S} · {label}"
        weak = source not in (TimeSource.EXIF, TimeSource.CONTAINER)
        return text, weak

    @staticmethod
    def _source_label(capture: CaptureTime) -> str:
        if capture.value is None:
            return "未知"
        return _TIME_SOURCE_LABELS.get(capture.source, "未知")

    def _request_thumbnail(
        self,
        list_item: Gtk.ListItem,
        item: _FileRowItem,
        widgets: _FileWidgets,
    ) -> None:
        if not self._ctx.settings.settings.show_thumbnails:
            widgets.thumb_key = None
            return
        mode = self._cache_mode
        if mode is None and self._source is not None:
            mode = scan_cache.cache_mode_for(self._source, self._online)
            self._cache_mode = mode
        if mode is None:
            widgets.thumb_key = None
            return
        file = item.file
        key = (file.rel_path, file.mtime_ns, file.size)
        widgets.thumb_key = key

        def on_thumbnail(data: bytes | None) -> None:
            self._apply_thumbnail(list_item, item, widgets, key, data)

        try:
            self._ctx.thumbnails.request(
                file.path,
                file.kind,
                size=file.size,
                mtime_ns=file.mtime_ns,
                device_key=mode.key,
                persistent=mode.persistent,
                callback=on_thumbnail,
            )
        except Exception:
            logger.debug("请求缩略图失败", exc_info=True)
            widgets.thumb_key = None

    def _apply_thumbnail(
        self,
        list_item: Gtk.ListItem,
        item: _FileRowItem,
        widgets: _FileWidgets,
        key: tuple[str, int, int],
        data: bytes | None,
    ) -> None:
        try:
            # 行控件会被复用：必须确认这一行现在还是那个文件、还是那次绑定。
            if widgets.thumb_key != key:
                return
            if list_item.get_child() is not widgets.root:
                return
            if list_item.get_item() is not item:
                return
            if data:
                texture = Gdk.Texture.new_from_bytes(GLib.Bytes.new(data))
                widgets.picture.set_paintable(texture)
                widgets.stack.set_visible_child_name("picture")
            else:
                widgets.picture.set_paintable(None)
                widgets.stack.set_visible_child_name("icon")
        except Exception:
            logger.debug("应用缩略图失败", exc_info=True)
            try:
                widgets.picture.set_paintable(None)
                widgets.stack.set_visible_child_name("icon")
            except Exception:
                pass

    # ---------------------------------------------------------------- 提示与状态栏

    def _on_rescan_clicked(self, _button: Gtk.Button) -> None:
        if not self._locked:
            self.rescan(force=True)

    def _on_cancel_clicked(self, _button: Gtk.Button) -> None:
        self.cancel_scan()

    def _set_message(
        self,
        title: str,
        body: str = "",
        actions: Sequence[tuple[str, Callable[[], None]]] = (),
    ) -> None:
        self._message_title.set_label(title)
        self._message_body.set_label(body)
        self._message_body.set_visible(bool(body))
        self._clear_message_actions()
        base_sensitive = (not self._locked) and self._source is not None
        self._message_buttons = []
        for index, (label, callback) in enumerate(actions):
            button = Gtk.Button(label=label)
            if index == 0:
                button.add_css_class("suggested-action")
            button.connect("clicked", self._on_message_action_clicked, callback)
            button.set_sensitive(base_sensitive)
            self._message_actions_box.append(button)
            self._message_buttons.append(button)
        self._message_actions_box.set_visible(bool(actions))
        self._content_stack.set_visible_child_name("message")

    def _clear_message_actions(self) -> None:
        child = self._message_actions_box.get_first_child()
        while child is not None:
            next_child = child.get_next_sibling()
            self._message_actions_box.remove(child)
            child = next_child
        self._message_buttons = []

    def _on_message_action_clicked(
        self, _button: Gtk.Button, callback: Callable[[], None]
    ) -> None:
        if self._locked:
            return
        try:
            callback()
        except Exception:
            logger.exception("预览区提示按钮动作失败")

    def _update_message(self) -> None:
        if self._source is None:
            if self._online:
                self._set_message(
                    "请选择来源设备",
                    "请从上面的来源设备下拉框选择一个设备。",
                )
            else:
                self._set_message(
                    "请插入存储设备",
                    "插入存储卡或 U 盘后，这里会显示可导入的照片和视频。",
                )
            return
        if self._scanning and self._result is None:
            self._set_message("正在扫描媒体文件…")
            return
        if self._result is None:
            if self._empty_reason == "cancel":
                self._set_message(
                    "已取消扫描",
                    "可以重新扫描当前设备。",
                    [("重新扫描", lambda: self.rescan(force=False))],
                )
            elif self._empty_reason == "error":
                self._set_message(
                    "扫描失败",
                    self._empty_error or "扫描时发生错误。",
                    [("重新扫描", lambda: self.rescan(force=False))],
                )
            else:
                self._set_message(
                    "请重新扫描",
                    "",
                    [("重新扫描", lambda: self.rescan(force=False))],
                )
            return
        if not self._result.files:
            self._set_message(
                "没有找到媒体文件",
                "当前扫描范围内没有照片或视频。可以扫描整个分区，或选择一个文件夹。",
                [
                    ("扫描整个分区", self._set_scope_whole),
                    (
                        "扫描指定文件夹",
                        lambda: self._choose_folder(include_common=False),
                    ),
                ],
            )
            return
        if not self._filtered:
            self._set_message(
                "没有符合筛选条件的文件",
                "调整类型或拍摄日期范围后再试。",
                [("清除筛选", self._clear_filters_from_message)],
            )
            return
        self._content_stack.set_visible_child_name("list")

    def _update_status(self) -> None:
        stats = self._filtered_stats
        selected = len(self._selected)
        hidden = sum(
            1 for rel_path in self._selected if rel_path not in self._filtered_set
        )
        include_sidecars = self._ctx.settings.settings.import_sidecars
        total_bytes = stats.main_bytes + (
            stats.sidecar_bytes if include_sidecars else 0
        )
        selected_text = f"已选 {selected} 个"
        if hidden:
            selected_text += f"（其中 {hidden} 个不在当前筛选结果中）"
        text = (
            f"{selected_text} / 共 {len(self._filtered)} 个，"
            f"照片 {stats.photo}、RAW {stats.raw}、视频 {stats.video}，"
            f"合计大小 {humanize.format_size(total_bytes)}；"
            f"附属文件 {stats.sidecar_count} 个，非媒体文件 {stats.non_media} 个"
        )
        self._status_label.set_label(text)
        self._status_label.set_tooltip_text(text)

    def _update_controls(self) -> None:
        base = (not self._locked) and self._source is not None
        self._kind_dropdown.set_sensitive(base)
        self._date_button.set_sensitive(base)
        self._group_switch.set_sensitive(base)
        self._sort_dropdown.set_sensitive(base and not self._group)
        self._rescan_button.set_sensitive(base and not self._scanning)
        self._scope_button.set_sensitive(base)
        for widgets in self._bound_headers.values():
            widgets.check.set_sensitive(base)
            widgets.toggle_button.set_sensitive(base)
        for button in self._message_buttons:
            button.set_sensitive(base)
        can_cancel = self._pending_scan or (
            self._worker_active and not self._worker_cancelling
        )
        self._cancel_button.set_sensitive(can_cancel)

    def _notify_changed(self) -> None:
        try:
            self._on_changed()
        except Exception:
            logger.exception("预览区变更回调出错")

    def _on_destroy(self, _widget: Gtk.Widget) -> None:
        self._destroyed = True
        self._pending_scan = False
        self._scanning = False
        token = self._worker_token
        if token is not None:
            token.cancel()
        self._stop_pulse_timer()

    def _on_setting_changed(self, name: str) -> None:
        if self._destroyed:
            return
        if name == "subfolder":
            self.refresh_settings()
