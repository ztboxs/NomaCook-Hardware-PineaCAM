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
        self.assertEqual([b.name for b in buttons], ["exit", "resume"])
        self.assertIn("已暂停", canvas.all_text())

    def test_timer_for_other_step_is_not_shown(self) -> None:
        self.assertEqual(render(make(status(timer={**TIMER, "for_current_step": False})))[0], "main")

    def test_timer_counts_down_between_refreshes(self) -> None:
        c = make(status(timer=TIMER))
        self.assertIn("02:30", render(c)[1].all_text())
        self.assertIn("02:20", render(c, NOW + 10)[1].all_text())
        self.assertIn("00:00", render(c, NOW + 400)[1].all_text())
        self.assertEqual(clock_text(3725), "1:02:05")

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
        c = make()
        c.harness_exited(1)
        self.assertEqual([b.name for b in render(c)[2]], ["exit", "restart"])
        c.harness_restarted()
        c.harness_exited(1)
        screen, canvas, buttons = render(c)
        self.assertEqual([b.name for b in buttons], ["exit"])
        self.assertIn("已经重启过一次", canvas.all_text())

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

    def test_subtitle_fades_and_instructions_return(self) -> None:
        c = make()
        c.voice.apply(Event("speech", "鸡蛋盛出来了。"), NOW)
        end = c.voice.speaking_until
        self.assertIn("鸡蛋盛出来了。", render(c, end + SUBTITLE_HOLD - 1)[1].all_text())
        self.assertIn("鸡蛋盛出来了。", render(c, end + SUBTITLE_HOLD + SUBTITLE_FADE / 2)[1].all_text())
        text = render(c, end + SUBTITLE_HOLD + SUBTITLE_FADE + 0.1)[1].all_text()
        self.assertNotIn("鸡蛋盛出来了。", text)
        self.assertIn("把鸡蛋炒成块后盛入备用盘", text)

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
        self.assertEqual([b.name for b in buttons], ["exit", "pause"])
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


class LayoutTest(unittest.TestCase):
    """所有屏幕：文字不出界，按钮至少 96px 高，做菜屏正文不小于 24px。"""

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
                    if button.name != "exit" or page.screen == "notice":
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
                    self.assertGreaterEqual(title["size"], 44)

    def test_long_title_is_shrunk_and_cut(self) -> None:
        c = make(status(step={**STEP, "title": "把番茄切成小块再下锅翻炒到出汁并且加入少许盐和糖"}))
        _, canvas, _ = render(c)
        (title,) = [t for t in canvas.texts if t["y"] == 100]
        self.assertEqual(title["size"], 44)
        self.assertTrue(title["s"].endswith("…"))


def render_cam_pages_now() -> float:
    import render_cam_pages

    return render_cam_pages.NOW


FONT_CANDIDATES = (
    os.environ.get("NOMACOOK_FONT", ""),
    "/maixapp/share/font/SourceHanSansCN-Regular.otf",
)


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
