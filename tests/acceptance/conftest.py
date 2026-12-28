"""黑盒验收测试的公共工具。

这些测试只使用各模块的公开接口，以及为了模拟硬件而设置的测试接缝
（devices._read_udisks_blocks、scan._entry_stat、fsops.copy_fd、target.identify_volume）。
样本文件都建在 pytest 的临时目录里，不下载、不留在仓库。
"""

from __future__ import annotations

import os
import subprocess
from pathlib import Path

import pytest

from aki_image_downloader.core.models import (
    DeviceCacheMode,
    RawTime,
    ScanScope,
    SourceDevice,
    SubfolderSetting,
    TimeOffsetSetting,
)

# 固定的 mtime，避免测试依赖当前时间。
FIXED_MTIME_NS = 1_700_000_000_000_000_000
DEFAULT_UUID = "11111111-2222-3333-4444-555555555555"


@pytest.fixture(autouse=True)
def isolated_xdg(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    """把 XDG 目录指到本测试的临时路径，避免碰到真实配置、缓存和状态。"""
    for var, sub in (
        ("XDG_CONFIG_HOME", "config"),
        ("XDG_CACHE_HOME", "cache"),
        ("XDG_STATE_HOME", "state"),
    ):
        path = tmp_path / sub
        path.mkdir()
        monkeypatch.setenv(var, str(path))
    return tmp_path


def _run_command(args: list[str]) -> subprocess.CompletedProcess[str]:
    result = subprocess.run(args, capture_output=True, text=True)
    if result.returncode != 0:
        raise AssertionError(
            f"命令失败（{result.returncode}）：{' '.join(args)}\n"
            f"stdout:\n{result.stdout}\nstderr:\n{result.stderr}"
        )
    return result


@pytest.fixture
def make_jpeg(tmp_path: Path):
    """生成真实 JPEG（Pillow），可选写入 EXIF 拍摄时间（exiftool），返回路径。

    Pillow 的 Exif 写入 IFD0，GExiv2 读不到；用 exiftool 写入 ExifIFD 才是真实相机样本的样子。
    """

    def _make(
        path: Path | str,
        *,
        exif_time: str | None = None,
        dimensions: tuple[int, int] = (64, 48),
        color: tuple[int, int, int] = (120, 30, 30),
        mtime_ns: int | None = None,
    ) -> Path:
        from PIL import Image

        path = Path(path)
        path.parent.mkdir(parents=True, exist_ok=True)
        Image.new("RGB", dimensions, color).save(path, format="JPEG")
        if exif_time is not None:
            _run_command(
                [
                    "exiftool",
                    "-overwrite_original",
                    f"-DateTimeOriginal={exif_time}",
                    f"-CreateDate={exif_time}",
                    os.fspath(path),
                ]
            )
        if mtime_ns is not None:
            os.utime(path, ns=(mtime_ns, mtime_ns))
        return path

    return _make


@pytest.fixture
def write_file():
    """在临时目录里写一个文件并设置固定 mtime。"""

    def _write(path: Path | str, data: bytes = b"x", *, mtime_ns: int = FIXED_MTIME_NS) -> Path:
        path = Path(path)
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_bytes(data)
        os.utime(path, ns=(mtime_ns, mtime_ns))
        return path

    return _write


@pytest.fixture
def make_cr3(make_jpeg):
    """生成带 EXIF 的 .CR3 样本：内容是 JPEG（exiftool/GExiv2 都能按内容读到 EXIF）。"""

    def _make(path: Path | str, **kwargs) -> Path:
        path = Path(path)
        path.parent.mkdir(parents=True, exist_ok=True)
        temp = path.with_name(f".{path.name}.source.jpg")
        make_jpeg(temp, **kwargs)
        os.replace(temp, path)
        return path

    return _make


@pytest.fixture
def make_video(tmp_path: Path):
    """用 ffmpeg 生成 2 秒小视频，可选设置容器时间/偏移或清空元数据，返回路径。"""

    def _make(
        path: Path | str,
        *,
        local_time: str | None = None,
        offset: str | None = None,
        strip_metadata: bool = False,
        duration: int = 2,
        mtime_ns: int | None = None,
    ) -> Path:
        path = Path(path)
        path.parent.mkdir(parents=True, exist_ok=True)
        _run_command(
            [
                "ffmpeg",
                "-hide_banner",
                "-loglevel",
                "error",
                "-y",
                "-f",
                "lavfi",
                "-i",
                f"color=c=black:s=160x120:d={duration}",
                "-c:v",
                "libx264",
                "-pix_fmt",
                "yuv420p",
                os.fspath(path),
            ]
        )
        if strip_metadata:
            _run_command(
                ["exiftool", "-overwrite_original", "-all=", os.fspath(path)]
            )
        if local_time is not None:
            args = [
                "exiftool",
                "-overwrite_original",
                f"-QuickTime:CreateDate={local_time}",
            ]
            if offset is not None:
                # 容器带偏移信息（QuickTime ©day / ContentCreateDate）
                args.append(f"-ContentCreateDate={local_time}{offset}")
            args.append(os.fspath(path))
            _run_command(args)
        if mtime_ns is not None:
            os.utime(path, ns=(mtime_ns, mtime_ns))
        return path

    return _make


@pytest.fixture
def make_png(tmp_path: Path):
    """生成普通 PNG（没有内嵌缩略图）。"""

    def _make(
        path: Path | str,
        *,
        dimensions: tuple[int, int] = (64, 48),
        color: tuple[int, int, int] = (200, 20, 20),
    ) -> Path:
        from PIL import Image

        path = Path(path)
        path.parent.mkdir(parents=True, exist_ok=True)
        Image.new("RGB", dimensions, color).save(path)
        return path

    return _make


@pytest.fixture
def make_source():
    """构造一个假的已挂载源设备（mount_point 指向测试造的目录）。"""

    def _make(
        mount_point: Path | str,
        *,
        block_device: str = "/dev/accept-sdz1",
        label: str = "CARD",
        fs_type: str = "exfat",
        uuid: str | None = DEFAULT_UUID,
        total_bytes: int = 64 << 30,
        free_bytes: int = 32 << 30,
        removable: bool = True,
    ) -> SourceDevice:
        return SourceDevice(
            block_device=block_device,
            mount_point=Path(mount_point),
            label=label,
            fs_type=fs_type,
            uuid=uuid,
            total_bytes=total_bytes,
            free_bytes=free_bytes,
            removable=removable,
        )

    return _make


@pytest.fixture
def constant_reader():
    """返回一个对所有文件都给出同一原始时间戳的假 TimeReader（加快扫描）。"""
    from aki_image_downloader.metadata import time_reader

    def _make(raw_time: RawTime):
        def read_photo_times(paths):
            return {Path(path): raw_time for path in paths}

        def read_video_times(paths, *, on_progress=None, cancel=None):
            return {Path(path): raw_time for path in paths}

        def read_time(path):
            return raw_time

        return time_reader(read_photo_times, read_video_times, read_time)

    return _make


@pytest.fixture
def scan_source():
    """用 Scanner 扫描一个源设备，默认只用会话内缓存。"""

    def _scan(
        source: SourceDevice,
        *,
        reader=None,
        scope: ScanScope | None = None,
        force: bool = False,
        mode: DeviceCacheMode | None = None,
        cache=None,
    ):
        from aki_image_downloader.core.scan import Scanner

        if mode is None:
            mode = DeviceCacheMode(key=source.block_device, persistent=False)
        return Scanner(source, mode, cache=cache, reader=reader).scan(
            scope if scope is not None else ScanScope(),
            force=force,
        )

    return _scan


@pytest.fixture
def run_import():
    """按真实使用流程扫描源设备并用 ImportJob 导入，返回 (扫描结果, 汇总, 事件列表)。

    默认用会话内缓存；target_volume 缺省时用 target.identify_volume 得到的真实值。
    """

    def _run(
        source: SourceDevice,
        target_root: Path,
        *,
        scope: ScanScope | None = None,
        reader=None,
        include_sidecars: bool = False,
        hash_verify: bool = False,
        subfolder: SubfolderSetting | None = None,
        time_offset: TimeOffsetSetting | None = None,
        target_volume=None,
        cancel=None,
        events: list | None = None,
        force: bool = False,
    ):
        from aki_image_downloader.core import target as target_module
        from aki_image_downloader.core.importer import ImportJob
        from aki_image_downloader.core.scan import Scanner
        from aki_image_downloader.core.models import ImportRequest

        scanner = Scanner(
            source,
            DeviceCacheMode(key=source.identity_key(), persistent=False),
            reader=reader,
        )
        scan_result = scanner.scan(
            scope if scope is not None else ScanScope(), force=force
        )
        if target_volume is None:
            target_volume = target_module.identify_volume(target_root)
        request = ImportRequest(
            source=source,
            files=tuple(scan_result.files),
            sidecars=tuple(scan_result.sidecars),
            target_root=Path(target_root),
            target_volume=target_volume,
            subfolder=subfolder if subfolder is not None else SubfolderSetting(),
            time_offset=time_offset if time_offset is not None else TimeOffsetSetting(),
            include_sidecars=include_sidecars,
            hash_verify=hash_verify,
        )
        event_list = events if events is not None else []
        summary = ImportJob(
            request, on_event=event_list.append, reader=reader
        ).run(cancel)
        return scan_result, summary, event_list

    return _run


@pytest.fixture
def temp_files():
    """列出目标目录树里残留的 .aki-image-downloader.*.part 文件。"""

    def _find(root: Path) -> list[Path]:
        from aki_image_downloader.core import inflight

        found: list[Path] = []
        if not root.exists():
            return found
        for dirpath, _dirnames, filenames in os.walk(root, followlinks=False):
            for name in filenames:
                if name.startswith(inflight.TEMP_PREFIX) and name.endswith(
                    inflight.TEMP_SUFFIX
                ):
                    found.append(Path(dirpath) / name)
        return sorted(found)

    return _find
