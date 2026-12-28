"""打包文件（需求 7）的测试：启动脚本、.desktop、图标和安装脚本。

只检查文件内容和语法，不执行 install.sh，避免往 HOME 里真的安装东西。
"""

from __future__ import annotations

import configparser
import os
import re
import shutil
import subprocess
import xml.etree.ElementTree as ET
from pathlib import Path

import pytest

from aki_image_downloader import APP_ID

REPO_ROOT = Path(__file__).resolve().parents[2]
DESKTOP_PATH = REPO_ROOT / "data" / f"{APP_ID}.desktop"
ICON_PATH = (
    REPO_ROOT
    / "data"
    / "icons"
    / "hicolor"
    / "scalable"
    / "apps"
    / f"{APP_ID}.svg"
)
LAUNCHER_PATH = REPO_ROOT / "bin" / "aki-image-downloader"
INSTALL_PATH = REPO_ROOT / "scripts" / "install.sh"

_CJK = re.compile(r"[\u4e00-\u9fff]")


def _desktop_entry() -> dict[str, str]:
    parser = configparser.ConfigParser(interpolation=None, strict=False)
    parser.optionxform = str
    parser.read(DESKTOP_PATH, encoding="utf-8")
    assert parser.has_section("Desktop Entry")
    return dict(parser["Desktop Entry"])


def test_desktop_file_name_uses_app_id() -> None:
    assert DESKTOP_PATH.name == f"{APP_ID}.desktop"
    assert DESKTOP_PATH.is_file()


def test_desktop_required_keys() -> None:
    entry = _desktop_entry()

    assert entry["Type"] == "Application"
    assert entry["Name"].strip()
    assert entry["Comment"].strip()
    # 名称和说明用简体中文。
    assert _CJK.search(entry["Name"])
    assert _CJK.search(entry["Comment"])
    assert entry["Exec"] == "aki-image-downloader"
    assert entry["Icon"] == APP_ID
    assert entry["StartupNotify"].lower() == "true"
    assert entry.get("Terminal", "false").lower() == "false"


def test_desktop_exec_matches_launcher_in_bin() -> None:
    entry = _desktop_entry()
    command = entry["Exec"].split()[0]
    launcher = REPO_ROOT / "bin" / command

    assert command == "aki-image-downloader"
    assert launcher.is_file()


def test_desktop_categories_are_graphics_and_photography() -> None:
    entry = _desktop_entry()
    categories = {item for item in entry["Categories"].split(";") if item}

    assert "Graphics" in categories
    assert "Photography" in categories


def test_desktop_icon_exists_and_is_valid_svg() -> None:
    entry = _desktop_entry()
    icon = (
        REPO_ROOT
        / "data"
        / "icons"
        / "hicolor"
        / "scalable"
        / "apps"
        / f"{entry['Icon']}.svg"
    )

    assert icon.is_file()
    assert icon == ICON_PATH
    root = ET.parse(icon).getroot()
    assert root.tag.endswith("svg")
    view_box = root.get("viewBox")
    assert view_box is not None
    values = [float(part) for part in view_box.replace(",", " ").split()]
    assert len(values) == 4
    # 方形画布。
    assert values[2] > 0
    assert values[2] == values[3]


def test_launcher_script_is_executable_and_uses_repo_sources() -> None:
    assert LAUNCHER_PATH.is_file()
    assert os.access(LAUNCHER_PATH, os.X_OK)

    text = LAUNCHER_PATH.read_text(encoding="utf-8")

    assert text.startswith("#!/bin/sh\n")
    assert "PYTHONPATH" in text
    assert "exec python3 -m aki_image_downloader" in text
    assert '"$@"' in text


def test_installer_is_executable_and_supports_uninstall() -> None:
    assert INSTALL_PATH.is_file()
    assert os.access(INSTALL_PATH, os.X_OK)

    text = INSTALL_PATH.read_text(encoding="utf-8")

    assert text.startswith("#!/bin/sh\n")
    assert "--uninstall" in text
    # 安装目标：启动脚本、桌面入口、图标。
    assert ".local/bin" in text
    assert ".local/share/applications" in text
    assert ".local/share/icons/hicolor/scalable/apps" in text
    # 先打印计划，已存在时提示后跳过，不静默覆盖。
    assert "将安装" in text
    assert "已存在，跳过" in text


@pytest.mark.parametrize("path", [LAUNCHER_PATH, INSTALL_PATH], ids=["launcher", "installer"])
def test_shell_scripts_have_valid_syntax(path: Path) -> None:
    sh = shutil.which("sh")
    assert sh is not None
    # sh -n 只检查语法，不执行脚本。
    result = subprocess.run([sh, "-n", str(path)], capture_output=True, text=True)
    assert result.returncode == 0, result.stderr
