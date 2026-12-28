"""缩略图缓存（4.8）。

放在 $XDG_CACHE_HOME/aki-image-downloader/thumbnails，绝不写到源设备。
键：跨会话设备身份 + 路径 + 大小 + mtime + 缩略图边长 + 程序版本。
有上限，超出按 LRU 淘汰。
"""

from __future__ import annotations

import hashlib
import os
import re
import tempfile
import threading
import time
from collections import OrderedDict
from pathlib import Path

from .. import __version__
from ..core import paths


def make_key(
    *,
    device_key: str,
    path: str,
    size: int,
    mtime_ns: int,
    edge: int,
    version: str = __version__,
) -> str:
    """缓存键（十六进制摘要）。"""
    digest = hashlib.sha256()
    parts: tuple[str, ...] = (
        version,
        device_key,
        str(path),
        str(int(size)),
        str(int(mtime_ns)),
        str(int(edge)),
    )
    for part in parts:
        encoded = part.encode("utf-8", "surrogateescape")
        # 加长度前缀，避免不同字段拼起来产生歧义。
        digest.update(len(encoded).to_bytes(8, "big"))
        digest.update(encoded)
    return digest.hexdigest()


_SAFE_NAME = re.compile(r"[0-9A-Za-z_-]{1,128}")


class ThumbnailCache:
    """磁盘上的 LRU 缩略图缓存。"""

    def __init__(self, directory: Path | None = None, limit_bytes: int = 1 << 30) -> None:
        self._directory = Path(directory) if directory is not None else paths.thumbnail_cache_dir()
        self._limit = max(0, int(limit_bytes))
        # 同一进程里多个工作线程会同时访问；用 RLock 串行化索引和文件操作。
        self._lock = threading.RLock()
        # 文件名 -> 字节数，顺序即 LRU 顺序（最久未用的在最前）。
        self._entries: OrderedDict[str, int] = OrderedDict()
        self._total = 0
        self._last_ts = 0
        try:
            self._directory.mkdir(parents=True, exist_ok=True)
        except OSError:
            pass
        with self._lock:
            self._rescan_locked()
            self._evict_locked()

    @property
    def limit_bytes(self) -> int:
        return self._limit

    @property
    def directory(self) -> Path:
        return self._directory

    # ------------------------------------------------------------ 内部工具

    def _entry_name(self, key: str) -> str:
        """键到文件名的映射；正常键是十六进制摘要，异常键回退为哈希。"""
        if _SAFE_NAME.fullmatch(key):
            name = key
        else:
            name = "h-" + hashlib.sha256(
                key.encode("utf-8", "surrogateescape")
            ).hexdigest()
        return name + ".png"

    def _next_ts_locked(self) -> int:
        ts = max(time.time_ns(), self._last_ts + 1)
        self._last_ts = ts
        return ts

    def _rescan_locked(self) -> None:
        entries: list[tuple[int, str, int]] = []
        try:
            with os.scandir(self._directory) as iterator:
                for entry in iterator:
                    name = entry.name
                    if name.startswith(".") or not name.endswith(".png"):
                        continue
                    try:
                        if not entry.is_file(follow_symlinks=False):
                            continue
                        stat = entry.stat(follow_symlinks=False)
                    except OSError:
                        continue
                    entries.append((stat.st_mtime_ns, name, stat.st_size))
        except OSError:
            entries = []
        entries.sort(key=lambda item: (item[0], item[1]))
        self._entries = OrderedDict((name, size) for _, name, size in entries)
        self._total = sum(size for _, _, size in entries)
        self._last_ts = max((mtime for mtime, _, _ in entries), default=0)

    def _evict_locked(self) -> None:
        while self._entries and self._total > self._limit:
            name, size = self._entries.popitem(last=False)
            self._total -= size
            try:
                (self._directory / name).unlink()
            except OSError:
                pass

    def _touch_locked(self, name: str, ts: int) -> None:
        try:
            os.utime(self._directory / name, ns=(ts, ts))
        except OSError:
            pass

    # ------------------------------------------------------------ 公共接口

    def get(self, key: str) -> bytes | None:
        """取出 PNG 字节并刷新最近使用时间；没有时返回 None。"""
        name = self._entry_name(key)
        path = self._directory / name
        with self._lock:
            known = name in self._entries
            try:
                data = path.read_bytes()
            except OSError:
                if known:
                    old = self._entries.pop(name)
                    self._total -= old
                return None
            if not known:
                # 目录里已有、但不在索引里的条目（例如上一次运行留下的）。
                try:
                    mtime = path.stat().st_mtime_ns
                except OSError:
                    mtime = 0
                self._last_ts = max(self._last_ts, mtime)
                self._total += len(data)
            else:
                old = self._entries.get(name, 0)
                self._total += len(data) - old
            self._entries[name] = len(data)
            self._entries.move_to_end(name)
            self._touch_locked(name, self._next_ts_locked())
            return data

    def put(self, key: str, data: bytes) -> None:
        """写入并淘汰超出上限的条目。写入失败（磁盘满等）时静默忽略。"""
        data = bytes(data)
        name = self._entry_name(key)
        final_path = self._directory / name
        with self._lock:
            # 单条就超过上限：写进去也会被立即淘汰，直接放弃。
            if len(data) > self._limit:
                self._evict_locked()
                return
            try:
                self._directory.mkdir(parents=True, exist_ok=True)
                temp = tempfile.NamedTemporaryFile(
                    dir=self._directory,
                    prefix=".tmp-",
                    suffix=".part",
                    delete=False,
                )
            except Exception:
                return
            temp_path = Path(temp.name)
            try:
                temp.write(data)
                temp.close()
                try:
                    os.utime(temp_path, ns=(self._next_ts_locked(),) * 2)
                except OSError:
                    pass
                os.replace(temp_path, final_path)
            except Exception:
                try:
                    temp.close()
                except Exception:
                    pass
                try:
                    temp_path.unlink()
                except OSError:
                    pass
                return

            old = self._entries.pop(name, 0)
            self._total += len(data) - old
            self._entries[name] = len(data)
            self._entries.move_to_end(name)
            self._evict_locked()

    def size_bytes(self) -> int:
        """当前占用（设置页只读显示）。"""
        with self._lock:
            return self._total

    def clear(self) -> None:
        with self._lock:
            try:
                with os.scandir(self._directory) as iterator:
                    for entry in iterator:
                        if not entry.is_file(follow_symlinks=False):
                            continue
                        if entry.name.startswith(".tmp-") or entry.name.endswith(".png"):
                            try:
                                os.unlink(entry.path)
                            except OSError:
                                pass
            except OSError:
                pass
            self._rescan_locked()

    def set_limit_bytes(self, n: int) -> None:
        """改上限并立即淘汰超出部分。"""
        with self._lock:
            self._limit = max(0, int(n))
            self._evict_locked()
