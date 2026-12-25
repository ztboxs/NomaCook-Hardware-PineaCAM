"""把 Bridge 状态、Harness 日志事件和触摸合成要画的一屏。不依赖 MaixPy，电脑上可测。

状态到屏幕：
- 开不了（O5 Harness 在运行、没扫码绑定、没配置）→ 提示屏，只能退出；
- 语音（Harness）只在做菜进行中或暂停时运行，见 cooking、may_stop；没在运行不算出错；
- Harness 意外退出 → 自动重启一次；再退出 → 提示屏，用户可以手动重启一次；再退出 → 只能退出；
- 连不上本机 Bridge 超过 3 秒、Bridge 连不上 Backend、或语音连接断开后在重连 → 断网屏；
- 运行中的 Bridge 版本太旧 → 提示屏，要求重装；
- 做完或被结束，而且这次打开期间见过这一单在做 → 做完屏（30 分钟）；没见过（退出再打开）→ 待机屏；
- 没有会话 → 待机屏；会话还没在手机上开始 → 摆放确认屏。这两屏能打开设置，开始做菜就自动关上；
- 断网、或语音停了等重启时，最近一次读到的当前步骤计时在本机倒数到零 → 也是时间到屏，写明断网或
  语音停了的原因，状态没同步时写明，没有提交按钮；恢复后以最新状态为准；
- 当前步骤的计时已到点 → 时间到屏（本机倒数到零就算，不等 Backend 标记）；计时进行中 → 计时屏；
  其余（含暂停）→ 做菜中屏。时间到只是提醒，步骤仍要用户确认；
- 时间到屏显示 15 秒或点一下中间的卡片就关掉，同一个计时不再弹，回到这时本来该显示的那一屏。

收起 / 展开：每次打开都是展开的，之后只听用户的，不自动改。时间到、断网、语音停了、待机、做完和提示屏
不管收没收起都整屏显示，过后回到用户选的样子。
"""

from __future__ import annotations

import math
from typing import Any

from . import settings
from .logs import Voice
from .screens import AMBER, CORAL, FOLDABLE, GREEN, LABELS, MUTED, OFFLINE_TEXT, SAGE, Button, Line, Page

BRIDGE_GRACE = 3.0
BACKEND_GRACE = 5.0
TOAST_OK = 4.0
TOAST_FAIL = 7.0
EXIT_CONFIRM = 3.0
# 按下后一直没有结果时，按钮恢复可点（Bridge 每个动作最长 12 秒）。
PENDING_LIMIT = 16.0
READ_TOOLS = {"get_cooking_context"}
UNKNOWN_TEXT = "没有等到结果，不确定有没有生效，请看手机上的步骤。"
# 换步骤之前就到的字幕在新步骤里不再显示，不让上一步的话盖在新步骤上。
# 留 2 秒余量：确认步骤的那句口播可能比屏幕读到新步骤早一点点到。
STEP_GRACE = 2.0
# 这 2 秒里到的那句：换步前就被打断的立刻让开，没打断的说完再留 3 秒。
STEP_LINGER = 3.0
# 刚到点时「时间到」大卡闪这么久，之后静止。
FLASH_SECONDS = 10.0
FLASH_HALF = 0.5
# 「时间到」从本页第一次显示这个计时算起，过这么久自己关掉。
TIMEUP_SECONDS = 15.0
# 做菜结束后，语音把最后一句说完再停，最多等这么久。
LAST_WORDS = 8.0
# 结束前后这么久之内有过语音动作，就是用户用语音结束的：等它说完动作的结果。
VOICE_ENDED = 6.0
# 「说完了」是估算的，多留一点。
LAST_TAIL = 0.5
# /status 要有 ref 和拉取编号，页面报就绪也要它转告手机。
BRIDGE_NEEDED = (0, 5, 0)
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
        # 当前计时几点到（本机时钟）：(Backend 的 due_at, 时刻)。
        self._due: tuple[str, float] | None = None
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
        self._screen = ""
        # 最近弹出过「时间到」的计时（Backend 的 due_at，重设、延长都会变）和第一次显示的时刻；点掉的记负无穷。
        self._alert: tuple[object, float] | None = None
        self._cut = False  # 断网时弹过「时间到」，还没恢复
        self._cooked: object = _UNSET  # 这次打开期间见过在做的那一单（/status 的 ref）
        # 这次打开之后，Bridge 成功读到过 Backend 没有。之前的状态可能早就过时了，不能凭它启动语音。
        self.fresh = False
        self._before: int | None = None  # 到这个编号为止的拉取都在打开之前就开始了
        self.voice_on = False  # 语音程序在不在运行，由主循环告诉
        self._voice_ref: object = None  # 现在的对话是哪一单的
        self._over: float | None = None  # 语音还在运行时，什么时候发现做菜结束了
        self.settings = False
        self.levels = {name: settings.DEFAULTS[name] for name in settings.FIELDS}  # 音量、麦克风

    # 输入

    def update_status(self, status: dict[str, Any] | None, fetched_at: float, failed_since: float | None) -> None:
        self.status, self.fetched_at, self.bridge_failed_since = status, fetched_at, failed_since
        session = self._session()
        # 没有会话时看 Bridge 成功读过没有：读过就是会话已经结束；还没读过（刚重启）就先留着旧的。
        if session is not None or (status or {}).get("refresh_age_seconds") is not None:
            self._known, self._known_at = session, fetched_at
        self._check_fresh(status or {})
        if self.cooking():
            if self.fresh:
                self._cooked = self._known.get("ref")
        elif self._state() == "not_started":
            self._cooked = _UNSET  # 新的一单，还没见它开始
        self._keep_due(session, fetched_at)
        step = (session.get("step") or {}) if session else {}
        key = None if session is None else (session.get("dish_id"), step.get("index"), step.get("title"))
        if key != self._step_key:
            if self._step_key is not _UNSET:
                self.step_since = fetched_at
            self._step_key = key

    def _check_fresh(self, status: dict[str, Any]) -> None:
        started, ok = status.get("refresh_started"), status.get("refresh_ok")
        if self.fresh or not isinstance(started, int) or not isinstance(ok, int):
            return
        if self._before is None:
            self._before = started
        elif started < self._before:
            self._before = 0  # Bridge 在这之后重启过，它的每次拉取都在打开之后
        self.fresh = ok > self._before

    def _keep_due(self, session: dict[str, Any] | None, fetched_at: float) -> None:
        """Bridge 给的剩余秒数是向上取整的，每次读到推出来的到点时刻最多晚 1 秒，忽早忽晚。同一个计时
        沿用已有的较早那个，倒计时就不会往回跳；差到 1 秒以上（对时、延长）以新的为准。"""
        timer = (session or {}).get("timer")
        due_at = timer.get("due_at") if isinstance(timer, dict) else None
        if not isinstance(due_at, str) or not isinstance(timer.get("remaining_seconds"), int):
            return
        due = fetched_at + timer["remaining_seconds"]
        if self._due and self._due[0] == due_at and due - 1 < self._due[1] <= due:
            due = self._due[1]
        self._due = due_at, due

    # 语音该不该运行

    def _state(self) -> object:
        return self._known.get("state") if self._known else None

    def cooking(self) -> bool:
        """做菜进行中或暂停。按最近一次有效的状态：Backend 或 Bridge 暂时读不到不算结束。"""
        return self._state() in {"in_progress", "paused"}

    def voice_wanted(self) -> bool:
        """该启动语音了：这次打开后确实读到这一单在做。启动以后断网不停，见 cooking。"""
        return self.fresh and self.cooking() and not self._bridge_too_old()

    def switched(self) -> bool:
        """已经在做另一单了，中间那次结束没看到。"""
        return self.voice_on and self.cooking() and self._known.get("ref") != self._voice_ref

    def _bridge_too_old(self) -> bool:
        if self.status is None:
            return False
        try:
            return tuple(int(part) for part in str(self.status.get("version")).split(".")[:3]) < BRIDGE_NEEDED
        except ValueError:
            return True

    def may_stop(self, now: float) -> bool:
        """做菜结束了，语音还在运行：最后一句说完没有，最多等 LAST_WORDS。"""
        if self._over is None:
            self._over = now
        if now - self._over >= LAST_WORDS:
            return True
        voice = self.voice
        if voice.current_tool(now) or now < voice.speaking_until + LAST_TAIL:
            return False
        # 用语音结束的：动作刚有结果，它还没来得及说，等到说了这一句。
        return voice.tool_done_at < self._over - VOICE_ENDED or voice.subtitle_at > voice.tool_done_at

    def ending(self) -> bool:
        """已经在等它说完了：这时新的一单开始也先停掉再重新启动，不带着上一单的对话。"""
        return self._over is not None

    def voice_started(self) -> None:
        self.voice, self.voice_on, self._over = Voice(), True, None
        self._voice_ref = (self._known or {}).get("ref")

    def voice_stopped(self) -> None:
        """我们主动停的，已经收干净：不算意外退出，不动自动、手动重启的次数。"""
        self.voice, self.voice_on, self._over = Voice(), False, None
        self.harness_exit = None
        self.pending = ""

    def say(self, text: str, now: float) -> None:
        self.toast = (text, False, now + TOAST_FAIL)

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
            voice = "语音还能用，也可以" if self.voice_on else "可以"
            return "屏幕连不上 NomaCook", voice + "在手机上继续。正在重新连接 Bridge。"
        if self.status is None and now - self.started >= BRIDGE_GRACE * 2:
            return "屏幕连不上 NomaCook", "请确认 NomaCook Bridge 服务已经启动。"
        status = self.status or {}
        age = status.get("refresh_age_seconds")
        if status.get("backend_reachable") is False and (not wait or age is None or age >= BACKEND_GRACE):
            return "网络断了", OFFLINE_TEXT
        if not wait and status.get("backend_reachable") is None:
            return "正在重新连接", "NomaCook Bridge 刚启动，正在读取最新步骤。也可以在手机上继续。"
        if self.voice.ever_ready and self.voice.link in {"connecting", "reconnecting"}:
            return "网络断了", "先关小火。语音连接恢复后会回到这一步，也可以在手机上继续。"
        return None

    def _toast(self, now: float) -> Line | None:
        if self.toast and now >= self.toast[2]:
            self.toast = None
        return Line(self.toast[0], SAGE if self.toast[1] else CORAL, "toast") if self.toast else None

    def _speech(self, now: float) -> Line | None:
        text = "" if self._stale_subtitle(now) else self.voice.caption(now)  # 上一步的话，不留在新步骤上
        return Line(text, None, "speech") if text else None

    def _status(self, now: float, session: dict[str, Any]) -> Line:
        """在说、在听、正在调用工具、启动中、已暂停。"""
        if self.voice.speaking(now):
            return Line("在说", CORAL)
        tool = self.voice.current_tool(now)
        if tool:
            return Line("正在读取步骤…" if tool in READ_TOOLS else "正在提交…", AMBER)
        if not self.voice.ever_ready or self.voice.link != "ready":
            return Line("语音启动中…", MUTED)
        if session.get("state") == "paused":
            return Line("已暂停 · 说“继续”或点继续", MUTED)
        if (session.get("step") or {}).get("awaiting_confirmation"):
            return Line("在听 · 说“好了”进入下一步", GREEN)
        return Line("在听", GREEN)

    def page(self, now: float) -> Page:
        page = self._page(now)
        if page.screen == "timeup":
            key = self._timer_key()
            if self._alert is None or self._alert[0] != key:
                self._alert = key, now
            shown = now - self._alert[1]
            page.flash = shown < FLASH_SECONDS and int(shown / FLASH_HALF) % 2 == 1
        self._screen = page.screen
        if self.collapsed and page.screen in FOLDABLE:
            # 收起后看不见的内容不放进页面：它们变了也不用重画。
            return Page(page.screen, picture=page.picture, collapsed=True)
        return page

    def next_change(self, now: float) -> float:
        """倒计时的数字下次变、或「时间到」下次换颜色、关掉的时刻；没有就是无穷大。"""
        if self._screen == "timeup" and self._alert:
            since = self._alert[1]
            shown = now - since
            return since + ((int(shown / FLASH_HALF) + 1) * FLASH_HALF if shown < FLASH_SECONDS else TIMEUP_SECONDS)
        left = self._time_left(self._known, self._known_at, now) if self._known else None
        return now + left - math.ceil(left) + 1 if left is not None and left > 0 else math.inf

    def _page(self, now: float) -> Page:
        self._expire(now)
        if self.notice is not None:
            return Page("notice", heading=self.notice[0], detail=self.notice[1])
        if self.harness_exit is not None:
            if not self.harness_clean:
                detail = "后台还有语音程序没退出，不能重启。请先退出，等一会儿再打开；还不行就重启设备。"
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
        if self._bridge_too_old():
            need = ".".join(map(str, BRIDGE_NEEDED))
            detail = f"需要 {need} 以上，现在运行的是 {self.status.get('version')}。请退出 NomaCook，按说明重新安装 Bridge。"
            return Page("notice", heading="Bridge 版本太旧", detail=detail)
        session = self._session()
        base = self._base(session)
        toast = self._toast(now)
        base.line, base.pending = toast or self._speech(now), self.pending
        time_up = self._time_up(now)
        # 断网时的「时间到」关掉后直接是断网页，不再等宽限期，免得先闪一下做菜屏。
        cut = time_up or self._cut and self._overdue(now)
        offline = self._offline(now, wait=not cut)
        self._cut = cut and offline is not None
        if offline is not None:
            if time_up:
                page = self._blocked_timeup(offline[0], offline[1] + "恢复后再确认这一步。", [])
                page.line = toast
                return page
            base.screen, base.heading, base.detail = "offline", offline[0], offline[1]
            base.buttons, base.line = [], toast
            return base
        state = session.get("state") if session else None
        if session is None or state in {"completed", "stopped"}:
            ended = (self.status or {}).get("ended") if session is None else {**session, "stage_count": base.count}
            finished = isinstance(ended, dict) and ended.get("state") in {"completed", "stopped", "ended"}
            if finished and ended.get("ref") == self._cooked:
                self.settings = False
                base.screen, base.variant = "done", str(ended["state"])
                base.count = ended.get("stage_count") if isinstance(ended.get("stage_count"), int) else None
                return base
            if self.settings:
                return self._settings_page(toast)
            base = Page("idle", picture=self.picture, line=base.line)
            reachable = (self.status or {}).get("backend_reachable") is True
            base.chips = [
                ("已联网" if reachable else "联网中", reachable),
                ("已扫码绑定", True),
                ("语音正在关" if self.voice_on else "开始后能对话", False),
            ]
            return base
        if state == "not_started":
            if self.settings:
                return self._settings_page(toast)
            base.screen = "placement"
            return base
        self.settings = False
        left = self._time_left(session, self.fetched_at, now)
        if left is None:
            base.screen = "main"
        elif left <= 0:
            base.screen = "timeup" if time_up else "main"
        else:
            base.screen, base.timer = "timer", clock_text(math.ceil(left))
        if base.screen != "main":
            base.line = toast  # 计时和时间到不出字幕，也不写在说、在听
        elif base.line is None:
            base.status = self._status(now, session)
        return base

    def _settings_page(self, toast: Line | None) -> Page:
        return Page("settings", line=toast, levels=dict(self.levels))

    def _time_left(self, session: dict[str, Any], fetched_at: float, now: float) -> float | None:
        """当前步骤的计时还剩几秒，到点了不大于 0，没有计时是 None。

        本机倒数到零就算到点：Backend 每 5 秒才扫一次到点，再加上拉取间隔，等它标记会停在 00:00。
        """
        timer = session.get("timer")
        if not isinstance(timer, dict) or not timer.get("for_current_step"):
            return None
        if timer.get("elapsed"):
            return 0.0
        remaining = timer.get("remaining_seconds")
        if self._due and timer.get("due_at") == self._due[0]:
            return self._due[1] - now
        return remaining - (now - fetched_at) if isinstance(remaining, int) else None

    def _time_up(self, now: float) -> bool:
        """当前步骤的计时到点了，「时间到」还没关掉。"""
        closed = self._alert and self._alert[0] == self._timer_key() and now - self._alert[1] >= TIMEUP_SECONDS
        return self._overdue(now) and not closed

    def _overdue(self, now: float) -> bool:
        """最近一次有效状态里，当前步骤的计时到点没有。断网、等重启时也按它。"""
        session = self._known
        if session is None or session.get("state") not in {"in_progress", "paused"}:
            return False
        left = self._time_left(session, self._known_at, now)
        return left is not None and left <= 0

    def _timer_key(self) -> object:
        return ((self._known or {}).get("timer") or {}).get("due_at")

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
        page = Page("main", picture=self.picture)
        if session is None:
            return page
        step = session.get("step") or {}
        page.dish = str(session.get("dish_name") or "")
        page.index = step.get("index") if isinstance(step.get("index"), int) else None
        page.count = step.get("count") if isinstance(step.get("count"), int) else None
        page.title = str(step.get("title") or "")
        page.paused = session.get("state") == "paused"
        page.buttons = [name for name in session.get("buttons") or [] if name in LABELS]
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
                self.collapsed = not self.collapsed
                return None
            if button.name == "close":
                # 只关屏上这个计时的「时间到」，不提交任何动作。
                self._alert = self._alert and (self._alert[0], -math.inf)
                return None
            if button.name == "exit":
                return self._exit(now)
            if button.name in {"settings", "settings_done"}:
                self.settings = button.name == "settings"
                self.toast = None
                return None
            item, _, move = button.name.partition("_")
            if item in self.levels:
                if move != "test":
                    self.levels[item] = settings.step(self.levels[item], move == "up")
                self.toast = None
                return ("level", item)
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
