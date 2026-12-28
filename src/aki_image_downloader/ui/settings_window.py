"""设置窗口：媒体 / 时间 / 其他三页（3.2）。

修改后立即生效；时间页的改动只需重新计算日期，不必重新扫描。
时间页的设置不保存，页面顶部注明"以下设置仅本次运行有效，关闭程序后恢复默认"。
"""

from __future__ import annotations

import os
from dataclasses import replace
from typing import TYPE_CHECKING

import gi

gi.require_version("Adw", "1")
gi.require_version("Gtk", "4.0")
from gi.repository import Adw, Gtk  # noqa: E402

from ..core import reports
from ..core.capture_time import parse_custom_exts
from ..core.humanize import format_size
from ..core.models import OffsetScope, Theme
from ..core.settings import DEFAULT_THUMBNAIL_CACHE_LIMIT, THUMBNAIL_CACHE_LIMITS

if TYPE_CHECKING:
    from ..app import AppContext

# 媒体类型下拉框：标签与取值（3.2）。顺序与需求说明一致，默认选中"所有"。
_SCOPE_ITEMS: tuple[tuple[str, OffsetScope], ...] = (
    ("图片（含 RAW）", OffsetScope.IMAGE),
    ("视频", OffsetScope.VIDEO),
    ("所有", OffsetScope.ALL),
    ("自定义", OffsetScope.CUSTOM),
)
_THEME_ITEMS: tuple[tuple[str, Theme], ...] = (
    ("亮", Theme.LIGHT),
    ("暗", Theme.DARK),
    ("跟随系统", Theme.SYSTEM),
)


def _limit_label(limit: int) -> str:
    """缩略图缓存上限的显示文字：256 MB / 1 GB / …。"""
    if limit >= 1 << 30:
        return f"{limit // (1 << 30)} GB"
    return f"{limit // (1 << 20)} MB"


_CACHE_LIMIT_LABELS = tuple(_limit_label(limit) for limit in THUMBNAIL_CACHE_LIMITS)


def _scope_index(scope: OffsetScope) -> int:
    for index, (_label, value) in enumerate(_SCOPE_ITEMS):
        if value is scope:
            return index
    return 0


def _theme_index(theme: Theme) -> int:
    for index, (_label, value) in enumerate(_THEME_ITEMS):
        if value is theme:
            return index
    return len(_THEME_ITEMS) - 1


class SettingsWindow(Adw.PreferencesWindow):
    """设置窗口。

    改设置一律通过 ctx.settings.set(字段名, 值)：SettingsStore 会保存并通知监听者，主窗口自己
    订阅 ctx.settings.connect 来刷新设备列表、主题、缩略图等，这里不用管主窗口。
    时间页的设置通过 ctx.runtime.set_time_offset(...) 替换，主窗口订阅 ctx.runtime.connect。
    按钮直接调用服务：ctx.thumbnails.clear()、ctx.scan_cache.clear()、reports.clear_logs()、
    reports.open_log_dir()。
    """

    def __init__(self, parent: Gtk.Window, ctx: AppContext, page: str = "media") -> None:
        """page：打开时显示哪一页，取 "media"（媒体）、"time"（时间）、"other"（其他）。"""
        super().__init__(transient_for=parent)
        self._ctx = ctx
        self._time = ctx.runtime.time_offset
        self._syncing = True
        self._clear_logs_dialog: Adw.AlertDialog | None = None
        self._started_id = 0
        self._finished_id = 0

        self.set_title("设置")
        self.set_default_size(720, 720)

        self._pages: dict[str, Adw.PreferencesPage] = {
            "media": self._build_media_page(),
            "time": self._build_time_page(),
            "other": self._build_other_page(),
        }
        for pref_page in self._pages.values():
            self.add(pref_page)

        self._sync_time_widgets()
        self._syncing = False
        self._apply_import_lock()
        self._refresh_cache_size()

        self.set_visible_page(self._pages.get(page, self._pages["media"]))
        self.connect("map", self._on_map)
        self.connect("close-request", self._on_close_request)
        self.connect("destroy", self._on_destroy)
        self._started_id = ctx.controller.connect("started", self._on_import_started)
        self._finished_id = ctx.controller.connect("finished", self._on_import_finished)

    # ------------------------------------------------------------ 媒体页

    def _build_media_page(self) -> Adw.PreferencesPage:
        settings = self._ctx.settings.settings
        page = Adw.PreferencesPage(
            title="媒体", icon_name="image-x-generic-symbolic"
        )

        display_group = Adw.PreferencesGroup(title="预览")
        self._show_thumbnails_row = Adw.SwitchRow(
            title="显示文件缩略图",
            subtitle="关闭后预览显示类型图标、文件名和时间",
        )
        self._show_thumbnails_row.set_active(settings.show_thumbnails)
        self._show_thumbnails_row.connect(
            "notify::active", self._on_switch_changed, "show_thumbnails"
        )
        display_group.add(self._show_thumbnails_row)

        self._cpu_count = max(1, os.cpu_count() or 1)
        self._threads_combo = Adw.ComboRow(title="加载缩略图使用 CPU 核心数")
        self._threads_combo.set_model(
            Gtk.StringList.new(
                ["自动"] + [str(i) for i in range(1, self._cpu_count + 1)]
            )
        )
        threads = settings.thumbnail_threads
        if threads is None or not (1 <= threads <= self._cpu_count):
            threads_index = 0
        else:
            threads_index = threads
        self._threads_combo.set_selected(threads_index)
        self._threads_combo.connect("notify::selected", self._on_threads_changed)
        display_group.add(self._threads_combo)
        page.add(display_group)

        import_group = Adw.PreferencesGroup(title="导入")
        self._import_sidecars_row = Adw.SwitchRow(
            title="导入附属文件",
            subtitle="同时导入与主文件同名的 XMP、THM 等附属文件",
        )
        self._import_sidecars_row.set_active(settings.import_sidecars)
        self._import_sidecars_row.connect(
            "notify::active", self._on_switch_changed, "import_sidecars"
        )
        import_group.add(self._import_sidecars_row)
        page.add(import_group)

        cache_group = Adw.PreferencesGroup(title="缓存")
        self._cache_size_row = Adw.ActionRow(title="缩略图缓存大小")
        self._cache_size_row.set_activatable(False)
        cache_group.add(self._cache_size_row)

        self._cache_limit_combo = Adw.ComboRow(title="缩略图缓存上限")
        self._cache_limit_combo.set_model(
            Gtk.StringList.new(list(_CACHE_LIMIT_LABELS))
        )
        current_limit = settings.thumbnail_cache_limit_bytes
        if current_limit in THUMBNAIL_CACHE_LIMITS:
            limit_index = THUMBNAIL_CACHE_LIMITS.index(current_limit)
        else:
            limit_index = THUMBNAIL_CACHE_LIMITS.index(
                DEFAULT_THUMBNAIL_CACHE_LIMIT
            )
        self._cache_limit_combo.set_selected(limit_index)
        self._cache_limit_combo.connect(
            "notify::selected", self._on_cache_limit_changed
        )
        cache_group.add(self._cache_limit_combo)

        clear_thumbnails_row = Adw.ActionRow(title="清理缩略图缓存")
        self._clear_thumbnails_button = Gtk.Button(label="清除缩略图")
        self._clear_thumbnails_button.set_valign(Gtk.Align.CENTER)
        self._clear_thumbnails_button.connect(
            "clicked", self._on_clear_thumbnails_clicked
        )
        clear_thumbnails_row.add_suffix(self._clear_thumbnails_button)
        cache_group.add(clear_thumbnails_row)

        clear_scan_row = Adw.ActionRow(title="清理扫描缓存")
        self._clear_scan_button = Gtk.Button(label="清除扫描缓存")
        self._clear_scan_button.set_valign(Gtk.Align.CENTER)
        self._clear_scan_button.connect("clicked", self._on_clear_scan_clicked)
        clear_scan_row.add_suffix(self._clear_scan_button)
        cache_group.add(clear_scan_row)
        page.add(cache_group)

        return page

    # ------------------------------------------------------------ 时间页

    def _build_time_page(self) -> Adw.PreferencesPage:
        page = Adw.PreferencesPage(
            title="时间", icon_name="preferences-system-time-symbolic"
        )
        group = Adw.PreferencesGroup(
            title="时间戳补正",
            description="以下设置仅本次运行有效，关闭程序后恢复默认",
        )
        self._time_group = group

        self._time_enable_row = Adw.SwitchRow(
            title="是否启用时间戳补正",
            subtitle="关闭时生效偏移为 0",
        )
        self._time_enable_row.set_active(self._time.enabled)
        self._time_enable_row.connect(
            "notify::active", self._on_time_enabled_changed
        )
        group.add(self._time_enable_row)

        self._offset_adjustment = Gtk.Adjustment(
            value=0.0,
            lower=-12.0,
            upper=12.0,
            step_increment=0.5,
            page_increment=1.0,
            page_size=0.0,
        )
        self._offset_adjustment.connect(
            "value-changed", self._on_offset_value_changed
        )
        self._offset_spin = Adw.SpinRow(
            adjustment=self._offset_adjustment,
            digits=1,
            climb_rate=0.5,
            title="时间戳补正偏移值",
            subtitle="−12 至 +12 小时，步进 0.5 小时",
        )
        group.add(self._offset_spin)

        self._offset_scale = Gtk.Scale(
            orientation=Gtk.Orientation.HORIZONTAL,
            adjustment=self._offset_adjustment,
            digits=1,
        )
        self._offset_scale.set_hexpand(True)
        self._offset_scale.set_draw_value(True)
        self._offset_scale.set_value_pos(Gtk.PositionType.RIGHT)
        self._offset_scale.add_mark(-12.0, Gtk.PositionType.BOTTOM, "−12h")
        self._offset_scale.add_mark(0.0, Gtk.PositionType.BOTTOM, "0")
        self._offset_scale.add_mark(12.0, Gtk.PositionType.BOTTOM, "+12h")
        # 普通 Gtk.Box 会被 PreferencesGroup 排到所有行之后，滑块要放进 PreferencesRow
        # 才能紧跟在数值输入框下面。
        slider_row = Adw.PreferencesRow()
        slider_row.set_activatable(False)
        slider_box = Gtk.Box(orientation=Gtk.Orientation.VERTICAL, spacing=4)
        slider_box.set_margin_top(8)
        slider_box.set_margin_bottom(8)
        slider_box.set_margin_start(12)
        slider_box.set_margin_end(12)
        slider_label = Gtk.Label(label="拖动滑块调整偏移值")
        slider_label.set_xalign(0)
        slider_label.add_css_class("dim-label")
        slider_box.append(slider_label)
        slider_box.append(self._offset_scale)
        slider_row.set_child(slider_box)
        group.add(slider_row)

        self._scope_combo = Adw.ComboRow(title="使用时间戳补正的媒体类型")
        self._scope_combo.set_model(
            Gtk.StringList.new([label for label, _value in _SCOPE_ITEMS])
        )
        self._scope_combo.set_selected(_scope_index(self._time.scope))
        self._scope_combo.connect("notify::selected", self._on_scope_changed)
        group.add(self._scope_combo)

        self._ext_entry = Adw.EntryRow(title="自定义使用时间戳补正的媒体类型")
        self._ext_entry.set_show_apply_button(False)
        self._ext_entry.set_text(", ".join(self._time.custom_exts))
        self._ext_entry.connect("notify::text", self._on_ext_text_changed)
        group.add(self._ext_entry)

        self._ext_hint_label = Gtk.Label(
            label="用逗号分隔扩展名，例如 jpg, cr3, mp4"
        )
        self._ext_hint_label.set_xalign(0)
        self._ext_hint_label.set_wrap(True)
        self._ext_hint_label.add_css_class("dim-label")
        self._ext_hint_label.set_margin_top(6)
        self._ext_hint_label.set_margin_start(12)
        self._ext_hint_label.set_margin_end(12)
        group.add(self._ext_hint_label)

        self._ext_error_label = Gtk.Label()
        self._ext_error_label.set_xalign(0)
        self._ext_error_label.set_wrap(True)
        self._ext_error_label.add_css_class("error")
        self._ext_error_label.set_margin_start(12)
        self._ext_error_label.set_margin_end(12)
        self._ext_error_label.set_margin_bottom(6)
        self._ext_error_label.set_visible(False)
        group.add(self._ext_error_label)

        page.add(group)
        return page

    # ------------------------------------------------------------ 其他页

    def _build_other_page(self) -> Adw.PreferencesPage:
        settings = self._ctx.settings.settings
        page = Adw.PreferencesPage(title="其他", icon_name="emblem-system-symbolic")

        appearance_group = Adw.PreferencesGroup(title="外观")
        self._theme_combo = Adw.ComboRow(title="主题")
        self._theme_combo.set_model(
            Gtk.StringList.new([label for label, _value in _THEME_ITEMS])
        )
        self._theme_combo.set_selected(_theme_index(settings.theme))
        self._theme_combo.connect("notify::selected", self._on_theme_changed)
        appearance_group.add(self._theme_combo)
        page.add(appearance_group)

        devices_group = Adw.PreferencesGroup(title="设备")
        self._include_internal_row = Adw.SwitchRow(
            title="是否识别内置存储设备",
            subtitle="目标所在分区始终不会出现在来源列表里",
        )
        self._include_internal_row.set_active(settings.include_internal_devices)
        self._include_internal_row.connect(
            "notify::active", self._on_switch_changed, "include_internal_devices"
        )
        devices_group.add(self._include_internal_row)
        page.add(devices_group)

        import_group = Adw.PreferencesGroup(title="导入")
        self._hash_verify_row = Adw.SwitchRow(
            title="哈希校验",
            subtitle="同名文件按内容哈希判定，复制完成后比对校验",
        )
        self._hash_verify_row.set_active(settings.hash_verify)
        self._hash_verify_row.connect(
            "notify::active", self._on_switch_changed, "hash_verify"
        )
        import_group.add(self._hash_verify_row)
        page.add(import_group)

        logs_group = Adw.PreferencesGroup(title="日志")
        view_logs_row = Adw.ActionRow(title="日志所在路径")
        self._view_logs_button = Gtk.Button(label="查看日志所在路径")
        self._view_logs_button.set_valign(Gtk.Align.CENTER)
        self._view_logs_button.connect("clicked", self._on_view_logs_clicked)
        view_logs_row.add_suffix(self._view_logs_button)
        logs_group.add(view_logs_row)

        clear_logs_row = Adw.ActionRow(title="导入记录和冲突报告")
        self._clear_logs_button = Gtk.Button(label="清理日志")
        self._clear_logs_button.set_valign(Gtk.Align.CENTER)
        self._clear_logs_button.connect("clicked", self._on_clear_logs_clicked)
        clear_logs_row.add_suffix(self._clear_logs_button)
        logs_group.add(clear_logs_row)
        page.add(logs_group)

        return page

    # ------------------------------------------------------------ 媒体页行为

    def _on_switch_changed(self, row: Adw.SwitchRow, _pspec: object, key: str) -> None:
        if self._syncing:
            return
        self._ctx.settings.set(key, bool(row.get_active()))

    def _on_threads_changed(self, row: Adw.ComboRow, _pspec: object) -> None:
        if self._syncing:
            return
        index = row.get_selected()
        if index == 0:
            self._ctx.settings.set("thumbnail_threads", None)
        elif 1 <= index <= self._cpu_count:
            self._ctx.settings.set("thumbnail_threads", int(index))

    def _on_cache_limit_changed(self, row: Adw.ComboRow, _pspec: object) -> None:
        if self._syncing:
            return
        index = row.get_selected()
        if 0 <= index < len(THUMBNAIL_CACHE_LIMITS):
            self._ctx.settings.set(
                "thumbnail_cache_limit_bytes", THUMBNAIL_CACHE_LIMITS[index]
            )

    def _on_clear_thumbnails_clicked(self, _button: Gtk.Button) -> None:
        self._ctx.thumbnails.clear()
        self._refresh_cache_size()
        self.add_toast(Adw.Toast.new("已清除缩略图缓存"))

    def _on_clear_scan_clicked(self, _button: Gtk.Button) -> None:
        self._ctx.scan_cache.clear()
        self.add_toast(Adw.Toast.new("已清除扫描缓存"))

    def _refresh_cache_size(self) -> None:
        size = self._ctx.thumbnails.cache_size_bytes()
        self._cache_size_row.set_subtitle(f"当前占用：{format_size(size)}")

    def _on_map(self, *_args: object) -> None:
        self._refresh_cache_size()

    # ------------------------------------------------------------ 时间页行为

    def _sync_time_widgets(self) -> None:
        """按运行期设置初始化时间页控件（不触发写回）。"""
        syncing = self._syncing
        self._syncing = True
        try:
            self._time_enable_row.set_active(self._time.enabled)
            self._scope_combo.set_selected(_scope_index(self._time.scope))
            self._offset_adjustment.set_value(
                self._time.hours if self._time.enabled else 0.0
            )
            self._update_time_sensitivity()
        finally:
            self._syncing = syncing

    def _on_time_enabled_changed(self, row: Adw.SwitchRow, _pspec: object) -> None:
        if self._syncing:
            return
        if row.get_active():
            new = replace(self._time, enabled=True)
            if new.scope is OffsetScope.CUSTOM:
                parsed = self._parse_ext_text()
                if parsed is not None:
                    new = replace(new, custom_exts=parsed)
            else:
                self._set_ext_error("")
            self._time = new
            self._ctx.runtime.set_time_offset(new)
            self._set_offset_display(new.hours)
        else:
            self._set_ext_error("")
            # hours 保留关闭前的值，重新打开时恢复（3.2）
            self._time = replace(self._time, enabled=False)
            self._ctx.runtime.set_time_offset(self._time)
            self._set_offset_display(0.0)
        self._update_time_sensitivity()

    def _set_offset_display(self, value: float) -> None:
        syncing = self._syncing
        self._syncing = True
        try:
            self._offset_adjustment.set_value(value)
        finally:
            self._syncing = syncing

    def _on_offset_value_changed(self, adjustment: Gtk.Adjustment) -> None:
        if self._syncing or not self._time.enabled:
            return
        value = adjustment.get_value()
        snapped = max(-12.0, min(12.0, round(value * 2) / 2))
        if abs(snapped - value) > 1e-9:
            self._set_offset_display(snapped)
        if snapped == self._time.hours:
            return
        self._time = replace(self._time, hours=snapped)
        self._ctx.runtime.set_time_offset(self._time)

    def _on_scope_changed(self, row: Adw.ComboRow, _pspec: object) -> None:
        if self._syncing or not self._time.enabled:
            return
        index = row.get_selected()
        if not (0 <= index < len(_SCOPE_ITEMS)):
            return
        scope = _SCOPE_ITEMS[index][1]
        new = replace(self._time, scope=scope)
        if scope is OffsetScope.CUSTOM:
            parsed = self._parse_ext_text()
            if parsed is not None:
                new = replace(new, custom_exts=parsed)
        else:
            self._set_ext_error("")
        self._time = new
        self._ctx.runtime.set_time_offset(new)
        self._update_time_sensitivity()

    def _on_ext_text_changed(self, _row: Adw.EntryRow, _pspec: object) -> None:
        if self._syncing or not self._time.enabled:
            return
        if self._time.scope is not OffsetScope.CUSTOM:
            return
        parsed = self._parse_ext_text()
        if parsed is None or parsed == self._time.custom_exts:
            return
        self._time = replace(self._time, custom_exts=parsed)
        self._ctx.runtime.set_time_offset(self._time)

    def _parse_ext_text(self) -> tuple[str, ...] | None:
        """校验自定义扩展名；不合法时显示原因并返回 None。"""
        try:
            parsed = parse_custom_exts(self._ext_entry.get_text())
        except ValueError as error:
            self._set_ext_error(str(error))
            return None
        self._set_ext_error("")
        return parsed

    def _set_ext_error(self, message: str) -> None:
        self._ext_error_label.set_label(message)
        self._ext_error_label.set_visible(bool(message))
        if message:
            self._ext_entry.add_css_class("error")
        else:
            self._ext_entry.remove_css_class("error")

    def _update_time_sensitivity(self) -> None:
        running = self._ctx.controller.running
        self._time_enable_row.set_sensitive(not running)
        editable = self._time.enabled and not running
        self._offset_spin.set_sensitive(editable)
        self._offset_scale.set_sensitive(editable)
        self._scope_combo.set_sensitive(editable)
        self._ext_entry.set_sensitive(
            editable and self._time.scope is OffsetScope.CUSTOM
        )

    # ------------------------------------------------------------ 其他页行为

    def _on_theme_changed(self, row: Adw.ComboRow, _pspec: object) -> None:
        if self._syncing:
            return
        index = row.get_selected()
        if 0 <= index < len(_THEME_ITEMS):
            self._ctx.settings.set("theme", _THEME_ITEMS[index][1])

    def _on_view_logs_clicked(self, _button: Gtk.Button) -> None:
        reports.open_log_dir()

    def _on_clear_logs_clicked(self, _button: Gtk.Button) -> None:
        if self._clear_logs_dialog is not None:
            return
        dialog = Adw.AlertDialog(
            heading="清理日志？",
            body="将删除导入记录和所有冲突报告，不会删除任何照片。",
        )
        dialog.add_response("cancel", "取消")
        dialog.add_response("clear", "清理")
        dialog.set_response_appearance(
            "clear", Adw.ResponseAppearance.DESTRUCTIVE
        )
        dialog.set_close_response("cancel")
        dialog.set_default_response("cancel")
        dialog.connect("response", self._on_clear_logs_response)
        self._clear_logs_dialog = dialog
        dialog.present(self)

    def _on_clear_logs_response(
        self, _dialog: Adw.AlertDialog, response: str
    ) -> None:
        self._clear_logs_dialog = None
        if response == "clear":
            reports.clear_logs()
            self.add_toast(Adw.Toast.new("已清理导入记录和冲突报告"))

    # ------------------------------------------------------------ 导入锁定

    def _on_import_started(self, _controller: object) -> None:
        self._apply_import_lock()

    def _on_import_finished(self, _controller: object, _summary: object) -> None:
        self._apply_import_lock()

    def _apply_import_lock(self) -> None:
        running = self._ctx.controller.running
        self._import_sidecars_row.set_sensitive(not running)
        self._hash_verify_row.set_sensitive(not running)
        self._update_time_sensitivity()

    # ------------------------------------------------------------ 清理

    def _on_close_request(self, *_args: object) -> bool:
        self._disconnect_controller()
        return False

    def _on_destroy(self, *_args: object) -> None:
        self._disconnect_controller()

    def _disconnect_controller(self) -> None:
        for signal_id in (self._started_id, self._finished_id):
            if signal_id:
                self._ctx.controller.disconnect(signal_id)
        self._started_id = 0
        self._finished_id = 0


__all__ = ["SettingsWindow"]
