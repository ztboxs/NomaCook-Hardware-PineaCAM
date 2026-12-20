from __future__ import annotations

import argparse
import json
import logging
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from typing import Any
from urllib.parse import urlsplit

from .backend import BackendClient
from .config import Config
from .errors import BridgeError
from .schema import TOOL_SCHEMAS, validate_tool_input

LOG = logging.getLogger("nomacook.cam_bridge")


class BridgeService:
    def __init__(self, client: BackendClient) -> None:
        self.client = client

    def call(self, tool: str, values: dict[str, Any]) -> dict[str, Any]:
        errors = validate_tool_input(tool, values)
        if errors:
            raise BridgeError("CONTRACT_INVALID", "参数无效：" + "、".join(errors[:3]), 400)
        if tool == "get_cooking_context":
            return self.client.context()
        return self.client.action(tool, values)


class RequestHandler(BaseHTTPRequestHandler):
    server_version = "NomaCookCAMBridge/0.2"
    protocol_version = "HTTP/1.1"

    @property
    def service(self) -> BridgeService:
        return self.server.service  # type: ignore[attr-defined]

    def log_message(self, fmt: str, *args: object) -> None:
        LOG.info("http %s", fmt % args)

    def _write(self, status: int, payload: dict[str, Any]) -> None:
        raw = json.dumps(payload, ensure_ascii=False, separators=(",", ":")).encode("utf-8")
        self.send_response(status)
        self.send_header("Content-Type", "application/json; charset=utf-8")
        self.send_header("Cache-Control", "no-store")
        self.send_header("Content-Length", str(len(raw)))
        if self.close_connection:
            self.send_header("Connection", "close")
        self.end_headers()
        self.wfile.write(raw)

    def _drain_and_close(self) -> None:
        try:
            length = int(self.headers.get("Content-Length", "0"))
            if 0 <= length <= 65536:
                self.rfile.read(length)
        except (TypeError, ValueError):
            pass
        self.close_connection = True

    def do_GET(self) -> None:  # noqa: N802
        if urlsplit(self.path).path == "/health":
            self._write(200, {"ok": True, "service": "nomacook-cam-bridge"})
            return
        self._write(404, {"ok": False, "error_code": "RESOURCE_NOT_FOUND", "speech": "没有找到这个工具。"})

    def do_POST(self) -> None:  # noqa: N802
        path = urlsplit(self.path).path
        if not path.startswith("/tools/"):
            self._drain_and_close()
            self._write(404, {"ok": False, "error_code": "RESOURCE_NOT_FOUND", "speech": "没有找到这个工具。"})
            return
        tool = path.removeprefix("/tools/")
        if tool not in TOOL_SCHEMAS:
            self._drain_and_close()
            self._write(404, {"ok": False, "error_code": "RESOURCE_NOT_FOUND", "speech": "没有找到这个工具。"})
            return
        values: dict[str, Any] = {}
        try:
            length = int(self.headers.get("Content-Length", "-1"))
            if length < 0 or length > 65536:
                raise BridgeError("CONTRACT_INVALID", "请求体大小无效。", 400)
            raw = self.rfile.read(length)
            values = json.loads(raw.decode("utf-8"))
            if not isinstance(values, dict):
                raise BridgeError("CONTRACT_INVALID", "请求参数必须是对象。", 400)
            result = self.service.call(tool, values)
            self._write(200, result)
        except BridgeError as exc:
            self._write(200, exc.as_result(values.get("request_id", "")))
        except (UnicodeDecodeError, json.JSONDecodeError, ValueError):
            self._write(200, BridgeError("CONTRACT_INVALID", "请求体不是有效 JSON。", 400).as_result())
        except Exception:
            LOG.exception("tool request failed")
            self._write(200, BridgeError("MEDIA_UNAVAILABLE", "做菜服务暂时不可用。", 502, True).as_result())


def build_server(config: Config) -> ThreadingHTTPServer:
    server = ThreadingHTTPServer((config.listen_host, config.listen_port), RequestHandler)
    server.service = BridgeService(BackendClient(config))  # type: ignore[attr-defined]
    return server


def main() -> None:
    parser = argparse.ArgumentParser(description="NomaCook PineaCAM CPM Harness HTTP Bridge")
    parser.add_argument("--check-config", action="store_true", help="check token permissions and exit")
    args = parser.parse_args()
    logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(message)s")
    config = Config.from_env()
    config.read_token()
    if args.check_config:
        print("configuration ok")
        return
    server = build_server(config)
    LOG.info("listening on %s:%d", config.listen_host, config.listen_port)
    try:
        server.serve_forever()
    except KeyboardInterrupt:
        pass
    finally:
        server.server_close()
