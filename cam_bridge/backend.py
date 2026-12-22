from __future__ import annotations

import copy
import hashlib
import http.client
import json
import logging
import threading
import time
import uuid
from collections import OrderedDict
from dataclasses import dataclass, field, replace
from datetime import datetime, timezone
from typing import Any, Callable

from . import __version__
from .config import Config
from .errors import BridgeError
from .schema import CONTRACT_VERSION, SCHEMA_VERSION
from .transport import NotSent, decode, remaining, send

LOG = logging.getLogger("nomacook.cam_bridge")

MAX_CONTEXTS = 16
MAX_TITLE_CHARS = 200
MAX_PROMPT_CHARS = 500
UNKNOWN = "ACTION_RESULT_UNKNOWN"
CONFLICT = "REVISION_CONFLICT"
STALE = "GENERATION_STALE"
NOT_ACTIVE = "SESSION_NOT_ACTIVE"
TIMER_CONFLICT = "TIMER_REVISION_CONFLICT"
# 冲突后自动重新提交的前提：除控制版本（和计时）外，这些字段都没有变化。
SAME_STEP_FIELDS = (
    "session_generation",
    "world_model_version",
    "goal_graph_version",
    "focus_goal_id",
    "stage_revision",
    "status",
)
# 模型可能忘了去等计时，在返回里明确写出下一步。
WAIT_NEXT = "现在就调用 wait_for_timer，到点后由它提醒用户。"
# 动作接口会用 5xx 返回的明确拒绝。其余 5xx 都无法确定动作是否已经生效。
REJECTED_5XX = {"DEVICE_OFFLINE"}

# 工具名 -> (Backend 动作, confirmation, 口播里的叫法)
ACTIONS = {
    "submit_step_confirmation": ("confirm_stage", "explicit", "确认步骤"),
    "submit_step_correction": ("correct_stage", "explicit", "纠正步骤"),
    "set_wait_timer": ("set_wait_timer", "explicit", "设置计时"),
    "adjust_wait_timer": ("adjust_wait_timer", "explicit", "修改计时"),
    "cancel_wait_timer": ("cancel_wait_timer", "explicit", "取消计时"),
    "pause_cooking": ("pause", "none", "暂停"),
    "resume_cooking": ("resume", "none", "继续"),
    "finish_cooking": ("finish", "explicit", "结束做菜"),
}

# 改已有计时的动作 -> 成功时说的话。不说「改好了」：从喇叭回到麦克风，会被当成用户确认。
TIMER_EDITS = {"adjust_wait_timer": "计时已经改了", "cancel_wait_timer": "计时取消了"}

# 屏幕按钮 -> 语音工具。触摸和语音走同一条提交路径。
TOUCH_TOOLS = {
    "pause": "pause_cooking",
    "resume": "resume_cooking",
    "confirm": "submit_step_confirmation",
    "previous": "submit_step_correction",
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
    status: str = ""
    used_by: str = ""
    # 菜谱顺序里的上一步，做过才有。屏幕「上一步」的纠正目标。
    previous_goal_id: str = ""
    # 当前步骤还要提醒的计时，没有时编号为空。改时和取消针对的就是它，不会改到后来的计时。
    timer_id: str = ""
    timer_revision: Any = None
    timer_status: str = ""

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


@dataclass(frozen=True)
class Known:
    """最后一次成功拿到的状态，读取和动作的返回都算；读取失败不影响它。state 为空表示没有会话。"""

    seq: int = 0
    state: ContextState | None = None
    snapshot: dict[str, Any] = field(default_factory=dict)


@dataclass
class UnknownAction:
    state: ContextState
    request_id: str
    action: str
    label: str


@dataclass
class Flight:
    """正在执行的一次动作。相同请求同时到达时，只由第一条执行。"""

    done: threading.Event = field(default_factory=threading.Event)
    result: dict[str, Any] | None = None
    error: BridgeError | None = None


def active_timer(snapshot: dict[str, Any]) -> dict[str, Any] | None:
    """还要提醒的计时，没有就返回 None。"""
    timer = snapshot.get("wait_timer")
    # 到点后才取消（或已换步）的计时，Backend 仍记 elapsed，只把 reminder_active 置 false：不再提醒。
    if (
        not isinstance(timer, dict)
        or timer.get("status") not in {"scheduled", "elapsed"}
        or timer.get("reminder_active") is False
    ):
        return None
    return timer


def time_is_up(context_ref: str) -> BridgeError:
    """到点后再减时间：不提交。Backend 会接受并把计时版本加 1，等于再提醒一次。"""
    text = "时间已经到了。"
    extra = {"speech": text, "context_ref": context_ref, "reread_required": False}
    return BridgeError("TIMER_ELAPSED", text, 409, extra=extra)


def _unknown() -> BridgeError:
    return BridgeError(UNKNOWN, "没有收到可信的动作结果，动作可能已经生效。", 504, False)


def _invalid(message: str) -> BridgeError:
    return BridgeError("MEDIA_UNAVAILABLE", message, 502, True)


# “没有进行中的会话”在读取先后判断里的位置。
NO_SESSION = ("", 0)


class BackendClient:
    def __init__(self, config: Config) -> None:
        self.config = config
        self._lock = threading.Lock()
        self._contexts: OrderedDict[str, ContextState] = OrderedDict()
        # 最近从 Backend 读到的 (会话, 会话代数) 和读取序号，语音读取和后台拉取都会更新。
        # 同一会话的代数只增不减；换会话时按读取开始的先后，晚到的旧读取不覆盖。
        self._latest_key: tuple[str, int] | None = None
        self._latest_seq = 0
        self._seq = 0
        self._known = Known()
        self._unknown_action: UnknownAction | None = None
        self._flights: dict[str, Flight] = {}
        # 由 TimerWaiter 接上：按一份快照给出 (剩余时间的说法, 附带的剩余秒数和 next_step)。
        # 说法为 None 表示没有计时，为空表示说不出还剩多久。
        self.timer_view: Callable[[ContextState, dict[str, Any]], tuple[str | None, dict[str, Any]]] = (
            lambda _state, _snapshot: (None, {})
        )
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
        action: str = "",
    ) -> tuple[int, dict[str, Any] | None]:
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
        try:
            status, raw = send(self.config.backend_url, method, path, headers, data, deadline)
        except NotSent as exc:
            raise BridgeError("MEDIA_UNAVAILABLE", "无法连接 Backend。", 504, True) from exc
        except (OSError, http.client.HTTPException) as exc:
            if mutation:
                raise _unknown() from exc
            raise BridgeError(
                "MEDIA_UNAVAILABLE", "Backend 请求超时或网络不可用。", 504, True
            ) from exc
        if 300 <= status < 400:
            raise BridgeError("MEDIA_UNAVAILABLE", "Backend 禁止重定向。", 502, False)
        payload = decode(raw)
        if status >= 400:
            raise self._http_error(payload, status, mutation, idempotency_key, action)
        return status, payload

    @staticmethod
    def _foreign(receipt: dict[str, Any], request_id: str, action: str) -> bool:
        """拒绝回执明确写着别的请求或动作。Backend 早期失败时这两个字段为空。"""
        return bool(
            (receipt.get("request_id") and receipt.get("request_id") != request_id)
            or (receipt.get("action") and receipt.get("action") != action)
        )

    @classmethod
    def _http_error(
        cls,
        payload: dict[str, Any] | None,
        status: int,
        mutation: bool,
        request_id: str = "",
        action: str = "",
    ) -> BridgeError:
        payload = payload or {}
        data, error = payload.get("data"), payload.get("error")
        source = data if isinstance(data, dict) and data.get("accepted") is False else error
        source = source if isinstance(source, dict) else {}
        if mutation and source is data and cls._foreign(data, request_id, action):
            return _unknown()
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
        snapshot = data.get("session_snapshot") if source is data else None
        return BridgeError(code, message, status, False, snapshot=snapshot)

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
        timer = active_timer(snapshot) or {}
        if timer.get("step_ref") != graph.get("focus_goal_id"):
            timer = {}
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
            status=str(snapshot.get("status") or ""),
            previous_goal_id=self._previous_goal(graph),
            timer_id=str(timer.get("timer_id") or ""),
            timer_revision=timer.get("timer_revision"),
            timer_status=str(timer.get("status") or ""),
        )

    @staticmethod
    def _previous_goal(graph: dict[str, Any]) -> str:
        """goal_graph.nodes 按菜谱顺序排。Backend 只接受已经做到的步骤作为纠正目标。"""
        before: dict[str, Any] = {}
        for node in graph.get("nodes") or []:
            if node.get("goal_id") == graph.get("focus_goal_id"):
                return str(before.get("goal_id") or "") if before.get("state") in {"satisfied", "active"} else ""
            before = node
        return ""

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
        if context.get("status") == "forced_stopped":
            return "这次做菜已经结束。"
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
            parts.insert(0, "做菜现在是暂停状态")
        if context.get("status") == "ready":
            parts.insert(0, "做菜还没开始，请先在手机上点开始")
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
        self,
        result: dict[str, Any],
        unknown: UnknownAction | None,
        state: ContextState,
        prefix: str = "",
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
            prefix + self._step_speech(context, full=False) + "这一步的内容太长，我没有读全。"
        )
        self._add_previous_action(result, unknown, state)
        if "message" in result:
            result["message"] = result["speech"]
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

    def next_read(self) -> int:
        """读取开始前取一个序号，读完登记时用来判断先后。"""
        with self._lock:
            self._seq += 1
            return self._seq

    def observe(self, state: ContextState, seq: int) -> None:
        """后台拉取读到的会话和代数。只用来判断屏幕点按时显示的状态是否已经过时。"""
        with self._lock:
            self._note(state.session_key, seq)

    def record(self, seq: int, state: ContextState | None, snapshot: dict[str, Any] | None) -> None:
        """登记一次成功拿到的状态。同一会话的控制版本只增不减，按它排先后；其余按开始读取的先后。"""
        with self._lock:
            old = self._known
            order, latest = (seq,), (old.seq,)
            if state is not None and old.state is not None and state.session_id == old.state.session_id:
                order, latest = (state.control_revision, seq), (old.state.control_revision, old.seq)
            if order >= latest:
                self._known = Known(seq, state, snapshot or {})

    def known(self) -> Known:
        with self._lock:
            return self._known

    def _note(self, key: tuple[str, int], seq: int) -> bool:
        """登记读到的 (会话, 代数)。比已知的旧（同会话代数更小，或换会话但读得更早）时返回 False。调用方持锁。"""
        latest = self._latest_key
        if latest is not None:
            if key[0] == latest[0]:
                if key[1] < latest[1]:
                    return False
            elif seq < self._latest_seq:
                return False
        self._latest_key = key
        self._latest_seq = max(seq, self._latest_seq)
        return True

    def _remember(self, state: ContextState, seq: int | None = None) -> None:
        with self._lock:
            if seq is None:
                self._seq += 1
                seq = self._seq
            if not self._note(state.session_key, seq):
                # 晚到的旧状态：只登记它自己的引用（之后按冲突如实处理），不清掉更新的引用。
                self._contexts[state.context_ref] = state
                while len(self._contexts) > MAX_CONTEXTS:
                    self._contexts.popitem(last=False)
                return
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

    def unused(self, context_ref: str) -> ContextState | None:
        """还没被任何请求用过的引用。只看不登记。"""
        with self._lock:
            state = self._contexts.get(context_ref)
            return state if state is not None and not state.used_by else None

    # 工具

    def read_session(self, deadline: float) -> tuple[str, dict[str, Any]] | None:
        """读取当前会话的控制快照，没有进行中的会话时返回 None。不改动引用和未知动作记录。"""
        status, payload = self._request(
            "GET", "/api/hardware/v1/cooking-session-assignments/current", deadline
        )
        if status == 204:
            return None
        assignment = self._data(payload)
        session = assignment.get("session")
        session_id = self._uuid(session.get("session_id") if isinstance(session, dict) else None)
        path = f"/api/hardware/v1/cooking-sessions/{session_id}/control-snapshot"
        if assignment.get("control_snapshot_url") != path:
            raise BridgeError("MEDIA_UNAVAILABLE", "Backend 控制快照地址不符合预期。", 502)
        return session_id, self.read_snapshot(session_id, deadline)

    def read_snapshot(self, session_id: str, deadline: float) -> dict[str, Any]:
        path = f"/api/hardware/v1/cooking-sessions/{session_id}/control-snapshot"
        return self._data(self._request("GET", path, deadline)[1])

    def state_of(self, snapshot: dict[str, Any], session_id: str) -> ContextState:
        return self._state(snapshot, session_id)

    def context(self) -> dict[str, Any]:
        deadline = time.monotonic() + self.config.timeout_seconds
        seq = self.next_read()
        found = self.read_session(deadline)
        with self._lock:
            unknown = self._unknown_action
        if found is None:
            self.record(seq, None, None)
            with self._lock:
                # 比已知的读数旧（读完前别的线程已读到新会话）就不清，免得清掉更新的引用。
                if self._note(NO_SESSION, seq):
                    self._contexts.clear()
            text = "当前没有进行中的做菜会话。"
            result: dict[str, Any] = {"ok": True, "active": False, "message": text, "speech": text}
            self._add_previous_action(result, unknown, None)
        else:
            session_id, snapshot = found
            state = self._state(snapshot, session_id)
            self.record(seq, state, snapshot)
            context = self._project(snapshot)
            result = {
                "ok": True,
                "active": True,
                "context_ref": state.context_ref,
                "context": context,
                "speech": self._step_speech(context),
            }
            result.update(self.timer_view(state, snapshot)[1])
            short = {"speech": self._step_speech(context, full=False)}
            self._add_previous_action(short, unknown, state)
            self._add_previous_action(result, unknown, state)
            if not self._fit(result, short["speech"]):
                self._truncate(result, unknown, state)
            self._remember(state, seq)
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
        # 同一引用、工具和参数得到同一编号，重试时命中 Backend 的重放。
        canonical = json.dumps({"tool": tool, "values": values}, ensure_ascii=False, sort_keys=True)
        digest = hashlib.sha256(canonical.encode("utf-8")).hexdigest()
        request_id = f"cam-{digest}"
        with self._lock:
            flight = self._flights.get(request_id)
            leader = flight is None
            if leader:
                flight = self._flights[request_id] = Flight()
        if not leader:
            return self._follow(flight, ACTIONS[tool][0], deadline)
        try:
            flight.result = self._act(tool, values, request_id, f"turn-{digest}", deadline)
            return flight.result
        except BridgeError as exc:
            flight.error = exc
            raise
        finally:
            with self._lock:
                del self._flights[request_id]
            flight.done.set()

    def touch(self, button: str, view: ContextState) -> dict[str, Any]:
        """屏幕按钮：按屏幕显示的那份状态提交，和语音工具走同一条路径。

        每次点按都是新的请求和话轮，话轮以 touch- 开头，与语音区分。
        屏幕显示的会话或会话代数已经不是最近从 Backend 读到的（手机上继续过、换了会话）时，
        不提交，也不写进共享的引用表，语音手里的新引用保持可用。
        同一代里的计时到点仍按冲突规则重新提交一次。
        """
        label = ACTIONS[TOUCH_TOOLS[button]][2]
        values = {}
        if button == "previous":
            if not view.previous_goal_id:
                text = "现在没有上一步可以回。"
                raise BridgeError("CONTRACT_INVALID", text, 409, extra={"speech": text})
            values["target_goal_id"] = view.previous_goal_id
        state = replace(view, context_ref=f"ctx-{uuid.uuid4()}", used_by="")
        with self._lock:
            # 核对和登记在同一把锁里：中间不会插进语音的新读取。
            latest = self._latest_key
            if latest is not None and latest != view.session_key:
                same = latest[0] == view.session_id
                reason = "做菜刚刚继续过" if same else "做菜会话已经变了"
                text = f"这次{label}没有提交，{reason}。屏幕已经更新，请看清后再点。"
                raise BridgeError(STALE if same else "VIEW_STALE", text, 409, extra={"speech": text})
            self._contexts[state.context_ref] = state
            while len(self._contexts) > MAX_CONTEXTS:
                self._contexts.popitem(last=False)
        deadline = time.monotonic() + self.config.timeout_seconds
        return self._act(
            TOUCH_TOOLS[button],
            {"context_ref": state.context_ref, **values},
            f"cam-{uuid.uuid4().hex}",
            f"touch-{uuid.uuid4().hex}",
            deadline,
        )

    def _follow(self, flight: Flight, action: str, deadline: float) -> dict[str, Any]:
        """同一请求已经在执行：等它结束，不再单独发送或恢复。"""
        if not flight.done.wait(max(0.0, deadline - time.monotonic())):
            raise _unknown()
        if flight.error is not None:
            raise replace(flight.error, extra=copy.deepcopy(flight.error.extra))
        if flight.result is None:
            raise _unknown()
        # 与顺序重放一致：动作已由第一条调用完成，这里不再报告当前状态。
        text = "这个操作之前已经提交过，需要先重新读取当前步骤。"
        return {
            "ok": True,
            "accepted": True,
            "action": action,
            "replayed": True,
            "reread_required": True,
            "message": text,
            "speech": text,
        }

    def _act(
        self,
        tool: str,
        values: dict[str, Any],
        request_id: str,
        input_turn_ref: str,
        deadline: float,
    ) -> dict[str, Any]:
        state, newly_claimed = self._claim(values["context_ref"], request_id)
        if tool == "set_wait_timer" and state.timer_status == "scheduled":
            # 用户说「改成五分钟」时模型常常还是来设计时。按引用里的计时判断，重试时结果一样。
            tool, values = "adjust_wait_timer", {**values, "adjustment": "replace"}
        action, confirmation, label = ACTIONS[tool]
        # 发出前取序号：回执晚到时按发出的先后登记，不盖过这期间读到的新会话。
        seq = self.next_read()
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
        if action in TIMER_EDITS:
            payload = {
                "focus_goal_id": state.focus_goal_id,
                "timer_id": state.timer_id,
                "expected_timer_revision": state.timer_revision,
            }
        if action == "adjust_wait_timer":
            payload.update(adjustment=values["adjustment"], duration_seconds=values["duration_seconds"])
        try:
            if action in TIMER_EDITS and not state.timer_id:
                # 引用里没有计时可改：不提交，读一次最新状态再说有没有。
                raise BridgeError(TIMER_CONFLICT, "没有计时。", 409)
            result = self._send(
                state, action, confirmation, request_id, input_turn_ref, payload, deadline
            )
        except BridgeError as exc:
            with self._lock:
                if exc.code == UNKNOWN:
                    self._unknown_action = UnknownAction(state, request_id, action, label)
                elif exc.code in (CONFLICT, STALE, TIMER_CONFLICT):
                    # 过期的引用不再接受任何动作，之后要用重新读取得到的引用。
                    state.used_by = f"{request_id}/conflict"
                    # Backend 先查回执再比较版本，版本冲突说明这个请求之前没有生效。
                    if self._unknown_action and self._unknown_action.request_id == request_id:
                        self._unknown_action = None
                elif newly_claimed:
                    state.used_by = ""
            if exc.code == UNKNOWN:
                raise
            if exc.code in (STALE, TIMER_CONFLICT):
                # 会话代数变了（手机上开始或继续过），或计时已经不是原来那个：不重新提交，只返回最新状态。
                raise self._failed(exc, label, state, self._latest(state, exc, deadline, seq), seq) from exc
            if exc.code != CONFLICT:
                raise self._rejected(state, label, exc, deadline, seq) from exc
            # 重新提交的话轮沿用来源前缀：语音是 turn-，屏幕是 touch-。
            source = input_turn_ref.split("-", 1)[0]
            return self._recover(
                state, request_id, action, confirmation, label, payload, exc, deadline, source, seq
            )
        self._forget_unknown(request_id)
        return self._action_result(state, action, result, result["replayed"], seq)

    def _forget_unknown(self, *request_ids: str) -> None:
        with self._lock:
            if self._unknown_action and self._unknown_action.request_id in request_ids:
                self._unknown_action = None

    def _recover(
        self,
        state: ContextState,
        request_id: str,
        action: str,
        confirmation: str,
        label: str,
        payload: dict[str, Any],
        conflict: BridgeError,
        deadline: float,
        source: str = "turn",
        seq: int | None = None,
    ) -> dict[str, Any]:
        """版本冲突后读取最新状态。只有控制版本变了时，用新版本重新提交一次。"""
        latest = self._latest(state, conflict, deadline, seq)
        if latest is None or not self._only_control_changed(state, latest[0], action in TIMER_EDITS):
            raise self._failed(conflict, label, state, latest, seq)
        fresh = latest[0]
        if payload.get("adjustment") == "reduce" and fresh.timer_status == "elapsed":
            self._remember(fresh, seq)
            raise time_is_up(fresh.context_ref)
        # 新的请求编号和话轮：Backend 不为被拒绝的请求登记幂等记录或消耗话轮。
        retry_id, retry_turn = f"cam-{uuid.uuid4().hex}", f"{source}-{uuid.uuid4().hex}"
        try:
            result = self._send(
                fresh, action, confirmation, retry_id, retry_turn, payload, deadline
            )
        except BridgeError as exc:
            if exc.code == UNKNOWN:
                with self._lock:
                    self._unknown_action = UnknownAction(fresh, retry_id, action, label)
                raise
            # 重新提交被明确拒绝：不再提交。旧引用已经作废，返回最新状态和新引用。
            latest = self._latest(fresh, exc, deadline, seq)
            raise self._failed(exc, label, fresh, latest, seq) from exc
        self._forget_unknown(request_id, retry_id)
        return self._action_result(fresh, action, result, result["replayed"], seq)

    @staticmethod
    def _only_control_changed(old: ContextState, new: ContextState, same_timer: bool = False) -> bool:
        """same_timer：改计时的动作还要求计时编号和版本没变，否则会改到别的计时，或重复加时。"""
        fields = SAME_STEP_FIELDS + (("timer_id", "timer_revision") if same_timer else ())
        return new.control_revision > old.control_revision and all(
            getattr(old, name) == getattr(new, name) for name in fields
        )

    def _latest(
        self, state: ContextState, error: BridgeError, deadline: float, seq: int | None = None
    ) -> tuple[ContextState, dict[str, Any], dict[str, Any]] | None:
        """最新的 (状态, 给模型的上下文, 快照)。优先用拒绝响应里的，没有时读一次。读不到返回 None。"""
        path = f"/api/hardware/v1/cooking-sessions/{state.session_id}/control-snapshot"
        try:
            snapshot = error.snapshot
            if not isinstance(snapshot, dict):
                snapshot = self._data(self._request("GET", path, deadline)[1])
            fresh = self._state(snapshot, state.session_id)
            self.record(seq or 0, fresh, snapshot)
            return fresh, self._project(snapshot), snapshot
        except (BridgeError, AttributeError, KeyError, TypeError) as exc:
            LOG.warning("latest snapshot unavailable: %s", type(exc).__name__)
            return None

    def _rejected(
        self, state: ContextState, label: str, error: BridgeError, deadline: float, seq: int | None = None
    ) -> BridgeError:
        """Backend 明确拒绝或请求没有发出：说明这次没有提交，不说成功，也不承诺会重新读取。"""
        if error.code != NOT_ACTIVE:
            error.extra.setdefault("speech", f"这次{label}没有提交，{error.speech}")
            return error
        # 会话不在可操作状态：读取一次状态，按状态说明原因。
        latest = self._latest(state, error, deadline, seq)
        return self._failed(error, label, state, latest, seq)

    def _failed(
        self,
        error: BridgeError,
        label: str,
        old: ContextState,
        latest: tuple[ContextState, dict[str, Any], dict[str, Any]] | None,
        seq: int | None = None,
    ) -> BridgeError:
        """没有提交的结果。读到了最新状态就附带新引用、上下文和当前步骤。"""
        lead = f"这次{label}没有提交，"
        renewed = error.code == STALE or (
            latest is not None and latest[0].session_generation != old.session_generation
        )
        explained = {"ready", "paused", "completed", "forced_stopped"}
        if renewed:
            # Backend 只在开始、继续（含隐私等待后继续）和从检查点恢复时让会话代数加 1。
            lead += "做菜刚刚开始。" if old.status == "ready" else "做菜刚刚继续过。"
        elif error.code == CONFLICT:
            lead += "做菜状态已经变了。"
        elif error.code != NOT_ACTIVE or latest is None or latest[0].status not in explained:
            lead += error.speech
        if latest is None:
            error.extra = {
                "speech": lead + "我还没读到最新步骤，需要先重新读取。",
                "reread_required": True,
            }
            return error
        fresh, context, snapshot = latest
        prefix = lead + "我已重新读取，"
        speech = prefix + self._step_speech(context, full=False)
        timer: dict[str, Any] = {}
        if label in {ACTIONS[name][2] for name in TIMER_EDITS} and error.code != NOT_ACTIVE:
            # 改计时没改成：说现在的计时还剩多久，由用户再说一次。
            left, timer = self.timer_view(fresh, snapshot)
            speech = "现在没有计时。" if left is None else f"{prefix}现在的计时{left}要改请再说一次。"
            if left == "":
                speech = f"{prefix}要改计时请再说一次。"
            prefix = speech
        error.extra = {
            **timer,
            "reread_required": False,
            "context_ref": fresh.context_ref,
            "context": context,
            "speech": speech,
        }
        result = error.as_result()
        if not self._fit(result, speech):
            # 步骤说明太长：像读取上下文一样截短，保留引用、状态、序号和标题。
            self._truncate(result, None, fresh, prefix)
        if not self._fits(result):
            error.extra = {"speech": lead + "这一步内容太长，需要先重新读取。", "reread_required": True}
            return error
        keys = (*timer, "reread_required", "context_ref", "context", "speech", "content_truncated")
        error.extra = {key: result[key] for key in keys if key in result}
        self._remember(fresh, seq)
        return error

    def _action_result(
        self, state: ContextState, action: str, result: dict[str, Any], replayed: bool, seq: int | None = None
    ) -> dict[str, Any]:
        """Backend 已经接受动作，这里的任何问题都不能再变成失败。"""
        common = {"ok": True, "accepted": True, "action": action, "replayed": replayed}
        if replayed:
            text = "这个操作之前已经提交过，需要先重新读取当前步骤。"
            return {**common, "reread_required": True, "message": text, "speech": text}
        if action in {"set_wait_timer", "adjust_wait_timer"}:
            common["next_step"] = WAIT_NEXT
        message = (TIMER_EDITS.get(action) or str(result.get("message") or "操作已完成")[:200].rstrip("。")) + "。"
        try:
            snapshot = result["session_snapshot"]
            new_state = self._state(snapshot, state.session_id)
            self.record(seq or 0, new_state, snapshot)
            context = self._project(snapshot)
            speech = message
            if action in {"confirm_stage", "correct_stage"}:
                speech += self._step_speech(context)
            if action == "adjust_wait_timer":
                # 已经有人在等时不用再叫模型去等：它会按新时间接着等。
                left, timer = self.timer_view(new_state, snapshot)
                common = {**common, **timer}
                if "next_step" not in timer:
                    del common["next_step"]
                if left:
                    speech = message = f"{TIMER_EDITS[action]}，{left}"
            full = {
                **common,
                "context_ref": new_state.context_ref,
                "message": message,
                "context": context,
                "speech": speech,
            }
            if not self._fit(full, message):
                raise ValueError("result too long")
            self._remember(new_state, seq)
            return full
        except Exception as exc:
            LOG.warning("accepted action result not usable: %s", type(exc).__name__)
            return {
                **common,
                "reread_required": True,
                "message": message,
                "speech": message + "需要再读取一下当前步骤。",
            }

    def _observe(self, values: dict[str, Any], deadline: float) -> dict[str, Any]:
        state, _ = self._claim(values["context_ref"])
        if not self._observation_lock.acquire(timeout=remaining(deadline)):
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
            action=action,
        )
        result = response.get("data") if response else None
        if not isinstance(result, dict):
            raise _unknown()
        code = result.get("error_code")
        if result.get("accepted") is False and self._foreign(result, request_id, action):
            raise _unknown()
        if result.get("accepted") is False and isinstance(code, str) and code:
            message = str(result.get("suggestion") or "Backend 拒绝了这个操作。")
            raise BridgeError(code, message, 409, snapshot=result.get("session_snapshot"))
        if (
            result.get("accepted") is not True
            or result.get("request_id") != request_id
            or result.get("action") != action
            or not isinstance(result.get("replayed"), bool)
        ):
            raise _unknown()
        return result
