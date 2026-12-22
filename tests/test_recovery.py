"""版本冲突后的恢复、会话未开始的话术，以及失败时不说成功。"""

from __future__ import annotations

import socket
import threading

from cam_bridge.config import Config
from tests.fake_backend import SUGGESTIONS, Session
from tests.test_bridge import MAX_CHARS, BridgeCase, size

# 状态改变类工具和调用参数（context_ref 之外）。
TOOLS = {
    "submit_step_confirmation": {},
    "submit_step_correction": {"target_goal_id": "prepare"},
    "set_wait_timer": {"duration_seconds": 30},
    "pause_cooking": {},
    "resume_cooking": {},
    "finish_cooking": {},
}
SUCCESS_WORDS = ("已确认", "已按纠正", "已纠正", "已设置", "已暂停", "已继续", "已结束", "已为你", "成功")


def free_port() -> int:
    with socket.socket() as probe:
        probe.bind(("127.0.0.1", 0))
        return probe.getsockname()[1]


class RecoveryCase(BridgeCase):
    def confirms(self) -> list[dict]:
        return [body for body in self.backend.posts if body.get("action") == "confirm_stage"]

    def snapshot_reads(self) -> int:
        return sum(
            1 for path, body, _ in self.backend.calls
            if body is None and path.endswith("/control-snapshot")
        )

    def timer_elapsed_ref(self) -> str:
        """设好计时，再让它到点。返回到点之前拿到的引用。"""
        ref = self.call("set_wait_timer", context_ref=self.ref(), duration_seconds=10)["context_ref"]
        self.backend.session.elapse_timer()
        return ref


class ConflictRecoveryTest(RecoveryCase):
    def test_confirm_after_timer_elapsed_retries_once_and_succeeds(self) -> None:
        ref = self.timer_elapsed_ref()
        control = self.backend.session.control
        result = self.call("submit_step_confirmation", context_ref=ref)
        self.assertTrue(result["accepted"])
        self.assertFalse(result["replayed"])
        self.assertIn("已确认当前步骤", result["speech"])
        self.assertEqual(self.backend.session.step, 1)
        first, retry = self.confirms()
        self.assertNotEqual(first["request_id"], retry["request_id"])
        self.assertNotEqual(first["input_turn_ref"], retry["input_turn_ref"])
        self.assertEqual(retry["base_control_revision"], control)
        self.assertEqual(first["base_control_revision"], control - 1)
        # 确认仍带原来的焦点和步骤版本。
        self.assertEqual(retry["payload"], first["payload"])
        self.assertEqual(retry["confirmation"], "explicit")
        # 成功结果里的新引用可以继续用。
        self.assertTrue(self.call("pause_cooking", context_ref=result["context_ref"])["accepted"])

    def test_retry_reads_snapshot_when_conflict_has_none(self) -> None:
        ref = self.timer_elapsed_ref()
        self.backend.conflict_snapshot = False
        before = self.snapshot_reads()
        result = self.call("submit_step_confirmation", context_ref=ref)
        self.assertTrue(result["accepted"])
        self.assertEqual(self.backend.session.step, 1)
        self.assertEqual(self.snapshot_reads(), before + 1)

    def test_other_state_actions_also_recover_after_timer_elapsed(self) -> None:
        for tool, status in (("pause_cooking", "paused"), ("finish_cooking", "forced_stopped")):
            with self.subTest(tool=tool):
                self.backend.session = Session()
                result = self.call(tool, context_ref=self.timer_elapsed_ref())
                self.assertTrue(result["accepted"])
                self.assertEqual(self.backend.session.status, status)

    def test_phone_confirmed_step_is_not_retried(self) -> None:
        ref = self.ref()
        self.backend.session.phone_confirm()
        error = self.fails("submit_step_confirmation", context_ref=ref)
        self.assertEqual(error.code, "REVISION_CONFLICT")
        self.assertEqual(len(self.confirms()), 1)
        self.assertEqual(self.backend.session.step, 1)
        result = error.as_result()
        self.assertFalse(result["ok"])
        self.assertEqual(result["context"]["guidance"]["stage_index"], 2)
        self.assertIn("没有提交", result["speech"])
        self.assertIn("已重新读取", result["speech"])
        self.assertIn("现在是第2步", result["speech"])
        self.assertLessEqual(size(result), MAX_CHARS)
        # 返回的新引用可以直接用，旧引用作废。
        self.assertTrue(
            self.call("submit_step_confirmation", context_ref=result["context_ref"])["accepted"]
        )
        self.assertEqual(self.backend.session.step, 2)
        sent = len(self.backend.calls)
        self.assertEqual(self.fails("pause_cooking", context_ref=ref).code, "CONTEXT_REQUIRED")
        self.assertEqual(len(self.backend.calls), sent)

    def test_status_change_is_not_retried(self) -> None:
        ref = self.ref()
        self.backend.session.status = "paused"
        self.backend.session.control += 1
        error = self.fails("submit_step_confirmation", context_ref=ref)
        self.assertEqual(error.code, "REVISION_CONFLICT")
        self.assertEqual(len(self.confirms()), 1)
        self.assertEqual(self.backend.session.step, 0)

    def test_timer_set_again_after_elapsed_is_retried(self) -> None:
        ref = self.timer_elapsed_ref()
        result = self.call("set_wait_timer", context_ref=ref, duration_seconds=20)
        self.assertTrue(result["accepted"])
        # 引用里的计时还在走，按改时提交；到点后编号和版本没变，重新提交一次。
        first, retry = [b for b in self.backend.posts if b["action"] == "adjust_wait_timer"]
        self.assertEqual(retry["payload"], first["payload"])
        self.assertEqual(self.backend.session.timer["status"], "scheduled")

    def test_correction_retry_keeps_focus_stage_target_and_confirmation(self) -> None:
        ref = self.timer_elapsed_ref()
        result = self.call("submit_step_correction", context_ref=ref, target_goal_id="prepare")
        self.assertTrue(result["accepted"])
        first, retry = [b for b in self.backend.posts if b["action"] == "correct_stage"]
        self.assertEqual(
            retry["payload"],
            {"focus_goal_id": "prepare", "stage_revision": 0, "target_goal_id": "prepare"},
        )
        self.assertEqual(retry["payload"], first["payload"])
        self.assertEqual(retry["confirmation"], "explicit")
        self.assertNotEqual(retry["request_id"], first["request_id"])

    def test_rejected_retry_returns_usable_ref(self) -> None:
        ref = self.timer_elapsed_ref()
        error = self.fails("submit_step_correction", context_ref=ref, target_goal_id="plate")
        self.assertEqual(error.code, "CONTRACT_INVALID")
        result = error.as_result()
        self.assertFalse(result["reread_required"])
        self.assertIn("这次纠正步骤没有提交", result["speech"])
        self.assertIn("工具参数无效", result["speech"])
        self.assertIn("现在是第1步", result["speech"])
        self.assertEqual(self.backend.session.step, 0)
        self.assertTrue(self.call("pause_cooking", context_ref=result["context_ref"])["accepted"])

    def test_rejected_retry_without_state_asks_to_reread(self) -> None:
        ref = self.timer_elapsed_ref()
        self.backend.snapshot_status = 503
        error = self.fails("submit_step_correction", context_ref=ref, target_goal_id="plate")
        result = error.as_result()
        self.assertTrue(result["reread_required"])
        self.assertNotIn("context_ref", result)
        self.assertIn("没有提交", result["speech"])
        self.assertNotIn("已重新读取", result["speech"])

    def test_long_step_conflict_keeps_ref_and_step(self) -> None:
        for length in (3500, 7000):
            with self.subTest(length=length):
                self.backend.session = Session()
                ref = self.ref()
                self.backend.session.phone_confirm()
                self.backend.session.instructions = ["长" * length]
                result = self.fails("submit_step_confirmation", context_ref=ref).as_result()
                self.assertLessEqual(size(result), MAX_CHARS)
                self.assertTrue(result["content_truncated"])
                self.assertEqual(result["context"]["guidance"]["title"], "炒制与调味")
                self.assertEqual(result["context"]["status"], "cooking")
                self.assertIn("这次确认步骤没有提交", result["speech"])
                self.assertIn("现在是第2步", result["speech"])
                self.assertTrue(
                    self.call("submit_step_confirmation", context_ref=result["context_ref"])[
                        "accepted"
                    ]
                )

    def test_foreign_rejection_is_unknown_and_not_retried(self) -> None:
        for override in ({"request_id": "someone-else"}, {"action": "pause"}):
            with self.subTest(override=override):
                self.backend.session = Session()
                ref = self.timer_elapsed_ref()
                self.backend.rejection_override = override
                sent = len(self.confirms())
                error = self.fails("submit_step_confirmation", context_ref=ref)
                self.assertEqual(error.code, "ACTION_RESULT_UNKNOWN")
                self.assertEqual(len(self.confirms()), sent + 1)
                self.backend.rejection_override = {}

    def test_foreign_rejection_in_success_status_is_unknown(self) -> None:
        ref = self.ref()
        receipt = {"accepted": False, "error_code": "REVISION_CONFLICT", "request_id": "other"}
        self.backend.reject = (200, {"data": receipt})
        error = self.fails("submit_step_confirmation", context_ref=ref)
        self.assertEqual(error.code, "ACTION_RESULT_UNKNOWN")
        self.assertEqual(len(self.confirms()), 1)

    def test_conflict_clears_unknown_record_of_same_request(self) -> None:
        ref = self.ref()
        self.backend.reject = (504, {})
        self.assertEqual(
            self.fails("submit_step_confirmation", context_ref=ref).code, "ACTION_RESULT_UNKNOWN"
        )
        self.backend.reject = None
        self.backend.session.phone_confirm()
        error = self.fails("submit_step_confirmation", context_ref=ref)
        self.assertEqual(error.code, "REVISION_CONFLICT")
        self.assertNotIn("previous_action", self.call("get_cooking_context"))

    def test_failure_message_matches_speech(self) -> None:
        ref = self.ref()
        self.backend.session.phone_confirm()
        result = self.fails("submit_step_confirmation", context_ref=ref).as_result()
        self.assertEqual(result["message"], result["speech"])
        self.assertNotIn(SUGGESTIONS["REVISION_CONFLICT"], result["message"])
        self.assertNotIn("再提交", result["message"])

    def test_any_step_field_change_blocks_retry(self) -> None:
        changes = {
            "world_model_version": lambda s: setattr(s, "world", s.world + 1),
            "goal_graph_version": lambda s: setattr(s, "graph", s.graph + 1),
            "stage_revision": lambda s: setattr(s, "stage_revision", s.stage_revision + 1),
            "focus_goal_id": lambda s: setattr(s, "step", 1),
            "status": lambda s: setattr(s, "status", "waiting_user_confirmation"),
        }
        for field, change in changes.items():
            with self.subTest(field=field):
                self.backend.session = Session()
                ref = self.ref()
                change(self.backend.session)
                self.backend.session.control += 1
                sent = len(self.confirms())
                error = self.fails("submit_step_confirmation", context_ref=ref)
                self.assertEqual(error.code, "REVISION_CONFLICT")
                self.assertEqual(len(self.confirms()), sent + 1)
                self.assertIn("没有提交", error.as_result()["speech"])

    def test_retry_that_conflicts_again_is_not_repeated(self) -> None:
        ref = self.timer_elapsed_ref()

        def bump(session: Session) -> None:
            session.control += 1

        self.backend.before_action = bump
        error = self.fails("submit_step_confirmation", context_ref=ref)
        self.assertEqual(error.code, "REVISION_CONFLICT")
        self.assertEqual(len(self.confirms()), 2)
        self.assertEqual(self.backend.session.step, 0)
        result = error.as_result()
        self.assertIn("没有提交", result["speech"])
        self.assertIn("现在是第1步", result["speech"])
        self.backend.before_action = None
        self.assertTrue(
            self.call("submit_step_confirmation", context_ref=result["context_ref"])["accepted"]
        )

    def test_failed_reread_does_not_claim_reread(self) -> None:
        ref = self.timer_elapsed_ref()
        self.backend.conflict_snapshot = False
        self.backend.snapshot_status = 503
        error = self.fails("submit_step_confirmation", context_ref=ref)
        self.assertEqual(error.code, "REVISION_CONFLICT")
        self.assertEqual(len(self.confirms()), 1)
        result = error.as_result()
        self.assertIn("没有提交", result["speech"])
        self.assertNotIn("已重新读取", result["speech"])
        self.assertNotIn("我先重新读取", result["speech"])
        self.assertNotIn("context_ref", result)
        self.assertTrue(result["reread_required"])

    def test_unknown_retry_result_is_reported_as_unknown(self) -> None:
        ref = self.timer_elapsed_ref()
        self.backend.fault = "closed"
        error = self.fails("submit_step_confirmation", context_ref=ref)
        self.assertEqual(error.code, "ACTION_RESULT_UNKNOWN")
        self.assertNotIn("没有提交", error.as_result()["speech"])
        self.backend.fault = ""
        result = self.call("get_cooking_context")
        self.assertEqual(result["previous_action"]["action"], "confirm_stage")
        self.assertTrue(result["previous_action"]["state_changed"])


class ConcurrentCallTest(RecoveryCase):
    def test_same_confirmation_twice_at_once_recovers_once(self) -> None:
        ref = self.timer_elapsed_ref()
        gate = threading.Barrier(2)
        seen = [0]

        def hold_first_two(session: Session) -> None:
            # 让两条首发请求都到达后再处理，两条都会拿到 409。
            seen[0] += 1
            if seen[0] <= 2:
                self.backend.lock.release()
                try:
                    gate.wait(0.5)
                except threading.BrokenBarrierError:
                    pass
                self.backend.lock.acquire()

        self.backend.before_action = hold_first_two
        results: list[dict] = []

        def confirm() -> None:
            try:
                results.append(self.call("submit_step_confirmation", context_ref=ref))
            except Exception as exc:  # noqa: BLE001
                results.append(exc.as_result())

        threads = [threading.Thread(target=confirm) for _ in range(2)]
        for thread in threads:
            thread.start()
        for thread in threads:
            thread.join(5)
        confirms = self.confirms()
        self.assertLessEqual(len(confirms), 2)
        self.assertLessEqual(len({body["request_id"] for body in confirms}), 2)
        self.assertEqual(self.backend.session.step, 1)
        self.assertEqual(len(results), 2)
        for result in results:
            self.assertTrue(result["ok"])
            self.assertNotIn("没有提交", result["speech"])
        self.assertEqual(sorted(result["replayed"] for result in results), [False, True])


class ResumedOnPhoneTest(RecoveryCase):
    """手机上暂停再继续后，会话代数变了：不重新提交，返回新引用和如实口播。"""

    def test_confirm_after_phone_pause_resume(self) -> None:
        ref = self.ref()
        self.backend.session.phone_pause_resume()
        error = self.fails("submit_step_confirmation", context_ref=ref)
        self.assertEqual(len(self.confirms()), 1)
        self.assertEqual(self.backend.session.step, 0)
        result = error.as_result()
        self.assertIn("这次确认步骤没有提交，做菜刚刚继续过", result["speech"])
        self.assertIn("现在是第1步", result["speech"])
        self.assertLessEqual(size(result), MAX_CHARS)
        self.assertTrue(
            self.call("submit_step_confirmation", context_ref=result["context_ref"])["accepted"]
        )
        self.assertEqual(self.backend.session.step, 1)

    def test_generation_stale_returns_new_ref(self) -> None:
        ref = self.ref()
        self.backend.session.phone_pause_resume()
        error = self.fails("set_wait_timer", context_ref=ref, duration_seconds=30)
        self.assertEqual(error.code, "GENERATION_STALE")
        timers = [body for body in self.backend.posts if body["action"] == "set_wait_timer"]
        self.assertEqual(len(timers), 1)
        self.assertIsNone(self.backend.session.timer)
        result = error.as_result()
        self.assertIn("这次设置计时没有提交，做菜刚刚继续过", result["speech"])
        self.assertIn("我已重新读取", result["speech"])
        self.assertTrue(
            self.call("set_wait_timer", context_ref=result["context_ref"], duration_seconds=30)[
                "accepted"
            ]
        )
        # 旧引用作废，不再发到 Backend。
        sent = len(self.backend.calls)
        self.assertEqual(self.fails("pause_cooking", context_ref=ref).code, "CONTEXT_REQUIRED")
        self.assertEqual(len(self.backend.calls), sent)

    def test_generation_stale_without_snapshot_reads_once(self) -> None:
        ref = self.ref()
        self.backend.session.phone_pause_resume()
        self.backend.conflict_snapshot = False
        before = self.snapshot_reads()
        error = self.fails("set_wait_timer", context_ref=ref, duration_seconds=30)
        self.assertIn("context_ref", error.as_result())
        self.assertEqual(self.snapshot_reads(), before + 1)

    def test_generation_stale_when_reread_fails(self) -> None:
        ref = self.ref()
        self.backend.session.phone_pause_resume()
        self.backend.conflict_snapshot = False
        self.backend.snapshot_status = 503
        error = self.fails("set_wait_timer", context_ref=ref, duration_seconds=30)
        result = error.as_result()
        self.assertIn("没有提交", result["speech"])
        self.assertNotIn("已重新读取", result["speech"])
        self.assertNotIn("context_ref", result)
        self.assertTrue(result["reread_required"])

    def test_started_on_phone_says_started(self) -> None:
        self.backend.session.status = "ready"
        ref = self.ref()
        session = self.backend.session
        session.status = "cooking"
        session.generation += 1
        session.control += 1
        error = self.fails("submit_step_confirmation", context_ref=ref)
        self.assertIn("做菜刚刚开始", error.as_result()["speech"])
        self.assertEqual(session.step, 0)


class NotStartedTest(RecoveryCase):
    def setUp(self) -> None:
        super().setUp()
        self.backend.session.status = "ready"

    def test_context_tells_user_to_start_on_phone(self) -> None:
        self.assertIn("请先在手机上点开始", self.call("get_cooking_context")["speech"])

    def test_action_before_start_explains_how_to_start(self) -> None:
        error = self.fails("submit_step_confirmation", context_ref=self.ref())
        self.assertEqual(error.code, "SESSION_NOT_ACTIVE")
        speech = error.as_result()["speech"]
        self.assertIn("没有提交", speech)
        self.assertIn("做菜还没开始，请先在手机上点开始", speech)
        self.assertNotIn("我先重新读取", speech)
        self.assertEqual(self.backend.session.step, 0)

    def test_action_on_paused_session_says_paused(self) -> None:
        self.backend.session.status = "paused"
        error = self.fails("submit_step_confirmation", context_ref=self.ref())
        speech = error.as_result()["speech"]
        self.assertIn("暂停", speech)
        self.assertNotIn("还没开始", speech)


class FailureSpeechTest(RecoveryCase):
    """失败注入：Backend 不改变状态，返回结果和口播都没有成功措辞。"""

    def state(self) -> tuple:
        session = self.backend.session
        return (
            session.step,
            session.status,
            session.control,
            session.world,
            session.graph,
            session.stage_revision,
            session.timer,
        )

    def check(self, fault: str, inject, sent: int = 1) -> None:
        for tool, values in TOOLS.items():
            with self.subTest(fault=fault, tool=tool):
                self.backend.session = Session()
                if tool == "resume_cooking":
                    self.backend.session.status = "paused"
                self.service = self.make_service()
                ref = self.ref()
                before = self.state()
                posts = len(self.backend.posts)
                inject()
                try:
                    error = self.fails(tool, context_ref=ref, **values)
                finally:
                    self.backend.reject = None
                    self.backend.delay = 0.0
                self.backend.wait_idle()
                result = error.as_result()
                self.assertFalse(result["ok"])
                if result["error_code"] != "ACTION_RESULT_UNKNOWN":
                    self.assertEqual(result["message"], result["speech"])
                for word in SUCCESS_WORDS:
                    self.assertNotIn(word, result["speech"])
                    self.assertNotIn(word, result["message"])
                self.assertEqual(self.state(), before)
                # 状态没有变化时不重新提交，结果未知时也不重试。
                self.assertEqual(len(self.backend.posts), posts + sent)

    def test_timeout(self) -> None:
        def inject() -> None:
            self.service.client.config = Config(self.backend.url, self.token, timeout_seconds=0.1)
            self.backend.reject = (503, {})
            self.backend.delay = 0.3

        self.check("timeout", inject)

    def test_applied_but_response_times_out(self) -> None:
        for tool, values in TOOLS.items():
            with self.subTest(tool=tool):
                self.backend.session = Session()
                if tool == "resume_cooking":
                    self.backend.session.status = "paused"
                self.service = self.make_service()
                ref = self.ref()
                control = self.backend.session.control
                self.service.client.config = Config(self.backend.url, self.token, timeout_seconds=0.1)
                self.backend.reply_delay = 0.3
                posts = len(self.backend.posts)
                try:
                    error = self.fails(tool, context_ref=ref, **values)
                finally:
                    self.backend.reply_delay = 0.0
                self.assertEqual(error.code, "ACTION_RESULT_UNKNOWN")
                for word in SUCCESS_WORDS:
                    self.assertNotIn(word, error.as_result()["speech"])
                self.backend.wait_idle()
                self.assertEqual(len(self.backend.posts), posts + 1)
                self.assertGreater(self.backend.session.control, control)
                self.service.client.config = Config(self.backend.url, self.token, timeout_seconds=2)
                if self.backend.session.status in {"forced_stopped", "completed"}:
                    continue
                previous = self.call("get_cooking_context")["previous_action"]
                self.assertTrue(previous["state_changed"])

    def test_conflict(self) -> None:
        rejection = {"accepted": False, "error_code": "REVISION_CONFLICT", "suggestion": "x"}

        def inject() -> None:
            self.backend.reject = (409, {"data": rejection, "error": {"code": "REVISION_CONFLICT"}})

        self.check("409", inject)

    def test_server_error(self) -> None:
        for status in (500, 502, 503):
            body = {"error": {"code": "INTERNAL_ERROR", "message": "synthetic"}}

            def inject(status: int = status) -> None:
                self.backend.reject = (status, body)

            self.check(f"{status}", inject)

    def test_connection_refused(self) -> None:
        url = f"http://127.0.0.1:{free_port()}"

        def inject() -> None:
            self.service.client.config = Config(url, self.token, timeout_seconds=1)

        self.check("refused", inject, sent=0)
