"""验收 1、13、14、18、19、29：扫描范围、扫描缓存、重扫与性能。"""

from __future__ import annotations

import json
import os
import subprocess
import sys
import time
from datetime import datetime
from pathlib import Path
from types import SimpleNamespace

import pytest

from aki_image_downloader.core import capture_time, paths, scan
from aki_image_downloader.core.models import (
    DeviceCacheMode,
    RawTime,
    ScanScope,
    ScanScopeKind,
    TimeOffsetSetting,
    TimeSource,
)
from aki_image_downloader.core.scan import Scanner, ScopeStore
from aki_image_downloader.core.scan_cache import ScanCache, cache_mode_for

EXIF_TIME = "2024:01:01 12:00:00"


@pytest.fixture(scope="module")
def card_5000(tmp_path_factory: pytest.TempPathFactory) -> Path:
    """5000 个文件（2500 JPEG + 2500 RAW）的临时“SD 卡”。"""
    root = tmp_path_factory.mktemp("card5000") / "card"
    dcim = root / "DCIM" / "100MSDCF"
    dcim.mkdir(parents=True)
    for index in range(2500):
        (dcim / f"IMG_{index:05d}.JPG").write_bytes(b"j")
        (dcim / f"IMG_{index:05d}.CR2").write_bytes(b"r")
    return root


_MEMORY_CHILD = """
import json
import resource
import sys
import time
from datetime import datetime
from pathlib import Path

from aki_image_downloader.core import capture_time
from aki_image_downloader.core.models import (
    DeviceCacheMode,
    RawTime,
    ScanScope,
    SourceDevice,
    TimeOffsetSetting,
    TimeSource,
)
from aki_image_downloader.core.scan import Scanner

mount = Path(sys.argv[1])
raw = RawTime(TimeSource.EXIF, "2024:01:01 12:00:00")


class Reader:
    def read_photo_times(self, paths):
        return {Path(path): raw for path in paths}

    def read_video_times(self, paths, *, on_progress=None, cancel=None):
        return {}

    def read_time(self, path):
        return raw


source = SourceDevice(
    block_device="/dev/accept-sdz1",
    mount_point=mount,
    label="CARD",
    fs_type="exfat",
    uuid="11111111-2222-3333-4444-555555555555",
    total_bytes=64 << 30,
)
started = time.perf_counter()
result = Scanner(
    source, DeviceCacheMode(key="acceptance-memory", persistent=False), reader=Reader()
).scan(ScanScope())
resolved = capture_time.resolve_many(result.files, TimeOffsetSetting())
ordered = sorted(
    zip(result.files, resolved),
    key=lambda pair: (
        pair[1].value is None,
        pair[1].value or datetime.min,
        pair[0].name,
    ),
)
elapsed = time.perf_counter() - started
# Linux 上 ru_maxrss 的单位是 KiB
rss_kb = resource.getrusage(resource.RUSAGE_SELF).ru_maxrss
print(
    json.dumps(
        {
            "count": len(ordered),
            "elapsed": elapsed,
            "rss_kb": rss_kb,
        }
    )
)
"""


def test_5000_files_scan_and_list_within_10_seconds(
    card_5000: Path, make_source, constant_reader
) -> None:
    """验收 1：5000 个 JPEG/RAW 混合的文件，扫描并建好按拍摄时间排序的列表在 10 秒内。"""
    source = make_source(card_5000, total_bytes=64 << 30)
    reader = constant_reader(RawTime(TimeSource.EXIF, EXIF_TIME))
    started = time.perf_counter()
    result = Scanner(
        source, DeviceCacheMode(key="acceptance-5000", persistent=False), reader=reader
    ).scan(ScanScope())
    resolved = capture_time.resolve_many(result.files, TimeOffsetSetting())
    ordered = sorted(
        zip(result.files, resolved),
        key=lambda pair: (
            pair[1].value is None,
            pair[1].value or datetime.min,
            pair[0].name,
        ),
    )
    elapsed = time.perf_counter() - started

    assert len(result.files) == 5000
    assert len(ordered) == 5000
    assert elapsed < 10.0, f"扫描并建列表耗时 {elapsed:.2f} 秒，超过 10 秒"


def test_5000_files_resident_memory_under_300_mb(card_5000: Path) -> None:
    """验收 1：扫描 5000 个文件时进程常驻内存峰值不超过 300 MB（在子进程里量 ru_maxrss）。

    局限：样本是合成的小文件，只能验证内存不随文件数量线性增长，不能代表真实 64 GB 数据量。
    """
    src = Path(__file__).resolve().parents[2] / "src"
    env = os.environ.copy()
    env["PYTHONPATH"] = os.fspath(src) + os.pathsep + env.get("PYTHONPATH", "")
    process = subprocess.run(
        [sys.executable, "-c", _MEMORY_CHILD, os.fspath(card_5000)],
        capture_output=True,
        text=True,
        env=env,
        timeout=120,
    )
    assert process.returncode == 0, process.stderr
    data = json.loads(process.stdout.strip().splitlines()[-1])

    assert data["count"] == 5000
    assert data["rss_kb"] * 1024 <= 300 * 1024 * 1024, (
        f"常驻内存峰值 {data['rss_kb'] / 1024:.1f} MB，超过 300 MB"
    )


def test_backup_folder_missed_by_common_scope_then_whole_and_replug(
    tmp_path: Path, make_source, constant_reader, write_file
) -> None:
    """验收 13：照片在 Backup/2024，常见目录扫描找不到；整盘扫描能找到；重新插拔后仍是整盘扫描。"""
    root = tmp_path / "source"
    write_file(root / "Backup" / "2024" / "IMG_0001.JPG")
    write_file(root / "Backup" / "2024" / "IMG_0002.JPG")
    source = make_source(root)
    reader = constant_reader(RawTime(TimeSource.EXIF, EXIF_TIME))

    def scan_with(scope: ScanScope):
        return Scanner(
            source, DeviceCacheMode(key=source.block_device, persistent=False), reader=reader
        ).scan(scope)

    common = scan_with(ScanScope(ScanScopeKind.COMMON))
    assert common.files == []

    whole = scan_with(ScanScope(ScanScopeKind.WHOLE))
    assert sorted(item.name for item in whole.files) == ["IMG_0001.JPG", "IMG_0002.JPG"]

    store = ScopeStore()
    assert store.get(source, [source]).kind is ScanScopeKind.COMMON
    store.set(source, [source], ScanScope(ScanScopeKind.WHOLE))
    # 重新插拔（同一个块设备与跨会话身份）后沿用整盘扫描
    replugged = make_source(root)
    assert store.get(replugged, [replugged]).kind is ScanScopeKind.WHOLE
    # 重启程序后恢复为常见目录（兜底选择不持久化）
    assert ScopeStore().get(replugged, [replugged]).kind is ScanScopeKind.COMMON


def test_common_scope_only_finds_pictures_not_travel(
    tmp_path: Path, make_source, constant_reader, write_file
) -> None:
    """验收 14：Pictures/ 3 张、Travel/2024 5000 张，常见目录扫描只显示 3 张；整盘扫描显示全部。"""
    root = tmp_path / "source"
    for index in range(3):
        write_file(root / "Pictures" / f"PIC_{index}.JPG")
    for index in range(5000):
        write_file(root / "Travel" / "2024" / f"IMG_{index:05d}.JPG")
    source = make_source(root)
    reader = constant_reader(RawTime(TimeSource.EXIF, EXIF_TIME))

    common = Scanner(
        source, DeviceCacheMode(key=source.block_device, persistent=False), reader=reader
    ).scan(ScanScope(ScanScopeKind.COMMON))
    assert len(common.files) == 3
    assert all(item.rel_path.startswith("Pictures/") for item in common.files)

    whole = Scanner(
        source, DeviceCacheMode(key=source.block_device, persistent=False), reader=reader
    ).scan(ScanScope(ScanScopeKind.WHOLE))
    assert len(whole.files) == 5003


def test_two_same_identity_cards_online_have_isolated_scope_and_cache(
    tmp_path: Path, make_source, constant_reader, write_file
) -> None:
    """验收 18：两张 UUID 相同的卡同时在线时，各自的扫描范围和缓存互不影响。"""
    root_a = tmp_path / "card_a"
    root_b = tmp_path / "card_b"
    write_file(root_a / "DCIM" / "A.JPG")
    write_file(root_b / "DCIM" / "B.JPG")
    card_a = make_source(root_a, block_device="/dev/accept-a")
    card_b = make_source(root_b, block_device="/dev/accept-b")
    assert card_a.identity_key() == card_b.identity_key()
    reader = constant_reader(RawTime(TimeSource.EXIF, EXIF_TIME))

    mode_a = cache_mode_for(card_a, [card_a, card_b])
    mode_b = cache_mode_for(card_b, [card_a, card_b])
    assert not mode_a.persistent and mode_a.key == card_a.block_device
    assert not mode_b.persistent and mode_b.key == card_b.block_device

    result_a = Scanner(card_a, mode_a, reader=reader).scan(ScanScope())
    result_b = Scanner(card_b, mode_b, reader=reader).scan(ScanScope())
    assert [item.name for item in result_a.files] == ["A.JPG"]
    assert [item.name for item in result_b.files] == ["B.JPG"]
    # 同时在线期间不读写持久扫描缓存
    cache_dir = paths.scan_cache_dir()
    assert not cache_dir.exists() or list(cache_dir.glob("*.json")) == []

    store = ScopeStore()
    store.set(card_a, [card_a, card_b], ScanScope(ScanScopeKind.WHOLE))
    store.set(card_b, [card_a, card_b], ScanScope(ScanScopeKind.COMMON))
    assert store.get(card_a, [card_a, card_b]).kind is ScanScopeKind.WHOLE
    assert store.get(card_b, [card_a, card_b]).kind is ScanScopeKind.COMMON

    # 拔掉 A 再插回：B 仍在线，A 回到常见目录，不沿用之前的兜底选择
    store.get(card_b, [card_b])
    card_a_replugged = make_source(root_a, block_device="/dev/accept-a")
    scope = store.get(card_a_replugged, [card_a_replugged, card_b])
    assert scope.kind is ScanScopeKind.COMMON


def test_two_same_identity_cards_sequential_share_scan_cache(
    tmp_path: Path, make_source, constant_reader, write_file
) -> None:
    """验收 18：两张 UUID 相同的卡先后插入时共用一份扫描缓存，列表与拍摄时间同单独扫描一致。"""
    root_a = tmp_path / "card_a"
    root_b = tmp_path / "card_b"
    data = b"same-size-and-mtime"
    file_a = write_file(root_a / "DCIM" / "IMG_0001.JPG", data)
    file_b = write_file(root_b / "DCIM" / "IMG_0001.JPG", data)
    write_file(root_b / "DCIM" / "UNIQUE_B.JPG", b"unique-to-b")
    os.utime(file_a, ns=(1700000000000000000, 1700000000000000000))
    os.utime(file_b, ns=(1700000000000000000, 1700000000000000000))
    card_a = make_source(root_a, block_device="/dev/accept-a")
    card_b = make_source(root_b, block_device="/dev/accept-b")
    reader = constant_reader(RawTime(TimeSource.EXIF, EXIF_TIME))

    mode_a = cache_mode_for(card_a, [card_a])
    assert mode_a.persistent and mode_a.key == card_a.identity_key()
    first = Scanner(card_a, mode_a, reader=reader).scan(ScanScope())
    cache_files = list(paths.scan_cache_dir().glob("*.json"))
    assert len(cache_files) == 1
    assert first.reused_from_cache == 0

    mode_b = cache_mode_for(card_b, [card_b])
    assert mode_b.persistent and mode_b.key == mode_a.key
    second = Scanner(card_b, mode_b, reader=reader).scan(ScanScope())
    assert second.reused_from_cache == 1, "同路径、同大小、同 mtime 应命中第一张卡的缓存"
    assert second.read_metadata == 1, "B 卡独有的文件应重新读取元数据"

    def signature(result):
        return [
            (item.rel_path, item.size, item.mtime_ns, item.raw_time)
            for item in sorted(result.files, key=lambda item: item.rel_path)
        ]

    shared = [entry for entry in signature(second) if entry[0] == "DCIM/IMG_0001.JPG"]
    assert shared == [
        entry for entry in signature(first) if entry[0] == "DCIM/IMG_0001.JPG"
    ]
    # 单独扫描（空缓存）得到相同列表和拍摄时间
    fresh = Scanner(
        card_b, mode_b, cache=ScanCache(tmp_path / "fresh-cache"), reader=reader
    ).scan(ScanScope())
    assert signature(fresh) == signature(second)

    # 文件变了（mtime 不同）：缓存条目不匹配，重新读取并更新
    os.utime(file_b, ns=(1700000000000000001, 1700000000000000001))
    third = Scanner(card_b, mode_b, reader=reader).scan(ScanScope())
    # 只有 mtime 变了的共享路径需要重读；B 独有的文件仍可复用
    assert third.reused_from_cache == 1
    assert third.read_metadata == 1


def test_rescan_after_deleting_files_updates_list(
    tmp_path: Path, make_source, constant_reader, write_file
) -> None:
    """验收 19：删掉卡上若干照片后点“重新扫描”，列表更新，并忽略缓存全部重读。"""
    root = tmp_path / "source"
    for name in ("IMG_0001.JPG", "IMG_0002.JPG", "IMG_0003.JPG"):
        write_file(root / "DCIM" / name)
    source = make_source(root)
    reader = constant_reader(RawTime(TimeSource.EXIF, EXIF_TIME))
    mode = cache_mode_for(source, [source])
    scanner = Scanner(source, mode, reader=reader)

    first = scanner.scan(ScanScope())
    assert len(first.files) == 3
    assert first.reused_from_cache == 0

    (root / "DCIM" / "IMG_0002.JPG").unlink()
    second = scanner.scan(ScanScope(), force=True)
    assert sorted(item.name for item in second.files) == ["IMG_0001.JPG", "IMG_0003.JPG"]
    assert second.reused_from_cache == 0
    assert second.read_metadata == 2

    write_file(root / "DCIM" / "IMG_0004.JPG")
    third = scanner.scan(ScanScope(), force=True)
    assert sorted(item.name for item in third.files) == [
        "IMG_0001.JPG",
        "IMG_0003.JPG",
        "IMG_0004.JPG",
    ]
    assert third.reused_from_cache == 0
    assert third.read_metadata == 3


def test_whole_scan_stops_at_simulated_mount_points(
    tmp_path: Path, make_source, constant_reader, write_file, monkeypatch: pytest.MonkeyPatch
) -> None:
    """验收 29：整盘扫描遇到另一文件系统的挂载点就停，不进入 /mnt、/media 下挂载的其他盘。

    这里没有挂载权限，用 scan._entry_stat 这个测试接缝把 mnt、media 模拟成 st_dev 不同的挂载点。
    """
    root = tmp_path / "source"
    write_file(root / "DCIM" / "IMG_OK.JPG")
    write_file(root / "mnt" / "other" / "IMG_MNT.JPG")
    write_file(root / "media" / "other" / "IMG_MEDIA.JPG")
    root_dev = os.stat(root).st_dev
    mounted_dirs = {root / "mnt", root / "media"}
    real_entry_stat = scan._entry_stat

    def fake_entry_stat(entry: os.DirEntry[str]):
        path = Path(entry.path)
        if any(path == mounted or mounted in path.parents for mounted in mounted_dirs):
            stat = real_entry_stat(entry)
            return SimpleNamespace(
                st_dev=root_dev + 1,
                st_size=stat.st_size,
                st_mtime_ns=stat.st_mtime_ns,
            )
        return real_entry_stat(entry)

    monkeypatch.setattr(scan, "_entry_stat", fake_entry_stat)
    source = make_source(root)
    result = Scanner(
        source,
        DeviceCacheMode(key=source.block_device, persistent=False),
        reader=constant_reader(RawTime(TimeSource.EXIF, EXIF_TIME)),
    ).scan(ScanScope(ScanScopeKind.WHOLE))

    assert [item.rel_path for item in result.files] == ["DCIM/IMG_OK.JPG"]


def test_removable_disk_system_named_dirs_are_scanned(
    tmp_path: Path, make_source, constant_reader, write_file
) -> None:
    """验收 29（4.1）：系统目录只在来源是内置根分区时按根路径跳过；可移动盘上同名目录照常扫描。"""
    root = tmp_path / "source"
    write_file(root / "mnt" / "A.JPG")
    write_file(root / "media" / "B.JPG")
    write_file(root / "usr" / "C.JPG")
    source = make_source(root)
    result = Scanner(
        source,
        DeviceCacheMode(key=source.block_device, persistent=False),
        reader=constant_reader(RawTime(TimeSource.EXIF, EXIF_TIME)),
    ).scan(ScanScope(ScanScopeKind.WHOLE))

    assert sorted(item.rel_path for item in result.files) == [
        "media/B.JPG",
        "mnt/A.JPG",
        "usr/C.JPG",
    ]
