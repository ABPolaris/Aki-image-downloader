"""导入任务的线程调度（4.7）。

主窗口只和它打交道：start() 发起导入，cancel() 取消，通过信号得知开始、进度和结束。
它负责在工作线程里跑 core.importer.ImportJob，把事件转回主线程，并保证同一时间最多一个导入任务。
导入窗口（ui/import_window.py）也只订阅这里的信号。
"""

from __future__ import annotations

import logging
import secrets
import threading
import time

from gi.repository import GLib, GObject, Gtk

from ..core import importer
from ..core.cancel import CancelToken
from ..core.models import (
    ImportCounts,
    ImportFinished,
    ImportProgress,
    ImportRequest,
    ImportSummary,
)

logger = logging.getLogger(__name__)


def _internal_error_summary(request: ImportRequest, error: BaseException) -> ImportSummary:
    """工作线程抛出异常时用的汇总：界面据此解锁并说明是内部错误（4.7）。"""
    batch_id = f"{time.strftime('%Y%m%d%H%M%S')}-{secrets.token_hex(2)}"
    return ImportSummary(
        batch_id=batch_id,
        source=request.source,
        target_root=request.target_root,
        counts=ImportCounts(),
        aborted=True,
        aborted_reason=f"内部错误：{type(error).__name__}: {error}",
    )


class ImportController(GObject.Object):
    __gsignals__ = {
        # 导入开始：界面从此刻起锁定（3.1）
        "started": (GObject.SignalFlags.RUN_FIRST, None, ()),
        # 参数是 core.models.ImportProgress
        "progress": (GObject.SignalFlags.RUN_FIRST, None, (object,)),
        # 参数是 core.models.ImportSummary：导入结束（完成、取消或出错），界面解锁
        "finished": (GObject.SignalFlags.RUN_FIRST, None, (object,)),
    }

    def __init__(self) -> None:
        super().__init__()
        self._running = False
        self._cancel_token: CancelToken | None = None
        self._run_id = 0
        self._last_request: ImportRequest | None = None
        self._last_summary: ImportSummary | None = None
        self._window = None  # 最近一次导入窗口；由 start() 创建

    @property
    def running(self) -> bool:
        """是否有导入任务在跑。"""
        return self._running

    def start(self, request: ImportRequest, parent: Gtk.Window | None = None) -> bool:
        """发起导入。已有任务在跑时返回 False。

        成功时发 started 信号，并显示导入窗口（以 parent 为父窗口）。
        任务在工作线程里跑；progress 和 finished 信号都在 GTK 主线程发出。
        """
        if self._running:
            return False
        self._running = True
        self._last_request = request
        self._run_id += 1
        run_id = self._run_id
        token = CancelToken()
        self._cancel_token = token

        # 先发 started，让主窗口从这一刻起锁定（3.1）。导入窗口创建后自己读 running。
        self.emit("started")

        try:
            from .import_window import ImportWindow

            window = ImportWindow(parent, self)
            self._window = window
            window.connect("destroy", self._on_window_destroyed)
            window.present()
        except Exception:
            # 窗口创建失败也不能让任务和界面停在"进行中"。
            logger.exception("创建导入窗口失败")

        thread = threading.Thread(
            target=self._run_job,
            args=(run_id, request, token),
            name="aki-import",
            daemon=True,
        )
        thread.start()
        return True

    def cancel(self) -> None:
        """请求取消当前导入。"""
        token = self._cancel_token
        if self._running and token is not None:
            token.cancel()

    def last_summary(self) -> ImportSummary | None:
        """最近一次导入的汇总。"""
        return self._last_summary

    def last_request(self) -> ImportRequest | None:
        """最近一次导入的请求。"重试失败项"用它保留原来的目标、子文件夹和开关设置，
        只把 files 换成 summary.retry_files。"""
        return self._last_request

    # ------------------------------------------------------------ 工作线程

    def _run_job(self, run_id: int, request: ImportRequest, token: CancelToken) -> None:
        """在工作线程里执行 ImportJob，把事件用 GLib.idle_add 送主线程。"""
        finished_seen = threading.Event()

        def on_event(event: object) -> None:
            if isinstance(event, ImportProgress):
                GLib.idle_add(self._deliver_progress, run_id, event)
            elif isinstance(event, ImportFinished):
                finished_seen.set()
                GLib.idle_add(self._deliver_finished, run_id, event.summary)

        summary: ImportSummary | None = None
        try:
            job = importer.ImportJob(request, on_event=on_event)
            summary = job.run(token)
        except Exception as error:
            logger.exception("导入任务出错")
            if not finished_seen.is_set():
                finished_seen.set()
                GLib.idle_add(
                    self._deliver_finished,
                    run_id,
                    _internal_error_summary(request, error),
                )
            return

        # 正常的 ImportJob 会发 ImportFinished；这里兜住不发事件、直接返回汇总的实现，
        # 保证无论正常返回还是抛异常界面都会收到 finished。
        if not finished_seen.is_set():
            if summary is None:
                summary = _internal_error_summary(
                    request, RuntimeError("导入任务没有返回汇总")
                )
            finished_seen.set()
            GLib.idle_add(self._deliver_finished, run_id, summary)

    # ------------------------------------------------------------ 主线程

    def _deliver_progress(self, run_id: int, progress: ImportProgress) -> bool:
        if not self._running or run_id != self._run_id:
            return False
        self.emit("progress", progress)
        return False

    def _deliver_finished(self, run_id: int, summary: ImportSummary) -> bool:
        if not self._running or run_id != self._run_id:
            return False
        self._last_summary = summary
        self._running = False
        self._cancel_token = None
        self.emit("finished", summary)
        return False

    def _on_window_destroyed(self, window: object) -> None:
        if self._window is window:
            self._window = None


__all__ = ["ImportController", "ImportProgress", "ImportRequest", "ImportSummary"]
