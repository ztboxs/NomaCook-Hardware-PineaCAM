from __future__ import annotations

from dataclasses import dataclass, field
from typing import Any

# 只说明原因和下一步，不承诺 Bridge 会做什么；动作类失败会在前面加“这次…没有提交”。
_SPEECH = {
    "DEVICE_UNAUTHENTICATED": "设备身份无效，请检查设备令牌。",
    "DEVICE_FORBIDDEN": "设备没有权限访问当前做菜会话。",
    "DEVICE_OFFLINE": "设备当前离线，请检查网络连接。",
    "RESOURCE_NOT_FOUND": "没有找到当前做菜会话。",
    "CONTRACT_INVALID": "工具参数无效，请重新说明操作。",
    "REVISION_CONFLICT": "做菜状态已经变了，需要先重新读取当前步骤。",
    "GENERATION_STALE": "做菜会话已更新，需要先重新读取当前步骤。",
    "IDEMPOTENCY_CONFLICT": "这个请求和之前提交的不一致，需要先重新读取当前步骤。",
    "SESSION_NOT_ACTIVE": "当前状态下不能执行这个操作。",
    "MEDIA_NOT_ALLOWED": "当前会话不允许此设备操作。",
    "TIMER_ALREADY_ACTIVE": "当前已经有等待计时。",
    "TIMER_REVISION_CONFLICT": "计时已经变了。",
    "MEDIA_UNAVAILABLE": "做菜服务暂时不可用。",
    "ACTION_RESULT_UNKNOWN": "操作结果暂不确定，需要先读取当前步骤，确认有没有生效。",
    "CONTEXT_REQUIRED": "请先读取当前做菜步骤。",
    "AUTH_REQUIRED": "设备尚未完成身份认证。",
}


@dataclass
class BridgeError(Exception):
    code: str
    message: str
    status: int = 502
    retryable: bool = False
    # 合并进返回结果的字段，例如重新读取后的 context_ref、context 和 speech。
    extra: dict[str, Any] = field(default_factory=dict, repr=False)
    # Backend 拒绝时随错误返回的最新会话快照，只给 Bridge 内部使用。
    snapshot: Any = field(default=None, repr=False)

    @property
    def speech(self) -> str:
        return _SPEECH.get(self.code, self.message)

    def as_result(self, request_id: str = "") -> dict:
        result = {
            "ok": False,
            "request_id": request_id,
            "error_code": self.code,
            "message": self.message,
            "speech": self.speech,
            "retryable": self.retryable,
            **self.extra,
        }
        # 动作失败时给模型的说明和口播一致，不带 Backend 的“再提交”建议。
        if "speech" in self.extra and "message" not in self.extra:
            result["message"] = result["speech"]
        return result
