"""从首页打开时脱离首页服务，退出时把首页拉回来。

首页（launcher.service，Type=simple、Restart=no）拉起的应用在它的 cgroup 里。Harness 1.1.13 启动时
会自己逃逸：只把它自己移到根 cgroup、setsid、`pkill -9 -f launcher_daemon`。首页主进程被杀后
systemd 清理整个 cgroup，留在里面的 NomaCook 会被一起杀掉，屏幕黑、首页不回来（板上实测）。

所以 NomaCook 在启动 Harness 之前照预装外壳的做法先自己逃逸：写 /sys/fs/cgroup/cgroup.procs，
核实已经不在 launcher.service 里，setsid（失败忽略），再 `pkill -9 -f launcher_daemon`（必须 -9：
daemon 处理 TERM 时会先杀它启动的应用）。迁移失败就不杀 daemon，提示后安全退出。
Harness 继承根 cgroup，它自己的逃逸检查会跳过。

无界面的 Harness 退出时不会恢复首页，所以 NomaCook 退出时：本次杀过 daemon，或首页服务不在运行，
就在后台执行 `systemctl start launcher.service`，不等它。
"""

from __future__ import annotations

import os
import subprocess
import sys
from collections.abc import Callable
from typing import Any

from .harness import Notice

SERVICE = "launcher.service"


def _write(path: str, text: str) -> None:
    # cgroup.procs 一次 write 写一个进程号。
    fd = os.open(path, os.O_WRONLY)
    try:
        os.write(fd, text.encode())
    finally:
        os.close(fd)


class Home:
    def __init__(
        self,
        *,
        cgroup: str = "/proc/self/cgroup",
        procs: str = "/sys/fs/cgroup/cgroup.procs",
        pid: int | None = None,
        run: Callable[..., Any] = subprocess.run,
        popen: Callable[..., Any] = subprocess.Popen,
        setsid: Callable[[], Any] = os.setsid,
        write: Callable[[str, str], None] = _write,
        enabled: bool | None = None,
    ) -> None:
        self.cgroup = cgroup
        self.procs = procs
        self.pid = os.getpid() if pid is None else pid
        self.run = run
        self.popen = popen
        self.setsid = setsid
        self.write = write
        self.enabled = sys.platform.startswith("linux") if enabled is None else enabled
        self.killed_daemon = False

    def inside_launcher(self) -> bool:
        try:
            with open(self.cgroup, encoding="utf-8", errors="replace") as file:
                return SERVICE in file.read()
        except OSError:
            return False

    def leave_launcher(self) -> None:
        """在启动 Harness 之前调用。不在首页服务里就什么都不做。"""
        if not self.enabled or not self.inside_launcher():
            return
        try:
            self.write(self.procs, str(self.pid))
        except OSError:
            raise self._stuck() from None
        if self.inside_launcher():
            raise self._stuck()
        try:
            self.setsid()
        except OSError:
            pass  # 已经是进程组组长时会失败，不影响
        done = self.run(["pkill", "-9", "-f", "launcher_daemon"], stdin=subprocess.DEVNULL,
                        stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL, timeout=5, check=False)
        self.killed_daemon = getattr(done, "returncode", 1) == 0

    @staticmethod
    def _stuck() -> Notice:
        return Notice(
            "NomaCook 没能脱离首页",
            "继续启动会让首页和语音一起被关掉，这次不启动。请重启设备后再试。",
        )

    def running(self) -> bool:
        try:
            done = self.run(["systemctl", "is-active", "--quiet", SERVICE], stdin=subprocess.DEVNULL,
                            stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL, timeout=5, check=False)
        except (OSError, subprocess.SubprocessError):
            return False
        return getattr(done, "returncode", 1) == 0

    def restore(self) -> None:
        """退出时调用：本次杀过首页，或首页不在运行，就在后台拉起它，不等结果。"""
        if not self.enabled:
            return
        if not self.killed_daemon and self.running():
            return
        self.popen(
            ["systemctl", "start", SERVICE],
            stdin=subprocess.DEVNULL,
            stdout=subprocess.DEVNULL,
            stderr=subprocess.DEVNULL,
            start_new_session=True,
            close_fds=True,
        )
