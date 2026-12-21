"""启动和停止预装的无界面 Harness。不改 /maixapp/modelbest/ 下的任何文件，busy 标记除外。"""

from __future__ import annotations

import os
import signal
import subprocess
import time
from dataclasses import dataclass
from pathlib import Path

from .logs import reset_log

NAME = "o5-harness-rs"


@dataclass(frozen=True)
class Paths:
    app_dir: str = "/maixapp/modelbest/current/apps/map_omni_cam2"
    config: str = "/root/nomacook_o5_config.json"
    log: str = "/tmp/nomacook_o5.log"
    busy: str = "/maixapp/modelbest/run/busy"
    # 预装 map_demos/binding.py 的默认位置。只检查是否存在，不读内容。
    binding: str = "/root/.config/modelbest/binding.json"
    proc: str = "/proc"

    @property
    def binary(self) -> str:
        return os.path.join(self.app_dir, NAME)


class Notice(Exception):
    """开不了的原因，只含适合显示在屏幕上的短句。"""

    def __init__(self, title: str, detail: str = "") -> None:
        super().__init__(title)
        self.title = title
        self.detail = detail


def _read(path: str) -> str:
    try:
        with open(path, "rb") as file:
            return file.read(4096).decode("utf-8", "replace")
    except OSError:
        return ""


def _stat_fields(proc: str, pid: int) -> list[str]:
    """/proc/<pid>/stat 里进程名之后的字段（进程名可能带空格和括号）。"""
    raw = _read(f"{proc}/{pid}/stat")
    end = raw.rfind(")")
    return raw[end + 2 :].split() if end > 0 else []


def _pids(proc: str) -> list[int]:
    try:
        return [int(name) for name in os.listdir(proc) if name.isdigit()]
    except OSError:
        return []


def harness_pids(proc: str = "/proc") -> list[int]:
    """正在运行的 Harness。按进程名和程序路径判断，同一时间只能有一个。"""
    found = []
    for pid in _pids(proc):
        comm = _read(f"{proc}/{pid}/comm").strip()
        argv0 = _read(f"{proc}/{pid}/cmdline").split("\0", 1)[0]
        if comm == NAME or os.path.basename(argv0) == NAME:
            found.append(pid)
    return sorted(found)


def process_identity(proc: str, pid: int) -> str | None:
    """进程启动时间，用来确认 PID 没有被别的进程复用。"""
    fields = _stat_fields(proc, pid)
    return fields[19] if len(fields) > 19 else None


def descendants(proc: str, root: int) -> list[tuple[int, str]]:
    """root 的全部子孙进程和各自的启动时间。"""
    children: dict[int, list[int]] = {}
    for pid in _pids(proc):
        fields = _stat_fields(proc, pid)
        if len(fields) > 1 and fields[1].isdigit():
            children.setdefault(int(fields[1]), []).append(pid)
    found, queue = [], [root]
    while queue:
        for child in children.get(queue.pop(), []):
            identity = process_identity(proc, child)
            if identity is not None:
                found.append((child, identity))
                queue.append(child)
    return found


def preflight(paths: Paths) -> None:
    if harness_pids(paths.proc):
        raise Notice("请先退出 O5 Harness", "首页的 O5 Harness 正在运行，两个不能同时开。")
    if not os.path.exists(paths.binding):
        raise Notice("请先在 O5 Harness 里扫码绑定", "绑定以后再打开 NomaCook。")
    if not os.access(paths.binary, os.X_OK):
        raise Notice("没有找到 O5 Harness", "请确认系统已经升级到带 O5 Harness 的版本。")
    if not os.path.isfile(paths.config):
        raise Notice("还没有 NomaCook 语音配置", "请按说明运行 make_harness_config.py。")


class Busy:
    """/maixapp/modelbest/run/busy：使用摄像头、麦克风和模型期间写入本进程号，防止 OTA 中途升级。"""

    def __init__(self, path: str, pid: int | None = None) -> None:
        self.path = Path(path)
        self.pid = str(pid if pid is not None else os.getpid())
        self.claimed = False

    def claim(self) -> None:
        if not self.path.parent.parent.is_dir():
            return
        self.path.parent.mkdir(exist_ok=True)
        try:
            with self.path.open("x") as file:
                file.write(self.pid)
        except FileExistsError:
            raise Notice("设备正忙", "另一个应用正在使用摄像头或麦克风，请先退出它。") from None
        self.claimed = True

    def release(self) -> None:
        """只删内容是自己进程号的标记。"""
        if not self.claimed:
            return
        try:
            if self.path.read_text().strip() == self.pid:
                self.path.unlink()
        except OSError:
            pass
        self.claimed = False


class Harness:
    """以子进程运行无界面 Harness。标准输出丢弃：里面有和日志相同的口播文字。"""

    def __init__(self, paths: Paths, popen=subprocess.Popen, term_wait: float = 5.0) -> None:
        self.paths = paths
        self.popen = popen
        self.term_wait = term_wait
        self.process: subprocess.Popen | None = None
        self.stopping = False

    def command(self) -> list[str]:
        return [
            self.paths.binary,
            "--headless",
            "--config",
            self.paths.config,
            "--log-file",
            self.paths.log,
        ]

    def start(self) -> None:
        reset_log(self.paths.log)
        self.stopping = False
        # 必须在程序目录启动：Harness 每次连接调用同目录的 map_sign.py 签名。
        self.process = self.popen(
            self.command(),
            cwd=self.paths.app_dir,
            stdin=subprocess.DEVNULL,
            stdout=subprocess.DEVNULL,
            stderr=subprocess.DEVNULL,
            close_fds=True,
        )

    def exited(self) -> int | None:
        """意外退出时返回退出码，仍在运行或是我们让它停的返回 None。"""
        if self.process is None or self.stopping:
            return None
        return self.process.poll()

    def stop(self) -> None:
        """先 SIGTERM，等 term_wait 秒仍在再 SIGKILL；再清掉它留下的子进程（摄像头、音频辅助进程）。"""
        process = self.process
        if process is None:
            return
        self.stopping = True
        helpers = descendants(self.paths.proc, process.pid)
        if process.poll() is None:
            try:
                process.send_signal(signal.SIGTERM)
            except OSError:
                pass
            try:
                process.wait(self.term_wait)
            except subprocess.TimeoutExpired:
                try:
                    process.kill()
                except OSError:
                    pass
                process.wait()
        for pid, identity in helpers:
            # 进程号可能已经被复用，启动时间一致才是原来的子进程。
            if process_identity(self.paths.proc, pid) == identity:
                try:
                    os.kill(pid, signal.SIGKILL)
                except OSError:
                    pass
        if helpers:
            time.sleep(0.6)
        self.process = None
