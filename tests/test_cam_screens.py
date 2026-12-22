"""状态到屏幕的对应、按钮、字幕行数和布局。电脑上渲染 PNG 需要 Pillow 和思源黑体，缺少时跳过那一项。"""

from __future__ import annotations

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
from nomacook_page.logs import SUBTITLE_FADE, SUBTITLE_HOLD, Event  # noqa: E402
from nomacook_page.screens import BUTTON_H, BUTTON_Y, draw  # noqa: E402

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
# 第 9 轮审查的复现句子：计时中和时间到两页正好排满三行。
LONG = "好的，番茄炒软出汁就差不多了。这期间别让它粘锅，火别太大，等番茄炒软了再把刚才盛出来的鸡蛋倒回去翻炒均匀。"
# 按钮热区比画出来的按钮向上多收 8px。
HIT_TOP = BUTTON_Y - 8
# 思源黑体 30px 的字形在行顶下 9–40px（用真实字体量过，见 GlyphGapTest）。
GLYPH_BOTTOM_30 = 40
LEFT_X = 4  # 屏幕左边空白处，用来核对底色


def status(**session: object) -> dict:
    value = copy.deepcopy(STATUS)
    value["session"].update(session)
    return value


def ready(c: Controller) -> Controller:
    c.voice.apply(Event("link", "ready"), NOW - 10)
    return c


def make(value: dict | None = None, **extra: object) -> Controller:
    c = ready(Controller(NOW - 60))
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
            rects = render(c, now)[1].rects
            return any(rect[:4] == (0, 0, WIDTH, HEIGHT) for rect in rects)

        c = make(status(timer=TIMER), collapsed=True)
        render(c)
        c.collapsed = True  # 计时中又收起了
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
                self.assertTrue(any(r[:4] == (0, 0, WIDTH, HEIGHT) for r in canvas.rects))  # 同样整屏闪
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
        self.assertTrue(any(r[:4] == (0, 0, WIDTH, HEIGHT) for r in canvas.rects))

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
        self.assertIn("停在第 2 / 5 步", canvas.all_text())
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
        screen, canvas, _ = render(c)
        self.assertEqual(screen, "main")
        self.assertIn("语音启动中", canvas.all_text())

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
    def test_listening_hint(self) -> None:
        self.assertIn("在听 · 说“好了”进入下一步", render(make())[1].all_text())

    def subtitle_rows(self, canvas) -> list[dict]:  # noqa: ANN001
        return [t for t in canvas.texts if t["size"] == 30 and 200 <= t["y"] < BUTTON_Y]

    def test_cooking_subtitle_three_big_lines_truncated(self) -> None:
        c = make()
        long = "好的，" + "这一步要把鸡蛋炒成块，" * 12 + "最后一句不会显示"
        c.voice.apply(Event("speech", long), NOW)
        _, canvas, _ = render(c)
        rows = self.subtitle_rows(canvas)
        self.assertEqual(len(rows), 3)
        self.assertTrue(rows[0]["s"].startswith("好的，这一步"))
        self.assertTrue(rows[-1]["s"].endswith("…"))
        self.assertNotIn("最后一句不会显示", canvas.all_text())
        for row in rows:
            self.assertLessEqual(row["y"] + row["size"], BUTTON_Y - 8, row)
        # 说的时候步骤说明让位给字幕，状态行显示在说。
        self.assertNotIn("把鸡蛋炒成块后盛入备用盘", canvas.all_text())
        self.assertIn("在说", canvas.all_text())

    def test_status_follows_speaking_and_subtitle_stays(self) -> None:
        c = make()
        c.voice.apply(Event("playback"), NOW)
        text = render(c)[1].all_text()
        self.assertIn("在说", text)  # 刚出声，文字还没收齐：已经显示在说
        self.assertNotIn("在听", text)
        c.voice.apply(Event("speech", "鸡蛋盛出来了。"), NOW + 4)
        c.voice.apply(Event("interrupt"), NOW + 5)
        text = render(c, NOW + 5)[1].all_text()
        self.assertIn("在听", text)
        self.assertIn("鸡蛋盛出来了。", text)  # 打断不清字幕

    def test_subtitle_fades_and_leaves_the_picture_clear(self) -> None:
        c = make()
        c.voice.apply(Event("speech", "鸡蛋盛出来了。"), NOW)
        end = c.voice.speaking_until
        self.assertIn("鸡蛋盛出来了。", render(c, end + SUBTITLE_HOLD - 1)[1].all_text())
        _, canvas, _ = render(c, end + SUBTITLE_HOLD + SUBTITLE_FADE / 2)
        self.assertIn("鸡蛋盛出来了。", canvas.all_text())
        (panel,) = [r for r in canvas.rects if r[1] == 228 and r[2] > 500]
        self.assertLess(panel[4][3], 168)  # 淡出中：底板跟着变透明
        _, canvas, _ = render(c, end + SUBTITLE_HOLD + SUBTITLE_FADE + 0.1)
        self.assertNotIn("鸡蛋盛出来了。", canvas.all_text())
        self.assertIn("在听", canvas.all_text())
        self.assertFalse([r for r in canvas.rects if r[1] == 228])  # 字幕底板也没了，中间全是画面

    def test_timer_and_timeup_show_big_subtitle(self) -> None:
        for value, keep in ((status(timer=TIMER), "02:30"), (status(timer={**TIMER, "elapsed": True}), "时间到")):
            c = make(value)
            c.voice.apply(Event("speech", "番茄炒软出汁就差不多了，这期间别让它粘锅，火别太大。" * 3), NOW)
            with self.subTest(screen=c.page(NOW).screen):
                _, canvas, _ = render(c)
                rows = self.subtitle_rows(canvas)
                self.assertEqual(len(rows), 3)
                self.assertTrue(rows[-1]["s"].endswith("…"))
                self.assertIn(keep, canvas.all_text())
                for row in rows:
                    self.assertLessEqual(row["y"] + row["size"], BUTTON_Y - 8, row)

    def test_subtitle_rows_clear_of_button_touch_area(self) -> None:
        # 三屏三行字幕：最后一行字形下沿离按钮热区至少 8px（不依赖字体文件，按量好的字形高度算）。
        for value in (status(), status(timer=TIMER), status(timer={**TIMER, "elapsed": True})):
            c = make(value)
            c.voice.apply(Event("speech", LONG * 2), NOW)
            with self.subTest(screen=c.page(NOW).screen):
                rows = self.subtitle_rows(render(c)[1])
                self.assertEqual(len(rows), 3)
                for row in rows:
                    self.assertLessEqual(row["y"] + GLYPH_BOTTOM_30, HIT_TOP - 8, row)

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

    def test_no_line_starts_with_punctuation(self) -> None:
        c = make()
        c.voice.apply(Event("speech", "好的，鸡蛋已经盛出来了。下一步炒番茄，先把番茄切块。"), NOW)
        rows = self.subtitle_rows(render(c)[1])
        self.assertGreaterEqual(len(rows), 2)
        for row in rows:
            self.assertNotIn(row["s"][:1], "，。、；：！？")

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

    def test_tool_hint(self) -> None:
        c = make()
        c.voice.apply(Event("tool_start", "get_cooking_context"), NOW)
        self.assertIn("正在读取步骤", render(c)[1].all_text())
        c.voice.apply(Event("tool_start", "submit_step_confirmation"), NOW)
        self.assertIn("正在提交", render(c)[1].all_text())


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
    """取景式：界面层半透明盖在画面上；做菜、计时可收起；需要处理的屏收起也弹出。"""

    @staticmethod
    def tap_button(c: Controller, name: str, now: float = NOW):  # noqa: ANN205
        (button,) = [b for b in c.buttons if b.name == name]
        return c.tap(button.x + button.w // 2, button.y + button.h // 2, now)

    def test_expanded_by_default_and_translucent(self) -> None:
        screen, canvas, buttons = render(make())
        self.assertEqual(screen, "main")
        self.assertEqual([b.name for b in buttons], ["fold", "exit", "pause", "confirm"])
        self.assertEqual(canvas.fills, [(0, 0, 0, 0)])  # 界面层先清成全透明，露出画面
        self.assertIn("收起", canvas.all_text())
        bar = canvas.rects[0]
        self.assertEqual(bar[:4], (0, 0, WIDTH, 110))
        self.assertLess(bar[4][3], 255)  # 顶栏半透明
        # 没有字幕：顶栏和按钮之间只有一行状态，其余全是画面（没有任何底板）。
        middle = [r for r in canvas.rects if r[1] < BUTTON_Y - 56 and r[1] + r[3] > 110]
        self.assertEqual(middle, [])

    def test_fold_collapses_to_badge_and_back(self) -> None:
        c = make()
        render(c)
        self.assertIsNone(self.tap_button(c, "fold"))  # 收起不提交任何东西
        screen, canvas, buttons = render(c)
        self.assertEqual(screen, "main")
        self.assertEqual([b.name for b in buttons], ["fold"])
        text = canvas.all_text()
        self.assertIn("2 / 5", text)
        self.assertIn("展开", text)
        for gone in ("退出", "这一步好了", "炒鸡蛋并盛出"):
            self.assertNotIn(gone, text)
        self.assertIsNone(c.tap(400, 420, NOW))  # 收起后原来按钮的位置点了没反应
        self.tap_button(c, "fold")
        self.assertEqual([b.name for b in render(c)[2]], ["fold", "exit", "pause", "confirm"])

    def test_collapsed_badge_dot_follows_speaking(self) -> None:
        def dot(canvas) -> tuple:  # noqa: ANN001
            (found,) = [color for x, y, r, color in canvas.circles if (x, y, r) == (36, 40, 7)]
            return found

        c = make(collapsed=True)
        self.assertEqual(dot(render(c)[1]), (107, 159, 122))  # 在听：绿
        c.voice.apply(Event("speech", "鸡蛋盛出来了。"), NOW)
        _, canvas, _ = render(c)
        self.assertEqual(dot(canvas), (224, 122, 95))  # 在说：珊瑚色
        self.assertNotIn("鸡蛋盛出来了。", canvas.all_text())  # 收起时不显示字幕

    def test_timer_start_pops_up_and_can_collapse_again(self) -> None:
        c = make(collapsed=True)
        render(c)
        c.update_status(status(timer=TIMER), NOW, None)
        screen, canvas, buttons = render(c)
        self.assertEqual(screen, "timer")
        self.assertIn("02:30", canvas.all_text())
        self.assertIn("exit", [b.name for b in buttons])  # 开始计时：自动展开
        self.tap_button(c, "fold")
        _, canvas, buttons = render(c, NOW + 10)
        self.assertEqual([b.name for b in buttons], ["fold"])
        self.assertIn("2 / 5 · 计时 02:20", canvas.all_text())  # 再收起：角标显示倒计时
        self.assertEqual([b.name for b in render(c, NOW + 11)[2]], ["fold"])  # 计时中不会反复弹出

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
                screen, canvas, buttons = render(c)
                self.assertEqual(screen, expected)
                self.assertIn("exit", [b.name for b in buttons])
                self.assertNotIn("fold", [b.name for b in buttons])
        c = make(collapsed=True, notice=("摄像头或麦克风被占用", "另一个应用正在使用。"))
        self.assertEqual(render(c)[0], "notice")
        self.assertNotIn("fold", [b.name for b in render(c)[2]])
        # 回到做菜：仍是用户收起的样子。
        c = make(collapsed=True)
        self.assertEqual([b.name for b in render(c)[2]], ["fold"])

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
        return make(status(state="not_started", buttons=[]), picture=True, **extra)

    def test_placement_is_a_viewfinder(self) -> None:
        c = self.placement()
        speaking = self.placement()
        speaking.voice.apply(Event("speech", "把锅放到画面中间，两边的操作台也要露出来，" * 3), NOW)
        for name, page in {"静止": c, "在说": speaking}.items():
            with self.subTest(name):
                screen, canvas, buttons = render(page)
                self.assertEqual(screen, "placement")
                self.assertEqual(canvas.fills, [(0, 0, 0, 0)])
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
                boxes += [(x - r, y - r, 2 * r, 2 * r) for x, y, r, _ in canvas.circles]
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

    def test_placement_and_cooking_start_expanded(self) -> None:
        idle = {**STATUS, "active": False, "session": None}
        waiting = status(state="not_started", buttons=[])
        c = make(status(), picture=True, collapsed=True)  # 上一道菜收起着
        c.update_status(idle, NOW, None)
        c.update_status(waiting, NOW, None)
        self.assertEqual([b.name for b in render(c)[2]], ["fold", "exit"])  # 进入摆放页：展开
        self.tap_button(c, "fold")
        # 断网再恢复还在摆放：保持用户收起的样子。
        c.update_status({**waiting, "backend_reachable": False, "refresh_age_seconds": 30}, NOW, None)
        self.assertEqual(render(c)[0], "offline")
        c.update_status(waiting, NOW, None)
        self.assertEqual([b.name for b in render(c)[2]], ["fold"])
        c.update_status(status(), NOW, None)  # 开始做菜：展开
        self.assertEqual([b.name for b in render(c)[2]], ["fold", "exit", "pause", "confirm"])

    def test_placement_without_picture_says_so(self) -> None:
        # 没有画面：不画角标，明说看不到画面；收起着也要说。
        for collapsed in (False, True):
            with self.subTest(collapsed=collapsed):
                c = self.placement(collapsed=collapsed)
                c.picture = False
                _, canvas, buttons = render(c)
                self.assertEqual(self.corner_marks(canvas), [])
                self.assertIn("没有摄像头画面", canvas.all_text())
                self.assertIn("还不能对准", canvas.all_text())
                self.assertNotIn("都要在画面里", canvas.all_text())
                self.assertEqual([b.name for b in buttons], ["exit"])

    def test_touch_result_pops_up(self) -> None:
        c = make()
        render(c)
        self.tap_button(c, "confirm")
        self.tap_button(c, "fold")
        c.touch_result(1, {"ok": False, "accepted": False, "message": "这一步还没确认"}, NOW + 1)
        _, canvas, buttons = render(c, NOW + 1)
        self.assertIn("这一步还没确认", canvas.all_text())
        self.assertIn("exit", [b.name for b in buttons])

    def test_fold_during_pop_up_collapses_and_keeps_choice(self) -> None:
        # 收起着来了按钮结果（自动展开）：这时点「收起」要立刻收起，提示过后仍是收起的。
        c = make()
        render(c)
        self.tap_button(c, "confirm")
        self.tap_button(c, "fold")
        c.touch_result(1, {"ok": False, "accepted": False, "message": "这一步还没确认"}, NOW + 1)
        self.assertIn("exit", [b.name for b in render(c, NOW + 1)[2]])  # 自动展开
        self.assertIsNone(self.tap_button(c, "fold", NOW + 2))
        self.assertEqual([b.name for b in render(c, NOW + 2)[2]], ["fold"])  # 点了就收起
        self.assertEqual([b.name for b in render(c, NOW + 20)[2]], ["fold"])  # 提示过后仍收起
        # 没收起时来了提示，点「收起」同样立刻收起。
        c = make()
        render(c)
        self.tap_button(c, "confirm")
        c.touch_result(1, {"ok": True, "accepted": True, "message": "好了"}, NOW + 1)
        render(c, NOW + 1)
        self.tap_button(c, "fold", NOW + 2)
        self.assertEqual([b.name for b in render(c, NOW + 2)[2]], ["fold"])
        # 开始计时自动展开后点「收起」也立刻收起。
        c = make()
        render(c)
        self.tap_button(c, "fold")
        render(c)
        c.update_status(status(timer=TIMER), NOW, None)
        render(c)
        self.tap_button(c, "fold")
        self.assertEqual([b.name for b in render(c, NOW + 1)[2]], ["fold"])

    def test_fold_and_exit_touch_areas_do_not_overlap(self) -> None:
        _, _, buttons = render(make())
        fold, exit_ = [b for b in buttons if b.name in {"fold", "exit"}]
        for x in range(380, 640):
            for y in range(0, 100):
                self.assertFalse(fold.hit(x, y) and exit_.hit(x, y), (x, y))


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
                titles = [t for t in canvas.texts if t["s"] == page.title and page.screen == "main"]
                for title in titles:
                    self.assertGreaterEqual(title["size"], 30)

    def test_long_title_is_shrunk_and_cut(self) -> None:
        c = make(status(step={**STEP, "title": "把番茄切成小块再下锅翻炒到出汁并且加入少许盐和糖"}))
        _, canvas, _ = render(c)
        (title,) = [t for t in canvas.texts if t["y"] == 40]
        self.assertEqual(title["size"], 30)
        self.assertTrue(title["s"].endswith("…"))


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

    def cases(self) -> list[tuple[str, Controller]]:
        out = []
        for value in (status(), status(timer=TIMER), status(timer={**TIMER, "elapsed": True})):
            c = make(value)
            c.voice.apply(Event("speech", LONG), NOW)
            out.append((c.page(NOW).screen, c))
        return out

    def test_touch_band_above_buttons_has_no_glyphs(self) -> None:
        font = real_font(self)
        from nomacook_page.canvas import PillowCanvas

        for screen, c in self.cases():
            with self.subTest(screen=screen):
                page = c.page(NOW)
                page.flash = False  # 时间到的闪烁会整屏铺色，这里看静止时的样子
                canvas = PillowCanvas(font)
                buttons = draw(canvas, page)
                # 同一屏去掉字幕再画一张：按钮自己的描边两张一样，多出来的像素就是字形。
                page.subtitle = ""
                plain = PillowCanvas(font)
                draw(plain, page)
                # 按钮上方那条多收的热区（y 376–383），以及再往上 8px 的间隔：两张必须一样。
                for y in range(HIT_TOP - 8, BUTTON_Y):
                    for x in range(0, WIDTH):
                        self.assertEqual(canvas.image.getpixel((x, y)), plain.image.getpixel((x, y)), (x, y))
                self.assertTrue(any(b.name == "confirm" for b in buttons))
                # 字幕底板下沿（364）和热区之间是透明的：露出画面。
                self.assertEqual(canvas.image.getpixel((LEFT_X, HIT_TOP - 9)), (0, 0, 0, 0))

    def test_tap_on_subtitle_does_nothing_and_button_still_works(self) -> None:
        font = real_font(self)
        from nomacook_page.canvas import PillowCanvas

        for screen, c in self.cases():
            with self.subTest(screen=screen):
                canvas = PillowCanvas(font)
                rows: list[tuple[int, int, str]] = []
                real_text = canvas.text

                def text(x, y, s, color, size, bold=False, real_text=real_text, rows=rows):  # noqa: ANN001, ANN202
                    if size == 30 and 200 <= y < BUTTON_Y:
                        rows.append((x, y, s))
                    real_text(x, y, s, color, size, bold)

                canvas.text = text  # type: ignore[method-assign]
                page = c.page(NOW)
                buttons = draw(canvas, page)
                c.show(page, buttons)
                self.assertEqual(len(rows), 3)
                for x, y, s in rows:
                    left, _, right, bottom = canvas.fonts[30].getbbox(s)
                    # 每行字形最下面一排像素、左中右三处点按：都不是按钮。
                    for tx in (x + left + 2, x + (left + right) // 2, x + right - 2):
                        self.assertIsNone(c.tap(tx, y + bottom - 1, NOW), (screen, tx, y + bottom - 1))
                self.assertIsNone(c.tap(381, 340, NOW))
                (confirm,) = [b for b in buttons if b.name == "confirm"]
                action = c.tap(confirm.x + confirm.w // 2, confirm.y + confirm.h // 2, NOW)
                self.assertEqual(action[:2], ("touch", "confirm"))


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
