from __future__ import annotations

import argparse
import json
import logging
import select
import signal
import socket
import sys
import threading
from datetime import datetime, timezone
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from typing import Any, Callable
from urllib.parse import parse_qs, urlsplit

from .backend import TOUCH_TOOLS, BackendClient
from .config import Config
from .errors import BridgeError
from .heartbeat import Heartbeat
from .identity import create_claim, register
from .preview import PreviewAgent
from .schema import TOOL_SCHEMAS, validate_tool_input
from .status import StatusMonitor
from .timer_wait import TimerWaiter

LOG = logging.getLogger("nomacook.cam_bridge")


class BridgeService:
    def __init__(
        self,
        client: BackendClient,
        monitor: StatusMonitor | None = None,
        waiter: TimerWaiter | None = None,
    ) -> None:
        self.client = client
        self.monitor = monitor or StatusMonitor(client)
        self.waiter = waiter or TimerWaiter(self.monitor)
        self.preview = PreviewAgent(client.config, self.monitor)
        # 屏幕一次只提交一个按钮，连点不会排队提交。
        self._touch_lock = threading.Lock()

    def call(
        self, tool: str, values: dict[str, Any], gone: Callable[[], bool] = lambda: False
    ) -> dict[str, Any] | None:
        """只有 wait_for_timer 会在 gone（Harness 已断开）时返回 None。"""
        errors = validate_tool_input(tool, values)
        if errors:
            raise BridgeError("CONTRACT_INVALID", "参数无效：" + "、".join(errors[:3]), 400)
        if tool == "get_cooking_context":
            return self.client.context()
        if tool == "wait_for_timer":
            return self.waiter.wait(gone)
        if tool == "submit_step_confirmation":
            self.waiter.guard(values["context_ref"])
        if values.get("adjustment") == "reduce":
            self.waiter.guard_reduce(values["context_ref"])
        try:
            return self.client.action(tool, values)
        finally:
            self.monitor.wake()

    def touch(self, button: str, values: dict[str, Any]) -> dict[str, Any]:
        """屏幕按钮。结果只给页面显示，失败如实返回原因。"""
        view = self.monitor.view_state(values.get("view_ref"))
        if view is None:
            raise BridgeError("VIEW_STALE", "屏幕内容已经更新，请看清后再点。", 409)
        if not self._touch_lock.acquire(blocking=False):
            raise BridgeError("TOUCH_BUSY", "上一个操作还在提交，请稍等。", 409)
        try:
            result = self.client.touch(button, view)
        finally:
            self._touch_lock.release()
            self.monitor.wake()
        return {
            "ok": True,
            "accepted": result["accepted"],
            "action": result["action"],
            "replayed": result["replayed"],
            "message": result["message"],
        }


class RequestHandler(BaseHTTPRequestHandler):
    server_version = "NomaCookCAMBridge/0.6"
    protocol_version = "HTTP/1.1"

    @property
    def service(self) -> BridgeService:
        return self.server.service  # type: ignore[attr-defined]

    def handle(self) -> None:
        try:
            super().handle()
        except ConnectionError:
            pass
        finally:
            self.service.preview.left(self.connection)  # 预览进程的连接断了；别的连接不受影响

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
        path = urlsplit(self.path).path
        if path == "/health":
            self._write(200, {"ok": True, "service": "nomacook-cam-bridge"})
            return
        if path == "/status":
            query = parse_qs(urlsplit(self.path).query)
            page, preview = query.get("page"), query.get("preview")
            if page:  # 只有 NomaCook 页面带这个参数；别人来看一眼不算页面开着
                self.service.monitor.page_seen(page[0] == "ready")
                if preview and preview[0].isdecimal():  # 旧版页面不带：不会开预览
                    self.service.preview.page_asks(int(preview[0]))
            self._write(200, {**self.service.monitor.status(), "preview": self.service.preview.wanted})
            return
        self._write(404, {"ok": False, "error_code": "RESOURCE_NOT_FOUND", "speech": "没有找到这个工具。"})

    def _body(self) -> dict[str, Any]:
        length = int(self.headers.get("Content-Length", "-1"))
        if length < 0 or length > 65536:
            raise BridgeError("CONTRACT_INVALID", "请求体大小无效。", 400)
        values = json.loads(self.rfile.read(length).decode("utf-8"))
        if not isinstance(values, dict):
            raise BridgeError("CONTRACT_INVALID", "请求参数必须是对象。", 400)
        return values

    def _gone(self) -> bool:
        """Harness 已经断开（超时、退出或重启）。"""
        try:
            readable = select.select([self.connection], [], [], 0)[0]
            return bool(readable) and not self.connection.recv(1, socket.MSG_PEEK)
        except OSError:
            return True

    def _touch(self, button: str) -> None:
        if button not in TOUCH_TOOLS:
            self._drain_and_close()
            self._write(404, {"ok": False, "error_code": "RESOURCE_NOT_FOUND", "message": "没有这个按钮。"})
            return
        try:
            self._write(200, self.service.touch(button, self._body()))
        except BridgeError as exc:
            result = exc.as_result()
            # 页面只显示一句话，不需要上下文和引用。
            self._write(200, {key: result[key] for key in ("ok", "error_code", "retryable")} | {
                "message": result["speech"],
            })
        except (UnicodeDecodeError, json.JSONDecodeError, ValueError):
            self._write(200, {"ok": False, "error_code": "CONTRACT_INVALID", "message": "请求体不是有效 JSON。"})
        except Exception:
            LOG.exception("touch request failed")
            self._write(200, {"ok": False, "error_code": "MEDIA_UNAVAILABLE", "message": "做菜服务暂时不可用。"})

    def _preview(self, step: str) -> None:
        """预览进程报到、报地址，见 preview.py。ready 不回：这条连接留着，断了就是该停了。"""
        try:
            body = self._body()
        except (BridgeError, ValueError):
            body = {}
        number, endpoint = body.get("id"), body.get("endpoint")
        if step == "ready" and type(number) is int and isinstance(endpoint, str):
            self.service.preview.offer(number, endpoint, self.connection)
            return
        address = self.service.preview.hello(number, self.connection) if step == "hello" and type(number) is int else None
        self.close_connection = address is None
        self._write(409 if address is None else 200, {"ok": address is not None, "address": address})

    def do_POST(self) -> None:  # noqa: N802
        path = urlsplit(self.path).path
        if path.startswith("/preview/"):
            self._preview(path.removeprefix("/preview/"))
            return
        if path.startswith("/touch/"):
            self._touch(path.removeprefix("/touch/"))
            return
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
            result = self.service.call(tool, self._body(), self._gone)
            if result is None:
                self.close_connection = True
            else:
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
    monitor = server.service.monitor  # type: ignore[attr-defined]
    preview = server.service.preview  # type: ignore[attr-defined]
    heartbeat = Heartbeat(config, page_ready=monitor.page_ready)
    LOG.info("listening on %s:%d", config.listen_host, server.server_port)
    try:
        # systemd 用 SIGTERM 停止服务，按 Ctrl-C 的方式退出。
        signal.signal(signal.SIGTERM, signal.default_int_handler)
        heartbeat.start()
        monitor.start()
        preview.start()
        server.serve_forever()
    except KeyboardInterrupt:
        pass
    finally:
        preview.stop()
        monitor.stop()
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
