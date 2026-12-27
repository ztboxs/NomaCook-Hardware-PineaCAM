"""有状态的假 Backend。

返回结构来自 tests/fixtures/backend_ea98a3d.json（真实 handler 抓取后脱敏），
版本推进、幂等重放、话轮和观察序号规则对照 Backend ea98a3d 实现。
"""

from __future__ import annotations

import copy
import ipaddress
import json
import threading
import time
import uuid
from datetime import datetime, timedelta, timezone
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from urllib.parse import urlsplit

FIXTURE = json.loads(
    (Path(__file__).parent / "fixtures" / "backend_ea98a3d.json").read_text(encoding="utf-8")
)
STEPS = ("prepare", "cook", "plate")
MESSAGES = {
    "confirm_stage": "已确认当前步骤",
    "correct_stage": "已按纠正回到指定步骤",
    "report_observation": "已记录观察",
    "set_wait_timer": "已设置等待计时",
    "adjust_wait_timer": "已修改等待计时",
    "cancel_wait_timer": "已取消等待计时",
    "pause": "已暂停做菜",
    "resume": "已继续做菜",
    "finish": "已结束做菜",
}


# Backend 4cef12e camErrorSuggestion 的原文。
SUGGESTIONS = {
    "REVISION_CONFLICT": "请重新读取 control-snapshot 后再提交动作",
    "GENERATION_STALE": "请重新读取 control-snapshot 后再提交动作",
    "IDEMPOTENCY_CONFLICT": "请保留原 request_id 或生成新的 request_id",
    "SESSION_NOT_ACTIVE": "请先确认做菜会话仍处于可控状态",
    "TIMER_ALREADY_ACTIVE": "请重新读取当前计时状态后再操作",
    "TIMER_REVISION_CONFLICT": "请重新读取当前计时状态后再操作",
    "CONTRACT_INVALID": "请按 nomacook.cam-tools.v1 契约修正请求",
}


class Reject(Exception):
    def __init__(self, status: int, code: str) -> None:
        super().__init__(code)
        self.status = status
        self.code = code


class Session:
    def __init__(self, generation: int = 2) -> None:
        self.id = str(uuid.uuid4())
        self.generation = generation
        self.world = self.graph = self.stage_revision = 0
        self.control = 1
        self.step = 0
        self.status = "cooking"
        self.timer = None
        # 下一次设计时的到点时间，不填就用样例里的。
        self.next_due = FIXTURE["wait_timer"]["due_at"]
        self.clock = time.time  # 改计时用的现在时刻
        self.receipts: dict[str, tuple[str, dict]] = {}
        self.turns: set[str] = set()
        self.cursors: dict[tuple[int, str], int] = {}
        self.instructions: list[str] | None = None

    def snapshot(self) -> dict:
        done = self.step >= len(STEPS)
        value = copy.deepcopy(FIXTURE["snapshots"][STEPS[min(self.step, 2)]])
        value.update(
            session_id=self.id,
            session_generation=self.generation,
            world_model_version=self.world,
            goal_graph_version=self.graph,
            control_revision=self.control,
            status=self.status,
            wait_timer=copy.deepcopy(self.timer),
        )
        graph = value["goal_graph"]
        for index, node in enumerate(graph["nodes"]):
            node["state"] = (
                "satisfied" if index < self.step else "active" if index == self.step else "pending"
            )
        # 与 Go 的 omitempty 一致：0 和空字符串不出现在 goal_graph 里。
        for key in ("focus_goal_id", "stage_revision"):
            graph.pop(key, None)
        graph["focus_goal_id"] = STEPS[min(self.step, 2)]
        if self.stage_revision:
            graph["stage_revision"] = self.stage_revision
        guidance = value["guidance"]
        guidance["stage_revision"] = self.stage_revision
        guidance["awaiting_confirmation"] = self.status == "cooking" and not done
        guidance["status"] = {
            "paused": "paused",
            "forced_stopped": "stopped",
            "completed": "completed",
        }.get(self.status, "active")
        if self.instructions is not None:
            guidance["instructions"] = self.instructions
        return value

    def apply(self, body: dict, raw: str) -> dict:
        request_id, action, payload = body["request_id"], body["action"], body["payload"]
        if request_id in self.receipts:
            previous, response = self.receipts[request_id]
            if previous != raw:
                raise Reject(409, "IDEMPOTENCY_CONFLICT")
            return {**response, "replayed": True}
        # 与 Backend 一致：确认、暂停、继续、结束先由 ApplyCommand 比较控制版本，
        # 纠正、计时和观察先比较会话代数。
        if action in {"confirm_stage", "pause", "resume", "finish"} and (
            body["base_control_revision"] != self.control
        ):
            raise Reject(409, "REVISION_CONFLICT")
        if body["session_generation"] != self.generation:
            raise Reject(409, "GENERATION_STALE")
        if (
            body["base_world_model_version"],
            body["base_goal_graph_version"],
            body["base_control_revision"],
        ) != (self.world, self.graph, self.control) or body["input_turn_ref"] in self.turns:
            raise Reject(409, "REVISION_CONFLICT")
        if action in {"confirm_stage", "correct_stage"} and (
            payload["focus_goal_id"] != STEPS[self.step]
            or payload["stage_revision"] != self.stage_revision
        ):
            raise Reject(409, "REVISION_CONFLICT")
        # 与 Backend 状态机一致：会话还没在手机上开始时，动作都被拒绝。
        if self.status == "ready" and action != "report_observation":
            raise Reject(409, "SESSION_NOT_ACTIVE")
        if self.status == "paused" and action in {"confirm_stage", "correct_stage", "pause"}:
            raise Reject(409, "SESSION_NOT_ACTIVE")
        getattr(self, "_" + action)(payload)
        self.turns.add(body["input_turn_ref"])
        response = {
            "contract_version": "nomacook.cam-tools.v1",
            "schema_version": "1.0",
            "request_id": request_id,
            "accepted": True,
            "replayed": False,
            "action": action,
            "message": MESSAGES[action],
            "session_snapshot": self.snapshot(),
        }
        self.receipts[request_id] = (raw, response)
        return response

    def elapse_timer(self) -> None:
        """Backend tickTimersAt：计时到点只把计时标为 elapsed 并把控制版本加 1。"""
        self.timer = {**self.timer, "status": "elapsed", "elapsed_at": "2026-12-20T00:00:10Z"}
        self.control += 1

    def cancel_timer(self) -> None:
        """Backend StopWait：没到点的标 cancelled；已到点的保留 elapsed，只把 reminder_active 置 false。计时版本加 1。"""
        status = "cancelled" if self.timer["status"] == "scheduled" else self.timer["status"]
        self.timer = {
            **self.timer,
            "status": status,
            "reminder_active": False,
            "cancellation_reason": "user_cancelled",
            "timer_revision": self.timer["timer_revision"] + 1,
        }
        self.control += 1

    def adjust_timer(self, adjustment: str, seconds: float) -> None:
        """Backend ApplyTimerOperation 的 adjust：编号不变，计时版本加 1，减到不晚于现在时立即到点。"""
        now, due = self.clock(), datetime.fromisoformat(self.timer["due_at"].replace("Z", "+00:00")).timestamp()
        due = {"replace": now + seconds, "extend": max(due, now) + seconds, "reduce": due - seconds}[adjustment]
        moment = go_time(datetime.fromtimestamp(now, timezone.utc))
        self.timer = {
            **self.timer,
            "due_at": go_time(datetime.fromtimestamp(due, timezone.utc)),
            "timer_revision": self.timer["timer_revision"] + 1,
            "status": "scheduled" if due > now else "elapsed",
            "elapsed_at": None if due > now else moment,
            "reminder_active": True,
            "cancellation_reason": None,
        }
        self.control += 1

    def phone_pause_resume(self) -> None:
        """手机上暂停再继续。Backend 每次继续都让会话代数加 1。"""
        self._pause({})
        self._resume({})

    def phone_confirm(self) -> None:
        """手机上确认了当前步骤。"""
        self._confirm_stage({})

    def _move(self, step: int) -> None:
        self.step = step
        self.world += 1
        self.graph += 1
        self.control += 1
        self.stage_revision += 1

    def _confirm_stage(self, _payload: dict) -> None:
        self._move(self.step + 1)
        if self.step == len(STEPS):
            self.status = "completed"

    def _correct_stage(self, payload: dict) -> None:
        target = payload["target_goal_id"]
        if target not in STEPS or STEPS.index(target) > self.step:
            raise Reject(400, "CONTRACT_INVALID")
        self._move(STEPS.index(target))

    def _report_observation(self, payload: dict) -> None:
        if payload["source_type"] != "vision" or payload["availability"] != "available":
            raise Reject(400, "CONTRACT_INVALID")
        key = (self.generation, payload["stream_id"])
        if payload["stream_sequence"] <= self.cursors.get(key, 0):
            raise Reject(409, "IDEMPOTENCY_CONFLICT")
        if payload["stream_sequence"] != self.cursors.get(key, 0) + 1:
            raise Reject(409, "REVISION_CONFLICT")
        self.cursors[key] = payload["stream_sequence"]

    def _set_wait_timer(self, payload: dict) -> None:
        if payload["mode"] != "conversational":
            raise Reject(400, "CONTRACT_INVALID")
        # 与 Backend ApplyTimerOperation 一致：只有计时还在进行时才拒绝。
        if self.timer is not None and self.timer.get("status") == "scheduled":
            raise Reject(409, "TIMER_ALREADY_ACTIVE")
        self.timer = {
            **FIXTURE["wait_timer"],
            "timer_id": str(uuid.uuid4()),  # Backend 每次新设都换编号
            "step_ref": payload["focus_goal_id"],
            "due_at": self.next_due,
        }
        self.status = "waiting_conversation"
        self.control += 1

    def _check_timer(self, payload: dict, *extra: str) -> None:
        """契约增量 2026-12-22：字段不多不少，只能改当前步骤、仍需提醒的计时，编号和版本都要对上。"""
        if set(payload) != {"focus_goal_id", "timer_id", "expected_timer_revision", *extra}:
            raise Reject(400, "CONTRACT_INVALID")
        if payload["focus_goal_id"] != STEPS[min(self.step, 2)]:
            raise Reject(409, "REVISION_CONFLICT")
        timer = self.timer
        if (
            timer is None
            or not timer["reminder_active"]
            or (payload["timer_id"], payload["expected_timer_revision"])
            != (timer["timer_id"], timer["timer_revision"])
        ):
            raise Reject(409, "TIMER_REVISION_CONFLICT")

    def _adjust_wait_timer(self, payload: dict) -> None:
        self._check_timer(payload, "adjustment", "duration_seconds")
        if payload["adjustment"] not in {"replace", "extend", "reduce"}:
            raise Reject(400, "CONTRACT_INVALID")
        self.adjust_timer(payload["adjustment"], payload["duration_seconds"])

    def _cancel_wait_timer(self, payload: dict) -> None:
        self._check_timer(payload)
        self.cancel_timer()

    def _pause(self, _payload: dict) -> None:
        self.status = "paused"
        self.control += 1

    def _resume(self, _payload: dict) -> None:
        if self.status != "paused":
            raise Reject(409, "SESSION_NOT_ACTIVE")
        self.status = "waiting_conversation" if self.timer else "cooking"
        self.generation += 1
        self.control += 1

    def _finish(self, _payload: dict) -> None:
        self.status = "forced_stopped"
        self.control += 1


def go_time(moment: datetime) -> str:
    """Go 的 time.Time 序列化（RFC 3339）：秒的小数部分省掉末尾的零，全是零就没有小数点。"""
    fraction = f"{moment.microsecond:06d}".rstrip("0")
    return moment.strftime("%Y-%m-%dT%H:%M:%S") + (f".{fraction}" if fraction else "") + "Z"


class FakeDevice:
    """登记、绑定和在线接口的状态。fault 在请求生效之后破坏响应。"""

    EMAIL, PASSWORD = "cook@example.invalid", "synthetic-password"

    def __init__(self) -> None:
        self.device_id = self.secret = self.token = self.claim = ""
        self.owner = False
        self.issued = 0
        self.health: list[dict] = []
        self.fault = ""
        self.delay = 0.0
        self.claim_seconds = 300
        self.claim_microsecond = 0

    def handle(self, method: str, path: str, auth: str, body: dict | None) -> tuple[int, object]:
        if path == "/api/hardware/v1/device-activations":
            secret = auth.removeprefix("DeviceBootstrap ")
            if self.device_id == body["device_id"] and secret != self.secret:
                raise Reject(401, "DEVICE_UNAUTHENTICATED")
            self.device_id, self.secret = body["device_id"], secret
            self.issued += 1
            self.token = f"synthetic-token-{self.issued}"
            return 200, {
                "device_id": self.device_id,
                "device_access_token": self.token,
                "expires_at": "2027-12-20T00:00:00Z",
                "binding_status": "bound" if self.owner else "unbound",
            }
        if path == "/api/app/v1/auth/login":
            if body != {"email": self.EMAIL, "password": self.PASSWORD}:
                raise Reject(401, "INVALID_CREDENTIALS")
            return 200, {"user": {}, "tokens": {"access_token": "synthetic-user-token"}}
        if path == "/api/app/v1/device-bindings":
            if auth != "Bearer synthetic-user-token":
                raise Reject(401, "UNAUTHENTICATED")
            if not self.owner and (not self.claim or body["claim_token"] != self.claim):
                raise Reject(400, "CLAIM_INVALID")
            status, self.owner, self.claim = (200 if self.owner else 201), True, ""
            return status, {
                "device_id": body["device_id"],
                "name": body["name"],
                "capabilities": ["camera", "microphone", "speaker", "cam_harness"],
            }
        if auth != f"Bearer {self.token}":
            raise Reject(401, "DEVICE_UNAUTHENTICATED")
        if path == f"/api/hardware/v1/devices/{self.device_id}/claim-sessions":
            if self.owner:
                raise Reject(409, "DEVICE_ALREADY_BOUND")
            self.claim = "synthetic-claim"
            due = datetime.now(timezone.utc) + timedelta(seconds=self.claim_seconds)
            return 201, {
                "device_id": self.device_id,
                "claim_token": self.claim,
                "expires_at": go_time(due.replace(microsecond=self.claim_microsecond)),
            }
        if method == "PUT" and path == f"/api/hardware/v1/devices/{self.device_id}/health":
            self.health.append(body)
            return 200, {"device_id": self.device_id, "status": "online"}
        raise Reject(403, "DEVICE_FORBIDDEN")


def private_endpoint(url: str) -> bool:
    """243d54f endpoint.go 的规则（只写了 IPv4）。"""
    parts = urlsplit(url)
    if parts.scheme != "http" or parts.username or parts.query or parts.fragment or not parts.path:
        return False
    try:
        address = ipaddress.ip_address(parts.hostname or "")
    except ValueError:
        return False
    return len(parts.path.strip("/").split("/")[-1]) >= 32 and address.is_private and not address.is_loopback


class Calibration:
    """手机预览的租约。状态转换对照 Backend 243d54f 的 internal/commonserver/calibration/repository_sql.go。

    create、cancel、status 是手机那一侧，测试直接调；CAM 那一侧走 HTTP。"""

    FAILURES = {"CALIBRATION_DEVICE_OFFLINE", "CALIBRATION_START_TIMEOUT", "CALIBRATION_STREAM_UNAVAILABLE",
                "CALIBRATION_LEASE_EXPIRED", "CALIBRATION_CLOSE_UNCONFIRMED", "CALIBRATION_CONTROL_UNAVAILABLE"}  # fmt: skip
    TERMINAL = {"closed", "cancelled", "expired", "failed"}

    def __init__(self) -> None:
        self.cv = threading.Condition()
        self.lease: dict | None = None
        self.generation = 0
        self.reports: list[tuple[str, dict]] = []  # 收到的回报，被拒的也在
        self.polls: list[int] = []
        self.down = False
        self.lose: set[str] = set()  # 这几种回报收下了，但回应丢了
        self.slow: dict[str, float] = {}  # 这几种回报收下了，但过这么多秒才回应
        self.answer: dict | None = None  # 领任务时一律回这个
        self.allow_loopback = True  # 测试里地址是 127.0.0.1；真的 Backend 不收
        self.start_seconds = 10.0

    def create(self) -> dict:
        with self.cv:
            old = self.lease
            if old is not None and old["status"] not in self.TERMINAL:
                return old
            if old is not None and not old["released"]:
                raise Reject(409, "CALIBRATION_CLOSE_UNCONFIRMED")
            self.generation += 1
            self.lease = {
                "id": str(uuid.uuid4()), "generation": self.generation, "status": "requested", "pending": "start",
                "released": False, "endpoint": "", "code": "", "reason": "", "deadline": time.monotonic() + self.start_seconds,
            }  # fmt: skip
            self.cv.notify_all()
            return self.lease

    def cancel(self) -> None:
        with self.cv:
            lease = self.lease
            if lease["status"] == "requested":
                lease.update(status="cancelled", released=True, pending="")
            elif lease["status"] not in self.TERMINAL:
                lease.update(status="closing", pending="stop", reason="app_cancel")
            self.cv.notify_all()

    def expire(self) -> None:
        with self.cv:
            self.lease.update(status="expired", pending="stop", reason="lease_expired")
            self.cv.notify_all()

    def _reap(self) -> None:
        lease = self.lease
        if lease is None or time.monotonic() <= lease["deadline"]:
            return
        if lease["status"] == "requested":
            lease.update(status="failed", code="CALIBRATION_DEVICE_OFFLINE", released=True, pending="")
        elif lease["status"] == "starting":
            lease.update(status="failed", code="CALIBRATION_START_TIMEOUT", pending="stop", reason="start_timeout")

    def _pending(self) -> bool:
        self._reap()
        return self.down or self.answer is not None or bool(self.lease and self.lease["pending"])

    def assignment(self, wait: int) -> dict | None:
        with self.cv:
            self.polls.append(wait)
            if not self._pending():
                self.cv.wait_for(self._pending, wait)
            if self.down:
                raise Reject(503, "DATABASE_UNAVAILABLE")
            if self.answer is not None:
                return self.answer
            lease = self.lease
            if not (lease and lease["pending"]):
                return None
            if lease["status"] == "requested":
                lease["status"] = "starting"
            value = {"contract_version": "calibration.contract.v3", "lease_id": lease["id"],
                     "generation": lease["generation"], "operation": lease["pending"]}  # fmt: skip
            due = go_time(datetime.now(timezone.utc) + timedelta(seconds=10))
            if lease["pending"] == "start":
                limits = {"max_clients": 1, "min_path_entropy_bits": 128, "control_watchdog_ms": 60000}
                return {**value, "start_deadline": due, "limits": limits}
            return {**value, "stop_reason": lease["reason"], "stop_deadline": due}

    def report(self, lease_id: str, what: str, body: dict) -> dict:
        fields = {
            "ready": {"contract_version", "generation", "started_at", "stream_endpoint"},
            "failed": {"contract_version", "generation", "code"},
            "closed": {"contract_version", "generation", "preview_server_stopped", "camera_owner_released", "closed_at"},
        }
        with self.cv:
            if self.down:
                raise Reject(503, "DATABASE_UNAVAILABLE")
            self.reports.append((what, body))
            self._reap()
            lease = self.lease
            bad = Reject(409, "CALIBRATION_INVALID")
            if set(body) != fields.get(what) or body["contract_version"] != "calibration.contract.v3":
                raise Reject(400, "CALIBRATION_INVALID")
            if lease is None or lease["id"] != lease_id or lease["generation"] != body["generation"]:
                raise bad
            if what == "ready":
                url = body["stream_endpoint"]
                local = self.allow_loopback and url.startswith("http://127.0.0.1:")
                if lease["status"] != "starting" or not (local or private_endpoint(url)):
                    raise bad
                lease.update(status="ready", pending="", endpoint=url)
            elif what == "failed":
                if lease["status"] in self.TERMINAL | {"requested"} or body["code"] not in self.FAILURES:
                    raise bad
                lease.update(status="failed", code=body["code"], pending="stop", reason="stream_failed")
            else:
                if body["preview_server_stopped"] is not True or body["camera_owner_released"] is not True:
                    raise bad
                if not lease["released"]:
                    if lease["status"] not in self.TERMINAL | {"closing"}:
                        raise bad
                    lease.update(released=True, pending="")
                    if lease["status"] == "closing":
                        lease["status"] = "cancelled"
            self.cv.notify_all()
            if what in self.lose:
                self.lose.discard(what)
                raise Reject(504, "GATEWAY_TIMEOUT")
            return {"lease_id": lease["id"], "status": lease["status"]}


class FakeBackend:
    """fault 在动作已经生效之后破坏响应；reject 在动作生效之前拒绝。"""

    def __init__(self) -> None:
        self.session: Session | None = Session()
        self.calls: list[tuple[str, dict | None, dict[str, str]]] = []
        self.fault = ""
        self.reject: tuple[int, dict] | None = None
        # Backend 4cef12e 的 409 REVISION_CONFLICT 和 GENERATION_STALE 带最新 session_snapshot。
        self.conflict_snapshot = True
        self.snapshot_status = 200
        # 每次收到动作时先执行，用来模拟动作之间别处改了状态。
        self.before_action = None
        # 动作生效之后、回复之前的延迟，用来模拟动作已落地但响应超时。
        self.reply_delay = 0.0
        # 合并进拒绝回执的字段，用来模拟不属于这次请求的回执。
        self.rejection_override: dict = {}
        self.active = 0
        self.delay = 0.0
        self.device = FakeDevice()
        self.calibration = Calibration()
        self.lock = threading.Lock()
        backend = self

        class Handler(_Handler):
            pass

        Handler.backend = backend
        self.httpd = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
        self.httpd.daemon_threads = True
        self.url = f"http://127.0.0.1:{self.httpd.server_port}"
        threading.Thread(target=self.httpd.serve_forever, args=(0.02,), daemon=True).start()

    def close(self) -> None:
        self.httpd.shutdown()
        self.httpd.server_close()

    def wait_idle(self, timeout: float = 3.0) -> None:
        """等服务端处理完所有已收到的请求，再检查状态。"""
        end = time.monotonic() + timeout
        while self.active and time.monotonic() < end:
            time.sleep(0.01)
        assert not self.active, "fake backend still busy"

    @property
    def posts(self) -> list[dict]:
        return [body for _path, body, _headers in self.calls if body is not None]


class _Handler(BaseHTTPRequestHandler):
    backend: FakeBackend

    def log_message(self, *_args: object) -> None:
        pass

    def _calibration(self, step) -> None:  # noqa: ANN001
        if self.headers.get("Authorization") != "Bearer test-device-token":
            self._json(401, {"error": {"code": "DEVICE_UNAUTHENTICATED", "message": "synthetic"}})
            return
        try:
            value = step(self.backend.calibration)
        except Reject as exc:
            self._json(exc.status, {"request_id": "r", "data": None, "error": {"code": exc.code, "message": "synthetic"}})
            return
        if value is None:
            self._send(204, b"")
        else:
            self._json(200, {"request_id": "r", "data": value, "error": None})

    def do_GET(self) -> None:  # noqa: N802
        backend = self.backend
        path, _, query = self.path.partition("?wait_seconds=")
        if path == "/api/hardware/v1/calibration-assignments/current":
            self._calibration(lambda calibration: calibration.assignment(int(query or 0)))
            return
        backend.calls.append((self.path, None, dict(self.headers)))
        time.sleep(backend.delay)
        session = backend.session
        if self.path == "/api/hardware/v1/cooking-session-assignments/current":
            if session is None or session.status in {"forced_stopped", "completed"}:
                self._send(204, b"")
                return
            prefix = f"/api/hardware/v1/cooking-sessions/{session.id}"
            value = {
                **FIXTURE["assignment"],
                "session": session.snapshot(),
                "control_snapshot_url": prefix + "/control-snapshot",
            }
        elif session and self.path.endswith(f"/{session.id}/control-snapshot"):
            if backend.snapshot_status != 200:
                code = backend.snapshot_status
                self._json(code, {"error": {"code": "MEDIA_UNAVAILABLE", "message": "synthetic"}})
                return
            value = session.snapshot()
        else:
            self._json(404, {"error": {"code": "RESOURCE_NOT_FOUND", "message": "missing"}})
            return
        self._json(200, {"request_id": "", "data": value})

    def do_PUT(self) -> None:  # noqa: N802
        self.do_POST()

    def _device(self, raw: str) -> None:
        device = self.backend.device
        body = json.loads(raw) if raw else None
        self.backend.calls.append((self.path, body, dict(self.headers)))
        time.sleep(device.delay)
        try:
            with self.backend.lock:
                status, data = device.handle(
                    self.command, self.path, self.headers.get("Authorization", ""), body
                )
        except Reject as exc:
            self._json(exc.status, {"error": {"code": exc.code, "message": "synthetic"}})
            return
        if device.fault == "closed":
            self.close_connection = True
        elif device.fault == "redirect":
            self.send_response(307)
            self.send_header("Location", self.backend.url + "/elsewhere")
            self.send_header("Content-Length", "0")
            self.end_headers()
        elif device.fault == "html":
            self._send(200, b"<html>portal</html>")
        elif device.fault:
            self._json(status, {"data": {**data, **json.loads(device.fault)}})
        else:
            self._json(status, {"request_id": "", "data": data})

    def do_POST(self) -> None:  # noqa: N802
        backend = self.backend
        raw = self.rfile.read(int(self.headers.get("Content-Length", "0"))).decode("utf-8")
        lease = self.path.removeprefix("/api/hardware/v1/calibration-leases/")
        if lease != self.path:
            def report(calibration: Calibration) -> dict:
                lease_id, what = lease.split(":")
                value = calibration.report(lease_id, what, json.loads(raw))
                time.sleep(calibration.slow.get(what, 0))
                return value

            self._calibration(report)
            return
        if self.path.startswith(("/api/app/", "/api/hardware/v1/device")):
            self._device(raw)
            return
        body = json.loads(raw)
        backend.calls.append((self.path, body, dict(self.headers)))
        # 注入的行为在请求到达时固定，测试之后改动不影响已经收到的请求。
        reject, delay, reply_delay = backend.reject, backend.delay, backend.reply_delay
        with backend.lock:
            backend.active += 1
        try:
            time.sleep(delay)
            if reject is not None:
                self._json(*reject)
                return
            self._action(body, raw, reply_delay)
        finally:
            with backend.lock:
                backend.active -= 1

    def _action(self, body: dict, raw: str, reply_delay: float) -> None:
        backend = self.backend
        session = backend.session
        if session is None or self.path != f"/api/hardware/v1/cooking-sessions/{session.id}/cam-actions":
            self._json(404, {"error": {"code": "RESOURCE_NOT_FOUND", "message": "missing"}})
            return
        try:
            with backend.lock:
                if backend.before_action is not None:
                    backend.before_action(session)
                data = session.apply(body, raw)
        except Reject as exc:
            data = {
                **FIXTURE["rejection"]["data"],
                "request_id": body["request_id"],
                "action": body["action"],
                "error_code": exc.code,
                "suggestion": SUGGESTIONS.get(exc.code, "请稍后重试并重新读取当前会话状态"),
                **backend.rejection_override,
            }
            if backend.conflict_snapshot and exc.code in {
                "REVISION_CONFLICT",
                "GENERATION_STALE",
                "TIMER_REVISION_CONFLICT",
            }:
                data["session_snapshot"] = session.snapshot()
            self._json(exc.status, {"data": data, "error": {"code": exc.code, "message": ""}})
            return
        time.sleep(reply_delay)
        self._reply(data)

    def _reply(self, data: dict) -> None:
        fault = self.backend.fault
        good = json.dumps({"request_id": "", "data": data}).encode()
        if fault == "empty":
            self._send(200, b"")
        elif fault == "truncated":
            self._send(200, good[: len(good) // 2])
        elif fault == "bad_utf8":
            self._send(200, b'{"data": "\xff\xfe"}')
        elif fault == "no_data":
            self._json(200, {"request_id": ""})
        elif fault == "empty_data":
            self._json(200, {"data": {}})
        elif fault == "mismatch":
            self._json(200, {"data": {**data, "request_id": "other"}})
        elif fault == "http_504":
            self._send(504, b"<html>gateway timeout</html>")
        elif fault == "http_504_coded":
            self._json(504, {"error": {"code": "GATEWAY_TIMEOUT", "message": "upstream timeout"}})
        elif fault == "http_500_coded":
            self._json(500, {"error": {"code": "INTERNAL_ERROR", "message": "internal"}})
        elif fault == "no_replayed":
            self._json(200, {"data": {k: v for k, v in data.items() if k != "replayed"}})
        elif fault == "null_replayed":
            self._json(200, {"data": {**data, "replayed": None}})
        elif fault == "text_replayed":
            self._json(200, {"data": {**data, "replayed": "false"}})
        elif fault == "http_503_unavailable":
            rejected = {**data, "accepted": False, "error_code": "MEDIA_UNAVAILABLE"}
            self._json(503, {"data": rejected, "error": {"code": "MEDIA_UNAVAILABLE"}})
        elif fault == "closed":
            self.close_connection = True
        elif fault == "redirect":
            self.send_response(302)
            self.send_header("Location", self.backend.url + "/elsewhere")
            self.send_header("Content-Length", "0")
            self.end_headers()
        elif fault == "huge_snapshot":
            data["session_snapshot"]["guidance"]["instructions"] = ["长" * 9000]
            self._json(200, {"data": data})
        elif fault == "broken_snapshot":
            self._json(200, {"data": {**data, "session_snapshot": {"status": "cooking"}}})
        elif fault in {"chunked_close", "until_close"}:
            self.protocol_version = "HTTP/1.1"
            self.close_connection = True
            self.send_response(200)
            self.send_header("Connection", "close")
            if fault == "chunked_close":
                self.send_header("Transfer-Encoding", "chunked")
                good = b"%x\r\n%s\r\n0\r\n\r\n" % (len(good), good)
            self.end_headers()
            self.wfile.write(good)
        elif fault in {"slow_body", "stalled_body"}:
            self.send_response(200)
            self.send_header("Content-Length", str(len(good)))
            self.end_headers()
            try:
                for offset in range(0, len(good), 50):
                    self.wfile.write(good[offset : offset + 50])
                    self.wfile.flush()
                    time.sleep(0.05 if fault == "slow_body" else 5)
            except OSError:
                pass
        else:
            self._json(200, {"request_id": "", "data": data})

    def _json(self, status: int, value: dict) -> None:
        self._send(status, json.dumps(value, ensure_ascii=False).encode("utf-8"))

    def _send(self, status: int, raw: bytes) -> None:
        try:
            self.send_response(status)
            self.send_header("Content-Type", "application/json")
            self.send_header("Content-Length", str(len(raw)))
            self.end_headers()
            self.wfile.write(raw)
        except OSError:
            pass
