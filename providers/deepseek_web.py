"""DeepSeek 网页版（chat.deepseek.com）逆向 Provider —— 免 Key，用浏览器 Cookie / Token。

原理（与豆包网页版同理）：
  1) 登录 chat.deepseek.com，从浏览器抓【完整 Cookie】（或直接复制网页版 token）。
  2) 用 Cookie / Bearer Token 调 DeepSeek 网页版后端 /api/v0/chat/completions。
  3) DeepSeek 网页版返回的就是标准 OpenAI 格式，直接转发。

凭据（任选其一）：
  - DEEPSEEK_COOKIE_1=...（完整 Cookie，推荐；会自动从中提取 token= 字段）
  - DEEPSEEK_TOKEN=...（登录后浏览器里 Authorization: Bearer 后面那串）
  - DEEPSEEK_API_KEY=...（官方 api.deepseek.com，按量计费；上面两种都没有时的稳定兜底）

注意：网页版逆向依赖 DeepSeek 前端接口，改版可能失效；请遵守服务条款，仅供个人学习自用。
"""
from __future__ import annotations

import json
import random
import uuid
from collections.abc import Iterator
from typing import Any

import httpx

from gateway.config import Config
from gateway.response import (
    build_content_chunk,
    build_final,
    build_start_chunk,
    build_stop_chunk,
    finish_stream_sse,
)
from gateway.sse import split_sse_events
from providers.base import BaseProvider, ProviderError

DEEPSEEK_WEB_BASE = "https://chat.deepseek.com"
DEEPSEEK_WEB_ENDPOINT = "/api/v0/chat/completions"
DEEPSEEK_API_BASE = "https://api.deepseek.com/v1"

_UA = (
    "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 "
    "(KHTML, like Gecko) Chrome/141.0.0.0 Safari/537.36"
)


_AUTH_HINT = (
    "DeepSeek 判定未登录。网页版鉴权用 Authorization: Bearer <token>，不是 Cookie。"
    "请登录 chat.deepseek.com → F12 → Network → 复制任意 /api/v0/ 请求的 Authorization 头，"
    "填到 DEEPSEEK_TOKEN（或直接粘到 DEEPSEEK_COOKIE_1）。"
)


def _raise_if_business_error(body: str) -> dict[str, Any] | None:
    """DeepSeek 用 HTTP 200 承载业务错误，这里把错误码翻成人话。

    返回 None 表示看起来是正常的流式响应，交给调用方继续处理；
    返回 dict 表示这其实是一个完整 JSON 响应体。
    """
    text = body.lstrip()
    if not text.startswith("{"):
        return None
    try:
        data = json.loads(text)
    except json.JSONDecodeError:
        return None
    if not isinstance(data, dict):
        return None
    code = data.get("code")
    if code in (None, 0, "0"):
        return data
    msg = str(data.get("msg") or data.get("message") or "")
    toast = (data.get("toast") or {}).get("content") or ""
    joined = f"{msg} {toast}"
    if str(code) in ("40002", "40003") or "Missing Token" in joined or "INVALID_TOKEN" in joined:
        raise ProviderError(f"{_AUTH_HINT}（上游原文：{msg} {toast}）".strip(), 401)
    raise ProviderError(f"DeepSeek 网页版返回业务错误：{msg or joined} (code={code})", 502)


def _raise_if_event_error(event: dict[str, Any]) -> None:
    """流式事件里也可能夹带错误。"""
    code = event.get("code")
    if code not in (None, 0, "0"):
        msg = str(event.get("msg") or event.get("message") or "")
        if str(code) in ("40002", "40003"):
            raise ProviderError(_AUTH_HINT, 401)
        raise ProviderError(f"DeepSeek 流式返回错误：{msg} (code={code})", 502)


class DeepSeekWebProvider(BaseProvider):
    key = "deepseek_web"
    label = "DeepSeek 网页版（免 Key / 浏览器 Cookie）"

    def __init__(self, config: Config):
        self.config = config
        self.client = httpx.Client(timeout=httpx.Timeout(300.0, connect=15.0))

    # ---------- 凭据 ----------
    @staticmethod
    def _extract_token(cookie: str) -> str:
        for part in cookie.split(";"):
            part = part.strip()
            if part.lower().startswith("token="):
                return part.split("=", 1)[1].strip()
        return ""

    def _credentials(self) -> list[dict[str, str]]:
        """返回凭据列表，每项 {cookie, token} 或 {api_key}。"""
        creds: list[dict[str, str]] = []
        for c in self.config.deepseek_cookies:
            raw = c.strip()
            # 允许直接把裸 token 粘进 Cookie 字段（很多人手上只有这个）
            if "=" not in raw and len(raw) > 20:
                creds.append({"cookie": "", "token": raw})
                continue
            token = self._extract_token(raw)
            if not token:
                raise ProviderError(
                    "DeepSeek 网页版需要 token，但你填的 Cookie 里没有 token 字段。"
                    "DeepSeek 的鉴权不走 Cookie：登录 chat.deepseek.com 后按 F12 → Network → "
                    "任意 /api/v0/ 请求 → 复制请求头里 Authorization: Bearer 后面那串，"
                    "填到 DEEPSEEK_TOKEN，或直接粘到 DEEPSEEK_COOKIE_1。",
                    401,
                )
            creds.append({"cookie": raw, "token": token})
        if self.config.deepseek_token and not creds:
            creds.append({"cookie": "", "token": self.config.deepseek_token})
        if self.config.deepseek_api_key and not creds:
            creds.append({"api_key": self.config.deepseek_api_key})
        if not creds:
            raise ProviderError(
                "DeepSeek 网页版通道未配置凭据：请填 DEEPSEEK_COOKIE_1（完整 Cookie）"
                "或 DEEPSEEK_TOKEN，或 DEEPSEEK_API_KEY（官方，按量计费）",
                401,
            )
        return creds

    # ---------- 请求 ----------
    def chat(
        self,
        messages: list[dict[str, Any]],
        model: str,
        stream: bool = False,
        **kwargs: Any,
    ) -> Iterator[str] | dict[str, Any]:
        cred = random.choice(self._credentials())

        # 官方 Key 兜底通道（api.deepseek.com）
        if "api_key" in cred:
            return self._chat_official_api(messages, stream, cred["api_key"], kwargs)

        # 网页版逆向通道
        headers = {
            "Content-Type": "application/json",
            "Accept": "text/event-stream" if stream else "application/json",
            "Origin": DEEPSEEK_WEB_BASE,
            "Referer": f"{DEEPSEEK_WEB_BASE}/",
            "User-Agent": _UA,
            "X-App-Version": "1.4.33",
        }
        if cred.get("token"):
            headers["Authorization"] = f"Bearer {cred['token']}"
        if cred.get("cookie"):
            headers["Cookie"] = cred["cookie"]

        payload: dict[str, Any] = {
            "model": "deepseek_chat",
            "messages": messages,
            "stream": stream,
            "presence_penalty": 0,
            "frequency_penalty": 0,
        }
        for k in ("temperature", "top_p", "max_tokens", "max_completion_tokens", "user"):
            if kwargs.get(k) is not None:
                payload[k] = kwargs[k]

        try:
            resp = self.client.post(
                f"{self.config.deepseek_web_base}{DEEPSEEK_WEB_ENDPOINT}",
                headers=headers,
                json=payload,
            )
        except httpx.HTTPError as e:
            raise ProviderError(f"连接 DeepSeek 网页版失败: {e}", 502)

        if resp.status_code != 200:
            raise ProviderError(
                f"DeepSeek 网页版返回 HTTP {resp.status_code}: {resp.text[:300]}"
                "（Cookie/token 可能已过期，或网页版接口已改版）",
                502,
            )

        # DeepSeek 网页版鉴权失败时也返回 HTTP 200，错误在响应体 code 里
        if not stream or resp.headers.get("content-type", "").startswith("application/json"):
            body = resp.text
            checked = _raise_if_business_error(body)
            if checked is not None:
                if stream:
                    return self._forward_json_as_stream(checked, model)
                return self._forward_json_body(checked, model)

        if stream:
            return self._forward_stream(resp, model)
        return self._forward_non_stream(resp, model)

    def _chat_official_api(
        self,
        messages: list[dict[str, Any]],
        stream: bool,
        api_key: str,
        kwargs: dict[str, Any],
    ) -> Iterator[str] | dict[str, Any]:
        """官方 api.deepseek.com（OpenAI 兼容），用作网页版不可用时的稳定兜底。"""
        payload: dict[str, Any] = {"model": "deepseek-chat", "messages": messages, "stream": stream}
        for k in ("temperature", "top_p", "max_tokens", "max_completion_tokens", "user"):
            if kwargs.get(k) is not None:
                payload[k] = kwargs[k]
        headers = {"Content-Type": "application/json", "Authorization": f"Bearer {api_key}"}
        try:
            resp = self.client.post(
                f"{DEEPSEEK_API_BASE}/chat/completions", headers=headers, json=payload
            )
        except httpx.HTTPError as e:
            raise ProviderError(f"连接 DeepSeek 官方 API 失败: {e}", 502)
        if resp.status_code != 200:
            raise ProviderError(f"DeepSeek 官方 API 返回 HTTP {resp.status_code}: {resp.text[:300]}", 502)
        if stream:
            return self._forward_stream(resp, model)
        return self._forward_non_stream(resp, model)

    # ---------- 转发 ----------
    def _forward_stream(self, resp: httpx.Response, model: str) -> Iterator[str]:
        chunk_id = f"chatcmpl-{uuid.uuid4().hex}"
        yield build_start_chunk(chunk_id, model)
        buffer = ""
        try:
            for raw in resp.iter_text():
                buffer += raw
                events, buffer = split_sse_events(buffer)
                for event in events:
                    if event.get("_done"):
                        yield finish_stream_sse()
                        return
                    _raise_if_event_error(event)
                    for choice in event.get("choices", []):
                        delta = choice.get("delta") or {}
                        if delta.get("content"):
                            yield build_content_chunk(chunk_id, model, delta["content"])
                        if choice.get("finish_reason"):
                            yield build_stop_chunk(chunk_id, choice["finish_reason"])
        except ProviderError:
            raise
        except Exception as e:
            raise ProviderError(f"解析 DeepSeek 响应流失败: {e}", 502)
        yield build_stop_chunk(chunk_id)
        yield finish_stream_sse()

    def _forward_non_stream(self, resp: httpx.Response, model: str) -> dict[str, Any]:
        return self._forward_json_body(resp.json(), model)

    def _forward_json_as_stream(self, data: dict[str, Any], model: str) -> Iterator[str]:
        """上游直接回了整包 JSON（非 SSE）时，也要包装成合法的流式输出。"""
        chunk_id = f"chatcmpl-{uuid.uuid4().hex}"
        yield build_start_chunk(chunk_id, model)
        result = self._forward_json_body(data, model)
        text = ((result.get("choices") or [{}])[0].get("message") or {}).get("content") or ""
        if text:
            yield build_content_chunk(chunk_id, model, text)
        yield build_stop_chunk(chunk_id)
        yield finish_stream_sse()

    def _forward_json_body(self, data: dict[str, Any], model: str) -> dict[str, Any]:
        choices = data.get("choices") or []
        content = ""
        if choices:
            content = (choices[0].get("message") or {}).get("content") or ""
        usage = data.get("usage") or {}
        return build_final(
            f"chatcmpl-{uuid.uuid4().hex}",
            model,
            content,
            prompt_tokens=usage.get("prompt_tokens", 0),
            completion_tokens=usage.get("completion_tokens", 0),
        )
