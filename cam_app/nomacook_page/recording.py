"""录屏的页面这一侧：看开关、起停录制进程、把界面层交出去。

开关是 /dev/shm/nomacook_record.on，由 scripts/record_cam.py 写和删；放在内存里，重启板子自动回到关闭。没开时
页面只是每半秒看一眼它在不在：不起进程、不写文件、不拷贝画面，屏幕上也没有任何标记。

一次开关只录一段：录满时长、空间不够或录制进程出了错，要重新 start 才会再录；重新打开 NomaCook 时开关还开着，
就新起一段。这里的任何错误都只记一行，不往外抛：做菜优先。
"""

from __future__ import annotations

import json
import os
import stat
import subprocess
import sys
import time
from typing import Any, NamedTuple

from . import tape
from .canvas import Canvas
from .harness import HERE, Child, Paths
from .recorder import ENCODERS

RECORDER = os.path.join(HERE, "recorder.py")
EVERY = 0.5
MINUTES, MAX_MINUTES = 90, 600
FPS, MIN_FPS, MAX_FPS = 15, 5, 30


class Switch(NamedTuple):
    ident: str
    minutes: int
    fps: int = FPS
    encoder: str = "pil"


def read_switch(path: str) -> Switch | None:
    """开着返回这次的编号、时长、帧率和用哪个压 JPEG。只认自己（root）建的普通文件：链接、别人建的、别人能写的都当没开。"""
    try:
        # O_NONBLOCK：万一是个管道，也不会卡住页面。
        fd = os.open(path, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK | os.O_CLOEXEC)
    except OSError:
        return None
    try:
        st = os.fstat(fd)
        if not stat.S_ISREG(st.st_mode) or st.st_uid != os.geteuid() or st.st_mode & 0o022 or st.st_nlink != 1:
            return None
        value = json.loads(os.read(fd, 1024))
        switch = Switch(value["id"], value["minutes"], value.get("fps", FPS), value.get("encoder", "pil"))
    except (OSError, ValueError, KeyError, TypeError, AttributeError):
        return None
    finally:
        os.close(fd)
    good = (
        isinstance(switch.ident, str) and switch.ident.isalnum()
        and type(switch.minutes) is int and 0 < switch.minutes <= MAX_MINUTES
        and type(switch.fps) is int and MIN_FPS <= switch.fps <= MAX_FPS
        and isinstance(switch.encoder, str) and switch.encoder in ENCODERS
    )  # fmt: skip
    return switch if good else None


class Recorder(Child):
    """录制进程（recorder.py）。它没有子进程，不用每秒去翻一遍 /proc。"""

    switch = Switch("", MINUTES)

    def command(self) -> list[str]:
        paths, switch = self.paths, self.switch
        return [sys.executable, RECORDER, paths.record_room, paths.record_status, paths.recordings,
                switch.ident, str(switch.minutes), str(switch.fps), switch.encoder]  # fmt: skip

    def start(self, switch: Switch) -> None:
        self.switch = switch
        self._spawn(stdout=subprocess.DEVNULL)

    def track(self) -> None:
        pass

    def reap(self) -> bool:
        """停了没有。只看不等：到时还没退出就强制，下一次再来看。"""
        if self._status() is None:
            if self.stopping and self.settled() and self.process is not None:
                self.process.kill()
            return False
        return True


class Recording:
    def __init__(self, paths: Paths, child: Recorder | None = None) -> None:
        self.paths = paths
        self.child = child or Recorder(paths)
        self.live = False  # 起了录制进程
        self.waiting = False  # 等录制进程准备好；好了先交屏幕上现在这一页，之后界面变了就交
        self.changed = False  # 录制进程有变化，要写进运行记录
        self.problem = ""  # 要写进 last_run.log 的一行
        self._told = False  # 这一段里「有一张界面没录上」说过没有
        self._made = False  # 交接目录是不是本实例建的：不是就不删，可能是正在录的另一个实例的
        self._used = ""  # 已经录过的那次开关
        self._next = 0.0
        self._seq = 0

    def poll(self) -> None:
        """主循环每圈调用，每半秒真正看一次。不等任何东西。"""
        now = time.monotonic()
        if now < self._next:
            return
        self._next = now + EVERY
        try:
            self._check(read_switch(self.paths.record_switch))
        except Exception as exc:
            self._give_up(f"录屏出错（{type(exc).__name__}）")

    def _check(self, switch: Switch | None) -> None:
        child = self.child
        if child.process is not None:
            if child.reap():
                code, asked = child._status(), child.stopping
                child.stop()
                self.changed = True
                if code != 0 and not asked:
                    self.problem = f"录制进程意外停了（退出码 {code}），做菜照常，要再录请重新 start"
                self._close()
            elif not child.stopping and (switch is None or switch.ident != self._used):
                self._close()
                child.ask()
        elif switch is not None and switch.ident != self._used and child.clean:
            self._used = switch.ident
            tape.close(self.paths.record_room)
            os.mkdir(self.paths.record_room, 0o700)
            self._made = True
            child.start(switch)
            self.live = self.waiting = self.changed = True
            self._told = False

    def _close(self) -> None:
        self.live = self.waiting = False
        if self._made and not tape.close(self.paths.record_room):
            self.problem = "交接目录删不掉，退出 NomaCook 前最新一帧画面会一直留在内存里"

    def _give_up(self, why: str) -> None:
        self.problem = why
        self._close()

    def not_recorded(self, why: str) -> None:
        """运行记录写不进去。刚起的录制进程没登记上，下次启动时核实不了它：收掉，这次不录。
        停录时写不进去就留着上次那份：里面的录制进程已经退出，恢复时会跳过它。"""
        if self.live:
            self._give_up(f"运行记录写不进去（{why}），这次没有录，做菜照常")
            self.child.ask()
        else:
            self.problem = "；".join(filter(None, [self.problem, f"运行记录没有更新（{why}），做菜照常"]))

    def ui(self, canvas: Canvas, picture: bool) -> None:
        """刚上屏的这一页。没在录、或录制进程还没准备好时什么都不做。"""
        if not self.live or (self.waiting and tape.rate(self.paths.record_room) is None):
            return
        t = time.monotonic_ns()
        self.waiting = False
        self._seq += 1
        try:
            form, data = canvas.pixels()
            meta: dict[str, Any] = {
                "seq": self._seq, "t": t, "format": form, "width": canvas.width, "height": canvas.height,
                "picture": bool(picture), "panes": canvas.panes,
            }  # fmt: skip
            tape.put(self.paths.record_room, tape.UI, meta, data)
        except Exception as exc:  # 交不出去就少录这一张，序号会记下来
            if not self._told:
                self._told = True
                self.problem = f"有界面没录上（{type(exc).__name__}）"

    def ask(self) -> None:
        self.live = False
        self.child.ask()

    def stop(self) -> bool:
        """退出时：等它写好结尾，删掉自己建的交接目录。没拿到运行锁的实例也会走到这里，它什么都没建过。"""
        clean = self.child.stop()
        self._close()
        return clean
