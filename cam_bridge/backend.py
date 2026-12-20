from __future__ import annotations

import hashlib
import http.client
import json
import logging
import threading
import time
import uuid
from collections import OrderedDict
from dataclasses import dataclass
from datetime import datetime, timezone
from typing import Any
from urllib.parse import urlsplit

from . import __version__
from .config import Config
from .errors import BridgeError
from .schema import CONTRACT_VERSION, SCHEMA_VERSION

LOG = logging.getLogger("nomacook.cam_bridge")

MAX_CONTEXTS = 16
MAX_RESPONSE_BYTES = 256 * 1024
MAX_TITLE_CHARS = 200
MAX_PROMPT_CHARS = 500
UNKNOWN = "ACTION_RESULT_UNKNOWN"
# 动作接口会用 5xx 返回的明确拒绝。其余 5xx 都无法确定动作是否已经生效。
REJECTED_5XX = {"DEVICE_OFFLINE"}

# 工具名 -> (Backend 动作, confirmation, 口播里的叫法)
ACTIONS = {
    "submit_step_confirmation": ("confirm_stage", "explicit", "确认步骤"),
    "submit_step_correction": ("correct_stage", "explicit", "纠正步骤"),
    "set_wait_timer": ("set_wait_timer", "explicit", "设置计时"),
    "pause_cooking": ("pause", "none", "暂停"),
    "resume_cooking": ("resume", "none", "继续"),
    "finish_cooking": ("finish", "explicit", "结束做菜"),
}


@dataclass
class ContextState:
    """一次快照对应的提交字段。版本不会原地更新，只记录引用被哪个请求用掉。"""

    context_ref: str
    session_id: str
    session_generation: int
    world_model_version: int
    goal_graph_version: int
    control_revision: int
    focus_goal_id: str
    stage_revision: int
    step_title: str
    used_by: str = ""

    @property
    def session_key(self) -> tuple[str, int]:
        return self.session_id, self.session_generation

    @property
    def position(self) -> tuple[Any, ...]:
        return (
            *self.session_key,
            self.world_model_version,
            self.goal_graph_version,
            self.control_revision,
        )


@dataclass
class UnknownAction:
    state: ContextState
    request_id: str
    action: str
    label: str


def _unknown() -> BridgeError:
    return BridgeError(UNKNOWN, "没有收到可信的动作结果，动作可能已经生效。", 504, False)


def _invalid(message: str) -> BridgeError:
    return BridgeError("MEDIA_UNAVAILABLE", message, 502, True)


def _remaining(deadline: float) -> float:
    remaining = deadline - time.monotonic()
    if remaining <= 0:
        raise BridgeError("MEDIA_UNAVAILABLE", "请求 Backend 超时。", 504, True)
    return remaining


class BackendClient:
    def __init__(self, config: Config) -> None:
        self.config = config
        self._lock = threading.Lock()
        self._contexts: OrderedDict[str, ContextState] = OrderedDict()
        self._unknown_action: UnknownAction | None = None
        self._observation_lock = threading.Lock()
        # (会话 ID 和生成号, stream_id, 已被接受的最后序号)
        self._observation_stream: tuple[tuple[str, int], str, int] | None = None

    # HTTP

    def _request(
        self,
        method: str,
        path: str,
        deadline: float,
        *,
        body: dict[str, Any] | None = None,
        idempotency_key: str = "",
    ) -> tuple[int, dict[str, Any] | None]:
        """http.client 不读取环境代理，也不跟随跳转，令牌只会发给配置的 Backend。"""
        mutation = body is not None
        headers = {
            "Authorization": f"Bearer {self.config.read_token()}",
            "Accept": "application/json",
        }
        data = None
        if body is not None:
            data = json.dumps(body, ensure_ascii=False, separators=(",", ":")).encode("utf-8")
            headers["Content-Type"] = "application/json"
            headers["Idempotency-Key"] = idempotency_key
        origin = urlsplit(self.config.backend_url)
        connection_type = (
            http.client.HTTPSConnection if origin.scheme == "https" else http.client.HTTPConnection
        )
        connection = connection_type(
            origin.hostname or "", origin.port, timeout=_remaining(deadline)
        )
        try:
            try:
                connection.connect()
                sock = connection.sock
                sock.settimeout(_remaining(deadline))
            except OSError as exc:
                raise BridgeError("MEDIA_UNAVAILABLE", "无法连接 Backend。", 504, True) from exc
            try:
                connection.request(method, path, body=data, headers=headers)
                with connection.getresponse() as response:
                    status = response.status
                    raw = self._read_body(response, sock, deadline)
            except (OSError, http.client.HTTPException) as exc:
                if mutation:
                    raise _unknown() from exc
                raise BridgeError(
                    "MEDIA_UNAVAILABLE", "Backend 请求超时或网络不可用。", 504, True
                ) from exc
        finally:
            connection.close()
        if 300 <= status < 400:
            raise BridgeError("MEDIA_UNAVAILABLE", "Backend 禁止重定向。", 502, False)
        payload = self._decode(raw)
        if status >= 400:
            raise self._http_error(payload, status, mutation)
        return status, payload

    @staticmethod
    def _read_body(response: http.client.HTTPResponse, sock: Any, deadline: float) -> bytes:
        chunks = bytearray()
        # 较新的 Python 读完正文会立刻关闭 socket，之后不能再设超时。
        while not response.isclosed():
            remaining = deadline - time.monotonic()
            if remaining <= 0:
                raise TimeoutError("deadline exceeded")
            sock.settimeout(remaining)
            chunk = response.read1(65536)
            if not chunk:
                break
            chunks += chunk
            if len(chunks) > MAX_RESPONSE_BYTES:
                raise http.client.HTTPException("response too large")
        return bytes(chunks)

    @staticmethod
    def _decode(raw: bytes) -> dict[str, Any] | None:
        try:
            value = json.loads(raw.decode("utf-8"))
        except ValueError:
            return None
        return value if isinstance(value, dict) else None

    @staticmethod
    def _http_error(payload: dict[str, Any] | None, status: int, mutation: bool) -> BridgeError:
        payload = payload or {}
        data, error = payload.get("data"), payload.get("error")
        source = data if isinstance(data, dict) and data.get("accepted") is False else error
        source = source if isinstance(source, dict) else {}
        code = source.get("error_code") or source.get("code")
        if not isinstance(code, str):
            code = ""
        # 动作已经生效但保存回执失败时，Backend 也会返回 503 MEDIA_UNAVAILABLE。
        if mutation and status >= 500 and code not in REJECTED_5XX:
            return _unknown()
        if not code:
            code = {
                401: "DEVICE_UNAUTHENTICATED",
                403: "DEVICE_FORBIDDEN",
                404: "RESOURCE_NOT_FOUND",
            }.get(status, "MEDIA_UNAVAILABLE")
        message = source.get("suggestion") or source.get("message") or "Backend 请求被拒绝。"
        return BridgeError(code, message, status, False)

    @staticmethod
    def _data(payload: dict[str, Any] | None) -> dict[str, Any]:
        data = payload.get("data") if payload else None
        if not isinstance(data, dict):
            raise _invalid("Backend 响应缺少 data。")
        return data

    # 快照

    @staticmethod
    def _uuid(value: Any) -> str:
        try:
            return str(uuid.UUID(value))
        except (AttributeError, TypeError, ValueError) as exc:
            raise _invalid("Backend session_id 无效。") from exc

    @staticmethod
    def _int(data: dict[str, Any], key: str, default: int | None = None) -> int:
        value = data.get(key, default)
        if not isinstance(value, int) or isinstance(value, bool) or value < 0:
            raise _invalid(f"Backend 缺少有效的 {key}。")
        return value

    def _state(self, snapshot: dict[str, Any], session_id: str) -> ContextState:
        if self._uuid(snapshot.get("session_id")) != session_id:
            raise _invalid("Backend 会话引用不一致。")
        graph = snapshot.get("goal_graph")
        if not isinstance(graph, dict):
            raise _invalid("Backend 缺少 goal_graph。")
        guidance = snapshot.get("guidance")
        return ContextState(
            context_ref=f"ctx-{uuid.uuid4()}",
            session_id=session_id,
            session_generation=self._int(snapshot, "session_generation"),
            world_model_version=self._int(snapshot, "world_model_version"),
            goal_graph_version=self._int(snapshot, "goal_graph_version"),
            control_revision=self._int(snapshot, "control_revision"),
            focus_goal_id=str(graph.get("focus_goal_id") or ""),
            # Backend 在步骤版本为 0 时省略这个字段。
            stage_revision=self._int(graph, "stage_revision", 0),
            step_title=str(guidance.get("title") or "")[:MAX_TITLE_CHARS]
            if isinstance(guidance, dict)
            else "",
        )

    @staticmethod
    def _project(snapshot: dict[str, Any]) -> dict[str, Any]:
        result: dict[str, Any] = {"status": snapshot.get("status")}
        guidance = snapshot.get("guidance")
        if isinstance(guidance, dict):
            keys = (
                "stage_index",
                "stage_count",
                "title",
                "instructions",
                "completion_prompt",
                "awaiting_confirmation",
                "preparation",
            )
            result["guidance"] = {key: guidance[key] for key in keys if guidance.get(key) is not None}
        # Backend 只接受已经做到的步骤作为纠正目标。
        result["correctable_goals"] = [
            {"goal_id": node.get("goal_id"), "state": node.get("state")}
            for node in snapshot["goal_graph"].get("nodes") or []
            if node.get("state") in {"satisfied", "active"}
        ]
        timer = snapshot.get("wait_timer")
        if isinstance(timer, dict):
            keys = ("status", "mode", "step_ref", "started_at", "due_at", "elapsed_at")
            result["wait_timer"] = {key: timer[key] for key in keys if timer.get(key) is not None}
        return result

    @staticmethod
    def _step_speech(context: dict[str, Any], *, full: bool = True) -> str:
        # 最后一步确认后，guidance 仍然保留那一步的内容。
        if context.get("status") == "completed":
            return "所有步骤都已完成。"
        guidance = context.get("guidance") or {}
        if not guidance.get("title"):
            return "当前没有可以朗读的步骤说明。"
        parts = [
            f"现在是第{guidance.get('stage_index')}步，共{guidance.get('stage_count')}步，"
            f"{guidance['title']}"
        ]
        if full:
            parts += [*(guidance.get("instructions") or []), guidance.get("completion_prompt") or ""]
        if context.get("status") == "paused":
            parts.insert(0, "做菜已暂停")
        return "".join(f"{part.rstrip('。')}。" for part in parts if part)

    def _fits(self, result: dict[str, Any]) -> bool:
        raw = json.dumps(result, ensure_ascii=False, separators=(",", ":"))
        return len(raw) <= self.config.max_result_chars

    def _fit(self, result: dict[str, Any], short_speech: str) -> bool:
        """超长时依次去掉次要信息，不改动步骤标题、说明和完成提示。返回是否放得下。"""
        context = result["context"]
        trims = (
            lambda: context.get("guidance", {}).pop("preparation", None),
            lambda: result.update(speech=short_speech),
            lambda: context.pop("wait_timer", None),
            lambda: context.pop("correctable_goals", None),
        )
        for trim in trims:
            if self._fits(result):
                return True
            trim()
        return self._fits(result)

    def _truncate(
        self, result: dict[str, Any], unknown: UnknownAction | None, state: ContextState
    ) -> None:
        """步骤本身就放不下时截短说明，保证引用、状态和标题能返回。"""
        context = result["context"]
        guidance = context.setdefault("guidance", {})
        guidance["title"] = state.step_title
        guidance["completion_prompt"] = str(guidance.get("completion_prompt") or "")[
            :MAX_PROMPT_CHARS
        ]
        result["content_truncated"] = True
        result["speech"] = (
            self._step_speech(context, full=False) + "这一步的内容太长，我没有读全。"
        )
        self._add_previous_action(result, unknown, state)
        instructions = guidance.get("instructions") or []

        def cut(limit: int) -> None:
            guidance["instructions"] = kept = []
            for text in instructions:
                if limit <= 0:
                    break
                kept.append(text[:limit])
                limit -= len(kept[-1])

        low, high = 0, sum(len(text) for text in instructions)
        while low < high:
            middle = (low + high + 1) // 2
            cut(middle)
            if self._fits(result):
                low = middle
            else:
                high = middle - 1
        cut(low)

    # 引用

    def _remember(self, state: ContextState) -> None:
        with self._lock:
            for ref, old in list(self._contexts.items()):
                if old.session_key != state.session_key:
                    del self._contexts[ref]
            self._contexts[state.context_ref] = state
            while len(self._contexts) > MAX_CONTEXTS:
                self._contexts.popitem(last=False)

    def _claim(self, context_ref: str, request_id: str = "") -> tuple[ContextState, bool]:
        """取出引用并登记使用它的请求。用过的引用只能原样重放同一个请求。"""
        with self._lock:
            state = self._contexts.get(context_ref)
            if state is None or state.used_by not in ("", request_id):
                raise BridgeError("CONTEXT_REQUIRED", "请先重新读取当前做菜步骤。", 400, False)
            newly_claimed = bool(request_id) and not state.used_by
            if newly_claimed:
                state.used_by = request_id
            return state, newly_claimed

    # 工具

    def context(self) -> dict[str, Any]:
        deadline = time.monotonic() + self.config.timeout_seconds
        status, payload = self._request(
            "GET", "/api/hardware/v1/cooking-session-assignments/current", deadline
        )
        with self._lock:
            unknown = self._unknown_action
        if status == 204:
            with self._lock:
                self._contexts.clear()
            text = "当前没有进行中的做菜会话。"
            result: dict[str, Any] = {"ok": True, "active": False, "message": text, "speech": text}
            self._add_previous_action(result, unknown, None)
        else:
            assignment = self._data(payload)
            session = assignment.get("session")
            session_id = self._uuid(session.get("session_id") if isinstance(session, dict) else None)
            path = f"/api/hardware/v1/cooking-sessions/{session_id}/control-snapshot"
            if assignment.get("control_snapshot_url") != path:
                raise BridgeError("MEDIA_UNAVAILABLE", "Backend 控制快照地址不符合预期。", 502)
            snapshot = self._data(self._request("GET", path, deadline)[1])
            state = self._state(snapshot, session_id)
            context = self._project(snapshot)
            result = {
                "ok": True,
                "active": True,
                "context_ref": state.context_ref,
                "context": context,
                "speech": self._step_speech(context),
            }
            short = {"speech": self._step_speech(context, full=False)}
            self._add_previous_action(short, unknown, state)
            self._add_previous_action(result, unknown, state)
            if not self._fit(result, short["speech"]):
                self._truncate(result, unknown, state)
            self._remember(state)
        with self._lock:
            if self._unknown_action is unknown:
                self._unknown_action = None
        return result

    @staticmethod
    def _add_previous_action(
        result: dict[str, Any], unknown: UnknownAction | None, current: ContextState | None
    ) -> None:
        if unknown is None:
            return
        changed = current is None or current.position != unknown.state.position
        result["previous_action"] = {
            "action": unknown.action,
            "step": unknown.state.step_title,
            "state_changed": changed,
        }
        outcome = (
            "现在状态已经变化，可能已经生效。"
            if changed
            else "目前状态没有变化，可能没有生效，需要的话请再说一次。"
        )
        result["speech"] = f"刚才的{unknown.label}没有收到结果，{outcome}{result['speech']}"

    def action(self, tool: str, values: dict[str, Any]) -> dict[str, Any]:
        deadline = time.monotonic() + self.config.timeout_seconds
        if tool == "report_observation":
            return self._observe(values, deadline)
        action, confirmation, label = ACTIONS[tool]
        # 同一引用、工具和参数得到同一编号，重试时命中 Backend 的重放。
        canonical = json.dumps({"tool": tool, "values": values}, ensure_ascii=False, sort_keys=True)
        digest = hashlib.sha256(canonical.encode("utf-8")).hexdigest()
        request_id = f"cam-{digest}"
        state, newly_claimed = self._claim(values["context_ref"], request_id)
        payload: dict[str, Any] = {}
        if action in {"confirm_stage", "correct_stage"}:
            payload = {"focus_goal_id": state.focus_goal_id, "stage_revision": state.stage_revision}
        if action == "correct_stage":
            payload["target_goal_id"] = values["target_goal_id"]
        if action == "set_wait_timer":
            payload = {
                "focus_goal_id": state.focus_goal_id,
                "duration_seconds": values["duration_seconds"],
                "mode": "conversational",
            }
        try:
            result = self._send(
                state, action, confirmation, request_id, f"turn-{digest}", payload, deadline
            )
        except BridgeError as exc:
            with self._lock:
                if exc.code == UNKNOWN:
                    self._unknown_action = UnknownAction(state, request_id, action, label)
                elif newly_claimed:
                    state.used_by = ""
            raise
        with self._lock:
            if self._unknown_action and self._unknown_action.request_id == request_id:
                self._unknown_action = None
        return self._action_result(state, action, result, result["replayed"])

    def _action_result(
        self, state: ContextState, action: str, result: dict[str, Any], replayed: bool
    ) -> dict[str, Any]:
        """Backend 已经接受动作，这里的任何问题都不能再变成失败。"""
        common = {"ok": True, "accepted": True, "action": action, "replayed": replayed}
        if replayed:
            text = "这个操作之前已经提交过，我先重新读取当前步骤。"
            return {**common, "reread_required": True, "message": text, "speech": text}
        message = str(result.get("message") or "操作已完成")[:200].rstrip("。") + "。"
        try:
            snapshot = result["session_snapshot"]
            new_state = self._state(snapshot, state.session_id)
            context = self._project(snapshot)
            speech = message
            if action in {"confirm_stage", "correct_stage"}:
                speech += self._step_speech(context)
            full = {
                **common,
                "context_ref": new_state.context_ref,
                "message": message,
                "context": context,
                "speech": speech,
            }
            if not self._fit(full, message):
                raise ValueError("result too long")
            self._remember(new_state)
            return full
        except Exception as exc:
            LOG.warning("accepted action result not usable: %s", type(exc).__name__)
            return {
                **common,
                "reread_required": True,
                "message": message,
                "speech": message + "我再读取一下当前步骤。",
            }

    def _observe(self, values: dict[str, Any], deadline: float) -> dict[str, Any]:
        state, _ = self._claim(values["context_ref"])
        if not self._observation_lock.acquire(timeout=_remaining(deadline)):
            raise BridgeError("MEDIA_UNAVAILABLE", "前一条观察还在提交，这条没有发送。", 504, False)
        try:
            stream = self._observation_stream
            if stream is None or stream[0] != state.session_key:
                stream = (state.session_key, f"vision-{uuid.uuid4()}", 0)
            _, stream_id, accepted = stream
            sequence = accepted + 1
            observation_id = f"{stream_id}-{sequence}-{uuid.uuid4().hex[:8]}"
            payload = {
                "producer_ref": "pineacam-cam-bridge",
                "stream_id": stream_id,
                "stream_sequence": sequence,
                "observation_id": observation_id,
                "source_type": "vision",
                "observed_at": datetime.now(timezone.utc).isoformat().replace("+00:00", "Z"),
                "availability": "available",
                "observable_name": values["observable_name"],
                "observed_value": values["observed_value"],
                "tool_version": f"nomacook-cam-bridge/{__version__}",
                "base_world_model_version": state.world_model_version,
            }
            if "confidence" in values:
                payload["confidence"] = values["confidence"]
            self._observation_stream = stream
            try:
                result = self._send(
                    state,
                    "report_observation",
                    "none",
                    f"cam-{observation_id}",
                    f"turn-{observation_id}",
                    payload,
                    deadline,
                )
            except BridgeError as exc:
                if exc.code == UNKNOWN:
                    self._observation_stream = None
                raise
            self._observation_stream = (state.session_key, stream_id, sequence)
        finally:
            self._observation_lock.release()
        message = str(result.get("message") or "已记录观察")[:200]
        return {
            "ok": True,
            "accepted": True,
            "action": "report_observation",
            "context_ref": state.context_ref,
            "message": message,
            "speech": message,
        }

    def _send(
        self,
        state: ContextState,
        action: str,
        confirmation: str,
        request_id: str,
        input_turn_ref: str,
        payload: dict[str, Any],
        deadline: float,
    ) -> dict[str, Any]:
        body = {
            "contract_version": CONTRACT_VERSION,
            "schema_version": SCHEMA_VERSION,
            "request_id": request_id,
            "session_generation": state.session_generation,
            "base_world_model_version": state.world_model_version,
            "base_goal_graph_version": state.goal_graph_version,
            "base_control_revision": state.control_revision,
            "input_turn_ref": input_turn_ref,
            "action": action,
            "confirmation": confirmation,
            "payload": payload,
        }
        _, response = self._request(
            "POST",
            f"/api/hardware/v1/cooking-sessions/{state.session_id}/cam-actions",
            deadline,
            body=body,
            idempotency_key=request_id,
        )
        result = response.get("data") if response else None
        if not isinstance(result, dict):
            raise _unknown()
        code = result.get("error_code")
        if result.get("accepted") is False and isinstance(code, str) and code:
            raise BridgeError(code, str(result.get("suggestion") or "Backend 拒绝了这个操作。"), 409)
        if (
            result.get("accepted") is not True
            or result.get("request_id") != request_id
            or result.get("action") != action
            or not isinstance(result.get("replayed"), bool)
        ):
            raise _unknown()
        return result
