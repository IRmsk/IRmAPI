"""SSE（Server-Sent Events）编解码工具。"""
from __future__ import annotations

import json
import re
from collections.abc import Iterator
from typing import Any


def encode_sse(data: dict[str, Any]) -> str:
    """把字典编码为一条 OpenAI 风格的 SSE 消息（data: json\n\n）。"""
    return f"data: {json.dumps(data, ensure_ascii=False)}\n\n"


def encode_sse_done() -> str:
    return "data: [DONE]\n\n"


def iter_sse_events(buffer: str) -> Iterator[dict[str, Any]]:
    """把一段 SSE 文本按空行切分为事件，解析其中的 JSON 数据。

    兼容两种常见格式：
      data: {...}\n\n
      event: xxx\ndata: {...}\n\n
    """
    # 按空行切分，丢弃纯空白块
    for block in re.split(r"\r?\n\r?\n", buffer):
        if not block.strip():
            continue
        data_lines: list[str] = []
        for line in block.splitlines():
            line = line.strip()
            if line.startswith("data:"):
                data_lines.append(line[len("data:"):].strip())
        if not data_lines:
            continue
        payload = "\n".join(data_lines)
        if payload == "[DONE]":
            yield {"_done": True}
            continue
        try:
            yield json.loads(payload)
        except json.JSONDecodeError:
            # 非 JSON 的数据行，原样包一层透传
            yield {"_raw": payload}


def split_sse_events(buffer: str) -> tuple[list[dict[str, Any]], str]:
    """把 buffer 里【已完整】的 SSE 事件切出来，并返回还没收完的尾巴。

    SSE 事件以空行结束；网络分块可能停在事件中间，所以必须把尾巴留给下一次。
    另外兼容“一行一个 JSON”的格式（豆包 /samantha/chat/completion 就是这种）：
    只要整行能被 json 解析成带 event_type 的对象，就当作一个事件。
    """
    events: list[dict[str, Any]] = []

    # 1) 标准 SSE：按空行切
    while True:
        m = re.search(r"\r?\n\r?\n", buffer)
        if not m:
            break
        block, buffer = buffer[: m.start()], buffer[m.end():]
        data_lines = [
            ln.strip()[len("data:"):].strip()
            for ln in block.splitlines()
            if ln.strip().startswith("data:")
        ]
        if not data_lines:
            continue
        payload = "\n".join(data_lines)
        if payload == "[DONE]":
            events.append({"_done": True})
            continue
        try:
            events.append(json.loads(payload))
        except json.JSONDecodeError:
            events.append({"_raw": payload})

    # 2) 一行一个 JSON：只消费“完整行”
    if not events and "\n" in buffer:
        lines = buffer.split("\n")
        buffer = lines.pop()          # 最后一行可能是半条，留着
        for line in lines:
            line = line.strip()
            if not line:
                continue
            if line.startswith("data:"):
                line = line[len("data:"):].strip()
            if line == "[DONE]":
                events.append({"_done": True})
                continue
            try:
                obj = json.loads(line)
            except json.JSONDecodeError:
                continue
            if isinstance(obj, dict):
                events.append(obj)
    return events, buffer
