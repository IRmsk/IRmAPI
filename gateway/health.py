"""运行时健康状态：上游封禁冷却 + 日志环形缓冲。

冷却按 provider 维度记录：某个账号被豆包限流时，只冷却那个通道，
其它通道照常可用；控制台可以读到剩余秒数，直接把发送按钮禁掉，
避免用户反复点击把封禁时间越拖越长。
"""
from __future__ import annotations

import logging
import threading
import time
from collections import deque
from typing import Any


class ChannelHealth:
    """记录各 provider 的临时不可用状态（限流 / 风控冷却）。"""

    def __init__(self) -> None:
        self._lock = threading.Lock()
        self._blocked: dict[str, dict[str, Any]] = {}

    def block(self, provider: str, seconds: float, reason: str, code: str = "") -> None:
        with self._lock:
            self._blocked[provider] = {
                "until": time.time() + max(0.0, seconds),
                "reason": reason,
                "code": code,
                "since": time.time(),
            }

    def clear(self, provider: str) -> None:
        with self._lock:
            self._blocked.pop(provider, None)

    def remaining(self, provider: str) -> int:
        with self._lock:
            item = self._blocked.get(provider)
            if not item:
                return 0
            left = item["until"] - time.time()
            if left <= 0:
                self._blocked.pop(provider, None)
                return 0
            return int(left) + 1

    def snapshot(self) -> dict[str, dict[str, Any]]:
        """返回所有仍在冷却中的通道（已过期的顺手清掉）。"""
        now = time.time()
        with self._lock:
            for key in list(self._blocked):
                if self._blocked[key]["until"] <= now:
                    self._blocked.pop(key, None)
            return {
                key: {
                    "remaining_sec": int(item["until"] - now) + 1,
                    "reason": item["reason"],
                    "code": item["code"],
                }
                for key, item in self._blocked.items()
            }


_health = ChannelHealth()


def get_health() -> ChannelHealth:
    return _health


class LogRing(logging.Handler):
    """把日志留在内存里供控制台查看，不落盘、不泄露凭据。"""

    _SENSITIVE = ("cookie", "sessionid", "authorization", "api_key", "token=")

    def __init__(self, capacity: int = 300) -> None:
        super().__init__()
        self._lock = threading.Lock()
        self._items: deque[dict[str, Any]] = deque(maxlen=capacity)

    def emit(self, record: logging.LogRecord) -> None:
        try:
            message = record.getMessage()
        except Exception:
            return
        lowered = message.lower()
        # 含凭据字样的日志只留级别与摘要，避免控制台把 Cookie 显示出来
        if any(word in lowered for word in self._SENSITIVE):
            message = message[:60] + " …（含凭据信息，已截断）"
        with self._lock:
            self._items.append(
                {
                    "time": record.created,
                    "level": record.levelname,
                    "logger": record.name,
                    "message": message[:600],
                }
            )

    def snapshot(self, limit: int = 120, level: str = "") -> list[dict[str, Any]]:
        with self._lock:
            items = list(self._items)
        if level:
            wanted = level.upper()
            items = [it for it in items if it["level"] == wanted]
        return items[-limit:][::-1]


_log_ring = LogRing()


def get_log_ring() -> LogRing:
    return _log_ring