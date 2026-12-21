"""启动前检查、busy 标记、Harness 子进程的启停，以及主循环的开始和退出。"""

from __future__ import annotations

import json
import os
import queue
import stat
import sys
import tempfile
import textwrap
import time
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT / "cam_app"))

from nomacook_page.canvas import RecordingCanvas  # noqa: E402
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
        json.dump({{"argv": args, "cwd": os.getcwd()}}, f)
    def line(text):
        with open(log, "a", encoding="utf-8") as f:
            f.write(text + "\\n")
    if mode == "stubborn":
        signal.signal(signal.SIGTERM, signal.SIG_IGN)
    line("12:00:00 INFO o5.session: 连接 wss://example.invalid（mode=omni）")
    line("12:00:01 INFO o5.camera: feeder_camera 子进程已启动：640x480")
    line("12:00:01 INFO o5.session: state -> Ready (会话就绪)")
    if mode == "crash":
        sys.exit(1)
    while True:
        time.sleep(0.05)
    """
)


def write_proc(proc: Path, pid: int, comm: str, ppid: int, start: int, argv0: str = "") -> None:
    folder = proc / str(pid)
    folder.mkdir(parents=True)
    (folder / "comm").write_text(comm + "\n")
    (folder / "cmdline").write_bytes((argv0 or comm).encode() + b"\0--headless\0")
    fields = ["S", str(ppid)] + ["0"] * 17 + [str(start)] + ["0"] * 5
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
        (base / "config.json").write_text("{}")
        (base / "modelbest" / "run").mkdir(parents=True)
        (base / "proc").mkdir()
        self.paths = Paths(
            app_dir=str(app_dir),
            config=str(base / "config.json"),
            log=str(base / "o5.log"),
            busy=str(base / "modelbest" / "run" / "busy"),
            binding=str(base / "binding.json"),
            proc=str(base / "proc"),
        )

    def mode(self, value: str) -> None:
        (Path(self.paths.app_dir) / "mode").write_text(value)


class PreflightTest(Fixture):
    def test_ready(self) -> None:
        preflight(self.paths)

    def test_running_harness_blocks_without_killing(self) -> None:
        write_proc(self.base / "proc", 812, "o5-harness-rs", 1, 100)
        with self.assertRaises(Notice) as caught:
            preflight(self.paths)
        self.assertEqual(caught.exception.title, "请先退出 O5 Harness")
        self.assertTrue((self.base / "proc" / "812").exists())

    def test_running_harness_found_by_path(self) -> None:
        write_proc(self.base / "proc", 9, "o5-harness", 1, 1, "/maixapp/x/o5-harness-rs")
        write_proc(self.base / "proc", 10, "python3", 1, 1)
        self.assertEqual(harness_pids(str(self.base / "proc")), [9])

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

    def test_missing_config_or_binary(self) -> None:
        (self.base / "config.json").unlink()
        with self.assertRaises(Notice):
            preflight(self.paths)
        (self.base / "config.json").write_text("{}")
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


class FakeDevice:
    def __init__(self, taps: list[tuple[int, int]] | None = None, frames: int = 1000) -> None:
        self.is_open = False
        self.opened = 0
        self.taps = list(taps or [])
        self.frames = frames
        self.shown = 0
        self.down = False
        self.canvases: list[RecordingCanvas] = []
        self.events: list[str] = []

    def open(self) -> None:
        self.is_open = True
        self.opened += 1
        self.events.append("open")

    def close(self) -> None:
        if self.is_open:
            self.events.append("close")
        self.is_open = False

    def need_exit(self) -> bool:
        self.frames -= 1
        return self.frames < 0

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
        self.canvases.append(canvas)
        return canvas

    def show(self, canvas: RecordingCanvas) -> None:
        self.shown += 1


class FakeLink:
    def __init__(self, status: dict | None) -> None:
        self.status = status
        self.results: queue.Queue = queue.Queue()
        self.touched: list[tuple[str, str]] = []
        self.started = self.stopped = False

    def start(self) -> None:
        self.started = True

    def stop(self) -> None:
        self.stopped = True

    def refresh(self) -> None:
        pass

    def snapshot(self) -> tuple[dict | None, float, float | None]:
        return self.status, time.monotonic(), None

    def touch(self, button: str, view_ref: str) -> None:
        self.touched.append((button, view_ref))
        self.results.put((button, {"ok": True, "accepted": True, "message": "已暂停做菜。"}))


SESSION = {
    "ok": True,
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
        app = App(device, self.paths, harness=Harness(self.paths), link=link, sleep=lambda _s: time.sleep(0.005))
        return app, link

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
        self.assertIn("请先在 O5 Harness 里扫码绑定", device.canvases[-1].all_text())
        self.assertFalse(Path(self.paths.busy).exists())

    def test_busy_from_other_app_is_shown_and_kept(self) -> None:
        Path(self.paths.busy).write_text("99")
        device = FakeDevice(frames=10)
        app, _ = self.app(device)
        app.run()
        self.assertIn("设备正忙", device.canvases[-1].all_text())
        self.assertEqual(Path(self.paths.busy).read_text(), "99")
        self.assertFalse((Path(self.paths.app_dir) / "started.json").exists())

    def test_touch_goes_to_bridge_with_shown_view(self) -> None:
        device = FakeDevice(taps=[(100, 400)], frames=60)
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

    def test_harness_crash_shows_notice_and_restarts_once(self) -> None:
        self.mode("crash")
        device = FakeDevice(frames=200)
        app, _ = self.app(device)
        restart = (400, 400)

        def tap_when_ready() -> tuple[int, int, bool]:
            if app.controller.harness_exit is not None and not app.controller.restart_used and app.controller.buttons:
                self.mode("normal")
                device.down = True
                return (*restart, True)
            device.down = False
            return 0, 0, False

        device.read_touch = tap_when_ready  # type: ignore[method-assign]
        app.run()
        self.assertTrue(app.controller.restart_used)
        self.assertIsNone(app.controller.harness_exit)
        # 重启时先关屏幕，等 Harness 接上摄像头后再打开。
        self.assertEqual(device.events, ["open", "close", "open", "close"])
        self.assertIsNone(app.harness.process)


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
