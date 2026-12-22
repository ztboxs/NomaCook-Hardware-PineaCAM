"""wait_for_timer：请求一直挂着，计时到点才返回，让模型自己开口提醒。

只读 Bridge 最后一次成功拿到的状态，到点时再读一次 Backend 核对；不提交任何动作，也不推进步骤。
"""

from __future__ import annotations

import logging
import math
import threading
import time
from typing import Any, Callable

from .backend import ContextState
from .status import StatusMonitor, _epoch, page_state, reported_timer

LOG = logging.getLogger("nomacook.cam_bridge")

TICK = 0.5
# 工具的 timeoutSeconds 是 3600，提前一分钟主动返回，让模型再调用一次。
WAIT_SECONDS = 3540.0
# 到点时核对一次 Backend，最多等这么久。
CHECK_SECONDS = 1.0

# 只用固定的话。菜谱的 completion_prompt 里有「热源关闭已由你明确确认」这样的检查条件，
# 用户还没确认，不能念。断网时步骤可能已经在手机上变了，不提步骤。
ONLINE = "时间到了，看看这一步好了没有。好了就跟我说。"
OFFLINE = "时间到了，请去看一下。"


def _silent(status: str, message: str) -> dict[str, Any]:
    return {"ok": True, "status": status, "message": message}


def _elapsed(online: bool) -> dict[str, Any]:
    message = (
        "现在就把 speech 原样说给用户，不要补充。用户还没有确认，"
        "不能说步骤已经完成、已经关火之类的话，也不要提交确认。"
    )
    return {"ok": True, "status": "elapsed", "message": message, "speech": ONLINE if online else OFFLINE}


class TimerWaiter:
    def __init__(
        self,
        monitor: StatusMonitor,
        *,
        pause: Callable[[float], None] = time.sleep,
        monotonic: Callable[[], float] = time.monotonic,
    ) -> None:
        self.monitor = monitor
        self.client = monitor.client
        self.pause = pause
        self.monotonic = monotonic
        self._lock = threading.Lock()
        # 正在等的请求和它等的计时（还没读到计时时是 None）；最近一次已经提醒过的计时。
        self._owner: tuple[object, tuple[Any, ...] | None] | None = None
        self._reminded: tuple[Any, ...] | None = None

    def _timer(self, state: ContextState | None, snapshot: dict[str, Any]) -> tuple[tuple[Any, ...], float] | None:
        """当前步骤要提醒的计时：(标识, 还剩几秒)。延长时 Backend 把 timer_revision 加 1，算新的一次。"""
        if state is None or page_state(state.status) not in {"in_progress", "paused"}:
            return None
        now = self.monitor.clock()
        timer = reported_timer(state, snapshot, now)
        if timer is None or not timer["for_current_step"]:
            return None
        raw = snapshot["wait_timer"]
        due = _epoch(raw.get("due_at"))
        if timer["elapsed"] or timer["remaining_seconds"] == 0:
            left = 0.0
        else:
            left = math.inf if due is None else due - now
        return (state.session_id, raw.get("timer_id"), raw.get("timer_revision")), left

    def unattended(self, state: ContextState, snapshot: dict[str, Any]) -> bool:
        """有计时，但没人在等，也还没提醒过。"""
        timer = self._timer(state, snapshot)
        with self._lock:
            return timer is not None and timer[0] != self._reminded and not self._taken(None, timer[0])

    def _taken(self, me: object, key: tuple[Any, ...] | None) -> bool:
        """别的请求已经在等这个计时，或者还没读到计时、先占着名额。调用方持锁。"""
        return self._owner is not None and self._owner[0] is not me and self._owner[1] in (None, key)

    def wait(self, gone: Callable[[], bool]) -> dict[str, Any] | None:
        """gone 表示 Harness 已经断开，这时返回 None。"""
        me = object()
        LOG.info("timer wait started")
        try:
            result = self._wait(me, gone)
        finally:
            with self._lock:
                if self._owner is not None and self._owner[0] is me:
                    self._owner = None
        status = "cancelled" if result is None else result["status"]
        if status in {"elapsed", "cancelled"}:
            LOG.info("timer wait %s", status)
        return result

    def _wait(self, me: object, gone: Callable[[], bool]) -> dict[str, Any] | None:
        place = None  # 开始等的那个会话和步骤
        called = self.client.next_read()
        limit = self.monotonic() + WAIT_SECONDS
        self.monitor.wake()
        while not gone():
            known = self.client.known()
            timer = self._timer(known.state, known.snapshot)
            key, left = timer or (None, math.inf)
            # 调用之前拿到的状态可能已经过时：「没有计时」「已经提醒过」都要等之后读成功一次才算数。
            fresh = known.seq > called
            with self._lock:
                reminded = key is not None and key == self._reminded
                if self._taken(me, key) or (reminded and fresh):
                    return _silent("already_handled", "这个计时已经在等或已经提醒过，不要说话，也不要再调用。")
                self._owner = (me, key)
            now_at = (known.state.session_id, known.state.focus_goal_id) if timer and known.state else None
            place = place or now_at
            if now_at != place or (place is None and fresh):
                return _silent("cancelled", "这个计时不用提醒了，不要说话，也不要再等。")
            if left <= 0 and not reminded:
                online = self._check()
                known = self.client.known()
                if not gone() and self._timer(known.state, known.snapshot) == (key, 0.0):
                    with self._lock:
                        self._reminded = key
                    return _elapsed(online)
                continue  # 刚被取消、换步或延长：按最新的状态重新判断
            if self.monotonic() >= limit:
                return _silent("waiting", "还没到点，现在再调用一次 wait_for_timer，不要说话。")
            self.pause(TICK if reminded else min(TICK, max(left, 0.01)))
        return None

    def _check(self) -> bool:
        """到点时再读一次 Backend，返回读成功没有。

        放在单独的线程里等：域名解析不受请求时限约束，卡住时也只等 CHECK_SECONDS。不持任何锁。
        """
        done, read = threading.Event(), []

        def run() -> None:
            try:
                seq = self.client.next_read()
                found = self.client.read_session(time.monotonic() + CHECK_SECONDS)
                state = None if found is None else self.client.state_of(found[1], found[0])
                self.client.record(seq, state, None if found is None else found[1])
                read.append(True)
            except Exception as exc:  # 读不到就按断网提醒
                LOG.warning("timer check failed: %s", type(exc).__name__)
            finally:
                done.set()

        threading.Thread(target=run, name="timer-check", daemon=True).start()
        done.wait(CHECK_SECONDS)
        return bool(read)
