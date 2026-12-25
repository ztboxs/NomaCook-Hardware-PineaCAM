"""NomaCook 的摄像头 feeder：配在 NomaCook 专用 Harness 配置的 device.cameraFeederPath 里。

Harness 以 `nice -n 5 python3 feeder.py [宽 高] [--fps N] [--hmirror] [--vflip]` 启动它，从它的标准输出读帧。
它自己不开摄像头：页面的摄像头进程（camera_host.py）已经开着，这里只把标准输出这根管道连同 Harness 给的参数
交过去，由摄像头进程直接往里写，本进程等着。

- 本进程没了（Harness 停 feeder 时直接 SIGKILL）→ socket 断开，摄像头进程马上关掉管道，Harness 读到结束。
- Harness 关了管道或自己没了 → 摄像头进程写不进去，断开这边，本进程退出。
- 摄像头进程没了 → 管道和 socket 都断开，本进程以 1 退出，Harness 当作相机停了，语音照常。
- 参数不一样时摄像头进程会按 Harness 的参数重开，这期间一直重连。

提示：Harness 的 stderr 指向 /dev/null。页面经环境变量 NOMACOOK_FEEDER_STDERR 交给它一个指向页面
stderr（last_run.log）的描述符，本进程的提示写到那里；只有几行文字，没有画面。只用标准库。
"""

from __future__ import annotations

import json
import os
import socket
import sys
import time

DOOR = "/dev/shm/nomacook_camera.sock"
DOOR_ENV = "NOMACOOK_CAMERA_SOCKET"
STDERR_ENV = "NOMACOOK_FEEDER_STDERR"
CONNECT_WAIT = 40.0  # 参数不一样时要等页面关屏、重开摄像头


def _notices() -> None:
    """有页面交来的描述符就把 stderr 换成它。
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


def hand_over(door: str, argv: list[str], out: int) -> socket.socket | None:
    """把管道交给摄像头进程。它接了返回这条连接；没人接返回 None。"""
    conn = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
    try:
        conn.connect(door)
        socket.send_fds(conn, [json.dumps(argv).encode()], [out])
        if conn.recv(1) == b"1":
            return conn
    except OSError:
        pass
    conn.close()
    return None


def main(argv: list[str], *, wait: float = CONNECT_WAIT) -> int:
    _notices()  # 先于挪帧流，见 _notices
    # 帧流管道挪到备用描述符，fd 1 指向 /dev/null：本进程任何意外输出都不会混进帧流。
    out = os.dup(1)
    null = os.open(os.devnull, os.O_WRONLY)
    os.dup2(null, 1)
    os.close(null)
    door = os.environ.get(DOOR_ENV) or DOOR
    deadline = time.monotonic() + wait
    while (conn := hand_over(door, argv, out)) is None:
        if time.monotonic() >= deadline:
            say("连不上摄像头进程，这次没有画面")
            return 1
        time.sleep(0.1)
    os.close(out)  # 只留摄像头进程手里那一份：它一关，Harness 就读到结束
    try:
        conn.recv(1)  # 一直等到断开
    except OSError:
        pass
    return 1


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
