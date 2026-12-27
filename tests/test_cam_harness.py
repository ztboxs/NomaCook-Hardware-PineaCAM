"""启动前检查、busy 标记、Harness 子进程的启停，以及主循环的开始和退出。"""

from __future__ import annotations

import json
import os
import queue
import stat
import shutil
import sys
import tempfile
import textwrap
import time
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT / "cam_app"))

from nomacook_page.canvas import RecordingCanvas  # noqa: E402
from nomacook_page.home import Home  # noqa: E402
from nomacook_page.harness import (  # noqa: E402
    Busy,
    Harness,
    Notice,
    Paths,
    descendants,
    harness_pids,
    preflight,
)
from nomacook_page.runner import App  # noqa: E402

FAKE_HARNESS = textwrap.dedent(
    f"""\
    #!{sys.executable}
    import json, os, signal, sys, time
    mode = open("mode").read().strip()
    args = sys.argv[1:]
    log = args[args.index("--log-file") + 1]
    with open("started.json", "w") as f:
        json.dump({{"argv": args, "cwd": os.getcwd(), "trace": os.environ.get("PAXUEJI_TRACE")}}, f)
    err = os.environ.get("NOMACOOK_FEEDER_STDERR", "")
    if err.isdigit():
        try:
            os.write(int(err), b"stderr-for-feeder\\n")  # 像转发 feeder 那样往这个描述符写
        except OSError:
            pass
    with open("starts.log", "a") as f:
        f.write("start\\n")
    def line(text):
        with open(log, "a", encoding="utf-8") as f:
            f.write(text + "\\n")
    if mode in ("stubborn", "stubborn_helper"):
        signal.signal(signal.SIGTERM, signal.SIG_IGN)
    if mode == "skipped":
        line("12:00:00 WARNING o5.custom: 跳过 tools.custom.http[5]: timeoutSeconds 或 maxResultChars 超出范围")
    line("12:00:00 INFO o5.session: 连接 wss://example.invalid（mode=omni）")
    if mode == "crash_early":
        sys.exit(1)  # 摄像头就绪之前就退出
    while mode == "quiet":
        time.sleep(0.05)  # 一直没等到摄像头
    line("12:00:01 INFO o5.camera: feeder_camera 子进程已启动：640x480")
    line("12:00:01 INFO o5.session: state -> Ready (会话就绪)")
    if mode == "crash":
        sys.exit(1)
    if mode == "orphan":
        # 先起一个辅助进程（像 feeder_camera.py），自己马上退出。
        import subprocess
        helper = subprocess.Popen([sys.executable, "-c", "import time; time.sleep(60)"])
        with open("helper.pid", "w") as f:
            f.write(str(helper.pid))
        time.sleep(0.5)  # 给测试一点时间把辅助进程写进模拟的 /proc
        sys.exit(1)
    if mode == "stubborn_helper":
        # 不理 SIGTERM，还带一个同样不理 SIGTERM 的辅助进程。
        import subprocess
        helper = subprocess.Popen(
            [sys.executable, "-c", "import signal, time; signal.signal(15, signal.SIG_IGN); time.sleep(60)"]
        )
        with open("helper.pid", "w") as f:
            f.write(str(helper.pid))
    while True:
        time.sleep(0.05)
    """
)


CONFIG = {
    "device": {"cameraFeederPath": "/maixapp/apps/nomacook/nomacook_page/feeder.py"},
    "video": {"width": 8, "height": 6},
}

# 假的官方 feeder：8×6 的小画面，一直输出；camera_mode 是 silent 时一直没有画面，crash 时马上退出。
FAKE_CAMERA = textwrap.dedent(
    """\
    import os, struct, sys, time
    here = os.path.dirname(os.path.abspath(__file__))
    with open(os.path.join(here, "cameras.log"), "a") as f:
        f.write(" ".join(sys.argv[1:]) + "\\n")
    mode = open(os.path.join(here, "camera_mode")).read().strip()
    if mode == "crash":
        sys.exit(1)
    width, height = int(sys.argv[1]), int(sys.argv[2])
    while True:
        if mode != "silent":
            os.write(1, struct.pack("<I", width * height * 3) + bytes(width * height * 3))
        time.sleep(0.01)
    """
)


def write_proc(
    proc: Path,
    pid: int,
    comm: str,
    ppid: int,
    start: int,
    argv0: str = "",
    group: int = 0,
    session: int = 0,
    cmdline: list[str] | None = None,
) -> None:
    """模拟 /proc/<pid>：stat 里进程名之后依次是状态、父进程、进程组、会话，第 20 个是启动时间。"""
    folder = proc / str(pid)
    folder.mkdir(parents=True, exist_ok=True)
    (folder / "comm").write_text(comm + "\n")
    args = cmdline or [argv0 or comm, "--headless"]
    (folder / "cmdline").write_bytes("\0".join(args).encode() + b"\0")
    fields = ["S", str(ppid), str(group), str(session)] + ["0"] * 15 + [str(start)] + ["0"] * 5
    (folder / "stat").write_text(f"{pid} ({comm}) " + " ".join(fields))


class Fixture(unittest.TestCase):
    def setUp(self) -> None:
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        base = Path(temp.name)
        self.base = base
        app_dir = base / "map_omni_cam2"
        app_dir.mkdir()
        binary = app_dir / "o5-harness-rs"
        binary.write_text(FAKE_HARNESS)
        binary.chmod(0o755)
        (app_dir / "mode").write_text("normal")
        (base / "binding.json").write_text("{}")
        (app_dir / "feeder_camera.py").write_text(FAKE_CAMERA)
        (app_dir / "camera_mode").write_text("normal")
        (base / "config.json").write_text(json.dumps(CONFIG))
        (base / "modelbest" / "run").mkdir(parents=True)
        (base / "proc").mkdir()
        self.paths = Paths(
            app_dir=str(app_dir),
            config=str(base / "config.json"),
            log=str(base / "o5.log"),
            busy=str(base / "modelbest" / "run" / "busy"),
            binding=str(base / "binding.json"),
            owner=str(base / "owner.json"),
            lock=str(base / "nomacook.lock"),
            proc=str(base / "proc"),
            preview=str(base / "preview.rgb"),
            camera_door=str(base / "camera.sock"),
            settings=str(base / "settings.json"),
            record_switch=str(base / "record.on"),
            record_room=str(base / "record"),
            record_status=str(base / "record.json"),
            recordings=str(base / "recordings"),
            view_room=str(base / "view"),
        )
        # 本测试进程就是“页面”：写进模拟的 /proc，运行记录里才有可核实的启动时间。
        write_proc(base / "proc", os.getpid(), "python3", os.getppid(), 4242,
                   group=os.getpgid(0), session=os.getsid(0))
        boot = base / "proc" / "sys" / "kernel" / "random"
        boot.mkdir(parents=True)
        (boot / "boot_id").write_text("boot-a\n")

    def live(self) -> int:
        """一个真实在运行的进程号（模拟别人的程序），测试结束时收掉。"""
        import subprocess

        sleeper = subprocess.Popen([sys.executable, "-c", "import time; time.sleep(60)"])
        self.addCleanup(lambda: (sleeper.kill(), sleeper.wait()))
        return sleeper.pid

    def cameras(self) -> list[str]:
        """每次打开摄像头用的参数。"""
        path = Path(self.paths.app_dir) / "cameras.log"
        return path.read_text().splitlines() if path.exists() else []

    def mode(self, value: str) -> None:
        (Path(self.paths.app_dir) / "mode").write_text(value)


class PreflightTest(Fixture):
    def test_ready(self) -> None:
        preflight(self.paths)

    def test_running_harness_blocks_without_killing(self) -> None:
        other = self.live()
        write_proc(self.base / "proc", other, "o5-harness-rs", 1, 100)
        with self.assertRaises(Notice) as caught:
            preflight(self.paths)
        self.assertEqual(caught.exception.title, "请先退出 O5 Harness")
        os.kill(other, 0)  # 还活着

    def test_running_harness_found_by_path(self) -> None:
        harness, other = self.live(), self.live()
        write_proc(self.base / "proc", harness, "o5-harness", 1, 1, "/maixapp/x/o5-harness-rs")
        write_proc(self.base / "proc", other, "python3", 1, 1)
        self.assertEqual(harness_pids(str(self.base / "proc")), [harness])

    def test_exited_harness_is_not_running(self) -> None:
        # 进程号没人用了（或是僵尸）：不算有别的 Harness 在运行。
        write_proc(self.base / "proc", 999_201, "o5-harness-rs", 1, 100)
        self.assertEqual(harness_pids(str(self.base / "proc")), [])

    def test_missing_binding(self) -> None:
        (self.base / "binding.json").unlink()
        with self.assertRaises(Notice) as caught:
            preflight(self.paths)
        self.assertEqual(caught.exception.title, "请先在 O5 Harness 里扫码绑定")

    def test_binding_is_not_read(self) -> None:
        binding = self.base / "binding.json"
        binding.chmod(0)
        self.addCleanup(binding.chmod, 0o600)
        preflight(self.paths)

    def test_config_without_our_feeder_is_refused(self) -> None:
        # 不是我们的 feeder：Harness 会自己再开一次摄像头，和摄像头进程抢。
        for text in ("x", "{}", '{"device": []}', '{"device": {"cameraFeederPath": "/maixapp/x/feeder_camera.py"}}'):
            with self.subTest(text=text), self.assertRaises(Notice) as caught:
                (self.base / "config.json").write_text(text)
                preflight(self.paths)
            self.assertEqual(caught.exception.title, "NomaCook 语音配置是旧的")

    def test_missing_config_or_binary(self) -> None:
        (self.base / "config.json").unlink()
        with self.assertRaises(Notice):
            preflight(self.paths)
        (self.base / "config.json").write_text(json.dumps(CONFIG))
        (Path(self.paths.app_dir) / "o5-harness-rs").chmod(0o644)
        with self.assertRaises(Notice):
            preflight(self.paths)


class BusyTest(Fixture):
    def test_claim_and_release_own_pid(self) -> None:
        busy = Busy(self.paths.busy, pid=4321)
        busy.claim()
        self.assertEqual(Path(self.paths.busy).read_text(), "4321")
        busy.release()
        self.assertFalse(Path(self.paths.busy).exists())

    def test_existing_busy_is_kept(self) -> None:
        Path(self.paths.busy).write_text("99")
        busy = Busy(self.paths.busy, pid=4321)
        with self.assertRaises(Notice):
            busy.claim()
        busy.release()
        self.assertEqual(Path(self.paths.busy).read_text(), "99")

    def test_replaced_busy_is_not_deleted(self) -> None:
        busy = Busy(self.paths.busy, pid=4321)
        busy.claim()
        Path(self.paths.busy).write_text("77")
        busy.release()
        self.assertEqual(Path(self.paths.busy).read_text(), "77")

    def test_creates_run_directory(self) -> None:
        (self.base / "modelbest" / "run").rmdir()
        busy = Busy(self.paths.busy, pid=1)
        busy.claim()
        self.assertTrue(Path(self.paths.busy).exists())

    def test_no_modelbest_directory(self) -> None:
        busy = Busy(str(self.base / "none" / "run" / "busy"), pid=1)
        busy.claim()
        self.assertFalse(busy.claimed)


class HarnessTest(Fixture):
    def started(self) -> dict:
        path = Path(self.paths.app_dir) / "started.json"
        end = time.monotonic() + 5
        while not path.exists() and time.monotonic() < end:
            time.sleep(0.02)
        time.sleep(0.05)
        return json.loads(path.read_text())

    def test_command_cwd_and_log_reset(self) -> None:
        Path(self.paths.log).write_text("上一次的字幕\n")
        harness = Harness(self.paths)
        harness.start()
        self.addCleanup(harness.stop)
        info = self.started()
        self.assertEqual(
            info["argv"], ["--headless", "--config", self.paths.config, "--log-file", self.paths.log]
        )
        self.assertEqual(os.path.realpath(info["cwd"]), os.path.realpath(self.paths.app_dir))
        self.assertNotIn("上一次的字幕", Path(self.paths.log).read_text())
        # 打开 trace 调试开关：支持的 Harness 会写语音块，屏幕据此判断在说；预装版不认，不影响。
        self.assertEqual(info["trace"], "1")

    def test_feeder_notices_reach_page_stderr(self) -> None:
        # Harness 自己的 stderr 丢弃；转发 feeder 的提示经单独的描述符写到页面的 stderr（last_run.log）。
        with tempfile.TemporaryFile() as err:
            saved = os.dup(2)
            os.dup2(err.fileno(), 2)
            try:
                harness = Harness(self.paths)  # 默认经 launch.py 启动，和板上一样
                harness.start()
                self.addCleanup(harness.stop)
                self.started()
                deadline = time.monotonic() + 5
                while True:
                    err.seek(0)
                    if b"stderr-for-feeder" in err.read() or time.monotonic() > deadline:
                        break
                    time.sleep(0.02)
            finally:
                os.dup2(saved, 2)
                os.close(saved)
            err.seek(0)
            self.assertIn(b"stderr-for-feeder", err.read())

    def test_stop_with_sigterm(self) -> None:
        harness = Harness(self.paths)
        harness.start()
        process = harness.process
        self.started()
        began = time.monotonic()
        harness.stop()
        self.assertLess(time.monotonic() - began, 2)
        self.assertIsNotNone(process.poll())
        self.assertIsNone(harness.process)

    def test_sigkill_after_wait(self) -> None:
        self.mode("stubborn")
        harness = Harness(self.paths, term_wait=0.5)
        harness.start()
        process = harness.process
        self.started()
        began = time.monotonic()
        harness.stop()
        self.assertGreaterEqual(time.monotonic() - began, 0.5)
        self.assertEqual(process.returncode, -9)

    def test_unexpected_exit_reported_but_requested_stop_is_not(self) -> None:
        self.mode("crash")
        harness = Harness(self.paths)
        harness.start()
        self.addCleanup(harness.stop)
        end = time.monotonic() + 5
        while harness.exited() is None and time.monotonic() < end:
            time.sleep(0.02)
        self.assertEqual(harness.exited(), 1)
        self.mode("normal")
        harness.start()
        self.started()
        harness.stop()
        self.assertIsNone(harness.exited())

    def map_real(self, pid: int, comm: str, ppid: int, start: int) -> None:
        """把真实进程的进程组和会话写进模拟的 /proc（电脑上没有 /proc）。"""
        write_proc(self.base / "proc", pid, comm, ppid, start, group=os.getpgid(pid), session=os.getsid(pid))

    def mapped_popen(self, start: int = 1000):  # noqa: ANN201
        import subprocess

        def popen(*args, **kwargs):  # noqa: ANN002, ANN003
            process = subprocess.Popen(*args, **kwargs)
            self.map_real(process.pid, "o5-harness-rs", os.getpid(), start)
            return process

        return popen

    def wait_exit(self, harness: Harness) -> int:
        end = time.monotonic() + 5
        while (code := harness.exited()) is None and time.monotonic() < end:
            time.sleep(0.02)
        self.assertIsNotNone(code)
        return code

    def test_helper_left_by_crashed_harness_is_cleaned(self) -> None:
        """Harness 先退出、辅助进程还活着（已经被系统收养）：发现退出时就清掉它。"""
        self.mode("orphan")
        harness = Harness(self.paths, popen=self.mapped_popen())
        harness.start()
        self.addCleanup(harness.stop)
        pid_file = Path(self.paths.app_dir) / "helper.pid"
        end = time.monotonic() + 5
        while not pid_file.exists() and time.monotonic() < end:
            time.sleep(0.02)
        time.sleep(0.05)
        helper = int(pid_file.read_text())
        self.addCleanup(lambda: _kill_quietly(helper))
        self.map_real(helper, "python3", 1, 1001)
        self.assertEqual(self.wait_exit(harness), 1)
        # 发现退出时就已清完（之后才会显示重启按钮），不等到点重启或退出。
        self.assertTrue(_gone(helper, timeout=0.5), "发现退出后辅助进程还在")
        harness.stop()

    def test_reused_root_pid_children_are_not_killed(self) -> None:
        """Harness 已退出、进程号被别的程序复用：不能按进程号去杀新程序的子进程。"""
        self.mode("crash")
        harness = Harness(self.paths, popen=self.mapped_popen())
        harness.start()
        self.addCleanup(harness.stop)
        root = harness.process.pid
        end = time.monotonic() + 5
        while harness.process.poll() is None and time.monotonic() < end:
            time.sleep(0.02)
        proc = self.base / "proc"
        write_proc(proc, root, "other-app", 1, 5000, group=root, session=root)
        write_proc(proc, 999_001, "other-child", root, 5001, group=root, session=root)
        real_kill, killed = os.kill, []

        def kill(pid: int, sig: int) -> None:
            killed.append(pid)
            if pid < 999_000:
                real_kill(pid, sig)

        from unittest import mock

        with mock.patch("os.kill", kill):
            harness.exited()
            harness.stop()
        self.assertNotIn(999_001, killed)
        self.assertNotIn(root, killed)

    def test_descendants_by_identity(self) -> None:
        proc = self.base / "proc"
        write_proc(proc, 100, "o5-harness-rs", 1, 50)
        write_proc(proc, 101, "python3", 100, 51)
        write_proc(proc, 102, "aplay", 101, 52)
        write_proc(proc, 103, "other", 1, 53)
        self.assertEqual(sorted(descendants(str(proc), 100)), [(101, "51"), (102, "52")])

    def test_command_never_touches_home_config(self) -> None:
        self.assertNotIn("/root/o5_config.json", Harness(Paths()).command())
        self.assertIn("/root/nomacook_o5_config.json", Harness(Paths()).command())


def _gone(pid: int, timeout: float = 3.0) -> bool:
    end = time.monotonic() + timeout
    while time.monotonic() < end:
        try:
            os.kill(pid, 0)
        except ProcessLookupError:
            return True
        except PermissionError:
            return False
        time.sleep(0.05)
    return False


def _kill_quietly(pid: int) -> None:
    try:
        os.kill(pid, 9)
    except OSError:
        pass


class FakeDevice:
    def __init__(self, taps: list[tuple[int, int]] | None = None, frames: int = 1000, until=None) -> None:  # noqa: ANN001
        # frames 只是上限；需要按条件结束时给 until，免得机器忙时帧数先用完。
        self.until = until
        self.is_open = False
        self.opened = 0
        self.taps = list(taps or [])
        self.frames = frames
        self.shown = 0
        self.turns = 0  # 上屏以后主循环转了几圈（内容不变时不再上屏，不能用 shown 数）
        self.down = False
        self.canvases: list[RecordingCanvas] = []
        self.made = 0  # 新建过几张画布
        self.single = False  # 单层显示：画面并在界面图里
        self.events: list[str] = []
        # 显示相关的完整顺序：open、frame（普通一帧）、black（纯黑一帧）、close。
        self.trace: list[str] = []
        # 推到底层（取景画面层）的内容：画面序号，或没有画面时的底色。
        self.bases: list[object] = []

    def open(self) -> None:
        self.is_open = True
        self.opened += 1
        self.events.append("open")
        self.trace.append("open")

    def close(self) -> None:
        if self.is_open:
            self.events.append("close")
            self.trace.append("close")
        self.is_open = False

    def need_exit(self) -> bool:
        self.frames -= 1
        self.turns += bool(self.shown)
        return self.frames < 0 or bool(self.until and self.until())

    def read_touch(self) -> tuple[int, int, bool]:
        # 每次按下后松开一次，才算新的一次点按。
        if self.down:
            self.down = False
            return 0, 0, False
        if self.taps and self.shown:
            self.down = True
            x, y = self.taps.pop(0)
            return x, y, True
        return 0, 0, False

    def canvas(self) -> RecordingCanvas:
        canvas = RecordingCanvas()
        self.made += 1
        self.canvases.append(canvas)
        return canvas

    def show_base(self, frame, color=(52, 54, 77), panes=()) -> None:  # noqa: ANN001
        self.panes = panes
        self.bases.append(frame.seq if frame is not None else color)

    def show(self, canvas: RecordingCanvas) -> None:
        self.shown += 1
        if not any(canvas is seen for seen in self.canvases):
            self.canvases.append(canvas)
        black = canvas.fills == [(0, 0, 0)] and not canvas.texts
        self.trace.append("black" if black else "frame")


class FakeLink:
    def __init__(self, status: dict | None) -> None:
        self.status = status
        self.results: queue.Queue = queue.Queue()
        self.touched: list[tuple[str, str]] = []
        self.started = self.stopped = False
        self.preview = 0
        self._numbers = {"refresh_started": 1, "refresh_ok": 0}
        self._sent: tuple[dict | None, dict | None] = None, None

    def start(self) -> None:
        self.started = True

    def stop(self) -> None:
        self.stopped = True

    def refresh(self) -> None:
        pass

    def snapshot(self) -> tuple[dict | None, float, float | None]:
        """像 Bridge 一样带上拉取编号：第一次看到的是打开之前拉的，之后每次都拉成功（断网时不变）。"""
        if self.status is None:
            return None, time.monotonic(), None
        first = self._sent[0] is None
        if self._sent[0] is not self.status or self._numbers["refresh_ok"] == 0:
            if not first and self.status.get("backend_reachable"):
                self._numbers = {"refresh_started": 2, "refresh_ok": 2}
            self._sent = self.status, {**self._numbers, **self.status}
        return self._sent[1], time.monotonic(), None

    def touch(self, button: str, view_ref: str, op: int) -> None:
        self.touched.append((button, view_ref))
        self.results.put((op, {"ok": True, "accepted": True, "message": "已暂停做菜。"}))


SESSION = {
    "ok": True,
    "version": "0.5.0",
    "backend_reachable": True,
    "refresh_age_seconds": 0.1,
    "active": True,
    "session": {
        "state": "in_progress",
        "step": {"index": 1, "count": 3, "title": "准备食材", "instructions": [], "awaiting_confirmation": True},
        "timer": None,
        "buttons": ["pause", "confirm"],
        "view_ref": "view-9",
    },
    "ended": None,
}


class RunnerTest(Fixture):
    def app(self, device: FakeDevice, status: dict | None = SESSION) -> tuple[App, FakeLink]:
        link = FakeLink(status)
        app = App(device, self.paths, harness=Harness(self.paths), link=link, home=Home(enabled=False), sleep=lambda _s: time.sleep(0.005))
        return app, link

    def test_trace_lines_do_not_redraw(self) -> None:
        # 语音块每秒几十行：不为它马上重画，在说还是在听照样记着（字幕保留多久要用）。
        app, _ = self.app(FakeDevice())
        app.clock = lambda: 100.0
        app.dirty = False
        dl = "12:00:07 INFO trace: [trace] 1 dl bytes=48000 rate=24000"  # 1 秒语音
        app._apply([dl, "12:00:07 INFO trace: [trace] 1 mic_unit rms=812", dl])
        self.assertTrue(app.controller.voice.speaking(100.5))
        app._apply(["12:00:08 INFO trace: [trace] 1 flush"])
        self.assertFalse(app.controller.voice.speaking(100.0))
        self.assertFalse(app.dirty)
        app._apply(["12:00:09 INFO o5.main: [口播回合] 好的。"])
        self.assertTrue(app.dirty)

    def test_harness_starts_before_screen_and_everything_is_released(self) -> None:
        device = FakeDevice(frames=40)
        app, link = self.app(device)
        app.run()
        info = json.loads((Path(self.paths.app_dir) / "started.json").read_text())
        self.assertIn("--headless", info["argv"])
        self.assertEqual(device.events, ["open", "close"])
        self.assertTrue(link.started and link.stopped)
        self.assertIsNone(app.harness.process)
        self.assertFalse(Path(self.paths.busy).exists())
        self.assertEqual(app.controller.voice.link, "ready")
        self.assertGreater(device.shown, 0)

    def test_notice_without_starting_harness(self) -> None:
        (self.base / "binding.json").unlink()
        device = FakeDevice(frames=20)
        app, link = self.app(device)
        app.run()
        self.assertFalse((Path(self.paths.app_dir) / "started.json").exists())
        self.assertFalse(link.started)
        # 最后一张是退出时的纯黑帧，提示页在它前一张。
        self.assertEqual(device.trace[-2:], ["black", "close"])
        self.assertIn("请先在 O5 Harness 里扫码绑定", device.canvases[-2].all_text())
        self.assertFalse(Path(self.paths.busy).exists())

    def test_busy_from_other_app_is_reported_and_kept(self) -> None:
        import contextlib
        import io

        Path(self.paths.busy).write_text("99")
        device = FakeDevice(frames=10)
        app, _ = self.app(device)
        err = io.StringIO()
        with contextlib.redirect_stderr(err):
            app.run()
        # 别人占着设备：不开屏（屏幕可能在它手里），只写 stderr。
        self.assertEqual(device.opened, 0)
        self.assertIn("摄像头或麦克风被占用", err.getvalue())
        self.assertEqual(Path(self.paths.busy).read_text(), "99")
        self.assertFalse((Path(self.paths.app_dir) / "started.json").exists())

    def test_touch_goes_to_bridge_with_shown_view(self) -> None:
        device = FakeDevice(taps=[(270, 420)], frames=60)
        app, link = self.app(device)
        app.run()
        self.assertEqual(link.touched, [("pause", "view-9")])
        self.assertTrue(any("已暂停做菜。" in c.all_text() for c in device.canvases))

    def test_exit_button_stops_everything(self) -> None:
        idle = {**SESSION, "active": False, "session": None}
        device = FakeDevice(taps=[(580, 40)], frames=10_000)
        app, link = self.app(device, idle)
        began = time.monotonic()
        app.run()
        self.assertLess(time.monotonic() - began, 5)
        self.assertGreater(device.frames, 0)
        self.assertTrue(app.controller.stop)
        self.assertIsNone(app.harness.process)
        self.assertFalse(Path(self.paths.busy).exists())

    def test_unexpected_exit_restarts_automatically_once(self) -> None:
        # 语音自己退出（板上：断网恢复后音频确认超时）：不用点按，自动重启一次，接着做。
        self.mode("crash")
        device = FakeDevice(frames=20_000)
        app, link = self.app(device)

        def until() -> bool:
            if self.starts() == 1 and app.controller.harness_exit is not None:
                self.mode("normal")
            return self.starts() == 2 and app.controller.voice.link == "ready" and device.turns > 5

        device.until = until
        app.run()
        self.assertEqual(self.starts(), 2)
        self.assertTrue(app.controller.auto_restart_used)
        self.assertFalse(app.controller.restart_used)  # 手动的那次还留着
        self.assertIsNone(app.controller.harness_exit)
        # 重启前屏幕上说了在自动重启；摄像头和屏幕都不动，画面不断。
        self.assertTrue(any("正在自动重启" in c.all_text() for c in device.canvases))
        self.assertEqual(device.events, ["open", "close"])
        self.assertEqual(link.touched, [])  # 重启不替用户提交任何动作
        self.assertIsNone(app.harness.process)
        self.assertFalse(Path(self.paths.busy).exists())

    def test_repeated_crash_never_loops(self) -> None:
        # 每次启动都退出：自动一次、用户手动一次，之后只剩退出。一共启动 3 次，不循环。
        self.mode("crash")
        device = FakeDevice(frames=20_000)
        app, _ = self.app(device)
        waited: list[int] = []

        def read_touch() -> tuple[int, int, bool]:
            names = [b.name for b in app.controller.buttons]
            if app.controller.auto_restart_used and "restart" in names and len(waited) < 50:
                waited.append(self.starts())  # 等着用户决定，不自己再启动
                return 0, 0, False
            device.down = "restart" in names and not device.down
            return (400, 400, True) if device.down else (0, 0, False)

        device.read_touch = read_touch  # type: ignore[method-assign]
        device.until = lambda: (
            app.controller.restart_used and app.controller.harness_exit is not None and not app.dirty
            and "已经重启过" in device.canvases[-1].all_text()
        )
        app.run()
        self.assertEqual(set(waited), {2})
        self.assertEqual(self.starts(), 3)
        self.assertEqual([b.name for b in app.controller.buttons], ["exit"])

    def test_no_auto_restart_while_leaving(self) -> None:
        # 语音退出的同一帧用户点了「退出」，或收到 SIGTERM：直接收尾，不重启。
        for how in ("tap", "signal"):
            with self.subTest(how):
                (Path(self.paths.app_dir) / "starts.log").unlink(missing_ok=True)
                self.mode("normal")
                device = FakeDevice(frames=20_000)
                app, _ = self.app(device)
                real_exited = app.harness.exited
                gone: list[int] = []
                touches: list[int] = []

                def exited(app=app, device=device, gone=gone, real_exited=real_exited, how=how):  # noqa: ANN001, ANN202
                    if not gone and app.controller.voice.link == "ready" and len(touches) >= 2:
                        app.harness.process.kill()
                        while real_exited() is None:
                            time.sleep(0.01)
                        gone.append(1)
                        if how == "signal":
                            app.request_exit()
                    return real_exited()

                def read_touch(app=app, device=device, gone=gone, touches=touches, how=how):  # noqa: ANN001, ANN202
                    # 做菜中退出要点两次：先点一次、松开，语音退出的那一帧正好点第二次。
                    if app.controller.voice.link != "ready" and not gone or device.turns <= 3:
                        return 0, 0, False
                    touches.append(1)
                    return 580, 40, how == "tap" and (len(touches) == 1 or bool(gone))

                app.harness.exited = exited  # type: ignore[method-assign]
                device.read_touch = read_touch  # type: ignore[method-assign]
                app.run()
                self.assertEqual(gone, [1])
                self.assertEqual(self.starts(), 1)
                self.assertFalse(app.controller.auto_restart_used)
                self.assertFalse(Path(self.paths.busy).exists())

    def test_exit_requested_during_restart_checks(self) -> None:
        # 重启前停 Harness 的那几秒里要求退出：不再启动第二次、不再开屏。
        for how in ("signal", "need_exit"):
            with self.subTest(how):
                (Path(self.paths.app_dir) / "starts.log").unlink(missing_ok=True)
                self.mode("crash")
                device = FakeDevice(frames=20_000)
                app, _ = self.app(device)
                real_stop = app.harness.stop
                asked: list[int] = []

                def stop(app=app, real_stop=real_stop, asked=asked, how=how) -> bool:  # noqa: ANN001
                    clean = real_stop()
                    asked.append(1)
                    if how == "signal":
                        app.request_exit()
                    return clean

                app.harness.stop = stop  # type: ignore[method-assign]
                device.until = lambda asked=asked, how=how: bool(asked) and how == "need_exit"
                app.run()
                self.assertEqual(self.starts(), 1)
                self.assertEqual(device.opened, 1)
                self.assertEqual(device.trace[-2:], ["black", "close"])
                self.assertFalse(Path(self.paths.busy).exists())
                self.assertFalse(Path(self.paths.owner).exists())

    def test_exit_while_waiting_for_camera_does_not_open_screen(self) -> None:
        (Path(self.paths.app_dir) / "camera_mode").write_text("silent")
        device = FakeDevice(frames=20_000)
        app, _ = self.app(device)
        device.until = lambda: len(self.cameras()) == 1
        app.run()
        self.assertEqual(device.trace, [])
        self.assertEqual(self.starts(), 0)
        self.assertIsNone(app.camera.process)
        self.assertFalse(Path(self.paths.busy).exists())

    def test_auto_restart_waits_until_network_is_back(self) -> None:
        self.mode("crash")
        device = FakeDevice(frames=20_000)
        app, link = self.app(device)
        seen: list[int] = []
        real_start = app.harness.start

        def start() -> None:
            real_start()
            if self.starts_asked == 0:  # 语音刚启动就断网
                link.status = {**SESSION, "backend_reachable": False, "refresh_age_seconds": 30}
            self.starts_asked += 1

        self.starts_asked = 0
        app.harness.start = start  # type: ignore[method-assign]

        def until() -> bool:
            if app.controller.harness_exit is not None and len(seen) < 50:
                seen.append(self.starts())
                if len(seen) == 50:
                    self.mode("normal")
                    link.status = SESSION
            return self.starts() == 2 and app.controller.voice.link == "ready"

        device.until = until
        app.run()
        self.assertEqual(seen, [1] * 50)  # 断网期间一直等着，没有重启
        self.assertEqual(self.starts(), 2)

    def crash_then_restart(self, before_restart, manual: bool = True) -> tuple[App, FakeDevice]:  # noqa: ANN001
        self.mode("crash")
        device = FakeDevice(frames=20_000)
        app, _ = self.app(device)
        app.controller.auto_restart_used = manual  # 手动：当作自动的那次已经用过
        # 重启被拦下后显示提示屏，画出来就结束；真的重启了也立刻结束，交给断言判断。
        device.until = lambda: (app.controller.notice is not None and app.dirty is False) or (
            self.starts() >= 2
        )
        real_restart = app._restart

        def restart(*args, **kwargs):  # noqa: ANN002, ANN003, ANN202
            self.mode("normal")
            before_restart()
            return real_restart(*args, **kwargs)

        app._restart = restart  # type: ignore[method-assign]

        def tap_when_ready() -> tuple[int, int, bool]:
            if manual and not app.controller.restart_used and "restart" in [b.name for b in app.controller.buttons]:
                device.down = not device.down
                return (400, 400, device.down)
            device.down = False
            return 0, 0, False

        device.read_touch = tap_when_ready  # type: ignore[method-assign]
        app.run()
        return app, device

    def starts(self) -> int:
        path = Path(self.paths.app_dir) / "starts.log"
        return path.read_text().count("start") if path.exists() else 0

    def each_restart(self):  # noqa: ANN201
        """手动、自动重启各走一遍：启动前的重新检查是同一套。"""
        for manual in (True, False):
            with self.subTest(manual=manual):
                (Path(self.paths.app_dir) / "starts.log").unlink(missing_ok=True)
                yield manual

    def test_restart_checks_other_harness_again(self) -> None:
        proc = self.base / "proc"
        other = self.live()
        for manual in self.each_restart():
            app, device = self.crash_then_restart(lambda: write_proc(proc, other, "o5-harness-rs", 1, 100), manual)
            self.assertEqual(self.starts(), 1)
            self.assertTrue(any("请先退出 O5 Harness" in c.all_text() for c in device.canvases))
            os.kill(other, 0)  # 别人的 Harness 没被动
            self.assertFalse(Path(self.paths.busy).exists())
            shutil.rmtree(proc / str(other))

    def test_restart_checks_busy_is_still_ours(self) -> None:
        for manual in self.each_restart():
            app, device = self.crash_then_restart(lambda: Path(self.paths.busy).write_text("77"), manual)
            self.assertEqual(self.starts(), 1)
            text = "".join(c.all_text() for c in device.canvases)
            self.assertIn("摄像头或麦克风被占用", text)
            self.assertIn("回到首页", text)  # 说明该怎么做
            self.assertNotIn("设备正忙", text)
            self.assertEqual(Path(self.paths.busy).read_text(), "77")
            Path(self.paths.busy).unlink()
            Path(self.paths.owner).unlink(missing_ok=True)

    def test_restart_checks_binding_and_config_again(self) -> None:
        for manual in self.each_restart():
            (self.base / "config.json").write_text(json.dumps(CONFIG))
            app, device = self.crash_then_restart(lambda: (self.base / "config.json").unlink(), manual)
            self.assertEqual(self.starts(), 1)
            self.assertTrue(any("还没有 NomaCook 语音配置" in c.all_text() for c in device.canvases))

    def test_log_removed_on_exit(self) -> None:
        device = FakeDevice(frames=40)
        app, _ = self.app(device)
        app.run()
        self.assertTrue(app.follower.path == self.paths.log)
        self.assertFalse(Path(self.paths.log).exists())

    def test_each_cleanup_step_runs_even_if_one_fails(self) -> None:
        device = FakeDevice(frames=40)
        app, link = self.app(device)
        real_stop = app.harness.stop

        def broken_stop() -> None:
            real_stop()
            raise RuntimeError("synthetic")

        app.harness.stop = broken_stop  # type: ignore[method-assign]
        with self.assertRaises(RuntimeError):
            app.run()
        # 停 Harness 出错：不知道收没收干净，busy 和运行记录留给下次启动的恢复；其余照样收尾。
        self.assertTrue(Path(self.paths.busy).exists())
        self.assertTrue(Path(self.paths.owner).exists())
        self.assertFalse(device.is_open)
        self.assertTrue(link.stopped)
        self.assertFalse(Path(self.paths.log).exists())

    def test_device_close_failure_still_releases_busy(self) -> None:
        device = FakeDevice(frames=40)

        def broken_close() -> None:
            raise RuntimeError("synthetic")

        device.close = broken_close  # type: ignore[method-assign]
        app, _ = self.app(device)
        with self.assertRaises(RuntimeError):
            app.run()
        self.assertIsNone(app.harness.process)
        self.assertFalse(Path(self.paths.busy).exists())


class SignalTest(Fixture):
    def test_sigterm_during_cleanup_finishes_cleanup(self) -> None:
        """need_exit 先触发退出，停 Harness 的等待中再收到 SIGTERM：清理照样做完。"""
        import signal
        import threading

        main = _load_main()
        self.mode("stubborn")
        device = FakeDevice(frames=30)
        app = App(device, self.paths, harness=Harness(self.paths, term_wait=1.0), link=FakeLink(SESSION), home=Home(enabled=False),
                  sleep=lambda _s: time.sleep(0.005))
        old = signal.getsignal(signal.SIGTERM)
        self.addCleanup(signal.signal, signal.SIGTERM, old)
        main.install_signals(app)
        real_stop = app.harness.stop
        process: list = []

        def stop() -> bool:
            process.append(app.harness.process)
            for delay in (0.2, 0.4):
                threading.Timer(delay, os.kill, (os.getpid(), signal.SIGTERM)).start()
            return real_stop()

        app.harness.stop = stop  # type: ignore[method-assign]
        app.run()
        self.assertIsNotNone(process[0].poll())
        self.assertFalse(Path(self.paths.busy).exists())
        self.assertFalse(device.is_open)

    def test_sigterm_while_running_exits_cleanly(self) -> None:
        import signal
        import threading

        main = _load_main()
        device = FakeDevice(frames=100_000)
        app = App(device, self.paths, harness=Harness(self.paths), link=FakeLink(SESSION), home=Home(enabled=False),
                  sleep=lambda _s: time.sleep(0.005))
        old = signal.getsignal(signal.SIGTERM)
        self.addCleanup(signal.signal, signal.SIGTERM, old)
        main.install_signals(app)
        threading.Timer(0.5, os.kill, (os.getpid(), signal.SIGTERM)).start()
        began = time.monotonic()
        device.until = lambda: time.monotonic() - began > 8  # 上限，信号没起作用时测试照样结束
        app.run()
        self.assertLess(time.monotonic() - began, 5)
        self.assertIsNone(app.harness.process)
        self.assertFalse(Path(self.paths.busy).exists())
        self.assertFalse(device.is_open)


def _load_main():  # noqa: ANN202
    import importlib.util

    spec = importlib.util.spec_from_file_location("cam_main", ROOT / "cam_app" / "main.py")
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


class MainEntryTest(unittest.TestCase):
    def test_main_imports_without_maixpy(self) -> None:
        source = (ROOT / "cam_app" / "main.py").read_text(encoding="utf-8")
        compile(source, "main.py", "exec")
        self.assertIn("signal.SIGTERM", source)
        self.assertNotIn("print(exc", source)

    def test_app_yaml(self) -> None:
        text = (ROOT / "cam_app" / "app.yaml").read_text(encoding="utf-8")
        self.assertIn("id: nomacook", text)
        self.assertIn("name: NomaCook", text)
        self.assertIn("icon: icon.png", text)
        icon = ROOT / "cam_app" / "icon.png"
        self.assertTrue(icon.read_bytes().startswith(b"\x89PNG"))
        self.assertFalse(stat.S_IMODE(icon.stat().st_mode) & 0o111)


if __name__ == "__main__":
    unittest.main()
