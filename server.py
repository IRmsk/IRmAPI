"""IRmAPI：多通道 OpenAI 兼容大模型网关。

内置豆包（网页版 / 火山方舟），并支持 DeepSeek、通义千问与任意 OpenAI 兼容上游。

入口文件：python app.py
控制台：http://<host>:<port>/console
"""
from __future__ import annotations

import json
import logging
import sys
import time
from pathlib import Path
from typing import Any

from fastapi import Body, FastAPI, Request, Response
from fastapi.responses import FileResponse, JSONResponse, StreamingResponse
from starlette.concurrency import run_in_threadpool

from gateway.config import Config, load_config
from gateway.envstore import ALLOWED_KEYS, set_env_value
from gateway.health import get_health, get_log_ring
from gateway.limiter import ConcurrencyLimiter, RateLimiter
from gateway.models import ChatCompletionRequest
from gateway.response import build_error, encode_sse, finish_stream_sse
from gateway.routing import RoutingError, resolve_provider_key
from gateway.stats import estimate_tokens, get_stats
from gateway.tokens import TokenPool, _AuthError
from providers.registry import ProviderRegistry

logging.basicConfig(level=logging.INFO, format="%(asctime)s [%(levelname)s] %(message)s")
log = logging.getLogger("irmapi")
# 把日志同时留在内存环形缓冲里，供控制台「运行日志」页查看（不落盘）
get_log_ring().setLevel(logging.INFO)
logging.getLogger().addHandler(get_log_ring())

# 全局单例（测试时可注入）
_app_state: dict[str, Any] = {
    "config": None,
    "registry": None,
    "tokens": None,
    "limiter": None,
    "gate": None,
}


def _install_config(config: Config) -> None:
    """把配置装进全局状态，并重建依赖它的组件（令牌池 / 限流器 / 并发闸门）。"""
    _app_state["config"] = config
    _app_state["registry"] = ProviderRegistry(config)
    _app_state["tokens"] = TokenPool(config)
    _app_state["limiter"] = RateLimiter(config.rate_limit_rpm)
    _app_state["gate"] = ConcurrencyLimiter(config.max_concurrent)


_install_config(load_config())

app = FastAPI(title="IRmAPI", version="1.3.0", docs_url=None, redoc_url=None)

def _resource_path(rel: str) -> Path:
    """同时兼容源码运行与 PyInstaller 打包（onefile 资源在 sys._MEIPASS）。"""
    base = getattr(sys, "_MEIPASS", Path(__file__).resolve().parent)
    return Path(base) / rel


CONSOLE_HTML = _resource_path("console/index.html")


def _get_state() -> dict[str, Any]:
    return _app_state


def _console_allowed(request: Request) -> bool:
    """控制台访问口令校验：设置了 CONSOLE_KEY 时，/api/* 需要带 X-Console-Key。"""
    key = _get_state()["config"].console_key
    if not key:
        return True
    return request.headers.get("X-Console-Key") == key


# ---------- 基础 ----------
@app.get("/")
def index():
    return {
        "name": "IRmAPI",
        "desc": "多通道 OpenAI 兼容大模型网关（豆包 / DeepSeek / 通义千问 / 任意兼容上游）",
        "console": "/console",
        "endpoints": ["/v1/models", "/v1/chat/completions", "/ping", "/api/status"],
    }


@app.get("/ping")
def ping():
    return {"status": "ok"}


@app.get("/favicon.ico")
def favicon():
    """内联 SVG 图标，避免控制台每次加载都打一个 404。"""
    svg = (
        '<svg xmlns="http://www.w3.org/2000/svg" viewBox="0 0 32 32">'
        '<rect width="32" height="32" rx="8" fill="#0f151d"/>'
        '<text x="16" y="22" font-family="sans-serif" font-size="14" font-weight="700" '
        'fill="#3ddc97" text-anchor="middle">IR</text></svg>'
    )
    return Response(content=svg, media_type="image/svg+xml")


@app.get("/console")
def console():
    if CONSOLE_HTML.exists():
        return FileResponse(CONSOLE_HTML)
    return JSONResponse(content={"error": "console/index.html 缺失"}, status_code=500)


# ---------- 模型目录（控制台下拉用，带通道归属与可用状态）----------
def _model_catalog(models: list[str], cfg: Config) -> list[dict[str, Any]]:
    """给每个模型标出真实路由到的通道与当前可用性（含冷却状态）。

    直接复用 resolve_provider_key，避免控制台显示的通道和实际路由不一致。
    """
    cooling = get_health().snapshot()
    out: list[dict[str, Any]] = []
    for m in models:
        channel = ""
        reason = ""
        try:
            channel = resolve_provider_key(m, cfg)
        except RoutingError as e:
            reason = str(e)
        blocked = cooling.get(channel) if channel else None
        if blocked:
            reason = blocked["reason"]
        out.append(
            {
                "id": m,
                "channel": channel,
                "available": bool(channel) and not blocked,
                "cooldown_sec": blocked["remaining_sec"] if blocked else 0,
                "reason": reason,
            }
        )
    return out


# ---------- 状态接口（供控制台）----------
def _mask(value: str, head: int = 4, tail: int = 4) -> str:
    if len(value) <= head + tail:
        return value[:head] + "***"
    return f"{value[:head]}...{value[-tail:]}"


@app.get("/api/status")
def api_status(request: Request):
    if not _console_allowed(request):
        return JSONResponse(status_code=401, content={"error": "控制台口令错误"})
    cfg: Config = _get_state()["config"]
    cookies = cfg.doubao_cookies or []
    channels = [
        {
            "key": "doubao_web",
            "name": "豆包网页版",
            "desc": "免 Key，用浏览器 Cookie",
            "configured": bool(cookies or cfg.doubao_session_ids),
            "detail": f"{len(cookies)} 个完整 Cookie" if cookies else ("sessionid 模式" if cfg.doubao_session_ids else ""),
            "masked": [_mask(c.split("sessionid=")[-1].split(";")[0][:36]) for c in cookies[:3]],
        },
        {
            "key": "doubao_ark",
            "name": "豆包火山方舟",
            "desc": "官方 API，稳定有免费额度",
            "configured": cfg.ark_enabled,
            "detail": _mask(cfg.ark_api_key) if cfg.ark_enabled else "",
            "masked": [],
        },
        {
            "key": "openai_compat",
            "name": "通用 OpenAI 兼容",
            "desc": "Kimi / GLM / Ollama 等",
            "configured": cfg.compat_enabled,
            "detail": (cfg.compat_base_url or "").replace("/v1", "") if cfg.compat_enabled else "",
            "masked": [],
        },
        {
            "key": "deepseek_web",
            "name": "DeepSeek 网页版",
            "desc": "免 Key，用浏览器 Cookie / Token",
            "configured": cfg.deepseek_enabled,
            "detail": (
                f"{len(cfg.deepseek_cookies)} 个完整 Cookie" if cfg.deepseek_cookies
                else ("网页版 Token" if cfg.deepseek_token else ("官方 API Key" if cfg.deepseek_api_key else ""))
            ),
            "masked": [],
        },
        {
            "key": "qwen_api",
            "name": "通义千问",
            "desc": "网页版免 Key / 百炼官方免费额度",
            "configured": cfg.qwen_enabled,
            "detail": (
                f"网页版 {len(cfg.qwen_cookies)} 个 Cookie" if cfg.qwen_cookies
                else (_mask(cfg.qwen_api_key) if cfg.qwen_api_key else "")
            ),
            "masked": [],
        },
    ]
    models = _get_state()["registry"].list_models()
    cooling = get_health().snapshot()
    for ch in channels:
        blocked = cooling.get(ch["key"])
        ch["cooldown_sec"] = blocked["remaining_sec"] if blocked else 0
        ch["cooldown_reason"] = blocked["reason"] if blocked else ""
    return {
        "app": {"name": "IRmAPI", "version": app.version, "host": cfg.host, "port": cfg.port},
        "channels": channels,
        "models": models,
        "model_catalog": _model_catalog(models, cfg),
        "stats": get_stats().snapshot(),
        "health": cooling,
        "security": {
            "rate_limit_rpm": cfg.rate_limit_rpm,
            "max_concurrent": cfg.max_concurrent,
            "allow_client_credentials": cfg.allow_client_credentials,
            "allow_web_providers": cfg.allow_web_providers,
            "bind_local_only": cfg.host in ("127.0.0.1", "localhost", "::1"),
        },
        "console_key_set": bool(cfg.console_key),
    }


@app.get("/api/logs")
def api_logs(request: Request, limit: int = 120, level: str = ""):
    if not _console_allowed(request):
        return JSONResponse(status_code=401, content={"error": "控制台口令错误"})
    return {"items": get_log_ring().snapshot(limit=min(limit, 300), level=level)}


@app.post("/api/stats/reset")
def api_stats_reset(request: Request):
    if not _console_allowed(request):
        return JSONResponse(status_code=401, content={"error": "控制台口令错误"})
    get_stats().reset()
    log.info("控制台重置运行指标")
    return {"ok": True}


@app.post("/api/health/clear")
def api_health_clear(request: Request, payload: dict[str, Any] = Body(default={})):
    """手动解除某通道的冷却（用户确认账号已恢复时用）。"""
    if not _console_allowed(request):
        return JSONResponse(status_code=401, content={"error": "控制台口令错误"})
    key = str(payload.get("channel") or "").strip()
    if not key:
        return JSONResponse(status_code=400, content={"error": "缺少 channel"})
    get_health().clear(key)
    log.info("控制台解除通道冷却: %s", key)
    return {"ok": True, "channel": key}


@app.get("/api/env/keys")
def api_env_keys(request: Request):
    if not _console_allowed(request):
        return JSONResponse(status_code=401, content={"error": "控制台口令错误"})
    return {"keys": sorted(ALLOWED_KEYS)}


@app.post("/api/test")
async def api_test(request: Request, payload: dict[str, Any] = Body(...)):
    """凭据连通性自检：真发一句最短的话，回可读结论，不返回任何凭据内容。"""
    if not _console_allowed(request):
        return JSONResponse(status_code=401, content={"error": "控制台口令错误"})
    state = _get_state()
    model = str(payload.get("model") or "doubao-web")
    try:
        provider_key = resolve_provider_key(model, state["config"])
    except RoutingError as e:
        return {"ok": False, "model": model, "message": str(e)}

    provider = state["registry"].get(provider_key)
    gate = state["gate"]
    if not gate.acquire(timeout=5.0):
        return {"ok": False, "model": model, "message": "上游并发已满，稍后再试"}
    started = time.time()
    try:
        result = await run_in_threadpool(
            provider.chat,
            [{"role": "user", "content": "ping"}],
            model,
            stream=False,
            credential_mode="server",
            credential="",
        )
        text = ""
        if isinstance(result, dict):
            choices = result.get("choices") or [{}]
            text = (choices[0].get("message") or {}).get("content") or ""
        elapsed = round(time.time() - started, 2)
        if text.strip():
            return {"ok": True, "model": model, "latency": elapsed,
                    "message": f"通道正常，{elapsed}s 返回内容", "sample": text[:80]}
        return {"ok": False, "model": model, "latency": elapsed,
                "message": "上游返回成功但没有内容，可能被风控静默拦截"}
    except Exception as e:
        return {"ok": False, "model": model, "latency": round(time.time() - started, 2),
                "message": str(e)[:300]}
    finally:
        gate.release()


# ---------- 调试代理（控制台 Playground，走服务端凭据）----------
_END = object()


def _chunk_text(chunk: str) -> str:
    """从一条 SSE chunk 里取出增量文本，用于统计 token 与首字时间。"""
    if not chunk.startswith("data:"):
        return ""
    payload = chunk[5:].strip()
    if not payload or payload == "[DONE]":
        return ""
    try:
        obj = json.loads(payload)
    except json.JSONDecodeError:
        return ""
    choices = obj.get("choices") or []
    if not choices:
        return ""
    return (choices[0].get("delta") or {}).get("content") or ""


def _messages_text(messages: list[dict[str, Any]]) -> str:
    parts: list[str] = []
    for m in messages:
        content = m.get("content")
        if isinstance(content, str):
            parts.append(content)
        elif isinstance(content, list):
            parts.extend(
                str(it.get("text", "")) for it in content if isinstance(it, dict)
            )
    return "\n".join(p for p in parts if p)


def _next_chunk(iterator: Any) -> Any:
    """从同步迭代器取下一个元素，结束时返回 _END（避免 StopIteration 穿透线程池）。"""
    try:
        return next(iterator)
    except StopIteration:
        return _END


@app.post("/api/playground")
async def api_playground(request: Request):
    if not _console_allowed(request):
        return JSONResponse(status_code=401, content={"error": "控制台口令错误"})
    state = _get_state()

    # 控制台同样限流与并发保护，避免调试面板把上游打爆
    client_ip = request.client.host if request.client else "unknown"
    allowed, wait = state["limiter"].allow(f"{client_ip}:console")
    if not allowed:
        return JSONResponse(
            status_code=429,
            headers={"Retry-After": str(wait)},
            content=build_error(429, f"请求过于频繁，请 {wait} 秒后重试", "rate_limit_error"),
        )

    try:
        body = await request.json()
    except Exception:
        return JSONResponse(status_code=400, content=build_error(400, "请求体不是合法 JSON"))

    model = body.get("model") or "doubao-web"
    messages = body.get("messages") or [{"role": "user", "content": "你好"}]
    stream = bool(body.get("stream", True))
    temperature = body.get("temperature")

    try:
        provider_key = resolve_provider_key(model, state["config"])
    except RoutingError as e:
        return JSONResponse(status_code=400, content=build_error(400, str(e)))
    provider = state["registry"].get(provider_key)

    gate = state["gate"]
    if not gate.acquire(timeout=10.0):
        return JSONResponse(
            status_code=429,
            headers={"Retry-After": "5"},
            content=build_error(429, "上游并发已满，请稍后重试", "rate_limit_error"),
        )

    kwargs: dict[str, Any] = {
        "temperature": temperature,
        "credential_mode": "server",
        "credential": "",
    }
    try:
        # provider.chat 是同步阻塞调用，放进线程池，别卡住事件循环
        result = await run_in_threadpool(provider.chat, messages, model, stream=stream, **kwargs)
    except Exception as e:
        gate.release()
        log.error("playground 调用失败: %s", e)
        code = getattr(e, "status_code", 502)
        get_stats().record(False, str(e), model=model, stream=stream)
        return JSONResponse(status_code=code, content=build_error(code, str(e)))

    prompt_tokens = estimate_tokens(_messages_text(messages))
    started = time.time()

    if stream and (hasattr(result, "__next__") or hasattr(result, "__iter__")):
        stats = get_stats()

        async def gen():
            pieces: list[str] = []
            ttft: float | None = None
            failed = ""
            try:
                while True:
                    chunk = await run_in_threadpool(_next_chunk, result)
                    if chunk is _END:
                        break
                    text = _chunk_text(chunk)
                    if text:
                        if ttft is None:
                            ttft = time.time() - started
                        pieces.append(text)
                    yield chunk
            except Exception as e:
                failed = str(e)
                yield encode_sse(build_error(500, f"流式输出中断: {e}"))
            finally:
                answer = "".join(pieces)
                completion_tokens = estimate_tokens(answer)
                elapsed = time.time() - started
                stats.record(
                    not failed and bool(answer),
                    failed or ("" if answer else "上游未返回任何文本"),
                    model=model, latency=elapsed, ttft=ttft,
                    prompt_tokens=prompt_tokens, completion_tokens=completion_tokens,
                    stream=True,
                )
                # 末尾补一条 meta，供控制台显示用量与耗时（OpenAI 客户端会忽略未知字段）
                yield encode_sse({
                    "object": "irmapi.meta",
                    "usage": {
                        "prompt_tokens": prompt_tokens,
                        "completion_tokens": completion_tokens,
                        "total_tokens": prompt_tokens + completion_tokens,
                    },
                    "timing": {
                        "latency": round(elapsed, 3),
                        "ttft": round(ttft, 3) if ttft is not None else None,
                    },
                    "ok": not failed and bool(answer),
                })
                yield finish_stream_sse()
                gate.release()

        return StreamingResponse(gen(), media_type="text/event-stream")

    gate.release()
    if stream:
        return JSONResponse(status_code=500, content=build_error(500, "流式上游未返回流"))

    answer = ""
    if isinstance(result, dict):
        choices = result.get("choices") or [{}]
        answer = (choices[0].get("message") or {}).get("content") or ""
        completion_tokens = estimate_tokens(answer)
        result["usage"] = {
            "prompt_tokens": prompt_tokens,
            "completion_tokens": completion_tokens,
            "total_tokens": prompt_tokens + completion_tokens,
        }
        result["irmapi_timing"] = {"latency": round(time.time() - started, 3)}
    else:
        completion_tokens = 0
    get_stats().record(
        bool(answer), "" if answer else "上游未返回任何文本",
        model=model, latency=time.time() - started,
        prompt_tokens=prompt_tokens, completion_tokens=completion_tokens,
    )
    return JSONResponse(content=result)


# ---------- 凭据写入（控制台表单，避免在手机上编辑 .env）----------
@app.post("/api/env")
def api_set_env(request: Request, payload: dict[str, Any] = Body(...)):
    """把控制台表单里的凭据写进 .env 并热生效。只接受白名单内的键。"""
    if not _console_allowed(request):
        return JSONResponse(status_code=401, content={"error": "控制台口令错误"})

    key = str(payload.get("key") or "").strip()
    value = str(payload.get("value") or "").strip()
    if not key:
        return JSONResponse(status_code=400, content={"error": "缺少 key"})

    try:
        set_env_value(key, value)
        # 填了网页版 Cookie 就顺手打开反代开关，省得再去找 ALLOW_WEB_PROVIDERS
        if value and key.endswith("_COOKIE_1"):
            set_env_value("ALLOW_WEB_PROVIDERS", "1")
        _install_config(load_config())
    except ValueError as e:
        return JSONResponse(status_code=400, content={"error": str(e)})
    except Exception:
        log.exception("写入 .env 失败: %s", key)
        return JSONResponse(status_code=500, content={"error": "写入 .env 失败，请查看服务日志"})

    log.info("控制台更新配置项: %s", key)
    return {"ok": True, "key": key, "message": "已写入 .env 并热生效"}


# ---------- 重载配置（桌面版内置登录写入 .env 后免重启生效）----------
@app.post("/api/reload")
def api_reload(request: Request):
    if not _console_allowed(request):
        return JSONResponse(status_code=401, content={"error": "控制台口令错误"})
    try:
        _install_config(load_config())
        return {"ok": True, "message": "配置已重载"}
    except Exception as e:
        log.exception("配置重载失败")
        return JSONResponse(status_code=500, content={"error": f"配置重载失败: {e}"})


# ---------- OpenAI 兼容接口 ----------
@app.get("/v1/models")
def list_models():
    models = _get_state()["registry"].list_models()
    data = [
        {"id": m, "object": "model", "created": 0, "owned_by": "irmapi"}
        for m in models
    ]
    return {"object": "list", "data": data}


@app.post("/v1/chat/completions")
def chat_completions(req: ChatCompletionRequest, request: Request):
    state = _get_state()
    auth_header = request.headers.get("Authorization")

    # 1. 解析凭据
    try:
        auth = state["tokens"].resolve(auth_header)
    except _AuthError as e:
        get_stats().record(False, str(e))
        return JSONResponse(status_code=401, content=build_error(401, str(e), "invalid_request_error"))

    # 2. 限流：按调用方 IP + 凭据模式计数，单个客户端不能拖垮整个账号池
    client_ip = request.client.host if request.client else "unknown"
    allowed, wait = state["limiter"].allow(f"{client_ip}:{auth.mode}")
    if not allowed:
        get_stats().record(False, "触发限流")
        return JSONResponse(
            status_code=429,
            headers={"Retry-After": str(wait)},
            content=build_error(429, f"请求过于频繁，请 {wait} 秒后重试", "rate_limit_error"),
        )

    # 3. 路由 provider
    try:
        provider_key = resolve_provider_key(req.model, state["config"])
    except RoutingError as e:
        get_stats().record(False, str(e))
        return JSONResponse(status_code=400, content=build_error(400, str(e), "invalid_request_error"))

    provider = state["registry"].get(provider_key)

    # 4. 转成 provider 需要的消息字典
    messages = [m.model_dump(exclude_none=True) for m in req.messages]

    # 5. 并发闸门 + 调用上游（流式请求要占到流结束才释放）
    gate = state["gate"]
    if not gate.acquire(timeout=10.0):
        get_stats().record(False, "上游并发已满")
        return JSONResponse(
            status_code=429,
            headers={"Retry-After": "5"},
            content=build_error(429, "上游并发已满，请稍后重试", "rate_limit_error"),
        )

    kwargs = {
        "temperature": req.temperature,
        "top_p": req.top_p,
        "max_tokens": req.max_tokens,
        "max_completion_tokens": req.max_completion_tokens,
        "user": req.user,
        "credential_mode": auth.mode,
        "credential": auth.credential,
    }
    try:
        result = provider.chat(messages, req.model, stream=req.stream, **kwargs)
    except Exception as e:
        gate.release()
        log.exception("provider %s 调用失败", provider_key)
        code = getattr(e, "status_code", 502)
        get_stats().record(False, str(e))
        return JSONResponse(status_code=code, content=build_error(code, str(e)))

    # 6. 返回（同时记账：token 估算、总耗时、首字时间）
    prompt_tokens = estimate_tokens(_messages_text(messages))
    started = time.time()
    stats = get_stats()

    if req.stream:
        if hasattr(result, "__next__") or hasattr(result, "__iter__"):

            def gen():
                pieces: list[str] = []
                ttft: float | None = None
                failed = ""
                try:
                    for chunk in result:
                        text = _chunk_text(chunk)
                        if text:
                            if ttft is None:
                                ttft = time.time() - started
                            pieces.append(text)
                        yield chunk
                except Exception as e:
                    failed = str(e)
                    yield encode_sse(build_error(500, f"流式输出中断: {e}"))
                    yield finish_stream_sse()
                finally:
                    completion_tokens = estimate_tokens("".join(pieces))
                    stats.record(
                        not failed and bool(pieces),
                        failed or ("" if pieces else "上游未返回任何文本"),
                        model=req.model, latency=time.time() - started, ttft=ttft,
                        prompt_tokens=prompt_tokens, completion_tokens=completion_tokens,
                        stream=True,
                    )
                    gate.release()

            return StreamingResponse(gen(), media_type="text/event-stream")
        gate.release()
        return JSONResponse(status_code=500, content=build_error(500, "流式上游未返回流"))

    gate.release()
    answer = ""
    if isinstance(result, dict):
        choices = result.get("choices") or [{}]
        answer = (choices[0].get("message") or {}).get("content") or ""
        completion_tokens = estimate_tokens(answer)
        result.setdefault("usage", {
            "prompt_tokens": prompt_tokens,
            "completion_tokens": completion_tokens,
            "total_tokens": prompt_tokens + completion_tokens,
        })
    else:
        completion_tokens = 0
    stats.record(
        bool(answer), "" if answer else "上游未返回任何文本",
        model=req.model, latency=time.time() - started,
        prompt_tokens=prompt_tokens, completion_tokens=completion_tokens,
    )
    return JSONResponse(content=result)


def create_app(config: Config | None = None) -> FastAPI:
    """测试/可编程入口：传入自定义配置（会重建令牌池与限流器）。"""
    if config is not None:
        _install_config(config)
    return app


def main() -> None:
    import uvicorn

    cfg = _app_state["config"]
    # 安全检查：AUTHORIZATION 为空时拒绝启动（防止公开暴露网关）
    if not cfg.authorization:
        log.error("安全拦截：AUTHORIZATION 为空，拒绝启动")
        log.error("    请在 .env 中设置 AUTHORIZATION=your-secret-key")
        raise SystemExit(1)
    enabled = [
        name
        for name, flag in [
            ("豆包网页版(免Key)", cfg.doubao_web_enabled),
            ("豆包火山方舟(官方)", cfg.ark_enabled),
            ("通用OpenAI兼容上游", cfg.compat_enabled),
            ("DeepSeek网页版(免Key)", cfg.deepseek_enabled),
            ("通义千问(网页版/百炼)", cfg.qwen_enabled),
        ]
        if flag
    ]
    log.info("IRmAPI 启动，可用通道: %s", enabled or ["无（请先在 .env 配置凭据）"])
    log.info("控制台: http://%s:%s/console", cfg.host, cfg.port)
    log.info(
        "安全策略: 鉴权=仅授权码%s | 限流=%s | 上游并发=%s",
        " + 允许客户端直传凭据" if cfg.allow_client_credentials else "",
        f"{cfg.rate_limit_rpm}/分钟/客户端" if cfg.rate_limit_rpm > 0 else "关闭",
        cfg.max_concurrent if cfg.max_concurrent > 0 else "不限制",
    )
    uvicorn.run(app, host=cfg.host, port=cfg.port, log_level="info")


if __name__ == "__main__":
    main()
