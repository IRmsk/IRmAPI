"""核心组件单元测试（不依赖网络）。"""
from __future__ import annotations

import json

import pytest

from gateway.config import Config
from gateway.response import build_error, build_final, build_stop_chunk
from gateway.routing import RoutingError, resolve_provider_key
from gateway.sse import iter_sse_events
from gateway.sse import split_sse_events
from gateway.envstore import ALLOWED_KEYS, normalize_cookie, set_env_value
from gateway.limiter import ConcurrencyLimiter, RateLimiter
from gateway.tokens import TokenPool, _AuthError


# ---------- Config 工厂 ----------
def make_config(**overrides) -> Config:
    base = dict(
        authorization=["srv-key"],
        doubao_session_ids=["sid-a", "sid-b"],
        ark_api_key="",
        ark_model="doubao-seed-1-6-lite-251015",
        compat_base_url="",
        compat_api_key="",
        deepseek_token="",
        deepseek_api_key="",
        deepseek_web_base="https://chat.deepseek.com",
        qwen_api_key="",
        qwen_cookies=[],
        qwen_web_base="https://qianwen.biz.aliyun.com",
        allow_client_credentials=False,
    )
    base.update(overrides)
    return Config(
        host="127.0.0.1",
        port=5005,
        authorization=base["authorization"],
        doubao_session_ids=base["doubao_session_ids"],
        ark_api_key=base["ark_api_key"],
        ark_model=base["ark_model"],
        compat_base_url=base["compat_base_url"],
        compat_api_key=base["compat_api_key"],
        deepseek_token=base["deepseek_token"],
        deepseek_api_key=base["deepseek_api_key"],
        deepseek_web_base=base["deepseek_web_base"],
        qwen_api_key=base["qwen_api_key"],
        qwen_cookies=base["qwen_cookies"],
        qwen_web_base=base["qwen_web_base"],
        allow_client_credentials=base["allow_client_credentials"],
    )


# ---------- TokenPool ----------
def test_token_pool_uses_server_credentials_when_matching_auth_key():
    cfg = make_config()
    pool = TokenPool(cfg)
    info = pool.resolve("Bearer srv-key")
    assert info.mode == "server"
    assert info.credential == "srv-key"


def test_token_pool_rejects_unknown_key_by_default():
    """默认严格模式：非授权码一律拒绝，不能当匿名转发。"""
    cfg = make_config()
    pool = TokenPool(cfg)
    with pytest.raises(_AuthError):
        pool.resolve("Bearer my-sessionid")


def test_token_pool_uses_client_token_when_allowed():
    cfg = make_config(allow_client_credentials=True)
    pool = TokenPool(cfg)
    info = pool.resolve("Bearer my-sessionid")
    assert info.mode == "client"
    assert info.credential == "my-sessionid"


def test_token_pool_picks_random_from_comma_list():
    cfg = make_config(allow_client_credentials=True)
    pool = TokenPool(cfg)
    info = pool.resolve("Bearer a,b,c")
    assert info.mode == "client"
    assert info.credential in ("a", "b", "c")


def test_rate_limiter_blocks_after_quota():
    limiter = RateLimiter(rpm=2)
    assert limiter.allow("1.2.3.4:server")[0] is True
    assert limiter.allow("1.2.3.4:server")[0] is True
    ok, wait = limiter.allow("1.2.3.4:server")
    assert ok is False and wait >= 1


def test_rate_limiter_disabled_when_zero():
    limiter = RateLimiter(rpm=0)
    for _ in range(100):
        assert limiter.allow("k")[0] is True


def test_concurrency_limiter_blocks_when_full():
    gate = ConcurrencyLimiter(limit=1)
    assert gate.acquire(timeout=0.1) is True
    assert gate.acquire(timeout=0.1) is False
    gate.release()
    assert gate.acquire(timeout=0.1) is True
    gate.release()


def test_token_pool_raises_without_auth():
    cfg = make_config()
    pool = TokenPool(cfg)
    with pytest.raises(_AuthError):
        pool.resolve(None)


# ---------- Routing ----------
def test_route_ark_when_model_has_doubao_and_key_set():
    cfg = make_config(ark_api_key="k")
    assert resolve_provider_key("doubao-seed-1-6-lite-251015", cfg) == "doubao_ark"


def test_route_doubao_web_explicit(monkeypatch):
    monkeypatch.setenv("ALLOW_WEB_PROVIDERS", "1")
    cfg = make_config()
    assert resolve_provider_key("doubao-web", cfg) == "doubao_web"
    assert resolve_provider_key("doubao-free", cfg) == "doubao_web"


def test_route_doubao_web_explicit_disabled_by_default():
    cfg = make_config()
    with pytest.raises(RoutingError):
        resolve_provider_key("doubao-web", cfg)


def test_route_doubao_web_default_when_no_ark_key(monkeypatch):
    monkeypatch.setenv("ALLOW_WEB_PROVIDERS", "1")
    cfg = make_config()
    assert resolve_provider_key("doubao", cfg) == "doubao_web"
    assert resolve_provider_key("随便的模型名", cfg) == "doubao_web"


def test_route_unknown_model_prefers_ark():
    cfg = make_config(ark_api_key="ark-key")
    assert resolve_provider_key("随便的模型名", cfg) == "doubao_ark"


def test_route_ark_raises_if_no_key():
    cfg = make_config()
    with pytest.raises(RoutingError):
        resolve_provider_key("ark-something", cfg)


def test_route_compat():
    cfg = make_config(compat_base_url="https://x", compat_api_key="k")
    assert resolve_provider_key("compat-anything", cfg) == "openai_compat"
    assert resolve_provider_key("kimi-anything", cfg) == "openai_compat"


def test_route_deepseek_web(monkeypatch):
    monkeypatch.setenv("ALLOW_WEB_PROVIDERS", "1")
    cfg = make_config(deepseek_token="t")
    assert resolve_provider_key("deepseek-chat", cfg) == "deepseek_web"
    assert resolve_provider_key("deepseek-reasoner", cfg) == "deepseek_web"


def test_route_deepseek_official_api_key():
    cfg = make_config(deepseek_api_key="sk-xxx")
    assert resolve_provider_key("deepseek-chat", cfg) == "deepseek_web"  # provider内部走官方API


def test_route_deepseek_raises_without_cred():
    cfg = make_config()
    with pytest.raises(RoutingError):
        resolve_provider_key("deepseek-chat", cfg)


def test_route_qwen_api():
    cfg = make_config(qwen_api_key="k")
    assert resolve_provider_key("qwen-turbo", cfg) == "qwen_api"


def test_route_qwen_official_priority():
    """官方 API Key 优先于网页版 Cookie（反转后的默认行为）。"""
    cfg = make_config(qwen_api_key="k", qwen_cookies=["tongyi_sso_ticket=abc"])
    assert resolve_provider_key("qwen-turbo", cfg) == "qwen_api"


def test_route_qwen_web_when_no_api_key(monkeypatch):
    monkeypatch.setenv("ALLOW_WEB_PROVIDERS", "1")
    cfg = make_config(qwen_cookies=["tongyi_sso_ticket=abc"])
    assert resolve_provider_key("qwen-turbo", cfg) == "qwen_web"


def test_route_qwen_raises_without_cred():
    cfg = make_config()
    with pytest.raises(RoutingError):
        resolve_provider_key("qwen-turbo", cfg)


# ---------- SSE ----------
def test_sse_parser_basic():
    events = list(iter_sse_events('data: {"a":1}\n\ndata: {"b":2}\n\n'))
    assert events == [{"a": 1}, {"b": 2}]


def test_sse_parser_with_event_field_and_done():
    events = list(iter_sse_events('event: x\ndata: {"a":1}\n\ndata: [DONE]\n\n'))
    assert events == [{"a": 1}, {"_done": True}]


# ---------- Response builders ----------
def test_build_final_shape():
    r = build_final("id-1", "doubao-web", "你好", completion_tokens=10)
    assert r["object"] == "chat.completion"
    assert r["choices"][0]["message"]["content"] == "你好"
    assert r["usage"]["total_tokens"] == 10


def test_build_error_shape():
    r = build_error(401, "没有凭据", "invalid_request_error")
    assert r["error"]["code"] == 401


def test_build_stop_chunk():
    s = build_stop_chunk("c", "m")
    assert "chat.completion.chunk" in s
    assert "finish_reason" in s


# ---------- envstore ----------
def test_envstore_appends_and_replaces(tmp_path, monkeypatch):
    env = tmp_path / ".env"
    env.write_text("AUTHORIZATION=k\nARK_API_KEY=old\n", encoding="utf-8")
    monkeypatch.setenv("IRMAPI_ENV_FILE", str(env))

    set_env_value("ARK_API_KEY", "new")
    set_env_value("DOUBAO_COOKIE_1", "sessionid=abc; ttwid=xyz")

    lines = env.read_text(encoding="utf-8").splitlines()
    assert "ARK_API_KEY=new" in lines
    assert "ARK_API_KEY=old" not in lines
    # 带空格和分号的值必须加引号，否则 dotenv 会截断
    assert 'DOUBAO_COOKIE_1="sessionid=abc; ttwid=xyz"' in lines
    assert oct(env.stat().st_mode)[-3:] == "600"


def test_envstore_rejects_unknown_key(tmp_path, monkeypatch):
    monkeypatch.setenv("IRMAPI_ENV_FILE", str(tmp_path / ".env"))
    with pytest.raises(ValueError):
        set_env_value("HOST", "0.0.0.0")
    assert "HOST" not in ALLOWED_KEYS


def test_normalize_cookie_netscape():
    raw = (
        "# Netscape HTTP Cookie File\n"
        ".doubao.com\tTRUE\t/\tFALSE\t1797153861\tbiz_trace_id\tb6380627\n"
        "#HttpOnly_.doubao.com\tTRUE\t/\tFALSE\t1799659169\tsessionid\tabc123\n"
    )
    out = normalize_cookie(raw)
    assert out == "biz_trace_id=b6380627; sessionid=abc123"


def test_normalize_cookie_json_and_header():
    assert normalize_cookie('[{"name":"a","value":"1"},{"name":"b","value":"2"}]') == "a=1; b=2"
    assert normalize_cookie("sessionid=abc; ttwid=def") == "sessionid=abc; ttwid=def"
    assert normalize_cookie('"sessionid=abc"') == "sessionid=abc"


def test_split_sse_events_keeps_partial_tail():
    buf = 'data: {"event_type":2001}\n\ndata: {"event_type":20'
    events, rest = split_sse_events(buf)
    assert events == [{"event_type": 2001}]
    assert rest == 'data: {"event_type":20'


def test_split_sse_events_accepts_one_json_per_line():
    events, rest = split_sse_events('{"event_type":2001,"a":1}\n{"event_type":2002,"b"')
    assert events == [{"event_type": 2001, "a": 1}]
    assert rest == '{"event_type":2002,"b"'


def test_extract_delta_shapes():
    from providers.doubao_web import DoubaoWebProvider as P

    inner = json.dumps({"text": "你好"})
    ev = {"event_type": 2001, "event_data": json.dumps({"message": {"content": inner}})}
    assert P._extract_delta(ev) == "你好"

    blocks = {"event_type": 2001, "event_data": json.dumps(
        {"message": {"content": [{"block_type": 1, "content": {"text": "块"}}]}})}
    assert P._extract_delta(blocks) == "块"

    plain = {"event_type": 2001, "event_data": json.dumps({"message": {"content": "纯文本"}})}
    assert P._extract_delta(plain) == "纯文本"


def test_doubao_rate_limit_error_is_mapped():
    import json as _json
    import pytest
    from providers.doubao_web import DoubaoWebProvider as P

    ev = {
        "event_data": _json.dumps({
            "code": 710022002, "message": "block",
            "error_detail": {"code": 710022002, "message": "当前服务访问频繁，请稍后重试"},
        }),
        "event_type": 2005,
    }
    p = P.__new__(P)
    with pytest.raises(Exception) as e:
        p._raise_if_error(ev)
    assert getattr(e.value, "status_code", None) == 429
    assert "限流" in str(e.value)
