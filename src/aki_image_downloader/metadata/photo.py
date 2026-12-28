"""照片的 EXIF 时间（4.3）。

GExiv2 为主（进程内，快），exiftool 兜底（格式覆盖最全）。
注意：GExiv2 要先 gi.require_version("GExiv2", "0.10") 再导入。
只读，不修改文件。
"""

from __future__ import annotations

from collections.abc import Mapping, Sequence
from pathlib import Path

from ..core.models import RawTime


def read_photo_time(path: Path) -> RawTime | None:
    """读单个照片文件的 EXIF 时间：DateTimeOriginal，其次 CreateDate（DateTimeDigitized）。

    没有可用标签时返回 None。不用 ModifyDate。RawTime.text 是原始字符串。
    """
    raise NotImplementedError


def read_photo_times(paths: Sequence[Path]) -> Mapping[Path, RawTime]:
    """并行读取多个照片文件；读不到的文件不出现在结果里。"""
    raise NotImplementedError

