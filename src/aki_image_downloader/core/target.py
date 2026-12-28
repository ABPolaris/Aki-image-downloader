"""目标路径的校验与写入时绑定（4.5）。

三条防线：
- 逐级校验：从目标根开始逐级打开目录（不跟随符号链接），每打开一级都校验它与目标卷是同一个文件系统，
  通过后才创建下一级。
- 写入时绑定：导入全程持有目标根目录的句柄；每次创建目录、创建临时文件、改名之前再校验一次，
  不一致立即中止整批。
- 目标卷标识：设置目标时记下，导入开始前、启动时、目标卷挂载或拔出时重新解析并比对。
"""

from __future__ import annotations

import os
from dataclasses import dataclass
from pathlib import Path

from .models import SourceDevice, TargetStatus, VolumeIdentity


class TargetError(Exception):
    """目标目录相关的错误基类。"""


class TargetLostError(TargetError):
    """目标卷不可访问，或当前目录与目标卷不在同一个文件系统：导入应立即中止整批（4.5、4.7）。"""


class TargetDirError(TargetError):
    """某一级目录是符号链接、嵌套挂载点或与目标卷不在同一文件系统：要写入该目录的文件按失败处理（4.5）。"""


class NameOccupiedError(TargetError):
    """落盘时目标名已被别的程序占用：该文件按失败处理，删除临时文件，不临时改名（4.6）。"""


def identify_volume(path: Path) -> VolumeIdentity | None:
    """path 所在文件系统的标识：取最深的已存在祖先目录所在的文件系统（mounts.find_mount）。

    UUID 缺失或全 0 时 total_bytes 记总容量，否则为 None。
    实现上委托给 devices.volume_identity（在里面按需延迟导入 devices，测试里可以
    monkeypatch devices.volume_identity）。
    """
    raise NotImplementedError


def volume_matches(expected: VolumeIdentity, actual: VolumeIdentity) -> bool:
    """比较两个目标卷标识（挂载点、文件系统类型、UUID、卷标；UUID 缺失时再比总容量）。"""
    raise NotImplementedError


def check_target(
    path: Path,
    expected: VolumeIdentity | None,
    source: SourceDevice | None = None,
) -> TargetStatus:
    """校验目标目录（4.5）。用于设置目标时、导入开始前、启动时、目标卷挂载或拔出时。

    依次判断：目录本身是符号链接 → IS_SYMLINK；与来源同一分区（按块设备）→ SAME_AS_SOURCE；
    卷标识与 expected 不一致 → NOT_MOUNTED（当前路径不在任何有效卷上）或 CHANGED（换了盘）；
    不可写 → NOT_WRITABLE。expected 为 None 表示还没设置过目标，不比较卷标识。
    本函数不创建任何目录。
    """
    raise NotImplementedError


@dataclass(frozen=True, slots=True)
class DirHandle:
    """目标根下的一个已打开目录。"""

    fd: int
    rel_dir: str  # 相对目标根，"" 表示目标根本身
    path: Path  # 绝对路径，仅用于报错和报告


class TargetRoot:
    """导入期间持有的目标根目录（4.5 写入时绑定）。

    用作上下文管理器：open() 打开目标根句柄并校验它与 volume 是同一个文件系统，
    close() 关闭。list_dir / stat / path_of 只读，不创建任何东西；
    ensure_dir / create_temp / finalize 是写入，每次操作前都重新校验当前目录与目标卷是同一文件系统。
    """

    def __init__(self, root: Path, volume: VolumeIdentity) -> None:
        raise NotImplementedError

    def __enter__(self) -> TargetRoot:
        raise NotImplementedError

    def __exit__(self, *exc: object) -> None:
        raise NotImplementedError

    def open(self) -> None:
        """打开目标根目录句柄。目标根不存在时连同父目录一起创建；是符号链接、不在 volume 上或不可写时抛 TargetError。"""
        raise NotImplementedError

    def close(self) -> None:
        raise NotImplementedError

    def is_valid(self) -> bool:
        """目标根是否仍在、且与目标卷是同一个文件系统（供界面轮询）。"""
        raise NotImplementedError

    def list_dir(self, rel_dir: str) -> dict[str, os.stat_result] | None:
        """列出子目录里的条目：{实际文件名: lstat 结果}（目录、符号链接、特殊文件也在内）。

        目录不存在时返回 None。rel_dir 的任何一级是符号链接或不在目标卷上时也返回 None，
        绝不跟随、绝不进入别的文件系统。
        """
        raise NotImplementedError

    def stat(self, rel_dir: str, name: str) -> os.stat_result | None:
        """子目录里某个名字的 lstat 结果；不存在时返回 None。"""
        raise NotImplementedError

    def path_of(self, rel_dir: str, name: str) -> Path:
        """子目录里某个名字的绝对路径（只用于读取目标里已有的文件：EXIF、哈希）。"""
        raise NotImplementedError

    def ensure_dir(self, rel_dir: str) -> DirHandle:
        """逐级校验并创建子目录，返回已打开的目录句柄。

        从目标根开始逐级打开（不跟随符号链接），每级校验与目标卷同一文件系统，通过后才创建下一级。
        任何一级是符号链接、嵌套挂载点或与目标卷不在同一文件系统时抛 TargetDirError；
        目标卷整体不可访问时抛 TargetLostError。
        """
        raise NotImplementedError

    def create_temp(self, rel_dir: str, temp_name: str) -> int:
        """在子目录里独占创建临时文件，返回可写 fd。rel_dir 必须已经 ensure_dir 过。"""
        raise NotImplementedError

    def remove_temp(self, rel_dir: str, temp_name: str) -> None:
        """删除临时文件；不存在时忽略。"""
        raise NotImplementedError

    def finalize(self, rel_dir: str, temp_name: str, final_name: str) -> None:
        """把临时文件用不覆盖的原子操作改成正式文件名，然后对所在目录 fsync（4.6、4.7）。

        目标名已被占用时抛 NameOccupiedError，临时文件保持原样，由调用方删除。
        """
        raise NotImplementedError

    def free_bytes(self) -> int:
        """目标卷的剩余空间。"""
        raise NotImplementedError
