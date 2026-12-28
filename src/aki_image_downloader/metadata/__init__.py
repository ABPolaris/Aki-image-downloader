"""EXIF / 容器时间读取（4.3、7）。

- 照片：GExiv2（进程内，快）为主，exiftool 兜底。
- 视频：exiftool 读创建时间和时区偏移标签；视频多时用 exiftool 的批量模式。
  ffprobe 和 pymediainfo 看不到偏移标签，不要用它们判断容器时间属于哪一种。
"""

from __future__ import annotations

import json
import logging
import os
import subprocess
import tempfile
import time
from collections.abc import Callable, Mapping, Sequence
from concurrent.futures import FIRST_COMPLETED, ThreadPoolExecutor, wait
from pathlib import Path
from typing import Protocol

from ..core.cancel import Cancelled, CancelToken
from ..core.models import RawTime

logger = logging.getLogger(__name__)

# exiftool 一次调用传的文件数 / 路径总字节数上限，避免超过命令行的 ARG_MAX，
# 同时让进度和取消能按批响应。
_EXIFTOOL_BATCH_FILES = 500
_EXIFTOOL_BATCH_BYTES = 256 * 1024
# 等待子进程时检查取消的间隔（秒）
_EXIFTOOL_POLL_SECONDS = 0.02
# 同时运行的 exiftool 批次数上限
_MAX_PARALLEL_BATCHES = 4


class TimeReader(Protocol):
    """扫描器、导入流水线用的时间读取接口；测试里可以换成假实现。"""

    def read_photo_times(self, paths: Sequence[Path]) -> Mapping[Path, RawTime]:
        """读照片（普通图片和 RAW）的 EXIF 时间：DateTimeOriginal，其次 CreateDate。"""
        ...

    def read_video_times(
        self,
        paths: Sequence[Path],
        *,
        on_progress: Callable[[int, int], None] | None = None,
        cancel: CancelToken | None = None,
    ) -> Mapping[Path, RawTime]:
        """读视频容器创建时间。"""
        ...

    def read_time(self, path: Path) -> RawTime | None:
        """读单个文件的时间：按扩展名走照片或视频路径。供冲突判定读目标里已有的文件用（4.6）。"""
        ...


class _FunctionReader:
    """把三个现成的函数拼成 TimeReader。"""

    __slots__ = ("_read_photo", "_read_video", "_read_single")

    def __init__(
        self,
        read_photo: Callable[[Sequence[Path]], Mapping[Path, RawTime]],
        read_video: Callable[..., Mapping[Path, RawTime]],
        read_single: Callable[[Path], RawTime | None],
    ) -> None:
        self._read_photo = read_photo
        self._read_video = read_video
        self._read_single = read_single

    def read_photo_times(self, paths: Sequence[Path]) -> Mapping[Path, RawTime]:
        return self._read_photo(paths)

    def read_video_times(
        self,
        paths: Sequence[Path],
        *,
        on_progress: Callable[[int, int], None] | None = None,
        cancel: CancelToken | None = None,
    ) -> Mapping[Path, RawTime]:
        return self._read_video(paths, on_progress=on_progress, cancel=cancel)

    def read_time(self, path: Path) -> RawTime | None:
        return self._read_single(path)


def time_reader(
    read_photo_times: Callable[[Sequence[Path]], Mapping[Path, RawTime]],
    read_video_times: Callable[..., Mapping[Path, RawTime]],
    read_single: Callable[[Path], RawTime | None],
) -> TimeReader:
    """用三个现成的函数拼出一个 TimeReader（实现和测试都用它，省得各写一个类）。

    read_photo_times(paths) -> {path: RawTime}
    read_video_times(paths, on_progress=..., cancel=...) -> {path: RawTime}
    read_single(path) -> RawTime | None
    """
    return _FunctionReader(read_photo_times, read_video_times, read_single)


def default_reader() -> TimeReader:
    """本机实现：photo.read_photo_times + video.read_video_times + read_time。"""
    from . import photo as photo_module
    from . import video as video_module

    return time_reader(
        photo_module.read_photo_times,
        video_module.read_video_times,
        read_time,
    )


def read_time(path: Path) -> RawTime | None:
    """读单个文件的时间：按扩展名走照片或视频路径。"""
    try:
        from ..core import formats
        from ..core.models import MediaKind
        from . import photo as photo_module
        from . import video as video_module

        kind = formats.classify(path.name)
        if kind == MediaKind.VIDEO:
            return video_module.read_video_time(path)
        # 照片、RAW，以及不在白名单里的扩展名都按照片路径尝试一次。
        return photo_module.read_photo_time(path)
    except Exception:
        logger.debug("读取时间失败：%s", path, exc_info=True)
        return None


# ---------------------------------------------------------------- exiftool 公共部分


def _record_key(path: Path) -> str:
    return os.path.abspath(os.fspath(path))


def _sanitized_name(value: str) -> str:
    """把非法 UTF-8 字节换成 "?"，与 exiftool 输出 SourceFile 的方式对齐。"""
    raw = value.encode("utf-8", "surrogateescape")
    return raw.decode("utf-8", "replace").replace("\ufffd", "?")


def _map_records(records: Sequence[Mapping[str, object]], paths: Sequence[Path]) -> dict[int, dict]:
    """把 exiftool 输出记录对应回传入的路径下标。

    优先按 SourceFile 精确匹配；文件名含非法 UTF-8 时 exiftool 会把那些字节写成 "?"，
    所以再按清理后的名字匹配；最后若记录数与剩余路径数相同，按顺序对应。
    """
    by_name: dict[str, int] = {}
    for index, path in enumerate(paths):
        by_name.setdefault(_record_key(path), index)

    result: dict[int, dict] = {}
    used: set[int] = set()
    unmatched: list[Mapping[str, object]] = []
    for record in records:
        source = record.get("SourceFile")
        index = by_name.get(source) if isinstance(source, str) else None
        if index is not None and index not in used:
            result[index] = dict(record)
            used.add(index)
        else:
            unmatched.append(record)

    if not unmatched:
        return result

    buckets: dict[str, list[int]] = {}
    for index, path in enumerate(paths):
        if index in used:
            continue
        key = _sanitized_name(_record_key(path))
        buckets.setdefault(key, []).append(index)

    leftover: list[Mapping[str, object]] = []
    for record in unmatched:
        source = record.get("SourceFile")
        if isinstance(source, str):
            bucket = buckets.get(_sanitized_name(source))
            if bucket:
                index = bucket.pop(0)
                result[index] = dict(record)
                used.add(index)
                continue
        leftover.append(record)

    remaining = [index for index in range(len(paths)) if index not in used]
    if leftover and len(leftover) == len(remaining):
        for index, record in zip(remaining, leftover):
            result[index] = dict(record)
    return result


def _iter_batches(paths: Sequence[Path]) -> list[tuple[int, int]]:
    """按文件数和路径总字节数分批，返回 [start, end) 列表。"""
    batches: list[tuple[int, int]] = []
    start = 0
    count = 0
    size = 0
    for index, path in enumerate(paths):
        path_size = len(os.fsencode(os.fspath(path))) + 1
        if count and (
            count >= _EXIFTOOL_BATCH_FILES or size + path_size > _EXIFTOOL_BATCH_BYTES
        ):
            batches.append((start, index))
            start = index
            count = 0
            size = 0
        count += 1
        size += path_size
    if count:
        batches.append((start, len(paths)))
    return batches


def _kill_process(process: subprocess.Popen) -> None:
    try:
        if process.poll() is None:
            process.kill()
        process.wait()
    except Exception:
        pass


def _run_exiftool_once(
    paths: Sequence[Path],
    tags: Sequence[str],
    *,
    cancel: CancelToken | None = None,
) -> list[dict] | None:
    """调用一次 exiftool -json 读一批文件；失败返回 None，取消时杀子进程并抛 Cancelled。"""
    if cancel is not None:
        # 已经取消时连子进程都不要启动
        cancel.check()
    command = ["exiftool", "-json", *tags, *(os.fspath(path) for path in paths)]
    try:
        with tempfile.TemporaryFile() as stdout, tempfile.TemporaryFile() as stderr:
            try:
                process = subprocess.Popen(
                    command,
                    stdin=subprocess.DEVNULL,
                    stdout=stdout,
                    stderr=stderr,
                )
            except OSError:
                return None
            try:
                if cancel is None:
                    process.wait()
                else:
                    while process.poll() is None:
                        if cancel.cancelled:
                            _kill_process(process)
                            raise Cancelled()
                        time.sleep(_EXIFTOOL_POLL_SECONDS)
                    if cancel.cancelled:
                        raise Cancelled()
            except Cancelled:
                raise
            except BaseException:
                _kill_process(process)
                raise
            stdout.seek(0)
            data = stdout.read()
    except Cancelled:
        raise
    except Exception:
        logger.debug("调用 exiftool 失败", exc_info=True)
        return None

    try:
        parsed = json.loads(data.decode("utf-8", "surrogateescape"))
    except (ValueError, UnicodeError, TypeError):
        return None
    if not isinstance(parsed, list):
        return None
    return [item for item in parsed if isinstance(item, dict)]


def exiftool_records(
    paths: Sequence[Path],
    tags: Sequence[str],
    *,
    cancel: CancelToken | None = None,
    on_batch: Callable[[int, int], None] | None = None,
) -> dict[int, dict]:
    """批量读取 exiftool 记录，返回 {传入下标: 记录}。

    每批是一个独立的 exiftool 进程，最多 4 批并发；每批结束后按累计已处理文件数回调
    on_batch(已处理文件数, 总文件数)，全部批次结束后最后一次回调 (total, total)。
    取消时正在跑的批各自杀掉子进程，还没开始的批不再启动，最终抛 Cancelled。
    """
    absolute = [Path(_record_key(path)) for path in paths]
    results: dict[int, dict] = {}
    total = len(absolute)
    batches = _iter_batches(absolute)

    def notify(processed: int) -> None:
        if on_batch is None:
            return
        try:
            on_batch(processed, total)
        except Exception:
            logger.exception("exiftool 进度回调出错")

    if not batches:
        notify(total)
        return results

    def run_batch(start: int, end: int) -> dict[int, dict] | None:
        # 还没开始就取消的批不再启动 exiftool
        if cancel is not None:
            cancel.check()
        batch = absolute[start:end]
        records = _run_exiftool_once(batch, tags, cancel=cancel)
        if not records:
            return None
        mapped = _map_records(records, batch)
        return {start + local_index: record for local_index, record in mapped.items()}

    completed = 0
    cancelled = False
    next_batch = 0
    running: dict[object, int] = {}
    with ThreadPoolExecutor(
        max_workers=_MAX_PARALLEL_BATCHES,
        thread_name_prefix="aki-exiftool-batch",
    ) as executor:
        while next_batch < len(batches) or running:
            # 取消后不再提交新批；已提交未开始的批在 run_batch 开头就会发现取消。
            while (
                not cancelled
                and (cancel is None or not cancel.cancelled)
                and next_batch < len(batches)
                and len(running) < _MAX_PARALLEL_BATCHES
            ):
                start, end = batches[next_batch]
                next_batch += 1
                future = executor.submit(run_batch, start, end)
                running[future] = end - start
            if cancel is not None and cancel.cancelled:
                cancelled = True
            if not running:
                break
            done, _ = wait(tuple(running), return_when=FIRST_COMPLETED)
            for future in done:
                batch_size = running.pop(future)
                try:
                    outcome = future.result()
                except Cancelled:
                    cancelled = True
                    continue
                except Exception:
                    logger.debug("exiftool 批处理失败，只影响这一批", exc_info=True)
                    outcome = None
                if outcome:
                    results.update(outcome)
                completed += batch_size
                notify(completed)
    if cancel is not None and cancel.cancelled:
        cancelled = True
    if cancelled:
        raise Cancelled()
    if completed != total:
        # 所有批（包括返回 None 的失败批）都应计入进度；不会走到这里，留作兜底。
        notify(total)
    return results


__all__ = ["TimeReader", "default_reader", "read_time", "time_reader"]
