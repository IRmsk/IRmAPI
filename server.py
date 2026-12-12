"""IRmAPI：多通道 OpenAI 兼容大模型网关。

内置豆包（网页版 / 火山方舟），并支持 DeepSeek、通义千问与任意 OpenAI 兼容上游。

入口文件：python app.py
控制台：http://<host>:<port>/console
"""
from __future__ import annotations

import logging
import sys
from pathlib import Path
from typing import Any

from fastapi import Body, FastAPI, Request
from fastapi.responses import FileResponse, JSONResponse, StreamingResponse
from starlette.concurrency import run_in_threadpool

from gateway.config import Config, load_config
from gateway.envstore import set_env_value
from gateway.limiter import ConcurrencyLimiter, RateLimiter
from gateway.models import ChatCompletionRequest
from gateway.response import build_error, encode_sse, finish_stream_sse
from gateway.routing import RoutingError, resolve_provider_key
from gateway.stats import get_stats
from gateway.tokens import TokenPool, _AuthError
from providers.registry import ProviderRegistry

logging.basicConfig(level=logging.INFO, format="%(asctime)s [%(levelname)s] %(message)s")
log = logging.getLogger("irmapi")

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


@app.get("/console")
def console():
    if CONSOLE_HTML.exists():
        return FileResponse(CONSOLE_HTML)
    return JSONResponse(content={"error": "console/index.html 缺失"}, status_code=500)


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
    return {
        "app": {"name": "IRmAPI", "version": "1.3.0", "host": cfg.host, "port": cfg.port},
        "channels": channels,
        "models": models,
        "stats": get_stats().snapshot(),
        "console_key_set": bool(cfg.console_key),
    }


# ---------- 调试代理（控制台 Playground，走服务端凭据）----------
_END = object()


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
        log.exception("playground provider 调用失败")
        code = getattr(e, "status_code", 502)
        return JSONResponse(status_code=code, content=build_error(code, str(e)))

    if stream and (hasattr(result, "__next__") or hasattr(result, "__iter__")):
        stats = get_stats()

        async def gen():
            try:
                while True:
                    chunk = await run_in_threadpool(_next_chunk, result)
                    if chunk is _END:
                        break
                    yield chunk
                stats.record(True)
            except Exception as e:
                stats.record(False, str(e))
                yield encode_sse(build_error(500, f"流式输出中断: {e}"))
                yield finish_stream_sse()
            finally:
                gate.release()

        return StreamingResponse(gen(), media_type="text/event-stream")
    gate.release()
    if stream:
        return JSONResponse(status_code=500, content=build_error(500, "流式上游未返回流"))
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

    # 6. 返回
    if req.stream:
        if hasattr(result, "__next__") or hasattr(result, "__iter__"):
            stats = get_stats()

            def gen():
                try:
                    for chunk in result:
                        yield chunk
                    stats.record(True)
                except Exception as e:
                    stats.record(False, str(e))
                    yield encode_sse(build_error(500, f"流式输出中断: {e}"))
                    yield finish_stream_sse()
                finally:
                    gate.release()

            return StreamingResponse(gen(), media_type="text/event-stream")
        gate.release()
        return JSONResponse(status_code=500, content=build_error(500, "流式上游未返回流"))

    gate.release()
    get_stats().record(True)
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
