from __future__ import annotations

import json
import os
import re
import shlex
import stat
from dataclasses import dataclass
from pathlib import Path
from typing import Any
from urllib.parse import urlsplit

from .errors import BridgeError


DEFAULT_TOKEN_PATH = "/var/lib/nomacook-cam-bridge/device_access_token"
MAX_TOOL_TIMEOUT = 12.0
DEVICE_ID = re.compile(r"nmc-[0-9a-f]{12}")


def backend_origin(value: str) -> str:
    """只接受 HTTPS 或回环地址的 origin，固定路径由 Bridge 拼接。"""
    url = value.strip().rstrip("/")
    try:
        parsed = urlsplit(url)
        valid_port = parsed.port != 0 and not parsed.netloc.endswith(":")
    except ValueError as exc:
        raise BridgeError("CONFIG_INVALID", "Backend URL 格式无效。", 500) from exc
    if (
        parsed.scheme not in {"https", "http"}
        or not parsed.hostname
        or not valid_port
        or url != f"{parsed.scheme}://{parsed.netloc}"
        or "@" in parsed.netloc
    ):
        raise BridgeError("CONFIG_INVALID", "Backend URL 只能是协议、主机和端口。", 500)
    host = parsed.hostname.lower().rstrip(".")
    if parsed.scheme == "http" and host not in {"localhost", "127.0.0.1"}:
        raise BridgeError("CONFIG_INVALID", "Backend URL 必须使用 HTTPS。", 500)
    return url


def valid_token(value: Any) -> bool:
    return isinstance(value, str) and 0 < len(value) <= 4096 and not re.search(r"\s", value)


def check_private_directory(path: Path) -> None:
    if path.stat().st_mode & (stat.S_IRWXG | stat.S_IRWXO):
        raise BridgeError("DEVICE_UNAUTHENTICATED", "登记目录的权限必须是 0700。", 503)


@dataclass(frozen=True)
class Config:
    backend_url: str
    token_path: Path
    listen_host: str = "127.0.0.1"
    listen_port: int = 8765
    timeout_seconds: float = 10.0  # 每个工具的总时限，必须小于 Harness 的 15 秒
    max_result_chars: int = 3800
    harness_check: tuple[str, ...] = ()

    @classmethod
    def from_env(cls) -> "Config":
        url = os.environ.get("NOMACOOK_BACKEND_URL", "")
        if not url.strip():
            raise BridgeError("CONFIG_INVALID", "NOMACOOK_BACKEND_URL 未配置。", 500)
        url = backend_origin(url)
        listen_host = os.environ.get("NOMACOOK_BRIDGE_HOST", "127.0.0.1").strip()
        if listen_host not in {"127.0.0.1", "localhost", "::1"}:
            raise BridgeError("CONFIG_INVALID", "Bridge 只允许监听回环地址。", 500)
        try:
            port = int(os.environ.get("NOMACOOK_BRIDGE_PORT", "8765"))
            timeout = float(os.environ.get("NOMACOOK_TOOL_TIMEOUT", "10"))
        except ValueError as exc:
            raise BridgeError("CONFIG_INVALID", "端口或超时配置无效。", 500) from exc
        if not 1 <= port <= 65535 or not 0 < timeout <= MAX_TOOL_TIMEOUT:
            raise BridgeError("CONFIG_INVALID", "端口或超时配置超出范围。", 500)
        try:
            harness_check = tuple(shlex.split(os.environ.get("NOMACOOK_HARNESS_CHECK", "")))
        except ValueError as exc:
            raise BridgeError("CONFIG_INVALID", "NOMACOOK_HARNESS_CHECK 的引号不成对。", 500) from exc
        return cls(
            backend_url=url,
            token_path=Path(os.environ.get("NOMACOOK_DEVICE_TOKEN_FILE", DEFAULT_TOKEN_PATH)),
            listen_host=listen_host,
            listen_port=port,
            timeout_seconds=timeout,
            harness_check=harness_check,
        )

    @property
    def identity_path(self) -> Path:
        """设备 ID 和登记密钥，和令牌放在同一个私有目录。"""
        return self.token_path.with_name("device_identity.json")

    def identity_exists(self) -> bool:
        try:
            self.identity_path.lstat()
        except FileNotFoundError:
            return False
        return True

    def read_identity(self) -> tuple[str, str]:
        try:
            value = json.loads(self._read_private(self.identity_path, "设备登记"))
        except ValueError:
            value = None
        value = value if isinstance(value, dict) else {}
        device_id, secret = value.get("device_id"), value.get("bootstrap_secret")
        if (
            not isinstance(device_id, str)
            or not DEVICE_ID.fullmatch(device_id)
            or not valid_token(secret)
            or len(secret) < 16
        ):
            raise BridgeError("DEVICE_UNAUTHENTICATED", "设备登记文件已损坏，不会自动覆盖。", 503)
        return device_id, secret

    def read_token(self) -> str:
        token = self._read_private(self.token_path, "设备令牌").strip()
        if not valid_token(token):
            raise BridgeError("DEVICE_UNAUTHENTICATED", "设备令牌无效。", 503)
        return token

    @staticmethod
    def _read_private(path: Path, label: str) -> str:
        try:
            mode = path.lstat().st_mode
            parent_mode = path.parent.stat().st_mode
            if not stat.S_ISREG(mode):
                raise BridgeError("DEVICE_UNAUTHENTICATED", f"{label}必须是普通文件。", 503)
            if (mode | parent_mode) & (stat.S_IRWXG | stat.S_IRWXO):
                raise BridgeError("DEVICE_UNAUTHENTICATED", f"{label}路径权限不安全。", 503)
            return path.read_text(encoding="utf-8")
        except FileNotFoundError as exc:
            message = f"没有找到{label}，请先运行 nomacook-cam-bridge register。"
            raise BridgeError("DEVICE_UNAUTHENTICATED", message, 503) from exc
        except (OSError, UnicodeDecodeError) as exc:
            raise BridgeError("DEVICE_UNAUTHENTICATED", f"{label}文件不可读。", 503) from exc
