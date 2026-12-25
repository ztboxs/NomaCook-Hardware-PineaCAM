"""屏幕用的 /status、后台拉取频率和触摸按钮。"""

from __future__ import annotations

import http.client
import json
import threading
import time
from datetime import datetime, timedelta, timezone
from unittest import mock

from cam_bridge.backend import BackendClient
from cam_bridge.config import Config
from cam_bridge.errors import BridgeError
from cam_bridge.server import BridgeService, build_server
from cam_bridge.status import StatusMonitor, _epoch
from tests.fake_backend import Session, go_time
from tests.test_bridge import BridgeCase
from tests.test_recovery import SUCCESS_WORDS

# 计时样例的到点时间（tests/fixtures 的 wait_timer.due_at）。
DUE = datetime(2026, 1, 1, tzinfo=timezone.utc).timestamp()
CURRENT = object()


class StatusCase(BridgeCase):
    def setUp(self) -> None:
        super().setUp()
        self.now = DUE - 90
        self.monitor = self.service.monitor

    def make_service(self, timeout: float = 2.0) -> BridgeService:
        client = BackendClient(Config(self.backend.url, self.token, timeout_seconds=timeout))
        return BridgeService(client, StatusMonitor(client, clock=lambda: self.now))

    def status(self) -> dict:
        self.monitor.refresh()
        return self.monitor.status()

    def touch(self, button: str, ref: object = CURRENT) -> dict:
        if ref is CURRENT:
            ref = self.status()["session"]["view_ref"]
        try:
            return self.service.touch(button, {"view_ref": ref})
        except BridgeError as exc:
            result = exc.as_result()
            return {"ok": False, "error_code": exc.code, "message": result["speech"]}

    def actions(self, name: str) -> list[dict]:
        return [body for body in self.backend.posts if body.get("action") == name]


class StatusContentTest(StatusCase):
    def test_active_session_shows_step_and_buttons(self) -> None:
        status = self.status()
        self.assertTrue(status["ok"])
        self.assertIs(status["backend_reachable"], True)
        self.assertIs(status["active"], True)
        session = status["session"]
        self.assertEqual(session["state"], "in_progress")
        self.assertEqual(session["backend_status"], "cooking")
        self.assertEqual(session["dish_id"], "sauteed_broccoli")
        self.assertIsNone(session["dish_name"])
        step = session["step"]
        self.assertEqual((step["index"], step["count"]), (1, 3))
        self.assertEqual(step["title"], "准备食材")
        self.assertEqual(step["instructions"], ["清洗并处理好西兰花，备齐工具。"])
        self.assertEqual(step["completion_prompt"], "准备好后告诉我。")
        self.assertEqual(session["buttons"], ["pause", "confirm"])
        self.assertIsNone(session["timer"])
        self.assertTrue(session["view_ref"].startswith("view-"))
        self.assertEqual(status["last_refresh_at"], "2025-12-31T23:58:30Z")
        self.assertEqual(status["refresh_age_seconds"], 0)

    def test_status_has_no_secret_or_identity(self) -> None:
        raw = json.dumps(self.status(), ensure_ascii=False)
        for secret in (
            "test-device-token",
            self.backend.session.id,
            "Bearer",
            "user",
            "device",
            "binding",
            "plan-",
            "endpoint",
        ):
            self.assertNotIn(secret, raw)

    def test_not_started_paused_and_ended_states(self) -> None:
        cases = (("ready", "not_started", []), ("paused", "paused", ["resume"]))
        for backend_status, state, buttons in cases:
            with self.subTest(status=backend_status):
                self.backend.session.status = backend_status
                session = self.status()["session"]
                self.assertEqual((session["state"], session["buttons"]), (state, buttons))

    def test_same_state_keeps_view_ref_and_change_renews_it(self) -> None:
        first = self.status()["session"]["view_ref"]
        self.assertEqual(self.status()["session"]["view_ref"], first)
        self.backend.session.phone_confirm()
        session = self.status()["session"]
        self.assertNotEqual(session["view_ref"], first)
        self.assertEqual(session["step"]["index"], 2)

    def test_timer_remaining_and_elapsed(self) -> None:
        self.call("set_wait_timer", context_ref=self.ref(), duration_seconds=90)
        timer = self.status()["session"]["timer"]
        self.assertEqual(timer["remaining_seconds"], 90)
        self.assertFalse(timer["elapsed"])
        self.assertTrue(timer["for_current_step"])
        self.now = DUE - 1.5
        self.assertEqual(self.monitor.status()["session"]["timer"]["remaining_seconds"], 2)
        self.now = DUE + 5
        self.assertEqual(self.monitor.status()["session"]["timer"]["remaining_seconds"], 0)
        self.backend.session.elapse_timer()
        timer = self.status()["session"]["timer"]
        self.assertTrue(timer["elapsed"])
        self.assertEqual(timer["remaining_seconds"], 0)

    def test_due_time_with_any_fraction_counts_down(self) -> None:
        # Backend 按毫秒存到点时间，Go 序列化时省掉小数末尾的零：.1Z、.12Z、.123Z、整秒都会出现。
        self.call("set_wait_timer", context_ref=self.ref(), duration_seconds=90)
        start = datetime(2026, 1, 1, tzinfo=timezone.utc)
        wrong = []
        for ms in range(1000):
            text = go_time(start + timedelta(milliseconds=ms))
            if _epoch(text) != DUE + ms / 1000:
                wrong.append(text)
        self.assertEqual(wrong, [])
        for text, left in (("2026-01-01T00:00:00.1Z", 10), ("2026-01-01T08:00:00.123456789+08:00", 10)):
            self.backend.session.timer["due_at"] = text
            self.backend.session.control += 1
            self.now = DUE + 0.1 - 10 + 0.05
            self.assertEqual(self.status()["session"]["timer"]["remaining_seconds"], left, text)
            self.now = DUE + 1
            self.assertEqual(self.monitor.status()["session"]["timer"]["remaining_seconds"], 0, text)

    def test_zone_minutes_up_to_59_are_accepted(self) -> None:
        for text in ("2026-01-01T05:45:00+05:45", "2026-01-01T00:59:00+00:59", "2025-12-31T20:30:00-03:30"):
            self.assertEqual(_epoch(text), DUE, text)

    def test_bad_or_zoneless_time_is_refused(self) -> None:
        for text in (None, 5, "", "Z", "2026-01-01", "2026-01-01T00:00:00", "2026-01-01T00:00:00.1",
                     "2026-01-01T00:00:00.Z", "2026-13-01T00:00:00Z", "2026-01-01T00:00:00.1ZZ", "2026-01-01T00:00:00Z\n",
                     "2026-01-01T00:00:00+00:60", "2026-01-01T00:00:00+01:99", "2026-01-01T00:00:00-08:60"):
            with self.subTest(text=text):
                self.assertIsNone(_epoch(text))

    def test_cancelled_timer_leaves_the_screen(self) -> None:
        # 到点前取消：Backend 标 cancelled。到点后取消：仍是 elapsed，只有 reminder_active 变 false。
        for elapsed in (False, True):
            with self.subTest(elapsed=elapsed):
                self.backend.session.timer = None
                self.call("set_wait_timer", context_ref=self.ref(), duration_seconds=90)
                if elapsed:
                    self.backend.session.elapse_timer()
                self.assertIsNotNone(self.status()["session"]["timer"])
                self.backend.session.cancel_timer()
                self.assertIsNone(self.status()["session"]["timer"])

    def test_finished_session_is_reported_after_assignment_ends(self) -> None:
        for finish, expected in (("phone_finish", "stopped"), ("complete", "completed")):
            with self.subTest(finish=finish):
                self.backend.session = Session()
                self.status()
                if finish == "phone_finish":
                    self.backend.session._finish({})
                else:
                    self.backend.session.step = 2
                    self.backend.session.phone_confirm()
                status = self.status()
                self.assertIs(status["active"], False)
                self.assertIsNone(status["session"])
                self.assertEqual(status["ended"]["state"], expected)
                self.assertEqual(status["ended"]["stage_count"], 3)

    def test_ref_ties_ended_to_the_session_it_was(self) -> None:
        # 页面靠它认是不是同一单；是摘要，不是会话 ID。
        first = self.status()["session"]["ref"]
        self.assertEqual(self.status()["session"]["ref"], first)
        self.assertNotIn(self.backend.session.id, first)
        restarted = self.make_service().monitor  # Bridge 重启：还是同一单，代号不变
        restarted.refresh()
        self.assertEqual(restarted.status()["session"]["ref"], first)
        self.backend.session._finish({})
        self.assertEqual(self.status()["ended"]["ref"], first)

    def test_refresh_numbers_tell_when_a_read_began(self) -> None:
        # 页面靠它认「打开之后」成功读到过没有：编号在开始拉的时候给，失败的不算。
        self.assertEqual([self.monitor.status()[k] for k in ("refresh_started", "refresh_ok")], [0, 0])
        self.status()
        self.backend.snapshot_status = 503
        status = self.status()
        self.assertEqual([status[k] for k in ("refresh_started", "refresh_ok")], [2, 1])
        self.backend.snapshot_status = 200
        self.assertEqual(self.status()["refresh_ok"], 3)

    def test_ended_without_final_snapshot_says_ended(self) -> None:
        self.status()
        self.backend.session._finish({})
        self.backend.snapshot_status = 503
        self.assertEqual(self.status()["ended"]["state"], "ended")

    def test_new_session_clears_ended(self) -> None:
        self.status()
        self.backend.session._finish({})
        self.assertIsNotNone(self.status()["ended"])
        self.backend.session = Session()
        status = self.status()
        self.assertIsNone(status["ended"])
        self.assertIs(status["active"], True)

    def test_no_session(self) -> None:
        self.backend.session = None
        status = self.status()
        self.assertIs(status["active"], False)
        self.assertIsNone(status["session"])
        self.assertIsNone(status["ended"])
        self.assertIs(status["backend_reachable"], True)

    def test_backend_failure_keeps_last_state_and_marks_unreachable(self) -> None:
        first = self.status()
        self.backend.close()
        self.now += 7
        status = self.status()
        self.assertIs(status["backend_reachable"], False)
        self.assertEqual(status["session"]["step"]["title"], "准备食材")
        self.assertEqual(status["last_refresh_at"], first["last_refresh_at"])
        self.assertEqual(status["refresh_age_seconds"], 7)

    def test_bad_snapshot_marks_unreachable_without_raising(self) -> None:
        first = self.status()
        good = self.backend.session.snapshot
        self.backend.session.snapshot = lambda: {k: v for k, v in good().items() if k != "goal_graph"}  # type: ignore[method-assign]
        self.now += 7
        status = self.status()
        self.assertIs(status["backend_reachable"], False)
        self.assertEqual(status["last_refresh_at"], first["last_refresh_at"])
        self.assertEqual(status["session"]["step"]["title"], "准备食材")
        self.backend.session.snapshot = good  # type: ignore[method-assign]
        self.assertIs(self.status()["backend_reachable"], True)

    def test_before_first_refresh_reachability_is_unknown(self) -> None:
        status = self.monitor.status()
        self.assertIsNone(status["backend_reachable"])
        self.assertIsNone(status["last_refresh_at"])


class PollingTest(StatusCase):
    def assignment_reads(self) -> int:
        return sum(1 for path, body, _ in self.backend.calls if path.endswith("/current"))

    def test_interval_follows_session(self) -> None:
        self.assertEqual(self.monitor.interval(), 15.0)
        self.monitor.refresh()
        self.assertEqual(self.monitor.interval(), 2.0)
        self.assertEqual(self.monitor.status()["poll_seconds"], 2.0)
        self.backend.session = None
        self.monitor.refresh()
        self.assertEqual(self.monitor.interval(), 15.0)
        self.assertEqual(self.monitor.status()["poll_seconds"], 15.0)

    def test_thread_polls_fast_with_session_and_slow_without(self) -> None:
        client = self.service.client
        monitor = StatusMonitor(client, active_interval=0.05, idle_interval=5)
        monitor.start()
        self.addCleanup(monitor.stop)
        time.sleep(0.6)
        fast = self.assignment_reads()
        self.assertGreaterEqual(fast, 6)
        self.backend.session = None
        time.sleep(0.2)
        settled = self.assignment_reads()
        time.sleep(0.6)
        self.assertEqual(self.assignment_reads(), settled)

    def test_open_page_finds_new_session_quickly(self) -> None:
        # 没有会话时页面开着：最多 2 秒发现新的一单；页面关了回到 15 秒。
        now = [100.0]
        self.backend.session = None
        self.monitor.refresh()
        self.assertEqual((self.monitor.interval(), self.monitor.page_ready()), (15.0, None))
        with mock.patch("cam_bridge.status.time.monotonic", lambda: now[0]):
            self.monitor.page_seen(True)
            self.assertEqual((self.monitor.interval(), self.monitor.page_ready()), (2.0, True))
            self.assertEqual(self.monitor.status()["poll_seconds"], 2.0)
            self.monitor.page_seen(False)
            self.assertIs(self.monitor.page_ready(), False)
            now[0] += 6.0
            self.assertEqual((self.monitor.interval(), self.monitor.page_ready()), (15.0, None))

    def test_bad_snapshot_does_not_stop_polling(self) -> None:
        monitor = StatusMonitor(self.service.client, active_interval=0.05, idle_interval=0.05)
        monitor.start()
        self.addCleanup(monitor.stop)
        time.sleep(0.2)
        good = self.backend.session.snapshot
        self.backend.session.snapshot = lambda: {k: v for k, v in good().items() if k != "goal_graph"}  # type: ignore[method-assign]
        time.sleep(0.3)
        self.assertIs(monitor.status()["backend_reachable"], False)
        self.backend.session.snapshot = good  # type: ignore[method-assign]
        before = self.assignment_reads()
        time.sleep(0.3)
        self.assertGreater(self.assignment_reads(), before)
        self.assertIs(monitor.status()["backend_reachable"], True)

    def test_wake_polls_immediately(self) -> None:
        monitor = StatusMonitor(self.service.client, active_interval=5, idle_interval=5)
        monitor.start()
        self.addCleanup(monitor.stop)
        time.sleep(0.3)
        before = self.assignment_reads()
        monitor.wake()
        time.sleep(0.3)
        self.assertEqual(self.assignment_reads(), before + 1)

    def test_voice_action_wakes_monitor(self) -> None:
        woke = threading.Event()
        self.monitor.wake = woke.set  # type: ignore[method-assign]
        self.call("pause_cooking", context_ref=self.ref())
        self.assertTrue(woke.is_set())

    def test_status_poll_does_not_consume_previous_action(self) -> None:
        """后台拉取不能替模型读掉“刚才的动作结果未知”。"""
        self.backend.reply_delay = 3
        self.service = self.make_service(timeout=0.5)
        self.monitor = self.service.monitor
        ref = self.ref()
        self.assertEqual(
            self.fails("pause_cooking", context_ref=ref).code, "ACTION_RESULT_UNKNOWN"
        )
        self.backend.wait_idle(5)
        self.backend.reply_delay = 0
        self.status()
        self.assertIn("previous_action", self.call("get_cooking_context"))

    def test_status_poll_keeps_model_refs_valid(self) -> None:
        ref = self.ref()
        for _ in range(MAX_POLLS):
            self.status()
        self.assertTrue(self.call("pause_cooking", context_ref=ref)["accepted"])


MAX_POLLS = 20


class TouchTest(StatusCase):
    def test_confirm_uses_same_path_with_touch_turn(self) -> None:
        snapshot = self.backend.session.snapshot()
        result = self.touch("confirm")
        self.assertEqual(result["ok"], True)
        self.assertTrue(result["accepted"])
        self.assertFalse(result["replayed"])
        self.assertEqual(result["action"], "confirm_stage")
        self.assertEqual(result["message"], "已确认当前步骤。")
        self.assertEqual(self.backend.session.step, 1)
        (body,) = self.actions("confirm_stage")
        self.assertEqual(body["confirmation"], "explicit")
        self.assertTrue(body["input_turn_ref"].startswith("touch-"))
        self.assertTrue(body["request_id"].startswith("cam-"))
        self.assertEqual(body["session_generation"], snapshot["session_generation"])
        self.assertEqual(body["base_world_model_version"], snapshot["world_model_version"])
        self.assertEqual(body["base_goal_graph_version"], snapshot["goal_graph_version"])
        self.assertEqual(body["base_control_revision"], snapshot["control_revision"])
        self.assertEqual(body["payload"], {"focus_goal_id": "prepare", "stage_revision": 0})

    def test_previous_goes_back_one_step_on_the_same_path(self) -> None:
        self.assertEqual(self.status()["session"]["buttons"], ["pause", "confirm"])  # 第一步没有上一步
        self.touch("confirm")
        self.touch("confirm")
        self.assertEqual(self.status()["session"]["buttons"], ["previous", "pause", "confirm"])
        snapshot = self.backend.session.snapshot()
        result = self.touch("previous")
        self.assertTrue(result["ok"])
        self.assertEqual(result["action"], "correct_stage")
        self.assertEqual(self.backend.session.step, 1)
        (body,) = self.actions("correct_stage")
        self.assertEqual(body["confirmation"], "explicit")
        self.assertTrue(body["input_turn_ref"].startswith("touch-"))
        self.assertEqual(body["base_control_revision"], snapshot["control_revision"])
        nodes = [node["goal_id"] for node in snapshot["goal_graph"]["nodes"]]
        self.assertEqual(
            body["payload"], {"focus_goal_id": nodes[2], "stage_revision": 2, "target_goal_id": nodes[1]}
        )

    def test_previous_is_refused_when_it_cannot_apply(self) -> None:
        # 第一步：没有目标，不发给 Backend。
        self.assertFalse(self.touch("previous")["ok"])
        self.touch("confirm")
        ref = self.status()["session"]["view_ref"]
        self.assertEqual(self.actions("correct_stage"), [])
        # 屏幕显示第 2 步，手机上已经到第 3 步：不会退错步。
        self.backend.session.phone_confirm()
        self.assertFalse(self.touch("previous", ref)["ok"])
        self.assertEqual(self.backend.session.step, 2)
        # 菜谱里排在前面、但还没做过的步骤不能当目标。
        good = self.backend.session.snapshot
        for state, shown in (("pending", False), ("active", True)):
            self.backend.session.control += 1
            snapshot = good()
            snapshot["goal_graph"]["nodes"][1]["state"] = state
            self.backend.session.snapshot = lambda value=snapshot: value  # type: ignore[method-assign]
            self.assertIs("previous" in self.status()["session"]["buttons"], shown, state)
        self.backend.session.snapshot = good  # type: ignore[method-assign]
        # 暂停时只有继续。
        self.backend.session.status = "paused"
        self.assertEqual(self.status()["session"]["buttons"], ["resume"])

    def test_each_touch_gets_new_ids(self) -> None:
        self.touch("pause")
        self.touch("resume")
        pause, resume = self.actions("pause") + self.actions("resume")
        self.assertNotEqual(pause["request_id"], resume["request_id"])
        self.assertNotEqual(pause["input_turn_ref"], resume["input_turn_ref"])
        self.assertEqual(pause["confirmation"], "none")
        self.assertEqual(self.backend.session.status, "cooking")

    def test_confirm_after_timer_elapsed_retries_once_with_touch_turn(self) -> None:
        self.call("set_wait_timer", context_ref=self.ref(), duration_seconds=10)
        ref = self.status()["session"]["view_ref"]
        self.backend.session.elapse_timer()
        result = self.touch("confirm", ref)
        self.assertTrue(result["accepted"])
        self.assertEqual(self.backend.session.step, 1)
        first, retry = self.actions("confirm_stage")
        self.assertTrue(retry["input_turn_ref"].startswith("touch-"))
        self.assertNotEqual(first["input_turn_ref"], retry["input_turn_ref"])
        self.assertNotEqual(first["request_id"], retry["request_id"])

    def test_step_changed_elsewhere_is_not_confirmed_again(self) -> None:
        """屏幕显示第 1 步时用户点了，但语音或手机已经确认过：不提交，如实说明。"""
        ref = self.status()["session"]["view_ref"]
        self.backend.session.phone_confirm()
        result = self.touch("confirm", ref)
        self.assertFalse(result["ok"])
        self.assertEqual(result["error_code"], "REVISION_CONFLICT")
        self.assertIn("没有提交", result["message"])
        self.assertIn("第2步", result["message"])
        self.assertEqual(self.backend.session.step, 1)
        self.assertEqual(len(self.actions("confirm_stage")), 1)
        for word in SUCCESS_WORDS:
            self.assertNotIn(word, result["message"])

    def test_resumed_on_phone_is_not_resubmitted(self) -> None:
        ref = self.status()["session"]["view_ref"]
        self.backend.session.phone_pause_resume()
        result = self.touch("confirm", ref)
        self.assertFalse(result["ok"])
        self.assertIn("做菜刚刚继续过", result["message"])
        self.assertEqual(len(self.actions("confirm_stage")), 1)
        self.assertEqual(self.backend.session.step, 0)

    def test_paused_confirm_fails_honestly(self) -> None:
        self.backend.session.status = "paused"
        result = self.touch("confirm")
        self.assertFalse(result["ok"])
        self.assertEqual(result["error_code"], "SESSION_NOT_ACTIVE")
        self.assertIn("没有提交", result["message"])
        self.assertIn("暂停", result["message"])

    def test_unknown_result_is_not_success(self) -> None:
        self.service = self.make_service(timeout=0.5)
        self.monitor = self.service.monitor
        self.backend.reply_delay = 3
        result = self.touch("pause")
        self.backend.wait_idle(5)
        self.assertFalse(result["ok"])
        self.assertEqual(result["error_code"], "ACTION_RESULT_UNKNOWN")
        self.assertIn("不确定", result["message"])
        self.assertEqual(len(self.actions("pause")), 1)

    def test_unknown_view_is_not_submitted(self) -> None:
        self.status()
        for ref in ("view-missing", None, 3):
            with self.subTest(ref=ref):
                result = self.touch("confirm", ref)
                self.assertEqual(result["error_code"], "VIEW_STALE")
        self.assertEqual(self.backend.posts, [])

    def test_no_session_view_is_not_submitted(self) -> None:
        ref = self.status()["session"]["view_ref"]
        self.backend.session._finish({})
        self.status()
        self.assertEqual(self.touch("confirm", ref)["error_code"], "VIEW_STALE")
        self.assertEqual(self.actions("confirm_stage"), [])

    def test_second_touch_while_busy_is_refused(self) -> None:
        ref = self.status()["session"]["view_ref"]
        self.backend.reply_delay = 0.5
        first: dict = {}
        worker = threading.Thread(target=lambda: first.update(self.touch("pause", ref)))
        worker.start()
        time.sleep(0.2)
        second = self.touch("confirm", ref)
        worker.join()
        self.assertEqual(second["error_code"], "TOUCH_BUSY")
        self.assertTrue(first["accepted"])
        self.assertEqual(self.actions("confirm_stage"), [])

    def test_stale_view_after_phone_resume_keeps_new_voice_ref(self) -> None:
        old = self.status()["session"]["view_ref"]
        self.backend.session.phone_pause_resume()
        voice = self.ref()  # 语音读到继续之后的新一代引用
        result = self.touch("confirm", old)
        self.assertFalse(result["ok"])
        self.assertIn("做菜刚刚继续过", result["message"])
        self.assertEqual(self.actions("confirm_stage"), [])
        self.assertTrue(self.call("submit_step_confirmation", context_ref=voice)["accepted"])
        self.assertEqual(self.backend.session.step, 1)

    def held_poll(self) -> tuple[threading.Thread, threading.Event]:
        """后台拉取已经读到旧状态，但晚一点才登记（读取和登记之间被别的线程插队）。"""
        client = self.service.client
        real = client.read_session
        release, read = threading.Event(), threading.Event()

        def slow(deadline: float):  # noqa: ANN202
            found = real(deadline)
            read.set()
            release.wait(5)
            return found

        client.read_session = slow  # type: ignore[method-assign]
        worker = threading.Thread(target=self.monitor.refresh)
        worker.start()
        self.assertTrue(read.wait(5))
        return worker, release

    def test_late_poll_of_older_generation_keeps_voice_ref(self) -> None:
        self.status()
        worker, release = self.held_poll()
        self.backend.session.phone_pause_resume()
        self.service.client.read_session = type(self.service.client).read_session.__get__(self.service.client)  # type: ignore[method-assign]
        voice = self.ref()  # 语音读到继续之后的新一代引用
        release.set()
        worker.join()
        result = self.touch("confirm", self.monitor.status()["session"]["view_ref"])
        self.assertFalse(result["ok"])
        self.assertIn("做菜刚刚继续过", result["message"])
        self.assertEqual(self.actions("confirm_stage"), [])
        self.assertTrue(self.call("submit_step_confirmation", context_ref=voice)["accepted"])

    def test_late_poll_of_older_session_keeps_voice_ref(self) -> None:
        self.status()
        worker, release = self.held_poll()
        self.backend.session = Session()
        self.service.client.read_session = type(self.service.client).read_session.__get__(self.service.client)  # type: ignore[method-assign]
        voice = self.ref()
        release.set()
        worker.join()
        result = self.touch("confirm", self.monitor.status()["session"]["view_ref"])
        self.assertFalse(result["ok"])
        self.assertEqual(self.actions("confirm_stage"), [])
        self.assertTrue(self.call("pause_cooking", context_ref=voice)["accepted"])

    def hold(self, name: str, work) -> tuple[threading.Thread, threading.Event]:  # noqa: ANN001
        """让 client.<name> 先完成请求，再停住，直到放行（模拟结果晚到）。"""
        client = self.service.client
        real = getattr(client, name)
        release, done = threading.Event(), threading.Event()

        def slow(*args, **kwargs):  # noqa: ANN002, ANN003, ANN202
            found = real(*args, **kwargs)
            done.set()
            release.wait(5)
            return found

        setattr(client, name, slow)
        worker = threading.Thread(target=work)
        worker.start()
        self.assertTrue(done.wait(5))
        setattr(client, name, real)
        return worker, release

    def test_late_empty_read_keeps_new_session_ref(self) -> None:
        # 语音读到“没有会话”，结果晚到；这期间手机开了新会话，语音已拿到新引用。
        self.backend.session = None
        worker, release = self.hold("read_session", lambda: self.call("get_cooking_context"))
        self.backend.session = Session()
        voice = self.ref()
        release.set()
        worker.join()
        self.assertTrue(self.call("pause_cooking", context_ref=voice)["accepted"])

    def test_late_action_receipt_of_older_session_keeps_new_ref(self) -> None:
        # 旧会话的暂停回执晚到；这期间换了新会话，语音已拿到新引用。
        old = self.ref()
        worker, release = self.hold("_send", lambda: self.call("pause_cooking", context_ref=old))
        self.backend.session = Session()
        voice = self.ref()
        release.set()
        worker.join()
        self.assertTrue(self.call("pause_cooking", context_ref=voice)["accepted"])

    def test_stale_view_of_older_session_keeps_voice_ref(self) -> None:
        old = self.status()["session"]["view_ref"]
        self.backend.session = Session()
        voice = self.ref()
        result = self.touch("confirm", old)
        self.assertFalse(result["ok"])
        self.assertEqual(self.actions("confirm_stage"), [])
        self.assertTrue(self.call("pause_cooking", context_ref=voice)["accepted"])

    def test_touch_does_not_invalidate_model_ref(self) -> None:
        ref = self.ref()
        self.touch("pause")
        # 模型手里的引用已经过期，按冲突规则处理而不是 CONTEXT_REQUIRED。
        error = self.fails("resume_cooking", context_ref=ref)
        self.assertNotEqual(error.code, "CONTEXT_REQUIRED")


class StatusServerTest(StatusCase):
    def setUp(self) -> None:
        super().setUp()
        server = build_server(Config(self.backend.url, self.token, listen_port=0))
        threading.Thread(target=server.serve_forever, args=(0.02,), daemon=True).start()
        self.addCleanup(server.server_close)
        self.addCleanup(server.shutdown)
        self.monitor = server.service.monitor  # type: ignore[attr-defined]
        self.port = server.server_port

    def request(self, method: str, path: str, body: bytes | None = None) -> tuple[int, dict]:
        connection = http.client.HTTPConnection("127.0.0.1", self.port, timeout=5)
        self.addCleanup(connection.close)
        connection.request(method, path, body=body)
        response = connection.getresponse()
        return response.status, json.loads(response.read())

    def test_status_and_touch_over_http(self) -> None:
        self.monitor.refresh()
        code, status = self.request("GET", "/status")
        self.assertEqual(code, 200)
        ref = status["session"]["view_ref"]
        body = json.dumps({"view_ref": ref}).encode()
        code, result = self.request("POST", "/touch/confirm", body)
        self.assertEqual(code, 200)
        self.assertTrue(result["accepted"])
        self.assertEqual(self.backend.session.step, 1)
        self.assertEqual(set(result), {"ok", "accepted", "action", "replayed", "message"})

    def test_failed_touch_returns_one_message(self) -> None:
        self.monitor.refresh()
        _, status = self.request("GET", "/status")
        self.backend.session.phone_confirm()
        body = json.dumps({"view_ref": status["session"]["view_ref"]}).encode()
        _, result = self.request("POST", "/touch/confirm", body)
        self.assertEqual(set(result), {"ok", "error_code", "retryable", "message"})
        self.assertFalse(result["ok"])
        self.assertIn("没有提交", result["message"])

    def test_only_three_buttons(self) -> None:
        for button in ("finish", "correct", "observe", "", "confirm/x"):
            with self.subTest(button=button):
                code, result = self.request("POST", f"/touch/{button}", b"{}")
                self.assertEqual(code, 404)
                self.assertFalse(result["ok"])
        self.assertEqual(self.backend.posts, [])

    def test_bad_touch_body(self) -> None:
        for body in (b"[]", b"{", b"\xff"):
            with self.subTest(body=body):
                code, result = self.request("POST", "/touch/pause", body)
                self.assertEqual(code, 200)
                self.assertFalse(result["ok"])
        self.assertEqual(self.backend.posts, [])
