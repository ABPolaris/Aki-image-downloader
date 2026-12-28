"""视频容器时间读取（metadata/video.py）的单元测试。"""

from __future__ import annotations

import os
import shutil
import subprocess
import threading
import time
from datetime import datetime, timedelta, timezone
from pathlib import Path

import pytest

from aki_image_downloader import metadata
from aki_image_downloader.core.cancel import Cancelled, CancelToken
from aki_image_downloader.core.capture_time import parse_exif_datetime, resolve
from aki_image_downloader.core.models import (
    MediaKind,
    RawTime,
    TimeOffsetSetting,
    TimeSource,
)
from aki_image_downloader.metadata import video

pytestmark = pytest.mark.skipif(
    shutil.which("ffmpeg") is None or shutil.which("exiftool") is None,
    reason="需要 ffmpeg 和 exiftool 生成/读取样本",
)

NOW = datetime(2026, 12, 28, 12, 0, 0)
TZ8 = timezone(timedelta(hours=8))


def _make_video(path: Path, *, mkv: bool = False, creation_time: str | None = None) -> Path:
    path.parent.mkdir(parents=True, exist_ok=True)
    command = [
        "ffmpeg", "-v", "error",
        "-f", "lavfi", "-i", "color=c=black:s=32x32:d=0.2",
        "-c:v", "mpeg4",
    ]
    if creation_time is not None:
        command += ["-metadata", f"creation_time={creation_time}"]
    command += ["-y", str(path)]
    result = subprocess.run(command, capture_output=True)
    assert result.returncode == 0, result.stderr.decode("utf-8", "replace")
    return path


def _write_tags(path: Path, *tags: str) -> None:
    result = subprocess.run(
        ["exiftool", "-overwrite_original", *tags, str(path)],
        capture_output=True,
    )
    assert result.returncode == 0, result.stderr.decode("utf-8", "replace")


def _raw_time_from_record(
    record: dict[str, object], *, now: datetime = NOW
) -> RawTime | None:
    return video._raw_time_from_record(record, now=now)


# ---------------------------------------------------------------- 记录解析（4.3）


def test_field_precedence_and_validation() -> None:
    record = {
        "DateTimeOriginal": "1979:12:31 23:59:59",
        "CreateDate": "2024:02:30 10:00:00",  # 日历上不存在
        "MediaCreateDate": "2024:12:28 00:01:06",
    }

    result = _raw_time_from_record(record)

    assert result == RawTime(
        source=TimeSource.CONTAINER,
        text="2024:12:28 00:01:06",
        field="MediaCreateDate",
    )


def test_datetime_original_wins_when_valid() -> None:
    record = {
        "DateTimeOriginal": "2024:12:28 00:01:06",
        "CreateDate": "2024:12:29 01:02:03",
        "MediaCreateDate": "2024:12:30 02:03:04",
    }

    result = _raw_time_from_record(record)

    assert result is not None
    assert result.field == "DateTimeOriginal"
    assert result.text == "2024:12:28 00:01:06"


def test_media_create_date_used_when_first_two_invalid() -> None:
    record = {
        "DateTimeOriginal": "2099:01:01 00:00:00",
        "CreateDate": "0000:00:00 00:00:00",
        "MediaCreateDate": "2024:12:28 00:01:06",
    }

    result = _raw_time_from_record(record)

    assert result is not None
    assert result.field == "MediaCreateDate"


def test_all_invalid_or_missing_returns_none() -> None:
    assert _raw_time_from_record({}) is None
    assert (
        _raw_time_from_record(
            {
                "DateTimeOriginal": "1970:01:01 00:00:00",
                "CreateDate": "0000:00:00 00:00:00",
            }
        )
        is None
    )
    # 不用 ModifyDate；也不把 ©day 当创建时间字段
    assert _raw_time_from_record({"ModifyDate": "2024:12:28 00:01:06"}) is None
    assert (
        _raw_time_from_record({"ContentCreateDate": "2024:12:28 00:01:06+08:00"})
        is None
    )


def test_offset_from_matching_tag() -> None:
    record = {
        "DateTimeOriginal": "2024:12:28 00:01:06",
        "OffsetTimeOriginal": "+08:00",
        "OffsetTimeDigitized": "-05:00",
    }

    result = _raw_time_from_record(record)

    assert result is not None
    assert result.text == "2024:12:28 00:01:06"
    assert result.offset == "+08:00"


@pytest.mark.parametrize(
    ("field", "offset_tag", "offset_value"),
    [
        ("DateTimeOriginal", "OffsetTimeOriginal", "+08:00"),
        ("CreateDate", "OffsetTimeDigitized", "+09:30"),
        ("MediaCreateDate", "OffsetTime", "-03:00"),
    ],
)
def test_offset_tag_matches_selected_field(
    field: str, offset_tag: str, offset_value: str
) -> None:
    record = {field: "2024:12:28 00:01:06", offset_tag: offset_value}

    result = _raw_time_from_record(record)

    assert result is not None
    assert result.field == field
    assert result.offset == offset_value


def test_offset_from_quicktime_day_when_no_offset_tag() -> None:
    record = {
        "CreateDate": "2024:12:28 00:01:06",
        "ContentCreateDate": "2024:12:28 00:01:06+08:00",
    }

    result = _raw_time_from_record(record)

    assert result is not None
    assert result.field == "CreateDate"
    assert result.offset == "+08:00"


def test_quicktime_day_without_offset_does_not_mark_offset() -> None:
    record = {
        "CreateDate": "2024:12:28 00:01:06",
        "ContentCreateDate": "2024:12:28 00:01:06",
    }

    result = _raw_time_from_record(record)

    assert result is not None
    assert result.offset is None


def test_z_suffix_is_utc_not_local_offset() -> None:
    record = {"DateTimeOriginal": "2024:12:27 16:01:06Z"}

    result = _raw_time_from_record(record)

    assert result is not None
    assert result.offset is None
    assert result.text == "2024:12:27 16:01:06Z"


def test_numeric_offset_suffix_in_text() -> None:
    record = {"DateTimeOriginal": "2024:12:28 00:01:06+08:00"}

    result = _raw_time_from_record(record)

    assert result is not None
    assert result.offset == "+08:00"
    assert result.text == "2024:12:28 00:01:06+08:00"


def test_offset_tag_z_is_not_local_offset() -> None:
    record = {
        "DateTimeOriginal": "2024:12:28 00:01:06",
        "OffsetTimeOriginal": "Z",
    }

    result = _raw_time_from_record(record)

    assert result is not None
    assert result.offset is None


# ---------------------------------------------------------------- 真实文件


def test_acceptance_26_offset_with_content_create_date(tmp_path: Path) -> None:
    path = _make_video(tmp_path / "P1013814.MP4")
    _write_tags(
        path,
        "-QuickTime:CreateDate=2024:12:28 00:01:06",
        "-QuickTime:ContentCreateDate=2024:12:28 00:01:06+08:00",
    )
    # mtime 故意偏移 8 小时，不应影响判断。
    shifted = int(datetime(2024, 12, 28, 8, 1, 6, tzinfo=timezone.utc).timestamp())
    os.utime(path, (shifted, shifted))

    result = video.read_video_time(path)

    # 验收 26 的形状：offset 非 None，text 是相机本地时间
    assert result == RawTime(
        source=TimeSource.CONTAINER,
        text="2024:12:28 00:01:06",
        offset="+08:00",
        field="CreateDate",
    )
    resolved = resolve(
        result,
        name=path.name,
        mtime_ns=path.stat().st_mtime_ns,
        kind=MediaKind.VIDEO,
        offset=TimeOffsetSetting(),
        now=NOW,
        local_tz=timezone.utc,
    )
    assert resolved.value == datetime(2024, 12, 28, 0, 1, 6)
    assert resolved.source == TimeSource.CONTAINER


def test_without_offset_text_is_utc(tmp_path: Path) -> None:
    path = _make_video(tmp_path / "clip.mp4")
    _write_tags(path, "-QuickTime:CreateDate=2024:12:28 00:01:06")

    raw = video.read_video_time(path)

    assert raw is not None
    assert raw.offset is None
    assert raw.field == "CreateDate"
    parsed = parse_exif_datetime(raw.text or "")
    assert parsed is not None
    resolved = resolve(
        raw,
        name=path.name,
        mtime_ns=path.stat().st_mtime_ns,
        kind=MediaKind.VIDEO,
        offset=TimeOffsetSetting(),
        now=NOW,
        local_tz=TZ8,
    )
    assert resolved.value == parsed.replace(tzinfo=timezone.utc).astimezone(TZ8).replace(
        tzinfo=None
    )


def test_quicktime_datetime_original_preferred(tmp_path: Path) -> None:
    path = _make_video(tmp_path / "orig.mp4")
    _write_tags(
        path,
        "-QuickTime:DateTimeOriginal=2024:12:28 00:01:06+08:00",
        "-QuickTime:CreateDate=2024:12:29 01:02:03",
    )

    raw = video.read_video_time(path)

    assert raw is not None
    assert raw.field == "DateTimeOriginal"
    assert raw.text is not None
    assert raw.text.startswith("2024:12:28 00:01:06")


def test_mkv_z_time_is_treated_as_utc(tmp_path: Path) -> None:
    path = _make_video(
        tmp_path / "clip.mkv",
        mkv=True,
        creation_time="2024-12-28T00:01:06+08:00",
    )

    raw = video.read_video_time(path)

    assert raw is not None
    assert raw.offset is None
    assert raw.field == "DateTimeOriginal"
    assert raw.text is not None and raw.text.endswith("Z")
    parsed = parse_exif_datetime(raw.text)
    assert parsed is not None
    resolved = resolve(
        raw,
        name=path.name,
        mtime_ns=path.stat().st_mtime_ns,
        kind=MediaKind.VIDEO,
        offset=TimeOffsetSetting(),
        now=NOW,
        local_tz=TZ8,
    )
    assert resolved.value == parsed.replace(tzinfo=timezone.utc).astimezone(TZ8).replace(
        tzinfo=None
    )


def test_no_valid_time_missing_and_corrupt(tmp_path: Path) -> None:
    fresh = _make_video(tmp_path / "fresh.mp4")
    corrupt = tmp_path / "corrupt.mp4"
    corrupt.write_text("not a video", encoding="utf-8")

    assert video.read_video_time(fresh) is None
    assert video.read_video_time(corrupt) is None
    assert video.read_video_time(tmp_path / "missing.mp4") is None


def test_invalid_utf8_filename(tmp_path: Path) -> None:
    good = _make_video(tmp_path / "good.mp4")
    _write_tags(good, "-QuickTime:DateTimeOriginal=2024:12:28 00:01:06+08:00")
    bad = tmp_path / ("bad\udcffname.mp4")
    shutil.copyfile(good, bad)

    raw = video.read_video_time(bad)

    assert raw is not None
    assert raw.field == "DateTimeOriginal"
    assert raw.text is not None
    assert raw.text.startswith("2024:12:28 00:01:06")


# ---------------------------------------------------------------- 批量、进度与取消


def test_batch_progress_and_problem_files(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    paths: list[Path] = []
    for index in range(3):
        path = _make_video(tmp_path / f"clip_{index}.mp4")
        _write_tags(path, f"-QuickTime:DateTimeOriginal=2024:12:28 00:0{index}:06")
        paths.append(path)
    bad = tmp_path / ("bad\udcffname.mp4")
    shutil.copyfile(paths[0], bad)
    paths.append(bad)
    corrupt = tmp_path / "corrupt.mp4"
    corrupt.write_text("not a video", encoding="utf-8")
    missing = tmp_path / "missing.mp4"
    all_paths = [*paths, corrupt, missing]

    # 强制分 3 批：2 + 2 + 1
    monkeypatch.setattr(metadata, "_EXIFTOOL_BATCH_FILES", 2)
    progress: list[tuple[int, int]] = []
    result = video.read_video_times(
        all_paths,
        on_progress=lambda done, total: progress.append((done, total)),
    )

    assert set(result) == set(paths)
    assert result[bad].text == result[paths[0]].text
    assert progress == [(2, 6), (4, 6), (6, 6)]


def test_batches_run_concurrently_with_limit(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    paths = [tmp_path / f"clip_{index}.mp4" for index in range(12)]
    state = {"active": 0, "max": 0}
    lock = threading.Lock()

    def fake_run(batch, tags, *, cancel=None):
        with lock:
            state["active"] += 1
            state["max"] = max(state["max"], state["active"])
        try:
            time.sleep(0.15)
            return [{"SourceFile": str(path)} for path in batch]
        finally:
            with lock:
                state["active"] -= 1

    monkeypatch.setattr(metadata, "_EXIFTOOL_BATCH_FILES", 1)
    monkeypatch.setattr(metadata, "_run_exiftool_once", fake_run)

    result = metadata.exiftool_records(paths, ["-DateTimeOriginal"])

    # 12 批同时只允许最多 4 批在跑；实际也应当能跑满 4 批
    assert state["max"] == 4
    assert set(result) == set(range(12))
    for index, path in enumerate(paths):
        assert result[index]["SourceFile"] == str(path)


def test_progress_is_monotonic_and_ends_with_total(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    paths = [tmp_path / f"clip_{index}.mp4" for index in range(5)]
    delays = {"clip_0.mp4": 0.2, "clip_2.mp4": 0.08, "clip_4.mp4": 0.02}

    def fake_run(batch, tags, *, cancel=None):
        time.sleep(delays.get(batch[0].name, 0.0))
        return [{"SourceFile": str(path)} for path in batch]

    monkeypatch.setattr(metadata, "_EXIFTOOL_BATCH_FILES", 2)
    monkeypatch.setattr(metadata, "_run_exiftool_once", fake_run)
    progress: list[tuple[int, int]] = []

    result = metadata.exiftool_records(
        paths,
        ["-DateTimeOriginal"],
        on_batch=lambda done, total: progress.append((done, total)),
    )

    assert set(result) == set(range(5))
    assert len(progress) == 3
    assert all(total == 5 for _done, total in progress)
    dones = [done for done, _total in progress]
    assert dones == sorted(dones)
    assert len(set(dones)) == len(dones)
    assert progress[-1] == (5, 5)
    assert progress.count((5, 5)) == 1


def test_failed_batch_only_affects_that_batch(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    paths = [tmp_path / f"clip_{index}.mp4" for index in range(5)]

    def fake_run(batch, tags, *, cancel=None):
        if batch[0].name == "clip_2.mp4":
            return None  # 这一批失败
        return [{"SourceFile": str(path)} for path in batch]

    monkeypatch.setattr(metadata, "_EXIFTOOL_BATCH_FILES", 2)
    monkeypatch.setattr(metadata, "_run_exiftool_once", fake_run)
    progress: list[tuple[int, int]] = []

    result = metadata.exiftool_records(
        paths,
        ["-DateTimeOriginal"],
        on_batch=lambda done, total: progress.append((done, total)),
    )

    # 第 2 批（下标 2、3）失败，其余批次的结果正常合并
    assert set(result) == {0, 1, 4}
    assert progress[-1] == (5, 5)


def test_read_video_times_empty(tmp_path: Path) -> None:
    progress: list[tuple[int, int]] = []
    assert video.read_video_times([], on_progress=lambda d, t: progress.append((d, t))) == {}
    assert progress == []


def test_missing_exiftool_returns_empty(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    path = _make_video(tmp_path / "clip.mp4")
    _write_tags(path, "-QuickTime:DateTimeOriginal=2024:12:28 00:01:06")
    empty_bin = tmp_path / "empty-bin"
    empty_bin.mkdir()
    monkeypatch.setenv("PATH", str(empty_bin))

    assert video.read_video_time(path) is None
    assert video.read_video_times([path]) == {}


def test_cancel_kills_exiftool_subprocess(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    fake_bin = tmp_path / "bin"
    fake_bin.mkdir()
    marker = tmp_path / "started"
    script = fake_bin / "exiftool"
    script.write_text(
        "#!/bin/sh\n"
        'printf started > "$AKI_FAKE_EXIFTOOL_MARKER"\n'
        "exec sleep 60\n",
        encoding="utf-8",
    )
    script.chmod(0o755)
    monkeypatch.setenv(
        "PATH", f"{fake_bin}{os.pathsep}{os.environ.get('PATH', '')}"
    )
    monkeypatch.setenv("AKI_FAKE_EXIFTOOL_MARKER", str(marker))
    video_path = tmp_path / "clip.mp4"
    video_path.write_bytes(b"x")

    token = CancelToken()
    outcome: list[BaseException] = []

    def run() -> None:
        try:
            video.read_video_times([video_path], cancel=token)
        except BaseException as exc:  # noqa: BLE001 - 测试记录异常
            outcome.append(exc)

    thread = threading.Thread(target=run, daemon=True)
    thread.start()
    try:
        deadline = time.monotonic() + 5
        while not marker.exists() and time.monotonic() < deadline:
            time.sleep(0.01)
        assert marker.exists(), "伪 exiftool 没有启动"
    finally:
        started = time.monotonic()
        token.cancel()
        thread.join(5)

    assert not thread.is_alive(), "取消后子进程没有结束"
    assert time.monotonic() - started < 3
    assert len(outcome) == 1
    assert isinstance(outcome[0], Cancelled)


def test_cancel_stops_concurrent_batches_without_orphans(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    fake_bin = tmp_path / "bin"
    fake_bin.mkdir()
    pid_dir = tmp_path / "pids"
    pid_dir.mkdir()
    script = fake_bin / "exiftool"
    script.write_text(
        "#!/bin/sh\n"
        'printf "%s" "$$" > "$AKI_FAKE_EXIFTOOL_PID_DIR/$$.pid"\n'
        "exec sleep 60\n",
        encoding="utf-8",
    )
    script.chmod(0o755)
    monkeypatch.setenv(
        "PATH", f"{fake_bin}{os.pathsep}{os.environ.get('PATH', '')}"
    )
    monkeypatch.setenv("AKI_FAKE_EXIFTOOL_PID_DIR", str(pid_dir))
    monkeypatch.setattr(metadata, "_EXIFTOOL_BATCH_FILES", 1)
    paths = [tmp_path / f"clip_{index}.mp4" for index in range(6)]

    def read_pids() -> list[int]:
        pids: list[int] = []
        for pid_file in pid_dir.glob("*.pid"):
            try:
                text = pid_file.read_text(encoding="utf-8").strip()
            except OSError:
                continue
            if text.isdigit():
                pids.append(int(text))
        return pids

    def alive_pids() -> list[int]:
        alive: list[int] = []
        for pid in read_pids():
            try:
                os.kill(pid, 0)
            except ProcessLookupError:
                continue
            except PermissionError:
                alive.append(pid)
                continue
            alive.append(pid)
        return alive

    token = CancelToken()
    outcome: list[BaseException] = []

    def run() -> None:
        try:
            metadata.exiftool_records(
                paths,
                ["-DateTimeOriginal"],
                cancel=token,
            )
        except BaseException as exc:  # noqa: BLE001 - 测试记录异常
            outcome.append(exc)

    thread = threading.Thread(target=run, daemon=True)
    thread.start()
    try:
        deadline = time.monotonic() + 5
        while len(read_pids()) < 4 and time.monotonic() < deadline:
            time.sleep(0.01)
        # 6 批中同时最多启动 4 批
        assert len(read_pids()) == 4
    finally:
        started = time.monotonic()
        token.cancel()
        thread.join(5)

    assert not thread.is_alive(), "取消后批次线程没有结束"
    assert time.monotonic() - started < 3
    assert len(outcome) == 1
    assert isinstance(outcome[0], Cancelled)

    time.sleep(0.1)
    # 还没开始的第 5、6 批没有启动
    assert len(read_pids()) == 4
    # 4 个慢脚本进程都被杀掉并由父进程回收，不留孤儿/僵尸
    deadline = time.monotonic() + 2
    while alive_pids() and time.monotonic() < deadline:
        time.sleep(0.02)
    assert alive_pids() == []


def test_cancel_before_start_raises(tmp_path: Path) -> None:
    path = _make_video(tmp_path / "clip.mp4")
    token = CancelToken()
    token.cancel()

    with pytest.raises(Cancelled):
        video.read_video_times([path], cancel=token)
