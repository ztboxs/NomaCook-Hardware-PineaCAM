from __future__ import annotations

import http.client
import os
import json
import stat
import tempfile
import threading
import time
import unittest
import uuid
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path

from cam_bridge.backend import BackendClient
from cam_bridge.config import Config
from cam_bridge.errors import BridgeError
from cam_bridge.schema import TOOL_SCHEMAS, validate_tool_input
from cam_bridge.server import BridgeService, build_server


SESSION_ID = str(uuid.uuid4())


class FakeBackend(BaseHTTPRequestHandler):
    calls: list[tuple[str, dict, dict[str, str]]] = []
    delay = 0.0
    action_status = 200
    action_mode = "ok"

    def do_GET(self):  # noqa: N802
        if self.delay:
            time.sleep(self.delay)
        self.__class__.calls.append((self.path, {}, dict(self.headers)))
        if self.path.endswith("assignments/current"):
            self._json(200, {"data": {"session": {"session_id": SESSION_ID, "session_generation": 1}, "control_snapshot_url": f"/api/hardware/v1/cooking-sessions/{SESSION_ID}/control-snapshot"}})
        elif self.path.endswith("control-snapshot"):
            self._json(200, {"data": {"session_id": SESSION_ID, "session_generation": 1, "world_model_version": 3, "goal_graph_version": 4, "control_revision": 2, "goal_graph": {"focus_goal_id": "goal-1", "stage_revision": 0}, "current_step": {"id": "step-1", "title": "切菜", "description": "x" * 10000}}})
        else:
            self._json(404, {"error": {"code": "RESOURCE_NOT_FOUND", "message": "missing"}})

    def do_POST(self):  # noqa: N802
        length = int(self.headers.get("Content-Length", "0"))
        body = json.loads(self.rfile.read(length))
        self.__class__.calls.append((self.path, body, dict(self.headers)))
        if self.delay:
            time.sleep(self.delay)
        if self.action_status != 200:
            self._json(self.action_status, {"error": {"code": "DEVICE_OFFLINE", "message": "offline"}})
            return
        if self.action_mode == "empty":
            self._json(200, {"data": {}})
            return
        if self.action_mode == "mismatch":
            self._json(200, {"data": {"accepted": True, "request_id": "wrong", "action": "wrong"}})
            return
        if self.action_mode == "redirect":
            self.send_response(302)
            self.send_header("Location", "http://evil.example/cam-actions")
            self.end_headers()
            return
        if self.action_mode == "rejected":
            self._json(200, {"data": {"accepted": False, "error_code": "TIMER_ALREADY_ACTIVE", "suggestion": "当前已经有等待计时。"}})
            return
        result = {"accepted": True, "request_id": body["request_id"], "action": body["action"], "message": "已确认当前步骤", "replayed": False, "session_snapshot": {"status": "active", "control_revision": 3, "world_model_version": 3, "goal_graph_version": 4}}
        self._json(200, {"data": result})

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
        threading.Thread(target=cls.httpd.serve_forever, daemon=True).start()
        cls.temp = tempfile.TemporaryDirectory()
        cls.token = Path(cls.temp.name) / "device_access_token"
        cls.token.write_text("test-device-token", encoding="utf-8")
        cls.token.chmod(stat.S_IRUSR | stat.S_IWUSR)
        cls.config = Config(f"http://127.0.0.1:{cls.httpd.server_port}", cls.token, timeout_seconds=0.5, context_timeout_seconds=1.0)
        cls.service = BridgeService(BackendClient(cls.config))

    @classmethod
    def tearDownClass(cls):
        cls.httpd.shutdown()
        cls.temp.cleanup()

    def setUp(self):
        FakeBackend.calls.clear()
        FakeBackend.action_status = 200
        FakeBackend.action_mode = "ok"
        FakeBackend.delay = 0

    def context_ref(self):
        result = self.service.call("get_cooking_context", {})
        self.assertLess(len(json.dumps(result, ensure_ascii=False)), self.config.max_result_chars)
        return result["context_ref"]

    def test_context_is_compact_and_stores_ref(self):
        result = self.service.call("get_cooking_context", {})
        self.assertTrue(result["active"])
        self.assertIn("base_world_model_version", result)
        self.assertNotIn("assignment", result)
        self.assertNotIn("control_snapshot", result)
        self.assertLess(len(json.dumps(result, ensure_ascii=False)), 3800)
        self.assertEqual(FakeBackend.calls[0][2]["Authorization"], "Bearer test-device-token")

    def test_confirmation_generates_stable_ids_and_explicit_payload(self):
        ref = self.context_ref()
        first = self.service.call("submit_step_confirmation", {"context_ref": ref})
        second = self.service.call("submit_step_confirmation", {"context_ref": ref})
        self.assertEqual(first["request_id"], second["request_id"])
        path, body, headers = FakeBackend.calls[-2]
        self.assertTrue(path.endswith("/cam-actions"))
        self.assertEqual(body["confirmation"], "explicit")
        self.assertEqual(body["payload"]["stage_revision"], 0)
        self.assertEqual(headers["Idempotency-Key"], body["request_id"])
        self.assertNotIn("request_id", {"context_ref": ref})

    def test_wait_timer_uses_backend_mode(self):
        ref = self.context_ref()
        self.service.call("set_wait_timer", {"context_ref": ref, "duration_seconds": 30})
        body = FakeBackend.calls[-1][1]
        self.assertEqual(body["payload"]["mode"], "conversational")

    def test_observation_metadata_is_bridge_owned(self):
        ref = self.context_ref()
        values = {"context_ref": ref, "observable_name": "ingredient", "observed_value": {"name": "tomato"}, "availability": "available", "tool_version": "o5"}
        self.service.call("report_observation", values)
        body = FakeBackend.calls[-1][1]
        payload = body["payload"]
        self.assertEqual(payload["source_type"], "vision")
        self.assertEqual(payload["stream_sequence"], 1)
        self.assertTrue(payload["observed_at"].endswith("Z"))
        self.assertNotIn("observed_at", values)

    def test_missing_context_requires_reread(self):
        with self.assertRaises(BridgeError) as caught:
            self.service.call("pause_cooking", {"context_ref": "ctx-missing"})
        self.assertEqual(caught.exception.code, "CONTEXT_REQUIRED")

    def test_rejected_backend_preserves_error_code(self):
        ref = self.context_ref()
        FakeBackend.action_mode = "rejected"
        with self.assertRaises(BridgeError) as caught:
            self.service.call("set_wait_timer", {"context_ref": ref, "duration_seconds": 30})
        self.assertEqual(caught.exception.code, "TIMER_ALREADY_ACTIVE")

    def test_mismatched_action_response_fails(self):
        ref = self.context_ref()
        FakeBackend.action_mode = "mismatch"
        with self.assertRaises(BridgeError):
            self.service.call("pause_cooking", {"context_ref": ref})

    def test_redirect_is_not_followed(self):
        ref = self.context_ref()
        FakeBackend.action_mode = "redirect"
        with self.assertRaises(BridgeError) as caught:
            self.service.call("pause_cooking", {"context_ref": ref})
        self.assertEqual(caught.exception.code, "MEDIA_UNAVAILABLE")
        self.assertEqual(len(FakeBackend.calls), 3)

    def test_incomplete_action_response_fails(self):
        ref = self.context_ref()
        FakeBackend.action_mode = "empty"
        with self.assertRaises(BridgeError):
            self.service.call("pause_cooking", {"context_ref": ref})

    def test_action_timeout_is_unknown_and_not_retryable(self):
        config = Config(self.config.backend_url, self.token, timeout_seconds=0.05, context_timeout_seconds=1)
        service = BridgeService(BackendClient(config))
        ref = service.call("get_cooking_context", {})["context_ref"]
        FakeBackend.delay = 0.8
        with self.assertRaises(BridgeError) as caught:
            service.call("pause_cooking", {"context_ref": ref})
        self.assertEqual(caught.exception.code, "ACTION_RESULT_UNKNOWN")
        self.assertFalse(caught.exception.retryable)
        self.assertIn("不确定", caught.exception.as_result()["speech"])

    def test_context_has_total_timeout(self):
        FakeBackend.delay = 0.1
        config = Config(self.config.backend_url, self.token, timeout_seconds=0.5, context_timeout_seconds=0.15)
        with self.assertRaises(BridgeError):
            BridgeService(BackendClient(config)).call("get_cooking_context", {})

    def test_token_file_permissions_are_checked(self):
        self.token.chmod(stat.S_IRUSR | stat.S_IWUSR | stat.S_IRGRP)
        with self.assertRaises(BridgeError):
            self.config.read_token()
        self.token.chmod(stat.S_IRUSR | stat.S_IWUSR)


class SchemaAndConfigTest(unittest.TestCase):
    def test_exported_harness_format(self):
        exported = json.loads(Path("schemas/cpm-tools.json").read_text(encoding="utf-8"))
        tools = exported["tools"]["custom"]["http"]
        self.assertEqual({item["name"] for item in tools}, set(TOOL_SCHEMAS))
        for item in tools:
            self.assertEqual(set(item), {"name", "description", "url", "parameters", "foreground", "background", "timeoutSeconds", "maxResultChars"})
            self.assertTrue(item["foreground"])
            self.assertFalse(item["background"])
            self.assertLessEqual(item["maxResultChars"], 3800)
            self.assertEqual(item["parameters"], TOOL_SCHEMAS[item["name"]])

    def test_model_cannot_supply_bridge_metadata(self):
        self.assertTrue(validate_tool_input("pause_cooking", {"context_ref": "ctx", "request_id": "bad"}))
        self.assertFalse(validate_tool_input("submit_step_correction", {"context_ref": "ctx", "target_goal_id": "goal"}))

    def test_host_validation_is_exact(self):
        old_url = os.environ.get("NOMACOOK_BACKEND_URL")
        old_host = os.environ.get("NOMACOOK_BRIDGE_HOST")
        try:
            os.environ["NOMACOOK_BACKEND_URL"] = "http://localhost.evil.example"
            with self.assertRaises(BridgeError):
                Config.from_env()
            os.environ["NOMACOOK_BACKEND_URL"] = "http://127.0.0.1.evil.example"
            with self.assertRaises(BridgeError):
                Config.from_env()
            os.environ["NOMACOOK_BACKEND_URL"] = "http://127.0.0.1:8080"
            os.environ["NOMACOOK_BRIDGE_HOST"] = "0.0.0.0"
            with self.assertRaises(BridgeError):
                Config.from_env()
        finally:
            if old_url is None:
                os.environ.pop("NOMACOOK_BACKEND_URL", None)
            else:
                os.environ["NOMACOOK_BACKEND_URL"] = old_url
            if old_host is None:
                os.environ.pop("NOMACOOK_BRIDGE_HOST", None)
            else:
                os.environ["NOMACOOK_BRIDGE_HOST"] = old_host

    def test_schema_catalog_has_exact_tools(self):
        self.assertEqual(set(TOOL_SCHEMAS), {"get_cooking_context", "submit_step_confirmation", "submit_step_correction", "report_observation", "set_wait_timer", "pause_cooking", "resume_cooking", "finish_cooking"})


class ServerTest(unittest.TestCase):
    def test_unknown_tool_closes_connection_after_draining(self):
        temp = tempfile.TemporaryDirectory()
        token = Path(temp.name) / "token"
        token.write_text("x")
        token.chmod(stat.S_IRUSR | stat.S_IWUSR)
        server = build_server(Config("http://127.0.0.1", token, listen_port=0))
        thread = threading.Thread(target=server.serve_forever, daemon=True)
        thread.start()
        connection = http.client.HTTPConnection("127.0.0.1", server.server_port, timeout=2)
        try:
            connection.request("POST", "/tools/unknown", body=b"{}")
            response = connection.getresponse()
            self.assertEqual(response.status, 404)
            response.read()
            self.assertEqual(response.getheader("Connection"), "close")
        finally:
            connection.close()
            server.shutdown()
            server.server_close()
            temp.cleanup()


if __name__ == "__main__":
    unittest.main()
