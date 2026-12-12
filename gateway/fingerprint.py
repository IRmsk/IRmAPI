"""稳定设备指纹：同一台机器长期复用同一组 device_id / web_id / fp。

为什么需要：真实浏览器里这几个值几个月都不变。如果每次进程重启都随机生成，
上游看到的就是「同一个账号不停换新设备」，这是很典型的风控信号，
容易触发 710022002（当前服务访问频繁）。

指纹落在 .env 同目录的 .irmapi_device.json（0600），不含任何账号凭据。
环境变量里显式配置的值优先级最高，方便直接填浏览器里抓到的真实值。
"""
from __future__ import annotations

import json
import logging
import os
import random
import string
import tempfile
import time
from pathlib import Path

log = logging.getLogger("irmapi.fingerprint")

FILENAME = ".irmapi_device.json"


def _rand_digits(n: int) -> str:
    return "".join(random.choices(string.digits, k=n))


def _rand_fp(n: int = 20) -> str:
    return "".join(random.choices(string.ascii_letters + string.digits + "-_", k=n))


def fingerprint_path() -> Path:
    """指纹文件路径：跟着 .env 走，Android 上由 IRMAPI_ENV_FILE 指到可写目录。"""
    custom = os.environ.get("IRMAPI_ENV_FILE")
    base = Path(custom).parent if custom else Path(__file__).resolve().parent.parent
    return base / FILENAME


def load_fingerprint() -> dict[str, str]:
    """读出已保存的指纹；没有就生成一份并落盘。失败时退回内存态，不影响启动。"""
    path = fingerprint_path()
    try:
        if path.exists():
            data = json.loads(path.read_text(encoding="utf-8"))
            if data.get("device_id") and data.get("web_id") and data.get("fp"):
                return {
                    "device_id": str(data["device_id"]),
                    "web_id": str(data["web_id"]),
                    "fp": str(data["fp"]),
                }
    except (OSError, json.JSONDecodeError, TypeError):
        log.debug("读取设备指纹失败，将重新生成", exc_info=True)

    fresh = {
        "device_id": _rand_digits(19),
        "web_id": _rand_digits(19),
        "fp": _rand_fp(),
        "created_at": int(time.time()),
    }
    try:
        path.parent.mkdir(parents=True, exist_ok=True)
        fd, tmp = tempfile.mkstemp(dir=str(path.parent), prefix=".fp-", suffix=".tmp")
        with os.fdopen(fd, "w", encoding="utf-8") as f:
            json.dump(fresh, f)
        os.chmod(tmp, 0o600)
        os.replace(tmp, path)
    except OSError:
        log.debug("保存设备指纹失败，本次使用内存态指纹", exc_info=True)
    return {k: fresh[k] for k in ("device_id", "web_id", "fp")}