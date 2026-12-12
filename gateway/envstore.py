"""读写 .env：只允许改动白名单内的键，写入时保持 0600 权限、原子替换。"""
from __future__ import annotations

import os
import tempfile
from pathlib import Path

# 允许通过控制台修改的键（其余一律拒绝，避免被改成任意路径/命令）
ALLOWED_KEYS: set[str] = {
    "AUTHORIZATION",
    "ALLOW_WEB_PROVIDERS",
    "ALLOW_CLIENT_CREDENTIALS",
    "RATE_LIMIT_RPM",
    "MAX_CONCURRENT",
    "DOUBAO_COOKIE_1",
    "DOUBAO_COOKIE_2",
    "DOUBAO_COOKIE_3",
    "DOUBAO_SESSIONIDS",
    "DOUBAO_MS_TOKEN",
    "DOUBAO_A_BOGUS",
    "DEEPSEEK_COOKIE_1",
    "DEEPSEEK_COOKIE_2",
    "DEEPSEEK_TOKEN",
    "DEEPSEEK_API_KEY",
    "QWEN_COOKIE_1",
    "QWEN_COOKIE_2",
    "QWEN_API_KEY",
    "ARK_API_KEY",
    "ARK_MODEL",
    "COMPAT_BASE_URL",
    "COMPAT_API_KEY",
    "COMPAT_MODEL",
}


def env_path() -> Path:
    """当前生效的 .env 路径（Android 上由 IRMAPI_ENV_FILE 指向可写目录）。"""
    custom = os.environ.get("IRMAPI_ENV_FILE")
    if custom:
        return Path(custom)
    return Path(__file__).resolve().parent.parent / ".env"


def _quote_if_needed(value: str) -> str:
    # Cookie 里带空格和分号，必须加引号，否则 dotenv 解析会截断
    if any(ch in value for ch in (' ', ';', '#', '"')):
        return '"' + value.replace('"', '\\"') + '"'
    return value


def set_env_value(key: str, value: str) -> None:
    """把 key=value 写进 .env（存在则替换该行，不存在则追加）。"""
    if key not in ALLOWED_KEYS:
        raise ValueError(f"不允许修改的配置项: {key}")

    path = env_path()
    line = f"{key}={_quote_if_needed(value)}"

    if path.exists():
        old = path.read_text(encoding="utf-8").splitlines()
    else:
        old = []

    out: list[str] = []
    replaced = False
    for raw in old:
        stripped = raw.lstrip()
        if stripped.startswith(f"{key}=") or stripped.startswith(f"# {key}="):
            if not replaced:
                out.append(line)
                replaced = True
            continue
        out.append(raw)
    if not replaced:
        out.append(line)

    path.parent.mkdir(parents=True, exist_ok=True)
    fd, tmp = tempfile.mkstemp(dir=str(path.parent), prefix=".env.", suffix=".tmp")
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as fh:
            fh.write("\n".join(out).rstrip("\n") + "\n")
        os.chmod(tmp, 0o600)
        os.replace(tmp, path)
    except Exception:
        if os.path.exists(tmp):
            os.unlink(tmp)
        raise
