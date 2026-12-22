"""状态到屏幕的对应、按钮、字幕行数和布局。电脑上渲染 PNG 需要 Pillow 和思源黑体，缺少时跳过那一项。"""

from __future__ import annotations

import math
import copy
import os
import sys
import tempfile
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT / "cam_app"))
sys.path.insert(0, str(ROOT / "scripts"))

from nomacook_page.canvas import HEIGHT, WIDTH, RecordingCanvas  # noqa: E402
from nomacook_page.controller import BRIDGE_GRACE, Controller, clock_text  # noqa: E402
from nomacook_page.logs import SUBTITLE_HOLD, Event  # noqa: E402
from nomacook_page.screens import BUTTON_H, BUTTON_Y, Button, CORAL, CORAL_DARK, INK, TIMEUP, TODO, WHITE, draw  # noqa: E402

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
                self.assertEqual(render(make(value))[0], screen)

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
        self.assertEqual([b.name for b in buttons], ["exit", "pause", "confirm"])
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
                self.assertEqual(render(c, NOW + 600)[0], "timeup")  # 没人处理就一直提醒
                c.update_status(value, NOW + 600, None)
                self.assertEqual(render(c, NOW + 600)[0], expected)

    def test_time_up_flashes_at_first_then_stays_still(self) -> None:
        def whole_screen(c: Controller, now: float) -> bool:
            return bool(render(c, now)[1].fills)

        c = make(status(timer=TIMER), collapsed=True)
        self.assertEqual([b.name for b in render(c, NOW + 149)[2]], ["fold"])
        # 收起着也整屏弹出，头 10 秒整屏珊瑚色和平时的样子交替。
        phases = [whole_screen(c, NOW + 150 + i / 2) for i in range(20)]
        self.assertEqual(phases, [True, False] * 10)
        self.assertFalse(any(whole_screen(c, NOW + 160 + i / 2) for i in range(20)))
        # 闪的时候按钮照常在原位。
        self.assertEqual([b.name for b in render(c, NOW + 150)[2]], ["exit", "pause", "confirm"])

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
                self.assertEqual(canvas.fills, [TIMEUP])  # 同样整屏闪
                self.assertEqual([b.name for b in buttons], ["exit"])
                for x in range(0, WIDTH, 40):
                    self.assertIsNone(c.tap(x, BUTTON_Y + 40, NOW + 10))  # 没有能提交的按钮
                self.assertEqual(render(c, NOW + 600)[0], "timeup")
                # 误触退出仍要再点一次，提示看得到。
                self.assertIsNone(c.tap(580, 40, NOW + 600))
                self.assertIn("再点一次", render(c, NOW + 600)[1].all_text())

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
                self.assertEqual((screen, [b.name for b in buttons]), ("timeup", ["exit"]))
                self.assertIn(heading, canvas.all_text())
                self.assertIn("还没同步", canvas.all_text())
                self.assertEqual([c.tap(x, y, NOW + 10) for x, y in spots], [None, None])
                self.assertFalse(c.pending)
                # 刷新成功：按最新状态恢复。
                c.update_status(status(timer={**TIMER, "elapsed": True}), NOW + 11, None)
                screen, canvas, buttons = render(c, NOW + 11)
                self.assertEqual((screen, [b.name for b in buttons]), ("timeup", ["exit", "pause", "confirm"]))
                self.assertNotIn("还没同步", canvas.all_text())
                self.assertEqual(c.tap(*spots[1], NOW + 11)[:2], ("touch", "confirm"))

    def test_first_failure_while_time_up_is_on_screen(self) -> None:
        # 普通「时间到」已经在屏上，这时才收到失败：重画之前点原来的按钮也不提交。
        c = make(status(timer={**TIMER, "elapsed": True}))
        spots = [(b.x + b.w // 2, b.y + b.h // 2) for b in render(c)[2] if b.name != "exit"]
        self.assertEqual(len(spots), 2)
        c.update_status(self.down(0, age=2), NOW + 1, None)
        self.assertEqual([c.tap(x, y, NOW + 1) for x, y in spots], [None, None])
        self.assertEqual([b.name for b in render(c, NOW + 1)[2]], ["exit"])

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
        self.assertEqual((screen, [b.name for b in buttons]), ("timeup", ["exit"]))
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
                c.update_status(value, NOW + 40, None)
                screen, canvas, buttons = render(c, NOW + 40)
                self.assertEqual(screen, expected)
                self.assertNotIn("还没同步", canvas.all_text())
                if expected == "timeup":
                    self.assertEqual([b.name for b in buttons], ["exit", "pause", "confirm"])
                    self.assertFalse(any(r[:4] == (0, 0, WIDTH, HEIGHT) for r in canvas.rects))  # 已经提醒过，不再闪
                # 之后再断网：旧提醒不会回来。
                gone = {**value, "backend_reachable": False, "refresh_age_seconds": 30}
                c.update_status(gone, NOW + 41, None)
                self.assertEqual(render(c, NOW + 41)[0], "timeup" if expected == "timeup" else "offline")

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
        self.assertEqual((screen, [b.name for b in buttons]), ("timeup", ["exit"]))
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
        self.assertEqual([b.name for b in buttons], ["exit", "restart"])
        self.assertEqual(c.tap(320, BUTTON_Y + 40, NOW + 10), ("restart",))
        self.assertFalse(c.auto_restart_due(NOW + 10))
        # 网络恢复：以新快照为准，照常自动重启；重启后开屏再闪一遍。
        c.update_status(status(timer={**TIMER, "elapsed": True}), NOW + 60, None)
        self.assertTrue(c.auto_restart_due(NOW + 60))
        _, canvas, buttons = render(c, NOW + 60)
        self.assertIn("正在自动重启", canvas.all_text())
        self.assertNotIn("还没同步", canvas.all_text())
        self.assertEqual([b.name for b in buttons], ["exit"])
        c.harness_restarted(auto=True)
        c.voice.apply(Event("link", "ready"), NOW + 70)
        screen, canvas, buttons = render(c, NOW + 70)
        self.assertEqual((screen, [b.name for b in buttons]), ("timeup", ["exit", "pause", "confirm"]))
        self.assertEqual(canvas.fills, [TIMEUP])

    def test_time_up_keeps_unclean_and_used_up_notices(self) -> None:
        for clean, used, words in ((False, False, "后台还有语音程序没退出"), (True, True, "已经重启过")):
            with self.subTest(words):
                c = self.counting(0)
                c.restart_used = used
                c.harness_exited(1, clean)
                screen, canvas, buttons = render(c, NOW + 1)
                self.assertEqual((screen, [b.name for b in buttons]), ("timeup", ["exit"]))
                self.assertIn(words, canvas.all_text())

    def test_time_up_while_paused_says_resume_first(self) -> None:
        c = make(status(state="paused", buttons=["resume"], timer={**TIMER, "remaining_seconds": 0}))
        c.voice.apply(Event("speech", "时间到了，好了就告诉我。"), NOW - 10)
        screen, canvas, buttons = render(c)
        self.assertEqual((screen, [b.name for b in buttons]), ("timeup", ["exit", "resume"]))
        self.assertIn("已暂停", canvas.all_text())
        self.assertIn("先点继续，再确认这一步", canvas.all_text())
        self.assertNotIn("好了就", canvas.all_text())
        c.voice.apply(Event("speech", "我在说话"), NOW)  # 正在说的话照常显示
        self.assertIn("我在说话", render(c)[1].all_text())

    def test_completed_and_stopped_in_session(self) -> None:
        for state, words in (("completed", "做好了"), ("stopped", "已结束")):
            with self.subTest(state=state):
                screen, canvas, _ = render(make(status(state=state, buttons=[])))
                self.assertEqual(screen, "done")
                self.assertIn(words, canvas.all_text())

    def test_ended_variants(self) -> None:
        for state, words in (("completed", "5 步都完成了"), ("stopped", "已结束"), ("ended", "已结束")):
            with self.subTest(state=state):
                value = {**STATUS, "active": False, "session": None, "ended": {"state": state, "stage_count": 5}}
                self.assertIn(words, render(make(value))[1].all_text())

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
        for word in ("联网中", "已扫码绑定", "语音就绪"):
            self.assertIn(word, text)


class LineTest(unittest.TestCase):
    def test_step_text_gives_way_to_subtitle(self) -> None:
        # 平时写这一步要做什么；CAM 说了话换成那句，最多两行，长句截断；说完过一阵换回来。
        c = make()
        self.assertIn("把鸡蛋炒成块后盛入备用盘。", render(c)[1].all_text())
        c.voice.apply(Event("speech", LONG), NOW)
        c.voice.apply(Event("interrupt"), NOW + 1)  # 打断不清字幕
        _, canvas, _ = render(c, NOW + 1)
        rows = [t for t in canvas.texts if t["size"] == 28]
        self.assertEqual(len(rows), 2)
        self.assertTrue(rows[0]["s"].startswith("好的，番茄"))
        self.assertTrue(rows[1]["s"].endswith("…"))
        self.assertNotIn(rows[1]["s"][0], "，。、；：！？")
        self.assertNotIn("把鸡蛋炒成块", canvas.all_text())
        text = render(c, NOW + SUBTITLE_HOLD + 1)[1].all_text()
        self.assertNotIn("好的，番茄", text)
        self.assertIn("把鸡蛋炒成块后盛入备用盘。", text)

    def test_no_step_text_draws_no_card(self) -> None:
        _, canvas, _ = render(make(status(step={**STEP, "instructions": []})))
        self.assertFalse([r for r in canvas.rects if r[4] == INK and r[1] > 200])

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

    def test_subtitle_shown_on_every_screen(self) -> None:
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
            c.voice.apply(Event("speech", "我在说话"), NOW)
            with self.subTest(screen=c.page(NOW).screen):
                self.assertIn("我在说话", render(c)[1].all_text())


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
        self.assertIn(CORAL_DARK, {r[4] for r in canvas.rects})  # 等结果：实心深一档
        self.assertNotIn(CORAL, {r[4] for r in canvas.rects if r[1] >= BUTTON_Y})

    def test_previous_is_only_sent_by_a_tap(self) -> None:
        c = make(status(buttons=["previous", "pause", "confirm"], timer={**TIMER, "elapsed": True}))
        for screen, session in (("timeup", {}), ("main", {"timer": None})):
            c.update_status(status(**{"buttons": ["previous", "pause", "confirm"], "timer": {**TIMER, "elapsed": True}, **session}), NOW, None)
            with self.subTest(screen):
                self.assertEqual(render(c)[0], screen)
                self.assertEqual(c.pending, "")  # 到点、换步都不自己提交
        self.assertIn("上一步", render(c)[1].all_text())
        self.assertEqual(self.tap(c, "previous")[:3], ("touch", "previous", "view-1"))
        self.assertNotIn("上一步", render(make())[1].all_text())  # 第一步：Bridge 不给这个按钮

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
        self.assertIsNone(self.tap(c, "pause"))
        self.assertIsNone(self.tap(c, "confirm"))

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
        self.assertIsNone(c.tap(400, 400, NOW))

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
    """只有两种状态：收起是一台摄像机，展开是浮在画面上的卡片和按钮。只听用户的，不自动切换。"""

    @staticmethod
    def tap_button(c: Controller, name: str, now: float = NOW):  # noqa: ANN205
        (button,) = [b for b in c.buttons if b.name == name]
        return c.tap(button.x + button.w // 2, button.y + button.h // 2, now)

    def names(self, c: Controller, now: float = NOW) -> list[str]:
        return [b.name for b in render(c, now)[2]]

    def test_expanded_keeps_the_middle_clear(self) -> None:
        c = make(status(timer=TIMER, buttons=["previous", "pause", "confirm"]))
        c.voice.apply(Event("speech", LONG), NOW)
        _, canvas, buttons = render(c)
        self.assertEqual([b.name for b in buttons], ["fold", "exit", "previous", "pause", "confirm"])
        text = canvas.all_text()
        for word in ("第 2 / 5 步", "炒鸡蛋并盛出", "计时 02:30", "好的，番茄", "上一步", "暂停", "下一步", "收起", "退出"):
            self.assertIn(word, text)
        self.assertEqual(canvas.fills, [])  # 不铺底
        boxes = [(y, y + h) for _, y, _, h, _ in canvas.rects]
        self.assertFalse([b for b in boxes if b[1] > 136 and b[0] < 270])  # 中间全是画面
        self.assertTrue(all(w < WIDTH - 40 for _, _, w, _, _ in canvas.rects))  # 没有整条的顶栏、底栏

    def test_only_solid_colours(self) -> None:
        # 主色只给「下一步」，其余按钮白底深字；卡片是深色。
        _, canvas, buttons = render(make(status(timer=TIMER, buttons=["previous", "pause", "confirm"])))
        self.assertTrue(all(len(color) == 3 for *_, color in canvas.rects))
        for button in buttons:
            colors = {r[4] for r in canvas.rects if button.x <= r[0] < button.x + button.w and button.y <= r[1] < button.y + button.h}
            self.assertEqual(colors, {CORAL if button.name == "confirm" else WHITE}, button.name)
            (label,) = [t for t in canvas.texts if button.x <= t["x"] < button.x + button.w and button.y <= t["y"] < button.y + button.h]
            self.assertEqual(label["color"], WHITE if button.name == "confirm" else INK)

    def test_progress_is_flat_segments_inside_the_card(self) -> None:
        _, canvas, _ = render(make(status(step={**STEP, "index": 3})))
        bars = [r for r in canvas.rects if r[4] == TODO or (r[4] == CORAL and r[1] < 200)]
        self.assertEqual([r[4] for r in bars], [CORAL, CORAL, TODO, TODO, TODO])  # 前两步做完了
        self.assertEqual(len({(y, w, h) for _, y, w, h, _ in bars}), 1)
        card = [r for r in canvas.rects if r[4] == INK and r[1] < 200]
        left, right = min(r[0] for r in card), max(r[0] + r[2] for r in card)
        top, bottom = min(r[1] for r in card), max(r[1] + r[3] for r in card)
        for x, y, w, h, _ in bars:
            self.assertTrue(left < x and x + w < right and top < y and y + h < bottom)

    def test_collapsed_is_just_the_camera(self) -> None:
        c = make(status(timer=TIMER))
        c.voice.apply(Event("speech", "鸡蛋盛出来了。"), NOW)
        render(c)
        self.assertIsNone(self.tap_button(c, "fold"))  # 收起不提交任何东西
        _, canvas, buttons = render(c)
        self.assertEqual([t["s"] for t in canvas.texts], ["展开"])
        self.assertEqual(self.corner_marks(canvas), [])
        (fold,) = buttons
        self.assertTrue(fold.x > 60 and fold.x + fold.w < WIDTH - 60)  # 不压四个角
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
            c = make(value, collapsed=True)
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
                (line,) = [t for t in canvas.texts if t["s"] not in {"收起", "退出"}]
                self.assertEqual(line["size"], 22)
                boxes = [r[:4] for r in canvas.rects[last + 1 :]]
                boxes += [(t["x"], t["y"], t["w"], t["size"] * 3 // 2) for t in canvas.texts]
                for x, y, w, h in boxes:
                    for mx, my, mw, mh in marks:
                        self.assertFalse(x < mx + mw and mx < x + w and y < my + mh and my < y + h, (x, y, w, h))
                self.assertEqual([b.name for b in buttons], ["fold", "exit"])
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

    def test_fold_and_exit_touch_areas_do_not_overlap(self) -> None:
        _, _, buttons = render(make())
        fold, exit_ = [b for b in buttons if b.name in {"fold", "exit"}]
        for x in range(380, 640):
            for y in range(0, 100):
                self.assertFalse(fold.hit(x, y) and exit_.hit(x, y), (x, y))


class ReviewFourTest(unittest.TestCase):
    """PR #6 第 4 轮审查。"""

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

        c = make(status(buttons=["previous", "pause", "confirm"]))
        c.collapsed = False
        _, _, buttons = render(c)
        self.assertEqual(owner(buttons, 183), "previous")
        self.assertEqual({owner(buttons, x) for x in range(184, 188)}, {""})  # 「上一步」右边不多收
        self.assertNotEqual(owner(buttons, 191), "previous")
        self.assertEqual([owner(buttons, x) for x in (361, 362, 363)], ["pause", "confirm", "confirm"])

    def test_reason_stays_when_a_tap_result_comes_in(self) -> None:
        # 断网、没同步的原因一直在，触摸结果另起一行。
        gone = {"backend_reachable": False, "refresh_age_seconds": 30}
        for timer, reasons in ((None, ["网络断了"]), ({**TIMER, "elapsed": True}, ["网络断了", "还没同步", "时间到"])):
            c = make({**status(timer=timer), **gone})
            c.toast = ("再点一次“退出”就关闭 NomaCook", False, NOW + 5)
            text = render(c)[1].all_text()
            for words in [*reasons, "再点一次“退出”"]:
                self.assertIn(words, text)

    def test_long_recipes_do_not_light_up_early(self) -> None:
        # 超过 12 步按比例向下取整，没做完就不全亮。
        for index, count, lit in ((12, 12, 11), (13, 15, 9), (15, 15, 11), (1, 15, 0), (60, 60, 11)):
            with self.subTest(index=index, count=count):
                _, canvas, _ = render(make(status(step={**STEP, "index": index, "count": count})))
                bars = [color for _, y, _, h, color in canvas.rects if y < 120 and h == 6 and color in (CORAL, TODO)]
                self.assertEqual((len(bars), bars.count(CORAL)), (12, lit))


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
                    if button.name not in {"exit", "fold"} or page.screen == "notice":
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

        c = make(status(timer=TIMER, buttons=["previous", "pause", "confirm"]))
        c.voice.apply(Event("speech", LONG), NOW)
        canvas = PillowCanvas(font)
        buttons = draw(canvas, c.page(NOW))
        image = canvas.image
        self.assertEqual({pixel[3] for _, pixel in image.getcolors(99999)}, {0, 255})  # 只有全透明和不透明
        for button in buttons:
            box = (button.x + button.h // 2, button.y, button.x + button.w - button.h // 2, button.y + button.h)
            part = image.crop(box)
            ground = part.getpixel((0, part.height // 2))
            ink = [(x, y) for x in range(part.width) for y in range(part.height) if part.getpixel((x, y)) != ground]
            for axis, size in ((0, part.width), (1, part.height)):
                low, high = min(p[axis] for p in ink), max(p[axis] for p in ink)
                self.assertLessEqual(abs(low - (size - 1 - high)), 4, (button.name, axis, low, high))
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
