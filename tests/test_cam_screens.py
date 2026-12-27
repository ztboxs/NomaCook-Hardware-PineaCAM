"""状态到屏幕的对应、按钮、字幕行数和布局。电脑上渲染 PNG 需要 Pillow 和思源黑体，缺少时跳过那一项。"""

from __future__ import annotations

import copy
import math
import os
import sys
import tempfile
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT / "cam_app"))
sys.path.insert(0, str(ROOT / "scripts"))

from nomacook_page.canvas import HEIGHT, WIDTH, RecordingCanvas  # noqa: E402
from nomacook_page.controller import BRIDGE_GRACE, TIMEUP_SECONDS, Controller, clock_text  # noqa: E402
from nomacook_page.logs import SUBTITLE_HOLD, Event  # noqa: E402
from nomacook_page.screens import (  # noqa: E402
    BUTTON_H,
    BUTTON_Y,
    CORAL,
    CORAL_DARK,
    CORAL_LIGHT,
    INK,
    TIMEUP,
    WHITE,
    Button,
    apart,
    draw,
)

NOW = 1000.0
STEP = {
    "index": 2,
    "count": 5,
    "title": "炒鸡蛋并盛出",
    "instructions": ["把鸡蛋炒成块后盛入备用盘。"],
    "completion_prompt": "鸡蛋凝固成块就可以盛出。",
    "awaiting_confirmation": True,
}
STATUS = {
    "ok": True,
    "version": "0.5.0",
    "backend_reachable": True,
    "refresh_age_seconds": 0.5,
    "active": True,
    "session": {
        "state": "in_progress",
        "dish_name": None,
        "step": STEP,
        "timer": None,
        "buttons": ["pause", "confirm"],
        "view_ref": "view-1",
    },
    "ended": None,
}
TIMER = {"status": "scheduled", "remaining_seconds": 150, "elapsed": False, "for_current_step": True}
LONG = "好的，番茄炒软出汁就差不多了。这期间别让它粘锅，火别太大，等番茄炒软了再把刚才盛出来的鸡蛋倒回去翻炒均匀。"
# 按钮热区比画出来的按钮向上多收 8px。
HIT_TOP = BUTTON_Y - 8


def status(**session: object) -> dict:
    value = copy.deepcopy(STATUS)
    value["session"].update(session)
    return value


def ready(c: Controller) -> Controller:
    c.voice.apply(Event("link", "ready"), NOW - 10)
    return c


def make(value: dict | None = None, **extra: object) -> Controller:
    c = ready(Controller(NOW - 60))
    c.picture = True
    c.fresh = True  # 这次打开后已经成功读到过
    c.update_status(copy.deepcopy(STATUS) if value is None else value, NOW, None)
    for key, item in extra.items():
        setattr(c, key, item)
    return c


def render(c: Controller, now: float = NOW) -> tuple[str, RecordingCanvas, list]:
    canvas = RecordingCanvas()
    page = c.page(now)
    buttons = draw(canvas, page)
    c.show(page, buttons)
    return page.screen, canvas, buttons


def extent(rects: list) -> tuple[int, int, int, int]:
    """这些矩形合起来的左、上、宽、高。"""
    left, top = min(r[0] for r in rects), min(r[1] for r in rects)
    return left, top, max(r[0] + r[2] for r in rects) - left, max(r[1] + r[3] for r in rects) - top


def card(canvas: RecordingCanvas) -> tuple:
    """「时间到」大卡的颜色；没有是空的。"""
    found = {r[4] for r in canvas.rects if r[2] == 432}
    return found.pop() if len(found) == 1 else ()


class ScreenChoiceTest(unittest.TestCase):
    def test_states_map_to_screens(self) -> None:
        idle = {**STATUS, "active": False, "session": None}
        cases = {
            "main": status(),
            "placement": status(state="not_started", buttons=[]),
            "timer": status(timer=TIMER),
            "timeup": status(timer={**TIMER, "elapsed": True, "remaining_seconds": 0}),
            "idle": idle,
            "done": {**idle, "ended": {"state": "completed", "stage_count": 5}},
        }
        for screen, value in cases.items():
            with self.subTest(screen=screen):
                c = make()  # 做完屏：这次打开见过它在做
                c.update_status(value, NOW, None)
                self.assertEqual(render(c)[0], screen)

    def test_old_bridge_is_said_plainly(self) -> None:
        for version in ("0.4.0", None, "x"):
            with self.subTest(version=version):
                c = make({**STATUS, "version": version})
                screen, canvas, _ = render(c)
                self.assertEqual(screen, "notice")
                self.assertIn("Bridge", canvas.all_text())
                self.assertIn("0.5.0", canvas.all_text())
        for version in ("0.5.0", "0.5.1", "0.10.0", "1.0.0"):
            self.assertEqual(render(make({**STATUS, "version": version}))[0], "main")

    def test_ended_page_needs_this_open_to_have_seen_that_cooking(self) -> None:
        none = {**STATUS, "active": False, "session": None}
        over = {**none, "ended": {"state": "completed", "stage_count": 5, "ref": "a"}}
        still = status(state="completed", buttons=[], ref="a")  # 结束了，会话还在 assignment 里
        for value in (over, still):
            with self.subTest(value=value["session"]):
                # 退出再打开：上一单早就结束了，直接是待机页。
                c = ready(Controller(NOW - 60))
                c.update_status(value, NOW, None)
                self.assertEqual(render(c)[0], "idle")
                for state in ("in_progress", "paused"):
                    c = make(status(state=state, ref="a"))
                    render(c)
                    c.update_status(value, NOW, None)
                    self.assertEqual(render(c)[0], "done")
                # 看见的是上一单；这一单还没开始就取消了，不算做完。
                c = make(status(ref="z"))
                c.update_status(status(state="not_started", buttons=[], ref="a"), NOW, None)
                c.update_status(value, NOW, None)
                self.assertEqual(render(c)[0], "idle")

    def test_paused_shows_resume_only(self) -> None:
        screen, canvas, buttons = render(make(status(state="paused", buttons=["resume"])))
        self.assertEqual(screen, "main")
        self.assertEqual([b.name for b in buttons], ["fold", "exit", "resume"])
        self.assertIn("已暂停", canvas.all_text())

    def test_timer_for_other_step_is_not_shown(self) -> None:
        self.assertEqual(render(make(status(timer={**TIMER, "for_current_step": False})))[0], "main")

    def test_timer_counts_down_between_refreshes(self) -> None:
        c = make(status(timer=TIMER))
        self.assertIn("02:30", render(c)[1].all_text())
        self.assertIn("02:20", render(c, NOW + 10)[1].all_text())
        self.assertIn("00:01", render(c, NOW + 149)[1].all_text())
        self.assertEqual(clock_text(3725), "1:02:05")

    def test_countdown_never_jumps_back(self) -> None:
        # Bridge 每 0.7 秒给一次向上取整的剩余秒数：显示的数只减不增，每秒换一次，不提前到点。
        due, seen = NOW + 60.35, []
        c = make()
        for i in range(650):
            now = NOW + i * 0.1
            if i % 7 == 0:
                left = max(0, math.ceil(due - now))
                c.update_status(status(timer={**TIMER, "remaining_seconds": left, "due_at": "2026-01-01T00:01:00Z"}), now, None)
            page = c.page(now)
            self.assertFalse(page.screen == "timeup" and now < due, now)
            self.assertNotEqual(page.timer, "00:00")
            seen.append(int(page.timer[:2]) * 60 + int(page.timer[3:]) if page.timer else 0)
        self.assertEqual(seen, sorted(seen, reverse=True))
        self.assertEqual(sorted(set(seen)), list(range(62)))
        for number in range(1, 50):  # 读过几次、对准以后，每个数正好停 1 秒，不忽快忽慢
            self.assertIn(seen.count(number), (9, 10, 11), number)
        # 对时或延长后差得多：以新的为准。
        c.update_status(status(timer={**TIMER, "remaining_seconds": 40, "due_at": "2026-01-01T00:01:00Z"}), NOW + 70, None)
        self.assertEqual(c.page(NOW + 70).timer, "00:40")

    def test_local_zero_shows_time_up_without_waiting_for_backend(self) -> None:
        # Backend 每 5 秒才扫一次到点，Bridge 2 秒拉一次：这几秒里不停在 00:00 的计时屏上。
        c = make(status(timer=TIMER))
        self.assertEqual(render(c, NOW + 149.9)[0], "timer")
        screen, canvas, buttons = render(c, NOW + 150)
        self.assertEqual(screen, "timeup")
        self.assertIn("时间到", canvas.all_text())
        # 只换画面，不推进步骤：还是同一步，要用户点了才提交。
        self.assertIn("第 2 / 5 步", canvas.all_text())
        self.assertEqual([b.name for b in buttons], ["close", "exit", "pause", "confirm"])
        # Backend 随后标成到点：还是时间到屏。
        c.update_status(status(timer={**TIMER, "elapsed": True, "remaining_seconds": 0}), NOW + 156, None)
        self.assertEqual(render(c, NOW + 156)[0], "timeup")

    def test_time_up_leaves_when_handled(self) -> None:
        up = status(timer={**TIMER, "elapsed": True, "remaining_seconds": 0})
        cases = {
            "确认后到了下一步": (status(step={**STEP, "index": 3, "title": "炒番茄"},
                              timer={**TIMER, "elapsed": True, "for_current_step": False}), "main"),
            "计时取消": (status(timer=None), "main"),
            "延长计时": (status(timer={**TIMER, "remaining_seconds": 60}), "timer"),
            "做完": (status(state="completed", buttons=[]), "done"),
        }
        for name, (value, expected) in cases.items():
            with self.subTest(name):
                c = make(up)
                self.assertEqual(render(c)[0], "timeup")
                c.update_status(value, NOW + 5, None)
                self.assertEqual(render(c, NOW + 5)[0], expected)

    def test_time_up_flashes_at_first_then_stays_still(self) -> None:
        c = make(status(timer=TIMER), collapsed=True)
        self.assertEqual([b.name for b in render(c, NOW + 149)[2]], ["fold"])
        # 收起着也自动弹出，头 10 秒大卡在珊瑚底白字和白底珊瑚字之间交替；整屏不闪。
        phases = [card(render(c, NOW + 150 + i / 2)[1]) for i in range(20)]
        self.assertEqual(phases, [TIMEUP, WHITE] * 10)
        self.assertEqual({card(render(c, NOW + 160 + i / 2)[1]) for i in range(10)}, {TIMEUP})
        _, canvas, buttons = render(c, NOW + 150.5)
        self.assertEqual(canvas.fills, [])
        # 闪的时候按钮照常在原位。
        self.assertEqual([b.name for b in buttons], ["close", "exit", "pause", "confirm"])

    def due(self, left: int = 0, at: str = "2026-01-01T00:01:00Z", **extra: object) -> dict:
        """当前步骤的计时还剩 left 秒；at 是 Backend 给的到点时间，重设、延长都会变。"""
        return status(timer={**TIMER, "remaining_seconds": left, "elapsed": left <= 0, "due_at": at}, **extra)

    def test_time_up_closes_by_itself_and_stays_closed(self) -> None:
        for collapsed in (False, True):
            with self.subTest(collapsed=collapsed):
                c = make(self.due(10), collapsed=collapsed)
                self.assertEqual(render(c, NOW + 10)[0], "timeup")
                self.assertEqual(c.next_change(NOW + 22), NOW + 10 + TIMEUP_SECONDS)  # 主循环按这个时刻重画
                self.assertEqual(render(c, NOW + 24.9)[0], "timeup")
                screen, _, buttons = render(c, NOW + 25)
                self.assertEqual(screen, "main")
                self.assertEqual([b.name for b in buttons], ["fold"] if collapsed else ["fold", "exit", "pause", "confirm"])
                self.assertEqual(c.next_change(NOW + 25), math.inf)
                # Backend 随后标成到点、暂停再继续：还是同一个计时，不再弹。
                for value in (self.due(), self.due(state="paused", buttons=["resume"]), self.due()):
                    c.update_status(value, NOW + 30, None)
                    self.assertEqual(render(c, NOW + 30)[0], "main")

    def test_fifteen_seconds_start_when_this_page_first_shows_it(self) -> None:
        # 页面打开时早就到点了：也显示满 15 秒。
        c = make(self.due())
        self.assertEqual([render(c, NOW + at)[0] for at in (600, 614.9, 615)], ["timeup", "timeup", "main"])

    def test_tap_on_the_card_only_closes_it(self) -> None:
        for collapsed in (False, True):
            for x, y in ((104, 165), (320, 240), (535, 314)):
                with self.subTest(collapsed=collapsed, x=x, y=y):
                    c = make(self.due(), collapsed=collapsed)
                    render(c)
                    self.assertIsNone(c.tap(x, y, NOW + 1))
                    self.assertEqual((c.pending, c.toast, c.stop, c.collapsed), ("", None, False, collapsed))
                    self.assertEqual(render(c, NOW + 1)[0], "main")
                    self.assertIsNone(c.tap(x, y, NOW + 1.2))  # 手快多点一下，做菜屏上没有东西被点到
                    self.assertEqual((c.pending, c.stop), ("", False))

    def test_card_and_buttons_do_not_share_any_point(self) -> None:
        c = make(self.due(buttons=["previous", "pause", "confirm"]))
        _, _, buttons = render(c)
        for x in range(0, WIDTH, 4):
            for y in range(0, 480, 4):
                hits = [b.name for b in buttons if b.hit(x, y)]
                self.assertLessEqual(len(hits), 1, (x, y))
                self.assertEqual(hits == ["close"], 104 <= x < 536 and 165 <= y < 315, (x, y))
        for x, name in ((110, "previous"), (320, "pause"), (520, "confirm")):
            c.pending = ""
            self.assertEqual(c.tap(x, 426, NOW)[:2], ("touch", name))
        self.assertIsNone(c.tap(320, 240, NOW))  # 正在提交时也能关
        self.assertEqual((c.pending, render(c)[0]), ("confirm", "main"))

    def test_reset_or_extended_timer_pops_up_again(self) -> None:
        for collapsed in (False, True):
            with self.subTest(collapsed=collapsed):
                c = make(self.due(), collapsed=collapsed)
                render(c)
                c.tap(320, 240, NOW + 1)
                self.assertEqual(render(c, NOW + 1)[0], "main")
                c.update_status(self.due(30, at="2026-01-01T00:02:00Z"), NOW + 2, None)
                self.assertEqual(render(c, NOW + 2)[0], "timer")
                _, canvas, _ = render(c, NOW + 32)
                self.assertEqual([card(canvas), card(render(c, NOW + 32.5)[1])], [TIMEUP, WHITE])
                self.assertEqual([render(c, NOW + at)[0] for at in (46.9, 47)], ["timeup", "main"])

    def test_tap_closes_the_timer_on_screen_not_the_new_one(self) -> None:
        # 屏上还是旧的「时间到」，手机刚重设、新的也已经到点：点掉的是旧的。
        c = make(self.due())
        render(c)
        c.update_status(self.due(at="2026-01-01T00:02:00Z"), NOW + 1, None)
        c.tap(320, 240, NOW + 1)
        self.assertEqual(render(c, NOW + 1)[0], "timeup")

    def test_closed_time_up_goes_back_to_the_offline_page(self) -> None:
        def backend(c: Controller) -> str:
            c.update_status({**self.due(), "backend_reachable": False, "refresh_age_seconds": 2}, NOW + 1, None)
            return "网络断了"

        def bridge(c: Controller) -> str:
            c.update_status(c.status, NOW, NOW + 1)
            return "屏幕连不上 NomaCook"

        def restarted(c: Controller) -> str:
            c.update_status({**STATUS, "session": None, "backend_reachable": None, "refresh_age_seconds": None}, NOW + 1, None)
            return "正在重新连接"

        def voice(c: Controller) -> str:
            c.voice.apply(Event("link", "reconnecting"), NOW + 1)
            return "网络断了"

        for cut in (backend, bridge, restarted, voice):
            for tapped in (True, False):
                with self.subTest(cut.__name__, tapped=tapped):
                    c = make(self.due(), collapsed=True)
                    heading = cut(c)
                    self.assertEqual(render(c, NOW + 1)[0], "timeup")
                    if tapped:
                        self.assertIsNone(c.tap(320, 240, NOW + 1.5))
                    # 刚断没多久也直接是断网页，不先闪一下做菜屏或待机屏。
                    screen, canvas, buttons = render(c, NOW + (1.5 if tapped else 16))
                    self.assertEqual((screen, [b.name for b in buttons]), ("offline", ["exit"]))
                    self.assertIn(heading, canvas.all_text())
                    # 恢复后不再弹，回到收起；之后一次失败照旧防抖。
                    c.voice.apply(Event("link", "ready"), NOW + 20)
                    c.update_status(self.due(), NOW + 20, None)
                    screen, _, buttons = render(c, NOW + 20)
                    self.assertEqual((screen, [b.name for b in buttons]), ("main", ["fold"]))
                    c.update_status({**self.due(), "backend_reachable": False, "refresh_age_seconds": 2}, NOW + 21, None)
                    self.assertEqual(render(c, NOW + 21)[0], "main")

    def test_closed_time_up_goes_back_to_the_restart_page(self) -> None:
        for tapped in (True, False):
            with self.subTest(tapped=tapped):
                c = make(self.due(), auto_restart_used=True)
                c.harness_exited(1)
                self.assertEqual(render(c)[0], "timeup")
                if tapped:
                    self.assertIsNone(c.tap(320, 240, NOW + 1))
                screen, canvas, buttons = render(c, NOW + (1 if tapped else 15))
                self.assertEqual((screen, [b.name for b in buttons]), ("notice", ["exit", "restart"]))
                self.assertIn("语音助手停了", canvas.all_text())
                # 重新开屏：关掉的不再弹。
                c.harness_restarted()
                c.voice.apply(Event("link", "ready"), NOW + 20)
                self.assertEqual(render(c, NOW + 20)[0], "main")

    def test_restart_does_not_start_the_fifteen_seconds_again(self) -> None:
        c = make(self.due())
        render(c)
        c.harness_exited(1)
        c.harness_restarted(auto=True)
        c.voice.apply(Event("link", "ready"), NOW + 9)
        self.assertEqual([render(c, NOW + at)[0] for at in (9, 14.9, 15)], ["timeup", "timeup", "main"])

    def counting(self, left: int, **extra: object) -> Controller:
        """当前步骤的计时还剩 left 秒，屏幕收起着。"""
        c = make(status(timer={**TIMER, "remaining_seconds": left}, **extra))
        render(c)
        c.collapsed = True
        return c

    def down(self, left: int, age: float = 30) -> dict:
        """Bridge 连不上 Backend 时的 /status：会话是最后一次读到的，剩余时间照常按到点时间算。"""
        return {**status(timer={**TIMER, "remaining_seconds": left}), "backend_reachable": False, "refresh_age_seconds": age}

    def test_time_up_while_offline(self) -> None:
        # 三种断法：Bridge 连不上 Backend；屏幕连不上 Bridge；断网时 Bridge 重启过，/status 里没有会话了。
        def backend(c: Controller) -> None:
            c.update_status(self.down(4), NOW + 6, None)

        def bridge(c: Controller) -> None:
            c.update_status(c.status, NOW, NOW + 1)

        def restarted(c: Controller) -> None:
            c.update_status({**STATUS, "session": None, "backend_reachable": False, "refresh_age_seconds": None}, NOW + 6, None)

        for heading, cut in (("网络断了", backend), ("屏幕连不上 NomaCook", bridge), ("网络断了", restarted)):
            with self.subTest(cut.__name__):
                c = self.counting(10)
                cut(c)
                self.assertEqual(render(c, NOW + 9.9)[0], "offline")  # 没到点：只是断网页
                screen, canvas, buttons = render(c, NOW + 10)
                self.assertEqual(screen, "timeup")
                text = canvas.all_text().replace("\n", "")
                for words in ("时间到", heading, "还没同步", "第 2 / 5 步", "手机上继续"):
                    self.assertIn(words, text)
                self.assertEqual([card(canvas), card(render(c, NOW + 10.5)[1])], [TIMEUP, WHITE])  # 同样会闪
                self.assertEqual([b.name for b in buttons], ["close", "exit"])
                for x in range(0, WIDTH, 40):
                    self.assertIsNone(c.tap(x, BUTTON_Y + 40, NOW + 10))  # 没有能提交的按钮
                self.assertEqual(render(c, NOW + 24)[0], "timeup")
                # 误触退出仍要再点一次，提示看得到。
                self.assertIsNone(c.tap(580, 40, NOW + 24))
                self.assertIn("再点一次", render(c, NOW + 24)[1].all_text())

    def test_time_up_blocks_submit_from_first_failure(self) -> None:
        # 到点时已经收到失败信号：不等断网页的 3 秒、5 秒，马上写明没同步、不给提交按钮。
        def backend(c: Controller, left: int) -> None:
            c.update_status(self.down(left, age=2), NOW + 9, None)

        def bridge(c: Controller, left: int) -> None:
            c.update_status(c.status, NOW, NOW + 9)

        for heading, fail in (("网络断了", backend), ("屏幕连不上 NomaCook", bridge)):
            with self.subTest(fail.__name__):
                c = self.counting(10)
                fail(c, 1)
                c.collapsed = False
                screen, _, before = render(c, NOW + 9.5)
                self.assertEqual((screen, [b.name for b in before]), ("timer", ["fold", "exit", "pause", "confirm"]))  # 没到点：照旧防抖
                spots = [(b.x + b.w // 2, b.y + b.h // 2) for b in before if b.name in {"pause", "confirm"}]
                # 到点了、还没重画：屏上仍是计时屏的按钮，点了也不提交。
                self.assertEqual([c.tap(x, y, NOW + 10) for x, y in spots], [None, None])
                screen, canvas, buttons = render(c, NOW + 10)
                self.assertEqual((screen, [b.name for b in buttons]), ("timeup", ["close", "exit"]))
                self.assertIn(heading, canvas.all_text())
                self.assertIn("还没同步", canvas.all_text())
                self.assertEqual([c.tap(x, y, NOW + 10) for x, y in spots], [None, None])
                self.assertFalse(c.pending)
                # 刷新成功：按最新状态恢复。
                c.update_status(status(timer={**TIMER, "elapsed": True}), NOW + 11, None)
                screen, canvas, buttons = render(c, NOW + 11)
                self.assertEqual((screen, [b.name for b in buttons]), ("timeup", ["close", "exit", "pause", "confirm"]))
                self.assertNotIn("还没同步", canvas.all_text())
                self.assertEqual(c.tap(*spots[1], NOW + 11)[:2], ("touch", "confirm"))

    def test_first_failure_while_time_up_is_on_screen(self) -> None:
        # 普通「时间到」已经在屏上，这时才收到失败：重画之前点原来的按钮也不提交。
        c = make(status(timer={**TIMER, "elapsed": True}))
        spots = [(b.x + b.w // 2, b.y + b.h // 2) for b in render(c)[2] if b.name not in {"close", "exit"}]
        self.assertEqual(len(spots), 2)
        c.update_status(self.down(0, age=2), NOW + 1, None)
        self.assertEqual([c.tap(x, y, NOW + 1) for x, y in spots], [None, None])
        self.assertEqual([b.name for b in render(c, NOW + 1)[2]], ["close", "exit"])

    def test_grace_period_without_time_up_is_unchanged(self) -> None:
        # 没到点时一次失败不闪断网页，按钮照常。
        for timer in (None, {**TIMER, "remaining_seconds": 60}):
            for value, failed in ((self.down(60, age=4.9), None), (status(), NOW - 2.9)):
                with self.subTest(timer=timer, failed=failed):
                    c = make({**value, "session": status(timer=timer)["session"]})
                    c.update_status(c.status, NOW, failed)
                    screen, _, buttons = render(c)
                    self.assertEqual(screen, "timer" if timer else "main")
                    (button,) = [b for b in buttons if b.name == "confirm"]
                    self.assertEqual(c.tap(button.x + 10, button.y + 10, NOW)[:2], ("touch", "confirm"))

    def test_restarted_bridge_before_first_read_keeps_time_up(self) -> None:
        # Bridge 刚重启、第一次拉取还没完成：没有会话不等于会话结束，到点照样提醒。
        c = self.counting(10)
        blank = {**STATUS, "active": False, "session": None, "backend_reachable": None, "refresh_age_seconds": None}
        c.update_status(blank, NOW + 9, None)
        screen, canvas, buttons = render(c, NOW + 10)
        self.assertEqual((screen, [b.name for b in buttons]), ("timeup", ["close", "exit"]))
        self.assertIn("还没同步", canvas.all_text())
        self.assertNotIn("网络断了", canvas.all_text())
        # 第一次就读到会话已经没有了：不再提醒。
        c.update_status({**blank, "backend_reachable": True, "refresh_age_seconds": 0.1}, NOW + 11, None)
        self.assertEqual(render(c, NOW + 11)[0], "idle")

    def test_session_known_to_be_over_clears_old_timer(self) -> None:
        # 页面失联期间 Bridge 读到会话结束，下一次刷新又失败：Bridge 成功读过、没有会话，就是结束了。
        ended = {"state": "stopped", "stage_count": 5, "ended_at": "2026-01-01T00:00:00Z"}
        for record in (ended, None):  # None：Bridge 重启过，没有结束记录
            with self.subTest(ended=record is not None):
                c = self.counting(10)
                c.update_status(c.status, NOW, NOW + 1)
                self.assertEqual(render(c, NOW + 10)[0], "timeup")
                gone = {**STATUS, "active": False, "session": None, "ended": record, "backend_reachable": False}
                c.update_status({**gone, "refresh_age_seconds": 2}, NOW + 12, None)
                self.assertEqual(render(c, NOW + 12)[0], "done" if record else "idle")
                c.update_status({**gone, "refresh_age_seconds": 30}, NOW + 40, None)
                self.assertEqual(render(c, NOW + 40)[0], "offline")
                self.assertEqual(c.tap(580, 40, NOW + 40), ("exit",))  # 不在做菜了：点一次就退出

    def test_offline_time_up_follows_newest_snapshot_after_recovery(self) -> None:
        same = {**TIMER, "remaining_seconds": 0}
        cases = {
            "取消": (status(timer=None), "main"),
            "延长": (status(timer={**TIMER, "remaining_seconds": 60}), "timer"),
            "换步": (status(step={**STEP, "index": 3, "title": "炒番茄"}, timer={**same, "for_current_step": False}), "main"),
            "会话没了": ({**STATUS, "active": False, "session": None}, "idle"),
            "还是到点": (status(timer={**same, "elapsed": True}), "timeup"),
        }
        for name, (value, expected) in cases.items():
            with self.subTest(name):
                c = self.counting(10)
                c.update_status(self.down(0), NOW + 11, None)
                self.assertEqual(render(c, NOW + 11)[0], "timeup")
                c.update_status(value, NOW + 21, None)
                screen, canvas, buttons = render(c, NOW + 21)
                self.assertEqual(screen, expected)
                self.assertNotIn("还没同步", canvas.all_text())
                if expected == "timeup":
                    self.assertEqual([b.name for b in buttons], ["close", "exit", "pause", "confirm"])
                    self.assertEqual({card(render(c, NOW + 21 + i / 2)[1]) for i in range(4)}, {TIMEUP})  # 已经提醒过，不再闪
                # 之后再断网：旧提醒不会回来。
                gone = {**value, "backend_reachable": False, "refresh_age_seconds": 30}
                c.update_status(gone, NOW + 23, None)
                self.assertEqual(render(c, NOW + 23)[0], "timeup" if expected == "timeup" else "offline")

    def test_offline_without_due_timer_is_unchanged(self) -> None:
        due = {**TIMER, "remaining_seconds": 0}
        values = {
            "别的步骤的计时": status(timer={**due, "for_current_step": False}),
            "没有计时": status(timer=None),
            "已结束": status(state="stopped", buttons=[], timer=due),
            "还没开始": status(state="not_started", buttons=[], timer=due),
        }
        for name, value in values.items():
            with self.subTest(name):
                c = make({**value, "backend_reachable": False, "refresh_age_seconds": 30})
                self.assertEqual(render(c, NOW + 5)[0], "offline")

    def test_time_up_while_voice_is_reconnecting(self) -> None:
        # 只有语音断了：步骤状态是新的，不说没同步。
        c = self.counting(10)
        c.voice.apply(Event("link", "reconnecting"), NOW + 1)
        screen, canvas, buttons = render(c, NOW + 10)
        self.assertEqual((screen, [b.name for b in buttons]), ("timeup", ["close", "exit"]))
        self.assertIn("语音连接恢复后", canvas.all_text())
        self.assertNotIn("还没同步", canvas.all_text())

    def test_time_up_while_waiting_to_restart_voice(self) -> None:
        c = self.counting(10)
        c.harness_exited(1)
        c.update_status(self.down(4), NOW + 6, None)
        self.assertEqual(render(c, NOW + 9)[0], "notice")
        screen, canvas, buttons = render(c, NOW + 10)
        self.assertEqual(screen, "timeup")
        for words in ("时间到", "语音助手停了", "还没同步", "网络恢复后会自动重启一次"):
            self.assertIn(words, canvas.all_text())
        self.assertEqual([b.name for b in buttons], ["close", "exit", "restart"])
        self.assertEqual(c.tap(320, BUTTON_Y + 40, NOW + 10), ("restart",))
        self.assertFalse(c.auto_restart_due(NOW + 10))
        # 网络恢复：以新快照为准，照常自动重启；重启后开屏，15 秒没到就接着显示。
        c.update_status(status(timer={**TIMER, "elapsed": True}), NOW + 12, None)
        self.assertTrue(c.auto_restart_due(NOW + 12))
        _, canvas, buttons = render(c, NOW + 12)
        self.assertIn("正在自动重启", canvas.all_text())
        self.assertNotIn("还没同步", canvas.all_text())
        self.assertEqual([b.name for b in buttons], ["close", "exit"])
        c.harness_restarted(auto=True)
        c.voice.apply(Event("link", "ready"), NOW + 14)
        screen, canvas, buttons = render(c, NOW + 14)
        self.assertEqual((screen, [b.name for b in buttons]), ("timeup", ["close", "exit", "pause", "confirm"]))
        self.assertEqual([card(canvas), card(render(c, NOW + 14.5)[1])], [TIMEUP, WHITE])

    def test_time_up_keeps_unclean_and_used_up_notices(self) -> None:
        for clean, used, words in ((False, False, "后台还有语音程序没退出"), (True, True, "已经重启过")):
            with self.subTest(words):
                c = self.counting(0)
                c.restart_used = used
                c.harness_exited(1, clean)
                screen, canvas, buttons = render(c, NOW + 1)
                self.assertEqual((screen, [b.name for b in buttons]), ("timeup", ["close", "exit"]))
                self.assertIn(words, canvas.all_text())

    def test_time_up_while_paused_only_resumes(self) -> None:
        c = make(status(state="paused", buttons=["resume"], timer={**TIMER, "remaining_seconds": 0}))
        screen, canvas, buttons = render(c)
        self.assertEqual((screen, [b.name for b in buttons]), ("timeup", ["close", "exit", "resume"]))
        self.assertIn("继续", canvas.all_text())
        self.assertIsNone(c.tap(524, BUTTON_Y + 42, NOW))  # 「下一步」浅色，点了没反应
        self.assertEqual(c.tap(320, BUTTON_Y + 42, NOW)[:2], ("touch", "resume"))

    def test_completed_and_stopped_in_session(self) -> None:
        for state, words in (("completed", "做好了"), ("stopped", "已结束")):
            with self.subTest(state=state):
                c = make()  # 见过它在做
                c.update_status(status(state=state, buttons=[]), NOW, None)
                screen, canvas, _ = render(c)
                self.assertEqual(screen, "done")
                self.assertIn(words, canvas.all_text())

    def test_ended_variants(self) -> None:
        for state, words in (("completed", "5 步都完成了"), ("stopped", "已结束"), ("ended", "已结束")):
            with self.subTest(state=state):
                value = {**STATUS, "active": False, "session": None, "ended": {"state": state, "stage_count": 5}}
                c = make()
                c.update_status(value, NOW, None)
                self.assertIn(words, render(c)[1].all_text())

    def test_backend_unreachable_after_grace(self) -> None:
        blip = {**status(), "backend_reachable": False, "refresh_age_seconds": 2}
        self.assertEqual(render(make(blip))[0], "main")
        screen, canvas, buttons = render(make({**status(), "backend_reachable": False, "refresh_age_seconds": 9}))
        self.assertEqual(screen, "offline")
        self.assertIn("网络断了", canvas.all_text())
        self.assertIn("第 2 / 5 步", canvas.all_text())
        self.assertEqual([b.name for b in buttons], ["exit"])

    def test_bridge_unreachable(self) -> None:
        c = make()
        c.update_status(c.status, NOW - 10, NOW - BRIDGE_GRACE - 0.1)
        screen, canvas, _ = render(c)
        self.assertEqual(screen, "offline")
        self.assertIn("连不上 NomaCook", canvas.all_text())
        c.update_status(c.status, NOW - 10, NOW - 1)
        self.assertEqual(render(c)[0], "main")

    def test_bridge_never_answered(self) -> None:
        c = ready(Controller(NOW - 60))
        self.assertEqual(render(c)[0], "offline")
        c = ready(Controller(NOW - 1))
        self.assertEqual(render(c)[0], "idle")

    def test_voice_reconnecting_after_ready(self) -> None:
        c = make()
        c.voice.apply(Event("link", "reconnecting"), NOW)
        self.assertEqual(render(c)[0], "offline")

    def test_voice_starting_is_not_offline(self) -> None:
        c = Controller(NOW - 60)
        c.update_status(copy.deepcopy(STATUS), NOW, None)
        c.voice.apply(Event("link", "connecting"), NOW)
        self.assertEqual(render(c)[0], "main")

    def test_notice_and_harness_exit(self) -> None:
        screen, canvas, buttons = render(make(notice=("请先退出 O5 Harness", "两个不能同时开。")))
        self.assertEqual(screen, "notice")
        self.assertEqual([b.name for b in buttons], ["exit"])

    def test_harness_exit_auto_then_manual_then_neither(self) -> None:
        # 第一次意外退出：自动重启。再退出：回到提示屏，由用户手动重启一次。再退出：只能退出。
        c = make()
        self.assertFalse(c.auto_restart_due(NOW))
        c.harness_exited(1)
        self.assertTrue(c.auto_restart_due(NOW))
        self.assertIn("正在自动重启", render(c)[1].all_text())
        c.harness_restarted(auto=True)
        c.harness_exited(1)
        self.assertFalse(c.auto_restart_due(NOW))
        _, canvas, buttons = render(c)
        self.assertEqual([b.name for b in buttons], ["exit", "restart"])
        self.assertIn("自动重启过一次", canvas.all_text())
        c.harness_restarted()
        c.harness_exited(1)
        self.assertFalse(c.auto_restart_due(NOW))
        screen, canvas, buttons = render(c)
        self.assertEqual([b.name for b in buttons], ["exit"])
        self.assertIn("已经重启过", canvas.all_text())

    def test_no_auto_restart_when_not_allowed(self) -> None:
        unclean = make()
        unclean.harness_exited(1, False)  # 没确认清理干净
        self.assertFalse(unclean.auto_restart_due(NOW))
        manual = make()
        manual.harness_exited(1)
        manual.harness_restarted()  # 用户已经手动重启过
        manual.harness_exited(1)
        self.assertFalse(manual.auto_restart_due(NOW))
        leaving = make(exit_armed_until=NOW + 2)  # 用户刚点了一次「退出」
        leaving.harness_exited(1)
        self.assertFalse(leaving.auto_restart_due(NOW))
        self.assertTrue(leaving.auto_restart_due(NOW + 2))

    def test_auto_restart_waits_for_network(self) -> None:
        # 断网时重启多半再次失败，白白用掉唯一一次：等 Backend 连得上再重启，这时可以手动。
        c = make({**status(), "backend_reachable": False, "refresh_age_seconds": 30})
        c.harness_exited(1)
        self.assertFalse(c.auto_restart_due(NOW))
        _, canvas, buttons = render(c)
        self.assertEqual([b.name for b in buttons], ["exit", "restart"])
        self.assertIn("网络恢复", canvas.all_text())
        c.update_status(status(), NOW + 40, None)
        self.assertTrue(c.auto_restart_due(NOW + 40))

    def test_idle_chips(self) -> None:
        idle = {**STATUS, "active": False, "session": None, "backend_reachable": False, "refresh_age_seconds": 1}
        text = render(make(idle))[1].all_text()
        for word in ("联网中", "已扫码绑定", "开始后能对话"):
            self.assertIn(word, text)


class LineTest(unittest.TestCase):
    def test_status_gives_way_to_subtitle(self) -> None:
        # 平时是「在听」；CAM 说了话换成那句，最多三行，长句截断；说完过一阵换回来。
        c = make()
        self.assertIn("在听 · 说“好了”进入下一步", render(c)[1].all_text())
        c.voice.apply(Event("speech", LONG * 2), NOW)
        c.voice.apply(Event("interrupt"), NOW + 1)  # 打断不清字幕
        _, canvas, _ = render(c, NOW + 1)
        rows = [t for t in canvas.texts if t["size"] == 28]
        self.assertEqual(len(rows), 3)
        self.assertTrue(rows[0]["s"].startswith("好的，番茄"))
        self.assertTrue(rows[2]["s"].endswith("…"))
        self.assertNotIn(rows[1]["s"][0], "，。、；：！？")
        self.assertNotIn("在听", canvas.all_text())
        self.assertEqual(extent(canvas.frosts), (24, 244, 592, 128))
        text = render(c, NOW + SUBTITLE_HOLD + 1)[1].all_text()
        self.assertNotIn("好的，番茄", text)
        self.assertIn("在听", text)
        # 行数少时下沿不动，上沿往下收。
        c.voice.apply(Event("speech", "火关小一点。"), NOW + 30)
        self.assertEqual(extent(render(c, NOW + 30)[1].frosts), (24, 324, 592, 48))

    def test_voice_status_words(self) -> None:
        def words(c: Controller, now: float = NOW) -> str:
            line = c.page(now).status
            return line.text if line else ""

        c = make()
        c.voice.apply(Event("tool_start", "get_cooking_context"), NOW)
        self.assertEqual(words(c), "正在读取步骤…")
        c.voice.apply(Event("tool_start", "submit_step_intent"), NOW)
        self.assertEqual(words(c), "正在提交…")
        self.assertIn("在听", words(c, NOW + 21))  # 没等到结束也不一直挂着
        c.voice.apply(Event("tool_start", "submit_step_intent"), NOW + 30)
        c.voice.apply(Event("tool_done"), NOW + 31)
        self.assertIn("在听", words(c, NOW + 31))
        # 等计时到点的工具会一直挂着，不是在提交；它结束也不影响别的工具。
        c.voice.apply(Event("tool_start", "wait_for_timer"), NOW + 32)
        self.assertIn("在听", words(c, NOW + 32))
        c.voice.apply(Event("tool_start", "submit_step_intent"), NOW + 33)
        c.voice.apply(Event("tool_done", "wait_for_timer"), NOW + 34)
        self.assertEqual(words(c, NOW + 34), "正在提交…")
        c.voice.apply(Event("tool_done"), NOW + 35)
        c.voice.apply(Event("speech_start"), NOW + 40)
        starting = Controller(NOW - 60)
        starting.update_status(copy.deepcopy(STATUS), NOW, None)
        self.assertEqual(words(starting), "语音启动中…")
        self.assertEqual(words(make(status(state="paused", buttons=["resume"]))), "已暂停 · 说“继续”或点继续")
        self.assertEqual(words(make(status(step={**STEP, "awaiting_confirmation": False}))), "在听")

    def test_old_step_subtitle_yields_to_new_step(self) -> None:
        c = make()
        c.voice.apply(Event("speech", "把鸡蛋盛出备用。"), NOW)
        c.voice.apply(Event("interrupt"), NOW + 1)
        third = {**STEP, "index": 3, "title": "炒番茄", "instructions": ["把番茄炒软出汁。"]}
        c.update_status(status(step=third), NOW + 5, None)
        text = render(c, NOW + 8)[1].all_text()
        self.assertIn("炒番茄", text)
        self.assertNotIn("把鸡蛋盛出备用。", text)
        # 新步骤里说的话照常显示。
        c.voice.apply(Event("speech", "番茄切块下锅。"), NOW + 9)
        self.assertIn("番茄切块下锅。", render(c, NOW + 9)[1].all_text())

    def test_subtitle_right_before_step_change_is_kept(self) -> None:
        # 确认步骤的那句口播可能比屏幕读到新步骤早一点到：2 秒内的不算上一步。
        c = make()
        c.voice.apply(Event("speech", "好的，进入下一步。"), NOW)
        third = {**STEP, "index": 3, "title": "炒番茄", "instructions": ["把番茄炒软出汁。"]}
        c.update_status(status(step=third), NOW + 1, None)
        self.assertIn("好的，进入下一步。", render(c, NOW + 1)[1].all_text())

    def test_subtitle_just_before_step_change_does_not_linger(self) -> None:
        # 第 10 轮建议 2：换步前 2 秒内的旧话。已经被打断的，换步就让开；没打断的，说完 3 秒后让开。
        third = status(step={**STEP, "index": 3, "title": "炒番茄"})
        c = make()
        c.voice.apply(Event("speech", "把鸡蛋盛出备用。"), NOW)
        c.voice.apply(Event("interrupt"), NOW + 0.5)
        c.update_status(third, NOW + 1, None)
        self.assertNotIn("把鸡蛋盛出备用。", render(c, NOW + 1)[1].all_text())
        c = make()
        c.voice.apply(Event("speech", "好的，进入下一步。"), NOW)
        c.update_status(third, NOW + 1, None)
        done = c.voice.speaking_until
        self.assertGreater(done, NOW + 1)
        self.assertIn("好的，进入下一步。", render(c, done + 2.9)[1].all_text())
        self.assertNotIn("好的，进入下一步。", render(c, done + 3)[1].all_text())
        # 上一步的话被打断，紧接着说了确认的那句：换步后照常显示确认的那句。
        c = make()
        c.voice.apply(Event("speech", "把鸡蛋盛出备用。"), NOW - 3)
        c.voice.apply(Event("interrupt"), NOW - 1)
        c.voice.apply(Event("speech", "好的，进入下一步。"), NOW)
        c.update_status(third, NOW + 1, None)
        self.assertIn("好的，进入下一步。", render(c, NOW + 1)[1].all_text())
        # 新步骤里说的话不受影响，照常保留。
        c.voice.apply(Event("speech", "番茄切块下锅。"), NOW + 9)
        self.assertIn("番茄切块下锅。", render(c, NOW + 20)[1].all_text())

    def test_first_status_is_not_a_step_change(self) -> None:
        # Bridge 晚几秒才第一次回状态：之前 CAM 说的话照常显示。
        c = ready(Controller(NOW - 60))
        c.voice.apply(Event("speech", "我们开始做番茄炒蛋。"), NOW)
        c.update_status(copy.deepcopy(STATUS), NOW + 5, None)
        self.assertIn("我们开始做番茄炒蛋。", render(c, NOW + 5)[1].all_text())

    def test_same_step_keeps_subtitle_after_interrupt(self) -> None:
        c = make()
        c.voice.apply(Event("speech", "把鸡蛋盛出备用。"), NOW)
        c.voice.apply(Event("interrupt"), NOW + 1)
        c.update_status(status(view_ref="view-2"), NOW + 5, None)  # 同一步刷新
        self.assertIn("把鸡蛋盛出备用。", render(c, NOW + 8)[1].all_text())

    def test_subtitle_shown_except_while_timing(self) -> None:
        idle = {**STATUS, "active": False, "session": None}
        values = (
            status(),
            status(timer=TIMER),
            status(timer={**TIMER, "elapsed": True}),
            status(state="not_started", buttons=[]),
            idle,
            {**idle, "ended": {"state": "completed", "stage_count": 5}},
        )
        for value in values:
            c = make(value)
            screen, canvas, _ = render(c)
            c.voice.apply(Event("speech", "我在说话"), NOW)
            with self.subTest(screen=screen):
                text = render(c)[1].all_text()
                if screen in {"timer", "timeup"}:  # 计时和时间到：字幕、在听、在说都不出
                    self.assertEqual(text, canvas.all_text())
                    self.assertNotIn("在听", text)
                    self.assertNotIn("在说", text)
                else:
                    self.assertIn("我在说话", text)


class TapTest(unittest.TestCase):
    def tap(self, c: Controller, name: str, now: float = NOW) -> tuple | None:
        _, _, buttons = render(c, now)
        (button,) = [b for b in buttons if b.name == name]
        return c.tap(button.x + button.w // 2, button.y + button.h // 2, now)

    def test_confirm_sends_shown_view(self) -> None:
        c = make()
        self.assertEqual(self.tap(c, "confirm"), ("touch", "confirm", "view-1", 1))
        self.assertEqual(c.pending, "confirm")
        _, canvas, _ = render(c)
        self.assertIn("提交中…", canvas.all_text())
        colors = [{r[4] for r in canvas.rects if x <= r[0] < x + 60 and r[1] >= BUTTON_Y and r[4] != WHITE} for x in (24, 228, 432)]
        self.assertEqual(colors, [{CORAL_LIGHT}, {CORAL_LIGHT}, {CORAL_DARK}])  # 等结果：深一档，另外两个不能点

    def test_previous_is_only_sent_by_a_tap(self) -> None:
        c = make(status(buttons=["previous", "pause", "confirm"], timer={**TIMER, "elapsed": True}))
        for screen, session in (("timeup", {}), ("main", {"timer": None})):
            c.update_status(status(**{"buttons": ["previous", "pause", "confirm"], "timer": {**TIMER, "elapsed": True}, **session}), NOW, None)
            with self.subTest(screen):
                self.assertEqual(render(c)[0], screen)
                self.assertEqual(c.pending, "")  # 到点、换步都不自己提交
        self.assertIn("上一步", render(c)[1].all_text())
        self.assertEqual(self.tap(c, "previous")[:3], ("touch", "previous", "view-1"))
        c = make()  # 第一步：Bridge 不给这个按钮，照画、浅一档，点了没有反应
        _, canvas, buttons = render(c)
        self.assertIn("上一步", canvas.all_text())
        self.assertNotIn("previous", [b.name for b in buttons])
        self.assertIsNone(c.tap(116, BUTTON_Y + 42, NOW))
        self.assertEqual(c.pending, "")

    def test_tap_uses_state_that_was_drawn(self) -> None:
        """刷新到了新状态但屏幕还没重画：提交的仍是用户看到的那一屏。"""
        c = make()
        _, _, buttons = render(c)
        c.update_status(status(view_ref="view-2"), NOW, None)
        (button,) = [b for b in buttons if b.name == "confirm"]
        self.assertEqual(c.tap(button.x + 5, button.y + 5, NOW), ("touch", "confirm", "view-1", 1))

    def test_second_tap_while_pending_is_ignored(self) -> None:
        c = make()
        self.tap(c, "confirm")
        self.assertEqual([c.tap(x, BUTTON_Y + 42, NOW) for x in (320, 524)], [None, None])  # 还没重画
        self.assertEqual([b.name for b in render(c)[2]], ["fold", "exit"])
        self.assertEqual([c.tap(x, BUTTON_Y + 42, NOW) for x in (320, 524)], [None, None])

    def test_result_toast(self) -> None:
        c = make()
        op = self.tap(c, "pause")[3]
        c.touch_result(op, {"ok": True, "accepted": True, "message": "已暂停做菜。"}, NOW)
        self.assertEqual(c.pending, "")
        self.assertIn("已暂停做菜。", render(c)[1].all_text())
        op = self.tap(c, "confirm")[3]
        failure = "这次确认步骤没有提交，做菜状态已经变了。"
        c.touch_result(op, {"ok": False, "error_code": "REVISION_CONFLICT", "message": failure}, NOW)
        self.assertIn(failure, render(c, NOW + 1)[1].all_text().replace("\n", ""))
        self.assertNotIn(failure, render(c, NOW + 30)[1].all_text())

    def test_stale_result_is_ignored(self) -> None:
        c = make()
        c.touch_result(1, {"ok": True, "accepted": True, "message": "已确认"}, NOW)
        self.assertNotIn("已确认", render(c)[1].all_text())

    def test_pending_expires(self) -> None:
        c = make()
        self.tap(c, "confirm")
        render(c, NOW + 30)
        self.assertEqual(c.pending, "")

    def test_buttons_follow_bridge(self) -> None:
        c = make(status(buttons=["pause"]))
        _, _, buttons = render(c)
        self.assertEqual([b.name for b in buttons], ["fold", "exit", "pause"])
        self.assertIsNone(c.tap(524, 400, NOW))

    def test_exit_needs_second_tap_while_cooking(self) -> None:
        c = make()
        self.assertIsNone(self.tap(c, "exit"))
        self.assertIn("再点一次", render(c)[1].all_text())
        self.assertEqual(self.tap(c, "exit", NOW + 1), ("exit",))
        self.assertTrue(c.stop)

    def test_exit_confirmation_expires(self) -> None:
        c = make()
        self.tap(c, "exit")
        self.assertIsNone(self.tap(c, "exit", NOW + 5))

    def test_exit_immediately_when_not_cooking(self) -> None:
        c = make({**STATUS, "active": False, "session": None})
        self.assertEqual(self.tap(c, "exit"), ("exit",))

    def stale_and_new(self, old_first: bool) -> Controller:
        """第一笔确认等结果时语音停了又重启，回到新一步后再点确认。"""
        c = make()
        first = self.tap(c, "confirm")[3]
        c.harness_exited(1)
        c.harness_restarted()
        c.update_status(status(view_ref="view-2"), NOW, None)
        second = self.tap(c, "confirm")[3]
        self.assertNotEqual(first, second)
        old = (first, {"ok": True, "accepted": True, "message": "已确认当前步骤。"})
        new = (second, {"ok": False, "error_code": "REVISION_CONFLICT", "message": "这次确认步骤没有提交，做菜状态已经变了。"})
        for op, result in (old, new) if old_first else (new, old):
            c.touch_result(op, result, NOW)
        return c

    def test_old_result_after_restart_does_not_settle_new_tap(self) -> None:
        c = self.stale_and_new(old_first=True)
        self.assertEqual(c.toast[:2], ("这次确认步骤没有提交，做菜状态已经变了。", False))
        self.assertEqual(c.pending, "")

    def test_old_result_arriving_last_is_dropped(self) -> None:
        c = self.stale_and_new(old_first=False)
        self.assertEqual(c.toast[:2], ("这次确认步骤没有提交，做菜状态已经变了。", False))

    def test_old_result_alone_does_not_end_waiting(self) -> None:
        c = make()
        first = self.tap(c, "confirm")[3]
        c.harness_exited(1)
        c.harness_restarted()
        self.tap(c, "confirm")
        c.touch_result(first, {"ok": True, "accepted": True, "message": "已确认当前步骤。"}, NOW)
        self.assertEqual(c.pending, "confirm")
        self.assertIsNone(c.toast)

    def test_result_after_timeout_is_dropped(self) -> None:
        c = make()
        first = self.tap(c, "confirm")[3]
        c.page(NOW + 20)  # 等太久，按钮恢复可点
        self.assertEqual(c.pending, "")
        self.assertEqual(c.toast[:2], ("没有等到结果，不确定有没有生效，请看手机上的步骤。", False))
        c.touch_result(first, {"ok": True, "accepted": True, "message": "已确认当前步骤。"}, NOW + 21)
        self.assertEqual(c.toast[:2], ("没有等到结果，不确定有没有生效，请看手机上的步骤。", False))

    def test_restart_once(self) -> None:
        c = make()
        c.auto_restart_used = True
        c.harness_exited(1)
        self.assertEqual(self.tap(c, "restart"), ("restart",))
        c.harness_restarted()
        c.harness_exited(1)
        self.assertNotIn("restart", [b.name for b in render(c)[2]])
        c.buttons.append(type(c.buttons[0])("restart", 0, 0, 10, 10))
        self.assertIsNone(c.tap(5, 5, NOW))

    def test_tap_outside_buttons(self) -> None:
        c = make()
        render(c)
        self.assertIsNone(c.tap(320, 150, NOW))


class ViewfinderTest(unittest.TestCase):
    """只有两种状态：收起是一台摄像机，展开照负责人的定稿。只听用户的，不自动切换。"""

    @staticmethod
    def tap_button(c: Controller, name: str, now: float = NOW):  # noqa: ANN205
        (button,) = [b for b in c.buttons if b.name == name]
        return c.tap(button.x + button.w // 2, button.y + button.h // 2, now)

    def names(self, c: Controller, now: float = NOW) -> list[str]:
        return [b.name for b in render(c, now)[2]]

    def expanded(self, **session: object) -> Controller:
        return make(status(**{"buttons": ["previous", "pause", "confirm"], "dish_name": "番茄炒蛋", **session}))

    def test_cooking_page_follows_the_final_look(self) -> None:
        # 坐标照负责人的定稿（v3-1-expanded.png）。
        _, canvas, buttons = render(self.expanded())
        self.assertEqual([(b.name, b.x, b.y, b.w, b.h) for b in buttons], [
            ("fold", 436, 18, 100, 44), ("exit", 548, 18, 68, 44),
            ("previous", 24, 384, 184, 84), ("pause", 228, 384, 184, 84), ("confirm", 432, 384, 184, 84),
        ])
        self.assertEqual(canvas.fills, [])
        self.assertFalse([r for r in canvas.rects if r[4] == INK])  # 顶栏没有背景
        edged = [t["s"] for t in canvas.texts if t.get("edge") == INK and t["color"] == WHITE]
        self.assertEqual(edged, ["第 2 / 5 步 · 番茄炒蛋", "炒鸡蛋并盛出"])
        self.assertEqual(extent(canvas.frosts)[:2] + extent(canvas.frosts)[3:], (24, 330, 40))  # 「在听」小签

    def test_buttons_are_all_the_same_solid_coral(self) -> None:
        for name, session, light in (
            ("都能点", {}, set()),
            ("第一步", {"buttons": ["pause", "confirm"]}, {"上一步"}),
            ("暂停", {"state": "paused", "buttons": ["resume"]}, {"上一步", "下一步"}),
        ):
            for timer in (None, TIMER, {**TIMER, "elapsed": True}):
                with self.subTest(name, timer=timer):
                    c = self.expanded(timer=timer, **session)
                    screen, canvas, buttons = render(c)
                    middle = "继续" if name == "暂停" else "暂停"
                    for x, label in ((24, "上一步"), (228, middle), (432, "下一步")):
                        rects = [r for r in canvas.rects if x <= r[0] < x + 184 and r[1] >= BUTTON_Y and r[4] != WHITE]
                        self.assertEqual(extent(rects), (x, 384, 184, 84))
                        self.assertEqual({r[4] for r in rects}, {CORAL_LIGHT if label in light else CORAL})
                        (text,) = [t for t in canvas.texts if t["s"] == label]
                        self.assertEqual((text["color"], text["size"]), (WHITE, 30))
                        self.assertEqual(c.tap(x + 92, 426, NOW) is None, label in light)
                        c.pending = ""
                    top = {"timeup": {548}}.get(screen, {436, 548})
                    self.assertEqual({b.x for b in buttons if b.y == 18}, top)

    def test_timing_pages_follow_the_final_look(self) -> None:
        # 计时卡和「时间到」大卡都在屏幕正中；顶部和做菜屏一样。
        top = [t for t in render(self.expanded())[1].texts if t["y"] < 90]
        c = self.expanded(timer=TIMER)
        _, canvas, _ = render(c)
        self.assertEqual(canvas.panes, ((160, 165, 320, 150, 28),))
        self.assertEqual([t for t in canvas.texts if t["y"] < 90], top)
        self.assertEqual([(t["s"], t["size"]) for t in canvas.texts if 165 <= t["y"] < 330], [("计时中", 24), ("02:30", 88)])
        _, canvas, buttons = render(self.expanded(timer={**TIMER, "elapsed": True}))
        self.assertEqual(extent([r for r in canvas.rects if r[4] == TIMEUP]), (104, 165, 432, 150))
        self.assertEqual([t for t in canvas.texts if t["y"] < 90 and t["s"] != "退出"], [t for t in top if t["s"] not in {"收起", "退出"}])
        self.assertEqual(canvas.panes, ())  # 没有提示文字
        self.assertNotIn("fold", [b.name for b in buttons])

    def test_long_countdown_stays_on_its_card(self) -> None:
        for seconds in (5999, 6000, 36000, 359999):
            _, canvas, _ = render(self.expanded(timer={**TIMER, "remaining_seconds": seconds}))
            (text,) = [t for t in canvas.texts if t["s"] == clock_text(seconds)]
            with self.subTest(text["s"]):
                self.assertTrue(172 <= text["x"] and text["x"] + text["w"] <= 468, text)

    def test_timing_pages_still_say_what_must_be_known(self) -> None:
        # 点按失败、「再点一次退出」：卡和按钮之间的提示行；长的换小字排两行，不截断。
        failed = "这次确认步骤没有提交，做菜状态已经变了。我已重新读取，现在是第3步。"
        for timer in (TIMER, {**TIMER, "elapsed": True}):
            for words in ("再点一次“退出”就关闭 NomaCook", failed):
                with self.subTest(words, timer=timer):
                    c = self.expanded(timer=timer)
                    c.toast = (words, False, NOW + 5)
                    _, canvas, _ = render(c)
                    self.assertEqual(canvas.panes[-1], (24, 322, 592, 50, 16))
                    rows = [t for t in canvas.texts if 315 <= t["y"] < 372]
                    self.assertEqual("".join(t["s"] for t in rows), words)

    def test_reason_stays_when_a_tap_result_comes_in(self) -> None:
        # Codex 第 4 轮建议 1：断网、没同步的原因一直在，触摸结果另起一行。
        due = {**TIMER, "elapsed": True}
        gone = {"backend_reachable": False, "refresh_age_seconds": 30}
        restart = make({**status(timer=due), **gone})
        restart.harness_exited(1)
        cases = {
            "断网": (make({**status(), **gone}), ["网络断了"]),
            "时间到又断网": (make({**status(timer=due), **gone}), ["网络断了", "还没同步", "时间到"]),
        }
        for name, (c, reasons) in cases.items():
            c.toast = ("再点一次“退出”就关闭 NomaCook", False, NOW + 5)
            with self.subTest(name):
                text = render(c)[1].all_text()
                for words in [*reasons, "再点一次“退出”"]:
                    self.assertIn(words, text)
        _, canvas, buttons = render(restart)  # 有「重新启动语音」按钮：原因只占提示行，不压按钮
        self.assertIn("语音助手停了 · 步骤状态还没同步", canvas.all_text())
        self.assertEqual(canvas.panes, ((24, 322, 592, 50, 16),))
        self.assertEqual([(b.name, b.y) for b in buttons], [("close", 165), ("exit", 18), ("restart", 384)])

    def test_progress_segments(self) -> None:
        def bars(index: int, count: int) -> list[tuple]:
            _, canvas, _ = render(make(status(step={**STEP, "index": index, "count": count})))
            rects = [r for r in canvas.rects if 90 <= r[1] < 110]
            full = sorted(r for r in rects if r[1] == 98)  # 每段正中几行画满全宽
            self.assertEqual(extent(rects)[1::2], (96, 8))
            return [(x, w, color == CORAL) for x, _, w, _, color in full]

        self.assertEqual([on for *_, on in bars(2, 5)], [True, True, False, False, False])
        found = bars(2, 5)
        self.assertEqual((found[0][0], found[-1][0] + found[-1][1]), (24, 616))
        self.assertEqual({b[0] - a[0] - a[1] for a, b in zip(found, found[1:])}, {6})
        # Codex 第 4 轮建议 3：超过 12 步按比例向下取整，没做完就不全亮。
        for index, count, lit in ((12, 12, 12), (13, 15, 10), (14, 15, 11), (15, 15, 12), (1, 15, 0), (59, 60, 11)):
            with self.subTest(index=index, count=count):
                states = [on for *_, on in bars(index, count)]
                self.assertEqual((len(states), sum(states)), (12, lit))

    def test_collapsed_is_just_the_camera(self) -> None:
        c = make(status(timer=TIMER))
        c.voice.apply(Event("speech", "鸡蛋盛出来了。"), NOW)
        render(c)
        self.assertIsNone(self.tap_button(c, "fold"))  # 收起不提交任何东西
        _, canvas, buttons = render(c)
        self.assertEqual([t["s"] for t in canvas.texts], ["展开"])
        self.assertEqual(self.corner_marks(canvas), [])
        (fold,) = buttons
        self.assertEqual((fold.x, fold.y, fold.w, fold.h), (516, 18, 100, 44))
        self.assertEqual(canvas.frosts, [])
        for x, y, w, h, _ in canvas.rects:
            self.assertTrue(fold.x <= x and x + w <= fold.x + fold.w and fold.y <= y and y + h <= fold.y + fold.h)
        self.assertIsNone(c.tap(400, 420, NOW))  # 原来按钮的位置点了没反应
        self.tap_button(c, "fold")
        self.assertEqual(self.names(c), ["fold", "exit", "pause", "confirm"])

    def test_stays_collapsed_until_user_expands(self) -> None:
        c = make(status(state="not_started", buttons=[]), collapsed=True)
        self.assertEqual(self.names(c), ["fold"])
        c.update_status(status(), NOW, None)  # 开始做菜
        self.assertEqual(self.names(c), ["fold"])
        c.update_status(status(timer=TIMER), NOW, None)  # 开始计时
        self.assertEqual(self.names(c), ["fold"])
        c.update_status(status(step={**STEP, "index": 3}), NOW, None)  # 换步
        self.assertEqual(self.names(c), ["fold"])
        # 点了「下一步」马上收起，结果回来也不弹出。
        c.collapsed = False
        render(c)
        self.tap_button(c, "confirm")
        self.tap_button(c, "fold")
        c.touch_result(1, {"ok": False, "accepted": False, "message": "这一步还没确认"}, NOW + 1)
        self.assertEqual(self.names(c, NOW + 1), ["fold"])

    def test_attention_screens_ignore_collapse(self) -> None:
        idle = {**STATUS, "active": False, "session": None}
        values = {
            "timeup": status(timer={**TIMER, "elapsed": True}),
            "offline": {**STATUS, "backend_reachable": False, "refresh_age_seconds": 30},
            "idle": idle,
            "done": {**idle, "ended": {"state": "completed", "stage_count": 5}},
        }
        for expected, value in values.items():
            c = make(collapsed=True)
            c.update_status(value, NOW, None)
            with self.subTest(screen=expected):
                screen, _, buttons = render(c)
                self.assertEqual(screen, expected)
                self.assertIn("exit", [b.name for b in buttons])
                self.assertNotIn("fold", [b.name for b in buttons])
        c = make(collapsed=True)
        c.harness_exited(1)
        self.assertEqual(render(c)[0], "notice")
        # 回到做菜：仍是用户收起的样子。
        c.harness_restarted()
        c.voice.apply(Event("link", "ready"), NOW)
        self.assertEqual(self.names(c), ["fold"])

    def test_no_picture_is_said_plainly(self) -> None:
        for value in (status(), status(timer=TIMER), status(state="not_started", buttons=[])):
            for collapsed in (False, True):
                with self.subTest(state=value["session"]["state"], collapsed=collapsed):
                    c = make(value, collapsed=collapsed, picture=False)
                    _, canvas, buttons = render(c)
                    self.assertIn("没有摄像头画面", canvas.all_text())
                    self.assertEqual(self.corner_marks(canvas), [])  # 没有画面时角标会误导
                    self.assertIn("fold", [b.name for b in buttons])
                    c.picture = True
                    self.assertNotIn("没有摄像头画面", render(c)[1].all_text())

    @staticmethod
    def corner_marks(canvas: RecordingCanvas) -> list[tuple[int, int, int, int]]:
        """贴着屏幕四角的角标：盖住四个角上那个像素的白条，每个角一横一竖。"""
        corners = [(0, 0), (WIDTH - 1, 0), (0, HEIGHT - 1), (WIDTH - 1, HEIGHT - 1)]
        return [
            (x, y, w, h)
            for x, y, w, h, color in canvas.rects
            if color[:3] == (255, 255, 255) and any(x <= cx < x + w and y <= cy < y + h for cx, cy in corners)
        ]

    def placement(self, **extra: object) -> Controller:
        return make(status(state="not_started", buttons=[]), **extra)

    def test_placement_is_a_viewfinder(self) -> None:
        c = self.placement()
        speaking = self.placement()
        speaking.voice.apply(Event("speech", "把锅放到画面中间，两边的操作台也要露出来，" * 3), NOW)
        for name, page in {"静止": c, "在说": speaking}.items():
            with self.subTest(name):
                screen, canvas, buttons = render(page)
                self.assertEqual(screen, "placement")
                self.assertEqual(canvas.fills, [])
                marks = self.corner_marks(canvas)
                self.assertEqual(len(marks), 8)  # 四个角各一横一竖，外沿就是屏幕边缘
                self.assertTrue(all(max(w, h) >= 40 for _, _, w, h in marks))
                # 没有虚线框、整条的顶栏和底栏：除了角标，底板都不碰左右两边。
                last = max(i for i, rect in enumerate(canvas.rects) if rect[:4] in marks)
                self.assertFalse([r for r in canvas.rects[last + 1 :] if r[0] <= 0 or r[0] + r[2] >= WIDTH])
                # 说明只有一小行；文字和按钮都不压角标。
                (line,) = [t for t in canvas.texts if t["s"] not in {"设置", "收起", "退出"}]
                self.assertEqual(line["size"], 22)
                boxes = [r[:4] for r in canvas.rects[last + 1 :]]
                boxes += canvas.frosts
                boxes += [(t["x"], t["y"], t["w"], t["size"] * 3 // 2) for t in canvas.texts]
                for x, y, w, h in boxes:
                    for mx, my, mw, mh in marks:
                        self.assertFalse(x < mx + mw and mx < x + w and y < my + mh and my < y + h, (x, y, w, h))
                self.assertEqual([b.name for b in buttons], ["settings", "fold", "exit"])
        text = render(c)[1].all_text()
        for word in ("锅和操作台", "画面里", "手机上点开始"):
            self.assertIn(word, text)

    def test_placement_folds_to_marks_and_expand_only(self) -> None:
        c = self.placement()
        render(c)
        self.assertIsNone(self.tap_button(c, "fold"))
        _, canvas, buttons = render(c)
        self.assertEqual([b.name for b in buttons], ["fold"])
        self.assertEqual([t["s"] for t in canvas.texts], ["展开"])
        self.assertEqual(len(self.corner_marks(canvas)), 8)
        self.assertIsNone(c.tap(320, 240, NOW))  # 点画面没有反应
        # 展开后能退出。
        self.tap_button(c, "fold")
        render(c)
        self.assertEqual(self.tap_button(c, "exit"), ("exit",))

    def test_no_point_belongs_to_two_buttons(self) -> None:
        # Codex 第 4 轮阻塞：每一屏逐点看，一个点最多算一个按钮；画出来的按钮自己每一点都算。
        import render_cam_pages

        pages = [c.page(render_cam_pages.NOW) for c in render_cam_pages.samples().values()]
        layouts = {tuple((b.name, b.x, b.y, b.w, b.h, b.area) for b in draw(RecordingCanvas(), page)) for page in pages}
        self.assertGreater(len(layouts), 6)
        for layout in layouts:
            buttons = [Button(*item) for item in layout]
            with self.subTest([b.name for b in buttons]):
                for y in range(HEIGHT):
                    for x in range(WIDTH):
                        hits = [b for b in buttons if b.hit(x, y)]
                        if len(hits) > 1:
                            self.fail((x, y, [b.name for b in hits]))
                        for b in buttons:
                            if b.x <= x < b.x + b.w and b.y <= y < b.y + b.h and hits != [b]:
                                self.fail((x, y, b.name))

    def test_gap_beside_previous_never_goes_back(self) -> None:
        def owner(buttons: list[Button], x: int, y: int = 425) -> str:
            return "".join(b.name for b in buttons if b.hit(x, y))

        _, _, buttons = render(self.expanded())
        self.assertEqual(owner(buttons, 207), "previous")
        self.assertEqual({owner(buttons, x) for x in range(208, 220)}, {""})  # 「上一步」右边不多收
        self.assertEqual([owner(buttons, x) for x in (220, 411, 419, 420, 423, 424)], ["pause", "pause", "pause", "", "", "confirm"])
        # 审查给的两个点，在当时的布局（间隙 12px）上。
        old = apart([Button("previous", 24, 384, 160, 84), Button("pause", 196, 384, 160, 84), Button("confirm", 368, 384, 248, 84)])
        self.assertNotEqual(owner(old, 191), "previous")
        self.assertEqual([owner(old, x) for x in (361, 362, 363)], ["pause", "confirm", "confirm"])


class MeasureTest(unittest.TestCase):
    def test_cutting_long_text_measures_little(self) -> None:
        # 板上量一个字约几十微秒：98 字的真实说明，以前每画一次要量 3600 多字。结果和逐字往回试一样。
        class Counting(RecordingCanvas):
            measured = 0

            def measure(self, s: str, size: int) -> int:
                self.measured += len(s)
                return super().measure(s, size)

        def slow(c: RecordingCanvas, s: str, size: int, width: int) -> str:
            if c.measure(s, size) <= width:
                return s
            while s and c.measure(s + "…", size) > width:
                s = s[:-1]
            return s + "…"

        for text in (LONG, "锅中加入剩余油，abc 12" * 8, "短", ""):
            for width in (0, 20, 60, 333, 560):
                self.assertEqual(Counting().fit(text, 28, width), slow(RecordingCanvas(), text, 28, width))
        c = Counting()
        c.wrap("锅中加入剩余油，放入番茄翻炒至变软出汁。" * 5, 28, 560, 2)
        self.assertLess(c.measured, 900)
        c = Counting()
        c.wrap("长" * 3000, 28, 560, 2)
        self.assertLess(c.measured, 10_000)


class LayoutTest(unittest.TestCase):
    """所有屏幕：文字不出界，按钮至少 84px 高，做菜屏文字不小于 22px。"""

    def screens(self) -> dict[str, Controller]:
        import render_cam_pages

        return render_cam_pages.samples()

    def test_every_sample_fits(self) -> None:
        for name, c in self.screens().items():
            with self.subTest(name=name):
                canvas = RecordingCanvas()
                page = c.page(render_cam_pages_now())
                buttons = draw(canvas, page)
                for item in canvas.texts:
                    self.assertGreaterEqual(item["x"], 0, item)
                    self.assertLessEqual(item["x"] + item["w"], WIDTH - 24, item)
                    self.assertLessEqual(item["y"] + item["size"], HEIGHT, item)
                for button in buttons:
                    if button.name not in {"exit", "fold", "settings"} or page.screen == "notice":
                        self.assertGreaterEqual(button.h, BUTTON_H)
                    self.assertLessEqual(button.x + button.w, WIDTH)
                    self.assertLessEqual(button.y + button.h, HEIGHT)

    def test_cooking_text_sizes(self) -> None:
        for name, c in self.screens().items():
            page = c.page(render_cam_pages_now())
            if page.screen not in {"main", "timer", "timeup"}:
                continue
            canvas = RecordingCanvas()
            draw(canvas, page)
            with self.subTest(name=name):
                self.assertGreaterEqual(min(t["size"] for t in canvas.texts), 22)

    def test_long_title_is_cut_clear_of_the_buttons(self) -> None:
        c = make(status(step={**STEP, "title": "把番茄切成小块再下锅翻炒到出汁并且加入少许盐和糖"}))
        _, canvas, buttons = render(c)
        (title,) = [t for t in canvas.texts if t["s"].startswith("把番茄切")]
        self.assertTrue(title["s"].endswith("…"))
        self.assertLess(title["x"] + title["w"], min(b.x for b in buttons if b.name == "fold") - 8)


def render_cam_pages_now() -> float:
    import render_cam_pages

    return render_cam_pages.NOW


FONT_CANDIDATES = (
    os.environ.get("NOMACOOK_FONT", ""),
    "/maixapp/share/font/SourceHanSansCN-Regular.otf",
)


def real_font(case: unittest.TestCase) -> str:
    try:
        import PIL  # noqa: F401
    except ImportError:
        case.skipTest("Pillow not installed")
    font = next((path for path in FONT_CANDIDATES if path and os.path.isfile(path)), "")
    if not font:
        case.skipTest("SourceHanSansCN-Regular.otf not found; set NOMACOOK_FONT")
    return font


class GlyphGapTest(unittest.TestCase):
    """用真实字体渲染：字幕字形不进按钮热区，点字幕不触发按钮，点按钮照常。"""

    def test_top_text_stays_out_of_exit_touch_area(self) -> None:
        # 第 10 轮建议 1：顶栏文字（除「退出」两个字本身）不进「退出」的热区，点文字不会退出。
        font = real_font(self)
        from nomacook_page.canvas import PillowCanvas

        import render_cam_pages

        long = {**STEP, "index": 12, "count": 12, "title": "把番茄切成小块再下锅翻炒到出汁并且加入少许盐和糖再焖一会儿"}
        cases = dict(render_cam_pages.samples())
        cases["long-timeup"] = make(status(step=long, timer={**TIMER, "elapsed": True}))
        cases["long-offline"] = make({**status(step=long, dish_name="家常番茄炒鸡蛋配米饭和一大碗紫菜蛋花汤再加一盘凉拌黄瓜"),
                                      "backend_reachable": False, "refresh_age_seconds": 30})
        cases["long-main"] = make(status(step=long, dish_name="家常番茄炒鸡蛋配米饭和一大碗紫菜蛋花汤"))
        for name, c in cases.items():
            with self.subTest(name=name):
                canvas = PillowCanvas(font)
                spans: list[tuple[str, int, int, int, int]] = []
                real_text = canvas.text

                def text(x, y, s, color, size, bold=False, canvas=canvas, real_text=real_text, spans=spans):  # noqa: ANN001, ANN202
                    left, top, right, bottom = canvas.fonts[size].getbbox(s)
                    spans.append((s, x + left, y + top, x + right + int(bold), y + bottom))
                    real_text(x, y, s, color, size, bold)

                canvas.text = text  # type: ignore[method-assign]
                buttons = draw(canvas, c.page(render_cam_pages.NOW))
                exits = [b for b in buttons if b.name == "exit"]
                if not exits:
                    continue
                for s, left, top, right, bottom in spans:
                    if s == "退出":
                        continue
                    hit = any(exits[0].hit(x, y) for x in range(left, right) for y in range(top, bottom))
                    self.assertFalse(hit, (s, left, top, right, bottom))

    def test_labels_are_centred_and_text_stays_on_its_card(self) -> None:
        # 量真正画出来的像素：按钮上的字上下左右居中（差不超过 2px），字和卡片都不进按钮的热区。
        font = real_font(self)
        from nomacook_page.canvas import PillowCanvas

        c = make(status(buttons=["previous", "pause", "confirm"]))
        c.voice.apply(Event("speech", LONG * 2), NOW)
        canvas = PillowCanvas(font)
        buttons = draw(canvas, c.page(NOW))
        image = canvas.image
        for button in buttons:
            box = (button.x + button.h // 2, button.y, button.x + button.w - button.h // 2, button.y + button.h)
            part = image.crop(box)
            ground = part.getpixel((0, part.height // 2))
            ink = [(x, y) for x in range(part.width) for y in range(part.height) if part.getpixel((x, y)) != ground]
            for axis, size in ((0, part.width), (1, part.height)):
                low, high = min(p[axis] for p in ink), max(p[axis] for p in ink)
                self.assertLessEqual(abs(low - (size - 1 - high)), 2 if axis else 4, (button.name, axis, low, high))
        for y in range(HIT_TOP - 4, BUTTON_Y):
            for x in range(WIDTH):
                self.assertEqual(image.getpixel((x, y))[3], 0, (x, y))


class PillowRenderTest(unittest.TestCase):
    def test_renders_png_files(self) -> None:
        try:
            import PIL  # noqa: F401
        except ImportError:
            self.skipTest("Pillow not installed")
        font = next((path for path in FONT_CANDIDATES if path and os.path.isfile(path)), "")
        if not font:
            self.skipTest("SourceHanSansCN-Regular.otf not found; set NOMACOOK_FONT")
        import render_cam_pages
        from nomacook_page.canvas import PillowCanvas
        from PIL import Image

        with tempfile.TemporaryDirectory() as out:
            for name, c in render_cam_pages.samples().items():
                canvas = PillowCanvas(font)
                draw(canvas, c.page(render_cam_pages.NOW))
                path = os.path.join(out, name + ".png")
                canvas.save(path)
                with Image.open(path) as image:
                    self.assertEqual(image.size, (WIDTH, HEIGHT))


if __name__ == "__main__":
    unittest.main()
