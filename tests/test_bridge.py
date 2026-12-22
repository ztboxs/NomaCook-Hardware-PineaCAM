from __future__ import annotations

import http.client
import json
import os
import stat
import tempfile
import threading
import time
import unittest
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from unittest import mock

from cam_bridge.backend import BackendClient
from cam_bridge.config import Config
from cam_bridge.errors import BridgeError
from cam_bridge.schema import TOOL_SCHEMAS, validate_tool_input
from cam_bridge.server import BridgeService, build_server
from tests.fake_backend import FakeBackend, Session

ROOT = Path(__file__).resolve().parent.parent
MAX_CHARS = 3800


def size(result: dict) -> int:
    return len(json.dumps(result, ensure_ascii=False, separators=(",", ":")))


class BridgeCase(unittest.TestCase):
    def setUp(self) -> None:
        self.backend = FakeBackend()
        self.addCleanup(self.backend.close)
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.token = Path(temp.name) / "device_access_token"
        self.token.write_text("test-device-token", encoding="utf-8")
        self.token.chmod(stat.S_IRUSR | stat.S_IWUSR)
        self.service = self.make_service()

    def make_service(self, timeout: float = 2.0) -> BridgeService:
        return BridgeService(
            BackendClient(Config(self.backend.url, self.token, timeout_seconds=timeout))
        )

    def call(self, tool: str, **values: object) -> dict:
        return self.service.call(tool, values)

    def fails(self, tool: str, **values: object) -> BridgeError:
        with self.assertRaises(BridgeError) as caught:
            self.service.call(tool, values)
        return caught.exception

    def ref(self) -> str:
        return self.call("get_cooking_context")["context_ref"]

    def observe(self, ref: str, name: str = "食材") -> dict:
        return self.call(
            "report_observation",
            context_ref=ref,
            observable_name=name,
            observed_value={"name": "西兰花"},
        )


class ContextTest(BridgeCase):
    def test_context_contains_real_step(self) -> None:
        result = self.call("get_cooking_context")
        guidance = result["context"]["guidance"]
        self.assertEqual(guidance["title"], "准备食材")
        self.assertEqual(guidance["instructions"], ["清洗并处理好西兰花，备齐工具。"])
        self.assertEqual(guidance["completion_prompt"], "准备好后告诉我。")
        self.assertEqual((guidance["stage_index"], guidance["stage_count"]), (1, 3))
        self.assertIs(guidance["awaiting_confirmation"], True)
        self.assertTrue(guidance["preparation"])
        self.assertEqual(result["context"]["status"], "cooking")
        self.assertEqual(self.backend.calls[0][2]["Authorization"], "Bearer test-device-token")

    def test_context_speech_reads_step(self) -> None:
        speech = self.call("get_cooking_context")["speech"]
        for text in ("第1步", "共3步", "准备食材", "清洗并处理好西兰花", "准备好后告诉我"):
            self.assertIn(text, speech)

    def test_only_reached_goals_are_correctable(self) -> None:
        self.backend.session.step = 1
        goals = self.call("get_cooking_context")["context"]["correctable_goals"]
        self.assertEqual(
            goals,
            [{"goal_id": "prepare", "state": "satisfied"}, {"goal_id": "cook", "state": "active"}],
        )

    def test_wait_timer_is_projected(self) -> None:
        self.call("set_wait_timer", context_ref=self.ref(), duration_seconds=60)
        timer = self.call("get_cooking_context")["context"]["wait_timer"]
        self.assertEqual((timer["status"], timer["step_ref"]), ("scheduled", "prepare"))
        self.assertIn("due_at", timer)

    def test_long_step_keeps_core_text(self) -> None:
        self.backend.session.instructions = ["长" * 2500]
        result = self.call("get_cooking_context")
        self.assertLessEqual(size(result), MAX_CHARS)
        guidance = result["context"]["guidance"]
        self.assertEqual(guidance["title"], "准备食材")
        self.assertEqual(guidance["instructions"], ["长" * 2500])
        self.assertEqual(guidance["completion_prompt"], "准备好后告诉我。")

    def test_long_step_can_be_reread_and_continued(self) -> None:
        ref = self.ref()
        self.backend.session.instructions = ["长" * 3500]
        self.assertTrue(self.call("submit_step_confirmation", context_ref=ref)["accepted"])
        result = self.call("get_cooking_context")
        self.assertLessEqual(size(result), MAX_CHARS)
        self.assertEqual(result["context"]["guidance"]["instructions"], ["长" * 3500])
        self.assertNotIn("content_truncated", result)
        self.assertTrue(self.call("pause_cooking", context_ref=result["context_ref"])["accepted"])

    def test_oversized_step_is_truncated_and_continued(self) -> None:
        ref = self.ref()
        instructions = ["先" * 1000, '换行\n和"引号"' * 1000]
        self.backend.session.instructions = instructions
        self.backend.fault = "closed"
        self.fails("submit_step_confirmation", context_ref=ref)
        self.backend.fault = ""
        result = self.call("get_cooking_context")
        self.assertLessEqual(size(result), MAX_CHARS)
        self.assertIs(result["content_truncated"], True)
        self.assertEqual(result["context"]["status"], "cooking")
        guidance = result["context"]["guidance"]
        self.assertEqual(guidance["title"], "炒制与调味")
        self.assertEqual(guidance["completion_prompt"], "确认熟度和口味都合适后告诉我。")
        self.assertEqual(guidance["instructions"][0], instructions[0])
        self.assertTrue(instructions[1].startswith(guidance["instructions"][1]))
        self.assertGreater(size(result), MAX_CHARS - 10)
        self.assertIn("没有读全", result["speech"])
        self.assertIn("可能已经生效", result["speech"])
        self.call("submit_step_confirmation", context_ref=result["context_ref"])
        self.assertEqual(self.backend.session.step, 2)

    def test_oversized_title_and_prompt_still_return_ref(self) -> None:
        snapshot = self.backend.session.snapshot()
        snapshot["guidance"].update(title="题" * 5000, completion_prompt="问" * 5000)
        self.backend.session.snapshot = lambda: snapshot
        result = self.call("get_cooking_context")
        self.assertLessEqual(size(result), MAX_CHARS)
        self.assertIs(result["content_truncated"], True)
        self.assertTrue(result["context"]["guidance"]["title"].startswith("题"))
        self.assertTrue(result["context_ref"])

    def test_no_active_session(self) -> None:
        self.backend.session = None
        result = self.call("get_cooking_context")
        self.assertTrue(result["ok"])
        self.assertFalse(result["active"])

    def test_stored_refs_are_bounded_and_dropped_on_session_change(self) -> None:
        first = self.ref()
        for _ in range(100):
            last = self.ref()
        self.assertEqual(self.fails("pause_cooking", context_ref=first).code, "CONTEXT_REQUIRED")
        self.backend.session = Session()
        self.ref()
        self.assertEqual(self.fails("pause_cooking", context_ref=last).code, "CONTEXT_REQUIRED")
        self.assertEqual(self.backend.posts, [])


class ActionTest(BridgeCase):
    def test_confirmation_request_shape(self) -> None:
        self.call("submit_step_confirmation", context_ref=self.ref())
        path, body, headers = self.backend.calls[-1]
        self.assertTrue(path.endswith("/cam-actions"))
        self.assertEqual(body["confirmation"], "explicit")
        self.assertEqual(body["payload"], {"focus_goal_id": "prepare", "stage_revision": 0})
        self.assertEqual(headers["Idempotency-Key"], body["request_id"])

    def test_success_returns_new_ref_for_next_action(self) -> None:
        ref = self.ref()
        first = self.call("submit_step_confirmation", context_ref=ref)
        self.assertNotEqual(first["context_ref"], ref)
        self.assertEqual(first["context"]["guidance"]["title"], "炒制与调味")
        self.assertIn("炒制与调味", first["speech"])
        second = self.call("submit_step_confirmation", context_ref=first["context_ref"])
        self.assertFalse(second["replayed"])
        self.assertEqual(self.backend.session.step, 2)
        self.assertLessEqual(size(second), MAX_CHARS)

    def test_confirming_last_step_reports_completion(self) -> None:
        ref = self.ref()
        for _ in range(3):
            result = self.call("submit_step_confirmation", context_ref=ref)
            ref = result["context_ref"]
        self.assertEqual(result["context"]["status"], "completed")
        self.assertEqual(result["speech"], "已确认当前步骤。所有步骤都已完成。")

    def test_replay_is_not_reported_as_current_state(self) -> None:
        ref = self.ref()
        self.call("submit_step_confirmation", context_ref=ref)
        replay = self.call("submit_step_confirmation", context_ref=ref)
        self.assertTrue(replay["replayed"])
        self.assertTrue(replay["reread_required"])
        self.assertIn("之前已经提交过", replay["speech"])
        self.assertNotIn("context_ref", replay)
        self.assertNotIn("context", replay)
        self.assertEqual(self.backend.session.step, 1)

    def test_used_ref_rejects_other_actions_locally(self) -> None:
        ref = self.ref()
        self.call("submit_step_confirmation", context_ref=ref)
        sent = len(self.backend.calls)
        self.assertEqual(self.fails("pause_cooking", context_ref=ref).code, "CONTEXT_REQUIRED")
        with self.assertRaises(BridgeError):
            self.observe(ref)
        self.assertEqual(len(self.backend.calls), sent)

    def test_rejected_action_does_not_use_up_ref(self) -> None:
        ref = self.ref()
        self.backend.reject = (409, {"error": {"code": "TIMER_ALREADY_ACTIVE", "message": "synthetic"}})
        error = self.fails("set_wait_timer", context_ref=ref, duration_seconds=60)
        self.assertEqual(error.code, "TIMER_ALREADY_ACTIVE")
        self.backend.reject = None
        self.assertTrue(self.call("pause_cooking", context_ref=ref)["accepted"])

    def test_wait_timer_uses_backend_mode(self) -> None:
        self.call("set_wait_timer", context_ref=self.ref(), duration_seconds=30)
        self.assertEqual(self.backend.posts[-1]["payload"]["mode"], "conversational")

    def test_missing_context_requires_reread(self) -> None:
        self.assertEqual(self.fails("pause_cooking", context_ref="nope").code, "CONTEXT_REQUIRED")

    def test_accepted_action_stays_successful_when_result_cannot_be_returned(self) -> None:
        for fault in ("huge_snapshot", "broken_snapshot"):
            with self.subTest(fault=fault):
                self.backend.session = Session()
                self.backend.fault = fault
                result = self.call("submit_step_confirmation", context_ref=self.ref())
                self.assertTrue(result["ok"])
                self.assertTrue(result["accepted"])
                self.assertTrue(result["reread_required"])
                self.assertNotIn("context_ref", result)
                self.assertLessEqual(size(result), MAX_CHARS)


class UnknownResultTest(BridgeCase):
    FAULTS = (
        "empty",
        "truncated",
        "bad_utf8",
        "no_data",
        "empty_data",
        "mismatch",
        "http_504",
        "http_503_unavailable",
        "http_504_coded",
        "http_500_coded",
        "no_replayed",
        "null_replayed",
        "text_replayed",
        "closed",
    )

    def test_untrusted_responses_are_unknown(self) -> None:
        for fault in self.FAULTS:
            with self.subTest(fault=fault):
                self.backend.session = Session()
                self.backend.fault = fault
                sent = len(self.backend.posts)
                error = self.fails("submit_step_confirmation", context_ref=self.ref())
                self.assertEqual(error.code, "ACTION_RESULT_UNKNOWN")
                self.assertFalse(error.retryable)
                self.assertEqual(len(self.backend.posts), sent + 1)

    def test_action_timeout_is_unknown(self) -> None:
        ref = self.ref()
        self.service.client.config = Config(self.backend.url, self.token, timeout_seconds=0.1)
        self.backend.delay = 0.4
        error = self.fails("pause_cooking", context_ref=ref)
        self.assertEqual(error.code, "ACTION_RESULT_UNKNOWN")
        self.assertFalse(error.retryable)
        self.assertIn("不确定", error.as_result()["speech"])

    def test_unsent_action_is_not_unknown(self) -> None:
        ref = self.ref()
        self.backend.close()
        error = self.fails("pause_cooking", context_ref=ref)
        self.assertEqual(error.code, "MEDIA_UNAVAILABLE")

    def test_structured_rejections_are_not_unknown(self) -> None:
        ref = self.ref()
        for status, code in ((503, "DEVICE_OFFLINE"), (409, "REVISION_CONFLICT")):
            rejection = {"accepted": False, "error_code": code, "suggestion": "x"}
            self.backend.reject = (status, {"data": rejection, "error": {"code": code}})
            self.assertEqual(self.fails("pause_cooking", context_ref=ref).code, code)
        self.assertNotIn("previous_action", self.call("get_cooking_context"))

    def test_next_context_reports_unknown_action_that_took_effect(self) -> None:
        self.backend.fault = "closed"
        self.fails("submit_step_confirmation", context_ref=self.ref())
        self.backend.fault = ""
        result = self.call("get_cooking_context")
        self.assertEqual(
            result["previous_action"],
            {"action": "confirm_stage", "step": "准备食材", "state_changed": True},
        )
        self.assertIn("可能已经生效", result["speech"])
        self.assertIn("炒制与调味", result["speech"])
        self.assertNotIn("previous_action", self.call("get_cooking_context"))

    def test_next_context_reports_unknown_action_without_change(self) -> None:
        self.backend.reject = (504, {})
        self.fails("submit_step_confirmation", context_ref=self.ref())
        result = self.call("get_cooking_context")
        self.assertIs(result["previous_action"]["state_changed"], False)
        self.assertIn("没有变化", result["speech"])

    def test_unknown_finish_is_reported_after_session_is_gone(self) -> None:
        self.backend.fault = "closed"
        self.fails("finish_cooking", context_ref=self.ref())
        result = self.call("get_cooking_context")
        self.assertFalse(result["active"])
        self.assertEqual(result["previous_action"]["action"], "finish")
        self.assertIs(result["previous_action"]["state_changed"], True)

    def test_retrying_unknown_action_replays_without_advancing(self) -> None:
        ref = self.ref()
        self.backend.fault = "closed"
        self.fails("submit_step_confirmation", context_ref=ref)
        self.backend.fault = ""
        self.assertTrue(self.call("submit_step_confirmation", context_ref=ref)["replayed"])
        self.assertEqual(self.backend.session.step, 1)
        self.assertNotIn("previous_action", self.call("get_cooking_context"))

    def test_replay_without_flag_is_not_reported_as_success(self) -> None:
        ref = self.ref()
        second = self.call("submit_step_confirmation", context_ref=ref)["context_ref"]
        self.call("submit_step_confirmation", context_ref=second)
        self.backend.fault = "no_replayed"
        error = self.fails("submit_step_confirmation", context_ref=ref)
        self.assertEqual(error.code, "ACTION_RESULT_UNKNOWN")
        self.assertFalse(error.retryable)
        self.assertEqual(self.backend.session.step, 2)

    def test_unrelated_success_keeps_previous_action(self) -> None:
        lost, other = self.ref(), self.ref()
        self.backend.reject = (504, {})
        self.fails("submit_step_confirmation", context_ref=lost)
        self.backend.reject = None
        self.call("pause_cooking", context_ref=other)
        previous = self.call("get_cooking_context")["previous_action"]
        self.assertEqual(previous["action"], "confirm_stage")
        self.assertNotIn("previous_action", self.call("get_cooking_context"))

    def test_valid_response_framings_are_accepted(self) -> None:
        for framing in ("chunked_close", "until_close"):
            with self.subTest(framing=framing):
                self.backend.session = Session()
                self.backend.fault = framing
                result = self.call("submit_step_confirmation", context_ref=self.ref())
                self.assertIn("context_ref", result)

    def test_redirect_is_not_followed(self) -> None:
        self.backend.fault = "redirect"
        self.fails("pause_cooking", context_ref=self.ref())
        self.assertFalse(any(path == "/elsewhere" for path, _, _ in self.backend.calls))


class ObservationTest(BridgeCase):
    def payloads(self) -> list[dict]:
        return [body["payload"] for body in self.backend.posts]

    def test_metadata_is_bridge_owned(self) -> None:
        self.observe(self.ref())
        payload = self.payloads()[0]
        self.assertEqual(payload["source_type"], "vision")
        self.assertEqual(payload["availability"], "available")
        self.assertEqual(payload["stream_sequence"], 1)
        self.assertTrue(payload["observed_at"].endswith("Z"))
        self.assertIn("nomacook-cam-bridge", payload["tool_version"])

    def test_observation_keeps_ref_usable(self) -> None:
        ref = self.ref()
        self.observe(ref)
        self.observe(ref)
        self.assertEqual([item["stream_sequence"] for item in self.payloads()], [1, 2])
        self.assertTrue(self.call("submit_step_confirmation", context_ref=ref)["accepted"])

    def test_rejection_does_not_block_or_advance(self) -> None:
        stale = self.ref()
        self.backend.session.control += 1
        with self.assertRaises(BridgeError) as caught:
            self.observe(stale)
        self.assertEqual(caught.exception.code, "REVISION_CONFLICT")
        self.assertTrue(self.observe(self.ref())["accepted"])
        self.assertEqual([item["stream_sequence"] for item in self.payloads()], [1, 1])

    def test_unknown_result_starts_new_stream(self) -> None:
        for fault in ("closed", "http_503_unavailable", "http_504_coded"):
            with self.subTest(fault=fault):
                ref = self.ref()
                self.backend.fault = fault
                with self.assertRaises(BridgeError) as caught:
                    self.observe(ref)
                self.assertEqual(caught.exception.code, "ACTION_RESULT_UNKNOWN")
                self.backend.fault = ""
                self.assertTrue(self.observe(ref, "另一个")["accepted"])
                lost, fresh = self.payloads()[-2:]
                self.assertNotEqual(lost["stream_id"], fresh["stream_id"])
                self.assertEqual(fresh["stream_sequence"], 1)

    def test_unknown_observation_is_not_reported_as_previous_action(self) -> None:
        self.backend.fault = "closed"
        with self.assertRaises(BridgeError):
            self.observe(self.ref())
        self.assertNotIn("previous_action", self.call("get_cooking_context"))

    def test_new_session_and_new_generation_restart_sequence(self) -> None:
        first = self.backend.session
        self.observe(self.ref())
        self.backend.session = Session()
        self.assertTrue(self.observe(self.ref())["accepted"])
        self.backend.session.generation += 1
        self.assertTrue(self.observe(self.ref())["accepted"])
        self.backend.session = first
        self.assertTrue(self.observe(self.ref())["accepted"])

    def test_model_supplies_only_content(self) -> None:
        properties = TOOL_SCHEMAS["report_observation"]["properties"]
        self.assertEqual(
            set(properties), {"context_ref", "observable_name", "observed_value", "confidence"}
        )


class DeadlineTest(BridgeCase):
    def assert_fast(self, started: float, limit: float = 0.9) -> None:
        self.assertLess(time.monotonic() - started, limit)

    def test_both_reads_share_one_deadline(self) -> None:
        self.service = self.make_service(0.4)
        self.backend.delay = 0.3
        started = time.monotonic()
        self.assertEqual(self.fails("get_cooking_context").code, "MEDIA_UNAVAILABLE")
        self.assert_fast(started)

    def test_slow_body_is_cut_off(self) -> None:
        for fault in ("slow_body", "stalled_body"):
            with self.subTest(fault=fault):
                self.backend.session = Session()
                self.service = self.make_service(0.4)
                ref = self.ref()
                self.backend.fault = fault
                started = time.monotonic()
                self.assertEqual(
                    self.fails("pause_cooking", context_ref=ref).code, "ACTION_RESULT_UNKNOWN"
                )
                self.assert_fast(started)

    def test_waiting_for_observation_lock_counts(self) -> None:
        self.service = self.make_service(0.4)
        ref = self.ref()
        self.backend.delay = 0.3
        errors: list[str] = []

        def run() -> None:
            try:
                self.observe(ref)
            except BridgeError as exc:
                errors.append(exc.code)

        started = time.monotonic()
        threads = [threading.Thread(target=run) for _ in range(4)]
        for thread in threads:
            thread.start()
        for thread in threads:
            thread.join()
        self.assert_fast(started)
        self.assertGreaterEqual(len(errors), 2)


class ProxyTest(BridgeCase):
    def test_environment_proxy_never_sees_token(self) -> None:
        seen: list[str] = []

        class Proxy(BaseHTTPRequestHandler):
            def do_GET(self) -> None:  # noqa: N802
                seen.append(self.path)
                self.send_error(502)

            def log_message(self, *_args: object) -> None:
                pass

        proxy = ThreadingHTTPServer(("127.0.0.1", 0), Proxy)
        threading.Thread(target=proxy.serve_forever, args=(0.02,), daemon=True).start()
        self.addCleanup(proxy.server_close)
        self.addCleanup(proxy.shutdown)
        url = f"http://127.0.0.1:{proxy.server_port}"
        env = {"http_proxy": url, "HTTP_PROXY": url, "all_proxy": url, "no_proxy": "x"}
        with mock.patch.dict(os.environ, env):
            self.service = self.make_service()
            self.assertTrue(self.call("get_cooking_context")["active"])
        self.assertEqual(seen, [])


class ConfigTest(unittest.TestCase):
    def load(self, **env: str) -> Config:
        base = {"NOMACOOK_BACKEND_URL": "https://backend.example.test"}
        with mock.patch.dict(os.environ, {**base, **env}, clear=True):
            return Config.from_env()

    def test_backend_url_must_be_exact_origin(self) -> None:
        self.assertEqual(self.load().backend_url, "https://backend.example.test")
        self.load(NOMACOOK_BACKEND_URL="http://127.0.0.1:8080/")
        for url in (
            "http://localhost.evil.example",
            "http://127.0.0.1.evil.example",
            "https://backend.example.test/prefix",
            "https://backend.example.test:99999",
            "https://backend.example.test:abc",
            "https://backend.example.test:0",
            "https://user:pw@backend.example.test",
            "https://backend.example.test?x=1",
        ):
            with self.subTest(url=url), self.assertRaises(BridgeError):
                self.load(NOMACOOK_BACKEND_URL=url)

    def test_bridge_listens_on_loopback_only(self) -> None:
        with self.assertRaises(BridgeError):
            self.load(NOMACOOK_BRIDGE_HOST="0.0.0.0")

    def test_tool_timeout_stays_below_harness_timeout(self) -> None:
        self.assertEqual(self.load().timeout_seconds, 10)
        self.assertEqual(self.load(NOMACOOK_TOOL_TIMEOUT="12").timeout_seconds, 12)
        for value in ("12.1", "0", "nan"):
            with self.subTest(value=value), self.assertRaises(BridgeError):
                self.load(NOMACOOK_TOOL_TIMEOUT=value)

    def test_token_must_be_private_regular_file(self) -> None:
        with tempfile.TemporaryDirectory() as temp:
            token = Path(temp) / "token"
            token.write_text("x")
            token.chmod(0o640)
            with self.assertRaises(BridgeError):
                Config("http://127.0.0.1", token).read_token()
            token.chmod(0o600)
            self.assertEqual(Config("http://127.0.0.1", token).read_token(), "x")
            link = Path(temp) / "link"
            link.symlink_to(token)
            directory = Path(temp) / "directory"
            directory.mkdir(mode=0o700)
            for path in (link, directory):
                with self.subTest(path=path.name), self.assertRaises(BridgeError):
                    Config("http://127.0.0.1", path).read_token()


class SchemaTest(unittest.TestCase):
    def test_exported_harness_format(self) -> None:
        exported = json.loads((ROOT / "schemas/cpm-tools.json").read_text(encoding="utf-8"))
        tools = exported["tools"]["custom"]["http"]
        self.assertEqual({item["name"] for item in tools}, set(TOOL_SCHEMAS))
        for item in tools:
            self.assertEqual(
                set(item),
                {
                    "name",
                    "description",
                    "url",
                    "parameters",
                    "foreground",
                    "background",
                    "timeoutSeconds",
                    "maxResultChars",
                },
            )
            self.assertTrue(item["foreground"])
            self.assertFalse(item["background"])
            # 预装 Harness 1.1.13 实测：大于 120 时整个工具被跳过，模型看不到。
            self.assertLessEqual(item["timeoutSeconds"], 120)
            self.assertEqual(item["timeoutSeconds"], 120 if item["name"] == "wait_for_timer" else 15)
            self.assertEqual(item["maxResultChars"], MAX_CHARS)
            self.assertEqual(item["parameters"], TOOL_SCHEMAS[item["name"]])

    def test_model_cannot_supply_bridge_metadata(self) -> None:
        self.assertTrue(
            validate_tool_input("pause_cooking", {"context_ref": "ctx", "request_id": "bad"})
        )


class ServerTest(BridgeCase):
    def setUp(self) -> None:
        super().setUp()
        server = build_server(Config(self.backend.url, self.token, listen_port=0))
        threading.Thread(target=server.serve_forever, args=(0.02,), daemon=True).start()
        self.addCleanup(server.server_close)
        self.addCleanup(server.shutdown)
        self.connection = http.client.HTTPConnection("127.0.0.1", server.server_port, timeout=3)
        self.addCleanup(self.connection.close)

    def post(self, path: str, body: bytes) -> tuple[http.client.HTTPResponse, dict]:
        self.connection.request("POST", path, body=body)
        response = self.connection.getresponse()
        return response, json.loads(response.read())

    def test_unknown_tool_closes_connection_after_draining(self) -> None:
        response, _ = self.post("/tools/unknown", b"{}")
        self.assertEqual(response.status, 404)
        self.assertEqual(response.getheader("Connection"), "close")

    def test_non_object_body_gets_structured_error(self) -> None:
        for body in (b"[]", b'"x"', b"null", b"{", b"\xff"):
            with self.subTest(body=body):
                response, result = self.post("/tools/get_cooking_context", body)
                self.assertEqual(response.status, 200)
                self.assertEqual(result["error_code"], "CONTRACT_INVALID")

    def test_rejection_speech_does_not_guess_the_cause(self) -> None:
        self.assertNotIn("步骤已变化", BridgeError("REVISION_CONFLICT", "").as_result()["speech"])
        speech = BridgeError("SESSION_NOT_ACTIVE", "").as_result()["speech"]
        self.assertNotIn("已经不在", speech)


if __name__ == "__main__":
    unittest.main()
