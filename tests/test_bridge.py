from __future__ import annotations

import json
import os
import stat
import tempfile
import threading
import time
import unittest
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path

from cam_bridge.backend import BackendClient
from cam_bridge.config import Config
from cam_bridge.errors import BridgeError
from cam_bridge.schema import TOOL_SCHEMAS, validate_tool_input
from cam_bridge.server import BridgeService


class FakeBackend(BaseHTTPRequestHandler):
    calls: list[tuple[str, dict, dict[str, str]]] = []
    delay = 0
    action_status = 200

    def do_GET(self):  # noqa: N802
        if self.delay:
            time.sleep(self.delay)
        self.__class__.calls.append((self.path, {}, dict(self.headers)))
        if self.path.endswith("assignments/current"):
            self._json(200, {"data": {"session": {"session_id": "session-1"}, "control_snapshot_url": "/api/hardware/v1/cooking-sessions/session-1/control-snapshot"}})
        elif self.path.endswith("control-snapshot"):
            self._json(200, {"data": {"session_id": "session-1", "current_step": {"id": "step-1"}, "control_revision": 2}})
        else:
            self._json(404, {"error": {"code": "RESOURCE_NOT_FOUND", "message": "missing"}})

    def do_POST(self):  # noqa: N802
        length = int(self.headers["Content-Length"])
        body = json.loads(self.rfile.read(length))
        self.__class__.calls.append((self.path, body, dict(self.headers)))
        if self.action_status != 200:
            self._json(self.action_status, {"data": {"accepted": False, "error_code": "REVISION_CONFLICT", "suggestion": "请重新读取当前步骤。"}})
            return
        self._json(200, {"data": {"accepted": True, "request_id": body["request_id"], "action": body["action"], "message": "已确认当前步骤", "replayed": False}})

    def _json(self, status, value):
        raw = json.dumps(value).encode()
        self.send_response(status)
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(raw)))
        self.end_headers()
        self.wfile.write(raw)

    def log_message(self, *_args):
        pass


class BridgeTest(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        FakeBackend.calls = []
        cls.httpd = ThreadingHTTPServer(("127.0.0.1", 0), FakeBackend)
        cls.thread = threading.Thread(target=cls.httpd.serve_forever, daemon=True)
        cls.thread.start()
        cls.temp = tempfile.TemporaryDirectory()
        cls.token = Path(cls.temp.name) / "device_access_token"
        cls.token.write_text("test-device-token", encoding="utf-8")
        cls.token.chmod(stat.S_IRUSR | stat.S_IWUSR)
        cls.config = Config(f"http://127.0.0.1:{cls.httpd.server_port}", cls.token, timeout_seconds=0.5)
        cls.service = BridgeService(BackendClient(cls.config))

    @classmethod
    def tearDownClass(cls):
        cls.httpd.shutdown()
        cls.temp.cleanup()

    def setUp(self):
        FakeBackend.calls.clear()
        FakeBackend.action_status = 200
        FakeBackend.delay = 0

    def common(self):
        return {"session_id": "session-1", "request_id": "req-1", "input_turn_ref": "turn-1", "session_generation": 1, "base_world_model_version": 3, "base_goal_graph_version": 4, "base_control_revision": 2}

    def test_context_reads_assignment_and_snapshot_with_device_token(self):
        result = self.service.call("get_cooking_context", {})
        self.assertTrue(result["active"])
        self.assertEqual(result["control_snapshot"]["control_revision"], 2)
        self.assertEqual(FakeBackend.calls[0][2]["Authorization"], "Bearer test-device-token")
        self.assertEqual(len(FakeBackend.calls), 2)

    def test_confirmation_maps_to_contract_and_idempotency(self):
        values = self.common() | {"focus_goal_id": "goal-1", "stage_revision": 3}
        result = self.service.call("submit_step_confirmation", values)
        self.assertTrue(result["ok"])
        path, body, headers = FakeBackend.calls[0]
        self.assertTrue(path.endswith("/session-1/cam-actions"))
        self.assertEqual(body["action"], "confirm_stage")
        self.assertEqual(body["confirmation"], "explicit")
        self.assertEqual(body["payload"], {"focus_goal_id": "goal-1", "stage_revision": 3})
        self.assertEqual(headers["Idempotency-Key"], "req-1")
        self.assertEqual(body["request_id"], headers["Idempotency-Key"])

    def test_rejected_backend_becomes_speech_error(self):
        FakeBackend.action_status = 409
        with self.assertRaises(BridgeError) as caught:
            self.service.call("pause_cooking", self.common())
        self.assertEqual(caught.exception.code, "REVISION_CONFLICT")
        self.assertIn("重新读取", caught.exception.as_result()["speech"])

    def test_timeout_is_retryable_media_error(self):
        FakeBackend.delay = 0.8
        with self.assertRaises(BridgeError) as caught:
            self.service.call("get_cooking_context", {})
        self.assertEqual(caught.exception.code, "MEDIA_UNAVAILABLE")
        self.assertTrue(caught.exception.retryable)

    def test_token_file_permissions_are_checked(self):
        self.token.chmod(stat.S_IRUSR | stat.S_IWUSR | stat.S_IRGRP)
        with self.assertRaises(BridgeError):
            self.config.read_token()
        self.token.chmod(stat.S_IRUSR | stat.S_IWUSR)


class SchemaTest(unittest.TestCase):
    def test_exported_json_schema_matches_runtime_catalog(self):
        exported = json.loads(Path("schemas/cpm-tools.json").read_text(encoding="utf-8"))
        self.assertEqual({item["name"] for item in exported["tools"]}, set(TOOL_SCHEMAS))
        for item in exported["tools"]:
            self.assertEqual(item["inputSchema"], TOOL_SCHEMAS[item["name"]])

    def test_schema_catalog_has_exact_tools(self):
        self.assertEqual(set(TOOL_SCHEMAS), {"get_cooking_context", "submit_step_confirmation", "submit_step_correction", "report_observation", "set_wait_timer", "pause_cooking", "resume_cooking", "finish_cooking"})

    def test_schema_rejects_unknown_and_missing_fields(self):
        self.assertTrue(validate_tool_input("get_cooking_context", {"unexpected": 1}))
        self.assertTrue(validate_tool_input("pause_cooking", {"request_id": "x"}))

    def test_schema_accepts_observation_without_raw_media(self):
        value = {
            "session_id": "s", "request_id": "r", "input_turn_ref": "t", "session_generation": 1,
            "base_world_model_version": 3, "base_goal_graph_version": 4, "base_control_revision": 2,
            "producer_ref": "o5", "stream_id": "camera", "stream_sequence": 1, "observation_id": "o-1",
            "source_type": "model_observation", "observed_at": "2026-12-20T12:00:00Z", "availability": "available",
            "observable_name": "ingredient", "observed_value": {"name": "tomato"}, "tool_version": "o5-1",
        }
        self.assertEqual(validate_tool_input("report_observation", value), [])


if __name__ == "__main__":
    unittest.main()
