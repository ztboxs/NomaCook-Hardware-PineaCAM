"""从首页打开时脱离首页服务，退出时把首页拉回来。

首页（launcher.service，Type=simple、Restart=no）拉起的应用在它的 cgroup 里。Harness 1.1.13 启动时
会自己逃逸：只把它自己移到根 cgroup、setsid、`pkill -9 -f launcher_daemon`。首页主进程被杀后
systemd 清理整个 cgroup，留在里面的 NomaCook 会被一起杀掉，屏幕黑、首页不回来（板上实测）。

所以 NomaCook 在启动 Harness 之前照预装外壳的做法先自己逃逸：写 /sys/fs/cgroup/cgroup.procs，
核实已经不在 launcher.service 里，setsid（失败忽略），再 `pkill -9 -f launcher_daemon`（必须 -9：
daemon 处理 TERM 时会先杀它启动的应用）。只有复读成功且确认已不在 launcher.service 里才杀
daemon；读不了、解析不了、写入失败都当作失败：不杀、不启动 Harness，提示后安全退出。
Harness 继承根 cgroup，它自己的逃逸检查会跳过。

无界面的 Harness 退出时不会恢复首页，所以只有本实例这次真的杀过 daemon，退出的最后一步才发一条
脱离本进程的后台命令：等 NomaCook 进程退出后再等 2 秒，才 `systemctl start launcher.service`。
首页必须在 NomaCook 彻底放开显示（进程退出）之后再起：板上实测 NomaCook 还占着 /dev/ax*、/dev/fb*
时拉起首页，首页会因显示初始化失败退出、弹「App launcher error」。因已有实例、设备被占用等原因没走到这一步就退出的，
不拉首页：首页可能是别的前台应用让它停下的。
"""

from __future__ import annotations

import os
import subprocess
import sys
from collections.abc import Callable
from typing import Any

from .harness import Notice

SERVICE = "launcher.service"
# $1 是 NomaCook 的进程号，$2 是最多查几次（每次 0.2 秒）：等它退出，再等 2 秒放开显示，然后拉起首页。
# 等到时它还在（可能卡在释放显示），就放弃这次拉首页，免得首页在显示还被占着时起来。
RESTORE_SCRIPT = (
    'i=0; while kill -0 "$1" 2>/dev/null && [ "$i" -lt "$2" ]; do sleep 0.2; i=$((i+1)); done; '
    'kill -0 "$1" 2>/dev/null && exit 0; '
    "sleep 2; exec systemctl start " + SERVICE
)
RESTORE_CHECKS = 100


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

    def inside_launcher(self) -> bool | None:
        """是否在首页服务的 cgroup 里。读不了或格式不对返回 None（不知道）。"""
        try:
            with open(self.cgroup, encoding="utf-8", errors="replace") as file:
                lines = file.read().split()
        except OSError:
            return None
        # 每行是「层级编号:控制器:绝对路径」。按前两个冒号切开，编号不是数字或缺路径都算不知道。
        parts = [line.split(":", 2) for line in lines]
        if not parts or any(len(p) != 3 or not p[0].isdigit() or not p[2].startswith("/") for p in parts):
            return None
        return any(SERVICE in p[2] for p in parts)

    def leave_launcher(self) -> None:
        """在启动 Harness 之前调用。确认不在首页服务里就什么都不做。"""
        if not self.enabled:
            return
        inside = self.inside_launcher()
        if inside is False:
            return
        if inside is None:
            raise self._stuck()
        try:
            self.write(self.procs, str(self.pid))
        except OSError:
            raise self._stuck() from None
        if self.inside_launcher() is not False:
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

    def restore(self) -> None:
        """退出的最后一步：只有本实例这次杀过首页，才发后台命令在本进程退出后拉起它，不等结果。"""
        if not self.enabled or not self.killed_daemon:
            return
        self.popen(
            ["sh", "-c", RESTORE_SCRIPT, "nomacook-home", str(self.pid), str(RESTORE_CHECKS)],
            stdin=subprocess.DEVNULL,
            stdout=subprocess.DEVNULL,
            stderr=subprocess.DEVNULL,
            start_new_session=True,
            close_fds=True,
        )
