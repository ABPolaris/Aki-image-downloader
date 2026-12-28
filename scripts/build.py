#!/usr/bin/env python3
"""把 Aki-image-downloader 打包成单文件可执行程序（zipapp）。

产物是一个带 shebang 的 zip 文件，只包含本项目的纯 Python 包，不需要安装依赖；
Python 3、PyGObject、GTK4、libadwaita、GExiv2、exiftool、ffmpeg 等仍使用系统的。
只依赖标准库，不联网。

用法：
    python3 scripts/build.py
    python3 scripts/build.py --output dist/aki-image-downloader --python /usr/bin/python3
"""

from __future__ import annotations

import argparse
import os
import shutil
import tempfile
import zipapp
from collections.abc import Sequence
from pathlib import Path

APP_ID = "io.github.ABPolaris.AkiImageDownloader"
REPO_ROOT = Path(__file__).resolve().parent.parent
SOURCE_DIR = REPO_ROOT / "src"
PACKAGE_NAME = "aki_image_downloader"
SOURCE_ICON = (
    REPO_ROOT
    / "data"
    / "icons"
    / "hicolor"
    / "scalable"
    / "apps"
    / f"{APP_ID}.svg"
)
# 与命令行工具的惯例一致：默认输出路径相对当前工作目录。
DEFAULT_OUTPUT = Path("dist") / "aki-image-downloader"
DEFAULT_INTERPRETER = "/usr/bin/env python3"

# 生成的 __main__.py：导入时检查 PyGObject/GTK4/libadwaita，缺失时给出可操作的提示。
_MAIN_PY = '''\
# 由 scripts/build.py 生成，请勿手动修改。
try:
    import gi
    from aki_image_downloader.app import main
except (ImportError, ValueError) as error:
    import sys

    sys.stderr.write(
        "错误：缺少 PyGObject/GTK4 等系统依赖。"
        "请安装 python3-gi、gir1.2-gtk-4.0、gir1.2-adw-1 等软件包后再运行。\\n"
    )
    sys.stderr.write(f"详细信息：{error}\\n")
    sys.exit(1)

import sys

sys.exit(main())
'''


def _copy_package(staging: Path) -> None:
    """把源码包复制到暂存目录，带上打包后的包内图标资源。"""
    shutil.copytree(
        SOURCE_DIR / PACKAGE_NAME,
        staging / PACKAGE_NAME,
        ignore=shutil.ignore_patterns("__pycache__", "*.pyc"),
    )
    icon_target = staging / PACKAGE_NAME / "_data" / "app-icon.svg"
    icon_target.parent.mkdir(parents=True, exist_ok=True)
    shutil.copyfile(SOURCE_ICON, icon_target)


def build(output: Path = DEFAULT_OUTPUT, interpreter: str = DEFAULT_INTERPRETER) -> Path:
    """构建单文件可执行 zipapp，返回生成的文件路径。"""
    if not (SOURCE_DIR / PACKAGE_NAME).is_dir():
        raise FileNotFoundError(f"找不到源码包目录：{SOURCE_DIR / PACKAGE_NAME}")
    if not SOURCE_ICON.is_file():
        raise FileNotFoundError(f"找不到图标文件：{SOURCE_ICON}")

    output = Path(output)
    output.parent.mkdir(parents=True, exist_ok=True)

    # 暂存目录用系统临时目录，with 结束时无论成功失败都会清理。
    with tempfile.TemporaryDirectory(prefix="aki-image-downloader-build-") as temp_dir:
        staging = Path(temp_dir)
        _copy_package(staging)
        (staging / "__main__.py").write_text(_MAIN_PY, encoding="utf-8")
        zipapp.create_archive(
            staging,
            target=output,
            interpreter=interpreter,
            compressed=True,
        )

    # zipapp 只补可执行位；固定成 0755，避免受 umask 影响。
    os.chmod(output, 0o755)
    return output


def main(argv: Sequence[str] | None = None) -> int:
    parser = argparse.ArgumentParser(
        description="把 Aki-image-downloader 打包成单文件可执行程序。",
    )
    parser.add_argument(
        "--output",
        type=Path,
        default=DEFAULT_OUTPUT,
        help=f"输出文件路径（默认：{DEFAULT_OUTPUT}）",
    )
    parser.add_argument(
        "--python",
        default=DEFAULT_INTERPRETER,
        metavar="PATH",
        help=f"shebang 使用的解释器路径（默认：{DEFAULT_INTERPRETER}）",
    )
    args = parser.parse_args(argv)

    if not args.python.strip():
        parser.error("--python 不能为空")

    output = build(args.output, args.python)
    size = output.stat().st_size
    print(f"已生成：{output.resolve()}")
    print(f"大小：{size} 字节（{size / 1024:.1f} KiB）")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
