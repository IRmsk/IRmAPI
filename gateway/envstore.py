"""读写 .env：只允许改动白名单内的键，写入时保持 0600 权限、原子替换。"""
from __future__ import annotations

import json
import os
import re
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
    "DOUBAO_DEVICE_ID",
    "DOUBAO_WEB_ID",
    "DOUBAO_FP",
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


def normalize_cookie(raw: str) -> str:
    """把各种导出格式的 Cookie 统一成 "k=v; k=v" 请求头格式。

    支持三种：
      1. Header String（本来就是 k=v; k=v）—— 原样返回
      2. Netscape cookie 文件（Tab 分隔，Cookie-Editor 的 Netscape 导出）
      3. JSON 数组（Cookie-Editor 的 JSON 导出，[{name, value}, ...]）
    """
    text = (raw or "").strip()
    if not text:
        return ""

    # 去掉粘贴时可能带上的引号
    if len(text) >= 2 and text[0] == text[-1] and text[0] in ("\"", "'"):
        text = text[1:-1].strip()

    # 格式 3：JSON 数组
    if text.startswith("["):
        try:
            items = json.loads(text)
            pairs = [
                f"{it['name']}={it['value']}"
                for it in items
                if isinstance(it, dict) and it.get("name") and it.get("value") is not None
            ]
            if pairs:
                return "; ".join(pairs)
        except (json.JSONDecodeError, TypeError):
            pass

    # 格式 2：Netscape（特征：Tab 分隔，或带 # Netscape 头）
    if "\t" in text or text.lstrip().startswith("# Netscape"):
        pairs: list[str] = []
        for line in text.splitlines():
            line = line.strip()
            if not line:
                continue
            if line.startswith("#HttpOnly_"):
                line = line[len("#HttpOnly_"):]
            elif line.startswith("#"):
                continue
            fields = line.split("\t")
            if len(fields) >= 7 and fields[5]:
                pairs.append(f"{fields[5]}={fields[6]}")
        if pairs:
            return "; ".join(pairs)

    # 格式 1：原样
    return text


def set_env_value(key: str, value: str) -> None:
    """把 key=value 写进 .env（存在则替换该行，不存在则追加）。"""
    if key not in ALLOWED_KEYS:
        raise ValueError(f"不允许修改的配置项: {key}")
    if "COOKIE" in key:
        value = normalize_cookie(value)
    # 兜底：任何换行都会把 .env 写坏（dotenv 无法解析），压成单行空格
    value = " ".join(value.splitlines()).strip()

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


def sanitize_env_file(path: str | Path) -> int:
    """删掉 .env 里 dotenv 无法解析的残行（历史粘贴 Netscape 留下的碎片）。

    只保留空行、# 注释、以及 KEY=VALUE 形态的行。返回删掉的条数。
    """
    p = Path(path)
    if not p.exists():
        return 0
    try:
        original = p.read_text(encoding="utf-8").splitlines()
    except OSError:
        return 0

    kept: list[str] = []
    for line in original:
        stripped = line.strip()
        if stripped.startswith("#HttpOnly_"):
            continue          # Netscape 导出的残留，不是注释也不是配置
        if not stripped or stripped.startswith("#"):
            kept.append(line)
        elif re.match(r"^[A-Za-z_][A-Za-z0-9_]*=", line):
            kept.append(line)

    dropped = len(original) - len(kept)
    if dropped:
        try:
            p.write_text("\n".join(kept).rstrip() + "\n", encoding="utf-8")
            p.chmod(0o600)
        except OSError:
            return 0
    return dropped
