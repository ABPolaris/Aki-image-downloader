"""导入任务的线程调度（4.7）。

主窗口只和它打交道：start() 发起导入，cancel() 取消，通过信号得知开始、进度和结束。
它负责在工作线程里跑 core.importer.ImportJob，把事件转回主线程，并保证同一时间最多一个导入任务。
导入窗口（ui/import_window.py）也只订阅这里的信号。
"""

from __future__ import annotations

from typing import TYPE_CHECKING

from gi.repository import GObject

from ..core.models import ImportProgress, ImportRequest, ImportSummary

if TYPE_CHECKING:
    from ..app import AppContext


class ImportController(GObject.Object):
    __gsignals__ = {
        # 导入开始：界面从此刻起锁定（3.1）
        "started": (GObject.SignalFlags.RUN_FIRST, None, ()),
        # 参数是 core.models.ImportProgress
        "progress": (GObject.SignalFlags.RUN_FIRST, None, (object,)),
        # 参数是 core.models.ImportSummary：导入结束（完成、取消或出错），界面解锁
        "finished": (GObject.SignalFlags.RUN_FIRST, None, (object,)),
    }

    def __init__(self, ctx: AppContext) -> None:
        super().__init__()
        raise NotImplementedError

    @property
    def running(self) -> bool:
        """是否有导入任务在跑。"""
        raise NotImplementedError

    def start(self, request: ImportRequest) -> bool:
        """发起导入。已有任务在跑时返回 False。成功时发 started 信号并显示导入窗口。"""
        raise NotImplementedError

    def cancel(self) -> None:
        """请求取消当前导入。"""
        raise NotImplementedError

    def last_summary(self) -> ImportSummary | None:
        """最近一次导入的汇总。"""
        raise NotImplementedError

    def last_request(self) -> ImportRequest | None:
        """最近一次导入的请求。"重试失败项"用它保留原来的目标、子文件夹和开关设置，
        只把 files 换成 summary.retry_files。"""
        raise NotImplementedError


__all__ = ["ImportController", "ImportProgress", "ImportRequest", "ImportSummary"]

