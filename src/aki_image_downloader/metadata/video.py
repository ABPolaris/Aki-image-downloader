"""视频容器创建时间（4.3）。

用 exiftool 读：DateTimeOriginal、CreateDate、MediaCreateDate 依次取第一个有且合法的。
偏移信息看与选中字段对应的标签（DateTimeOriginal→OffsetTimeOriginal，
CreateDate→OffsetTimeDigitized，MediaCreateDate→OffsetTime）；这些都没有时再看自带偏移的
QuickTime ©day。

RawTime 的约定：
- text：选中字段的原始时间字符串（可能自带偏移后缀，如 "+08:00"）。
- offset：容器带偏移信息时为偏移值（非 None）；没有任何偏移信息时为 None，
  此时 text 是按 UTC 标注的时间。不要用 mtime 去判别属于哪一种。
- field：选中的标签名。
其他容器（MTS、AVI、MKV、MXF 等）按同一条规则取 exiftool 能读到的时间字段和偏移标签；
读不到就返回 None，由调用方走文件名日期、mtime。
"""

from __future__ import annotations

from collections.abc import Callable, Mapping, Sequence
from pathlib import Path

from ..core.cancel import CancelToken
from ..core.models import RawTime


def read_video_time(path: Path) -> RawTime | None:
    """读单个视频文件的容器创建时间。"""
    raise NotImplementedError


def read_video_times(
    paths: Sequence[Path],
    *,
    on_progress: Callable[[int, int], None] | None = None,
    cancel: CancelToken | None = None,
) -> Mapping[Path, RawTime]:
    """用 exiftool 的批量模式读多个视频文件；读不到的文件不出现在结果里。

    文件很多时仍要有进度和取消。取消时抛 core.cancel.Cancelled。
    """
    raise NotImplementedError

