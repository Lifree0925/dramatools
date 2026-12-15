"""拆解中途的人工确认暂停点。

P2 线程在锚点生成后调用 request 阻塞等待，Worker 主线程轮询 snapshot 把
锚点写给前端；用户点「继续拆解」后 Worker 调 resume 放行，取消/进程退出
则调 abort 让 P2 抛异常结束，避免分析线程永远挂起。
"""

from __future__ import annotations

import copy
import threading


class ReviewAborted(Exception):
    """等待确认期间任务被取消或 Worker 停止。"""


class ReviewGate:
    """单次确认的阻塞闸门；同一时刻只服务一个待确认负载。"""

    def __init__(self) -> None:
        self._lock = threading.Lock()
        self._resume = threading.Event()
        self._aborted = threading.Event()
        self._payload: dict | None = None

    def request(self, payload: dict) -> None:
        with self._lock:
            self._payload = copy.deepcopy(payload)
            # 复用同一闸门时清掉上一次的放行信号，防止直接穿透
            self._resume.clear()

        # abort 可能先于 request 到达：清信号后必须先看中止标志，
        # 否则等待方会错过那次唤醒而永久阻塞。
        if self._aborted.is_set():
            with self._lock:
                self._payload = None
            raise ReviewAborted()

        # 固定短间隔轮询而不无限 wait：abort 与 resume 都可能从其他线程到来，
        # 超时醒来后检查中止标志，保证取消优先于放行。
        while not self._aborted.is_set() and not self._resume.wait(0.2):
            continue

        if self._aborted.is_set():
            with self._lock:
                self._payload = None
            raise ReviewAborted()

        with self._lock:
            self._payload = None

    def snapshot(self) -> dict | None:
        with self._lock:
            return copy.deepcopy(self._payload) if self._payload is not None else None

    def resume(self) -> None:
        self._resume.set()

    def abort(self) -> None:
        # 先置中止标志再唤醒：即使等待方同时看到 resume，也会优先抛异常
        self._aborted.set()
        self._resume.set()
