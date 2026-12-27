"""手机预览的页面这一侧：真实的 Bridge、页面主循环、摄像头进程、预览进程和 HTTP 客户端；假的只有 Backend、屏幕、
官方 feeder、Harness 和压 JPEG。"""

from __future__ import annotations

import ast
import contextlib
import fcntl
import io
import json
import os
import re
import signal
import socket
import stat
import struct
import subprocess
import sys
import threading
import time
import unittest
from pathlib import Path
from unittest import mock
from urllib.parse import urlsplit

ROOT = Path(__file__).resolve().parent.parent
for folder in ("cam_app", "tests"):
    sys.path.insert(0, str(ROOT / folder))

from cam_bridge import preview as agent_module  # noqa: E402
from cam_bridge.config import Config  # noqa: E402
from cam_bridge.server import build_server  # noqa: E402
from nomacook_page import camera_host, tape, viewer  # noqa: E402
from nomacook_page.bridge import BridgeLink  # noqa: E402
from nomacook_page.harness import Camera, Harness, Notice  # noqa: E402
from nomacook_page.home import Home  # noqa: E402
from nomacook_page.owner import OwnerRecord, recover  # noqa: E402
from nomacook_page.recording import Recorder, Recording  # noqa: E402
from nomacook_page.runner import App  # noqa: E402
from nomacook_page.viewing import VIEWER, Viewer, Viewing  # noqa: E402
from test_cam_harness import FakeDevice, _gone, write_proc  # noqa: E402
from test_cam_record import CHILD as RECORDER_CHILD  # noqa: E402
from test_cam_record import read_tape  # noqa: E402
from test_cam_recovery import Case  # noqa: E402
from test_cam_voice import FakeSpeaker  # noqa: E402
from tests.fake_backend import FakeBackend, Session  # noqa: E402

SECOND = 1_000_000_000

# 真实的预览进程，只把压 JPEG 换掉（测试环境没有 cv2）：头尾和 JPEG 一样，中间是画面的前几个字节。
CHILD = (
    "import os, sys; sys.path.insert(0, os.environ['CAM']); from nomacook_page import recorder, viewer; "
    "recorder.cv2_encoder = lambda: lambda w, h, data: "
    "b'\\xff\\xd8' + bytes(data[:4]) * int(os.environ.get('PAD', '1')) + b'\\xff\\xd9'; "
    "import atexit, time; atexit.register(time.sleep, float(os.environ.get('EXIT', '0'))); "  # 解释器收尾慢
    "sys.exit(viewer.main(sys.argv[1:]))"
)


class Phone:
    """手机那一侧：GET 预览地址，按 App 的 BoundedMjpegParser（lib/calibration/repository/mjpeg_parser.dart）解析。"""

    MAX_FRAME, MAX_HEADER = 1024 * 1024, 8192

    def __init__(self, endpoint: str, path: str | None = None, method: str = "GET", buffer: int = 0) -> None:
        url = urlsplit(endpoint)
        self.sock = socket.socket()
        if buffer:
            self.sock.setsockopt(socket.SOL_SOCKET, socket.SO_RCVBUF, buffer)
        self.sock.settimeout(5)
        self.sock.connect((url.hostname, url.port))
        self.sock.sendall(f"{method} {path or url.path} HTTP/1.1\r\nHost: {url.netloc}\r\n\r\n".encode())
        self.buffer = b""
        head = self._until(b"\r\n\r\n").decode().split("\r\n")
        self.status = int(head[0].split()[1])
        self.headers = {name.lower(): value.strip() for name, value in (line.split(":", 1) for line in head[1:])}

    def _more(self) -> None:
        chunk = self.sock.recv(65536)
        if not chunk:
            raise EOFError
        self.buffer += chunk

    def _until(self, mark: bytes) -> bytes:
        while mark not in self.buffer:
            assert len(self.buffer) <= self.MAX_HEADER
            self._more()
        found, self.buffer = self.buffer.split(mark, 1)
        return found

    def frame(self) -> bytes:
        kind, boundary = self.headers["content-type"].split("; boundary=")
        assert kind == "multipart/x-mixed-replace" and 0 < len(boundary) <= 70
        self._until(b"--" + boundary.encode())
        while len(self.buffer) < 2:
            self._more()
        assert self.buffer[:2] == b"\r\n"
        self.buffer = self.buffer[2:]
        lines = self._until(b"\r\n\r\n").decode().split("\r\n")
        headers = {name.lower(): value.strip() for name, value in (line.split(":", 1) for line in lines)}
        assert headers["content-type"] == "image/jpeg"
        length = int(headers["content-length"])
        assert 4 <= length <= self.MAX_FRAME
        while len(self.buffer) < length:
            self._more()
        jpeg, self.buffer = self.buffer[:length], self.buffer[length:]
        assert jpeg[:2] == b"\xff\xd8" and jpeg[-2:] == b"\xff\xd9"
        return jpeg

    def ended(self) -> bool:
        """对方断开了。"""
        try:
            while True:
                self._more()
        except (EOFError, ConnectionError):
            return True
        except TimeoutError:
            return False

    def close(self) -> None:
        self.sock.close()


def refused(endpoint: str) -> bool:
    url = urlsplit(endpoint)
    try:
        socket.create_connection((url.hostname, url.port), timeout=1).close()
        return False
    except ConnectionRefusedError:
        return True


def frames(count: int, size: int = 8 * 6 * 3) -> bytes:
    return b"".join(struct.pack("<I", size) + bytes([n % 256]) * size for n in range(count))


class HandoverTest(unittest.TestCase):
    """摄像头进程：录屏和手机预览各挑各的帧。"""

    def setUp(self) -> None:
        import tempfile

        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.base = Path(temp.name)
        self.rooms = [str(self.base / name) for name in ("record", "view")]

    def forward(self, count: int = 70, fps: int = 35) -> dict[str, list[tuple[int, int]]]:
        """35 fps 的摄像头跑 2 秒，返回每个目录收到的 (编号, 第几帧)。"""
        given: dict[str, list[tuple[int, int]]] = {}
        out: list[bytes] = []
        host = mock.Mock(send=lambda data: out.append(bytes(data)))
        ticks = iter([n * SECOND // fps for n in range(count + 1)])

        def put(room: str, _name: str, meta: dict, data: bytes) -> None:
            self.assertEqual((meta["width"], meta["height"], len(data)), (8, 6, 144))
            given.setdefault(Path(room).name, []).append((meta["seq"], data[0]))

        with mock.patch.object(tape, "put", put), mock.patch.object(camera_host.time, "monotonic_ns", lambda: next(ticks)), \
                mock.patch.object(camera_host.preview, "write"):  # fmt: skip
            camera_host.forward(io.BytesIO(frames(count)), host, 8, 6, str(self.base / "p.rgb"), *self.rooms)
        self.assertEqual(b"".join(out), frames(count))
        return given

    def open(self, name: str, fps: int) -> None:
        os.mkdir(self.base / name, 0o700)
        tape.begin(str(self.base / name), fps)

    def test_nothing_open_nothing_given(self) -> None:
        self.assertEqual(self.forward(), {})
        self.assertEqual(os.listdir(self.base), [])

    def test_each_has_its_own_rate_and_numbers(self) -> None:
        self.open("record", 15)
        alone = self.forward()["record"]
        self.open("view", 10)
        both = self.forward()
        self.assertEqual(both["record"], alone)  # 开了预览，录屏挑的帧和编号一张不差
        self.assertAlmostEqual(len(both["view"]), 20, delta=1)
        self.assertEqual([seq for seq, _ in both["view"]], list(range(1, len(both["view"]) + 1)))
        steps = [b - a for (_, a), (_, b) in zip(both["view"], both["view"][1:])]
        self.assertLessEqual(set(steps), {3, 4})  # 35 fps 里每 0.1 秒一张，间隔均匀


class ViewerTest(unittest.TestCase):
    """预览进程本身：假的 Bridge 只应答报到。"""

    def setUp(self) -> None:
        import tempfile

        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.room = str(Path(temp.name) / "view")
        os.mkdir(self.room, 0o700)
        self.listener = socket.create_server(("127.0.0.1", 0))
        self.listener.settimeout(5)
        self.addCleanup(self.listener.close)
        self.stop = threading.Event()
        self.addCleanup(self.stop.set)

    def feed(self, size: int = 144) -> None:
        """摄像头进程：等预览进程准备好了，一直交最新的一帧。"""
        def run() -> None:
            seq = 0
            while not self.stop.wait(0.02):
                if tape.rate(self.room):
                    seq += 1
                    with contextlib.suppress(OSError):
                        meta = {"seq": seq, "t": seq, "width": 8, "height": 6}
                        tape.put(self.room, tape.FRAME, meta, struct.pack("<I", seq) * (size // 4))

        threading.Thread(target=run, daemon=True).start()

    def start(self, answer: str | None = "127.0.0.1", **env: str) -> subprocess.Popen:
        base = f"http://127.0.0.1:{self.listener.getsockname()[1]}"
        process = subprocess.Popen(
            [sys.executable, "-c", CHILD, self.room, base, "7"], stderr=subprocess.PIPE, text=True,
            env={**os.environ, "CAM": str(ROOT / "cam_app"), **env},
        )  # fmt: skip
        self.addCleanup(lambda: (process.poll() is None and process.kill(), process.wait(), process.stderr.close()))
        self.line = self.listener.accept()[0]
        self.addCleanup(self.line.close)
        self.line.settimeout(5)
        self.assertEqual(self.request(), ("/preview/hello", {"id": 7}))
        body = json.dumps({"ok": answer is not None, "address": answer})
        status = "409 Conflict" if answer is None else "200 OK"
        self.line.sendall(f"HTTP/1.1 {status}\r\nContent-Length: {len(body)}\r\n\r\n{body}".encode())
        return process

    def request(self) -> tuple[str, dict]:
        raw = b""
        while b"\r\n\r\n" not in raw:
            chunk = self.line.recv(4096)
            if not chunk:
                raise EOFError
            raw += chunk
        head, body = raw.split(b"\r\n\r\n", 1)
        length = int(re.search(rb"Content-Length: (\d+)", head)[1])
        while len(body) < length:
            body += self.line.recv(4096)
        return head.split()[1].decode(), json.loads(body)

    def opened(self, **env: str) -> tuple[subprocess.Popen, str]:
        self.feed()
        process = self.start(**env)
        path, body = self.request()
        self.assertEqual((path, set(body)), ("/preview/ready", {"id", "endpoint"}))
        return process, body["endpoint"]

    def number(self, jpeg: bytes) -> int:
        return struct.unpack("<I", jpeg[2:6])[0]

    def test_stream_reconnect_and_refusals(self) -> None:
        process, endpoint = self.opened()
        self.assertRegex(endpoint, r"^http://127\.0\.0\.1:\d+/[0-9a-f]{32}$")
        phone = Phone(endpoint)
        self.assertEqual(phone.status, 200)
        seen = [self.number(phone.frame()) for _ in range(5)]
        self.assertEqual(seen, sorted(set(seen)))
        # 第二个客户端被拒，第一个不受影响；路径不对一律 404，有人在看时也一样。
        second = Phone(endpoint)
        self.assertEqual(second.status, 503)
        for path in ("/", "/" + "0" * 32, urlsplit(endpoint).path + "/", urlsplit(endpoint).path + "?a=1", "/favicon.ico"):
            self.assertEqual(Phone(endpoint, path).status, 404, path)
        self.assertEqual(Phone(endpoint, method="POST").status, 404)
        phone.frame()
        # 断开后马上用同一个地址重连。
        phone.close()
        again = Phone(endpoint)
        self.assertEqual(again.status, 200)
        self.assertGreater(self.number(again.frame()), seen[-1])
        # Bridge 关掉自己那半边：手机断开、端口关掉，之后它那边才断。
        self.line.shutdown(socket.SHUT_WR)
        self.assertEqual(self.line.recv(1), b"")
        self.assertTrue(refused(endpoint))
        self.assertTrue(again.ended())
        self.assertEqual((process.wait(5), process.stderr.read()), (0, ""))

    def test_turned_away_opens_nothing(self) -> None:
        self.feed()
        process = self.start(answer=None)
        self.assertEqual(process.wait(5), 0)
        self.assertEqual(self.line.recv(1), b"")
        self.assertIsNone(tape.rate(self.room))  # 摄像头进程没开始交

    def test_one_viewer_at_a_time_and_the_room_is_cleared_before_leaving(self) -> None:
        process, endpoint = self.opened()
        with open(self.room + ".lock") as lock:
            with self.assertRaises(BlockingIOError):
                fcntl.flock(lock, fcntl.LOCK_SH | fcntl.LOCK_NB)
            self.line.shutdown(socket.SHUT_WR)
            self.assertEqual(self.line.recv(1), b"")
            # 连接断的时候，端口、交接目录、锁都已经收好了。
            fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
            self.assertTrue(refused(endpoint))
            self.assertFalse(Path(self.room).exists())
            self.assertEqual(process.wait(5), 0)
            # 锁还被占着：不开端口，也不报 ready。
            os.mkdir(self.room, 0o700)
            late = self.start()
            self.assertEqual(self.line.recv(1), b"")
            self.assertEqual(late.wait(5), 1)
            self.assertIn("BlockingIOError", late.stderr.read())
            self.assertTrue(Path(self.room).exists())  # 是握着锁的那个的，不能删

    def test_lock_file_is_closed_either_way(self) -> None:
        opened: list[int] = []
        real = os.open

        def record(path: str, *args: int) -> int:
            fd = real(path, *args)
            if path == self.room + ".lock":
                opened.append(fd)
            return fd

        line = mock.Mock(address=lambda: "127.0.0.1", cut=lambda _wait: True)
        with open(self.room + ".lock", "w") as held, mock.patch.object(viewer.recorder, "cv2_encoder"), \
                mock.patch.object(viewer.os, "open", record):  # fmt: skip
            fcntl.flock(held, fcntl.LOCK_EX)
            with self.assertRaises(BlockingIOError):
                viewer.watch(self.room, line, os.getppid(), viewer.Stop())
            with self.assertRaises(OSError):
                os.fstat(opened[-1])
            self.assertTrue(Path(self.room).exists())
            fcntl.flock(held, fcntl.LOCK_UN)
            viewer.watch(self.room, line, os.getppid(), viewer.Stop())
            with self.assertRaises(OSError):
                os.fstat(opened[-1])
        self.assertEqual(len(opened), 2)
        self.assertFalse(Path(self.room).exists())

    def test_request_head_limit_is_exact(self) -> None:
        def read(size: int, chunk: int, more: bytes = b"") -> bytes:
            data = [b"GET / HTTP/1.1\r\nX: ".ljust(size - 4, b"a") + b"\r\n\r\n" + more]

            def recv(limit: int) -> bytes:
                part, data[0] = data[0][: min(limit, chunk)], data[0][min(limit, chunk) :]
                return part

            return viewer.read_head(mock.Mock(recv=recv))

        for chunk in (4096, 4000, 1000):
            with self.subTest(chunk):
                self.assertEqual(len(read(8192, chunk)), 8192)
                self.assertTrue(read(8192, chunk, b"body"))  # 只算到结束符
                for size in (8193, 9000):
                    with self.assertRaises(ConnectionError):
                        read(size, chunk)

    def test_sigterm_and_sigkill_close_the_port(self) -> None:
        for sig in (signal.SIGTERM, signal.SIGKILL):
            with self.subTest(sig):
                Path(self.room).mkdir(0o700, exist_ok=True)  # 预览进程退出时会收掉，页面每次都新建
                process, endpoint = self.opened()
                phone = Phone(endpoint)
                phone.frame()
                process.send_signal(sig)
                self.assertEqual(self.line.recv(1), b"")
                self.assertTrue(refused(endpoint))
                self.assertTrue(phone.ended())
                process.wait(5)

    def test_sigterm_during_the_closing_does_not_cut_it_short(self) -> None:
        # Bridge 断开的同时，页面也会发 SIGTERM。端口关掉之前，和 Bridge 的连接不能断。
        process, endpoint = self.opened(EXIT="0.5")
        self.line.shutdown(socket.SHUT_WR)
        time.sleep(0.005)
        process.send_signal(signal.SIGTERM)
        self.assertEqual(self.line.recv(1), b"")
        self.assertTrue(refused(endpoint))
        self.assertEqual(process.wait(5), 0)

    def test_slow_phone_skips_frames_and_does_not_block_stopping(self) -> None:
        process, endpoint = self.opened(PAD="20000")  # 每张 80 KB
        phone = Phone(endpoint, buffer=4096)
        self.number(phone.frame())
        time.sleep(1.5)  # 手机卡住：这期间来了约 70 张
        late = [self.number(phone.frame()) for _ in range(12)]
        gaps = [b - a for a, b in zip(late, late[1:])]
        self.assertGreater(max(gaps), 20)  # 中间的跳过了，没有排队
        began = time.monotonic()
        self.line.shutdown(socket.SHUT_WR)  # 发到一半也能马上停
        self.assertEqual(self.line.recv(1), b"")
        self.assertLess(time.monotonic() - began, 1.0)
        self.assertEqual(process.wait(5), 0)

    def test_phone_that_never_reads_loses_its_place(self) -> None:
        with mock.patch.dict(os.environ, {"PAD": "200000"}):
            _process, endpoint = self.opened()
        stuck = Phone(endpoint, buffer=4096)
        self.assertEqual(stuck.status, 200)
        until = time.monotonic() + 8
        while (phone := Phone(endpoint)).status != 200:
            self.assertLess(time.monotonic(), until)
        phone.frame()

    def test_trickling_requests_do_not_keep_a_phone_out(self) -> None:
        _process, endpoint = self.opened()
        url = urlsplit(endpoint)
        slow = [socket.create_connection((url.hostname, url.port)) for _ in range(viewer.MAX_CONNECTIONS)]
        for sock in slow:
            self.addCleanup(sock.close)
        until = time.monotonic() + viewer.HEADER_WAIT + 0.8
        while time.monotonic() < until:
            for sock in slow:
                with contextlib.suppress(OSError):
                    sock.sendall(b"G")
            time.sleep(0.2)
        phone = Phone(endpoint)
        self.assertEqual(phone.status, 200)
        phone.frame()
        # 请求头太长的也断开，不影响正在看的。
        long = socket.create_connection((url.hostname, url.port))
        self.addCleanup(long.close)
        long.settimeout(1.0)
        with contextlib.suppress(OSError):
            long.sendall(b"GET / HTTP/1.1\r\n" + b"X-A: 1\r\n" * 2000)
        with contextlib.suppress(ConnectionError):
            self.assertEqual(long.recv(1), b"")
        phone.frame()

    def test_without_a_phone_nothing_is_compressed(self) -> None:
        latest = viewer.Latest()
        count = []
        line = mock.Mock(address=lambda: "127.0.0.1", cut=lambda _wait: len(count) >= 30 or bool(count.append(1)))
        slot = mock.Mock(take=lambda: ({"width": 8, "height": 6}, b""))
        encode = mock.Mock(return_value=b"jpeg")
        with mock.patch.object(viewer.recorder, "cv2_encoder", return_value=encode), \
                mock.patch.object(viewer, "Latest", return_value=latest), mock.patch.object(viewer.tape, "Slot", return_value=slot):  # fmt: skip
            viewer.watch(self.room, line, os.getppid(), viewer.Stop())
        self.assertEqual(encode.call_count, 1)  # 只有报 ready 前的那一张

    def test_failure_says_only_what_kind(self) -> None:
        process = self.start(answer="203.0.113.9")  # 不是本机的地址：端口开不了
        self.feed()
        self.assertEqual(process.wait(5), 1)
        text = process.stderr.read()
        self.assertIn("手机预览停了：OSError", text)
        self.assertNotIn("203.0", text)

    def test_never_imports_maix(self) -> None:
        for name in ("viewer.py", "recorder.py", "tape.py", "preview.py"):
            tree = ast.parse((ROOT / "cam_app/nomacook_page" / name).read_text(encoding="utf-8"))
            names = [alias.name for node in ast.walk(tree) if isinstance(node, ast.Import) for alias in node.names]
            names += [node.module or "" for node in ast.walk(tree) if isinstance(node, ast.ImportFrom)]
            self.assertFalse([found for found in names if found.split(".")[0] == "maix"], name)


class AppTest(Case):
    """从手机建租约到看见画面，再到各种停法。"""

    LONGEST = 15

    def setUp(self) -> None:
        super().setUp()
        self.backend = FakeBackend()
        self.addCleanup(self.backend.close)
        self.calibration = self.backend.calibration
        self.backend.session = Session()
        self.backend.session.status = "ready"
        token = self.base / "private"
        token.mkdir(mode=0o700)
        (token / "token").write_text("test-device-token")
        (token / "token").chmod(0o600)
        for name, value in {"RETRY": 0.1, "IDLE_POLL": 0.3}.items():
            patch = mock.patch.object(agent_module, name, value)
            patch.start()
            self.addCleanup(patch.stop)
        patch = mock.patch.object(agent_module, "lan_address", return_value="127.0.0.1")
        patch.start()
        self.addCleanup(patch.stop)
        patch = mock.patch.object(agent_module, "VIEW_LOCK", self.paths.view_room + ".lock", create=True)
        patch.start()
        self.addCleanup(patch.stop)
        server = build_server(Config(self.backend.url, token / "token", listen_port=0, timeout_seconds=2.0))
        self.agent = server.service.preview  # type: ignore[attr-defined]
        self.monitor = server.service.monitor  # type: ignore[attr-defined]
        self.monitor.active_interval = 0.1
        self.url = f"http://127.0.0.1:{server.server_port}"
        threading.Thread(target=server.serve_forever, args=(0.02,), daemon=True).start()
        self.monitor.start()
        self.agent.start()
        for step in (server.server_close, server.shutdown, self.monitor.stop, self.agent.stop):
            self.addCleanup(step)
        free = self.base / "free"
        free.write_text(str(100 << 30))
        patch = mock.patch.dict(os.environ, {"CAM": str(ROOT / "cam_app"), "FREE": str(free)})
        patch.start()
        self.addCleanup(patch.stop)
        self.viewers: list[subprocess.Popen] = []
        self.phone: Phone | None = None

    def spawn(self, argv: list[str], **options) -> subprocess.Popen:  # noqa: ANN003
        real = argv
        if VIEWER in argv:
            real = [sys.executable, "-c", CHILD, *argv[2:]]
        elif "recorder.py" in argv[1]:
            real = [sys.executable, "-c", RECORDER_CHILD, *argv[2:]]
        process = subprocess.Popen(real, **options)
        write_proc(self.proc, process.pid, "python3", os.getpid(), 7200, group=process.pid, session=process.pid, cmdline=argv)
        if VIEWER in argv:
            self.viewers.append(process)
        return process

    def play(self, *steps) -> App:  # noqa: ANN002
        self.device = FakeDevice(frames=10**6)
        child = Viewer(self.paths, popen=self.spawn, term_wait=2.0, guard=False)
        child.base = self.url
        self.link = BridgeLink(self.url)
        self.app = App(
            self.device, self.paths, harness=Harness(self.paths, term_wait=0.5, guard=False), link=self.link,
            home=Home(enabled=False), speaker=FakeSpeaker(), viewing=Viewing(self.paths, child),
            recording=Recording(self.paths, Recorder(self.paths, popen=self.spawn, term_wait=2.0, guard=False)),
            camera=Camera(self.paths, popen=self.spawn, term_wait=2.0, guard=False), sleep=lambda _s: time.sleep(0.005),
        )  # fmt: skip
        left = list(steps)

        def until() -> bool:
            if left and self.device.turns > 1 and left[0]():
                left.pop(0)
            return not left or time.monotonic() > deadline

        deadline = time.monotonic() + self.LONGEST
        self.device.until = until
        self.err = io.StringIO()
        with contextlib.redirect_stderr(self.err):
            self.app.run()
        self.assertEqual(len(left), 0, "没走完")
        for path in (self.paths.busy, self.paths.owner, self.paths.view_room, self.paths.record_room):
            self.assertFalse(Path(path).exists(), path)
        for process in self.viewers:
            self.assertTrue(_gone(process.pid))
        return self.app

    def able(self) -> bool:
        return self.agent._live() and not self.agent._blocked()

    def create(self) -> bool:
        self.calibration.create()
        self.began = time.monotonic()
        return True

    def watching(self) -> bool:
        if self.status() != "ready":
            return False
        self.phone = Phone(self.calibration.lease["endpoint"])
        self.assertEqual(self.phone.status, 200)
        self.phone.frame()
        self.took = time.monotonic() - self.began
        return True

    def status(self) -> str:
        return self.calibration.lease["status"]

    def names(self) -> list[str]:
        return [name for name, _ in self.calibration.reports]

    def released(self) -> bool:
        return self.calibration.lease["released"]

    def closed(self) -> bool:
        """报 closed 的时候端口已经关了、手机已经断了。"""
        if not self.released():
            return False
        self.assertTrue(refused(self.endpoint))
        self.assertTrue(self.phone.ended())
        return True

    def remember(self) -> bool:
        self.endpoint = self.calibration.lease["endpoint"]
        return True

    def cancel(self) -> bool:
        self.calibration.cancel()
        return True

    def reaped(self) -> bool:
        return self.app.viewing.child.process is None

    def turns(self, count: int):  # noqa: ANN201
        until: list[int] = []

        def step() -> bool:
            until[:] = until or [self.device.turns + count]
            return self.device.turns >= until[0]

        return step

    def test_open_look_cancel_and_again(self) -> None:
        def recorded() -> bool:
            owner = json.loads(Path(self.paths.owner).read_text())
            self.assertEqual(owner["viewer"][0], self.viewers[-1].pid)
            self.assertIn(VIEWER, owner["viewer"][2])
            self.assertEqual(stat.S_IMODE(os.stat(self.paths.view_room).st_mode), 0o700)
            return True

        def left_nothing() -> bool:
            self.assertIsNone(json.loads(Path(self.paths.owner).read_text())["viewer"])
            self.assertFalse(Path(self.paths.view_room).exists())
            return True

        one = (self.create, self.watching, self.remember, recorded, self.cancel, self.closed, self.reaped, left_nothing)
        self.play(self.able, *one, *one)
        self.assertLess(self.took, 2.0)
        self.assertEqual(self.names(), ["ready", "closed"] * 2)
        self.assertEqual(len(self.viewers), 2)
        self.assertEqual((len(self.cameras()), self.device.trace.count("open")), (1, 1))  # 摄像头、屏幕没动
        self.assertEqual(self.err.getvalue(), "")

    def test_starting_to_cook_ends_it_and_voice_does_not_wait(self) -> None:
        started: list[float] = []

        def start() -> bool:
            self.calibration.cancel()  # 手机先取消，不等确认，马上开始
            self.backend.session.status = "cooking"
            os.kill(self.viewers[0].pid, signal.SIGSTOP)  # 最坏的情况：预览进程卡住，停不下来
            started.append(time.monotonic())
            return True

        def voice() -> bool:
            if self.app.controller.voice.link != "ready":
                return False
            started.append(time.monotonic())
            return True

        self.play(self.able, self.create, self.watching, self.remember, start, voice, self.closed, self.reaped)
        self.assertLess(started[1] - started[0], 1.9)  # 比强制停掉它的 2 秒早：没有等它
        self.assertEqual((self.names(), self.status()), (["ready", "closed"], "cancelled"))
        self.assertEqual(self.viewers[0].returncode, -signal.SIGKILL)

    def test_leaving_the_page_ends_it(self) -> None:
        self.play(self.able, self.create, self.watching, self.remember)
        end = time.monotonic() + 5
        while not self.released() and time.monotonic() < end:
            time.sleep(0.02)
        self.assertTrue(self.closed())
        self.assertEqual(self.names(), ["ready", "failed", "closed"])

    def test_bridge_restarted_while_the_old_viewer_still_listens(self) -> None:
        def restart() -> bool:
            os.kill(self.viewers[0].pid, signal.SIGSTOP)  # 卡住：没理会断开，端口还开着
            self.agent.stop()
            self.calibration.cancel()
            config = self.agent.config
            new = build_server(Config(config.backend_url, config.token_path, listen_port=0, timeout_seconds=2.0))
            self.addCleanup(new.server_close)
            agent = new.service.preview  # type: ignore[attr-defined]
            agent.start()
            self.addCleanup(agent.stop)
            count = len(self.calibration.polls)
            until = time.monotonic() + 4
            while len(self.calibration.polls) < count + 3 and not self.released() and time.monotonic() < until:
                time.sleep(0.01)
            self.assertFalse(refused(self.endpoint))
            self.assertFalse(self.released(), "端口还开着就报了 closed")
            os.kill(self.viewers[0].pid, signal.SIGCONT)
            return True

        self.play(self.able, self.create, self.watching, self.remember, restart, self.closed)
        self.assertEqual(self.names(), ["ready", "closed"])

    def test_no_more_frames_are_copied_once_closed_even_if_the_page_hangs(self) -> None:
        def hang() -> bool:
            self.calibration.cancel()
            until = time.monotonic() + 4  # 这里不返回，页面主循环就停在这里
            while not self.released() and time.monotonic() < until:
                time.sleep(0.005)
            self.assertTrue(self.released())
            self.assertFalse(Path(self.paths.view_room).exists())
            time.sleep(0.4)
            self.assertFalse(Path(self.paths.view_room).exists())
            return True

        self.play(self.able, self.create, self.watching, self.remember, hang, self.closed, self.reaped)

    def test_killed_viewer_is_not_started_again(self) -> None:
        def kill() -> bool:
            os.kill(self.viewers[0].pid, signal.SIGKILL)
            return True

        self.play(self.able, self.create, self.watching, self.remember, kill, self.closed, self.reaped, self.turns(50))
        self.assertEqual(len(self.viewers), 1)
        self.assertEqual(self.names(), ["ready", "failed", "closed"])
        self.assertIn("手机预览。预览进程意外停了", self.err.getvalue())

    def test_together_with_recording(self) -> None:
        def record() -> bool:
            Path(self.paths.record_switch).write_text(json.dumps({"id": "a1", "minutes": 9}))
            os.chmod(self.paths.record_switch, 0o600)
            return True

        def pictures(count: int):  # noqa: ANN202
            return lambda: any(
                sum(entry.kind == tape.PICTURE for entry in read_tape(path)) >= count
                for path in Path(self.paths.recordings).glob("*.ncr")
            )

        self.play(self.able, record, pictures(5), self.create, self.watching, self.remember, pictures(15), self.cancel,
                  self.closed, self.reaped, pictures(25))  # fmt: skip
        (path,) = Path(self.paths.recordings).glob("*.ncr")
        entries = read_tape(path)
        found = [entry for entry in entries if entry.kind == tape.PICTURE]
        self.assertEqual([entry.seq for entry in found], list(range(1, len(found) + 1)))  # 一张没丢
        self.assertEqual(json.loads(entries[-1].body)["reason"], "正常停止")

    def test_nothing_happens_without_a_preview(self) -> None:
        with mock.patch.object(Viewer, "start", side_effect=AssertionError), \
                mock.patch.object(tape, "put", side_effect=AssertionError):  # fmt: skip
            self.play(self.able, self.turns(150))
        self.assertEqual((self.viewers, self.err.getvalue(), self.calibration.reports), ([], "", []))
        self.assertEqual([path.name for path in self.base.iterdir() if "view" in path.name and "preview" not in path.name], [])

    def test_run_record_that_cannot_be_written(self) -> None:
        real, failed = OwnerRecord.update, []

        def update(record: OwnerRecord, **values) -> None:  # noqa: ANN003
            if not failed and values.get("viewer") is not None:
                failed.append(1)
                raise OSError(28, "No space left on device")
            real(record, **values)

        with mock.patch.object(OwnerRecord, "update", update):
            self.play(self.able, self.create, self.released, self.reaped, self.turns(30))
        self.assertEqual(self.status(), "failed")
        self.assertIn("手机预览。运行记录写不进去", self.err.getvalue())


class ViewingTest(Case):
    def test_same_number_is_opened_once(self) -> None:
        # 预览进程已经死了，Bridge 的编号还没来得及变：不能再拉起一个来。
        child = Viewer(self.paths, popen=lambda _argv, **options: subprocess.Popen(["sleep", "30"], **options), guard=False)
        viewing = Viewing(self.paths, child)
        self.addCleanup(viewing.stop)
        viewing.poll(5)
        first = child.process
        first.kill()
        first.wait()
        for _ in range(3):
            viewing.poll(5)
        self.assertIsNone(child.process)
        self.assertFalse(Path(self.paths.view_room).exists())
        viewing.poll(6)  # 新的编号才开新的
        self.assertIsNotNone(child.process)


class RecoveryTest(Case):
    def test_left_over_viewer_is_verified_then_ended(self) -> None:
        argv = [sys.executable, VIEWER, "room"]
        ours = self.sleeper(start_new_session=True)
        write_proc(self.proc, ours.pid, "python3", 1, 8100, group=ours.pid, session=ours.pid, cmdline=argv)
        self.record(viewer=[ours.pid, "8100", "\0".join(argv) + "\0"])
        threading.Thread(target=ours.wait).start()
        recover(self.paths, 1.0, 1.0)
        self.assertEqual(ours.wait(2), -signal.SIGTERM)
        other = self.sleeper(start_new_session=True)
        write_proc(self.proc, other.pid, "python3", 1, 8101, group=other.pid, session=other.pid, cmdline=["python3", "x.py"])
        self.record(viewer=[other.pid, "8101", "python3\0x.py\0"])
        with self.assertRaises(Notice):
            recover(self.paths, 0.2, 0.2)
        self.assertIsNone(other.poll())


if __name__ == "__main__":
    unittest.main()
