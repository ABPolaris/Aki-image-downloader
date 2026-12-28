"""附属文件的匹配与归属（4.2）。"""

from __future__ import annotations

from collections.abc import Callable, Mapping, Sequence
from dataclasses import dataclass
from pathlib import Path

from . import formats
from .models import FileEntry, MediaFile


@dataclass(frozen=True, slots=True)
class SidecarMatch:
    sidecar: FileEntry
    main: MediaFile


def _matches(sidecar_lower: str, sidecar_ext: str, main_name_lower: str) -> bool:
    # 写法一：主文件名.附属扩展名（IMG_1234.ARW.xmp）
    if sidecar_lower == f"{main_name_lower}.{sidecar_ext}":
        return True
    # 写法二：主文件名去掉主扩展名.附属扩展名（IMG_1234.XMP）
    main_ext = formats.extension_of(main_name_lower)
    if main_ext:
        stem = main_name_lower[: -(len(main_ext) + 1)]
        return sidecar_lower == f"{stem}.{sidecar_ext}"
    return False


def _candidates(sidecar_name: str, mains: Sequence[MediaFile]) -> list[MediaFile]:
    if not formats.is_sidecar_name(sidecar_name):
        return []
    sidecar_lower = sidecar_name.lower()
    sidecar_ext = formats.extension_of(sidecar_name).lower()
    found: list[MediaFile] = []
    seen_paths: set[Path] = set()
    for main in mains:
        if not _matches(sidecar_lower, sidecar_ext, main.name.lower()):
            continue
        if main.path in seen_paths:
            continue
        seen_paths.add(main.path)
        found.append(main)
    # 稳定排序：优先级相同时保持传入顺序
    found.sort(key=lambda main: formats.main_priority(main.kind, main.name))
    return found


def candidate_mains(sidecar_name: str, mains_in_dir: Mapping[str, MediaFile]) -> list[MediaFile]:
    """返回附属文件的候选主文件，按固定优先级排序。

    mains_in_dir：同一目录下主文件的 {小写文件名: MediaFile}。
    匹配忽略大小写，两种写法："主文件名.附属扩展名"（IMG_1234.ARW.xmp）和
    "主文件名去掉主扩展名.附属扩展名"（IMG_1234.XMP）。
    优先级：RAW 优先，其次视频，最后其他图片；同一类别内按 formats 清单的先后顺序
    （用 formats.main_priority）。
    """
    return _candidates(sidecar_name, list(mains_in_dir.values()))


def assign_sidecars(
    mains: Sequence[MediaFile],
    sidecars: Sequence[FileEntry],
    in_scope: Callable[[MediaFile], bool] | set[MediaFile],
) -> list[SidecarMatch]:
    """为每个附属文件选一个主文件（4.2）。

    一个附属文件只跟随一个主文件、只导入一次。候选主文件有多个时，按 candidate_mains 的优先级
    取第一个在 in_scope 内的；都不在范围内就不导入（不返回）。
    没有主文件的孤立附属文件不返回，调用方把它们计入非媒体文件。
    返回顺序跟随 sidecars 的顺序。
    """
    if callable(in_scope):
        allowed = in_scope
    else:
        in_scope_set = set(in_scope)
        allowed = in_scope_set.__contains__

    mains_by_dir: dict[Path, list[MediaFile]] = {}
    for main in mains:
        mains_by_dir.setdefault(main.path.parent, []).append(main)

    matches: list[SidecarMatch] = []
    seen_paths: set[Path] = set()
    for sidecar in sidecars:
        # 同一个附属文件只导入一次
        if sidecar.path in seen_paths:
            continue
        seen_paths.add(sidecar.path)
        dir_mains = mains_by_dir.get(sidecar.path.parent, ())
        for main in _candidates(sidecar.name, dir_mains):
            if allowed(main):
                matches.append(SidecarMatch(sidecar=sidecar, main=main))
                break
    return matches


def count_orphans(mains: Sequence[MediaFile], sidecars: Sequence[FileEntry]) -> int:
    """没有任何候选主文件的附属文件个数。"""
    mains_by_dir: dict[Path, list[MediaFile]] = {}
    for main in mains:
        mains_by_dir.setdefault(main.path.parent, []).append(main)

    count = 0
    for sidecar in sidecars:
        dir_mains = mains_by_dir.get(sidecar.path.parent, ())
        if not _candidates(sidecar.name, dir_mains):
            count += 1
    return count
