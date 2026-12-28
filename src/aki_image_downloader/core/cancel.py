"""取消令牌：耗时操作定期检查，界面上的"取消"按钮调用 cancel()。"""

from __future__ import annotations

import threading


class Cancelled(Exception):
    """操作被用户取消。导入和扫描把它当作正常结束，不算错误。"""


class CancelToken:
    def __init__(self) -> None:
        self._event = threading.Event()

    def cancel(self) -> None:
        self._event.set()

    @property
    def cancelled(self) -> bool:
        return self._event.is_set()

    def check(self) -> None:
        """已取消时抛 Cancelled。"""
        if self._event.is_set():
            raise Cancelled()

