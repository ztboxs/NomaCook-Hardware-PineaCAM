"""wait_for_timer：请求一直挂着，到点才返回，让 CAM 自己开口提醒。时钟由测试控制，不真等。"""

from __future__ import annotations

import http.client
import json
import logging
import threading
import time
from datetime import datetime, timedelta, timezone

from cam_bridge.backend import BackendClient
from cam_bridge.config import Config
from cam_bridge.server import BridgeService, build_server
from cam_bridge.status import StatusMonitor
from cam_bridge.timer_wait import WAIT_SECONDS, TimerWaiter
from tests.fake_backend import STEPS, Session, go_time
from tests.test_bridge import MAX_CHARS, ROOT, BridgeCase, size
from tests.test_status import DUE, StatusCase

SILENT = {"cancelled", "already_handled", "waiting"}
DONE_WORDS = ("已完成", "完成了", "已确认", "下一步")


def iso(seconds: float) -> str:
    return go_time(datetime.fromtimestamp(seconds, timezone.utc))


class WaitCase(StatusCase):
    """等待里每停一次，时钟就往前走，每 2 秒拉一次 Backend，和板上的后台线程一样。"""

    def setUp(self) -> None:
        super().setUp()
        self.events: list[tuple[float, object]] = []
        self.polled = 0.0
        self.offline = False

    def make_service(self, timeout: float = 2.0) -> BridgeService:
        client = BackendClient(Config(self.backend.url, self.token, timeout_seconds=timeout))
        monitor = StatusMonitor(client, clock=lambda: self.now)
        return BridgeService(client, monitor, TimerWaiter(monitor, pause=self.pause, monotonic=lambda: self.now))

    def pause(self, seconds: float) -> None:
        self.assertLess(self.now, DUE + 2 * WAIT_SECONDS, "一直没有返回")
        self.now += seconds
        while self.events and self.events[0][0] <= self.now:
            self.events.pop(0)[1]()
        if self.now - self.polled >= 2:
            self.polled = self.now
            self.monitor.refresh()

    def at(self, seconds: float, action) -> None:
        """距到点还有 seconds 秒时（负数是到点之后）执行。"""
        self.events.append((DUE - seconds, action))

    def set_timer(self) -> dict:
        return self.call("set_wait_timer", context_ref=self.ref(), duration_seconds=90)

    def wait(self) -> dict:
        self.polled = 0.0
        return self.call("wait_for_timer")

    def cut_network(self) -> None:
        self.backend.snapshot_status = 503

    def assert_silent(self, result: dict, status: str) -> None:
        self.assertEqual(result["status"], status)
        self.assertNotIn("speech", result)
        self.assertIn("不要说话", result["message"])


class TimerWaitTest(WaitCase):
    def test_returns_at_due_with_prompt_and_submits_nothing(self) -> None:
        self.set_timer()
        posts, step = len(self.backend.posts), self.backend.session.step
        result = self.wait()
        self.assertEqual(result["status"], "elapsed")
        self.assertEqual(result["speech"], "时间到了。准备好后告诉我。")
        # 不早于到点，也不晚过 1 秒；这时 Backend 还没扫到，计时仍是 scheduled。
        self.assertGreaterEqual(self.now, DUE - 0.001)
        self.assertLess(self.now, DUE + 1)
        self.assertEqual(self.backend.session.timer["status"], "scheduled")
        self.assertEqual((len(self.backend.posts), self.backend.session.step), (posts, step))

    def test_default_speech_without_prompt_never_claims_done(self) -> None:
        self.set_timer()
        original = self.backend.session.snapshot

        def snapshot() -> dict:
            value = original()
            value["guidance"]["completion_prompt"] = ""
            return value

        self.backend.session.snapshot = snapshot
        speech = self.wait()["speech"]
        self.assertEqual(speech, "时间到了，看看这一步好了没有。好了就跟我说。")
        self.assertFalse([word for word in DONE_WORDS if word in speech])

    def test_cancelled_before_due(self) -> None:
        self.set_timer()
        self.at(40, lambda: self.backend.session.cancel_timer())
        self.assert_silent(self.wait(), "cancelled")
        self.assertLess(self.now, DUE - 37)

    def test_step_change_cancels_even_if_new_step_has_its_own_timer(self) -> None:
        def move(new_timer: bool) -> None:
            session = self.backend.session
            old = session.timer
            session.cancel_timer()
            session.phone_confirm()
            if new_timer:
                session.timer = {**old, "timer_id": "second", "step_ref": STEPS[1], "due_at": iso(DUE + 60)}

        for new_timer in (False, True):
            with self.subTest(new_timer=new_timer):
                self.backend.session, self.now, self.events = Session(), DUE - 90, []
                self.set_timer()
                self.at(40, lambda new=new_timer: move(new))
                self.assert_silent(self.wait(), "cancelled")
                self.assertLess(self.now, DUE - 37)

    def test_finished_after_pause_or_new_session_cancels(self) -> None:
        def finish() -> None:
            self.backend.session._finish({})

        def replace() -> None:
            timer = self.backend.session.timer
            self.backend.session = Session()
            self.backend.session.timer = timer

        for name, change in (("finish", finish), ("replace", replace)):
            with self.subTest(change=name):
                self.backend.session, self.now, self.events = Session(), DUE - 90, []
                self.set_timer()
                self.at(60, lambda: self.backend.session._pause({}))
                self.at(40, change)
                self.assert_silent(self.wait(), "cancelled")
                self.assertLess(self.now, DUE - 37)

    def test_pause_does_not_stop_the_clock(self) -> None:
        # Backend 暂停时计时照走，页面也照样显示时间到。继续后会话代数加 1，仍是同一个计时。
        for resume in (False, True):
            with self.subTest(resume=resume):
                self.backend.session, self.now, self.events = Session(), DUE - 90, []
                self.set_timer()
                self.at(60, lambda: self.backend.session._pause({}))
                if resume:
                    self.at(30, lambda: self.backend.session._resume({}))
                self.assertEqual(self.wait()["status"], "elapsed")
                self.assertLess(abs(self.now - DUE), 1)

    def test_extended_or_reset_timer_uses_the_latest_due(self) -> None:
        for change in ({"timer_revision": 2}, {"timer_id": "again"}):
            with self.subTest(change=change):
                self.backend.session, self.now, self.events = Session(), DUE - 90, []
                self.set_timer()
                self.at(30, lambda new=change: self.backend.session.timer.update(due_at=iso(DUE + 60), **new))
                self.assertEqual(self.wait()["status"], "elapsed")
                self.assertGreaterEqual(self.now, DUE + 60 - 0.001)
                self.assertLess(self.now, DUE + 61)

    def test_offline_across_due_still_reminds_without_step_words(self) -> None:
        self.set_timer()
        self.at(20, self.cut_network)
        result = self.wait()
        self.assertEqual(result["status"], "elapsed")
        self.assertLess(abs(self.now - DUE), 1)
        self.assertEqual(result["speech"], "时间到了，请去看一下。")

    def test_offline_right_after_setting_waits_for_an_answer(self) -> None:
        # 设完计时马上断网：手里还是没有计时的旧状态，不能当成已取消。
        self.monitor.refresh()
        self.set_timer()
        self.cut_network()
        self.at(30, lambda: setattr(self.backend, "snapshot_status", 200))
        self.assertEqual(self.wait()["status"], "elapsed")

    def test_state_from_before_the_call_is_not_trusted(self) -> None:
        # 上一个计时已经提醒过，马上又设了一个：后台还没拉到新的，不能按旧的回答。
        self.set_timer()
        self.assertEqual(self.wait()["status"], "elapsed")
        self.backend.session.elapse_timer()
        self.monitor.refresh()
        self.set_timer()
        self.backend.session.timer.update(timer_id="second", due_at=iso(DUE + 60))
        self.assertEqual(self.wait()["status"], "elapsed")
        self.assertGreaterEqual(self.now, DUE + 60 - 0.001)

    def test_no_timer_returns_at_once(self) -> None:
        self.assert_silent(self.wait(), "cancelled")
        self.assertLess(self.now, DUE - 89)

    def test_reminds_once_and_again_only_after_extension(self) -> None:
        self.set_timer()
        self.assertEqual(self.wait()["status"], "elapsed")
        self.assert_silent(self.wait(), "already_handled")
        self.backend.session.elapse_timer()
        self.assert_silent(self.wait(), "already_handled")
        # 到点后又延长（Backend 把计时版本加 1）：到新的时间再提醒一次。
        self.backend.session.timer.update(status="scheduled", timer_revision=2, due_at=iso(DUE + 60))
        self.assertEqual(self.wait()["status"], "elapsed")
        self.assertGreaterEqual(self.now, DUE + 60 - 0.001)

    def test_second_caller_returns_while_first_keeps_waiting(self) -> None:
        self.set_timer()
        second: list[dict] = []
        self.at(50, lambda: second.append(self.call("wait_for_timer")))
        self.assertEqual(self.wait()["status"], "elapsed")
        self.assert_silent(second[0], "already_handled")

    def test_returns_waiting_before_harness_timeout_then_continues(self) -> None:
        tools = json.loads((ROOT / "schemas/cpm-tools.json").read_text(encoding="utf-8"))
        tool = next(t for t in tools["tools"]["custom"]["http"] if t["name"] == "wait_for_timer")
        self.assertEqual(tool["timeoutSeconds"], 3600)
        self.assertLess(WAIT_SECONDS, tool["timeoutSeconds"] - 30)
        self.set_timer()
        self.backend.session.timer["due_at"] = iso(self.now + WAIT_SECONDS + 60)
        start = self.now
        self.assert_silent(self.wait(), "waiting")
        self.assertLess(self.now - start, WAIT_SECONDS + 1)
        self.assertEqual(self.wait()["status"], "elapsed")
        self.assertLess(abs(self.now - start - WAIT_SECONDS - 60), 1)

    def test_harness_gone_releases_the_timer(self) -> None:
        self.set_timer()
        self.polled = 0.0
        gone = lambda: self.now > DUE - 60  # noqa: E731
        self.assertIsNone(self.service.call("wait_for_timer", {}, gone))
        self.assertLess(self.now, DUE - 58)
        # 语音重启后读取上下文会提示再等，再等就能接上。
        self.assertIn("wait_for_timer", self.call("get_cooking_context")["next_step"])
        self.assertEqual(self.wait()["status"], "elapsed")

    def test_log_has_no_identity_or_words(self) -> None:
        self.set_timer()
        with self.assertLogs("nomacook.cam_bridge", logging.INFO) as logs:
            self.wait()
        lines = [line for line in logs.output if "timer wait" in line]
        self.assertEqual([line.rsplit(" ", 1)[1] for line in lines], ["started", "elapsed"])
        self.assertNotIn(self.backend.session.id, "".join(logs.output))
        self.assertNotIn("时间到", "".join(logs.output))


class HintTest(WaitCase):
    def test_setting_a_timer_asks_the_model_to_wait_now(self) -> None:
        values = {"context_ref": self.ref(), "duration_seconds": 90}
        self.assertIn("现在就调用 wait_for_timer", self.call("set_wait_timer", **values)["next_step"])
        # 重放不代表当前状态，要先重新读取，由读取给提示。
        self.assertNotIn("next_step", self.call("set_wait_timer", **values))

    def test_other_actions_have_no_hint(self) -> None:
        self.assertNotIn("next_step", self.call("submit_step_confirmation", context_ref=self.ref()))

    def test_context_hints_only_while_nobody_waits(self) -> None:
        hinted = lambda: "next_step" in self.call("get_cooking_context")  # noqa: E731
        self.assertFalse(hinted())
        self.set_timer()
        self.assertTrue(hinted())
        during: list[bool] = []
        self.at(50, lambda: during.append(hinted()))
        self.wait()
        self.assertEqual(during, [False])
        self.assertFalse(hinted())  # 已经提醒过

    def test_context_hint_covers_timer_that_ran_out_while_voice_was_restarting(self) -> None:
        self.set_timer()
        self.now = DUE + 5
        self.backend.session.elapse_timer()
        self.assertIn("next_step", self.call("get_cooking_context"))
        self.assertEqual(self.wait()["status"], "elapsed")

    def test_no_hint_for_cancelled_timer(self) -> None:
        self.set_timer()
        self.backend.session.cancel_timer()
        self.assertNotIn("next_step", self.call("get_cooking_context"))

    def test_hint_stays_within_result_limit(self) -> None:
        self.backend.session.instructions = ["切" * 6000]
        ref = self.ref()
        self.assertIn("next_step", self.call("set_wait_timer", context_ref=ref, duration_seconds=90))
        result = self.call("get_cooking_context")
        self.assertIn("next_step", result)
        self.assertLessEqual(size(result), MAX_CHARS)


class ServerWaitTest(BridgeCase):
    """真的走 HTTP：等待占一个线程，不挡其他工具；Harness 断开后线程退出。"""

    def setUp(self) -> None:
        super().setUp()
        self.server = build_server(Config(self.backend.url, self.token, listen_port=0))
        threading.Thread(target=self.server.serve_forever, args=(0.02,), daemon=True).start()
        self.addCleanup(self.server.server_close)
        self.addCleanup(self.server.shutdown)
        monitor = self.server.service.monitor
        monitor.active_interval = monitor.idle_interval = 0.1
        monitor.start()
        self.addCleanup(monitor.stop)

    def open(self, tool: str, **values: object) -> http.client.HTTPConnection:
        connection = http.client.HTTPConnection("127.0.0.1", self.server.server_port, timeout=5)
        self.addCleanup(connection.close)
        connection.request("POST", f"/tools/{tool}", body=json.dumps(values))
        return connection

    def post(self, tool: str, **values: object) -> dict:
        connection = self.open(tool, **values)
        try:
            return json.loads(connection.getresponse().read())
        finally:
            connection.close()  # 不留长连接，线程数才数得准

    def set_timer(self, seconds: float) -> None:
        self.post("set_wait_timer", context_ref=self.post("get_cooking_context")["context_ref"], duration_seconds=60)
        due = datetime.now(timezone.utc) + timedelta(seconds=seconds)
        self.backend.session.timer.update(due_at=go_time(due), timer_revision=2)

    def waiting(self) -> bool:
        return "next_step" not in self.post("get_cooking_context")

    def until(self, check) -> bool:
        end = time.monotonic() + 3
        while time.monotonic() < end:
            if check():
                return True
            time.sleep(0.02)
        return False

    def test_other_tools_answer_while_waiting(self) -> None:
        self.set_timer(1.5)
        start = time.monotonic()
        waiting = self.open("wait_for_timer")
        self.assertTrue(self.until(self.waiting))
        self.assertTrue(self.post("pause_cooking", context_ref=self.post("get_cooking_context")["context_ref"])["accepted"])
        self.assertLess(time.monotonic() - start, 1.4)
        self.assertEqual(json.loads(waiting.getresponse().read())["status"], "elapsed")

    def test_waiting_thread_exits_when_harness_disconnects(self) -> None:
        def handlers() -> int:
            return sum("process_request_thread" in thread.name for thread in threading.enumerate())

        self.set_timer(600)
        self.assertTrue(self.until(lambda: handlers() == 0))
        waiting = self.open("wait_for_timer")
        self.assertTrue(self.until(self.waiting))
        self.assertTrue(self.until(lambda: handlers() == 1))
        waiting.close()
        self.assertTrue(self.until(lambda: handlers() == 0))
        self.assertFalse(self.waiting())

    def test_wait_reads_backend_at_once_instead_of_next_poll(self) -> None:
        monitor = self.server.service.monitor
        monitor.active_interval = monitor.idle_interval = 30
        time.sleep(0.3)  # 让后台线程进入 30 秒的间隔
        start = time.monotonic()
        self.assertEqual(self.post("wait_for_timer")["status"], "cancelled")
        self.assertLess(time.monotonic() - start, 2)
