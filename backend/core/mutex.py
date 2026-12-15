"""进程内互斥锁：FastAPI 线程池下把「检查-执行」变成原子操作。

拆解互斥（video/project 双维度）是 check-then-act：两个并发请求都能在
对方提交前通过检查，导致同视频跑两遍管线或互相清掉 cards 产物。
SQLite 单写者保证不了读取侧一致性；单实例后端下进程内锁已足够
（多进程场景由 backend.lock 排除）。
"""

import threading
from collections.abc import Iterator
from contextlib import contextmanager
from weakref import WeakValueDictionary

# WeakValueDictionary：锁不被持有时自动回收，视频数量增长不积累对象
_locks: WeakValueDictionary[str, threading.Lock] = WeakValueDictionary()
_guard = threading.Lock()


def _lock_for(key: str) -> threading.Lock:
    with _guard:
        return _locks.setdefault(key, threading.Lock())


@contextmanager
def analyze_guard(video_id: int, project_id: int | None) -> Iterator[None]:
    """按 video/project 双维互斥；多把锁按 key 排序获取，避免死锁。"""
    keys = sorted(
        {f"v:{video_id}", f"p:{project_id}"} if project_id is not None else {f"v:{video_id}"}
    )
    held = [_lock_for(key) for key in keys]
    for lock in held:
        lock.acquire()
    try:
        yield
    finally:
        for lock in reversed(held):
            lock.release()
