from __future__ import annotations

from dataclasses import dataclass


_SPEECH = {
    "DEVICE_UNAUTHENTICATED": "设备身份无效，请检查设备令牌。",
    "DEVICE_FORBIDDEN": "设备没有权限访问当前做菜会话。",
    "RESOURCE_NOT_FOUND": "没有找到当前做菜会话。",
    "CONTRACT_INVALID": "工具参数无效，请重新说明操作。",
    "REVISION_CONFLICT": "步骤已变化，请先重新读取当前步骤。",
    "GENERATION_STALE": "做菜会话已更新，请重新读取当前步骤。",
    "IDEMPOTENCY_CONFLICT": "这次操作已经提交过，请查看当前状态。",
    "SESSION_NOT_ACTIVE": "当前做菜会话已经不在进行中。",
    "MEDIA_NOT_ALLOWED": "当前会话不允许此设备操作。",
    "MEDIA_UNAVAILABLE": "做菜服务暂时不可用，请稍后再试。",
    "AUTH_REQUIRED": "设备尚未完成身份认证。",
}


@dataclass
class BridgeError(Exception):
    code: str
    message: str
    status: int = 502
    retryable: bool = False

    def as_result(self, request_id: str = "") -> dict:
        return {
            "ok": False,
            "request_id": request_id,
            "error_code": self.code,
            "message": self.message,
            "speech": _SPEECH.get(self.code, self.message),
            "retryable": self.retryable,
        }


def speech_for(code: str, fallback: str = "") -> str:
    return _SPEECH.get(code, fallback or "做菜服务暂时不可用，请稍后再试。")
