"""子文件夹命名、冲突判定与执行计划（core/naming.py）的单元测试。"""

from __future__ import annotations

import os
from datetime import datetime
from pathlib import Path

import pytest

from aki_image_downloader.core import fsops
from aki_image_downloader.core import target as target_module
from aki_image_downloader.core.cancel import Cancelled, CancelToken
from aki_image_downloader.core.models import (
    CaptureTime,
    DateFormat,
    FileEntry,
    InputSnapshot,
    MainItem,
    MediaFile,
    MediaKind,
    PlanAction,
    RawTime,
    SidecarItem,
    SourceDevice,
    SubfolderMode,
    SubfolderSetting,
    TimeOffsetSetting,
    TimeSource,
    VolumeIdentity,
)
from aki_image_downloader.core.naming import (
    UNKNOWN_DATE_DIR,
    _derive_sidecar_name,
    build_plan,
    conflict_name,
    invalid_name_reason,
    subfolder_rel_dir,
    validate_fixed_subfolder,
)
from aki_image_downloader.core.target import TargetRoot

FIXED_MTIME_NS = 1_700_000_000_000_000_000
EXIF_A = RawTime(TimeSource.EXIF, "2024:01:01 12:00:00")
EXIF_B = RawTime(TimeSource.EXIF, "2024:01:01 12:00:05")
NONE_RAW = RawTime(TimeSource.NONE)
FILENAME_RAW = RawTime(TimeSource.FILENAME, "2024-01-01 12:00:00")


def _volume(fs_type: str = "ext4") -> VolumeIdentity:
    return VolumeIdentity(
        mount_point="/",
        fs_type=fs_type,
        uuid="11111111-2222-3333-4444-555555555555",
        label="TARGET",
    )


@pytest.fixture
def target_env(tmp_path: Path, monkeypatch: pytest.MonkeyPatch):
    """在临时目录里打开一个 TargetRoot，返回 (target, root, volume)。"""
    opened: list[TargetRoot] = []

    def _make(fs_type: str = "ext4"):
        volume = _volume(fs_type)
        monkeypatch.setattr(
            target_module, "identify_volume", lambda path, volume=volume: volume
        )
        root = tmp_path / "target"
        root.mkdir(exist_ok=True)
        instance = TargetRoot(root, volume)
        instance.open()
        opened.append(instance)
        return instance, root, volume

    yield _make
    for instance in opened:
        instance.close()


def _media(
    name: str,
    *,
    size: int = 10,
    raw: RawTime | None = None,
    kind: MediaKind = MediaKind.PHOTO,
    directory: str = "/card",
) -> MediaFile:
    return MediaFile(
        path=Path(directory) / name,
        rel_path=name,
        name=name,
        size=size,
        mtime_ns=FIXED_MTIME_NS,
        kind=kind,
        raw_time=raw or NONE_RAW,
    )


def _main(
    file: MediaFile,
    dest_rel_dir: str = "",
    capture: CaptureTime | None = None,
) -> MainItem:
    return MainItem(
        file=file,
        capture=capture or CaptureTime(value=None, source=TimeSource.NONE),
        dest_rel_dir=dest_rel_dir,
    )


def _sidecar(
    main: MediaFile,
    name: str,
    dest_rel_dir: str = "",
    *,
    directory: str | None = None,
) -> SidecarItem:
    base = Path(directory) if directory is not None else main.path.parent
    entry = FileEntry(
        path=base / name,
        rel_path=name,
        name=name,
        size=3,
        mtime_ns=FIXED_MTIME_NS,
    )
    return SidecarItem(file=entry, main=main, dest_rel_dir=dest_rel_dir)


def _snapshot(
    target: TargetRoot,
    volume: VolumeIdentity,
    items: list[MainItem | SidecarItem],
    *,
    hash_verify: bool = False,
    time_offset: TimeOffsetSetting | None = None,
    subfolder: SubfolderSetting | None = None,
) -> InputSnapshot:
    return InputSnapshot(
        batch_id="20261228123000-abcd",
        source=SourceDevice(block_device="/dev/sdb1", mount_point=Path("/card")),
        target_root=target.root,
        target_volume=volume,
        subfolder=subfolder or SubfolderSetting(),
        time_offset=time_offset or TimeOffsetSetting(),
        include_sidecars=True,
        hash_verify=hash_verify,
        items=tuple(items),
    )


def _put(root: Path, rel: str, data: bytes = b"x") -> Path:
    path = root / rel
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_bytes(data)
    return path


def _reader(mapping: dict[Path, RawTime | None]):
    def read(path: Path) -> RawTime | None:
        return mapping.get(Path(path))

    return read


# ---------------------------------------------------------------- 纯函数


@pytest.mark.parametrize(
    "name",
    ["2024", "照片", "a.b", "CONX", "COM10", "A-B_c", "x" * 100],
)
def test_validate_fixed_subfolder_accepts(name: str) -> None:
    assert validate_fixed_subfolder(name) is None


@pytest.mark.parametrize(
    "name",
    [
        "",
        "a/b",
        "a\\b",
        "a:b",
        'a"b',
        "a?b",
        "a*b",
        "a<b",
        "a>b",
        "a|b",
        "a\tb",
        "a\x00b",
        "a\x7fb",
        ".hidden",
        "hidden.",
        "..",
        " name",
        "name ",
        "CON",
        "con.txt",
        "NUL.tar.gz",
        "COM1.x",
        "LPT9",
        "x" * 101,
    ],
)
def test_validate_fixed_subfolder_rejects(name: str) -> None:
    reason = validate_fixed_subfolder(name)
    assert isinstance(reason, str) and reason


def test_subfolder_rel_dir_modes() -> None:
    known = CaptureTime(
        value=datetime(2024, 2, 5, 12, 34, 56), source=TimeSource.EXIF
    )
    unknown = CaptureTime(value=None, source=TimeSource.NONE)

    assert subfolder_rel_dir(SubfolderSetting(), known) == ""
    assert (
        subfolder_rel_dir(
            SubfolderSetting(mode=SubfolderMode.FIXED, fixed_name="Trips"), known
        )
        == "Trips"
    )
    assert (
        subfolder_rel_dir(
            SubfolderSetting(mode=SubfolderMode.FIXED, fixed_name="Trips"), unknown
        )
        == "Trips"
    )
    assert (
        subfolder_rel_dir(SubfolderSetting(mode=SubfolderMode.BY_DATE), unknown)
        == UNKNOWN_DATE_DIR
    )
    assert subfolder_rel_dir(SubfolderSetting(mode=SubfolderMode.NONE), unknown) == ""

    expected = {
        DateFormat.YMD_DASH: "2024-02-05",
        DateFormat.YMD_SLASH: "2024/02/05",
        DateFormat.YM_DASH: "2024-02",
        DateFormat.YM_SLASH: "2024/02",
        DateFormat.YEAR: "2024",
    }
    for date_format, expected_dir in expected.items():
        subfolder = SubfolderSetting(
            mode=SubfolderMode.BY_DATE, date_format=date_format
        )
        assert subfolder_rel_dir(subfolder, known) == expected_dir


@pytest.mark.parametrize(
    "fs_type",
    [
        "exfat",
        "ntfs",
        "ntfs3",
        "vfat",
        "fat",
        "fat32",
        "fat16",
        "msdos",
        "fuseblk",
    ],
)
def test_invalid_name_reason_restricted_filesystems(fs_type: str) -> None:
    assert invalid_name_reason("IMG_1234.JPG", fs_type) is None
    assert invalid_name_reason("照片.jpg", fs_type) is None
    for name in [
        "a:b.jpg",
        "a?b",
        "a*b",
        "a<b",
        "a>b",
        'a"b',
        "a|b",
        "a\\b",
        "a/b",
        "a\x00b",
        "a\x1fb",
        "a.",
        "a ",
        "CON.JPG",
        "con.txt",
        "COM1",
        "LPT9.jpg",
        "NUL",
        "PRN.foo",
    ]:
        reason = invalid_name_reason(name, fs_type)
        assert isinstance(reason, str) and reason, name


def test_invalid_name_reason_ignores_non_restricted_filesystems() -> None:
    for fs_type in ["ext4", "btrfs", "xfs"]:
        for name in ["CON.JPG", "a:b.jpg", "a\x07b", "trailing.", "CON"]:
            assert invalid_name_reason(name, fs_type) is None


@pytest.mark.parametrize(
    ("name", "n", "expected"),
    [
        ("IMG_0001.JPG", 1, "IMG_0001_1.JPG"),
        ("IMG_0001.JPG", 2, "IMG_0001_2.JPG"),
        ("README", 1, "README_1"),
        ("archive.tar.gz", 1, "archive.tar_1.gz"),
        (".hidden", 1, ".hidden_1"),
        ("a.b.c", 3, "a.b_3.c"),
    ],
)
def test_conflict_name(name: str, n: int, expected: str) -> None:
    assert conflict_name(name, n) == expected


def test_derive_sidecar_name_handles_both_spellings() -> None:
    # 两个附属文件写法都对应主文件 IMG_1234.CR3
    assert (
        _derive_sidecar_name("IMG_1234.CR3", "IMG_1234.XMP", 1)
        == "IMG_1234_1.XMP"
    )
    assert (
        _derive_sidecar_name("IMG_1234.CR3", "IMG_1234.CR3.XMP", 1)
        == "IMG_1234_1.CR3.XMP"
    )
    # 主文件名本身带点时，后缀加在主扩展名之前
    assert (
        _derive_sidecar_name("IMG.1234.CR3", "IMG.1234.XMP", 1)
        == "IMG.1234_1.XMP"
    )
    assert (
        _derive_sidecar_name("IMG.1234.CR3", "IMG.1234.CR3.XMP", 1)
        == "IMG.1234_1.CR3.XMP"
    )
    # 主文件没改名时附属文件保持原名
    assert (
        _derive_sidecar_name("IMG_1234.CR3", "IMG_1234.XMP", 0)
        == "IMG_1234.XMP"
    )


# ---------------------------------------------------------------- 已存在与冲突


def test_second_import_skips_all_existing(target_env) -> None:
    # 验收 2：同一张卡连续导入两次，第二次全部已存在
    target, root, volume = target_env()
    p1 = _put(root, "IMG_0001.JPG", b"x" * 10)
    p2 = _put(root, "2024/IMG_0002.JPG", b"y" * 20)
    items = [
        _main(_media("IMG_0001.JPG", size=10, raw=EXIF_A)),
        _main(
            _media("IMG_0002.JPG", size=20, raw=EXIF_B), dest_rel_dir="2024"
        ),
    ]
    plan = build_plan(
        _snapshot(target, volume, items),
        target,
        reader=_reader({p1: EXIF_A, p2: EXIF_B}),
    )
    assert [entry.action for entry in plan] == [
        PlanAction.SKIP_EXISTS,
        PlanAction.SKIP_EXISTS,
    ]
    assert [entry.dest_name for entry in plan] == [
        "IMG_0001.JPG",
        "IMG_0002.JPG",
    ]
    assert p1.read_bytes() == b"x" * 10
    assert p2.read_bytes() == b"y" * 20


def test_same_size_same_time_skips(target_env) -> None:
    # 验收 4 前半：同名、同大小、同拍摄时间 → 跳过
    target, root, volume = target_env()
    target_file = _put(root, "IMG_0001.JPG", b"x" * 10)
    items = [_main(_media("IMG_0001.JPG", size=10, raw=EXIF_A))]
    plan = build_plan(
        _snapshot(target, volume, items),
        target,
        reader=_reader({target_file: EXIF_A}),
    )
    assert [entry.action for entry in plan] == [PlanAction.SKIP_EXISTS]
    assert not plan[0].renamed


def test_same_size_different_time_conflicts(target_env) -> None:
    # 验收 4 后半：同名、同大小但拍摄时间不同 → 保留两者
    target, root, volume = target_env()
    target_file = _put(root, "IMG_0001.JPG", b"x" * 10)
    items = [_main(_media("IMG_0001.JPG", size=10, raw=EXIF_B))]
    plan = build_plan(
        _snapshot(target, volume, items),
        target,
        reader=_reader({target_file: EXIF_A}),
    )
    assert [entry.action for entry in plan] == [PlanAction.COPY]
    assert plan[0].dest_name == "IMG_0001_1.JPG"
    assert plan[0].renamed


def test_fractional_seconds_compare_by_second(target_env) -> None:
    target, root, volume = target_env()
    target_file = _put(root, "IMG_0001.JPG", b"x" * 10)
    source_raw = RawTime(TimeSource.EXIF, "2024:01:01 12:00:00.100")
    target_raw = RawTime(TimeSource.EXIF, "2024:01:01 12:00:00.900")
    items = [_main(_media("IMG_0001.JPG", size=10, raw=source_raw))]
    plan = build_plan(
        _snapshot(target, volume, items),
        target,
        reader=_reader({target_file: target_raw}),
    )
    assert [entry.action for entry in plan] == [PlanAction.SKIP_EXISTS]


@pytest.mark.parametrize(
    ("source_raw", "target_raw"),
    [
        (EXIF_A, None),
        (NONE_RAW, EXIF_A),
        (FILENAME_RAW, EXIF_A),
        (EXIF_A, FILENAME_RAW),
    ],
)
def test_missing_exif_or_container_time_only_compares_size(
    target_env, source_raw: RawTime, target_raw: RawTime | None
) -> None:
    # 验收 4：任一方没有 EXIF/容器时间时只比大小
    target, root, volume = target_env()
    target_file = _put(root, "IMG_0001.JPG", b"x" * 10)
    items = [_main(_media("IMG_0001.JPG", size=10, raw=source_raw))]
    reader = _reader({target_file: target_raw}) if target_raw is not None else None
    plan = build_plan(_snapshot(target, volume, items), target, reader=reader)
    assert [entry.action for entry in plan] == [PlanAction.SKIP_EXISTS_SIZE_ONLY]


def test_size_difference_conflicts_without_reading_target_time(target_env) -> None:
    target, root, volume = target_env()
    _put(root, "DSC0001.JPG", b"old")
    called: list[Path] = []

    def reader(path: Path) -> RawTime | None:
        called.append(path)
        return EXIF_A

    items = [_main(_media("DSC0001.JPG", size=10))]
    plan = build_plan(_snapshot(target, volume, items), target, reader=reader)
    # 验收 3：另一台相机的同名文件大小不同 → 改名保留
    assert [entry.action for entry in plan] == [PlanAction.COPY]
    assert plan[0].dest_name == "DSC0001_1.JPG"
    assert plan[0].renamed
    assert called == []


def test_batch_case_collision(target_env) -> None:
    # 验收 21：源盘上仅大小写不同的两个文件，第二个改名
    target, root, volume = target_env()
    items = [
        _main(_media("DSC0001.JPG", size=10)),
        _main(_media("dsc0001.jpg", size=10)),
    ]
    plan = build_plan(_snapshot(target, volume, items), target)
    assert [entry.action for entry in plan] == [
        PlanAction.COPY,
        PlanAction.COPY,
    ]
    assert [entry.dest_name for entry in plan] == [
        "DSC0001.JPG",
        "dsc0001_1.jpg",
    ]
    assert [entry.renamed for entry in plan] == [False, True]


def test_renamed_candidate_exists_skips_without_new_copy(target_env) -> None:
    # 验收 20：第一次冲突改名成 _1，第二次全部已存在，不出现 _2
    target, root, volume = target_env()
    _put(root, "DSC0001.JPG", b"old")  # 冲突（大小不同）
    candidate = _put(root, "DSC0001_1.JPG", b"x" * 10)
    items = [_main(_media("DSC0001.JPG", size=10, raw=EXIF_A))]
    plan = build_plan(
        _snapshot(target, volume, items),
        target,
        reader=_reader({candidate: EXIF_A}),
    )
    assert [entry.action for entry in plan] == [PlanAction.SKIP_EXISTS]
    assert plan[0].dest_name == "DSC0001_1.JPG"
    assert plan[0].renamed


def test_candidate_directory_skipped_to_next(target_env) -> None:
    target, root, volume = target_env()
    _put(root, "A.JPG", b"old")
    (root / "A_1.JPG").mkdir()
    items = [_main(_media("A.JPG", size=10))]
    plan = build_plan(_snapshot(target, volume, items), target)
    assert [entry.action for entry in plan] == [PlanAction.COPY]
    assert plan[0].dest_name == "A_2.JPG"
    assert plan[0].renamed


def test_candidate_colliding_with_other_source_natural_name(target_env) -> None:
    target, root, volume = target_env()
    _put(root, "A.JPG", b"old")
    items = [
        _main(_media("A.JPG", size=10)),
        _main(_media("A_1.JPG", size=10)),
    ]
    plan = build_plan(_snapshot(target, volume, items), target)
    assert [entry.action for entry in plan] == [
        PlanAction.COPY,
        PlanAction.COPY,
    ]
    # 第一个不能占用同批另一个源文件的自然名 A_1.JPG
    assert [entry.dest_name for entry in plan] == ["A_2.JPG", "A_1.JPG"]
    assert [entry.renamed for entry in plan] == [True, False]


def test_candidate_colliding_with_batch_assigned_name(target_env) -> None:
    target, root, volume = target_env()
    _put(root, "A.JPG", b"old")
    _put(root, "A_1.JPG", b"old")
    items = [
        _main(_media("A.JPG", size=10)),
        _main(_media("a.jpg", size=10)),
    ]
    plan = build_plan(_snapshot(target, volume, items), target)
    assert [entry.action for entry in plan] == [
        PlanAction.COPY,
        PlanAction.COPY,
    ]
    assert [entry.dest_name for entry in plan] == ["A_2.JPG", "a_3.jpg"]


def test_reader_called_only_for_same_name_or_candidates(target_env) -> None:
    target, root, volume = target_env()
    _put(root, "OTHER.JPG", b"x")
    called: list[Path] = []

    def reader(path: Path) -> RawTime | None:
        called.append(Path(path))
        return EXIF_A

    items = [_main(_media("IMG_0001.JPG", size=10, raw=EXIF_A))]
    plan = build_plan(_snapshot(target, volume, items), target, reader=reader)
    assert [entry.action for entry in plan] == [PlanAction.COPY]
    assert called == []


def test_reader_exception_is_treated_as_missing_time(target_env) -> None:
    target, root, volume = target_env()
    _put(root, "IMG_0001.JPG", b"x" * 10)

    def reader(path: Path) -> RawTime | None:
        raise RuntimeError("读取器坏了")

    items = [
        _main(_media("IMG_0001.JPG", size=10, raw=EXIF_A)),
        _main(_media("IMG_0002.JPG", size=10, raw=EXIF_A)),
    ]
    plan = build_plan(_snapshot(target, volume, items), target, reader=reader)
    assert [entry.action for entry in plan] == [
        PlanAction.SKIP_EXISTS_SIZE_ONLY,
        PlanAction.COPY,
    ]


def test_time_offset_does_not_affect_conflict_decision(target_env) -> None:
    target, root, volume = target_env()
    target_file = _put(root, "IMG_0001.JPG", b"x" * 10)
    shifted_capture = CaptureTime(
        value=datetime(2024, 1, 1, 13, 0, 0),
        source=TimeSource.EXIF,
        offset_applied=True,
    )
    items = [
        _main(
            _media("IMG_0001.JPG", size=10, raw=EXIF_A),
            capture=shifted_capture,
        )
    ]
    plan = build_plan(
        _snapshot(
            target,
            volume,
            items,
            time_offset=TimeOffsetSetting(enabled=True, hours=1),
        ),
        target,
        reader=_reader({target_file: EXIF_A}),
    )
    assert [entry.action for entry in plan] == [PlanAction.SKIP_EXISTS]


def test_container_time_compared(target_env) -> None:
    target, root, volume = target_env()
    target_file = _put(root, "V.MP4", b"x" * 10)
    raw = RawTime(
        TimeSource.CONTAINER, "2024-01-01T12:00:00", offset="+08:00"
    )
    other = RawTime(
        TimeSource.CONTAINER, "2024-01-01T12:00:01", offset="+08:00"
    )
    video = _media("V.MP4", size=10, raw=raw, kind=MediaKind.VIDEO)
    plan = build_plan(
        _snapshot(target, volume, [_main(video)]),
        target,
        reader=_reader({target_file: raw}),
    )
    assert [entry.action for entry in plan] == [PlanAction.SKIP_EXISTS]

    plan = build_plan(
        _snapshot(target, volume, [_main(video)]),
        target,
        reader=_reader({target_file: other}),
    )
    assert [entry.action for entry in plan] == [PlanAction.COPY]
    assert plan[0].dest_name == "V_1.MP4"


# ---------------------------------------------------------------- 哈希校验


def test_hash_verify_equal_content_skips_without_reading_times(
    tmp_path: Path, target_env
) -> None:
    target, root, volume = target_env()
    source_dir = tmp_path / "card"
    source_dir.mkdir()
    (source_dir / "IMG_0001.JPG").write_bytes(b"same")
    target_file = _put(root, "IMG_0001.JPG", b"same")

    def reader(path: Path) -> RawTime | None:
        pytest.fail("开启哈希校验时不应读取拍摄时间")

    items = [
        _main(
            _media(
                "IMG_0001.JPG",
                size=4,
                raw=EXIF_A,
                directory=str(source_dir),
            )
        )
    ]
    plan = build_plan(
        _snapshot(target, volume, items, hash_verify=True),
        target,
        reader=reader,
    )
    assert [entry.action for entry in plan] == [PlanAction.SKIP_EXISTS]
    assert target_file.read_bytes() == b"same"


def test_hash_verify_different_content_conflicts_and_hashes_source_once(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    target_env,
) -> None:
    target, root, volume = target_env()
    source_dir = tmp_path / "card"
    source_dir.mkdir()
    source_file = source_dir / "A.JPG"
    source_file.write_bytes(b"source")
    target_a = _put(root, "A.JPG", b"target1")
    target_a1 = _put(root, "A_1.JPG", b"target2")

    real_hash = fsops.hash_file
    calls: list[Path] = []

    def spy(path: Path, **kwargs: object) -> str:
        calls.append(Path(path))
        return real_hash(path, **kwargs)  # type: ignore[arg-type]

    monkeypatch.setattr(fsops, "hash_file", spy)
    items = [
        _main(
            _media(
                "A.JPG", size=6, raw=EXIF_A, directory=str(source_dir)
            )
        )
    ]
    plan = build_plan(
        _snapshot(target, volume, items, hash_verify=True),
        target,
    )
    assert [entry.action for entry in plan] == [PlanAction.COPY]
    assert plan[0].dest_name == "A_2.JPG"
    assert plan[0].renamed
    assert calls.count(source_file) == 1
    assert calls.count(target_a) == 1
    assert calls.count(target_a1) == 1


def test_hash_verify_sidecar_still_skips(target_env) -> None:
    # 验收 33：哈希校验开启、目标已有内容不同的同名 XMP → 跳过并报告，不改名
    target, root, volume = target_env()
    _put(root, "IMG_1234.XMP", b"different")
    main = _media("IMG_1234.CR3", size=10)
    items = [
        _main(main),
        _sidecar(main, "IMG_1234.XMP"),
    ]
    plan = build_plan(
        _snapshot(target, volume, items, hash_verify=True),
        target,
    )
    assert [entry.action for entry in plan] == [
        PlanAction.COPY,
        PlanAction.SKIP_SIDECAR,
    ]
    assert plan[1].dest_name == "IMG_1234.XMP"
    assert not plan[1].renamed


# ---------------------------------------------------------------- 附属文件


def test_sidecar_skipped_when_target_has_same_name(target_env) -> None:
    # 验收 16：目标已有 XMP，主文件正常导入，XMP 跳过
    target, root, volume = target_env()
    existing = _put(root, "IMG_1234.XMP", b"existing")
    main = _media("IMG_1234.CR3", size=10)
    items = [_main(main), _sidecar(main, "IMG_1234.XMP")]
    plan = build_plan(_snapshot(target, volume, items), target)
    assert [entry.action for entry in plan] == [
        PlanAction.COPY,
        PlanAction.SKIP_SIDECAR,
    ]
    assert plan[1].dest_name == "IMG_1234.XMP"
    assert "目标" in plan[1].reason
    assert existing.read_bytes() == b"existing"


def test_sidecar_copied_when_main_already_exists(target_env) -> None:
    # 验收 17：主文件判为已存在，附属文件仍然导入
    target, root, volume = target_env()
    target_main = _put(root, "IMG_1234.CR3", b"x" * 10)
    main = _media("IMG_1234.CR3", size=10, raw=EXIF_A)
    items = [_main(main), _sidecar(main, "IMG_1234.XMP")]
    plan = build_plan(
        _snapshot(target, volume, items),
        target,
        reader=_reader({target_main: EXIF_A}),
    )
    assert [entry.action for entry in plan] == [
        PlanAction.SKIP_EXISTS,
        PlanAction.COPY,
    ]
    assert plan[1].dest_name == "IMG_1234.XMP"
    assert not plan[1].renamed


def test_sidecar_follows_renamed_main(target_env) -> None:
    # 验收 22：CR3 冲突改名 _1，XMP 改为对应的 _1
    target, root, volume = target_env()
    _put(root, "IMG_1234.CR3", b"old")
    cr3 = _media("IMG_1234.CR3", size=10)
    jpg = _media("IMG_1234.JPG", size=10)
    items = [
        _main(cr3),
        _sidecar(cr3, "IMG_1234.XMP"),
        _main(jpg),
    ]
    plan = build_plan(_snapshot(target, volume, items), target)
    assert [entry.action for entry in plan] == [
        PlanAction.COPY,
        PlanAction.COPY,
        PlanAction.COPY,
    ]
    assert [entry.dest_name for entry in plan] == [
        "IMG_1234_1.CR3",
        "IMG_1234_1.XMP",
        "IMG_1234.JPG",
    ]
    assert [entry.renamed for entry in plan] == [True, False, False]


def test_sidecar_follows_renamed_main_with_full_name_spelling(target_env) -> None:
    target, root, volume = target_env()
    _put(root, "IMG.1234.ARW", b"old")
    main = _media("IMG.1234.ARW", size=10, kind=MediaKind.RAW)
    items = [_main(main), _sidecar(main, "IMG.1234.ARW.XMP")]
    plan = build_plan(_snapshot(target, volume, items), target)
    assert [entry.dest_name for entry in plan] == [
        "IMG.1234_1.ARW",
        "IMG.1234_1.ARW.XMP",
    ]


def test_sidecar_follows_main_skipped_at_suffix(target_env) -> None:
    # 主文件在 _1 候选名上判为已存在时，附属文件也用对应的 _1 基名
    target, root, volume = target_env()
    _put(root, "IMG_1234.CR3", b"old")
    existing_candidate = _put(root, "IMG_1234_1.CR3", b"x" * 10)
    main = _media("IMG_1234.CR3", size=10, raw=EXIF_A)
    items = [_main(main), _sidecar(main, "IMG_1234.XMP")]
    plan = build_plan(
        _snapshot(target, volume, items),
        target,
        reader=_reader({existing_candidate: EXIF_A}),
    )
    assert [entry.action for entry in plan] == [
        PlanAction.SKIP_EXISTS,
        PlanAction.COPY,
    ]
    assert [entry.dest_name for entry in plan] == [
        "IMG_1234_1.CR3",
        "IMG_1234_1.XMP",
    ]
    assert plan[0].renamed
    assert not plan[1].renamed


def test_sidecar_target_occupied_by_directory_skips(target_env) -> None:
    target, root, volume = target_env()
    (root / "IMG_1234.XMP").mkdir()
    main = _media("IMG_1234.CR3")
    items = [_main(main), _sidecar(main, "IMG_1234.XMP")]
    plan = build_plan(_snapshot(target, volume, items), target)
    assert [entry.action for entry in plan] == [
        PlanAction.COPY,
        PlanAction.SKIP_SIDECAR,
    ]
    assert (root / "IMG_1234.XMP").is_dir()


def test_sidecar_fails_when_main_fails(target_env) -> None:
    # 验收 41 的附属文件情形：主文件目标名被悬空链接占用，附属文件同样失败
    target, root, volume = target_env()
    (root / "IMG_1234.CR3").symlink_to(root / "missing")
    main = _media("IMG_1234.CR3")
    items = [_main(main), _sidecar(main, "IMG_1234.XMP")]
    plan = build_plan(_snapshot(target, volume, items), target)
    assert [entry.action for entry in plan] == [
        PlanAction.FAIL,
        PlanAction.FAIL,
    ]
    assert plan[0].reason == "目标名被占用"
    assert "主文件" in plan[1].reason
    assert (root / "IMG_1234.CR3").is_symlink()
    assert not (root / "IMG_1234.XMP").exists()


def test_sidecar_same_target_from_two_source_dirs_later_skipped(target_env) -> None:
    # 验收 40：同批两个不同源目录的附属文件派生出同名目标，后一个跳过
    target, root, volume = target_env()
    target_main = _put(root, "IMG_9.CR3", b"x" * 10)
    main_a = _media("IMG_9.CR3", size=10, raw=EXIF_A, directory="/card/A")
    main_b = _media("IMG_9.CR3", size=10, raw=EXIF_A, directory="/card/B")
    items = [
        _main(main_a),
        _sidecar(main_a, "IMG_9.XMP"),
        _main(main_b),
        _sidecar(main_b, "IMG_9.XMP"),
    ]
    plan = build_plan(
        _snapshot(target, volume, items),
        target,
        reader=_reader({target_main: EXIF_A}),
    )
    assert [entry.action for entry in plan] == [
        PlanAction.SKIP_EXISTS,
        PlanAction.COPY,
        PlanAction.SKIP_EXISTS,
        PlanAction.SKIP_SIDECAR,
    ]
    assert [entry.dest_name for entry in plan] == [
        "IMG_9.CR3",
        "IMG_9.XMP",
        "IMG_9.CR3",
        "IMG_9.XMP",
    ]
    assert "本批" in plan[3].reason


# ---------------------------------------------------------------- 非普通文件、非法名、长度


def test_target_dangling_symlink_fails_and_stays(target_env) -> None:
    # 验收 41：目标已有同名悬空符号链接，按失败处理，链接还在
    target, root, volume = target_env()
    dangling = root / "IMG_0001.JPG"
    dangling.symlink_to(root / "missing")
    items = [_main(_media("IMG_0001.JPG"))]
    plan = build_plan(_snapshot(target, volume, items), target)
    assert [entry.action for entry in plan] == [PlanAction.FAIL]
    assert plan[0].reason == "目标名被占用"
    assert plan[0].dest_name is None
    assert dangling.is_symlink()
    assert os.readlink(dangling) == str(root / "missing")


def test_target_directory_fails(target_env) -> None:
    target, root, volume = target_env()
    (root / "IMG_0001.JPG").mkdir()
    items = [_main(_media("IMG_0001.JPG"))]
    plan = build_plan(_snapshot(target, volume, items), target)
    assert [entry.action for entry in plan] == [PlanAction.FAIL]
    assert plan[0].reason == "目标名被占用"


def test_source_name_invalid_on_exfat_fails(target_env) -> None:
    # 验收 27：源文件名 CON.JPG 导入 exFAT 目标 → 失败
    target, root, volume = target_env("exfat")
    items = [_main(_media("CON.JPG"))]
    plan = build_plan(_snapshot(target, volume, items), target)
    assert [entry.action for entry in plan] == [PlanAction.FAIL]
    assert "保留名" in plan[0].reason
    assert list(root.iterdir()) == []


def test_name_length_limits(target_env, monkeypatch: pytest.MonkeyPatch) -> None:
    target, root, volume = target_env()

    too_long = "a" * 252 + ".JPG"  # 256 字节
    plan = build_plan(
        _snapshot(target, volume, [_main(_media(too_long))]), target
    )
    assert [entry.action for entry in plan] == [PlanAction.FAIL]
    assert "255" in plan[0].reason

    # 原名刚好 255 字节；冲突改名后 _1 超过 255 字节 → 失败
    exactly_long = "a" * 251 + ".JPG"
    _put(root, exactly_long, b"old")
    plan = build_plan(
        _snapshot(target, volume, [_main(_media(exactly_long, size=10))]),
        target,
    )
    assert [entry.action for entry in plan] == [PlanAction.FAIL]
    assert "255" in plan[0].reason
    assert not (root / ("a" * 251 + "_1.JPG")).exists()

    # 完整目标路径超过 4095 字节
    monkeypatch.setattr(
        TargetRoot,
        "path_of",
        lambda self, rel, name: Path("/" + "x" * 4100 + "/" + name),
    )
    plan = build_plan(
        _snapshot(target, volume, [_main(_media("OK.JPG"))]), target
    )
    assert [entry.action for entry in plan] == [PlanAction.FAIL]
    assert "4095" in plan[0].reason


# ---------------------------------------------------------------- 区分大小写歧义


def test_case_variants_prefer_exact_match(target_env) -> None:
    target, root, volume = target_env()
    _put(root, "IMG.JPG", b"x" * 10)
    _put(root, "img.jpg", b"x" * 5)
    items = [_main(_media("img.jpg", size=10))]
    plan = build_plan(_snapshot(target, volume, items), target)
    # 精确匹配 img.jpg（5 字节）不是同一个文件 → 冲突改名
    assert [entry.action for entry in plan] == [PlanAction.COPY]
    assert plan[0].dest_name == "img_1.jpg"
    assert plan[0].renamed


def test_case_variants_without_exact_match_fail(target_env) -> None:
    target, root, volume = target_env()
    _put(root, "IMG.JPG", b"x" * 10)
    _put(root, "img.jpg", b"x" * 10)
    items = [_main(_media("Img.jpg", size=10))]
    plan = build_plan(_snapshot(target, volume, items), target)
    assert [entry.action for entry in plan] == [PlanAction.FAIL]
    assert "仅大小写不同" in plan[0].reason


# ---------------------------------------------------------------- 目标目录不存在/是链接


def test_missing_or_symlink_target_subdir_treated_as_empty(target_env) -> None:
    target, root, volume = target_env()
    items = [_main(_media("IMG.JPG"), dest_rel_dir="2024/01")]
    plan = build_plan(_snapshot(target, volume, items), target)
    assert [entry.action for entry in plan] == [PlanAction.COPY]
    assert plan[0].dest_name == "IMG.JPG"
    assert not (root / "2024").exists()

    outside = root.parent / "outside"
    outside.mkdir()
    (root / "2024").symlink_to(outside)
    plan = build_plan(_snapshot(target, volume, items), target)
    # build_plan 只读：把取不到目录当作空；真正的逐级拒绝在 TargetRoot.ensure_dir
    assert [entry.action for entry in plan] == [PlanAction.COPY]
    assert list(outside.iterdir()) == []


# ---------------------------------------------------------------- 进度与取消


def test_progress_and_cancel(target_env) -> None:
    target, root, volume = target_env()
    items = [
        _main(_media("A.JPG")),
        _main(_media("B.JPG")),
    ]
    seen: list[tuple[int, int]] = []
    plan = build_plan(
        _snapshot(target, volume, items),
        target,
        on_progress=lambda done, total: seen.append((done, total)),
    )
    assert [entry.action for entry in plan] == [PlanAction.COPY, PlanAction.COPY]
    assert seen == [(1, 2), (2, 2)]

    token = CancelToken()
    token.cancel()
    with pytest.raises(Cancelled):
        build_plan(_snapshot(target, volume, items), target, cancel=token)
