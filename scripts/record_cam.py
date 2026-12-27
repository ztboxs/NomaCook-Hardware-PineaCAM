#!/usr/bin/env python3
"""开、停、查看录屏。在板上用 root 运行，只用 Python 标准库。

    python3 scripts/record_cam.py start [--minutes 90] [--fps 15]   # NomaCook 正开着就马上开始录；没开着，打开时自动开始
    python3 scripts/record_cam.py stop                   # 停下并写好结尾
    python3 scripts/record_cam.py status

只写、删内存里的开关文件，不碰 NomaCook 的进程，不用重开应用。重启板子后自动回到关闭。CAM 屏幕上没有任何标记。
录像在 /root/nomacook_recordings/（只有 root 能读），没有声音，不上传；在电脑上用 compose_recording.py 合成 MP4。
"""

from __future__ import annotations

import argparse
import json
import os
import secrets
import sys
import time
from pathlib import Path
from typing import Any, Callable

sys.path.insert(0, str(Path(__file__).resolve().parent.parent / "cam_app"))

from nomacook_page import preview  # noqa: E402
from nomacook_page.harness import Paths  # noqa: E402
from nomacook_page.recorder import FREE_MIN, compare_encoders, free_space  # noqa: E402
from nomacook_page.recording import FPS, MAX_FPS, MAX_MINUTES, MIN_FPS, MINUTES, read_switch  # noqa: E402
from nomacook_page.settings import read_json  # noqa: E402

START_WAIT, STOP_WAIT = 5.0, 10.0
QUIET = 5.0  # 录制进程每秒报一次；这么久没报就是没了
GIB = 1 << 30


def wait(check: Callable[[], Any], seconds: float) -> bool:
    deadline = time.monotonic() + seconds
    while not check():
        if time.monotonic() >= deadline:
            return False
        time.sleep(0.1)
    return True


def recording(status: dict[str, Any]) -> bool:
    """录制进程现在还在录。"""
    return status.get("state") == "recording" and time.monotonic() - status.get("updated", 0) < QUIET


def fastest() -> str:
    """在这块板子上比一比 PIL 和 cv2，选压 JPEG 快的。一两秒，比完本进程就退出，不占录制时的内存。"""
    try:
        from sample_kitchen import camera_frame

        costs = compare_encoders(512, 384, camera_frame())
    except ImportError:
        costs = {}
    if not costs:
        return "pil"  # 录制进程会报「开不了」
    print("压一帧 JPEG：" + "，".join(f"{name} {cost:.1f} ms" for name, cost in costs.items()))
    return min(costs, key=lambda name: costs[name])


def describe(status: dict[str, Any]) -> str:
    seconds = status["seconds"]
    rate = status["frames"] / seconds if seconds else 0
    lines = [
        f"文件：{status['file'] or '没有建'}",
        f"时长 {int(seconds) // 60} 分 {int(seconds) % 60} 秒，{status['bytes'] / 1e6:.1f} MB，卡上还剩 {status['free'] / GIB:.1f} GiB",
        f"画面 {status['frames']} 帧（平均每秒 {rate:.1f} 帧，设的是 {status['fps']}），丢 {status['dropped']} 帧；界面 {status['screens']} 张，丢 {status['screens_dropped']} 张",
    ]
    if status["single"]:
        lines.append("注意：板子现在是单层显示，画面并在界面图里，合成的 screen.mp4 和屏幕一样每 0.5 秒才换一次画面、没有模糊；clean.mp4 不受影响。")
    return "\n".join(lines)


def start(paths: Paths, minutes: int, fps: int = FPS, seconds: float = START_WAIT) -> str:
    switch = read_switch(paths.record_switch)
    last = read_json(paths.record_status)
    if switch is not None and (last.get("id") != switch.ident or recording(last)):
        return "录屏开关已经开着。要重新录一段，先 stop 再 start。\n" + show(paths)
    parent = paths.recordings if os.path.isdir(paths.recordings) else os.path.dirname(paths.recordings)
    free = free_space(parent)
    if free < FREE_MIN:
        raise SystemExit(f"没有开：卡上只剩 {free / GIB:.1f} GiB，低于 {FREE_MIN / GIB:.0f} GiB 不录。先把旧录像取走、删掉。")
    ident = secrets.token_hex(8)
    preview.atomic(paths.record_switch, json.dumps({"id": ident, "minutes": minutes, "fps": fps, "encoder": fastest()}).encode())

    def begun() -> bool:
        return read_json(paths.record_status).get("id") == ident

    if not wait(begun, seconds):
        return (
            f"开关已打开（最长 {minutes} 分钟），还没开始录。NomaCook 没打开的话，打开后自动开始；"
            "已经打开的话看 status 和 last_run.log（页面版本要在 0.8.1 以上）。"
        )
    status = read_json(paths.record_status)
    if status["state"] != "recording":
        return f"没录成：{status['reason']}。"
    return f"开始录了，最长 {minutes} 分钟。\n文件：{status['file']}"


def stop(paths: Paths, seconds: float = STOP_WAIT) -> str:
    was = recording(read_json(paths.record_status))
    try:
        os.unlink(paths.record_switch)
    except FileNotFoundError:
        if not was:
            return "录屏本来就没开。"
    if was and not wait(lambda: not recording(read_json(paths.record_status)), seconds):
        return "开关已关，录制进程还没写完，过几秒再看 status。"
    return "录屏已关。\n" + show(paths) if was else "录屏已关。"


def show(paths: Paths) -> str:
    on = read_switch(paths.record_switch) is not None
    status = read_json(paths.record_status)
    head = f"开关：{'开' if on else '关'}"
    if not status:
        return f"{head}\n这次开机以来还没录过。"
    if recording(status):
        return f"{head}\n正在录。\n{describe(status)}"
    if status["state"] == "recording":
        return f"{head}\n录制进程没有写结尾就没了（被杀或出错），已经录下的部分能用。下面是它最后报的数。\n{describe(status)}"
    return f"{head}\n上一段停了：{status['reason']}。\n{describe(status)}"


def main() -> None:
    parser = argparse.ArgumentParser(description="开、停、查看 CAM 录屏")
    commands = parser.add_subparsers(dest="command", required=True)
    begin = commands.add_parser("start")
    begin.add_argument("--minutes", type=int, default=MINUTES, help=f"最长录多少分钟，默认 {MINUTES}")
    begin.add_argument("--fps", type=int, default=FPS, help=f"每秒录几帧，{MIN_FPS} 到 {MAX_FPS}，默认 {FPS}；越高越可能让取景变卡")
    commands.add_parser("stop")
    commands.add_parser("status")
    args = parser.parse_args()
    if os.geteuid() != 0:
        sys.exit("请用 root 运行。")
    if args.command == "start" and not 0 < args.minutes <= MAX_MINUTES:
        sys.exit(f"--minutes 要在 1 到 {MAX_MINUTES} 之间。")
    if args.command == "start" and not MIN_FPS <= args.fps <= MAX_FPS:
        sys.exit(f"--fps 要在 {MIN_FPS} 到 {MAX_FPS} 之间。")
    os.nice(19)  # 可能正在做菜：比 JPEG 快慢时给取景让路
    paths = Paths()
    if args.command == "start":
        print(start(paths, args.minutes, args.fps))
    else:
        print(stop(paths) if args.command == "stop" else show(paths))


if __name__ == "__main__":
    main()
