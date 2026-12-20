from __future__ import annotations

import os
import stat
from dataclasses import dataclass
from pathlib import Path
from urllib.parse import urlsplit

from .errors import BridgeError


DEFAULT_TOKEN_PATH = "/var/lib/nomacook-cam-bridge/device_access_token"


@dataclass(frozen=True)
class Config:
    backend_url: str
    token_path: Path
    listen_host: str = "127.0.0.1"
    listen_port: int = 8765
    timeout_seconds: float = 8.0
    context_timeout_seconds: float = 12.0
    max_result_chars: int = 3800

    @classmethod
    def from_env(cls) -> "Config":
        url = os.environ.get("NOMACOOK_BACKEND_URL", "").strip().rstrip("/")
        if not url:
            raise BridgeError("CONFIG_INVALID", "NOMACOOK_BACKEND_URL 未配置。", 500)
        parsed = urlsplit(url)
        if parsed.scheme not in {"https", "http"} or not parsed.hostname or parsed.username or parsed.password or parsed.query or parsed.fragment:
            raise BridgeError("CONFIG_INVALID", "Backend URL 格式无效。", 500)
        host = parsed.hostname.lower().rstrip(".")
        if parsed.scheme == "http" and host not in {"localhost", "127.0.0.1"}:
            raise BridgeError("CONFIG_INVALID", "Backend URL 必须使用 HTTPS。", 500)
        listen_host = os.environ.get("NOMACOOK_BRIDGE_HOST", "127.0.0.1").strip()
        if listen_host not in {"127.0.0.1", "localhost", "::1"}:
            raise BridgeError("CONFIG_INVALID", "Bridge 只允许监听回环地址。", 500)
        try:
            port = int(os.environ.get("NOMACOOK_BRIDGE_PORT", "8765"))
            timeout = float(os.environ.get("NOMACOOK_BACKEND_TIMEOUT", "8"))
            context_timeout = float(os.environ.get("NOMACOOK_CONTEXT_TIMEOUT", "12"))
        except ValueError as exc:
            raise BridgeError("CONFIG_INVALID", "端口或超时配置无效。", 500) from exc
        if port < 1 or port > 65535 or timeout <= 0 or timeout > 60 or context_timeout <= 0 or context_timeout > 14.5:
            raise BridgeError("CONFIG_INVALID", "端口或超时配置超出范围。", 500)
        return cls(
            backend_url=url,
            token_path=Path(os.environ.get("NOMACOOK_DEVICE_TOKEN_FILE", DEFAULT_TOKEN_PATH)),
            listen_host=listen_host,
            listen_port=port,
            timeout_seconds=timeout,
            context_timeout_seconds=context_timeout,
        )

    def read_token(self) -> str:
        try:
            st = self.token_path.stat()
            parent_mode = self.token_path.parent.stat().st_mode
        except OSError as exc:
            raise BridgeError("DEVICE_UNAUTHENTICATED", "设备令牌文件不可读。", 503) from exc
        if st.st_mode & (stat.S_IRWXG | stat.S_IRWXO) or parent_mode & (stat.S_IRWXG | stat.S_IRWXO):
            raise BridgeError("DEVICE_UNAUTHENTICATED", "设备令牌路径权限不安全。", 503)
        token = self.token_path.read_text(encoding="utf-8").strip()
        if not token or len(token) > 4096 or any(ch.isspace() for ch in token):
            raise BridgeError("DEVICE_UNAUTHENTICATED", "设备令牌无效。", 503)
        return token
