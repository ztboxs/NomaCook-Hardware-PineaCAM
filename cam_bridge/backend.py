from __future__ import annotations

import hashlib
import json
import threading
import time
import urllib.error
import urllib.request
import uuid
from dataclasses import dataclass
from datetime import datetime, timezone
from typing import Any

from .config import Config
from .errors import BridgeError, speech_for
from .schema import CONTRACT_VERSION, SCHEMA_VERSION


class _NoRedirect(urllib.request.HTTPRedirectHandler):
    def redirect_request(self, req, fp, code, msg, headers, newurl):  # type: ignore[no-untyped-def]
        return None


@dataclass
class ContextState:
    context_ref: str
    session_id: str
    session_generation: int
    world_model_version: int
    goal_graph_version: int
    control_revision: int
    focus_goal_id: str
    stage_revision: int
    snapshot: dict[str, Any]


class BackendClient:
    def __init__(self, config: Config) -> None:
        self.config = config
        self._contexts: dict[str, ContextState] = {}
        self._context_lock = threading.RLock()
        self._observation_lock = threading.Lock()
        self._stream_id = f"vision-{uuid.uuid4()}"
        self._stream_sequence = 0
        self._pending_observation: tuple[str, dict[str, Any]] | None = None
        self._completed_observations: dict[str, dict[str, Any]] = {}
        self._opener = urllib.request.build_opener(_NoRedirect)

    def _request(
        self,
        method: str,
        path: str,
        *,
        body: dict[str, Any] | None = None,
        idempotency_key: str = "",
        mutation: bool = False,
        deadline: float | None = None,
    ) -> tuple[int, dict[str, Any] | None]:
        token = self.config.read_token()
        if not path.startswith("/"):
            raise BridgeError("MEDIA_UNAVAILABLE", "Backend 路径无效。", 502)
        remaining = self.config.timeout_seconds if deadline is None else min(self.config.timeout_seconds, deadline - time.monotonic())
        if remaining <= 0:
            raise BridgeError("MEDIA_UNAVAILABLE", "读取当前步骤超时。", 504, True)
        headers = {"Authorization": f"Bearer {token}", "Accept": "application/json"}
        if body is not None:
            headers["Content-Type"] = "application/json"
        if idempotency_key:
            headers["Idempotency-Key"] = idempotency_key
        request = urllib.request.Request(self.config.backend_url + path, method=method, headers=headers)
        if body is not None:
            request.data = json.dumps(body, ensure_ascii=False, separators=(",", ":")).encode("utf-8")
        try:
            with self._opener.open(request, timeout=remaining) as response:
                raw = response.read(256 * 1024)
                if not raw:
                    return response.status, None
                return response.status, self._decode(raw)
        except urllib.error.HTTPError as exc:
            if 300 <= exc.code < 400:
                raise BridgeError("MEDIA_UNAVAILABLE", "Backend 禁止重定向。", 502, False) from exc
            raw = exc.read(256 * 1024)
            try:
                decoded = self._decode(raw) if raw else None
            except (UnicodeDecodeError, json.JSONDecodeError):
                decoded = None
            raise self._error_from_payload(decoded, exc.code) from exc
        except (urllib.error.URLError, TimeoutError, OSError) as exc:
            if mutation:
                raise BridgeError("ACTION_RESULT_UNKNOWN", "动作请求超时，结果暂不确定。", 504, False) from exc
            raise BridgeError("MEDIA_UNAVAILABLE", "Backend 请求超时或网络不可用。", 504, True) from exc
        except json.JSONDecodeError as exc:
            raise BridgeError("MEDIA_UNAVAILABLE", "Backend 返回了无效响应。", 502, True) from exc

    @staticmethod
    def _decode(raw: bytes) -> dict[str, Any]:
        value = json.loads(raw.decode("utf-8"))
        if not isinstance(value, dict):
            raise json.JSONDecodeError("object expected", raw.decode("utf-8"), 0)
        return value

    @staticmethod
    def _error_from_payload(payload: dict[str, Any] | None, status: int) -> BridgeError:
        data = payload.get("data") if isinstance(payload, dict) else None
        error = payload.get("error") if isinstance(payload, dict) else None
        source = data if isinstance(data, dict) and data.get("accepted") is False else error
        code = source.get("error_code") if isinstance(source, dict) else None
        if not code and isinstance(source, dict):
            code = source.get("code")
        if not isinstance(code, str):
            code = {401: "DEVICE_UNAUTHENTICATED", 403: "DEVICE_FORBIDDEN", 404: "RESOURCE_NOT_FOUND"}.get(status, "MEDIA_UNAVAILABLE")
        message = source.get("message") if isinstance(source, dict) else "Backend 请求被拒绝。"
        suggestion = source.get("suggestion") if isinstance(source, dict) else ""
        return BridgeError(code, suggestion or message, status, False)

    @staticmethod
    def _data(payload: dict[str, Any] | None) -> dict[str, Any]:
        if not isinstance(payload, dict) or not isinstance(payload.get("data"), dict):
            raise BridgeError("MEDIA_UNAVAILABLE", "Backend 响应缺少 data。", 502, True)
        return payload["data"]

    @staticmethod
    def _uuid(value: Any, field: str) -> str:
        if not isinstance(value, str):
            raise BridgeError("MEDIA_UNAVAILABLE", f"Backend {field} 无效。", 502, True)
        try:
            return str(uuid.UUID(value))
        except ValueError as exc:
            raise BridgeError("MEDIA_UNAVAILABLE", f"Backend {field} 无效。", 502, True) from exc

    @staticmethod
    def _int(data: dict[str, Any], key: str, fallback: int | None = None) -> int:
        value = data.get(key, fallback)
        if not isinstance(value, int) or isinstance(value, bool) or value < 0:
            raise BridgeError("MEDIA_UNAVAILABLE", f"Backend 缺少有效的 {key}。", 502, True)
        return value

    @staticmethod
    def _nested(data: dict[str, Any], parent: str, key: str, fallback: Any = None) -> Any:
        nested = data.get(parent)
        return nested.get(key, fallback) if isinstance(nested, dict) else fallback

    def assignment(self, *, deadline: float | None = None) -> dict[str, Any] | None:
        status, payload = self._request("GET", "/api/hardware/v1/cooking-session-assignments/current", deadline=deadline)
        if status == 204:
            return None
        if status < 200 or status >= 300:
            raise BridgeError("MEDIA_UNAVAILABLE", "读取做菜派发失败。", status, False)
        return self._data(payload)

    def _compact_snapshot(self, snapshot: dict[str, Any]) -> dict[str, Any]:
        goal_graph = snapshot.get("goal_graph") if isinstance(snapshot.get("goal_graph"), dict) else {}
        current_step = snapshot.get("current_step")
        if not isinstance(current_step, dict):
            current_step = snapshot.get("step") if isinstance(snapshot.get("step"), dict) else {}
        compact_step = {
            key: current_step[key]
            for key in ("id", "goal_id", "title", "name", "description", "completion_prompt", "status")
            if key in current_step and isinstance(current_step[key], (str, int, float, bool))
        }
        result: dict[str, Any] = {
            "status": snapshot.get("status"),
            "current_step": compact_step,
            "focus_goal_id": snapshot.get("focus_goal_id", goal_graph.get("focus_goal_id")),
            "stage_revision": snapshot.get("stage_revision", goal_graph.get("stage_revision", 0)),
        }
        for key in ("wait_timer", "timer", "allowed_controls", "commands"):
            if key in snapshot and isinstance(snapshot[key], (dict, list)):
                result[key] = snapshot[key]
        return {key: value for key, value in result.items() if value is not None}

    def context(self) -> dict[str, Any]:
        deadline = time.monotonic() + self.config.context_timeout_seconds
        assignment = self.assignment(deadline=deadline)
        if assignment is None:
            return {"ok": True, "active": False, "message": "当前没有进行中的做菜会话。", "speech": "当前没有进行中的做菜会话。"}
        session = assignment.get("session")
        if not isinstance(session, dict):
            raise BridgeError("MEDIA_UNAVAILABLE", "Backend 派发响应缺少会话信息。", 502, True)
        session_id = self._uuid(session.get("session_id"), "session_id")
        expected_path = f"/api/hardware/v1/cooking-sessions/{session_id}/control-snapshot"
        snapshot_path = assignment.get("control_snapshot_url")
        if snapshot_path != expected_path:
            raise BridgeError("MEDIA_UNAVAILABLE", "Backend 控制快照地址不符合预期。", 502, True)
        status, payload = self._request("GET", snapshot_path, deadline=deadline)
        if status < 200 or status >= 300:
            raise BridgeError("MEDIA_UNAVAILABLE", "读取做菜控制快照失败。", status, False)
        snapshot = self._data(payload)
        returned_session = snapshot.get("session_id")
        if returned_session is not None and self._uuid(returned_session, "session_id") != session_id:
            raise BridgeError("MEDIA_UNAVAILABLE", "Backend 会话引用不一致。", 502, True)
        state = ContextState(
            context_ref=f"ctx-{uuid.uuid4()}",
            session_id=session_id,
            session_generation=self._int(snapshot, "session_generation", session.get("session_generation", 1)),
            world_model_version=self._int(snapshot, "world_model_version"),
            goal_graph_version=self._int(snapshot, "goal_graph_version"),
            control_revision=self._int(snapshot, "control_revision"),
            focus_goal_id=str(snapshot.get("focus_goal_id", self._nested(snapshot, "goal_graph", "focus_goal_id", ""))),
            stage_revision=int(snapshot.get("stage_revision", self._nested(snapshot, "goal_graph", "stage_revision", 0)) or 0),
            snapshot=snapshot,
        )
        with self._context_lock:
            self._contexts[state.context_ref] = state
        result = {
            "ok": True,
            "active": True,
            "context_ref": state.context_ref,
            "session_generation": state.session_generation,
            "base_world_model_version": state.world_model_version,
            "base_goal_graph_version": state.goal_graph_version,
            "base_control_revision": state.control_revision,
            "focus_goal_id": state.focus_goal_id,
            "stage_revision": state.stage_revision,
            "context": self._compact_snapshot(snapshot),
            "speech": "已读取当前做菜步骤。",
        }
        return self._fit_result(result)

    def _get_context(self, context_ref: str) -> ContextState:
        with self._context_lock:
            state = self._contexts.get(context_ref)
        if state is None:
            raise BridgeError("CONTEXT_REQUIRED", "请先重新读取当前做菜步骤。", 400, False)
        return state

    @staticmethod
    def _stable_ids(context_ref: str, tool: str, business: dict[str, Any]) -> tuple[str, str]:
        canonical = json.dumps({"context_ref": context_ref, "tool": tool, "business": business}, ensure_ascii=False, sort_keys=True, separators=(",", ":"))
        digest = hashlib.sha256(canonical.encode("utf-8")).hexdigest()
        return f"cam-{digest}", f"turn-{digest}"

    def _fit_result(self, result: dict[str, Any]) -> dict[str, Any]:
        raw = json.dumps(result, ensure_ascii=False, separators=(",", ":"))
        if len(raw) <= self.config.max_result_chars:
            return result
        context = result.get("context")
        if isinstance(context, dict):
            context.pop("commands", None)
            context.pop("allowed_controls", None)
            step = context.get("current_step")
            if isinstance(step, dict):
                step.pop("description", None)
                step.pop("completion_prompt", None)
        raw = json.dumps(result, ensure_ascii=False, separators=(",", ":"))
        if len(raw) > self.config.max_result_chars:
            raise BridgeError("MEDIA_UNAVAILABLE", "Backend 上下文过大，无法安全返回。", 502, False)
        return result

    def action(self, tool: str, values: dict[str, Any]) -> dict[str, Any]:
        state = self._get_context(values["context_ref"])
        action_map = {
            "submit_step_confirmation": ("confirm_stage", "explicit"),
            "submit_step_correction": ("correct_stage", "explicit"),
            "report_observation": ("report_observation", "none"),
            "set_wait_timer": ("set_wait_timer", "explicit"),
            "pause_cooking": ("pause", "none"),
            "resume_cooking": ("resume", "none"),
            "finish_cooking": ("finish", "explicit"),
        }
        action, confirmation = action_map[tool]
        business = {key: value for key, value in values.items() if key != "context_ref"}
        request_id, input_turn_ref = self._stable_ids(state.context_ref, tool, business)
        common = {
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
        }
        if tool == "report_observation":
            return self._observation_action(state, tool, values, common)
        payload = {"focus_goal_id": state.focus_goal_id, "stage_revision": state.stage_revision} if tool in {"submit_step_confirmation", "submit_step_correction"} else {}
        if tool == "submit_step_correction":
            payload["target_goal_id"] = values["target_goal_id"]
        if tool == "set_wait_timer":
            payload = {"focus_goal_id": state.focus_goal_id, "duration_seconds": values["duration_seconds"], "mode": "conversational"}
        return self._send_action(state, tool, common | {"payload": payload}, request_id)

    def _observation_action(self, state: ContextState, tool: str, values: dict[str, Any], common: dict[str, Any]) -> dict[str, Any]:
        business = {key: value for key, value in values.items() if key != "context_ref"}
        observation_key = json.dumps({"context_ref": state.context_ref, "business": business}, ensure_ascii=False, sort_keys=True, separators=(",", ":"))
        with self._observation_lock:
            if observation_key in self._completed_observations:
                return self._completed_observations[observation_key]
            if self._pending_observation is not None and self._pending_observation[0] != observation_key:
                raise BridgeError("ACTION_RESULT_UNKNOWN", "上一条观察结果暂不确定，请重试相同观察。", 409, False)
            if self._pending_observation is None:
                sequence = self._stream_sequence + 1
                metadata = {"sequence": sequence, "observation_id": f"{self._stream_id}-{sequence}", "observed_at": datetime.now(timezone.utc).isoformat().replace("+00:00", "Z")}
                self._pending_observation = (observation_key, metadata)
            metadata = self._pending_observation[1]
            payload = {
                "producer_ref": "pineacam-cam-bridge",
                "stream_id": self._stream_id,
                "stream_sequence": metadata["sequence"],
                "observation_id": metadata["observation_id"],
                "source_type": "vision",
                "observed_at": metadata["observed_at"],
                "availability": values["availability"],
                "observable_name": values["observable_name"],
                "observed_value": values["observed_value"],
                "tool_version": values["tool_version"],
                "base_world_model_version": state.world_model_version,
            }
            for key in ("unavailable_reason", "evidence_refs", "confidence"):
                if key in values:
                    payload[key] = values[key]
            result = self._send_action(state, tool, common | {"payload": payload}, common["request_id"])
            self._stream_sequence = metadata["sequence"]
            self._pending_observation = None
            self._completed_observations[observation_key] = result
            return result

    def _send_action(self, state: ContextState, tool: str, body: dict[str, Any], request_id: str) -> dict[str, Any]:
        status, response = self._request(
            "POST",
            f"/api/hardware/v1/cooking-sessions/{state.session_id}/cam-actions",
            body=body,
            idempotency_key=request_id,
            mutation=True,
        )
        result = self._data(response)
        if result.get("accepted") is False:
            code = result.get("error_code") if isinstance(result.get("error_code"), str) else "MEDIA_UNAVAILABLE"
            raise BridgeError(code, result.get("suggestion") or result.get("message") or speech_for(code), status, False)
        if result.get("accepted") is not True or result.get("request_id") != request_id or result.get("action") != body["action"]:
            raise BridgeError("MEDIA_UNAVAILABLE", "Backend 动作响应不完整。", 502, False)
        returned_snapshot = result.get("session_snapshot")
        if isinstance(returned_snapshot, dict) and returned_snapshot.get("session_id") is not None:
            if self._uuid(returned_snapshot.get("session_id"), "session_id") != state.session_id:
                raise BridgeError("MEDIA_UNAVAILABLE", "Backend 动作会话引用不一致。", 502, False)
        compact = {
            "ok": True,
            "accepted": True,
            "context_ref": state.context_ref,
            "request_id": request_id,
            "action": body["action"],
            "replayed": bool(result.get("replayed", False)),
            "message": result.get("message", "操作已完成。"),
            "speech": result.get("message", "操作已完成。"),
            "session_generation": state.session_generation,
            "base_world_model_version": state.world_model_version,
            "base_goal_graph_version": state.goal_graph_version,
            "base_control_revision": state.control_revision,
        }
        if isinstance(result.get("session_snapshot"), dict):
            compact["context"] = self._compact_snapshot(result["session_snapshot"])
        return self._fit_result(compact)
