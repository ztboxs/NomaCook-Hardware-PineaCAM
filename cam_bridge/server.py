from __future__ import annotations

import argparse
import json
import logging
import signal
import sys
from datetime import datetime, timezone
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from typing import Any
from urllib.parse import urlsplit

from .backend import BackendClient
from .config import Config
from .errors import BridgeError
from .heartbeat import Heartbeat
from .identity import create_claim, register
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
    server_version = "NomaCookCAMBridge/0.3"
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
            self._write(200, exc.as_result())
        except (UnicodeDecodeError, json.JSONDecodeError, ValueError):
            self._write(200, BridgeError("CONTRACT_INVALID", "请求体不是有效 JSON。", 400).as_result())
        except Exception:
            LOG.exception("tool request failed")
            self._write(200, BridgeError("MEDIA_UNAVAILABLE", "做菜服务暂时不可用。", 502, True).as_result())


def build_server(config: Config) -> ThreadingHTTPServer:
    server = ThreadingHTTPServer((config.listen_host, config.listen_port), RequestHandler)
    server.service = BridgeService(BackendClient(config))  # type: ignore[attr-defined]
    return server


def _register(config: Config) -> None:
    result = register(config)
    print("登记完成，设备令牌已保存。正在运行的 Bridge 会自动使用新令牌。")
    if result.get("binding_status") == "bound":
        print("设备已经绑定，不需要再取绑定码。")
    else:
        print("设备还没有绑定，下一步运行 nomacook-cam-bridge claim。")


def _claim(config: Config) -> None:
    if not sys.stdout.isatty():
        raise BridgeError("TERMINAL_REQUIRED", "绑定码只在终端显示，不能重定向到文件或日志。")
    device_id, token, expires_at = create_claim(config)
    seconds = int((expires_at - datetime.now(timezone.utc)).total_seconds())
    print(f"设备 ID：{device_id}")
    print(f"绑定码：{token}")
    if 0 < seconds <= 300:
        print(f"剩余有效时间：{seconds // 60} 分 {seconds % 60} 秒")
    else:
        print("5 分钟内有效。本机时间和 Backend 不一致，无法算出剩余时间。")
    print("在电脑上运行 scripts/bind_device.py 完成绑定。重新取码后，这个码会失效。")


def _serve(config: Config) -> None:
    logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(message)s")
    server = build_server(config)
    heartbeat = Heartbeat(config)
    LOG.info("listening on %s:%d", config.listen_host, server.server_port)
    try:
        # systemd 用 SIGTERM 停止服务，按 Ctrl-C 的方式退出。
        signal.signal(signal.SIGTERM, signal.default_int_handler)
        heartbeat.start()
        server.serve_forever()
    except KeyboardInterrupt:
        pass
    finally:
        heartbeat.stop()
        server.server_close()


def main() -> None:
    parser = argparse.ArgumentParser(description="NomaCook PineaCAM CPM Harness HTTP Bridge")
    parser.add_argument(
        "command",
        nargs="?",
        choices=("register", "claim"),
        help="register: 登记设备或更新令牌；claim: 显示绑定码；不填则启动服务",
    )
    parser.add_argument("--check-config", action="store_true", help="check saved files and exit")
    args = parser.parse_args()
    try:
        config = Config.from_env()
        if args.command == "register":
            _register(config)
            return
        config.read_identity()
        config.read_token()
        if args.command == "claim":
            _claim(config)
        elif args.check_config:
            print("configuration ok")
        else:
            _serve(config)
    except BridgeError as exc:
        sys.exit(f"错误：{exc.message}（{exc.code}）")
    except OSError as exc:
        sys.exit(f"错误：{exc.strerror or type(exc).__name__}：{exc.filename or ''}")
