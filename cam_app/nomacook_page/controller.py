"""把 Bridge 状态、Harness 日志事件和触摸合成要画的一屏。不依赖 MaixPy，电脑上可测。

状态到屏幕：
- 开不了（O5 Harness 在运行、没扫码绑定、没配置）→ 提示屏，只能退出；
- Harness 意外退出 → 自动重启一次；再退出 → 提示屏，用户可以手动重启一次；再退出 → 只能退出；
- 连不上本机 Bridge 超过 3 秒、Bridge 连不上 Backend、或语音连接断开后在重连 → 断网屏；
- 没有进行中的会话：30 分钟内刚做完 → 做完屏，否则 → 待机屏；
- 会话还没在手机上开始 → 摆放确认屏；做完或被结束 → 做完屏；
- 断网、或语音停了等重启时，最近一次读到的当前步骤计时在本机倒数到零 → 也是时间到屏，写明断网或
  语音停了的原因，状态没同步时写明，没有提交按钮；恢复后以最新状态为准；
- 当前步骤的计时已到点 → 时间到屏（本机倒数到零就算，不等 Backend 标记）；计时进行中 → 计时屏；
  其余（含暂停）→ 做菜中屏。时间到只是提醒，步骤仍要用户确认。

收起 / 展开：每次打开都是展开的。只有做菜中、计时、摆放确认三屏能收起；进入摆放确认、开始做菜、
开始计时各自动展开一次（之后可以再收起），有触摸结果时也展开。时间到、断网、待机、做完和提示屏
不管收没收起都整屏显示。
"""

from __future__ import annotations

from typing import Any

from .logs import Voice
from .screens import AMBER, CORAL, GREEN, MUTED, OFFLINE_TEXT, SAGE, Button, Line, Page

BRIDGE_GRACE = 3.0
BACKEND_GRACE = 5.0
TOAST_OK = 4.0
TOAST_FAIL = 7.0
EXIT_CONFIRM = 3.0
# 按下后一直没有结果时，按钮恢复可点（Bridge 每个动作最长 12 秒）。
PENDING_LIMIT = 16.0
UNKNOWN_TEXT = "没有等到结果，不确定有没有生效，请看手机上的步骤。"
READ_TOOLS = {"get_cooking_context"}
# 换步骤之前就到的字幕在新步骤里不再显示，不让上一步的话盖在新步骤上。
# 留 2 秒余量：确认步骤的那句口播可能比屏幕读到新步骤早一点点到。
STEP_GRACE = 2.0
# 这 2 秒里到的那句：换步前就被打断的立刻让开，没打断的说完再留 3 秒。
STEP_LINGER = 3.0
# 刚到点时整屏闪这么久，之后静止。
FLASH_SECONDS = 10.0
FLASH_HALF = 0.5
_UNSET = object()


def clock_text(seconds: int) -> str:
    seconds = max(0, int(seconds))
    if seconds >= 3600:
        return f"{seconds // 3600}:{seconds % 3600 // 60:02d}:{seconds % 60:02d}"
    return f"{seconds // 60:02d}:{seconds % 60:02d}"


class Controller:
    def __init__(self, started: float) -> None:
        self.started = started
        self.voice = Voice()
        self.status: dict[str, Any] | None = None
        self.fetched_at = 0.0
        self.bridge_failed_since: float | None = None
        # 最近一次有效的会话和取到它的时刻。断网时 Bridge 重启过，/status 里会没有会话，靠它继续倒计时。
        self._known: dict[str, Any] | None = None
        self._known_at = 0.0
        self.notice: tuple[str, str] | None = None
        self.harness_exit: int | None = None
        # Harness 退出后它留下的进程是否都收干净了。没收干净时不能重启。
        self.harness_clean = True
        # 每次打开最多自动重启一次、手动重启一次，分开计。手动用过之后不再自动。
        self.auto_restart_used = False
        self.restart_used = False
        self.toast: tuple[str, bool, float] | None = None
        # 正在等结果的那一笔：按钮名给屏幕显示，编号用来认领结果。
        self.pending = ""
        self.pending_op = 0
        self.pending_since = 0.0
        self._ops = 0
        self.exit_armed_until = 0.0
        self.buttons: list[Button] = []
        self.shown: dict[str, Any] | None = None
        self.stop = False
        self._step_key: object = _UNSET
        self.step_since = float("-inf")
        self.collapsed = False
        self.picture = False  # 取景画面在不在屏幕上，由主循环告诉
        self._placing = False
        self._screen = ""
        self._timeup_since = 0.0
        self._dismissed: object = None  # 点过「收起」的那条按钮结果：不再把页面顶开

    # 输入

    def update_status(self, status: dict[str, Any] | None, fetched_at: float, failed_since: float | None) -> None:
        self.status, self.fetched_at, self.bridge_failed_since = status, fetched_at, failed_since
        session = self._session()
        # 没有会话时看 Bridge 成功读过没有：读过就是会话已经结束；还没读过（刚重启）就先留着旧的。
        if session is not None or (status or {}).get("refresh_age_seconds") is not None:
            self._known, self._known_at = session, fetched_at
        step = (session.get("step") or {}) if session else {}
        key = None if session is None else (session.get("dish_id"), step.get("index"), step.get("title"))
        if key != self._step_key:
            if self._step_key is not _UNSET:
                self.step_since = fetched_at
            self._step_key = key
        placing = session is not None and session.get("state") == "not_started"
        if placing != self._placing:
            self._placing = placing
            self.collapsed = False  # 进入摆放、开始做菜：都从展开开始

    def harness_exited(self, code: int, clean: bool = True) -> None:
        self.harness_exit = code
        self.harness_clean = clean
        self.pending = ""

    def harness_restarted(self, auto: bool = False) -> None:
        self.harness_exit = None
        if auto:
            self.auto_restart_used = True
        else:
            self.restart_used = True
        self.voice = Voice()
        self._screen = ""  # 重启时关过屏：重新开屏后，时间到要再闪一遍

    def _can_auto_restart(self) -> bool:
        return self.harness_exit is not None and self.harness_clean and not (self.auto_restart_used or self.restart_used)

    def _online(self) -> bool:
        return self.bridge_failed_since is None and (self.status or {}).get("backend_reachable") is True

    def auto_restart_due(self, now: float) -> bool:
        """现在该不该自动重启。断网时等网络恢复，免得白白用掉唯一一次；用户正在点退出时不重启。"""
        leaving = self.stop or self.notice is not None or now < self.exit_armed_until
        return self._can_auto_restart() and self._online() and not leaving

    def _expire(self, now: float) -> None:
        """等结果超过 PENDING_LIMIT：结算和画屏用同一个截止时间，超时就明说结果未知。"""
        if self.pending and now - self.pending_since > PENDING_LIMIT:
            self.pending = ""
            self.toast = (UNKNOWN_TEXT, False, now + TOAST_FAIL)

    def touch_result(self, op: int, result: dict[str, Any], now: float) -> None:
        """只结算正在等的那一笔。重启语音、超时之后才回来的旧结果直接丢弃。"""
        self._expire(now)
        if not self.pending or op != self.pending_op:
            return
        self.pending = ""
        ok = result.get("ok") is True and result.get("accepted") is True
        text = str(result.get("message") or ("已提交" if ok else "没有提交成功"))
        self.toast = (text, ok, now + (TOAST_OK if ok else TOAST_FAIL))

    # 选屏

    def _session(self) -> dict[str, Any] | None:
        session = self.status.get("session") if self.status else None
        return session if isinstance(session, dict) else None

    def _offline(self, now: float, wait: bool = True) -> tuple[str, str] | None:
        """断网的标题和说明。wait：等过宽限期才算，免得一次失败就闪断网页；到点时不等，一失败就算。"""
        if self.bridge_failed_since is not None and (not wait or now - self.bridge_failed_since >= BRIDGE_GRACE):
            return "屏幕连不上 NomaCook", "语音还能用，也可以在手机上继续。正在重新连接 Bridge。"
        if self.status is None and now - self.started >= BRIDGE_GRACE * 2:
            return "屏幕连不上 NomaCook", "请确认 NomaCook Bridge 服务已经启动。"
        status = self.status or {}
        age = status.get("refresh_age_seconds")
        if status.get("backend_reachable") is False and (not wait or age is None or age >= BACKEND_GRACE):
            return "网络断了", ""
        if not wait and status.get("backend_reachable") is None:
            return "正在重新连接", "NomaCook Bridge 刚启动，正在读取最新步骤。也可以在手机上继续。"
        if self.voice.ever_ready and self.voice.link in {"connecting", "reconnecting"}:
            return "网络断了", "先关小火。语音连接恢复后会回到这一步，\n也可以在手机上继续。"
        return None

    def _line(self, now: float, session: dict[str, Any] | None) -> Line | None:
        """触摸结果优先，其次是语音状态。"""
        if self.toast and now >= self.toast[2]:
            self.toast = None
        if self.toast:
            text, ok, _ = self.toast
            return Line(text, SAGE if ok else CORAL, "toast")
        return self._status(now, session)

    def _status(self, now: float, session: dict[str, Any] | None) -> Line | None:
        """在说、在听、正在调用工具、启动中、已暂停。字幕另外显示，不和这一行抢位置。"""
        if self.voice.speaking(now):
            return Line("在说", CORAL)
        tool = self.voice.current_tool(now)
        if tool:
            return Line("正在读取步骤…" if tool in READ_TOOLS else "正在提交…", AMBER)
        if not self.voice.ever_ready or self.voice.link != "ready":
            return Line("语音启动中…", MUTED)
        if session is None:
            return None
        if session.get("state") == "paused":
            return Line("已暂停 · 说“继续”或点继续", MUTED)
        step = session.get("step") or {}
        if step.get("awaiting_confirmation"):
            return Line("在听 · 说“好了”进入下一步", GREEN)
        return Line("在听", GREEN)

    def page(self, now: float) -> Page:
        page = self._page(now)
        if page.screen == "timer" and self._screen != "timer":
            self.collapsed = False  # 开始计时：收起着也弹出来
        if page.screen == "timeup":
            if self._screen != "timeup":
                self._timeup_since = now
            shown = now - self._timeup_since
            page.flash = shown < FLASH_SECONDS and int(shown / FLASH_HALF) % 2 == 0
        self._screen = page.screen
        page.collapsed = self.collapsed and not self._popped()  # 哪些屏能收起由 screens.draw 决定
        return page

    def _popped(self) -> bool:
        """按钮结果暂时把收起的页面顶开（不改收起状态，结果过后照旧收起）。"""
        return self.toast is not None and self.toast is not self._dismissed

    def _page(self, now: float) -> Page:
        self._expire(now)
        armed = now < self.exit_armed_until
        if self.notice is not None:
            return Page("notice", heading=self.notice[0], detail=self.notice[1], exit_armed=armed)
        if self.harness_exit is not None:
            if not self.harness_clean:
                detail = "后台还有语音程序没退出，不能重启。请退出 NomaCook，等一会儿再打开；还不行就重启设备。"
                buttons = []
            elif self.restart_used:
                detail = "已经重启过。请退出后重新打开 NomaCook，或在手机上继续。"
                buttons: list[str] = []
            elif self.auto_restart_used:
                detail = "已经自动重启过一次，又停了。可以再手动重启一次，或在手机上继续。"
                buttons = ["restart"]
            elif self._online():
                detail = "正在自动重启，请稍等。也可以在手机上继续。"
                buttons = []
            else:
                detail = "网络恢复后会自动重启一次。也可以现在手动重启，或在手机上继续。"
                buttons = ["restart"]
            heading = "语音助手停了"
            if self._time_up(now):
                return self._blocked_timeup(heading, detail, buttons)
            return Page("notice", heading=heading, detail=detail, buttons=buttons, pending=self.pending)
        session = self._session()
        line = self._line(now, session)
        base = self._base(session)
        base.line, base.pending, base.exit_armed = line, self.pending, armed
        base.status = line if line is None or line.kind != "toast" else self._status(now, session)
        base.subtitle, base.subtitle_alpha = self.voice.caption(now)
        if base.subtitle and self._stale_subtitle(now):
            base.subtitle, base.subtitle_alpha = "", 0.0  # 上一步的话，不留在新步骤上
        base.speaking = self.voice.speaking(now)
        time_up = self._time_up(now)
        offline = self._offline(now, wait=not time_up)
        if offline is not None:
            if time_up:
                detail = (offline[1] or OFFLINE_TEXT).replace("\n", "") + "恢复后再确认这一步。"
                page = self._blocked_timeup(offline[0], detail, [])
                page.exit_armed = armed
                page.line = line if line is not None and line.kind == "toast" else None
                return page
            base.screen, base.heading, base.detail = "offline", offline[0], offline[1]
            base.buttons = []
            if line is not None and line.kind == "hint":
                base.line = None
            return base
        if session is None:
            ended = (self.status or {}).get("ended")
            if isinstance(ended, dict) and ended.get("state") in {"completed", "stopped", "ended"}:
                base.screen, base.variant = "done", str(ended["state"])
                base.count = ended.get("stage_count") if isinstance(ended.get("stage_count"), int) else None
                return base
            base.screen = "idle"
            reachable = (self.status or {}).get("backend_reachable") is True
            link = self.voice.link == "ready"
            base.chips = [
                ("已联网" if reachable else "联网中", reachable),
                ("已扫码绑定", True),
                ("语音就绪" if link else "语音启动中", link),
            ]
            return base
        state = session.get("state")
        if state == "not_started":
            base.screen, base.picture = "placement", self.picture
            return base
        if state in {"completed", "stopped"}:
            base.screen, base.variant = "done", str(state)
            return base
        left = self._time_left(session, self.fetched_at, now)
        if left is None:
            base.screen = "main"
        elif left <= 0:
            base.screen = "timeup"
        else:
            base.screen, base.timer = "timer", clock_text(left)
        return base

    @staticmethod
    def _time_left(session: dict[str, Any], fetched_at: float, now: float) -> float | None:
        """当前步骤的计时还剩几秒，到点了不大于 0，没有计时是 None。

        本机倒数到零就算到点：Backend 每 5 秒才扫一次到点，再加上拉取间隔，等它标记会停在 00:00。
        """
        timer = session.get("timer")
        if not isinstance(timer, dict) or not timer.get("for_current_step"):
            return None
        if timer.get("elapsed"):
            return 0.0
        remaining = timer.get("remaining_seconds")
        return remaining - (now - fetched_at) if isinstance(remaining, int) else None

    def _time_up(self, now: float) -> bool:
        """最近一次有效状态里，当前步骤的计时到点没有。断网、等重启时用。"""
        session = self._known
        if session is None or session.get("state") not in {"in_progress", "paused"}:
            return False
        left = self._time_left(session, self._known_at, now)
        return left is not None and left <= 0

    def _blocked_timeup(self, heading: str, detail: str, buttons: list[str]) -> Page:
        """断网或语音停了时的时间到：保留原因，没有暂停、继续和确认按钮。"""
        page = self._base(self._known)
        page.screen, page.blocked, page.detail, page.buttons = "timeup", heading, detail, buttons
        if not self._online():
            page.blocked += " · 步骤状态还没同步"
        return page

    def _stale_subtitle(self, now: float) -> bool:
        """这句是不是换步骤之前说的、该让开了。"""
        voice = self.voice
        if voice.subtitle_at >= self.step_since:
            return False
        if voice.subtitle_at < self.step_since - STEP_GRACE or voice.cut:
            return True
        return now >= max(voice.subtitle_at, voice.speaking_until) + STEP_LINGER

    def _base(self, session: dict[str, Any] | None) -> Page:
        page = Page("main")
        if session is None:
            return page
        step = session.get("step") or {}
        page.dish = str(session.get("dish_name") or "")
        page.index = step.get("index") if isinstance(step.get("index"), int) else None
        page.count = step.get("count") if isinstance(step.get("count"), int) else None
        page.title = str(step.get("title") or "")
        page.prompt = str(step.get("completion_prompt") or "")
        page.paused = session.get("state") == "paused"
        page.buttons = [name for name in session.get("buttons") or [] if name in {"pause", "resume", "confirm"}]
        return page

    # 触摸

    def show(self, page: Page, buttons: list[Button]) -> None:
        """记下刚画出来的这一屏：点按按它判断，提交的也是这一屏对应的状态。"""
        self.buttons = buttons
        self.shown = self._session()

    def tap(self, x: int, y: int, now: float) -> tuple[str, ...] | None:
        for button in self.buttons:
            if not button.hit(x, y):
                continue
            if button.name == "fold":
                # 按屏上的样子翻转：按钮结果把页面顶开时点「收起」也立刻收起，这条结果不再顶开。
                self.collapsed = not (self.collapsed and not self._popped())
                self._dismissed = self.toast
                return None
            if button.name == "exit":
                return self._exit(now)
            if button.name == "restart":
                if self.harness_exit is None or self.restart_used or not self.harness_clean:
                    return None
                return ("restart",)
            if self.pending:
                return None
            if self._time_up(now) and not self._online():
                return None  # 到点了但状态没同步：屏上还没重画的旧按钮也不提交
            session = self.shown
            view_ref = session.get("view_ref") if session else None
            if not isinstance(view_ref, str) or button.name not in (session or {}).get("buttons", []):
                return None
            self._ops += 1
            self.pending, self.pending_op, self.pending_since = button.name, self._ops, now
            self.toast = None
            return ("touch", button.name, view_ref, self._ops)
        return None

    def _exit(self, now: float) -> tuple[str, ...] | None:
        session = self._known
        cooking = session is not None and session.get("state") in {"in_progress", "paused"}
        if cooking and self.notice is None and self.harness_exit is None and now >= self.exit_armed_until:
            # 做菜中误触退出会停掉语音，先要求再点一次。
            self.exit_armed_until = now + EXIT_CONFIRM
            self.toast = ("再点一次“退出”就关闭 NomaCook", False, now + EXIT_CONFIRM)
            return None
        self.stop = True
        return ("exit",)
