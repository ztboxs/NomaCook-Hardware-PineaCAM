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
from cam_bridge.errors import BridgeError
from cam_bridge.server import BridgeService, build_server
from cam_bridge.status import StatusMonitor
from cam_bridge.timer_wait import TimerWaiter, remaining_speech
from tests.fake_backend import STEPS, Session, go_time
from tests.test_bridge import MAX_CHARS, BridgeCase, size
from tests.test_status import DUE, StatusCase

ONLINE = "时间到了，请看一下锅里。"
OFFLINE = "时间到了，请去看一下。"
EARLY = "计时还没到，这一步确定已经做完了吗？"
AFTER = "请问这一步做完了吗？"
HARNESS_TIMEOUT = 120  # 预装 Harness 1.1.13 实测：timeoutSeconds 大于它，整个工具被跳过
# Backend 4cef12e 自带菜谱的原文（docs/catalog/bundled-recipes-73f6e8c.json）。
CLAIMS_DONE = "菜已装盘，热源关闭已由你明确确认。 请检查后明确告诉我“这一步完成了”；未完成或不确定请直接说明。"


def iso(seconds: float) -> str:
    return go_time(datetime.fromtimestamp(seconds, timezone.utc))


class WaitCase(StatusCase):
    """等待里每停一次，时钟就往前走，每 2 秒拉一次 Backend，和板上的后台线程一样。"""

    def setUp(self) -> None:
        super().setUp()
        self.events: list[tuple[float, object]] = []
        self.polled = 0.0
        self.polling = True

    def make_service(self, timeout: float = 2.0) -> BridgeService:
        client = BackendClient(Config(self.backend.url, self.token, timeout_seconds=timeout))
        monitor = StatusMonitor(client, clock=lambda: self.now)
        return BridgeService(client, monitor, TimerWaiter(monitor, pause=self.pause, monotonic=lambda: self.now))

    def pause(self, seconds: float) -> None:
        self.assertLess(self.now, DUE + 1000, "一直没有返回")
        self.now += seconds
        while self.events and self.events[0][0] <= self.now:
            self.events.pop(0)[1]()
        if self.polling and self.now - self.polled >= 2:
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

    def restore_network(self) -> None:
        self.backend.snapshot_status = 200

    def fresh(self) -> Session:
        """换一个新会话，时钟回到到点前 90 秒。"""
        self.backend.session, self.now, self.events, self.polling = Session(), DUE - 90, [], True
        self.restore_network()
        return self.backend.session

    def change_unseen(self, change) -> None:  # noqa: ANN001
        """到点前 1 秒手机上改了状态，后台拉取还没赶上。"""
        self.at(1.5, lambda: setattr(self, "polling", False))
        self.at(1, change)

    def assert_reminded(self, result: dict, at: float, speech: str) -> None:
        self.assertEqual((result["status"], result.get("speech")), ("elapsed", speech))
        self.assertGreaterEqual(self.now, at - 0.001)
        self.assertLess(self.now, at + 0.1)

    def assert_silent(self, result: dict, status: str) -> None:
        self.assertEqual(result["status"], status)
        self.assertNotIn("speech", result)
        self.assertIn("不要说话", result["message"])


class TimerWaitTest(WaitCase):
    def test_returns_at_due_and_submits_nothing(self) -> None:
        self.set_timer()
        posts, step = len(self.backend.posts), self.backend.session.step
        result = self.wait()
        # 这时 Backend 还没扫到，计时仍是 scheduled。
        self.assert_reminded(result, DUE, ONLINE)
        self.assertEqual(self.backend.session.timer["status"], "scheduled")
        self.assertEqual((len(self.backend.posts), self.backend.session.step), (posts, step))

    def test_speech_never_repeats_the_recipe_prompt(self) -> None:
        for online in (True, False):
            with self.subTest(online=online):
                session = self.fresh()
                original = session.snapshot

                def snapshot(original=original) -> dict:  # noqa: ANN001
                    value = original()
                    value["guidance"]["completion_prompt"] = CLAIMS_DONE
                    return value

                session.snapshot = snapshot
                self.set_timer()
                if not online:
                    self.at(20, self.cut_network)
                result = self.wait()
                self.assertEqual(result["speech"], ONLINE if online else OFFLINE)
                self.assertNotIn("装盘", json.dumps(result, ensure_ascii=False))
                self.assertIn("不要补充", result["message"])

    def test_change_just_before_due_is_checked_at_due(self) -> None:
        def step() -> None:
            self.backend.session.cancel_timer()
            self.backend.session.phone_confirm()

        def replace() -> None:
            self.backend.session = Session()

        changes = {
            "cancel": lambda: self.backend.session.cancel_timer(),
            "step": step,
            "finish": lambda: self.backend.session._finish({}),
            "replace": replace,
        }
        for name, change in changes.items():
            with self.subTest(change=name):
                self.fresh()
                self.set_timer()
                self.change_unseen(change)
                self.assert_silent(self.wait(), "cancelled")

    def test_extension_just_before_due_keeps_waiting(self) -> None:
        self.set_timer()

        def extend() -> None:
            self.backend.session.timer.update(due_at=iso(DUE + 20), timer_revision=2)
            self.backend.session.control += 1

        self.change_unseen(extend)
        self.at(-10, lambda: setattr(self, "polling", True))
        self.assert_reminded(self.wait(), DUE + 20, ONLINE)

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
                self.at(30, lambda new=change: self.backend.session.timer.update(due_at=iso(DUE + 20), **new))
                self.assertEqual(self.wait()["status"], "elapsed")
                self.assertGreaterEqual(self.now, DUE + 20 - 0.001)
                self.assertLess(self.now, DUE + 21)

    def test_offline_across_due_still_reminds_without_step_words(self) -> None:
        self.set_timer()
        self.at(20, self.cut_network)
        self.assert_reminded(self.wait(), DUE, OFFLINE)

    def test_offline_right_after_setting_still_reminds_on_time(self) -> None:
        # 后台上一次读到的还没有计时；设置成功后马上断网，到点后 15 秒才恢复。
        self.monitor.refresh()
        self.set_timer()
        self.cut_network()
        self.at(-15, self.restore_network)
        self.assert_reminded(self.wait(), DUE, OFFLINE)

    def test_offline_after_resetting_does_not_mistake_the_old_timer(self) -> None:
        # 旧计时提醒过；重设后只有语音读到了新计时，随即断网。
        self.set_timer()
        self.assertEqual(self.wait()["status"], "elapsed")
        self.backend.session.elapse_timer()
        self.monitor.refresh()
        self.backend.session.next_due = iso(DUE + 60)
        self.set_timer()
        self.call("get_cooking_context")
        self.cut_network()
        self.at(-75, self.restore_network)
        self.assert_reminded(self.wait(), DUE + 60, OFFLINE)

    def test_late_old_read_does_not_hide_the_new_timer(self) -> None:
        # 后台在设计时之前就开始读，设置成功之后才读完：不能盖掉设置返回的新状态。
        original = self.service.client.read_session

        def slow(deadline: float):  # noqa: ANN202
            found = original(deadline)
            self.service.client.read_session = original
            self.set_timer()
            self.cut_network()
            return found

        self.service.client.read_session = slow
        self.monitor.refresh()
        self.assert_reminded(self.wait(), DUE, OFFLINE)

    def phone_timer(self) -> None:
        """手机上设的计时，Bridge 还没读到。"""
        self.backend.session.timer = {
            "status": "scheduled", "step_ref": STEPS[0], "due_at": iso(DUE), "timer_id": "a", "timer_revision": 1,
        }

    def test_timer_seen_only_by_the_model_read_survives_going_offline(self) -> None:
        self.monitor.refresh()
        self.phone_timer()
        self.assertIn("next_step", self.call("get_cooking_context"))
        self.cut_network()
        self.assert_reminded(self.wait(), DUE, OFFLINE)

    def test_later_state_wins_over_a_read_that_arrives_late(self) -> None:
        # 后台读得晚、但读到的是设计时之前的内容：控制版本小，不能盖掉。换了会话就不比版本。
        client = self.service.client
        old = client.read_session(time.monotonic() + 2)
        self.set_timer()
        client.record(client.next_read(), client.state_of(old[1], old[0]), old[1])
        self.assertIsNotNone(client.known().snapshot["wait_timer"])
        self.fresh()
        new = client.read_session(time.monotonic() + 2)
        client.record(client.next_read(), client.state_of(new[1], new[0]), new[1])
        self.assertEqual(client.known().state.session_id, self.backend.session.id)

    def test_one_place_while_nothing_is_read_yet(self) -> None:
        self.phone_timer()
        self.cut_network()
        self.at(60, lambda: setattr(self, "polling", False))
        seen: list[dict] = []

        def ask() -> None:
            self.restore_network()
            seen.extend([self.call("get_cooking_context"), self.call("wait_for_timer")])

        self.at(50, ask)
        self.assert_silent(self.wait(), "already_handled")
        self.assertNotIn("next_step", seen[0])
        self.assert_reminded(seen[1], DUE, ONLINE)

    def test_offline_without_any_known_timer_waits_for_an_answer(self) -> None:
        # Bridge 刚启动就断网：不知道有没有计时，不能当成已取消。
        self.phone_timer()
        self.cut_network()
        self.at(30, self.restore_network)
        self.assert_reminded(self.wait(), DUE, ONLINE)

    def test_state_from_before_the_call_is_not_trusted(self) -> None:
        # 上一个计时已经提醒过，马上又设了一个：后台还没拉到新的，不能按旧的回答。
        self.set_timer()
        self.assertEqual(self.wait()["status"], "elapsed")
        self.backend.session.elapse_timer()
        self.monitor.refresh()
        self.backend.session.next_due = iso(DUE + 60)
        self.set_timer()
        self.assert_reminded(self.wait(), DUE + 60, ONLINE)

    def test_no_timer_returns_at_once(self) -> None:
        self.assert_silent(self.wait(), "cancelled")
        self.assertLess(self.now, DUE - 89)

    def test_reminds_once_and_again_only_after_extension(self) -> None:
        self.set_timer()
        self.assertEqual(self.wait()["status"], "elapsed")
        self.assert_silent(self.wait(), "already_handled")
        self.backend.session.elapse_timer()
        self.assert_silent(self.wait(), "already_handled")
        self.assertLess(self.now, DUE + 5)  # 联网时马上回答，不挂到时限
        # 到点后又延长（Backend 把计时版本加 1）：到新的时间再提醒一次。
        self.backend.session.timer.update(status="scheduled", timer_revision=2, due_at=iso(DUE + 60))
        self.assertEqual(self.wait()["status"], "elapsed")
        self.assertGreaterEqual(self.now, DUE + 60 - 0.001)

    def overlap(self, seconds: float) -> tuple[dict, dict]:
        """到点前 seconds 秒又来一个等待请求。返回 (旧的, 新的) 两个结果。"""
        newer: list[dict] = []
        self.at(seconds, lambda: newer.append(self.call("wait_for_timer")))
        older = self.wait()
        return older, newer[0]

    def test_only_the_newest_request_reminds(self) -> None:
        for online in (True, False):
            with self.subTest(online=online):
                self.fresh()
                self.set_timer()
                if not online:
                    self.at(60, self.cut_network)
                older, newer = self.overlap(50)
                self.assertEqual((newer["status"], newer["speech"]), ("elapsed", ONLINE if online else OFFLINE))
                self.assert_silent(older, "already_handled")

    def test_request_arriving_during_the_check_takes_over(self) -> None:
        self.set_timer()
        client, waiter, newer = self.service.client, self.service.waiter, []
        original = client.read_session

        def read(deadline: float):  # noqa: ANN202
            if self.now >= DUE - 0.001 and not newer:
                newer.append(None)
                old = waiter._owner
                threads.append(threading.Thread(target=lambda: newer.__setitem__(0, self.call("wait_for_timer"))))
                threads[0].start()
                while waiter._owner is old:
                    time.sleep(0.001)
            return original(deadline)

        threads: list[threading.Thread] = []
        client.read_session = read
        older = self.wait()
        threads[0].join(3)
        # 前一次核对很快就结束：后来的接着自己核对，仍说联网的那句。
        self.assertEqual((newer[0]["status"], newer[0]["speech"]), ("elapsed", ONLINE))
        self.assert_silent(older, "already_handled")

    def test_at_most_one_unfinished_check(self) -> None:
        self.set_timer()
        waiter, client = self.service.waiter, self.service.client
        original, release = client.read_session, threading.Event()
        self.addCleanup(release.set)

        def hang(deadline: float):  # noqa: ANN202
            release.wait(10)
            return original(time.monotonic() + 2)

        def checks() -> int:
            return sum(thread.name == "timer-check" for thread in threading.enumerate())

        client.read_session = hang
        self.now, self.polling = DUE, False
        start = time.monotonic()
        self.assertFalse(waiter._check())
        self.assertFalse(waiter._check())
        self.assertEqual(self.wait()["speech"], OFFLINE)
        self.assertLess(time.monotonic() - start, 3.5)  # 每次都在 1 秒预算里
        self.assertEqual(checks(), 1)
        release.set()
        self.assertTrue(waiter._check())  # 卡住的那次结束后恢复正常
        self.assertEqual(checks(), 0)

    def test_overlap_after_retiming_reminds_once_at_the_new_time(self) -> None:
        for change in ({"timer_revision": 2}, {"timer_id": "again"}):
            with self.subTest(change=change):
                self.fresh()
                self.set_timer()
                self.at(50, lambda new=change: self.backend.session.timer.update(due_at=iso(DUE + 20), **new))
                older, newer = self.overlap(49)
                self.assert_reminded(newer, DUE + 20, ONLINE)
                self.assert_silent(older, "already_handled")
                self.assert_silent(self.wait(), "already_handled")

    def far_timer(self, seconds: float) -> float:
        """还有 seconds 秒到点的计时，返回到点时刻。"""
        self.fresh()
        self.set_timer()
        due = self.now + seconds
        self.backend.session.timer["due_at"] = iso(due)
        self.monitor.refresh()
        return due

    def test_waits_in_parts_only_when_due_is_too_far(self) -> None:
        due = self.far_timer(114.9)
        self.assert_reminded(self.wait(), due, ONLINE)  # 115 秒以内一次等到底
        for seconds in (116, 300):
            with self.subTest(seconds=seconds):
                due = self.far_timer(seconds)
                parts = 0
                while True:
                    start, result = self.now, self.wait()
                    if result["status"] != "waiting":
                        break
                    parts += 1
                    self.assertEqual(result, {
                        "ok": True, "status": "waiting", "speech": remaining_speech(due - self.now),
                        "next_step": "现在就调用 wait_for_timer。",
                    })
                    self.assertTrue(110 <= self.now - start < 111, self.now - start)
                    self.assertIn("next_step", self.call("get_cooking_context"))  # 模型没续上时，靠它再提示
                self.assertEqual(parts, seconds // 113)
                self.assert_reminded(result, due, ONLINE)

    def test_remaining_time_is_spoken_in_round_numbers(self) -> None:
        cases = {
            6: "十秒", 14.9: "十秒", 15: "二十秒", 44: "四十秒", 84.9: "八十秒", 85: "九十秒", 89.9: "九十秒",
            90: "两分钟", 149.9: "两分钟", 150: "三分钟", 600: "十分钟", 660: "十一分钟", 1200: "二十分钟",
            1320: "二十二分钟", 6000: "一百分钟", 6120: "一百零二分钟", 6600: "一百一十分钟", 6900: "一百一十五分钟",
            60060: "一千零一分钟", 60600: "一千零一十分钟", 86400: "一千四百四十分钟",
        }
        for left, words in cases.items():
            with self.subTest(left=left):
                self.assertEqual(remaining_speech(left), f"还剩大约{words}。")

    def test_remaining_time_follows_the_newest_timer(self) -> None:
        # 返回前一秒手机改了时间，后台拉取还没赶上：按新的说。缩短到 115 秒以内的，直接等到底。
        for left, words in ((400, "还剩大约七分钟。"), (3, None)):
            with self.subTest(left=left):
                due = self.far_timer(300)
                new = due - 190 + left
                self.at(DUE - due + 192, lambda: setattr(self, "polling", False))
                self.at(DUE - due + 191, lambda at=new: self.backend.session.timer.update(due_at=iso(at), timer_revision=2))
                result = self.wait()
                if words is None:
                    self.assert_reminded(result, new, ONLINE)
                else:
                    self.assertEqual((result["status"], result["speech"]), ("waiting", words))

    def test_timer_cancelled_just_before_waiting_returns_is_silent(self) -> None:
        due = self.far_timer(300)
        self.at(DUE - due + 192, lambda: setattr(self, "polling", False))
        self.at(DUE - due + 191, lambda: self.backend.session.cancel_timer())
        self.assert_silent(self.wait(), "cancelled")

    def test_remaining_time_while_offline_uses_the_last_known_due(self) -> None:
        due = self.far_timer(300)
        self.at(DUE - due + 250, self.cut_network)
        self.assertEqual(self.wait()["speech"], "还剩大约三分钟。")
        self.assertEqual(self.wait()["speech"], "还剩大约八十秒。")
        self.assert_reminded(self.wait(), due, OFFLINE)

    def test_no_number_is_made_up_when_due_is_unknown(self) -> None:
        self.service = self.make_service()
        self.monitor = self.service.monitor
        self.cut_network()
        self.assertEqual(self.wait(), {"ok": True, "status": "waiting", "next_step": "现在就调用 wait_for_timer。"})

    def test_first_read_right_before_waiting_returns_is_used(self) -> None:
        for has_timer in (True, False):
            with self.subTest(has_timer=has_timer):
                self.fresh()
                self.service = self.make_service()
                self.monitor = self.service.monitor
                if has_timer:
                    self.phone_timer()
                    self.backend.session.timer["due_at"] = iso(self.now + 300)
                self.cut_network()
                self.at(DUE - self.now - 108, lambda: setattr(self, "polling", False))
                self.at(DUE - self.now - 109, self.restore_network)
                result = self.wait()
                if has_timer:
                    self.assertEqual((result["status"], result["speech"]), ("waiting", "还剩大约三分钟。"))
                else:
                    self.assert_silent(result, "cancelled")

    def test_never_outlasts_the_harness_timeout(self) -> None:
        # 等的途中不断延长、断网、已经提醒过，都要在工具时限之前返回。
        def extended() -> None:
            due = self.far_timer(100)
            self.at(DUE - due + 5, lambda: self.backend.session.timer.update(due_at=iso(due + 12), timer_revision=2))

        def unknown() -> None:
            self.fresh()
            self.service = self.make_service()
            self.monitor = self.service.monitor
            self.cut_network()

        for name, prepare in (("extended", extended), ("unknown", unknown)):
            with self.subTest(name):
                prepare()
                start = self.now
                self.assertIn(self.wait()["status"], {"waiting", "elapsed"})
                self.assertLess(self.now - start, HARNESS_TIMEOUT - 3)

    def test_already_reminded_while_offline_is_not_called_waiting(self) -> None:
        self.set_timer()
        self.at(20, self.cut_network)
        self.assertEqual(self.wait()["status"], "elapsed")
        self.assert_silent(self.wait(), "already_handled")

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

    def test_context_hints_when_the_waiting_request_is_for_an_old_timer(self) -> None:
        # 换步后马上设了新计时，旧的等待还没来得及返回：它不会接着等新的，要提示再调用。
        self.set_timer()
        seen: list[dict] = []

        def move() -> None:
            session = self.backend.session
            old = session.timer
            session.cancel_timer()
            session.phone_confirm()
            session.timer = {**old, "timer_id": "second", "step_ref": STEPS[1], "due_at": iso(DUE + 20)}
            seen.append(self.call("get_cooking_context"))

        self.at(50, move)
        self.assert_silent(self.wait(), "cancelled")
        self.assertIn("next_step", seen[0])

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


class RemainingTest(WaitCase):
    def left(self) -> object:
        return self.call("get_cooking_context").get("timer_remaining_seconds")

    def test_context_gives_seconds_left_while_the_timer_runs(self) -> None:
        self.assertIsNone(self.left())
        self.set_timer()
        self.assertEqual(self.left(), 90)
        self.now += 49.5
        self.assertEqual(self.left(), 41)  # 不满一秒算一秒
        self.backend.session._pause({})
        self.assertEqual(self.left(), 41)  # 暂停时计时照走
        self.now = DUE
        self.assertIsNone(self.left())
        self.backend.session.elapse_timer()
        self.assertIsNone(self.left())

    def test_no_seconds_for_cancelled_timer(self) -> None:
        self.set_timer()
        self.backend.session.cancel_timer()
        self.assertIsNone(self.left())

    def test_seconds_survive_a_step_that_is_too_long(self) -> None:
        self.backend.session.instructions = ["切" * 6000]
        self.set_timer()
        result = self.call("get_cooking_context")
        self.assertEqual(result["timer_remaining_seconds"], 90)
        self.assertLessEqual(size(result), MAX_CHARS)


class ConfirmGuardTest(WaitCase):
    """模型可能把自己的话当成用户确认：计时没到、刚提醒完，第一次语音确认只反问，不提交。"""

    def confirm(self, ref: str) -> dict:
        try:
            return self.call("submit_step_confirmation", context_ref=ref)
        except BridgeError as exc:
            return exc.as_result()

    def assert_asked(self, result: dict, speech: str, ref: str) -> None:
        self.assertEqual((result["ok"], result["error_code"], result["speech"]), (False, "CONFIRMATION_REQUIRED", speech))
        self.assertEqual((result["context_ref"], result["reread_required"], result["retryable"]), (ref, False, False))
        self.assertIn("等用户重新说一遍", result["message"])
        self.assertIn("不要自己再调用", result["message"])
        self.assertNotIn("next_step", result)  # 提示词里 next_step 是叫它去等计时

    def confirms(self) -> int:
        return len(self.actions("confirm_stage"))

    def running(self) -> str:
        """当前步骤的计时还剩 90 秒，返回一个新引用。"""
        self.fresh()
        self.set_timer()
        return self.ref()

    def reminded(self) -> str:
        self.running()
        self.assertEqual(self.wait()["status"], "elapsed")
        return self.ref()

    def test_first_confirmation_is_asked_back(self) -> None:
        for prepare, speech in ((self.running, EARLY), (self.reminded, AFTER)):
            with self.subTest(speech):
                ref, before = prepare(), self.confirms()
                self.assert_asked(self.confirm(ref), speech, ref)
                self.now += 3.9
                self.assert_asked(self.confirm(ref), speech, ref)  # 4 秒内再来的多半是喇叭里的反问
                self.assertEqual((self.confirms(), self.backend.session.step), (before, 0))
                self.now += 3.9  # 每拦一次都重新计时
                self.assert_asked(self.confirm(ref), speech, ref)
                self.assertEqual((self.confirms(), self.backend.session.step), (before, 0))
                self.now += 4
                self.assertTrue(self.confirm(ref)["accepted"])  # 同一个引用仍然能用
                self.assertEqual((self.confirms(), self.backend.session.step), (before + 1, 1))

    def test_answer_counts_for_a_minute(self) -> None:
        for wait, accepted in ((60, True), (60.5, False)):
            with self.subTest(wait=wait):
                ref = self.running()
                self.confirm(ref)
                self.now += wait
                if accepted:
                    self.assertTrue(self.confirm(ref)["accepted"])
                    continue
                self.assert_asked(self.confirm(ref), EARLY, ref)
                self.now += 3
                self.assert_asked(self.confirm(ref), EARLY, ref)  # 重新反问，重新计时
                self.now += 4
                self.assertTrue(self.confirm(ref)["accepted"])

    def test_reminder_voids_an_earlier_question(self) -> None:
        self.running()
        self.now = DUE - 8
        self.assert_asked(self.confirm(ref := self.ref()), EARLY, ref)
        self.assertEqual(self.wait()["status"], "elapsed")
        self.now += 3  # 离上次反问 11 秒，但中间提醒过：重新问
        self.assert_asked(self.confirm(ref), AFTER, ref)
        self.assertEqual((self.confirms(), self.backend.session.step), (0, 0))
        self.now += 4
        self.assertTrue(self.confirm(ref)["accepted"])
        self.assertEqual(self.backend.session.step, 1)

    def test_only_fifteen_seconds_after_the_reminder(self) -> None:
        for wait, asked in ((14.5, True), (15, False)):
            with self.subTest(wait=wait):
                ref = self.reminded()
                self.now += wait
                result = self.confirm(ref)
                if not asked:
                    self.assertTrue(result["accepted"])
                    continue
                self.assert_asked(result, AFTER, ref)
                self.now += 2  # 提醒已经过了 15 秒，但反问还不到 4 秒：仍然拦
                self.assert_asked(self.confirm(ref), AFTER, ref)

    def test_nothing_is_asked_without_a_running_or_reminded_timer(self) -> None:
        def none() -> None:
            self.fresh()

        def cancelled() -> None:
            self.running()
            self.backend.session.cancel_timer()

        def not_reminded() -> None:
            self.running()
            self.now = DUE + 1

        for prepare in (none, cancelled, not_reminded):
            with self.subTest(prepare.__name__):
                prepare()
                self.assertTrue(self.confirm(self.ref())["accepted"])

    def test_reminder_of_an_earlier_timer_does_not_count(self) -> None:
        self.reminded()
        self.backend.session.timer.update(timer_id="again", due_at=iso(self.now + 5))
        self.backend.session.control += 1
        self.now += 6  # 新计时到点了，但还没提醒过
        self.assertTrue(self.confirm(self.ref())["accepted"])

    def test_ref_of_an_old_step_is_a_conflict_not_a_question(self) -> None:
        self.fresh()
        ref = self.ref()
        self.backend.session.phone_confirm()
        self.set_timer()
        self.assertEqual(self.confirm(ref)["error_code"], "REVISION_CONFLICT")
        self.assertEqual(self.backend.session.step, 1)

    def test_new_step_session_or_timer_starts_over(self) -> None:
        def step() -> None:
            session = self.backend.session
            old = session.timer
            session.cancel_timer()
            session.phone_confirm()
            session.timer = {**old, "timer_id": "second", "step_ref": STEPS[1]}

        def session() -> None:
            timer = self.backend.session.timer
            self.backend.session = Session()
            self.backend.session.timer = timer

        def retimed() -> None:
            self.backend.session.timer.update(timer_revision=2)
            self.backend.session.control += 1

        def reset() -> None:
            self.backend.session.timer.update(timer_id="again")
            self.backend.session.control += 1

        for change in (step, session, retimed, reset):
            with self.subTest(change.__name__):
                ref = self.running()
                self.confirm(ref)
                self.now += 10
                change()
                ref, before = self.ref(), self.confirms()
                self.assert_asked(self.confirm(ref), EARLY, ref)
                self.assertEqual(self.confirms(), before)

    def test_screen_and_other_actions_are_not_asked(self) -> None:
        for prepare in (self.running, self.reminded):
            with self.subTest(prepare.__name__):
                prepare()
                self.assertTrue(self.touch("confirm")["accepted"])
                self.assertEqual(self.backend.session.step, 1)
            for tool in ("pause_cooking", "finish_cooking"):
                with self.subTest(prepare.__name__, tool=tool):
                    self.assertTrue(self.call(tool, context_ref=prepare())["accepted"])
            with self.subTest(prepare.__name__, tool="correction"):
                ref = prepare()
                self.assertTrue(self.call("submit_step_correction", context_ref=ref, target_goal_id=STEPS[0])["accepted"])

    def test_touch_does_not_answer_for_the_voice(self) -> None:
        ref = self.running()
        self.confirm(ref)
        self.now += 1
        self.assertTrue(self.touch("confirm")["accepted"])
        self.assertEqual((self.confirms(), self.backend.session.step), (1, 1))

    def test_retry_of_a_submitted_confirmation_is_replayed_not_asked(self) -> None:
        # 已经发出、结果没收到：Bridge 还以为计时在走。同一请求重试照旧走重放，隔多久都不反问。
        ref = self.running()
        self.confirm(ref)
        self.now += 5
        self.backend.fault = "closed"
        self.assertEqual(self.confirm(ref)["error_code"], "ACTION_RESULT_UNKNOWN")
        self.backend.fault = ""
        self.now += 61
        self.assertEqual(self.confirm(ref)["replayed"], True)
        self.assertEqual((self.backend.session.step, len({b["request_id"] for b in self.actions("confirm_stage")})), (1, 1))

    def test_question_leaves_an_unknown_action_and_unused_refs_alone(self) -> None:
        ref = self.running()
        self.backend.fault = "closed"
        with self.assertRaises(BridgeError):
            self.call("pause_cooking", context_ref=ref)
        self.backend.fault = ""
        self.backend.session._resume({})
        other = self.service.client._unknown_action
        self.assertEqual(self.confirm("ctx-none")["error_code"], "CONTEXT_REQUIRED")
        self.assertEqual(self.confirm(ref)["error_code"], "CONTEXT_REQUIRED")  # 已被暂停那次用掉
        self.assertIs(self.service.client._unknown_action, other)
        result = self.call("get_cooking_context")
        self.assertEqual(result["previous_action"]["action"], "pause")
        self.assert_asked(self.confirm(result["context_ref"]), EARLY, result["context_ref"])

    def test_ref_returned_by_a_conflict_is_asked_too(self) -> None:
        # 手机上换了步又设了计时，后台还没读到：第一次按冲突处理，用返回的新引用再来，照样反问。
        self.fresh()
        ref = self.ref()
        session = self.backend.session
        session.phone_confirm()
        session._set_wait_timer({"mode": "conversational", "focus_goal_id": STEPS[1]})
        failed = self.confirm(ref)
        self.assertEqual(failed["error_code"], "REVISION_CONFLICT")
        self.assert_asked(self.confirm(failed["context_ref"]), EARLY, failed["context_ref"])
        self.assertEqual(session.step, 1)

    def test_timer_elapsing_between_question_and_answer_still_submits_once(self) -> None:
        ref = self.running()
        self.now = DUE - 3
        self.confirm(ref)
        self.now = DUE + 3
        self.backend.session.elapse_timer()  # 控制版本变了：按原有规则换新版本重新提交一次
        self.assertTrue(self.confirm(ref)["accepted"])
        self.assertEqual(self.backend.session.step, 1)

    def test_unprompted_speech_never_sounds_like_a_confirmation(self) -> None:
        for speech in (ONLINE, OFFLINE, remaining_speech(50), remaining_speech(500)):
            for word in ("好了", "完成", "确认"):
                self.assertNotIn(word, speech)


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

    def test_only_one_waits_before_anything_is_read(self) -> None:
        self.backend.snapshot_status = 503
        waiting = [self.open("wait_for_timer") for _ in range(5)]
        replies: list[dict] = []

        def read(connection: http.client.HTTPConnection) -> None:
            try:
                replies.append(json.loads(connection.getresponse().read()))
            except (OSError, http.client.HTTPException):
                pass

        for connection in waiting:
            threading.Thread(target=read, args=(connection,), daemon=True).start()
        self.assertTrue(self.until(lambda: len(replies) >= 4))
        time.sleep(0.6)
        self.assertEqual([reply["status"] for reply in replies], ["already_handled"] * 4)

    def test_overlapping_requests_get_one_reminder(self) -> None:
        self.set_timer(1.5)
        replies: dict[int, dict] = {}

        def read(number: int, connection: http.client.HTTPConnection) -> None:
            replies[number] = json.loads(connection.getresponse().read())

        for number in range(4):
            threading.Thread(target=read, args=(number, self.open("wait_for_timer")), daemon=True).start()
            time.sleep(0.1)
        self.assertTrue(self.until(lambda: len(replies) == 4))
        self.assertEqual([replies[n]["status"] for n in range(4)], ["already_handled"] * 3 + ["elapsed"])

    def test_place_is_released_when_disconnected_before_anything_is_read(self) -> None:
        self.backend.snapshot_status = 503
        waiter = self.server.service.waiter
        first = self.open("wait_for_timer")
        self.assertTrue(self.until(lambda: waiter._owner is not None))
        first.close()
        self.assertTrue(self.until(lambda: waiter._owner is None))

    def test_check_at_due_gives_up_after_a_second_and_blocks_nothing(self) -> None:
        self.set_timer(1.5)
        due = time.monotonic() + 1.5
        client = self.server.service.client
        self.post("get_cooking_context")
        ref = self.post("get_cooking_context")["context_ref"]
        release = threading.Event()
        self.addCleanup(release.set)
        checking = threading.Event()

        def hang(_deadline: float):  # noqa: ANN202
            if time.monotonic() > due - 0.05:
                checking.set()
            release.wait(10)  # 域名解析卡住：超时时间管不到它
            raise OSError

        waiting = self.open("wait_for_timer")
        self.assertTrue(self.until(self.waiting))
        client.read_session = hang
        self.assertTrue(checking.wait(3))
        start = time.monotonic()
        self.assertTrue(self.post("pause_cooking", context_ref=ref)["ok"])
        self.assertLess(time.monotonic() - start, 0.5)
        result = json.loads(waiting.getresponse().read())
        self.assertEqual((result["status"], result["speech"]), ("elapsed", OFFLINE))
        self.assertLess(time.monotonic() - due, 1.3)

    def test_wait_reads_backend_at_once_instead_of_next_poll(self) -> None:
        monitor = self.server.service.monitor
        monitor.active_interval = monitor.idle_interval = 30
        time.sleep(0.3)  # 让后台线程进入 30 秒的间隔
        start = time.monotonic()
        self.assertEqual(self.post("wait_for_timer")["status"], "cancelled")
        self.assertLess(time.monotonic() - start, 2)
