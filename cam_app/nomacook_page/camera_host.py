"""摄像头进程：NomaCook 打开期间一直开着，页面取景和 Harness 看画面都从它这里拿。

    python3 camera_host.py <socket> <取景文件> <录屏交接目录> <手机预览交接目录> <官方 feeder> [宽 高] [--fps N] [--hmirror] [--vflip]

摄像头反复开关会触发驱动错误，严重时整机重启，所以打开 NomaCook 只开一次，点开始、做完、再做一单、语音重启
都不关。它做这几件事：

0. 先整理一次内存（见 make_room）：缓解打开摄像头时板子整机重启，不是根治。
1. 经 launch.py 启动官方 feeder_camera.py 为子进程，参数原样传过去；子进程设父进程死亡信号，
   本进程没了时官方 feeder 跟着退出。
2. 每 3 帧取一帧，长宽各缩一半，原子写到 /dev/shm（见 preview.py），给页面当取景画面。
3. Harness 启动的 feeder.py 连上来，把 Harness 给它的那根管道的写端交过来（SCM_RIGHTS）。从下一帧开头起，
   官方 feeder 的输出（[u32 LE 长度][RGB888]）逐字节原样写进这根管道，不改内容；写不动就等，和官方
   feeder 直接写给 Harness 时一样，不多一次转手。没有人连着时帧读出来就丢掉，画面不会给任何人。
4. Harness 要的参数和现在开着的不一样：不凑合，把要的参数以 JSON 写到标准输出、以 WANT 退出，由页面先关屏
   再按新参数重开（摄像头必须先于屏幕打开）。
5. 负责人开了录屏（交接目录在）时，按要录的帧率（默认 15）用时间挑帧，挑中的给完 Harness 以后，把整帧连同它的时刻
   放进交接目录，由录制进程取走（见 tape.py、recorder.py）。只留最新一帧，不等录制进程。没挑中的和没开录屏时
   一样只是转发，不多做拷贝。没开时每帧只看一眼目录在不在。
6. 手机预览（见 viewer.py）用另一个交接目录，做法和录屏完全一样，各挑各的帧、各编各的号，互不影响。

退出：官方 feeder 退出、收到 SIGTERM/SIGINT/SIGHUP、或页面没了 → 收掉官方 feeder，删掉取景文件和 socket。
Harness 或 feeder.py 没了只断开那一根管道，摄像头照常。画面在本进程里只放内存，不打印、不落盘、不上传；
例外只有两个：开了录屏时录制进程会把它存到板子本机；手机预览时预览进程直接送给局域网里的那部手机，不落盘。只用标准库。
"""

from __future__ import annotations

import contextlib
import json
import os
import select
import signal
import socket
import struct
import subprocess
import sys
import time

try:
    from . import launch, preview, tape
except ImportError:  # 以脚本方式运行：同目录导入
    import launch  # type: ignore[no-redef]
    import preview  # type: ignore[no-redef]
    import tape  # type: ignore[no-redef]

EVERY = 3
CHUNK = 1 << 20
STOP_WAIT = 2.0
WANT = 3  # 退出码：Harness 要的参数不一样，见标准输出
HELLO_WAIT = 1.0
# 摄像头驱动初始化要 64 KiB 的连续内存（4 KiB 页的 order 4）。
BLOCK_ORDER = 4
# 整理后 64 KiB 以上的空闲块折合少于这么多个就再丢一次页面缓存。经验值，不是驱动给的数。
ENOUGH_BLOCKS = 128


def say(text: str) -> None:
    try:
        print(f"[nomacook_camera] {text}", file=sys.stderr, flush=True)
    except (OSError, ValueError):
        pass


def free_blocks(proc: str) -> int:
    """/proc/buddyinfo 里 64 KiB 及以上的空闲块，折合成多少个 64 KiB。格式不认识时抛 ValueError。"""
    total = zones = 0
    with open(os.path.join(proc, "buddyinfo"), encoding="ascii") as file:
        for line in file:
            words = line.split()  # Node 0, zone DMA32 <order 0 的块数> <order 1> …
            if len(words) <= 4 + BLOCK_ORDER or words[0] != "Node" or words[2] != "zone":
                raise ValueError("buddyinfo")
            total += sum(int(count) << i for i, count in enumerate(words[4 + BLOCK_ORDER :]))
            zones += 1
    if not zones:
        raise ValueError("buddyinfo")
    return total


def _poke(proc: str, name: str) -> None:
    fd = os.open(os.path.join(proc, "sys", "vm", name), os.O_WRONLY)
    try:
        os.write(fd, b"1\n")
    finally:
        os.close(fd)


def make_room(proc: str = "/proc") -> None:
    """官方 feeder 打开摄像头之前，把零碎的空闲内存拼成大块；还不够就丢掉干净的页面缓存再拼一次。

    板上有过一次：打开摄像头时 64 KiB 的分配失败，紧接着驱动非法访问，整机重启。两者的因果是推测。
    只改运行时状态；哪一步失败都照常启动。
    """
    start = time.monotonic()
    counts: list[int] = []
    dropped, problem = False, ""
    try:
        counts.append(free_blocks(proc))
        _poke(proc, "compact_memory")
        counts.append(free_blocks(proc))
        if counts[-1] < ENOUGH_BLOCKS:
            _poke(proc, "drop_caches")
            dropped = True
            _poke(proc, "compact_memory")
            counts.append(free_blocks(proc))
    except (OSError, ValueError) as exc:
        problem = f"，没做完：{type(exc).__name__}"
    blocks = "→".join(map(str, counts)) or "未知"
    cache = "丢了" if dropped else "没丢"
    say(f"整理内存：64 KiB 以上空闲块 {blocks}，{cache}页面缓存，{(time.monotonic() - start) * 1000:.0f} 毫秒{problem}")


def frame_size(argv: list[str]) -> tuple[int, int]:
    """和官方 feeder 同样解析宽高，默认 512×384。"""
    if len(argv) >= 2 and argv[0].isdigit() and argv[1].isdigit():
        return int(argv[0]), int(argv[1])
    return 512, 384


def _stop(signum: int, _frame: object) -> None:
    raise SystemExit(128 + signum)


def _finish(child: subprocess.Popen, ended: bool) -> None:
    """官方 feeder 的输出已经结束就先等它自己退出；还在就 SIGTERM，2 秒后仍在再 SIGKILL，最后回收。"""
    if ended:
        try:
            child.wait(STOP_WAIT)
        except subprocess.TimeoutExpired:
            pass
    if child.poll() is None:
        try:
            child.terminate()
            child.wait(STOP_WAIT)
        except subprocess.TimeoutExpired:
            child.kill()
    try:
        child.wait(STOP_WAIT)
    except subprocess.TimeoutExpired:
        pass


class Wanted(Exception):
    """Harness 要的参数和现在开着的不一样。"""


class Client:
    """连上来的 feeder.py：一条 socket 用来知道它还在不在，一个管道写端直通 Harness。"""

    def __init__(self, conn: socket.socket, out: int) -> None:
        self.conn = conn
        self.out = out
        # 写端只有我们在用（读端是另一个文件描述，不受影响）：写不动时才能同时留意对方还在不在。
        os.set_blocking(out, False)

    def gone(self) -> bool:
        return bool(select.select([self.conn], [], [], 0)[0])  # 对方不会再发东西，可读就是断开了

    def close(self) -> None:
        with contextlib.suppress(OSError):
            os.close(self.out)
        self.conn.close()


class Host:
    def __init__(self, listener: socket.socket, argv: list[str], parent: int) -> None:
        self.listener = listener
        self.argv = argv
        self.parent = parent
        self.client: Client | None = None

    def _check_page(self) -> None:
        if os.getppid() != self.parent:
            raise SystemExit(0)  # 页面没了

    def welcome(self) -> None:
        """在两帧之间调用：换人只发生在帧的开头。"""
        self._check_page()
        if self.client is not None and self.client.gone():
            self.drop()
        if self.client is not None:
            return
        try:
            conn, _ = self.listener.accept()
        except OSError:
            return  # 没有人在等
        fds: list[int] = []
        try:
            conn.settimeout(HELLO_WAIT)
            raw, fds, _, _ = socket.recv_fds(conn, 4096, 1)
            argv = json.loads(raw)
            if len(fds) != 1 or not isinstance(argv, list) or not all(isinstance(arg, str) for arg in argv):
                raise ValueError("hello")
            if argv != self.argv:
                raise Wanted(argv)
            conn.sendall(b"1")
            self.client = Client(conn, fds[0])
        except (OSError, ValueError):
            self._refuse(conn, fds)
        except Wanted:
            self._refuse(conn, fds)
            raise

    @staticmethod
    def _refuse(conn: socket.socket, fds: list[int]) -> None:
        for fd in fds:
            os.close(fd)
        conn.close()

    def drop(self) -> None:
        if self.client is not None:
            self.client.close()
            self.client = None

    def send(self, data: bytes) -> None:
        view = memoryview(data)
        while view and self.client is not None:
            try:
                view = view[os.write(self.client.out, view) :]
            except BlockingIOError:
                self._check_page()
                if select.select([self.client.conn], [self.client.out], [], 1.0)[0]:
                    self.drop()
            except OSError:
                self.drop()  # Harness 关了管道


class Handover:
    """往一个交接目录交整帧：录屏一个，手机预览一个。"""

    def __init__(self, room: str) -> None:
        self.room = room
        self.pace = tape.Pace(room)
        self.offered = 0

    def give(self, t: int, width: int, height: int, data: bytes) -> None:
        self.offered += 1  # 只给该交的编号：没挑中的不算丢
        try:
            tape.put(self.room, tape.FRAME, {"seq": self.offered, "t": t, "width": width, "height": height}, data)
        except OSError:
            pass  # 刚停，或内存满了：这帧不交，录制进程从序号看得出漏了


def forward(src, host: Host, width: int, height: int, path: str, *rooms: str) -> None:  # noqa: ANN001
    """把 src 的帧流原样交给连着的 Harness，每 EVERY 帧写一张缩小的取景画面；录屏、手机预览开着时按各自的帧率
    另交整帧。src 结束才返回。"""
    expected = width * height * 3
    count = 0
    handovers = [Handover(room) for room in rooms]
    warned = False
    while True:
        host.welcome()
        head = src.read(4)
        host.send(head)
        if len(head) < 4:
            return
        (length,) = struct.unpack("<I", head)
        t = time.monotonic_ns()
        sampled = count % EVERY == 0
        due = [handover for handover in handovers if handover.pace.due(t)] if length == expected else []
        if length == expected and (sampled or due):
            data = src.read(length)
            host.send(data)  # 先给 Harness，再写取景画面，最后才是录屏和手机预览
            if len(data) < length:
                return
            if sampled:
                small, w, h = preview.shrink(data, width, height)
                try:
                    preview.write(path, preview.Frame(w, h, count, small))
                except OSError as exc:
                    if not warned:
                        say(f"取景画面写不进去：{type(exc).__name__}，只转发")
                        warned = True
            for handover in due:
                handover.give(t, width, height, data)
        else:
            # 长度不符（Harness 会跳过）或不取样的帧：分块转发，不整帧读进内存。
            remaining = length
            while remaining:
                chunk = src.read(min(CHUNK, remaining))
                if not chunk:
                    return
                host.send(chunk)
                remaining -= len(chunk)
        count += 1


def listen(path: str) -> socket.socket:
    preview.remove(path)
    listener = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
    old = os.umask(0o177)  # 只有自己能连
    try:
        listener.bind(path)
    finally:
        os.umask(old)
    listener.listen(2)
    listener.setblocking(False)
    return listener


def main(argv: list[str], *, proc: str = "/proc") -> int:
    parent = os.getppid()
    door, path, record_room, view_room, official, *args = argv
    for signum in (signal.SIGTERM, signal.SIGINT, signal.SIGHUP):
        signal.signal(signum, _stop)
    with contextlib.suppress(OSError):
        os.nice(5)  # 和 Harness 启动 feeder 时一样，给音频让路；官方 feeder 继承
    width, height = frame_size(args)
    say(f"打开摄像头 {width}x{height}，取景画面每 {EVERY} 帧写一次")
    host = Host(listen(door), args, parent)
    make_room(proc)
    child = subprocess.Popen(
        [sys.executable, "-I", os.path.abspath(launch.__file__), str(os.getpid()), sys.executable, official, *args],
        stdin=subprocess.DEVNULL,
        stdout=subprocess.PIPE,
        close_fds=True,
    )
    ended, wanted = False, None
    try:
        forward(child.stdout, host, width, height, path, record_room, view_room)
        ended = True
    except Wanted as exc:
        wanted = exc.args[0]
    finally:
        for signum in (signal.SIGTERM, signal.SIGINT, signal.SIGHUP):
            signal.signal(signum, signal.SIG_IGN)  # 收尾期间不再被信号打断
        host.drop()
        _finish(child, ended)
        for name in (path, f"{path}.{os.getpid()}.tmp", door):  # .tmp 是写到一半被信号打断时留下的
            preview.remove(name)
    if wanted is not None:
        say("Harness 要的画面参数和现在的不一样，按它的重新打开")
        print(json.dumps(wanted), flush=True)
        return WANT
    return 0 if child.returncode == 0 else 1


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
