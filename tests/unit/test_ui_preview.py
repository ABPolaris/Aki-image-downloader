"""预览区测试（3.1、4.1、4.3、4.8）。"""

from __future__ import annotations

import io
import os
import threading
import time
from datetime import date
from pathlib import Path
from types import SimpleNamespace

import gi
import pytest

gi.require_version("Adw", "1")
gi.require_version("Gdk", "4.0")
gi.require_version("Gtk", "4.0")
from gi.repository import Adw, Gdk, GLib, Gtk  # noqa: E402
from PIL import Image  # noqa: E402

from aki_image_downloader.app import RuntimeState  # noqa: E402
from aki_image_downloader.core.models import (  # noqa: E402
    DateFormat,
    RawTime,
    ScanScope,
    ScanScopeKind,
    SourceDevice,
    SubfolderMode,
    SubfolderSetting,
    TimeOffsetSetting,
    TimeSource,
)
from aki_image_downloader.core.scan import Scanner as RealScanner  # noqa: E402
from aki_image_downloader.core.scan import ScopeStore  # noqa: E402
from aki_image_downloader.core.scan_cache import ScanCache  # noqa: E402
from aki_image_downloader.core.settings import SettingsStore  # noqa: E402
import aki_image_downloader.ui.preview as preview_module  # noqa: E402
from aki_image_downloader.ui.preview import PreviewPane  # noqa: E402

pytestmark = [pytest.mark.gui, pytest.mark.filterwarnings("ignore::DeprecationWarning")]

# 2025-01-01 UTC，作为测试文件的默认 mtime；作为兜底日期时是合法时间。
_DEFAULT_MTIME_NS = 1_735_689_600 * 1_000_000_000


@pytest.fixture(scope="session", autouse=True)
def _adw_init() -> None:
    Adw.init()


def process_events(duration_ms: int = 50) -> None:
    """跑一会儿 GLib 主循环。"""
    loop = GLib.MainLoop()

    def quit_loop() -> bool:
        loop.quit()
        return False

    GLib.timeout_add(max(1, duration_ms), quit_loop)
    loop.run()


def pump_until(predicate, timeout: float = 5.0, message: str = "等待超时") -> None:
    """跑 GLib 主循环，直到 predicate() 为真。"""
    deadline = time.monotonic() + timeout
    loop = GLib.MainLoop()
    state = {"ok": False}

    def check() -> bool:
        try:
            if predicate():
                state["ok"] = True
                loop.quit()
                return False
        except Exception:
            pass
        if time.monotonic() >= deadline:
            loop.quit()
            return False
        return True

    GLib.timeout_add(10, check)
    loop.run()
    assert state["ok"], message


def write_file(
    root: Path,
    rel: str,
    *,
    size: int = 100,
    mtime_ns: int = _DEFAULT_MTIME_NS,
) -> Path:
    path = root / rel
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_bytes(b"\0" * size)
    os.utime(path, ns=(mtime_ns, mtime_ns))
    return path


def exif_raw(text: str) -> RawTime:
    return RawTime(source=TimeSource.EXIF, text=text)


def container_raw(text: str, offset: str | None = "+08:00") -> RawTime:
    return RawTime(
        source=TimeSource.CONTAINER, text=text, offset=offset, field="CreateDate"
    )


class FakeReader:
    """假的 TimeReader：按预先给出的路径返回原始时间，可阻塞以测取消。"""

    def __init__(
        self,
        photo_times: dict[Path, RawTime] | None = None,
        video_times: dict[Path, RawTime] | None = None,
        *,
        block_event: threading.Event | None = None,
        entered_event: threading.Event | None = None,
    ) -> None:
        self.photo_times = photo_times or {}
        self.video_times = video_times or {}
        self.block_event = block_event
        self.entered_event = entered_event

    def read_photo_times(self, paths):
        if self.block_event is not None:
            if self.entered_event is not None:
                self.entered_event.set()
            self.block_event.wait(5.0)
        return {path: self.photo_times[path] for path in paths if path in self.photo_times}

    def read_video_times(self, paths, *, on_progress=None, cancel=None):
        result = {}
        for index, path in enumerate(paths, 1):
            if cancel is not None:
                cancel.check()
            if path in self.video_times:
                result[path] = self.video_times[path]
            if on_progress is not None:
                on_progress(index, len(paths))
        return result

    def read_time(self, path):
        return self.photo_times.get(path) or self.video_times.get(path)


class FakeThumbnails:
    def __init__(self) -> None:
        self.requests: list[SimpleNamespace] = []

    def request(
        self,
        path,
        kind,
        *,
        size: int,
        mtime_ns: int,
        device_key: str,
        persistent: bool,
        callback,
        edge: int = 256,
    ) -> None:
        self.requests.append(
            SimpleNamespace(
                path=Path(path),
                kind=kind,
                size=size,
                mtime_ns=mtime_ns,
                device_key=device_key,
                persistent=persistent,
                callback=callback,
                edge=edge,
            )
        )

    def callback_for(self, path: Path):
        for record in reversed(self.requests):
            if record.path == path:
                return record.callback
        raise AssertionError(f"没有请求过 {path} 的缩略图")

    def count_for(self, path: Path) -> int:
        return sum(1 for record in self.requests if record.path == path)


@pytest.fixture
def env(xdg, monkeypatch):
    thumbs = FakeThumbnails()
    settings = SettingsStore()
    runtime = RuntimeState()
    ctx = SimpleNamespace(
        settings=settings,
        runtime=runtime,
        devices=None,
        scan_cache=ScanCache(directory=xdg / "scan-cache"),
        scopes=ScopeStore(),
        thumbnails=thumbs,
        controller=None,
    )
    scan_calls: list[str] = []

    def install_reader(reader: FakeReader):
        def factory(source, mode, *, cache=None):
            scan_calls.append(source.block_device)
            return RealScanner(source, mode, cache=cache, reader=reader)

        monkeypatch.setattr(preview_module, "Scanner", factory)
        return factory

    install_reader(FakeReader())
    return SimpleNamespace(
        ctx=ctx,
        settings=settings,
        runtime=runtime,
        thumbs=thumbs,
        scan_calls=scan_calls,
        install_reader=install_reader,
        xdg=xdg,
    )


@pytest.fixture
def open_pane():
    opened: list[tuple[Gtk.Window, PreviewPane]] = []

    def _open(ctx, on_changed=None):
        pane = PreviewPane(ctx, on_changed or (lambda: None))
        window = Gtk.Window()
        window.set_default_size(1000, 800)
        window.set_child(pane)
        window.present()
        opened.append((window, pane))
        return pane, window

    yield _open
    for _window, pane in opened:
        try:
            if pane.scanning:
                pane.cancel_scan()
        except Exception:
            pass
    process_events(30)
    for window, _pane in opened:
        try:
            window.destroy()
        except Exception:
            pass
    process_events(30)


def make_source(root: Path, **overrides) -> SourceDevice:
    values = dict(
        block_device="/dev/fake",
        mount_point=root,
        label="CARD",
        fs_type="vfat",
        uuid="uuid-test",
        total_bytes=64 * 1024**3,
        free_bytes=32 * 1024**3,
    )
    values.update(overrides)
    return SourceDevice(**values)


def install_times(env, root: Path, *, photo: dict[str, str], video: dict[str, str] | None = None):
    reader = FakeReader(
        photo_times={root / rel: exif_raw(text) for rel, text in photo.items()},
        video_times={
            root / rel: container_raw(text)
            for rel, text in (video or {}).items()
        },
    )
    env.install_reader(reader)
    return reader


def wait_for_scan(pane: PreviewPane, *, result: bool = True) -> None:
    pump_until(lambda: not pane.scanning, timeout=5.0, message="扫描没有结束")
    if result:
        assert pane._result is not None
    process_events(80)


def wait_for_bound_rows(pane: PreviewPane, rel_paths: list[str]) -> None:
    pump_until(
        lambda: all(rel in pane._bound_file_rows for rel in rel_paths),
        timeout=3.0,
        message=f"行没有绑定：{rel_paths}",
    )


def store_items(pane: PreviewPane) -> list:
    return [pane._store.get_item(index) for index in range(pane._store.get_n_items())]


def header_titles(pane: PreviewPane) -> list[str]:
    return [item.title for item in store_items(pane) if hasattr(item, "total_count")]


def header_by_key(pane: PreviewPane, key):
    for item in store_items(pane):
        if hasattr(item, "total_count") and item.key == key:
            return item
    raise AssertionError(f"没有分组 {key}")


def make_png() -> bytes:
    buffer = io.BytesIO()
    Image.new("RGB", (8, 8), (200, 20, 20)).save(buffer, "PNG")
    return buffer.getvalue()


def test_grouping_headers_and_subfolder_titles(env, open_pane, tmp_path):
    root = tmp_path / "card"
    for rel, text, size in [
        ("DCIM/a.jpg", "2025:06:01 10:00:00", 2000),
        ("DCIM/b.jpg", "2025:06:01 12:00:00", 1000),
        ("DCIM/c.cr3", "2025:06:02 09:00:00", 3000),
        ("DCIM/d.mp4", "2025:06:02 11:00:00", 5000),
    ]:
        write_file(root, rel, size=size)
    write_file(root, "DCIM/unknown.jpg", size=4000, mtime_ns=0)
    install_times(
        env,
        root,
        photo={
            "DCIM/a.jpg": "2025:06:01 10:00:00",
            "DCIM/b.jpg": "2025:06:01 12:00:00",
            "DCIM/c.cr3": "2025:06:02 09:00:00",
        },
        video={"DCIM/d.mp4": "2025:06:02 11:00:00"},
    )
    pane, _window = open_pane(env.ctx)
    source = make_source(root)
    pane.set_source(source, [source])
    wait_for_scan(pane)
    wait_for_bound_rows(pane, ["DCIM/a.jpg", "DCIM/b.jpg", "DCIM/c.cr3", "DCIM/d.mp4", "DCIM/unknown.jpg"])

    # 默认按天分组：按日期升序，未知日期最后；组内按拍摄时间。
    headers = [item for item in store_items(pane) if hasattr(item, "total_count")]
    assert [header.key for header in headers] == [
        date(2025, 6, 1),
        date(2025, 6, 2),
        None,
    ]
    assert [header.title for header in headers] == [
        "2025-06-01",
        "2025-06-02",
        "未知日期",
    ]
    first = header_by_key(pane, date(2025, 6, 1))
    assert first.total_count == 2
    assert first.total_size == 3000
    assert [file.rel_path for file in first.files] == ["DCIM/a.jpg", "DCIM/b.jpg"]
    unknown = header_by_key(pane, None)
    assert unknown.total_count == 1
    assert [file.rel_path for file in unknown.files] == ["DCIM/unknown.jpg"]

    # 组头里显示日期、文件数和合计大小。
    pump_until(
        lambda: date(2025, 6, 1) in pane._bound_headers,
        timeout=3.0,
        message="组头没有绑定",
    )
    bound_header = pane._bound_headers[date(2025, 6, 1)]
    assert bound_header.title_label.get_label() == "2025-06-01"
    assert "2 个文件" in bound_header.count_label.get_label()
    assert "2 KB" in bound_header.count_label.get_label()

    # 按日期子文件夹：精确到日的格式直接用子文件夹名；粗粒度格式附上"归入"。
    cases = [
        (DateFormat.YMD_DASH, "2025-06-01"),
        (DateFormat.YMD_SLASH, "2025/06/01"),
        (DateFormat.YM_DASH, "2025-06-01 · 归入 2025-06"),
        (DateFormat.YM_SLASH, "2025-06-01 · 归入 2025/06"),
        (DateFormat.YEAR, "2025-06-01 · 归入 2025"),
    ]
    for date_format, expected in cases:
        env.settings.set(
            "subfolder",
            SubfolderSetting(mode=SubfolderMode.BY_DATE, date_format=date_format),
        )
        pane.refresh_settings()
        assert header_titles(pane)[0] == expected
        assert header_titles(pane)[-1] == "未知日期"

    # 不使用子文件夹时就是普通日期。
    env.settings.set("subfolder", SubfolderSetting(mode=SubfolderMode.NONE))
    pane.refresh_settings()
    assert header_titles(pane) == ["2025-06-01", "2025-06-02", "未知日期"]


def test_time_source_labels(env, open_pane, tmp_path):
    root = tmp_path / "card"
    write_file(root, "DCIM/exif.jpg")
    write_file(root, "DCIM/IMG_20250102_030405.jpg")
    write_file(root, "DCIM/mtime.jpg")
    write_file(root, "DCIM/unknown.jpg", mtime_ns=0)
    write_file(root, "DCIM/clip.mp4")
    install_times(
        env,
        root,
        photo={"DCIM/exif.jpg": "2025:01:03 04:05:06"},
        video={"DCIM/clip.mp4": "2025:01:05 10:00:00"},
    )
    pane, _window = open_pane(env.ctx)
    source = make_source(root)
    pane.set_source(source, [source])
    wait_for_scan(pane)
    rows = [
        "DCIM/exif.jpg",
        "DCIM/IMG_20250102_030405.jpg",
        "DCIM/mtime.jpg",
        "DCIM/unknown.jpg",
        "DCIM/clip.mp4",
    ]
    wait_for_bound_rows(pane, rows)

    def label_for(rel: str) -> tuple[str, bool]:
        widget = pane._bound_file_rows[rel]
        return widget.time_label.get_label(), widget.time_label.has_css_class("dim-label")

    text, weak = label_for("DCIM/exif.jpg")
    assert "2025-01-03 04:05:06" in text and "EXIF" in text
    assert weak is False
    text, weak = label_for("DCIM/IMG_20250102_030405.jpg")
    assert "2025-01-02 03:04:05" in text and "文件名" in text
    assert weak is True
    text, weak = label_for("DCIM/mtime.jpg")
    assert "修改时间" in text
    assert weak is True
    text, weak = label_for("DCIM/unknown.jpg")
    assert text == "未知日期 · 未知"
    assert weak is True
    text, weak = label_for("DCIM/clip.mp4")
    assert "2025-01-05 10:00:00" in text and "容器" in text
    assert weak is False


def test_group_headers_collapse_and_expand(env, open_pane, tmp_path):
    root = tmp_path / "card"
    for rel, size in [
        ("DCIM/a.jpg", 1000),
        ("DCIM/b.jpg", 2000),
        ("DCIM/c.jpg", 3000),
        ("DCIM/d.jpg", 4000),
    ]:
        write_file(root, rel, size=size)
    install_times(
        env,
        root,
        photo={
            "DCIM/a.jpg": "2025:06:01 10:00:00",
            "DCIM/b.jpg": "2025:06:01 12:00:00",
            "DCIM/c.jpg": "2025:06:02 09:00:00",
            "DCIM/d.jpg": "2025:06:02 11:00:00",
        },
    )
    pane, _window = open_pane(env.ctx)
    source = make_source(root)
    pane.set_source(source, [source])
    wait_for_scan(pane)
    wait_for_bound_rows(
        pane, ["DCIM/a.jpg", "DCIM/b.jpg", "DCIM/c.jpg", "DCIM/d.jpg"]
    )

    first_key = date(2025, 6, 1)
    status_before = pane._status_label.get_label()

    def file_paths() -> list[str]:
        return [
            item.file.rel_path
            for item in store_items(pane)
            if hasattr(item, "file")
        ]

    # 默认展开：所有组的文件行都在列表里，组头按钮提示"收起"。
    assert file_paths() == [
        "DCIM/a.jpg",
        "DCIM/b.jpg",
        "DCIM/c.jpg",
        "DCIM/d.jpg",
    ]
    first = pane._bound_headers[first_key]
    assert first.item.collapsed is False
    assert first.toggle_button.get_tooltip_text().startswith("收起")

    # 点击组头收起：该组的文件行从列表隐藏，其他组和筛选结果都不受影响。
    first.toggle_button.emit("clicked")
    process_events(30)
    pump_until(
        lambda: first_key in pane._bound_headers,
        timeout=3.0,
        message="收起后组头没有重新绑定",
    )
    collapsed_header = header_by_key(pane, first_key)
    assert collapsed_header.collapsed is True
    assert file_paths() == ["DCIM/c.jpg", "DCIM/d.jpg"]
    assert [file.rel_path for file in pane._filtered] == [
        "DCIM/a.jpg",
        "DCIM/b.jpg",
        "DCIM/c.jpg",
        "DCIM/d.jpg",
    ]
    assert pane._status_label.get_label() == status_before
    assert pane.import_scope().total_files == 4
    bound = pane._bound_headers[first_key]
    assert bound.toggle_button.get_tooltip_text().startswith("展开")

    # 收起只影响显示：组勾选框仍能选中该组全部文件。
    bound.check.set_active(True)
    process_events(20)
    assert pane._selected == {"DCIM/a.jpg", "DCIM/b.jpg"}

    # 列表重建（例如刷新设置）后仍保持收起状态。
    pane.refresh_settings()
    process_events(30)
    assert header_by_key(pane, first_key).collapsed is True
    assert file_paths() == ["DCIM/c.jpg", "DCIM/d.jpg"]

    # 再点击展开：文件行恢复，组被收起前的选择也保留。
    pump_until(
        lambda: first_key in pane._bound_headers,
        timeout=3.0,
        message="刷新后组头没有绑定",
    )
    pane._bound_headers[first_key].toggle_button.emit("clicked")
    wait_for_bound_rows(pane, ["DCIM/a.jpg", "DCIM/b.jpg"])
    assert header_by_key(pane, first_key).collapsed is False
    assert file_paths() == [
        "DCIM/a.jpg",
        "DCIM/b.jpg",
        "DCIM/c.jpg",
        "DCIM/d.jpg",
    ]
    assert pane._selected == {"DCIM/a.jpg", "DCIM/b.jpg"}


def test_filter_sort_group_and_date_controls(env, open_pane, tmp_path):
    root = tmp_path / "card"
    for rel, text, size in [
        ("DCIM/a.jpg", "2025:06:01 10:00:00", 1000),
        ("DCIM/b.cr3", "2025:06:01 11:00:00", 2000),
        ("DCIM/c.mp4", "2025:06:02 10:00:00", 3000),
        ("DCIM/z.jpg", "2025:06:02 12:00:00", 4000),
    ]:
        write_file(root, rel, size=size)
    install_times(
        env,
        root,
        photo={
            "DCIM/a.jpg": "2025:06:01 10:00:00",
            "DCIM/b.cr3": "2025:06:01 11:00:00",
            "DCIM/z.jpg": "2025:06:02 12:00:00",
        },
        video={"DCIM/c.mp4": "2025:06:02 10:00:00"},
    )
    pane, _window = open_pane(env.ctx)
    source = make_source(root)
    pane.set_source(source, [source])
    wait_for_scan(pane)

    # 分组默认开启；开启时只能按拍摄时间排序，排序控件禁用。
    assert pane._group_switch.get_active() is True
    assert pane._sort_dropdown.get_selected() == 0
    assert pane._sort_dropdown.get_sensitive() is False
    assert any(hasattr(item, "total_count") for item in store_items(pane))

    # 关闭分组：平铺列表，排序控件可用；按文件名排序。
    pane._group_switch.set_active(False)
    process_events(30)
    assert pane._sort_dropdown.get_sensitive() is True
    assert all(not hasattr(item, "total_count") for item in store_items(pane))
    pane._sort_dropdown.set_selected(1)
    process_events(30)
    assert [file.name for file in pane._filtered] == [
        "a.jpg",
        "b.cr3",
        "c.mp4",
        "z.jpg",
    ]

    # 重新开启分组：强制回到按拍摄时间。
    pane._group_switch.set_active(True)
    process_events(30)
    assert pane._sort_dropdown.get_selected() == 0
    assert pane._sort_dropdown.get_sensitive() is False
    assert [file.name for file in pane._filtered] == [
        "a.jpg",
        "b.cr3",
        "c.mp4",
        "z.jpg",
    ]

    # 类型筛选。
    pane._kind_dropdown.set_selected(1)
    process_events(20)
    assert [file.name for file in pane._filtered] == ["a.jpg", "z.jpg"]
    pane._kind_dropdown.set_selected(2)
    process_events(20)
    assert [file.name for file in pane._filtered] == ["b.cr3"]
    pane._kind_dropdown.set_selected(3)
    process_events(20)
    assert [file.name for file in pane._filtered] == ["c.mp4"]
    pane._kind_dropdown.set_selected(0)
    process_events(20)
    assert len(pane._filtered) == 4

    # 日期范围筛选；扫描完成后日历先初始化为数据的最早/最晚日期。
    assert pane._calendar_date(pane._start_calendar) == date(2025, 6, 1)
    assert pane._calendar_date(pane._end_calendar) == date(2025, 6, 2)
    pane._date_start_check.set_active(True)
    process_events(20)
    assert pane._date_start == date(2025, 6, 1)
    pane._date_end_check.set_active(True)
    process_events(20)
    assert pane._date_end == date(2025, 6, 2)
    assert len(pane._filtered) == 4

    # 在日历上点 6 月 2 日：起始日期跟着改，开始日期自动不晚于结束日期。
    pane._start_calendar.set_date(GLib.DateTime.new_local(2025, 6, 2, 0, 0, 0))
    process_events(30)
    assert pane._date_start == date(2025, 6, 2)
    assert pane._date_end == date(2025, 6, 2)
    assert [file.name for file in pane._filtered] == ["c.mp4", "z.jpg"]
    assert "2025-06-02 至 2025-06-02" in pane._date_button.get_label()

    pane._apply_date_bounds(None, None)
    process_events(20)
    assert len(pane._filtered) == 4
    assert pane._date_button.get_label() == "日期：全部"


def test_selection_operations_and_preservation(env, open_pane, tmp_path):
    root = tmp_path / "card"
    for rel, text in [
        ("DCIM/a.jpg", "2025:06:01 10:00:00"),
        ("DCIM/b.jpg", "2025:06:01 11:00:00"),
        ("DCIM/c.jpg", "2025:06:02 10:00:00"),
        ("DCIM/d.jpg", "2025:06:02 11:00:00"),
    ]:
        write_file(root, rel)
    install_times(
        env,
        root,
        photo={
            "DCIM/a.jpg": "2025:06:01 10:00:00",
            "DCIM/b.jpg": "2025:06:01 11:00:00",
            "DCIM/c.jpg": "2025:06:02 10:00:00",
            "DCIM/d.jpg": "2025:06:02 11:00:00",
        },
    )
    pane, _window = open_pane(env.ctx)
    source = make_source(root)
    pane.set_source(source, [source])
    wait_for_scan(pane)
    wait_for_bound_rows(pane, ["DCIM/a.jpg", "DCIM/b.jpg", "DCIM/c.jpg", "DCIM/d.jpg"])

    # 单击：只选该项。
    pane._handle_file_click("DCIM/a.jpg")
    assert pane._selected == {"DCIM/a.jpg"}
    assert pane._anchor == "DCIM/a.jpg"

    # Ctrl+单击：切换选择，并更新锚点。
    pane._handle_file_click("DCIM/c.jpg", ctrl=True)
    assert pane._selected == {"DCIM/a.jpg", "DCIM/c.jpg"}
    assert pane._anchor == "DCIM/c.jpg"

    # 单击 b 设置锚点，再 Shift+单击 d：从锚点到该项连续选择，可跨组。
    pane._handle_file_click("DCIM/b.jpg")
    pane._handle_file_click("DCIM/d.jpg", shift=True)
    assert pane._selected == {"DCIM/b.jpg", "DCIM/c.jpg", "DCIM/d.jpg"}
    assert pane._anchor == "DCIM/b.jpg"

    # Ctrl+单击切换掉 b。
    pane._handle_file_click("DCIM/b.jpg", ctrl=True)
    assert pane._selected == {"DCIM/c.jpg", "DCIM/d.jpg"}

    # Ctrl+Shift+单击 a：追加从锚点 b 到 a 的范围。
    pane._handle_file_click("DCIM/a.jpg", ctrl=True, shift=True)
    assert pane._selected == {"DCIM/a.jpg", "DCIM/b.jpg", "DCIM/c.jpg", "DCIM/d.jpg"}

    # Ctrl+A：全选当前筛选结果。
    pane._handle_file_click("DCIM/b.jpg")
    assert pane._selected == {"DCIM/b.jpg"}
    handled = pane._on_key_pressed(
        None, Gdk.KEY_a, 0, Gdk.ModifierType.CONTROL_MASK
    )
    assert handled is True
    assert pane._selected == {
        "DCIM/a.jpg",
        "DCIM/b.jpg",
        "DCIM/c.jpg",
        "DCIM/d.jpg",
    }

    # 筛选变化保持选择；被隐藏的已选文件仍计入，并在状态栏注明。
    pane._handle_file_click("DCIM/c.jpg")
    pane._apply_date_bounds(date(2025, 6, 1), date(2025, 6, 1))
    process_events(20)
    assert pane._selected == {"DCIM/c.jpg"}
    assert "其中 1 个不在当前筛选结果中" in pane._status_label.get_label()
    scope = pane.import_scope()
    assert [file.rel_path for file in scope.files] == ["DCIM/c.jpg"]
    assert scope.from_selection is True
    assert scope.total_files == 2
    assert scope.hidden_selected == 1

    # 排序变化也保持选择（包括被筛掉的）。
    pane._group_switch.set_active(False)
    process_events(20)
    pane._sort_dropdown.set_selected(1)
    process_events(20)
    assert pane._selected == {"DCIM/c.jpg"}

    # 组勾选框：作用于当前筛选结果中的该组文件；三态。
    pane._apply_date_bounds(None, None)
    pane._group_switch.set_active(True)
    process_events(30)
    wait_for_bound_rows(pane, ["DCIM/a.jpg", "DCIM/b.jpg", "DCIM/c.jpg", "DCIM/d.jpg"])
    pane._selected = set()
    pane._selection_changed()
    process_events(20)
    check = pane._bound_headers[date(2025, 6, 1)].check
    assert check.get_active() is False
    assert check.get_inconsistent() is False
    pane._handle_file_click("DCIM/a.jpg")
    process_events(20)
    assert check.get_active() is True
    assert check.get_inconsistent() is True
    # 部分选中时点组勾选框：选中该组全部（当前筛选结果里的）。
    check.set_active(False)
    process_events(20)
    assert {"DCIM/a.jpg", "DCIM/b.jpg"} <= pane._selected
    assert check.get_active() is True
    assert check.get_inconsistent() is False
    # 全选状态下点组勾选框：取消该组全部。
    check.set_active(False)
    process_events(20)
    assert "DCIM/a.jpg" not in pane._selected
    assert "DCIM/b.jpg" not in pane._selected
    # 被筛选隐藏的已选文件不受当前组的勾选框影响。
    pane._handle_file_click("DCIM/c.jpg")
    pane._apply_date_bounds(date(2025, 6, 1), date(2025, 6, 1))
    process_events(20)
    pump_until(
        lambda: date(2025, 6, 1) in pane._bound_headers,
        timeout=3.0,
        message="筛选后组头没有绑定",
    )
    pane._bound_headers[date(2025, 6, 1)].check.set_active(True)
    process_events(20)
    assert "DCIM/c.jpg" in pane._selected
    assert {"DCIM/a.jpg", "DCIM/b.jpg"} <= pane._selected


def test_import_scope_stats_status_and_sidecars(env, open_pane, tmp_path):
    root = tmp_path / "card"
    write_file(root, "DCIM/IMG_1.CR3", size=4000)
    write_file(root, "DCIM/IMG_1.JPG", size=1000)
    write_file(root, "DCIM/IMG_1.XMP", size=1_500_000)
    write_file(root, "DCIM/IMG_2.JPG", size=2000)
    write_file(root, "DCIM/clip.MP4", size=3000)
    write_file(root, "DCIM/unknown.JPG", size=500, mtime_ns=0)
    write_file(root, "DCIM/notes.txt", size=100)
    write_file(root, "DCIM/orphan.XMP", size=50)
    install_times(
        env,
        root,
        photo={
            "DCIM/IMG_1.CR3": "2025:06:02 10:00:00",
            "DCIM/IMG_1.JPG": "2025:06:02 10:00:01",
            "DCIM/IMG_2.JPG": "2025:06:01 09:00:00",
        },
        video={"DCIM/clip.MP4": "2025:06:03 08:00:00"},
    )
    pane, _window = open_pane(env.ctx)
    source = make_source(root)
    pane.set_source(source, [source])
    wait_for_scan(pane)

    # 未选择：当前筛选结果全部，按快照顺序（拍摄时间、文件名；未知日期最后）。
    scope = pane.import_scope()
    assert scope.from_selection is False
    assert [file.name for file in scope.files] == [
        "IMG_2.JPG",
        "IMG_1.CR3",
        "IMG_1.JPG",
        "clip.MP4",
        "unknown.JPG",
    ]
    assert scope.photo_count == 3
    assert scope.raw_count == 1
    assert scope.video_count == 1
    assert scope.main_bytes == 10500
    assert scope.total_files == 5
    assert scope.hidden_selected == 0
    assert scope.sidecar_count == 1
    assert scope.sidecar_bytes == 1_500_000
    assert {sidecar.name for sidecar in scope.sidecars} == {"IMG_1.XMP", "orphan.XMP"}
    assert scope.non_media_count == 2
    assert scope.file_count(False) == 5
    assert scope.file_count(True) == 6
    assert scope.total_bytes(False) == 10500
    assert scope.total_bytes(True) == 1_510_500

    # 已选择：只取所选；附属文件按 4.2 的优先级回退到在范围内的候选主文件。
    pane._handle_file_click("DCIM/IMG_1.JPG")
    scope = pane.import_scope()
    assert scope.from_selection is True
    assert [file.name for file in scope.files] == ["IMG_1.JPG"]
    assert scope.sidecar_count == 1
    assert scope.sidecar_bytes == 1_500_000
    assert scope.total_files == 5
    assert scope.non_media_count == 2

    # 状态栏：合计大小在附属文件开关打开时包含附属文件。
    pane._selected = set()
    pane._selection_changed()
    process_events(20)
    status = pane._status_label.get_label()
    assert "已选 0 个 / 共 5 个" in status
    assert "照片 3、RAW 1、视频 1" in status
    assert "合计大小 10 KB" in status
    assert "附属文件 1 个，非媒体文件 2 个" in status
    env.settings.set("import_sidecars", True)
    pane.refresh_settings()
    process_events(20)
    assert "合计大小 1 MB" in pane._status_label.get_label()


def test_subfolder_summary(env, open_pane, tmp_path):
    root = tmp_path / "card"
    for rel, text in [
        ("DCIM/jan1.jpg", "2025:01:10 10:00:00"),
        ("DCIM/jan2.jpg", "2025:01:20 10:00:00"),
        ("DCIM/feb.jpg", "2025:02:05 10:00:00"),
    ]:
        write_file(root, rel)
    write_file(root, "DCIM/unknown.jpg", mtime_ns=0)
    install_times(
        env,
        root,
        photo={
            "DCIM/jan1.jpg": "2025:01:10 10:00:00",
            "DCIM/jan2.jpg": "2025:01:20 10:00:00",
            "DCIM/feb.jpg": "2025:02:05 10:00:00",
        },
    )
    pane, _window = open_pane(env.ctx)
    source = make_source(root)
    pane.set_source(source, [source])
    wait_for_scan(pane)

    monthly = SubfolderSetting(mode=SubfolderMode.BY_DATE, date_format=DateFormat.YM_DASH)
    summary = pane.subfolder_summary(monthly)
    assert summary.earliest == "2025-01"
    assert summary.count == 3
    assert summary.per_dir == (
        ("2025-01", 2),
        ("2025-02", 1),
        ("未知日期", 1),
    )

    # 只有未知日期的文件在范围内时，earliest 为 None。
    pane._handle_file_click("DCIM/unknown.jpg")
    summary = pane.subfolder_summary(monthly)
    assert summary.earliest is None
    assert summary.count == 1
    assert summary.per_dir == (("未知日期", 1),)

    # 固定子文件夹：一个子目录；未知日期不参与 earliest。
    fixed = SubfolderSetting(mode=SubfolderMode.FIXED, fixed_name="MyPhotos")
    summary = pane.subfolder_summary(fixed)
    assert summary.earliest is None
    assert summary.count == 1
    assert summary.per_dir == (("MyPhotos", 1),)

    # 不使用子文件夹：没有子目录。
    none = SubfolderSetting(mode=SubfolderMode.NONE)
    summary = pane.subfolder_summary(none)
    assert summary.earliest is None
    assert summary.count == 0
    assert summary.per_dir == ()

    # 选中有日期文件时，固定子文件夹的 earliest 是它。
    pane._handle_file_click("DCIM/feb.jpg")
    summary = pane.subfolder_summary(fixed)
    assert summary.earliest == "MyPhotos"
    assert summary.per_dir == (("MyPhotos", 1),)


def test_scope_switching_folder_validation_and_memory(env, open_pane, tmp_path):
    root = tmp_path / "card"
    write_file(root, "Pictures/p.jpg", size=100)
    write_file(root, "Travel/2024/t1.jpg", size=100)
    write_file(root, "Travel/2024/t2.jpg", size=100)
    outside = tmp_path / "outside"
    outside.mkdir()
    pane, _window = open_pane(env.ctx)
    source = make_source(root)

    # 常见目录：只有 Pictures；Travel 不在常见目录清单里。
    assert pane._scope_extra_button.get_label() == "额外扫描文件夹"
    assert pane._scope_only_button.get_label() == "扫描指定文件夹"
    pane.set_source(source, [source])
    wait_for_scan(pane)
    assert [file.name for file in pane._filtered] == ["p.jpg"]
    assert pane.scope.kind is ScanScopeKind.COMMON
    assert pane._scope_button.get_label() == "扫描范围：常见目录"

    # 扫描整个分区：找到全部，并记住范围。
    pane._scope_whole_button.emit("clicked")
    wait_for_scan(pane)
    assert len(pane._filtered) == 3
    assert pane.scope == ScanScope(kind=ScanScopeKind.WHOLE)
    assert pane._scope_button.get_label() == "扫描范围：整个分区"
    assert env.ctx.scopes.get(source, [source]) == ScanScope(kind=ScanScopeKind.WHOLE)

    # 重新选择设备仍沿用本次会话的扫描范围。
    pane.set_source(None, [])
    process_events(20)
    assert pane._message_title.get_label() == "请插入存储设备"
    pane.set_source(source, [source])
    wait_for_scan(pane)
    assert len(pane._filtered) == 3
    assert pane.scope.kind is ScanScopeKind.WHOLE

    # 选择文件夹：不替换常见目录，范围变成"常见目录 + 所选文件夹"。
    assert pane._apply_folder_choice(root / "Travel") is True
    wait_for_scan(pane)
    assert len(pane._filtered) == 3
    assert pane.scope == ScanScope(
        kind=ScanScopeKind.COMMON_PLUS, extra_rel_path="Travel"
    )
    assert pane._scope_button.get_label() == "扫描范围：常见目录 + 所选文件夹"
    assert env.ctx.scopes.get(source, [source]) == pane.scope

    pane.set_source(None, [])
    pane.set_source(source, [source])
    wait_for_scan(pane)
    assert pane.scope == ScanScope(
        kind=ScanScopeKind.COMMON_PLUS, extra_rel_path="Travel"
    )
    assert len(pane._filtered) == 3

    # 选择文件夹的校验：必须在挂载点之内；挂载点本身等于整个分区。
    assert pane._scope_for_folder(root / "Travel" / "2024") == ScanScope(
        kind=ScanScopeKind.COMMON_PLUS, extra_rel_path="Travel/2024"
    )
    assert pane._scope_for_folder(root) == ScanScope(kind=ScanScopeKind.WHOLE)
    assert pane._scope_for_folder(outside) is None

    # 扫描指定文件夹：排除常见目录，只扫描所选文件夹。
    assert pane._scope_for_folder(
        root / "Travel" / "2024", include_common=False
    ) == ScanScope(kind=ScanScopeKind.FOLDER_ONLY, extra_rel_path="Travel/2024")
    assert pane._scope_for_folder(root, include_common=False) == ScanScope(
        kind=ScanScopeKind.WHOLE
    )
    assert pane._scope_for_folder(outside, include_common=False) is None
    assert pane._apply_folder_choice(root / "Travel", include_common=False) is True
    wait_for_scan(pane)
    assert [file.name for file in pane._filtered] == ["t1.jpg", "t2.jpg"]
    assert pane.scope == ScanScope(
        kind=ScanScopeKind.FOLDER_ONLY, extra_rel_path="Travel"
    )
    assert pane._scope_button.get_label() == "扫描范围：仅所选文件夹"
    assert env.ctx.scopes.get(source, [source]) == pane.scope

    # 恢复为常见目录。
    pane._scope_common_button.emit("clicked")
    wait_for_scan(pane)
    assert [file.name for file in pane._filtered] == ["p.jpg"]
    assert pane.scope.kind is ScanScopeKind.COMMON
    assert pane._scope_button.get_label() == "扫描范围：常见目录"


def test_not_found_prompt_buttons(env, open_pane, tmp_path, monkeypatch):
    root = tmp_path / "card"
    write_file(root, "Backup/2024/photo.jpg")
    pane, _window = open_pane(env.ctx)
    choose_calls: list[bool] = []

    def fake_choose_folder(*, include_common: bool = True) -> None:
        choose_calls.append(include_common)

    monkeypatch.setattr(pane, "_choose_folder", fake_choose_folder)
    source = make_source(root)
    pane.set_source(source, [source])
    wait_for_scan(pane)
    assert pane._filtered == []
    assert pane._message_title.get_label() == "没有找到媒体文件"
    labels = [button.get_label() for button in pane._message_buttons]
    assert labels == ["扫描整个分区", "扫描指定文件夹"]
    assert pane._content_stack.get_visible_child_name() == "message"

    # 空状态里的选文件夹按钮只扫描所选文件夹，不附带常见目录。
    pane._message_buttons[1].emit("clicked")
    process_events(20)
    assert choose_calls == [False]

    pane._message_buttons[0].emit("clicked")
    wait_for_scan(pane)
    assert [file.name for file in pane._filtered] == ["photo.jpg"]
    assert pane.scope.kind is ScanScopeKind.WHOLE

    # 没有设备时显示"请插入存储设备"。
    pane.set_source(None, [])
    process_events(20)
    assert pane.scanning is False
    assert pane._message_title.get_label() == "请插入存储设备"
    assert pane._message_buttons == []
    assert pane._kind_dropdown.get_sensitive() is False
    assert pane._scope_button.get_sensitive() is False

    # 有设备但还没选择时提示"请选择来源设备"；设备全拔掉后回到"请插入存储设备"。
    pane.set_source(None, [source])
    process_events(20)
    assert pane._message_title.get_label() == "请选择来源设备"
    pane.refresh_devices([])
    process_events(20)
    assert pane._message_title.get_label() == "请插入存储设备"
    pane.refresh_devices([source])
    process_events(20)
    assert pane._message_title.get_label() == "请选择来源设备"


def test_lock_and_unlock(env, open_pane, tmp_path):
    root = tmp_path / "card"
    write_file(root, "DCIM/a.jpg")
    write_file(root, "DCIM/b.jpg")
    install_times(
        env,
        root,
        photo={
            "DCIM/a.jpg": "2025:06:01 10:00:00",
            "DCIM/b.jpg": "2025:06:01 11:00:00",
        },
    )
    pane, _window = open_pane(env.ctx)
    source = make_source(root)
    pane.set_source(source, [source])
    wait_for_scan(pane)
    wait_for_bound_rows(pane, ["DCIM/a.jpg", "DCIM/b.jpg"])
    pane._handle_file_click("DCIM/a.jpg")
    header_check = pane._bound_headers[date(2025, 6, 1)].check
    assert header_check.get_sensitive() is True
    scan_count = len(env.scan_calls)

    pane.set_locked(True)
    for control in (
        pane._kind_dropdown,
        pane._date_button,
        pane._group_switch,
        pane._sort_dropdown,
        pane._rescan_button,
        pane._scope_button,
    ):
        assert control.get_sensitive() is False
    assert header_check.get_sensitive() is False
    pane._handle_file_click("DCIM/b.jpg")
    assert pane._selected == {"DCIM/a.jpg"}
    assert (
        pane._on_key_pressed(None, Gdk.KEY_a, 0, Gdk.ModifierType.CONTROL_MASK)
        is False
    )
    assert pane._selected == {"DCIM/a.jpg"}
    pane.rescan(force=True)
    pane._set_scope_whole()
    process_events(30)
    assert len(env.scan_calls) == scan_count
    assert pane.scope.kind is ScanScopeKind.COMMON
    header_check.set_active(False)
    process_events(20)
    assert pane._selected == {"DCIM/a.jpg"}

    pane.set_locked(False)
    for control in (
        pane._kind_dropdown,
        pane._date_button,
        pane._group_switch,
        pane._rescan_button,
        pane._scope_button,
    ):
        assert control.get_sensitive() is True
    assert header_check.get_sensitive() is True
    # 分组仍然开启，所以排序控件仍然禁用。
    assert pane._sort_dropdown.get_sensitive() is False
    pane._handle_file_click("DCIM/b.jpg")
    assert pane._selected == {"DCIM/b.jpg"}
    assert (
        pane._on_key_pressed(None, Gdk.KEY_a, 0, Gdk.ModifierType.CONTROL_MASK)
        is True
    )
    assert pane._selected == {"DCIM/a.jpg", "DCIM/b.jpg"}

    pane._group_switch.set_active(False)
    process_events(20)
    assert pane._sort_dropdown.get_sensitive() is True


def test_refresh_dates_recomputes_without_rescan(env, open_pane, tmp_path):
    root = tmp_path / "card"
    write_file(root, "DCIM/late.jpg")
    install_times(env, root, photo={"DCIM/late.jpg": "2025:06:30 23:30:00"})
    pane, _window = open_pane(env.ctx)
    source = make_source(root)
    pane.set_source(source, [source])
    wait_for_scan(pane)
    pane._handle_file_click("DCIM/late.jpg")
    capture = pane._captures["DCIM/late.jpg"]
    assert capture.value is not None
    assert capture.value.strftime("%Y-%m-%d %H:%M:%S") == "2025-06-30 23:30:00"
    assert header_titles(pane) == ["2025-06-30"]
    assert [file.rel_path for file in pane._filtered] == ["DCIM/late.jpg"]

    # 先启用一个当前会把文件筛掉的日期范围。
    pane._apply_date_bounds(date(2025, 7, 1), date(2025, 7, 1))
    process_events(20)
    assert pane._filtered == []
    assert pane._content_stack.get_visible_child_name() == "message"

    scan_count = len(env.scan_calls)
    env.runtime.set_time_offset(TimeOffsetSetting(enabled=True, hours=1.0))
    pane.refresh_dates()
    process_events(30)
    assert len(env.scan_calls) == scan_count
    capture = pane._captures["DCIM/late.jpg"]
    assert capture.value is not None
    assert capture.value.strftime("%Y-%m-%d %H:%M:%S") == "2025-07-01 00:30:00"
    assert capture.offset_applied is True
    # 日期偏移后，7 月 1 日的筛选重新命中。
    assert [file.rel_path for file in pane._filtered] == ["DCIM/late.jpg"]
    assert pane._selected == {"DCIM/late.jpg"}
    assert pane._content_stack.get_visible_child_name() == "list"
    assert header_titles(pane) == ["2025-07-01"]


def test_cancel_scan(env, open_pane, tmp_path):
    root = tmp_path / "card"
    write_file(root, "DCIM/a.jpg")
    write_file(root, "DCIM/b.jpg")
    entered = threading.Event()
    release = threading.Event()
    reader = FakeReader(
        photo_times={
            root / "DCIM/a.jpg": exif_raw("2025:06:01 10:00:00"),
            root / "DCIM/b.jpg": exif_raw("2025:06:01 11:00:00"),
        },
        block_event=release,
        entered_event=entered,
    )
    env.install_reader(reader)
    pane, _window = open_pane(env.ctx)
    source = make_source(root)
    pane.set_source(source, [source])
    pump_until(entered.is_set, timeout=3.0, message="扫描线程没有开始读取时间")
    assert pane.scanning is True
    assert pane._progress_box.get_visible() is True

    pane._cancel_button.emit("clicked")
    assert pane.scanning is True
    assert pane._cancel_button.get_sensitive() is False
    assert pane._progress_label.get_text() == "正在取消扫描…"
    release.set()
    pump_until(lambda: not pane.scanning, timeout=5.0, message="取消后扫描没有结束")
    process_events(50)
    assert pane._result is None
    assert pane._progress_box.get_visible() is False
    assert pane._message_title.get_label() == "已取消扫描"
    assert [button.get_label() for button in pane._message_buttons] == ["重新扫描"]


def test_thumbnail_reuse_and_refresh_settings(env, open_pane, tmp_path):
    root = tmp_path / "card"
    path_a = write_file(root, "Pictures/a.jpg")
    path_b = write_file(root, "Pictures/b.jpg")
    install_times(
        env,
        root,
        photo={
            "Pictures/a.jpg": "2025:06:01 10:00:00",
            "Pictures/b.jpg": "2025:06:02 10:00:00",
        },
    )
    pane, _window = open_pane(env.ctx)
    source = make_source(root)
    pane.set_source(source, [source])
    wait_for_scan(pane)
    wait_for_bound_rows(pane, ["Pictures/a.jpg", "Pictures/b.jpg"])
    pump_until(
        lambda: env.thumbs.count_for(path_a) > 0 and env.thumbs.count_for(path_b) > 0,
        timeout=3.0,
        message="没有请求缩略图",
    )
    callback_a = env.thumbs.callback_for(path_a)
    row_a = pane._bound_file_rows["Pictures/a.jpg"]
    row_b = pane._bound_file_rows["Pictures/b.jpg"]
    assert row_a.stack.get_visible_child_name() == "icon"
    assert row_b.stack.get_visible_child_name() == "icon"

    # 筛选掉 a，只留下 b；a 的回调迟到时不能画到 b 的行上。
    pane._apply_date_bounds(date(2025, 6, 2), date(2025, 6, 2))
    pump_until(
        lambda: "Pictures/a.jpg" not in pane._bound_file_rows
        and "Pictures/b.jpg" in pane._bound_file_rows,
        timeout=3.0,
        message="列表没有复用行",
    )
    new_row_b = pane._bound_file_rows["Pictures/b.jpg"]
    callback_a(make_png())
    process_events(50)
    assert new_row_b.stack.get_visible_child_name() == "icon"
    assert new_row_b.picture.get_paintable() is None

    # b 自己的回调仍然生效。
    pump_until(
        lambda: env.thumbs.count_for(path_b) >= 2,
        timeout=3.0,
        message="筛选后没有重新请求 b 的缩略图",
    )
    env.thumbs.callback_for(path_b)(make_png())
    process_events(50)
    assert new_row_b.stack.get_visible_child_name() == "picture"
    assert new_row_b.picture.get_paintable() is not None

    # 关闭"显示文件缩略图"后刷新：不请求缩略图，显示类型图标。
    before = len(env.thumbs.requests)
    env.settings.set("show_thumbnails", False)
    pane.refresh_settings()
    pump_until(
        lambda: pane._bound_file_rows.get("Pictures/b.jpg") is not new_row_b,
        timeout=3.0,
        message="关闭缩略图后没有重建行",
    )
    process_events(50)
    assert len(env.thumbs.requests) == before
    latest_b = pane._bound_file_rows["Pictures/b.jpg"]
    assert latest_b.stack.get_visible_child_name() == "icon"

    # 再打开：重新请求。
    env.settings.set("show_thumbnails", True)
    pane.refresh_settings()
    pump_until(
        lambda: pane._bound_file_rows.get("Pictures/b.jpg") is not latest_b,
        timeout=3.0,
        message="重新打开缩略图后没有重建行",
    )
    pump_until(
        lambda: env.thumbs.count_for(path_b) > 0,
        timeout=3.0,
        message="重新打开后没有请求缩略图",
    )
    assert len(env.thumbs.requests) > before
