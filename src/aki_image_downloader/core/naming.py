"""子文件夹命名、文件名合法性、冲突判定与执行计划（4.5、4.6）。

这里的函数在导入开始时（冲突检测阶段）运行，只读目标，不创建、不修改任何东西。
"""

from __future__ import annotations

from collections.abc import Callable
from pathlib import Path

from .cancel import CancelToken
from .models import (
    CaptureTime,
    InputSnapshot,
    PlanEntry,
    RawTime,
    SubfolderSetting,
)
from .target import TargetRoot

UNKNOWN_DATE_DIR = "未知日期"
MAX_NAME_BYTES = 255

# 目标文件系统类型（小写）→ 该文件系统上不合法的源文件名（4.6）
RESTRICTED_FS_TYPES: tuple[str, ...] = ("exfat", "ntfs", "ntfs3", "vfat", "fat", "fat32", "fat16", "msdos")
WINDOWS_RESERVED_NAMES: tuple[str, ...] = (
    "CON", "PRN", "AUX", "NUL",
    "COM1", "COM2", "COM3", "COM4", "COM5", "COM6", "COM7", "COM8", "COM9",
    "LPT1", "LPT2", "LPT3", "LPT4", "LPT5", "LPT6", "LPT7", "LPT8", "LPT9",
)


def validate_fixed_subfolder(name: str) -> str | None:
    """校验固定子文件夹名（4.5）。合法返回 None，否则返回原因。

    非空；不含 / \\ : * ? " < > | 和控制字符；不以点或空格开头或结尾；不超过 100 字节；
    不用 Windows 保留名（可带扩展名）。
    """
    raise NotImplementedError


def subfolder_rel_dir(subfolder: SubfolderSetting, capture: CaptureTime) -> str:
    """主文件的目标子目录，相对目标根，用 "/" 分隔；不使用子文件夹时返回 ""。

    按日期模式的预设格式见 DateFormat（YYYY/MM/DD 这类会得到多级目录）。
    未知日期：按日期模式 → "未知日期"；固定名称 → 固定名；不使用 → ""。
    """
    raise NotImplementedError


def invalid_name_reason(name: str, fs_type: str) -> str | None:
    """源文件名在目标文件系统上是否合法（4.6）。合法返回 None，否则返回原因。

    目标为 exFAT/NTFS/FAT 时，含 \\ / : * ? " < > | 或控制字符（0x00–0x1F）、以点或空格结尾、
    或是 Windows 保留名的文件名无法在目标上创建：跳过该文件，按失败报告，不改名。
    """
    raise NotImplementedError


def conflict_name(name: str, n: int) -> str:
    """给冲突的文件加后缀（4.6）：IMG_0001.JPG → IMG_0001_1.JPG（n 从 1 开始）。

    没有扩展名时直接加在末尾；复合扩展名（如 .tar.gz）不特殊处理，按最后一个点切分。
    """
    raise NotImplementedError


def build_plan(
    snapshot: InputSnapshot,
    target: TargetRoot,
    *,
    reader: Callable[[Path], RawTime | None] | None = None,
    on_progress: Callable[[int, int], None] | None = None,
    cancel: CancelToken | None = None,
) -> tuple[PlanEntry, ...]:
    """冲突检测与名字分配：按快照顺序给每个文件定下动作和最终目标名（4.6）。

    target 是已打开的 TargetRoot。reader(path) 读目标里已有文件的 EXIF/容器时间，
    只在同名或同名候选（_N）时调用；为 None 时视为读不到。
    on_progress(已处理数, 总数) 用于进度和取消。

    规则（详见 4.2、4.6）：
    - 文件名比较一律忽略大小写；目标里是否已有同名条目按 lstat 判断。
    - 已存在：同名的普通文件，大小相同且拍摄时间相同（只比 EXIF/容器时间，精确到秒，用原始值，
      不受时间偏移影响）；任一方没有拍摄时间时只比大小，标为"已存在（仅大小相同）"；
      开启哈希校验时改用内容哈希。满足则跳过。
    - 冲突：同名但不是同一个文件。新文件加 _1、_2… 后缀保留。改名的幂等：候选名里先遇到
      满足"已存在"的那个就按已存在跳过，不再往下找；否则取第一个空闲的候选名。
    - 同名条目不是普通文件（目录、符号链接、特殊文件）：按失败处理，不覆盖也不改名。
    - 本批内的重名：目标子文件夹的名字集合里还要加入本批已分配的目标名（含附属文件），
      忽略大小写；后处理的按冲突处理，_N 撞上同批另一个源文件的自然名时顺延。
    - 附属文件的目标名由主文件最终解析出的目标名派生（主文件改名时加同样的后缀）；
      目标里已有同名条目或本批内已被占用时跳过（SKIP_SIDECAR），不覆盖、不单独加后缀；
      主文件按失败处理时附属文件同样失败。
    - 分配时检查长度：原名、改名后的目标名和完整目标路径超过文件系统上限（单文件名 255 字节、
      路径上限）时按失败处理。
    - 目标文件系统区分大小写、且目标里同时存在仅大小写不同的两个同名文件时：先取精确匹配的那个
      做判定；仍有歧义则按失败处理。
    - 源文件名在目标文件系统上不合法时按失败处理。
    """
    raise NotImplementedError

