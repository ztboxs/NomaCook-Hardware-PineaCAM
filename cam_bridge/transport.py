from __future__ import annotations

import http.client
import json
import re
import time
from typing import Any
from urllib.parse import urlsplit

from .errors import BridgeError

MAX_RESPONSE_BYTES = 256 * 1024


class NotSent(OSError):
    """连接没有建立，请求没有发出。"""


def remaining(deadline: float) -> float:
    value = deadline - time.monotonic()
    if value <= 0:
        raise BridgeError("MEDIA_UNAVAILABLE", "请求 Backend 超时。", 504, True)
    return value


def send(
    backend_url: str,
    method: str,
    path: str,
    headers: dict[str, str],
    data: bytes | None,
    deadline: float,
) -> tuple[int, bytes]:
    """http.client 不读取环境代理，也不跟随跳转，凭证只会发给配置的 Backend。"""
    origin = urlsplit(backend_url)
    connection_type = (
        http.client.HTTPSConnection if origin.scheme == "https" else http.client.HTTPConnection
    )
    connection = connection_type(origin.hostname or "", origin.port, timeout=remaining(deadline))
    try:
        try:
            connection.connect()
            sock = connection.sock
            sock.settimeout(remaining(deadline))
        except OSError as exc:
            raise NotSent("connect failed") from exc
        connection.request(method, path, body=data, headers=headers)
        with connection.getresponse() as response:
            return response.status, _read_body(response, sock, deadline)
    finally:
        connection.close()


def _read_body(response: http.client.HTTPResponse, sock: Any, deadline: float) -> bytes:
    chunks = bytearray()
    # 较新的 Python 读完正文会立刻关闭 socket，之后不能再设超时。
    while not response.isclosed():
        left = deadline - time.monotonic()
        if left <= 0:
            raise TimeoutError("deadline exceeded")
        sock.settimeout(left)
        chunk = response.read1(65536)
        if not chunk:
            break
        chunks += chunk
        if len(chunks) > MAX_RESPONSE_BYTES:
            raise http.client.HTTPException("response too large")
    return bytes(chunks)


def decode(raw: bytes) -> dict[str, Any] | None:
    try:
        value = json.loads(raw.decode("utf-8"))
    except ValueError:
        return None
    return value if isinstance(value, dict) else None


def call(
    backend_url: str,
    method: str,
    path: str,
    body: dict[str, Any] | None = None,
    *,
    authorization: str = "",
    timeout: float = 10.0,
    explain: dict[str, str] | None = None,
    empty_ok: bool = False,
) -> dict[str, Any] | None:
    """登记、绑定、在线上报和手机预览用的单次请求。

    empty_ok：204（没有内容）算成功，返回 None，和空对象分得开。错误信息只用固定文字和错误码，不带 Backend 返回的内容，可以直接显示或写入日志。
    """
    headers = {"Accept": "application/json"}
    if authorization:
        headers["Authorization"] = authorization
    data = None
    if body is not None:
        data = json.dumps(body, ensure_ascii=False, separators=(",", ":")).encode("utf-8")
        headers["Content-Type"] = "application/json"
    try:
        status, raw = send(
            backend_url, method, path, headers, data, time.monotonic() + timeout
        )
    except NotSent as exc:
        raise BridgeError("NETWORK_UNAVAILABLE", "无法连接 Backend。", 504, True) from exc
    except (OSError, http.client.HTTPException) as exc:
        raise BridgeError("NO_RESPONSE", "没有收到 Backend 的完整响应。", 504, True) from exc
    payload = decode(raw) or {}
    result, error = payload.get("data"), payload.get("error")
    if status == 204 and empty_ok:
        return None
    if 200 <= status < 300:
        if isinstance(result, dict):
            return result
        raise BridgeError("RESPONSE_INVALID", "Backend 的响应无法识别。", 502, True)
    code = error.get("code") if isinstance(error, dict) else None
    if not isinstance(code, str) or not re.fullmatch(r"[A-Z][A-Z0-9_]{0,63}", code):
        code = f"HTTP_{status}"
    raise BridgeError(code, (explain or {}).get(code, "Backend 拒绝了请求。"), status)
