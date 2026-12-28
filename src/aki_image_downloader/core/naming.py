"""子文件夹命名、文件名合法性、冲突判定与执行计划（4.5、4.6）。

这里的函数在导入开始时（冲突检测阶段）运行，只读目标，不创建、不修改任何东西。
"""

from __future__ import annotations

import os
import stat
from collections.abc import Callable
from dataclasses import dataclass
from pathlib import Path

from . import capture_time, formats, fsops
from .cancel import CancelToken
from .models import (
    CaptureTime,
    DateFormat,
    InputSnapshot,
    MediaKind,
    PlanAction,
    PlanEntry,
    RawTime,
    SnapshotItem,
    SubfolderMode,
    SubfolderSetting,
    TimeOffsetSetting,
    TimeSource,
)
from .target import TargetRoot

UNKNOWN_DATE_DIR = "未知日期"
MAX_NAME_BYTES = 255
MAX_PATH_BYTES = 4095

# 目标文件系统类型（小写）→ 该文件系统上不合法的源文件名（4.6）
RESTRICTED_FS_TYPES: tuple[str, ...] = (
    "exfat", "ntfs", "ntfs3", "vfat", "fat", "fat32", "fat16", "msdos", "fuseblk",
)
WINDOWS_RESERVED_NAMES: tuple[str, ...] = (
    "CON", "PRN", "AUX", "NUL",
    "COM1", "COM2", "COM3", "COM4", "COM5", "COM6", "COM7", "COM8", "COM9",
    "LPT1", "LPT2", "LPT3", "LPT4", "LPT5", "LPT6", "LPT7", "LPT8", "LPT9",
)

_FORBIDDEN_NAME_CHARS = frozenset('/\\:*?"<>|')
_RESERVED_UPPER = frozenset(WINDOWS_RESERVED_NAMES)


def _byte_len(text: str) -> int:
    return len(text.encode("utf-8", "surrogateescape"))


def _stem(name: str) -> str:
    """去掉最后一个扩展名；没有扩展名（含以点开头且只有一个点的隐藏文件）时返回原名。"""
    dot = name.rfind(".")
    if dot <= 0 or dot == len(name) - 1:
        return name
    return name[:dot]


def _reserved_base(name: str) -> str:
    """Windows 保留名判断用的基名：第一个点之前的部分（Windows 忽略末尾空格）。"""
    return name.split(".", 1)[0].rstrip(" ").upper()


def validate_fixed_subfolder(name: str) -> str | None:
    """校验固定子文件夹名（4.5）。合法返回 None，否则返回原因。

    非空；不含 / \\ : * ? " < > | 和控制字符；不以点或空格开头或结尾；不超过 100 字节；
    不用 Windows 保留名（可带扩展名）。
    """
    if not name:
        return "名称不能为空"
    if _byte_len(name) > 100:
        return "名称不能超过 100 字节"
    for char in name:
        if char in _FORBIDDEN_NAME_CHARS:
            return f"名称不能包含字符“{char}”"
        if ord(char) < 0x20 or ord(char) == 0x7F:
            return "名称不能包含控制字符"
    if name[0] in ". " or name[-1] in ". ":
        return "名称不能以点或空格开头或结尾"
    if _reserved_base(name) in _RESERVED_UPPER:
        return "名称不能使用 Windows 保留名"
    return None


def subfolder_rel_dir(subfolder: SubfolderSetting, capture: CaptureTime) -> str:
    """主文件的目标子目录，相对目标根，用 "/" 分隔；不使用子文件夹时返回 ""。

    按日期模式的预设格式见 DateFormat（YYYY/MM/DD 这类会得到多级目录）。
    未知日期：按日期模式 → "未知日期"；固定名称 → 固定名；不使用 → ""。
    """
    if subfolder.mode is SubfolderMode.NONE:
        return ""
    if subfolder.mode is SubfolderMode.FIXED:
        return subfolder.fixed_name
    if subfolder.mode is not SubfolderMode.BY_DATE:
        return ""
    value = capture.value
    if value is None:
        return UNKNOWN_DATE_DIR
    year = f"{value.year:04d}"
    month = f"{value.month:02d}"
    day = f"{value.day:02d}"
    date_format = subfolder.date_format
    if date_format is DateFormat.YMD_DASH:
        return f"{year}-{month}-{day}"
    if date_format is DateFormat.YMD_SLASH:
        return f"{year}/{month}/{day}"
    if date_format is DateFormat.YM_DASH:
        return f"{year}-{month}"
    if date_format is DateFormat.YM_SLASH:
        return f"{year}/{month}"
    if date_format is DateFormat.YEAR:
        return year
    raise ValueError(f"未知的日期格式：{date_format!r}")


def invalid_name_reason(name: str, fs_type: str) -> str | None:
    """源文件名在目标文件系统上是否合法（4.6）。合法返回 None，否则返回原因。

    目标为 exFAT/NTFS/FAT 时，含 \\ / : * ? " < > | 或控制字符（0x00–0x1F）、以点或空格结尾、
    或是 Windows 保留名的文件名无法在目标上创建：跳过该文件，按失败报告，不改名。
    """
    if fs_type.strip().casefold() not in RESTRICTED_FS_TYPES:
        return None
    for char in name:
        if char in _FORBIDDEN_NAME_CHARS:
            return f"文件名包含目标文件系统不允许的字符“{char}”"
        if ord(char) < 0x20:
            return "文件名包含控制字符"
    if name.endswith(".") or name.endswith(" "):
        return "文件名不能以点或空格结尾"
    base = _reserved_base(name)
    if base in _RESERVED_UPPER:
        return f"文件名使用了 Windows 保留名“{base}”"
    return None


def conflict_name(name: str, n: int) -> str:
    """给冲突的文件加后缀（4.6）：IMG_0001.JPG → IMG_0001_1.JPG（n 从 1 开始）。

    没有扩展名时直接加在末尾；复合扩展名（如 .tar.gz）不特殊处理，按最后一个点切分。
    """
    dot = name.rfind(".")
    if dot <= 0 or dot == len(name) - 1:
        return f"{name}_{n}"
    return f"{name[:dot]}_{n}{name[dot:]}"


# ---------------------------------------------------------------- 执行计划

_JUDGE_EXISTS = "exists"
_JUDGE_SIZE_ONLY = "exists_size_only"
_JUDGE_CONFLICT = "conflict"
_JUDGE_FAIL = "fail"

_AMBIGUOUS = object()  # lookup 的特殊返回值：目标里多个仅大小写不同的同名条目，且没有精确匹配


@dataclass(slots=True)
class _DirIndex:
    entries: dict[str, os.stat_result]
    by_lower: dict[str, list[str]]


@dataclass(slots=True)
class _MainOutcome:
    action: PlanAction
    final_name: str | None
    suffix: int  # 加的后缀编号；0 表示没改名
    reason: str = ""


def _derive_sidecar_name(main_name: str, sidecar_name: str, suffix: int) -> str:
    """主文件改了 _N 名时，附属文件在对应的基名上加同样的后缀（4.2）。"""
    if suffix == 0:
        return sidecar_name
    sidecar_stem = _stem(sidecar_name)
    tail = sidecar_name[len(sidecar_stem) :]
    main_stem = _stem(main_name)
    if sidecar_stem.casefold() == main_name.casefold():
        # 写法一：主文件名.附属扩展名，后缀加在主扩展名之前
        return conflict_name(main_name, suffix) + tail
    if sidecar_stem.casefold() == main_stem.casefold():
        # 写法二：主文件名去掉主扩展名.附属扩展名，后缀加在主文件名基名末尾
        return f"{main_stem}_{suffix}{tail}"
    # 不应发生；保守地按附属文件自己的扩展名加后缀
    return conflict_name(sidecar_name, suffix)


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
    fs_type = snapshot.target_volume.fs_type
    hash_verify = snapshot.hash_verify
    total = len(snapshot.items)

    dir_indexes: dict[str, _DirIndex] = {}
    assigned: dict[str, set[str]] = {}
    # 本批另一个源文件的自然名：_N 候选名撞上它们时要顺延
    reserved: dict[str, set[str]] = {}
    for item in snapshot.items:
        reserved.setdefault(item.dest_rel_dir, set()).add(item.file.name.lower())

    source_hash_cache: dict[Path, tuple[str | None, str | None]] = {}
    target_hash_cache: dict[str, tuple[str | None, str | None]] = {}
    reader_cache: dict[Path, RawTime | None] = {}
    main_outcomes: dict[Path, _MainOutcome] = {}

    def dir_index(rel_dir: str) -> _DirIndex:
        cached = dir_indexes.get(rel_dir)
        if cached is not None:
            return cached
        entries = target.list_dir(rel_dir) or {}
        by_lower: dict[str, list[str]] = {}
        for name in entries:
            by_lower.setdefault(name.lower(), []).append(name)
        index = _DirIndex(entries=entries, by_lower=by_lower)
        dir_indexes[rel_dir] = index
        return index

    def lookup(index: _DirIndex, name: str) -> str | object | None:
        """按忽略大小写查找目标条目；精确匹配优先，多个变体且无精确匹配时返回 _AMBIGUOUS。"""
        variants = index.by_lower.get(name.lower())
        if not variants:
            return None
        if len(variants) == 1:
            return variants[0]
        if name in index.entries:
            return name
        return _AMBIGUOUS

    def source_hash(file) -> tuple[str | None, str | None]:
        cached = source_hash_cache.get(file.path)
        if cached is not None:
            return cached
        try:
            digest = fsops.hash_file(file.path, cancel=cancel)
        except OSError as exc:
            result = (None, str(exc))
        else:
            result = (digest, None)
        source_hash_cache[file.path] = result
        return result

    def target_hash(rel_dir: str, name: str) -> tuple[str | None, str | None]:
        path = target.path_of(rel_dir, name)
        key = os.fspath(path)
        cached = target_hash_cache.get(key)
        if cached is not None:
            return cached
        try:
            digest = fsops.hash_file(path, cancel=cancel)
        except OSError as exc:
            result = (None, str(exc))
        else:
            result = (digest, None)
        target_hash_cache[key] = result
        return result

    def source_meta_time(file) -> object | None:
        raw = file.raw_time
        if raw.source not in (TimeSource.EXIF, TimeSource.CONTAINER):
            return None
        resolved = capture_time.resolve(
            raw,
            name=file.name,
            mtime_ns=file.mtime_ns,
            kind=file.kind,
            offset=TimeOffsetSetting(),
        )
        if resolved.value is None or resolved.source not in (
            TimeSource.EXIF,
            TimeSource.CONTAINER,
        ):
            return None
        return resolved.value.replace(microsecond=0)

    def target_meta_time(
        raw: RawTime | None,
        name: str,
        st: os.stat_result,
        fallback_kind: MediaKind,
    ):
        if raw is None or raw.source not in (TimeSource.EXIF, TimeSource.CONTAINER):
            return None
        kind = formats.classify(name) or fallback_kind
        resolved = capture_time.resolve(
            raw,
            name=name,
            mtime_ns=st.st_mtime_ns,
            kind=kind,
            offset=TimeOffsetSetting(),
        )
        if resolved.value is None or resolved.source not in (
            TimeSource.EXIF,
            TimeSource.CONTAINER,
        ):
            return None
        return resolved.value.replace(microsecond=0)

    def target_raw_time(rel_dir: str, name: str) -> RawTime | None:
        path = target.path_of(rel_dir, name)
        if path in reader_cache:
            return reader_cache[path]
        raw: RawTime | None = None
        if reader is not None:
            try:
                raw = reader(path)
            except Exception:
                # 读取器出问题不能让整批计划失败，按读不到时间处理
                raw = None
        reader_cache[path] = raw
        return raw

    def judge(
        file,
        rel_dir: str,
        actual_name: str,
        st: os.stat_result,
        source_time,
    ) -> tuple[str, str]:
        """判断目标里同名普通文件与源文件的关系。"""
        if hash_verify:
            source_digest, source_error = source_hash(file)
            if source_error is not None:
                return _JUDGE_FAIL, f"读取源文件失败：{source_error}"
            target_digest, target_error = target_hash(rel_dir, actual_name)
            if target_error is not None:
                return _JUDGE_FAIL, f"读取目标文件失败：{target_error}"
            if source_digest == target_digest:
                return _JUDGE_EXISTS, "已存在（内容哈希相同）"
            return _JUDGE_CONFLICT, ""
        if st.st_size != file.size:
            return _JUDGE_CONFLICT, ""
        if source_time is None:
            return _JUDGE_SIZE_ONLY, "已存在（仅大小相同）"
        raw = target_raw_time(rel_dir, actual_name)
        target_time = target_meta_time(raw, actual_name, st, file.kind)
        if target_time is None:
            return _JUDGE_SIZE_ONLY, "已存在（仅大小相同）"
        if source_time == target_time:
            return _JUDGE_EXISTS, "已存在"
        return _JUDGE_CONFLICT, ""

    def name_problem(rel_dir: str, name: str) -> str | None:
        reason = invalid_name_reason(name, fs_type)
        if reason is not None:
            return reason
        if _byte_len(name) > MAX_NAME_BYTES:
            return f"文件名超过 {MAX_NAME_BYTES} 字节"
        if _byte_len(os.fspath(target.path_of(rel_dir, name))) > MAX_PATH_BYTES:
            return f"完整目标路径超过 {MAX_PATH_BYTES} 字节"
        return None

    def assign(rel_dir: str, name: str) -> None:
        assigned.setdefault(rel_dir, set()).add(name.lower())

    def fail_entry(item: SnapshotItem, reason: str) -> PlanEntry:
        return PlanEntry(item=item, action=PlanAction.FAIL, reason=reason)

    def make_copy(
        item: SnapshotItem,
        rel_dir: str,
        final_name: str,
        suffix: int,
        *,
        action: PlanAction = PlanAction.COPY,
        reason: str = "",
        renamed: bool | None = None,
    ) -> PlanEntry:
        assign(rel_dir, final_name)
        if renamed is None:
            renamed = final_name != item.file.name
        return PlanEntry(
            item=item,
            action=action,
            dest_name=final_name,
            renamed=renamed,
            reason=reason,
        )

    def choose_candidate(
        item: SnapshotItem,
        file,
        rel_dir: str,
        natural: str,
        index: _DirIndex,
        source_time,
    ) -> PlanEntry:
        reserved_names = reserved.get(rel_dir, set())
        assigned_names = assigned.setdefault(rel_dir, set())
        n = 1
        while True:
            candidate = conflict_name(natural, n)
            problem = name_problem(rel_dir, candidate)
            if problem is not None:
                return fail_entry(item, problem)
            found = lookup(index, candidate)
            if found is _AMBIGUOUS:
                return fail_entry(
                    item, "目标里同时存在多个仅大小写不同的同名条目，无法判断"
                )
            if found is not None:
                st = index.entries[found]  # type: ignore[index]
                if not stat.S_ISREG(st.st_mode):
                    n += 1
                    continue
                result, reason = judge(file, rel_dir, found, st, source_time)
                if result == _JUDGE_FAIL:
                    return fail_entry(item, reason)
                if result in (_JUDGE_EXISTS, _JUDGE_SIZE_ONLY):
                    action = (
                        PlanAction.SKIP_EXISTS
                        if result == _JUDGE_EXISTS
                        else PlanAction.SKIP_EXISTS_SIZE_ONLY
                    )
                    return make_copy(
                        item,
                        rel_dir,
                        candidate,
                        n,
                        action=action,
                        reason=reason,
                        renamed=True,
                    )
                n += 1
                continue
            if candidate.lower() in assigned_names or candidate.lower() in reserved_names:
                n += 1
                continue
            return make_copy(item, rel_dir, candidate, n, renamed=True)

    results: list[PlanEntry] = []
    for position, item in enumerate(snapshot.items):
        if cancel is not None:
            cancel.check()

        if not item.is_sidecar:
            file = item.file
            rel_dir = item.dest_rel_dir
            natural = file.name
            problem = name_problem(rel_dir, natural)
            if problem is not None:
                entry = fail_entry(item, problem)
                main_outcomes[file.path] = _MainOutcome(
                    action=PlanAction.FAIL,
                    final_name=None,
                    suffix=0,
                    reason=problem,
                )
                results.append(entry)
                if on_progress is not None:
                    on_progress(position + 1, total)
                continue

            index = dir_index(rel_dir)
            assigned_names = assigned.setdefault(rel_dir, set())
            source_time = None if hash_verify else source_meta_time(file)
            found = lookup(index, natural)
            entry: PlanEntry | None = None

            if found is _AMBIGUOUS:
                reason = "目标里同时存在多个仅大小写不同的同名条目，无法判断"
                entry = fail_entry(item, reason)
                main_outcomes[file.path] = _MainOutcome(
                    action=PlanAction.FAIL, final_name=None, suffix=0, reason=reason
                )
            elif found is not None:
                st = index.entries[found]
                if not stat.S_ISREG(st.st_mode):
                    reason = "目标名被占用"
                    entry = fail_entry(item, reason)
                    main_outcomes[file.path] = _MainOutcome(
                        action=PlanAction.FAIL,
                        final_name=None,
                        suffix=0,
                        reason=reason,
                    )
                else:
                    result, reason = judge(file, rel_dir, found, st, source_time)
                    if result == _JUDGE_FAIL:
                        entry = fail_entry(item, reason)
                        main_outcomes[file.path] = _MainOutcome(
                            action=PlanAction.FAIL,
                            final_name=None,
                            suffix=0,
                            reason=reason,
                        )
                    elif result in (_JUDGE_EXISTS, _JUDGE_SIZE_ONLY):
                        action = (
                            PlanAction.SKIP_EXISTS
                            if result == _JUDGE_EXISTS
                            else PlanAction.SKIP_EXISTS_SIZE_ONLY
                        )
                        entry = make_copy(
                            item,
                            rel_dir,
                            natural,
                            0,
                            action=action,
                            reason=reason,
                            renamed=False,
                        )
                        main_outcomes[file.path] = _MainOutcome(
                            action=action, final_name=natural, suffix=0, reason=reason
                        )
                    else:
                        entry = choose_candidate(
                            item, file, rel_dir, natural, index, source_time
                        )
                        main_outcomes[file.path] = _MainOutcome(
                            action=entry.action,
                            final_name=entry.dest_name,
                            suffix=_suffix_from_entry(entry, natural),
                            reason=entry.reason,
                        )
            elif natural.lower() in assigned_names:
                entry = choose_candidate(
                    item, file, rel_dir, natural, index, source_time
                )
                main_outcomes[file.path] = _MainOutcome(
                    action=entry.action,
                    final_name=entry.dest_name,
                    suffix=_suffix_from_entry(entry, natural),
                    reason=entry.reason,
                )
            else:
                entry = make_copy(item, rel_dir, natural, 0, renamed=False)
                main_outcomes[file.path] = _MainOutcome(
                    action=PlanAction.COPY, final_name=natural, suffix=0
                )

            results.append(entry)
        else:
            outcome = main_outcomes.get(item.main.path)
            if outcome is None or outcome.action == PlanAction.FAIL:
                if outcome is None:
                    reason = "主文件未导入，附属文件无法派生目标名"
                elif outcome.reason:
                    reason = f"主文件导入失败：{outcome.reason}"
                else:
                    reason = "主文件导入失败"
                entry = fail_entry(item, reason)
            else:
                rel_dir = item.dest_rel_dir
                target_name = _derive_sidecar_name(
                    item.main.name, item.file.name, outcome.suffix
                )
                index = dir_index(rel_dir)
                assigned_names = assigned.setdefault(rel_dir, set())
                found = lookup(index, target_name)
                if found is _AMBIGUOUS:
                    entry = fail_entry(
                        item,
                        "目标里同时存在多个仅大小写不同的同名条目，无法判断",
                    )
                elif found is not None:
                    entry = PlanEntry(
                        item=item,
                        action=PlanAction.SKIP_SIDECAR,
                        dest_name=target_name,
                        renamed=False,
                        reason="目标里已有同名条目",
                    )
                elif target_name.lower() in assigned_names:
                    entry = PlanEntry(
                        item=item,
                        action=PlanAction.SKIP_SIDECAR,
                        dest_name=target_name,
                        renamed=False,
                        reason="本批内已有同名目标",
                    )
                else:
                    problem = name_problem(rel_dir, target_name)
                    if problem is not None:
                        entry = fail_entry(item, problem)
                    else:
                        entry = make_copy(
                            item,
                            rel_dir,
                            target_name,
                            0,
                            renamed=False,
                        )
            results.append(entry)

        if on_progress is not None:
            on_progress(position + 1, total)

    return tuple(results)


def _suffix_from_entry(entry: PlanEntry, natural: str) -> int:
    """从主文件最终名反推 _N 的编号；没改名时返回 0。"""
    final_name = entry.dest_name
    if final_name is None or final_name == natural:
        return 0
    return _suffix_number(natural, final_name)


def _suffix_number(natural: str, final_name: str) -> int:
    stem = _stem(natural)
    tail = natural[len(stem) :]
    if not final_name.endswith(tail):
        return 0
    middle = final_name[: len(final_name) - len(tail)] if tail else final_name
    if not middle.startswith(stem + "_"):
        return 0
    digits = middle[len(stem) + 1 :]
    if digits.isdigit():
        return int(digits)
    return 0
