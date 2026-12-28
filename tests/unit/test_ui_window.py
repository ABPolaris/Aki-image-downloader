"""主窗口（ui/window.py）的单元测试。

用假的设备列表、目标校验、预览区、导入控制器和设置窗口，只测试主窗口自己的装配与响应。
需要图形显示，用 xvfb-run 运行。
"""

from __future__ import annotations

import os
from collections.abc import Sequence
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

import pytest

pytestmark = pytest.mark.gui

gi = pytest.importorskip("gi")
gi.require_version("Gtk", "4.0")
gi.require_version("Adw", "1")
from gi.repository import Adw, GObject, Gtk  # noqa: E402

from aki_image_downloader.app import AppContext, RuntimeState  # noqa: E402
from aki_image_downloader.core import humanize  # noqa: E402
from aki_image_downloader.core.models import (  # noqa: E402
    DateFormat,
    FileEntry,
    ImportRequest,
    MediaFile,
    MediaKind,
    RawTime,
    SourceDevice,
    SubfolderMode,
    SubfolderSetting,
    TargetStatus,
    Theme,
    TimeOffsetSetting,
    TimeSource,
    VolumeIdentity,
)
from aki_image_downloader.core.settings import SettingsStore  # noqa: E402
from aki_image_downloader.ui import window as window_module  # noqa: E402
from aki_image_downloader.ui.preview import ImportScope, SubfolderSummary  # noqa: E402
from aki_image_downloader.ui.window import (  # noqa: E402
    MainWindow,
    apply_theme,
    format_device_label,
    format_offset_marker,
)

# ---------------------------------------------------------------- 替身


class FakeDeviceMonitor:
    def start(self) -> None:
        pass

    def stop(self) -> None:
        pass


class FakeThumbnails:
    def __init__(self) -> None:
        self.photo_workers: list[int | None] = []
        self.limits: list[int] = []
        self.shutdown_count = 0

    def set_photo_workers(self, n: int | None) -> None:
        self.photo_workers.append(n)

    def set_limit_bytes(self, n: int) -> None:
        self.limits.append(n)

    def shutdown(self) -> None:
        self.shutdown_count += 1


class FakeController(GObject.Object):
    """和 ImportController 一样：start 成功时同步发 started，finish 发 finished。"""

    __gsignals__ = {
        "started": (GObject.SignalFlags.RUN_FIRST, None, ()),
        "progress": (GObject.SignalFlags.RUN_FIRST, None, (object,)),
        "finished": (GObject.SignalFlags.RUN_FIRST, None, (object,)),
    }

    def __init__(self) -> None:
        super().__init__()
        self._running = False
        self.accept = True
        self.requests: list[ImportRequest] = []
        self.parents: list[object] = []
        self.cancel_count = 0
        self.finish_count = 0

    @property
    def running(self) -> bool:
        return self._running

    def start(self, request: ImportRequest, parent: object = None) -> bool:
        if not self.accept or self._running:
            return False
        self.requests.append(request)
        self.parents.append(parent)
        self._running = True
        self.emit("started")
        return True

    def cancel(self) -> None:
        self.cancel_count += 1

    def finish(self, summary: object | None = None) -> None:
        self._running = False
        self.finish_count += 1
        self.emit("finished", summary if summary is not None else object())

    def last_summary(self) -> object | None:
        return None

    def last_request(self) -> ImportRequest | None:
        return self.requests[-1] if self.requests else None


class FakePreview(Gtk.Box):
    """UI 预览区的替身：只实现主窗口用到的接口。"""

    def __init__(self, ctx: object, on_changed: Any) -> None:
        super().__init__(orientation=Gtk.Orientation.VERTICAL)
        self.ctx = ctx
        self.on_changed = on_changed
        self.import_scope_value = _scope(files=0)
        self.summary = SubfolderSummary(earliest=None, count=0, per_dir=())
        self.source_calls: list[tuple[SourceDevice | None, tuple[SourceDevice, ...]]] = []
        self.refresh_devices_calls: list[tuple[SourceDevice, ...]] = []
        self.lock_calls: list[bool] = []
        self.locked = False
        self.summary_calls: list[SubfolderSetting] = []
        self.refresh_dates_count = 0
        self.refresh_settings_count = 0

    def set_source(self, source: SourceDevice | None, online: Sequence[SourceDevice]) -> None:
        self.source_calls.append((source, tuple(online)))

    def refresh_devices(self, online: Sequence[SourceDevice]) -> None:
        self.refresh_devices_calls.append(tuple(online))

    def import_scope(self) -> ImportScope:
        return self.import_scope_value

    def subfolder_summary(self, setting: SubfolderSetting) -> SubfolderSummary:
        self.summary_calls.append(setting)
        return self.summary

    def set_locked(self, locked: bool) -> None:
        self.locked = locked
        self.lock_calls.append(locked)

    def refresh_dates(self) -> None:
        self.refresh_dates_count += 1

    def refresh_settings(self) -> None:
        self.refresh_settings_count += 1

    def notify_changed(self) -> None:
        self.on_changed()


class FakeSettingsWindow:
    instances: list[FakeSettingsWindow] = []

    def __init__(self, parent: Gtk.Window, ctx: AppContext, page: str = "media") -> None:
        self.parent = parent
        self.ctx = ctx
        self.page = page
        self.presented = 0
        self.callbacks: dict[str, Any] = {}
        self.closed = False
        FakeSettingsWindow.instances.append(self)

    def present(self) -> None:
        self.presented += 1

    def connect(self, signal: str, callback: Any) -> int:
        self.callbacks[signal] = callback
        return 1

    def emit_close(self) -> bool:
        """模拟用户关闭窗口：只发 close-request。"""
        self.closed = True
        callback = self.callbacks.get("close-request")
        if callback is None:
            return True
        return bool(callback(self))


class FakeAlertDialog:
    instances: list[FakeAlertDialog] = []

    def __init__(self, *, heading: str = "", body: str = "") -> None:
        self.heading = heading
        self.body = body
        self.responses: list[tuple[str, str]] = []
        self.appearances: dict[str, Any] = {}
        self.default_response: str | None = None
        self.close_response: str | None = None
        self.callback: Any = None
        self.parent: Gtk.Window | None = None
        FakeAlertDialog.instances.append(self)

    def add_response(self, response_id: str, label: str) -> None:
        self.responses.append((response_id, label))

    def set_response_appearance(self, response_id: str, appearance: Any) -> None:
        self.appearances[response_id] = appearance

    def set_default_response(self, response_id: str) -> None:
        self.default_response = response_id

    def set_close_response(self, response_id: str) -> None:
        self.close_response = response_id

    def connect(self, signal: str, callback: Any) -> None:
        if signal == "response":
            self.callback = callback

    def present(self, parent: Gtk.Window) -> None:
        self.parent = parent

    def emit_response(self, response_id: str) -> None:
        if self.callback is not None:
            self.callback(self, response_id)


class DeviceState:
    """假的设备列表：list_sources 按传入的 exclude_block_device 过滤。"""

    def __init__(
        self,
        sources: Sequence[SourceDevice] = (),
        *,
        unmounted: bool = False,
        target_block: str | None = None,
    ) -> None:
        self.sources = list(sources)
        self.unmounted = unmounted
        self.target_block = target_block
        self.calls: list[dict[str, object]] = []
        self.unmounted_calls = 0

    def list_sources(
        self, *, include_internal: bool = False, exclude_block_device: str | None = None
    ) -> list[SourceDevice]:
        self.calls.append(
            {
                "include_internal": include_internal,
                "exclude_block_device": exclude_block_device,
            }
        )
        result = list(self.sources)
        if exclude_block_device:
            excluded = os.path.realpath(exclude_block_device)
            result = [
                item
                for item in result
                if os.path.realpath(item.block_device) != excluded
            ]
        return result

    def has_unmounted(self) -> bool:
        self.unmounted_calls += 1
        return self.unmounted


class TargetState:
    """假的目标校验：返回可切换的状态，并记录调用参数。"""

    def __init__(self, status: TargetStatus = TargetStatus.OK, volume: VolumeIdentity | None = None) -> None:
        self.status = status
        self.volume = volume if volume is not None else _volume()
        self.calls: list[tuple[Path, VolumeIdentity | None, SourceDevice | None]] = []
        self.volume_calls: list[Path] = []

    def check(
        self,
        path: Path,
        expected: VolumeIdentity | None = None,
        source: SourceDevice | None = None,
    ) -> TargetStatus:
        self.calls.append((Path(path), expected, source))
        return self.status

    def identify(self, path: Path) -> VolumeIdentity | None:
        self.volume_calls.append(Path(path))
        return self.volume


# ---------------------------------------------------------------- 数据构造


def _source(
    block: str = "/dev/sdb1",
    *,
    mount: str = "/media/card",
    label: str = "CARD",
    total: int = 64 << 30,
    free: int = 12 << 30,
) -> SourceDevice:
    return SourceDevice(
        block_device=block,
        mount_point=Path(mount),
        label=label,
        fs_type="exfat",
        uuid="1111-2222",
        total_bytes=total,
        free_bytes=free,
        removable=True,
        mount_points=(Path(mount),),
    )


def _volume(
    mount_point: str = "/mnt/target",
    *,
    uuid: str | None = "AAAA-BBBB",
    label: str = "TARGET",
) -> VolumeIdentity:
    return VolumeIdentity(
        mount_point=mount_point,
        fs_type="exfat",
        uuid=uuid,
        label=label,
        total_bytes=None,
    )


def _media(index: int = 0) -> MediaFile:
    name = f"IMG_{index:04d}.JPG"
    return MediaFile(
        path=Path("/source") / name,
        rel_path=name,
        name=name,
        size=100 + index,
        mtime_ns=0,
        kind=MediaKind.PHOTO,
        raw_time=RawTime(source=TimeSource.EXIF, text="2026:12:25 10:00:00"),
    )


def _sidecar_entry(index: int = 0) -> FileEntry:
    name = f"IMG_{index:04d}.XMP"
    return FileEntry(
        path=Path("/source") / name,
        rel_path=name,
        name=name,
        size=10,
        mtime_ns=0,
    )


def _scope(
    *,
    files: int = 1,
    sidecars: int = 0,
    from_selection: bool = False,
    main_bytes: int | None = None,
    sidecar_bytes: int = 0,
    total_files: int | None = None,
) -> ImportScope:
    media = tuple(_media(index) for index in range(files))
    entries = tuple(_sidecar_entry(index) for index in range(sidecars))
    if main_bytes is None:
        main_bytes = sum(item.size for item in media)
    return ImportScope(
        files=media,
        sidecars=entries,
        from_selection=from_selection,
        total_files=files if total_files is None else total_files,
        hidden_selected=0,
        photo_count=files,
        raw_count=0,
        video_count=0,
        main_bytes=main_bytes,
        sidecar_count=sidecars,
        sidecar_bytes=sidecar_bytes,
        non_media_count=0,
    )


def _labels(window: MainWindow) -> list[str]:
    model = window._source_dropdown.get_model()
    assert model is not None
    return [model.get_string(index) for index in range(model.get_n_items())]


def _select_source(window: MainWindow, index: int = 1) -> None:
    window._source_dropdown.set_selected(index)


# ---------------------------------------------------------------- 夹具


@dataclass
class WindowEnv:
    window: MainWindow
    ctx: AppContext
    store: SettingsStore
    runtime: RuntimeState
    controller: FakeController
    preview: FakePreview
    thumbnails: FakeThumbnails
    device_state: DeviceState
    target_state: TargetState
    about_calls: list[Any]
    subfolder_calls: list[Any]
    settings_windows: type[FakeSettingsWindow] = field(default=FakeSettingsWindow)
    alert_dialogs: type[FakeAlertDialog] = field(default=FakeAlertDialog)


@pytest.fixture
def make_env(monkeypatch: pytest.MonkeyPatch, tmp_path: Path):
    previews: list[FakePreview] = []
    about_calls: list[Any] = []
    subfolder_calls: list[Any] = []

    def make_preview(ctx: object, on_changed: Any) -> FakePreview:
        preview = FakePreview(ctx, on_changed)
        previews.append(preview)
        return preview

    def fake_about(parent: Gtk.Window) -> None:
        about_calls.append(parent)

    def fake_choose_subfolder(parent: Gtk.Window, current: Any, on_done: Any) -> None:
        subfolder_calls.append((parent, current, on_done))

    monkeypatch.setattr(window_module, "PreviewPane", make_preview)
    monkeypatch.setattr(window_module, "SettingsWindow", FakeSettingsWindow)
    monkeypatch.setattr(window_module.Adw, "AlertDialog", FakeAlertDialog)
    monkeypatch.setattr(window_module.about, "show_about", fake_about)
    monkeypatch.setattr(window_module.subfolder_dialog, "choose_subfolder", fake_choose_subfolder)

    created: list[MainWindow] = []

    def _make(
        overrides: dict[str, object] | None = None,
        *,
        sources: Sequence[SourceDevice] = (),
        unmounted: bool = False,
        target_block: str | None = None,
        target_status: TargetStatus = TargetStatus.OK,
        volume: VolumeIdentity | None = None,
    ) -> WindowEnv:
        FakeSettingsWindow.instances = []
        FakeAlertDialog.instances = []
        previews.clear()
        about_calls.clear()
        subfolder_calls.clear()

        # 同一个测试里多次创建窗口时使用不同的设置文件，避免状态串扰
        store = SettingsStore(tmp_path / f"settings-{len(created)}.json")
        for key, value in (overrides or {}).items():
            store.set(key, value)
        runtime = RuntimeState()
        controller = FakeController()
        thumbnails = FakeThumbnails()
        device_state = DeviceState(sources, unmounted=unmounted, target_block=target_block)
        target_state = TargetState(target_status, volume)

        monkeypatch.setattr(window_module.devices, "list_sources", device_state.list_sources)
        monkeypatch.setattr(
            window_module.devices, "has_unmounted_removable", device_state.has_unmounted
        )
        monkeypatch.setattr(
            window_module.mounts,
            "block_device_of",
            lambda _path: device_state.target_block,
        )
        monkeypatch.setattr(window_module.target, "check_target", target_state.check)
        monkeypatch.setattr(window_module.target, "identify_volume", target_state.identify)

        ctx = AppContext(
            settings=store,
            runtime=runtime,
            devices=FakeDeviceMonitor(),  # type: ignore[arg-type]
            scan_cache=object(),  # type: ignore[arg-type]
            scopes=object(),  # type: ignore[arg-type]
            thumbnails=thumbnails,  # type: ignore[arg-type]
            controller=controller,  # type: ignore[arg-type]
        )
        window = MainWindow(None, ctx)  # type: ignore[arg-type]
        created.append(window)
        assert previews, "主窗口应创建预览区"
        return WindowEnv(
            window=window,
            ctx=ctx,
            store=store,
            runtime=runtime,
            controller=controller,
            preview=previews[-1],
            thumbnails=thumbnails,
            device_state=device_state,
            target_state=target_state,
            about_calls=about_calls,
            subfolder_calls=subfolder_calls,
        )

    yield _make
    for window in created:
        try:
            window.destroy()
        except Exception:
            pass


# ---------------------------------------------------------------- 纯函数


def test_format_helpers() -> None:
    device = _source(label="", mount="/media/card", total=64 << 30, free=12 << 30)
    assert format_device_label(device) == "无卷标 · /media/card · 总 64.0 GB，剩余 12.0 GB"
    labeled = _source(label="CARD", mount="/media/card", total=512 << 20, free=1 << 20)
    assert format_device_label(labeled) == "CARD · /media/card · 总 512 MB，剩余 1 MB"
    assert format_offset_marker(1.0) == "时间偏移 +1h 已启用"
    assert format_offset_marker(-0.5) == "时间偏移 -0.5h 已启用"


def test_apply_theme_maps_light_dark_system(monkeypatch: pytest.MonkeyPatch) -> None:
    class FakeStyleManager:
        def __init__(self) -> None:
            self.schemes: list[Any] = []

        def get_default(self) -> FakeStyleManager:
            return self

        def set_color_scheme(self, scheme: Any) -> None:
            self.schemes.append(scheme)

    manager = FakeStyleManager()
    fake_adw = type(
        "FakeAdw",
        (),
        {
            "ColorScheme": Adw.ColorScheme,
            "StyleManager": type(
                "StyleManager", (), {"get_default": staticmethod(lambda: manager)}
            ),
        },
    )
    monkeypatch.setattr(window_module, "Adw", fake_adw)
    apply_theme(Theme.LIGHT)
    apply_theme(Theme.DARK)
    apply_theme(Theme.SYSTEM)
    assert manager.schemes == [
        Adw.ColorScheme.FORCE_LIGHT,
        Adw.ColorScheme.FORCE_DARK,
        Adw.ColorScheme.DEFAULT,
    ]


def test_subfolder_text_summaries() -> None:
    by_date = SubfolderSetting(mode=SubfolderMode.BY_DATE, date_format=DateFormat.YMD_DASH)
    fixed = SubfolderSetting(mode=SubfolderMode.FIXED, fixed_name="旅行")
    none = SubfolderSetting(mode=SubfolderMode.NONE)
    assert MainWindow._subfolder_text(fixed, None) == "旅行"
    assert MainWindow._subfolder_text(none, None) == ""
    assert MainWindow._subfolder_text(by_date, None) == "按日期"
    assert MainWindow._subfolder_text(
        by_date, SubfolderSummary(earliest=None, count=0, per_dir=())
    ) == "按日期"
    assert MainWindow._subfolder_text(
        by_date,
        SubfolderSummary(earliest="2026-12-25", count=1, per_dir=(("2026-12-25", 2),)),
    ) == "2026-12-25"
    assert MainWindow._subfolder_text(
        by_date,
        SubfolderSummary(earliest=None, count=1, per_dir=(("未知日期", 2),)),
    ) == "未知日期"
    assert MainWindow._subfolder_text(
        by_date,
        SubfolderSummary(
            earliest="2026-12-25",
            count=3,
            per_dir=(("2026-12-25", 2), ("2026-12-26", 3), ("2027-01-01", 1)),
        ),
    ) == "2026-12-25（共 3 个子文件夹）"


# ---------------------------------------------------------------- 设备列表


def test_initial_state_without_devices(make_env) -> None:
    env = make_env()
    window = env.window

    assert window.get_title() == "Aki 图片下载器"
    assert env.ctx.main_window is window
    assert _labels(window) == ["请插入存储设备"]
    assert window._source_dropdown.get_sensitive() is False
    assert env.preview.source_calls == [(None, ())]
    assert window._target_label.get_text() == "点击设置目标目录"
    assert window._target_status is None
    assert window._import_button.get_sensitive() is False
    assert window._offset_marker.get_visible() is False
    assert window._unmounted_banner.get_revealed() is False
    # 没设置目标时不比较目标卷
    assert env.target_state.calls == []


def test_device_list_excludes_target_partition_and_formats_items(make_env) -> None:
    source_a = _source("/dev/sda1", label="", mount="/media/cardA", total=64 << 30, free=12 << 30)
    target_card = _source("/dev/sdb1", label="TARGET", mount="/media/target")
    source_c = _source("/dev/sdc1", label="CARD C", mount="/media/cardC", total=128 << 30, free=64 << 30)
    volume = _volume()

    env = make_env(
        {"last_target_dir": "/mnt/target", "last_target_volume": volume},
        sources=[source_a, target_card, source_c],
        target_block=target_card.block_device,
    )
    window = env.window

    assert env.device_state.calls[-1] == {
        "include_internal": False,
        "exclude_block_device": target_card.block_device,
    }
    assert _labels(window) == [
        "请选择来源设备",
        format_device_label(source_a),
        format_device_label(source_c),
    ]
    assert "无卷标" in _labels(window)[1]
    assert all("TARGET" not in label for label in _labels(window))
    assert window._target_label.get_text() == "/mnt/target"
    assert env.target_state.calls[0] == (Path("/mnt/target"), volume, None)

    # 选中第一个设备：调用 preview.set_source(source, online)，并带当前来源重新校验目标
    _select_source(window, 1)
    assert env.preview.source_calls[-1] == (source_a, (source_a, source_c))
    assert env.target_state.calls[-1] == (Path("/mnt/target"), volume, source_a)
    assert window._source_dropdown.get_selected() == 1

    # 再选回"请选择来源设备"：来源清空
    _select_source(window, 0)
    assert env.preview.source_calls[-1][0] is None
    assert window._selected_block is None


def test_unmounted_target_does_not_exclude_parent_partition(make_env) -> None:
    root = _source("/dev/nvme0n1p2", mount="/", label="ROOT")
    card = _source("/dev/sda1", mount="/media/card", label="CARD")
    volume = _volume()
    env = make_env(
        {
            "last_target_dir": "/media/card",
            "last_target_volume": volume,
            "include_internal_devices": True,
        },
        sources=[root, card],
        target_block=root.block_device,  # 目标盘未挂载时，目标路径的最深已存在祖先在根分区
        target_status=TargetStatus.NOT_MOUNTED,
    )
    window = env.window

    # 启动刷新：目标盘未挂载，不应把父分区（根分区）当作目标分区排除
    assert env.device_state.calls[-1]["include_internal"] is True
    assert env.device_state.calls[-1]["exclude_block_device"] is None
    assert _labels(window) == [
        "请选择来源设备",
        format_device_label(root),
        format_device_label(card),
    ]
    assert window._target_label.get_text() == "目标盘未挂载"
    # 排除判断用 check_target(目标目录, 目标卷, None)，且发生在列来源之前
    assert env.target_state.calls[0] == (Path("/media/card"), volume, None)

    # 换了盘（CHANGED）也不排除；来源列表仍完整
    env.target_state.status = TargetStatus.CHANGED
    env.device_state.target_block = root.block_device
    window.refresh_devices()
    assert env.device_state.calls[-1]["exclude_block_device"] is None
    assert _labels(window) == [
        "请选择来源设备",
        format_device_label(root),
        format_device_label(card),
    ]

    # 目标盘挂载回来且目标卷校验通过：这时才排除目标分区，保留根分区
    env.target_state.status = TargetStatus.OK
    env.device_state.target_block = card.block_device
    window.refresh_devices()
    assert env.device_state.calls[-1]["exclude_block_device"] == card.block_device
    assert _labels(window) == ["请选择来源设备", format_device_label(root)]
    assert window._target_label.get_text() == "/media/card"


def test_inserting_device_without_selection_refreshes_preview(make_env) -> None:
    env = make_env()  # 启动时没有设备，也没有选中过设备
    window = env.window
    assert env.preview.source_calls == [(None, ())]
    assert _labels(window) == ["请插入存储设备"]

    # 插入第一张卡但用户还没选：下拉框出现设备，预览区也要收到在线设备集合
    source = _source()
    env.device_state.sources = [source]
    window.refresh_devices()
    assert _labels(window) == ["请选择来源设备", format_device_label(source)]
    assert env.preview.refresh_devices_calls[-1] == (source,)
    assert env.preview.source_calls == [(None, ())]  # 没有重新 set_source(None)

    # 再插入一张；仍未选择，继续刷新在线集合
    second = _source("/dev/sdc1", mount="/media/second", label="SECOND")
    env.device_state.sources = [source, second]
    window.refresh_devices()
    assert env.preview.refresh_devices_calls[-1] == (source, second)

    # 全部拔出：同样刷新在线集合，提示回到"请插入存储设备"
    env.device_state.sources = []
    window.refresh_devices()
    assert env.preview.refresh_devices_calls[-1] == ()
    assert _labels(window) == ["请插入存储设备"]


def test_unmounted_hint_banner(make_env) -> None:
    env = make_env(sources=[_source()], unmounted=True)
    window = env.window
    assert window._unmounted_banner.get_revealed() is True
    assert window._unmounted_banner.get_title() == "设备已插入但未挂载，请在文件管理器中挂载"

    env.device_state.unmounted = False
    window.refresh_devices()
    assert window._unmounted_banner.get_revealed() is False


def test_include_internal_devices_refreshes_list(make_env) -> None:
    env = make_env(sources=[_source()])
    env.store.set("include_internal_devices", True)
    assert env.device_state.calls[-1]["include_internal"] is True


def test_hotplug_keeps_selection_or_clears_it(make_env) -> None:
    source_a = _source("/dev/sda1", mount="/media/a")
    source_b = _source("/dev/sdb1", mount="/media/b")
    env = make_env(sources=[source_a, source_b])
    window = env.window
    _select_source(window, 1)
    assert window._selected_block == source_a.block_device
    source_calls_before = len(env.preview.source_calls)

    # 所选设备还在：保持选中，只调用 refresh_devices(online)
    source_c = _source("/dev/sdc1", mount="/media/c")
    env.device_state.sources = [source_a, source_b, source_c]
    window.refresh_devices()
    assert window._selected_block == source_a.block_device
    assert window._source_dropdown.get_selected() == 1
    assert env.preview.refresh_devices_calls[-1] == (source_a, source_b, source_c)
    assert len(env.preview.source_calls) == source_calls_before

    # 所选设备不在了：清空来源
    env.device_state.sources = [source_b, source_c]
    window.refresh_devices()
    assert window._selected_block is None
    assert window._source_dropdown.get_selected() == 0
    assert env.preview.source_calls[-1] == (None, (source_b, source_c))


def test_hotplug_revalidates_target_volume(make_env) -> None:
    source_a = _source()
    volume = _volume()
    env = make_env(
        {"last_target_dir": "/mnt/target", "last_target_volume": volume},
        sources=[source_a],
    )
    window = env.window
    _select_source(window, 1)
    env.preview.import_scope_value = _scope(files=1, from_selection=True)
    env.preview.notify_changed()
    assert window._import_button.get_sensitive() is True

    # 目标盘拔出：提示目标盘未挂载，导入按钮立即禁用
    env.target_state.status = TargetStatus.NOT_MOUNTED
    env.device_state.sources = []
    window.refresh_devices()
    assert window._target_label.get_text() == "目标盘未挂载"
    assert window._import_button.get_sensitive() is False

    # 目标盘重新接入：恢复
    env.target_state.status = TargetStatus.OK
    env.device_state.sources = [source_a]
    window.refresh_devices()
    assert window._target_label.get_text() == "/mnt/target"
    assert window._import_button.get_sensitive() is False  # 来源在拔插中丢失
    _select_source(window, 1)
    assert window._import_button.get_sensitive() is True


# ---------------------------------------------------------------- 目标路径


@pytest.mark.parametrize(
    ("status", "expected_text", "expected_sensitive"),
    [
        (TargetStatus.OK, "/mnt/target", True),
        (TargetStatus.NOT_MOUNTED, "目标盘未挂载", False),
        (TargetStatus.CHANGED, "目标盘未挂载", False),
        (TargetStatus.IS_SYMLINK, "目标目录是符号链接", False),
        (TargetStatus.SAME_AS_SOURCE, "目标不能与来源在同一分区", False),
        (TargetStatus.NOT_WRITABLE, "目标目录不可写", False),
    ],
)
def test_target_status_updates_preview_and_import_button(
    make_env,
    status: TargetStatus,
    expected_text: str,
    expected_sensitive: bool,
) -> None:
    source = _source()
    volume = _volume()
    env = make_env(
        {"last_target_dir": "/mnt/target", "last_target_volume": volume},
        sources=[source],
        target_status=status,
    )
    window = env.window
    _select_source(window, 1)
    env.preview.import_scope_value = _scope(files=1, from_selection=True)
    env.preview.notify_changed()

    assert window._target_label.get_text() == expected_text
    assert window._target_status is status
    assert window._import_button.get_sensitive() is expected_sensitive


@pytest.mark.parametrize(
    ("status", "message_part"),
    [
        (TargetStatus.SAME_AS_SOURCE, "目标不能与来源在同一分区"),
        (TargetStatus.IS_SYMLINK, "符号链接"),
        (TargetStatus.NOT_WRITABLE, "不可写"),
    ],
)
def test_set_target_directory_rejects_and_keeps_old_target(
    make_env, status: TargetStatus, message_part: str
) -> None:
    source = _source()
    old_volume = _volume("/mnt/old", label="OLD")
    env = make_env(
        {"last_target_dir": "/mnt/old", "last_target_volume": old_volume},
        sources=[source],
    )
    window = env.window
    _select_source(window, 1)
    env.target_state.status = status
    env.target_state.calls.clear()

    window.set_target_directory(Path("/mnt/new"))

    assert env.store.settings.last_target_dir == "/mnt/old"
    assert env.store.settings.last_target_volume == old_volume
    assert message_part in window._last_message
    # 选目录时用 expected=None、当前来源校验；不改动设置
    assert env.target_state.calls[0] == (Path("/mnt/new"), None, source)
    assert window._target_label.get_text() != "/mnt/new"


def test_set_target_directory_success_records_and_excludes_target_partition(make_env) -> None:
    source_a = _source("/dev/sda1", mount="/media/a")
    source_b = _source("/dev/sdb1", mount="/media/b")
    volume = _volume()
    env = make_env(sources=[source_a, source_b])
    window = env.window
    _select_source(window, 1)
    env.target_state.status = TargetStatus.OK
    env.target_state.volume = volume
    env.device_state.target_block = source_b.block_device
    env.target_state.calls.clear()

    new_path = Path("/mnt/new-target")
    window.set_target_directory(new_path)

    assert env.store.settings.last_target_dir == "/mnt/new-target"
    assert env.store.settings.last_target_volume == volume
    assert env.target_state.volume_calls[-1] == new_path
    # 选目录时先做一次不带卷标识的校验
    assert env.target_state.calls[0] == (new_path, None, source_a)
    # 目标所在分区不再出现在来源里
    assert env.device_state.calls[-1]["exclude_block_device"] == source_b.block_device
    assert _labels(window) == ["请选择来源设备", format_device_label(source_a)]
    # 导入手动刷新后目标显示正常
    assert window._target_label.get_text() == "/mnt/new-target"
    assert env.preview.import_scope_value.file_count(False) == 0


def test_target_file_chooser_accept_and_cancel(
    make_env, monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    class FakeFile:
        def __init__(self, path: str) -> None:
            self.path = path

        def get_path(self) -> str:
            return self.path

    class FakeChooser:
        instances: list[FakeChooser] = []

        def __init__(self) -> None:
            self.args: tuple[Any, ...] | None = None
            self.modal = False
            self.response_callback: Any = None
            self.file: FakeFile | None = None
            self.shown = False
            self.destroyed = False
            FakeChooser.instances.append(self)

        @classmethod
        def new(cls, *args: Any) -> FakeChooser:
            chooser = cls()
            chooser.args = args
            return chooser

        def set_modal(self, modal: bool) -> None:
            self.modal = modal

        def connect(self, signal: str, callback: Any) -> None:
            if signal == "response":
                self.response_callback = callback

        def show(self) -> None:
            self.shown = True

        def get_file(self) -> FakeFile | None:
            return self.file

        def destroy(self) -> None:
            self.destroyed = True

        def respond(self, response: int, file: FakeFile | None = None) -> None:
            self.file = file
            self.response_callback(self, response)

    monkeypatch.setattr(window_module.Gtk, "FileChooserNative", FakeChooser)
    volume = _volume()
    env = make_env()
    window = env.window
    env.target_state.status = TargetStatus.OK
    env.target_state.volume = volume

    window._target_button.emit("clicked")
    assert len(FakeChooser.instances) == 1
    chooser = FakeChooser.instances[0]
    assert chooser.args is not None
    assert chooser.args[0] == "选择目标目录"
    assert chooser.args[1] is window
    assert chooser.args[2] == Gtk.FileChooserAction.SELECT_FOLDER
    assert chooser.modal is True
    assert chooser.shown is True

    chosen = tmp_path / "picked"
    chooser.respond(Gtk.ResponseType.ACCEPT, FakeFile(str(chosen)))
    assert env.store.settings.last_target_dir == str(chosen)
    assert env.store.settings.last_target_volume == volume
    assert chooser.destroyed is True
    assert env.target_state.volume_calls[-1] == chosen

    # 取消不改目标
    previous = env.store.settings.last_target_dir
    window._target_button.emit("clicked")
    second = FakeChooser.instances[1]
    second.respond(Gtk.ResponseType.CANCEL)
    assert env.store.settings.last_target_dir == previous
    assert second.destroyed is True


# ---------------------------------------------------------------- 子文件夹


def test_subfolder_preview_multiple_dates_and_tooltip(make_env) -> None:
    setting = SubfolderSetting(mode=SubfolderMode.BY_DATE, date_format=DateFormat.YMD_DASH)
    env = make_env(
        {
            "last_target_dir": "/mnt/target",
            "last_target_volume": _volume(),
            "subfolder": setting,
        },
        target_status=TargetStatus.OK,
    )
    window = env.window
    env.preview.summary = SubfolderSummary(
        earliest="2026-12-25",
        count=3,
        per_dir=(("2026-12-25", 2), ("2026-12-26", 3), ("2027-01-01", 1)),
    )
    env.preview.notify_changed()

    assert env.preview.summary_calls[-1] == setting
    assert window._subfolder_label.get_visible() is True
    assert window._subfolder_separator.get_visible() is True
    assert window._subfolder_label.get_text() == "2026-12-25（共 3 个子文件夹）"
    tooltip = window._subfolder_label.get_tooltip_text()
    assert tooltip is not None
    assert "2026-12-25：2 个文件" in tooltip
    assert "2026-12-26：3 个文件" in tooltip
    assert "2027-01-01：1 个文件" in tooltip
    # 颜色和字重都和主路径不同（不只依赖颜色）
    css_classes = window._subfolder_label.get_css_classes()
    assert "accent" in css_classes
    assert "heading" in css_classes
    assert window._subfolder_label.get_attributes() is not None


def test_subfolder_part_hidden_for_none_and_without_target(make_env) -> None:
    env = make_env(
        {"last_target_dir": "/mnt/target", "last_target_volume": _volume()},
        target_status=TargetStatus.OK,
    )
    assert env.window._subfolder_label.get_visible() is False
    assert env.window._subfolder_separator.get_visible() is False
    assert env.preview.summary_calls == []

    by_date = SubfolderSetting(mode=SubfolderMode.BY_DATE)
    env2 = make_env({"subfolder": by_date})
    assert env2.window._subfolder_label.get_visible() is False
    assert env2.preview.summary_calls == []


def test_subfolder_dialog_updates_setting(make_env) -> None:
    env = make_env(
        {"last_target_dir": "/mnt/target", "last_target_volume": _volume()},
        target_status=TargetStatus.OK,
    )
    window = env.window
    window._subfolder_button.emit("clicked")
    assert len(env.subfolder_calls) == 1
    parent, current, on_done = env.subfolder_calls[0]
    assert parent is window
    assert current == env.store.settings.subfolder

    new_setting = SubfolderSetting(mode=SubfolderMode.FIXED, fixed_name="旅行")
    on_done(new_setting)
    assert env.store.settings.subfolder == new_setting
    assert env.preview.summary_calls[-1] == new_setting
    assert window._subfolder_label.get_text() == "旅行"

    # 取消（None）不改设置
    current = env.store.settings.subfolder
    on_done(None)
    assert env.store.settings.subfolder == current


# ---------------------------------------------------------------- 导入按钮与发起


def _prepare_importable(env: WindowEnv, scope: ImportScope | None = None) -> None:
    """让主窗口处于"有来源、目标有效、有可选文件"的状态。"""
    if not env.device_state.sources:
        env.device_state.sources = [_source()]
        env.window.refresh_devices()
    _select_source(env.window, 1)
    env.preview.import_scope_value = scope if scope is not None else _scope(files=2)
    env.preview.notify_changed()


def test_import_button_label_counts_sidecars(make_env) -> None:
    env = make_env(
        {"last_target_dir": "/mnt/target", "last_target_volume": _volume()},
        target_status=TargetStatus.OK,
    )
    window = env.window
    volume = env.store.settings.last_target_volume
    assert volume is not None
    scope = _scope(
        files=3,
        sidecars=2,
        from_selection=False,
        main_bytes=2 << 30,
        sidecar_bytes=100 << 20,
    )
    _prepare_importable(env, scope)

    assert window._import_button.get_sensitive() is True
    assert window._import_button.get_label() == (
        "导入当前筛选结果的全部 3 个文件（约 2.0 GB）"
    )

    env.store.set("import_sidecars", True)
    assert env.preview.refresh_settings_count >= 1
    assert window._import_button.get_label() == (
        "导入当前筛选结果的全部 5 个文件（约 2.1 GB）"
    )

    env.store.set("import_sidecars", False)
    assert window._import_button.get_label() == (
        "导入当前筛选结果的全部 3 个文件（约 2.0 GB）"
    )

    env.preview.import_scope_value = _scope(
        files=2,
        sidecars=1,
        from_selection=True,
        main_bytes=500 << 20,
        sidecar_bytes=1 << 20,
    )
    env.preview.notify_changed()
    assert window._import_button.get_label() == (
        f"导入所选 2 个文件（约 {humanize.format_size(500 << 20)}）"
    )
    env.store.set("import_sidecars", True)
    assert window._import_button.get_label() == (
        f"导入所选 3 个文件（约 {humanize.format_size((500 << 20) + (1 << 20))}）"
    )


def test_import_button_disabled_for_empty_scope(make_env) -> None:
    env = make_env(
        {"last_target_dir": "/mnt/target", "last_target_volume": _volume()},
        target_status=TargetStatus.OK,
    )
    _prepare_importable(env, _scope(files=0))
    assert env.window._import_button.get_sensitive() is False
    assert env.window._import_button.get_label() == (
        "导入当前筛选结果的全部 0 个文件（约 0 KB）"
    )


def test_selected_files_start_import_directly_and_build_request(make_env) -> None:
    subfolder = SubfolderSetting(mode=SubfolderMode.FIXED, fixed_name="旅行")
    volume = _volume()
    env = make_env(
        {
            "last_target_dir": "/mnt/target",
            "last_target_volume": volume,
            "subfolder": subfolder,
            "import_sidecars": True,
            "hash_verify": True,
        },
        sources=[_source()],
        target_status=TargetStatus.OK,
    )
    window = env.window
    runtime_offset = TimeOffsetSetting(enabled=True, hours=1.0)
    env.runtime.set_time_offset(runtime_offset)
    scope = _scope(files=2, sidecars=1, from_selection=True, main_bytes=1024, sidecar_bytes=8)
    _prepare_importable(env, scope)

    window._import_button.emit("clicked")

    assert env.alert_dialogs.instances == []
    assert len(env.controller.requests) == 1
    assert env.controller.parents == [window]
    request = env.controller.requests[0]
    assert request.source == env.device_state.sources[0]
    assert request.files == scope.files
    assert request.sidecars == scope.sidecars
    assert request.target_root == Path("/mnt/target")
    assert request.target_volume == volume
    assert request.subfolder == subfolder
    assert request.time_offset == runtime_offset
    assert request.include_sidecars is True
    assert request.hash_verify is True

    # started 信号后界面锁定
    assert window._importing is True
    assert window._source_dropdown.get_sensitive() is False
    assert window._target_button.get_sensitive() is False
    assert window._subfolder_button.get_sensitive() is False
    assert env.preview.locked is True
    assert window._import_button.get_label() == "取消导入"
    assert window._import_button.get_sensitive() is True
    # 设置、关于、退出不锁
    assert window._settings_button.get_sensitive() is True
    assert window._about_button.get_sensitive() is True
    assert window._exit_button.get_sensitive() is True

    # 导入中再点导入按钮就是取消
    window._import_button.emit("clicked")
    assert env.controller.cancel_count == 1

    # finished 后解锁并恢复按钮
    env.controller.finish()
    assert window._importing is False
    assert window._source_dropdown.get_sensitive() is True
    assert window._target_button.get_sensitive() is True
    assert window._subfolder_button.get_sensitive() is True
    assert env.preview.locked is False
    assert window._import_button.get_sensitive() is True
    assert window._import_button.get_label() == (
        f"导入所选 3 个文件（约 {humanize.format_size(1024 + 8)}）"
    )


def test_import_without_selection_asks_for_confirmation(make_env) -> None:
    env = make_env(
        {"last_target_dir": "/mnt/target", "last_target_volume": _volume()},
        sources=[_source()],
        target_status=TargetStatus.OK,
    )
    window = env.window
    scope = _scope(files=2, from_selection=False, main_bytes=2048)
    _prepare_importable(env, scope)

    window._import_button.emit("clicked")
    assert env.controller.requests == []
    assert len(env.alert_dialogs.instances) == 1
    dialog = env.alert_dialogs.instances[0]
    assert dialog.heading == "确认导入"
    assert "2 个文件" in dialog.body
    assert [response for response, _label in dialog.responses] == ["cancel", "import"]
    assert window._import_dialog is dialog

    # 取消：不发起导入
    dialog.emit_response("cancel")
    assert env.controller.requests == []
    assert window._import_dialog is None

    # 再次点击并确认：按当前范围发起导入
    window._import_button.emit("clicked")
    assert len(env.alert_dialogs.instances) == 2
    dialog = env.alert_dialogs.instances[1]
    dialog.emit_response("import")
    assert len(env.controller.requests) == 1
    request = env.controller.requests[0]
    assert request.files == scope.files
    assert request.subfolder == env.store.settings.subfolder
    assert request.include_sidecars is False
    # 确认后 started 已发出，界面锁定
    assert window._importing is True
    env.controller.finish()


def test_controller_start_false_is_ignored(make_env) -> None:
    env = make_env(
        {"last_target_dir": "/mnt/target", "last_target_volume": _volume()},
        sources=[_source()],
        target_status=TargetStatus.OK,
    )
    env.controller.accept = False
    _prepare_importable(env, _scope(files=1, from_selection=True))
    env.window._import_button.emit("clicked")

    assert env.controller.requests == []
    assert env.window._importing is False
    assert env.preview.locked is False
    assert env.window._import_button.get_label().startswith("导入所选")


# ---------------------------------------------------------------- 退出与关闭


def _start_import(env: WindowEnv) -> None:
    _prepare_importable(env, _scope(files=1, from_selection=True))
    env.window._import_button.emit("clicked")
    assert env.window._importing is True
    assert len(env.controller.requests) == 1


def test_exit_during_import_confirms_then_waits_for_finished(
    make_env, monkeypatch: pytest.MonkeyPatch
) -> None:
    env = make_env(
        {"last_target_dir": "/mnt/target", "last_target_volume": _volume()},
        sources=[_source()],
        target_status=TargetStatus.OK,
    )
    window = env.window
    _start_import(env)

    closed: list[bool] = []
    monkeypatch.setattr(window, "close", lambda: closed.append(True))
    scheduled: list[Any] = []
    monkeypatch.setattr(window_module.GLib, "idle_add", lambda cb, *args: scheduled.append(cb) or 1)

    # 点退出按钮：先确认，不直接取消
    window._exit_button.emit("clicked")
    assert closed == []
    assert env.controller.cancel_count == 0
    assert len(env.alert_dialogs.instances) == 1
    dialog = env.alert_dialogs.instances[0]
    assert dialog.responses == [("cancel", "取消"), ("exit", "退出")]
    assert window._import_dialog is None

    # 取消退出：什么都不做
    dialog.emit_response("cancel")
    assert env.controller.cancel_count == 0
    assert window._exit_after_import is False
    assert closed == []

    # 直接关闭窗口（类似点标题栏的 X）：再确认一次
    assert window._on_close_request() is True
    assert len(env.alert_dialogs.instances) == 2
    dialog = env.alert_dialogs.instances[1]
    dialog.emit_response("exit")

    # 确认后只取消导入，等 finished 才退出
    assert env.controller.cancel_count == 1
    assert window._exit_after_import is True
    assert closed == []
    assert window._importing is True
    assert env.preview.locked is True

    env.controller.finish()
    # finished 解锁；关闭安排到主循环（不让其他 finished 监听者被掐断）
    assert window._importing is False
    assert env.preview.locked is False
    assert closed == []
    assert len(scheduled) == 1
    scheduled[0]()
    assert closed == [True]


def test_exit_confirm_after_import_already_finished_closes_immediately(
    make_env, monkeypatch: pytest.MonkeyPatch
) -> None:
    env = make_env(
        {"last_target_dir": "/mnt/target", "last_target_volume": _volume()},
        sources=[_source()],
        target_status=TargetStatus.OK,
    )
    window = env.window
    _start_import(env)
    closed: list[bool] = []
    monkeypatch.setattr(window, "close", lambda: closed.append(True))

    window._on_exit_clicked()
    assert len(env.alert_dialogs.instances) == 1
    dialog = env.alert_dialogs.instances[0]
    # 确认框还开着时导入结束：界面解锁
    env.controller.finish()
    assert window._importing is False
    dialog.emit_response("exit")
    assert closed == [True]
    assert env.controller.cancel_count == 0


def test_close_without_import_saves_window_size_once(
    make_env, monkeypatch: pytest.MonkeyPatch
) -> None:
    env = make_env()
    window = env.window
    monkeypatch.setattr(window, "get_width", lambda: 1400)
    monkeypatch.setattr(window, "get_height", lambda: 1000)

    assert window._on_close_request() is False
    # 关闭时把 ctx.main_window 清掉（GTK 4.24 正常关闭只发 close-request，不发 destroy）
    assert env.ctx.main_window is None
    assert env.store.settings.window_width == 1400
    assert env.store.settings.window_height == 1000

    # 大小没变就不写
    writes: list[tuple[str, object]] = []
    monkeypatch.setattr(env.store, "set", lambda name, value: writes.append((name, value)))
    assert window._on_close_request() is False
    assert writes == []


# ---------------------------------------------------------------- 设置变化


def test_settings_change_responses(
    make_env, monkeypatch: pytest.MonkeyPatch
) -> None:
    env = make_env(
        {"last_target_dir": "/mnt/target", "last_target_volume": _volume()},
        sources=[_source()],
        target_status=TargetStatus.OK,
    )
    window = env.window

    applied: list[Theme] = []
    monkeypatch.setattr(window_module, "apply_theme", lambda theme: applied.append(theme))
    env.store.set("theme", Theme.DARK)
    assert applied == [Theme.DARK]

    env.store.set("thumbnail_threads", 4)
    env.store.set("thumbnail_threads", None)
    assert env.thumbnails.photo_workers == [4, None]
    env.store.set("thumbnail_cache_limit_bytes", 2 << 30)
    assert env.thumbnails.limits == [2 << 30]

    before = env.preview.refresh_settings_count
    env.store.set("show_thumbnails", False)
    assert env.preview.refresh_settings_count == before + 1
    env.store.set("import_sidecars", True)
    assert env.preview.refresh_settings_count == before + 2

    env.store.set("include_internal_devices", True)
    assert env.device_state.calls[-1]["include_internal"] is True

    env.store.set(
        "subfolder",
        SubfolderSetting(mode=SubfolderMode.FIXED, fixed_name="旅行"),
    )
    assert env.preview.summary_calls[-1].fixed_name == "旅行"
    assert window._subfolder_label.get_text() == "旅行"


def test_target_setting_changes_refresh_target_and_device_list(make_env) -> None:
    source_a = _source("/dev/sda1", mount="/media/a")
    source_b = _source("/dev/sdb1", mount="/media/b")
    old_volume = _volume("/mnt/target", label="TARGET")
    new_volume = _volume("/mnt/target", label="TARGET")
    env = make_env(
        {"last_target_dir": "/mnt/target", "last_target_volume": old_volume},
        sources=[source_a, source_b],
        target_status=TargetStatus.OK,
    )
    window = env.window
    _select_source(window, 1)

    env.device_state.target_block = source_b.block_device
    env.store.set("last_target_dir", "/mnt/other")
    assert env.target_state.calls[-1] == (Path("/mnt/other"), old_volume, source_a)
    assert window._target_label.get_text() == "/mnt/other"
    assert env.device_state.calls[-1]["exclude_block_device"] == source_b.block_device
    assert _labels(window) == ["请选择来源设备", format_device_label(source_a)]

    env.store.set("last_target_volume", new_volume)
    assert env.target_state.calls[-1] == (Path("/mnt/other"), new_volume, source_a)
    assert window._target_label.get_text() == "/mnt/other"


# ---------------------------------------------------------------- 时间偏移


def test_time_offset_marker_and_dates(make_env) -> None:
    env = make_env(
        {"last_target_dir": "/mnt/target", "last_target_volume": _volume()},
        target_status=TargetStatus.OK,
    )
    window = env.window
    assert window._offset_marker.get_visible() is False

    env.runtime.set_time_offset(TimeOffsetSetting(enabled=True, hours=1.0))
    assert window._offset_marker.get_visible() is True
    assert window._offset_marker.get_label() == "时间偏移 +1h 已启用"
    assert env.preview.refresh_dates_count == 1

    # 开关关闭时不显示，但日期仍要重算
    env.runtime.set_time_offset(TimeOffsetSetting(enabled=False, hours=1.0))
    assert window._offset_marker.get_visible() is False
    assert env.preview.refresh_dates_count == 2

    # 开关打开但偏移为 0 也不显示
    env.runtime.set_time_offset(TimeOffsetSetting(enabled=True, hours=0.0))
    assert window._offset_marker.get_visible() is False
    assert env.preview.refresh_dates_count == 3

    env.runtime.set_time_offset(TimeOffsetSetting(enabled=True, hours=-0.5))
    assert window._offset_marker.get_visible() is True
    assert window._offset_marker.get_label() == "时间偏移 -0.5h 已启用"


def test_time_offset_marker_opens_time_page(make_env) -> None:
    env = make_env()
    window = env.window
    env.runtime.set_time_offset(TimeOffsetSetting(enabled=True, hours=1.0))

    window._offset_marker.emit("clicked")
    assert len(env.settings_windows.instances) == 1
    settings_window = env.settings_windows.instances[0]
    assert settings_window.page == "time"
    assert settings_window.parent is window
    assert settings_window.presented == 1


def test_settings_and_about_buttons(make_env) -> None:
    env = make_env()
    window = env.window

    window._settings_button.emit("clicked")
    assert len(env.settings_windows.instances) == 1
    settings_window = env.settings_windows.instances[0]
    assert settings_window.page == "media"
    assert settings_window.presented == 1

    window._about_button.emit("clicked")
    assert env.about_calls == [window]


def test_settings_window_close_and_destroy_remove_reference(make_env) -> None:
    env = make_env()
    window = env.window
    window._settings_button.emit("clicked")
    settings_window = env.settings_windows.instances[0]
    assert window._settings_windows == [settings_window]
    # GTK 4.24 关闭窗口只发 close-request；处理函数返回 False 允许关闭，且清掉引用
    assert settings_window.emit_close() is False
    assert window._settings_windows == []

    # 再开一个，模拟直接 destroy（不走 close-request）
    window._settings_button.emit("clicked")
    second = env.settings_windows.instances[1]
    assert window._settings_windows == [second]
    callback = second.callbacks.get("destroy")
    assert callback is not None
    callback(second)
    assert window._settings_windows == []
