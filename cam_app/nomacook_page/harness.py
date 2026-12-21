"""启动和停止预装的无界面 Harness。不改 /maixapp/modelbest/ 下的任何文件，busy 标记除外。"""

from __future__ import annotations

import os
import signal
import subprocess
import sys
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


def _start_time(proc: str, pid: int) -> str | None:
    """启动时间，含已退出未回收（僵尸）的进程。"""
    fields = _stat_fields(proc, pid)
    return fields[19] if len(fields) > 19 else None


def process_identity(proc: str, pid: int) -> str | None:
    """进程启动时间，用来确认 PID 没有被别的进程复用。已退出（僵尸）的进程算不在。"""
    fields = _stat_fields(proc, pid)
    if len(fields) <= 19 or fields[0] == "Z":
        return None
    return fields[19]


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


def group_members(proc: str, leader: int) -> list[tuple[int, str]]:
    """以 leader 为进程组和会话的进程（Harness 以新会话启动，辅助进程默认留在组里）。"""
    found = []
    for pid in _pids(proc):
        fields = _stat_fields(proc, pid)
        if len(fields) > 3 and fields[2] == str(leader) and fields[3] == str(leader):
            identity = process_identity(proc, pid)
            if identity is not None:
                found.append((pid, identity))
    return found


def _die_with_parent() -> None:
    """Linux：本应用意外被杀时，内核给 Harness 发 SIGTERM，不留下没人管的 Harness。"""
    try:
        import ctypes

        ctypes.CDLL(None, use_errno=True).prctl(1, signal.SIGTERM)  # PR_SET_PDEATHSIG
    except Exception:
        pass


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
        self.skipped = False

    def claim(self) -> None:
        if not self.path.parent.parent.is_dir():
            self.skipped = True
            return
        self.path.parent.mkdir(exist_ok=True)
        try:
            with self.path.open("x") as file:
                file.write(self.pid)
        except FileExistsError:
            raise Notice("设备正忙", "另一个应用正在使用摄像头或麦克风，请先退出它。") from None
        self.claimed = True

    def owned(self) -> bool:
        """标记仍是本进程写的（没有 modelbest 目录、不需要标记时也算）。"""
        if self.skipped:
            return True
        try:
            return self.claimed and self.path.read_text().strip() == self.pid
        except OSError:
            return False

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
    """以子进程运行无界面 Harness。标准输出丢弃：里面有和日志相同的口播文字。

    进程归属：Harness 以新会话启动，进程组号就是它的进程号，辅助进程（摄像头、录放音）
    默认留在这个组里。运行中定期记下它的子孙进程和启动时间。发现它退出时先不回收
    （僵尸占着进程号，号码不会被复用），立即清掉组里和记下的进程，再回收。
    清理只杀启动时间仍然一致的进程；根进程号已被别的程序复用时，不按组或子进程去找。
    """

    TRACK_EVERY = 1.0
    GONE_WAIT = 2.0

    def __init__(self, paths: Paths, popen=subprocess.Popen, term_wait: float = 5.0) -> None:
        self.paths = paths
        self.popen = popen
        self.term_wait = term_wait
        self.process: subprocess.Popen | None = None
        self.stopping = False
        self.code: int | None = None
        self.identity: str | None = None
        self.owned: dict[int, str] = {}
        self._next_track = 0.0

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
        self.code = None
        self.owned = {}
        # 必须在程序目录启动：Harness 每次连接调用同目录的 map_sign.py 签名。
        options = {"preexec_fn": _die_with_parent} if sys.platform.startswith("linux") else {}
        self.process = self.popen(
            self.command(),
            cwd=self.paths.app_dir,
            stdin=subprocess.DEVNULL,
            stdout=subprocess.DEVNULL,
            stderr=subprocess.DEVNULL,
            close_fds=True,
            start_new_session=True,
            **options,
        )
        self.identity = _start_time(self.paths.proc, self.process.pid)
        self._next_track = 0.0
        self.track()

    # 归属

    def _root_state(self) -> str:
        """ours：根进程号还是这个 Harness（含未回收的僵尸）；gone：已不在；reused：被别的程序占用。"""
        process = self.process
        assert process is not None
        if not _stat_fields(self.paths.proc, process.pid):
            return "gone"
        start = _start_time(self.paths.proc, process.pid)
        return "ours" if self.identity is not None and start == self.identity else "reused"

    def track(self) -> None:
        """运行中记下 Harness 的子孙进程。每秒最多一次。"""
        if self.process is None or self.code is not None or self.stopping:
            return
        now = time.monotonic()
        if now < self._next_track:
            return
        self._next_track = now + self.TRACK_EVERY
        if self._root_state() != "ours":
            return
        root = self.process.pid
        for pid, identity in descendants(self.paths.proc, root) + group_members(self.paths.proc, root):
            self.owned[pid] = identity

    def _targets(self) -> dict[int, str]:
        process = self.process
        assert process is not None
        targets = dict(self.owned)
        state = self._root_state()
        if state == "ours":
            targets.update(descendants(self.paths.proc, process.pid))
        if state != "reused" and self.identity is not None:
            # 组里还有进程时，进程号被组占着不会分给别的程序，组里的就是 Harness 留下的。
            targets.update(group_members(self.paths.proc, process.pid))
        targets.pop(process.pid, None)
        return targets

    def _cleanup(self) -> None:
        """SIGKILL Harness 留下的进程，等它们真正退出。"""
        proc = self.paths.proc
        alive = {pid: identity for pid, identity in self._targets().items()
                 if process_identity(proc, pid) == identity}
        for pid in alive:
            try:
                os.kill(pid, signal.SIGKILL)
            except OSError:
                pass
        deadline = time.monotonic() + self.GONE_WAIT
        while alive and time.monotonic() < deadline:
            alive = {pid: identity for pid, identity in alive.items() if _running(proc, pid, identity)}
            if alive:
                time.sleep(0.05)
        self.owned = {}

    # 退出

    def _status(self) -> int | None:
        """退出码；还在运行返回 None。Linux 上用 WNOWAIT 只看不回收，进程号在清理前不会被复用。"""
        process = self.process
        assert process is not None
        if process.returncode is not None:
            return process.returncode
        waitid = getattr(os, "waitid", None)
        if waitid is not None and hasattr(os, "WNOWAIT"):
            try:
                info = waitid(os.P_PID, process.pid, os.WEXITED | os.WNOHANG | os.WNOWAIT)
            except OSError:
                return process.poll()
            if info is None:
                return None
            return info.si_status if info.si_code == os.CLD_EXITED else -info.si_status
        return process.poll()

    def _wait_status(self, timeout: float) -> int | None:
        deadline = time.monotonic() + timeout
        while True:
            status = self._status()
            if status is not None or time.monotonic() >= deadline:
                return status
            time.sleep(0.02)

    def exited(self) -> int | None:
        """意外退出时返回退出码，仍在运行或是我们让它停的返回 None。

        第一次发现退出时先清掉它留下的进程，清完才返回，之后才可能重启。
        """
        if self.process is None or self.stopping:
            return None
        if self.code is not None:
            return self.code
        status = self._status()
        if status is None:
            self.track()
            return None
        self._cleanup()
        self.process.wait()
        self.code = self.process.returncode if self.process.returncode is not None else status
        return self.code

    def stop(self) -> None:
        """先 SIGTERM，等 term_wait 秒仍在再 SIGKILL；再清掉它留下的进程，最后回收。"""
        process = self.process
        if process is None:
            return
        self.track()
        self.stopping = True
        if self._status() is None:
            try:
                process.send_signal(signal.SIGTERM)
            except OSError:
                pass
            if self._wait_status(self.term_wait) is None:
                try:
                    process.kill()
                except OSError:
                    pass
                self._wait_status(self.GONE_WAIT + self.term_wait)
        self._cleanup()
        try:
            process.wait(self.GONE_WAIT)
        except subprocess.TimeoutExpired:
            pass
        self.process = None


def _running(proc: str, pid: int, identity: str) -> bool:
    if process_identity(proc, pid) != identity:
        return False
    try:
        os.kill(pid, 0)
    except ProcessLookupError:
        return False
    except OSError:
        return True
    return True
