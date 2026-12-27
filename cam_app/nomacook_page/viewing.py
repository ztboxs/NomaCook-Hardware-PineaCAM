"""手机预览的页面这一侧：Bridge 要的时候起预览进程（viewer.py），不要了就停。

要不要、什么时候停由 Bridge 说了算（/status 的 preview，是这次预览的编号，0 是不要）。没有预览时页面只比一下这个
数字：不起进程、不建目录、不拷贝画面。CAM 屏幕上没有任何变化。这里的任何错误都只记一行，做菜优先。
"""

from __future__ import annotations

import os
import subprocess
import sys

from . import tape
from .bridge import BASE
from .harness import HERE, Helper, Paths

VIEWER = os.path.join(HERE, "viewer.py")


class Viewer(Helper):
    number = 0
    base = BASE

    def command(self) -> list[str]:
        return [sys.executable, VIEWER, self.paths.view_room, self.base, str(self.number)]

    def start(self, number: int) -> None:
        self.number = number
        self._spawn(stdout=subprocess.DEVNULL)


class Viewing:
    def __init__(self, paths: Paths, child: Viewer | None = None) -> None:
        self.paths = paths
        self.child = child or Viewer(paths)
        self.changed = False  # 预览进程有变化，要写进运行记录
        self.problem = ""  # 要写进 last_run.log 的一行
        self._made = False  # 交接目录是不是本实例建的：不是就不删
        self._used = 0  # 已经开过的那次：它自己停了不再拉起来，由 Bridge 换新的编号

    def poll(self, wanted: int) -> None:
        """主循环每圈调用，不等任何东西。"""
        try:
            self._check(wanted)
        except Exception as exc:
            self.problem = f"开不了（{type(exc).__name__}）"
            self._close()

    def _check(self, wanted: int) -> None:
        child = self.child
        if child.process is not None:
            if child.reap():
                code, asked = child._status(), child.stopping
                child.stop()
                self.changed = True
                self._close()
                if code != 0 and not asked:
                    self.problem = f"预览进程意外停了（退出码 {code}）"
            elif wanted != child.number:
                child.ask()  # 它多半已经从 Bridge 那条连接知道了
        elif wanted and wanted != self._used and child.clean:
            self._used = wanted
            tape.close(self.paths.view_room)
            os.mkdir(self.paths.view_room, 0o700)
            self._made = True
            child.start(wanted)
            self.changed = True

    def _close(self) -> None:
        if self._made and not tape.close(self.paths.view_room):
            self.problem = "交接目录删不掉，退出 NomaCook 前最新一帧画面会一直留在内存里"

    def not_recorded(self, why: str) -> None:
        """运行记录写不进去：没登记上的进程下次启动核实不了，收掉，这次不开。"""
        self.problem = f"运行记录写不进去（{why}），做菜照常"
        self.child.ask()

    def ask(self) -> None:
        self.child.ask()

    def stop(self) -> bool:
        clean = self.child.stop()
        self._close()
        return clean
