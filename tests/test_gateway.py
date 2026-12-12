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
    cfg = Config(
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
    # 其余 override 直接落到 dataclass 上，避免新增字段被静默丢弃
    known = {
        "host", "port", "authorization", "doubao_session_ids", "ark_api_key", "ark_model",
        "compat_base_url", "compat_api_key", "deepseek_token", "deepseek_api_key",
        "deepseek_web_base", "qwen_api_key", "qwen_cookies", "qwen_web_base",
        "allow_client_credentials",
    }
    from dataclasses import fields

    field_names = {f.name for f in fields(Config)}
    for key, value in overrides.items():
        if key in known:
            continue
        if key not in field_names:
            raise TypeError(f"Config 没有可写字段 {key}（派生属性请直接配置其依赖项）")
        setattr(cfg, key, value)
    return cfg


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
    from gateway.health import get_health

    p = P.__new__(P)
    try:
        with pytest.raises(Exception) as e:
            p._raise_if_error(ev)
        assert getattr(e.value, "status_code", None) == 429
        assert "限流" in str(e.value)
        assert get_health().remaining("doubao_web") > 0
    finally:
        # 冷却是进程级全局状态，用完必须清掉，否则会污染其它用例
        get_health().clear("doubao_web")


# ---------- 指标 / 健康 / 日志 ----------
def test_estimate_tokens_cjk_and_ascii():
    from gateway.stats import estimate_tokens

    assert estimate_tokens("") == 0
    assert estimate_tokens("你好世界") == 4
    assert estimate_tokens("abcd") == 1
    assert estimate_tokens("abcdefgh") == 2


def test_stats_records_tokens_latency_and_model():
    from gateway.stats import Stats

    s = Stats()
    s.record(True, model="m1", latency=1.5, ttft=0.4, prompt_tokens=10, completion_tokens=20)
    s.record(False, "boom", model="m1", latency=2.5)
    snap = s.snapshot()
    assert snap["total"] == 2 and snap["success"] == 1 and snap["fail"] == 1
    assert snap["tokens"] == {"prompt": 10, "completion": 20, "total": 30}
    assert snap["latency"]["avg"] == 2.0
    assert snap["ttft_avg"] == 0.4
    assert snap["by_model"]["m1"]["total"] == 2
    assert snap["recent"][0]["ok"] is False


def test_stats_reset_keeps_lock_usable():
    from gateway.stats import Stats

    s = Stats()
    s.record(True, model="m", prompt_tokens=5)
    s.reset()
    assert s.snapshot()["total"] == 0
    s.record(True, model="m")          # 重置后仍能正常加锁写入
    assert s.snapshot()["total"] == 1


def test_channel_health_block_and_clear():
    from gateway.health import ChannelHealth

    h = ChannelHealth()
    assert h.remaining("doubao_web") == 0
    h.block("doubao_web", 60, "访问频繁", code="710022002")
    assert 0 < h.remaining("doubao_web") <= 61
    assert h.snapshot()["doubao_web"]["code"] == "710022002"
    h.clear("doubao_web")
    assert h.remaining("doubao_web") == 0
    assert h.snapshot() == {}


def test_channel_health_expires():
    from gateway.health import ChannelHealth

    h = ChannelHealth()
    h.block("x", 0, "过期")
    assert h.remaining("x") == 0
    assert h.snapshot() == {}


def test_log_ring_truncates_credentials():
    import logging
    from gateway.health import LogRing

    ring = LogRing()
    ring.emit(logging.LogRecord("t", logging.INFO, "", 0, "普通日志", None, None))
    ring.emit(logging.LogRecord("t", logging.WARNING, "", 0, "Cookie=abcdef 很长很长", None, None))
    items = ring.snapshot()
    assert items[0]["message"].startswith("Cookie=")
    assert "已截断" in items[0]["message"]
    assert items[1]["message"] == "普通日志"
    assert ring.snapshot(level="WARNING")[0]["level"] == "WARNING"


def test_fingerprint_persists_across_calls(tmp_path, monkeypatch):
    from gateway import fingerprint as fp

    monkeypatch.setenv("IRMAPI_ENV_FILE", str(tmp_path / ".env"))
    first = fp.load_fingerprint()
    second = fp.load_fingerprint()
    assert first == second                      # 重启后仍是同一台“设备”
    assert len(first["device_id"]) == 19 and len(first["web_id"]) == 19
    path = fp.fingerprint_path()
    assert path.exists() and (path.stat().st_mode & 0o777) == 0o600


def test_fingerprint_recovers_from_corrupt_file(tmp_path, monkeypatch):
    from gateway import fingerprint as fp

    monkeypatch.setenv("IRMAPI_ENV_FILE", str(tmp_path / ".env"))
    fp.load_fingerprint()
    fp.fingerprint_path().write_text("{坏掉的 json", encoding="utf-8")
    again = fp.load_fingerprint()
    assert again["device_id"] and again["fp"]


def test_doubao_provider_reuses_stable_fingerprint(tmp_path, monkeypatch):
    from gateway import fingerprint as fp
    from providers.doubao_web import DoubaoWebProvider

    monkeypatch.setenv("IRMAPI_ENV_FILE", str(tmp_path / ".env"))
    cfg = make_config(doubao_cookies=["sessionid=x"])
    a, b = DoubaoWebProvider(cfg), DoubaoWebProvider(cfg)
    assert a.device_id == b.device_id and a.fp == b.fp
    q1, q2 = a._build_query(), a._build_query()
    assert q1["fp"] == q2["fp"]                       # 指纹不再每条请求都变
    assert q1["web_tab_id"] == q2["web_tab_id"]       # 一个进程一个标签页
    assert q1["device_id"] == q2["device_id"]


def test_doubao_config_overrides_fingerprint(tmp_path, monkeypatch):
    from providers.doubao_web import DoubaoWebProvider

    monkeypatch.setenv("IRMAPI_ENV_FILE", str(tmp_path / ".env"))
    cfg = make_config(doubao_cookies=["sessionid=x"],
                      doubao_device_id="1234567890123456789",
                      doubao_web_id="9876543210987654321", doubao_fp="real-fp")
    p = DoubaoWebProvider(cfg)
    q = p._build_query()
    assert q["device_id"] == "1234567890123456789"
    assert q["web_id"] == "9876543210987654321"
    assert q["fp"] == "real-fp"


# ---------- DeepSeek 凭据与错误映射 ----------
def test_deepseek_requires_token_not_cookie():
    from providers.base import ProviderError
    from providers.deepseek_web import DeepSeekWebProvider

    cfg = make_config(deepseek_cookies=["smidV2=abc; ds_session_id=def"])
    with pytest.raises(ProviderError) as e:
        DeepSeekWebProvider(cfg)._credentials()
    assert e.value.status_code == 401
    assert "token" in str(e.value)


def test_deepseek_accepts_bare_token_and_cookie_token():
    from providers.deepseek_web import DeepSeekWebProvider

    p = DeepSeekWebProvider(make_config(deepseek_cookies=["eyJhbGciOiJIUzI1NiJ9.abcdefghijklmno"]))
    assert p._credentials() == [{"cookie": "", "token": "eyJhbGciOiJIUzI1NiJ9.abcdefghijklmno"}]

    p2 = DeepSeekWebProvider(make_config(deepseek_cookies=["token=eyJabc;ds_session_id=x"]))
    assert p2._credentials()[0]["token"] == "eyJabc"


def test_deepseek_200_with_invalid_token_maps_to_401():
    """DeepSeek 用 HTTP 200 承载鉴权失败，不能当成正常回答。"""
    from providers.base import ProviderError
    from providers.deepseek_web import _raise_if_business_error

    body = ('{"code":40003,"msg":"INVALID_TOKEN","data":null,'
            '"toast":{"content":"You have signed out of your account, please log in again."}}')
    with pytest.raises(ProviderError) as e:
        _raise_if_business_error(body)
    assert e.value.status_code == 401
    assert "Bearer" in str(e.value)

    assert _raise_if_business_error('data: {"choices":[]}\n\n') is None
    assert _raise_if_business_error('{"code":0,"data":{}}') == {"code": 0, "data": {}}
