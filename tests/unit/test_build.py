"""单文件可执行程序打包（scripts/build.py）的测试。"""

from __future__ import annotations

import os
import stat
import subprocess
import sys
import textwrap
import time
import zipfile
from pathlib import Path

import pytest

from aki_image_downloader import APP_ID

REPO_ROOT = Path(__file__).resolve().parents[2]
BUILD_SCRIPT = REPO_ROOT / "scripts" / "build.py"
ICON_SOURCE = (
    REPO_ROOT
    / "data"
    / "icons"
    / "hicolor"
    / "scalable"
    / "apps"
    / f"{APP_ID}.svg"
)


@pytest.fixture(scope="module")
def built_app(tmp_path_factory: pytest.TempPathFactory) -> Path:
    """用 build.py 构建一次，供本文件里的测试共用。"""
    output = tmp_path_factory.mktemp("build") / "aki-image-downloader"
    result = subprocess.run(
        [sys.executable, str(BUILD_SCRIPT), "--output", str(output)],
        cwd=REPO_ROOT,
        capture_output=True,
        text=True,
    )
    assert result.returncode == 0, result.stderr
    assert output.is_file()
    return output


def test_build_creates_executable_zipapp(built_app: Path) -> None:
    # 可执行位固定 0755，默认 shebang 走 env python3。
    assert stat.S_IMODE(built_app.stat().st_mode) == 0o755
    with built_app.open("rb") as handle:
        assert handle.readline() == b"#!/usr/bin/env python3\n"

    with zipfile.ZipFile(built_app) as archive:
        names = set(archive.namelist())
        assert "__main__.py" in names
        assert "aki_image_downloader/app.py" in names
        assert "aki_image_downloader/_data/app-icon.svg" in names
        assert archive.read("aki_image_downloader/_data/app-icon.svg") == ICON_SOURCE.read_bytes()
        assert "import gi" in archive.read("__main__.py").decode("utf-8")
        assert archive.getinfo("aki_image_downloader/app.py").compress_type == zipfile.ZIP_DEFLATED
        assert not any("__pycache__" in name for name in names)
        assert not any(name.endswith(".pyc") for name in names)


def test_build_options_and_output_message(tmp_path: Path) -> None:
    output = tmp_path / "nested" / "custom-name"
    result = subprocess.run(
        [
            sys.executable,
            str(BUILD_SCRIPT),
            "--output",
            str(output),
            "--python",
            sys.executable,
        ],
        cwd=REPO_ROOT,
        capture_output=True,
        text=True,
    )

    assert result.returncode == 0, result.stderr
    assert output.is_file()
    with output.open("rb") as handle:
        assert handle.readline() == f"#!{sys.executable}\n".encode()
    # 打印输出路径和文件大小。
    assert f"已生成：{output.resolve()}" in result.stdout
    assert "大小：" in result.stdout
    assert str(output.stat().st_size) in result.stdout


def test_built_archive_has_working_icon_resource(built_app: Path, tmp_path: Path) -> None:
    code = textwrap.dedent(
        """\
        import sys

        sys.path.insert(0, sys.argv[1])
        from aki_image_downloader.ui import app_icon

        assert app_icon(64) is not None
        """
    )
    env = os.environ.copy()
    # 不让源码目录混进 sys.path，确保 app_icon 走包内资源。
    env.pop("PYTHONPATH", None)

    result = subprocess.run(
        [sys.executable, "-c", code, str(built_app)],
        cwd=tmp_path,
        env=env,
        capture_output=True,
        text=True,
    )

    assert result.returncode == 0, result.stderr


def test_built_app_reports_missing_pygobject(built_app: Path, tmp_path: Path) -> None:
    fake_gi = tmp_path / "fake-gi"
    fake_gi.mkdir()
    (fake_gi / "gi.py").write_text("raise ImportError('fake gi')\n", encoding="utf-8")
    env = os.environ.copy()
    env["PYTHONPATH"] = str(fake_gi)

    result = subprocess.run(
        [str(built_app)],
        cwd=tmp_path,
        env=env,
        capture_output=True,
        text=True,
    )

    assert result.returncode == 1
    assert "缺少" in result.stderr
    assert "PyGObject/GTK4" in result.stderr
    assert "python3-gi" in result.stderr
    assert "gir1.2-gtk-4.0" in result.stderr
    assert "gir1.2-adw-1" in result.stderr


def test_built_app_reports_missing_gtk_typelib(built_app: Path, tmp_path: Path) -> None:
    fake_gi = tmp_path / "fake-gi-typelib"
    fake_gi.mkdir()
    (fake_gi / "gi.py").write_text(
        "def require_version(namespace, version):\n"
        "    raise ValueError(f'Namespace {namespace} not available for version {version}')\n",
        encoding="utf-8",
    )
    env = os.environ.copy()
    env["PYTHONPATH"] = str(fake_gi)

    result = subprocess.run(
        [str(built_app)],
        cwd=tmp_path,
        env=env,
        capture_output=True,
        text=True,
    )

    assert result.returncode == 1
    assert "缺少" in result.stderr
    assert "PyGObject/GTK4" in result.stderr
    assert "详细信息：" in result.stderr
    assert "Namespace Gtk not available for version 4.0" in result.stderr


@pytest.mark.gui
def test_built_app_stays_running_under_current_display(
    built_app: Path, tmp_path: Path
) -> None:
    env = os.environ.copy()
    for var, subdirectory in (
        ("XDG_CONFIG_HOME", "config"),
        ("XDG_CACHE_HOME", "cache"),
        ("XDG_STATE_HOME", "state"),
        ("XDG_DATA_HOME", "data"),
    ):
        directory = tmp_path / subdirectory
        directory.mkdir()
        env[var] = str(directory)

    stdout_path = tmp_path / "stdout.log"
    stderr_path = tmp_path / "stderr.log"
    with stdout_path.open("wb") as stdout, stderr_path.open("wb") as stderr:
        process = subprocess.Popen(
            [str(built_app)],
            cwd=tmp_path,
            env=env,
            stdout=stdout,
            stderr=stderr,
        )
        try:
            time.sleep(4)
            if process.poll() is not None:
                pytest.fail(
                    f"构建的可执行程序提前退出（退出码 {process.returncode}）：\n"
                    f"{stderr_path.read_text(encoding='utf-8', errors='replace')[-3000:]}"
                )
        finally:
            if process.poll() is None:
                process.terminate()
                try:
                    process.wait(timeout=5)
                except subprocess.TimeoutExpired:
                    process.kill()
                    process.wait(timeout=5)
