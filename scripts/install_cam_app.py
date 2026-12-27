#!/usr/bin/env python3
"""把 NomaCook 页面装成松果 CAM 首页应用，或撤回。在板上用 root 运行，只用 Python 标准库。

    python3 scripts/install_cam_app.py install     # 装到 /maixapp/apps/nomacook/，已存在时停止
    python3 scripts/install_cam_app.py uninstall   # 移到备份目录，不删除

NomaCook 正在运行时两个命令都拒绝：新旧两版的 feeder 在同一个路径，运行中换掉文件，摄像头会被打开两次，
严重时整机重启。脚本拿着页面的运行锁做完才放开，这期间也打不开 NomaCook。

装好或撤回后运行 /maixapp/apps/gen_app_info.py 刷新首页。不设开机自启。
"""

from __future__ import annotations

import argparse
import contextlib
import fcntl
import os
import shutil
import subprocess
import sys
import time
from pathlib import Path
from typing import Iterator

SRC = Path(__file__).resolve().parent.parent / "cam_app"
APPS = "/maixapp/apps"
APP_ID = "nomacook"
BACKUP = "/root/nomacook_app_backup"
LOCK = "/root/nomacook_cam.lock"  # 和页面的 Paths.lock 一致
# 只装这些文件，不带缓存和测试残留。
PATTERNS = ("app.yaml", "main.py", "icon.png", "nomacook_page/*.py")


class Stop(Exception):
    pass


@contextlib.contextmanager
def page_closed(lock: str) -> Iterator[None]:
    """确认 NomaCook 没在运行，并在替换期间拿着它的运行锁。"""
    fd = os.open(lock, os.O_RDWR | os.O_CREAT | os.O_NOFOLLOW, 0o600)
    try:
        try:
            fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError:
            raise Stop("NomaCook 正在运行，什么都没有改。请先退出 NomaCook，再运行一次。") from None
        yield
    finally:
        os.close(fd)


def refresh(apps: Path) -> None:
    # 和官方说明一致，用系统的 python3。
    subprocess.run(["python3", str(apps / "gen_app_info.py")], check=True, cwd=str(apps))


def files(src: Path) -> list[Path]:
    found = sorted({path for pattern in PATTERNS for path in src.glob(pattern)})
    for required in ("app.yaml", "main.py", "icon.png"):
        if not (src / required).is_file():
            raise Stop(f"缺少 {required}，请确认在仓库目录运行。")
    return found


def install(src: Path, apps: Path) -> Path:
    target = apps / APP_ID
    if target.exists() or target.is_symlink():
        raise Stop(f"{target} 已存在，没有覆盖。要更新请先 uninstall。")
    if not (apps / "gen_app_info.py").is_file():
        raise Stop(f"{apps} 里没有 gen_app_info.py，不像是松果 CAM。")
    chosen = files(src)
    staging = apps / f".{APP_ID}.installing"
    if staging.exists():
        shutil.rmtree(staging)
    for path in chosen:
        destination = staging / path.relative_to(src)
        destination.parent.mkdir(parents=True, exist_ok=True)
        shutil.copy2(path, destination)
    staging.rename(target)
    refresh(apps)
    return target


def uninstall(apps: Path, backup: Path) -> Path:
    target = apps / APP_ID
    if not target.is_dir() or target.is_symlink():
        raise Stop(f"{target} 不存在，不需要撤回。")
    backup.mkdir(parents=True, exist_ok=True)
    moved = backup / f"{APP_ID}-{time.strftime('%Y%m%d-%H%M%S')}"
    shutil.move(str(target), str(moved))
    refresh(apps)
    return moved


def main() -> None:
    parser = argparse.ArgumentParser(description="安装或撤回 NomaCook 首页应用")
    parser.add_argument("command", choices=("install", "uninstall"))
    parser.add_argument("--apps", default=APPS)
    parser.add_argument("--backup", default=BACKUP)
    parser.add_argument("--src", default=str(SRC))
    parser.add_argument("--lock", default=LOCK)
    args = parser.parse_args()
    try:
        with page_closed(args.lock):
            if args.command == "install":
                print(f"已安装到 {install(Path(args.src), Path(args.apps))}，首页已刷新。")
            else:
                print(f"已移到 {uninstall(Path(args.apps), Path(args.backup))}，首页已刷新。")
    except Stop as exc:
        sys.exit(f"停止：{exc}")
    except (OSError, subprocess.CalledProcessError) as exc:
        sys.exit(f"错误：{type(exc).__name__}：{exc}")


if __name__ == "__main__":
    main()
