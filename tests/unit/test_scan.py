"""扫描（core/scan.py）的单元测试：遍历规则、进度、缓存、取消与扫描范围。"""

from __future__ import annotations

import os
import types
from pathlib import Path

import pytest

from aki_image_downloader.core import scan
from aki_image_downloader.core.cancel import Cancelled, CancelToken
from aki_image_downloader.core.capture_time import fallback_raw_time
from aki_image_downloader.core.models import (
    DeviceCacheMode,
    MediaKind,
    RawTime,
    ScanScope,
    ScanScopeKind,
    SourceDevice,
    TimeSource,
)
from aki_image_downloader.core.scan import (
    ScanPhase,
    Scanner,
    ScopeStore,
)
from aki_image_downloader.core.scan_cache import CacheEntry, ScanCache, cache_mode_for

MTIME = 1_700_000_000_000_000_000


def _source(
    mount_point: Path,
    *,
    block_device: str = "/dev/test1",
    uuid: str = "TEST-UUID",
    label: str = "CARD",
) -> SourceDevice:
    return SourceDevice(
        block_device=block_device,
        mount_point=mount_point,
        label=label,
        fs_type="exfat",
        uuid=uuid,
        total_bytes=64 << 30,
        free_bytes=32 << 30,
        removable=True,
    )


def _mem_mode(source: SourceDevice) -> DeviceCacheMode:
    return DeviceCacheMode(key=source.block_device, persistent=False)


def _write(
    root: Path,
    rel: str,
    data: bytes = b"",
    *,
    mtime_ns: int = MTIME,
) -> Path:
    path = root / rel
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_bytes(data)
    os.utime(path, ns=(mtime_ns, mtime_ns))
    return path


def _exif(text: str) -> RawTime:
    return RawTime(source=TimeSource.EXIF, text=text, field="DateTimeOriginal")


def _container(text: str) -> RawTime:
    return RawTime(source=TimeSource.CONTAINER, text=text, field="CreateDate")


class FakeReader:
    def __init__(
        self,
        photo: dict[Path, RawTime] | None = None,
        video: dict[Path, RawTime] | None = None,
    ) -> None:
        self.photo = dict(photo or {})
        self.video = dict(video or {})
        self.photo_calls: list[list[Path]] = []
        self.video_calls: list[list[Path]] = []
        self.fail = False
        self.cancel_token: CancelToken | None = None

    def read_photo_times(self, paths: object) -> dict[Path, RawTime]:
        path_list = list(paths)  # type: ignore[arg-type]
        self.photo_calls.append(path_list)
        if self.fail:
            raise RuntimeError("模拟读取照片失败")
        if self.cancel_token is not None:
            self.cancel_token.cancel()
        return {path: self.photo[path] for path in path_list if path in self.photo}

    def read_video_times(
        self,
        paths: object,
        *,
        on_progress: object = None,
        cancel: object = None,
    ) -> dict[Path, RawTime]:
        path_list = list(paths)  # type: ignore[arg-type]
        self.video_calls.append(path_list)
        if self.fail:
            raise RuntimeError("模拟读取视频失败")
        if on_progress is not None:
            on_progress(len(path_list), len(path_list))  # type: ignore[operator]
        return {path: self.video[path] for path in path_list if path in self.video}

    def read_time(self, path: Path) -> RawTime | None:
        return None

    def photo_paths(self) -> set[Path]:
        return {path for call in self.photo_calls for path in call}

    def video_paths(self) -> set[Path]:
        return {path for call in self.video_calls for path in call}


def _scan_mem(
    root: Path,
    reader: FakeReader,
    scope: ScanScope | None = None,
    **kwargs: object,
):
    source = _source(root)
    scanner = Scanner(source, _mem_mode(source), reader=reader)
    return scanner.scan(scope or ScanScope(), **kwargs)  # type: ignore[arg-type]


def _rels(result) -> set[str]:
    return {file.rel_path for file in result.files}


# ---------------------------------------------------------------- 常见目录


def test_common_scan_arbitrary_depth_case_insensitive(tmp_path: Path) -> None:
    root = tmp_path / "card"
    root.mkdir()
    _write(root, "DCIM/100/IMG_0001.JPG", b"1")
    _write(root, "DCIM/100/Sub/IMG_0002.JPG", b"2")
    _write(root, "foo/bar/Pictures/IMG_0003.MP4", b"3")
    _write(root, "foo/bar/pictures/Deeper/IMG_0004.CR3", b"4")
    _write(root, "rootfile.jpg", b"5")  # 根目录下的文件不属于常见目录
    _write(root, "other/outside.txt", b"6")  # 常见目录之外，不算非媒体
    _write(root, "DCIM/notes.txt", b"7")
    _write(root, "DCIM/.hidden/IMG_0005.JPG", b"8")
    _write(root, "DCIM/node_modules/IMG_0006.JPG", b"9")
    _write(root, "DCIM/LOST.DIR/IMG_0007.JPG", b"10")
    _write(root, "DCIM/System Volume Information/IMG_0008.JPG", b"11")
    _write(root, "DCIM/._IMG_0001.JPG", b"12")
    _write(root, "DCIM/.DS_Store", b"13")
    _write(root, "Pictures2/IMG_0009.JPG", b"14")

    image_paths = [
        root / "DCIM/100/IMG_0001.JPG",
        root / "DCIM/100/Sub/IMG_0002.JPG",
        root / "foo/bar/pictures/Deeper/IMG_0004.CR3",
    ]
    video_paths = [root / "foo/bar/Pictures/IMG_0003.MP4"]
    reader = FakeReader(
        photo={path: _exif("2024:12:28 00:01:06") for path in image_paths},
        video={path: _container("2024:12:28 00:01:06") for path in video_paths},
    )

    result = _scan_mem(root, reader)

    assert _rels(result) == {
        "DCIM/100/IMG_0001.JPG",
        "DCIM/100/Sub/IMG_0002.JPG",
        "foo/bar/Pictures/IMG_0003.MP4",
        "foo/bar/pictures/Deeper/IMG_0004.CR3",
    }
    # 只统计扫描范围内的非媒体文件
    assert result.non_media_count == 1
    assert result.sidecars == []
    assert reader.photo_paths() == set(image_paths)
    assert reader.video_paths() == set(video_paths)
    assert result.read_metadata == 4
    assert result.reused_from_cache == 0

    by_rel = {file.rel_path: file for file in result.files}
    first = by_rel["DCIM/100/IMG_0001.JPG"]
    assert first.path.is_absolute()
    assert first.name == "IMG_0001.JPG"
    assert first.kind == MediaKind.PHOTO
    assert first.size == 1
    assert first.mtime_ns == MTIME
    assert by_rel["foo/bar/Pictures/IMG_0003.MP4"].kind == MediaKind.VIDEO
    assert by_rel["foo/bar/pictures/Deeper/IMG_0004.CR3"].kind == MediaKind.RAW


def test_whole_scan_skips_hidden_skip_dirs_symlinks_and_special(
    tmp_path: Path,
) -> None:
    if not hasattr(os, "mkfifo"):
        pytest.skip("当前平台不支持 mkfifo")
    root = tmp_path / "card"
    outside = tmp_path / "outside"
    outside.mkdir()
    _write(outside, "secret.jpg", b"secret")
    _write(root, "Backup/2024/IMG_0001.JPG", b"1")
    _write(root, "IMG_0010.JPG", b"2")
    _write(root, "node_modules/IMG_0002.JPG", b"3")
    _write(root, "Node_Modules/IMG_0003.JPG", b"4")
    _write(root, "Lost.Dir/IMG_0004.JPG", b"5")
    _write(root, "$RECYCLE.BIN/IMG_0005.JPG", b"6")
    _write(root, "System volume information/IMG_0006.JPG", b"7")
    _write(root, ".git/IMG_0007.JPG", b"8")
    _write(root, ".hidden/IMG_0008.JPG", b"9")
    _write(root, "._IMG_0009.JPG", b"10")
    _write(root, ".DS_Store", b"11")
    _write(root, "Thumbs.db", b"12")
    _write(root, "desktop.ini", b"13")
    (root / "link.jpg").symlink_to(root / "IMG_0010.JPG")
    (root / "linkdir").symlink_to(outside)
    os.mkfifo(root / "pipe.jpg")

    reader = FakeReader(
        photo={
            root / "Backup/2024/IMG_0001.JPG": _exif("2024:12:28 00:01:06"),
            root / "IMG_0010.JPG": _exif("2024:12:28 00:01:06"),
        }
    )

    result = _scan_mem(root, reader, ScanScope(kind=ScanScopeKind.WHOLE))

    assert _rels(result) == {"Backup/2024/IMG_0001.JPG", "IMG_0010.JPG"}
    assert result.non_media_count == 0


def test_non_media_counts_only_orphan_sidecars(tmp_path: Path) -> None:
    root = tmp_path / "card"
    root.mkdir()
    _write(root, "DCIM/a.jpg", b"a")
    _write(root, "DCIM/a.xmp", b"x")
    _write(root, "DCIM/a.jpg.xmp", b"x")
    _write(root, "DCIM/b.CR3", b"b")
    _write(root, "DCIM/b.XMP", b"x")
    _write(root, "DCIM/orphan.xmp", b"x")
    _write(root, "DCIM/notes.txt", b"n")
    _write(root, "DCIM/._a.xmp", b"x")
    _write(root, "DCIM/.DS_Store", b"d")

    reader = FakeReader(
        photo={
            root / "DCIM/a.jpg": _exif("2024:12:28 00:01:06"),
            root / "DCIM/b.CR3": _exif("2024:12:28 00:01:06"),
        }
    )

    result = _scan_mem(root, reader, ScanScope(kind=ScanScopeKind.WHOLE))

    assert _rels(result) == {"DCIM/a.jpg", "DCIM/b.CR3"}
    assert {sidecar.rel_path for sidecar in result.sidecars} == {
        "DCIM/a.xmp",
        "DCIM/a.jpg.xmp",
        "DCIM/b.XMP",
        "DCIM/orphan.xmp",
    }
    # notes.txt + 孤立附属文件 orphan.xmp
    assert result.non_media_count == 2
    sidecar = next(item for item in result.sidecars if item.rel_path == "DCIM/a.xmp")
    assert sidecar.path.is_absolute()
    assert sidecar.name == "a.xmp"
    assert sidecar.size == 1
    assert sidecar.mtime_ns == MTIME


# ---------------------------------------------------------------- 扫描范围


def test_common_plus_scans_common_and_extra_without_duplicates(
    tmp_path: Path,
) -> None:
    root = tmp_path / "card"
    root.mkdir()
    _write(root, "Pictures/p.jpg", b"p")
    _write(root, "Pictures/Sub/s.jpg", b"s")
    _write(root, "Pictures/notes.txt", b"n")
    _write(root, "Travel/2024/t.jpg", b"t")
    _write(root, "Travel/2024/notes2.txt", b"n")
    _write(root, "Other/o.jpg", b"o")
    _write(root, ".secret/hidden.jpg", b"h")
    _write(root, "node_modules/skipped.jpg", b"k")
    (root / "linkdir").symlink_to(root / "Travel")

    media = [
        root / "Pictures/p.jpg",
        root / "Pictures/Sub/s.jpg",
        root / "Travel/2024/t.jpg",
        root / "Other/o.jpg",
    ]
    reader = FakeReader(photo={path: _exif("2024:12:28 00:01:06") for path in media})
    source = _source(root)
    scanner = Scanner(source, _mem_mode(source), reader=reader)

    extra = scanner.scan(
        ScanScope(kind=ScanScopeKind.COMMON_PLUS, extra_rel_path="Travel/2024")
    )
    assert _rels(extra) == {
        "Pictures/p.jpg",
        "Pictures/Sub/s.jpg",
        "Travel/2024/t.jpg",
    }
    assert extra.non_media_count == 2

    # 所选文件夹已经在常见目录里：不重复计数
    overlap = scanner.scan(
        ScanScope(kind=ScanScopeKind.COMMON_PLUS, extra_rel_path="Pictures")
    )
    assert _rels(overlap) == {"Pictures/p.jpg", "Pictures/Sub/s.jpg"}
    assert overlap.non_media_count == 1

    # 选择根目录：整盘扫描，但与常见目录结果不重复
    whole = scanner.scan(
        ScanScope(kind=ScanScopeKind.COMMON_PLUS, extra_rel_path=".")
    )
    assert _rels(whole) == {
        "Pictures/p.jpg",
        "Pictures/Sub/s.jpg",
        "Travel/2024/t.jpg",
        "Other/o.jpg",
    }
    assert whole.non_media_count == 2

    # 非法、隐藏、被跳过的目录、符号链接目录都不扫描
    for bad_extra in ("..", "../outside", "/etc", "missing", ".secret", "node_modules", "linkdir"):
        result = scanner.scan(
            ScanScope(kind=ScanScopeKind.COMMON_PLUS, extra_rel_path=bad_extra)
        )
        assert _rels(result) == {"Pictures/p.jpg", "Pictures/Sub/s.jpg"}, bad_extra


def test_folder_only_scope_excludes_common_directories(tmp_path: Path) -> None:
    root = tmp_path / "card"
    root.mkdir()
    _write(root, "Pictures/p.jpg", b"p")
    _write(root, "Pictures/Sub/s.jpg", b"s")
    _write(root, "Pictures/notes.txt", b"n")
    _write(root, "Travel/2024/t.jpg", b"t")
    _write(root, "Travel/2024/notes2.txt", b"n")
    _write(root, "Other/o.jpg", b"o")

    media = [
        root / "Pictures/p.jpg",
        root / "Pictures/Sub/s.jpg",
        root / "Travel/2024/t.jpg",
        root / "Other/o.jpg",
    ]
    reader = FakeReader(photo={path: _exif("2024:12:28 00:01:06") for path in media})
    source = _source(root)
    scanner = Scanner(source, _mem_mode(source), reader=reader)

    # 仅扫描所选文件夹：不包含常见目录里的文件。
    only_extra = scanner.scan(
        ScanScope(kind=ScanScopeKind.FOLDER_ONLY, extra_rel_path="Travel/2024")
    )
    assert _rels(only_extra) == {"Travel/2024/t.jpg"}
    assert only_extra.non_media_count == 1

    # 所选文件夹本身在常见目录里：也只扫描它，不额外加入其他常见目录。
    only_pictures = scanner.scan(
        ScanScope(kind=ScanScopeKind.FOLDER_ONLY, extra_rel_path="Pictures")
    )
    assert _rels(only_pictures) == {"Pictures/p.jpg", "Pictures/Sub/s.jpg"}
    assert only_pictures.non_media_count == 1

    # 选根目录等于扫描整个分区。
    root_scope = scanner.scan(
        ScanScope(kind=ScanScopeKind.FOLDER_ONLY, extra_rel_path=".")
    )
    assert _rels(root_scope) == {
        "Pictures/p.jpg",
        "Pictures/Sub/s.jpg",
        "Travel/2024/t.jpg",
        "Other/o.jpg",
    }
    assert root_scope.non_media_count == 2

    # 不合法、隐藏、被跳过的目录和符号链接都不扫描，也不会退回常见目录。
    for bad_extra in ("..", "../outside", "/etc", "missing", ".secret", "node_modules", "linkdir"):
        result = scanner.scan(
            ScanScope(kind=ScanScopeKind.FOLDER_ONLY, extra_rel_path=bad_extra)
        )
        assert _rels(result) == set(), bad_extra


def test_system_dirs_only_skipped_for_root_partition(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    root = tmp_path / "card"
    root.mkdir()
    _write(root, "usr/DCIM/a.jpg", b"a")
    _write(root, "var/DCIM/b.jpg", b"b")
    _write(root, "home/DCIM/c.jpg", b"c")
    paths = [root / "usr/DCIM/a.jpg", root / "var/DCIM/b.jpg", root / "home/DCIM/c.jpg"]
    reader = FakeReader(photo={path: _exif("2024:12:28 00:01:06") for path in paths})

    # 来源不是根分区时，同名的普通目录不跳过
    result = _scan_mem(root, reader)
    assert _rels(result) == {
        "usr/DCIM/a.jpg",
        "var/DCIM/b.jpg",
        "home/DCIM/c.jpg",
    }
    assert scan._system_dir_paths(_source(root)) == frozenset()
    assert scan._system_dir_paths(_source(Path("/"))) == frozenset(
        Path(item) for item in scan.SYSTEM_DIRS
    )

    # 模拟来源是内置根分区：按根路径跳过 /usr、/var
    monkeypatch.setattr(
        scan,
        "_system_dir_paths",
        lambda source: frozenset({root / "usr", root / "var"}),
    )
    result = _scan_mem(root, reader)
    assert _rels(result) == {"home/DCIM/c.jpg"}

    # 用户显式选择的文件夹位于被跳过的系统目录下，也不进入
    result = _scan_mem(
        root,
        reader,
        ScanScope(kind=ScanScopeKind.COMMON_PLUS, extra_rel_path="usr/DCIM"),
    )
    assert _rels(result) == {"home/DCIM/c.jpg"}


def test_scan_stops_at_mount_points(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    root = tmp_path / "card"
    root.mkdir()
    _write(root, "mnt/other/IMG_0001.JPG", b"1")
    _write(root, "mnt/local/IMG_0002.JPG", b"2")
    _write(root, "DCIM/IMG_0003.JPG", b"3")
    root_dev = os.stat(root).st_dev
    other_mount = root / "mnt" / "other"
    foreign_file = root / "DCIM" / "foreign.jpg"

    real_stat = scan._entry_stat

    def fake_stat(entry: os.DirEntry[str]):
        path = os.fspath(entry.path)
        if path == os.fspath(other_mount):
            return types.SimpleNamespace(st_dev=root_dev + 1)
        if path == os.fspath(foreign_file):
            return types.SimpleNamespace(st_dev=root_dev + 1)
        return real_stat(entry)

    monkeypatch.setattr(scan, "_entry_stat", fake_stat)
    reader = FakeReader(
        photo={
            root / "mnt/local/IMG_0002.JPG": _exif("2024:12:28 00:01:06"),
            root / "DCIM/IMG_0003.JPG": _exif("2024:12:28 00:01:06"),
        }
    )

    result = _scan_mem(root, reader, ScanScope(kind=ScanScopeKind.WHOLE))

    assert _rels(result) == {"mnt/local/IMG_0002.JPG", "DCIM/IMG_0003.JPG"}


def test_dirs_scanned(tmp_path: Path) -> None:
    root = tmp_path / "card"
    root.mkdir()
    _write(root, "DCIM/a.jpg", b"a")
    reader = FakeReader(photo={root / "DCIM/a.jpg": _exif("2024:12:28 00:01:06")})

    result = _scan_mem(root, reader)

    assert result.dirs_scanned == 2


# ---------------------------------------------------------------- 时间来源与进度


def test_metadata_fallback_and_progress(tmp_path: Path) -> None:
    root = tmp_path / "card"
    root.mkdir()
    _write(root, "DCIM/good.jpg", b"g")
    _write(root, "DCIM/IMG_20240101_123456.jpg", b"f")
    _write(root, "DCIM/noinfo.jpg", b"n")
    _write(root, "DCIM/clip.mp4", b"v")
    reader = FakeReader(
        photo={root / "DCIM/good.jpg": _exif("2024:12:28 00:01:06")},
        video={root / "DCIM/clip.mp4": _container("2024:12:28 00:01:06")},
    )
    progress: list = []

    result = _scan_mem(root, reader, on_progress=progress.append)

    by_rel = {file.rel_path: file for file in result.files}
    assert by_rel["DCIM/good.jpg"].raw_time == _exif("2024:12:28 00:01:06")
    assert by_rel["DCIM/clip.mp4"].raw_time == _container("2024:12:28 00:01:06")
    assert by_rel["DCIM/IMG_20240101_123456.jpg"].raw_time == fallback_raw_time(
        "IMG_20240101_123456.jpg"
    )
    assert by_rel["DCIM/noinfo.jpg"].raw_time == fallback_raw_time("noinfo.jpg")
    assert result.read_metadata == 4
    assert result.reused_from_cache == 0

    find_events = [item for item in progress if item.phase == ScanPhase.FIND]
    read_events = [item for item in progress if item.phase == ScanPhase.READ_TIME]
    assert find_events and find_events[-1].done == 4
    assert all(item.total == 0 for item in find_events)
    assert read_events
    assert all(item.total == 4 for item in read_events)
    assert read_events[-1].done == 4
    phases = [item.phase for item in progress]
    assert phases.index(ScanPhase.FIND) < phases.index(ScanPhase.READ_TIME)


def test_reader_failure_falls_back_to_filename_without_raising(
    tmp_path: Path,
) -> None:
    root = tmp_path / "card"
    root.mkdir()
    _write(root, "DCIM/IMG_20240101_123456.jpg", b"f")
    _write(root, "DCIM/good.jpg", b"g")
    _write(root, "DCIM/clip.mp4", b"v")
    reader = FakeReader()
    reader.fail = True

    result = _scan_mem(root, reader, ScanScope(kind=ScanScopeKind.WHOLE))

    by_rel = {file.rel_path: file for file in result.files}
    assert by_rel["DCIM/IMG_20240101_123456.jpg"].raw_time.source == TimeSource.FILENAME
    assert by_rel["DCIM/good.jpg"].raw_time.source == TimeSource.NONE
    assert by_rel["DCIM/clip.mp4"].raw_time.source == TimeSource.NONE


# ---------------------------------------------------------------- 缓存


def _tree_snapshot(root: Path) -> dict[str, tuple[int, int, bytes]]:
    snapshot: dict[str, tuple[int, int, bytes]] = {}
    for dir_path, _dir_names, file_names in os.walk(root):
        for name in file_names:
            path = Path(dir_path) / name
            info = path.stat()
            snapshot[os.fspath(path)] = (
                info.st_size,
                info.st_mtime_ns,
                path.read_bytes(),
            )
    return snapshot


def test_persistent_cache_reuse_and_invalidation(tmp_path: Path) -> None:
    root = tmp_path / "card"
    root.mkdir()
    a = _write(root, "DCIM/a.jpg", b"a")
    b = _write(root, "DCIM/b.jpg", b"b")
    cache_dir = tmp_path / "scan-cache"
    cache = ScanCache(cache_dir)
    source = _source(root)
    mode = cache_mode_for(source, [source])
    assert mode.persistent is True
    assert mode.key == source.identity_key()
    before = _tree_snapshot(root)

    reader1 = FakeReader(photo={a: _exif("2024:12:28 00:01:01"), b: _exif("2024:12:28 00:01:02")})
    scanner = Scanner(source, mode, cache=cache, reader=reader1)
    first = scanner.scan(ScanScope())
    assert first.read_metadata == 2
    assert first.reused_from_cache == 0
    assert reader1.photo_paths() == {a, b}
    assert _tree_snapshot(root) == before

    cache_file = cache_dir / f"{mode.key}.json"
    assert cache_file.exists()
    loaded = cache.load(mode.key)
    assert set(loaded) == {"DCIM/a.jpg", "DCIM/b.jpg"}
    assert loaded["DCIM/a.jpg"].raw_time.text == "2024:12:28 00:01:01"

    # 路径、大小、mtime 都没变：不重读，复用缓存里的时间
    reader2 = FakeReader(photo={a: _exif("2099:01:01 00:00:00"), b: _exif("2099:01:01 00:00:00")})
    second = Scanner(source, mode, cache=cache, reader=reader2).scan(ScanScope())
    assert second.reused_from_cache == 2
    assert second.read_metadata == 0
    assert reader2.photo_calls == []
    by_rel = {file.rel_path: file for file in second.files}
    assert by_rel["DCIM/a.jpg"].raw_time.text == "2024:12:28 00:01:01"

    # b 大小和 mtime 都变了：只重读 b
    b = _write(root, "DCIM/b.jpg", b"b-changed", mtime_ns=MTIME + 5)
    reader3 = FakeReader(photo={a: _exif("2024:12:28 00:01:01"), b: _exif("2024:12:28 00:02:02")})
    third = Scanner(source, mode, cache=cache, reader=reader3).scan(ScanScope())
    assert third.reused_from_cache == 1
    assert third.read_metadata == 1
    assert reader3.photo_paths() == {b}
    by_rel = {file.rel_path: file for file in third.files}
    assert by_rel["DCIM/b.jpg"].raw_time.text == "2024:12:28 00:02:02"

    # force=True：忽略缓存全部重读
    reader4 = FakeReader(photo={a: _exif("2024:12:28 00:03:03"), b: _exif("2024:12:28 00:04:04")})
    forced = Scanner(source, mode, cache=cache, reader=reader4).scan(
        ScanScope(), force=True
    )
    assert forced.reused_from_cache == 0
    assert forced.read_metadata == 2
    assert reader4.photo_paths() == {a, b}

    # 缓存里有而本次没遇到的文件丢弃
    a.unlink()
    reader5 = FakeReader(photo={b: _exif("2024:12:28 00:07:07")})
    fourth = Scanner(source, mode, cache=cache, reader=reader5).scan(ScanScope())
    assert _rels(fourth) == {"DCIM/b.jpg"}
    assert set(cache.load(mode.key)) == {"DCIM/b.jpg"}

    # 新增文件：b 复用缓存，只读新文件
    c = _write(root, "DCIM/c.jpg", b"c")
    reader6 = FakeReader(
        photo={b: _exif("2099:01:01 00:00:00"), c: _exif("2024:12:28 00:05:05")}
    )
    fifth = Scanner(source, mode, cache=cache, reader=reader6).scan(ScanScope())
    assert _rels(fifth) == {"DCIM/b.jpg", "DCIM/c.jpg"}
    assert fifth.reused_from_cache == 1
    assert fifth.read_metadata == 1
    assert reader6.photo_paths() == {c}
    by_rel = {file.rel_path: file for file in fifth.files}
    assert by_rel["DCIM/c.jpg"].raw_time.text == "2024:12:28 00:05:05"
    # 缓存里只有主文件，不存附属文件
    assert set(cache.load(mode.key)) == {"DCIM/b.jpg", "DCIM/c.jpg"}


def test_persistent_cache_corrupt_file_is_ignored(tmp_path: Path) -> None:
    root = tmp_path / "card"
    root.mkdir()
    a = _write(root, "DCIM/a.jpg", b"a")
    cache_dir = tmp_path / "scan-cache"
    cache = ScanCache(cache_dir)
    cache_dir.mkdir()
    source = _source(root)
    mode = cache_mode_for(source, [source])
    (cache_dir / f"{mode.key}.json").write_text("broken", encoding="utf-8")
    reader = FakeReader(photo={a: _exif("2024:12:28 00:01:06")})

    result = Scanner(source, mode, cache=cache, reader=reader).scan(ScanScope())

    assert result.reused_from_cache == 0
    assert result.read_metadata == 1
    assert reader.photo_paths() == {a}


def test_surrogate_filename_scanned_and_cached(tmp_path: Path) -> None:
    root = tmp_path / "card"
    root.mkdir()
    bad = _write(root, "DCIM/bad\udcffname.jpg", b"x")
    source = _source(root)
    mode = cache_mode_for(source, [source])
    cache = ScanCache(tmp_path / "scan-cache")
    reader = FakeReader(photo={bad: _exif("2024:12:28 00:01:06")})

    first = Scanner(source, mode, cache=cache, reader=reader).scan(ScanScope())

    assert len(first.files) == 1
    assert first.files[0].name == "bad\udcffname.jpg"
    assert first.files[0].rel_path == "DCIM/bad\udcffname.jpg"
    loaded = cache.load(mode.key)
    assert loaded["DCIM/bad\udcffname.jpg"].raw_time.text == "2024:12:28 00:01:06"

    reader2 = FakeReader()
    second = Scanner(source, mode, cache=cache, reader=reader2).scan(ScanScope())
    assert second.reused_from_cache == 1
    assert second.read_metadata == 0
    assert reader2.photo_calls == []
    assert second.files[0].raw_time.text == "2024:12:28 00:01:06"


def test_session_cache_is_only_in_memory(tmp_path: Path) -> None:
    root = tmp_path / "card"
    root.mkdir()
    a = _write(root, "DCIM/a.jpg", b"a")
    b = _write(root, "DCIM/b.jpg", b"b")
    cache_dir = tmp_path / "scan-cache"
    cache = ScanCache(cache_dir)
    source = _source(root)
    # 同身份键的持久缓存里放着旧值：会话缓存模式不能读它，也不能改它
    cache.save(
        source.identity_key(),
        [
            # 手工构造一条足以被误用的缓存条目
            CacheEntry(
                rel_path="DCIM/a.jpg",
                size=1,
                mtime_ns=MTIME,
                raw_time=_exif("2024:01:01 00:00:00"),
            ),
            CacheEntry(
                rel_path="DCIM/b.jpg",
                size=1,
                mtime_ns=MTIME,
                raw_time=_exif("2024:01:01 00:00:00"),
            ),
        ],
    )
    cache_file = cache_dir / f"{source.identity_key()}.json"
    cache_bytes = cache_file.read_bytes()
    mode = DeviceCacheMode(key=source.identity_key(), persistent=False)
    reader = FakeReader(
        photo={a: _exif("2024:12:28 00:01:01"), b: _exif("2024:12:28 00:01:02")}
    )
    scanner = Scanner(source, mode, cache=cache, reader=reader)

    first = scanner.scan(ScanScope())

    assert first.read_metadata == 2
    assert first.reused_from_cache == 0
    assert reader.photo_paths() == {a, b}
    by_rel = {file.rel_path: file for file in first.files}
    assert by_rel["DCIM/a.jpg"].raw_time.text == "2024:12:28 00:01:01"
    assert cache_file.read_bytes() == cache_bytes
    assert list(cache_dir.iterdir()) == [cache_file]

    # 同一 Scanner 实例的后续扫描用内存缓存
    calls_before = len(reader.photo_calls)
    second = scanner.scan(ScanScope())
    assert second.reused_from_cache == 2
    assert second.read_metadata == 0
    assert len(reader.photo_calls) == calls_before
    assert cache_file.read_bytes() == cache_bytes

    # force 仍然全部重读
    forced = scanner.scan(ScanScope(), force=True)
    assert forced.read_metadata == 2
    assert len(reader.photo_calls) > calls_before
    assert cache_file.read_bytes() == cache_bytes


# ---------------------------------------------------------------- 取消


def test_cancel_before_scan_raises_and_keeps_cache(tmp_path: Path) -> None:
    root = tmp_path / "card"
    root.mkdir()
    _write(root, "DCIM/a.jpg", b"a")
    source = _source(root)
    mode = cache_mode_for(source, [source])
    cache = ScanCache(tmp_path / "scan-cache")
    cache.save(mode.key, [])
    cache_file = tmp_path / "scan-cache" / f"{mode.key}.json"
    before = cache_file.read_bytes()
    token = CancelToken()
    token.cancel()
    reader = FakeReader()

    with pytest.raises(Cancelled):
        Scanner(source, mode, cache=cache, reader=reader).scan(
            ScanScope(), cancel=token, force=True
        )

    assert cache_file.read_bytes() == before
    assert reader.photo_calls == []


def test_cancel_during_metadata_read_does_not_save_cache(tmp_path: Path) -> None:
    root = tmp_path / "card"
    root.mkdir()
    a = _write(root, "DCIM/a.jpg", b"a")
    source = _source(root)
    mode = cache_mode_for(source, [source])
    cache = ScanCache(tmp_path / "scan-cache")
    token = CancelToken()
    reader = FakeReader(photo={a: _exif("2024:12:28 00:01:06")})
    reader.cancel_token = token

    with pytest.raises(Cancelled):
        Scanner(source, mode, cache=cache, reader=reader).scan(
            ScanScope(), cancel=token
        )

    assert not (tmp_path / "scan-cache" / f"{mode.key}.json").exists()


def test_cancel_from_progress_during_find(tmp_path: Path) -> None:
    root = tmp_path / "card"
    root.mkdir()
    for index in range(70):
        _write(root, f"DCIM/a/IMG_{index:04d}.JPG", b"x")
    _write(root, "DCIM/b/IMG_LAST.JPG", b"x")
    source = _source(root)
    mode = cache_mode_for(source, [source])
    cache = ScanCache(tmp_path / "scan-cache")
    token = CancelToken()
    progress: list = []

    def on_progress(item) -> None:
        progress.append(item)
        if item.phase == ScanPhase.FIND and item.done >= 64:
            token.cancel()

    with pytest.raises(Cancelled):
        Scanner(source, mode, cache=cache, reader=FakeReader()).scan(
            ScanScope(), cancel=token, on_progress=on_progress
        )

    assert any(item.phase == ScanPhase.FIND and item.done >= 64 for item in progress)
    assert not (tmp_path / "scan-cache" / f"{mode.key}.json").exists()


# ---------------------------------------------------------------- 扫描范围记忆


def _scope(kind: ScanScopeKind, extra: str | None = None) -> ScanScope:
    return ScanScope(kind=kind, extra_rel_path=extra)


def test_scope_store_defaults_to_common() -> None:
    store = ScopeStore()
    card_a = _source(Path("/media/a"), block_device="/dev/sdb1")
    assert store.get(card_a, [card_a]) == ScanScope()


def test_scope_store_remembers_by_identity_across_reinsert() -> None:
    store = ScopeStore()
    card_a = _source(Path("/media/a"), block_device="/dev/sdb1")
    store.set(card_a, [card_a], _scope(ScanScopeKind.WHOLE))

    assert store.get(card_a, [card_a]) == _scope(ScanScopeKind.WHOLE)

    # 同一张卡重新插入后块设备节点可能变了，但跨会话身份相同
    card_a_again = _source(Path("/media/a2"), block_device="/dev/sdc1")
    assert store.get(card_a_again, [card_a_again]) == _scope(ScanScopeKind.WHOLE)

    other_card = _source(
        Path("/media/other"),
        block_device="/dev/sdd1",
        uuid="OTHER-UUID",
        label="OTHER",
    )
    assert store.get(other_card, [other_card]) == ScanScope()


def test_scope_store_remembers_extra_path() -> None:
    store = ScopeStore()
    card = _source(Path("/media/a"), block_device="/dev/sdb1")
    scope = _scope(ScanScopeKind.COMMON_PLUS, "Travel/2024")

    store.set(card, [card], scope)

    assert store.get(card, [card]) == scope
    reinserted = _source(Path("/media/a2"), block_device="/dev/sdc1")
    assert store.get(reinserted, [reinserted]) == scope

    only_scope = _scope(ScanScopeKind.FOLDER_ONLY, "Travel/2024")
    store.set(card, [card], only_scope)
    assert store.get(card, [card]) == only_scope
    assert store.get(reinserted, [reinserted]) == only_scope


def test_scope_store_isolates_same_identity_cards() -> None:
    store = ScopeStore()
    card_a = _source(Path("/media/a"), block_device="/dev/sdb1")
    card_b = _source(Path("/media/b"), block_device="/dev/sdc1")

    store.set(card_a, [card_a], _scope(ScanScopeKind.WHOLE))
    # 第二张同身份卡插入时，A 已在线：B 不继承 A 的兜底选择
    assert store.get(card_a, [card_a, card_b]) == _scope(ScanScopeKind.WHOLE)
    assert store.get(card_b, [card_a, card_b]) == ScanScope()

    # 两张卡同时在线时各自修改范围，互不影响
    store.set(card_b, [card_a, card_b], _scope(ScanScopeKind.COMMON_PLUS, "Travel"))
    assert store.get(card_b, [card_a, card_b]) == _scope(
        ScanScopeKind.COMMON_PLUS, "Travel"
    )
    assert store.get(card_a, [card_a, card_b]) == _scope(ScanScopeKind.WHOLE)

    # B 拔掉再插回、此时 A 仍在线：回到常见目录
    assert store.get(card_a, [card_a]) == _scope(ScanScopeKind.WHOLE)
    assert store.get(card_b, [card_a, card_b]) == ScanScope()

    # 两张都不在线后，新的同身份卡（单独在线）沿用之前单独使用时的兜底选择
    other = _source(
        Path("/media/other"),
        block_device="/dev/sde1",
        uuid="DIFFERENT-UUID",
        label="DIFFERENT",
    )
    store.get(other, [other])
    card_c = _source(Path("/media/c"), block_device="/dev/sdf1")
    assert store.get(card_c, [card_c]) == _scope(ScanScopeKind.WHOLE)


def test_scope_store_duplicate_time_changes_do_not_leak_to_identity() -> None:
    store = ScopeStore()
    card_a = _source(Path("/media/a"), block_device="/dev/sdb1")
    card_b = _source(Path("/media/b"), block_device="/dev/sdc1")
    store.set(card_a, [card_a], _scope(ScanScopeKind.WHOLE))

    # 双卡同时在线期间把 B 设为整盘，不应写进身份兜底
    store.set(card_b, [card_a, card_b], _scope(ScanScopeKind.COMMON_PLUS, "Duplicate"))
    other = _source(
        Path("/media/other"),
        block_device="/dev/sde1",
        uuid="DIFFERENT-UUID",
        label="DIFFERENT",
    )
    store.get(other, [other])
    card_c = _source(Path("/media/c"), block_device="/dev/sdf1")

    # 双卡都不在线后，新的同身份卡单独使用，仍沿用 A 单独使用时的整盘范围
    assert store.get(card_c, [card_c]) == _scope(ScanScopeKind.WHOLE)
