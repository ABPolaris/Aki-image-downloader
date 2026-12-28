"""扫描缓存（4.1）。

存每个设备一份：媒体文件的相对路径、大小、mtime、原始时间戳字符串及其来源。
不存派生结果。位置：$XDG_CACHE_HOME/aki-image-downloader/scan/<设备键>.json。
"""

from __future__ import annotations

import json
import os
import tempfile
import urllib.parse
from collections.abc import Iterable, Sequence
from dataclasses import dataclass
from pathlib import Path

from . import paths
from .models import DeviceCacheMode, RawTime, SourceDevice, TimeSource

MAX_TOTAL_BYTES = 50 * 1024 * 1024
MAX_DEVICES = 10

_CACHE_VERSION = 1


@dataclass(frozen=True, slots=True)
class CacheEntry:
    rel_path: str
    size: int
    mtime_ns: int
    raw_time: RawTime


def cache_mode_for(source: SourceDevice, online: Sequence[SourceDevice]) -> DeviceCacheMode:
    """决定 source 当前用哪份缓存（4.1、4.8）。

    没有其他同身份（identity_key 相同）的设备在线：persistent=True，key=identity_key()。
    有：persistent=False，key=block_device（会话内隔离，不读写持久缓存）。
    """
    identity = source.identity_key()
    for other in online:
        if other.block_device == source.block_device:
            continue
        if other.identity_key() == identity:
            return DeviceCacheMode(key=source.block_device, persistent=False)
    return DeviceCacheMode(key=identity, persistent=True)


class ScanCache:
    """持久扫描缓存，按设备键存取。

    load 时逐条校验：路径、大小、mtime 都没变的条目由调用方复用；载入时无法校验的（缺字段、
    类型不对）条目丢弃。save 原子写入。enforce_limits 按最近使用时间淘汰：总量不超过 50 MB，
    最多保留最近用过的 10 个设备。
    """

    def __init__(self, directory: Path | None = None) -> None:
        self._directory = (
            Path(directory) if directory is not None else paths.scan_cache_dir()
        )

    @property
    def directory(self) -> Path:
        """缓存目录。"""
        return self._directory

    def _path_for(self, key: str) -> Path:
        # 设备键正常是十六进制哈希；转义掉路径分隔符等，避免键被当成路径。
        safe = urllib.parse.quote(key, safe="")
        return self._directory / f"{safe}.json"

    def load(self, key: str) -> dict[str, CacheEntry]:
        """返回 {rel_path: CacheEntry}；没有缓存时返回空字典。"""
        path = self._path_for(key)
        try:
            text = path.read_text(encoding="utf-8", errors="surrogateescape")
        except OSError:
            return {}
        try:
            data = json.loads(text)
        except (ValueError, TypeError):
            return {}
        if isinstance(data, dict):
            raw_entries = data.get("entries")
        elif isinstance(data, list):
            raw_entries = data
        else:
            return {}
        if not isinstance(raw_entries, list):
            return {}

        entries: dict[str, CacheEntry] = {}
        for item in raw_entries:
            entry = _entry_from_dict(item)
            if entry is not None:
                entries[entry.rel_path] = entry
        try:
            # 用 mtime 表示最近使用时间，enforce_limits 据此淘汰。
            os.utime(path, None)
        except OSError:
            pass
        return entries

    def save(self, key: str, entries: Iterable[CacheEntry]) -> None:
        path = self._path_for(key)
        payload = {
            "version": _CACHE_VERSION,
            "entries": [_entry_to_dict(entry) for entry in entries],
        }
        # ensure_ascii=True：文件名里的 surrogateescape 字符也能安全写出并原样读回。
        text = json.dumps(payload, ensure_ascii=True, separators=(",", ":")) + "\n"
        self._directory.mkdir(parents=True, exist_ok=True)
        fd, temp_name = tempfile.mkstemp(
            prefix=f".{path.name}.",
            suffix=".tmp",
            dir=self._directory,
        )
        try:
            with os.fdopen(fd, "w", encoding="utf-8") as handle:
                handle.write(text)
                handle.flush()
                os.fsync(handle.fileno())
            os.replace(temp_name, path)
        except BaseException:
            try:
                os.unlink(temp_name)
            except OSError:
                pass
            raise

    def clear(self) -> None:
        """清除全部扫描缓存（设置页的"清除扫描缓存"）。"""
        try:
            with os.scandir(self._directory) as entries:
                for entry in entries:
                    try:
                        if entry.is_file(follow_symlinks=False) or entry.is_symlink():
                            os.unlink(entry.path)
                    except OSError:
                        continue
        except OSError:
            return

    def enforce_limits(self) -> None:
        """总量不超过 50 MB，最多保留最近用过的 10 个设备。"""
        files: list[tuple[int, int, str]] = []
        try:
            with os.scandir(self._directory) as entries:
                for entry in entries:
                    if not entry.name.endswith(".json"):
                        continue
                    try:
                        stat = entry.stat(follow_symlinks=False)
                    except OSError:
                        continue
                    if not os.path.isfile(entry.path):
                        continue
                    files.append((stat.st_mtime_ns, stat.st_size, entry.path))
        except OSError:
            return
        # 最近使用的在前；相同时间按路径排一下，结果稳定。
        files.sort(key=lambda item: (item[0], item[2]), reverse=True)
        kept_count = 0
        kept_bytes = 0
        for _mtime, size, path in files:
            if kept_count >= MAX_DEVICES or kept_bytes + size > MAX_TOTAL_BYTES:
                try:
                    os.unlink(path)
                except OSError:
                    pass
                continue
            kept_count += 1
            kept_bytes += size


def _entry_to_dict(entry: CacheEntry) -> dict[str, object]:
    raw = entry.raw_time
    return {
        "rel_path": entry.rel_path,
        "size": entry.size,
        "mtime_ns": entry.mtime_ns,
        "raw_time": {
            "source": raw.source.value,
            "text": raw.text,
            "offset": raw.offset,
            "field": raw.field,
        },
    }


def _optional_str(value: object) -> tuple[bool, str | None]:
    """可空字符串字段：返回 (是否合法, 值)。"""
    if value is None:
        return True, None
    if isinstance(value, str):
        return True, value
    return False, None


def _entry_from_dict(value: object) -> CacheEntry | None:
    """逐条校验；缺字段或类型不对时返回 None。"""
    if not isinstance(value, dict):
        return None
    rel_path = value.get("rel_path")
    size = value.get("size")
    mtime_ns = value.get("mtime_ns")
    raw = value.get("raw_time")
    if not isinstance(rel_path, str):
        return None
    if isinstance(size, bool) or not isinstance(size, int) or size < 0:
        return None
    if isinstance(mtime_ns, bool) or not isinstance(mtime_ns, int):
        return None
    if not isinstance(raw, dict):
        return None
    source_text = raw.get("source")
    if not isinstance(source_text, str):
        return None
    try:
        source = TimeSource(source_text)
    except ValueError:
        return None
    if "text" not in raw or "offset" not in raw or "field" not in raw:
        return None
    ok_text, text = _optional_str(raw.get("text"))
    ok_offset, offset = _optional_str(raw.get("offset"))
    ok_field, field = _optional_str(raw.get("field"))
    if not (ok_text and ok_offset and ok_field):
        return None
    return CacheEntry(
        rel_path=rel_path,
        size=size,
        mtime_ns=mtime_ns,
        raw_time=RawTime(source=source, text=text, offset=offset, field=field),
    )
