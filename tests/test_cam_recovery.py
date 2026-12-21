"""页面被强杀后的启动恢复、清理没收干净、启动小程序。

电脑上没有 /proc：按 Linux 的语义把真实进程写进模拟的 /proc（启动时间、进程组、会话、命令行、
开机编号），进程是否存活用真实的 kill(pid, 0) 判断。页面被 SIGKILL 后，Linux 内核按
PR_SET_PDEATHSIG 给 Harness 发 SIGTERM，这里由测试补发。
"""

from __future__ import annotations

import json
import os
import signal
import subprocess
import sys
import textwrap
import time
import unittest
from pathlib import Path
from unittest import mock

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT / "cam_app"))
sys.path.insert(0, str(ROOT / "tests"))

from nomacook_page import launch  # noqa: E402
from nomacook_page.harness import Harness, Notice  # noqa: E402
from nomacook_page.owner import recover  # noqa: E402
from nomacook_page.runner import App  # noqa: E402
from test_cam_harness import SESSION, FakeDevice, FakeLink, Fixture, _gone, _kill_quietly, write_proc  # noqa: E402

PAGE = textwrap.dedent(
    """\
    import json, os, subprocess, sys, time
    from pathlib import Path
    sys.path[:0] = [{cam_app!r}, {tests!r}]
    from nomacook_page.harness import Harness, Paths
    from nomacook_page.runner import App
    from test_cam_harness import SESSION, FakeDevice, FakeLink, write_proc

    paths = Paths(**json.load(open(sys.argv[1])))
    proc = Path(paths.proc)
    write_proc(proc, os.getpid(), "python3", os.getppid(), 7000, group=os.getpgid(0), session=os.getsid(0))

    def popen(args, **kwargs):
        process = subprocess.Popen(args, **kwargs)
        write_proc(proc, process.pid, "o5-harness-rs", os.getpid(), 7001, group=process.pid,
                   session=process.pid, cmdline=args)
        return process

    harness = Harness(paths, popen=popen, term_wait=0.5, guard=False)
    App(FakeDevice(frames=10**9), paths, harness=harness, link=FakeLink(SESSION),
        sleep=lambda _s: time.sleep(0.01)).run()
    """
)


class Case(Fixture):
    def setUp(self) -> None:
        super().setUp()
        self.proc = Path(self.paths.proc)

    def starts(self) -> int:
        path = Path(self.paths.app_dir) / "starts.log"
        return path.read_text().count("start") if path.exists() else 0

    def wait_for(self, check, timeout: float = 8.0) -> None:  # noqa: ANN001
        end = time.monotonic() + timeout
        while time.monotonic() < end:
            if check():
                return
            time.sleep(0.02)
        self.fail("timed out")

    def record(self, **values) -> dict:  # noqa: ANN003
        data = {
            "boot": "boot-a",
            "page": [999_101, "7000"],
            "busy": "999101",
            "log": self.paths.log,
            "log_inode": None,
            "harness": None,
            "survivors": [],
            **values,
        }
        Path(self.paths.owner).write_text(json.dumps(data))
        return data

    def run_app(self, device: FakeDevice | None = None) -> tuple[App, FakeDevice]:
        device = device or FakeDevice(frames=20_000)
        app = App(device, self.paths, harness=Harness(self.paths, term_wait=0.5, guard=False), link=FakeLink(SESSION),
                  sleep=lambda _s: time.sleep(0.005))
        app.harness.GONE_WAIT = 0.5
        if device.until is None:
            device.until = lambda: (app.harness_started and app.controller.voice.link == "ready" and device.shown > 3) or (
                app.controller.notice is not None and device.shown > 2
            )
        app.run()
        return app, device

    def texts(self, device: FakeDevice) -> str:
        return "\n".join(c.all_text() for c in device.canvases)


class ForcedKillTest(Case):
    """页面被 SIGKILL：finally 不会执行，下次打开时由启动恢复收尾。"""

    def kill_page(self, mode: str) -> tuple[int, int]:
        self.mode(mode)
        script = Path(self.paths.app_dir).parent / "page.py"
        script.write_text(PAGE.format(cam_app=str(ROOT / "cam_app"), tests=str(ROOT / "tests")))
        config = Path(self.paths.app_dir).parent / "paths.json"
        config.write_text(json.dumps({key: getattr(self.paths, key) for key in self.paths.__dataclass_fields__}))
        page = subprocess.Popen([sys.executable, str(script), str(config)])
        self.addCleanup(_kill_quietly, page.pid)
        self.wait_for(lambda: Path(self.paths.owner).exists()
                      and json.loads(Path(self.paths.owner).read_text()).get("harness"))
        harness = json.loads(Path(self.paths.owner).read_text())["harness"][0]
        self.addCleanup(_kill_quietly, harness)
        self.wait_for(lambda: Path(self.paths.log).exists() and "Ready" in Path(self.paths.log).read_text())
        page.kill()
        page.wait()
        # Linux：PR_SET_PDEATHSIG 让内核给 Harness 发 SIGTERM。
        os.kill(harness, signal.SIGTERM)
        self.assertEqual(Path(self.paths.busy).read_text(), str(page.pid))
        return page.pid, harness

    def test_reopen_after_kill_when_harness_exited(self) -> None:
        _, harness = self.kill_page("normal")
        self.assertTrue(_gone(harness))
        self.assertTrue(Path(self.paths.log).exists())  # 被强杀的页面来不及删
        app, device = self.run_app()
        self.assertNotIn("设备正忙", self.texts(device))
        self.assertEqual(self.starts(), 2)
        # 这次正常退出：全部收干净。
        self.assertFalse(Path(self.paths.busy).exists())
        self.assertFalse(Path(self.paths.owner).exists())
        self.assertFalse(Path(self.paths.log).exists())

    def test_reopen_after_kill_when_harness_ignores_term(self) -> None:
        _, harness = self.kill_page("stubborn_helper")
        helper_file = Path(self.paths.app_dir) / "helper.pid"
        self.wait_for(helper_file.exists)
        time.sleep(0.05)
        helper = int(helper_file.read_text())
        self.addCleanup(_kill_quietly, helper)
        write_proc(self.proc, helper, "python3", harness, 7002, group=os.getpgid(helper), session=os.getsid(helper))
        time.sleep(0.6)
        self.assertFalse(_gone(harness, timeout=0.1), "假 Harness 应该不理 SIGTERM")
        self.mode("normal")  # 重新打开后启动的是正常的 Harness
        app, device = self.run_app()
        self.assertTrue(_gone(harness, timeout=0.5))
        self.assertTrue(_gone(helper, timeout=0.5))
        self.assertNotIn("设备正忙", self.texts(device))
        self.assertEqual(self.starts(), 2)
        self.assertFalse(Path(self.paths.busy).exists())
        self.assertFalse(Path(self.paths.owner).exists())


class RecoverRulesTest(Case):
    """只收拾能核实是 NomaCook 自己留下的东西。"""

    def test_dead_page_busy_is_cleared_with_its_log(self) -> None:
        Path(self.paths.busy).write_text("999101")
        Path(self.paths.log).write_text("上次的口播\n")
        self.record()
        recover(self.paths, 0.2, 0.2)
        self.assertFalse(Path(self.paths.busy).exists())
        self.assertFalse(Path(self.paths.log).exists())
        self.assertFalse(Path(self.paths.owner).exists())

    def test_other_app_busy_with_live_pid_is_kept(self) -> None:
        Path(self.paths.busy).write_text(str(os.getppid()))
        with self.assertRaises(Notice) as caught:
            recover(self.paths, 0.2, 0.2)
        self.assertEqual(caught.exception.title, "设备正忙")
        self.assertEqual(Path(self.paths.busy).read_text(), str(os.getppid()))

    def test_dead_pid_busy_without_our_record_is_kept(self) -> None:
        Path(self.paths.busy).write_text("999101")
        with self.assertRaises(Notice):
            recover(self.paths, 0.2, 0.2)
        self.assertEqual(Path(self.paths.busy).read_text(), "999101")

    def test_busy_not_written_by_record_is_kept(self) -> None:
        Path(self.paths.busy).write_text("999102")
        self.record()
        with self.assertRaises(Notice):
            recover(self.paths, 0.2, 0.2)
        self.assertEqual(Path(self.paths.busy).read_text(), "999102")
        self.assertTrue(Path(self.paths.owner).exists())

    def test_our_busy_pid_reused_by_live_process_is_kept(self) -> None:
        live = os.getppid()
        Path(self.paths.busy).write_text(str(live))
        self.record(page=[live, "7000"], busy=str(live))
        with self.assertRaises(Notice):
            recover(self.paths, 0.2, 0.2)
        self.assertEqual(Path(self.paths.busy).read_text(), str(live))

    def test_live_nomacook_is_left_alone(self) -> None:
        sleeper = subprocess.Popen([sys.executable, "-c", "import time; time.sleep(30)"])
        self.addCleanup(lambda: (sleeper.kill(), sleeper.wait()))
        write_proc(self.proc, sleeper.pid, "python3", os.getpid(), 7000)
        Path(self.paths.busy).write_text(str(sleeper.pid))
        self.record(page=[sleeper.pid, "7000"], busy=str(sleeper.pid))
        with self.assertRaises(Notice) as caught:
            recover(self.paths, 0.2, 0.2)
        self.assertEqual(caught.exception.title, "NomaCook 已经在运行")
        self.assertIsNone(sleeper.poll())
        self.assertTrue(Path(self.paths.busy).exists())

    def test_record_from_previous_boot_counts_as_dead(self) -> None:
        Path(self.paths.busy).write_text("999101")
        self.record(boot="boot-old", harness=[os.getppid(), "1"])
        recover(self.paths, 0.2, 0.2)
        self.assertFalse(Path(self.paths.busy).exists())

    def test_home_o5_harness_is_not_touched(self) -> None:
        home = subprocess.Popen([sys.executable, "-c", "import time; time.sleep(30)"])
        self.addCleanup(lambda: (home.kill(), home.wait()))
        write_proc(self.proc, home.pid, "o5-harness-rs", 1, 8000, group=home.pid, session=home.pid,
                   cmdline=["./o5-harness-rs", "--config", "/root/o5_config.json"])
        recover(self.paths, 0.2, 0.2)
        self.assertIsNone(home.poll())
        app, device = self.run_app(FakeDevice(frames=50))
        self.assertIn("请先退出 O5 Harness", self.texts(device))
        self.assertIsNone(home.poll())

    def test_leftover_that_cannot_be_killed_blocks_start(self) -> None:
        leftover = subprocess.Popen([sys.executable, "-c", "import time; time.sleep(30)"], start_new_session=True)
        self.addCleanup(lambda: (leftover.kill(), leftover.wait()))
        write_proc(self.proc, leftover.pid, "o5-harness-rs", 1, 8001, group=leftover.pid, session=leftover.pid,
                   cmdline=["./o5-harness-rs", "--headless", "--config", self.paths.config])
        Path(self.paths.busy).write_text("999101")
        self.record()
        real_kill = os.kill

        def kill(pid: int, sig: int) -> None:
            if pid == leftover.pid and sig != 0:
                raise PermissionError
            real_kill(pid, sig)

        with mock.patch("os.kill", kill), self.assertRaises(Notice) as caught:
            recover(self.paths, 0.2, 0.2)
        self.assertEqual(caught.exception.title, "上次的语音程序还没退出")
        self.assertIsNone(leftover.poll())
        # 没收干净：busy 和记录都留着。
        self.assertEqual(Path(self.paths.busy).read_text(), "999101")
        self.assertTrue(Path(self.paths.owner).exists())


class UncleanTest(Case):
    """Harness 异常退出，它的辅助进程清不掉：不能重启，不让出 busy；下次启动接手。"""

    def test_three_stages(self) -> None:
        self.mode("orphan")
        real_kill = os.kill
        helper_box: list[int] = []

        def kill(pid: int, sig: int) -> None:
            if helper_box and pid == helper_box[0] and sig != 0:
                raise PermissionError  # 阶段 1：信号发不出去
            real_kill(pid, sig)

        device = FakeDevice(frames=20_000)
        app = App(device, self.paths, link=FakeLink(SESSION), sleep=lambda _s: time.sleep(0.005),
                  harness=Harness(self.paths, popen=self.mapped_popen(), term_wait=0.5, guard=False))
        app.harness.GONE_WAIT = 0.3
        # 这一阶段的“页面”是另一个进程（进程号没人用），阶段 3 才是重新打开的新页面。
        from nomacook_page.harness import Busy
        from nomacook_page.owner import OwnerRecord

        write_proc(self.proc, 999_301, "python3", 1, 7300)
        app.busy = Busy(self.paths.busy, pid=999_301)
        app.owner = OwnerRecord(self.paths, pid=999_301)
        taps: list = []

        def read_touch() -> tuple[int, int, bool]:
            if app.controller.harness_exit is not None and len(taps) < 2:
                taps.append(device.down)
                device.down = not device.down
                return 400, 400, device.down  # 试着点重启
            return 0, 0, False

        import threading

        stop_watch = threading.Event()
        self.addCleanup(stop_watch.set)

        def watch() -> None:
            # 辅助进程一出现就写进模拟的 /proc（Linux 上内核自己会有）。
            helper_file = Path(self.paths.app_dir) / "helper.pid"
            while not stop_watch.is_set() and not helper_box:
                if helper_file.exists() and helper_file.read_text():
                    helper = int(helper_file.read_text())
                    write_proc(self.proc, helper, "python3", 1, 7101, group=os.getpgid(helper),
                               session=os.getsid(helper))
                    self.addCleanup(_kill_quietly, helper)
                    helper_box.append(helper)
                time.sleep(0.01)

        threading.Thread(target=watch, daemon=True).start()
        device.read_touch = read_touch  # type: ignore[method-assign]
        device.until = lambda: len(taps) >= 2 and app.dirty is False
        with mock.patch("os.kill", kill):
            app.run()
        helper = helper_box[0]
        texts = "\n".join(c.all_text() for c in device.canvases)
        self.assertIn("后台还有语音程序没退出", texts)
        self.assertEqual(self.starts(), 1)  # 没有重启
        self.assertFalse(_gone(helper, timeout=0.1))
        self.assertFalse(device.is_open)  # 屏幕和触摸照样关了
        self.assertTrue(Path(self.paths.busy).exists())  # busy 没让出
        record = json.loads(Path(self.paths.owner).read_text())
        self.assertIn([helper, "7101"], record["survivors"])

        # 阶段 2：辅助进程过一会儿才退出（这里由测试结束它），之后系统收走。
        # 阶段 3：再次打开 NomaCook，恢复核实它已退出、收掉旧 busy，正常启动并正常退出。
        _kill_quietly(helper)
        self.assertTrue(_gone(helper))
        self.mode("normal")
        app2, device2 = self.run_app()
        self.assertNotIn("设备正忙", self.texts(device2))
        self.assertEqual(self.starts(), 2)
        self.assertFalse(Path(self.paths.busy).exists())
        self.assertFalse(Path(self.paths.owner).exists())

    def mapped_popen(self):  # noqa: ANN201
        proc = self.proc

        def popen(args, **kwargs):  # noqa: ANN001, ANN003, ANN202
            process = subprocess.Popen(args, **kwargs)
            write_proc(proc, process.pid, "o5-harness-rs", os.getpid(), 7100, group=process.pid,
                       session=process.pid, cmdline=args)
            return process

        return popen

    def test_survivor_is_not_counted_as_cleaned(self) -> None:
        self.mode("orphan")
        harness = Harness(self.paths, popen=self.mapped_popen(), guard=False)
        harness.GONE_WAIT = 0.3
        harness.start()
        helper_file = Path(self.paths.app_dir) / "helper.pid"
        self.wait_for(lambda: helper_file.exists() and helper_file.read_text())
        helper = int(helper_file.read_text())
        self.addCleanup(_kill_quietly, helper)
        write_proc(self.proc, helper, "python3", 1, 7101, group=os.getpgid(helper), session=os.getsid(helper))
        real_kill = os.kill

        def kill(pid: int, sig: int) -> None:
            if pid == helper and sig != 0:
                raise PermissionError
            real_kill(pid, sig)

        with mock.patch("os.kill", kill):
            self.wait_for(lambda: harness.exited() is not None)
            self.assertFalse(harness.clean)
            self.assertEqual(harness.survivors, {helper: "7101"})
            self.assertFalse(harness.stop())
            with self.assertRaises(Notice):
                harness.start()
        self.assertEqual(self.starts(), 1)
        self.assertTrue(harness.stop())  # 信号能发了：再清一次就干净
        self.assertTrue(_gone(helper))


class RestartGuardTest(Case):
    def test_restart_refused_when_stop_leaves_survivors(self) -> None:
        # 重启前再停一次 Harness：仍有进程没退出就不启动新的，改为显示“不能重启”。
        app = App(FakeDevice(frames=5), self.paths, harness=Harness(self.paths, guard=False), link=FakeLink(SESSION))
        app._claim()
        app.controller.harness_exited(1)
        app.harness.stop = lambda: False  # type: ignore[method-assign]
        app.harness.survivors = {4242: "1"}
        launched: list = []
        app._launch_harness = lambda: launched.append(1)  # type: ignore[method-assign]
        app._restart()
        self.assertEqual(launched, [])
        self.assertFalse(app.controller.harness_clean)
        self.assertIn([4242, "1"], json.loads(Path(self.paths.owner).read_text())["survivors"])
        app.owner.remove()


class ShutdownOrderTest(Case):
    def test_new_instance_log_and_busy_survive_old_exit(self) -> None:
        device = FakeDevice(frames=20_000)
        real_close = device.close

        def close() -> None:
            real_close()
            # 关屏时（模拟）另一个实例已经接手：换了 busy，建了同名的新日志。
            Path(self.paths.busy).write_text("77")
            Path(self.paths.log).unlink()
            Path(self.paths.log).write_text("新实例的日志\n")

        device.close = close  # type: ignore[method-assign]
        app, _ = self.run_app(device)
        self.assertEqual(Path(self.paths.busy).read_text(), "77")
        self.assertEqual(Path(self.paths.log).read_text(), "新实例的日志\n")

    def test_log_removed_before_busy_released(self) -> None:
        order: list[str] = []
        device = FakeDevice(frames=20_000)
        app = App(device, self.paths, harness=Harness(self.paths, term_wait=0.5, guard=False), link=FakeLink(SESSION),
                  sleep=lambda _s: time.sleep(0.005))
        device.until = lambda: app.controller.voice.link == "ready" and device.shown > 3
        real_release, real_close = app.busy.release, device.close
        app.busy.release = lambda: (order.append(f"busy:{Path(self.paths.log).exists()}"), real_release())[1]  # type: ignore[method-assign]
        device.close = lambda: (order.append("close"), real_close())[1]  # type: ignore[method-assign]
        app.run()
        self.assertEqual(order[-2:], ["close", "busy:False"])


class LaunchTest(Fixture):
    def test_parent_gone_before_protection_does_not_start(self) -> None:
        calls: list = []
        code = launch.main(["4321", "/bin/true", "--headless"], protect=lambda: calls.append("protect") or True,
                           getppid=lambda: 1, execv=lambda *a: calls.append("exec"))
        self.assertEqual(code, launch.PARENT_GONE)
        self.assertEqual(calls, ["protect"])

    def test_protection_failure_still_starts(self) -> None:
        calls: list = []
        launch.main(["4321", "/bin/prog", "--headless"], protect=lambda: False, getppid=lambda: 4321,
                    execv=lambda program, args: calls.append((program, args)))
        self.assertEqual(calls, [("/bin/prog", ["/bin/prog", "--headless"])])

    def test_not_linux_reports_no_protection(self) -> None:
        if sys.platform.startswith("linux"):
            self.skipTest("Linux 上实际调用 prctl")
        self.assertFalse(launch.set_parent_death_signal())

    def test_harness_started_through_launcher(self) -> None:
        captured: dict = {}

        def popen(args, **kwargs):  # noqa: ANN001, ANN003, ANN202
            captured.update(kwargs, args=args)
            return subprocess.Popen(args, **kwargs)

        harness = Harness(self.paths, popen=popen, guard=True)
        harness.start()
        self.addCleanup(harness.stop)
        self.assertNotIn("preexec_fn", captured)
        self.assertTrue(captured["start_new_session"])
        self.assertEqual(captured["args"][:4], [sys.executable, "-I", launch.__file__, str(os.getpid())])
        started = Path(self.paths.app_dir) / "started.json"
        end = time.monotonic() + 5
        while not started.exists() and time.monotonic() < end:
            time.sleep(0.02)
        time.sleep(0.05)
        info = json.loads(started.read_text())
        self.assertEqual(info["argv"], harness.command()[1:])
        # execv 换成 Harness，进程号不变：停的就是 Harness 本身。
        self.assertTrue(harness.stop())


class ExpiryTest(unittest.TestCase):
    def test_result_arriving_just_after_limit_is_unknown(self) -> None:
        from test_cam_screens import NOW, make, render

        c = make()
        _, _, buttons = render(c)
        (button,) = [b for b in buttons if b.name == "confirm"]
        op = c.tap(button.x + 5, button.y + 5, NOW)[3]
        c.page(NOW + 15.97)
        c.touch_result(op, {"ok": True, "accepted": True, "message": "已确认当前步骤。"}, NOW + 16.1)
        self.assertEqual(c.toast[:2], ("没有等到结果，不确定有没有生效，请看手机上的步骤。", False))


if __name__ == "__main__":
    unittest.main()
