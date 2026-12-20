from __future__ import annotations

import contextlib
import fcntl
import json
import os
import secrets
import tempfile
from collections.abc import Iterator
from datetime import datetime
from pathlib import Path
from typing import Any

from . import __version__
from .config import Config, check_private_directory, valid_token
from .errors import BridgeError
from .transport import call

CAPABILITIES = ("camera", "microphone", "speaker", "cam_harness")


def write_private(path: Path, text: str) -> None:
    """先写同目录的临时文件再替换。中途失败时原文件不变。mkstemp 创建的文件权限是 0600。"""
    fd, temporary = tempfile.mkstemp(prefix=".new-", dir=path.parent)
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as stream:
            stream.write(text)
            stream.flush()
            os.fsync(stream.fileno())
        os.replace(temporary, path)
    except BaseException:
        with contextlib.suppress(OSError):
            os.unlink(temporary)
        raise
    directory = os.open(path.parent, os.O_RDONLY)
    try:
        os.fsync(directory)
    finally:
        os.close(directory)


@contextlib.contextmanager
def _exclusive(directory: Path) -> Iterator[None]:
    fd = os.open(directory, os.O_RDONLY)
    try:
        try:
            fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError as exc:
            raise BridgeError("REGISTER_BUSY", "另一个登记正在进行。", 409, True) from exc
        yield
    finally:
        os.close(fd)


def register(config: Config) -> dict[str, Any]:
    """取得并保存设备令牌。重复执行时沿用原来的设备 ID 和登记密钥。"""
    directory = config.token_path.parent
    directory.mkdir(mode=0o700, exist_ok=True)
    check_private_directory(directory)
    with _exclusive(directory):
        # Backend 一收到登记请求就作废旧令牌，所以先确认目录能写，并先保存 ID 和密钥。
        with tempfile.TemporaryFile(dir=directory) as probe:
            probe.write(bytes(8192))
            probe.flush()
        if config.identity_exists():
            device_id, secret = config.read_identity()
        else:
            device_id, secret = f"nmc-{secrets.token_hex(6)}", secrets.token_urlsafe(32)
            saved = {"device_id": device_id, "bootstrap_secret": secret}
            write_private(config.identity_path, json.dumps(saved) + "\n")
        result = call(
            config.backend_url,
            "POST",
            "/api/hardware/v1/device-activations",
            {
                "device_id": device_id,
                "firmware_version": __version__,
                "capabilities": list(CAPABILITIES),
            },
            authorization=f"DeviceBootstrap {secret}",
            timeout=config.timeout_seconds,
            explain={
                "DEVICE_UNAUTHENTICATED": "Backend 记录的登记密钥和本机不同，需要管理员重置后再登记。"
            },
        )
        token = result.get("device_access_token")
        if result.get("device_id") != device_id or not valid_token(token):
            raise BridgeError("RESPONSE_INVALID", "Backend 的登记结果无法识别。", 502, True)
        write_private(config.token_path, token)
    return result


def create_claim(config: Config) -> tuple[str, str, datetime]:
    device_id, _ = config.read_identity()
    result = call(
        config.backend_url,
        "POST",
        f"/api/hardware/v1/devices/{device_id}/claim-sessions",
        authorization=f"Bearer {config.read_token()}",
        timeout=config.timeout_seconds,
        explain={
            "DEVICE_ALREADY_BOUND": "设备已经绑定，不需要绑定码。",
            "DEVICE_UNAUTHENTICATED": "设备令牌无效，请先重新运行 register。",
        },
    )
    token = result.get("claim_token")
    try:
        # Python 3.10 的 fromisoformat 不认识结尾的 Z。
        expires_at = datetime.fromisoformat(str(result.get("expires_at")).replace("Z", "+00:00"))
    except ValueError:
        expires_at = None
    if (
        result.get("device_id") != device_id
        or not valid_token(token)
        or expires_at is None
        or expires_at.tzinfo is None
    ):
        raise BridgeError("RESPONSE_INVALID", "Backend 返回的绑定码无法识别。", 502, True)
    return device_id, token, expires_at
