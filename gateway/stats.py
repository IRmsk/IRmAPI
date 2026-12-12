"""运行指标：请求计数、成功率、token 用量、延迟分位、最近请求流水。

全部内存态，重启即清零；不依赖任何外部存储，Android 上也能直接跑。
"""
from __future__ import annotations

import threading
import time
from collections import deque
from typing import Any


def estimate_tokens(text: str) -> int:
    """粗估 token 数：中文按字计，其余按 ~4 字符一个 token。

    网页版上游不返回 usage，这里给一个稳定可比的估算值，用于控制台展示用量趋势。
    """
    if not text:
        return 0
    cjk = sum(1 for ch in text if "\u4e00" <= ch <= "\u9fff")
    other = len(text) - cjk
    return cjk + (other + 3) // 4


def _percentile(values: list[float], pct: float) -> float | None:
    if not values:
        return None
    ordered = sorted(values)
    idx = min(len(ordered) - 1, max(0, int(round(pct / 100 * (len(ordered) - 1)))))
    return round(ordered[idx], 3)


class Stats:
    def __init__(self, history: int = 200):
        self._lock = threading.Lock()
        self._history = history
        self.start_time = time.time()
        self.total = 0
        self.success = 0
        self.fail = 0
        self.tokens_prompt = 0
        self.tokens_completion = 0
        self._latencies: deque[float] = deque(maxlen=history)
        self._ttfts: deque[float] = deque(maxlen=history)
        self._by_model: dict[str, dict[str, int]] = {}
        self.last_errors: deque[tuple[float, str]] = deque(maxlen=20)
        self.recent: deque[dict[str, Any]] = deque(maxlen=50)

    def record(
        self,
        ok: bool,
        error: str = "",
        *,
        model: str = "",
        latency: float | None = None,
        ttft: float | None = None,
        prompt_tokens: int = 0,
        completion_tokens: int = 0,
        stream: bool = False,
    ) -> None:
        with self._lock:
            self.total += 1
            if ok:
                self.success += 1
            else:
                self.fail += 1
                self.last_errors.append((time.time(), error[:200]))

            self.tokens_prompt += max(0, prompt_tokens)
            self.tokens_completion += max(0, completion_tokens)
            if latency is not None:
                self._latencies.append(latency)
            if ttft is not None:
                self._ttfts.append(ttft)

            if model:
                bucket = self._by_model.setdefault(
                    model, {"total": 0, "success": 0, "tokens": 0}
                )
                bucket["total"] += 1
                bucket["success"] += int(ok)
                bucket["tokens"] += max(0, prompt_tokens) + max(0, completion_tokens)

            self.recent.append(
                {
                    "time": time.time(),
                    "model": model,
                    "ok": ok,
                    "stream": stream,
                    "latency": round(latency, 3) if latency is not None else None,
                    "ttft": round(ttft, 3) if ttft is not None else None,
                    "prompt_tokens": prompt_tokens,
                    "completion_tokens": completion_tokens,
                    "error": error[:160] if error else "",
                }
            )

    def snapshot(self) -> dict[str, Any]:
        with self._lock:
            lat = list(self._latencies)
            ttft = list(self._ttfts)
            return {
                "uptime_sec": int(time.time() - self.start_time),
                "total": self.total,
                "success": self.success,
                "fail": self.fail,
                "success_rate": (
                    round(self.success / self.total * 100, 1) if self.total else None
                ),
                "tokens": {
                    "prompt": self.tokens_prompt,
                    "completion": self.tokens_completion,
                    "total": self.tokens_prompt + self.tokens_completion,
                },
                "latency": {
                    "avg": round(sum(lat) / len(lat), 3) if lat else None,
                    "p95": _percentile(lat, 95),
                    "last": round(lat[-1], 3) if lat else None,
                },
                "ttft_avg": round(sum(ttft) / len(ttft), 3) if ttft else None,
                "by_model": dict(self._by_model),
                "recent": list(self.recent)[-20:][::-1],
                "last_errors": [
                    {"time": ts, "message": msg} for ts, msg in self.last_errors
                ],
            }

    def reset(self) -> None:
        """清零计数并重新开始计时（不动锁本身，避免释放错对象）。"""
        with self._lock:
            lock = self._lock
            fresh = Stats(self._history)
            state = fresh.__dict__.copy()
            state["_lock"] = lock
            self.__dict__.update(state)


_stats = Stats()


def get_stats() -> Stats:
    return _stats