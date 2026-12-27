"""给 CAM 屏幕用的本机状态：后台定时从 Backend 拉最新上下文，/status 直接读内存。

只包含屏幕需要的步骤、计时和连接状态，不含令牌、设备 ID、会话 ID 或用户信息。
"""

from __future__ import annotations

import hashlib
import logging
import threading
import time
import uuid
from collections import OrderedDict
from dataclasses import dataclass, replace
from datetime import datetime, timezone
from typing import Any, Callable

from . import __version__
from .backend import BackendClient, ContextState, active_timer
from .errors import BridgeError
from .times import parse_time

LOG = logging.getLogger("nomacook.cam_bridge")

ACTIVE_INTERVAL = 2.0
IDLE_INTERVAL = 15.0
MAX_VIEWS = 8
# 做完或结束后，屏幕继续显示结果的时长。
ENDED_SECONDS = 30 * 60
# 页面每 0.7 秒读一次 /status；这么久没来读就当页面关了。
PAGE_GONE = 5.0

NOT_STARTED = {"bound_not_ready", "calibrating", "ready"}
STATES = {"paused": "paused", "completed": "completed", "forced_stopped": "stopped"}
# 屏幕上可以点的按钮。是否真的能执行仍由 Backend 决定。
BUTTONS = {"in_progress": ["pause", "confirm"], "paused": ["resume"]}


def page_state(status: str) -> str:
    if status in NOT_STARTED:
        return "not_started"
    return STATES.get(status, "in_progress")


def _iso(seconds: float) -> str:
    moment = datetime.fromtimestamp(seconds, timezone.utc).replace(microsecond=0)
    return moment.isoformat().replace("+00:00", "Z")


def _epoch(value: Any) -> float | None:
    moment = parse_time(value)
    return None if moment is None else moment.timestamp()


def reported_timer(state: ContextState, snapshot: dict[str, Any], now: float) -> dict[str, Any] | None:
    """还要提醒的计时，没有就返回 None。屏幕和 wait_for_timer 都按它判断到点。"""
    timer = active_timer(snapshot)
    if timer is None:
        return None
    due = _epoch(timer.get("due_at"))
    elapsed = timer.get("status") == "elapsed"
    remaining = None
    if due is not None:
        remaining = 0 if elapsed else max(0, int(due - now + 0.999))
    return {
        "status": timer.get("status"),
        "due_at": timer.get("due_at"),
        "remaining_seconds": remaining,
        "elapsed": elapsed,
        "for_current_step": timer.get("step_ref") == state.focus_goal_id,
    }


@dataclass
class View:
    """屏幕正在显示的一份状态。触摸按它提交，屏幕和提交针对的是同一步。"""

    ref: str
    state: ContextState
    snapshot: dict[str, Any]

    @property
    def key(self) -> tuple[Any, ...]:
        state = self.state
        return (
            state.session_key,
            state.world_model_version,
            state.goal_graph_version,
            state.control_revision,
            state.focus_goal_id,
            state.stage_revision,
            state.status,
        )


class StatusMonitor:
    def __init__(
        self,
        client: BackendClient,
        *,
        clock: Callable[[], float] = time.time,
        active_interval: float = ACTIVE_INTERVAL,
        idle_interval: float = IDLE_INTERVAL,
    ) -> None:
        self.client = client
        self.clock = clock
        self.active_interval = active_interval
        self.idle_interval = idle_interval
        self._lock = threading.Lock()
        self._wake = threading.Event()
        self._stop = threading.Event()
        self._thread = threading.Thread(target=self._run, name="status", daemon=True)
        self._view: View | None = None
        self._views: OrderedDict[str, View] = OrderedDict()
        self._ended: dict[str, Any] | None = None
        self._reachable: bool | None = None
        self._last_ok: float | None = None
        # 拉取编号，开始拉的时候给：最近开始的、最近成功的。页面据此认「打开之后」成功读到过没有。
        self._started = self._ok = 0
        # 页面最近一次来读的时刻（单调时钟），和它报告的「摄像头和语音能用」。
        self._page_at = float("-inf")
        self._page_ready = False

    # 页面

    def page_seen(self, ready: bool) -> None:
        """NomaCook 页面来读状态了。页面刚打开时立刻拉一次，之后没有会话也按 2 秒拉，新会话很快就能发现。"""
        with self._lock:
            opened = not self._page_open()
            self._page_at, self._page_ready = time.monotonic(), ready
        if opened:
            self.wake()

    def _page_open(self) -> bool:
        return time.monotonic() - self._page_at < PAGE_GONE

    def page_ready(self) -> bool | None:
        """页面开着时，它说的摄像头和语音能不能用；页面没开是 None。"""
        with self._lock:
            return self._page_ready if self._page_open() else None

    def cooking(self) -> bool:
        """做菜进行中或暂停。"""
        with self._lock:
            view = self._view
        return view is not None and page_state(view.state.status) in {"in_progress", "paused"}

    # 线程

    def start(self) -> None:
        self._thread.start()

    def stop(self) -> None:
        self._stop.set()
        self._wake.set()
        self._thread.join(timeout=1)

    def wake(self) -> None:
        """动作之后立刻再拉一次，屏幕不用等下一个周期。"""
        self._wake.set()

    def interval(self) -> float:
        with self._lock:
            fast = self._view is not None or self._page_open()
        return self.active_interval if fast else self.idle_interval

    def _run(self) -> None:
        while not self._stop.is_set():
            try:
                self.refresh()
            except Exception as exc:  # 任何意外都不能让拉取停下
                self._failed(type(exc).__name__)
            self._wake.wait(self.interval())
            self._wake.clear()

    # 拉取

    def refresh(self) -> None:
        deadline = time.monotonic() + self.client.config.timeout_seconds
        seq = self.client.next_read()
        with self._lock:
            self._started += 1
            number = self._started
        try:
            found = self.client.read_session(deadline)
            ended = state = None
            with self._lock:
                previous = self._view
            if found is None and previous is not None:
                ended = self._final(previous, deadline)
            if found is not None:
                # 先校验快照，坏快照按拉取失败处理，不更新成功时间。
                state = self.client.state_of(found[1], found[0])
        except BridgeError as exc:
            self._failed(exc.code)
            return
        except Exception as exc:
            self._failed(type(exc).__name__)
            return
        self.client.record(seq, state, found[1] if found is not None else None)
        now = self.clock()
        with self._lock:
            if self._reachable is not True:
                LOG.info("status backend reachable")
            self._reachable, self._last_ok, self._ok = True, now, number
            if found is None:
                self._view = None
                if ended is not None:
                    self._ended = {**ended, "ended_at": now}
                return
            view = self._remember(state, found[1])
            self.client.observe(state, seq)
            self._view = view
            if view.state.status in {"completed", "forced_stopped"}:
                self._ended = {**self._summary(view), "ended_at": now}
            else:
                self._ended = None

    def _final(self, last: View, deadline: float) -> dict[str, Any]:
        """会话从 assignment 里消失：读一次它最后的快照，知道是做完了还是被结束了。"""
        try:
            snapshot = self.client.read_snapshot(last.state.session_id, deadline)
            final = View(last.ref, self.client.state_of(snapshot, last.state.session_id), snapshot)
            return self._summary(final)
        except Exception as exc:
            LOG.warning("status final snapshot unavailable: %s", type(exc).__name__)
            return {**self._summary(last), "state": "ended"}

    def _failed(self, reason: str) -> None:
        with self._lock:
            if self._reachable is not False:
                LOG.warning("status backend unreachable: %s", reason)
            self._reachable = False

    def _remember(self, state: ContextState, snapshot: dict[str, Any]) -> View:
        view = View(f"view-{uuid.uuid4().hex}", state, snapshot)
        current = self._view
        if current is not None and current.key == view.key:
            # 状态没变时沿用原来的引用，屏幕上按着的按钮不会因为刷新而失效。
            view = replace(current, snapshot=snapshot)
        self._views[view.ref] = view
        self._views.move_to_end(view.ref)
        while len(self._views) > MAX_VIEWS:
            self._views.popitem(last=False)
        return view

    def view_state(self, ref: Any) -> ContextState | None:
        """屏幕点按时显示的那份状态。

        刚刷新过的旧状态也接受：同一会话同一代时按版本冲突规则处理，只是计时到点就重新提交一次，
        步骤已经变了就不提交并如实返回，不会把用户没看到的新步骤确认掉。
        已知有更新的会话或会话代数时，由 BackendClient.touch 拒绝。
        """
        with self._lock:
            view = self._views.get(ref) if isinstance(ref, str) else None
            return view.state if view is not None and self._view is not None else None

    # 输出

    @staticmethod
    def _ref_of(view: View) -> str:
        """给页面认「是不是同一单」。Bridge 重启后同一单还是同一个值，否则页面会误当换单、断掉对话。
        会话 ID 是随机 UUID，从截短的摘要推不回去。"""
        return hashlib.blake2b(view.state.session_id.encode(), digest_size=8, person=b"nomacook-cam").hexdigest()

    def _summary(self, view: View) -> dict[str, Any]:
        snapshot = view.snapshot
        guidance = snapshot.get("guidance") if isinstance(snapshot.get("guidance"), dict) else {}
        return {
            "ref": self._ref_of(view),
            "state": page_state(view.state.status),
            "dish_id": snapshot.get("dish_id"),
            "stage_count": guidance.get("stage_count"),
        }

    def _session(self, view: View, now: float) -> dict[str, Any]:
        snapshot = view.snapshot
        guidance = snapshot.get("guidance") if isinstance(snapshot.get("guidance"), dict) else {}
        state = page_state(view.state.status)
        instructions = guidance.get("instructions")
        return {
            "ref": self._ref_of(view),
            "state": state,
            "backend_status": view.state.status,
            # Backend 快照只有菜谱编号，没有菜名。
            "dish_name": None,
            "dish_id": snapshot.get("dish_id"),
            "step": {
                "index": guidance.get("stage_index"),
                "count": guidance.get("stage_count"),
                "title": view.state.step_title,
                "instructions": [str(text) for text in instructions]
                if isinstance(instructions, list)
                else [],
                "completion_prompt": str(guidance.get("completion_prompt") or ""),
                "awaiting_confirmation": guidance.get("awaiting_confirmation") is True,
            },
            "timer": reported_timer(view.state, snapshot, now),
            "buttons": ["previous"] * (state == "in_progress" and bool(view.state.previous_goal_id)) + BUTTONS.get(state, []),
            "view_ref": view.ref,
        }

    def status(self) -> dict[str, Any]:
        now = self.clock()
        with self._lock:
            view, ended = self._view, self._ended
            reachable, last_ok = self._reachable, self._last_ok
            started, ok = self._started, self._ok
        if ended is not None and now - ended["ended_at"] > ENDED_SECONDS:
            ended = None
        return {
            "ok": True,
            "service": "nomacook-cam-bridge",
            "version": __version__,
            "backend_reachable": reachable,
            "last_refresh_at": _iso(last_ok) if last_ok is not None else None,
            "refresh_age_seconds": round(now - last_ok, 1) if last_ok is not None else None,
            "refresh_started": started,
            "refresh_ok": ok,
            "poll_seconds": self.interval(),
            "active": view is not None and view.state.status not in {"completed", "forced_stopped"},
            "session": self._session(view, now) if view is not None else None,
            "ended": {**ended, "ended_at": _iso(ended["ended_at"])} if ended else None,
        }
