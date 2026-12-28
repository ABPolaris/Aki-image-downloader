"""导入流水线（4.7）：输入快照 → 检查冲突 → 执行计划 → 空间预检 → 复制 → 校验 → 汇总。

ImportJob.run() 是同步的，由调用方（ui/import_controller.py）放到工作线程里跑；
进度通过 on_event 回调送出。导入全程按输入快照和执行计划执行。
"""

from __future__ import annotations

from collections.abc import Callable
from pathlib import Path
from typing import TYPE_CHECKING

from .cancel import CancelToken
from .models import ImportEvent, ImportRequest, ImportSummary, InputSnapshot, PlanEntry

if TYPE_CHECKING:
    from ..metadata import TimeReader


def make_batch_id(target_root: Path) -> str:
    """批次号（术语"一批导入"）：开始时刻 YYYYMMDDHHMMSS 加 4 位随机字符，如 20261228001230-a3f9。

    生成时检查是否与已有的报告或临时文件重名，重名则重取。
    """
    raise NotImplementedError


class ImportJob:
    """一次导入任务。

    run() 里要做的事（详见 4.7）：
    0. 开始前校验目标：target.check_target(target_root, target_volume, source) 不是 OK 就拒绝，
       summary.refused=True、refused_reason 写明原因，不创建任何目录。
    1. 输入快照：按拍摄时间、文件名排序（未知日期排在最后），记下文件清单、每个文件解析后的目标路径、附属文件的归属，
       以及当时的时间偏移、附属文件开关和哈希校验开关。
    2. 导入开始前清理残留（inflight.cleanup_residues）。
    3. 打开 TargetRoot，校验目标卷。
    4. 冲突检测（naming.build_plan），得到执行计划；开启哈希校验时这一步会整读源盘和目标盘。
    5. 空间预检：目标可写；剩余空间 ≥ 实际要复制的总大小（扣除已存在，含附属文件）并留 2% 余量。
       不满足时拒绝开始（refused=True，needed_bytes / free_bytes 填实测值），不创建任何目录。
    6. 复制：先写 inflight 记录，再逐个文件复制为临时文件（流式、固定缓冲区），写完设置 mtime 并 fsync，
       校验（默认比大小；开启哈希校验时源文件边读边算、临时文件写完后重读一遍，两者一致才落盘），
       再用不覆盖的原子操作改成正式文件名，并对所在目录 fsync。单个文件的读写错误不中断整批。
       每写入一个新的子目录，先把它记进 inflight 记录（重写并 fsync）再创建临时文件。
    7. 汇总：写报告和导入记录，删除 inflight 记录（临时文件都已落盘或删除）。

    源或目标设备中途被拔出、空间不足：中止整批，给出已完成/未完成汇总。
    源设备被拔出（源挂载点不再可访问）或目标写入时空间不足（ENOSPC）要中止整批，不能当成单个文件的错误。
    目标卷不可访问时进入"已中止、待清理"：summary.aborted=True、pending_cleanup=True，
    inflight 记录保留，不让调用方等待做不到的清理。
    取消时抛出的 core.cancel.Cancelled 要在这里消化：返回汇总，aborted=True。
    """

    def __init__(
        self,
        request: ImportRequest,
        *,
        on_event: Callable[[ImportEvent], None] | None = None,
        reader: TimeReader | None = None,
    ) -> None:
        raise NotImplementedError

    @property
    def snapshot(self) -> InputSnapshot | None:
        """run() 生成的输入快照（供排查问题）。"""
        raise NotImplementedError

    @property
    def plan(self) -> tuple[PlanEntry, ...] | None:
        """run() 生成的执行计划（供排查问题）。"""
        raise NotImplementedError

    def run(self, cancel: CancelToken | None = None) -> ImportSummary:
        """执行整条流水线。无论完成、取消还是出错，都发一个 ImportFinished 事件并返回汇总。"""
        raise NotImplementedError
