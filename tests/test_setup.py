from __future__ import annotations

import fcntl
import importlib.util
import json
import os
import pty
import re
import signal
import socket
import stat
import subprocess
import sys
import tempfile
import time
import unittest
from pathlib import Path
from unittest import mock

from cam_bridge import heartbeat as heartbeat_module
from cam_bridge.config import Config
from cam_bridge.errors import BridgeError
from cam_bridge.heartbeat import Heartbeat
from cam_bridge.identity import create_claim, register
from tests.fake_backend import FakeBackend, FakeDevice
from tests.test_bridge import BridgeCase

ROOT = Path(__file__).resolve().parent.parent
CAPABILITIES = ["camera", "microphone", "speaker", "cam_harness"]


def load_bind_script():
    spec = importlib.util.spec_from_file_location("bind_device", ROOT / "scripts/bind_device.py")
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


def free_port() -> int:
    with socket.socket() as sock:
        sock.bind(("127.0.0.1", 0))
        return sock.getsockname()[1]


def wait_for(condition, timeout: float = 5.0) -> None:
    deadline = time.monotonic() + timeout
    while not condition():
        if time.monotonic() > deadline:
            raise AssertionError("condition not reached")
        time.sleep(0.01)


class SetupCase(BridgeCase):
    def setUp(self) -> None:
        super().setUp()
        self.token.unlink()
        self.device = self.backend.device
        self.identity = self.token.with_name("device_identity.json")
        self.config = self.make_config()

    def make_config(self, **values: object) -> Config:
        return Config(self.backend.url, self.token, timeout_seconds=1.0, **values)

    def files(self) -> dict[str, str]:
        return {item.name: item.read_text() for item in self.token.parent.iterdir()}

    def env(self, **values: str) -> dict[str, str]:
        return {
            "PATH": os.environ["PATH"],
            "PYTHONPATH": str(ROOT),
            "NOMACOOK_BACKEND_URL": self.backend.url,
            "NOMACOOK_DEVICE_TOKEN_FILE": str(self.token),
            "NOMACOOK_BRIDGE_PORT": str(free_port()),
            **values,
        }


class RegisterTest(SetupCase):
    def test_first_registration_saves_private_files(self) -> None:
        register(self.config)
        saved = json.loads(self.identity.read_text())
        self.assertRegex(saved["device_id"], r"^nmc-[0-9a-f]{12}$")
        self.assertGreaterEqual(len(saved["bootstrap_secret"]), 32)
        self.assertEqual(self.config.read_token(), self.device.token)
        for path in (self.identity, self.token):
            self.assertEqual(stat.S_IMODE(path.stat().st_mode), 0o600)
        path, body, headers = self.backend.calls[0]
        self.assertEqual(path, "/api/hardware/v1/device-activations")
        self.assertEqual(set(body), {"device_id", "firmware_version", "capabilities"})
        self.assertEqual(body["capabilities"], CAPABILITIES)
        self.assertEqual(headers["Authorization"], f"DeviceBootstrap {saved['bootstrap_secret']}")

    def test_running_bridge_uses_renewed_token(self) -> None:
        register(self.config)
        identity = self.identity.read_text()
        ref = self.ref()
        register(self.config)
        self.assertEqual(self.identity.read_text(), identity)
        self.call("pause_cooking", context_ref=ref)
        self.assertEqual(self.backend.calls[-1][2]["Authorization"], "Bearer synthetic-token-2")

    def test_lost_response_keeps_identity_for_retry(self) -> None:
        self.device.fault = "closed"
        with self.assertRaises(BridgeError):
            register(self.config)
        identity = self.identity.read_text()
        self.assertFalse(self.token.exists())
        self.device.fault = ""
        register(self.config)
        self.assertEqual(self.identity.read_text(), identity)
        self.assertEqual(self.config.read_token(), "synthetic-token-2")

    def test_untrusted_response_keeps_old_files(self) -> None:
        register(self.config)
        before = self.files()
        for fault in (
            "closed",
            "html",
            "redirect",
            '{"device_access_token": ""}',
            '{"device_access_token": "two words"}',
            '{"device_access_token": null}',
            '{"device_id": "nmc-000000000000"}',
        ):
            with self.subTest(fault=fault):
                self.device.fault = fault
                with self.assertRaises(BridgeError):
                    register(self.config)
                self.assertEqual(self.files(), before)
        self.assertNotIn("/elsewhere", [call[0] for call in self.backend.calls])

    def test_interrupted_write_keeps_old_files(self) -> None:
        register(self.config)
        before = self.files()
        for name in ("os.replace", "os.fsync"):
            with self.subTest(name=name), mock.patch(name, side_effect=OSError("disk")):
                with self.assertRaises(OSError):
                    register(self.config)
                self.assertEqual(self.files(), before)

    def test_damaged_identity_is_never_replaced(self) -> None:
        register(self.config)
        good = json.loads(self.identity.read_text())
        calls = len(self.backend.calls)
        for text in ("", "{", "[]", "{}", json.dumps({**good, "device_id": "nmc-XYZ"})):
            with self.subTest(text=text):
                self.identity.write_text(text)
                with self.assertRaises(BridgeError):
                    register(self.config)
                self.assertEqual(self.identity.read_text(), text)
        self.assertEqual(len(self.backend.calls), calls)

    def test_unusable_directory_stops_before_old_token_is_revoked(self) -> None:
        register(self.config)
        calls = len(self.backend.calls)
        for mode in (0o755, 0o500):
            with self.subTest(mode=oct(mode)):
                self.token.parent.chmod(mode)
                self.addCleanup(self.token.parent.chmod, 0o700)
                with self.assertRaises((BridgeError, OSError)):
                    register(self.config)
        self.assertEqual(len(self.backend.calls), calls)

    def test_only_one_registration_runs_at_a_time(self) -> None:
        fd = os.open(self.token.parent, os.O_RDONLY)
        self.addCleanup(os.close, fd)
        fcntl.flock(fd, fcntl.LOCK_EX)
        with self.assertRaises(BridgeError):
            register(self.config)
        self.assertEqual(self.backend.calls, [])


class CommandTest(SetupCase):
    def run_cli(self, *args: str) -> subprocess.CompletedProcess:
        code = "from cam_bridge.server import main; main()"
        return subprocess.run(
            [sys.executable, "-c", code, *args],
            env=self.env(),
            capture_output=True,
            text=True,
            timeout=10,
        )

    def run_tty(self, *args: str) -> str:
        code = "from cam_bridge.server import main; main()"
        master, slave = pty.openpty()
        process = subprocess.Popen(
            [sys.executable, "-c", code, *args], env=self.env(), stdout=slave, stderr=slave
        )
        os.close(slave)
        chunks = b""
        while True:
            try:
                chunk = os.read(master, 4096)
            except OSError:  # Linux 在对端关闭后返回 EIO
                break
            if not chunk:
                break
            chunks += chunk
        os.close(master)
        process.wait(10)
        return chunks.decode()

    def test_register_prints_no_secrets(self) -> None:
        done = self.run_cli("register")
        self.assertEqual(done.returncode, 0, done.stderr)
        output = done.stdout + done.stderr
        for value in (self.device.device_id, self.device.secret, self.device.token):
            self.assertNotIn(value, output)

    def test_claim_is_shown_only_on_terminal(self) -> None:
        register(self.config)
        done = self.run_cli("claim")
        self.assertEqual(done.returncode, 1)
        self.assertEqual(self.device.claim, "")
        self.assertNotIn("Traceback", done.stderr)
        before = self.files()
        output = self.run_tty("claim")
        self.assertIn("synthetic-claim", output)
        self.assertIn(self.device.device_id, output)
        self.assertRegex(output, r"剩余有效时间：4 分 5\d 秒")
        self.assertEqual(self.files(), before)

    def test_claim_accepts_any_fraction_of_a_second(self) -> None:
        # Go 省掉小数末尾的零：.1Z、.12Z、9 位小数都是正常的过期时间。
        register(self.config)
        for microsecond in (0, 100_000, 120_000, 123_000, 123_456):
            with self.subTest(microsecond=microsecond):
                self.device.claim_microsecond = microsecond
                _, token, expires_at = create_claim(self.config)
                self.assertEqual((token, expires_at.microsecond), ("synthetic-claim", microsecond))

    def test_claim_does_not_guess_when_clock_is_wrong(self) -> None:
        register(self.config)
        self.device.claim_seconds = 4000
        self.assertIn("5 分钟内有效", self.run_tty("claim"))

    def test_errors_are_explained_without_traceback(self) -> None:
        for args in (("claim",), (), ("--check-config",)):
            with self.subTest(args=args):
                done = self.run_cli(*args)
                self.assertEqual(done.returncode, 1)
                self.assertIn("register", done.stderr)
                self.assertNotIn("Traceback", done.stderr)
        register(self.config)
        self.device.owner = True
        with self.assertRaises(BridgeError) as caught:
            create_claim(self.config)
        self.assertEqual(caught.exception.code, "DEVICE_ALREADY_BOUND")
        self.assertIn("已经绑定", caught.exception.message)

    def test_service_reports_online_and_stops_on_sigterm(self) -> None:
        register(self.config)
        code = "from cam_bridge.server import main; main()"
        process = subprocess.Popen(
            [sys.executable, "-c", code], env=self.env(), stderr=subprocess.PIPE, text=True
        )
        self.addCleanup(process.kill)
        wait_for(lambda: self.device.health)
        self.device.delay = 5  # 停止时不等待进行中的请求
        started = time.monotonic()
        process.send_signal(signal.SIGTERM)
        _, log = process.communicate(timeout=5)
        self.assertEqual(process.returncode, 0)
        self.assertLess(time.monotonic() - started, 4)
        for value in (self.device.device_id, self.device.secret, self.device.token):
            self.assertNotIn(value, log)


class HeartbeatTest(SetupCase):
    def setUp(self) -> None:
        super().setUp()
        register(self.config)

    def start(self, interval: float = 0.05, **values: object) -> Heartbeat:
        item = Heartbeat(self.make_config(**values), interval=interval)
        item.start()
        self.addCleanup(item.stop)
        return item

    def test_reports_at_once_then_repeats(self) -> None:
        self.start()
        wait_for(lambda: len(self.device.health) >= 3)
        first = self.device.health[0]
        self.assertRegex(first["boot_id"], r"^[0-9a-f]{32}$")
        self.assertEqual(first["status"], "online")
        self.assertEqual({item["boot_id"] for item in self.device.health}, {first["boot_id"]})
        self.assertLessEqual(
            set(first), {"status", "boot_id", "wifi_rssi", "camera_ready", "mic_ready"}
        )
        self.assertNotEqual(Heartbeat(self.config).boot_id, first["boot_id"])
        self.assertEqual(Heartbeat(self.config).interval, 15)

    def test_harness_state_is_never_guessed(self) -> None:
        for command, ready in (
            ((), False),
            (("true",), True),
            (("false",), False),
            (("/nonexistent/harness-check",), False),
            (("sleep", "5"), False),
        ):
            with (
                self.subTest(command=command),
                mock.patch.object(heartbeat_module, "CHECK_TIMEOUT", 0.2),
            ):
                Heartbeat(self.make_config(harness_check=command)).beat()
                body = self.device.health[-1]
                self.assertEqual((body["camera_ready"], body["mic_ready"]), (ready, ready))

    def test_open_page_decides_readiness_and_change_is_reported_soon(self) -> None:
        # 开始前语音没在运行：按页面说的报，手机上才点得了开始；页面没开时照旧看 Harness。
        page: list[bool | None] = [None]
        item = Heartbeat(self.make_config(harness_check=("true",)), interval=60, page_ready=lambda: page[0])
        item.start()
        self.addCleanup(item.stop)
        wait_for(lambda: self.device.health)
        for value, ready in ((False, False), (True, True), (None, True)):
            before = len(self.device.health)
            page[0] = value
            if value is not None:
                wait_for(lambda before=before: len(self.device.health) > before)
            else:
                item.beat()
            body = self.device.health[-1]
            self.assertEqual((body["camera_ready"], body["mic_ready"]), (ready, ready))

    def test_wifi_signal_is_omitted_when_unreadable(self) -> None:
        header = "Inter-| sta-|   Quality\n face | tus | link level noise\n"
        for text, rssi in (
            (header + " wlan0: 0000   54.  -56.  -256        0      0\n", -56),
            (header + " wlan0: 0000   54.  200.  -256        0      0\n", None),
            (header + " wlan0: 0000   0.  0.  0.        0      0\n", None),
            (header + " wlan0: bad\n", None),
            (header, None),
            (None, None),
        ):
            path = Path(tempfile.mkdtemp(dir=self.token.parent)) / "wireless"
            if text is not None:
                path.write_text(text)
            with self.subTest(text=text), mock.patch.object(heartbeat_module, "WIRELESS", path):
                Heartbeat(self.config).beat()
                self.assertEqual(self.device.health[-1].get("wifi_rssi"), rssi)
                self.assertEqual("wifi_rssi" in self.device.health[-1], rssi is not None)

    def test_recovers_after_failures_without_leaking(self) -> None:
        with self.assertLogs("nomacook.cam_bridge", "INFO") as logs:
            self.start()
            wait_for(lambda: self.device.health)
            for fault in ("closed", "html", "redirect"):
                self.device.fault = fault
                count = len(self.device.health)
                wait_for(lambda: len(self.device.health) >= count + 3)
            token, self.device.token = self.device.token, "revoked"
            count = len(self.backend.calls)
            wait_for(lambda: len(self.backend.calls) >= count + 3)
            self.device.token, self.device.fault = token, ""
            count = len(self.device.health)
            wait_for(lambda: len(self.device.health) >= count + 2)
        text = "\n".join(logs.output)
        self.assertIn("DEVICE_UNAUTHENTICATED", text)
        self.assertLessEqual(len(logs.output), 8)  # 只在状态变化时记录
        for value in (self.device.device_id, self.device.secret, token):
            self.assertNotIn(value, text)

    def test_uses_renewed_token_and_survives_missing_files(self) -> None:
        self.start()
        wait_for(lambda: self.device.health)
        register(self.config)
        count = len(self.device.health)
        wait_for(lambda: len(self.device.health) > count)
        identity = self.identity.read_text()
        self.identity.unlink()
        time.sleep(0.2)
        count = len(self.device.health)
        time.sleep(0.2)
        self.assertEqual(len(self.device.health), count)
        self.identity.write_text(identity)
        self.identity.chmod(0o600)
        wait_for(lambda: len(self.device.health) > count)

    def test_stuck_heartbeat_does_not_slow_tools_or_stop(self) -> None:
        self.device.delay = 3
        calls = len(self.backend.calls)
        item = self.start()
        wait_for(lambda: len(self.backend.calls) > calls)
        started = time.monotonic()
        self.call("pause_cooking", context_ref=self.ref())
        self.assertLess(time.monotonic() - started, 0.5)
        item.stop()
        self.assertLess(time.monotonic() - started, 2.5)


class HarnessConfigTest(unittest.TestCase):
    def test_check_command_is_split_without_shell(self) -> None:
        base = {"NOMACOOK_BACKEND_URL": "https://backend.example.test"}
        for value, expected in (("", ()), ("pgrep -x 'some name'", ("pgrep", "-x", "some name"))):
            env = {**base, "NOMACOOK_HARNESS_CHECK": value}
            with mock.patch.dict(os.environ, env, clear=True):
                self.assertEqual(Config.from_env().harness_check, expected)
        env = {**base, "NOMACOOK_HARNESS_CHECK": "pgrep 'open"}
        with mock.patch.dict(os.environ, env, clear=True), self.assertRaises(BridgeError):
            Config.from_env()


class BindTest(SetupCase):
    def setUp(self) -> None:
        super().setUp()
        register(self.config)
        self.claim = create_claim(self.config)[1]
        self.backend.calls.clear()
        self.script = load_bind_script()

    def bind(self, **values: str) -> dict:
        arguments = {
            "backend_url": self.backend.url,
            "email": FakeDevice.EMAIL,
            "password": FakeDevice.PASSWORD,
            "device_id": self.device.device_id,
            "claim_token": self.claim,
            "name": "松果 CAM",
            **values,
        }
        return self.script.bind(**arguments)

    def test_binds_and_never_logs_out(self) -> None:
        self.assertEqual(self.bind()["name"], "松果 CAM")
        # 登出接口会结束该账号正在进行的做菜，脚本只丢弃令牌。
        self.assertEqual(
            [call[0] for call in self.backend.calls],
            ["/api/app/v1/auth/login", "/api/app/v1/device-bindings"],
        )
        self.assertEqual(
            self.backend.calls[1][1],
            {"device_id": self.device.device_id, "claim_token": self.claim, "name": "松果 CAM"},
        )
        self.bind()  # 同一账号重复执行是安全的

    def test_password_never_follows_redirect_or_proxy(self) -> None:
        self.device.fault = "redirect"
        proxy = FakeBackend()
        self.addCleanup(proxy.close)
        env = {"http_proxy": proxy.url, "HTTP_PROXY": proxy.url, "all_proxy": proxy.url}
        with mock.patch.dict(os.environ, env), self.assertRaises(BridgeError):
            self.bind()
        self.assertEqual([call[0] for call in self.backend.calls], ["/api/app/v1/auth/login"])
        self.assertEqual(proxy.calls, [])

    def test_failures_are_explained(self) -> None:
        for values, code in (
            ({"password": "wrong"}, "INVALID_CREDENTIALS"),
            ({"claim_token": "expired"}, "CLAIM_INVALID"),
        ):
            with self.subTest(code=code), self.assertRaises(BridgeError) as caught:
                self.bind(**values)
            self.assertEqual(caught.exception.code, code)

    def test_bad_input_is_rejected_before_login(self) -> None:
        for values in (
            {"backend_url": "http://backend.example.test"},
            {"device_id": "nmc-XYZ"},
            {"claim_token": ""},
        ):
            with self.subTest(values=values), self.assertRaises(BridgeError):
                self.bind(**values)
        self.assertEqual(self.backend.calls, [])

    def run_script(self, *args: str, answers: tuple[str, ...] = ()) -> tuple[int, str]:
        pid, master = pty.fork()
        if pid == 0:
            script = str(ROOT / "scripts/bind_device.py")
            os.chdir("/")
            os.execv(sys.executable, [sys.executable, script, *args])
        output, pending = b"", list(answers)
        while True:
            try:
                chunk = os.read(master, 4096)
            except OSError:
                break
            if not chunk:
                break
            output += chunk
            if pending and output.decode(errors="ignore").endswith("："):
                # getpass 先显示提示、再关闭回显并清空输入
                time.sleep(0.2)
                os.write(master, pending.pop(0).encode() + b"\n")
                output += b"\n"
        os.close(master)
        return os.waitstatus_to_exitcode(os.waitpid(pid, 0)[1]), output.decode()

    def test_script_prompts_and_hides_secrets(self) -> None:
        answers = (self.device.device_id, self.claim, FakeDevice.EMAIL, FakeDevice.PASSWORD)
        status, output = self.run_script("--backend", self.backend.url, answers=answers)
        self.assertEqual(status, 0, output)
        self.assertTrue(self.device.owner)
        for value in (self.claim, FakeDevice.PASSWORD, "synthetic-user-token"):
            self.assertNotIn(value, output)

    def test_script_has_no_password_option_and_needs_terminal(self) -> None:
        status, _ = self.run_script("--backend", self.backend.url, "--password", "x")
        self.assertEqual(status, 2)
        done = subprocess.run(
            [sys.executable, str(ROOT / "scripts/bind_device.py"), "--backend", self.backend.url],
            input="a\nb\nc\nd\n",
            capture_output=True,
            text=True,
            timeout=10,
        )
        self.assertEqual(done.returncode, 1)
        self.assertEqual(self.backend.calls, [])


class DeployTest(unittest.TestCase):
    def test_unit_matches_command_and_private_directory(self) -> None:
        unit = (ROOT / "deploy/nomacook-cam-bridge.service").read_text(encoding="utf-8")
        self.assertIn("未在真机验证", unit)
        self.assertTrue(re.search(r"^ExecStart=/\S+/nomacook-cam-bridge$", unit, re.M))
        self.assertIn("StateDirectoryMode=0700", unit)
        self.assertNotIn("/maixapp/", unit)


if __name__ == "__main__":
    unittest.main()
