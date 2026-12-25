"""语音只在做菜进行中或暂停时运行；摄像头一直开着；设置页的音量和麦克风。用假 Harness、假官方 feeder。"""

from __future__ import annotations

import contextlib
import io
import json
import os
import signal
import stat
import subprocess
import sys
import time
import unittest
from pathlib import Path
from unittest import mock

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT / "cam_app"))
sys.path.insert(0, str(ROOT / "tests"))

from nomacook_page import settings, speaker  # noqa: E402
from nomacook_page.controller import LAST_WORDS, Controller  # noqa: E402
from nomacook_page import runner as runner_module  # noqa: E402
from nomacook_page.harness import CAMERA_HOST, Camera, Harness, Notice, camera_args, preflight  # noqa: E402
from nomacook_page.home import Home  # noqa: E402
from nomacook_page.logs import Event  # noqa: E402
from nomacook_page.owner import recover  # noqa: E402
from nomacook_page.runner import App  # noqa: E402
from test_cam_harness import SESSION, FakeDevice, FakeLink, _gone, write_proc  # noqa: E402
from test_cam_recovery import SLEEP, Case  # noqa: E402

IDLE = {**SESSION, "active": False, "session": None, "ended": None}


def cooking(ref: str = "one", state: str = "in_progress") -> dict:
    return {**SESSION, "session": {**SESSION["session"], "ref": ref, "state": state}}


def ended(ref: str = "one") -> dict:
    return {**IDLE, "ended": {"ref": ref, "state": "completed", "stage_count": 5}}


class FakeSpeaker:
    def __init__(self) -> None:
        self.events: list = []
        self.fail = False

    def play(self, volume: int) -> bool:
        self.events.append(volume)
        return True

    def failed(self) -> bool:
        fail, self.fail = self.fail, False
        return fail

    def stop(self) -> None:
        self.events.append("stop")


class VoiceCase(Case):
    def play(self, first: dict | None, *steps, **options) -> App:  # noqa: ANN002, ANN003
        """steps 逐个执行：函数返回 True 才走下一步，都走完就退出。"""
        self.link = FakeLink(first)
        self.device = FakeDevice(frames=20_000)
        self.speaker = FakeSpeaker()
        camera = Camera(self.paths, popen=self.spawn, term_wait=2.0, guard=False)
        self.app = App(self.device, self.paths, harness=Harness(self.paths, term_wait=0.5, guard=False), link=self.link,
                       home=Home(enabled=False), speaker=self.speaker, camera=camera, sleep=lambda _s: time.sleep(0.005), **options)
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
        return self.app

    def spawn(self, argv: list[str], **options) -> subprocess.Popen:  # noqa: ANN003
        """电脑上没有 /proc：启动后写进模拟的，页面才认得它。"""
        process = subprocess.Popen(argv, **options)
        write_proc(self.proc, process.pid, "python3", os.getpid(), 7100, group=process.pid, session=process.pid, cmdline=argv)
        return process

    def turns(self, count: int):  # noqa: ANN201
        """再转 count 圈。"""
        until: list[int] = []

        def step() -> bool:
            until[:] = until or [self.device.turns + count]
            return self.device.turns >= until[0]

        return step

    def show(self, status: dict | None):  # noqa: ANN201
        def step() -> bool:
            self.link.status = status
            return True

        return step

    def check(self, fn):  # noqa: ANN001, ANN201
        """在循环里断言。"""
        return lambda: (fn(), True)[1]

    def talking(self) -> bool:
        return self.app.controller.voice.link == "ready"

    def silent(self) -> bool:
        return not self.app.controller.voice_on and self.app.harness.process is None

    def screen(self) -> str:
        return self.app.drawn.screen if self.app.drawn else ""

    def tap(self, name: str):  # noqa: ANN201
        def step() -> bool:
            found = [b for b in self.app.controller.buttons or [] if b.name == name]
            if found and not self.device.down and not self.device.taps:
                b = found[0]
                self.device.taps.append((b.x + b.w // 2, b.y + b.h // 2))
                return True
            return False

        return step


class VoiceLifetimeTest(VoiceCase):
    def test_nothing_started_means_no_voice_but_a_live_viewfinder(self) -> None:
        for status in (IDLE, cooking(state="not_started"), None):
            with self.subTest(status=status and status["session"]):
                (Path(self.paths.app_dir) / "cameras.log").unlink(missing_ok=True)

                def look() -> None:
                    self.assertEqual(self.starts(), 0)
                    self.assertTrue(self.app.camera.alive)
                    self.assertTrue(Path(self.paths.busy).exists())  # 占着摄像头，一直有效
                    self.assertTrue(self.link.ready)  # 手机上可以点开始

                self.play(status, lambda: self.app.controller.picture, self.turns(40), self.check(look))
                self.assertEqual(self.cameras(), ["8 6 --fps 15"])
                self.assertEqual(self.starts(), 0)

    def test_voice_starts_when_cooking_starts_without_touching_camera_or_screen(self) -> None:
        self.mode("quiet")  # 一直没连上
        self.play(cooking(state="not_started"), self.turns(20), self.show(cooking()), lambda: self.starts() == 1, self.turns(20),
                  self.check(lambda: self.assertIn("语音启动中", self.device.canvases[-1].all_text())))
        self.assertEqual(len(self.cameras()), 1)
        self.assertEqual(self.device.trace.count("open"), 1)

    def test_already_cooking_or_paused_starts_at_once(self) -> None:
        for state in ("in_progress", "paused"):
            with self.subTest(state):
                (Path(self.paths.app_dir) / "starts.log").unlink(missing_ok=True)
                self.play(cooking(state=state), self.talking)
                self.assertEqual(self.starts(), 1)

    def test_pause_and_lost_connection_do_not_stop_voice(self) -> None:
        self.play(
            cooking(), self.talking,
            self.show(cooking(state="paused")), self.turns(30),
            self.show({**cooking(), "backend_reachable": False, "refresh_age_seconds": 60}), self.turns(30),
            # Bridge 刚重启、还没读到过：「没有会话」不算数。
            self.show({**IDLE, "backend_reachable": None, "refresh_age_seconds": None}), self.turns(30),
            self.show(None), self.turns(30),
            self.check(lambda: self.assertIsNone(self.app.harness.process.poll())),
        )  # fmt: skip
        self.assertEqual(self.starts(), 1)

    def test_stops_after_cooking_and_starts_again_for_the_next_one(self) -> None:
        def after_first() -> None:
            controller = self.app.controller
            self.assertEqual(self.screen(), "done")
            self.assertIsNone(controller.harness_exit)
            self.assertFalse(controller.auto_restart_used or controller.restart_used)
            self.assertTrue(self.app.camera.alive)
            self.assertTrue(Path(self.paths.busy).exists())
            self.assertTrue(self.link.ready)
            record = json.loads(Path(self.paths.owner).read_text())
            self.assertIsNone(record["harness"])
            self.assertEqual(record["camera"][0], self.app.camera.process.pid)

        for finish in (ended(), cooking(state="completed"), cooking(state="stopped")):
            with self.subTest(finish=finish):
                for name in ("starts.log", "cameras.log"):
                    (Path(self.paths.app_dir) / name).unlink(missing_ok=True)
                self.play(
                    cooking(), self.talking, self.show(finish), self.silent, self.turns(20), self.check(after_first),
                    self.show(cooking("two", "not_started")), self.turns(20),
                    self.check(lambda: self.assertEqual((self.starts(), self.screen()), (1, "placement"))),
                    self.show(cooking("two")), self.talking,
                )  # fmt: skip
                self.assertEqual(self.starts(), 2)
                self.assertEqual(len(self.cameras()), 1)
                self.assertEqual(self.device.trace.count("open"), 1)

    def test_other_cooking_without_seeing_the_end_gets_a_fresh_voice(self) -> None:
        # 两次读取之间手机结束了这一单又开始了下一单：旧对话不能带进新的一单。
        self.play(cooking(), self.talking, self.turns(5), self.show(cooking("two")), lambda: self.starts() == 2, self.talking,
                  self.turns(20), self.check(lambda: self.assertFalse(self.app.controller.auto_restart_used)))
        self.assertEqual(self.starts(), 2)
        self.assertEqual(self.device.trace.count("open"), 1)

    def test_old_state_kept_by_the_bridge_starts_nothing(self) -> None:
        # 打开前 Bridge 就读不到 Backend 了，手里还是上一单「进行中」：不启动语音；恢复后发现它早结束了，直接待机。
        old = {**cooking(), "backend_reachable": False, "refresh_age_seconds": 60}
        self.play(old, self.turns(40), self.check(lambda: self.assertEqual(self.starts(), 0)),
                  self.show(ended()), self.turns(20), self.check(lambda: self.assertEqual(self.screen(), "idle")))
        self.assertEqual(self.starts(), 0)

    def test_replaced_feeder_is_never_started(self) -> None:
        # 运行中用旧版安装脚本（不看运行锁）换了页面文件：旧 feeder 会自己再开一次摄像头，不能让 Harness 用它。
        own = Path(self.paths.app_dir).parent / "feeder.py"
        said = "NomaCook 已经换了版本"
        for name, swap in (("换成旧版", lambda: own.write_text("old")), ("只卸载了", own.unlink)):
            with self.subTest(name), mock.patch.object(runner_module, "FEEDER", str(own), create=True):
                own.write_text("new")
                self.play(IDLE, self.turns(5), self.check(swap), self.show(cooking()),
                          lambda: said in self.device.canvases[-1].all_text(), self.turns(20))
                self.assertIn("请退出再打开", "".join(c.all_text() for c in self.device.canvases))
                self.assertEqual(self.starts(), 0)

    def test_own_stop_does_not_use_up_the_automatic_restart(self) -> None:
        def crash() -> bool:
            self.app.harness.process.kill()
            return True

        self.play(cooking(), self.talking, self.show(ended()), self.silent, self.show(cooking("two")), self.talking, crash,
                  lambda: self.starts() == 3, self.talking,
                  self.check(lambda: self.assertTrue(self.app.controller.auto_restart_used)))

    def test_screen_keeps_working_while_a_stubborn_voice_is_stopped(self) -> None:
        self.mode("stubborn")
        begun: list[int] = []

        def stopping() -> bool:
            if self.app.harness.stopping:
                begun[:] = begun or [self.device.turns]
            return self.silent()

        self.play(cooking(), self.talking, self.show(ended()), stopping,
                  self.check(lambda: self.assertGreater(self.device.turns - begun[0], 20)))

    def test_new_cooking_during_the_stop_gets_a_fresh_voice(self) -> None:
        self.mode("stubborn")
        self.play(cooking(), self.talking, self.show(ended()), lambda: self.app.harness.stopping, self.show(cooking("two")),
                  lambda: self.starts() == 2, self.talking)
        self.assertEqual(self.starts(), 2)

    def test_voice_leaving_by_itself_after_cooking_is_not_an_error(self) -> None:
        def die() -> bool:
            self.link.status = ended()
            self.app.harness.process.kill()
            return True

        self.play(cooking(), self.talking, die, self.silent, self.turns(20),
                  self.check(lambda: self.assertEqual(self.screen(), "done")))
        self.assertEqual(self.starts(), 1)

    def test_unclean_stop_is_said_and_voice_never_starts_again(self) -> None:
        said: list[str] = []

        def stuck() -> bool:
            def cleanup() -> bool:
                self.app.harness.survivors = {999_601: "1"}
                return False

            self.app.harness._cleanup = self.app.harness._retry = cleanup  # type: ignore[method-assign]
            return True

        with self.assertRaises(AssertionError):  # 没收干净：busy 和记录照旧留着，play 的收尾检查不成立
            self.play(cooking(), self.talking, stuck, self.show(ended()), lambda: self.screen() == "notice",
                      self.show(cooking("two")), self.turns(20),
                      self.check(lambda: said.append(self.device.canvases[-1].all_text())))
        self.assertIn("后台还有语音程序没退出", said[0])
        self.assertTrue(Path(self.paths.busy).exists())
        self.assertEqual(self.starts(), 1)


class LastWordsTest(unittest.TestCase):
    """做菜结束后等最后一句说完，最多 LAST_WORDS。"""

    def over(self) -> Controller:
        c = Controller(0.0)
        c.fresh = True
        c.voice_started()
        c.voice.apply(Event("link", "ready"), 90.0)
        c.update_status(cooking(), 95.0, None)
        return c

    def finish(self, c: Controller) -> None:
        c.update_status(ended(), 100.0, None)
        self.assertFalse(c.cooking())

    def test_silent_voice_stops_at_once(self) -> None:
        c = self.over()
        self.finish(c)
        self.assertTrue(c.may_stop(100.0))

    def test_waits_for_the_sentence_being_said(self) -> None:
        c = self.over()
        c.voice.speaking_until = 103.0
        self.finish(c)
        self.assertFalse(c.may_stop(100.0))
        self.assertFalse(c.may_stop(103.2))
        self.assertTrue(c.may_stop(103.6))

    def test_finished_by_voice_waits_for_its_answer(self) -> None:
        c = self.over()
        c.voice.apply(Event("tool", "confirm"), 98.0)
        c.voice.apply(Event("tool_done", ""), 99.0)
        self.finish(c)
        self.assertFalse(c.may_stop(100.0))  # 动作刚有结果，还没开口
        c.voice.apply(Event("speech", "做好了，辛苦啦。"), 101.0)
        c.voice.speaking_until = 104.0
        self.assertFalse(c.may_stop(102.0))
        self.assertTrue(c.may_stop(104.6))

    def test_never_waits_longer_than_the_limit(self) -> None:
        c = self.over()
        c.voice.speaking_until = 200.0
        self.finish(c)
        self.assertFalse(c.may_stop(100.0))
        self.assertTrue(c.may_stop(100.0 + LAST_WORDS))


class CameraTest(VoiceCase):
    def test_other_arguments_reopen_once_and_are_remembered(self) -> None:
        feeder = str(ROOT / "cam_app" / "nomacook_page" / "feeder.py")
        got: list[bytes] = []

        def ask() -> bool:
            # 像 Harness 那样启动 feeder，要的参数和猜的不一样。
            env = {**os.environ, "NOMACOOK_CAMERA_SOCKET": self.paths.camera_door}
            self.reader = subprocess.Popen([sys.executable, feeder, "16", "8", "--fps", "10", "--vflip"], stdout=subprocess.PIPE, env=env)
            self.addCleanup(lambda: (self.reader.kill(), self.reader.wait(), self.reader.stdout.close()))
            return True

        def read() -> bool:
            if len(self.cameras()) < 2:
                return False
            got.append(self.reader.stdout.read(4 + 16 * 8 * 3))
            return True

        self.play(IDLE, lambda: self.app.controller.picture, ask, read, lambda: self.device.opened == 2,
                  lambda: self.app.controller.picture)
        self.assertEqual(self.cameras(), ["8 6 --fps 15", "16 8 --fps 10 --vflip"])
        self.assertEqual(len(got[0]), 4 + 16 * 8 * 3)
        # 先关屏幕再重开摄像头，再开屏幕。
        self.assertEqual([step for step in self.device.trace if step in {"open", "close"}], ["open", "close"] * 2)
        self.play(IDLE, lambda: self.app.controller.picture)
        self.assertEqual(self.cameras()[2:], ["16 8 --fps 10 --vflip"])  # 下次打开直接用对的

    def test_camera_failure_is_plain_and_retried_when_voice_starts(self) -> None:
        (Path(self.paths.app_dir) / "camera_mode").write_text("crash")

        def fixed() -> bool:
            self.assertFalse(self.link.ready)  # 没有画面：手机上不能点开始
            (Path(self.paths.app_dir) / "camera_mode").write_text("normal")
            return True

        self.play(IDLE, lambda: self.app.camera_down, self.turns(20), fixed, self.show(cooking()), self.talking,
                  lambda: self.app.controller.picture)
        self.assertEqual(len(self.cameras()), 2)
        self.assertIn("摄像头停了", self.err.getvalue())

    def test_silent_camera_is_never_ready(self) -> None:
        (Path(self.paths.app_dir) / "camera_mode").write_text("silent")

        def look() -> None:
            self.assertTrue(self.app.camera.alive)
            self.assertFalse(self.link.ready)
            self.assertIn("已联网", self.device.canvases[-1].all_text())  # 待机的小签不受影响

        with mock.patch.object(runner_module, "CAMERA_WAIT", 0.2):
            self.play(IDLE, self.turns(30), self.check(look))

    def test_ready_ends_when_frames_stop(self) -> None:
        def freeze() -> bool:
            self.assertTrue(self.link.ready)
            for pid in self.official():
                os.kill(pid, signal.SIGSTOP)
            return True

        with mock.patch.object(runner_module, "CAMERA_FRESH", 0.5, create=True):
            self.play(IDLE, lambda: self.app.controller.picture, freeze, lambda: not self.link.ready)
            self.assertFalse(self.link.ready)

    def official(self) -> list[int]:
        """摄像头进程启动的官方 feeder。"""
        listed = subprocess.run(["ps", "-axo", "pid=,ppid="], capture_output=True, text=True, check=True).stdout
        return [int(pid) for pid, parent in map(str.split, listed.splitlines()) if int(parent) == self.app.camera.process.pid]

    def test_arguments_guessed_from_the_config(self) -> None:
        path = Path(self.paths.config)
        for value, args in (
            ({}, "512 384 --fps 15"),
            ({"video": {"width": 640, "height": 480, "fps": 10, "hmirror": True, "vflip": True}}, "640 480 --fps 10 --hmirror --vflip"),
            ({"video": {"width": "640", "fps": 0, "hmirror": 1}}, "512 384 --fps 15"),
            ([], "512 384 --fps 15"),
        ):
            with self.subTest(value=value):
                path.write_text(json.dumps(value))
                self.assertEqual(" ".join(camera_args(str(path))), args)

    def test_stop_leaves_nothing_behind(self) -> None:
        camera = Camera(self.paths, term_wait=2.0, guard=False)
        camera.start(["8", "6"])
        self.wait_for(lambda: os.path.exists(self.paths.preview))
        self.assertTrue(camera.stop())
        self.assertFalse(os.path.exists(self.paths.preview))
        self.assertFalse(os.path.exists(self.paths.camera_door))


class CameraRecoveryTest(Case):
    """页面被强杀后，记录里的摄像头进程和 Harness 一样逐个核实。"""

    def camera(self, command: list[str]) -> subprocess.Popen:
        process = subprocess.Popen(SLEEP, start_new_session=True)
        self.addCleanup(lambda: (process.kill(), process.wait()))
        write_proc(self.proc, process.pid, "python3", 1, 8100, group=process.pid, session=process.pid, cmdline=command)
        text = "\0".join(command) + "\0"
        Path(self.paths.busy).write_text("999101")
        self.record(camera=[process.pid, "8100", text])
        return process

    def test_recorded_camera_is_stopped(self) -> None:
        process = self.camera([sys.executable, CAMERA_HOST, "door"])
        real, sent = os.kill, []

        def kill(pid: int, sig: int) -> None:
            real(pid, sig)
            if sig:
                sent.append((pid, sig))
                process.wait()

        with mock.patch("os.kill", kill):
            recover(self.paths, 2.0, 0.5)
        self.assertEqual(sent, [(process.pid, signal.SIGTERM)])
        self.assertFalse(Path(self.paths.busy).exists())
        self.assertFalse(Path(self.paths.owner).exists())

    def test_something_else_under_that_number_is_left_alone(self) -> None:
        process = self.camera([sys.executable, "/maixapp/other/main.py"])
        with self.assertRaises(Notice):
            recover(self.paths, 0.2, 0.2)
        self.assertIsNone(process.poll())
        self.assertTrue(Path(self.paths.busy).exists())

    def test_unrecorded_helper_in_its_group_blocks_start(self) -> None:
        process = self.camera([sys.executable, CAMERA_HOST, "door"])
        helper = self.sleeper()
        write_proc(self.proc, helper.pid, "python3", 1, 8200, group=process.pid, session=process.pid, cmdline=["x"])
        with self.assertRaises(Notice):
            recover(self.paths, 0.2, 0.2)
        self.assertIsNone(process.poll())

    def test_page_killed_while_idle(self) -> None:
        # 真的强杀一个待机中的页面：摄像头进程自己退出，再打开能用。
        script = Path(self.paths.app_dir).parent / "page.py"
        from test_cam_recovery import PAGE

        text = PAGE.format(cam_app=str(ROOT / "cam_app"), tests=str(ROOT / "tests"))
        script.write_text(text.replace("link=FakeLink(SESSION)", "link=FakeLink({**SESSION, 'active': False, 'session': None})"))
        config = Path(self.paths.app_dir).parent / "paths.json"
        config.write_text(json.dumps({key: getattr(self.paths, key) for key in self.paths.__dataclass_fields__}))
        page = subprocess.Popen([sys.executable, str(script), str(config)])
        self.addCleanup(lambda: (page.poll() is None and page.kill(), page.wait()))
        self.wait_for(lambda: os.path.exists(self.paths.preview))
        listed = subprocess.run(["ps", "-axo", "pid=,ppid="], capture_output=True, text=True, check=True).stdout
        (camera,) = [int(pid) for pid, parent in map(str.split, listed.splitlines()) if int(parent) == page.pid]
        page.kill()
        page.wait()
        self.assertTrue(_gone(camera))
        self.assertTrue(Path(self.paths.busy).exists())
        recover(self.paths, 0.5, 0.5)
        self.assertFalse(Path(self.paths.busy).exists())
        self.assertEqual(self.starts(), 0)


class SettingsFileTest(Case):
    def load(self) -> settings.Settings:
        return settings.Settings(self.paths.settings, self.paths.config)

    def test_defaults_then_saved_values(self) -> None:
        item = self.load()
        self.assertEqual(item.levels, {"volume": 70, "mic": 85})
        item.levels.update(volume=40, mic=100)
        item.save()
        self.assertEqual(stat.S_IMODE(os.stat(self.paths.settings).st_mode), 0o600)
        self.assertEqual(self.load().levels, {"volume": 40, "mic": 100})

    def test_broken_file_falls_back(self) -> None:
        for text in ("", "{", "[]", '{"volume": "50", "mic": true}', '{"volume": 0, "mic": 101, "camera": [1]}', "\udcff"):
            with self.subTest(text=text):
                Path(self.paths.settings).write_bytes(text.encode("utf-8", "surrogateescape"))
                item = self.load()
                self.assertEqual((item.levels, item.camera), ({"volume": 70, "mic": 85}, None))

    def test_only_the_two_audio_fields_change_in_the_config(self) -> None:
        before = {"apiKey": "k", "audio": {"outputVolume": 14, "inputVolume": 85, "echoMode": "swref_axfixed", "nearAgc": True}, "video": {"width": 8}}
        for _ in range(2):  # 第二次：重新跑过 make_harness_config.py，又变回示例的值
            Path(self.paths.config).write_text(json.dumps(before))
            item = self.load()
            item.levels.update(volume=60, mic=90)
            item.save()
            self.load().apply()
            after = json.loads(Path(self.paths.config).read_text())
            self.assertEqual(after, {**before, "audio": {**before["audio"], "outputVolume": 60, "inputVolume": 90}})
            self.assertEqual(stat.S_IMODE(os.stat(self.paths.config).st_mode), 0o600)

    def test_never_writes_through_a_link_to_another_config(self) -> None:
        home = Path(self.paths.config).parent / "o5_config.json"
        home.write_text('{"audio": {"outputVolume": 100}}')
        Path(self.paths.config).unlink()
        os.symlink(home, self.paths.config)
        with self.assertRaises(ValueError):
            self.load().apply()
        self.assertEqual(home.read_text(), '{"audio": {"outputVolume": 100}}')

    def test_linked_config_is_never_read(self) -> None:
        # 专用配置是个链接（指向首页 O5 的配置）：哪个入口都不读，开不了。
        home = Path(self.paths.config).parent / "o5_config.json"
        Path(self.paths.config).rename(home)
        os.symlink(home, self.paths.config)
        self.assertEqual(camera_args(self.paths.config), ["512", "384", "--fps", "15"])  # 默认值，不是文件里的
        with self.assertRaises(Notice) as caught:
            preflight(self.paths)
        self.assertIn("链接", caught.exception.title + caught.exception.detail)

    def test_microphone_can_be_taken_out_whole(self) -> None:
        with mock.patch.object(settings, "FIELDS", {"volume": "outputVolume"}):
            Path(self.paths.config).write_text('{"audio": {"inputVolume": 85}}')
            item = self.load()
            item.apply()
            self.assertEqual(json.loads(Path(self.paths.config).read_text())["audio"], {"inputVolume": 85, "outputVolume": 70})
            c = Controller(0.0)
            c.update_status(IDLE, 0.0, None)
            c.settings = True
            from nomacook_page.canvas import RecordingCanvas
            from nomacook_page.screens import draw

            canvas = RecordingCanvas()
            buttons = draw(canvas, c.page(1.0))
            self.assertNotIn("麦克风", canvas.all_text())
            self.assertEqual({b.name for b in buttons}, {"settings_done", "volume_down", "volume_up", "volume_test"})

    def test_steps(self) -> None:
        self.assertEqual([settings.step(v, True) for v in (10, 85, 90, 100)], [20, 90, 100, 100])
        self.assertEqual([settings.step(v, False) for v in (100, 85, 20, 10)], [90, 80, 10, 10])


class SettingsPageTest(VoiceCase):
    def test_change_is_saved_heard_and_used_by_the_next_voice(self) -> None:
        self.play(
            IDLE, self.tap("settings"), lambda: self.screen() == "settings",
            self.tap("volume_up"), lambda: self.speaker.events == [80],
            self.tap("volume_test"), lambda: self.speaker.events == [80, 80],
            self.tap("mic_down"), lambda: self.app.settings.levels["mic"] == 80,
            self.check(lambda: self.assertEqual(json.loads(Path(self.paths.settings).read_text()), {"volume": 80, "mic": 80})),
            self.show(cooking()), self.talking,  # 开始做菜：设置页自己关掉
            self.check(lambda: self.assertNotEqual(self.screen(), "settings")),
        )  # fmt: skip
        self.assertEqual(self.speaker.events[:3], [80, 80, "stop"])  # 麦克风不出声；喇叭在启动语音前放开
        audio = json.loads(Path(self.paths.config).read_text())["audio"]
        self.assertEqual(audio, {"outputVolume": 80, "inputVolume": 80})

    def test_opens_from_placement_and_closes(self) -> None:
        self.play(cooking(state="not_started"), self.tap("settings"), lambda: self.screen() == "settings",
                  self.tap("settings_done"), lambda: self.screen() == "placement")

    def test_problems_are_said(self) -> None:
        def said(words: str):  # noqa: ANN202
            return lambda: words in self.device.canvases[-1].all_text()

        def fail() -> bool:
            self.speaker.fail = True
            return True

        def readonly() -> bool:
            self.app.settings.path = "/nonexistent-dir/settings.json"
            return True

        self.play(IDLE, self.tap("settings"), self.tap("volume_test"), fail, said("没放出声音"), readonly,
                  self.tap("mic_up"), said("没存下来"))

    def test_volume_that_did_not_reach_the_config_is_said(self) -> None:
        def broken() -> bool:
            os.mkdir(self.paths.config + ".new")  # 专用配置写不进去
            return True

        self.play(IDLE, self.tap("settings"), self.tap("volume_down"), broken, self.show(cooking()), lambda: self.starts() == 1,
                  lambda: "这次还是原来的音量" in self.device.canvases[-1].all_text(), self.talking)

    def test_no_entrance_while_cooking(self) -> None:
        for status in (cooking(), cooking(state="paused"), ended()):
            c = Controller(0.0)
            c.fresh = True
            c.update_status(cooking(), 0.0, None)
            c.update_status(status, 0.0, None)
            c.settings = True
            self.assertNotEqual(c.page(1.0).screen, "settings")
            self.assertFalse(c.settings)


class SpeakerTest(unittest.TestCase):
    def test_same_curve_as_the_voice_program(self) -> None:
        self.assertAlmostEqual(speaker.gain(100), 1.0)
        self.assertAlmostEqual(speaker.gain(14), 0.043, places=3)
        self.assertAlmostEqual(speaker.gain(70), 0.565, places=3)
        peaks = [max(abs(int.from_bytes(t[i : i + 2], "little", signed=True)) for i in range(0, len(t), 2))
                 for t in (speaker.tone(100), speaker.tone(50))]
        self.assertAlmostEqual(peaks[1] / peaks[0], speaker.gain(50), places=2)
        self.assertLess(len(speaker.tone(100)), 65536)  # 一次写进管道

    def test_newest_only_and_released(self) -> None:
        made: list[subprocess.Popen] = []

        def popen(argv: list[str], **options) -> subprocess.Popen:  # noqa: ANN003
            self.assertEqual(argv[0], "aplay")
            made.append(subprocess.Popen(SLEEP, **options))
            return made[-1]

        item = speaker.Speaker(popen=popen)
        self.assertTrue(item.play(50))
        self.assertTrue(item.play(60))
        self.assertIsNotNone(made[0].returncode)
        self.assertFalse(item.failed())
        item.stop()
        self.assertIsNotNone(made[1].returncode)
        item.stop()

    def test_failure_is_reported_once(self) -> None:
        item = speaker.Speaker(popen=lambda _argv, **options: subprocess.Popen([sys.executable, "-c", "raise SystemExit(1)"], **options))
        item.play(50)
        item.process.wait()
        self.assertTrue(item.failed())
        self.assertFalse(item.failed())
        self.assertFalse(speaker.Speaker(popen=mock.Mock(side_effect=FileNotFoundError)).play(50))


if __name__ == "__main__":
    unittest.main()
