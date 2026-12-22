"""语音修改和取消计时：adjust_wait_timer、cancel_wait_timer，以及计时进行中又来的 set_wait_timer。"""

from __future__ import annotations

from cam_bridge.errors import BridgeError
from cam_bridge.status import _epoch
from tests.fake_backend import STEPS, Session
from tests.test_bridge import MAX_CHARS, size
from tests.test_status import DUE
from tests.test_timer_wait import EARLY, ONLINE, WaitCase

NONE = "现在没有计时。"
UP = "时间已经到了。"
# 从喇叭回到麦克风，会被当成用户确认的话。
CONFIRMING = ("好了", "完成", "确认")


class EditCase(WaitCase):
    def setUp(self) -> None:
        super().setUp()
        self.backend.session.clock = lambda: self.now

    def fresh(self) -> Session:
        session = super().fresh()
        session.clock = lambda: self.now
        return session

    def running(self) -> str:
        """当前步骤的计时还剩 90 秒，返回一个新引用。"""
        self.fresh()
        return self.set_timer()["context_ref"]

    def adjust(self, ref: str, adjustment: str, seconds: int) -> dict:
        return self.attempt("adjust_wait_timer", context_ref=ref, adjustment=adjustment, duration_seconds=seconds)

    def cancel(self, ref: str) -> dict:
        return self.attempt("cancel_wait_timer", context_ref=ref)

    def attempt(self, tool: str, **values: object) -> dict:
        try:
            return self.call(tool, **values)
        except BridgeError as exc:
            return exc.as_result()

    def left(self) -> float:
        return round(_epoch(self.backend.session.timer["due_at"]) - self.now, 3)

    def edits(self) -> list[dict]:
        return [body for body in self.backend.posts if body.get("action") in {"adjust_wait_timer", "cancel_wait_timer"}]


class EditTest(EditCase):
    def test_adjust_sends_the_contract_fields_and_says_the_new_time(self) -> None:
        cases = {
            ("replace", 300): (300, "计时已经改了，还剩大约五分钟。"),
            ("extend", 60): (150, "计时已经改了，还剩大约三分钟。"),
            ("reduce", 60): (30, "计时已经改了，还剩大约三十秒。"),
        }
        for (adjustment, seconds), (left, speech) in cases.items():
            with self.subTest(adjustment=adjustment):
                ref = self.running()
                before = dict(self.backend.session.timer)
                result = self.adjust(ref, adjustment, seconds)
                self.assertEqual((result["accepted"], result["speech"]), (True, speech))
                self.assertEqual((self.left(), result["timer_remaining_seconds"]), (left, left))
                body = self.edits()[-1]
                self.assertEqual((body["action"], body["confirmation"]), ("adjust_wait_timer", "explicit"))
                self.assertEqual(body["payload"], {
                    "focus_goal_id": STEPS[0],
                    "timer_id": before["timer_id"],
                    "expected_timer_revision": before["timer_revision"],
                    "adjustment": adjustment,
                    "duration_seconds": seconds,
                })
                self.assertEqual(self.backend.session.step, 0)
                self.assertNotEqual(result["context_ref"], ref)

    def test_ninety_seconds_is_not_called_two_minutes(self) -> None:
        ref = self.running()
        self.backend.before_action = lambda _session: setattr(self, "now", self.now + 0.2)
        self.backend.session.clock = lambda now=self.now: now  # 回复到的时候已经过了 0.2 秒
        self.assertEqual(self.adjust(ref, "replace", 90)["speech"], "计时已经改了，还剩大约九十秒。")

    def test_cancel(self) -> None:
        ref = self.running()
        before = dict(self.backend.session.timer)
        result = self.cancel(ref)
        self.assertEqual((result["accepted"], result["speech"]), (True, "计时取消了。"))
        self.assertNotIn("next_step", result)
        body = self.edits()[-1]
        self.assertEqual((body["action"], body["confirmation"]), ("cancel_wait_timer", "explicit"))
        self.assertEqual(body["payload"], {
            "focus_goal_id": STEPS[0], "timer_id": before["timer_id"], "expected_timer_revision": before["timer_revision"],
        })
        self.assertEqual((self.backend.session.timer["status"], self.backend.session.step), ("cancelled", 0))
        # 取消之后可以重新设。
        self.assertTrue(self.call("set_wait_timer", context_ref=result["context_ref"], duration_seconds=90)["accepted"])

    def test_bad_values_never_reach_the_backend(self) -> None:
        ref = self.running()
        good = {"context_ref": ref, "adjustment": "extend", "duration_seconds": 60}
        for change in (
            {"adjustment": "double"}, {"adjustment": None}, {"duration_seconds": 0}, {"duration_seconds": 86401},
            {"timer_id": "x"}, {"expected_timer_revision": 1},
        ):
            with self.subTest(change=change):
                self.assertEqual(self.attempt("adjust_wait_timer", **{**good, **change})["error_code"], "CONTRACT_INVALID")
        self.assertEqual(self.attempt("cancel_wait_timer", context_ref=ref, timer_id="x")["error_code"], "CONTRACT_INVALID")
        self.assertEqual(self.edits(), [])

    def test_no_timer(self) -> None:
        def cancelled() -> None:
            self.set_timer()
            self.backend.session.cancel_timer()

        for name, prepare in {"never": lambda: None, "cancelled": cancelled}.items():
            for tool in (lambda ref: self.adjust(ref, "extend", 60), self.cancel):
                with self.subTest(case=name):
                    self.fresh()
                    prepare()
                    result = tool(self.ref())
                    self.assertEqual((result["ok"], result["speech"], result["message"]), (False, NONE, NONE))
                    self.assertEqual(self.edits(), [])
                    self.assertTrue(self.call("pause_cooking", context_ref=result["context_ref"])["accepted"])

    def test_timer_of_another_step_is_not_touched(self) -> None:
        self.running()
        self.backend.session.timer["step_ref"] = STEPS[1]
        self.assertEqual(self.cancel(self.ref())["speech"], NONE)
        self.assertEqual(self.edits(), [])

    def test_timer_set_on_the_phone_after_the_read_is_not_called_missing(self) -> None:
        self.fresh()
        ref = self.ref()
        self.backend.session._set_wait_timer({"mode": "conversational", "focus_goal_id": STEPS[0]})
        result = self.adjust(ref, "extend", 60)
        self.assertFalse(result["ok"])
        self.assertIn("还剩大约两分钟", result["speech"])
        self.assertIn("再说一次", result["speech"])
        self.assertTrue(self.adjust(result["context_ref"], "extend", 60)["accepted"])

    def test_missing_timer_is_not_claimed_when_the_state_cannot_be_read(self) -> None:
        self.fresh()
        ref = self.ref()
        self.cut_network()
        result = self.adjust(ref, "extend", 60)
        self.assertNotIn("没有计时", result["speech"])
        self.assertTrue(result["reread_required"])

    def test_set_while_running_becomes_replace(self) -> None:
        for name, passed in {"running": 30, "due but not swept yet": 92}.items():
            with self.subTest(case=name):
                ref = self.running()
                sets = len(self.actions("set_wait_timer"))
                self.now += passed
                result = self.attempt("set_wait_timer", context_ref=ref, duration_seconds=300)
                self.assertEqual(result["speech"], "计时已经改了，还剩大约五分钟。")
                self.assertEqual(len(self.actions("set_wait_timer")), sets)
                self.assertEqual(self.edits()[-1]["payload"]["adjustment"], "replace")
                self.assertEqual(self.left(), 300)

    def test_set_without_a_running_timer_stays_a_new_timer(self) -> None:
        def elapsed() -> None:
            self.set_timer()
            self.backend.session.elapse_timer()

        def cancelled() -> None:
            self.set_timer()
            self.backend.session.cancel_timer()

        for name, prepare in {"none": lambda: None, "elapsed": elapsed, "cancelled": cancelled}.items():
            with self.subTest(case=name):
                self.fresh()
                prepare()
                self.assertTrue(self.set_timer()["accepted"])
                self.assertEqual(self.edits(), [])

    def test_speech_never_sounds_like_a_confirmation(self) -> None:
        said = [self.adjust(self.running(), kind, 60)["speech"] for kind in ("replace", "extend", "reduce")]
        said += [self.adjust(self.running(), "reduce", 90)["speech"], self.cancel(self.running())["speech"]]
        ref = self.running()
        self.backend.session.adjust_timer("extend", 60)
        said.append(self.adjust(ref, "extend", 60)["speech"])
        self.fresh()
        said.append(self.cancel(self.ref())["speech"])
        for speech in said:
            for word in CONFIRMING:
                self.assertNotIn(word, speech)

    def test_long_step_keeps_the_timer_words(self) -> None:
        for change, words in ((lambda s: s.adjust_timer("extend", 60), "还剩大约三分钟"), (lambda s: s.cancel_timer(), NONE)):
            ref = self.running()
            self.backend.session.instructions = ["切" * 6000]
            done = self.adjust(ref, "extend", 1)
            self.assertIn("计时已经改了", done["speech"])
            self.assertLessEqual(size(done), MAX_CHARS)
            ref = self.running()
            self.backend.session.instructions = ["切" * 6000]
            change(self.backend.session)
            failed = self.adjust(ref, "extend", 60)
            self.assertIn(words, failed["speech"])
            self.assertLessEqual(size(failed), MAX_CHARS)

    def test_accepted_change_with_unusable_snapshot_is_still_a_success(self) -> None:
        for tool, words in ((lambda ref: self.adjust(ref, "extend", 60), "计时已经改了。"), (self.cancel, "计时取消了。")):
            ref = self.running()
            self.backend.fault = "broken_snapshot"
            result = tool(ref)
            self.backend.fault = ""
            self.assertTrue(result["accepted"])
            self.assertTrue(result["speech"].startswith(words))
            self.assertTrue(result["reread_required"])


class WaitTogetherTest(EditCase):
    """改时、取消和正在挂着的 wait_for_timer。"""

    def during(self, seconds: float, action) -> list[dict]:  # noqa: ANN001
        done: list[dict] = []
        self.at(seconds, lambda: done.append(action(self.ref())))
        return done

    def test_waiting_request_follows_the_new_time_and_reminds_once(self) -> None:
        for adjustment, seconds, due in (("replace", 20, DUE - 30), ("extend", 15, DUE + 15), ("reduce", 30, DUE - 30)):
            with self.subTest(adjustment=adjustment):
                self.running()
                done = self.during(50, lambda ref, a=adjustment, s=seconds: self.adjust(ref, a, s))
                self.assert_reminded(self.wait(), due, ONLINE)
                self.assertTrue(done[0]["accepted"])
                self.assertNotIn("next_step", done[0])  # 已经有人在等
                self.assert_silent(self.wait(), "already_handled")

    def test_reduced_below_now_reminds_at_once_and_only_once(self) -> None:
        self.running()
        done = self.during(50, lambda ref: self.adjust(ref, "reduce", 60))
        self.assertEqual(self.wait()["speech"], ONLINE)
        self.assertLess(self.now, DUE - 49)
        # 时间到由等待工具说，这里不说还剩多久，也不说时间到。
        self.assertEqual(done[0]["speech"], "计时已经改了。")
        self.assert_silent(self.wait(), "already_handled")

    def test_waiting_request_ends_silently_when_cancelled(self) -> None:
        self.running()
        done = self.during(50, self.cancel)
        self.assert_silent(self.wait(), "cancelled")
        self.assertTrue(done[0]["accepted"])
        self.assertLess(self.now, DUE - 48)

    def test_next_step_when_nobody_waits(self) -> None:
        for adjustment in ("replace", "extend", "reduce"):
            self.assertIn("现在就调用 wait_for_timer", self.adjust(self.running(), adjustment, 60)["next_step"])
        self.assertIn("现在就调用 wait_for_timer", self.attempt("set_wait_timer", context_ref=self.running(), duration_seconds=60)["next_step"])

    def test_one_more_minute_after_the_reminder(self) -> None:
        for swept in (False, True):
            with self.subTest(swept=swept):
                self.running()
                self.assert_reminded(self.wait(), DUE, ONLINE)
                if swept:
                    self.backend.session.elapse_timer()
                self.now += 7
                result = self.adjust(self.ref(), "extend", 60)
                self.assertEqual(result["speech"], "计时已经改了，还剩大约六十秒。")
                self.assertIn("next_step", result)
                due = self.now + 60
                self.assert_reminded(self.wait(), due, ONLINE)

    def test_reduce_after_the_time_is_up_is_not_submitted(self) -> None:
        # Backend 会接受并把计时版本加 1，等于再提醒一次。
        for swept in (False, True):
            with self.subTest(swept=swept):
                self.running()
                self.assert_reminded(self.wait(), DUE, ONLINE)
                if swept:
                    self.backend.session.elapse_timer()
                ref, sent, timer = self.ref(), len(self.edits()), dict(self.backend.session.timer)
                result = self.adjust(ref, "reduce", 30)
                self.assertEqual((result["ok"], result["speech"], result["message"]), (False, UP, UP))
                self.assertEqual((len(self.edits()), self.backend.session.timer), (sent, timer))
                self.assert_silent(self.wait(), "already_handled")
                # 没有用掉引用，加时间和改时间照常。
                self.assertEqual(result["context_ref"], ref)
                self.assertTrue(self.adjust(ref, "extend" if swept else "replace", 60)["accepted"])

    def test_reduce_is_not_resubmitted_when_the_backend_says_time_is_up(self) -> None:
        # 板上的时钟慢一点：Bridge 以为还没到点，Backend 已经标到点。
        ref = self.running()
        self.backend.session.elapse_timer()
        timer = dict(self.backend.session.timer)
        result = self.adjust(ref, "reduce", 30)
        self.assertEqual((result["ok"], result["speech"]), (False, UP))
        self.assertEqual((len(self.edits()), self.backend.session.timer), (1, timer))
        self.assertTrue(self.adjust(result["context_ref"], "extend", 60)["accepted"])

    def test_reduce_meant_for_an_earlier_timer_is_a_conflict(self) -> None:
        ref = self.running()
        self.backend.session.adjust_timer("reduce", 90)  # 手机上改过，已经到点
        self.call("get_cooking_context")
        self.assertEqual(self.adjust(ref, "reduce", 30)["error_code"], "REVISION_CONFLICT")

    def test_retry_of_a_submitted_reduce_is_replayed_after_the_time_is_up(self) -> None:
        ref = self.running()
        self.adjust(ref, "reduce", 30)
        self.now = DUE
        self.assertTrue(self.adjust(ref, "reduce", 30)["replayed"])

    def test_confirmation_is_asked_again_after_a_change(self) -> None:
        ref = self.running()
        self.assertEqual(self.attempt("submit_step_confirmation", context_ref=ref)["speech"], EARLY)
        self.now += 5
        ref = self.adjust(ref, "extend", 60)["context_ref"]
        self.assertEqual(self.attempt("submit_step_confirmation", context_ref=ref)["speech"], EARLY)
        ref = self.cancel(ref)["context_ref"]
        self.assertTrue(self.attempt("submit_step_confirmation", context_ref=ref)["accepted"])


class RecoveryTest(EditCase):
    def test_timer_elapsing_meanwhile_is_resubmitted_once(self) -> None:
        for tool in (
            lambda ref: self.adjust(ref, "extend", 60),
            self.cancel,
            lambda ref: self.attempt("set_wait_timer", context_ref=ref, duration_seconds=60),
        ):
            ref = self.running()
            sent = len(self.edits())
            self.now = DUE + 3
            self.backend.session.elapse_timer()
            self.assertTrue(tool(ref)["accepted"])
            bodies = self.edits()
            self.assertEqual(len(bodies) - sent, 2)
            first, retry = bodies[-2:]
            self.assertEqual(first["payload"], retry["payload"])
            self.assertNotEqual(first["request_id"], retry["request_id"])
            self.assertNotEqual(first["input_turn_ref"], retry["input_turn_ref"])

    def test_timer_changed_elsewhere_is_never_resubmitted(self) -> None:
        def another(session: Session) -> None:
            session.timer = {**session.timer, "timer_id": "another"}  # 版本号相同，编号不同
            session.control += 1

        for name, change in {"adjusted": lambda s: s.adjust_timer("extend", 60), "another": another}.items():
            for tool in ("adjust", "cancel", "set"):
                with self.subTest(change=name, tool=tool):
                    ref = self.running()
                    change(self.backend.session)
                    sent, left = len(self.edits()), self.left()
                    result = {
                        "adjust": lambda ref=ref: self.adjust(ref, "extend", 60),
                        "cancel": lambda ref=ref: self.cancel(ref),
                        "set": lambda ref=ref: self.attempt("set_wait_timer", context_ref=ref, duration_seconds=60),
                    }[tool]()
                    self.assertEqual((result["ok"], result["error_code"]), (False, "REVISION_CONFLICT"))
                    self.assertEqual((len(self.edits()), self.left()), (sent + 1, left))
                    self.assertIn("没有提交", result["speech"])
                    self.assertIn("还剩大约三分钟" if name == "adjusted" else "还剩大约两分钟", result["speech"])
                    self.assertEqual(result["timer_remaining_seconds"], left)
                    # 用户再说一次，用新引用就能改。
                    self.assertTrue(self.adjust(result["context_ref"], "extend", 60)["accepted"])

    def test_cancelled_elsewhere_says_there_is_no_timer(self) -> None:
        ref = self.running()
        self.backend.session.cancel_timer()
        self.assertEqual(self.adjust(ref, "extend", 60)["speech"], NONE)
        self.assertEqual(len(self.edits()), 1)

    def test_timer_revision_conflict_is_not_resubmitted(self) -> None:
        ref = self.running()

        def late(session: Session) -> None:  # 控制版本没变，计时已经不是原来那个
            session.timer = {**session.timer, "timer_revision": 9}

        self.backend.before_action = late
        result = self.adjust(ref, "extend", 60)
        self.assertEqual(result["error_code"], "TIMER_REVISION_CONFLICT")
        self.assertIn("还剩大约两分钟", result["speech"])
        self.assertEqual((len(self.edits()), self.left()), (1, 90))
        self.assertEqual(self.attempt("cancel_wait_timer", context_ref=ref)["error_code"], "CONTEXT_REQUIRED")

    def test_new_generation_is_not_resubmitted(self) -> None:
        ref = self.running()
        self.backend.session.phone_pause_resume()
        result = self.adjust(ref, "extend", 60)
        self.assertEqual((result["error_code"], len(self.edits()), self.left()), ("GENERATION_STALE", 1, 90))
        self.assertIn("还剩大约两分钟", result["speech"])

    def test_paused_is_explained(self) -> None:
        ref = self.running()
        self.backend.reject = (409, {"error": {"code": "SESSION_NOT_ACTIVE", "message": "synthetic"}})
        self.backend.session.status = "paused"
        self.assertIn("暂停", self.adjust(ref, "extend", 60)["speech"])


class IdempotencyTest(EditCase):
    def test_same_request_again_is_replayed(self) -> None:
        ref = self.running()
        self.assertFalse(self.adjust(ref, "extend", 60)["replayed"])
        again = self.adjust(ref, "extend", 60)
        self.assertEqual((again["replayed"], again["reread_required"], self.left()), (True, True, 150))
        self.assertNotIn("还剩", again["speech"])
        # 同一个引用换一个改法，不再接受。
        self.assertEqual(self.adjust(ref, "extend", 30)["error_code"], "CONTEXT_REQUIRED")
        self.assertEqual(self.left(), 150)

    def test_lost_answer_never_adds_time_twice(self) -> None:
        for tool in ("adjust_wait_timer", "set_wait_timer"):
            with self.subTest(tool=tool):
                ref = self.running()
                values = {"context_ref": ref, "duration_seconds": 60}
                if tool == "adjust_wait_timer":
                    values["adjustment"] = "extend"
                revision = self.backend.session.timer["timer_revision"]
                self.backend.fault = "http_504"
                self.assertEqual(self.attempt(tool, **values)["error_code"], "ACTION_RESULT_UNKNOWN")
                self.backend.fault = ""
                self.assertTrue(self.attempt(tool, **values)["replayed"])
                self.assertEqual(self.backend.session.timer["timer_revision"], revision + 1)
                first, second = self.edits()[-2:]
                self.assertEqual(first, second)

    def test_lost_answer_is_reported_on_the_next_read(self) -> None:
        ref = self.running()
        self.backend.fault = "http_504"
        self.adjust(ref, "extend", 60)
        self.backend.fault = ""
        result = self.call("get_cooking_context")
        self.assertEqual(result["previous_action"]["action"], "adjust_wait_timer")
        self.assertIn("刚才的修改计时没有收到结果", result["speech"])

    def test_lost_answer_to_the_resubmission_is_not_sent_again(self) -> None:
        ref = self.running()
        self.now = DUE + 3
        self.backend.session.elapse_timer()
        self.backend.fault = "http_504"
        self.assertEqual(self.adjust(ref, "extend", 60)["error_code"], "ACTION_RESULT_UNKNOWN")
        self.backend.fault = ""
        self.assertEqual(self.adjust(ref, "extend", 60)["error_code"], "CONTEXT_REQUIRED")
        self.assertEqual((len(self.edits()), self.left()), (2, 60))
