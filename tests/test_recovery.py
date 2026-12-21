"""版本冲突后的恢复、会话未开始的话术，以及失败时不说成功。"""

from __future__ import annotations

import socket

from cam_bridge.config import Config
from tests.fake_backend import Session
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
        result = self.call("submit_step_confirmation", context_ref=ref)
        self.assertTrue(result["accepted"])
        self.assertEqual(self.backend.session.step, 1)
        reads = [path for path, body, _ in self.backend.calls if body is None]
        self.assertTrue(reads[-1].endswith("/control-snapshot"))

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
        error = self.fails("set_wait_timer", context_ref=ref, duration_seconds=30)
        self.assertIn("context_ref", error.as_result())
        reads = [path for path, body, _ in self.backend.calls if body is None]
        self.assertTrue(reads[-1].endswith("/control-snapshot"))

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
                result = error.as_result()
                self.assertFalse(result["ok"])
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
