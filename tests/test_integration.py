"""端到端集成测试：本地 mock OpenAI 兼容上游 -> 网关 -> 客户端（含流式）。

启动一个真实 HTTP mock 上游，把网关的通用兼容通道指向它，
用 TestClient 调网关，验证非流式与流式全链路。
"""
from __future__ import annotations

import json
import threading

import pytest
import uvicorn
from fastapi import FastAPI, Request
from fastapi.responses import JSONResponse, StreamingResponse
from fastapi.testclient import TestClient

from gateway.config import Config
from server import create_app

# ---------- mock 上游 ----------
_mock_app = FastAPI()


@_mock_app.post("/v1/chat/completions")
def _chat(req: dict):
    model = req.get("model", "mock")
    if req.get("stream", False):
        chunks = [
            {"id": "m1", "object": "chat.completion.chunk", "model": model,
             "choices": [{"index": 0, "delta": {"content": "mock "}, "finish_reason": None}]},
            {"id": "m1", "object": "chat.completion.chunk", "model": model,
             "choices": [{"index": 0, "delta": {"content": "回复"}, "finish_reason": None}]},
            {"id": "m1", "object": "chat.completion.chunk", "model": model,
             "choices": [{"index": 0, "delta": {}, "finish_reason": "stop"}]},
        ]
        body = "".join("data: " + json.dumps(c) + "\n\n" for c in chunks)
        return StreamingResponse(iter([body + "data: [DONE]\n\n"]), media_type="text/event-stream")
    return JSONResponse({
        "id": "m1", "object": "chat.completion", "model": model,
        "choices": [{"index": 0, "message": {"role": "assistant", "content": "mock 回复"}, "finish_reason": "stop"}],
        "usage": {"prompt_tokens": 3, "completion_tokens": 5, "total_tokens": 8},
    })


# DeepSeek 网页版逆向端点（路径同真实 chat.deepseek.com）
@_mock_app.post("/api/v0/chat/completions")
def _deepseek_chat(req: dict):
    model = req.get("model", "deepseek_chat")
    if req.get("stream", False):
        chunks = [
            {"id": "ds1", "object": "chat.completion.chunk", "model": model,
             "choices": [{"index": 0, "delta": {"content": "DS "}, "finish_reason": None}]},
            {"id": "ds1", "object": "chat.completion.chunk", "model": model,
             "choices": [{"index": 0, "delta": {"content": "回复"}, "finish_reason": None}]},
            {"id": "ds1", "object": "chat.completion.chunk", "model": model,
             "choices": [{"index": 0, "delta": {}, "finish_reason": "stop"}]},
        ]
        body = "".join("data: " + json.dumps(c) + "\n\n" for c in chunks)
        return StreamingResponse(iter([body + "data: [DONE]\n\n"]), media_type="text/event-stream")
    return JSONResponse({
        "id": "ds1", "object": "chat.completion", "model": model,
        "choices": [{"index": 0, "message": {"role": "assistant", "content": "DS 回复"}, "finish_reason": "stop"}],
        "usage": {"prompt_tokens": 3, "completion_tokens": 5, "total_tokens": 8},
    })


# 通义千问网页版逆向端点（mock qianwen.biz.aliyun.com /dialog/conversation）
@_mock_app.post("/dialog/conversation")
def _qwen_chat(req: Request):
    cookie_hdr = req.headers.get("cookie", "")
    assert "tongyi_sso_ticket" in cookie_hdr or "login_aliyunid_ticket" in cookie_hdr, "missing ticket"
    events = [
        {"sessionId": "sess123", "msgId": "msg1",
         "contents": [{"contentType": "text", "role": "assistant", "content": "千问"}]},
        {"sessionId": "sess123", "msgId": "msg2",
         "contents": [{"contentType": "text", "role": "assistant", "content": "千问 回复"}]},
    ]
    body = "".join("data: " + json.dumps(e) + "\n\n" for e in events) + "data: [DONE]\n\n"
    return StreamingResponse(iter([body]), media_type="text/event-stream")


@pytest.fixture(scope="module")
def mock_server_url():
    port = 9099
    config = uvicorn.Config(_mock_app, host="127.0.0.1", port=port, log_level="error")
    server = uvicorn.Server(config)
    thread = threading.Thread(target=server.run, daemon=True)
    thread.start()
    # 等端口就绪
    import time
    import socket
    for _ in range(50):
        try:
            with socket.create_connection(("127.0.0.1", port), timeout=0.2):
                break
        except OSError:
            time.sleep(0.1)
    yield f"http://127.0.0.1:{port}"
    server.should_exit = True
    thread.join(timeout=5)


def _make_gateway(mock_url: str) -> TestClient:
    cfg = Config(
        host="127.0.0.1", port=5005, authorization=["srv-key"],
        doubao_cookies=[], doubao_session_ids=[],
        ark_api_key="",
        compat_base_url=f"{mock_url}/v1", compat_api_key="k", compat_model="mock",
    )
    return TestClient(create_app(cfg))


def _make_gateway_with(mock_url: str, **overrides) -> TestClient:
    kwargs = dict(
        host="127.0.0.1", port=5005, authorization=["srv-key"],
        doubao_cookies=[], doubao_session_ids=[],
        ark_api_key="",
        compat_base_url=f"{mock_url}/v1", compat_api_key="k", compat_model="mock",
    )
    kwargs.update(overrides)
    return TestClient(create_app(Config(**kwargs)))


def test_console_env_requires_console_key(mock_server_url, tmp_path, monkeypatch):
    """设了 CONSOLE_KEY 时，写配置接口必须校验 X-Console-Key。"""
    monkeypatch.setenv("IRMAPI_ENV_FILE", str(tmp_path / ".env"))
    client = _make_gateway_with(mock_server_url, console_key="c-key")
    body = {"key": "ARK_API_KEY", "value": "x"}
    assert client.post("/api/env", json=body).status_code == 401
    assert client.post("/api/env", json=body, headers={"X-Console-Key": "bad"}).status_code == 401


def test_console_env_rejects_non_whitelisted_key(mock_server_url):
    client = _make_gateway(mock_server_url)  # 未设 CONSOLE_KEY，本机访问放行
    resp = client.post("/api/env", json={"key": "HOST", "value": "0.0.0.0"})
    assert resp.status_code == 400


def test_unknown_key_rejected(mock_server_url):
    """非授权码必须 401，网关不能当匿名转发。"""
    client = _make_gateway(mock_server_url)
    resp = client.post(
        "/v1/chat/completions",
        headers={"Authorization": "Bearer wrong-key"},
        json={"model": "compat-mock", "messages": [{"role": "user", "content": "hi"}]},
    )
    assert resp.status_code == 401


def test_rate_limit_returns_429(mock_server_url):
    """超过 RATE_LIMIT_RPM 后应返回 429。"""
    client = _make_gateway_with(mock_server_url, rate_limit_rpm=1)
    payload = {"model": "compat-mock", "messages": [{"role": "user", "content": "hi"}]}
    headers = {"Authorization": "Bearer srv-key"}
    assert client.post("/v1/chat/completions", headers=headers, json=payload).status_code == 200
    resp = client.post("/v1/chat/completions", headers=headers, json=payload)
    assert resp.status_code == 429
    assert resp.headers.get("Retry-After")


def test_compat_non_stream(mock_server_url):
    client = _make_gateway(mock_server_url)
    resp = client.post(
        "/v1/chat/completions",
        headers={"Authorization": "Bearer srv-key"},
        json={"model": "compat-mock", "messages": [{"role": "user", "content": "hi"}]},
    )
    assert resp.status_code == 200
    data = resp.json()
    assert data["object"] == "chat.completion"
    assert data["choices"][0]["message"]["content"] == "mock 回复"
    assert data["usage"]["total_tokens"] == 8


def test_compat_stream(mock_server_url):
    client = _make_gateway(mock_server_url)
    with client.stream(
        "POST", "/v1/chat/completions",
        headers={"Authorization": "Bearer srv-key"},
        json={"model": "compat-mock", "messages": [{"role": "user", "content": "hi"}], "stream": True},
    ) as resp:
        assert resp.status_code == 200
        body = "".join(resp.iter_text())
    assert "[DONE]" in body
    contents = []
    for line in body.splitlines():
        if line.startswith("data: ") and line != "data: [DONE]":
            ev = json.loads(line[6:])
            for choice in ev.get("choices", []):
                d = choice.get("delta", {})
                if d.get("content"):
                    contents.append(d["content"])
    assert "".join(contents) == "mock 回复"


def test_compat_models(mock_server_url):
    client = _make_gateway(mock_server_url)
    resp = client.get("/v1/models")
    assert resp.status_code == 200
    ids = [m["id"] for m in resp.json()["data"]]
    assert any("compat-mock" in i for i in ids)


# ---------- DeepSeek 网页版 / 通义千问 ----------
def _make_deepseek_gateway(mock_url: str) -> TestClient:
    cfg = Config(
        host="127.0.0.1", port=5005, authorization=["srv-key"],
        doubao_cookies=[], doubao_session_ids=[],
        ark_api_key="", compat_base_url="", compat_api_key="", compat_model="",
        deepseek_token="ds-token", deepseek_web_base=mock_url,
    )
    return TestClient(create_app(cfg))


def test_deepseek_web_non_stream(mock_server_url, monkeypatch):
    monkeypatch.setenv("ALLOW_WEB_PROVIDERS", "1")
    client = _make_deepseek_gateway(mock_server_url)
    resp = client.post(
        "/v1/chat/completions",
        headers={"Authorization": "Bearer srv-key"},
        json={"model": "deepseek-chat", "messages": [{"role": "user", "content": "hi"}]},
    )
    assert resp.status_code == 200
    assert resp.json()["choices"][0]["message"]["content"] == "DS 回复"


def test_deepseek_web_stream(mock_server_url, monkeypatch):
    monkeypatch.setenv("ALLOW_WEB_PROVIDERS", "1")
    client = _make_deepseek_gateway(mock_server_url)
    with client.stream(
        "POST", "/v1/chat/completions",
        headers={"Authorization": "Bearer srv-key"},
        json={"model": "deepseek-chat", "messages": [{"role": "user", "content": "hi"}], "stream": True},
    ) as resp:
        assert resp.status_code == 200
        body = "".join(resp.iter_text())
    assert "[DONE]" in body
    contents = []
    for line in body.splitlines():
        if line.startswith("data: ") and line != "data: [DONE]":
            ev = json.loads(line[6:])
            for choice in ev.get("choices", []):
                d = choice.get("delta", {})
                if d.get("content"):
                    contents.append(d["content"])
    assert "".join(contents) == "DS 回复"


def test_qwen_non_stream(mock_server_url):
    cfg = Config(
        host="127.0.0.1", port=5005, authorization=["srv-key"],
        doubao_cookies=[], doubao_session_ids=[],
        ark_api_key="", compat_base_url="", compat_api_key="", compat_model="",
        qwen_api_key="q-key", qwen_base_url=f"{mock_server_url}/v1",
    )
    client = TestClient(create_app(cfg))
    resp = client.post(
        "/v1/chat/completions",
        headers={"Authorization": "Bearer srv-key"},
        json={"model": "qwen-turbo", "messages": [{"role": "user", "content": "hi"}]},
    )
    assert resp.status_code == 200
    assert resp.json()["choices"][0]["message"]["content"] == "mock 回复"


def _make_qwen_web_gateway(mock_url: str) -> TestClient:
    cfg = Config(
        host="127.0.0.1", port=5005, authorization=["srv-key"],
        doubao_cookies=[], doubao_session_ids=[],
        ark_api_key="", compat_base_url="", compat_api_key="", compat_model="",
        qwen_cookies=["tongyi_sso_ticket=tk123; aliyun_choice=intl"],
        qwen_web_base=mock_url,
    )
    return TestClient(create_app(cfg))


def test_qwen_web_non_stream(mock_server_url, monkeypatch):
    monkeypatch.setenv("ALLOW_WEB_PROVIDERS", "1")
    client = _make_qwen_web_gateway(mock_server_url)
    resp = client.post(
        "/v1/chat/completions",
        headers={"Authorization": "Bearer srv-key"},
        json={"model": "qwen-turbo", "messages": [{"role": "user", "content": "hi"}]},
    )
    assert resp.status_code == 200
    data = resp.json()
    assert data["choices"][0]["message"]["content"] == "千问 回复"


def test_qwen_web_stream(mock_server_url, monkeypatch):
    monkeypatch.setenv("ALLOW_WEB_PROVIDERS", "1")
    client = _make_qwen_web_gateway(mock_server_url)
    with client.stream(
        "POST", "/v1/chat/completions",
        headers={"Authorization": "Bearer srv-key"},
        json={"model": "qwen-turbo", "messages": [{"role": "user", "content": "hi"}], "stream": True},
    ) as resp:
        assert resp.status_code == 200
        body = "".join(resp.iter_text())
    assert "[DONE]" in body
    contents = []
    for line in body.splitlines():
        if line.startswith("data: ") and line != "data: [DONE]":
            ev = json.loads(line[6:])
            for choice in ev.get("choices", []):
                d = choice.get("delta", {})
                if d.get("content"):
                    contents.append(d["content"])
    assert "".join(contents) == "千问 回复"


def test_status_lists_new_channels(mock_server_url):
    client = _make_deepseek_gateway(mock_server_url)
    resp = client.get("/api/status")
    keys = [c["key"] for c in resp.json()["channels"]]
    assert "deepseek_web" in keys
    assert "qwen_api" in keys


def test_reload_endpoint(mock_server_url):
    client = _make_deepseek_gateway(mock_server_url)
    resp = client.post("/api/reload")
    assert resp.status_code == 200
    assert resp.json()["ok"] is True


# ---------- 控制台 ----------
def _make_gateway_with_console(mock_url: str) -> TestClient:
    cfg = Config(
        host="127.0.0.1", port=5005, authorization=["srv-key"], console_key="sec-123",
        doubao_cookies=[], doubao_session_ids=[],
        ark_api_key="",
        compat_base_url=f"{mock_url}/v1", compat_api_key="k", compat_model="mock",
    )
    return TestClient(create_app(cfg))


def test_console_page_served(mock_server_url):
    client = _make_gateway_with_console(mock_server_url)
    resp = client.get("/console")
    assert resp.status_code == 200
    assert "IRmAPI" in resp.text


def test_console_api_requires_key(mock_server_url):
    client = _make_gateway_with_console(mock_server_url)
    assert client.get("/api/status").status_code == 401
    assert client.get("/api/status", headers={"X-Console-Key": "sec-123"}).status_code == 200


def test_playground_non_stream(mock_server_url):
    client = _make_gateway_with_console(mock_server_url)
    resp = client.post(
        "/api/playground",
        headers={"Content-Type": "application/json", "X-Console-Key": "sec-123"},
        json={"model": "compat-mock", "messages": [{"role": "user", "content": "hi"}], "stream": False},
    )
    assert resp.status_code == 200
    assert resp.json()["choices"][0]["message"]["content"] == "mock 回复"


def test_playground_stream(mock_server_url):
    client = _make_gateway_with_console(mock_server_url)
    with client.stream(
        "POST", "/api/playground",
        headers={"Content-Type": "application/json", "X-Console-Key": "sec-123"},
        json={"model": "compat-mock", "messages": [{"role": "user", "content": "hi"}], "stream": True},
    ) as resp:
        assert resp.status_code == 200
        body = "".join(resp.iter_text())
    assert "[DONE]" in body
    contents = []
    for line in body.splitlines():
        if line.startswith("data: ") and line != "data: [DONE]":
            ev = json.loads(line[6:])
            for choice in ev.get("choices", []):
                d = choice.get("delta", {})
                if d.get("content"):
                    contents.append(d["content"])
    assert "".join(contents) == "mock 回复"


# ---------- 可观测性接口 ----------
def test_status_exposes_catalog_health_security(mock_server_url):
    client = _make_gateway_with_console(mock_server_url)
    d = client.get("/api/status", headers={"X-Console-Key": "sec-123"}).json()
    assert "model_catalog" in d and "health" in d and "security" in d
    entry = next(m for m in d["model_catalog"] if m["id"] == "compat-mock")
    assert entry["channel"] == "openai_compat" and entry["available"] is True
    assert d["security"]["bind_local_only"] is True
    assert "tokens" in d["stats"] and "latency" in d["stats"]


def test_logs_endpoint_and_level_filter(mock_server_url):
    client = _make_gateway_with_console(mock_server_url)
    h = {"X-Console-Key": "sec-123"}
    assert client.get("/api/logs").status_code == 401
    items = client.get("/api/logs?level=ERROR", headers=h).json()["items"]
    assert all(it["level"] == "ERROR" for it in items)


def test_health_clear_endpoint(mock_server_url):
    from gateway.health import get_health

    client = _make_gateway_with_console(mock_server_url)
    h = {"X-Console-Key": "sec-123"}
    get_health().block("openai_compat", 120, "测试冷却", code="710022002")
    d = client.get("/api/status", headers=h).json()
    assert d["health"]["openai_compat"]["remaining_sec"] > 0
    assert client.post("/api/health/clear", headers=h, json={}).status_code == 400
    assert client.post("/api/health/clear", headers=h, json={"channel": "openai_compat"}).json()["ok"]
    assert "openai_compat" not in client.get("/api/status", headers=h).json()["health"]


def test_channel_selftest_endpoint(mock_server_url):
    client = _make_gateway_with_console(mock_server_url)
    h = {"Content-Type": "application/json", "X-Console-Key": "sec-123"}
    ok = client.post("/api/test", headers=h, json={"model": "compat-mock"}).json()
    assert ok["ok"] is True and "latency" in ok
    bad = client.post("/api/test", headers=h, json={"model": "qwen-max"}).json()
    assert bad["ok"] is False and bad["message"]


def test_playground_reports_usage_and_meta(mock_server_url):
    client = _make_gateway_with_console(mock_server_url)
    h = {"Content-Type": "application/json", "X-Console-Key": "sec-123"}
    r = client.post("/api/playground", headers=h,
                    json={"model": "compat-mock", "messages": [{"role": "user", "content": "hi"}], "stream": False})
    body = r.json()
    assert body["usage"]["total_tokens"] > 0
    assert "latency" in body["irmapi_timing"]

    with client.stream("POST", "/api/playground", headers=h,
                       json={"model": "compat-mock", "messages": [{"role": "user", "content": "hi"}], "stream": True}) as resp:
        raw = "".join(resp.iter_text())
    metas = [json.loads(l[6:]) for l in raw.splitlines()
             if l.startswith("data: ") and "irmapi.meta" in l]
    assert metas and metas[-1]["usage"]["total_tokens"] > 0
    assert metas[-1]["ok"] is True


def test_stats_reset_endpoint(mock_server_url):
    client = _make_gateway_with_console(mock_server_url)
    h = {"Content-Type": "application/json", "X-Console-Key": "sec-123"}
    client.post("/api/playground", headers=h,
                json={"model": "compat-mock", "messages": [{"role": "user", "content": "hi"}], "stream": False})
    assert client.post("/api/stats/reset", headers=h).json()["ok"] is True
    assert client.get("/api/status", headers=h).json()["stats"]["total"] == 0
