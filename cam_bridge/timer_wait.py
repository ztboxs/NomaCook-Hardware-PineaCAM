"""wait_for_timer：请求一直挂着，计时到点才返回，让模型自己开口提醒。

只读 Bridge 最后一次成功拿到的状态，到点时再读一次 Backend 核对；不提交任何动作，也不推进步骤。
"""

from __future__ import annotations

import logging
import math
import threading
import time
from typing import Any, Callable

from .backend import WAIT_NEXT, ContextState, time_is_up
from .errors import BridgeError
from .status import StatusMonitor, _epoch, page_state, reported_timer

LOG = logging.getLogger("nomacook.cam_bridge")

TICK = 0.5
# 预装 Harness 的工具时限最大 120 秒。没到点就等 WAIT_SECONDS 返回，让模型再调用一次；
# 从调用算起 WHOLE_SECONDS 内能到点的一次等到底，不分段。再加上到点核对的 1 秒，仍在时限内。
WAIT_SECONDS = 110.0
WHOLE_SECONDS = 115.0
# 到点、或返回剩余时间之前核对一次 Backend，最多等这么久。
CHECK_SECONDS = 1.0

# 只用固定的话。菜谱的 completion_prompt 里有「热源关闭已由你明确确认」这样的检查条件，
# 用户还没确认，不能念。断网时步骤可能已经在手机上变了，不提步骤。
# 主动说的话里不能有「好了」「完成」「确认」：从喇叭回到麦克风，会被当成用户确认。
ONLINE = "时间到了，请看一下锅里。"
OFFLINE = "时间到了，请去看一下。"
# 板上见过模型在计时没到、刚提醒完时自己提交确认。这两种情况第一次语音确认不提交，反问用户；
# 反问后 ANSWER_AFTER 到 ANSWER_WITHIN 秒之间再来的才算用户的回答，更早的多半是喇叭里的反问。
EARLY = "计时还没到，这一步确定已经做完了吗？"
AFTER = "请问这一步做完了吗？"
REMINDED_SECONDS = 15.0
ANSWER_AFTER = 4.0
ANSWER_WITHIN = 60.0

# 没到点时让模型报剩余时间再接着等：板上试过，它每次都会插一句，做不到不说话，就给它一句有用的。
WAIT_AGAIN = "现在就调用 wait_for_timer。"


def _chinese(number: int) -> str:
    """1 到 9999 的中文数字。"""
    if number > 9999:
        return str(number)
    text, gap = "", False
    for unit, name in ((1000, "千"), (100, "百"), (10, "十"), (1, "")):
        digit = number // unit % 10
        if digit:
            text += ("零" if gap else "") + "零一二三四五六七八九"[digit] + name
        gap = not digit and bool(text)
    return text[1:] if text.startswith("一十") else text


def remaining_speech(left: float) -> str:
    """90 秒及以上按最近的整分钟，不到 90 秒按最近的 10 秒。"""
    if left < 90:
        return f"还剩大约{_chinese(max(1, int(left / 10 + 0.5)) * 10)}秒。"
    minutes = int(left / 60 + 0.5)
    return f"还剩大约{'两' if minutes == 2 else _chinese(minutes)}分钟。"


def _silent(status: str, message: str) -> dict[str, Any]:
    return {"ok": True, "status": status, "message": message}


def _handled() -> dict[str, Any]:
    return _silent("already_handled", "这个计时已经在等或已经提醒过，不要说话，也不要再调用。")


def _waiting(left: float) -> dict[str, Any]:
    # 一直没读到过计时（刚启动就断网）：不知道还剩多久，不编。
    speech = {} if left == math.inf else {"speech": remaining_speech(left)}
    return {"ok": True, "status": "waiting", **speech, "next_step": WAIT_AGAIN}


def _elapsed(online: bool) -> dict[str, Any]:
    message = (
        "现在就把 speech 原样说给用户，不要补充。用户还没有确认，"
        "不能说步骤已经完成、已经关火之类的话。必须等用户开口，不要自己提交确认。"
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
        self.client.timer_view = self.view
        self.pause = pause
        self.monotonic = monotonic
        self._lock = threading.Lock()
        self._checking = threading.Lock()  # 核对线程拿着，读完才放：没读完的最多一个
        # 最新的那个等待请求和它等的计时（还没读到计时时是 None）；最近一次已经提醒过的计时。
        self._owner: tuple[object, tuple[Any, ...] | None] | None = None
        self._reminded: tuple[Any, ...] | None = None
        self._reminded_at = 0.0
        # 最近一次反问：(计时, 时刻, 问的话)。换步、换会话、改时或新计时，标识就对不上了。
        self._asked: tuple[tuple[Any, ...], float, str] | None = None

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

    def view(self, state: ContextState, snapshot: dict[str, Any]) -> tuple[str | None, dict[str, Any]]:
        """给 BackendClient.timer_view：剩余时间的说法，和返回里附带的字段。

        附带的字段：剩余秒数；有计时但没人在等、也没提醒过时，叫模型去等。
        """
        timer = self._timer(state, snapshot)
        if timer is None:
            return None, {}
        key, left = timer
        speech, result = "", {}
        if 0 < left < math.inf:
            speech, result["timer_remaining_seconds"] = remaining_speech(left), math.ceil(left)
        with self._lock:
            # 改时只加计时版本，编号不变：正在等旧版本的请求会接着等新的。
            waiting = self._owner is not None and (self._owner[1] is None or self._owner[1][:2] == key[:2])
            if key != self._reminded and not waiting:
                result["next_step"] = WAIT_NEXT
        return speech, result

    def guard_reduce(self, context_ref: str) -> None:
        """减时间提交之前：引用里的计时已经到点就不提交。用过的引用不拦，照旧重放。"""
        state, known = self.client.unused(context_ref), self.client.known()
        timer = self._timer(known.state, known.snapshot)
        if state is None or timer is None:
            return
        key, left = timer
        if left <= 0 and key == (state.session_id, state.timer_id, state.timer_revision):
            raise time_is_up(context_ref)

    def guard(self, context_ref: str) -> None:
        """语音确认提交之前：该反问就抛出反问，不占用引用，也不产生请求编号。

        用过的引用不拦：那是已经发出的请求在重试，照旧走重放和结果未知的处理。
        """
        state, known = self.client.unused(context_ref), self.client.known()
        timer = self._timer(known.state, known.snapshot)
        if state is None or timer is None or known.state is None:
            return
        if (state.session_id, state.focus_goal_id) != (known.state.session_id, known.state.focus_goal_id):
            return  # 旧步骤的引用：Backend 会按版本冲突拒绝
        key, left = timer
        now = self.monotonic()
        with self._lock:
            asked = self._asked if self._asked and self._asked[0] == key else None
            since = now - asked[1] if asked else math.inf
            if ANSWER_AFTER <= since <= ANSWER_WITHIN:
                return
            if asked and since < ANSWER_AFTER:
                speech = asked[2]
            elif left > 0:
                speech = EARLY
            elif key == self._reminded and now - self._reminded_at < REMINDED_SECONDS:
                speech = AFTER
            else:
                return
            self._asked = (key, now, speech)  # 每拦一次都重新计时：反问又从喇叭里说了一遍
        LOG.info("step confirmation asked back")
        message = f"没有提交。先问用户：{speech}必须等用户重新说一遍做完了，才能再次调用；不要自己再调用。"
        raise BridgeError(
            "CONFIRMATION_REQUIRED",
            message,
            409,
            extra={"speech": speech, "message": message, "context_ref": context_ref, "reread_required": False},
        )

    def _mine(self, me: object) -> bool:
        """我还是不是最新的那个请求。模型会重叠调用，只留最新的，旧的静默返回。调用方持锁。"""
        return self._owner is not None and self._owner[0] is me

    def wait(self, gone: Callable[[], bool]) -> dict[str, Any] | None:
        """gone 表示 Harness 已经断开，这时返回 None。"""
        me = object()
        with self._lock:
            self._owner = (me, None)
        LOG.info("timer wait started")
        try:
            result = self._wait(me, gone)
        finally:
            with self._lock:
                if self._mine(me):
                    self._owner = None
        status = "cancelled" if result is None else result["status"]
        if status in {"elapsed", "cancelled"}:
            LOG.info("timer wait %s", status)
        return result

    def _wait(self, me: object, gone: Callable[[], bool]) -> dict[str, Any] | None:
        place = None  # 开始等的那个会话和步骤
        called = self.client.next_read()
        start = self.monotonic()
        self.monitor.wake()
        while not gone():
            known = self.client.known()
            timer = self._timer(known.state, known.snapshot)
            key, left = timer or (None, math.inf)
            # 调用之前拿到的状态可能已经过时：「没有计时」「已经提醒过」都要等之后读成功一次才算数。
            fresh = known.seq > called
            with self._lock:
                reminded = key is not None and key == self._reminded
                if not self._mine(me) or (reminded and fresh):
                    return _handled()
                self._owner = (me, key)
            now_at = (known.state.session_id, known.state.focus_goal_id) if timer and known.state else None
            place = place or now_at
            if now_at != place or (place is None and fresh):
                return _silent("cancelled", "这个计时不用提醒了，不要说话，也不要再等。")
            waited = self.monotonic() - start
            late = waited >= WAIT_SECONDS and waited + left > WHOLE_SECONDS
            if late and reminded:
                return _handled()  # 断网时提醒过又来等：读不到新状态，不能说还剩多久
            if late or (left <= 0 and not reminded):
                online = self._check()
                if gone():
                    return None
                known = self.client.known()
                newest, left = self._timer(known.state, known.snapshot) or (None, math.inf)
                with self._lock:
                    if self._mine(me) and newest == key and (key or not online):
                        if left <= 0:
                            self._reminded, self._reminded_at = key, self.monotonic()
                            self._asked = None  # 提醒之前的反问作废，要重新问
                            return _elapsed(online)
                        if late:
                            return _waiting(left)
                continue  # 刚被取消、换步、改时，或有了更新的请求：重新判断
            self.pause(TICK if reminded else min(TICK, max(left, 0.01)))
        return None

    def _check(self) -> bool:
        """再读一次 Backend，返回读成功没有。

        放在单独的线程里等：域名解析不受请求时限约束，卡住时也只等 CHECK_SECONDS，不挡别的工具。
        上一次核对到时还没结束，就不再开新线程，按读不到算。
        """
        end = time.monotonic() + CHECK_SECONDS
        if not self._checking.acquire(timeout=CHECK_SECONDS):
            return False
        done, read = threading.Event(), []

        def run() -> None:
            try:
                seq = self.client.next_read()
                found = self.client.read_session(end)
                state = None if found is None else self.client.state_of(found[1], found[0])
                self.client.record(seq, state, None if found is None else found[1])
                read.append(True)
            except Exception as exc:  # 读不到就按断网提醒
                LOG.warning("timer check failed: %s", type(exc).__name__)
            finally:
                self._checking.release()
                done.set()

        threading.Thread(target=run, name="timer-check", daemon=True).start()
        done.wait(max(0.0, end - time.monotonic()))
        return bool(read)
