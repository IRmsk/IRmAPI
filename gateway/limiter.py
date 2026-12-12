"""请求限流与上游并发控制。

- RateLimiter：滑动窗口限流，每个调用方每 60 秒最多 rpm 次。
- ConcurrencyLimiter：限定同时进行的上游调用数，避免单个客户端把账号池打爆。
"""
from __future__ import annotations

import threading
import time


class RateLimiter:
    """滑动窗口限流器。rpm <= 0 表示不限制。"""

    def __init__(self, rpm: int = 60, window: float = 60.0):
        self.rpm = rpm
        self.window = window
        self._hits: dict[str, list[float]] = {}
        self._lock = threading.Lock()

    def allow(self, key: str) -> tuple[bool, int]:
        """返回 (是否放行, 建议重试等待秒数)。"""
        if self.rpm <= 0:
            return True, 0
        now = time.monotonic()
        with self._lock:
            hits = [t for t in self._hits.get(key, []) if now - t < self.window]
            if len(hits) >= self.rpm:
                self._hits[key] = hits
                return False, max(1, int(self.window - (now - hits[0])) + 1)
            hits.append(now)
            self._hits[key] = hits
            # 桶数量兜底清理，防止长时间运行后无限增长
            if len(self._hits) > 4096:
                self._hits = {
                    k: v for k, v in self._hits.items() if v and now - v[-1] < self.window
                }
            return True, 0


class ConcurrencyLimiter:
    """上游并发闸门。limit <= 0 表示不限制。"""

    def __init__(self, limit: int = 8):
        self.limit = limit
        self._sem = threading.Semaphore(limit) if limit > 0 else None

    def acquire(self, timeout: float = 10.0) -> bool:
        if self._sem is None:
            return True
        return self._sem.acquire(timeout=timeout)

    def release(self) -> None:
        if self._sem is not None:
            self._sem.release()
