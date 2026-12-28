"""导入控制器与导入进度/汇总窗口（3.1、4.7）。"""

from __future__ import annotations

import threading
import time
from dataclasses import replace
from pathlib import Path

import pytest
import gi

gi.require_version("Adw", "1")
gi.require_version("Gtk", "4.0")
from gi.repository import Adw, GLib, Gtk  # noqa: E402

from aki_image_downloader.core import importer
from aki_image_downloader.core.models import (
    DateFormat,
    FailureRecord,
    FileEntry,
    ImportCounts,
    ImportFinished,
    ImportPhase,
    ImportProgress,
    ImportRequest,
    ImportSummary,
    MediaFile,
    MediaKind,
    OffsetScope,
    RawTime,
    SourceDevice,
    SubfolderMode,
    SubfolderSetting,
    TimeOffsetSetting,
    TimeSource,
)
from aki_image_downloader.ui import import_window as import_window_module
from aki_image_downloader.ui.import_controller import ImportController
from aki_image_downloader.ui.import_window import ImportWindow

pytestmark = pytest.mark.gui


@pytest.fixture(scope="module", autouse=True)
def _init_adw() -> None:
    Adw.init()


# ---------------------------------------------------------------- 工具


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


def _media(name: str, size: int = 1024) -> MediaFile:
    return MediaFile(
        path=Path("/mnt/card") / name,
        rel_path=name,
        name=name,
        size=size,
        mtime_ns=1,
        kind=MediaKind.PHOTO,
        raw_time=RawTime(source=TimeSource.EXIF, text="2024:01:02 03:04:05"),
    )


def _sidecar(name: str) -> FileEntry:
    return FileEntry(
        path=Path("/mnt/card") / name,
        rel_path=name,
        name=name,
        size=10,
        mtime_ns=1,
    )


def _request(files, sidecars=(), **overrides) -> ImportRequest:
    values = {
        "source": SourceDevice(
            block_device="/dev/sdb1",
            mount_point=Path("/mnt/card"),
            label="CARD",
            fs_type="exfat",
            uuid="uuid-1",
            total_bytes=64 << 30,
            free_bytes=10 << 30,
        ),
        "files": tuple(files),
        "sidecars": tuple(sidecars),
        "target_root": Path("/tmp/aki-target"),
        "target_volume": None,
        "subfolder": SubfolderSetting(
            mode=SubfolderMode.FIXED,
            fixed_name="旅行",
            date_format=DateFormat.YMD_SLASH,
        ),
        "time_offset": TimeOffsetSetting(
            enabled=True,
            hours=1.5,
            scope=OffsetScope.CUSTOM,
            custom_exts=("jpg", "mp4"),
        ),
        "include_sidecars": True,
        "hash_verify": True,
    }
    values.update(overrides)
    return ImportRequest(**values)


def _summary(request: ImportRequest, **overrides) -> ImportSummary:
    values = {
        "batch_id": "20261228000000-abcd",
        "source": request.source,
        "target_root": request.target_root,
        "counts": ImportCounts(),
    }
    values.update(overrides)
    return ImportSummary(**values)


def _close(window: Gtk.Window | None) -> None:
    if window is None:
        return
    try:
        window.close()
    except Exception:
        pass
    _pump(0.03)


def _start_returning(monkeypatch, request: ImportRequest, summary: ImportSummary):
    """用立刻返回 summary 的假 ImportJob 发起一次导入。"""

    class Job:
        def __init__(self, req, *, on_event=None, reader=None) -> None:
            pass

        def run(self, cancel=None):
            return summary

    monkeypatch.setattr(importer, "ImportJob", Job)
    controller = ImportController()
    assert controller.start(request) is True
    window = controller._window
    assert window is not None
    assert _wait_until(lambda: not controller.running)
    return controller, window


def _box_labels(container: Gtk.Widget) -> list[str]:
    texts: list[str] = []
    child = container.get_first_child()
    while child is not None:
        if isinstance(child, Gtk.Label):
            texts.append(child.get_text())
        else:
            texts.extend(_box_labels(child))
        child = child.get_next_sibling()
    return texts


# ---------------------------------------------------------------- 控制器


def test_controller_signals_order_and_main_thread(monkeypatch) -> None:
    request = _request([_media("IMG_0001.JPG")])
    summary = _summary(request, counts=ImportCounts(copied=1, bytes_copied=1024))
    events: list[tuple] = []
    job_threads: list[int] = []

    class Job:
        def __init__(self, req, *, on_event=None, reader=None) -> None:
            self._on_event = on_event

        def run(self, cancel=None):
            job_threads.append(threading.get_ident())
            self._on_event(
                ImportProgress(
                    phase=ImportPhase.COPY,
                    files_done=1,
                    files_total=1,
                    bytes_done=1024,
                    bytes_total=1024,
                    current_name="IMG_0001.JPG",
                    current_state="复制中",
                )
            )
            self._on_event(ImportFinished(summary))
            return summary

    monkeypatch.setattr(importer, "ImportJob", Job)

    parent = Gtk.Window()
    parent.present()
    _pump(0.03)

    controller = ImportController()
    main_thread = threading.get_ident()
    controller.connect(
        "started", lambda _c: events.append(("started", threading.get_ident()))
    )
    controller.connect(
        "progress",
        lambda _c, progress: events.append(
            ("progress", threading.get_ident(), progress)
        ),
    )
    controller.connect(
        "finished",
        lambda _c, result: events.append(("finished", threading.get_ident(), result)),
    )

    assert controller.last_summary() is None
    assert controller.last_request() is None

    assert controller.start(request, parent) is True
    assert controller.running
    assert controller.last_request() is request
    window = controller._window
    assert isinstance(window, ImportWindow)
    assert window.get_transient_for() is parent
    assert window.get_visible()
    assert events[0] == ("started", main_thread)

    assert _wait_until(lambda: not controller.running)
    assert [entry[0] for entry in events] == ["started", "progress", "finished"]
    assert all(entry[1] == main_thread for entry in events)
    assert job_threads and job_threads[0] != main_thread
    assert isinstance(events[1][2], ImportProgress)
    assert events[1][2].current_state == "复制中"
    assert events[2][2] is summary
    assert controller.last_summary() is summary
    assert controller.last_request() is request

    _close(window)
    _close(parent)


def test_controller_rejects_second_start_while_running(monkeypatch) -> None:
    request1 = _request([_media("IMG_0001.JPG")])
    request2 = _request([_media("IMG_0002.JPG")])
    summary = _summary(request1, counts=ImportCounts(copied=1))
    release = threading.Event()
    instances: list[object] = []
    started: list[str] = []

    class Job:
        def __init__(self, req, *, on_event=None, reader=None) -> None:
            self.request = req
            instances.append(self)

        def run(self, cancel=None):
            release.wait(5.0)
            return summary

    monkeypatch.setattr(importer, "ImportJob", Job)
    controller = ImportController()
    controller.connect("started", lambda _c: started.append("started"))

    assert controller.start(request1) is True
    assert _wait_until(lambda: len(instances) == 1)
    window = controller._window

    assert controller.start(request2) is False
    assert controller.running
    assert started == ["started"]
    assert len(instances) == 1
    assert controller.last_request() is request1
    assert controller._window is window

    release.set()
    assert _wait_until(lambda: not controller.running)
    assert instances[0].request is request1
    assert controller.last_request() is request1
    assert controller.last_summary() is summary
    _close(window)


def test_controller_finishes_when_job_returns_without_event(monkeypatch) -> None:
    request = _request([_media("IMG_0001.JPG")])
    summary = _summary(request, counts=ImportCounts(copied=1))
    finished: list[object] = []

    class SilentJob:
        def __init__(self, req, *, on_event=None, reader=None) -> None:
            pass

        def run(self, cancel=None):
            return summary

    monkeypatch.setattr(importer, "ImportJob", SilentJob)
    controller = ImportController()
    controller.connect("finished", lambda _c, result: finished.append(result))
    assert controller.start(request) is True
    assert _wait_until(lambda: not controller.running)
    # 即使任务没有发 ImportFinished 事件，也要发一次 finished。
    assert finished == [summary]
    assert controller.last_summary() is summary
    _close(controller._window)


@pytest.mark.parametrize("where", ["init", "run"])
def test_controller_finishes_on_exception(monkeypatch, where: str) -> None:
    request = _request([_media("IMG_0001.JPG")])
    finished: list[ImportSummary] = []

    class BrokenJob:
        def __init__(self, req, *, on_event=None, reader=None) -> None:
            if where == "init":
                raise RuntimeError("初始化失败")
            self._on_event = on_event

        def run(self, cancel=None):
            raise RuntimeError("运行失败")

    monkeypatch.setattr(importer, "ImportJob", BrokenJob)
    controller = ImportController()
    controller.connect("finished", lambda _c, result: finished.append(result))
    assert controller.start(request) is True
    assert _wait_until(lambda: not controller.running)

    assert len(finished) == 1
    summary = finished[0]
    assert summary.aborted is True
    assert summary.cancelled is False
    assert summary.counts == ImportCounts()
    assert "内部错误" in summary.aborted_reason
    assert ("初始化失败" if where == "init" else "运行失败") in summary.aborted_reason
    assert controller.last_summary() is summary

    window = controller._window
    assert window is not None
    assert window._stack.get_visible_child_name() == "summary"
    assert window._summary_title.get_label() == "导入已中止"
    assert "内部错误" in window._summary_message.get_label()
    _close(window)


def test_controller_cancel_requests_token(monkeypatch) -> None:
    request = _request([_media("IMG_0001.JPG")])
    started = threading.Event()
    tokens: list[object] = []
    finished: list[object] = []

    class Job:
        def __init__(self, req, *, on_event=None, reader=None) -> None:
            self._request = req
            self._on_event = on_event

        def run(self, cancel=None):
            tokens.append(cancel)
            self._on_event(ImportProgress(phase=ImportPhase.COPY))
            started.set()
            deadline = time.monotonic() + 5.0
            while not cancel.cancelled and time.monotonic() < deadline:
                time.sleep(0.005)
            return _summary(
                self._request,
                aborted=True,
                cancelled=True,
                aborted_reason="用户已取消",
            )

    monkeypatch.setattr(importer, "ImportJob", Job)
    controller = ImportController()
    controller.connect("finished", lambda _c, result: finished.append(result))
    assert controller.start(request) is True
    assert started.wait(5.0)
    assert controller.running

    controller.cancel()
    assert _wait_until(lambda: not controller.running)
    assert tokens[0].cancelled is True
    assert len(finished) == 1
    assert finished[0].aborted is True
    assert finished[0].cancelled is True
    assert finished[0].aborted_reason == "用户已取消"
    _close(controller._window)


# ---------------------------------------------------------------- 导入窗口


def test_window_progress_texts(monkeypatch) -> None:
    request = _request([_media("IMG_1234.CR3")])
    final_summary = _summary(
        request, counts=ImportCounts(copied=1, bytes_copied=3 << 20)
    )
    release = threading.Event()
    progress = ImportProgress(
        phase=ImportPhase.COPY,
        files_done=3,
        files_total=10,
        bytes_done=3 << 20,
        bytes_total=12 << 20,
        current_name="IMG_1234.CR3",
        current_state="校验中",
        speed_bps=5 << 20,
        eta_seconds=80,
        exists=2,
        conflicts=1,
    )

    class Job:
        def __init__(self, req, *, on_event=None, reader=None) -> None:
            self._on_event = on_event

        def run(self, cancel=None):
            self._on_event(progress)
            release.wait(5.0)
            return final_summary

    monkeypatch.setattr(importer, "ImportJob", Job)
    controller = ImportController()
    assert controller.start(request) is True
    window = controller._window
    assert window is not None
    assert _wait_until(lambda: window._files_label.get_label() == "文件：3 / 10（30%）")

    assert window._stack.get_visible_child_name() == "progress"
    assert window._phase_label.get_label() == "正在复制…"
    assert window._files_label.get_label() == "文件：3 / 10（30%）"
    assert window._bytes_label.get_label() == "字节：3 MB / 12 MB（25%）"
    assert window._current_label.get_label() == "当前文件：IMG_1234.CR3 · 校验中"
    assert window._speed_label.get_label() == "速度：5 MB/s"
    assert window._eta_label.get_label() == "预计剩余时间：1 分 20 秒"
    assert window._counts_label.get_label() == "已存在：2　冲突：1"
    assert window._files_bar.get_fraction() == pytest.approx(0.3)
    assert window._bytes_bar.get_fraction() == pytest.approx(0.25)
    assert window._cancel_button.get_label() == "取消导入"
    assert window._cancel_button.get_sensitive()

    # 复制中 / 校验中两个子状态都能显示。
    controller.emit(
        "progress",
        replace(
            progress,
            current_name="IMG_0002.JPG",
            current_state="复制中",
            files_done=4,
        ),
    )
    _pump(0.02)
    assert window._current_label.get_label() == "当前文件：IMG_0002.JPG · 复制中"

    release.set()
    assert _wait_until(lambda: not controller.running)
    assert window._stack.get_visible_child_name() == "summary"
    assert window._summary_title.get_label() == "导入完成"
    _close(window)


def test_window_cancel_button_requests_cancel(monkeypatch) -> None:
    request = _request([_media("IMG_0001.JPG")])
    started = threading.Event()
    tokens: list[object] = []

    class Job:
        def __init__(self, req, *, on_event=None, reader=None) -> None:
            self._request = req
            self._on_event = on_event

        def run(self, cancel=None):
            tokens.append(cancel)
            self._on_event(ImportProgress(phase=ImportPhase.COPY))
            started.set()
            deadline = time.monotonic() + 5.0
            while not cancel.cancelled and time.monotonic() < deadline:
                time.sleep(0.005)
            return _summary(
                self._request,
                aborted=True,
                cancelled=True,
                aborted_reason="用户已取消",
            )

    monkeypatch.setattr(importer, "ImportJob", Job)
    controller = ImportController()
    assert controller.start(request) is True
    window = controller._window
    assert window is not None
    assert started.wait(5.0)
    assert _wait_until(lambda: window._cancel_button.get_sensitive())

    window._cancel_button.emit("clicked")
    assert _wait_until(lambda: tokens[0].cancelled)
    assert window._cancel_button.get_label() == "正在取消…"
    assert window._cancel_button.get_sensitive() is False

    assert _wait_until(lambda: not controller.running)
    assert window._summary_title.get_label() == "导入已取消"
    assert window._summary_message.get_label().startswith("已完成的文件已保留。")
    _close(window)


def test_window_summary_counts_failures_and_report(
    monkeypatch, tmp_path: Path
) -> None:
    request = _request(
        [_media("IMG_0001.JPG"), _media("IMG_0002.CR3")],
        sidecars=[_sidecar("IMG_0002.XMP")],
    )
    retry_files = (_media("IMG_0002.CR3"),)
    report_path = tmp_path / "reports" / "20261228000000-abcd.txt"
    failures = (
        FailureRecord(
            source_path="/mnt/card/IMG_0002.CR3",
            name="IMG_0002.CR3",
            reason="目标名被占用",
        ),
        FailureRecord(
            source_path="/mnt/card/IMG_0002.XMP",
            name="IMG_0002.XMP",
            reason="目标名被占用",
            is_sidecar=True,
        ),
    )
    summary = _summary(
        request,
        counts=ImportCounts(
            copied=4,
            renamed=1,
            sidecar_copied=1,
            exists=2,
            exists_size_only=1,
            sidecar_skipped=1,
            failed=2,
            bytes_copied=5 << 20,
        ),
        failures=failures,
        report_path=report_path,
        retry_files=retry_files,
    )
    opened: list[Path] = []
    monkeypatch.setattr(
        import_window_module, "_open_with_default_app", opened.append
    )
    controller, window = _start_returning(monkeypatch, request, summary)

    assert window._stack.get_visible_child_name() == "summary"
    assert window._summary_title.get_label() == "导入完成"
    assert window._summary_message.get_visible() is False
    assert (
        window._copied_label.get_label()
        == "成功复制：5 个文件（主文件 4 个、附属文件 1 个，共 5 MB）"
    )
    assert window._renamed_label.get_label() == "冲突改名：1 个"
    assert (
        window._exists_label.get_label()
        == "已存在跳过：3 个（其中仅大小相同：1 个）"
    )
    assert window._sidecar_label.get_label() == "附属文件跳过：1 个"
    assert window._failed_label.get_label() == "失败：2 个"
    assert window._unfinished_label.get_visible() is False
    assert window._failures_heading.get_visible() is True
    assert _box_labels(window._failures_box) == [
        "IMG_0002.CR3：目标名被占用",
        "IMG_0002.XMP（附属文件）：目标名被占用",
    ]
    assert window.report_button.get_visible() is True
    assert window.retry_button.get_sensitive() is True

    window.report_button.emit("clicked")
    assert opened == [report_path]

    _close(window)
    assert controller.last_summary() is summary


def test_window_report_hidden_and_retry_disabled(monkeypatch) -> None:
    request = _request([_media("IMG_0001.JPG")])
    summary = _summary(
        request,
        counts=ImportCounts(copied=1, bytes_copied=1024),
        report_path=None,
        retry_files=(),
    )
    _controller, window = _start_returning(monkeypatch, request, summary)
    # 全成功、无冲突：不生成报告，也不显示"查看报告"（验收 42）。
    assert window.report_button.get_visible() is False
    assert window.retry_button.get_sensitive() is False
    assert window._summary_title.get_label() == "导入完成"
    _close(window)


def test_window_retry_builds_request_preserving_fields(monkeypatch) -> None:
    request = _request(
        [_media("IMG_0001.JPG"), _media("IMG_0002.CR3")],
        sidecars=[_sidecar("IMG_0002.XMP")],
    )
    retry_files = (_media("IMG_0002.CR3"),)
    summary = _summary(
        request, counts=ImportCounts(failed=1), retry_files=retry_files
    )
    instances: list[object] = []

    class Job:
        def __init__(self, req, *, on_event=None, reader=None) -> None:
            self.request = req
            instances.append(self)

        def run(self, cancel=None):
            if len(instances) == 1:
                return summary
            return _summary(self.request)

    class SpyController(ImportController):
        def __init__(self) -> None:
            super().__init__()
            self.start_calls: list[tuple] = []

        def start(self, request, parent=None):
            self.start_calls.append((request, parent))
            return super().start(request, parent)

    monkeypatch.setattr(importer, "ImportJob", Job)
    controller = SpyController()
    assert controller.start(request) is True
    window = controller._window
    assert window is not None
    assert _wait_until(lambda: not controller.running)
    assert window.retry_button.get_sensitive() is True

    window.retry_button.emit("clicked")
    assert _wait_until(lambda: len(controller.start_calls) == 2)
    assert _wait_until(lambda: not controller.running)

    new_request, parent = controller.start_calls[1]
    assert parent is window
    assert new_request.files == retry_files
    assert new_request.source == request.source
    assert new_request.sidecars == request.sidecars
    assert new_request.target_root == request.target_root
    assert new_request.target_volume == request.target_volume
    assert new_request.subfolder == request.subfolder
    assert new_request.time_offset == request.time_offset
    assert new_request.include_sidecars == request.include_sidecars
    assert new_request.hash_verify == request.hash_verify
    # 只换了 files。
    assert replace(request, files=retry_files) == new_request
    assert instances[1].request == new_request

    new_window = controller._window
    assert new_window is not None and new_window is not window
    assert _wait_until(lambda: not window.get_visible())
    _close(window)
    _close(new_window)


def test_window_retry_keeps_its_own_request_after_another_import(
    monkeypatch,
) -> None:
    request1 = _request([_media("A.JPG")])
    other_source = SourceDevice(
        block_device="/dev/sdc1", mount_point=Path("/mnt/other"), label="OTHER"
    )
    request2 = _request(
        [_media("B.JPG")],
        source=other_source,
        target_root=Path("/tmp/aki-other-target"),
    )
    retry_files = (_media("A_retry.JPG"),)
    summary1 = _summary(
        request1, counts=ImportCounts(failed=1), retry_files=retry_files
    )
    runs: list[ImportRequest] = []

    class Job:
        def __init__(self, req, *, on_event=None, reader=None) -> None:
            self.request = req

        def run(self, cancel=None):
            runs.append(self.request)
            if self.request is request1:
                return summary1
            return _summary(self.request)

    monkeypatch.setattr(importer, "ImportJob", Job)
    controller = ImportController()
    assert controller.start(request1) is True
    window1 = controller._window
    assert window1 is not None
    assert _wait_until(lambda: not controller.running)

    # 第一次导入的汇总窗口还开着时，又发起了一次来源和目标都不同的导入。
    assert controller.start(request2) is True
    window2 = controller._window
    assert _wait_until(lambda: not controller.running)
    assert controller.last_request() is request2

    # 旧汇总窗口的"重试失败项"仍然沿用第一次导入的请求（来源、目标等不能被换成第二次的）。
    window1.retry_button.emit("clicked")
    assert _wait_until(lambda: len(runs) == 3)
    assert _wait_until(lambda: not controller.running)
    retried = runs[2]
    assert retried.files == retry_files
    assert retried.source == request1.source
    assert retried.target_root == request1.target_root
    assert retried.subfolder == request1.subfolder
    assert retried.time_offset == request1.time_offset
    assert retried.include_sidecars == request1.include_sidecars
    assert retried.hash_verify == request1.hash_verify
    assert retried.source != request2.source

    _close(window1)
    _close(window2)
    _close(controller._window)


def test_window_pending_cleanup_message(monkeypatch) -> None:
    request = _request([_media("IMG_0001.JPG")])
    summary = _summary(
        request,
        counts=ImportCounts(copied=2, unfinished=3),
        aborted=True,
        pending_cleanup=True,
        aborted_reason="目标卷不可访问",
    )
    _controller, window = _start_returning(monkeypatch, request, summary)
    assert window._summary_title.get_label() == "已中止、待清理"
    message = window._summary_message.get_label()
    assert "残留的临时文件会在目标盘重新接入后清理" in message
    assert "已完成的文件已保留" in message
    assert "原因：目标卷不可访问" in message
    assert window._unfinished_label.get_visible() is True
    assert window._unfinished_label.get_label() == "未完成 3 个"
    assert window.report_button.get_visible() is False
    _close(window)


def test_window_cancel_and_abort_messages(monkeypatch) -> None:
    request = _request([_media("IMG_0001.JPG")])
    cases = [
        (
            _summary(
                request,
                counts=ImportCounts(unfinished=2),
                aborted=True,
                cancelled=True,
                aborted_reason="用户已取消",
            ),
            "导入已取消",
            "未完成 2 个",
        ),
        (
            _summary(
                request,
                counts=ImportCounts(unfinished=1),
                aborted=True,
                cancelled=False,
                aborted_reason="目标设备已拔出",
            ),
            "导入已中止",
            "未完成 1 个",
        ),
        (
            _summary(
                request,
                counts=ImportCounts(copied=1, unfinished=3),
                aborted=False,
            ),
            "导入完成",
            None,
        ),
    ]
    for summary, expected_title, expected_unfinished in cases:
        _controller, window = _start_returning(monkeypatch, request, summary)
        try:
            assert window._summary_title.get_label() == expected_title
            if summary.aborted:
                message = window._summary_message.get_label()
                assert window._summary_message.get_visible() is True
                assert "已完成的文件已保留" in message
                assert f"原因：{summary.aborted_reason}" in message
            else:
                assert window._summary_message.get_visible() is False
            if expected_unfinished is None:
                assert window._unfinished_label.get_visible() is False
            else:
                assert window._unfinished_label.get_visible() is True
                assert window._unfinished_label.get_label() == expected_unfinished
        finally:
            _close(window)


def test_window_close_requires_confirmation_and_cancels(monkeypatch) -> None:
    request = _request([_media("IMG_0001.JPG")])
    started = threading.Event()
    tokens: list[object] = []

    class Job:
        def __init__(self, req, *, on_event=None, reader=None) -> None:
            self._request = req
            self._on_event = on_event

        def run(self, cancel=None):
            tokens.append(cancel)
            self._on_event(ImportProgress(phase=ImportPhase.COPY))
            started.set()
            deadline = time.monotonic() + 5.0
            while not cancel.cancelled and time.monotonic() < deadline:
                time.sleep(0.005)
            return _summary(
                self._request,
                aborted=cancel.cancelled,
                cancelled=cancel.cancelled,
                aborted_reason="用户已取消" if cancel.cancelled else "",
            )

    monkeypatch.setattr(importer, "ImportJob", Job)
    controller = ImportController()
    assert controller.start(request) is True
    window = controller._window
    assert window is not None
    assert started.wait(5.0)
    assert _wait_until(lambda: window._cancel_button.get_sensitive())

    # 导入进行中关窗口：先拦截并弹出确认，不立刻取消。
    window.close()
    _pump(0.03)
    assert window.get_visible() is True
    assert controller.running is True
    assert tokens[0].cancelled is False
    dialog = window._close_dialog
    assert dialog is not None

    # 尚未确认：不取消导入。
    assert controller.running is True
    assert tokens[0].cancelled is False

    dialog.emit("response", "cancel")
    dialog.close()  # 真实点击后 Adw.AlertDialog 会自行关闭，这里手动模拟
    _pump(0.02)
    assert tokens[0].cancelled is True
    assert window._close_after_finish is True

    # 取消完成后窗口关闭。
    assert _wait_until(lambda: not controller.running)
    assert _wait_until(lambda: not window.get_visible())
    _close(window)
