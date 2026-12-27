"""录屏：没开时什么都不多做；开停、丢帧、录制进程死掉、空间不够都不影响做菜；录像文件截断也能用；合成按真实时间。"""

from __future__ import annotations

import ast
import contextlib
import io
import json
import os
import random
import signal
import socket
import stat
import struct
import subprocess
import sys
import tempfile
import threading
import time
import unittest
from pathlib import Path
from unittest import mock

ROOT = Path(__file__).resolve().parent.parent
for folder in ("cam_app", "tests", "scripts"):
    sys.path.insert(0, str(ROOT / folder))

import record_cam  # noqa: E402
from nomacook_page import camera_host, preview, recorder, tape  # noqa: E402
from nomacook_page import runner as runner_module  # noqa: E402
from nomacook_page.canvas import RecordingCanvas  # noqa: E402
from nomacook_page.harness import Camera, Harness, Notice  # noqa: E402
from nomacook_page.home import Home  # noqa: E402
from nomacook_page.owner import OwnerRecord, recover  # noqa: E402
from nomacook_page.recording import RECORDER, Recorder, Recording, read_switch  # noqa: E402
from nomacook_page.runner import App  # noqa: E402
from test_cam_harness import FakeDevice, FakeLink, _gone, write_proc  # noqa: E402
from test_cam_recovery import Case  # noqa: E402
from test_cam_voice import IDLE, FakeSpeaker, cooking  # noqa: E402

SECOND = 1_000_000_000

# 真实的录制进程，只把压 JPEG 换掉（电脑上不一定有 Pillow）；FREE 是假的剩余空间。
CHILD = (
    "import os, sys; sys.path.insert(0, os.environ['CAM']); from nomacook_page import recorder; "
    "recorder.ENCODERS['pil'] = lambda: lambda w, h, data: bytes(data); "
    "recorder.free_space = lambda folder: int(open(os.environ['FREE']).read()); "
    "sys.exit(recorder.main(sys.argv[1:]))"
)


def read_tape(path: str | Path) -> list[tape.Entry]:
    with open(path, "rb") as file:
        return list(tape.entries(file))


def pixels(value: int = 0) -> tuple[str, bytes]:
    return "BGRA", bytes([value]) * (640 * 480 * 4)


class SwitchTest(unittest.TestCase):
    def setUp(self) -> None:
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.base = Path(temp.name)
        self.path = self.base / "on"

    def write(self, value: object = None) -> None:
        self.path.write_text(json.dumps(value or {"id": "a1", "minutes": 90}))
        self.path.chmod(0o600)

    def test_only_our_own_plain_file_counts(self) -> None:
        self.assertIsNone(read_switch(str(self.path)))
        self.write()
        self.assertEqual(read_switch(str(self.path)), ("a1", 90, 15, "pil"))  # 没写的用默认
        self.write({"id": "a1", "minutes": 9, "fps": 30, "encoder": "cv2"})
        self.assertEqual(read_switch(str(self.path)), ("a1", 9, 30, "cv2"))
        self.path.chmod(0o666)
        self.assertIsNone(read_switch(str(self.path)), "别人能写")
        self.path.chmod(0o600)
        with mock.patch("os.geteuid", return_value=os.geteuid() + 1):
            self.assertIsNone(read_switch(str(self.path)), "别人建的")
        link = self.base / "link"
        link.symlink_to(self.path)
        self.assertIsNone(read_switch(str(link)))
        os.link(self.path, self.base / "hard")
        self.assertIsNone(read_switch(str(self.path)), "硬链接")
        self.path.unlink()
        os.mkfifo(self.path, 0o600)
        self.assertIsNone(read_switch(str(self.path)))  # 也不会卡住

    def test_bad_content_means_off(self) -> None:
        good = {"id": "a", "minutes": 9}
        for value in ({**good, "fps": 4}, {**good, "fps": 31}, {**good, "fps": "15"}, {**good, "encoder": "maix"}, {**good, "encoder": []},
                      [1], {"id": "a"}, {"id": "../x", "minutes": 9}, {"id": "a", "minutes": 0}, {"id": "a", "minutes": True}):
            with self.subTest(value=value):
                self.write(value)
                self.assertIsNone(read_switch(str(self.path)))


class TapeTest(unittest.TestCase):
    def test_cut_or_damaged_file_is_good_up_to_there(self) -> None:
        bodies = [b"a" * 5, b"", b"c" * 9]
        raw = b"".join(tape.entry(tape.PICTURE, n, n * 10, body) for n, body in enumerate(bodies))
        ends = [tape.HEAD.size + 5, 2 * tape.HEAD.size + 5, 3 * tape.HEAD.size + 14]
        for size in range(len(raw) + 1):
            whole = sum(end <= size for end in ends)
            for tail in (b"", b"\0" * 50):  # 断电后末尾常常是一段 0
                got = list(tape.entries(io.BytesIO(raw[:size] + tail)))
                self.assertEqual([entry.body for entry in got], bodies[:whole], (size, tail[:1]))
        for at in range(ends[0], ends[1]):  # 第二条里任何一个字节坏了
            bad = bytearray(raw)
            bad[at] ^= 1
            self.assertEqual(len(list(tape.entries(io.BytesIO(bytes(bad))))), 1, at)

    def test_screen_stores_only_changed_rows(self) -> None:
        rng = random.Random(1)
        meta = {"format": "BGRA", "width": 16, "height": 12, "picture": True, "panes": []}
        first = bytes(rng.randrange(256) for _ in range(16 * 12 * 4))
        second = first[: 5 * 64] + bytes(64) + first[6 * 64 :]
        wide = {**meta, "width": 32, "height": 6}
        writer, reader, sizes = tape.Screen(), tape.Screen(), []
        for about, data in ((meta, first), (meta, second), (meta, second), (wide, first), (meta, first)):
            body = writer.encode(about, data)
            sizes.append(len(body))
            reader.decode(body)
            self.assertEqual((bytes(reader.data), reader.meta), (data, about))
        self.assertLess(max(sizes[1:3]), sizes[0] // 4)
        self.assertGreater(min(sizes[3:]), sizes[0] // 2)  # 尺寸变了就整张存


class HandoverTest(unittest.TestCase):
    """摄像头进程这一侧：真实的 forward，喂固定的帧流。"""

    W, H = 8, 6

    def setUp(self) -> None:
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.base = Path(temp.name)
        self.room = str(self.base / "record")
        self.frames = [bytes([n]) * (self.W * self.H * 3) for n in range(7)]
        self.stream = b"".join(struct.pack("<I", len(frame)) + frame for frame in self.frames)

    def open_room(self, fps: int | None = 30) -> None:
        os.mkdir(self.room, 0o700)
        if fps:
            tape.begin(self.room, fps)

    def forward(self, source=None) -> bytes:  # noqa: ANN001
        ours, theirs = socket.socketpair()
        read, write = os.pipe()
        listener = socket.socket()
        for item in (ours, theirs, listener):
            self.addCleanup(item.close)
        host = camera_host.Host(listener, [], os.getppid())
        host.client = camera_host.Client(ours, write)
        camera_host.forward(source or io.BytesIO(self.stream), host, self.W, self.H, str(self.base / "p.rgb"), self.room)
        host.drop()
        with os.fdopen(read, "rb") as file:
            return file.read()

    def test_off_means_no_copy_no_file(self) -> None:
        with mock.patch.object(tape, "put", side_effect=AssertionError) as put:
            self.assertEqual(self.forward(), self.stream)
        put.assert_not_called()
        self.assertEqual(os.listdir(self.base), ["p.rgb"])

    def test_due_frames_are_offered_whole_and_only_the_latest_is_kept(self) -> None:
        self.open_room()
        seen: list[tuple] = []
        real = tape.put

        def put(room: str, name: str, meta: dict, data: bytes) -> None:
            seen.append((meta["seq"], meta["width"], meta["height"], meta["t"], data))
            real(room, name, meta, data)

        before = time.monotonic_ns()
        with mock.patch.object(tape, "put", put), mock.patch.object(tape.Pace, "due", lambda _pace, _t: True):
            self.assertEqual(self.forward(), self.stream)  # 给 Harness 的一个字节都不差
        self.assertEqual([(s[0], *s[1:3], s[4]) for s in seen], [(n + 1, 8, 6, frame) for n, frame in enumerate(self.frames)])
        times = [before, *(s[3] for s in seen), time.monotonic_ns()]
        self.assertEqual(times, sorted(times))
        self.assertEqual(sorted(os.listdir(self.room)), ["frame", "rate"])  # 没人取也不攒
        meta, data = tape.Slot(self.room, tape.FRAME).take()
        self.assertEqual((meta["seq"], bytes(data)), (7, self.frames[6]))

    def test_frames_not_due_are_only_passed_on(self) -> None:
        self.open_room()
        seen: list[int] = []
        answers = iter([True, False, False, False, True, False, True])
        with mock.patch.object(tape, "put", lambda _room, _name, meta, data: seen.append((meta["seq"], data[0]))), \
                mock.patch.object(tape.Pace, "due", lambda _pace, _t: next(answers)):
            self.assertEqual(self.forward(), self.stream)
        self.assertEqual(seen, [(1, 0), (2, 4), (3, 6)])  # 编号连着：没挑中的不算丢

    def test_nothing_is_copied_before_the_recorder_is_ready(self) -> None:
        self.open_room(fps=None)
        with mock.patch.object(tape, "put", side_effect=AssertionError) as put:
            self.assertEqual(self.forward(), self.stream)
        put.assert_not_called()

    def test_pace_is_even_whatever_the_camera_does(self) -> None:
        # 板上实测：前 199 秒约 28 fps，之后更高，平均 35.5。
        rng = random.Random(3)
        steady = [("28", [28] * 20), ("35.5", [35.5] * 20), ("30", [30] * 20), ("15", [15] * 20), ("忽快忽慢", [28, 45, 33, 24, 50] * 4)]
        self.open_room(15)
        for name, seconds in steady:
            with self.subTest(name):
                pace, picked, slowest = tape.Pace(self.room), [], 1 / min(seconds)
                begin = now = 7.0
                for fps in seconds:
                    end = now + 1
                    while now < end:
                        t = now + rng.uniform(-0.003, 0.003)  # 读到的时刻有抖动
                        if pace.due(int(t * SECOND)):
                            picked.append(t)
                        now += 1 / fps
                self.assertAlmostEqual(len(picked) / (now - begin), 15, delta=0.2)
                for number, t in enumerate(picked):  # 每拍正好一张，离拍子不超过摄像头的一帧
                    late = t - picked[0] - number / 15
                    self.assertTrue(-0.02 < late < slowest + 0.02, (number, late))

    def test_pace_after_a_pause_does_not_catch_up(self) -> None:
        self.open_room(10)
        pace = tape.Pace(self.room)
        times = [n * SECOND // 50 for n in (*range(10), *range(200, 220))]  # 中间停了近 4 秒
        self.assertEqual([t * 50 // SECOND for t in times if pace.due(t)], [0, 5, 200, 205, 210, 215])
        tape.close(self.room)
        self.assertFalse(pace.due(10 * SECOND))
        self.open_room(25)  # 又开一段，换了帧率
        self.assertEqual([n for n in range(6) if pace.due(20 * SECOND + n * SECOND // 50)], [0, 2, 4])

    def test_recorder_trouble_never_reaches_harness(self) -> None:
        self.open_room()
        with mock.patch.object(tape, "put", side_effect=OSError):
            self.assertEqual(self.forward(), self.stream)

    def test_someone_elses_directory_or_link_is_not_used(self) -> None:
        real = self.base / "other"
        real.mkdir()
        os.symlink(real, self.room)
        self.assertEqual(self.forward(), self.stream)
        self.assertEqual(os.listdir(real), [])
        tape.close(self.room)
        self.assertTrue(os.path.islink(self.room))  # 也不删

    def test_close_even_if_a_write_was_in_flight(self) -> None:
        os.mkdir(self.room, 0o700)
        tape.put(self.room, tape.UI, {}, b"x")
        Path(self.room, "frame.1.tmp").write_bytes(b"half")
        tape.close(self.room)
        self.assertEqual(os.listdir(self.base), [])
        tape.close(self.room)  # 不在也不出错

    def test_close_really_takes_the_directory_away(self) -> None:
        # 旁边的 .old 被一个普通文件占着：以前改名失败就算了，摄像头进程会一直往里交帧，下次也录不了。
        taken = Path(self.room + ".old")
        taken.write_text("别人的")
        os.mkdir(self.room, 0o700)
        tape.put(self.room, tape.UI, {}, b"x")
        self.assertTrue(tape.close(self.room))
        self.assertFalse(tape.ours(self.room))
        self.assertEqual([path.name for path in self.base.iterdir()], [taken.name])
        self.assertEqual(taken.read_text(), "别人的")

    def test_close_leaves_similar_names_alone(self) -> None:
        kept = [self.base / f"record.{name}" for name in ("backup.old", "1.old", "1-2.old.old", "a-2.old")]
        left = self.base / "record.12-345.old"
        for folder in (*kept, left):
            folder.mkdir(mode=0o700)
            (folder / "x").write_bytes(b"x")
        tape.close(self.room)
        self.assertEqual([(folder / "x").exists() for folder in kept], [True] * 4)
        self.assertFalse(left.exists())

    def test_close_says_when_it_could_not(self) -> None:
        os.mkdir(self.room, 0o700)
        with mock.patch("os.rename", side_effect=OSError), mock.patch("os.rmdir", side_effect=OSError):
            self.assertIs(tape.close(self.room), False)


class RecorderTest(unittest.TestCase):
    """录制进程的逻辑，在本进程里跑。"""

    def setUp(self) -> None:
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.base = Path(temp.name)
        self.room = str(self.base / "record")
        os.mkdir(self.room, 0o700)
        self.folder = self.base / "recordings"
        self.free = 100 << 30
        self.sleep = lambda: None
        for patch in (
            mock.patch.dict(recorder.ENCODERS, pil=lambda: lambda w, h, data: bytes(data)),
            mock.patch.object(recorder, "free_space", lambda _folder: self.free),
            mock.patch.object(recorder.time, "sleep", lambda _seconds: self.sleep()),
            mock.patch.object(tape, "begin"),
            mock.patch.object(recorder, "say"),
        ):
            patch.start()
            self.addCleanup(patch.stop)

    def frame(self, seq: int, t: int) -> None:
        tape.put(self.room, tape.FRAME, {"seq": seq, "t": t, "width": 2, "height": 1}, bytes([seq]) * 6)

    def run_with(self, *steps, minutes: int = 1) -> recorder.Recorder:  # noqa: ANN002
        """录制进程每次没东西可取、要歇一下时走一步，走完就让它停。"""
        worker = recorder.Recorder(self.room, str(self.base / "status"), str(self.folder), "a1", minutes)
        self.worker = worker
        left = list(steps)

        def sleep() -> None:
            if left:
                left.pop(0)()
            else:
                worker.asked = True

        self.sleep = sleep
        self.code = worker.run()
        return worker

    def until(self, check):  # noqa: ANN001, ANN201
        """一步：等 Writer 线程做到。"""
        def step() -> None:
            pause = threading.Event()
            for _ in range(500):
                if check():
                    return
                pause.wait(0.01)
            self.fail("没等到")

        return step

    def written(self, count: int):  # noqa: ANN201
        return self.until(lambda: len(read_tape(self.worker.path)) >= count)

    def status(self) -> dict:
        return json.loads((self.base / "status").read_text())

    def test_dropped_frames_are_counted_not_queued(self) -> None:
        def burst() -> None:
            for seq in (2, 3, 4):
                self.frame(seq, seq * 10)

        # 最后一步：摄像头重开过，序号从头来，时间照样往前走，不算丢。
        worker = self.run_with(lambda: self.frame(1, 10), burst, lambda: self.frame(5, 50), lambda: self.frame(0, 60))
        got = [entry for entry in read_tape(worker.path) if entry.kind == tape.PICTURE]
        self.assertEqual([(e.seq, e.t, e.body[0]) for e in got], [(1, 10, 1), (4, 40, 4), (5, 50, 5), (0, 60, 0)])
        self.assertEqual((worker.frames, worker.dropped), (4, 2))
        self.assertEqual((self.status()["dropped"], self.status()["state"]), (2, "finished"))

    def test_files_are_private_and_never_follow_links(self) -> None:
        self.folder.mkdir(mode=0o755)
        worker = self.run_with()
        self.assertEqual(stat.S_IMODE(self.folder.stat().st_mode), 0o700)
        self.assertEqual(stat.S_IMODE(os.stat(worker.path).st_mode), 0o600)
        self.assertEqual([entry.kind for entry in read_tape(worker.path)], [tape.START, tape.END])
        again = self.run_with()
        self.assertNotEqual(again.path, worker.path)
        elsewhere = self.base / "elsewhere"
        elsewhere.mkdir()
        self.folder = self.base / "link"
        self.folder.symlink_to(elsewhere)
        self.run_with()
        self.assertEqual((self.code, self.status()["state"], os.listdir(elsewhere)), (1, "failed", []))

    def test_low_space_stops_by_itself(self) -> None:
        clock = [time.monotonic()]

        def fill() -> None:
            self.free = recorder.FREE_MIN - 1
            clock[0] += 2

        with mock.patch.object(recorder.time, "monotonic", lambda: clock[0]):
            worker = self.run_with(lambda: self.frame(1, 10), fill, self.until(lambda: self.worker.writer.free == self.free), lambda: self.fail("没有停"))
        self.assertEqual((self.code, worker.reason, worker.frames), (0, "剩余空间不够", 1))
        self.assertEqual(json.loads(read_tape(worker.path)[-1].body), {"reason": "剩余空间不够"})
        # 一开始就不够：不建文件。
        before = os.listdir(self.folder)
        self.run_with()
        self.assertEqual((self.status()["reason"], os.listdir(self.folder)), ("剩余空间不够", before))

    def test_longest_time(self) -> None:
        clock = [100.0]
        with mock.patch.object(recorder.time, "monotonic", lambda: clock[0]):
            worker = self.run_with(lambda: clock.__setitem__(0, 100 + 119), lambda: clock.__setitem__(0, 100 + 120),
                                   lambda: self.fail("没有停"), minutes=2)
        self.assertEqual(worker.reason, "录满 2 分钟")

    def test_full_card_leaves_only_whole_entries(self) -> None:
        real = preview.write_all

        def write_all(fd: int, data: bytes) -> None:
            if data[4:5] == tape.PICTURE:
                real(fd, data[:20])
                raise OSError(28, "No space left on device")
            real(fd, data)

        with mock.patch.object(preview, "write_all", write_all):
            real_put = tape.pack({"seq": 1, "t": 10, "width": 2, "height": 1}) + bytes(6)
            worker = self.run_with(lambda: Path(self.room, "frame").write_bytes(real_put), self.until(lambda: self.worker.writer.failed),
                                   lambda: self.fail("没有停"))
        self.assertIn("写不进去", worker.reason)
        self.assertEqual([entry.kind for entry in read_tape(worker.path)], [tape.START, tape.END])

    def test_failed_sync_at_the_end_is_not_called_a_normal_stop(self) -> None:
        with mock.patch.object(recorder, "_sync", side_effect=OSError(5, "Input/output error")):
            worker = self.run_with(lambda: self.frame(1, 10))
        self.assertIn("没能落盘（OSError）", self.status()["reason"])
        self.assertIn("没能落盘", record_cam.describe(self.status()) + self.status()["reason"])
        self.assertEqual([e.kind for e in read_tape(worker.path)], [tape.START, tape.PICTURE, tape.END])  # 写好的都留着

    def test_failed_sync_just_before_stopping_is_reported_too(self) -> None:
        # 内核把同一个错误只报一次：后台那次报过了，最后一次同步就是成功的。
        tried = threading.Event()

        def sync(_fd: int) -> None:
            if not tried.is_set():
                tried.set()
                raise OSError(5, "Input/output error")

        def stop() -> None:
            self.worker.asked = True
            tried.wait(5)

        with mock.patch.object(recorder, "_sync", sync), mock.patch.object(recorder, "SYNC_EVERY", 0.01):
            self.run_with(stop)
        self.assertIn("没能落盘（OSError）", self.status()["reason"])

    def test_missing_pillow_is_reported(self) -> None:
        with mock.patch.dict(recorder.ENCODERS, pil=mock.Mock(side_effect=ImportError)):
            self.run_with()
        self.assertEqual((self.code, self.status()["state"]), (1, "failed"))
        self.assertFalse(self.folder.exists())

    def test_stuck_card_does_not_stop_taking_frames(self) -> None:
        # SD 卡落盘卡住：取帧照旧，卡住的时间里来的都在，也不算进片尾。
        stuck, freed = threading.Event(), threading.Event()

        def sync(_fd: int) -> None:
            if not freed.is_set():
                stuck.set()
                freed.wait(10)

        def end() -> None:
            self.worker.asked = True
            self.stopped_at = time.monotonic_ns()
            threading.Timer(0.4, freed.set).start()

        steps = [lambda n=n: self.frame(n, n * 10) for n in range(2, 42)]
        with mock.patch.object(recorder, "_sync", sync), mock.patch.object(recorder, "SYNC_EVERY", 0):
            worker = self.run_with(lambda: self.frame(1, 10), lambda: self.assertTrue(stuck.wait(5)), *steps,
                                   lambda: self.assertEqual((self.worker.frames, self.worker.writer.size < 1000), (41, True)), end)
        entries = read_tape(worker.path)
        self.assertEqual([e.seq for e in entries if e.kind == tape.PICTURE], list(range(1, 42)))
        self.assertEqual((worker.dropped, worker.reason), (0, "正常停止"))
        self.assertLess(entries[-1].t - self.stopped_at, SECOND // 5)

    def test_stuck_for_too_long_drops_frames_but_keeps_the_screen_right(self) -> None:
        stuck, freed = threading.Event(), threading.Event()
        about = {"format": "BGRA", "width": 4, "height": 2, "picture": True, "panes": []}

        def sync(_fd: int) -> None:
            if not freed.is_set():
                stuck.set()
                freed.wait(10)

        def show(seq: int):  # noqa: ANN202
            return lambda: tape.put(self.room, tape.UI, {**about, "seq": seq, "t": seq * 10}, bytes([seq]) * 32)

        with mock.patch.object(recorder, "_sync", sync), mock.patch.object(recorder, "SYNC_EVERY", 0), mock.patch.object(recorder, "BUFFER", 300):
            worker = self.run_with(
                show(1), lambda: self.assertTrue(stuck.wait(5)), *[lambda n=n: self.frame(n, n * 10) for n in range(1, 31)],
                *[show(n) for n in range(2, 12)], lambda: self.assertLess(self.worker.writer._held, 1000), freed.set,
                self.until(lambda: self.worker.writer._held == 0), lambda: self.frame(31, 310),
            )  # fmt: skip
        entries = read_tape(worker.path)
        seqs = [e.seq for e in entries if e.kind == tape.PICTURE]
        self.assertLess(len(seqs), 20)
        self.assertEqual((seqs[-1], worker.dropped), (31, 31 - len(seqs)))
        screen = tape.Screen()
        for entry in entries:
            if entry.kind == tape.SCREEN:
                screen.decode(entry.body)
        self.assertEqual(bytes(screen.data), bytes([11]) * 32)  # 最后一页没丢，也没拼错

    def test_the_taking_thread_never_touches_the_card(self) -> None:
        owners: dict[str, set] = {}
        real = {name: getattr(recorder, name) for name in ("free_space", "_sync")}
        write_all = preview.write_all

        def note(name: str, function):  # noqa: ANN001, ANN202
            def call(*args):  # noqa: ANN002, ANN202
                owners.setdefault(name, set()).add(threading.current_thread() is threading.main_thread())
                return function(*args)

            return call

        def write(fd: int, data: bytes) -> None:
            if data[:4] == tape.MAGIC:
                owners.setdefault("write", set()).add(threading.current_thread() is threading.main_thread())
            write_all(fd, data)

        def watch() -> None:
            owners.clear()  # 开录之前在主线程看一次空间，不算

        with mock.patch.object(recorder, "free_space", note("free_space", real["free_space"])), \
                mock.patch.object(recorder, "_sync", note("_sync", real["_sync"])), \
                mock.patch.object(preview, "write_all", write), mock.patch.object(recorder, "SYNC_EVERY", 0):
            self.run_with(watch, lambda: self.frame(1, 10), self.written(2), self.until(lambda: "free_space" in owners))
        self.assertEqual(owners, {"write": {False}, "_sync": {False}, "free_space": {False}})

    def test_faster_encoder_is_chosen_and_broken_ones_skipped(self) -> None:
        def slow(_w: int, _h: int, data: memoryview) -> bytes:
            return bytes(sum(data[:20000]) % 256 for _ in range(9))

        makers = {"pil": lambda: slow, "cv2": lambda: lambda w, h, data: b"x", "gone": mock.Mock(side_effect=ImportError)}
        with mock.patch.dict(recorder.ENCODERS, makers, clear=True):
            costs = recorder.compare_encoders(4, 4, bytes(20000))
            self.assertEqual(sorted(costs), ["cv2", "pil"])
            self.assertLess(costs["cv2"], costs["pil"])
            with mock.patch.dict(sys.modules, sample_kitchen=mock.Mock(camera_frame=lambda: bytes(20000))), \
                    contextlib.redirect_stdout(io.StringIO()):
                self.assertEqual(record_cam.fastest(), "cv2")
        with mock.patch.dict(sys.modules, sample_kitchen=None):
            self.assertEqual(record_cam.fastest(), "pil")

    def test_single_layer_is_visible_in_status(self) -> None:
        meta = {"seq": 1, "t": 5, "format": "RGB", "width": 4, "height": 2, "picture": True, "panes": []}
        self.run_with(lambda: tape.put(self.room, tape.UI, meta, bytes(24)))
        self.assertTrue(self.status()["single"])
        self.assertIn("单层显示", record_cam.describe(self.status()))

    def test_never_imports_maix(self) -> None:
        # 板上实测：另一个进程用 MaixPy 编码会重新配置芯片的公共内存池。
        for name in ("recorder.py", "tape.py", "preview.py"):
            tree = ast.parse((ROOT / "cam_app" / "nomacook_page" / name).read_text(encoding="utf-8"))
            for node in ast.walk(tree):
                names = [a.name for a in node.names] if isinstance(node, ast.Import) else [node.module or ""] if isinstance(node, ast.ImportFrom) else []
                self.assertFalse([n for n in names if n.split(".")[0] in {"maix", "maix_device"}], name)


class AppTest(Case):
    """真实主循环、真实摄像头进程和录制进程；屏幕、Bridge、Harness 是假的。"""

    def setUp(self) -> None:
        super().setUp()
        self.free = self.base / "free"
        self.free.write_text(str(100 << 30))
        for patch in (
            mock.patch.dict(os.environ, {"CAM": str(ROOT / "cam_app"), "FREE": str(self.free)}),
            mock.patch.object(RecordingCanvas, "pixels", lambda _canvas: pixels(), create=True),
        ):
            patch.start()
            self.addCleanup(patch.stop)
        self.spawned: list[subprocess.Popen] = []

    def spawn(self, argv: list[str], **options) -> subprocess.Popen:  # noqa: ANN003
        """录制进程换成带假压缩的那一个，别的照旧；写进模拟的 /proc。"""
        real = [sys.executable, "-c", CHILD, *argv[2:]] if RECORDER in argv else argv
        process = subprocess.Popen(real, **options)
        write_proc(self.proc, process.pid, "python3", os.getpid(), 7100, group=process.pid, session=process.pid, cmdline=argv)
        if RECORDER in argv:
            self.spawned.append(process)
        return process

    def turn_on(self, ident: str = "a1", minutes: int = 90) -> bool:
        preview.atomic(self.paths.record_switch, json.dumps({"id": ident, "minutes": minutes}).encode())
        return True

    def turn_off(self) -> bool:
        os.unlink(self.paths.record_switch)
        return True

    def play(self, *steps, status: dict = IDLE) -> App:  # noqa: ANN002
        self.link = FakeLink(status)
        self.device = FakeDevice(frames=10**6)
        child = Recorder(self.paths, popen=self.spawn, term_wait=2.0, guard=False)
        self.app = App(self.device, self.paths, harness=Harness(self.paths, term_wait=0.5, guard=False), link=self.link,
                       home=Home(enabled=False), speaker=FakeSpeaker(), recording=Recording(self.paths, child),
                       camera=Camera(self.paths, popen=self.spawn, term_wait=2.0, guard=False), sleep=lambda _s: time.sleep(0.005))
        left = list(steps)

        def until() -> bool:
            if left and self.device.turns > 1 and left[0]():
                left.pop(0)
            return not left or time.monotonic() > deadline

        deadline = time.monotonic() + 12
        self.device.until = until
        self.err = io.StringIO()
        with contextlib.redirect_stderr(self.err):
            self.app.run()
        self.assertEqual(left, [], "没走完")
        self.assertFalse(Path(self.paths.busy).exists())
        self.assertFalse(Path(self.paths.owner).exists())
        self.assertFalse(Path(self.paths.record_room).exists())
        self.assertFalse(Path(self.paths.record_room + ".old").exists())
        for process in self.spawned:
            self.assertTrue(_gone(process.pid))
        return self.app

    def turns(self, count: int):  # noqa: ANN201
        until: list[int] = []

        def step() -> bool:
            until[:] = until or [self.device.turns + count]
            return self.device.turns >= until[0]

        return step

    def recorded(self, count: int, spawned: int = 1):  # noqa: ANN201
        """第几次录制已经写了这么多帧。"""
        def step() -> bool:
            files = self.files()
            return len(self.spawned) >= spawned and len(files) >= max(1, spawned) and sum(
                entry.kind == tape.PICTURE for entry in read_tape(files[spawned - 1])
            ) >= count

        return step

    def files(self) -> list[Path]:
        return sorted(Path(self.paths.recordings).glob("*.ncr"), key=lambda path: path.stat().st_ino)

    def stopped(self) -> bool:
        return self.app.recording.child.process is None

    def test_off_starts_nothing_and_writes_nothing(self) -> None:
        with mock.patch.object(RecordingCanvas, "pixels", side_effect=AssertionError), \
                mock.patch.object(tape, "put", side_effect=AssertionError):
            self.play(self.turns(150), status=cooking())
        self.assertEqual(self.spawned, [])
        self.assertEqual([path.name for path in self.base.iterdir() if "record" in path.name], [])
        self.assertEqual(self.err.getvalue(), "")

    def test_start_and_stop_while_running(self) -> None:
        def on_record() -> bool:
            owner = json.loads(Path(self.paths.owner).read_text())
            self.assertEqual(owner["recorder"][0], self.spawned[0].pid)
            self.assertIn(RECORDER, owner["recorder"][2])
            self.assertEqual(stat.S_IMODE(os.stat(self.paths.record_room).st_mode), 0o700)
            return True

        def off_record() -> bool:
            self.assertIsNone(json.loads(Path(self.paths.owner).read_text())["recorder"])
            self.assertFalse(Path(self.paths.record_room).exists())
            return True

        self.play(self.turns(20), self.turn_on, self.recorded(5), on_record, self.turn_off, self.stopped, off_record,
                  self.turns(20), lambda: self.turn_on("b2"), self.recorded(3, 2), status=cooking())
        self.assertEqual(len(self.cameras()), 1)  # 摄像头、屏幕、语音都没动
        self.assertEqual(self.device.trace.count("open"), 1)
        self.assertEqual(self.starts(), 1)
        self.assertEqual(len(self.spawned), 2)
        for path in self.files():
            entries = read_tape(path)
            self.assertEqual((entries[0].kind, entries[-1].kind), (tape.START, tape.END))  # 第二段是退出时收的尾
            self.assertEqual(json.loads(entries[-1].body)["reason"], "正常停止")
            screens = [entry for entry in entries if entry.kind == tape.SCREEN]
            self.assertGreaterEqual(len(screens), 1)  # 开录时屏幕没变，也有当时那一页
            pictures = [entry for entry in entries if entry.kind == tape.PICTURE]
            # 录制进程准备好了才开始交：片头没有一两秒的空白。
            self.assertLess(max(screens[0].t, pictures[0].t) - entries[0].t, SECOND // 2)
            self.assertLess(min(b.t - a.t for a, b in zip(pictures, pictures[1:])), SECOND // 5)
            self.assertGreater(min(b.t - a.t for a, b in zip(pictures, pictures[1:])), SECOND // 25)  # 摄像头约 90 fps，没有全录

    def test_screen_changes_are_recorded_with_their_glass(self) -> None:
        self.play(self.turn_on, self.recorded(2), lambda: setattr(self.link, "status", cooking()) or True,
                  lambda: self.app.controller.voice.link == "ready", self.turns(30), status=cooking(state="not_started"))
        entries = [entry for entry in read_tape(self.files()[0]) if entry.kind == tape.SCREEN]
        self.assertGreater(len(entries), 1)
        self.assertEqual([entry.t for entry in entries], sorted(entry.t for entry in entries))
        panes = [tape.unpack(entry.body)[0]["panes"] for entry in entries]
        self.assertEqual(panes[-1], [list(pane) for pane in self.app.panes])
        self.assertTrue(any(panes))

    def test_killed_recorder_does_not_touch_cooking(self) -> None:
        def kill() -> bool:
            os.kill(self.spawned[0].pid, signal.SIGKILL)
            return True

        drawn: list[int] = []
        self.play(self.turn_on, self.recorded(3), kill, self.stopped, lambda: drawn.append(self.app.preview.frame.seq) or True,
                  self.turns(150), lambda: self.app.preview.frame.seq > drawn[0] and self.app.controller.voice.link == "ready",
                  status=cooking())
        self.assertEqual(len(self.spawned), 1)  # 不自己反复拉起
        self.assertEqual((self.starts(), len(self.cameras())), (1, 1))
        self.assertIn("录制进程意外停了", self.err.getvalue())
        self.assertGreaterEqual(len(read_tape(self.files()[0])), 4)  # 已经录下的能用

    def test_frozen_recorder_never_blocks_the_page(self) -> None:
        slow: list[float] = []

        def freeze() -> bool:
            os.kill(self.spawned[0].pid, signal.SIGSTOP)  # 像卡在存储上：不取，也不理 SIGTERM
            frame = self.app.frame

            def timed() -> None:
                began = time.monotonic()
                frame()
                slow.append(time.monotonic() - began)

            self.app.frame = timed
            return True

        self.play(self.turn_on, self.recorded(3), freeze, self.turns(50), self.turn_off, self.stopped, self.turns(20), status=cooking())
        self.assertLess(max(slow), 0.5)
        self.assertEqual(self.spawned[0].returncode, -signal.SIGKILL)

    def test_cannot_start_is_only_a_line_in_the_log(self) -> None:
        with mock.patch.object(Recorder, "start", side_effect=OSError):
            self.play(self.turn_on, self.turns(150), status=cooking())
        self.assertEqual(self.err.getvalue().count("录屏出错（OSError）"), 1)
        self.assertEqual(self.starts(), 1)

    def full_card(self, when):  # noqa: ANN001, ANN201
        """运行记录第一次遇到 when(要写的内容) 时，卡满了。"""
        real, failed = OwnerRecord.update, []

        def update(record: OwnerRecord, **values) -> None:  # noqa: ANN003
            if not failed and when(values):
                failed.append(Path(self.paths.owner).read_text())
                raise OSError(28, "No space left on device")
            real(record, **values)

        return failed, mock.patch.object(OwnerRecord, "update", update)

    def test_full_card_when_starting_gives_up_recording_only(self) -> None:
        failed, patch = self.full_card(lambda values: values.get("recorder") is not None)
        with patch:
            self.play(self.turn_on, lambda: bool(self.spawned), self.stopped,
                      lambda: self.assertFalse(Path(self.paths.record_room).exists()) or True, self.turns(60),
                      lambda: self.turn_on("b2"), lambda: len(self.spawned) == 2 and self.recorded(2, len(self.files()))(),
                      status=cooking())  # fmt: skip
        self.assertEqual(len(failed), 1)
        self.assertIn("没有录", self.err.getvalue())
        self.assertNotIn("意外", self.err.getvalue())
        self.assertEqual((self.starts(), len(self.cameras()), self.device.trace.count("open")), (1, 1, 1))

    def test_full_card_when_stopping_keeps_cooking_and_the_last_record(self) -> None:
        kept: list[str] = []
        failed, patch = self.full_card(lambda values: bool(self.spawned) and values.get("recorder") is None)
        with patch:
            self.play(self.turn_on, self.recorded(2), self.turn_off, self.stopped, self.turns(60),
                      lambda: kept.append(Path(self.paths.owner).read_text()) or True, status=cooking())
        self.assertEqual(kept, failed)  # 还是上次写好的那份
        self.assertEqual(json.loads(kept[0])["recorder"][0], self.spawned[0].pid)
        self.assertEqual((self.starts(), len(self.cameras()), self.device.trace.count("open")), (1, 1, 1))

    def test_full_card_for_the_log_line_does_not_matter_either(self) -> None:
        real = App._report

        def report(title: str, detail: str) -> None:
            if title == "录屏":
                raise OSError(28, "No space left on device")
            real(title, detail)

        with mock.patch.object(App, "_report", staticmethod(report)), mock.patch.object(Recorder, "start", side_effect=OSError):
            self.play(self.turn_on, self.turns(150), status=cooking())
        self.assertEqual(self.starts(), 1)

    def test_other_record_writes_still_fail_loudly(self) -> None:
        # 只隔离录屏触发的：Harness、摄像头自己的变化写不进去，和以前一样往外抛；录屏那次失败也不吞掉它们的变化。
        app = App(FakeDevice(), self.paths, link=FakeLink(IDLE), home=Home(enabled=False))
        app.owner.write(None)
        for child in (app.harness, app.camera):
            with self.subTest(type(child).__name__), mock.patch.object(app.owner, "update", side_effect=OSError(28, "full")), \
                    contextlib.redirect_stderr(io.StringIO()):
                child.changed = app.recording.changed = True
                app._check_recording()
                self.assertTrue(child.changed)
                with self.assertRaises(OSError):
                    app._check_harness() if child is app.harness else app._check_camera()
                child.changed = False

    def test_low_space_ends_it_and_waits_for_a_new_start(self) -> None:
        self.play(self.turn_on, self.recorded(2), lambda: self.free.write_text("1") > 0, self.stopped, self.turns(150))
        self.assertEqual(len(self.spawned), 1)
        self.assertNotIn("意外", self.err.getvalue())
        self.assertEqual(json.loads(read_tape(self.files()[0])[-1].body)["reason"], "剩余空间不够")

    def test_reopening_with_the_switch_on_starts_a_new_one(self) -> None:
        self.turn_on()
        for count in (1, 2):
            self.play(self.recorded(2, count))
            self.assertEqual(len(self.files()), count)

    def test_nothing_starts_without_a_run_record(self) -> None:
        # 只显示提示就退出的那条路：没有运行记录，不起进程。
        self.turn_on()
        os.unlink(self.paths.binding)
        self.device = FakeDevice(frames=200)
        with mock.patch.object(runner_module.App, "_shutdown"):
            app = App(self.device, self.paths, link=FakeLink(IDLE), home=Home(enabled=False), sleep=lambda _s: time.sleep(0.005))
            app.run()
        os.close(app.lock)
        self.assertIsNone(app.recording.child.process)

    def test_terminal_script(self) -> None:
        said: list[str] = []
        run = (
            "import json, sys; sys.path[:0] = [{0!r}, {1!r}]; import record_cam; from nomacook_page.harness import Paths; "
            "paths = Paths(**json.loads(sys.argv[2])); record_cam.free_space = lambda f: 100 << 30; record_cam.fastest = lambda: 'pil'; "
            "print(record_cam.start(paths, 90) if sys.argv[1] == 'start' else record_cam.stop(paths) if sys.argv[1] == 'stop' "
            "else record_cam.show(paths))"
        ).format(str(ROOT / "scripts"), str(ROOT / "cam_app"))

        def terminal(command: str):  # noqa: ANN202
            """像负责人那样在另一个终端里运行，页面这边照常转。"""
            job: list[subprocess.Popen] = []

            def step() -> bool:
                if not job:
                    job.append(subprocess.Popen([sys.executable, "-c", run, command, json.dumps(self.paths.__dict__)],
                                                stdout=subprocess.PIPE, text=True))
                if job[0].poll() is None:
                    return False
                said.append(job[0].stdout.read())
                job[0].stdout.close()
                return True

            return step

        self.play(terminal("status"), terminal("start"), terminal("start"), self.recorded(3), terminal("status"), terminal("stop"), terminal("stop"))
        self.assertIn("还没录过", said[0])
        self.assertIn("开始录了", said[1])
        self.assertIn("已经开着", said[2])
        self.assertIn("正在录", said[3])
        self.assertIn(str(self.files()[0]), said[3])
        self.assertIn("正常停止", said[4])
        self.assertIn("本来就没开", said[5])


class ScriptTest(Case):
    def setUp(self) -> None:
        super().setUp()
        patch = mock.patch.object(record_cam, "fastest", return_value="pil")
        patch.start()
        self.addCleanup(patch.stop)

    def test_start_without_page_and_low_space(self) -> None:
        with mock.patch.object(record_cam, "free_space", return_value=recorder.FREE_MIN - 1):
            with self.assertRaises(SystemExit):
                record_cam.start(self.paths, 90, 20, 0)
        self.assertFalse(Path(self.paths.record_switch).exists())
        with mock.patch.object(record_cam, "free_space", return_value=recorder.FREE_MIN):
            self.assertIn("打开后自动开始", record_cam.start(self.paths, 90, 20, 0))
        self.assertEqual(stat.S_IMODE(os.stat(self.paths.record_switch).st_mode), 0o600)
        self.assertEqual(read_switch(self.paths.record_switch)[1:], (90, 20, "pil"))

    def test_dead_recorder_and_restart_after_auto_stop(self) -> None:
        status = {"id": "a1", "state": "recording", "reason": "", "file": "x.ncr", "bytes": 1, "seconds": 9.0, "updated": time.monotonic() - 60,
                  "fps": 15, "frames": 1, "dropped": 0, "screens": 1, "screens_dropped": 0, "single": False, "free": 1}  # fmt: skip
        Path(self.paths.record_status).write_text(json.dumps(status))
        self.assertIn("没有写结尾", record_cam.show(self.paths))
        # 上一段自己停了、开关还开着：直接 start 就新起一段，不用先 stop。
        preview.atomic(self.paths.record_switch, b'{"id": "a1", "minutes": 90}')
        with mock.patch.object(record_cam, "free_space", return_value=recorder.FREE_MIN):
            record_cam.start(self.paths, 90, 15, 0)
        self.assertNotEqual(read_switch(self.paths.record_switch).ident, "a1")


class RecoveryTest(Case):
    def test_left_over_recorder_is_verified_then_ended(self) -> None:
        argv = [sys.executable, RECORDER, "room"]
        ours = self.sleeper(start_new_session=True)
        write_proc(self.proc, ours.pid, "python3", 1, 8100, group=ours.pid, session=ours.pid, cmdline=argv)
        self.record(recorder=[ours.pid, "8100", "\0".join(argv) + "\0"])
        threading.Thread(target=ours.wait).start()  # 收掉退出的子进程，不留僵尸
        recover(self.paths, 1.0, 1.0)
        self.assertEqual(ours.wait(2), -signal.SIGTERM)
        # 命令行不是录制进程的：不动它。
        other = self.sleeper(start_new_session=True)
        write_proc(self.proc, other.pid, "python3", 1, 8101, group=other.pid, session=other.pid, cmdline=["python3", "x.py"])
        self.record(recorder=[other.pid, "8101", "python3\0x.py\0"])
        with self.assertRaises(Notice):
            recover(self.paths, 0.2, 0.2)
        self.assertIsNone(other.poll())


class ComposeTest(unittest.TestCase):
    """时间戳 → 30 fps。需要 Pillow。"""

    def setUp(self) -> None:
        try:
            import PIL  # noqa: F401
        except ImportError:
            self.skipTest("Pillow not installed")
        import compose_recording

        self.tool = compose_recording

    def jpeg(self, color: tuple[int, int, int]) -> bytes:
        return recorder.pil_encoder()(16, 12, memoryview(bytes(color) * (16 * 12)))

    def film(self, frames, screens=(), end: float | None = None) -> io.BytesIO:  # noqa: ANN001
        """frames：(秒, 序号, 颜色)；screens：(秒, 透明度, 有没有画面)。"""
        base, screen = 50 * SECOND, tape.Screen()
        raw = tape.entry(tape.START, 0, base, b"{}")
        for number, (t, alpha, picture) in enumerate(screens):
            meta = {"format": "BGRA", "width": 640, "height": 480, "picture": picture, "panes": []}
            body = screen.encode(meta, bytes([0, 0, 255, alpha]) * (640 * 480))
            raw += tape.entry(tape.SCREEN, number, base + int(t * SECOND), body)
        for t, seq, color in frames:
            raw += tape.entry(tape.PICTURE, seq, base + int(t * SECOND), self.jpeg(color))
        if end is not None:
            raw += tape.entry(tape.END, 0, base + int(end * SECOND), b'{"reason": "ok"}')
        return io.BytesIO(raw)

    def colors(self, film: io.BytesIO) -> tuple[list, list]:
        found = self.tool.index(film)
        middle = (480 * 1280 + 640) * 3
        pairs = [(a[middle : middle + 3], b[middle : middle + 3]) for a, b in self.tool.render(film, found)]
        near = [[tuple(round(v / 51) for v in pixel) for pixel in side] for side in zip(*pairs)]
        return near[0], near[1]

    def test_dropped_frames_hold_instead_of_speeding_up(self) -> None:
        red, green = (255, 0, 0), (0, 255, 0)
        film = self.film([(0, 0, red), (0.1, 1, green), (1.0, 14, red)], end=1.5)
        found = self.tool.index(film)
        self.assertEqual((found.dropped, found.seconds, found.lost), (12, 1.5, 0))
        screen, clean = self.colors(film)
        self.assertEqual(clean, [(5, 0, 0)] * 3 + [(0, 5, 0)] * 27 + [(5, 0, 0)] * 15)
        self.assertEqual(screen, clean)
        self.assertIn("最长间隔：0.90 秒", self.tool.summary(Path("x"), found))

    def test_screen_layer_follows_its_own_clock(self) -> None:
        film = self.film([(0, 0, (0, 0, 0))], [(0, 0, True), (0.2, 255, True), (0.5, 0, False)], end=1.0)
        screen, clean = self.colors(film)
        dark = tuple(round(v / 51) for v in self.tool.UNDER)
        self.assertEqual(screen, [(0, 0, 0)] * 6 + [(5, 0, 0)] * 9 + [dark] * 15)
        self.assertEqual(clean, [(0, 0, 0)] * 30)

    def test_screen_before_the_first_picture_is_kept(self) -> None:
        # 摄像头第 5 秒才来第一帧：前 5 秒照常显示当时的界面，纯画面补黑，两路一样长。
        white, dark = (5, 5, 5), tuple(round(v / 51) for v in self.tool.UNDER)
        for early in (0, 0.1):  # 开录时先交出去的那页，时间可能比录像的开头还早一点
            with self.subTest(early=early):
                film = self.film([(5, 0, (255, 255, 255))], [(-early, 255, False), (2, 0, False), (5, 0, True)], end=7)
                found, lead = self.tool.index(film), round(early * 30)
                screen, clean = self.colors(film)
                self.assertEqual((len(screen), len(clean)), (210 + lead, 210 + lead))
                self.assertEqual(screen, [(5, 0, 0)] * (60 + lead) + [dark] * 90 + [white] * 60)
                self.assertEqual(clean, [(0, 0, 0)] * (150 + lead) + [white] * 60)
                self.assertIn(f"最长间隔：{5 + early:.2f} 秒", self.tool.summary(Path("x"), found))

    def test_cut_file_is_composed_up_to_the_cut(self) -> None:
        whole = self.film([(n / 15, n, (9, 9, 9)) for n in range(31)], end=3).getvalue()
        film = io.BytesIO(whole[:-60])
        found = self.tool.index(film)
        self.assertEqual((len(found.frames), found.reason), (30 + (found.lost < 100), ""))
        self.assertAlmostEqual(found.seconds, 2, delta=0.1)
        self.assertIn("没有结尾", self.tool.summary(Path("x"), found))

    def test_single_layer_page_is_shown_as_it_was(self) -> None:
        film = self.film([(0, 0, (0, 0, 0))], end=0.1).getvalue()
        meta = {"format": "RGB", "width": 640, "height": 480, "picture": True, "panes": []}
        film += tape.entry(tape.SCREEN, 0, 50 * SECOND, tape.Screen().encode(meta, bytes([0, 0, 255]) * (640 * 480)))
        self.assertEqual(set(self.colors(io.BytesIO(film))[0]), {(0, 0, 5)})


if __name__ == "__main__":
    unittest.main()
