from __future__ import annotations

import json
import urllib.error
import urllib.request
from dataclasses import dataclass
from typing import Any

from .config import Config
from .errors import BridgeError, speech_for
from .schema import CONTRACT_VERSION, SCHEMA_VERSION


@dataclass
class BackendClient:
    config: Config

    def _request(self, method: str, path: str, *, body: dict[str, Any] | None = None, idempotency_key: str = "") -> tuple[int, dict[str, Any] | None]:
        token = self.config.read_token()
        url = self.config.backend_url + path if path.startswith("/") else path
        headers = {"Authorization": f"Bearer {token}", "Accept": "application/json"}
        if body is not None:
            headers["Content-Type"] = "application/json"
        if idempotency_key:
            headers["Idempotency-Key"] = idempotency_key
        request = urllib.request.Request(url, method=method, headers=headers)
        if body is not None:
            request.data = json.dumps(body, ensure_ascii=False, separators=(",", ":")).encode("utf-8")
        try:
            with urllib.request.urlopen(request, timeout=self.config.timeout_seconds) as response:
                raw = response.read(256 * 1024)
                if not raw:
                    return response.status, None
                return response.status, self._decode(raw)
        except urllib.error.HTTPError as exc:
            raw = exc.read(256 * 1024)
            try:
                decoded = self._decode(raw) if raw else None
            except (UnicodeDecodeError, json.JSONDecodeError):
                decoded = None
            raise self._error_from_payload(decoded, exc.code) from exc
        except (urllib.error.URLError, TimeoutError, OSError) as exc:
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
        retryable = status >= 500 or code in {"MEDIA_UNAVAILABLE"}
        return BridgeError(code, suggestion or message, status, retryable)

    @staticmethod
    def _unwrap(payload: dict[str, Any] | None) -> dict[str, Any]:
        if not isinstance(payload, dict):
            raise BridgeError("MEDIA_UNAVAILABLE", "Backend 响应为空。", 502, True)
        data = payload.get("data", payload)
        if not isinstance(data, dict):
            raise BridgeError("MEDIA_UNAVAILABLE", "Backend 响应格式无效。", 502, True)
        return data

    def assignment(self) -> dict[str, Any] | None:
        status, payload = self._request("GET", "/api/hardware/v1/cooking-session-assignments/current")
        if status == 204:
            return None
        if status < 200 or status >= 300:
            raise BridgeError("MEDIA_UNAVAILABLE", "读取做菜派发失败。", status, status >= 500)
        return self._unwrap(payload)

    def context(self) -> dict[str, Any]:
        assignment = self.assignment()
        if assignment is None:
            return {"ok": True, "active": False, "message": "当前没有进行中的做菜会话。", "speech": "当前没有进行中的做菜会话。"}
        session = assignment.get("session")
        if not isinstance(session, dict) or not isinstance(session.get("session_id"), str):
            raise BridgeError("MEDIA_UNAVAILABLE", "Backend 派发响应缺少会话信息。", 502, True)
        session_id = session["session_id"]
        snapshot_path = assignment.get("control_snapshot_url") or f"/api/hardware/v1/cooking-sessions/{session_id}/control-snapshot"
        if not isinstance(snapshot_path, str) or not snapshot_path.startswith("/"):
            raise BridgeError("MEDIA_UNAVAILABLE", "Backend 控制快照地址无效。", 502, True)
        status, payload = self._request("GET", snapshot_path)
        if status < 200 or status >= 300:
            raise BridgeError("MEDIA_UNAVAILABLE", "读取做菜控制快照失败。", status, status >= 500)
        snapshot = self._unwrap(payload)
        return {"ok": True, "active": True, "session_id": session_id, "assignment": assignment, "control_snapshot": snapshot, "speech": "已读取当前做菜步骤。"}

    def action(self, session_id: str, tool: str, values: dict[str, Any]) -> dict[str, Any]:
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
        common = {key: values[key] for key in (
            "request_id", "session_generation", "base_world_model_version", "base_goal_graph_version", "base_control_revision",
        )}
        common.update({"contract_version": CONTRACT_VERSION, "schema_version": SCHEMA_VERSION, "input_turn_ref": values["input_turn_ref"], "action": action, "confirmation": confirmation})
        payload_keys = {
            "submit_step_confirmation": ("focus_goal_id", "stage_revision"),
            "submit_step_correction": ("focus_goal_id", "stage_revision", "target_goal_id"),
            "report_observation": ("producer_ref", "stream_id", "stream_sequence", "observation_id", "source_type", "observed_at", "availability", "unavailable_reason", "evidence_refs", "observable_name", "observed_value", "confidence", "tool_version", "base_world_model_version"),
            "set_wait_timer": ("focus_goal_id", "duration_seconds", "mode"),
        }.get(tool, ())
        common["payload"] = {key: values[key] for key in payload_keys if key in values}
        status, response = self._request("POST", f"/api/hardware/v1/cooking-sessions/{session_id}/cam-actions", body=common, idempotency_key=values["request_id"])
        result = self._unwrap(response)
        if result.get("accepted") is False:
            code = result.get("error_code", "MEDIA_UNAVAILABLE")
            raise BridgeError(code, result.get("suggestion") or result.get("message") or speech_for(code), status)
        result["ok"] = True
        result["speech"] = result.get("message") or "操作已完成。"
        return result
