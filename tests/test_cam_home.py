"""从首页打开时脱离 launcher.service，退出时把首页拉回来。

板上实测（e6a85f4）：NomaCook 留在 launcher.service 的 cgroup 里，Harness 1.1.13 自己逃逸后
pkill -9 launcher_daemon，systemd 清理整个 cgroup 把 NomaCook 一起杀了，屏幕黑、首页不回来。
这里模拟 /proc/self/cgroup、/sys/fs/cgroup/cgroup.procs 和 systemctl/pkill。
"""

from __future__ import annotations

import sys
import time
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT / "cam_app"))
sys.path.insert(0, str(ROOT / "tests"))

from nomacook_page.harness import Harness, Notice  # noqa: E402
from nomacook_page.home import Home  # noqa: E402
from nomacook_page.runner import App  # noqa: E402
from test_cam_harness import SESSION, FakeDevice, FakeLink, Fixture  # noqa: E402

LAUNCHER_CGROUP = "0::/system.slice/launcher.service\n"
ROOT_CGROUP = "0::/\n"


class FakeSystem:
    """记下 NomaCook 对系统做的事：写 cgroup.procs、setsid、pkill、systemctl。"""

    def __init__(self, base: Path, cgroup: str = LAUNCHER_CGROUP, writable: bool = True,
                 moves: bool = True, active: bool = False) -> None:
        self.base = base
        self.self_cgroup = base / "self_cgroup"
        self.self_cgroup.write_text(cgroup)
        self.procs = base / "cgroup.procs"
        if writable:
            self.procs.write_text("")
        else:
            self.procs.mkdir()  # 写入会失败
        self.moves = moves
        self.active = active
        self.calls: list = []

    def write_procs(self, path: str, text: str) -> None:
        with open(path, "w") as file:
            file.write(text)
        self.calls.append(("cgroup.procs", text))
        if self.moves:
            self.self_cgroup.write_text(ROOT_CGROUP)

    def run(self, args: list[str], **_kwargs):  # noqa: ANN003, ANN201
        self.calls.append(tuple(args))

        class Done:
            returncode = 0 if args[0] == "pkill" or self.active else 3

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

    def test_still_inside_after_write_never_kills_daemon(self) -> None:
        system = FakeSystem(self.base, moves=False)
        home = system.home()
        with self.assertRaises(Notice):
            home.leave_launcher()
        self.assertNotIn(("pkill", "-9", "-f", "launcher_daemon"), system.calls)

    def test_setsid_failure_is_ignored(self) -> None:
        system = FakeSystem(self.base)

        def setsid() -> None:
            raise PermissionError

        system.setsid = setsid  # type: ignore[method-assign]
        home = system.home()
        home.leave_launcher()
        self.assertTrue(home.killed_daemon)

    def test_restore_after_killing_daemon_runs_in_background(self) -> None:
        system = FakeSystem(self.base, active=True)
        home = system.home()
        home.leave_launcher()
        home.restore()
        self.assertEqual(system.calls[-1], ("popen", "systemctl", "start", "launcher.service"))
        self.assertTrue(system.popen_kwargs["start_new_session"])

    def test_restore_when_home_not_running(self) -> None:
        system = FakeSystem(self.base, cgroup=ROOT_CGROUP, active=False)
        system.home().restore()
        self.assertEqual(system.calls[-1], ("popen", "systemctl", "start", "launcher.service"))

    def test_no_restore_when_home_running_and_not_killed(self) -> None:
        system = FakeSystem(self.base, cgroup=ROOT_CGROUP, active=True)
        system.home().restore()
        self.assertNotIn(("popen", "systemctl", "start", "launcher.service"), system.calls)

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
        self.assertEqual(system.calls[-1], ("popen", "systemctl", "start", "launcher.service"))
        self.assertFalse(Path(self.paths.busy).exists())
        self.assertFalse(device.is_open)

    def test_move_failure_shows_notice_and_does_not_start(self) -> None:
        system = FakeSystem(self.base, writable=False, active=True)
        app, device, order = self.run_app(system, frames=50)
        self.assertEqual(order, ["leave"])
        self.assertEqual(self.starts(), 0)
        self.assertNotIn(("pkill", "-9", "-f", "launcher_daemon"), system.calls)
        self.assertIn("没能脱离首页", "\n".join(c.all_text() for c in device.canvases))
        self.assertFalse(Path(self.paths.busy).exists())
        self.assertFalse(Path(self.paths.owner).exists())
        # 首页还在运行，没杀过它：不用拉起。
        self.assertNotIn(("popen", "systemctl", "start", "launcher.service"), system.calls)

    def test_home_restored_after_startup_notice_when_home_missing(self) -> None:
        # SSH 里打开（强杀后首页已不在），启动检查不通过：退出时也把首页拉回来。
        Path(self.paths.binding).unlink()
        system = FakeSystem(self.base, cgroup=ROOT_CGROUP, active=False)
        app, device, order = self.run_app(system, frames=50)
        self.assertEqual(self.starts(), 0)
        self.assertEqual(system.calls[-1], ("popen", "systemctl", "start", "launcher.service"))

    def starts(self) -> int:
        path = Path(self.paths.app_dir) / "starts.log"
        return path.read_text().count("start") if path.exists() else 0


if __name__ == "__main__":
    unittest.main()
