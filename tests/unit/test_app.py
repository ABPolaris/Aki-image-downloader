"""应用装配（app.py）的单元测试。

用假的 Adw.Application、窗口、设备监视和线程，检查 main() 把各服务接起来、
单实例激活只创建一个窗口、启动后台清理/校验，以及退出时停掉服务。
"""

from __future__ import annotations

from pathlib import Path
from typing import Any

import pytest

pytestmark = pytest.mark.gui

gi = pytest.importorskip("gi")
gi.require_version("Gtk", "4.0")
gi.require_version("Adw", "1")
from gi.repository import Adw  # noqa: E402

from aki_image_downloader import APP_ID  # noqa: E402
from aki_image_downloader import app as app_module  # noqa: E402
from aki_image_downloader.core.models import (  # noqa: E402
    TargetStatus,
    Theme,
    VolumeIdentity,
)
from aki_image_downloader.core.settings import SettingsStore  # noqa: E402


class FakeApplication:
    instances: list[FakeApplication] = []
    return_code = 0

    def __init__(self, application_id: str | None = None) -> None:
        self.application_id = application_id
        self.handlers: dict[str, Any] = {}
        self.argv: list[str] | None = None
        FakeApplication.instances.append(self)

    def connect(self, signal: str, callback: Any) -> None:
        self.handlers[signal] = callback

    def run(self, argv: list[str]) -> int:
        self.argv = list(argv)
        self.handlers["startup"](self)
        self.handlers["activate"](self)
        # 模拟重复启动一个实例：GApplication 只会在已有实例上再发一次 activate
        self.handlers["activate"](self)
        self.handlers["shutdown"](self)
        return FakeApplication.return_code


class FakeMainWindow:
    instances: list[FakeMainWindow] = []

    def __init__(self, application: Any, ctx: Any) -> None:
        self.application = application
        self.ctx = ctx
        self.present_count = 0
        self.refresh_calls = 0
        ctx.main_window = self
        FakeMainWindow.instances.append(self)

    def present(self) -> None:
        self.present_count += 1

    def refresh_devices(self) -> None:
        self.refresh_calls += 1


class FakeDeviceMonitor:
    instances: list[FakeDeviceMonitor] = []
    on_changed: Any = None

    def __init__(self, on_changed: Any) -> None:
        self.on_changed = on_changed
        self.started = False
        self.stopped = False
        FakeDeviceMonitor.instances.append(self)

    def start(self) -> None:
        self.started = True

    def stop(self) -> None:
        self.stopped = True


class FakeScanCache:
    instances: list[FakeScanCache] = []

    def __init__(self) -> None:
        FakeScanCache.instances.append(self)


class FakeScopeStore:
    instances: list[FakeScopeStore] = []

    def __init__(self) -> None:
        FakeScopeStore.instances.append(self)


class FakeThumbnailCache:
    instances: list[FakeThumbnailCache] = []

    def __init__(self, limit_bytes: int | None = None, **kwargs: Any) -> None:
        self.limit_bytes = limit_bytes
        self.kwargs = kwargs
        FakeThumbnailCache.instances.append(self)


class FakeThumbnailService:
    instances: list[FakeThumbnailService] = []

    def __init__(
        self,
        cache: Any = None,
        *,
        photo_workers: int | None = None,
        version: str | None = None,
    ) -> None:
        self.cache = cache
        self.photo_workers = photo_workers
        self.shutdown_called = False
        FakeThumbnailService.instances.append(self)

    def shutdown(self) -> None:
        self.shutdown_called = True


class FakeImportController:
    instances: list[FakeImportController] = []

    def __init__(self) -> None:
        FakeImportController.instances.append(self)


class FakeThread:
    instances: list[FakeThread] = []

    def __init__(
        self,
        target: Any = None,
        args: tuple[Any, ...] = (),
        kwargs: dict[str, Any] | None = None,
        name: str | None = None,
        daemon: bool | None = None,
    ) -> None:
        self.target = target
        self.args = args
        self.kwargs = kwargs or {}
        self.name = name
        self.daemon = daemon
        self.started = False
        FakeThread.instances.append(self)

    def start(self) -> None:
        self.started = True

    def run(self) -> Any:
        return self.target(*self.args, **self.kwargs)


class AppEnv:
    def __init__(
        self,
        store: SettingsStore,
        *,
        events: list[str],
        app_name_calls: list[str],
        icon_theme_calls: list[bool],
        applied_themes: list[Theme],
        settings_store_calls: list[bool],
        argv: list[str] | None,
    ) -> None:
        self.store = store
        self.events = events
        self.app_name_calls = app_name_calls
        self.icon_theme_calls = icon_theme_calls
        self.applied_themes = applied_themes
        self.settings_store_calls = settings_store_calls
        self.argv = argv or ["aki-image-downloader"]

    def run(self) -> int:
        return app_module.main(self.argv)


def _volume() -> VolumeIdentity:
    return VolumeIdentity(
        mount_point="/mnt/target",
        fs_type="exfat",
        uuid="AAAA-BBBB",
        label="TARGET",
        total_bytes=None,
    )


@pytest.fixture
def app_env(monkeypatch: pytest.MonkeyPatch, tmp_path: Path, xdg: Path) -> AppEnv:
    FakeApplication.instances = []
    FakeApplication.return_code = 0
    FakeMainWindow.instances = []
    FakeDeviceMonitor.instances = []
    FakeScanCache.instances = []
    FakeScopeStore.instances = []
    FakeThumbnailCache.instances = []
    FakeThumbnailService.instances = []
    FakeImportController.instances = []
    FakeThread.instances = []

    events: list[str] = []
    app_name_calls: list[str] = []
    icon_theme_calls: list[bool] = []
    applied_themes: list[Theme] = []
    settings_store_calls: list[bool] = []

    store = SettingsStore(tmp_path / "settings.json")

    def make_store() -> SettingsStore:
        settings_store_calls.append(True)
        return store

    def fake_cleanup() -> list[str]:
        events.append("cleanup")
        return []

    def fake_check_target(
        path: Path, expected: VolumeIdentity | None = None, source: Any = None
    ) -> TargetStatus:
        events.append(f"check:{Path(path)}:{expected}:{source}")
        return TargetStatus.OK

    def fake_register_icon_theme() -> None:
        icon_theme_calls.append(True)

    def fake_apply_theme(theme: Theme) -> None:
        applied_themes.append(theme)

    monkeypatch.setattr(app_module, "SettingsStore", make_store)
    monkeypatch.setattr(app_module, "MainWindow", FakeMainWindow)
    monkeypatch.setattr(app_module, "DeviceMonitor", FakeDeviceMonitor)
    monkeypatch.setattr(app_module, "ScanCache", FakeScanCache)
    monkeypatch.setattr(app_module, "ScopeStore", FakeScopeStore)
    monkeypatch.setattr(app_module, "ThumbnailCache", FakeThumbnailCache)
    monkeypatch.setattr(app_module, "ThumbnailService", FakeThumbnailService)
    monkeypatch.setattr(app_module, "ImportController", FakeImportController)
    monkeypatch.setattr(app_module.Adw, "Application", FakeApplication)
    monkeypatch.setattr(app_module, "apply_theme", fake_apply_theme)
    monkeypatch.setattr(app_module.ui, "register_icon_theme", fake_register_icon_theme)
    monkeypatch.setattr(app_module.inflight, "cleanup_residues", fake_cleanup)
    monkeypatch.setattr(app_module.target, "check_target", fake_check_target)
    monkeypatch.setattr(app_module.threading, "Thread", FakeThread)
    monkeypatch.setattr(
        app_module.GLib, "set_application_name", lambda name: app_name_calls.append(name)
    )

    return AppEnv(
        store,
        events=events,
        app_name_calls=app_name_calls,
        icon_theme_calls=icon_theme_calls,
        applied_themes=applied_themes,
        settings_store_calls=settings_store_calls,
        argv=None,
    )


def test_main_wires_services_and_creates_one_window(app_env: AppEnv) -> None:
    app_env.store.set("thumbnail_threads", 2)
    app_env.store.set("thumbnail_cache_limit_bytes", 2 << 30)
    app_env.store.set("theme", Theme.DARK)
    FakeApplication.return_code = 7

    exit_code = app_env.run()

    assert exit_code == 7
    assert FakeApplication.instances
    application = FakeApplication.instances[-1]
    assert application.application_id == APP_ID
    assert application.argv == ["aki-image-downloader"]
    assert app_env.app_name_calls == ["Aki 图片下载器"]

    # 启动：图标主题、主题、后台清理线程、所有服务
    assert app_env.icon_theme_calls == [True]
    assert app_env.applied_themes == [Theme.DARK]
    assert app_env.settings_store_calls == [True]
    assert len(FakeScanCache.instances) == 1
    assert len(FakeScopeStore.instances) == 1
    assert len(FakeImportController.instances) == 1

    assert len(FakeThumbnailCache.instances) == 1
    assert FakeThumbnailCache.instances[0].limit_bytes == 2 << 30
    assert len(FakeThumbnailService.instances) == 1
    service = FakeThumbnailService.instances[0]
    assert service.cache is FakeThumbnailCache.instances[0]
    assert service.photo_workers == 2

    monitor = FakeDeviceMonitor.instances[-1]
    assert monitor.started is True
    assert monitor.stopped is True  # shutdown 时停止

    # 后台线程：启动清理残留、校验目标卷
    assert len(FakeThread.instances) == 1
    thread = FakeThread.instances[0]
    assert thread.started is True
    assert thread.daemon is True
    assert callable(thread.target)

    # 启动一次、重复 activate 两次：只创建一个窗口，每次都呈现
    from aki_image_downloader.app import RuntimeState

    assert len(FakeMainWindow.instances) == 1
    window = FakeMainWindow.instances[0]
    assert window.application is application
    assert window.present_count == 2
    ctx = window.ctx
    assert ctx.main_window is window
    assert ctx.settings is app_env.store
    assert isinstance(ctx.runtime, RuntimeState)
    assert ctx.devices is monitor
    assert ctx.scan_cache is FakeScanCache.instances[-1]
    assert ctx.scopes is FakeScopeStore.instances[-1]
    assert ctx.thumbnails is service
    assert ctx.controller is FakeImportController.instances[-1]

    # 退出时停掉缩略图服务和设备监视
    assert service.shutdown_called is True
    assert monitor.stopped is True


@pytest.mark.parametrize("with_target", [True, False])
def test_startup_worker_cleans_residues_then_checks_target(
    app_env: AppEnv, with_target: bool
) -> None:
    volume = _volume()
    if with_target:
        app_env.store.set("last_target_dir", "/mnt/target")
        app_env.store.set("last_target_volume", volume)

    app_env.run()

    # 还没运行后台线程：清理和校验都还没发生
    assert app_env.events == []
    thread = FakeThread.instances[0]
    thread.run()

    if with_target:
        assert app_env.events == ["cleanup", f"check:/mnt/target:{volume}:None"]
    else:
        assert app_env.events == ["cleanup"]


def test_device_monitor_callback_forwards_to_existing_window(app_env: AppEnv) -> None:
    app_env.run()
    window = FakeMainWindow.instances[0]
    ctx = window.ctx
    monitor = FakeDeviceMonitor.instances[-1]

    # 没有窗口时（例如启动阶段）判空后不转发，不抛异常
    ctx.main_window = None
    monitor.on_changed()
    assert window.refresh_calls == 0

    ctx.main_window = window
    monitor.on_changed()
    assert window.refresh_calls == 1


def test_startup_still_creates_window_if_icon_registration_fails(
    app_env: AppEnv, monkeypatch: pytest.MonkeyPatch
) -> None:
    def boom() -> None:
        raise RuntimeError("boom")

    monkeypatch.setattr(app_module.ui, "register_icon_theme", boom)

    assert app_env.run() == 0
    assert len(FakeMainWindow.instances) == 1
