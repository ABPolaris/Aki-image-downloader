"""大小显示的单元测试（3.1）。"""

from __future__ import annotations

import pytest

from aki_image_downloader.core.humanize import format_size

KB = 1024
MB = 1024 * 1024
GB = 1024 * 1024 * 1024


@pytest.mark.parametrize(
    ("size", "expected"),
    [
        (0, "0 KB"),
        (1, "0 KB"),
        (1023, "0 KB"),
        (KB, "1 KB"),
        (KB + 1, "1 KB"),
        (KB + KB // 2, "1 KB"),
        (MB - 1, "1023 KB"),
        (MB, "1 MB"),
        (MB + MB // 2, "1 MB"),
        (2 * MB, "2 MB"),
        (GB - 1, "1023 MB"),
        (GB, "1.0 GB"),
        (GB + GB // 2, "1.5 GB"),
        (2 * GB, "2.0 GB"),
        (10 * GB, "10.0 GB"),
    ],
)
def test_format_size(size, expected):
    assert format_size(size) == expected


def test_format_size_one_decimal_gb():
    # 1.25 GB 四舍五入到一位小数
    assert format_size(int(1.25 * GB)) == "1.2 GB"
    assert format_size(int(1.26 * GB)) == "1.3 GB"


def test_format_size_negative_is_clamped():
    assert format_size(-1) == "0 KB"
    assert format_size(-GB) == "0 KB"


def test_format_size_returns_string():
    assert isinstance(format_size(12345), str)
