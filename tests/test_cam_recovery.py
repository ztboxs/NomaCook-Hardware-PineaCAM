"""页面被强杀后的启动恢复、清理没收干净、启动小程序。

原则：证据不足就不杀、不删，提示重启板子。电脑上没有 /proc：按 Linux 的语义把真实进程写进
模拟的 /proc（启动时间、进程组、会话、命令行、开机编号），进程是否存活用真实的 kill(pid, 0)
判断。页面被 SIGKILL 后，Linux 内核按 PR_SET_PDEATHSIG 给 Harness 发 SIGTERM，这里由测试补发。
"""

from __future__ import annotations

import json
import re
import math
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

from nomacook_page import launch, preview  # noqa: E402
from nomacook_page.harness import Harness, Notice  # noqa: E402
from nomacook_page.home import Home  # noqa: E402
from nomacook_page.owner import hold_lock, recover  # noqa: E402
from nomacook_page import runner as runner_module  # noqa: E402
from nomacook_page.runner import App  # noqa: E402
from test_cam_harness import SESSION, FakeDevice, FakeLink, Fixture, _gone, _kill_quietly, write_proc  # noqa: E402

PAGE = textwrap.dedent(
    """\
    import json, os, subprocess, sys, time
    from pathlib import Path
    sys.path[:0] = [{cam_app!r}, {tests!r}]
    from nomacook_page.harness import Harness, Paths
    from nomacook_page.home import Home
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
    harness.TRACK_EVERY = 0.1
    App(FakeDevice(frames=10**9), paths, harness=harness, link=FakeLink(SESSION), home=Home(enabled=False),
        sleep=lambda _s: time.sleep(0.01)).run()
    """
)
SLEEP = [sys.executable, "-c", "import time; time.sleep(30)"]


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

    def sleeper(self, **kwargs) -> subprocess.Popen:  # noqa: ANN003
        process = subprocess.Popen(SLEEP, **kwargs)
        self.addCleanup(lambda: (process.kill(), process.wait()))
        return process

    def record(self, **values) -> dict:  # noqa: ANN003
        data = {
            "boot": "boot-a",
            "page": [999_101, "7000"],
            "busy": "999101",
            "log_inode": None,
            "harness": None,
            "procs": [],
            **values,
        }
        Path(self.paths.owner).write_text(json.dumps(data))
        return data

    def signals(self):  # noqa: ANN201
        """拦下所有真正的信号（只放行 kill(pid, 0) 存活检查），记下发给了谁。"""
        sent: list = []
        real = os.kill

        def kill(pid: int, sig: int) -> None:
            if sig == 0:
                real(pid, sig)
            else:
                sent.append((pid, sig))

        return sent, mock.patch("os.kill", kill)

    def refuses(self, title: str = "上次没有正常退出") -> None:
        with self.assertRaises(Notice) as caught:
            recover(self.paths, 0.2, 0.2)
        self.assertEqual(caught.exception.title, title)

    def run_app(self, device: FakeDevice | None = None) -> tuple[App, FakeDevice]:
        device = device or FakeDevice(frames=20_000)
        self.link = FakeLink(SESSION)
        app = App(device, self.paths, harness=Harness(self.paths, term_wait=0.5, guard=False), link=self.link,
                  home=Home(enabled=False), sleep=lambda _s: time.sleep(0.005))
        app.harness.GONE_WAIT = 0.5
        if device.until is None:
            device.until = lambda: (app.harness_started and app.controller.voice.link == "ready" and device.turns > 3) or (
                app.controller.notice is not None and device.turns > 2
            )
        app.run()
        return app, device

    def run_quietly(self, device: FakeDevice | None = None) -> tuple[FakeDevice, str]:
        import contextlib
        import io

        err = io.StringIO()
        with contextlib.redirect_stderr(err):
            _, device = self.run_app(device or FakeDevice(frames=60))
        return device, err.getvalue()

    def texts(self, device: FakeDevice) -> str:
        return "\n".join(c.all_text() for c in device.canvases)


class ForcedKillTest(Case):
    """页面被 SIGKILL：finally 不会执行，下次打开时由启动恢复按记录核实后收尾。"""

    def kill_page(self, mode: str, helper_in_record: bool = False) -> tuple[int, int]:
        self.mode(mode)
        script = Path(self.paths.app_dir).parent / "page.py"
        script.write_text(PAGE.format(cam_app=str(ROOT / "cam_app"), tests=str(ROOT / "tests")))
        config = Path(self.paths.app_dir).parent / "paths.json"
        config.write_text(json.dumps({key: getattr(self.paths, key) for key in self.paths.__dataclass_fields__}))
        page = subprocess.Popen([sys.executable, str(script), str(config)])
        self.addCleanup(_kill_quietly, page.pid)

        def harness_pid() -> int | None:
            try:
                root = json.loads(Path(self.paths.owner).read_text()).get("harness")
            except (OSError, ValueError):
                return None
            return root[0] if root else None

        self.wait_for(lambda: harness_pid() is not None)
        harness = harness_pid()
        assert harness is not None
        self.addCleanup(_kill_quietly, harness)
        self.wait_for(lambda: Path(self.paths.log).exists() and "Ready" in Path(self.paths.log).read_text())
        if mode == "stubborn_helper":
            helper_file = Path(self.paths.app_dir) / "helper.pid"
            self.wait_for(lambda: helper_file.exists() and helper_file.read_text())
            self.helper = int(helper_file.read_text())
            self.addCleanup(_kill_quietly, self.helper)
            if helper_in_record:
                # Linux 上内核自己有：页面活着时写进模拟的 /proc，页面跟踪到它并写进记录。
                write_proc(self.proc, self.helper, "python3", harness, 7002, group=harness, session=harness)
                self.wait_for(lambda: self.helper in [e[0] for e in json.loads(Path(self.paths.owner).read_text())["procs"]])
        page.kill()
        page.wait()
        if mode == "stubborn_helper" and not helper_in_record:
            # 页面死后才看到的辅助进程：记录里没有它。
            write_proc(self.proc, self.helper, "python3", 1, 7002, group=harness, session=harness)
        # Linux：PR_SET_PDEATHSIG 让内核给 Harness 发 SIGTERM。
        os.kill(harness, signal.SIGTERM)
        self.assertEqual(Path(self.paths.busy).read_text(), str(page.pid))
        return page.pid, harness

    def test_reopen_after_kill_when_harness_exited(self) -> None:
        _, harness = self.kill_page("normal")
        self.assertTrue(_gone(harness))
        self.assertTrue(Path(self.paths.log).exists())  # 被强杀的页面来不及删
        app, device = self.run_app()
        self.assertNotIn("重启板子", self.texts(device))
        self.assertEqual(self.starts(), 2)
        self.assertFalse(Path(self.paths.busy).exists())
        self.assertFalse(Path(self.paths.owner).exists())
        self.assertFalse(Path(self.paths.log).exists())

    def test_reopen_after_kill_when_recorded_processes_ignore_term(self) -> None:
        _, harness = self.kill_page("stubborn_helper", helper_in_record=True)
        time.sleep(0.6)
        self.assertFalse(_gone(harness, timeout=0.1), "假 Harness 应该不理 SIGTERM")
        self.mode("normal")
        app, device = self.run_app()
        self.assertTrue(_gone(harness, timeout=0.5))
        self.assertTrue(_gone(self.helper, timeout=0.5))
        self.assertNotIn("重启板子", self.texts(device))
        self.assertEqual(self.starts(), 2)
        self.assertFalse(Path(self.paths.busy).exists())
        self.assertFalse(Path(self.paths.owner).exists())

    def test_unrecorded_helper_left_after_harness_died_blocks_start(self) -> None:
        # 第 3 轮阻塞 1：Harness 已退出，只剩记录里没有的辅助进程（组号、会话号仍是旧 Harness）。
        _, harness = self.kill_page("stubborn_helper")
        _kill_quietly(harness)
        self.assertTrue(_gone(harness))
        self.mode("normal")
        app, device = self.run_app()
        self.assertIn("请重启板子", self.texts(device))
        self.assertEqual(self.starts(), 1)
        self.assertFalse(_gone(self.helper, timeout=0.1))  # 没有凭组号去杀
        self.assertTrue(Path(self.paths.busy).exists())
        self.assertTrue(Path(self.paths.owner).exists())


class RecoverRulesTest(Case):
    """只在两种能核实的情况下自动恢复，其他一律不动手。"""

    def test_dead_page_busy_is_cleared(self) -> None:
        Path(self.paths.busy).write_text("999101")
        self.record()
        recover(self.paths, 0.2, 0.2)
        self.assertFalse(Path(self.paths.busy).exists())
        self.assertFalse(Path(self.paths.owner).exists())

    def test_other_app_busy_without_record_is_kept(self) -> None:
        Path(self.paths.busy).write_text("999101")
        self.refuses("摄像头或麦克风被占用")
        self.assertEqual(Path(self.paths.busy).read_text(), "999101")

    def test_busy_not_matching_record_page_is_kept(self) -> None:
        # busy 和记录里的 busy 一致，但不是记录里页面的进程号：对不上就不删。
        Path(self.paths.busy).write_text("999102")
        self.record(busy="999102")
        self.refuses("摄像头或麦克风被占用")
        self.assertEqual(Path(self.paths.busy).read_text(), "999102")
        self.assertTrue(Path(self.paths.owner).exists())

    def test_busy_pid_reused_by_live_process_is_kept(self) -> None:
        live = self.sleeper().pid
        Path(self.paths.busy).write_text(str(live))
        self.record(page=[live, "7000"], busy=str(live))
        self.refuses("摄像头或麦克风被占用")
        self.assertEqual(Path(self.paths.busy).read_text(), str(live))

    def home_o5(self) -> subprocess.Popen:
        home = self.sleeper(start_new_session=True)
        write_proc(self.proc, home.pid, "o5-harness-rs", 1, 8000, group=home.pid, session=home.pid,
                   cmdline=["./o5-harness-rs", "--config", "/root/o5_config.json"])
        return home

    def test_missing_boot_in_record_touches_nothing(self) -> None:
        home = self.home_o5()
        Path(self.paths.busy).write_text("999101")
        record = self.record(harness=[home.pid, "8000", "./o5-harness-rs\0--config\0/root/o5_config.json\0"])
        del record["boot"]
        Path(self.paths.owner).write_text(json.dumps(record))
        sent, patch = self.signals()
        with patch:
            self.refuses()
        self.assertEqual(sent, [])
        self.assertTrue(Path(self.paths.busy).exists())
        self.assertTrue(Path(self.paths.owner).exists())

    def test_unreadable_current_boot_touches_nothing(self) -> None:
        (self.proc / "sys" / "kernel" / "random" / "boot_id").unlink()
        Path(self.paths.busy).write_text("999101")
        self.record()
        self.refuses()
        self.assertTrue(Path(self.paths.busy).exists())

    def test_previous_boot_busy_now_held_by_live_process_is_kept(self) -> None:
        # 第 4 轮阻塞 1：换了一次开机，首页 O5 复用了旧页面的进程号，并新写了 busy。
        live = self.sleeper().pid
        Path(self.paths.busy).write_text(str(live))
        self.record(boot="boot-old", page=[live, "7000"], busy=str(live))
        self.refuses("摄像头或麦克风被占用")
        self.assertEqual(Path(self.paths.busy).read_text(), str(live))

    def test_previous_boot_clears_without_signals(self) -> None:
        # 上次开机的记录：记录里的进程号和启动时间碰巧又对上了首页 O5，也不发信号。
        home = self.home_o5()
        Path(self.paths.busy).write_text("999101")
        self.record(boot="boot-old", harness=[home.pid, "8000", "./o5-harness-rs\0--config\0/root/o5_config.json\0"])
        sent, patch = self.signals()
        with patch:
            recover(self.paths, 0.2, 0.2)
        self.assertEqual(sent, [])
        self.assertIsNone(home.poll())
        self.assertFalse(Path(self.paths.busy).exists())
        self.assertFalse(Path(self.paths.owner).exists())

    def test_recorded_process_now_using_home_config_is_not_signalled(self) -> None:
        home = self.home_o5()
        self.record(harness=[home.pid, "8000", f"./o5-harness-rs\0--config\0{self.paths.config}\0"])
        sent, patch = self.signals()
        with patch:
            self.refuses()
        self.assertEqual(sent, [])

    def test_recorded_harness_without_our_config_is_not_signalled(self) -> None:
        other = self.sleeper(start_new_session=True)
        write_proc(self.proc, other.pid, "o5-harness-rs", 1, 8002, group=other.pid, session=other.pid,
                   cmdline=["./o5-harness-rs", "--headless"])
        self.record(harness=[other.pid, "8002", "./o5-harness-rs\0--headless\0"])
        sent, patch = self.signals()
        with patch:
            self.refuses()
        self.assertEqual(sent, [])

    def test_reused_group_number_is_not_signalled(self) -> None:
        # 旧 Harness 已死，它的进程号被一个新程序拿去当了组长：不是我们的，不杀，提示重启。
        stranger = self.sleeper(start_new_session=True)
        write_proc(self.proc, stranger.pid, "python3", 1, 8003, group=stranger.pid, session=stranger.pid)
        cmd = f"./o5-harness-rs\0--headless\0--config\0{self.paths.config}\0"
        self.record(harness=[stranger.pid, "7001", cmd])
        sent, patch = self.signals()
        with patch:
            self.refuses()
        self.assertEqual(sent, [])
        self.assertIsNone(stranger.poll())

    def test_leftover_that_cannot_be_killed_blocks_start(self) -> None:
        leftover = self.sleeper(start_new_session=True)
        args = ["./o5-harness-rs", "--headless", "--config", self.paths.config]
        write_proc(self.proc, leftover.pid, "o5-harness-rs", 1, 8001, group=leftover.pid, session=leftover.pid,
                   cmdline=args)
        Path(self.paths.busy).write_text("999101")
        self.record(harness=[leftover.pid, "8001", "\0".join(args) + "\0"])
        real_kill = os.kill

        def kill(pid: int, sig: int) -> None:
            if pid == leftover.pid and sig != 0:
                raise PermissionError
            real_kill(pid, sig)

        with mock.patch("os.kill", kill):
            self.refuses()
        self.assertIsNone(leftover.poll())
        self.assertEqual(Path(self.paths.busy).read_text(), "999101")
        self.assertTrue(Path(self.paths.owner).exists())

    def test_log_without_inode_is_kept(self) -> None:
        # 记录先于日志写入，log_inode 为空：同名日志可能是别人的，不删。
        Path(self.paths.log).write_text("别的实例的日志\n")
        self.record(boot="boot-old")
        recover(self.paths, 0.2, 0.2)
        self.assertTrue(Path(self.paths.log).exists())

    def test_log_with_matching_inode_is_removed(self) -> None:
        Path(self.paths.log).write_text("上次的口播\n")
        self.record(log_inode=os.stat(self.paths.log).st_ino)
        recover(self.paths, 0.2, 0.2)
        self.assertFalse(Path(self.paths.log).exists())


class LockTest(Case):
    """运行锁：已有 NomaCook 在运行时，新实例什么都不动。"""

    def test_second_instance_touches_nothing(self) -> None:
        # 第 3 轮阻塞 2 的交错：B 已持锁、写了记录和 busy、启动了 Harness。
        other = self.sleeper(start_new_session=True)
        args = ["./o5-harness-rs", "--headless", "--config", self.paths.config]
        write_proc(self.proc, other.pid, "o5-harness-rs", 1, 8100, group=other.pid, session=other.pid, cmdline=args)
        lock = hold_lock(self.paths.lock)
        self.addCleanup(os.close, lock)
        Path(self.paths.busy).write_text("999101")
        self.record(harness=[other.pid, "8100", "\0".join(args) + "\0"])
        before = Path(self.paths.owner).read_text()
        # B 正在录屏：交接目录里有最新一帧，还有刚挪开、没删完的一个。
        room = Path(self.paths.record_room)
        frames = [room / "frame", room.with_name(room.name + ".1-2.old") / "frame"]
        for frame in frames:
            frame.parent.mkdir(mode=0o700)
            frame.write_bytes(b"picture")
        sent, patch = self.signals()
        with patch:
            device, err = self.run_quietly()
        self.assertEqual([frame.exists() and frame.read_bytes() for frame in frames], [b"picture"] * 2)
        self.assertIn("NomaCook 已经在运行", err)
        self.assertEqual(device.opened, 0)
        self.assertEqual(sent, [])
        self.assertEqual(self.starts(), 0)
        self.assertEqual(Path(self.paths.busy).read_text(), "999101")
        self.assertEqual(Path(self.paths.owner).read_text(), before)

    def test_lock_error_other_than_contention(self) -> None:
        # 只有锁被占才提示已在运行；锁文件出错提示无法取得运行锁。
        Path(self.paths.lock).mkdir()
        with self.assertRaises(Notice) as caught:
            hold_lock(self.paths.lock)
        self.assertEqual(caught.exception.title, "无法取得运行锁")
        Path(self.paths.lock).rmdir()
        import errno
        import fcntl

        with mock.patch.object(fcntl, "flock", side_effect=OSError(errno.EIO, "io")), self.assertRaises(Notice) as caught:
            hold_lock(self.paths.lock)
        self.assertEqual(caught.exception.title, "无法取得运行锁")

    def test_lock_error_does_not_open_screen(self) -> None:
        # 第 6 轮建议 1：没拿到运行锁就还没查过谁占着屏幕（可能是前台的 O5）：不开屏，只写 stderr。
        Path(self.paths.busy).write_text("999101")
        Path(self.paths.lock).mkdir()
        device, err = self.run_quietly()
        self.assertEqual(device.opened, 0)
        self.assertIn("无法取得运行锁", err)
        self.assertEqual(self.starts(), 0)
        self.assertEqual(Path(self.paths.busy).read_text(), "999101")

    def test_lock_released_on_exit(self) -> None:
        self.run_app()
        os.close(hold_lock(self.paths.lock))


class OwnershipTest(Case):
    """第 3 轮阻塞 3：只有本实例写过的记录才由本实例删除；busy 没删掉就留着记录。"""

    def test_busy_release_failure_keeps_record(self) -> None:
        real_unlink = Path.unlink

        def unlink(path, *args, **kwargs):  # noqa: ANN001, ANN002, ANN003, ANN202
            if str(path) == self.paths.busy:
                raise PermissionError
            return real_unlink(path, *args, **kwargs)

        with mock.patch.object(Path, "unlink", unlink):
            self.run_app()
        self.assertTrue(Path(self.paths.busy).exists())
        record = json.loads(Path(self.paths.owner).read_text())
        self.assertEqual(record["busy"], str(os.getpid()))
        # 下次打开：本页面已不在（测试里换个进程号模拟），记录能核实，恢复删掉 busy。
        record["page"][0] = 999_501
        record["busy"] = "999501"
        Path(self.paths.owner).write_text(json.dumps(record))
        Path(self.paths.busy).write_text("999501")
        recover(self.paths, 0.2, 0.2)
        self.assertFalse(Path(self.paths.busy).exists())

    def test_remove_checks_full_identity(self) -> None:
        from nomacook_page.owner import OwnerRecord

        mine = OwnerRecord(self.paths)
        mine.write("1")
        # 记录文件已换成同一进程号、不同启动时间的另一份：不是本实例写的，不删。
        other = {**mine.data, "page": [os.getpid(), "other-start"]}
        Path(self.paths.owner).write_text(json.dumps(other))
        mine.remove()
        self.assertTrue(Path(self.paths.owner).exists())

    def test_large_record_is_read_back_and_recovered(self) -> None:
        # 第 4 轮阻塞 2：已有的超过 64 KiB 的记录（大量已退出的辅助进程）也能读回并恢复。
        Path(self.paths.busy).write_text("999101")
        cmd = "aplay\0-q\0-t\0raw\0-f\0S16_LE\0-r\x0016000\0-c\x001\0" + "x" * 80 + "\0"
        self.record(procs=[[900_000 + i, str(9000 + i), cmd] for i in range(600)])
        self.assertGreater(Path(self.paths.owner).stat().st_size, 64 * 1024)
        recover(self.paths, 0.2, 0.2)
        self.assertFalse(Path(self.paths.busy).exists())
        self.assertFalse(Path(self.paths.owner).exists())

    def test_large_record_is_removed_on_exit(self) -> None:
        from nomacook_page.owner import OwnerRecord

        mine = OwnerRecord(self.paths)
        mine.write("1")
        mine.update(procs=[[900_000 + i, "1", "y" * 200] for i in range(600)])
        mine.remove()
        self.assertFalse(Path(self.paths.owner).exists())

    def test_track_keeps_only_live_helpers(self) -> None:
        # 打断后重建 aplay：每次只留一个。记录里只保留还活着的。
        harness = Harness(self.paths, guard=False)
        harness.TRACK_EVERY = 0.0
        harness.start()
        self.addCleanup(harness.stop)
        root = harness.process.pid
        write_proc(self.proc, root, "o5-harness-rs", os.getpid(), 9100, group=root, session=root)
        harness.identity = "9100"
        last = None
        for i in range(5):
            helper = subprocess.Popen(SLEEP)
            write_proc(self.proc, helper.pid, "aplay", root, 9200 + i, group=root, session=root,
                       cmdline=["aplay", "-q"])
            harness.track()
            if last is not None:
                last.kill()
                last.wait()
            last = helper
        harness.track()
        self.addCleanup(lambda: (last.kill(), last.wait()))
        self.assertEqual([entry[0] for entry in harness.record()[1]], [last.pid])

    def test_track_follows_exec_of_tracked_helper(self) -> None:
        # nice 换成 python3、launch.py 换成官方 feeder：进程号和启动时间不变，命令行变了。
        # 记录要跟着更新，否则恢复时核对命令行对不上，只能提示重启。
        harness = Harness(self.paths, guard=False)
        harness.TRACK_EVERY = 0.0
        harness.start()
        self.addCleanup(harness.stop)
        root = harness.process.pid
        write_proc(self.proc, root, "o5-harness-rs", os.getpid(), 9100, group=root, session=root)
        harness.identity = "9100"
        helper = subprocess.Popen(SLEEP)
        self.addCleanup(lambda: (helper.kill(), helper.wait()))
        write_proc(self.proc, helper.pid, "nice", root, 9300, group=root, session=root,
                   cmdline=["nice", "-n", "5", "python3", "/maixapp/apps/nomacook/nomacook_page/feeder.py"])
        harness.track()
        harness.changed = False
        feeder_cmd = ["python3", "/maixapp/apps/nomacook/nomacook_page/feeder.py", "512", "384"]
        write_proc(self.proc, helper.pid, "python3", root, 9300, group=root, session=root, cmdline=feeder_cmd)
        harness.track()
        self.assertTrue(harness.changed)
        self.assertEqual(harness.record()[1], [[helper.pid, "9300", "\0".join(feeder_cmd) + "\0"]])

    def test_refused_page_leaves_old_record(self) -> None:
        # 新页面复用了旧页面的进程号（启动时间不同），被拒绝启动：不删旧记录。
        live = self.sleeper().pid
        Path(self.paths.busy).write_text(str(live))
        self.record(page=[os.getpid(), "1"], busy=str(live))
        before = Path(self.paths.owner).read_text()
        app, device = self.run_app(FakeDevice(frames=60))
        self.assertEqual(self.starts(), 0)
        self.assertEqual(Path(self.paths.owner).read_text(), before)


class SkippedToolTest(Case):
    def test_tool_the_harness_skipped_is_written_to_last_run_log(self) -> None:
        for mode, times in (("skipped", 1), ("normal", 0)):
            with self.subTest(mode):
                self.mode(mode)
                device, err = self.run_quietly(FakeDevice(frames=20_000))
                self.assertEqual(err.count("有工具没有加载"), times)
                self.assertEqual(err.count("tools.custom.http[5]: timeoutSeconds 或 maxResultChars 超出范围"), times)
                self.assertTrue(device.opened)
                self.assertNotIn("没有加载", self.texts(device))


class OccupiedTest(Case):
    """别的应用占着设备而拒绝启动：不开屏（屏幕可能正被它用着），只往 stderr 写一行，正常退出。"""

    def test_home_o5_running_does_not_open_screen(self) -> None:
        o5 = self.sleeper(start_new_session=True)
        write_proc(self.proc, o5.pid, "o5-harness-rs", 1, 8000, group=o5.pid, session=o5.pid,
                   cmdline=["./o5-harness-rs", "--config", "/root/o5_config.json"])
        device, err = self.run_quietly()
        self.assertEqual(device.opened, 0)
        self.assertIn("请先退出 O5 Harness", err)
        self.assertEqual(self.starts(), 0)
        self.assertFalse(Path(self.paths.busy).exists())
        self.assertIsNone(o5.poll())

    def test_busy_of_other_app_does_not_open_screen(self) -> None:
        Path(self.paths.busy).write_text("999101")
        device, err = self.run_quietly()
        self.assertEqual(device.opened, 0)
        self.assertIn("摄像头或麦克风被占用", err)
        self.assertEqual(Path(self.paths.busy).read_text(), "999101")

    def test_other_nomacook_does_not_open_screen(self) -> None:
        lock = hold_lock(self.paths.lock)
        self.addCleanup(os.close, lock)
        device, err = self.run_quietly()
        self.assertEqual(device.opened, 0)
        self.assertIn("NomaCook 已经在运行", err)

    def test_own_notice_still_shows_on_screen(self) -> None:
        # 屏幕归自己（没人占着）时照旧显示提示页。
        Path(self.paths.binding).unlink()
        device, err = self.run_quietly()
        self.assertEqual(device.opened, 1)
        self.assertIn("请先在 O5 Harness 里扫码绑定", self.texts(device))

    def test_open_failure_on_notice_exits_cleanly(self) -> None:
        Path(self.paths.binding).unlink()
        device = FakeDevice(frames=60)

        def broken_open() -> None:
            raise RuntimeError("Open display failed")

        device.open = broken_open  # type: ignore[method-assign]
        device, err = self.run_quietly(device)  # 不抛异常
        self.assertIn("屏幕", err)
        self.assertIn("请先在 O5 Harness 里扫码绑定", err)

    def test_open_failure_after_camera_start_cleans_up(self) -> None:
        device = FakeDevice(frames=60)

        def broken_open() -> None:
            raise RuntimeError("Open display failed")

        device.open = broken_open  # type: ignore[method-assign]
        device, err = self.run_quietly(device)
        self.assertIn("屏幕", err)
        self.assertEqual(self.starts(), 0)  # 直接收尾，不启动语音
        self.assertFalse(Path(self.paths.busy).exists())
        self.assertFalse(Path(self.paths.owner).exists())
        self.assertFalse(Path(self.paths.log).exists())

    def test_open_failure_when_camera_is_opened_again_goes_straight_to_cleanup(self) -> None:
        # 摄像头停过，启动语音前重开它，第二次开屏失败：不再取画布画图，不启动语音，直接收尾。
        import contextlib
        import io

        (Path(self.paths.app_dir) / "camera_mode").write_text("crash")
        device = FakeDevice(frames=20_000)
        link = FakeLink({**SESSION, "active": False, "session": None})
        app = App(device, self.paths, harness=Harness(self.paths, term_wait=0.5, guard=False),
                  link=link, home=Home(enabled=False), sleep=lambda _s: time.sleep(0.005))
        failed_at: list[int] = []
        real_open = device.open

        def open_() -> None:
            if device.opened:
                failed_at.append(len(device.canvases))
                raise RuntimeError("Open display failed")
            real_open()

        def until() -> bool:
            if app.camera_down and device.turns > 3:
                link.status = SESSION
            return False

        device.open = open_  # type: ignore[method-assign]
        device.until = until
        with contextlib.redirect_stderr(io.StringIO()):
            app.run()
        self.assertEqual(failed_at, [len(device.canvases)])  # 失败之后没有再取画布
        self.assertGreater(device.frames, 0)
        self.assertEqual(self.starts(), 0)
        self.assertEqual(len(self.cameras()), 2)
        self.assertFalse(Path(self.paths.busy).exists())

    def test_maix_device_partial_open_releases_display(self) -> None:
        from nomacook_page.maix_device import MaixDevice

        closed: list = []

        class Display:
            def close(self) -> None:
                closed.append("display")

        class Broken:
            def TouchScreen(self):  # noqa: ANN201, N802
                raise RuntimeError("touch failed")

        device = object.__new__(MaixDevice)
        device.display_mod = type("M", (), {"Display": Display})
        device.touch_mod = Broken()
        device.screen = device.touch = device.ui = None
        with self.assertRaises(RuntimeError):
            device.open()
        self.assertEqual(closed, ["display"])
        self.assertFalse(device.is_open)


class PreviewPageTest(Case):
    """取景画面：新画面推到底层，过期退回深色底；启动和退出都删掉内存文件，退出时底层也推黑。"""

    def app(self, device: FakeDevice, now: list[float]) -> App:
        app = App(device, self.paths, harness=Harness(self.paths, term_wait=0.5, guard=False), link=FakeLink(SESSION),
                  home=Home(enabled=False), clock=lambda: now[0], sleep=lambda _s: None)
        return app

    def test_new_frames_go_to_base_and_stale_falls_back_to_dark(self) -> None:
        now = [100.0]
        device = FakeDevice()
        app = self.app(device, now)
        device.open()
        app.frame()
        self.assertEqual(device.bases, [])  # 没有画面：底层保持打开屏幕时的深色底
        preview.write(self.paths.preview, preview.Frame(2, 1, 3, b"abcdef"))
        app.frame()
        first = len(device.bases)
        self.assertEqual(set(device.bases), {3})  # 界面第一次画出玻璃底时，同一张按它的位置再推一次
        app.frame()
        self.assertEqual(len(device.bases), first)  # 之后同一帧不重推
        device.bases = [3]
        preview.write(self.paths.preview, preview.Frame(2, 1, 6, b"ghijkl"))
        now[0] += 0.1
        app.frame()
        self.assertEqual(device.bases, [3, 6])
        now[0] += preview.STALE + 0.1
        app.frame()
        self.assertEqual(device.bases, [3, 6, (52, 54, 77)])  # feeder 停了：退回深色底
        self.assertGreater(device.shown, 0)  # 界面照常画

    def test_placement_page_knows_whether_picture_is_on_screen(self) -> None:
        # 摆放页靠画面对准：画面来了、断了、推不上屏，都马上重画，不等下一次定时刷新。
        now = [100.0]
        device = FakeDevice()
        app = self.app(device, now)
        waiting = {**SESSION, "session": {**SESSION["session"], "state": "not_started", "buttons": []}}
        app.link.status = waiting
        app.controller.voice.link, app.controller.voice.ever_ready = "ready", True
        device.open()

        def text() -> str:
            app.frame()
            return device.canvases[-1].all_text()

        self.assertIn("没有摄像头画面", text())
        preview.write(self.paths.preview, preview.Frame(2, 1, 3, b"abcdef"))
        self.assertIn("都要在画面里", text())
        now[0] += preview.STALE + 0.1
        app.next_frame = now[0] + 100  # 不靠定时刷新
        self.assertIn("没有摄像头画面", text())
        # 画面文件是好的，但底层推不上去：屏幕上仍是深色底，照样说没有画面。
        device.show_base = lambda *_args, **_kwargs: False  # type: ignore[method-assign]
        preview.write(self.paths.preview, preview.Frame(2, 1, 6, b"abcdef"))
        app.frame()
        app.next_frame = 0
        self.assertIn("没有摄像头画面", text())

    def test_single_layer_judges_picture_by_this_frame(self) -> None:
        # 单层：画面在取画布时才并进来。推的时候说行、这一帧却没并进来，就按没有画面画。
        now = [100.0]
        device = FakeDevice()
        device.single = True
        app = self.app(device, now)
        app.link.status = {**SESSION, "session": {**SESSION["session"], "state": "not_started", "buttons": []}}
        app.controller.voice.link, app.controller.voice.ever_ready = "ready", True
        real_canvas = device.canvas
        on_canvas = [False]

        def canvas():  # noqa: ANN202
            value = real_canvas()
            value.picture = on_canvas[0]
            return value

        device.canvas = canvas  # type: ignore[method-assign]
        device.open()
        preview.write(self.paths.preview, preview.Frame(2, 1, 3, b"abcdef"))
        app.frame()
        self.assertIn("没有摄像头画面", device.canvases[-1].all_text())
        on_canvas[0] = True
        preview.write(self.paths.preview, preview.Frame(2, 1, 6, b"abcdef"))
        now[0] += 0.6
        app.frame()
        self.assertIn("都要在画面里", device.canvases[-1].all_text())

    def test_no_base_frames_once_exiting(self) -> None:
        now = [100.0]
        device = FakeDevice()
        app = self.app(device, now)
        device.open()
        app.request_exit()
        preview.write(self.paths.preview, preview.Frame(2, 1, 3, b"abcdef"))
        app.frame()
        self.assertEqual(device.bases, [])

    def test_preview_removed_even_when_recovery_says_reboot(self) -> None:
        # 恢复核实不了、提示「请重启」：Harness 不启动，上次留下的画面也要删掉，不留在内存里等重启。
        Path(self.paths.preview).write_bytes(b"left over from a killed feeder")
        self.record(boot=None)  # 开机编号缺失：核实不了
        Path(self.paths.busy).write_text("999101")
        app, device = self.run_app(FakeDevice(frames=60))
        self.assertIsNotNone(app.controller.notice)
        self.assertEqual(self.starts(), 0)
        self.assertFalse(os.path.exists(self.paths.preview))

    def test_failed_show_is_redrawn_right_away(self) -> None:
        # 叠加层推不上去时设备退回单层并返回 False：这一帧作废，下一帧立刻按单层重画。
        now = [100.0]
        device = FakeDevice()
        results = [False]
        real = device.show

        def show(canvas):  # noqa: ANN001, ANN202
            real(canvas)
            return results.pop(0) if results else None

        device.show = show  # type: ignore[method-assign]
        app = self.app(device, now)
        device.open()
        app.frame()
        self.assertTrue(app.dirty)
        app.frame()  # 时间没走：只因为上一帧作废才重画
        self.assertEqual(device.shown, 2)
        self.assertFalse(app.dirty)

    def test_startup_and_exit_remove_preview_and_blank_base(self) -> None:
        (Path(self.paths.app_dir) / "camera_mode").write_text("silent")  # 画面由下面自己写
        patch = mock.patch.object(runner_module, "CAMERA_WAIT", 0.2)
        patch.start()
        self.addCleanup(patch.stop)
        Path(self.paths.preview).write_bytes(b"left over from a killed feeder")
        device = FakeDevice(frames=20_000)
        seen: list[bool] = []
        app = App(device, self.paths, harness=Harness(self.paths, term_wait=0.5, guard=False), link=FakeLink(SESSION),
                  home=Home(enabled=False), sleep=lambda _s: time.sleep(0.005))
        app.harness.GONE_WAIT = 0.5
        real_start = app.camera.start

        def start(args: list[str]) -> None:
            seen.append(os.path.exists(self.paths.preview))
            real_start(args)

        app.camera.start = start  # type: ignore[method-assign]

        def until() -> bool:
            if device.turns == 2:
                preview.write(self.paths.preview, preview.Frame(2, 1, 9, b"abcdef"))  # 运行中 feeder 写的
            return device.turns > 5

        device.until = until
        app.run()
        self.assertEqual(seen, [False])  # 上次留下的在打开摄像头前就删了
        self.assertIn(9, device.bases)
        self.assertEqual(device.bases[-1], (0, 0, 0))  # 退出：底层也推黑，关掉界面层不会露出画面
        self.assertFalse(os.path.exists(self.paths.preview))


class RedrawTest(Case):
    """界面内容没变就不画、不推；倒计时每秒一次，只画计时那一小块。取景底层照常更新。"""

    TIMER = {"status": "scheduled", "remaining_seconds": 600, "elapsed": False, "for_current_step": True, "due_at": "2026-01-01T00:10:00Z"}

    def setUp(self) -> None:
        super().setUp()
        self.now = [100.0]
        self.device = FakeDevice()
        self.app = App(self.device, self.paths, harness=Harness(self.paths, term_wait=0.5, guard=False), link=FakeLink(SESSION),
                       home=Home(enabled=False), clock=lambda: self.now[0], sleep=lambda _s: None)
        self.app.controller.voice_started()  # 语音当作已经在运行
        self.app.controller.voice.link, self.app.controller.voice.ever_ready = "ready", True
        self.session: dict = {}
        self.status: dict = {}
        self.camera, self.seq, self.fetched = True, 0, (None, 0.0)
        self.app.link.snapshot = self.snapshot  # type: ignore[method-assign]
        self.app._open_screen()

    def snapshot(self):  # noqa: ANN202
        """和 Bridge 一样每 0.7 秒给一份新的字典，内容可以完全相同。"""
        status, at = self.fetched
        if status is None or self.now[0] - at >= 0.7:
            at = self.now[0]
            session = {**SESSION["session"], **self.session}
            if session["timer"]:
                session["timer"] = {**session["timer"], "remaining_seconds": math.ceil(700 - at)}
            self.fetched = {**SESSION, "session": session, **self.status}, at
        return (*self.fetched, None)

    def play(self, seconds: float) -> tuple[int, int, int]:
        """跑一段时间，返回 (新建画布, 界面推送, 底层推送) 的次数。"""
        before = self.device.made, self.device.shown, len(self.device.bases)
        for i in range(round(seconds / 0.03)):
            if self.camera and i % 3 == 0:
                self.seq += 1
                preview.write(self.paths.preview, preview.Frame(2, 1, self.seq, b"abcdef"))
            self.app.frame()
            self.now[0] += 0.03
        return self.device.made - before[0], self.device.shown - before[1], len(self.device.bases) - before[2]

    def text(self) -> str:
        return self.device.canvases[-1].all_text()

    def test_nothing_changed_means_no_drawing_at_all(self) -> None:
        idle = {"active": False, "session": None}
        for name, session, status in (
            ("做菜", {}, {}),
            ("暂停", {"state": "paused", "buttons": ["resume"]}, {}),
            ("摆放", {"state": "not_started", "buttons": []}, {}),
            ("断网", {}, {"backend_reachable": False, "refresh_age_seconds": 30}),
            ("待机", {}, idle),
            ("时间到，关掉以后", {"timer": {**self.TIMER, "elapsed": True}}, {}),
        ):
            for collapsed in (False, True):
                with self.subTest(name, collapsed=collapsed):
                    self.session, self.status, self.app.controller.collapsed = session, status, collapsed
                    self.play(16)
                    made, shown, bases = self.play(10)
                    self.assertEqual((made, shown), (0, 0))
                    self.assertGreater(bases, 100)  # 取景画面一张不少

    def test_countdown_redraws_once_a_second_on_a_cached_page(self) -> None:
        self.session = {"timer": self.TIMER}
        self.play(1)
        before = self.text()
        made, shown, _ = self.play(10)
        self.assertEqual(made, 0)  # 卡片和按钮用画好的那张
        self.assertIn(shown, (9, 10, 11))
        self.assertNotEqual(self.text(), before)
        self.assertEqual(len(re.findall(r"\d\d:\d\d", self.text())), 1)  # 旧的秒数不残留
        self.assertIn("下一步", self.text())
        self.app.controller.collapsed = True
        self.play(1)
        self.assertEqual(self.play(10)[:2], (0, 0))  # 收起时看不到倒计时，不画

    def test_speaking_redraws_only_where_it_shows(self) -> None:
        # 开口、说完各换一次「在说 / 在听」小签；收起和计时时屏幕上没有它，一次也不画。
        for name, timer, collapsed, times in (("做菜", None, False, 2), ("收起", None, True, 0)):
            with self.subTest(name):
                self.session, self.app.controller.collapsed = {"timer": timer}, collapsed
                self.play(1)
                self.app.controller.voice.speaking_until = self.now[0] + 1
                self.assertEqual(self.play(3)[1], times)
        self.session, self.app.controller.collapsed = {"timer": self.TIMER}, False
        self.play(1)
        self.app.controller.voice.speaking_until = self.now[0] + 1
        self.assertEqual(self.play(3)[0], 0)

    def test_time_up_flash_redraws_only_the_card(self) -> None:
        self.session = {"timer": {**self.TIMER, "elapsed": True}}
        self.play(1)
        made, shown, _ = self.play(5)
        self.assertEqual(made, 0)
        self.assertIn(shown, (9, 10, 11))  # 每半秒换一次颜色
        self.play(4.5)
        self.assertEqual(self.play(4)[1], 0)  # 闪完静止
        self.assertEqual(self.play(1)[1], 1)  # 到 15 秒关掉，换成做菜屏
        self.assertIn("在听", self.text())

    def test_tap_on_the_time_up_card_closes_it_on_screen(self) -> None:
        for collapsed, word in ((False, "下一步"), (True, "展开")):
            with self.subTest(collapsed=collapsed):
                self.session = {"timer": {**self.TIMER, "elapsed": True, "due_at": f"2026-01-01T00:0{int(collapsed)}:00Z"}}
                self.app.controller.collapsed = collapsed
                self.play(1)
                self.assertIn("时间到", self.text())
                self.app._tap(320, 240, self.now[0])
                self.assertEqual(self.play(3)[1], 1)
                self.assertNotIn("时间到", self.text())
                self.assertIn(word, self.text())
                self.assertEqual(self.app.link.touched, [])

    def test_visible_changes_are_drawn_once(self) -> None:
        controller = self.app.controller

        def change(name: str, word: str, step) -> None:  # noqa: ANN001
            with self.subTest(name):
                step()
                self.assertEqual(self.play(3)[1], 1)
                self.assertIn(word, self.text())

        self.play(1)
        change("暂停", "已暂停", lambda: self.session.update(state="paused", buttons=["resume"]))
        change("继续", "下一步", self.session.clear)
        change("收起", "展开", lambda: setattr(controller, "collapsed", True))
        change("展开", "收起", lambda: setattr(controller, "collapsed", False))
        change("断网", "网络断了", lambda: self.status.update(backend_reachable=False, refresh_age_seconds=30))
        change("恢复", "下一步", self.status.clear)
        change("画面没了", "没有摄像头画面", lambda: setattr(self, "camera", False))
        change("画面回来", "下一步", lambda: setattr(self, "camera", True))
        self.assertNotIn("没有摄像头画面", self.text())
        change("重新开屏", "下一步", lambda: self.app._open_screen())

    def test_tap_uses_newest_state_even_if_nothing_was_redrawn(self) -> None:
        # 屏幕上看不出的变化（版本号变了）不重画，但点按要带最新那份的 view_ref。
        self.play(1)
        self.session = {"view_ref": "view-10"}
        self.assertEqual(self.play(1)[:2], (0, 0))
        (button,) = [b for b in self.app.controller.buttons if b.name == "pause"]
        self.app._tap(button.x + button.w // 2, button.y + button.h // 2, self.now[0])
        self.assertEqual(self.app.link.touched, [("pause", "view-10")])

    def test_single_layer_keeps_refreshing_the_picture(self) -> None:
        self.device.single = True
        self.play(1)
        made, shown, _ = self.play(10)
        self.assertEqual(made, shown)
        self.assertIn(shown, range(18, 30))  # 画面并在界面图里：照旧随界面定时重画
        self.camera = False
        self.play(3)
        self.assertEqual(self.play(10)[:2], (0, 0))

    def test_no_step_is_submitted_until_the_page_is_really_shown(self) -> None:
        # 第 5 轮建议 1：换到第 2 步那次没推上去，屏幕上还是第 1 步（没有「上一步」）。
        self.session = {"buttons": ["pause", "confirm"]}
        self.play(1)
        real, failing = self.device.show, [True]
        self.device.show = lambda canvas: (real(canvas), not failing[0])[1]  # type: ignore[method-assign]
        self.session = {"buttons": ["previous", "pause", "confirm"], "view_ref": "view-10"}
        self.play(1)
        for x in (110, 320, 520):
            self.app._tap(x, 426, self.now[0])
        self.assertEqual(self.app.link.touched, [])
        self.assertEqual([b.name for b in self.app.controller.buttons], ["fold", "exit"])  # 收起和退出照常
        failing[0] = False
        before = self.device.shown
        self.play(1)
        self.assertEqual(self.device.shown - before, 1)  # 内容没再变，也要补推一次
        self.app._tap(110, 426, self.now[0])
        self.assertEqual(self.app.link.touched, [("previous", "view-10")])

    def test_countdown_and_flash_keep_their_own_beat(self) -> None:
        # 第 5 轮建议 4：状态每 0.7 秒来一次，不能打乱数字每秒、闪烁每半秒的节奏；到点最多晚一圈。
        real, seen = self.device.show, []

        def show(canvas):  # noqa: ANN001, ANN202
            (word,) = [t for t in canvas.texts if t["size"] == 88]
            seen.append((self.now[0], word["s"], word["color"]))
            return real(canvas)

        self.session = {"timer": self.TIMER}
        self.now[0] = 660.65  # 离到点（700）还有 39.35 秒
        self.device.show = show  # type: ignore[method-assign]
        page, looks = self.app.controller.page, []
        self.app.controller.page = lambda now: (looks.append(now), page(now))[1]  # type: ignore[method-assign]
        self.play(54)
        self.assertLess(len(looks), 54 * 5)  # 只在该看的时候看，不是每 30 毫秒一圈都看
        numbers = [item for item in seen if item[1] != "时间到"]
        self.assertEqual([word for _, word, _ in numbers][-30:], [f"00:{n:02}" for n in range(30, 0, -1)])
        flashes = [item for item in seen if item[1] == "时间到"]
        self.assertEqual(len(flashes), 21)  # 弹出一次，10 秒里换 20 次颜色，之后静止
        for items, beat in ((numbers[-30:] + flashes[:1], 1.0), (flashes, 0.5)):
            for (a, *_), (b, *_) in zip(items, items[1:]):
                self.assertAlmostEqual(b - a, beat, delta=0.07)
        self.assertTrue(700 <= flashes[0][0] < 700.2, flashes[0])

    def test_failed_push_is_drawn_again(self) -> None:
        self.play(1)
        real, answers = self.device.show, [False]
        self.device.show = lambda canvas: (real(canvas), answers.pop() if answers else None)[1]  # type: ignore[method-assign]
        self.app.controller.collapsed = True
        self.assertEqual(self.play(1)[:2], (2, 2))


class ExitScreenTest(Case):
    """退出时先推一帧纯黑并关屏，再停 Harness；收尾期间不再画任何东西（照开源拍学机：UI 先停、显示先放）。"""

    def traced_app(self, device: FakeDevice) -> App:
        app = App(device, self.paths, harness=Harness(self.paths, term_wait=0.5, guard=False), link=FakeLink(SESSION),
                  home=Home(enabled=False), sleep=lambda _s: time.sleep(0.005))
        app.harness.GONE_WAIT = 0.5
        real_stop = app.harness.stop

        def stop() -> bool:
            device.trace.append("harness.stop")
            return real_stop()

        app.harness.stop = stop  # type: ignore[method-assign]
        return app

    def after_last_frame(self, device: FakeDevice) -> list[str]:
        trace = device.trace
        last = max(i for i, step in enumerate(trace) if step == "frame")
        return trace[last + 1 :]

    def test_exit_button_blanks_and_closes_before_stopping_harness(self) -> None:
        device = FakeDevice(frames=20_000)
        app = self.traced_app(device)
        tapped: list = []

        def read_touch() -> tuple[int, int, bool]:
            # 做菜中误触「退出」要 3 秒内再点一次：语音就绪、画过几帧后按下、松开、再按下。
            if len(tapped) < 3 and app.controller.voice.link == "ready" and device.turns > 3:
                buttons = {b.name: b for b in app.controller.buttons}
                if "exit" in buttons:
                    b = buttons["exit"]
                    tapped.append(len(device.trace))
                    return b.x + 5, b.y + 5, len(tapped) != 2
            return 0, 0, False

        device.read_touch = read_touch  # type: ignore[method-assign]
        device.frames = 3000  # 上限：点两次「退出」应早就结束循环
        app.run()
        self.assertEqual(len(tapped), 3)
        # 第二次按下「退出」之后：一帧普通画面都不再画，先一帧纯黑、关屏，然后才停 Harness。
        self.assertEqual(device.trace[tapped[-1]:], ["black", "close", "harness.stop"])
        self.assertEqual(self.starts(), 1)
        self.assertFalse(Path(self.paths.busy).exists())

    def test_need_exit_blanks_and_closes_before_stopping_harness(self) -> None:
        device = FakeDevice(frames=20_000)
        app = self.traced_app(device)
        device.until = lambda: app.controller.voice.link == "ready" and device.turns > 3
        app.run()
        self.assertEqual(self.after_last_frame(device), ["black", "close", "harness.stop"])

    def test_sigterm_blanks_and_closes_before_stopping_harness(self) -> None:
        device = FakeDevice(frames=20_000)
        app = self.traced_app(device)
        def sigterm() -> bool:
            if app.controller.voice.link == "ready" and device.turns > 3:
                app.request_exit()  # 信号处理器只做这一件事
            return False

        device.until = sigterm
        app.run()
        self.assertEqual(self.after_last_frame(device), ["black", "close", "harness.stop"])

    def test_unclean_notice_stays_until_cleanup_done(self) -> None:
        # Harness 留下的进程没收干净：屏幕上如实提示，不先黑屏关屏。
        # 提示已经画出来了：退出时不重画，停 Harness、关屏。
        device = FakeDevice(frames=20_000)
        app = self.traced_app(device)
        shown_notice: list = []
        exit_at: list[int] = []

        def until() -> bool:
            if app.controller.voice.link == "ready" and device.turns > 3 and not shown_notice:
                # 模拟清理没收干净：记下一个仍在的进程（模拟进程表里没有它，收尾时会被认作已退出）。
                app.harness.survivors = {999_601: "1"}
                app.controller.harness_exited(1, False)
                app.dirty = True
                shown_notice.append(device.turns)
            if shown_notice and device.turns > shown_notice[0]:
                exit_at.append(len(device.trace))
                return True
            return False

        device.until = until
        app.run()
        self.assertIn("后台还有语音程序没退出", device.canvases[-1].all_text())
        self.assertEqual(device.trace[exit_at[0]:], ["harness.stop", "close"])
        self.assertEqual(device.bases[-1], (0, 0, 0))  # 底层也推黑：关界面层时不露出最后一帧画面

    def test_unclean_found_in_exit_frame_draws_notice_once_before_stopping(self) -> None:
        # 刚发现没收干净的那一帧就收到退出：提示一次也没画过，先补画一次，再停 Harness、关屏。
        device = FakeDevice(frames=20_000)
        app = self.traced_app(device)
        real_exited = app.harness.exited
        exit_at: list[int] = []

        def exited():  # noqa: ANN202
            if exit_at or not (app.controller.voice.link == "ready" and device.turns > 3):
                return real_exited()
            app.harness.survivors = {999_601: "1"}
            app.request_exit()  # 同一帧收到 SIGTERM
            exit_at.append(len(device.trace))
            return 1

        app.harness.exited = exited  # type: ignore[method-assign]
        app.run()
        self.assertEqual(device.trace[exit_at[0]:], ["frame", "harness.stop", "close"])
        self.assertIn("后台还有语音程序没退出", device.canvases[-1].all_text())
        self.assertEqual(device.bases[-1], (0, 0, 0))

    def test_unclean_right_after_voice_start_still_shows_notice(self) -> None:
        # 第 8 轮建议：Harness 在摄像头就绪前退出、辅助进程没收干净，同时收到退出请求，还没画过一帧。
        for when in ("cleanup", "after_exit"):
            with self.subTest(when):
                self.mode("crash_early")
                device = FakeDevice(frames=20_000)
                app = self.traced_app(device)
                real_exited = app.harness.exited

                def exited(app=app, real_exited=real_exited, when=when):  # noqa: ANN001, ANN202
                    code = real_exited()
                    if code is not None:
                        app.harness.survivors = {999_601: "1"}
                        if when == "cleanup":
                            app.request_exit()
                    return code

                app.harness.exited = exited  # type: ignore[method-assign]
                if when == "after_exit":
                    device.until = lambda app=app: app.controller.harness_exit is not None
                app.run()
                # 先是正常页面（屏幕先于语音打开，画几帧看时机），最后一帧是提示；不黑屏。
                self.assertEqual(device.trace[0], "open")
                self.assertEqual(device.trace[-3:], ["frame", "harness.stop", "close"])
                self.assertNotIn("black", device.trace)
                self.assertIn("后台还有语音程序没退出", device.canvases[-1].all_text())

    def signal_inside(self, where: str) -> tuple[FakeDevice, int]:
        """SIGTERM 在一帧的某一步中途到达（取画布、画页面、上屏），返回到达时显示顺序的位置。"""
        device = FakeDevice(frames=20_000)
        app = self.traced_app(device)
        at: list[int] = []

        def change() -> bool:
            """内容不变就不画了：语音就绪以后收起再展开，让它有得画。"""
            if device.shown and app.controller.voice.link == "ready" and not at:
                app.controller.collapsed = not app.controller.collapsed
                app.dirty = True
            return False

        device.until = change

        def arrive() -> None:
            if not at and app.controller.voice.link == "ready" and device.shown:
                app.request_exit()
                at.append(len(device.trace))

        def wrap(fn):  # noqa: ANN001, ANN202
            def inner(*args, **kwargs):  # noqa: ANN002, ANN003, ANN202
                if where == "after":
                    result = fn(*args, **kwargs)
                    arrive()
                    return result
                arrive()
                return fn(*args, **kwargs)

            return inner

        if where == "canvas":
            device.canvas = wrap(device.canvas)  # type: ignore[method-assign]
            app.run()
        elif where == "draw":
            with mock.patch.object(runner_module, "draw", wrap(runner_module.draw)):
                app.run()
        else:
            device.show = wrap(device.show)  # type: ignore[method-assign]
            app.run()
        return device, at[0]

    def test_signal_while_taking_canvas_skips_that_frame(self) -> None:
        device, at = self.signal_inside("canvas")
        self.assertEqual(device.trace[at:], ["black", "close", "harness.stop"])

    def test_signal_while_drawing_skips_that_frame(self) -> None:
        device, at = self.signal_inside("draw")
        self.assertEqual(device.trace[at:], ["black", "close", "harness.stop"])

    def test_signal_after_show_keeps_shown_frame(self) -> None:
        # 帧已经上屏后才到：这一帧照常算数，之后不再画。
        device, at = self.signal_inside("after")
        self.assertEqual(device.trace[at - 1 :], ["frame", "black", "close", "harness.stop"])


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
        app = App(device, self.paths, link=FakeLink(SESSION), home=Home(enabled=False), sleep=lambda _s: time.sleep(0.005),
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
        self.assertIn([helper, "7101"], [entry[:2] for entry in record["procs"]])

        # 阶段 2：辅助进程过一会儿才退出（这里由测试结束它），之后系统收走。
        # 阶段 3：再次打开 NomaCook，恢复核实它已退出、收掉旧 busy，正常启动并正常退出。
        _kill_quietly(helper)
        self.assertTrue(_gone(helper))
        self.mode("normal")
        app2, device2 = self.run_app()
        self.assertNotIn("摄像头或麦克风被占用", self.texts(device2))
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
        app = App(FakeDevice(frames=5), self.paths, harness=Harness(self.paths, guard=False), link=FakeLink(SESSION),
                  home=Home(enabled=False))
        app._claim()
        app.controller.harness_exited(1)
        app.harness.stop = lambda: False  # type: ignore[method-assign]
        app.harness.survivors = {4242: "1"}
        launched: list = []
        app._launch_harness = lambda: launched.append(1)  # type: ignore[method-assign]
        app._restart()
        self.assertEqual(launched, [])
        self.assertFalse(app.controller.harness_clean)
        self.assertIn([4242, "1", ""], json.loads(Path(self.paths.owner).read_text())["procs"])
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
                  home=Home(enabled=False), sleep=lambda _s: time.sleep(0.005))
        device.until = lambda: app.controller.voice.link == "ready" and device.turns > 3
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
