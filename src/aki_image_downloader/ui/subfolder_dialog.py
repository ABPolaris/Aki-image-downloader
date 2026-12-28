"""子文件夹设置窗口（3.1、4.5）。

用户可设置：是否存入子文件夹、存入固定的子文件夹、存入按特定规则命名的子文件夹。
固定名称用 naming.validate_fixed_subfolder 校验。
"""

from __future__ import annotations

from collections.abc import Callable

import gi

gi.require_version("Adw", "1")
gi.require_version("Gtk", "4.0")
from gi.repository import Adw, Gtk  # noqa: E402

from ..core import naming
from ..core.models import DateFormat, SubfolderMode, SubfolderSetting

_DATE_FORMATS = tuple(DateFormat)
_open_dialogs: set[SubfolderDialog] = set()


class SubfolderDialog(Adw.Window):
    """子文件夹设置窗口：不使用 / 固定名称 / 按日期三种模式。"""

    def __init__(
        self,
        parent: Gtk.Window | None,
        current: SubfolderSetting,
        on_done: Callable[[SubfolderSetting | None], None],
    ) -> None:
        super().__init__(transient_for=parent, modal=True)
        self._current = current
        self._on_done = on_done
        self._done = False
        self._syncing = True
        self.set_title("子文件夹设置")
        self.set_default_size(480, 400)
        self.set_resizable(False)

        self._build_ui()
        self.connect("close-request", self._on_close_request)
        self._sync_from_current()
        self._syncing = False
        self._update_state()

    def _build_ui(self) -> None:
        toolbar = Adw.ToolbarView()
        header = Adw.HeaderBar()
        header.set_title_widget(Gtk.Label(label="子文件夹设置"))

        self._cancel_button = Gtk.Button(label="取消")
        self._cancel_button.connect("clicked", self._on_cancel_clicked)
        header.pack_start(self._cancel_button)

        self._confirm_button = Gtk.Button(label="确定")
        self._confirm_button.add_css_class("suggested-action")
        self._confirm_button.connect("clicked", self._on_confirm_clicked)
        header.pack_end(self._confirm_button)
        toolbar.add_top_bar(header)

        box = Gtk.Box(orientation=Gtk.Orientation.VERTICAL, spacing=12)
        box.set_margin_top(24)
        box.set_margin_bottom(24)
        box.set_margin_start(24)
        box.set_margin_end(24)

        description = Gtk.Label(label="选择文件归入子文件夹的方式：")
        description.set_xalign(0)
        description.set_wrap(True)
        box.append(description)

        self._none_radio = Gtk.CheckButton(label="不存入子文件夹")
        self._fixed_radio = Gtk.CheckButton(label="存入固定名称的子文件夹")
        self._fixed_radio.set_group(self._none_radio)
        self._date_radio = Gtk.CheckButton(label="存入按日期命名的子文件夹")
        self._date_radio.set_group(self._none_radio)
        for radio in (self._none_radio, self._fixed_radio, self._date_radio):
            radio.connect("toggled", self._on_mode_toggled)
            box.append(radio)

        fixed_box = Gtk.Box(orientation=Gtk.Orientation.VERTICAL, spacing=6)
        fixed_box.set_margin_start(28)
        fixed_label = Gtk.Label(label="固定名称")
        fixed_label.set_xalign(0)
        fixed_box.append(fixed_label)
        self._fixed_entry = Gtk.Entry()
        self._fixed_entry.set_placeholder_text("例如：旅行")
        self._fixed_entry.set_hexpand(True)
        self._fixed_entry.connect("changed", self._on_fixed_entry_changed)
        fixed_box.append(self._fixed_entry)
        self._fixed_error_label = Gtk.Label()
        self._fixed_error_label.set_xalign(0)
        self._fixed_error_label.set_wrap(True)
        self._fixed_error_label.add_css_class("error")
        self._fixed_error_label.set_visible(False)
        fixed_box.append(self._fixed_error_label)
        box.append(fixed_box)

        date_box = Gtk.Box(orientation=Gtk.Orientation.VERTICAL, spacing=6)
        date_box.set_margin_start(28)
        date_label = Gtk.Label(label="日期格式")
        date_label.set_xalign(0)
        date_box.append(date_label)
        self._date_dropdown = Gtk.DropDown.new_from_strings(
            [date_format.value for date_format in _DATE_FORMATS]
        )
        date_box.append(self._date_dropdown)
        box.append(date_box)

        toolbar.set_content(box)
        self.set_content(toolbar)

    def _sync_from_current(self) -> None:
        current = self._current
        self._none_radio.set_active(current.mode is SubfolderMode.NONE)
        self._fixed_radio.set_active(current.mode is SubfolderMode.FIXED)
        self._date_radio.set_active(current.mode is SubfolderMode.BY_DATE)
        self._fixed_entry.set_text(current.fixed_name)
        try:
            date_index = _DATE_FORMATS.index(current.date_format)
        except ValueError:
            date_index = 0
        self._date_dropdown.set_selected(date_index)

    def _selected_mode(self) -> SubfolderMode:
        if self._fixed_radio.get_active():
            return SubfolderMode.FIXED
        if self._date_radio.get_active():
            return SubfolderMode.BY_DATE
        return SubfolderMode.NONE

    def _on_mode_toggled(self, _button: Gtk.CheckButton) -> None:
        if self._syncing:
            return
        self._update_state()

    def _on_fixed_entry_changed(self, _entry: Gtk.Entry) -> None:
        if self._syncing:
            return
        self._update_state()

    def _update_state(self) -> None:
        mode = self._selected_mode()
        fixed_active = mode is SubfolderMode.FIXED
        self._fixed_entry.set_sensitive(fixed_active)
        self._date_dropdown.set_sensitive(mode is SubfolderMode.BY_DATE)
        if fixed_active:
            reason = naming.validate_fixed_subfolder(self._fixed_entry.get_text())
            self._show_fixed_error(reason)
            self._confirm_button.set_sensitive(reason is None)
        else:
            self._show_fixed_error(None)
            self._confirm_button.set_sensitive(True)

    def _show_fixed_error(self, reason: str | None) -> None:
        self._fixed_error_label.set_label(reason or "")
        self._fixed_error_label.set_visible(reason is not None)
        if reason is not None:
            self._fixed_entry.add_css_class("error")
        else:
            self._fixed_entry.remove_css_class("error")

    def _on_confirm_clicked(self, _button: Gtk.Button) -> None:
        if self._done:
            return
        mode = self._selected_mode()
        fixed_name = self._current.fixed_name
        date_format = self._current.date_format
        if mode is SubfolderMode.FIXED:
            name = self._fixed_entry.get_text()
            reason = naming.validate_fixed_subfolder(name)
            if reason is not None:
                self._show_fixed_error(reason)
                self._confirm_button.set_sensitive(False)
                return
            fixed_name = name
        elif mode is SubfolderMode.BY_DATE:
            index = self._date_dropdown.get_selected()
            if 0 <= index < len(_DATE_FORMATS):
                date_format = _DATE_FORMATS[index]
        self._finish(
            SubfolderSetting(
                mode=mode, fixed_name=fixed_name, date_format=date_format
            )
        )

    def _on_cancel_clicked(self, _button: Gtk.Button) -> None:
        self._finish(None)

    def _on_close_request(self, *_args: object) -> bool:
        if not self._done:
            self._done = True
            self._on_done(None)
        return False

    def _finish(self, setting: SubfolderSetting | None) -> None:
        if self._done:
            return
        self._done = True
        try:
            self._on_done(setting)
        finally:
            self.close()


def choose_subfolder(
    parent: Gtk.Window,
    current: SubfolderSetting,
    on_done: Callable[[SubfolderSetting | None], None],
) -> None:
    """弹出子文件夹设置窗口。用户确认时 on_done(新设置)，取消时 on_done(None)。"""
    dialog = SubfolderDialog(parent, current, on_done)
    _open_dialogs.add(dialog)

    def forget(*_args: object) -> None:
        _open_dialogs.discard(dialog)

    dialog.connect("close-request", forget)
    dialog.connect("destroy", forget)
    dialog.present()


__all__ = ["SubfolderDialog", "choose_subfolder"]
