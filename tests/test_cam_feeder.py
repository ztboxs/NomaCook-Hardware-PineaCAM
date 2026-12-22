"""摄像头转发 feeder 和取景画面文件：逐字节转发、参数透传、原子写、各种退出时的清理、页面读取。"""

from __future__ import annotations

import io
import json
import os
import signal
import stat
import struct
import subprocess
import sys
import tempfile
import textwrap
import time
import unittest
from pathlib import Path
from unittest import mock

ROOT = Path(__file__).resolve().parent.parent
CAM = ROOT / "cam_app"
sys.path.insert(0, str(CAM))

from nomacook_page import feeder, preview  # noqa: E402

W, H = 8, 6
SIZE = W * H * 3

# 假的官方 feeder：记下参数和进程号，按 FAKE_MODE 输出帧后退出或一直输出。
FAKE = textwrap.dedent(
    """
    import json, os, struct, sys, time
    with open(os.environ["FAKE_ARGS"], "w") as f:
        json.dump({"argv": sys.argv[1:], "pid": os.getpid()}, f)
    out = os.fdopen(1, "wb", buffering=0)
    size = int(os.environ["FAKE_SIZE"])
    mode = os.environ["FAKE_MODE"]
    n = 0
    while True:
        data = bytes((n * 7 + i) % 256 for i in range(size))
        out.write(struct.pack("<I", size) + data)
        n += 1
        if mode == "exit" and n == 7:
            out.write(struct.pack("<I", 10) + b"x" * 10)  # 长度不符的帧也原样转发
            out.write(b"\\x05\\x00")  # 半个头
            sys.exit(int(os.environ.get("FAKE_CODE", "0")))
        if mode == "forever":
            time.sleep(0.01)
    """
)

RUN = (
    "import os, sys; sys.path.insert(0, os.environ['CAM']); from nomacook_page import feeder; "
    "sys.exit(feeder.main(sys.argv[1:], official=os.environ['FAKE_OFFICIAL'], path=os.environ['FAKE_PREVIEW'], proc=os.environ['FAKE_PROC']))"
)


def expected_stream(frames: int = 7) -> bytes:
    out = b""
    for n in range(frames):
        out += struct.pack("<I", SIZE) + bytes((n * 7 + i) % 256 for i in range(SIZE))
    return out + struct.pack("<I", 10) + b"x" * 10 + b"\x05\x00"


def gone(pid: int, wait: float = 5.0) -> bool:
    deadline = time.monotonic() + wait
    while time.monotonic() < deadline:
        try:
            os.kill(pid, 0)
        except ProcessLookupError:
            return True
        time.sleep(0.05)
    return False


class FeederProcessTest(unittest.TestCase):
    """真实子进程：Harness 一侧用管道读本 feeder 的输出。"""

    def setUp(self) -> None:
        self.dir = tempfile.TemporaryDirectory()
        self.addCleanup(self.dir.cleanup)
        base = Path(self.dir.name)
        (base / "fake_feeder_camera.py").write_text(FAKE)
        self.args = base / "args.json"
        self.preview = str(base / "nomacook_preview.rgb")
        self.env = {
            **os.environ,
            "CAM": str(CAM),
            "FAKE_OFFICIAL": str(base / "fake_feeder_camera.py"),
            "FAKE_PREVIEW": self.preview,
            "FAKE_ARGS": str(self.args),
            "FAKE_SIZE": str(SIZE),
            "FAKE_PROC": str(base / "proc"),  # 默认不存在：整理不了也照常转发
        }

    def start(self, mode: str, *argv: str, **env: str) -> subprocess.Popen:
        process = subprocess.Popen(
            [sys.executable, "-c", RUN, *argv],
            stdin=subprocess.DEVNULL,
            stdout=subprocess.PIPE,
            env={**self.env, "FAKE_MODE": mode, **env},
        )
        self.addCleanup(self._reap, process)
        return process

    @staticmethod
    def _reap(process: subprocess.Popen) -> None:
        if process.poll() is None:
            process.kill()
        process.wait()
        if process.stdout:
            process.stdout.close()

    def child_pid(self) -> int:
        deadline = time.monotonic() + 5
        while time.monotonic() < deadline:
            try:
                return json.loads(self.args.read_text())["pid"]
            except (OSError, ValueError):
                time.sleep(0.02)
        self.fail("fake feeder did not start")

    def wait_preview(self) -> None:
        deadline = time.monotonic() + 5
        while not os.path.exists(self.preview):
            self.assertLess(time.monotonic(), deadline, "no preview written")
            time.sleep(0.02)

    def test_forwards_byte_for_byte_and_passes_arguments(self) -> None:
        process = self.start("exit", str(W), str(H), "--fps", "15", "--hmirror")
        out, _ = process.communicate(timeout=20)
        self.assertEqual(out, expected_stream())
        self.assertEqual(json.loads(self.args.read_text())["argv"], [str(W), str(H), "--fps", "15", "--hmirror"])
        self.assertEqual(process.returncode, 0)
        self.assertFalse(os.path.exists(self.preview))  # 官方 feeder 退出：跟着退出并删掉取景画面
        self.assertFalse([name for name in os.listdir(self.dir.name) if name.endswith(".tmp")])

    def test_official_failure_is_passed_on(self) -> None:
        process = self.start("exit", str(W), str(H), FAKE_CODE="3")
        out, _ = process.communicate(timeout=20)
        self.assertEqual(out, expected_stream())
        self.assertEqual(process.returncode, 1)

    def test_harness_closing_pipe_stops_both(self) -> None:
        process = self.start("forever", str(W), str(H))
        pid = self.child_pid()
        self.wait_preview()
        process.stdout.read(SIZE)
        process.stdout.close()  # Harness 停 feeder 前先关了读端
        self.assertEqual(process.wait(timeout=10), 0)
        self.assertTrue(gone(pid), "official feeder left running")
        self.assertFalse(os.path.exists(self.preview))

    def test_harness_killed_stops_both(self) -> None:
        # Harness 被 SIGKILL：它是管道读端唯一的持有人，读端随它关掉，转发 feeder 下一次写就出错退出，
        # 收掉官方 feeder。转发 feeder 自己不设父进程死亡信号，靠的就是这条路。
        holder = textwrap.dedent(
            f"""
            import os, subprocess, sys, time
            p = subprocess.Popen([sys.executable, "-c", {RUN!r}, "{W}", "{H}"], stdin=subprocess.DEVNULL,
                                 stdout=subprocess.PIPE)
            open(os.environ["FEEDER_PID"], "w").write(str(p.pid))
            p.stdout.read({SIZE})
            time.sleep(60)
            """
        )
        pid_file = os.path.join(self.dir.name, "feeder.pid")
        harness = subprocess.Popen([sys.executable, "-c", holder], env={**self.env, "FAKE_MODE": "forever", "FEEDER_PID": pid_file})
        self.addCleanup(lambda: (harness.poll() is None and harness.kill(), harness.wait()))
        official = self.child_pid()
        self.wait_preview()
        deadline = time.monotonic() + 5
        while not os.path.exists(pid_file) or not Path(pid_file).read_text():
            self.assertLess(time.monotonic(), deadline)
            time.sleep(0.02)
        feeder_pid = int(Path(pid_file).read_text())
        harness.kill()
        harness.wait()
        self.assertTrue(gone(feeder_pid), "forwarding feeder left running")
        self.assertTrue(gone(official), "official feeder left running")
        self.assertFalse(os.path.exists(self.preview))

    def test_log_number_not_inherited_does_not_touch_frame_stream(self) -> None:
        # 板上 Harness 若关掉多余描述符，环境变量里的号码在 feeder 里就是空的；这个号码可能正好
        # 是 feeder 给帧流挪的备用描述符（这里是 3）。提示不能写进送给 Harness 的帧流。
        for number in ("3", "4", "1", "0"):
            with self.subTest(number=number):
                process = self.start("exit", str(W), str(H), FAKE_PREVIEW="/nonexistent-dir/preview.rgb",
                                     **{feeder.STDERR_ENV: number})
                out, _ = process.communicate(timeout=20)
                self.assertEqual(out, expected_stream())
                self.assertEqual(process.returncode, 0)

    def test_notices_go_to_the_page_stderr(self) -> None:
        # Harness 的 stderr 指向 /dev/null；页面经环境变量交给它一个指向自己 stderr 的描述符，
        # 转发 feeder 的提示写到那里（板上就是 last_run.log）。只有提示，没有画面。
        with tempfile.TemporaryFile() as err:
            process = subprocess.Popen(
                [sys.executable, "-c", RUN, str(W), str(H)],
                stdin=subprocess.DEVNULL,
                stdout=subprocess.PIPE,
                stderr=subprocess.DEVNULL,
                pass_fds=(err.fileno(),),
                env={**self.env, "FAKE_MODE": "exit", "FAKE_PREVIEW": "/nonexistent-dir/preview.rgb",
                     feeder.STDERR_ENV: str(err.fileno())},
            )
            process.communicate(timeout=20)
            err.seek(0)
            text = err.read().decode()
        self.assertIn("[nomacook_feeder] 转发 8x6", text)
        self.assertIn("取景画面写不进去：FileNotFoundError", text)
        self.assertLess(len(text), 400)

    def test_sigterm_stops_both(self) -> None:
        process = self.start("forever", str(W), str(H))
        pid = self.child_pid()
        self.wait_preview()
        process.send_signal(signal.SIGTERM)
        process.stdout.read()  # 读空，不让写端堵住
        self.assertEqual(process.wait(timeout=10), 128 + signal.SIGTERM)
        self.assertTrue(gone(pid), "official feeder left running")
        self.assertFalse(os.path.exists(self.preview))

    @unittest.skipUnless(sys.platform.startswith("linux"), "父进程死亡信号只在 Linux 上有")
    def test_sigkill_of_feeder_takes_official_with_it(self) -> None:
        process = self.start("forever", str(W), str(H))
        pid = self.child_pid()
        self.wait_preview()
        process.kill()  # Harness 停 feeder 用的是 SIGKILL
        process.wait(timeout=10)
        self.assertTrue(gone(pid), "official feeder left running")

    @unittest.skipIf(os.path.exists(feeder.OFFICIAL), "板上有官方 feeder")
    def test_runs_as_script_like_harness_starts_it(self) -> None:
        # Harness 用 `python3 feeder.py 宽 高` 启动：同目录导入要能用；没有官方 feeder 时如实失败退出，不输出帧。
        process = subprocess.run(
            [sys.executable, str(CAM / "nomacook_page" / "feeder.py"), str(W), str(H)],
            stdin=subprocess.DEVNULL,
            capture_output=True,
            timeout=20,
        )
        self.assertEqual(process.stdout, b"")
        self.assertEqual(process.returncode, 1)
        self.assertNotIn(b"ImportError", process.stderr)


    def test_memory_is_compacted_before_official_feeder_starts(self) -> None:
        proc = fake_proc(Path(self.dir.name) / "proc", 200)
        (Path(self.dir.name) / "fake_feeder_camera.py").write_text(
            "import os\nassert open(os.environ['FAKE_PROC'] + '/sys/vm/compact_memory').read() == '1\\n'\n" + FAKE
        )
        process = subprocess.Popen(
            [sys.executable, "-c", RUN, str(W), str(H)],
            stdin=subprocess.DEVNULL,
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            env={**self.env, "FAKE_MODE": "exit", "FAKE_PROC": str(proc)},
        )
        out, err = process.communicate(timeout=20)
        self.assertEqual((out, process.returncode), (expected_stream(), 0))  # 日志不混进帧流
        self.assertEqual(err.decode().count("整理内存"), 1)


def buddy(blocks: int) -> str:
    """blocks 个 64 KiB 的空闲块；另一个区没有。小块再多也不算。"""
    return (
        f"Node 0, zone    DMA32   900    800    700    600 {blocks:6d}      0      0      0      0      0      0 \n"
        "Node 0, zone   Normal     5      0      0      0      0      0      0      0      0      0      0 \n"
    )


def fake_proc(root: Path, blocks: int) -> Path:
    (root / "sys/vm").mkdir(parents=True)
    (root / "buddyinfo").write_text(buddy(blocks))
    (root / "sys/vm/compact_memory").write_text("")
    (root / "sys/vm/drop_caches").write_text("")
    return root


class MakeRoomTest(unittest.TestCase):
    """启动官方 feeder 前整理内存，用假的 proc 目录。"""

    def setUp(self) -> None:
        self.dir = tempfile.TemporaryDirectory()
        self.addCleanup(self.dir.cleanup)
        self.proc = Path(self.dir.name)
        self.writes: list[tuple[str, str]] = []

    def run_with(self, before: int, *after: int) -> str:
        """after：每次整理之后的块数。返回那一行日志。"""
        fake_proc(self.proc, before)
        results = list(after)
        real = feeder._poke

        def poke(proc: str, name: str) -> None:
            real(proc, name)
            self.writes.append((name, (self.proc / "sys/vm" / name).read_text()))
            if name == "compact_memory" and results:
                (self.proc / "buddyinfo").write_text(buddy(results.pop(0)))

        with mock.patch.object(feeder, "_poke", poke):
            return self.make_room()

    def make_room(self) -> str:
        with mock.patch.object(feeder, "say") as say:
            feeder.make_room(str(self.proc))
        say.assert_called_once()
        return say.call_args.args[0]

    def test_enough_after_one_pass_keeps_the_cache(self) -> None:
        line = self.run_with(0, feeder.ENOUGH_BLOCKS)
        self.assertEqual(self.writes, [("compact_memory", "1\n")])
        self.assertRegex(line, r"0→128，没丢页面缓存，\d+ 毫秒$")

    def test_too_few_drops_clean_cache_once_and_compacts_again(self) -> None:
        line = self.run_with(0, 127, 90)  # 第二次还不够也不再重复
        self.assertEqual(self.writes, [("compact_memory", "1\n"), ("drop_caches", "1\n"), ("compact_memory", "1\n")])
        self.assertRegex(line, r"0→127→90，丢了页面缓存，\d+ 毫秒$")

    def test_larger_blocks_count_as_several_64k(self) -> None:
        fake_proc(self.proc, 0)
        (self.proc / "buddyinfo").write_text(
            "Node 0, zone DMA 9 9 9 9 1 1 0 0 0 0 1\nNode 0, zone Normal 9 9 9 9 2 0 0 0 0 0 0\n"
        )
        self.assertEqual(feeder.free_blocks(str(self.proc)), 1 + 2 + 64 + 2)

    def test_failures_never_raise_and_log_one_line(self) -> None:
        self.assertIn("FileNotFoundError", self.make_room())  # 整个 proc 都没有
        fake_proc(self.proc, 0)
        for name, text in (("空", ""), ("别的格式", "hello\n"), ("别的表头", "Page 0, type DMA 1 2 3 4 5 6\n"),
                           ("数字不对", "Node 0, zone DMA a b c d e\n"),
                           ("列太少", "Node 0, zone DMA 1 2 3 4\n"), ("乱码", None)):
            with self.subTest(name=name):
                target = self.proc / "buddyinfo"
                target.write_bytes(b"\xff\xfe") if text is None else target.write_text(text)
                self.assertRegex(self.make_room(), "没做完：.*Error")
        # 读得到但写不了（没权限）。
        (self.proc / "buddyinfo").write_text(buddy(3))
        with mock.patch.object(feeder, "_poke", side_effect=PermissionError):
            self.assertRegex(self.make_room(), r"64 KiB 以上空闲块 3，没丢页面缓存，\d+ 毫秒，没做完：PermissionError")

    def test_missing_knob_is_not_created(self) -> None:
        fake_proc(self.proc, 0)
        (self.proc / "sys/vm/compact_memory").unlink()
        self.assertIn("FileNotFoundError", self.make_room())
        self.assertFalse((self.proc / "sys/vm/compact_memory").exists())


class ForwardTest(unittest.TestCase):
    def setUp(self) -> None:
        self.dir = tempfile.TemporaryDirectory()
        self.addCleanup(self.dir.cleanup)
        self.path = os.path.join(self.dir.name, "preview.rgb")

    def test_every_third_frame_becomes_a_half_size_preview(self) -> None:
        written: list[preview.Frame] = []
        real = preview.write
        preview.write = lambda path, frame: (written.append(frame), real(path, frame))  # type: ignore[assignment]
        self.addCleanup(setattr, preview, "write", real)
        with tempfile.TemporaryFile() as out:
            ended = feeder.forward(io.BytesIO(expected_stream()), out.fileno(), W, H, self.path)
            out.seek(0)
            self.assertEqual(out.read(), expected_stream())
        self.assertTrue(ended)
        self.assertEqual([frame.seq for frame in written], [0, 3, 6])
        frame = preview.read(self.path)
        source = bytes((6 * 7 + i) % 256 for i in range(SIZE))
        self.assertEqual((frame.width, frame.height, frame.seq), (W // 2, H // 2, 6))
        self.assertEqual(frame.data, preview.shrink(source, W, H)[0])

    def test_preview_failure_keeps_forwarding(self) -> None:
        bad = os.path.join(self.dir.name, "missing", "preview.rgb")
        with tempfile.TemporaryFile() as out:
            self.assertTrue(feeder.forward(io.BytesIO(expected_stream()), out.fileno(), W, H, bad))
            out.seek(0)
            self.assertEqual(out.read(), expected_stream())

    def test_frame_size_like_official(self) -> None:
        self.assertEqual(feeder.frame_size([]), (512, 384))
        self.assertEqual(feeder.frame_size(["--fps", "15"]), (512, 384))
        self.assertEqual(feeder.frame_size(["320", "240", "--vflip"]), (320, 240))


class PreviewFileTest(unittest.TestCase):
    def setUp(self) -> None:
        self.dir = tempfile.TemporaryDirectory()
        self.addCleanup(self.dir.cleanup)
        self.path = os.path.join(self.dir.name, "preview.rgb")

    def test_shrink_takes_every_other_pixel(self) -> None:
        pixels = [(x, y, x * 10 + y) for y in range(3) for x in range(3)]
        data = bytes(value for pixel in pixels for value in pixel)
        small, w, h = preview.shrink(data, 3, 3)
        self.assertEqual((w, h), (2, 2))
        self.assertEqual(small, bytes([0, 0, 0, 2, 0, 20, 0, 2, 2, 2, 2, 22]))

    def test_shrink_keeps_whole_view_and_orientation(self) -> None:
        # 摆放页用四个角对准：缩小后四角还是原来的四角（不裁边、不镜像、不颠倒），比例仍和屏幕一样是 4:3。
        # 宽是 16 的倍数、比例相同时，MaixCDK 的 FIT_COVER 算出来的裁剪量是 0。
        for width, height in ((512, 384), (640, 480)):
            with self.subTest(width=width):
                data = bytearray(width * height * 3)
                marks = {(0, 0): 10, (1, 0): 20, (0, 1): 30, (1, 1): 40}  # (靠右, 靠下)：颜色
                for (right, bottom), value in marks.items():
                    for y in range(8):
                        for x in range(8):
                            at = ((height - 1 - y if bottom else y) * width + (width - 1 - x if right else x)) * 3
                            data[at : at + 3] = bytes([value, value + 1, value + 2])
                small, w, h = preview.shrink(bytes(data), width, height)
                self.assertEqual((w, h), (width // 2, height // 2))
                self.assertEqual(w * 480, h * 640)
                self.assertEqual(w % 16, 0)
                for (right, bottom), value in marks.items():
                    at = ((h - 1 if bottom else 0) * w + (w - 1 if right else 0)) * 3
                    self.assertEqual(small[at : at + 3], bytes([value, value + 1, value + 2]))

    def test_atomic_write_private_and_replaces(self) -> None:
        preview.write(self.path, preview.Frame(2, 1, 1, b"abcdef"))
        preview.write(self.path, preview.Frame(2, 1, 2, b"ghijkl"))
        self.assertEqual(stat.S_IMODE(os.stat(self.path).st_mode), 0o600)
        self.assertEqual(preview.read(self.path), preview.Frame(2, 1, 2, b"ghijkl"))
        self.assertEqual(os.listdir(self.dir.name), ["preview.rgb"])  # 没有留下临时文件

    def test_write_goes_through_rename(self) -> None:
        # 读的一方只会看到旧的一整帧或新的一整帧：新内容先进临时文件，改名一步替换。
        preview.write(self.path, preview.Frame(2, 1, 1, b"abcdef"))
        before = os.stat(self.path).st_ino
        replaced: list[tuple[str, str]] = []
        real = os.replace

        def spy(src: str, dst: str) -> None:
            self.assertEqual(preview.read(dst), preview.Frame(2, 1, 1, b"abcdef"))  # 改名前旧帧完整
            self.assertEqual(preview.read(src), preview.Frame(2, 1, 2, b"ghijkl"))  # 新帧已写完
            replaced.append((src, dst))
            real(src, dst)

        os.replace = spy  # type: ignore[assignment]
        try:
            preview.write(self.path, preview.Frame(2, 1, 2, b"ghijkl"))
        finally:
            os.replace = real  # type: ignore[assignment]
        self.assertEqual(len(replaced), 1)
        self.assertNotEqual(os.stat(self.path).st_ino, before)

    def test_does_not_follow_link_at_temporary_name(self) -> None:
        victim = os.path.join(self.dir.name, "victim")
        Path(victim).write_bytes(b"keep")
        os.chmod(victim, 0o644)
        os.symlink(victim, f"{self.path}.{os.getpid()}.tmp")
        preview.write(self.path, preview.Frame(2, 1, 1, b"abcdef"))
        self.assertEqual(Path(victim).read_bytes(), b"keep")  # 链接指向的文件不动
        self.assertEqual(stat.S_IMODE(os.stat(victim).st_mode), 0o644)
        self.assertFalse(os.path.islink(self.path))
        self.assertEqual(preview.read(self.path), preview.Frame(2, 1, 1, b"abcdef"))

    def test_existing_temporary_file_is_not_reused(self) -> None:
        # 同名临时文件已经在（别人放的、权限宽）：不沿用它的权限和属主，新建一个 600 的。
        temporary = f"{self.path}.{os.getpid()}.tmp"
        Path(temporary).write_bytes(b"planted")
        os.chmod(temporary, 0o644)
        before = os.stat(temporary).st_ino
        preview.write(self.path, preview.Frame(2, 1, 1, b"abcdef"))
        self.assertEqual(stat.S_IMODE(os.stat(self.path).st_mode), 0o600)
        self.assertNotEqual(os.stat(self.path).st_ino, before)

    def test_file_planted_after_unlink_is_refused(self) -> None:
        # 删掉临时文件和新建之间又被人放了一个：排他新建失败，不沿用它，也不改名成正式文件。
        temporary = f"{self.path}.{os.getpid()}.tmp"
        real = preview.remove
        planted: list[str] = []

        def remove_then_plant(path: str) -> None:
            real(path)
            if path == temporary and not planted:
                Path(path).write_bytes(b"planted")
                planted.append(path)

        preview.remove = remove_then_plant  # type: ignore[assignment]
        try:
            with self.assertRaises(FileExistsError):
                preview.write(self.path, preview.Frame(2, 1, 1, b"abcdef"))
        finally:
            preview.remove = real  # type: ignore[assignment]
        self.assertFalse(os.path.exists(self.path))

    def test_read_allocates_only_the_frame_size(self) -> None:
        preview.write(self.path, preview.Frame(256, 192, 1, bytes(256 * 192 * 3)))
        asked: list[int] = []
        real = os.fdopen

        def spy(fd, *args, **kwargs):  # noqa: ANN001, ANN002, ANN003, ANN202
            file = real(fd, *args, **kwargs)

            class Reading:
                def __enter__(self):  # noqa: ANN204
                    return self

                def __exit__(self, *exc) -> None:  # noqa: ANN002
                    file.close()

                def read(self, n: int = -1) -> bytes:
                    asked.append(n)
                    return file.read(n)

                def fileno(self) -> int:
                    return file.fileno()

            return Reading()

        preview.os.fdopen = spy  # type: ignore[assignment]
        try:
            frame = preview.read(self.path)
        finally:
            preview.os.fdopen = real  # type: ignore[assignment]
        self.assertEqual(frame.seq, 1)
        self.assertLessEqual(max(asked), 256 * 192 * 3 + preview.HEAD.size)  # 不按 3MB 上限分配

    def test_bad_files_read_as_nothing(self) -> None:
        self.assertIsNone(preview.read(self.path))
        Path(self.path).write_bytes(b"NCPV")
        self.assertIsNone(preview.read(self.path))
        Path(self.path).write_bytes(preview.HEAD.pack(b"NCPV", 2, 1, 1) + b"abc")  # 长度不符
        self.assertIsNone(preview.read(self.path))
        Path(self.path).write_bytes(preview.HEAD.pack(b"XXXX", 2, 1, 1) + b"abcdef")
        self.assertIsNone(preview.read(self.path))

    def test_reader_reports_new_frames_and_staleness(self) -> None:
        reader = preview.Reader(self.path)
        self.assertFalse(reader.poll(0.0))
        self.assertIsNone(reader.frame)
        preview.write(self.path, preview.Frame(2, 1, 1, b"abcdef"))
        self.assertTrue(reader.poll(1.0))
        self.assertEqual(reader.frame.seq, 1)
        self.assertFalse(reader.poll(1.5))  # 没变
        preview.write(self.path, preview.Frame(2, 1, 4, b"ghijkl"))
        self.assertTrue(reader.poll(1.6))
        self.assertEqual(reader.frame.seq, 4)
        self.assertFalse(reader.poll(1.6 + preview.STALE))
        self.assertTrue(reader.poll(1.7 + preview.STALE))  # 超过 1 秒没有新画面：当没有画面
        self.assertIsNone(reader.frame)
        self.assertFalse(reader.poll(5.0))
        preview.write(self.path, preview.Frame(2, 1, 7, b"mnopqr"))
        self.assertTrue(reader.poll(5.1))  # feeder 又写了：恢复


if __name__ == "__main__":
    unittest.main()
