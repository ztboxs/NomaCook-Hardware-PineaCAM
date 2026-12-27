"""摄像头进程、Harness 的 feeder 和取景画面文件：逐字节转发、参数透传、原子写、各种退出时的清理、页面读取。"""

from __future__ import annotations

import io
import json
import os
import signal
import socket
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

from nomacook_page import camera_host, feeder, preview  # noqa: E402

W, H = 8, 6
SIZE = W * H * 3
ARGS = [str(W), str(H)]

# 假的官方 feeder：记下参数和进程号，一直输出帧；FAKE_END 这个文件出现后再输出 3 帧和一段怪尾巴就退出。
FAKE = textwrap.dedent(
    """
    import json, os, struct, sys, time
    with open(os.environ["FAKE_ARGS"], "a") as f:
        f.write(json.dumps({"argv": sys.argv[1:], "pid": os.getpid()}) + "\\n")
    out = os.fdopen(1, "wb", buffering=0)
    size = int(sys.argv[1]) * int(sys.argv[2]) * 3
    pattern = bytes(range(256)) * (size // 256 + 2)
    n, left = 0, None
    while left != 0:
        data = pattern[n % 256 : n % 256 + size]
        out.write(struct.pack("<I", size) + data)
        n += 1
        if left is None and os.path.exists(os.environ["FAKE_END"]):
            left = 4
        left = left and left - 1
        time.sleep(0.003)
    out.write(struct.pack("<I", 10) + b"x" * 10)  # 长度不符的帧也原样转发
    out.write(b"\\x05\\x00")  # 半个头
    sys.exit(int(os.environ.get("FAKE_CODE", "0")))
    """
)
TAIL = struct.pack("<I", 10) + b"x" * 10 + b"\x05\x00"

HOST = (
    "import os, sys; sys.path.insert(0, os.environ['CAM']); from nomacook_page import camera_host; "
    "sys.exit(camera_host.main(sys.argv[1:], proc=os.environ['FAKE_PROC']))"
)
FEEDER = str(CAM / "nomacook_page" / "feeder.py")


def expected_stream(frames: int = 7) -> bytes:
    out = b""
    for n in range(frames):
        out += struct.pack("<I", SIZE) + bytes((n * 7 + i) % 256 for i in range(SIZE))
    return out + TAIL


def gone(pid: int, wait: float = 5.0) -> bool:
    deadline = time.monotonic() + wait
    while time.monotonic() < deadline:
        try:
            os.kill(pid, 0)
        except ProcessLookupError:
            return True
        time.sleep(0.05)
    return False


class CameraProcessTest(unittest.TestCase):
    """真实子进程：页面启动摄像头进程，Harness 启动 feeder.py 并从它的标准输出读帧。"""

    def setUp(self) -> None:
        # Unix socket 的路径有长度上限，不能放太深的临时目录。
        self.dir = tempfile.TemporaryDirectory()
        self.addCleanup(self.dir.cleanup)
        base = Path(self.dir.name)
        self.official = base / "fake_feeder_camera.py"
        self.official.write_text(FAKE)
        self.args = base / "args.jsonl"
        self.end = base / "end"
        self.preview = str(base / "nomacook_preview.rgb")
        self.room = str(base / "record")
        self.door = str(base / "camera.sock")
        self.env = {
            **os.environ,
            "CAM": str(CAM),
            "FAKE_ARGS": str(self.args),
            "FAKE_END": str(self.end),
            "FAKE_PROC": str(base / "proc"),  # 默认不存在：整理不了也照常打开
            feeder.DOOR_ENV: self.door,
        }

    def spawn(self, argv: list[str], **options) -> subprocess.Popen:  # noqa: ANN003
        options = {"stdin": subprocess.DEVNULL, "stdout": subprocess.PIPE, "env": self.env, **options}
        process = subprocess.Popen([sys.executable, *argv], **options)
        self.addCleanup(self._reap, process)
        return process

    @staticmethod
    def _reap(process: subprocess.Popen) -> None:
        if process.poll() is None:
            process.kill()
        process.wait()
        for pipe in (process.stdout, process.stderr):
            if pipe:
                pipe.close()

    def host(self, *argv: str, path: str | None = None, **options) -> subprocess.Popen:  # noqa: ANN003
        """argv 默认是小画面。返回时摄像头已经开着。"""
        opened = len(self.opened())
        process = self.spawn(["-c", HOST, self.door, path or self.preview, self.room, self.room + ".view", str(self.official), *(argv or ARGS)], **options)
        self.wait(lambda: len(self.opened()) > opened)
        return process

    def feeder(self, *argv: str, **options) -> subprocess.Popen:  # noqa: ANN003
        return self.spawn([FEEDER, *(argv or ARGS)], **options)

    def opened(self) -> list[dict]:
        try:
            return [json.loads(line) for line in self.args.read_text().splitlines()]
        except (OSError, ValueError):
            return []

    def wait(self, check, timeout: float = 10.0) -> None:  # noqa: ANN001
        deadline = time.monotonic() + timeout
        while not check():
            self.assertLess(time.monotonic(), deadline, "timed out")
            time.sleep(0.02)

    def frames(self, stream, count: int, size: int = SIZE) -> list[int]:  # noqa: ANN001
        """读 count 帧，内容逐字节核对，返回每帧的序号（对 256 取余）。"""
        numbers = []
        for _ in range(count):
            self.assertEqual(stream.read(4), struct.pack("<I", size))
            data = stream.read(size)
            numbers.append(data[0])
            self.assertEqual(data, (bytes(range(256)) * (size // 256 + 2))[data[0] : data[0] + size])
        return numbers

    def assert_in_order(self, numbers: list[int]) -> None:
        self.assertEqual(numbers, [(numbers[0] + i) % 256 for i in range(len(numbers))])

    def test_forwards_byte_for_byte_and_passes_arguments(self) -> None:
        argv = [str(W), str(H), "--fps", "15", "--hmirror"]
        host = self.host(*argv)
        self.wait(lambda: os.path.exists(self.preview))  # 没有人连着时取景画面照样有
        reader = self.feeder(*argv)
        self.assert_in_order(self.frames(reader.stdout, 20))  # 从一帧的开头开始，一帧不少、一个字节不差
        self.end.touch()
        rest = reader.stdout.read()
        self.assertTrue(rest.endswith(TAIL))
        self.assert_in_order(self.frames(io.BytesIO(rest[: -len(TAIL)]), (len(rest) - len(TAIL)) // (SIZE + 4)))
        self.assertEqual([item["argv"] for item in self.opened()], [argv])
        self.assertEqual(host.wait(10), 0)  # 官方 feeder 退出：跟着退出，删掉取景画面和 socket
        self.assertEqual(reader.wait(10), 1)
        self.assertEqual(sorted(os.listdir(self.dir.name)), ["args.jsonl", "end", "fake_feeder_camera.py"])

    def test_slow_harness_holds_the_camera_like_before(self) -> None:
        # Harness 一时不读：摄像头进程等着，不丢帧、不乱序，和官方 feeder 直接写给它时一样。
        argv = ["160", "120"]
        self.host(*argv)
        reader = self.feeder(*argv)
        size = 160 * 120 * 3
        first = self.frames(reader.stdout, 2, size)
        time.sleep(0.5)
        self.assert_in_order(first + self.frames(reader.stdout, 30, size))

    def test_camera_stays_open_across_harness_restarts(self) -> None:
        host = self.host()
        for how in ("kill", "close"):
            with self.subTest(how):
                reader = self.feeder()
                self.frames(reader.stdout, 5)
                if how == "kill":
                    reader.kill()  # Harness 停 feeder 用的是 SIGKILL
                    reader.stdout.read()  # 读得到结尾：摄像头进程马上关掉了它手里的管道
                else:
                    reader.stdout.close()  # Harness 自己没了：读端随它关掉
                reader.wait(10)
        self.assertIsNone(host.poll())
        self.assertEqual(len(self.opened()), 1)  # 摄像头只打开过一次
        self.frames(self.feeder().stdout, 5)

    def test_other_arguments_are_reported_and_feeder_waits_for_the_new_camera(self) -> None:
        host = self.host()
        wanted = ["16", "8", "--fps", "10"]
        reader = self.feeder(*wanted)
        self.assertEqual(host.wait(10), camera_host.WANT)
        self.assertEqual(json.loads(host.stdout.read()), wanted)
        self.assertTrue(gone(self.opened()[0]["pid"]))  # 旧的摄像头先关干净
        self.assertIsNone(reader.poll())
        self.host(*wanted)
        self.frames(reader.stdout, 5, 16 * 8 * 3)

    def test_official_failure_is_passed_on(self) -> None:
        self.env["FAKE_CODE"] = "3"
        host = self.host()
        self.end.touch()
        self.assertEqual(host.wait(10), 1)

    def test_page_gone_closes_the_camera(self) -> None:
        # 页面被强杀：Linux 上内核发 SIGTERM，这里靠它自己发现父进程变了。
        holder = textwrap.dedent(
            f"""
            import subprocess, sys, time
            subprocess.Popen([sys.executable, "-c", {HOST!r}, *sys.argv[1:]], stdin=subprocess.DEVNULL)
            time.sleep(60)
            """
        )
        page = self.spawn(["-c", holder, self.door, self.preview, self.room, self.room + ".view", str(self.official), *ARGS])
        self.wait(lambda: os.path.exists(self.preview))
        reader = self.feeder()
        self.frames(reader.stdout, 3)
        page.kill()
        reader.stdout.read()
        self.assertEqual(reader.wait(10), 1)
        self.assertTrue(gone(self.opened()[0]["pid"]), "official feeder left running")
        self.wait(lambda: not os.path.exists(self.door) and not os.path.exists(self.preview))

    def test_sigterm_closes_the_camera(self) -> None:
        host = self.host()
        self.wait(lambda: os.path.exists(self.preview))
        host.send_signal(signal.SIGTERM)
        self.assertEqual(host.wait(10), 128 + signal.SIGTERM)
        self.assertTrue(gone(self.opened()[0]["pid"]), "official feeder left running")
        self.assertFalse(os.path.exists(self.preview))
        self.assertFalse(os.path.exists(self.door))

    @unittest.skipUnless(sys.platform.startswith("linux"), "父进程死亡信号只在 Linux 上有")
    def test_sigkill_takes_official_with_it(self) -> None:
        host = self.host()
        host.kill()
        host.wait(10)
        self.assertTrue(gone(self.opened()[0]["pid"]), "official feeder left running")

    def test_only_the_owner_can_connect_and_garbage_is_ignored(self) -> None:
        self.host()
        self.wait(lambda: os.path.exists(self.door))
        self.assertEqual(stat.S_IMODE(os.stat(self.door).st_mode), 0o600)
        with socket.socket(socket.AF_UNIX) as stranger:
            stranger.connect(self.door)
            stranger.sendall(b"hello")
            self.assertEqual(stranger.recv(1), b"")  # 被断开
        self.frames(self.feeder().stdout, 3)

    def test_feeder_without_camera_gives_up_without_output(self) -> None:
        with tempfile.TemporaryFile() as err:
            code = (
                "import os, sys; sys.path.insert(0, os.environ['CAM']); from nomacook_page import feeder; "
                "sys.exit(feeder.main(sys.argv[1:], wait=0.2))"
            )
            # 描述符没传下来、号码又正好和挪开的帧流相同时，提示也不能写进帧流。
            for number in ("3", "4", "1", "0", str(err.fileno())):
                with self.subTest(number=number):
                    passed = (err.fileno(),) if number == str(err.fileno()) else ()
                    process = self.spawn(["-c", code, *ARGS], env={**self.env, feeder.STDERR_ENV: number},
                                         stderr=subprocess.DEVNULL, pass_fds=passed)
                    self.assertEqual(process.stdout.read(), b"")
                    self.assertEqual(process.wait(10), 1)
            err.seek(0)
            self.assertEqual(err.read().decode().count("[nomacook_feeder] 连不上摄像头进程"), 1)

    def test_memory_is_compacted_before_official_feeder_starts(self) -> None:
        proc = fake_proc(Path(self.dir.name) / "proc", 200)
        self.official.write_text(
            "import os\nassert open(os.environ['FAKE_PROC'] + '/sys/vm/compact_memory').read() == '1\\n'\n" + FAKE
        )
        self.assertTrue(proc.exists())
        host = self.host(path="/nonexistent-dir/preview.rgb", stderr=subprocess.PIPE)
        self.end.touch()
        out, err = host.communicate(timeout=20)
        self.assertEqual((out, host.returncode), (b"", 0))
        text = err.decode()
        self.assertEqual(text.count("整理内存"), 1)
        self.assertIn("[nomacook_camera] 打开摄像头 8x6", text)
        self.assertEqual(text.count("取景画面写不进去：FileNotFoundError"), 1)
        self.assertLess(len(text), 400)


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
        real = camera_host._poke

        def poke(proc: str, name: str) -> None:
            real(proc, name)
            self.writes.append((name, (self.proc / "sys/vm" / name).read_text()))
            if name == "compact_memory" and results:
                (self.proc / "buddyinfo").write_text(buddy(results.pop(0)))

        with mock.patch.object(camera_host, "_poke", poke):
            return self.make_room()

    def make_room(self) -> str:
        with mock.patch.object(camera_host, "say") as say:
            camera_host.make_room(str(self.proc))
        say.assert_called_once()
        return say.call_args.args[0]

    def test_enough_after_one_pass_keeps_the_cache(self) -> None:
        line = self.run_with(0, camera_host.ENOUGH_BLOCKS)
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
        self.assertEqual(camera_host.free_blocks(str(self.proc)), 1 + 2 + 64 + 2)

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
        with mock.patch.object(camera_host, "_poke", side_effect=PermissionError):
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
        self.room = os.path.join(self.dir.name, "record")

    def forward(self, path: str) -> bytes:
        """连着一个 Harness 转发一遍，返回它收到的全部内容。"""
        ours, theirs = socket.socketpair()
        listener = socket.socket()  # 没有监听：没有别人来
        read, write = os.pipe()
        for item in (ours, theirs, listener):
            self.addCleanup(item.close)
        host = camera_host.Host(listener, [], os.getppid())
        host.client = camera_host.Client(ours, write)
        camera_host.forward(io.BytesIO(expected_stream()), host, W, H, path, self.room)
        host.drop()
        with os.fdopen(read, "rb") as file:
            return file.read()

    def test_every_third_frame_becomes_a_half_size_preview(self) -> None:
        written: list[preview.Frame] = []
        real = preview.write
        preview.write = lambda path, frame: (written.append(frame), real(path, frame))  # type: ignore[assignment]
        self.addCleanup(setattr, preview, "write", real)
        self.assertEqual(self.forward(self.path), expected_stream())
        self.assertEqual([frame.seq for frame in written], [0, 3, 6])
        frame = preview.read(self.path)
        source = bytes((6 * 7 + i) % 256 for i in range(SIZE))
        self.assertEqual((frame.width, frame.height, frame.seq), (W // 2, H // 2, 6))
        self.assertEqual(frame.data, preview.shrink(source, W, H)[0])

    def test_preview_failure_keeps_forwarding(self) -> None:
        bad = os.path.join(self.dir.name, "missing", "preview.rgb")
        self.assertEqual(self.forward(bad), expected_stream())

    def test_frame_size_like_official(self) -> None:
        self.assertEqual(camera_host.frame_size([]), (512, 384))
        self.assertEqual(camera_host.frame_size(["--fps", "15"]), (512, 384))
        self.assertEqual(camera_host.frame_size(["320", "240", "--vflip"]), (320, 240))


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
