"""附属文件的匹配与归属（4.2）。"""

from __future__ import annotations

from collections.abc import Callable, Mapping, Sequence
from dataclasses import dataclass

from .models import FileEntry, MediaFile


@dataclass(frozen=True, slots=True)
class SidecarMatch:
    sidecar: FileEntry
    main: MediaFile


def candidate_mains(sidecar_name: str, mains_in_dir: Mapping[str, MediaFile]) -> list[MediaFile]:
    """返回附属文件的候选主文件，按固定优先级排序。

    mains_in_dir：同一目录下主文件的 {小写文件名: MediaFile}。
    匹配忽略大小写，两种写法："主文件名.附属扩展名"（IMG_1234.ARW.xmp）和
    "主文件名去掉主扩展名.附属扩展名"（IMG_1234.XMP）。
    优先级：RAW 优先，其次视频，最后其他图片；同一类别内按 formats 清单的先后顺序
    （用 formats.main_priority）。
    """
    raise NotImplementedError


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
    raise NotImplementedError


def count_orphans(mains: Sequence[MediaFile], sidecars: Sequence[FileEntry]) -> int:
    """没有任何候选主文件的附属文件个数。"""
    raise NotImplementedError

