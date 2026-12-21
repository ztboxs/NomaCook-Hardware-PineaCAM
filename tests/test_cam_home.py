"""从首页打开时脱离 launcher.service，退出时把首页拉回来。

板上实测（e6a85f4）：NomaCook 留在 launcher.service 的 cgroup 里，Harness 1.1.13 自己逃逸后
pkill -9 launcher_daemon，systemd 清理整个 cgroup 把 NomaCook 一起杀了，屏幕黑、首页不回来。
这里模拟 /proc/self/cgroup、/sys/fs/cgroup/cgroup.procs 和 systemctl/pkill。
"""

from __future__ import annotations

import os
import sys
import time
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT / "cam_app"))
sys.path.insert(0, str(ROOT / "tests"))

from nomacook_page.harness import Harness, Notice  # noqa: E402
from nomacook_page.owner import hold_lock  # noqa: E402
from nomacook_page.home import RESTORE_SCRIPT, Home  # noqa: E402
from nomacook_page.runner import App  # noqa: E402
from test_cam_harness import SESSION, FakeDevice, FakeLink, Fixture  # noqa: E402

LAUNCHER_CGROUP = "0::/system.slice/launcher.service\n"
RESTORE = ("popen", "sh", "-c", RESTORE_SCRIPT, "nomacook-home", "4321", "100")
ROOT_CGROUP = "0::/\n"


class FakeSystem:
    """记下 NomaCook 对系统做的事：写 cgroup.procs、setsid、pkill、systemctl。"""

    def __init__(self, base: Path, cgroup: str = LAUNCHER_CGROUP, writable: bool = True,
                 moves: object = ROOT_CGROUP) -> None:
        self.base = base
        self.self_cgroup = base / "self_cgroup"
        self.self_cgroup.write_text(cgroup)
        self.procs = base / "cgroup.procs"
        if writable:
            self.procs.write_text("")
        else:
            self.procs.mkdir()  # 写入会失败
        # 写入后 /proc/self/cgroup 变成什么：字符串是新内容，None 是读不了（文件没了），False 是没变。
        self.moves = moves
        self.calls: list = []

    def write_procs(self, path: str, text: str) -> None:
        with open(path, "w") as file:
            file.write(text)
        self.calls.append(("cgroup.procs", text))
        if self.moves is None:
            self.self_cgroup.unlink()
        elif self.moves is not False:
            self.self_cgroup.write_text(str(self.moves))

    def run(self, args: list[str], **_kwargs):  # noqa: ANN003, ANN201
        self.calls.append(tuple(args))

        class Done:
            returncode = 0

        return Done()

    def popen(self, args: list[str], **kwargs):  # noqa: ANN003, ANN201
        self.calls.append(("popen", *args))
        self.popen_kwargs = kwargs
        return None

    def setsid(self) -> None:
        self.calls.append("setsid")

    def home(self, pid: int = 4321) -> Home:
        return Home(
            cgroup=str(self.self_cgroup),
            procs=str(self.procs),
            pid=pid,
            run=self.run,
            popen=self.popen,
            setsid=self.setsid,
            write=self.write_procs,
            enabled=True,
        )


class HomeTest(unittest.TestCase):
    def setUp(self) -> None:
        import tempfile

        self.base = Path(tempfile.mkdtemp())

    def test_inside_launcher_moves_then_setsid_then_kills_daemon(self) -> None:
        system = FakeSystem(self.base)
        home = system.home()
        home.leave_launcher()
        self.assertEqual(system.calls, [("cgroup.procs", "4321"), "setsid", ("pkill", "-9", "-f", "launcher_daemon")])
        self.assertTrue(home.killed_daemon)

    def test_outside_launcher_touches_nothing(self) -> None:
        system = FakeSystem(self.base, cgroup=ROOT_CGROUP)
        home = system.home()
        home.leave_launcher()
        self.assertEqual(system.calls, [])
        self.assertFalse(home.killed_daemon)

    def test_write_failure_never_kills_daemon(self) -> None:
        system = FakeSystem(self.base, writable=False)
        home = system.home()
        with self.assertRaises(Notice):
            home.leave_launcher()
        self.assertNotIn(("pkill", "-9", "-f", "launcher_daemon"), system.calls)
        self.assertFalse(home.killed_daemon)

    def assert_refused(self, system: FakeSystem) -> None:
        home = system.home()
        with self.assertRaises(Notice):
            home.leave_launcher()
        self.assertNotIn(("pkill", "-9", "-f", "launcher_daemon"), system.calls)
        self.assertFalse(home.killed_daemon)

    def test_still_inside_after_write_never_kills_daemon(self) -> None:
        self.assert_refused(FakeSystem(self.base, moves=False))

    def test_unreadable_after_write_never_kills_daemon(self) -> None:
        self.assert_refused(FakeSystem(self.base, moves=None))

    def test_empty_after_write_never_kills_daemon(self) -> None:
        self.assert_refused(FakeSystem(self.base, moves=""))

    def test_garbage_after_write_never_kills_daemon(self) -> None:
        self.assert_refused(FakeSystem(self.base, moves="not a cgroup line\n"))

    def test_line_without_path_after_write_never_kills_daemon(self) -> None:
        for bad in ("0::\n", "x::/\n", "0::relative\n"):
            with self.subTest(bad=bad):
                self.assert_refused(FakeSystem(self.base, moves=bad))

    def test_unreadable_before_write_refuses(self) -> None:
        system = FakeSystem(self.base)
        system.self_cgroup.unlink()
        self.assert_refused(system)
        self.assertEqual(system.calls, [])

    def test_setsid_failure_is_ignored(self) -> None:
        system = FakeSystem(self.base)

        def setsid() -> None:
            raise PermissionError

        system.setsid = setsid  # type: ignore[method-assign]
        home = system.home()
        home.leave_launcher()
        self.assertTrue(home.killed_daemon)

    def test_restore_after_killing_daemon_runs_in_background(self) -> None:
        system = FakeSystem(self.base)
        home = system.home()
        home.leave_launcher()
        home.restore()
        self.assertEqual(system.calls[-1], RESTORE)
        self.assertTrue(system.popen_kwargs["start_new_session"])  # 脱离本进程（新会话）

    def test_restore_script_waits_for_page_exit_then_delays(self) -> None:
        # 真跑这段脚本：假的 systemctl 记下时间；“页面”0.5 秒后退出，首页要在它退出 2 秒后才启动。
        import subprocess
        import tempfile

        tools = Path(tempfile.mkdtemp())
        stamp = tools / "started"
        (tools / "systemctl").write_text(f"#!/bin/sh\necho \"$@\" > {stamp}\n")
        (tools / "systemctl").chmod(0o755)
        import threading

        page = subprocess.Popen([sys.executable, "-c", "import time; time.sleep(0.5)"])
        threading.Thread(target=page.wait, daemon=True).start()  # 像板上的父进程一样回收它
        begin = time.monotonic()
        env = {**os.environ, "PATH": f"{tools}:{os.environ['PATH']}"}
        subprocess.run(["sh", "-c", RESTORE_SCRIPT, "nomacook-home", str(page.pid), "100"], env=env, timeout=15,
                       check=True)
        self.assertGreaterEqual(time.monotonic() - begin, 2.4)
        self.assertEqual(stamp.read_text().strip(), "start launcher.service")

    def test_restore_script_gives_up_while_page_still_alive(self) -> None:
        # 等页面超时（这里只等 3 次 × 0.2 秒）后再查一次，页面还在：放弃这次拉首页。
        import subprocess
        import tempfile

        tools = Path(tempfile.mkdtemp())
        stamp = tools / "started"
        (tools / "systemctl").write_text(f"#!/bin/sh\necho \"$@\" > {stamp}\n")
        (tools / "systemctl").chmod(0o755)
        page = subprocess.Popen([sys.executable, "-c", "import time; time.sleep(10)"])
        self.addCleanup(lambda: (page.kill(), page.wait()))
        env = {**os.environ, "PATH": f"{tools}:{os.environ['PATH']}"}
        subprocess.run(["sh", "-c", RESTORE_SCRIPT, "nomacook-home", str(page.pid), "3"], env=env, timeout=8)
        self.assertFalse(stamp.exists())

    def test_no_restore_unless_this_instance_killed_daemon(self) -> None:
        # 首页可能是别的前台应用让它停下的：没杀过它就不拉。
        system = FakeSystem(self.base, cgroup=ROOT_CGROUP)
        home = system.home()
        home.leave_launcher()
        home.restore()
        self.assertEqual(system.calls, [])

    def test_disabled_off_linux(self) -> None:
        home = Home(enabled=False, run=lambda *a, **k: self.fail("不该调用"), popen=lambda *a, **k: self.fail("不该调用"))
        home.leave_launcher()
        home.restore()


class AppHomeTest(Fixture):
    def run_app(self, system: FakeSystem, frames: int = 20_000) -> tuple[App, FakeDevice, list]:
        device = FakeDevice(frames=frames)
        harness = Harness(self.paths, term_wait=0.5, guard=False)
        order: list = []
        real_start = harness.start

        def start() -> None:
            order.append("harness")
            real_start()

        harness.start = start  # type: ignore[method-assign]
        home = system.home()
        real_close = device.close

        def close() -> None:
            system.calls.append("device.close")
            real_close()

        device.close = close  # type: ignore[method-assign]
        real_leave = home.leave_launcher

        def leave() -> None:
            order.append("leave")
            real_leave()

        home.leave_launcher = leave  # type: ignore[method-assign]
        app = App(device, self.paths, harness=harness, link=FakeLink(SESSION), home=home,
                  sleep=lambda _s: time.sleep(0.005))
        device.until = lambda: (app.harness_started and app.controller.voice.link == "ready" and device.shown > 3) or (
            app.controller.notice is not None and device.shown > 2
        )
        app.run()
        return app, device, order

    def test_leaves_launcher_before_harness_and_restores_home_on_exit(self) -> None:
        system = FakeSystem(self.base)
        app, device, order = self.run_app(system)
        self.assertEqual(order[:2], ["leave", "harness"])
        self.assertIn(("pkill", "-9", "-f", "launcher_daemon"), system.calls)
        # 首页拉起是最后一步：busy 已归还、屏幕已关。
        # 拉首页是最后一步：在关屏之后、busy 已归还。
        self.assertEqual(system.calls[-1], RESTORE)
        self.assertLess(system.calls.index("device.close"), system.calls.index(RESTORE))
        self.assertFalse(Path(self.paths.busy).exists())
        self.assertFalse(device.is_open)

    def restores(self, system: FakeSystem) -> int:
        return system.calls.count(RESTORE)

    def test_move_failure_shows_notice_and_does_not_start(self) -> None:
        system = FakeSystem(self.base, writable=False)
        app, device, order = self.run_app(system, frames=50)
        self.assertEqual(order, ["leave"])
        self.assertEqual(self.starts(), 0)
        self.assertNotIn(("pkill", "-9", "-f", "launcher_daemon"), system.calls)
        self.assertIn("没能脱离首页", "\n".join(c.all_text() for c in device.canvases))
        self.assertFalse(Path(self.paths.busy).exists())
        self.assertFalse(Path(self.paths.owner).exists())
        self.assertEqual(self.restores(system), 0)

    def test_refused_because_device_busy_does_not_start_home(self) -> None:
        # 首页 O5 正在运行并持有 busy（首页服务被它停下）：本实例被拒绝，不拉首页。
        Path(self.paths.busy).write_text(str(os.getppid()))
        system = FakeSystem(self.base)
        self.run_app(system, frames=50)
        self.assertEqual(self.starts(), 0)
        self.assertEqual(self.restores(system), 0)

    def test_refused_because_already_running_does_not_start_home(self) -> None:
        lock = hold_lock(self.paths.lock)
        self.addCleanup(os.close, lock)
        system = FakeSystem(self.base)
        self.run_app(system, frames=50)
        self.assertEqual(self.starts(), 0)
        self.assertEqual(self.restores(system), 0)

    def test_restore_once_after_leaving(self) -> None:
        system = FakeSystem(self.base)
        self.run_app(system)
        self.assertEqual(self.restores(system), 1)

    def starts(self) -> int:
        path = Path(self.paths.app_dir) / "starts.log"
        return path.read_text().count("start") if path.exists() else 0


if __name__ == "__main__":
    unittest.main()
