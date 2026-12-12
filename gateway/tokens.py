"""令牌池：校验 Authorization，支持服务端授权码与（可选的）客户端直传凭据两种模式。"""
from __future__ import annotations

import hmac
import random

from gateway.config import Config


class AuthInfo:
    """解析结果。

    mode="server"：客户端命中了服务端授权码 -> 由 provider 使用服务端凭据池；
    mode="client"：客户端把凭据直接传给我们 -> provider 应直接使用 credential。
                  仅在 ALLOW_CLIENT_CREDENTIALS=1 时可能出现。
    """

    def __init__(self, mode: str, credential: str):
        self.mode = mode
        self.credential = credential

    def __repr__(self) -> str:  # 避免打印真实凭据
        return f"AuthInfo(mode={self.mode!r})"


class TokenPool:
    """校验 Authorization 请求头。

      1. 命中服务端 AUTHORIZATION 授权码 -> 服务端凭据池（DOUBAO_COOKIE / ARK_KEY 等）。
      2. 未命中且 ALLOW_CLIENT_CREDENTIALS=1 -> 把 Bearer 值当作凭据本身
         （逗号分隔多账号随机轮询）。
      3. 其余情况一律 401，网关默认不对外提供匿名转发。
    """

    def __init__(self, config: Config):
        self.config = config

    def resolve(self, authorization_header: str | None) -> AuthInfo:
        if not authorization_header:
            raise _AuthError("未提供 Authorization 请求头")

        token = authorization_header.strip()
        if token.lower().startswith("bearer "):
            token = token[7:].strip()
        if not token:
            raise _AuthError("Authorization 为空")

        # 模式 1：命中服务端授权码 -> 使用服务端账号池
        if self._matches_server_token(token):
            return AuthInfo("server", token)

        # 模式 2：客户端直传凭据（默认关闭，需 ALLOW_CLIENT_CREDENTIALS=1）
        if not self.config.allow_client_credentials:
            raise _AuthError("API Key 无效")

        candidates = [t.strip() for t in token.split(",") if t.strip()]
        if candidates:
            return AuthInfo("client", random.choice(candidates))

        raise _AuthError("Authorization 为空")

    def _matches_server_token(self, token: str) -> bool:
        """常量时间比对全部授权码，避免按响应时间猜 Key。"""
        matched = False
        for known in self.config.authorization or []:
            # 不提前 return，逐个都比完
            if hmac.compare_digest(token, known):
                matched = True
        return matched


class _AuthError(Exception):
    pass
