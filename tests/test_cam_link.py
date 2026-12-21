"""页面经真实 HTTP 读 /status、点按钮，Bridge 再走假 Backend：从屏幕到 Backend 的整条路径。"""

from __future__ import annotations

import sys
import threading
import time
from pathlib import Path

from cam_bridge.config import Config
from cam_bridge.server import build_server
from tests.test_bridge import BridgeCase

sys.path.insert(0, str(Path(__file__).resolve().parent.parent / "cam_app"))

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

    def test_timer_elapsed_shows_time_up(self) -> None:
        self.call("set_wait_timer", context_ref=self.ref(), duration_seconds=10)
        self.wait(lambda: self.frame()[0] == "timer")
        self.backend.session.elapse_timer()
        self.wait(lambda: self.frame()[0] == "timeup")
        self.tap("confirm")
        self.wait(lambda: self.backend.session.step == 1)

    def test_backend_down_shows_offline(self) -> None:
        self.wait(lambda: self.frame()[0] == "main")
        self.backend.close()
        # Bridge 标出连不上之后，再等页面的宽限时间。
        self.wait(lambda: self.frame()[0] == "offline", timeout=10)
