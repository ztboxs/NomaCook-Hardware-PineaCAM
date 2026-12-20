from __future__ import annotations

from datetime import datetime
from typing import Any


CONTRACT_VERSION = "nomacook.cam-tools.v1"
SCHEMA_VERSION = "1.0"

COMMON = {
    "type": "object",
    "additionalProperties": False,
    "required": [
        "session_id", "request_id", "input_turn_ref", "session_generation",
        "base_world_model_version", "base_goal_graph_version", "base_control_revision",
    ],
    "properties": {
        "session_id": {"type": "string", "minLength": 1, "maxLength": 128},
        "request_id": {"type": "string", "minLength": 1, "maxLength": 128},
        "input_turn_ref": {"type": "string", "minLength": 1, "maxLength": 128},
        "session_generation": {"type": "integer", "minimum": 1},
        "base_world_model_version": {"type": "integer", "minimum": 0},
        "base_goal_graph_version": {"type": "integer", "minimum": 0},
        "base_control_revision": {"type": "integer", "minimum": 0},
    },
}


def _schema(*, extra: dict[str, Any] | None = None, required_extra: list[str] | None = None) -> dict[str, Any]:
    result = {**COMMON, "properties": {**COMMON["properties"], **(extra or {})}}
    result["required"] = COMMON["required"] + (required_extra or [])
    return result


TOOL_SCHEMAS: dict[str, dict[str, Any]] = {
    "get_cooking_context": {
        "type": "object", "additionalProperties": False, "properties": {},
    },
    "submit_step_confirmation": _schema(
        extra={
            "focus_goal_id": {"type": "string", "minLength": 1, "maxLength": 128},
            "stage_revision": {"type": "integer", "minimum": 0},
        }, required_extra=["focus_goal_id", "stage_revision"],
    ),
    "submit_step_correction": _schema(
        extra={
            "focus_goal_id": {"type": "string", "minLength": 1, "maxLength": 128},
            "stage_revision": {"type": "integer", "minimum": 0},
            "target_goal_id": {"type": "string", "minLength": 1, "maxLength": 128},
        }, required_extra=["focus_goal_id", "stage_revision", "target_goal_id"],
    ),
    "set_wait_timer": _schema(
        extra={
            "focus_goal_id": {"type": "string", "minLength": 1, "maxLength": 128},
            "duration_seconds": {"type": "integer", "minimum": 1, "maximum": 86400},
            "mode": {"const": "conversation"},
        }, required_extra=["focus_goal_id", "duration_seconds", "mode"],
    ),
    "pause_cooking": _schema(),
    "resume_cooking": _schema(),
    "finish_cooking": _schema(),
    "report_observation": _schema(
        extra={
            "producer_ref": {"type": "string", "minLength": 1, "maxLength": 128},
            "stream_id": {"type": "string", "minLength": 1, "maxLength": 128},
            "stream_sequence": {"type": "integer", "minimum": 1},
            "observation_id": {"type": "string", "minLength": 1, "maxLength": 128},
            "source_type": {"type": "string", "minLength": 1},
            "observed_at": {"type": "string", "format": "date-time"},
            "availability": {"type": "string", "minLength": 1},
            "unavailable_reason": {"type": "string"},
            "evidence_refs": {"type": "array", "items": {"type": "string"}},
            "observable_name": {"type": "string", "minLength": 1, "maxLength": 128},
            "observed_value": {"type": "object"},
            "confidence": {"type": "number", "minimum": 0, "maximum": 1},
            "tool_version": {"type": "string", "minLength": 1, "maxLength": 128},
        },
        required_extra=[
            "producer_ref", "stream_id", "stream_sequence", "observation_id", "source_type",
            "observed_at", "availability", "observable_name", "observed_value", "tool_version",
        ],
    ),
}


def validate_tool_input(tool: str, value: Any) -> list[str]:
    schema = TOOL_SCHEMAS.get(tool)
    if schema is None:
        return ["unknown tool"]
    if not isinstance(value, dict):
        return ["input must be an object"]
    errors: list[str] = []
    if schema.get("additionalProperties") is False:
        errors.extend(f"unknown field: {key}" for key in value if key not in schema.get("properties", {}))
    for name in schema.get("required", []):
        if name not in value:
            errors.append(f"missing field: {name}")
    for name, rule in schema.get("properties", {}).items():
        if name not in value:
            continue
        item = value[name]
        kind = rule.get("type")
        if kind == "string" and (not isinstance(item, str) or len(item) < rule.get("minLength", 0) or len(item) > rule.get("maxLength", 10**9) or (item != item.strip() and name != "observed_at")):
            errors.append(f"invalid field: {name}")
        elif kind == "string" and rule.get("format") == "date-time":
            try:
                datetime.fromisoformat(item.replace("Z", "+00:00"))
            except (TypeError, ValueError):
                errors.append(f"invalid field: {name}")
        elif kind == "integer" and (not isinstance(item, int) or isinstance(item, bool) or item < rule.get("minimum", -10**30) or item > rule.get("maximum", 10**30)):
            errors.append(f"invalid field: {name}")
        elif kind == "number" and (not isinstance(item, (int, float)) or isinstance(item, bool) or item < rule.get("minimum", -10**30) or item > rule.get("maximum", 10**30)):
            errors.append(f"invalid field: {name}")
        elif kind == "object" and not isinstance(item, dict):
            errors.append(f"invalid field: {name}")
        elif kind == "array" and not isinstance(item, list):
            errors.append(f"invalid field: {name}")
        if "const" in rule and item != rule["const"]:
            errors.append(f"invalid field: {name}")
    return errors
