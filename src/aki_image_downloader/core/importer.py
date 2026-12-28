"""导入流水线（4.7）：输入快照 → 检查冲突 → 执行计划 → 空间预检 → 复制 → 校验 → 汇总。

ImportJob.run() 是同步的，由调用方（ui/import_controller.py）放到工作线程里跑；
进度通过 on_event 回调送出。导入全程按输入快照和执行计划执行。
"""

from __future__ import annotations

import errno
import logging
import os
import stat
import secrets
import time
from collections.abc import Callable
from dataclasses import replace
from datetime import datetime
from pathlib import Path
from typing import TYPE_CHECKING

import xxhash

from . import capture_time, fsops, inflight, naming, paths, reports, sidecars, target
from .cancel import Cancelled, CancelToken
from .models import (
    ConflictRecord,
    FailureRecord,
    ImportCounts,
    ImportEvent,
    ImportFinished,
    ImportPhase,
    ImportProgress,
    ImportRequest,
    ImportSummary,
    InputSnapshot,
    MainItem,
    MediaFile,
    PlanAction,
    PlanEntry,
    SidecarItem,
    SkipRecord,
    SourceDevice,
    TargetStatus,
    VolumeIdentity,
)
from .target import (
    NameOccupiedError,
    TargetDirError,
    TargetError,
    TargetLostError,
    TargetRoot,
)

if TYPE_CHECKING:
    from ..metadata import TimeReader

logger = logging.getLogger(__name__)

# 进度事件的最小间隔（约每秒不超过 20 次）；文件开始/子状态切换/结束与阶段开始不受此限制。
PROGRESS_MIN_INTERVAL = 0.05
_BATCH_ID_ALPHABET = "0123456789abcdefghijklmnopqrstuvwxyz"

# 这些 errno 表示目标卷已经不可访问（与 target 模块的判定保持一致；copy_fd 的读写错误
# 不经过 TargetRoot 包装，所以这里再补一次）。
_TARGET_LOST_ERRNOS = frozenset(
    value
    for value in (
        getattr(errno, "ENODEV", None),
        getattr(errno, "ENXIO", None),
        getattr(errno, "ENOMEDIUM", None),
        getattr(errno, "ESTALE", None),
    )
    if value is not None
)


class _BatchAbort(Exception):
    """中止整批导入的内部信号。"""

    def __init__(self, reason: str, *, pending_cleanup: bool = False) -> None:
        super().__init__(reason)
        self.reason = reason
        self.pending_cleanup = pending_cleanup


def _new_batch_id() -> str:
    stamp = datetime.now().strftime("%Y%m%d%H%M%S")
    suffix = "".join(secrets.choice(_BATCH_ID_ALPHABET) for _ in range(4))
    return f"{stamp}-{suffix}"


def _batch_id_in_use(batch_id: str, target_root: Path) -> bool:
    """批次号是否与已有的报告、残留记录或目标根目录里的临时文件重名。"""
    if os.path.lexists(
        os.path.join(os.fspath(paths.reports_dir()), f"{batch_id}.txt")
    ):
        return True
    if os.path.lexists(
        os.path.join(os.fspath(paths.inflight_dir()), f"{batch_id}.json")
    ):
        return True
    try:
        for record in inflight.read_records():
            if record.batch_id == batch_id:
                return True
    except Exception:
        pass
    # 目标根目录下已有的同批次临时文件（不跟随符号链接）
    try:
        root_stat = os.lstat(target_root)
        if stat.S_ISDIR(root_stat.st_mode):
            prefix = f"{inflight.TEMP_PREFIX}{batch_id}."
            with os.scandir(target_root) as entries:
                for entry in entries:
                    if entry.name.startswith(prefix) and entry.name.endswith(
                        inflight.TEMP_SUFFIX
                    ):
                        return True
    except OSError:
        pass
    return False


def make_batch_id(target_root: Path) -> str:
    """批次号（术语"一批导入"）：开始时刻 YYYYMMDDHHMMSS 加 4 位随机字符，如 20261228001230-a3f9。

    生成时检查是否与已有的报告或临时文件重名，重名则重取。
    """
    root = Path(target_root)
    while True:
        candidate = _new_batch_id()
        if not _batch_id_in_use(candidate, root):
            return candidate


def _with_margin(needed: int) -> int:
    """空间预检需要的字节数：向上取整的 2% 余量。"""
    if needed <= 0:
        return 0
    return (needed * 102 + 99) // 100


def _space_reason(needed: int, required: int, free: int) -> str:
    return (
        f"目标盘空间不足：需要 {needed} 字节（含 2% 余量共 {required} 字节），"
        f"剩余 {free} 字节"
    )


def _refusal_reason(status: TargetStatus) -> str:
    if status is TargetStatus.SAME_AS_SOURCE:
        return "目标不能与来源在同一分区"
    if status is TargetStatus.IS_SYMLINK:
        return "目标目录是符号链接，不能作为目标"
    if status in (TargetStatus.NOT_MOUNTED, TargetStatus.CHANGED):
        return "目标盘未挂载，请重新设置目标目录"
    if status is TargetStatus.NOT_WRITABLE:
        return "目标目录不可写，请重新设置目标目录"
    return "目标目录不可用"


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
        self._request = request
        self._on_event = on_event
        self._reader = reader
        self._snapshot: InputSnapshot | None = None
        self._plan: tuple[PlanEntry, ...] | None = None
        self._summary: ImportSummary | None = None
        self._reset_run_state()

    # ---------------------------------------------------------------- 状态

    def _reset_run_state(self) -> None:
        self._snapshot = None
        self._plan = None
        self._summary = None
        self._batch_id = ""
        self._started_at: datetime | None = None
        self._copy_started = 0.0
        self._conflict_done = 0
        self._processed_entries = 0
        self._bytes_done = 0
        self._bytes_total = 0
        self._copied = 0
        self._renamed = 0
        self._sidecar_copied = 0
        self._exists = 0
        self._exists_size_only = 0
        self._sidecar_skipped = 0
        self._failed = 0
        self._bytes_copied = 0
        self._conflict_records: list[ConflictRecord] = []
        self._sidecar_skips: list[SkipRecord] = []
        self._failures: list[FailureRecord] = []
        self._failed_main_paths: set[Path] = set()
        self._failed_sidecar_main_paths: set[Path] = set()
        self._plan_exists_count = 0
        self._plan_conflict_count = 0
        self._needed_bytes = 0
        self._free_bytes = 0
        self._record_written = False
        self._record_dirs: list[str] = []
        self._record_dir_set: set[str] = set()
        self._temp_seq = 0
        self._phases_started: set[ImportPhase] = set()
        self._last_progress_at: float | None = None
        self._target_accessible = False
        self._pending_cleanup = False
        self._leftover_temp = False
        self._aborted = False
        self._cancelled = False
        self._abort_reason = ""
        # 源设备拔出判定：导入开始时挂载点是否真的是挂载点，以及打开过的源文件的 st_dev
        self._source_was_mount = False
        self._source_dev: int | None = None

    @property
    def snapshot(self) -> InputSnapshot | None:
        """run() 生成的输入快照（供排查问题）。"""
        return self._snapshot

    @property
    def plan(self) -> tuple[PlanEntry, ...] | None:
        """run() 生成的执行计划（供排查问题）。"""
        return self._plan

    # ---------------------------------------------------------------- 事件

    def _send_event(self, event: ImportEvent, *, force: bool = False) -> None:
        if self._on_event is None:
            return
        now = time.monotonic()
        if (
            not force
            and isinstance(event, ImportProgress)
            and self._last_progress_at is not None
            and now - self._last_progress_at < PROGRESS_MIN_INTERVAL
        ):
            return
        if isinstance(event, ImportProgress):
            self._last_progress_at = now
        try:
            self._on_event(event)
        except Exception:
            # 回调方（界面）出错不能影响导入
            logger.debug("导入事件回调出错", exc_info=True)

    def _emit_progress(
        self,
        phase: ImportPhase,
        *,
        files_done: int | None = None,
        files_total: int | None = None,
        bytes_done: int | None = None,
        bytes_total: int | None = None,
        current_name: str | None = None,
        current_state: str = "",
        exists: int | None = None,
        conflicts: int | None = None,
        force: bool = False,
    ) -> None:
        if files_total is None:
            if self._plan is not None:
                files_total = len(self._plan)
            elif self._snapshot is not None:
                files_total = len(self._snapshot.items)
            else:
                files_total = len(self._request.files)
        if bytes_total is None:
            bytes_total = self._bytes_total
        if files_done is None:
            files_done = (
                self._processed_entries
                if self._plan is not None
                else self._conflict_done
            )
        if bytes_done is None:
            bytes_done = self._bytes_done
        if exists is None:
            exists = self._plan_exists_count if self._plan is not None else 0
        if conflicts is None:
            conflicts = self._plan_conflict_count if self._plan is not None else 0

        speed: float | None = None
        eta: float | None = None
        if phase is ImportPhase.COPY and bytes_done and self._copy_started:
            elapsed = time.monotonic() - self._copy_started
            if elapsed > 0:
                speed = bytes_done / elapsed
                if bytes_total > bytes_done:
                    eta = (bytes_total - bytes_done) / speed
                else:
                    eta = 0.0
        event = ImportProgress(
            phase=phase,
            files_done=files_done,
            files_total=files_total,
            bytes_done=bytes_done,
            bytes_total=bytes_total,
            current_name=current_name,
            current_state=current_state,
            speed_bps=speed,
            eta_seconds=eta,
            exists=exists,
            conflicts=conflicts,
        )
        self._send_event(event, force=force)

    def _start_phase(self, phase: ImportPhase) -> None:
        if phase in self._phases_started:
            return
        self._phases_started.add(phase)
        self._emit_progress(phase, force=True)

    def _emit_finished(self, summary: ImportSummary) -> None:
        phase = (
            ImportPhase.ABORTED
            if (summary.aborted or summary.refused)
            else ImportPhase.FINISHED
        )
        files_total = (
            len(self._plan)
            if self._plan is not None
            else (len(self._snapshot.items) if self._snapshot is not None else 0)
        )
        files_done = (
            self._processed_entries
            if self._plan is not None
            else self._conflict_done
        )
        self._emit_progress(
            phase,
            files_done=files_done,
            files_total=files_total,
            bytes_done=self._bytes_done,
            bytes_total=self._bytes_total,
            current_name=None,
            current_state="",
            force=True,
        )
        # 无论完成、取消还是出错都发结束事件，界面据此解锁
        self._send_event(ImportFinished(summary), force=True)

    # ---------------------------------------------------------------- 快照与计划

    def _get_reader(self) -> TimeReader:
        if self._reader is None:
            from ..metadata import default_reader

            self._reader = default_reader()
        return self._reader

    def _build_snapshot(
        self, cancel: CancelToken | None
    ) -> InputSnapshot | None:
        request = self._request
        volume: VolumeIdentity | None = request.target_volume
        if volume is None:
            volume = target.identify_volume(request.target_root)
        if volume is None:
            return None

        resolved: list[tuple[MediaFile, object]] = []
        for media in request.files:
            if cancel is not None:
                cancel.check()
            capture = capture_time.resolve_file(media, request.time_offset)
            resolved.append((media, capture))

        def sort_key(pair: tuple[MediaFile, object]):
            media, capture = pair
            capture_value = getattr(capture, "value", None)
            if capture_value is None:
                return (1, datetime.min, media.name)
            return (0, capture_value, media.name)

        resolved.sort(key=sort_key)

        sidecars_by_main: dict[Path, list] = {}
        if request.include_sidecars:
            matches = sidecars.assign_sidecars(
                request.files,
                request.sidecars,
                in_scope=set(request.files),
            )
            for match in matches:
                sidecars_by_main.setdefault(match.main.path, []).append(match.sidecar)

        items: list[MainItem | SidecarItem] = []
        for media, capture in resolved:
            dest_rel_dir = naming.subfolder_rel_dir(request.subfolder, capture)
            items.append(
                MainItem(
                    file=media,
                    capture=capture,
                    dest_rel_dir=dest_rel_dir,
                )
            )
            for sidecar in sidecars_by_main.get(media.path, ()):
                items.append(
                    SidecarItem(
                        file=sidecar,
                        main=media,
                        dest_rel_dir=dest_rel_dir,
                    )
                )

        return InputSnapshot(
            batch_id=self._batch_id,
            source=request.source,
            target_root=request.target_root,
            target_volume=volume,
            subfolder=request.subfolder,
            time_offset=request.time_offset,
            include_sidecars=request.include_sidecars,
            hash_verify=request.hash_verify,
            items=tuple(items),
        )

    def _analyze_plan(
        self, plan: tuple[PlanEntry, ...], root: TargetRoot
    ) -> dict[int, str]:
        """统计冲突检测阶段的计数，并给冲突改名的项附上原因（在开始复制前读目标）。"""
        exists_count = 0
        conflict_count = 0
        # 先统计每个 (目标子目录, 小写文件名) 的本批出现次数，避免改名项反复遍历整个 plan
        name_counts: dict[tuple[str, str], int] = {}
        for entry in plan:
            key = (entry.item.dest_rel_dir, entry.item.file.name.lower())
            name_counts[key] = name_counts.get(key, 0) + 1
            if entry.item.is_sidecar:
                continue
            if entry.action in (
                PlanAction.SKIP_EXISTS,
                PlanAction.SKIP_EXISTS_SIZE_ONLY,
            ):
                exists_count += 1
            elif entry.action is PlanAction.COPY and entry.renamed:
                conflict_count += 1
        self._plan_exists_count = exists_count
        self._plan_conflict_count = conflict_count

        reasons: dict[int, str] = {}
        listings: dict[str, dict[str, os.stat_result] | None] = {}

        def dir_listing(rel_dir: str):
            if rel_dir not in listings:
                listings[rel_dir] = root.list_dir(rel_dir)
            return listings[rel_dir] or {}

        for index, entry in enumerate(plan):
            if entry.item.is_sidecar:
                continue
            if entry.action is not PlanAction.COPY or not entry.renamed:
                continue
            file = entry.item.file
            rel_dir = entry.item.dest_rel_dir
            natural = file.name
            entries = dir_listing(rel_dir)
            variants = [
                name for name in entries if name.lower() == natural.lower()
            ]
            if variants:
                actual = natural if natural in entries else variants[0]
                st = entries[actual]
                if stat.S_ISREG(st.st_mode):
                    if self._request.hash_verify:
                        reasons[index] = "内容不同（哈希校验开启）"
                    elif st.st_size != file.size:
                        reasons[index] = "大小不同"
                    else:
                        # 同大小但被判为冲突：只可能是拍摄时间不同
                        reasons[index] = "拍摄时间不同"
                    continue
            # 目标里没有同名条目：冲突来自本批内另一个源文件（忽略大小写同名）
            same_batch = name_counts.get((rel_dir, natural.lower()), 0) > 1
            if same_batch:
                reasons[index] = "本批内文件名重复（仅大小写不同）"
            else:
                reasons[index] = "目标已有同名文件，内容不同"
        return reasons

    # ---------------------------------------------------------------- 残留记录

    @staticmethod
    def _rel_prefixes(rel_dir: str) -> list[str]:
        if rel_dir in ("", "."):
            return [""]
        parts = [part for part in rel_dir.split("/") if part]
        prefixes = [""]
        current = ""
        for part in parts:
            current = f"{current}/{part}" if current else part
            prefixes.append(current)
        return prefixes

    def _write_initial_record(self, root: TargetRoot) -> None:
        self._record_dirs = [""]
        self._record_dir_set = {""}
        record = inflight.InflightRecord(
            batch_id=self._batch_id,
            target_root=os.fspath(root.root),
            volume=self._snapshot.target_volume,  # type: ignore[union-attr]
            dirs=tuple(self._record_dirs),
        )
        inflight.write_record(record)
        self._record_written = True

    def _record_dirs_for(self, root: TargetRoot, rel_dir: str) -> None:
        new_dirs = [
            prefix
            for prefix in self._rel_prefixes(rel_dir)
            if prefix not in self._record_dir_set
        ]
        if not new_dirs:
            return
        self._record_dirs.extend(new_dirs)
        self._record_dir_set.update(new_dirs)
        record = inflight.InflightRecord(
            batch_id=self._batch_id,
            target_root=os.fspath(root.root),
            volume=self._snapshot.target_volume,  # type: ignore[union-attr]
            dirs=tuple(self._record_dirs),
        )
        # 4.7：新目录先写入记录（重写并 fsync）再创建临时文件
        inflight.write_record(record)

    # ---------------------------------------------------------------- 目标/源状态

    def _source_lost(self) -> bool:
        mount_point = self._request.source.mount_point
        try:
            mount_stat = os.stat(mount_point)
        except OSError:
            return True
        # 开始时是挂载点，现在不是：挂载被卸载，挂载点目录变成了父文件系统上的普通目录
        if self._source_was_mount:
            try:
                if not os.path.ismount(mount_point):
                    return True
            except OSError:
                return True
        # 打开过的源文件与现在挂载点的文件系统不同：挂载被换成了另一块盘
        if (
            self._source_dev is not None
            and mount_stat.st_dev != self._source_dev
        ):
            return True
        return False

    @staticmethod
    def _root_lost(root: TargetRoot, exc: OSError | None = None) -> bool:
        try:
            if not root.is_valid():
                return True
        except Exception:
            return True
        if exc is not None and exc.errno in _TARGET_LOST_ERRNOS:
            return True
        return False

    @staticmethod
    def _free_bytes_on_ancestor(path: Path) -> int | None:
        """目标根不存在时，在最深的已存在祖先目录上取剩余空间（不创建任何目录）。"""
        candidate = Path(os.path.abspath(os.fspath(path)))
        while True:
            if os.path.lexists(candidate):
                if not os.path.isdir(candidate):
                    return None
                try:
                    st = os.statvfs(candidate)
                except OSError:
                    return None
                return st.f_bavail * st.f_frsize
            parent = candidate.parent
            if parent == candidate:
                return None
            candidate = parent

    # ---------------------------------------------------------------- 复制

    def _discard_temp(
        self, root: TargetRoot, rel_dir: str, temp_name: str
    ) -> bool:
        """删除当前临时文件；失败时记下残留（保留 inflight 记录等下次清理）。"""
        try:
            root.remove_temp(rel_dir, temp_name)
            return True
        except TargetLostError:
            self._pending_cleanup = True
            self._leftover_temp = True
            return False
        except (OSError, TargetError):
            self._leftover_temp = True
            return False

    def _copy_entry(
        self,
        entry: PlanEntry,
        root: TargetRoot,
        cancel: CancelToken | None,
    ) -> str | None:
        """复制一个 COPY 项；成功返回 None，单个文件失败返回原因。整批中止靠异常。"""
        item = entry.item
        file = item.file
        rel_dir = item.dest_rel_dir
        final_name = entry.dest_name
        if not final_name:
            return "缺少目标文件名"
        self._temp_seq += 1
        temp_name = inflight.temp_name(self._batch_id, self._temp_seq)
        source_path = file.path

        src_fd: int | None = None
        temp_fd: int | None = None
        temp_created = False

        try:
            # 1) 逐级校验并创建子目录
            try:
                root.ensure_dir(rel_dir)
            except TargetLostError:
                raise _BatchAbort("目标卷不可访问", pending_cleanup=True)
            except TargetDirError as exc:
                return str(exc) or "目标子目录不可用"
            except OSError as exc:
                if self._source_lost():
                    raise _BatchAbort("源设备已拔出", pending_cleanup=False)
                if exc.errno == errno.ENOSPC:
                    raise _BatchAbort("目标空间不足", pending_cleanup=False)
                if self._root_lost(root, exc):
                    raise _BatchAbort("目标卷不可访问", pending_cleanup=True)
                return f"创建目标目录失败：{exc}"

            # 2) 新建的目录先写入 inflight 记录，再创建临时文件
            try:
                self._record_dirs_for(root, rel_dir)
            except TargetLostError:
                raise _BatchAbort("目标卷不可访问", pending_cleanup=True)

            # 3) 打开源文件（不跟随符号链接）
            try:
                src_fd = os.open(
                    os.fspath(source_path),
                    os.O_RDONLY | os.O_NOFOLLOW | os.O_CLOEXEC,
                )
            except OSError as exc:
                if self._source_lost():
                    raise _BatchAbort("源设备已拔出", pending_cleanup=False)
                if self._root_lost(root, exc):
                    raise _BatchAbort("目标卷不可访问", pending_cleanup=True)
                return f"无法读取源文件：{exc}"

            try:
                pre_stat = os.fstat(src_fd)
            except OSError as exc:
                if self._source_lost():
                    raise _BatchAbort("源设备已拔出", pending_cleanup=False)
                return f"无法读取源文件信息：{exc}"
            if self._source_dev is None:
                # 记下成功打开过的源文件的 st_dev，之后与挂载点比较
                self._source_dev = pre_stat.st_dev
            if pre_stat.st_size != file.size:
                return "源文件大小与扫描时不一致"

            self._emit_progress(
                ImportPhase.COPY,
                current_name=file.name,
                current_state="复制中",
                force=True,
            )

            # 4) 创建临时文件（独占，不覆盖）
            try:
                temp_fd = root.create_temp(rel_dir, temp_name)
            except TargetLostError:
                raise _BatchAbort("目标卷不可访问", pending_cleanup=True)
            except FileExistsError as exc:
                return f"无法创建临时文件：{exc}"
            except OSError as exc:
                if self._source_lost():
                    raise _BatchAbort("源设备已拔出", pending_cleanup=False)
                if exc.errno == errno.ENOSPC:
                    raise _BatchAbort("目标空间不足", pending_cleanup=False)
                if self._root_lost(root, exc):
                    raise _BatchAbort("目标卷不可访问", pending_cleanup=True)
                return f"无法创建临时文件：{exc}"
            temp_created = True

            # 5) 流式复制；开启哈希校验时源哈希边读边算
            hasher = (
                xxhash.xxh3_128()
                if self._snapshot is not None and self._snapshot.hash_verify
                else None
            )

            def on_bytes(added: int) -> None:
                self._bytes_done += added
                self._emit_progress(
                    ImportPhase.COPY,
                    current_name=file.name,
                    current_state="复制中",
                    force=False,
                )

            try:
                copied = fsops.copy_fd(
                    src_fd,
                    temp_fd,
                    cancel=cancel,
                    on_bytes=on_bytes,
                    hasher=hasher.update if hasher is not None else None,
                )
            except Cancelled:
                if self._discard_temp(root, rel_dir, temp_name):
                    temp_created = False
                raise
            except TargetLostError:
                raise _BatchAbort("目标卷不可访问", pending_cleanup=True)
            except OSError as exc:
                if self._source_lost():
                    if self._discard_temp(root, rel_dir, temp_name):
                        temp_created = False
                    raise _BatchAbort("源设备已拔出", pending_cleanup=False)
                if exc.errno == errno.ENOSPC:
                    if self._discard_temp(root, rel_dir, temp_name):
                        temp_created = False
                    raise _BatchAbort("目标空间不足", pending_cleanup=False)
                if self._root_lost(root, exc):
                    raise _BatchAbort("目标卷不可访问", pending_cleanup=True)
                if self._discard_temp(root, rel_dir, temp_name):
                    temp_created = False
                return f"复制失败：{exc}"

            # 6) 复制前后各 stat 源文件，大小不一致按失败
            try:
                post_fd_stat = os.fstat(src_fd)
                post_path_stat = os.stat(source_path, follow_symlinks=False)
            except OSError as exc:
                if self._source_lost():
                    if self._discard_temp(root, rel_dir, temp_name):
                        temp_created = False
                    raise _BatchAbort("源设备已拔出", pending_cleanup=False)
                if self._discard_temp(root, rel_dir, temp_name):
                    temp_created = False
                return f"源文件在复制过程中不可访问：{exc}"
            if (
                copied != pre_stat.st_size
                or post_fd_stat.st_size != pre_stat.st_size
                or post_path_stat.st_size != pre_stat.st_size
                or post_path_stat.st_ino != pre_stat.st_ino
            ):
                if self._discard_temp(root, rel_dir, temp_name):
                    temp_created = False
                return "复制前后源文件大小不一致"

            # 7) 哈希校验：重读临时文件，比对源文件边读边算的哈希
            if hasher is not None:
                self._emit_progress(
                    ImportPhase.COPY,
                    current_name=file.name,
                    current_state="校验中",
                    force=True,
                )
                temp_path = root.path_of(rel_dir, temp_name)
                try:
                    target_digest = fsops.hash_file(temp_path, cancel=cancel)
                except Cancelled:
                    if self._discard_temp(root, rel_dir, temp_name):
                        temp_created = False
                    raise
                except OSError as exc:
                    if self._root_lost(root, exc):
                        raise _BatchAbort("目标卷不可访问", pending_cleanup=True)
                    if self._discard_temp(root, rel_dir, temp_name):
                        temp_created = False
                    return f"校验失败：{exc}"
                if target_digest != hasher.hexdigest():
                    if self._discard_temp(root, rel_dir, temp_name):
                        temp_created = False
                    return "校验不一致"

            # 8) 权限、mtime、fsync，然后关闭
            try:
                os.fchmod(temp_fd, 0o644)
                fsops.set_mtime(temp_fd, file.mtime_ns)
                os.fsync(temp_fd)
            except OSError as exc:
                if exc.errno == errno.ENOSPC:
                    if self._discard_temp(root, rel_dir, temp_name):
                        temp_created = False
                    raise _BatchAbort("目标空间不足", pending_cleanup=False)
                if self._root_lost(root, exc):
                    raise _BatchAbort("目标卷不可访问", pending_cleanup=True)
                if self._discard_temp(root, rel_dir, temp_name):
                    temp_created = False
                return f"写入目标文件失败：{exc}"
            try:
                os.close(temp_fd)
            except OSError as exc:
                temp_fd = None
                if self._discard_temp(root, rel_dir, temp_name):
                    temp_created = False
                return f"写入目标文件失败：{exc}"
            temp_fd = None

            # 9) 不覆盖地落盘；成功后所在目录已 fsync
            try:
                root.finalize(rel_dir, temp_name, final_name)
            except NameOccupiedError:
                if self._discard_temp(root, rel_dir, temp_name):
                    temp_created = False
                return "目标名被占用"
            except TargetLostError:
                raise _BatchAbort("目标卷不可访问", pending_cleanup=True)
            except TargetDirError as exc:
                if self._discard_temp(root, rel_dir, temp_name):
                    temp_created = False
                return str(exc) or "目标子目录不可用"
            except OSError as exc:
                if exc.errno == errno.ENOSPC:
                    if self._discard_temp(root, rel_dir, temp_name):
                        temp_created = False
                    raise _BatchAbort("目标空间不足", pending_cleanup=False)
                if self._root_lost(root, exc):
                    raise _BatchAbort("目标卷不可访问", pending_cleanup=True)
                if self._discard_temp(root, rel_dir, temp_name):
                    temp_created = False
                return f"写入目标文件失败：{exc}"
            temp_created = False
            return None
        except Cancelled:
            # 取消：当前临时文件必须删除（除非已经因目标卷不可访问删不了）
            if temp_created:
                if self._discard_temp(root, rel_dir, temp_name):
                    temp_created = False
            raise
        except _BatchAbort as exc:
            if temp_created and not exc.pending_cleanup:
                if self._discard_temp(root, rel_dir, temp_name):
                    temp_created = False
            raise
        except Exception:
            # 未预料的异常：尽量清理当前临时文件，再由上层转成内部错误汇总
            if temp_created:
                if self._discard_temp(root, rel_dir, temp_name):
                    temp_created = False
            raise
        finally:
            if temp_fd is not None:
                try:
                    os.close(temp_fd)
                except OSError:
                    pass
            if src_fd is not None:
                try:
                    os.close(src_fd)
                except OSError:
                    pass

    def _record_failure(self, item, reason: str) -> None:
        self._failed += 1
        self._failures.append(
            FailureRecord(
                source_path=os.fspath(item.file.path),
                name=item.file.name,
                reason=reason,
                is_sidecar=item.is_sidecar,
            )
        )

    def _finish_entry(self, entry: PlanEntry) -> None:
        self._processed_entries += 1
        self._emit_progress(
            ImportPhase.COPY,
            current_name=entry.item.file.name,
            current_state="",
            files_done=self._processed_entries,
            force=True,
        )

    def _process_plan(
        self,
        plan: tuple[PlanEntry, ...],
        root: TargetRoot,
        conflict_reasons: dict[int, str],
        cancel: CancelToken | None,
    ) -> None:
        for index, entry in enumerate(plan):
            if cancel is not None:
                cancel.check()
            item = entry.item
            file = item.file

            # 主文件在复制/落盘阶段失败：后面的附属文件一律按失败处理（即使计划是 COPY/SKIP）
            if (
                item.is_sidecar
                and item.main.path in self._failed_main_paths
                and entry.action is not PlanAction.FAIL
            ):
                self._record_failure(item, f"主文件导入失败：{item.main.name}")
                self._failed_sidecar_main_paths.add(item.main.path)
                self._finish_entry(entry)
                continue

            if entry.action is PlanAction.SKIP_EXISTS:
                if item.is_sidecar:
                    self._sidecar_skipped += 1
                    dest_path = root.path_of(
                        item.dest_rel_dir, entry.dest_name or file.name
                    )
                    self._sidecar_skips.append(
                        SkipRecord(
                            source_path=os.fspath(file.path),
                            name=file.name,
                            reason=entry.reason or "已存在",
                            dest_path=os.fspath(dest_path),
                        )
                    )
                else:
                    self._exists += 1
                self._finish_entry(entry)
                continue

            if entry.action is PlanAction.SKIP_EXISTS_SIZE_ONLY:
                if item.is_sidecar:
                    self._sidecar_skipped += 1
                    dest_path = root.path_of(
                        item.dest_rel_dir, entry.dest_name or file.name
                    )
                    self._sidecar_skips.append(
                        SkipRecord(
                            source_path=os.fspath(file.path),
                            name=file.name,
                            reason=entry.reason or "已存在（仅大小相同）",
                            dest_path=os.fspath(dest_path),
                        )
                    )
                else:
                    self._exists_size_only += 1
                self._finish_entry(entry)
                continue

            if entry.action is PlanAction.SKIP_SIDECAR:
                self._sidecar_skipped += 1
                dest_name = entry.dest_name or file.name
                dest_path = root.path_of(item.dest_rel_dir, dest_name)
                self._sidecar_skips.append(
                    SkipRecord(
                        source_path=os.fspath(file.path),
                        name=file.name,
                        reason=entry.reason or "目标里已有同名条目",
                        dest_path=os.fspath(dest_path),
                    )
                )
                self._finish_entry(entry)
                continue

            if entry.action is PlanAction.FAIL:
                self._record_failure(item, entry.reason or "导入失败")
                if item.is_sidecar:
                    self._failed_sidecar_main_paths.add(item.main.path)
                else:
                    self._failed_main_paths.add(file.path)
                self._finish_entry(entry)
                continue

            if entry.action is PlanAction.COPY:
                reason = self._copy_entry(entry, root, cancel)
                if reason is not None:
                    self._record_failure(item, reason)
                    if item.is_sidecar:
                        self._failed_sidecar_main_paths.add(item.main.path)
                    else:
                        self._failed_main_paths.add(file.path)
                else:
                    if item.is_sidecar:
                        self._sidecar_copied += 1
                        self._bytes_copied += file.size
                    else:
                        self._copied += 1
                        self._bytes_copied += file.size
                        if entry.renamed:
                            self._renamed += 1
                            dest_path = root.path_of(
                                item.dest_rel_dir,
                                entry.dest_name or file.name,
                            )
                            self._conflict_records.append(
                                ConflictRecord(
                                    source_path=os.fspath(file.path),
                                    name=file.name,
                                    reason=conflict_reasons.get(
                                        index,
                                        "目标已有同名文件，内容不同",
                                    ),
                                    dest_path=os.fspath(dest_path),
                                    new_name=entry.dest_name or file.name,
                                )
                            )
                self._finish_entry(entry)
                continue

            # 不应出现；保守地按失败
            self._record_failure(item, "未知的执行计划动作")
            if item.is_sidecar:
                self._failed_sidecar_main_paths.add(item.main.path)
            else:
                self._failed_main_paths.add(file.path)
            self._finish_entry(entry)

    # ---------------------------------------------------------------- 流水线

    def _run_with_target(
        self, root: TargetRoot, cancel: CancelToken | None
    ) -> ImportSummary:
        try:
            return self._run_import_with_root(root, cancel)
        except Cancelled:
            self._aborted = True
            self._cancelled = True
            self._abort_reason = "用户已取消"
        except _BatchAbort as exc:
            self._aborted = True
            self._abort_reason = exc.reason
            if exc.pending_cleanup:
                self._pending_cleanup = True
        except TargetLostError:
            self._aborted = True
            self._abort_reason = "目标卷不可访问"
            self._pending_cleanup = True
        except Exception as exc:
            logger.exception("导入过程中出现未预料的异常")
            self._aborted = True
            self._abort_reason = f"内部错误：{exc}"
        finally:
            try:
                self._target_accessible = root.is_valid()
            except Exception:
                self._target_accessible = False

        if not self._target_accessible:
            if self._record_written:
                self._pending_cleanup = True
            if self._aborted:
                self._pending_cleanup = True
        if self._leftover_temp:
            self._pending_cleanup = True
        return self._make_summary(
            aborted=True,
            aborted_reason=self._abort_reason or "导入中止",
        )

    def _run_import_with_root(
        self, root: TargetRoot, cancel: CancelToken | None
    ) -> ImportSummary:
        snapshot = self._snapshot
        assert snapshot is not None
        request = self._request

        # 冲突检测
        self._start_phase(ImportPhase.CONFLICT)
        reader = self._get_reader()

        def on_plan_progress(done: int, total: int) -> None:
            self._conflict_done = done
            self._emit_progress(
                ImportPhase.CONFLICT,
                files_done=done,
                files_total=total,
                force=False,
            )

        plan = naming.build_plan(
            snapshot,
            root,
            reader=reader.read_time,
            on_progress=on_plan_progress,
            cancel=cancel,
        )
        self._plan = plan
        self._conflict_done = len(plan)
        conflict_reasons = self._analyze_plan(plan, root)
        self._emit_progress(
            ImportPhase.CONFLICT,
            files_done=len(plan),
            files_total=len(plan),
            exists=self._plan_exists_count,
            conflicts=self._plan_conflict_count,
            force=True,
        )

        # 空间预检（使用目标根句柄的剩余空间）
        self._start_phase(ImportPhase.PRECHECK)
        needed = sum(
            entry.item.file.size
            for entry in plan
            if entry.action is PlanAction.COPY
        )
        free = root.free_bytes()
        self._needed_bytes = needed
        self._free_bytes = free
        required = _with_margin(needed)
        if free < required:
            self._target_accessible = root.is_valid()
            return self._make_summary(
                refused=True,
                refused_reason=_space_reason(needed, required, free),
                needed_bytes=needed,
                free_bytes=free,
            )

        # 复制阶段
        self._bytes_total = needed
        self._copy_started = time.monotonic()
        self._start_phase(ImportPhase.COPY)

        has_copy = any(entry.action is PlanAction.COPY for entry in plan)
        if has_copy:
            # 创建第一个临时文件之前先写好并 fsync 记录
            self._write_initial_record(root)

        self._process_plan(plan, root, conflict_reasons, cancel)

        # 正常结束（或复制过程中个别文件失败）；确认目标仍可访问
        self._target_accessible = root.is_valid()
        if not self._target_accessible:
            self._aborted = True
            if not self._abort_reason:
                self._abort_reason = "目标卷不可访问"
            if self._record_written:
                self._pending_cleanup = True
        if self._leftover_temp:
            self._pending_cleanup = True
        return self._make_summary(
            aborted=self._aborted,
            aborted_reason=self._abort_reason,
        )

    def _run_pipeline(self, cancel: CancelToken | None) -> ImportSummary:
        request = self._request

        # 0. 开始前校验目标
        status = target.check_target(
            request.target_root,
            request.target_volume,
            request.source,
        )
        if status is not TargetStatus.OK:
            return self._make_summary(
                refused=True,
                refused_reason=_refusal_reason(status),
            )

        # 1. 输入快照
        self._start_phase(ImportPhase.SNAPSHOT)
        if cancel is not None:
            cancel.check()
        snapshot = self._build_snapshot(cancel)
        if snapshot is None:
            return self._make_summary(
                refused=True,
                refused_reason="目标盘未挂载，请重新设置目标目录",
            )
        self._snapshot = snapshot

        # 2. 清理上次残留
        inflight.cleanup_residues()
        if cancel is not None:
            cancel.check()

        # 3. 目标根不存在时先在最深已存在祖先上做空间早检，避免预检失败留下空目录
        if not os.path.lexists(snapshot.target_root):
            self._start_phase(ImportPhase.PRECHECK)
            total = sum(item.file.size for item in snapshot.items)
            free = self._free_bytes_on_ancestor(snapshot.target_root)
            if free is None:
                return self._make_summary(
                    refused=True,
                    refused_reason="无法检查目标盘剩余空间",
                )
            required = _with_margin(total)
            self._needed_bytes = total
            self._free_bytes = free
            if free < required:
                return self._make_summary(
                    refused=True,
                    refused_reason=_space_reason(total, required, free),
                    needed_bytes=total,
                    free_bytes=free,
                )
        if cancel is not None:
            cancel.check()

        # 4. 打开目标根（此时才可能创建目标目录）
        try:
            with TargetRoot(
                snapshot.target_root, snapshot.target_volume
            ) as root:
                return self._run_with_target(root, cancel)
        except TargetError as exc:
            # 打开失败时没有复制任何文件，也没有写入记录
            return self._make_summary(
                refused=True,
                refused_reason=str(exc) or "无法打开目标目录",
            )

    # ---------------------------------------------------------------- 汇总

    def _unfinished_count(self) -> int:
        if self._plan is not None:
            return max(0, len(self._plan) - self._processed_entries)
        if self._snapshot is not None:
            return max(0, len(self._snapshot.items) - self._conflict_done)
        if self._request is not None:
            return len(self._request.files)
        return 0

    def _retry_files(self) -> tuple[MediaFile, ...]:
        if self._snapshot is None:
            return ()
        retry_paths = self._failed_main_paths | self._failed_sidecar_main_paths
        if not retry_paths:
            return ()
        result: list[MediaFile] = []
        seen: set[Path] = set()
        for item in self._snapshot.items:
            if item.is_sidecar:
                continue
            if item.file.path in retry_paths and item.file.path not in seen:
                seen.add(item.file.path)
                result.append(item.file)
        return tuple(result)

    def _make_summary(
        self,
        *,
        refused: bool = False,
        refused_reason: str = "",
        aborted: bool = False,
        aborted_reason: str = "",
        needed_bytes: int | None = None,
        free_bytes: int | None = None,
    ) -> ImportSummary:
        counts = ImportCounts(
            copied=self._copied,
            renamed=self._renamed,
            sidecar_copied=self._sidecar_copied,
            exists=self._exists,
            exists_size_only=self._exists_size_only,
            sidecar_skipped=self._sidecar_skipped,
            failed=self._failed,
            unfinished=self._unfinished_count() if aborted else 0,
            bytes_copied=self._bytes_copied,
        )
        pending_cleanup = False if refused else bool(self._pending_cleanup)
        return ImportSummary(
            batch_id=self._batch_id,
            source=self._request.source,
            target_root=self._request.target_root,
            counts=counts,
            conflicts=tuple(self._conflict_records),
            sidecar_skips=tuple(self._sidecar_skips),
            failures=tuple(self._failures),
            report_path=None,
            refused=refused,
            refused_reason=refused_reason,
            needed_bytes=(
                self._needed_bytes if needed_bytes is None else needed_bytes
            ),
            free_bytes=self._free_bytes if free_bytes is None else free_bytes,
            aborted=aborted,
            cancelled=bool(aborted and self._cancelled),
            aborted_reason=aborted_reason,
            pending_cleanup=pending_cleanup,
            started_at=self._started_at,
            finished_at=datetime.now(),
            retry_files=(
                self._retry_files() if self._snapshot is not None else ()
            ),
        )

    def _finish_summary(self, summary: ImportSummary) -> ImportSummary:
        # 报告
        try:
            report_path = reports.write_report(summary)
        except Exception:
            logger.exception("写导入报告失败")
            report_path = None
        if report_path is not None:
            summary = replace(summary, report_path=report_path)

        # 导入记录
        try:
            reports.append_import_log(summary)
        except Exception:
            logger.exception("写导入记录失败")

        # 目标仍可访问且本批临时文件都已落盘或删除时才删除残留清理记录
        if (
            self._record_written
            and not summary.pending_cleanup
            and self._target_accessible
            and not self._leftover_temp
        ):
            try:
                inflight.remove_record(self._batch_id)
                self._record_written = False
            except Exception:
                logger.debug("删除残留清理记录失败", exc_info=True)
        return summary

    # ---------------------------------------------------------------- 入口

    def run(self, cancel: CancelToken | None = None) -> ImportSummary:
        """执行整条流水线。无论完成、取消还是出错，都发一个 ImportFinished 事件并返回汇总。"""
        self._reset_run_state()
        self._started_at = datetime.now()
        try:
            self._source_was_mount = bool(
                os.path.ismount(self._request.source.mount_point)
            )
        except OSError:
            self._source_was_mount = False
        summary: ImportSummary | None = None
        try:
            self._batch_id = make_batch_id(self._request.target_root)
            summary = self._run_pipeline(cancel)
        except Cancelled:
            self._aborted = True
            self._cancelled = True
            self._abort_reason = "用户已取消"
            self._ensure_batch_id()
            summary = self._make_summary(aborted=True, aborted_reason="用户已取消")
        except Exception as exc:
            logger.exception("导入流水线出现未预料的异常")
            self._aborted = True
            self._abort_reason = f"内部错误：{exc}"
            self._flags_for_internal_error()
            self._ensure_batch_id()
            summary = self._make_summary(
                aborted=True,
                aborted_reason=self._abort_reason,
            )
        try:
            summary = self._finish_summary(summary)
        except Exception:
            logger.exception("导入收尾失败")
        self._summary = summary
        try:
            self._emit_finished(summary)
        except Exception:
            logger.exception("发送导入结束事件失败")
        return summary

    def _ensure_batch_id(self) -> None:
        """make_batch_id 本身出错时的兜底，保证汇总和报告仍能标识批次。"""
        if self._batch_id:
            return
        try:
            self._batch_id = _new_batch_id()
        except Exception:
            self._batch_id = (
                self._started_at.strftime("%Y%m%d%H%M%S") + "-0000"
                if self._started_at is not None
                else "unknown"
            )

    def _flags_for_internal_error(self) -> None:
        """未预料异常逃出目标根上下文时，保守地判断是否需要保留残留记录。"""
        if self._record_written:
            # 不知道目标此刻是否还可访问；若最后成功打开过目标，用 is_valid 的结果，
            # 否则保留记录等下次清理（多留一条记录不会丢数据）。
            if not self._target_accessible:
                self._pending_cleanup = True
        if self._leftover_temp:
            self._pending_cleanup = True


__all__ = [
    "ImportJob",
    "PROGRESS_MIN_INTERVAL",
    "make_batch_id",
]
