from __future__ import annotations

import os
import stat
from dataclasses import dataclass
from pathlib import Path

from .errors import BridgeError


@dataclass(frozen=True)
class Config:
    backend_url: str
    token_path: Path
    listen_host: str = "127.0.0.1"
    listen_port: int = 8765
    timeout_seconds: float = 8.0

    @classmethod
    def from_env(cls) -> "Config":
        url = os.environ.get("NOMACOOK_BACKEND_URL", "").strip().rstrip("/")
        if not url:
            raise BridgeError("CONFIG_INVALID", "NOMACOOK_BACKEND_URL 未配置。", 500)
        if not (url.startswith("https://") or url.startswith("http://localhost") or url.startswith("http://127.0.0.1")):
            raise BridgeError("CONFIG_INVALID", "Backend URL 必须使用 HTTPS。", 500)
        try:
            port = int(os.environ.get("NOMACOOK_BRIDGE_PORT", "8765"))
            timeout = float(os.environ.get("NOMACOOK_BACKEND_TIMEOUT", "8"))
        except ValueError as exc:
            raise BridgeError("CONFIG_INVALID", "端口或超时配置无效。", 500) from exc
        if port < 1 or port > 65535 or timeout <= 0 or timeout > 60:
            raise BridgeError("CONFIG_INVALID", "端口或超时配置超出范围。", 500)
        return cls(
            backend_url=url,
            token_path=Path(os.environ.get("NOMACOOK_DEVICE_TOKEN_FILE", "/run/nomacook-cam-bridge/device_access_token")),
            listen_host=os.environ.get("NOMACOOK_BRIDGE_HOST", "127.0.0.1"),
            listen_port=port,
            timeout_seconds=timeout,
        )

    def read_token(self) -> str:
        try:
            st = self.token_path.stat()
        except OSError as exc:
            raise BridgeError("DEVICE_UNAUTHENTICATED", "设备令牌文件不可读。", 503) from exc
        if st.st_mode & (stat.S_IRWXG | stat.S_IRWXO):
            raise BridgeError("DEVICE_UNAUTHENTICATED", "设备令牌文件权限不安全。", 503)
        try:
            parent_mode = self.token_path.parent.stat().st_mode
        except OSError as exc:
            raise BridgeError("DEVICE_UNAUTHENTICATED", "设备令牌目录不可读。", 503) from exc
        if parent_mode & (stat.S_IRWXG | stat.S_IRWXO):
            raise BridgeError("DEVICE_UNAUTHENTICATED", "设备令牌目录权限不安全。", 503)
        token = self.token_path.read_text(encoding="utf-8").strip()
        if not token or len(token) > 4096 or any(ch.isspace() for ch in token):
            raise BridgeError("DEVICE_UNAUTHENTICATED", "设备令牌无效。", 503)
        return token
