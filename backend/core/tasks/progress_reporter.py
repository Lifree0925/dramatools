"""任务细粒度进度收集器。

P2 在独立线程里执行，进度回调可能来自 L1 并发场景线程；主线程按固定间隔
取快照落库。用锁包住读写，避免并发 merge 丢失字段。
"""

from __future__ import annotations

import threading


class ProgressReporter:
    """线程安全的字段合并器；空值不覆盖已有字段。"""

    def __init__(self) -> None:
        self._lock = threading.Lock()
        self._fields: dict = {}

    def report(self, **fields) -> None:
        # 调用方常按阶段只传变化字段，None 表示本阶段不关心该字段，
        # 直接过滤可以避免把上一阶段的 ep/done 之类信息冲掉。
        update = {key: value for key, value in fields.items() if value is not None}
        if not update:
            return
        with self._lock:
            self._fields.update(update)

    def snapshot(self) -> dict | None:
        with self._lock:
            data = dict(self._fields)
        # 还没上报过任何字段时返回 None，Worker 据此跳过无意义的写库。
        return data or None
