"""NomaCook 的摄像头 feeder：配在 NomaCook 专用 Harness 配置的 device.cameraFeederPath 里。

Harness 以 `nice -n 5 python3 feeder.py [宽 高] [--fps N] [--hmirror] [--vflip]` 启动它。它做这几件事：

0. 先整理一次内存（见 make_room）：缓解打开摄像头时板子整机重启，不是根治。
1. 经 launch.py 启动官方 feeder_camera.py 为子进程，参数原样传过去；子进程设父进程死亡信号，
   本进程被强杀（Harness 停 feeder 时直接 SIGKILL）时官方 feeder 跟着退出。本进程自己不设：
   Linux 的父进程死亡信号绑在创建它的线程上，Harness 换线程建相机时会误杀；Harness 没了时
   管道读端随它关掉，下一次写出错就会退出。
2. 官方 feeder 的输出（[u32 LE 长度][RGB888]）逐字节原样转发给 Harness，不改内容、不改节奏。
3. 每 3 帧取一帧，长宽各缩一半，原子写到 /dev/shm（见 preview.py），给页面当取景画面。

退出：官方 feeder 退出（读到结束）→ 本进程跟着退出，退出码随它；Harness 关管道（写出错）、
收到 SIGTERM/SIGINT/SIGHUP、或 Harness 自己没了（管道断开）→ 收掉官方 feeder 再退出。
两种情况都删掉取景文件。画面只放内存，不打印、不落盘、不上传。只用标准库。

提示：Harness 的 stderr 指向 /dev/null。页面经环境变量 NOMACOOK_FEEDER_STDERR 交给它一个指向页面
stderr（last_run.log）的描述符，本进程的提示写到那里；只有几行文字，没有画面。
"""

from __future__ import annotations

import os
import signal
import struct
import subprocess
import sys
import time

try:
    from . import launch, preview
except ImportError:  # Harness 以脚本方式运行：同目录导入
    import launch  # type: ignore[no-redef]
    import preview  # type: ignore[no-redef]

OFFICIAL = "/maixapp/modelbest/current/apps/map_omni_cam2/feeder_camera.py"
EVERY = 3
CHUNK = 1 << 20
STOP_WAIT = 2.0
STDERR_ENV = "NOMACOOK_FEEDER_STDERR"
# 摄像头驱动初始化要 64 KiB 的连续内存（4 KiB 页的 order 4）。
BLOCK_ORDER = 4
# 整理后 64 KiB 以上的空闲块折合少于这么多个就再丢一次页面缓存。经验值，不是驱动给的数。
ENOUGH_BLOCKS = 128


def _notices() -> None:
    """有页面交来的描述符就把 stderr 换成它（官方 feeder 由 close_fds 启动，拿不到）。
    必须在挪帧流之前调用：Harness 若没把描述符传下来，这个号码此时是空的（dup2 失败、不换）；
    挪完帧流后同一个号码可能就是帧流，提示会写进送给 Harness 的帧流。0–2 不可能是页面交来的。"""
    value = os.environ.pop(STDERR_ENV, "")
    if value.isdigit() and int(value) > 2:
        try:
            os.dup2(int(value), 2)
            os.close(int(value))
        except OSError:
            pass


def say(text: str) -> None:
    try:
        print(f"[nomacook_feeder] {text}", file=sys.stderr, flush=True)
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


def forward(src, out: int, width: int, height: int, path: str) -> bool:  # noqa: ANN001
    """把 src 的帧流原样写到 out，每 EVERY 帧写一张缩小的取景画面。src 结束返回 True。"""
    expected = width * height * 3
    count = 0
    warned = False
    while True:
        head = src.read(4)
        if head:
            preview.write_all(out, head)
        if len(head) < 4:
            return True
        (length,) = struct.unpack("<I", head)
        if length == expected and count % EVERY == 0:
            data = src.read(length)
            preview.write_all(out, data)  # 先给 Harness，再写取景画面
            if len(data) < length:
                return True
            small, w, h = preview.shrink(data, width, height)
            try:
                preview.write(path, preview.Frame(w, h, count, small))
            except OSError as exc:
                if not warned:
                    say(f"取景画面写不进去：{type(exc).__name__}，只转发")
                    warned = True
        else:
            # 长度不符（Harness 会跳过）或不取样的帧：分块转发，不整帧读进内存。
            remaining = length
            while remaining:
                chunk = src.read(min(CHUNK, remaining))
                if not chunk:
                    return True
                preview.write_all(out, chunk)
                remaining -= len(chunk)
        count += 1


def main(argv: list[str], *, official: str = OFFICIAL, path: str = preview.PATH, proc: str = "/proc") -> int:
    _notices()  # 先于挪帧流，见 _notices
    # 帧流管道挪到备用描述符，fd 1 指向 /dev/null：本进程任何意外输出都不会混进帧流。
    out = os.dup(1)
    null = os.open(os.devnull, os.O_WRONLY)
    os.dup2(null, 1)
    os.close(null)
    for signum in (signal.SIGTERM, signal.SIGINT, signal.SIGHUP):
        signal.signal(signum, _stop)
    width, height = frame_size(argv)
    say(f"转发 {width}x{height}，取景画面每 {EVERY} 帧写一次")
    make_room(proc)
    child = subprocess.Popen(
        [sys.executable, "-I", os.path.abspath(launch.__file__), str(os.getpid()), sys.executable, official, *argv],
        stdin=subprocess.DEVNULL,
        stdout=subprocess.PIPE,
        close_fds=True,
    )
    ended = False
    try:
        ended = forward(child.stdout, out, width, height, path)
    except BrokenPipeError:
        pass  # Harness 关了管道
    finally:
        for signum in (signal.SIGTERM, signal.SIGINT, signal.SIGHUP):
            signal.signal(signum, signal.SIG_IGN)  # 收尾期间不再被信号打断
        _finish(child, ended)
        preview.remove(path)
        preview.remove(f"{path}.{os.getpid()}.tmp")  # 写到一半被信号打断时留下的临时文件
        try:
            os.close(out)
        except OSError:
            pass
    return (0 if child.returncode == 0 else 1) if ended else 0


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
