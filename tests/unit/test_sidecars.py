"""附属文件匹配与归属的单元测试（4.2）。"""

from __future__ import annotations

from pathlib import Path

from aki_image_downloader.core.models import (
    FileEntry,
    MediaFile,
    MediaKind,
    RawTime,
    TimeSource,
)
from aki_image_downloader.core.sidecars import (
    SidecarMatch,
    assign_sidecars,
    candidate_mains,
    count_orphans,
)


def _main(name: str, kind: MediaKind, directory: str = "/dev/DCIM") -> MediaFile:
    return MediaFile(
        path=Path(directory) / name,
        rel_path=f"DCIM/{name}",
        name=name,
        size=100,
        mtime_ns=1_700_000_000_000_000_000,
        kind=kind,
        raw_time=RawTime(source=TimeSource.NONE),
    )


def _sidecar(name: str, directory: str = "/dev/DCIM") -> FileEntry:
    return FileEntry(
        path=Path(directory) / name,
        rel_path=f"DCIM/{name}",
        name=name,
        size=50,
        mtime_ns=1_700_000_000_000_000_000,
    )


def _mapping(*mains: MediaFile) -> dict[str, MediaFile]:
    return {main.name.lower(): main for main in mains}


# ---------------------------------------------------------------- candidate_mains


def test_candidate_priority_raw_then_video_then_photo():
    cr3 = _main("IMG_1234.CR3", MediaKind.RAW)
    mp4 = _main("IMG_1234.MP4", MediaKind.VIDEO)
    jpg = _main("IMG_1234.JPG", MediaKind.PHOTO)
    mains = _mapping(jpg, mp4, cr3)

    assert candidate_mains("IMG_1234.XMP", mains) == [cr3, mp4, jpg]


def test_candidate_same_category_follows_formats_order():
    cr2 = _main("IMG_1.CR2", MediaKind.RAW)
    cr3 = _main("IMG_1.CR3", MediaKind.RAW)
    jpg = _main("IMG_2.JPG", MediaKind.PHOTO)
    jpeg = _main("IMG_2.JPEG", MediaKind.PHOTO)
    mp4 = _main("IMG_3.MP4", MediaKind.VIDEO)
    mov = _main("IMG_3.MOV", MediaKind.VIDEO)

    assert candidate_mains("IMG_1.XMP", _mapping(cr3, cr2)) == [cr2, cr3]
    assert candidate_mains("IMG_2.XMP", _mapping(jpeg, jpg)) == [jpg, jpeg]
    assert candidate_mains("IMG_3.XMP", _mapping(mov, mp4)) == [mp4, mov]


def test_candidate_both_spellings():
    arw = _main("IMG_1234.ARW", MediaKind.RAW)
    jpg = _main("IMG_1234.JPG", MediaKind.PHOTO)

    # 主文件名.附属扩展名：只匹配 ARW
    assert candidate_mains("IMG_1234.ARW.XMP", _mapping(arw, jpg)) == [arw]
    # 主文件名去掉主扩展名.附属扩展名：ARW 和 JPG 都是候选
    assert candidate_mains("IMG_1234.XMP", _mapping(arw, jpg)) == [arw, jpg]


def test_candidate_case_insensitive():
    cr3 = _main("IMG_1234.Cr3", MediaKind.RAW)
    jpg = _main("img_1234.jpg", MediaKind.PHOTO)

    assert candidate_mains("img_1234.xmp", _mapping(cr3, jpg)) == [cr3, jpg]
    assert candidate_mains("IMG_1234.CR3.XMP", _mapping(cr3, jpg)) == [cr3]


def test_candidate_requires_sidecar_extension():
    jpg = _main("IMG_1234.JPG", MediaKind.PHOTO)
    assert candidate_mains("IMG_1234.JPG", _mapping(jpg)) == []
    assert candidate_mains("IMG_1234.TXT", _mapping(jpg)) == []
    assert candidate_mains("README", _mapping(jpg)) == []


def test_candidate_requires_exact_stem():
    cr3 = _main("IMG_1234_1.CR3", MediaKind.RAW)
    cr3_orig = _main("IMG_1234.CR3", MediaKind.RAW)

    assert candidate_mains("IMG_1234.XMP", _mapping(cr3)) == []
    assert candidate_mains("IMG_1234_1.XMP", _mapping(cr3_orig)) == []


def test_candidate_without_matching_main():
    jpg = _main("IMG_0001.JPG", MediaKind.PHOTO)
    assert candidate_mains("OTHER.XMP", _mapping(jpg)) == []


def test_candidate_sidecar_forms_with_compound_extensions():
    # 主文件名本身带点；附属文件扩展名仍是最后一个点后的部分
    main = _main("IMG.1234.ARW", MediaKind.RAW)
    assert candidate_mains("IMG.1234.XMP", _mapping(main)) == [main]
    assert candidate_mains("IMG.1234.ARW.XMP", _mapping(main)) == [main]


def test_candidate_handles_undecodable_bytes_in_names():
    bad = "\udcff"
    main = _main(f"IMG_{bad}.CR3", MediaKind.RAW)
    assert candidate_mains(f"img_{bad}.xmp", _mapping(main)) == [main]
    assert candidate_mains(f"IMG_{bad}.CR3.XMP", _mapping(main)) == [main]


# ---------------------------------------------------------------- assign_sidecars


def test_assign_raw_main_wins_when_both_in_scope():
    # 验收 22 的核心情形
    cr3 = _main("IMG_1234.CR3", MediaKind.RAW)
    jpg = _main("IMG_1234.JPG", MediaKind.PHOTO)
    xmp = _sidecar("IMG_1234.XMP")

    matches = assign_sidecars([cr3, jpg], [xmp], {cr3, jpg})

    assert matches == [SidecarMatch(sidecar=xmp, main=cr3)]


def test_assign_falls_back_to_jpg_when_cr3_out_of_scope_set():
    cr3 = _main("IMG_1234.CR3", MediaKind.RAW)
    jpg = _main("IMG_1234.JPG", MediaKind.PHOTO)
    xmp = _sidecar("IMG_1234.XMP")

    matches = assign_sidecars([cr3, jpg], [xmp], {jpg})

    assert matches == [SidecarMatch(sidecar=xmp, main=jpg)]


def test_assign_falls_back_to_jpg_when_cr3_out_of_scope_callable():
    cr3 = _main("IMG_1234.CR3", MediaKind.RAW)
    jpg = _main("IMG_1234.JPG", MediaKind.PHOTO)
    xmp = _sidecar("IMG_1234.XMP")

    seen: list[MediaFile] = []

    def in_scope(main: MediaFile) -> bool:
        seen.append(main)
        return main is jpg

    matches = assign_sidecars([cr3, jpg], [xmp], in_scope)

    assert matches == [SidecarMatch(sidecar=xmp, main=jpg)]
    # 先尝试了优先级更高的 CR3
    assert seen == [cr3, jpg]


def test_assign_returns_nothing_when_no_candidate_in_scope():
    cr3 = _main("IMG_1234.CR3", MediaKind.RAW)
    jpg = _main("IMG_1234.JPG", MediaKind.PHOTO)
    xmp = _sidecar("IMG_1234.XMP")
    other = _main("OTHER.JPG", MediaKind.PHOTO)

    assert assign_sidecars([cr3, jpg], [xmp], {other}) == []
    assert assign_sidecars([cr3, jpg], [xmp], lambda main: False) == []


def test_assign_omits_orphan_sidecar():
    cr3 = _main("IMG_1234.CR3", MediaKind.RAW)
    orphan = _sidecar("ORPHAN.XMP")

    assert assign_sidecars([cr3], [orphan], {cr3}) == []


def test_assign_omits_sidecar_in_other_directory():
    cr3 = _main("IMG_1234.CR3", MediaKind.RAW, directory="/dev/DCIM")
    xmp = _sidecar("IMG_1234.XMP", directory="/dev/OTHER")

    assert assign_sidecars([cr3], [xmp], {cr3}) == []


def test_assign_multiple_sidecars_to_same_main():
    cr3 = _main("IMG_1234.CR3", MediaKind.RAW)
    xmp = _sidecar("IMG_1234.XMP")
    thm = _sidecar("IMG_1234.CR3.THM")

    matches = assign_sidecars([cr3], [xmp, thm], {cr3})

    assert matches == [
        SidecarMatch(sidecar=xmp, main=cr3),
        SidecarMatch(sidecar=thm, main=cr3),
    ]


def test_assign_preserves_sidecar_order():
    a = _main("A.CR3", MediaKind.RAW)
    b = _sidecar("B.JPG")  # 不是附属扩展名，跳过
    xmp_a = _sidecar("A.XMP")
    xmp_b = _sidecar("B.XMP")
    jpg_b = _main("B.JPG", MediaKind.PHOTO)

    matches = assign_sidecars([a, jpg_b], [xmp_b, b, xmp_a], {a, jpg_b})

    assert matches == [
        SidecarMatch(sidecar=xmp_b, main=jpg_b),
        SidecarMatch(sidecar=xmp_a, main=a),
    ]


def test_assign_each_sidecar_only_once():
    cr3 = _main("IMG_1234.CR3", MediaKind.RAW)
    xmp = _sidecar("IMG_1234.XMP")

    matches = assign_sidecars([cr3], [xmp, xmp], {cr3})

    assert matches == [SidecarMatch(sidecar=xmp, main=cr3)]


def test_assign_only_one_main_per_sidecar():
    cr3 = _main("IMG_1234.CR3", MediaKind.RAW)
    jpg = _main("IMG_1234.JPG", MediaKind.PHOTO)
    xmp = _sidecar("IMG_1234.XMP")

    matches = assign_sidecars([cr3, jpg], [xmp], {cr3, jpg})

    assert len(matches) == 1
    assert matches[0].main is cr3


def test_assign_is_case_insensitive():
    cr3 = _main("IMG_1234.Cr3", MediaKind.RAW)
    jpg = _main("img_1234.jpg", MediaKind.PHOTO)
    xmp = _sidecar("img_1234.xmp")

    matches = assign_sidecars([cr3, jpg], [xmp], {cr3, jpg})

    assert matches == [SidecarMatch(sidecar=xmp, main=cr3)]


def test_assign_handles_undecodable_bytes_in_names():
    bad = "\udcff"
    cr3 = _main(f"IMG_{bad}.CR3", MediaKind.RAW)
    xmp = _sidecar(f"img_{bad}.xmp")

    matches = assign_sidecars([cr3], [xmp], {cr3})

    assert matches == [SidecarMatch(sidecar=xmp, main=cr3)]


def test_assign_mains_from_multiple_directories():
    a_cr3 = _main("IMG.CR3", MediaKind.RAW, directory="/dev/DCIM/100")
    b_cr3 = _main("IMG.CR3", MediaKind.RAW, directory="/dev/DCIM/101")
    a_xmp = _sidecar("IMG.XMP", directory="/dev/DCIM/100")
    b_xmp = _sidecar("IMG.XMP", directory="/dev/DCIM/101")

    matches = assign_sidecars(
        [a_cr3, b_cr3], [a_xmp, b_xmp], {a_cr3, b_cr3}
    )

    assert matches == [
        SidecarMatch(sidecar=a_xmp, main=a_cr3),
        SidecarMatch(sidecar=b_xmp, main=b_cr3),
    ]


# ---------------------------------------------------------------- count_orphans


def test_count_orphans_only_counts_sidecars_without_any_candidate():
    cr3 = _main("IMG_1234.CR3", MediaKind.RAW)
    connected = _sidecar("IMG_1234.XMP")
    other_dir = _sidecar("IMG_1234.THM", directory="/dev/OTHER")
    orphan = _sidecar("ORPHAN.XMP")

    assert count_orphans([cr3], [connected, other_dir, orphan]) == 2


def test_count_orphans_ignores_batch_scope():
    cr3 = _main("IMG_1234.CR3", MediaKind.RAW)
    jpg = _main("IMG_1234.JPG", MediaKind.PHOTO)
    xmp = _sidecar("IMG_1234.XMP")

    # 候选主文件存在即可，不属于本批不算孤立
    assert count_orphans([cr3, jpg], [xmp]) == 0


def test_count_orphans_zero_when_all_attached():
    cr3 = _main("IMG_1234.CR3", MediaKind.RAW)
    xmp = _sidecar("IMG_1234.XMP")
    thm = _sidecar("IMG_1234.CR3.THM")

    assert count_orphans([cr3], [xmp, thm]) == 0
