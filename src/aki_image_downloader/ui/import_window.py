"""导入进度与汇总窗口（4.7）。

进度：总进度、当前文件及其子状态（复制中 / 校验中）、速度、预计剩余时间、已存在和冲突的计数。
汇总：成功、已存在跳过、冲突改名、附属文件跳过、失败（含文件和原因）；
有报告时提供"查看报告"按钮，没有时不显示；并提供"重试失败项"按钮。
"已中止、待清理"时说明残留临时文件会在目标盘重新接入后清理。
订阅 ImportController 的信号，不直接接触 ImportJob。
"""

from __future__ import annotations

import logging
from dataclasses import replace
from pathlib import Path

import gi

gi.require_version("Adw", "1")
gi.require_version("Gtk", "4.0")
from gi.repository import Adw, Gio, Gtk  # noqa: E402

from ..core.humanize import format_size
from ..core.models import (
    ImportPhase,
    ImportProgress,
    ImportSummary,
)
from .import_controller import ImportController

logger = logging.getLogger(__name__)

_PHASE_TEXT = {
    ImportPhase.SNAPSHOT: "正在生成输入快照…",
    ImportPhase.CONFLICT: "正在检查冲突…",
    ImportPhase.PRECHECK: "正在预检空间…",
    ImportPhase.COPY: "正在复制…",
    ImportPhase.FINISHED: "正在收尾…",
    ImportPhase.ABORTED: "正在中止…",
}


def _open_with_default_app(path: Path) -> None:
    """用系统默认程序打开文件（"查看报告"）。"""
    try:
        Gio.AppInfo.launch_default_for_uri(path.resolve().as_uri(), None)
    except Exception:
        logger.warning("用默认程序打开文件失败：%s", path, exc_info=True)


def _percent(done: int, total: int) -> int:
    if total <= 0:
        return 0
    return max(0, min(100, int(done * 100 / total)))


def _format_eta(seconds: float) -> str:
    """预计剩余时间：不足 1 秒、X 秒、X 分 Y 秒、X 小时 Y 分。"""
    total = max(0, int(round(seconds)))
    if total < 1:
        return "不足 1 秒"
    if total < 60:
        return f"{total} 秒"
    minutes, secs = divmod(total, 60)
    if minutes < 60:
        return f"{minutes} 分 {secs} 秒" if secs else f"{minutes} 分"
    hours, minutes = divmod(minutes, 60)
    return f"{hours} 小时 {minutes} 分"


class ImportWindow(Adw.Window):
    def __init__(self, parent: Gtk.Window | None, controller: ImportController) -> None:
        super().__init__(transient_for=parent)
        self._controller = controller
        self._finalized = False
        self._close_after_finish = False
        self._close_dialog: Adw.AlertDialog | None = None
        self._summary: ImportSummary | None = None
        # 本窗口这一批导入的请求，用于"重试失败项"；避免之后又发起别的导入时被覆盖。
        self._request = controller.last_request()

        self.set_title("导入")
        self.set_default_size(640, 560)

        self._build_ui()
        self.connect("close-request", self._on_close_request)
        self.connect("destroy", self._on_destroy)

        self._started_id = controller.connect("started", self._on_started)
        self._progress_id = controller.connect("progress", self._on_progress)
        self._finished_id = controller.connect("finished", self._on_finished)

        summary = controller.last_summary()
        if not controller.running and summary is not None:
            self._show_summary(summary)
        else:
            self._show_progress()

    # ------------------------------------------------------------ 界面搭建

    def _build_ui(self) -> None:
        toolbar = Adw.ToolbarView()
        header = Adw.HeaderBar()
        header.set_title_widget(Gtk.Label(label="导入"))
        toolbar.add_top_bar(header)

        self._stack = Gtk.Stack()
        self._stack.set_transition_type(Gtk.StackTransitionType.CROSSFADE)
        self._stack.add_named(self._build_progress_page(), "progress")
        self._stack.add_named(self._build_summary_page(), "summary")
        self._stack.set_visible_child_name("progress")
        toolbar.set_content(self._stack)
        self.set_content(toolbar)

    def _build_progress_page(self) -> Gtk.Widget:
        box = Gtk.Box(orientation=Gtk.Orientation.VERTICAL, spacing=14)
        box.set_margin_top(24)
        box.set_margin_bottom(24)
        box.set_margin_start(24)
        box.set_margin_end(24)

        self._phase_label = Gtk.Label(xalign=0)
        self._phase_label.add_css_class("title-4")
        self._phase_label.set_wrap(True)
        box.append(self._phase_label)

        self._files_label = Gtk.Label(xalign=0)
        self._files_bar = Gtk.ProgressBar()
        self._files_bar.set_hexpand(True)
        box.append(self._files_label)
        box.append(self._files_bar)

        self._bytes_label = Gtk.Label(xalign=0)
        self._bytes_bar = Gtk.ProgressBar()
        self._bytes_bar.set_hexpand(True)
        box.append(self._bytes_label)
        box.append(self._bytes_bar)

        self._current_label = Gtk.Label(xalign=0)
        self._current_label.set_wrap(True)
        box.append(self._current_label)

        speed_row = Gtk.Box(orientation=Gtk.Orientation.HORIZONTAL, spacing=24)
        self._speed_label = Gtk.Label(xalign=0)
        self._speed_label.set_hexpand(True)
        self._eta_label = Gtk.Label(xalign=1)
        self._eta_label.set_hexpand(True)
        speed_row.append(self._speed_label)
        speed_row.append(self._eta_label)
        box.append(speed_row)

        self._counts_label = Gtk.Label(xalign=0)
        box.append(self._counts_label)

        self._cancel_button = Gtk.Button(label="取消导入")
        self._cancel_button.set_halign(Gtk.Align.CENTER)
        self._cancel_button.add_css_class("pill")
        self._cancel_button.connect("clicked", self._on_cancel_clicked)
        box.append(self._cancel_button)

        clamp = Adw.Clamp()
        clamp.set_maximum_size(620)
        clamp.set_child(box)

        scroller = Gtk.ScrolledWindow()
        scroller.set_policy(Gtk.PolicyType.NEVER, Gtk.PolicyType.AUTOMATIC)
        scroller.set_child(clamp)
        scroller.set_vexpand(True)
        return scroller

    def _build_summary_page(self) -> Gtk.Widget:
        box = Gtk.Box(orientation=Gtk.Orientation.VERTICAL, spacing=10)
        box.set_margin_top(24)
        box.set_margin_bottom(24)
        box.set_margin_start(24)
        box.set_margin_end(24)

        self._summary_title = Gtk.Label(xalign=0)
        self._summary_title.add_css_class("title-1")
        self._summary_title.set_wrap(True)
        box.append(self._summary_title)

        self._summary_message = Gtk.Label(xalign=0)
        self._summary_message.set_wrap(True)
        box.append(self._summary_message)

        self._counts_box = Gtk.Box(orientation=Gtk.Orientation.VERTICAL, spacing=4)
        self._copied_label = Gtk.Label(xalign=0)
        self._copied_label.set_wrap(True)
        self._renamed_label = Gtk.Label(xalign=0)
        self._exists_label = Gtk.Label(xalign=0)
        self._exists_label.set_wrap(True)
        self._sidecar_label = Gtk.Label(xalign=0)
        self._failed_label = Gtk.Label(xalign=0)
        self._unfinished_label = Gtk.Label(xalign=0)
        for label in (
            self._copied_label,
            self._renamed_label,
            self._exists_label,
            self._sidecar_label,
            self._failed_label,
            self._unfinished_label,
        ):
            self._counts_box.append(label)
        box.append(self._counts_box)

        self._failures_heading = Gtk.Label(xalign=0)
        self._failures_heading.set_label("失败详情：")
        self._failures_heading.add_css_class("heading")
        self._failures_box = Gtk.Box(orientation=Gtk.Orientation.VERTICAL, spacing=2)
        box.append(self._failures_heading)
        box.append(self._failures_box)

        buttons = Gtk.Box(orientation=Gtk.Orientation.HORIZONTAL, spacing=12)
        buttons.set_halign(Gtk.Align.END)
        buttons.set_margin_top(12)
        self.report_button = Gtk.Button(label="查看报告")
        self.report_button.connect("clicked", self._on_report_clicked)
        self.retry_button = Gtk.Button(label="重试失败项")
        self.retry_button.add_css_class("suggested-action")
        self.retry_button.connect("clicked", self._on_retry_clicked)
        buttons.append(self.report_button)
        buttons.append(self.retry_button)
        box.append(buttons)

        clamp = Adw.Clamp()
        clamp.set_maximum_size(620)
        clamp.set_child(box)

        scroller = Gtk.ScrolledWindow()
        scroller.set_policy(Gtk.PolicyType.NEVER, Gtk.PolicyType.AUTOMATIC)
        scroller.set_child(clamp)
        scroller.set_vexpand(True)
        return scroller

    # ------------------------------------------------------------ 进度

    def _show_progress(self) -> None:
        self._finalized = False
        self._stack.set_visible_child_name("progress")
        self._cancel_button.set_label("取消导入")
        self._cancel_button.set_sensitive(True)
        self._phase_label.set_label("正在准备导入…")
        self._files_bar.set_fraction(0.0)
        self._bytes_bar.set_fraction(0.0)
        self._files_label.set_label("文件：0 / 0（0%）")
        self._bytes_label.set_label("字节：0 KB / 0 KB（0%）")
        self._current_label.set_label("当前文件：—")
        self._speed_label.set_label("速度：—")
        self._eta_label.set_label("预计剩余时间：—")
        self._counts_label.set_label("已存在：0　冲突：0")

    def _on_progress(self, _controller: ImportController, progress: object) -> None:
        if self._finalized or not isinstance(progress, ImportProgress):
            return
        self._apply_progress(progress)

    def _apply_progress(self, progress: ImportProgress) -> None:
        self._phase_label.set_label(_PHASE_TEXT.get(progress.phase, "正在导入…"))

        files_percent = _percent(progress.files_done, progress.files_total)
        self._files_label.set_label(
            f"文件：{progress.files_done} / {progress.files_total}（{files_percent}%）"
        )
        self._files_bar.set_fraction(
            min(1.0, max(0.0, progress.files_done / progress.files_total))
            if progress.files_total > 0
            else 0.0
        )

        bytes_percent = _percent(progress.bytes_done, progress.bytes_total)
        self._bytes_label.set_label(
            f"字节：{format_size(progress.bytes_done)} / "
            f"{format_size(progress.bytes_total)}（{bytes_percent}%）"
        )
        self._bytes_bar.set_fraction(
            min(1.0, max(0.0, progress.bytes_done / progress.bytes_total))
            if progress.bytes_total > 0
            else 0.0
        )

        name = progress.current_name
        state = progress.current_state
        if name:
            current = f"当前文件：{name}"
            if state:
                current = f"{current} · {state}"
        elif state:
            current = f"当前状态：{state}"
        else:
            current = "当前文件：—"
        self._current_label.set_label(current)

        if progress.speed_bps is None:
            self._speed_label.set_label("速度：—")
        else:
            self._speed_label.set_label(f"速度：{format_size(int(progress.speed_bps))}/s")
        if progress.eta_seconds is None:
            self._eta_label.set_label("预计剩余时间：—")
        else:
            self._eta_label.set_label(
                f"预计剩余时间：{_format_eta(progress.eta_seconds)}"
            )
        self._counts_label.set_label(
            f"已存在：{progress.exists}　冲突：{progress.conflicts}"
        )

    def _on_cancel_clicked(self, _button: Gtk.Button) -> None:
        self._controller.cancel()
        self._cancel_button.set_label("正在取消…")
        self._cancel_button.set_sensitive(False)

    # ------------------------------------------------------------ 汇总

    def _on_finished(self, _controller: ImportController, summary: object) -> None:
        if self._finalized or not isinstance(summary, ImportSummary):
            return
        self._request = self._controller.last_request()
        if self._close_dialog is not None:
            dialog = self._close_dialog
            self._close_dialog = None
            dialog.close()
        self._show_summary(summary)
        if self._close_after_finish:
            self.close()

    def _show_summary(self, summary: ImportSummary) -> None:
        self._summary = summary
        self._finalized = True
        self._stack.set_visible_child_name("summary")

        title, message = self._summary_text(summary)
        self._summary_title.set_label(title)
        self._summary_message.set_label(message)
        self._summary_message.set_visible(bool(message))

        counts = summary.counts
        self._copied_label.set_label(
            f"成功复制：{counts.copied + counts.sidecar_copied} 个文件"
            f"（主文件 {counts.copied} 个、附属文件 {counts.sidecar_copied} 个，"
            f"共 {format_size(counts.bytes_copied)}）"
        )
        self._renamed_label.set_label(f"冲突改名：{counts.renamed} 个")
        self._exists_label.set_label(
            f"已存在跳过：{counts.exists + counts.exists_size_only} 个"
            f"（其中仅大小相同：{counts.exists_size_only} 个）"
        )
        self._sidecar_label.set_label(f"附属文件跳过：{counts.sidecar_skipped} 个")
        self._failed_label.set_label(f"失败：{counts.failed} 个")
        self._unfinished_label.set_visible(
            bool(summary.aborted and counts.unfinished > 0)
        )
        self._unfinished_label.set_label(f"未完成 {counts.unfinished} 个")

        while self._failures_box.get_first_child() is not None:
            self._failures_box.remove(self._failures_box.get_first_child())
        self._failures_heading.set_visible(bool(summary.failures))
        for failure in summary.failures:
            prefix = "（附属文件）" if failure.is_sidecar else ""
            label = Gtk.Label(label=f"{failure.name}{prefix}：{failure.reason}")
            label.set_xalign(0)
            label.set_wrap(True)
            label.set_selectable(True)
            self._failures_box.append(label)

        self.report_button.set_visible(summary.report_path is not None)
        self.retry_button.set_sensitive(bool(summary.retry_files))

    def _summary_text(self, summary: ImportSummary) -> tuple[str, str]:
        if summary.refused:
            message = summary.refused_reason or "导入开始前被拒绝，没有复制任何文件。"
            if summary.needed_bytes or summary.free_bytes:
                message = (
                    f"{message}\n需要空间 {format_size(summary.needed_bytes)}，"
                    f"目标剩余 {format_size(summary.free_bytes)}。"
                )
            return "无法开始导入", message
        if summary.aborted:
            if summary.pending_cleanup:
                title = "已中止、待清理"
                message = (
                    "目标盘暂时无法访问，残留的临时文件会在目标盘重新接入后清理。"
                    "已完成的文件已保留。"
                )
            elif summary.cancelled:
                title = "导入已取消"
                message = "已完成的文件已保留。"
            else:
                title = "导入已中止"
                message = "已完成的文件已保留。"
            if summary.aborted_reason:
                message = f"{message}\n原因：{summary.aborted_reason}"
            return title, message
        return "导入完成", ""

    def _on_report_clicked(self, _button: Gtk.Button) -> None:
        if self._summary is not None and self._summary.report_path is not None:
            _open_with_default_app(self._summary.report_path)

    def _on_retry_clicked(self, _button: Gtk.Button) -> None:
        summary = self._summary
        request = self._request or self._controller.last_request()
        if summary is None or request is None or not summary.retry_files:
            return
        new_request = replace(request, files=summary.retry_files)
        if self._controller.start(new_request, parent=self):
            self.close()
        else:
            dialog = Adw.AlertDialog(
                heading="已有导入任务",
                body="当前已有导入任务在运行，请在它结束后再重试失败项。",
            )
            dialog.add_response("ok", "知道了")
            dialog.set_close_response("ok")
            dialog.present(self)

    # ------------------------------------------------------------ 关闭与清理

    def _on_close_request(self, *_args: object) -> bool:
        if self._finalized or not self._controller.running:
            self._disconnect_controller()
            return False
        if self._close_dialog is not None:
            return True
        dialog = Adw.AlertDialog(
            heading="导入进行中",
            body="关闭窗口将取消当前导入，已完成的文件会保留。",
        )
        dialog.add_response("continue", "继续导入")
        dialog.add_response("cancel", "取消导入并关闭")
        dialog.set_response_appearance("cancel", Adw.ResponseAppearance.DESTRUCTIVE)
        dialog.set_close_response("continue")
        dialog.set_default_response("continue")
        dialog.connect("response", self._on_close_dialog_response)
        self._close_dialog = dialog
        dialog.present(self)
        return True

    def _on_close_dialog_response(
        self, _dialog: Adw.AlertDialog, response: str
    ) -> None:
        self._close_dialog = None
        if response == "cancel":
            self._close_after_finish = True
            self._controller.cancel()
            self._cancel_button.set_label("正在取消…")
            self._cancel_button.set_sensitive(False)

    def _on_started(self, _controller: ImportController) -> None:
        # 已经显示汇总的旧窗口不跟随下一次导入（新导入有自己的窗口）。
        if self._finalized:
            return
        self._request = self._controller.last_request()
        self._show_progress()

    def _on_destroy(self, *_args: object) -> None:
        self._disconnect_controller()

    def _disconnect_controller(self) -> None:
        for attribute in ("_started_id", "_progress_id", "_finished_id"):
            signal_id = getattr(self, attribute, 0)
            if signal_id:
                self._controller.disconnect(signal_id)
                setattr(self, attribute, 0)


__all__ = ["ImportWindow"]
