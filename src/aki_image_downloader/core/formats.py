"""扩展名白名单与主文件优先级（4.2）。

以扩展名判定，不区分大小写，不解析文件头。清单可增删：直接改下面四张表，
顺序就是同一类别内的优先级。
"""

from __future__ import annotations

from .models import MediaKind

# 通用图片
PHOTO_EXTS: tuple[str, ...] = (
    "jpg", "jpeg", "png", "tif", "tiff", "webp", "heic", "heif", "hif",
    "avif", "jxl", "gif", "bmp",
)
# RAW
RAW_EXTS: tuple[str, ...] = (
    "dng", "cr2", "cr3", "crw", "nef", "nrw", "arw", "sr2", "srf", "raf",
    "orf", "rw2", "pef", "iiq", "3fr", "mrw", "srw", "x3f", "gpr", "r3d",
)
# 视频
VIDEO_EXTS: tuple[str, ...] = (
    "mp4", "mov", "mts", "m2ts", "avi", "mpg", "mpeg", "mod", "tod", "wmv",
    "flv", "mkv", "mxf", "lrv", "insv", "3gp",
)
# 附属文件（sidecar）
SIDECAR_EXTS: tuple[str, ...] = (
    "xmp", "pp3", "dop", "cos", "thm", "aae", "nks-c", "dr4", "dr5", "wav",
)

_PHOTO_SET = frozenset(PHOTO_EXTS)
_RAW_SET = frozenset(RAW_EXTS)
_VIDEO_SET = frozenset(VIDEO_EXTS)
_SIDECAR_SET = frozenset(SIDECAR_EXTS)

# macOS 资源分叉文件和系统文件（4.1）：不导入，也不计入非媒体文件
_IGNORED_NAMES = frozenset({".ds_store", "thumbs.db", "desktop.ini"})

# 主文件类别优先级（4.2）：RAW 优先，其次视频，最后其他图片
_KIND_RANK = {MediaKind.RAW: 0, MediaKind.VIDEO: 1, MediaKind.PHOTO: 2}
_EXT_ORDER = {
    MediaKind.RAW: {ext: i for i, ext in enumerate(RAW_EXTS)},
    MediaKind.VIDEO: {ext: i for i, ext in enumerate(VIDEO_EXTS)},
    MediaKind.PHOTO: {ext: i for i, ext in enumerate(PHOTO_EXTS)},
}


def extension_of(name: str) -> str:
    """返回小写扩展名（不含点）。没有扩展名、隐藏文件（以点开头且只有一个点）、以点结尾时返回 ""。"""
    dot = name.rfind(".")
    if dot <= 0 or dot == len(name) - 1:
        return ""
    return name[dot + 1 :].lower()


def classify(name: str) -> MediaKind | None:
    """按扩展名判断主文件类型；不是媒体文件时返回 None。"""
    ext = extension_of(name)
    if ext in _RAW_SET:
        return MediaKind.RAW
    if ext in _VIDEO_SET:
        return MediaKind.VIDEO
    if ext in _PHOTO_SET:
        return MediaKind.PHOTO
    return None


def is_sidecar_name(name: str) -> bool:
    return extension_of(name) in _SIDECAR_SET


def is_ignored_name(name: str) -> bool:
    """`._*`、`.DS_Store`、`Thumbs.db`、`desktop.ini`（4.1）。"""
    return name.startswith("._") or name.lower() in _IGNORED_NAMES


def main_priority(kind: MediaKind, name: str) -> tuple[int, int]:
    """主文件优先级键，越小越优先（4.2）：RAW > 视频 > 其他图片；同一类别内按清单先后顺序。"""
    return (_KIND_RANK[kind], _EXT_ORDER[kind].get(extension_of(name), len(_EXT_ORDER[kind])))

