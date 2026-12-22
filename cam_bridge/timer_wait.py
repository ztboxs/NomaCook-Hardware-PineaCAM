"""wait_for_timer：请求一直挂着，计时到点才返回，让模型自己开口提醒。

只读后台拉取到的状态，不向 Backend 提交任何动作，也不推进步骤。
"""

from __future__ import annotations

import logging
import threading
import time
from typing import Any, Callable

from .backend import MAX_PROMPT_CHARS, ContextState
from .status import StatusMonitor, page_state, reported_timer

LOG = logging.getLogger("nomacook.cam_bridge")

TICK = 0.5
# 工具的 timeoutSeconds 是 3600，提前一分钟主动返回，让模型再调用一次。
WAIT_SECONDS = 3540.0


def _silent(status: str, message: str) -> dict[str, Any]:
    return {"ok": True, "status": status, "message": message}


def _elapsed(snapshot: dict[str, Any], reachable: bool) -> dict[str, Any]:
    guidance = snapshot.get("guidance") if isinstance(snapshot.get("guidance"), dict) else {}
    prompt = str(guidance.get("completion_prompt") or "")[:MAX_PROMPT_CHARS]
    if not reachable:
        speech = "时间到了，请去看一下。"  # 步骤可能已经在手机上变了，不提步骤
    elif prompt:
        speech = f"时间到了。{prompt}"
    else:
        speech = "时间到了，看看这一步好了没有。好了就跟我说。"
    message = "现在就把 speech 说给用户。这不代表步骤已经完成，不要提交确认。"
    return {"ok": True, "status": "elapsed", "message": message, "speech": speech}


class TimerWaiter:
    def __init__(
        self,
        monitor: StatusMonitor,
        *,
        pause: Callable[[float], None] = time.sleep,
        monotonic: Callable[[], float] = time.monotonic,
    ) -> None:
        self.monitor = monitor
        self.pause = pause
        self.monotonic = monotonic
        self._lock = threading.Lock()
        # 正在等的请求和它等的计时；最近一次已经提醒过的计时。
        self._owner: tuple[object, tuple[Any, ...]] | None = None
        self._reminded: tuple[Any, ...] | None = None

    def _timer(self, state: ContextState, snapshot: dict[str, Any]) -> tuple[tuple[Any, ...], bool] | None:
        """当前步骤要提醒的计时：(标识, 到点没有)。延长时 Backend 把 timer_revision 加 1，算新的一次。"""
        timer = reported_timer(state, snapshot, self.monitor.clock())
        if timer is None or not timer["for_current_step"] or page_state(state.status) not in {"in_progress", "paused"}:
            return None
        raw = snapshot["wait_timer"]
        key = (state.session_id, raw.get("timer_id"), raw.get("timer_revision"))
        return key, timer["elapsed"] or timer["remaining_seconds"] == 0

    def unattended(self, state: ContextState, snapshot: dict[str, Any]) -> bool:
        """有计时，但没人在等，也还没提醒过。"""
        timer = self._timer(state, snapshot)
        with self._lock:
            return timer is not None and timer[0] != self._reminded and (
                self._owner is None or self._owner[1] != timer[0]
            )

    def wait(self, gone: Callable[[], bool]) -> dict[str, Any] | None:
        """gone 表示 Harness 已经断开，这时返回 None。"""
        me, place = object(), None
        called = self.monitor.client.next_read()
        limit = self.monotonic() + WAIT_SECONDS
        self.monitor.wake()
        LOG.info("timer wait started")
        try:
            while not gone():
                view, reachable, read = self.monitor.latest()
                # 调用之前的读数可能还没有刚设的计时，不拿来下结论。
                if read > called:
                    timer = self._timer(view.state, view.snapshot) if view is not None else None
                    now_at = (view.state.session_id, view.state.focus_goal_id) if timer else None
                    if timer is not None and place in (None, now_at):
                        place = now_at
                        result = self._claim(me, *timer, view.snapshot, reachable)
                    elif reachable or place is not None:
                        result = _silent("cancelled", "这个计时不用提醒了，不要说话，也不要再等。")
                    else:
                        result = None  # 连不上，不知道有没有计时，等连上再说
                    if result is not None:
                        if result["status"] in {"elapsed", "cancelled"}:
                            LOG.info("timer wait %s", result["status"])
                        return result
                if self.monotonic() >= limit:
                    return _silent("waiting", "还没到点，现在再调用一次 wait_for_timer，不要说话。")
                self.pause(TICK)
            LOG.info("timer wait cancelled")
            return None
        finally:
            with self._lock:
                if self._owner is not None and self._owner[0] is me:
                    self._owner = None

    def _claim(
        self, me: object, key: tuple[Any, ...], due: bool, snapshot: dict[str, Any], reachable: bool
    ) -> dict[str, Any] | None:
        """登记我在等这个计时。别的请求已经在等或已经提醒过就不再等；到点时只有一个请求能拿到提醒。"""
        with self._lock:
            taken = self._owner is not None and self._owner[0] is not me and self._owner[1] == key
            if taken or key == self._reminded:
                return _silent("already_handled", "这个计时已经在等或已经提醒过，不要说话，也不要再调用。")
            self._owner = (me, key)
            if not due:
                return None
            self._reminded = key
        return _elapsed(snapshot, reachable)
