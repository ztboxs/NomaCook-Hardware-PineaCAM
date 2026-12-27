"""页面经真实 HTTP 读 /status、点按钮，Bridge 再走假 Backend：从屏幕到 Backend 的整条路径。"""

from __future__ import annotations

import sys
import threading
import time
from datetime import datetime, timedelta, timezone
from pathlib import Path
from unittest import mock

from cam_bridge.config import Config
from cam_bridge.server import build_server
from tests.fake_backend import go_time
from tests.test_bridge import BridgeCase

sys.path.insert(0, str(Path(__file__).resolve().parent.parent / "cam_app"))

from nomacook_page import bridge  # noqa: E402
from nomacook_page.bridge import BridgeLink  # noqa: E402
from nomacook_page.canvas import RecordingCanvas  # noqa: E402
from nomacook_page.controller import Controller  # noqa: E402
from nomacook_page.logs import Event  # noqa: E402
from nomacook_page.screens import draw  # noqa: E402


class LinkTest(BridgeCase):
    def setUp(self) -> None:
        super().setUp()
        server = build_server(Config(self.backend.url, self.token, listen_port=0))
        self.monitor = server.service.monitor  # type: ignore[attr-defined]
        self.monitor.active_interval = 0.1
        threading.Thread(target=server.serve_forever, args=(0.02,), daemon=True).start()
        self.monitor.start()
        self.addCleanup(server.server_close)
        self.addCleanup(server.shutdown)
        self.addCleanup(self.monitor.stop)
        self.link = BridgeLink(f"http://127.0.0.1:{server.server_port}", interval=0.1)
        self.link.start()
        self.addCleanup(self.link.stop)
        self.controller = Controller(time.monotonic())
        self.controller.voice.apply(Event("link", "ready"), time.monotonic())

    def wait(self, check, timeout: float = 5.0) -> None:  # noqa: ANN001
        end = time.monotonic() + timeout
        while time.monotonic() < end:
            if check():
                return
            time.sleep(0.02)
        self.fail("timed out")

    def frame(self) -> tuple[str, str]:
        now = time.monotonic()
        while not self.link.results.empty():
            self.controller.touch_result(*self.link.results.get_nowait(), now)
        self.controller.update_status(*self.link.snapshot())
        canvas = RecordingCanvas()
        page = self.controller.page(now)
        self.controller.show(page, draw(canvas, page))
        return page.screen, canvas.all_text()

    def tap(self, name: str) -> None:
        (button,) = [b for b in self.controller.buttons if b.name == name]
        action = self.controller.tap(button.x + 10, button.y + 10, time.monotonic())
        self.assertEqual(action[:2], ("touch", name))
        self.link.touch(action[1], action[2], action[3])

    def test_screen_follows_phone_and_touch_confirms_once(self) -> None:
        self.wait(lambda: "准备食材" in self.frame()[1])
        self.backend.session.phone_confirm()
        self.wait(lambda: "第 2 / 3 步" in self.frame()[1])
        self.tap("confirm")
        self.wait(lambda: "已确认当前步骤" in self.frame()[1])
        self.assertEqual(self.backend.session.step, 2)
        confirms = [b for b in self.backend.posts if b["action"] == "confirm_stage"]
        self.assertEqual(len(confirms), 1)
        self.assertTrue(confirms[0]["input_turn_ref"].startswith("touch-"))
        self.wait(lambda: "第 3 / 3 步" in self.frame()[1])

    def test_reopened_page_does_not_take_up_a_cooking_that_ended_meanwhile(self) -> None:
        # 审查的场景：页面没开时 Bridge 断网，手机上结束了这一单；再打开页面。
        self.wait(lambda: (self.link.snapshot()[0] or {}).get("session"))
        self.link.stop()
        self.backend.snapshot_status = 503
        self.wait(lambda: self.monitor.status()["backend_reachable"] is False)
        self.backend.session._finish({})
        self.link = BridgeLink(self.link.base, interval=0.1)
        self.link.start()
        self.addCleanup(self.link.stop)
        self.controller = Controller(time.monotonic())
        self.wait(lambda: self.link.snapshot()[0])
        for _ in range(10):
            self.frame()
            self.assertFalse(self.controller.voice_wanted())
            time.sleep(0.05)
        self.backend.snapshot_status = 200
        self.wait(lambda: self.link.snapshot()[0]["ended"])
        self.assertEqual(self.frame()[0], "idle")
        self.assertFalse(self.controller.voice_wanted())

    def test_running_cooking_is_taken_up_soon_after_opening(self) -> None:
        self.wait(lambda: (self.frame(), self.controller.voice_wanted())[1])

    def test_readiness_runs_out_when_the_main_loop_hangs(self) -> None:
        # 后台线程还在每 0.1 秒读一次，但主循环不再续期。
        self.wait(lambda: (self.link.snapshot()[0] or {}).get("session"))  # 在做菜：Bridge 不压住 /status
        with mock.patch.object(bridge, "READY_LEASE", 0.5, create=True):
            self.link.ready = True
            self.wait(lambda: self.monitor.page_ready() is True)
            self.wait(lambda: self.monitor.page_ready() is False, timeout=3)

    def test_pause_then_resume_from_screen(self) -> None:
        self.wait(lambda: "暂停" in self.frame()[1])
        self.tap("pause")
        self.wait(lambda: "继续" in self.frame()[1] and not self.controller.pending)
        self.assertEqual(self.backend.session.status, "paused")
        self.tap("resume")
        self.wait(lambda: self.backend.session.status == "cooking")

    def test_touch_on_changed_step_reports_failure(self) -> None:
        self.wait(lambda: "准备食材" in self.frame()[1])
        # 屏幕还停在第 1 步时，手机上已经确认过。
        self.monitor.active_interval = 30
        self.backend.session.phone_confirm()
        self.tap("confirm")
        self.wait(lambda: "没有提交" in self.frame()[1])
        self.assertEqual(self.backend.session.step, 1)

    def start_timer(self, seconds: float, microsecond: int | None = None) -> None:
        """样例里的到点时间是固定的过去时间，这里改成从现在算起。microsecond 指定秒的小数部分。"""
        self.call("set_wait_timer", context_ref=self.ref(), duration_seconds=10)
        due = datetime.now(timezone.utc) + timedelta(seconds=seconds)
        if microsecond is not None:
            due = due.replace(microsecond=microsecond) + timedelta(seconds=1)
        self.backend.session.timer["due_at"] = go_time(due)
        self.backend.session.control += 1

    def test_one_digit_fraction_counts_down_to_time_up(self) -> None:
        # 到点时间以 .1Z 结尾：照样有倒计时，照样本机到点。
        self.start_timer(1.0, microsecond=100_000)
        self.assertTrue(self.backend.session.timer["due_at"].endswith(".1Z"))
        self.wait(lambda: self.frame()[0] == "timer")
        self.wait(lambda: self.frame()[0] == "timeup")
        self.assertEqual(self.backend.session.timer["status"], "scheduled")

    def test_time_up_right_after_first_failed_refresh(self) -> None:
        # 读快照返回 503、动作接口仍可用：到点后点原来的按钮，一笔动作都不发。
        self.start_timer(1.5)
        self.wait(lambda: self.frame()[0] == "timer")
        self.backend.snapshot_status = 503
        self.wait(lambda: self.link.snapshot()[0]["backend_reachable"] is False)
        self.wait(lambda: self.frame()[0] == "timeup")
        self.assertLess(self.link.snapshot()[0]["refresh_age_seconds"], 5)  # 还在断网页的宽限期内
        self.assertIn("还没同步", self.frame()[1])
        self.assertEqual([b.name for b in self.controller.buttons], ["close", "exit"])
        self.backend.snapshot_status = 200
        self.wait(lambda: self.frame()[0] == "timeup" and len(self.controller.buttons) == 4)
        # 普通「时间到」在屏上时再失败一次：第一个轮询周期里点原来的「这一步好了」。
        (old,) = [b for b in self.controller.buttons if b.name == "confirm"]
        self.backend.snapshot_status = 503
        self.wait(lambda: self.link.snapshot()[0]["backend_reachable"] is False)
        self.controller.update_status(*self.link.snapshot())
        self.assertIsNone(self.controller.tap(old.x + 10, old.y + 10, time.monotonic()))
        self.assertEqual([b for b in self.backend.posts if b["action"] == "confirm_stage"], [])
        self.assertEqual(self.backend.session.step, 0)

    def test_time_up_while_backend_is_down(self) -> None:
        # 倒计时中断网，跨过到点：先是断网页，到点后提醒时间到，写明没同步，不能提交。
        self.start_timer(7.5)
        self.wait(lambda: self.frame()[0] == "timer")
        self.backend.close()
        self.wait(lambda: self.frame()[0] == "offline", timeout=8)
        self.wait(lambda: self.frame()[0] == "timeup", timeout=8)
        self.assertIn("网络断了", self.frame()[1])
        self.assertIn("还没同步", self.frame()[1])
        self.assertEqual([b.name for b in self.controller.buttons], ["close", "exit"])
        self.assertEqual(self.backend.session.step, 0)

    def test_countdown_reaches_zero_before_backend_marks_it(self) -> None:
        # Backend 还没标到点：屏幕自己倒数到零就提醒，但不提交任何动作，步骤不动。
        self.start_timer(1.5)
        self.wait(lambda: self.frame()[0] == "timer")
        self.wait(lambda: self.frame()[0] == "timeup")
        self.assertEqual(self.backend.session.timer["status"], "scheduled")
        self.assertEqual(self.backend.session.step, 0)
        self.assertEqual([b for b in self.backend.posts if b["action"] == "confirm_stage"], [])
        # 计时取消：离开时间到屏，还在同一步。
        self.backend.session.cancel_timer()
        self.wait(lambda: self.frame()[0] == "main")
        self.assertEqual(self.backend.session.step, 0)

    def test_timer_elapsed_shows_time_up(self) -> None:
        self.start_timer(600)
        self.wait(lambda: self.frame()[0] == "timer")
        self.backend.session.elapse_timer()
        self.wait(lambda: self.frame()[0] == "timeup")
        self.tap("confirm")
        self.wait(lambda: self.backend.session.step == 1)

    def test_tapping_the_time_up_card_changes_nothing_but_the_screen(self) -> None:
        self.start_timer(600)
        self.wait(lambda: self.frame()[0] == "timer")
        self.backend.session.elapse_timer()
        self.wait(lambda: self.frame()[0] == "timeup")
        posts, timer = len(self.backend.posts), dict(self.backend.session.timer)
        self.assertIsNone(self.controller.tap(320, 240, time.monotonic()))
        self.assertEqual(self.frame()[0], "main")
        fetched = self.link.snapshot()[1]
        self.wait(lambda: self.link.snapshot()[1] > fetched)
        self.assertEqual(self.frame()[0], "main")  # 又读到一次，还是到点的那个计时：不再弹
        self.assertEqual((len(self.backend.posts), self.backend.session.timer, self.backend.session.step), (posts, timer, 0))

    def test_backend_down_shows_offline(self) -> None:
        self.wait(lambda: self.frame()[0] == "main")
        self.backend.close()
        # Bridge 标出连不上之后，再等页面的宽限时间。
        self.wait(lambda: self.frame()[0] == "offline", timeout=10)
