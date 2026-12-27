"""启动和停止预装的无界面 Harness 和摄像头进程。不改 /maixapp/modelbest/ 下的任何文件，busy 标记除外。"""

from __future__ import annotations

import hashlib
import json
import os
import signal
import subprocess
import sys
import time
from dataclasses import dataclass
from pathlib import Path

from .camera_host import WANT
from .feeder import DOOR, DOOR_ENV
from .feeder import STDERR_ENV as FEEDER_STDERR_ENV
from .logs import reset_log
from .settings import read_json

HERE = os.path.dirname(os.path.abspath(__file__))
LAUNCHER = os.path.join(HERE, "launch.py")
CAMERA_HOST = os.path.join(HERE, "camera_host.py")
FEEDER = os.path.join(HERE, "feeder.py")

NAME = "o5-harness-rs"


@dataclass(frozen=True)
class Paths:
    app_dir: str = "/maixapp/modelbest/current/apps/map_omni_cam2"
    config: str = "/root/nomacook_o5_config.json"
    log: str = "/tmp/nomacook_o5.log"
    busy: str = "/maixapp/modelbest/run/busy"
    # 预装 map_demos/binding.py 的默认位置。只检查是否存在，不读内容。
    binding: str = "/root/.config/modelbest/binding.json"
    # 只属于 NomaCook 的运行记录：页面和 Harness 的进程号、启动时间，用来在下次启动时核实 busy 归属。
    # 不放在 OTA 管理的 /maixapp/modelbest/ 下（那里只写 busy）。
    owner: str = "/root/nomacook_cam_owner.json"
    # 运行锁：NomaCook 运行期间一直持有，两个实例的启动和恢复不会交错。
    lock: str = "/root/nomacook_cam.lock"
    proc: str = "/proc"
    # 取景画面（feeder 写、页面读的内存文件），见 preview.py。
    preview: str = "/dev/shm/nomacook_preview.rgb"
    # Harness 启动的 feeder.py 从这里连上摄像头进程。
    camera_door: str = DOOR
    # 设置页的音量等，只属于 NomaCook，见 settings.py。
    settings: str = "/root/nomacook_cam_settings.json"
    # 录屏，见 recording.py：开关、交接目录和状态在内存里，重启板子就没了；录像在 root 才能读的目录。
    record_switch: str = "/dev/shm/nomacook_record.on"
    record_room: str = "/dev/shm/nomacook_record"
    record_status: str = "/dev/shm/nomacook_record.json"
    recordings: str = "/root/nomacook_recordings"
    # 手机预览的交接目录，见 viewing.py。和录屏各用各的，可以同时开。
    view_room: str = "/dev/shm/nomacook_view"

    @property
    def binary(self) -> str:
        return os.path.join(self.app_dir, NAME)

    @property
    def official_feeder(self) -> str:
        return os.path.join(self.app_dir, "feeder_camera.py")


TRACE_ENV = "PAXUEJI_TRACE"
BUSY_NOTICE = (
    "摄像头或麦克风被占用",
    "请回到首页，退出正在用摄像头或麦克风的应用，再打开 NomaCook。还不行就重启板子。",
)


class Notice(Exception):
    """开不了的原因，只含适合显示在屏幕上的短句。

    occupied：别的应用（首页 O5、另一个 NomaCook、busy 的持有人）正占着设备。这时屏幕可能正被它用着，
    不能开屏显示提示，只写到 stderr。
    """

    def __init__(self, title: str, detail: str = "", *, occupied: bool = False) -> None:
        super().__init__(title)
        self.title = title
        self.detail = detail
        self.occupied = occupied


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
        if (comm == NAME or os.path.basename(argv0) == NAME) and running(proc, pid, process_identity(proc, pid)):
            # 已退出（僵尸）或刚消失的不算在运行。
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


def boot_id(proc: str) -> str:
    """本次开机的编号。换了一次开机，旧记录里的进程号和启动时间就都不算数。"""
    return _read(f"{proc}/sys/kernel/random/boot_id").strip()


def running(proc: str, pid: int, identity: str | None) -> bool:
    """进程号还是那个进程（启动时间一致，没有退出成僵尸）且还在。"""
    if identity is None or process_identity(proc, pid) != identity:
        return False
    try:
        os.kill(pid, 0)
    except ProcessLookupError:
        return False
    except OSError:
        return True
    return True


def terminate(proc: str, targets: dict[int, str], term_wait: float, kill_wait: float) -> dict[int, str]:
    """先 SIGTERM，term_wait 秒后仍在再 SIGKILL，再等 kill_wait 秒。返回仍然活着的进程。

    只给启动时间仍然一致的进程发信号。
    """
    alive = {pid: identity for pid, identity in targets.items() if running(proc, pid, identity)}
    for sig, wait in ((signal.SIGTERM, term_wait), (signal.SIGKILL, kill_wait)):
        for pid, identity in list(alive.items()):
            if process_identity(proc, pid) == identity:
                try:
                    os.kill(pid, sig)
                except OSError:
                    pass
        deadline = time.monotonic() + wait
        while alive:
            alive = {pid: identity for pid, identity in alive.items() if running(proc, pid, identity)}
            if not alive or time.monotonic() >= deadline:
                break
            time.sleep(0.05)
        if not alive:
            break
    return alive


def preflight(paths: Paths) -> None:
    if harness_pids(paths.proc):
        raise Notice("请先退出 O5 Harness", "首页的 O5 Harness 正在运行，两个不能同时开。", occupied=True)
    if not os.path.exists(paths.binding):
        raise Notice("请先在 O5 Harness 里扫码绑定", "绑定以后再打开 NomaCook。")
    if not os.access(paths.binary, os.X_OK):
        raise Notice("没有找到 O5 Harness", "请确认系统已经升级到带 O5 Harness 的版本。")
    if os.path.islink(paths.config):
        raise Notice("NomaCook 语音配置不能是链接", "请删掉这个链接，再运行 make_harness_config.py。")
    if not os.path.isfile(paths.config):
        raise Notice("还没有 NomaCook 语音配置", "请按说明运行 make_harness_config.py。")
    if not _uses_our_feeder(paths.config):
        # 不拦的话 Harness 会自己再开一次摄像头，和摄像头进程抢，严重时整机重启。
        raise Notice("NomaCook 语音配置是旧的", "请按说明重新运行 make_harness_config.py。")


def digest(path: str) -> str:
    """文件内容的摘要；读不了是空的。"""
    try:
        return hashlib.sha256(Path(path).read_bytes()).hexdigest()
    except OSError:
        return ""


def _uses_our_feeder(config: str) -> bool:
    device = read_json(config).get("device")
    path = device.get("cameraFeederPath") if isinstance(device, dict) else None
    return isinstance(path, str) and path.endswith("/nomacook_page/feeder.py")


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
            raise Notice(*BUSY_NOTICE, occupied=True) from None
        self.claimed = True

    def owned(self) -> bool:
        """标记仍是本进程写的（没有 modelbest 目录、不需要标记时也算）。"""
        if self.skipped:
            return True
        try:
            return self.claimed and self.path.read_text().strip() == self.pid
        except OSError:
            return False

    def release(self) -> bool:
        """只删内容是自己进程号的标记。返回自己的标记是否已经不在（没删掉时返回 False）。"""
        if not self.claimed:
            return True
        try:
            if self.path.read_text().strip() == self.pid:
                self.path.unlink()
        except FileNotFoundError:
            pass
        except OSError:
            return False
        self.claimed = False
        return True


class Child:
    """页面启动的子进程（Harness、摄像头进程、录制进程、手机预览进程）和它们各自的辅助进程。

    进程归属：以新会话启动，进程组号就是它的进程号，辅助进程（官方 feeder、录放音）
    默认留在这个组里。运行中定期记下它的子孙进程和启动时间。发现它退出时先不回收（僵尸占着进程号，
    号码不会被复用），立即清掉组里和记下的进程，再回收。
    清理只杀启动时间仍然一致的进程；根进程号已被别的程序复用时，不按组或子进程去找。
    """

    TRACK_EVERY = 1.0
    GONE_WAIT = 2.0

    def __init__(
        self,
        paths: Paths,
        popen=subprocess.Popen,
        term_wait: float = 5.0,
        guard: bool | None = None,
    ) -> None:
        self.paths = paths
        self.popen = popen
        self.term_wait = term_wait
        # Linux 上经 launch.py 启动，设父进程死亡信号。
        self.guard = sys.platform.startswith("linux") if guard is None else guard
        # 清理后仍然活着的进程（进程号 → 启动时间）。不为空时不能重启，也不能让出 busy。
        self.survivors: dict[int, str] = {}
        self.process: subprocess.Popen | None = None
        self.stopping = False
        self.code: int | None = None
        self.identity: str | None = None
        self.owned: dict[int, str] = {}
        # 跟踪到的进程的命令行，写进运行记录，下次启动时用来核实归属。
        self.cmdlines: dict[int, str] = {}
        # 跟踪到新进程后置位，由页面写进运行记录后清掉。
        self.changed = False
        self._next_track = 0.0
        self._asked: float | None = None  # 什么时候发的 SIGTERM，见 ask

    def command(self) -> list[str]:
        raise NotImplementedError

    @property
    def clean(self) -> bool:
        """上一次清理是否把它留下的进程都收干净了。"""
        return not self.survivors

    def _spawn(self, **options) -> None:  # noqa: ANN003
        if self.survivors:
            raise Notice("上次的语音程序还没退出", "请退出 NomaCook，等一会儿再打开；还不行就重启设备。")
        self.stopping = False
        self._asked = None
        self.code = None
        self.owned = {}
        self.cmdlines = {}
        argv = self.command()
        if self.guard:
            argv = [sys.executable, "-I", LAUNCHER, str(os.getpid()), *argv]
        self.process = self.popen(argv, stdin=subprocess.DEVNULL, close_fds=True, start_new_session=True, **options)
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
        proc = self.paths.proc
        for pid, identity in list(self.owned.items()):
            if not running(proc, pid, identity):
                # 已确认退出（例如打断后重建的 aplay）：从记录里拿掉，记录只留活着的。
                del self.owned[pid]
                self.cmdlines.pop(pid, None)
                self.changed = True
        for pid, identity in descendants(proc, root) + group_members(proc, root):
            if self.owned.get(pid) != identity and running(proc, pid, identity):
                self.owned[pid] = identity
                self.cmdlines[pid] = _read(f"{proc}/{pid}/cmdline")
                self.changed = True
            elif self.owned.get(pid) == identity:
                # 同一个进程 exec 成了别的程序（nice → python3、launch.py → 官方 feeder）：命令行跟着更新，
                # 恢复时按命令行核实才对得上。
                line = _read(f"{proc}/{pid}/cmdline")
                if line and line != self.cmdlines.get(pid):
                    self.cmdlines[pid] = line
                    self.changed = True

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

    def _cleanup(self) -> bool:
        """SIGKILL Harness 留下的进程，等它们真正退出。

        到时还活着的进程（信号发不出去、退出慢）记在 survivors 里，不当成已经清完。
        """
        proc = self.paths.proc
        targets = {**self._targets(), **self.survivors}
        alive = {pid: identity for pid, identity in targets.items() if running(proc, pid, identity)}
        for pid, identity in alive.items():
            if process_identity(proc, pid) == identity:
                try:
                    os.kill(pid, signal.SIGKILL)
                except OSError:
                    pass
        deadline = time.monotonic() + self.GONE_WAIT
        while alive:
            alive = {pid: identity for pid, identity in alive.items() if running(proc, pid, identity)}
            if not alive or time.monotonic() >= deadline:
                break
            time.sleep(0.05)
        self.survivors = dict(alive)
        self.owned = dict(alive)
        return not alive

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

    def ask(self) -> None:
        """让它停，不等。之后 exited 不再当成意外退出；settled 为真时调 stop 收尾。"""
        if self.process is None or self.stopping:
            return
        self.track()
        self.stopping = True
        self._asked = time.monotonic()
        if self._status() is None:
            try:
                self.process.send_signal(signal.SIGTERM)
            except OSError:
                pass

    def settled(self) -> bool:
        """ask 之后：已经退出，或等满 term_wait 该强制了。"""
        return (
            self.process is None
            or self._status() is not None
            or time.monotonic() - (self._asked or 0.0) >= self.term_wait
        )

    def stop(self) -> bool:
        """先 SIGTERM，等 term_wait 秒仍在再 SIGKILL；再清掉它留下的进程，最后回收。

        返回是否全部收干净。没收干净时保留进程句柄和 survivors，不当成已停。
        """
        process = self.process
        if process is None:
            if self.survivors:
                self._retry()
            return self.clean
        self.ask()
        if self._status() is None:
            left = self.term_wait - (time.monotonic() - (self._asked or 0.0))
            if self._wait_status(max(0.0, left)) is None:
                try:
                    process.kill()
                except OSError:
                    pass
                self._wait_status(self.GONE_WAIT + self.term_wait)
        self._cleanup()
        try:
            process.wait(self.GONE_WAIT)
        except subprocess.TimeoutExpired:
            # 根进程 SIGKILL 后仍没退出：保留句柄和身份，交给下一次清理或下次启动的恢复。
            if self.identity is not None:
                self.survivors[process.pid] = self.identity
            return False
        self.process = None
        return self.clean

    def _retry(self) -> None:
        proc = self.paths.proc
        self.survivors = terminate(proc, self.survivors, 0.0, self.GONE_WAIT)
        self.owned = dict(self.survivors)

    def record(self) -> tuple[list | None, list]:
        """写进运行记录：它自己，和跟踪到的、没收干净的进程（进程号、启动时间、命令行）。"""
        process = self.process
        root = None
        if process is not None and self.identity:
            # exec 之后 /proc/<pid>/cmdline 就是这条命令（以 \0 分隔并结尾）。
            root = [process.pid, self.identity, "\0".join(self.command()) + "\0"]
        procs = {**self.owned, **self.survivors}
        procs.pop(process.pid if process is not None else 0, None)
        return root, sorted([pid, identity, self.cmdlines.get(pid, "")] for pid, identity in procs.items())


class Helper(Child):
    """录制、预览这类自己没有子进程的：不用每秒去翻一遍 /proc，主循环里只看不等。"""

    def track(self) -> None:
        pass

    def reap(self) -> bool:
        """停了没有。到时还没退出就强制，下一次再来看。"""
        if self._status() is None:
            if self.stopping and self.settled() and self.process is not None:
                self.process.kill()
            return False
        return True


class Harness(Child):
    """无界面 Harness。标准输出丢弃：里面有和日志相同的口播文字。"""

    log_inode: int | None = None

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
        self.log_inode = reset_log(self.paths.log)
        # Harness 自己的输出丢弃；feeder.py 的提示经这个描述符写到页面的 stderr（last_run.log）。
        # Harness 启动 feeder 时不关描述符，它一路传下去。
        notices = os.dup(2)
        try:
            self._spawn(
                # 必须在程序目录启动：Harness 每次连接调用同目录的 map_sign.py 签名。
                cwd=self.paths.app_dir,
                stdout=subprocess.DEVNULL,
                stderr=subprocess.DEVNULL,
                pass_fds=(notices,),
                env={
                    **os.environ,
                    # 支持的 Harness 会写语音块 trace，屏幕据此判断在说；预装版不认这个变量，不影响运行。
                    TRACE_ENV: "1",
                    FEEDER_STDERR_ENV: str(notices),
                    DOOR_ENV: self.paths.camera_door,
                },
            )
        finally:
            os.close(notices)


def camera_args(config: str) -> list[str]:
    """按 NomaCook 专用配置的 video 猜 Harness 会给 feeder 什么参数（写法对照拍学机源码 feeder.rs）。

    预装 1.1.13 的写法没有源码可查：猜错时摄像头进程会报告真正的参数，页面重开一次并记住。
    """
    video = read_json(config).get("video")
    video = video if isinstance(video, dict) else {}

    def number(name: str, default: int) -> str:
        value = video.get(name)
        return str(value if type(value) is int and value > 0 else default)

    args = [number("width", 512), number("height", 384), "--fps", number("fps", 15)]
    return args + [f"--{name}" for name in ("hmirror", "vflip") if video.get(name) is True]


class Camera(Child):
    """摄像头进程（camera_host.py）：NomaCook 打开期间一直开着，见那边的说明。"""

    args: list[str] = []

    def command(self) -> list[str]:
        door, path = self.paths.camera_door, self.paths.preview
        rooms = [self.paths.record_room, self.paths.view_room]
        return [sys.executable, CAMERA_HOST, door, path, *rooms, self.paths.official_feeder, *self.args]

    def start(self, args: list[str]) -> None:
        self.args = args
        self._spawn(stdout=subprocess.PIPE)

    @property
    def alive(self) -> bool:
        return self.process is not None and self.code is None and not self.stopping

    def wanted(self) -> list[str] | None:
        """它因为 Harness 要别的参数而退出时，那组参数。"""
        if self.code != WANT or self.process is None or self.process.stdout is None:
            return None
        try:
            value = json.loads(self.process.stdout.read())
        except ValueError:
            return None
        return value if isinstance(value, list) and all(isinstance(arg, str) for arg in value) else None

    def stop(self) -> bool:
        pipe = self.process.stdout if self.process is not None else None
        clean = super().stop()
        if pipe is not None:
            pipe.close()
        return clean
