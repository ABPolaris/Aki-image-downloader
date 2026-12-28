"""照片 EXIF 时间读取（metadata/photo.py、metadata.time_reader）的单元测试。"""

from __future__ import annotations

import shutil
import subprocess
from pathlib import Path

import pytest
from PIL import Image

from aki_image_downloader import metadata
from aki_image_downloader.core.models import RawTime, TimeSource
from aki_image_downloader.metadata import photo, video

pytestmark = pytest.mark.skipif(
    shutil.which("exiftool") is None, reason="需要 exiftool 生成和读取样本"
)


def _make_jpeg(path: Path) -> Path:
    path.parent.mkdir(parents=True, exist_ok=True)
    Image.new("RGB", (16, 16), (200, 30, 30)).save(path, "JPEG", quality=80)
    return path


def _write_tags(path: Path, *tags: str) -> None:
    result = subprocess.run(
        ["exiftool", "-overwrite_original", *tags, str(path)],
        capture_output=True,
    )
    assert result.returncode == 0, result.stderr.decode("utf-8", "replace")


@pytest.mark.parametrize(
    ("cpus", "expected"),
    [
        (1, 2),
        (None, 2),
        (4, 4),
        (32, 32),
        (64, 32),
    ],
)
def test_worker_count_uses_up_to_32_threads(
    monkeypatch: pytest.MonkeyPatch, cpus: int | None, expected: int
) -> None:
    monkeypatch.setattr(photo.os, "cpu_count", lambda: cpus)

    assert photo._worker_count() == expected


def test_reads_datetime_original_first(tmp_path: Path) -> None:
    path = _make_jpeg(tmp_path / "a.jpg")
    _write_tags(
        path,
        "-DateTimeOriginal=2024:12:28 00:01:06",
        "-CreateDate=2024:12:29 01:02:03",
    )

    result = photo.read_photo_time(path)

    assert result == RawTime(
        source=TimeSource.EXIF,
        text="2024:12:28 00:01:06",
        field="DateTimeOriginal",
    )


def test_falls_back_to_create_date(tmp_path: Path) -> None:
    path = _make_jpeg(tmp_path / "b.jpg")
    _write_tags(path, "-CreateDate=2024:12:29 01:02:03")

    result = photo.read_photo_time(path)

    assert result == RawTime(
        source=TimeSource.EXIF,
        text="2024:12:29 01:02:03",
        field="CreateDate",
    )


@pytest.mark.parametrize(
    "bad_original",
    [
        "1979:12:31 23:59:59",  # 早于 1980
        "1970:01:01 00:00:00",  # 未设置
        "2099:01:01 00:00:00",  # 晚于 now+1 年
        "2024:02:30 10:00:00",  # 日历上不存在
    ],
)
def test_invalid_datetime_original_falls_back_to_next_tag(
    tmp_path: Path, bad_original: str
) -> None:
    path = _make_jpeg(tmp_path / "c.jpg")
    _write_tags(
        path,
        f"-DateTimeOriginal={bad_original}",
        "-CreateDate=2024:06:01 12:00:00",
    )

    result = photo.read_photo_time(path)

    # 只有做了语法、日历和合法范围校验，才会正确退到 CreateDate。
    assert result == RawTime(
        source=TimeSource.EXIF,
        text="2024:06:01 12:00:00",
        field="CreateDate",
    )


def test_all_invalid_returns_none(tmp_path: Path) -> None:
    path = _make_jpeg(tmp_path / "d.jpg")
    _write_tags(path, "-DateTimeOriginal=1970:01:01 00:00:00")

    assert photo.read_photo_time(path) is None


def test_does_not_use_modify_date(tmp_path: Path) -> None:
    path = _make_jpeg(tmp_path / "e.jpg")
    _write_tags(path, "-ModifyDate=2024:12:28 00:01:06")

    assert photo.read_photo_time(path) is None


def test_does_not_use_xmp_datetime_original(tmp_path: Path) -> None:
    path = _make_jpeg(tmp_path / "f.jpg")
    _write_tags(path, "-XMP:DateTimeOriginal=2024:12:28 00:01:06")

    assert photo.read_photo_time(path) is None


def test_read_photo_time_missing_or_corrupt_returns_none(tmp_path: Path) -> None:
    corrupt = tmp_path / "corrupt.jpg"
    corrupt.write_text("not an image", encoding="utf-8")

    assert photo.read_photo_time(tmp_path / "missing.jpg") is None
    assert photo.read_photo_time(corrupt) is None


def test_read_photo_times_skips_unreadable_files(tmp_path: Path) -> None:
    good1 = _make_jpeg(tmp_path / "good1.jpg")
    good2 = _make_jpeg(tmp_path / "good2.jpg")
    _write_tags(good1, "-DateTimeOriginal=2024:12:28 00:01:06")
    _write_tags(good2, "-DateTimeOriginal=2024:12:29 00:01:06")
    corrupt = tmp_path / "corrupt.jpg"
    corrupt.write_text("not an image", encoding="utf-8")
    missing = tmp_path / "missing.jpg"

    result = photo.read_photo_times([good1, corrupt, missing, good2])

    assert set(result) == {good1, good2}
    assert result[good1].text == "2024:12:28 00:01:06"
    assert result[good2].text == "2024:12:29 00:01:06"


def test_read_photo_times_parallel_many_files(tmp_path: Path) -> None:
    paths: list[Path] = []
    for index in range(24):
        path = _make_jpeg(tmp_path / f"many_{index:02d}.jpg")
        _write_tags(
            path,
            f"-DateTimeOriginal=2024:12:28 00:00:{index:02d}",
        )
        paths.append(path)

    result = photo.read_photo_times(paths)

    assert len(result) == 24
    for index, path in enumerate(paths):
        assert result[path].text == f"2024:12:28 00:00:{index:02d}"


def test_invalid_utf8_filename_falls_back_to_exiftool(tmp_path: Path) -> None:
    good = _make_jpeg(tmp_path / "good.jpg")
    _write_tags(good, "-DateTimeOriginal=2024:12:28 00:01:06")
    bad = tmp_path / ("bad\udcffname.jpg")
    shutil.copyfile(good, bad)

    result = photo.read_photo_time(bad)

    assert result == RawTime(
        source=TimeSource.EXIF,
        text="2024:12:28 00:01:06",
        field="DateTimeOriginal",
    )


def test_gexivy_unavailable_falls_back_to_exiftool(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    path = _make_jpeg(tmp_path / "g.jpg")
    _write_tags(path, "-DateTimeOriginal=2024:12:28 00:01:06")
    monkeypatch.setattr(photo, "_gexivy_module", lambda: None)

    assert photo.read_photo_time(path) == RawTime(
        source=TimeSource.EXIF,
        text="2024:12:28 00:01:06",
        field="DateTimeOriginal",
    )
    assert photo.read_photo_times([path]) == {
        path: RawTime(
            source=TimeSource.EXIF,
            text="2024:12:28 00:01:06",
            field="DateTimeOriginal",
        )
    }


def test_gexivy_is_used_before_exiftool(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    if photo._gexivy_module() is None:
        pytest.skip("GExiv2 不可用")
    path = _make_jpeg(tmp_path / "h.jpg")
    _write_tags(path, "-DateTimeOriginal=2024:12:28 00:01:06")

    def fail_if_called(paths: object) -> dict[Path, RawTime]:
        raise AssertionError("GExiv2 读到时间时不应调用 exiftool")

    monkeypatch.setattr(photo, "_read_photo_times_exiftool", fail_if_called)

    assert photo.read_photo_time(path) is not None
    assert photo.read_photo_times([path]) == {path: photo.read_photo_time(path)}


def test_reading_does_not_modify_file(tmp_path: Path) -> None:
    path = _make_jpeg(tmp_path / "i.jpg")
    _write_tags(path, "-DateTimeOriginal=2024:12:28 00:01:06")
    before = path.read_bytes()
    stat_before = path.stat()

    photo.read_photo_time(path)
    photo.read_photo_times([path])

    assert path.read_bytes() == before
    assert path.stat().st_mtime_ns == stat_before.st_mtime_ns


# ---------------------------------------------------------------- TimeReader 门面


def test_time_reader_delegates() -> None:
    calls: list[tuple[str, object]] = []
    photo_path = Path("/photo.jpg")
    video_path = Path("/video.mp4")
    raw = RawTime(source=TimeSource.EXIF, text="2024:12:28 00:01:06")

    def read_photo(paths: object) -> dict[Path, RawTime]:
        calls.append(("photo", list(paths)))  # type: ignore[arg-type]
        return {photo_path: raw}

    def read_video(paths: object, *, on_progress: object = None, cancel: object = None):
        calls.append(("video", (list(paths), on_progress, cancel)))  # type: ignore[arg-type]
        return {video_path: raw}

    def read_single(path: Path) -> RawTime:
        calls.append(("single", path))
        return raw

    reader = metadata.time_reader(read_photo, read_video, read_single)  # type: ignore[arg-type]
    progress = lambda done, total: None  # noqa: E731
    token = object()

    assert reader.read_photo_times([photo_path]) == {photo_path: raw}
    assert reader.read_video_times(
        [video_path], on_progress=progress, cancel=token  # type: ignore[arg-type]
    ) == {video_path: raw}
    assert reader.read_time(photo_path) == raw

    assert calls[0] == ("photo", [photo_path])
    video_call = calls[1][1]
    assert video_call[0] == [video_path]
    assert video_call[1] is progress
    assert video_call[2] is token
    assert calls[2] == ("single", photo_path)


def test_read_time_dispatches_by_extension(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    calls: list[tuple[str, Path]] = []
    raw = RawTime(source=TimeSource.CONTAINER, text="2024:12:28 00:01:06")

    def fake_photo(path: Path) -> RawTime:
        calls.append(("photo", path))
        return raw

    def fake_video(path: Path) -> RawTime:
        calls.append(("video", path))
        return raw

    monkeypatch.setattr(photo, "read_photo_time", fake_photo)
    monkeypatch.setattr(video, "read_video_time", fake_video)

    assert metadata.read_time(Path("clip.MP4")) == raw
    assert metadata.read_time(Path("photo.CR3")) == raw
    assert metadata.read_time(Path("unknown.xyz")) == raw

    assert [kind for kind, _ in calls] == ["video", "photo", "photo"]


def test_read_time_swallows_errors(monkeypatch: pytest.MonkeyPatch) -> None:
    def boom(path: Path) -> RawTime:
        raise OSError("坏文件")

    monkeypatch.setattr(photo, "read_photo_time", boom)

    assert metadata.read_time(Path("x.jpg")) is None


def test_default_reader_returns_usable_object() -> None:
    reader = metadata.default_reader()
    assert callable(reader.read_photo_times)
    assert callable(reader.read_video_times)
    assert callable(reader.read_time)
    # 空输入不启动任何子进程。
    assert reader.read_photo_times([]) == {}
    assert reader.read_video_times([]) == {}
