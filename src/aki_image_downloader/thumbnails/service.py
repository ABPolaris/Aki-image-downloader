"""缩略图服务：后台生成、并发控制、缓存、把结果送回主线程（4.8）。

并发：照片缩略图的并发数受设置限制；RAW 兜底解码和视频抽帧固定并发为 1，不受该设置影响。
"""

from __future__ import annotations

import os
import threading
from collections import OrderedDict, deque
from collections.abc import Callable
from dataclasses import dataclass, field
from pathlib import Path

from gi.repository import GLib

from .. import __version__
from ..core.models import MediaKind
from . import generator
from .cache import ThumbnailCache, make_key
from .generator import DEFAULT_EDGE

_MEMORY_MAX_ENTRIES = 256
_MEMORY_MAX_BYTES = 32 * 1024 * 1024


def _resolve_photo_workers(n: int | None) -> int:
    """None 表示自动（CPU 核心数）；其余至少为 1。"""
    if n is None:
        return max(1, os.cpu_count() or 1)
    try:
        return max(1, int(n))
    except (TypeError, ValueError):
        return max(1, os.cpu_count() or 1)


@dataclass(slots=True)
class _Job:
    key: str
    path: Path
    kind: MediaKind | None
    edge: int
    persistent: bool
    callbacks: list[Callable[[bytes | None], None]] = field(default_factory=list)


class ThumbnailService:
    """缩略图的后台服务。

    persistent=False（两张同身份的卡同时在线）时只用按块设备隔离的内存缓存，不读写磁盘缓存。
    同一个键失败后记下来，再次请求直接回调 None，不重试。
    """

    def __init__(
        self,
        cache: ThumbnailCache | None = None,
        *,
        photo_workers: int | None = None,
        version: str = __version__,
    ) -> None:
        self._cache = cache if cache is not None else ThumbnailCache()
        self._version = version
        self._photo_limit = _resolve_photo_workers(photo_workers)

        self._lock = threading.RLock()
        self._cond = threading.Condition(self._lock)
        self._photo_queue: deque[_Job] = deque()
        self._heavy_queue: deque[_Job] = deque()
        self._photo_threads: set[threading.Thread] = set()
        self._heavy_thread: threading.Thread | None = None
        self._photo_active = 0
        # (缓存键, persistent) -> 正在处理/排队的任务；同一键的重复请求共用一次生成。
        self._inflight: dict[tuple[str, bool], _Job] = {}
        self._failed: set[str] = set()
        # 进程内小内存缓存（按完整键隔离，键里含 device_key）。
        self._memory: OrderedDict[str, bytes] = OrderedDict()
        self._memory_bytes = 0
        self._stopped = False

    def request(
        self,
        path: Path,
        kind: MediaKind | None,
        *,
        size: int,
        mtime_ns: int,
        device_key: str,
        persistent: bool,
        callback: Callable[[bytes | None], None],
        edge: int = DEFAULT_EDGE,
    ) -> None:
        """异步生成缩略图。callback 在 GTK 主线程被调用，参数是 PNG 字节（失败为 None）。

        命中缓存时很快回调。调用方负责把字节转成图片控件要的东西。
        """
        try:
            path = Path(path)
            key = make_key(
                device_key=device_key,
                path=str(path),
                size=size,
                mtime_ns=mtime_ns,
                edge=edge,
                version=self._version,
            )
            heavy = generator.classify(path, kind) == "heavy"
            callbacks = [callback] if callable(callback) else []

            with self._cond:
                if self._stopped:
                    self._deliver(callbacks, None)
                    return
                data = self._memory_get_locked(key)
                if data is not None:
                    self._deliver(callbacks, data)
                    return
                if key in self._failed:
                    self._deliver(callbacks, None)
                    return

                job_key = (key, bool(persistent))
                job = self._inflight.get(job_key)
                if job is not None:
                    job.callbacks.extend(callbacks)
                    return

                job = _Job(
                    key=key,
                    path=path,
                    kind=kind,
                    edge=edge,
                    persistent=bool(persistent),
                    callbacks=callbacks,
                )
                self._inflight[job_key] = job
                if heavy:
                    self._enqueue_heavy_locked(job)
                else:
                    self._enqueue_photo_locked(job)
        except Exception:
            # 服务自身的问题不能抛给调用方；回调失败为 None。
            self._deliver([callback] if callable(callback) else [], None)

    def set_photo_workers(self, n: int | None) -> None:
        """设置照片缩略图并发数；None 表示自动（CPU 核心数）。RAW 兜底和视频抽帧不受影响。"""
        try:
            limit = _resolve_photo_workers(n)
            with self._cond:
                self._photo_limit = limit
                self._cond.notify_all()
                self._ensure_photo_workers_locked()
        except Exception:
            pass

    def set_limit_bytes(self, n: int) -> None:
        try:
            self._cache.set_limit_bytes(n)
        except Exception:
            pass

    def cache_size_bytes(self) -> int:
        try:
            return self._cache.size_bytes()
        except Exception:
            return 0

    def clear(self) -> None:
        """清除缩略图缓存（设置页的"清除缩略图"）。"""
        try:
            self._cache.clear()
        except Exception:
            pass
        with self._cond:
            self._memory.clear()
            self._memory_bytes = 0

    def shutdown(self) -> None:
        """停止工作线程（应用退出时）。"""
        try:
            pending: list[Callable[[bytes | None], None]] = []
            with self._cond:
                if self._stopped:
                    return
                self._stopped = True
                for queue in (self._photo_queue, self._heavy_queue):
                    while queue:
                        job = queue.popleft()
                        job_key = (job.key, job.persistent)
                        if self._inflight.get(job_key) is job:
                            del self._inflight[job_key]
                        pending.extend(job.callbacks)
                        job.callbacks.clear()
                self._cond.notify_all()
            # 排队中的任务不会再执行；已经跑起来的任务随后仍会回调（调用方须能承受）。
            if pending:
                self._deliver(pending, None)
        except Exception:
            pass

    # ------------------------------------------------------------ 调度与执行

    def _enqueue_photo_locked(self, job: _Job) -> None:
        self._photo_queue.append(job)
        self._ensure_photo_workers_locked()
        self._cond.notify_all()

    def _enqueue_heavy_locked(self, job: _Job) -> None:
        self._heavy_queue.append(job)
        if self._heavy_thread is None or not self._heavy_thread.is_alive():
            thread = threading.Thread(
                target=self._heavy_worker_loop,
                name="aki-thumb-heavy",
                daemon=True,
            )
            self._heavy_thread = thread
            thread.start()
        self._cond.notify_all()

    def _ensure_photo_workers_locked(self) -> None:
        """确保有足够的照片工作线程；调用时必须持有 self._cond。"""
        target = min(
            self._photo_limit,
            len(self._photo_queue) + self._photo_active,
        )
        while len(self._photo_threads) < target:
            thread = threading.Thread(
                target=self._photo_worker_loop,
                name="aki-thumb-photo",
                daemon=True,
            )
            self._photo_threads.add(thread)
            thread.start()

    def _photo_worker_loop(self) -> None:
        while True:
            with self._cond:
                while True:
                    if self._stopped:
                        self._photo_threads.discard(threading.current_thread())
                        return
                    # 上限调小后，多余的线程退出；剩下的线程继续处理排队任务。
                    if len(self._photo_threads) > self._photo_limit:
                        self._photo_threads.discard(threading.current_thread())
                        self._cond.notify_all()
                        return
                    if self._photo_queue:
                        job = self._photo_queue.popleft()
                        self._photo_active += 1
                        break
                    self._cond.wait()
            try:
                self._process_job(job)
            finally:
                with self._cond:
                    self._photo_active -= 1
                    self._ensure_photo_workers_locked()
                    self._cond.notify_all()

    def _heavy_worker_loop(self) -> None:
        while True:
            with self._cond:
                while not self._heavy_queue and not self._stopped:
                    self._cond.wait()
                if self._stopped:
                    return
                job = self._heavy_queue.popleft()
            self._process_job(job)

    def _process_job(self, job: _Job) -> None:
        data: bytes | None = None
        callbacks: list[Callable[[bytes | None], None]] = []
        try:
            with self._cond:
                data = self._memory_get_locked(job.key)

            if data is None and job.persistent:
                try:
                    data = self._cache.get(job.key)
                except Exception:
                    data = None
                if data is not None:
                    with self._cond:
                        self._memory_put_locked(job.key, data)
                        self._failed.discard(job.key)

            if data is None:
                with self._cond:
                    failed = job.key in self._failed
                if not failed:
                    try:
                        data = generator.generate(job.path, job.kind, job.edge)
                    except Exception:
                        data = None
                    if data is None:
                        with self._cond:
                            self._failed.add(job.key)
                    else:
                        with self._cond:
                            self._memory_put_locked(job.key, data)
                            self._failed.discard(job.key)
                        if job.persistent:
                            try:
                                self._cache.put(job.key, data)
                            except Exception:
                                pass
        except Exception:
            data = None
        finally:
            with self._cond:
                callbacks = list(job.callbacks)
                job.callbacks.clear()
                job_key = (job.key, job.persistent)
                if self._inflight.get(job_key) is job:
                    del self._inflight[job_key]
        self._deliver(callbacks, data)

    # ------------------------------------------------------------ 内存缓存与回调

    def _memory_get_locked(self, key: str) -> bytes | None:
        data = self._memory.get(key)
        if data is None:
            return None
        self._memory.move_to_end(key)
        return data

    def _memory_put_locked(self, key: str, data: bytes) -> None:
        old = self._memory.pop(key, None)
        if old is not None:
            self._memory_bytes -= len(old)
        self._memory[key] = data
        self._memory_bytes += len(data)
        while self._memory and (
            len(self._memory) > _MEMORY_MAX_ENTRIES
            or self._memory_bytes > _MEMORY_MAX_BYTES
        ):
            _, evicted = self._memory.popitem(last=False)
            self._memory_bytes -= len(evicted)

    def _deliver(
        self,
        callbacks: list[Callable[[bytes | None], None]],
        data: bytes | None,
    ) -> None:
        for callback in callbacks:
            if not callable(callback):
                continue
            try:
                GLib.idle_add(self._invoke_callback, callback, data)
            except Exception:
                pass

    @staticmethod
    def _invoke_callback(
        callback: Callable[[bytes | None], None], data: bytes | None
    ) -> bool:
        try:
            callback(data)
        except Exception:
            # 回调是调用方的代码；它抛异常不应该影响服务或其它回调。
            pass
        return False
