from __future__ import annotations

from typing import Any


CONTRACT_VERSION = "nomacook.cam-tools.v1"
SCHEMA_VERSION = "1.0"


def _schema(*, properties: dict[str, Any] | None = None, required: list[str] | None = None) -> dict[str, Any]:
    return {
        "type": "object",
        "additionalProperties": False,
        "properties": properties or {},
        "required": required or [],
    }


_CONTEXT = {"context_ref": {"type": "string", "minLength": 1, "maxLength": 128}}

TOOL_SCHEMAS: dict[str, dict[str, Any]] = {
    "get_cooking_context": _schema(),
    "submit_step_confirmation": _schema(properties=_CONTEXT, required=["context_ref"]),
    "submit_step_correction": _schema(
        properties={**_CONTEXT, "target_goal_id": {"type": "string", "minLength": 1, "maxLength": 128}},
        required=["context_ref", "target_goal_id"],
    ),
    "set_wait_timer": _schema(
        properties={**_CONTEXT, "duration_seconds": {"type": "integer", "minimum": 1, "maximum": 86400}},
        required=["context_ref", "duration_seconds"],
    ),
    "adjust_wait_timer": _schema(
        properties={
            **_CONTEXT,
            "adjustment": {"type": "string", "enum": ["replace", "extend", "reduce"]},
            "duration_seconds": {"type": "integer", "minimum": 1, "maximum": 86400},
        },
        required=["context_ref", "adjustment", "duration_seconds"],
    ),
    "cancel_wait_timer": _schema(properties=_CONTEXT, required=["context_ref"]),
    "wait_for_timer": _schema(),
    "pause_cooking": _schema(properties=_CONTEXT, required=["context_ref"]),
    "resume_cooking": _schema(properties=_CONTEXT, required=["context_ref"]),
    "finish_cooking": _schema(properties=_CONTEXT, required=["context_ref"]),
    "report_observation": _schema(
        properties={
            **_CONTEXT,
            "observable_name": {"type": "string", "minLength": 1, "maxLength": 128},
            "observed_value": {"type": "object"},
            "confidence": {"type": "number", "minimum": 0, "maximum": 1},
        },
        required=["context_ref", "observable_name", "observed_value"],
    ),
}


def validate_tool_input(tool: str, value: Any) -> list[str]:
    schema = TOOL_SCHEMAS.get(tool)
    if schema is None:
        return ["unknown tool"]
    if not isinstance(value, dict):
        return ["input must be an object"]
    errors: list[str] = []
    properties = schema.get("properties", {})
    if schema.get("additionalProperties") is False:
        errors.extend(f"unknown field: {key}" for key in value if key not in properties)
    for name in schema.get("required", []):
        if name not in value:
            errors.append(f"missing field: {name}")
    for name, rule in properties.items():
        if name not in value:
            continue
        item = value[name]
        kind = rule.get("type")
        if kind == "string" and (
            not isinstance(item, str)
            or len(item) < rule.get("minLength", 0)
            or len(item) > rule.get("maxLength", 10**9)
            or item != item.strip()
        ):
            errors.append(f"invalid field: {name}")
        elif kind == "integer" and (
            not isinstance(item, int)
            or isinstance(item, bool)
            or item < rule.get("minimum", -10**30)
            or item > rule.get("maximum", 10**30)
        ):
            errors.append(f"invalid field: {name}")
        elif kind == "number" and (
            not isinstance(item, (int, float))
            or isinstance(item, bool)
            or item < rule.get("minimum", -10**30)
            or item > rule.get("maximum", 10**30)
        ):
            errors.append(f"invalid field: {name}")
        elif kind == "object" and not isinstance(item, dict):
            errors.append(f"invalid field: {name}")
        if "const" in rule and item != rule["const"]:
            errors.append(f"invalid field: {name}")
        if "enum" in rule and item not in rule["enum"]:
            errors.append(f"invalid field: {name}")
    return errors
