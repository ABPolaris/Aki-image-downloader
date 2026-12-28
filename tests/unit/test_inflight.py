"""残留清理记录（core/inflight.py）的单元测试。"""

from __future__ import annotations

from dataclasses import replace
from pathlib import Path

import pytest

from aki_image_downloader.core import inflight, paths
from aki_image_downloader.core import target as target_module
from aki_image_downloader.core.inflight import InflightRecord, is_temp_of, temp_name


@pytest.fixture(autouse=True)
def _isolate_state(xdg):
    return xdg


@pytest.fixture
def volume(tmp_path: Path):
    result = target_module.identify_volume(tmp_path)
    assert result is not None
    return result


def _write_record(
    batch_id: str,
    target_root: Path,
    volume,
    dirs: tuple[str, ...] = ("",),
) -> InflightRecord:
    record = InflightRecord(
        batch_id=batch_id,
        target_root=str(target_root),
        volume=volume,
        dirs=dirs,
    )
    inflight.write_record(record)
    return record


def _own_temp(root: Path, batch_id: str, seq: int = 1, content: bytes = b"partial") -> Path:
    root.mkdir(parents=True, exist_ok=True)
    path = root / temp_name(batch_id, seq)
    path.write_bytes(content)
    return path


# ---------------------------------------------------------------- 名字


def test_temp_name_and_is_temp_of() -> None:
    name = temp_name("20261228001230-a3f9", 7)
    assert name == ".aki-image-downloader.20261228001230-a3f9.7.part"
    assert is_temp_of(name, "20261228001230-a3f9")
    assert not is_temp_of(name, "20261228001230-bbbb")
    # 批次号前缀相同也不能误判
    assert not is_temp_of(
        ".aki-image-downloader.20261228001230-a3f9x.1.part",
        "20261228001230-a3f9",
    )
    assert not is_temp_of(".aki-image-downloader.20261228001230-a3f9.1.part.bak", "20261228001230-a3f9")
    assert not is_temp_of("IMG.JPG", "20261228001230-a3f9")


# ---------------------------------------------------------------- 记录读写


def test_write_read_remove_and_fsync_parent(
    tmp_path: Path, volume, monkeypatch: pytest.MonkeyPatch
) -> None:
    calls: list[Path] = []
    real_fsync = inflight._fsync_dir

    def spy(path: Path) -> None:
        calls.append(Path(path))
        real_fsync(path)

    monkeypatch.setattr(inflight, "_fsync_dir", spy)
    root = tmp_path / "target"
    root.mkdir()
    record = _write_record("20261228001230-aaaa", root, volume, ("", "sub"))

    # 首次创建 inflight/ 时对父目录（状态目录）fsync，之后不再重复
    assert paths.state_dir() in calls
    assert paths.inflight_dir() in calls
    records = inflight.read_records()
    assert records == [record]
    assert inflight.read_records()[0].dirs == ("", "sub")

    calls.clear()
    _write_record("20261228001230-aaaa", root, volume, ("", "sub", "sub/deep"))
    assert paths.state_dir() not in calls
    assert paths.inflight_dir() in calls
    assert inflight.read_records()[0].dirs == ("", "sub", "sub/deep")

    calls.clear()
    inflight.remove_record("20261228001230-aaaa")
    assert inflight.read_records() == []
    assert paths.inflight_dir() in calls
    assert paths.inflight_dir().parent not in calls


def test_read_records_skips_corrupt_and_leaves_it(tmp_path: Path, volume) -> None:
    root = tmp_path / "target"
    root.mkdir()
    _write_record("20261228001230-aaaa", root, volume)
    inflight_dir = paths.inflight_dir()
    bad = inflight_dir / "20261228001230-bbbb.json"
    bad.write_text("{not json", encoding="utf-8")
    hidden = inflight_dir / ".20261228001230-cccc.json.tmp"
    hidden.write_text("{}", encoding="utf-8")

    records = inflight.read_records()
    assert [record.batch_id for record in records] == ["20261228001230-aaaa"]
    assert bad.exists()
    assert hidden.exists()


# ---------------------------------------------------------------- 清理


def test_cleanup_only_removes_this_batchs_temps_in_listed_dirs(
    tmp_path: Path, volume
) -> None:
    batch = "20261228001230-aaaa"
    other = "20261228001230-bbbb"
    root = tmp_path / "target"
    sub = root / "sub"
    other_dir = root / "other"
    own_root = _own_temp(root, batch, 1)
    other_batch = _own_temp(root, other, 1)
    formal = root / "IMG.JPG"
    formal.write_bytes(b"keep")
    wrong_suffix = root / f"{inflight.TEMP_PREFIX}{batch}.1.part.bak"
    wrong_suffix.write_bytes(b"keep")
    own_sub = _own_temp(sub, batch, 2)
    other_sub = sub / temp_name(other, 3)
    other_sub.write_bytes(b"keep")
    unlisted = _own_temp(other_dir, batch, 4)
    _write_record(batch, root, volume, ("", "sub"))
    progress: list[str] = []

    cleaned = inflight.cleanup_residues(on_progress=progress.append)

    assert cleaned == [batch]
    assert progress == [batch]
    assert not own_root.exists()
    assert not own_sub.exists()
    assert other_batch.exists()
    assert formal.exists()
    assert wrong_suffix.exists()
    assert other_sub.exists()
    assert unlisted.exists()
    assert inflight.read_records() == []


def test_cleanup_keeps_record_when_volume_does_not_match(tmp_path: Path, volume) -> None:
    root = tmp_path / "target"
    temp = _own_temp(root, "20261228001230-aaaa")
    # 换成另一块盘的标识
    other_volume = replace(volume, uuid="another-uuid", label="OTHER")
    _write_record("20261228001230-aaaa", root, other_volume)

    cleaned = inflight.cleanup_residues()

    assert cleaned == []
    assert temp.exists()
    assert len(inflight.read_records()) == 1


def test_cleanup_keeps_record_when_volume_unavailable(
    tmp_path: Path, volume, monkeypatch: pytest.MonkeyPatch
) -> None:
    root = tmp_path / "target"
    temp = _own_temp(root, "20261228001230-aaaa")
    _write_record("20261228001230-aaaa", root, volume)
    monkeypatch.setattr(target_module, "identify_volume", lambda path: None)

    assert inflight.cleanup_residues() == []
    assert temp.exists()
    assert len(inflight.read_records()) == 1


def test_cleanup_missing_root_does_not_recreate_and_removes_record(
    tmp_path: Path, volume
) -> None:
    missing = tmp_path / "not-created" / "target"
    _write_record("20261228001230-aaaa", missing, volume)

    cleaned = inflight.cleanup_residues()

    assert cleaned == ["20261228001230-aaaa"]
    assert not missing.exists()
    assert not missing.parent.exists()
    assert inflight.read_records() == []


def test_cleanup_missing_root_keeps_record_when_volume_unavailable(
    tmp_path: Path, volume, monkeypatch: pytest.MonkeyPatch
) -> None:
    missing = tmp_path / "not-created" / "target"
    _write_record("20261228001230-aaaa", missing, volume)
    monkeypatch.setattr(target_module, "identify_volume", lambda path: None)

    assert inflight.cleanup_residues() == []
    assert len(inflight.read_records()) == 1
    assert not missing.exists()


def test_cleanup_missing_subdir_is_not_an_error(tmp_path: Path, volume) -> None:
    root = tmp_path / "target"
    root.mkdir()
    temp = _own_temp(root, "20261228001230-aaaa")
    _write_record("20261228001230-aaaa", root, volume, ("", "does-not-exist"))

    assert inflight.cleanup_residues() == ["20261228001230-aaaa"]
    assert not temp.exists()
    assert inflight.read_records() == []


def test_cleanup_keeps_record_when_delete_fails(
    tmp_path: Path, volume, monkeypatch: pytest.MonkeyPatch
) -> None:
    root = tmp_path / "target"
    temp = _own_temp(root, "20261228001230-aaaa")
    _write_record("20261228001230-aaaa", root, volume)

    def deny(self, rel_dir: str, name: str) -> None:
        raise PermissionError("denied")

    monkeypatch.setattr(target_module.TargetRoot, "remove_temp", deny)

    assert inflight.cleanup_residues() == []
    assert temp.exists()
    assert len(inflight.read_records()) == 1


def test_cleanup_does_not_follow_symlink_dirs_or_delete_symlink_temp(
    tmp_path: Path, volume
) -> None:
    root = tmp_path / "target"
    root.mkdir()
    outside = tmp_path / "outside"
    outside.mkdir()
    outside_temp = outside / temp_name("20261228001230-aaaa", 1)
    outside_temp.write_bytes(b"precious")
    (root / "link").symlink_to(outside)
    precious = tmp_path / "precious"
    precious.write_bytes(b"precious")
    link_temp = root / temp_name("20261228001230-aaaa", 2)
    link_temp.symlink_to(precious)
    _write_record(
        "20261228001230-aaaa",
        root,
        volume,
        ("", "link"),
    )

    inflight.cleanup_residues()

    assert outside_temp.read_bytes() == b"precious"
    assert precious.read_bytes() == b"precious"
    # 符号链接本身不能跟随，也不会被当成普通临时文件删除
    assert link_temp.is_symlink()
    assert (root / "link").is_symlink()


def test_cleanup_multiple_records_only_removes_cleaned_ones(
    tmp_path: Path, volume
) -> None:
    root = tmp_path / "target"
    good = "20261228001230-aaaa"
    bad = "20261228001230-bbbb"
    good_temp = _own_temp(root, good)
    bad_temp = _own_temp(root, bad)
    _write_record(good, root, volume)
    _write_record(bad, root, replace(volume, uuid="other"))

    cleaned = inflight.cleanup_residues()

    assert cleaned == [good]
    assert not good_temp.exists()
    assert bad_temp.exists()
    assert [record.batch_id for record in inflight.read_records()] == [bad]
