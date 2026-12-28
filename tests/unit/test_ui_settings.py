"""设置窗口：媒体 / 时间 / 其他三页（3.2）。"""

from __future__ import annotations

import time
from types import SimpleNamespace

import pytest
import gi

gi.require_version("Adw", "1")
gi.require_version("Gtk", "4.0")
from gi.repository import Adw, GLib, GObject, Gtk  # noqa: E402

from aki_image_downloader.app import AppContext, RuntimeState
from aki_image_downloader.core.models import OffsetScope, Theme, TimeOffsetSetting
from aki_image_downloader.core.settings import SettingsStore
from aki_image_downloader.ui import settings_window as settings_window_module
from aki_image_downloader.ui.settings_window import SettingsWindow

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


def _combo_items(row: Adw.ComboRow) -> list[str]:
    model = row.get_model()
    return [model.get_string(i) for i in range(model.get_n_items())]


class FakeThumbnails:
    def __init__(self) -> None:
        self.size = 5 << 20
        self.cleared = 0

    def cache_size_bytes(self) -> int:
        return self.size

    def clear(self) -> None:
        self.cleared += 1
        self.size = 0


class FakeScanCache:
    def __init__(self) -> None:
        self.cleared = 0

    def clear(self) -> None:
        self.cleared += 1


class FakeController(GObject.Object):
    __gsignals__ = {
        "started": (GObject.SignalFlags.RUN_FIRST, None, ()),
        "progress": (GObject.SignalFlags.RUN_FIRST, None, (object,)),
        "finished": (GObject.SignalFlags.RUN_FIRST, None, (object,)),
    }

    def __init__(self) -> None:
        super().__init__()
        self._running = False

    @property
    def running(self) -> bool:
        return self._running

    def start(self, request, parent=None) -> bool:
        return False

    def cancel(self) -> None:
        pass

    def last_summary(self):
        return None

    def last_request(self):
        return None

    def begin(self) -> None:
        self._running = True
        self.emit("started")

    def finish(self) -> None:
        self._running = False
        self.emit("finished", object())


@pytest.fixture
def env(xdg):
    store = SettingsStore()
    runtime = RuntimeState()
    controller = FakeController()
    thumbnails = FakeThumbnails()
    scan_cache = FakeScanCache()
    ctx = AppContext(
        settings=store,
        runtime=runtime,
        devices=object(),
        scan_cache=scan_cache,
        scopes=object(),
        thumbnails=thumbnails,
        controller=controller,
        main_window=None,
    )
    parent = Gtk.Window()
    yield SimpleNamespace(
        settings=store,
        runtime=runtime,
        controller=controller,
        thumbnails=thumbnails,
        scan_cache=scan_cache,
        ctx=ctx,
        parent=parent,
    )
    parent.close()
    _pump(0.02)


@pytest.fixture
def make_window(env):
    windows: list[SettingsWindow] = []

    def _make(page: str = "media") -> SettingsWindow:
        window = SettingsWindow(env.parent, env.ctx, page=page)
        windows.append(window)
        return window

    yield _make
    for window in windows:
        try:
            window.close()
        except Exception:
            pass
    _pump(0.02)


# ---------------------------------------------------------------- 媒体页


def test_media_page_initial_state_and_cache_size(make_window, env) -> None:
    window = make_window()
    assert window.get_visible_page() is window._pages["media"]
    assert window._show_thumbnails_row.get_active() is True

    items = _combo_items(window._threads_combo)
    cpu_count = window._cpu_count
    assert items == ["自动"] + [str(i) for i in range(1, cpu_count + 1)]
    assert window._threads_combo.get_selected() == 0

    assert window._import_sidecars_row.get_active() is False
    assert window._cache_size_row.get_subtitle() == "当前占用：5 MB"
    assert _combo_items(window._cache_limit_combo) == [
        "256 MB",
        "1 GB",
        "2 GB",
        "5 GB",
        "10 GB",
    ]
    assert window._cache_limit_combo.get_selected() == 1

    # 其他页的默认值
    assert _combo_items(window._theme_combo) == ["亮", "暗", "跟随系统"]
    assert window._theme_combo.get_selected() == 2
    assert window._include_internal_row.get_active() is False
    assert window._hash_verify_row.get_active() is False

    assert window._clear_thumbnails_button.get_label() == "清除缩略图"
    assert window._clear_scan_button.get_label() == "清除扫描缓存"


def test_media_page_changes_persist(make_window, env) -> None:
    window = make_window()
    store = env.settings

    window._show_thumbnails_row.set_active(False)
    assert store.settings.show_thumbnails is False

    window._import_sidecars_row.set_active(True)
    assert store.settings.import_sidecars is True

    window._threads_combo.set_selected(window._cpu_count)
    assert store.settings.thumbnail_threads == window._cpu_count
    window._threads_combo.set_selected(0)
    assert store.settings.thumbnail_threads is None

    window._cache_limit_combo.set_selected(3)
    assert store.settings.thumbnail_cache_limit_bytes == 5 << 30

    window._include_internal_row.set_active(True)
    assert store.settings.include_internal_devices is True

    window._hash_verify_row.set_active(True)
    assert store.settings.hash_verify is True

    window._theme_combo.set_selected(0)
    assert store.settings.theme is Theme.LIGHT
    window._theme_combo.set_selected(1)
    assert store.settings.theme is Theme.DARK
    window._theme_combo.set_selected(2)
    assert store.settings.theme is Theme.SYSTEM

    # 换一个 SettingsStore 从磁盘读，确认设置已经保存。
    saved = SettingsStore()
    assert saved.settings.show_thumbnails is False
    assert saved.settings.import_sidecars is True
    assert saved.settings.thumbnail_threads is None
    assert saved.settings.thumbnail_cache_limit_bytes == 5 << 30
    assert saved.settings.include_internal_devices is True
    assert saved.settings.hash_verify is True
    assert saved.settings.theme is Theme.SYSTEM


def test_media_cache_buttons(make_window, env) -> None:
    window = make_window()
    window._clear_thumbnails_button.emit("clicked")
    assert env.thumbnails.cleared == 1
    assert window._cache_size_row.get_subtitle() == "当前占用：0 KB"

    window._clear_scan_button.emit("clicked")
    assert env.scan_cache.cleared == 1


def test_media_cache_size_refreshes_when_window_maps(make_window, env) -> None:
    window = make_window()
    assert window._cache_size_row.get_subtitle() == "当前占用：5 MB"
    env.thumbnails.size = 9 << 20
    window.present()
    assert _wait_until(
        lambda: window._cache_size_row.get_subtitle() == "当前占用：9 MB"
    )


# ---------------------------------------------------------------- 时间页


def test_time_page_note_and_disabled_state(make_window, env) -> None:
    window = make_window(page="time")
    assert window.get_visible_page() is window._pages["time"]
    assert (
        window._time_group.get_description()
        == "以下设置仅本次运行有效，关闭程序后恢复默认"
    )
    assert window._time_enable_row.get_active() is False
    assert window._offset_adjustment.get_lower() == -12.0
    assert window._offset_adjustment.get_upper() == 12.0
    assert window._offset_adjustment.get_step_increment() == 0.5
    assert window._offset_adjustment.get_value() == 0.0
    assert window._time_enable_row.get_sensitive() is True
    assert window._offset_spin.get_sensitive() is False
    assert window._offset_scale.get_sensitive() is False
    assert window._scope_combo.get_sensitive() is False
    assert window._ext_entry.get_sensitive() is False
    assert _combo_items(window._scope_combo) == [
        "图片（含 RAW）",
        "视频",
        "所有",
        "自定义",
    ]
    assert window._scope_combo.get_selected() == 2


def test_time_initial_enabled_restores_saved_state(make_window, env) -> None:
    env.runtime.set_time_offset(
        TimeOffsetSetting(enabled=True, hours=2.5, scope=OffsetScope.IMAGE)
    )
    window = make_window(page="time")
    assert window._time_enable_row.get_active() is True
    assert window._offset_adjustment.get_value() == 2.5
    assert window._offset_spin.get_sensitive() is True
    assert window._offset_scale.get_sensitive() is True
    assert window._scope_combo.get_sensitive() is True
    assert window._scope_combo.get_selected() == 0
    assert window._ext_entry.get_sensitive() is False


def test_time_switch_remembers_hours_and_does_not_persist(
    make_window, env
) -> None:
    changes: list[str] = []
    env.settings.connect(changes.append)
    window = make_window()

    window._time_enable_row.set_active(True)
    offset = env.runtime.time_offset
    assert offset.enabled is True
    assert offset.hours == 0.0
    assert window._offset_spin.get_sensitive() is True
    assert window._offset_scale.get_sensitive() is True
    assert window._scope_combo.get_sensitive() is True
    assert window._ext_entry.get_sensitive() is False  # 默认"所有"，不是自定义

    window._offset_adjustment.set_value(1.5)
    offset = env.runtime.time_offset
    assert offset.hours == 1.5
    assert offset.effective_hours == 1.5

    window._time_enable_row.set_active(False)
    offset = env.runtime.time_offset
    assert offset.enabled is False
    assert offset.hours == 1.5  # 记住关闭前的值
    assert offset.effective_hours == 0.0
    assert window._offset_adjustment.get_value() == 0.0
    assert window._offset_spin.get_value() == 0.0
    assert window._offset_spin.get_sensitive() is False
    assert window._offset_scale.get_sensitive() is False
    assert window._scope_combo.get_sensitive() is False
    assert window._ext_entry.get_sensitive() is False

    window._time_enable_row.set_active(True)
    offset = env.runtime.time_offset
    assert offset.enabled is True
    assert offset.hours == 1.5
    assert offset.effective_hours == 1.5
    assert window._offset_adjustment.get_value() == 1.5
    assert window._offset_spin.get_value() == 1.5
    assert window._offset_scale.get_sensitive() is True
    assert window._scope_combo.get_sensitive() is True

    # 时间页不保存，不应触发 SettingsStore 的任何变更。
    assert changes == []


def test_time_scope_and_custom_extension_validation(make_window, env) -> None:
    window = make_window()
    window._time_enable_row.set_active(True)

    window._scope_combo.set_selected(3)
    assert env.runtime.time_offset.scope is OffsetScope.CUSTOM
    assert window._ext_entry.get_sensitive() is True

    window._ext_entry.set_text("jpg, cr3")
    assert env.runtime.time_offset.custom_exts == ("jpg", "cr3")
    assert window._ext_error_label.get_visible() is False

    window._ext_entry.set_text("jpg, bad ext!")
    assert window._ext_error_label.get_visible() is True
    assert "自定义媒体类型格式错误" in window._ext_error_label.get_label()
    assert env.runtime.time_offset.custom_exts == ("jpg", "cr3")

    window._ext_entry.set_text(".JPG，MP4")
    assert window._ext_error_label.get_visible() is False
    assert env.runtime.time_offset.custom_exts == ("jpg", "mp4")

    window._scope_combo.set_selected(0)
    assert env.runtime.time_offset.scope is OffsetScope.IMAGE
    assert env.runtime.time_offset.custom_exts == ("jpg", "mp4")
    assert window._ext_entry.get_sensitive() is False
    assert window._ext_error_label.get_visible() is False

    window._scope_combo.set_selected(3)
    assert env.runtime.time_offset.scope is OffsetScope.CUSTOM
    assert window._ext_entry.get_sensitive() is True
    # 切回自定义时重新校验文本框内容。
    window._ext_entry.set_text("bad!")
    assert window._ext_error_label.get_visible() is True
    window._scope_combo.set_selected(1)
    assert window._ext_error_label.get_visible() is False


def test_time_page_locked_during_import(make_window, env) -> None:
    window = make_window()
    window._time_enable_row.set_active(True)
    window._scope_combo.set_selected(3)
    assert window._offset_spin.get_sensitive() is True
    assert window._offset_scale.get_sensitive() is True
    assert window._scope_combo.get_sensitive() is True
    assert window._ext_entry.get_sensitive() is True
    assert window._import_sidecars_row.get_sensitive() is True
    assert window._hash_verify_row.get_sensitive() is True

    env.controller.begin()
    for widget in (
        window._time_enable_row,
        window._offset_spin,
        window._offset_scale,
        window._scope_combo,
        window._ext_entry,
        window._import_sidecars_row,
        window._hash_verify_row,
    ):
        assert widget.get_sensitive() is False

    env.controller.finish()
    for widget in (
        window._time_enable_row,
        window._offset_spin,
        window._offset_scale,
        window._scope_combo,
        window._ext_entry,
        window._import_sidecars_row,
        window._hash_verify_row,
    ):
        assert widget.get_sensitive() is True

    # 时间开关关闭时解锁：只有开关恢复可点，其余仍按关闭状态置灰。
    window._time_enable_row.set_active(False)
    env.controller.begin()
    assert window._time_enable_row.get_sensitive() is False
    env.controller.finish()
    assert window._time_enable_row.get_sensitive() is True
    assert window._offset_spin.get_sensitive() is False
    assert window._offset_scale.get_sensitive() is False
    assert window._scope_combo.get_sensitive() is False
    assert window._ext_entry.get_sensitive() is False


def test_window_opened_during_import_is_locked(make_window, env) -> None:
    env.controller.begin()
    window = make_window()
    assert window._time_enable_row.get_sensitive() is False
    assert window._offset_spin.get_sensitive() is False
    assert window._import_sidecars_row.get_sensitive() is False
    assert window._hash_verify_row.get_sensitive() is False

    env.controller.finish()
    assert window._time_enable_row.get_sensitive() is True
    assert window._import_sidecars_row.get_sensitive() is True
    assert window._hash_verify_row.get_sensitive() is True


# ---------------------------------------------------------------- 其他页与页面


def test_other_page_log_buttons_require_confirmation(
    make_window, env, monkeypatch
) -> None:
    calls: list[str] = []
    monkeypatch.setattr(
        settings_window_module.reports,
        "open_log_dir",
        lambda: calls.append("open"),
    )
    monkeypatch.setattr(
        settings_window_module.reports,
        "clear_logs",
        lambda: calls.append("clear"),
    )
    window = make_window()

    assert window._view_logs_button.get_label() == "查看日志所在路径"
    window._view_logs_button.emit("clicked")
    assert calls == ["open"]

    assert window._clear_logs_button.get_label() == "清理日志"
    window._clear_logs_button.emit("clicked")
    dialog = window._clear_logs_dialog
    assert dialog is not None
    assert dialog.get_heading() == "清理日志？"
    # 只弹了确认框，还没有清理。
    assert calls == ["open"]

    dialog.emit("response", "cancel")
    dialog.close()  # 真实点击后 Adw.AlertDialog 会自行关闭，这里手动模拟
    _pump(0.02)
    assert calls == ["open"]
    assert window._clear_logs_dialog is None

    window._clear_logs_button.emit("clicked")
    dialog = window._clear_logs_dialog
    assert dialog is not None
    dialog.emit("response", "clear")
    dialog.close()
    _pump(0.02)
    assert calls == ["open", "clear"]
    assert window._clear_logs_dialog is None


@pytest.mark.parametrize(
    ("page", "key"),
    [("media", "media"), ("time", "time"), ("other", "other")],
)
def test_initial_page_parameter(make_window, page: str, key: str) -> None:
    window = make_window(page)
    assert window.get_visible_page() is window._pages[key]


def test_default_page_is_media(make_window) -> None:
    window = make_window()
    assert window.get_visible_page() is window._pages["media"]
