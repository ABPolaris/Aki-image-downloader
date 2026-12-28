"""子文件夹设置窗口（3.1、4.5）。"""

from __future__ import annotations

import time

import pytest
import gi

gi.require_version("Adw", "1")
gi.require_version("Gtk", "4.0")
from gi.repository import Adw, GLib, Gtk  # noqa: E402

from aki_image_downloader.core.models import DateFormat, SubfolderMode, SubfolderSetting
from aki_image_downloader.ui import subfolder_dialog as subfolder_module
from aki_image_downloader.ui.subfolder_dialog import SubfolderDialog, choose_subfolder

pytestmark = pytest.mark.gui


@pytest.fixture(scope="module", autouse=True)
def _init_adw() -> None:
    Adw.init()


def _pump(seconds: float = 0.02) -> None:
    context = GLib.MainContext.default()
    deadline = time.monotonic() + seconds
    while True:
        while context.pending():
            context.iteration(False)
        if time.monotonic() >= deadline:
            return
        time.sleep(0.002)


def _wait_until(predicate, timeout: float = 5.0) -> bool:
    context = GLib.MainContext.default()
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        while context.pending():
            context.iteration(False)
        if predicate():
            return True
        time.sleep(0.005)
    return predicate()


def _drop_down_items(dropdown: Gtk.DropDown) -> list[str]:
    model = dropdown.get_model()
    return [model.get_string(i) for i in range(model.get_n_items())]


def _open(current: SubfolderSetting | None = None):
    results: list[SubfolderSetting | None] = []
    dialog = SubfolderDialog(
        None, current or SubfolderSetting(), results.append
    )
    return dialog, results


def test_none_mode_confirms_and_preserves_other_fields() -> None:
    current = SubfolderSetting(
        mode=SubfolderMode.NONE,
        fixed_name="旧名",
        date_format=DateFormat.YEAR,
    )
    dialog, results = _open(current)
    assert dialog._none_radio.get_active() is True
    assert dialog._fixed_radio.get_active() is False
    assert dialog._date_radio.get_active() is False
    assert dialog._fixed_entry.get_text() == "旧名"
    assert dialog._fixed_entry.get_sensitive() is False
    assert dialog._date_dropdown.get_sensitive() is False
    assert dialog._confirm_button.get_sensitive() is True

    dialog._confirm_button.emit("clicked")
    assert results == [
        SubfolderSetting(
            mode=SubfolderMode.NONE,
            fixed_name="旧名",
            date_format=DateFormat.YEAR,
        )
    ]


def test_fixed_mode_validates_and_confirms() -> None:
    current = SubfolderSetting(
        mode=SubfolderMode.NONE,
        fixed_name="",
        date_format=DateFormat.YM_DASH,
    )
    dialog, results = _open(current)

    dialog._fixed_radio.set_active(True)
    assert dialog._fixed_entry.get_sensitive() is True
    assert dialog._date_dropdown.get_sensitive() is False
    # 空名称不合法：显示原因并禁止确认。
    assert dialog._fixed_error_label.get_visible() is True
    assert dialog._fixed_error_label.get_text() == "名称不能为空"
    assert dialog._confirm_button.get_sensitive() is False

    dialog._fixed_entry.set_text("旅行")
    assert dialog._fixed_error_label.get_visible() is False
    assert dialog._confirm_button.get_sensitive() is True

    dialog._confirm_button.emit("clicked")
    assert results == [
        SubfolderSetting(
            mode=SubfolderMode.FIXED,
            fixed_name="旅行",
            date_format=DateFormat.YM_DASH,
        )
    ]


@pytest.mark.parametrize(
    ("name", "reason"),
    [
        ("", "名称不能为空"),
        ("a/b", "名称不能包含字符“/”"),
        (".hidden", "名称不能以点或空格开头或结尾"),
        ("CON", "名称不能使用 Windows 保留名"),
        ("a" * 101, "名称不能超过 100 字节"),
    ],
)
def test_fixed_mode_rejects_invalid_names(name: str, reason: str) -> None:
    dialog, results = _open()
    dialog._fixed_radio.set_active(True)
    dialog._fixed_entry.set_text(name)
    assert dialog._fixed_error_label.get_visible() is True
    assert dialog._fixed_error_label.get_text() == reason
    assert dialog._confirm_button.get_sensitive() is False
    dialog._confirm_button.emit("clicked")
    assert results == []
    dialog._on_close_request()


def test_fixed_mode_rejects_control_characters() -> None:
    dialog, results = _open()
    dialog._fixed_radio.set_active(True)
    dialog._fixed_entry.set_text("a\x01b")
    assert dialog._fixed_entry.get_text() == "a\x01b"
    assert dialog._fixed_error_label.get_visible() is True
    assert dialog._fixed_error_label.get_text() == "名称不能包含控制字符"
    assert dialog._confirm_button.get_sensitive() is False
    dialog._on_close_request()
    assert results == [None]


def test_date_mode_and_all_preset_formats() -> None:
    current = SubfolderSetting(
        mode=SubfolderMode.NONE,
        fixed_name="旧名",
        date_format=DateFormat.YMD_DASH,
    )
    for index, date_format in enumerate(DateFormat):
        dialog, results = _open(current)
        dialog._date_radio.set_active(True)
        assert dialog._fixed_entry.get_sensitive() is False
        assert dialog._date_dropdown.get_sensitive() is True
        assert dialog._fixed_error_label.get_visible() is False

        dialog._date_dropdown.set_selected(index)
        dialog._confirm_button.emit("clicked")
        assert results == [
            SubfolderSetting(
                mode=SubfolderMode.BY_DATE,
                fixed_name="旧名",
                date_format=date_format,
            )
        ]

    dialog, _results = _open(current)
    assert _drop_down_items(dialog._date_dropdown) == [
        "YYYY-MM-DD",
        "YYYY/MM/DD",
        "YYYY-MM",
        "YYYY/MM",
        "YYYY",
    ]
    dialog._on_close_request()


def test_switching_modes_keeps_selected_date_format_on_confirm() -> None:
    dialog, results = _open()
    dialog._date_radio.set_active(True)
    dialog._date_dropdown.set_selected(4)  # YYYY
    dialog._fixed_radio.set_active(True)
    dialog._fixed_entry.set_text("旅行")
    dialog._confirm_button.emit("clicked")
    # 固定名称模式不使用日期格式，保留原来的设置值（默认 YYYY-MM-DD）。
    assert results == [
        SubfolderSetting(
            mode=SubfolderMode.FIXED,
            fixed_name="旅行",
            date_format=DateFormat.YMD_DASH,
        )
    ]


def test_cancel_button_and_window_close_call_on_done_none_once() -> None:
    dialog, results = _open()
    dialog._cancel_button.emit("clicked")
    assert results == [None]
    # 已经结束之后再收到关闭请求不应重复回调。
    dialog._on_close_request()
    assert results == [None]

    dialog2, results2 = _open()
    dialog2._on_close_request()
    dialog2._on_close_request()
    assert results2 == [None]


def test_choose_subfolder_shows_modal_dialog() -> None:
    parent = Gtk.Window()
    parent.present()
    _pump(0.03)
    before = set(subfolder_module._open_dialogs)
    results: list[SubfolderSetting | None] = []
    choose_subfolder(parent, SubfolderSetting(), results.append)
    _pump(0.03)

    new_dialogs = [
        dialog for dialog in subfolder_module._open_dialogs if dialog not in before
    ]
    assert len(new_dialogs) == 1
    dialog = new_dialogs[0]
    try:
        assert isinstance(dialog, SubfolderDialog)
        assert dialog.get_title() == "子文件夹设置"
        assert dialog.get_visible() is True
        assert dialog.get_transient_for() is parent
        assert dialog.get_modal() is True
        dialog._cancel_button.emit("clicked")
        assert results == [None]
    finally:
        try:
            dialog.close()
        except Exception:
            pass
        _pump(0.03)

    assert _wait_until(lambda: dialog not in subfolder_module._open_dialogs)
    parent.close()
    _pump(0.02)
