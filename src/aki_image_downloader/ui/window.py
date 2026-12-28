"""主窗口（3.1）。

布局（docs/index.png）：顶行是来源设备下拉框、设置按钮、关于按钮；中间是媒体文件预览
（ui/preview.py 的 PreviewPane，自带工具栏和状态栏）；下面是目标路径预览和子文件夹设置按钮；
底部是导入按钮和退出按钮。时间偏移标记在来源设备下拉框下方、预览上方。

主窗口负责：
- 来源设备下拉框、设备热插拔刷新、"设备已插入但未挂载"提示、时间偏移标记。
- 目标路径预览：设置目标目录、目标卷校验、目标盘未挂载时的禁用。
- 导入按钮（文案随选择变化、未选时二次确认）、导入期间锁定（3.1"导入期间锁定"）、取消导入。
- 退出按钮和关闭窗口：导入进行中要先确认，取消后等临时文件清理完（finished 信号）再退出。
- 打开设置窗口（ui/settings_window.py）、关于页面（ui/about.py）、子文件夹设置（ui/subfolder_dialog.py）。
- 订阅 ctx.settings.connect 和 ctx.runtime.connect，响应设置和时间偏移的变化。

导入本身交给 ctx.controller（ui/import_controller.py）：start() 发起，cancel() 取消，
started / finished 信号用来加锁和解锁。
"""

from __future__ import annotations

import logging
import os
from pathlib import Path
from typing import TYPE_CHECKING

import gi

gi.require_version("Gtk", "4.0")
gi.require_version("Adw", "1")
gi.require_version("Pango", "1.0")

from gi.repository import Adw, GLib, Gtk, Pango  # noqa: E402

from ..core import devices, humanize, mounts, target  # noqa: E402
from ..core.models import (  # noqa: E402
    ImportRequest,
    SourceDevice,
    SubfolderMode,
    SubfolderSetting,
    TargetStatus,
    Theme,
)
from . import about, subfolder_dialog  # noqa: E402
from .preview import ImportScope, PreviewPane, SubfolderSummary  # noqa: E402
from .settings_window import SettingsWindow  # noqa: E402

if TYPE_CHECKING:
    from ..app import AppContext

logger = logging.getLogger(__name__)

APP_NAME = "Aki 图片下载器"

_NO_DEVICE_TEXT = "请插入存储设备"
_CHOOSE_DEVICE_TEXT = "请选择来源设备"
_UNMOUNTED_TEXT = "设备已插入但未挂载，请在文件管理器中挂载"
_TARGET_UNSET_TEXT = "点击设置目标目录"
_TARGET_NOT_MOUNTED_TEXT = "目标盘未挂载"

__all__ = ["APP_NAME", "MainWindow", "apply_theme", "format_device_label", "format_offset_marker"]


def apply_theme(theme: Theme) -> None:
    """把 settings.theme 应用到 Adw（3.2：亮 / 暗 / 跟随系统）。"""
    if theme is Theme.LIGHT:
        scheme = Adw.ColorScheme.FORCE_LIGHT
    elif theme is Theme.DARK:
        scheme = Adw.ColorScheme.FORCE_DARK
    else:
        scheme = Adw.ColorScheme.DEFAULT
    Adw.StyleManager.get_default().set_color_scheme(scheme)


def format_device_label(device: SourceDevice) -> str:
    """来源设备下拉框里的一项：卷标、挂载点、总容量与剩余容量。"""
    label = device.label.strip() or "无卷标"
    total = humanize.format_size(device.total_bytes)
    free = humanize.format_size(device.free_bytes)
    return f"{label} · {device.mount_point} · 总 {total}，剩余 {free}"


def format_offset_marker(hours: float) -> str:
    """时间偏移标记的文字，如"时间偏移 +1h 已启用"。"""
    return f"时间偏移 {hours:+g}h 已启用"


class MainWindow(Adw.ApplicationWindow):
    def __init__(self, application: Adw.Application, ctx: AppContext) -> None:
        super().__init__(application=application)
        self._ctx = ctx
        ctx.main_window = self

        self._sources: tuple[SourceDevice, ...] = ()
        self._selected_block: str | None = None
        self._target_dir: Path | None = None
        self._target_status: TargetStatus | None = None
        self._importing = False
        self._exit_after_import = False
        self._force_close = False
        self._source_initialized = False
        self._updating_devices = False
        self._ui_ready = False
        self._target_chooser: Gtk.FileChooserNative | None = None
        self._import_dialog: Adw.AlertDialog | None = None
        self._exit_dialog: Adw.AlertDialog | None = None
        self._settings_windows: list[Gtk.Window] = []
        self._last_message = ""

        settings = ctx.settings.settings
        self.set_title(APP_NAME)
        self.set_default_size(settings.window_width, settings.window_height)
        self._build_ui()

        self.connect("close-request", self._on_close_request)
        self.connect("destroy", self._on_destroy)
        ctx.settings.connect(self._on_setting_changed)
        ctx.runtime.connect(self._on_time_offset_changed)
        ctx.controller.connect("started", self._on_import_started)
        ctx.controller.connect("finished", self._on_import_finished)

        self._ui_ready = True
        self._target_dir = self._target_dir_from_settings()
        self._refresh_offset_marker()
        self.refresh_devices()

    # ---------------------------------------------------------------- 构建界面

    def _build_ui(self) -> None:
        self._toast_overlay = Adw.ToastOverlay()
        toolbar = Adw.ToolbarView()
        header = Adw.HeaderBar()
        header.set_title_widget(Adw.WindowTitle(title=APP_NAME))
        toolbar.add_top_bar(header)
        self._toast_overlay.set_child(toolbar)
        self.set_content(self._toast_overlay)

        content = Gtk.Box(orientation=Gtk.Orientation.VERTICAL, spacing=12)
        content.set_margin_top(12)
        content.set_margin_bottom(12)
        content.set_margin_start(18)
        content.set_margin_end(18)
        toolbar.set_content(content)
        self._content = content

        # 顶行：来源设备、设置、关于
        top_row = Gtk.Box(orientation=Gtk.Orientation.HORIZONTAL, spacing=8)
        self._source_dropdown = Gtk.DropDown.new_from_strings([_NO_DEVICE_TEXT])
        self._source_dropdown.set_hexpand(True)
        self._source_dropdown.set_valign(Gtk.Align.CENTER)
        self._source_dropdown.set_tooltip_text("选择来源设备")
        self._source_dropdown.connect("notify::selected", self._on_source_dropdown_changed)
        top_row.append(self._source_dropdown)
        self._settings_button = self._make_icon_button(
            "preferences-system-symbolic", "设置", self._on_settings_clicked
        )
        self._about_button = self._make_icon_button(
            "help-about-symbolic", "关于", self._on_about_clicked
        )
        top_row.append(self._settings_button)
        top_row.append(self._about_button)
        content.append(top_row)

        # 设备已插入但未挂载的提示
        self._unmounted_banner = Adw.Banner(title=_UNMOUNTED_TEXT)
        self._unmounted_banner.set_revealed(False)
        content.append(self._unmounted_banner)

        # 时间偏移标记（在来源设备下方、预览上方）
        self._offset_marker = Gtk.Button()
        self._offset_marker.add_css_class("pill")
        self._offset_marker.add_css_class("accent")
        self._offset_marker.set_halign(Gtk.Align.START)
        self._offset_marker.set_tooltip_text("点击打开时间设置")
        self._offset_marker.connect("clicked", self._on_time_offset_clicked)
        self._offset_marker.set_visible(False)
        content.append(self._offset_marker)

        # 预览区（工具栏和状态栏由它自己负责）
        self._preview = PreviewPane(self._ctx, self._on_preview_changed)
        self._preview.set_vexpand(True)
        self._preview.set_hexpand(True)
        content.append(self._preview)

        # 目标路径预览 + 子文件夹设置
        target_row = Gtk.Box(orientation=Gtk.Orientation.HORIZONTAL, spacing=8)
        self._target_button = Gtk.Button()
        self._target_button.set_hexpand(True)
        self._target_button.add_css_class("pill")
        self._target_button.set_tooltip_text("点击设置或更改目标目录")
        self._target_button.connect("clicked", self._on_target_clicked)
        target_box = Gtk.Box(orientation=Gtk.Orientation.HORIZONTAL, spacing=4)
        self._target_label = Gtk.Label(xalign=0.0)
        self._target_label.set_hexpand(True)
        self._target_label.set_ellipsize(Pango.EllipsizeMode.MIDDLE)
        self._target_label.set_text(_TARGET_UNSET_TEXT)
        self._subfolder_separator = Gtk.Label(label="/")
        self._subfolder_separator.add_css_class("dim-label")
        self._subfolder_separator.set_visible(False)
        self._subfolder_label = Gtk.Label(xalign=0.0)
        # 颜色和字重都区分（不只依赖颜色）
        self._subfolder_label.add_css_class("accent")
        self._subfolder_label.add_css_class("heading")
        self._set_bold(self._subfolder_label)
        self._subfolder_label.set_ellipsize(Pango.EllipsizeMode.END)
        self._subfolder_label.set_visible(False)
        target_box.append(self._target_label)
        target_box.append(self._subfolder_separator)
        target_box.append(self._subfolder_label)
        self._target_button.set_child(target_box)
        target_row.append(self._target_button)
        self._subfolder_button = self._make_icon_button(
            "folder-symbolic", "子文件夹设置", self._on_subfolder_clicked
        )
        target_row.append(self._subfolder_button)
        content.append(target_row)

        # 底部：导入、退出
        bottom_row = Gtk.Box(orientation=Gtk.Orientation.HORIZONTAL, spacing=12)
        self._import_button = Gtk.Button()
        self._import_button.add_css_class("pill")
        self._import_button.add_css_class("suggested-action")
        self._import_button.set_hexpand(True)
        self._import_button.set_label("导入")
        self._import_button.set_sensitive(False)
        self._import_button.connect("clicked", self._on_import_clicked)
        bottom_row.append(self._import_button)
        self._exit_button = Gtk.Button(label="退出")
        self._exit_button.add_css_class("pill")
        self._exit_button.connect("clicked", self._on_exit_clicked)
        bottom_row.append(self._exit_button)
        content.append(bottom_row)

    @staticmethod
    def _make_icon_button(
        icon_name: str, tooltip: str, callback: object
    ) -> Gtk.Button:
        button = Gtk.Button.new_from_icon_name(icon_name)
        button.set_tooltip_text(tooltip)
        button.set_valign(Gtk.Align.CENTER)
        button.add_css_class("circular")
        button.add_css_class("flat")
        button.connect("clicked", callback)  # type: ignore[arg-type]
        return button

    @staticmethod
    def _set_bold(label: Gtk.Label) -> None:
        attrs = Pango.AttrList()
        attrs.insert(Pango.attr_weight_new(Pango.Weight.BOLD))
        label.set_attributes(attrs)
        label.set_use_markup(False)

    # ---------------------------------------------------------------- 设备列表

    def _current_source(self) -> SourceDevice | None:
        if self._selected_block is None:
            return None
        for source in self._sources:
            if source.block_device == self._selected_block:
                return source
        return None

    def _target_dir_from_settings(self) -> Path | None:
        value = self._ctx.settings.settings.last_target_dir
        return Path(value) if value else None

    def _target_block_device(self) -> str | None:
        if self._target_dir is None:
            return None
        try:
            return mounts.block_device_of(self._target_dir)
        except Exception:
            logger.debug("无法确定目标目录所在块设备", exc_info=True)
            return None

    def _target_exclude_block_device(self) -> str | None:
        """要排除在来源之外的块设备：只在目标卷校验通过时返回（4.5）。

        目标盘未挂载或换了盘时，目标目录路径的最深已存在祖先会落到父分区（通常是根分区），
        不能拿它当目标分区排除；此时返回 None，来源列表不排除任何分区。
        """
        if self._target_dir is None:
            return None
        settings = self._ctx.settings.settings
        try:
            status = target.check_target(
                self._target_dir, settings.last_target_volume, None
            )
        except Exception:
            logger.exception("校验目标目录失败")
            return None
        if status is not TargetStatus.OK:
            return None
        return self._target_block_device()

    def refresh_devices(self) -> None:
        """重新列出来源设备、更新未挂载提示并重新校验目标卷（3.1、4.1、4.5）。

        设备热插拔时由应用的 DeviceMonitor 回调调用；设置变化和设置目标目录后也会调用。
        """
        if not self._ui_ready:
            return
        settings = self._ctx.settings.settings
        self._target_dir = self._target_dir_from_settings()
        # 先校验目标卷，只有通过时才用目标目录所在块设备排除来源；
        # 目标盘未挂载时目标路径会落到父分区，不能把父分区误当目标分区排除。
        target_block = self._target_exclude_block_device()
        try:
            sources = devices.list_sources(
                include_internal=settings.include_internal_devices,
                exclude_block_device=target_block,
            )
            unmounted = devices.has_unmounted_removable()
        except Exception:
            logger.exception("读取来源设备列表失败")
            sources, unmounted = [], False
        self._unmounted_banner.set_revealed(bool(unmounted))

        previous_block = self._selected_block
        self._sources = tuple(sources)
        self._selected_block = None
        selected_index = 0
        if previous_block is not None:
            for index, source in enumerate(self._sources, start=1):
                if source.block_device == previous_block:
                    self._selected_block = previous_block
                    selected_index = index
                    break

        self._updating_devices = True
        try:
            if self._sources:
                labels = [_CHOOSE_DEVICE_TEXT] + [
                    format_device_label(source) for source in self._sources
                ]
                self._source_dropdown.set_model(Gtk.StringList.new(labels))
            else:
                self._source_dropdown.set_model(Gtk.StringList.new([_NO_DEVICE_TEXT]))
            self._source_dropdown.set_selected(selected_index)
            self._source_dropdown.set_sensitive(
                bool(self._sources) and not self._importing
            )
        finally:
            self._updating_devices = False

        online = tuple(self._sources)
        if self._selected_block is not None:
            # 所选设备还在：保持选中，只刷新在线设备集合
            self._preview.refresh_devices(online)
        elif not self._source_initialized or previous_block is not None:
            # 首次初始化或所选设备已拔出
            self._preview.set_source(None, online)
        else:
            # 还没选过设备，但设备插拔了：更新在线集合，
            # 让预览区在"没有设备"和"有设备但未选择"的提示之间切换
            self._preview.refresh_devices(online)
        self._source_initialized = True

        # 热插拔、设置变化后都重新校验目标卷（4.5）
        self._refresh_target_status()

    def _on_source_dropdown_changed(self, dropdown: Gtk.DropDown, _pspec: object) -> None:
        if self._updating_devices or self._importing:
            return
        index = dropdown.get_selected()
        source: SourceDevice | None = None
        if 1 <= index <= len(self._sources):
            source = self._sources[index - 1]
        block = source.block_device if source is not None else None
        if block == self._selected_block:
            return
        self._selected_block = block
        self._preview.set_source(source, tuple(self._sources))
        self._refresh_target_status()

    # ---------------------------------------------------------------- 目标路径

    def _refresh_target_status(self) -> None:
        if not self._ui_ready:
            return
        settings = self._ctx.settings.settings
        self._target_dir = self._target_dir_from_settings()
        if self._target_dir is None:
            self._target_status = None
        else:
            try:
                self._target_status = target.check_target(
                    self._target_dir, settings.last_target_volume, self._current_source()
                )
            except Exception:
                logger.exception("校验目标目录失败")
                self._target_status = TargetStatus.NOT_WRITABLE
        self._update_target_display()
        self._refresh_subfolder_display()
        self._refresh_import_button()

    def _update_target_display(self) -> None:
        status = self._target_status
        error = False
        if self._target_dir is None:
            text = _TARGET_UNSET_TEXT
        elif status is TargetStatus.OK:
            text = os.fspath(self._target_dir)
        elif status in (TargetStatus.NOT_MOUNTED, TargetStatus.CHANGED):
            text = _TARGET_NOT_MOUNTED_TEXT
            error = True
        elif status is TargetStatus.IS_SYMLINK:
            text = "目标目录是符号链接"
            error = True
        elif status is TargetStatus.SAME_AS_SOURCE:
            text = "目标不能与来源在同一分区"
            error = True
        elif status is TargetStatus.NOT_WRITABLE:
            text = "目标目录不可写"
            error = True
        else:
            text = _TARGET_UNSET_TEXT
        self._target_label.set_text(text)
        if error:
            self._target_label.add_css_class("error")
        else:
            self._target_label.remove_css_class("error")
        self._target_label.set_tooltip_text(
            os.fspath(self._target_dir) if self._target_dir is not None else _TARGET_UNSET_TEXT
        )

    def _refresh_subfolder_display(self) -> None:
        if not self._ui_ready:
            return
        setting = self._ctx.settings.settings.subfolder
        visible = (
            self._target_dir is not None
            and self._target_status is TargetStatus.OK
            and setting.mode is not SubfolderMode.NONE
        )
        self._subfolder_label.set_visible(visible)
        self._subfolder_separator.set_visible(visible)
        if not visible:
            self._subfolder_label.set_tooltip_text(None)
            return
        summary: SubfolderSummary | None
        try:
            summary = self._preview.subfolder_summary(setting)
        except Exception:
            logger.exception("计算子文件夹预览失败")
            summary = None
        self._subfolder_label.set_text(self._subfolder_text(setting, summary))
        tooltip = None
        if summary is not None and summary.per_dir:
            tooltip = "\n".join(
                f"{rel}：{count} 个文件" for rel, count in summary.per_dir
            )
        self._subfolder_label.set_tooltip_text(tooltip)

    @staticmethod
    def _subfolder_text(
        setting: SubfolderSetting, summary: SubfolderSummary | None
    ) -> str:
        if setting.mode is SubfolderMode.FIXED:
            return setting.fixed_name or "子文件夹"
        if setting.mode is not SubfolderMode.BY_DATE:
            return ""
        if summary is None or summary.count <= 0:
            return "按日期"
        if summary.earliest is not None:
            base = summary.earliest
        elif summary.count == 1 and summary.per_dir:
            base = summary.per_dir[0][0]
        else:
            base = "未知日期"
        if summary.count > 1:
            return f"{base}（共 {summary.count} 个子文件夹）"
        return base

    def _on_target_clicked(self, *_args: object) -> None:
        if self._importing or self._target_chooser is not None:
            return
        chooser = Gtk.FileChooserNative.new(
            "选择目标目录",
            self,
            Gtk.FileChooserAction.SELECT_FOLDER,
            "选择",
            "取消",
        )
        chooser.set_modal(True)
        chooser.connect("response", self._on_target_chooser_response)
        self._target_chooser = chooser
        chooser.show()

    def _on_target_chooser_response(
        self, chooser: Gtk.FileChooserNative, response: int
    ) -> None:
        self._target_chooser = None
        file = chooser.get_file() if response == Gtk.ResponseType.ACCEPT else None
        try:
            chooser.destroy()
        except Exception:
            pass
        if self._importing or file is None:
            return
        path = file.get_path()
        if not path:
            self._show_message("请选择本地目录")
            return
        self.set_target_directory(Path(path))

    def set_target_directory(self, path: Path) -> None:
        """选好目标目录后的校验与记录（3.1、4.5）。

        与来源同一分区、目标目录本身是符号链接、不可写时拒绝并保留原目标；
        通过后记录目标目录及其目标卷标识。
        """
        if self._importing:
            return
        candidate = Path(os.path.abspath(os.fspath(path)))
        source = self._current_source()
        try:
            status = target.check_target(candidate, None, source)
        except Exception:
            logger.exception("校验目标目录失败")
            self._show_message("无法校验目标目录，请重新选择")
            return
        if status is TargetStatus.SAME_AS_SOURCE:
            self._show_message("目标不能与来源在同一分区")
            return
        if status is TargetStatus.IS_SYMLINK:
            self._show_message("目标目录是符号链接，请重新选择")
            return
        if status is TargetStatus.NOT_WRITABLE:
            self._show_message("目标目录不可写，请重新选择")
            return
        if status is not TargetStatus.OK:
            self._show_message("目标目录不可用，请重新选择")
            return
        try:
            volume = target.identify_volume(candidate)
        except Exception:
            logger.exception("识别目标卷失败")
            self._show_message("无法识别目标卷，请重新选择")
            return
        self._ctx.settings.set("last_target_dir", os.fspath(candidate))
        self._ctx.settings.set("last_target_volume", volume)
        # 立即刷新设备列表（目标所在分区不能作为来源）并重新校验目标路径
        self.refresh_devices()

    # ---------------------------------------------------------------- 子文件夹设置

    def _on_subfolder_clicked(self, *_args: object) -> None:
        if self._importing:
            return
        subfolder_dialog.choose_subfolder(
            self, self._ctx.settings.settings.subfolder, self._on_subfolder_chosen
        )

    def _on_subfolder_chosen(self, setting: SubfolderSetting | None) -> None:
        if setting is None or self._importing:
            return
        self._ctx.settings.set("subfolder", setting)

    # ---------------------------------------------------------------- 时间偏移

    def _refresh_offset_marker(self) -> None:
        offset = self._ctx.runtime.time_offset
        active = bool(offset.enabled) and offset.hours != 0
        self._offset_marker.set_visible(active)
        if active:
            self._offset_marker.set_label(format_offset_marker(offset.hours))

    def _on_time_offset_changed(self) -> None:
        self._refresh_offset_marker()
        self._preview.refresh_dates()
        self._refresh_subfolder_display()
        self._refresh_import_button()

    def _on_time_offset_clicked(self, *_args: object) -> None:
        self._open_settings("time")

    # ---------------------------------------------------------------- 设置与关于

    def _open_settings(self, page: str | None = None) -> None:
        try:
            if page is None:
                window = SettingsWindow(self, self._ctx)
            else:
                window = SettingsWindow(self, self._ctx, page=page)
        except Exception:
            logger.exception("打开设置窗口失败")
            return
        self._settings_windows.append(window)
        # GTK 4.24 里正常关闭只发 close-request、不发 destroy；两种都接上，
        # 关闭或销毁后都不再保留引用。close-request 返回 False 让窗口正常关闭。
        for signal in ("close-request", "destroy"):
            try:
                window.connect(signal, self._on_settings_window_closed)
            except Exception:
                pass
        present = getattr(window, "present", None)
        if callable(present):
            present()

    def _on_settings_window_closed(self, window: Gtk.Window, *_args: object) -> bool:
        try:
            self._settings_windows.remove(window)
        except ValueError:
            pass
        return False

    def _on_settings_clicked(self, *_args: object) -> None:
        self._open_settings()

    def _on_about_clicked(self, *_args: object) -> None:
        about.show_about(self)

    def _on_setting_changed(self, name: str) -> None:
        if not self._ui_ready:
            return
        settings = self._ctx.settings.settings
        if name == "theme":
            apply_theme(settings.theme)
        elif name in ("show_thumbnails", "import_sidecars"):
            self._preview.refresh_settings()
            self._refresh_subfolder_display()
            self._refresh_import_button()
        elif name == "thumbnail_threads":
            self._ctx.thumbnails.set_photo_workers(settings.thumbnail_threads)
        elif name == "thumbnail_cache_limit_bytes":
            self._ctx.thumbnails.set_limit_bytes(settings.thumbnail_cache_limit_bytes)
        elif name == "include_internal_devices":
            self.refresh_devices()
        elif name == "subfolder":
            self._refresh_target_status()
        elif name in ("last_target_dir", "last_target_volume"):
            # 目标目录/目标卷变了：目标路径预览、导入按钮和设备列表（排除目标分区）都要刷新
            self.refresh_devices()
        elif name in ("window_width", "window_height", "hash_verify"):
            return
        else:
            return

    # ---------------------------------------------------------------- 预览回调

    def _on_preview_changed(self) -> None:
        if not self._ui_ready:
            return
        self._refresh_subfolder_display()
        self._refresh_import_button()

    # ---------------------------------------------------------------- 导入按钮

    def _refresh_import_button(self) -> None:
        if not self._ui_ready:
            return
        if self._importing:
            self._import_button.set_label("取消导入")
            self._import_button.set_sensitive(True)
            self._import_button.remove_css_class("suggested-action")
            self._import_button.add_css_class("destructive-action")
            return
        self._import_button.remove_css_class("destructive-action")
        self._import_button.add_css_class("suggested-action")
        settings = self._ctx.settings.settings
        scope = self._preview.import_scope()
        include_sidecars = settings.import_sidecars
        count = scope.file_count(include_sidecars)
        size = humanize.format_size(scope.total_bytes(include_sidecars))
        if scope.from_selection:
            label = f"导入所选 {count} 个文件（约 {size}）"
        else:
            label = f"导入当前筛选结果的全部 {count} 个文件（约 {size}）"
        self._import_button.set_label(label)
        self._import_button.set_sensitive(
            count > 0
            and self._target_status is TargetStatus.OK
            and self._current_source() is not None
        )

    def _start_import(self, scope: ImportScope) -> None:
        source = self._current_source()
        settings = self._ctx.settings.settings
        if (
            source is None
            or self._target_status is not TargetStatus.OK
            or not settings.last_target_dir
        ):
            return
        request = ImportRequest(
            source=source,
            files=scope.files,
            sidecars=scope.sidecars,
            target_root=Path(settings.last_target_dir),
            target_volume=settings.last_target_volume,
            subfolder=settings.subfolder,
            time_offset=self._ctx.runtime.time_offset,
            include_sidecars=settings.import_sidecars,
            hash_verify=settings.hash_verify,
        )
        if not self._ctx.controller.start(request, parent=self):
            # 已有导入任务在跑：忽略
            logger.debug("已有导入任务，忽略本次导入")

    def _confirm_import(self, scope: ImportScope) -> None:
        if self._import_dialog is not None:
            return
        settings = self._ctx.settings.settings
        include_sidecars = settings.import_sidecars
        count = scope.file_count(include_sidecars)
        size = humanize.format_size(scope.total_bytes(include_sidecars))
        body = (
            f"将导入当前筛选结果的全部 {count} 个文件（约 {size}）。\n"
            "导入开始后界面将锁定，直到导入结束。"
        )
        dialog = Adw.AlertDialog(heading="确认导入", body=body)
        dialog.add_response("cancel", "取消")
        dialog.add_response("import", "导入")
        dialog.set_response_appearance("import", Adw.ResponseAppearance.SUGGESTED)
        dialog.set_default_response("import")
        dialog.set_close_response("cancel")
        dialog.connect("response", self._on_import_dialog_response)
        self._import_dialog = dialog
        dialog.present(self)

    def _on_import_dialog_response(self, _dialog: Adw.AlertDialog, response: str) -> None:
        self._import_dialog = None
        if response != "import":
            return
        # 确认框期间扫描结果可能已更新：按当前范围重新构造请求，不再弹一次确认
        scope = self._current_import_scope()
        if scope is not None:
            self._start_import(scope)

    def _current_import_scope(self) -> ImportScope | None:
        """当前可以导入的范围；来源/目标无效或没有文件时返回 None。"""
        if self._importing:
            return None
        if self._current_source() is None or self._target_status is not TargetStatus.OK:
            return None
        scope = self._preview.import_scope()
        if scope.file_count(self._ctx.settings.settings.import_sidecars) <= 0:
            return None
        return scope

    def _begin_import(self) -> None:
        scope = self._current_import_scope()
        if scope is None:
            return
        if scope.from_selection:
            self._start_import(scope)
        else:
            self._confirm_import(scope)

    def _on_import_clicked(self, *_args: object) -> None:
        if self._importing:
            self._ctx.controller.cancel()
            return
        self._begin_import()

    # ---------------------------------------------------------------- 锁定与解锁

    def _on_import_started(self, _controller: object) -> None:
        self._set_importing(True)

    def _on_import_finished(self, _controller: object, _summary: object) -> None:
        self._set_importing(False)
        if self._exit_after_import:
            self._exit_after_import = False
            # 让其他 finished 监听者（导入窗口）先处理完，再关闭主窗口
            GLib.idle_add(self._close_after_import)

    def _set_importing(self, importing: bool) -> None:
        if not self._ui_ready:
            return
        self._importing = importing
        self._source_dropdown.set_sensitive(bool(self._sources) and not importing)
        self._target_button.set_sensitive(not importing)
        self._subfolder_button.set_sensitive(not importing)
        self._preview.set_locked(importing)
        if importing:
            self._refresh_import_button()
        else:
            self._refresh_target_status()

    # ---------------------------------------------------------------- 退出与关闭

    def _import_in_progress(self) -> bool:
        if self._importing:
            return True
        try:
            return bool(self._ctx.controller.running)
        except Exception:
            return False

    def _on_exit_clicked(self, *_args: object) -> None:
        if self._request_exit():
            return
        self.close()

    def _on_close_request(self, *_args: object) -> bool:
        blocked = self._request_exit()
        if not blocked:
            self._forget_main_window()
        return blocked

    def _request_exit(self) -> bool:
        """返回 True 表示先不关闭窗口（弹出确认或等待导入结束）。"""
        if self._force_close:
            self._save_window_size()
            return False
        if self._exit_after_import:
            return True
        if self._import_in_progress():
            self._confirm_exit()
            return True
        self._save_window_size()
        return False

    def _confirm_exit(self) -> None:
        if self._exit_dialog is not None:
            self._exit_dialog.present(self)
            return
        dialog = Adw.AlertDialog(
            heading="退出 Aki 图片下载器",
            body="导入正在进行中。退出将取消导入并等待临时文件清理，确定退出吗？",
        )
        dialog.add_response("cancel", "取消")
        dialog.add_response("exit", "退出")
        dialog.set_response_appearance("exit", Adw.ResponseAppearance.DESTRUCTIVE)
        dialog.set_default_response("cancel")
        dialog.set_close_response("cancel")
        dialog.connect("response", self._on_exit_dialog_response)
        self._exit_dialog = dialog
        dialog.present(self)

    def _on_exit_dialog_response(self, _dialog: Adw.AlertDialog, response: str) -> None:
        self._exit_dialog = None
        if response != "exit":
            return
        if not self._import_in_progress():
            self.close()
            return
        self._exit_after_import = True
        self._ctx.controller.cancel()

    def _close_after_import(self) -> bool:
        self._force_close = True
        if self._ctx.main_window is self:
            self.close()
        return False

    def _save_window_size(self) -> None:
        if self.is_maximized() or self.is_fullscreen():
            return
        width = self.get_width()
        height = self.get_height()
        if width <= 0 or height <= 0:
            return
        store = self._ctx.settings
        current = store.settings
        if width != current.window_width:
            store.set("window_width", width)
        if height != current.window_height:
            store.set("window_height", height)

    def _forget_main_window(self) -> None:
        if self._ctx.main_window is self:
            self._ctx.main_window = None

    def _on_destroy(self, *_args: object) -> None:
        self._forget_main_window()

    # ---------------------------------------------------------------- 提示

    def _show_message(self, text: str) -> None:
        self._last_message = text
        try:
            toast = Adw.Toast.new(text)
            toast.set_timeout(4)
            self._toast_overlay.add_toast(toast)
        except Exception:
            logger.debug("显示提示失败", exc_info=True)
