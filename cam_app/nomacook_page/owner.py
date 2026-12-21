"""NomaCook 自己的运行记录和启动恢复。

运行记录 /root/nomacook_cam_owner.json（权限 600）只属于 NomaCook，写的是：
本次开机编号、页面进程号和启动时间、写进 busy 的内容、Harness 的进程号和启动时间、
没收干净的进程、日志路径。页面被强杀（SIGKILL、断电以外的情况）来不及收尾时，
下次打开 NomaCook 按这份记录核实：

- 记录里的页面还在运行 → 不动任何东西，提示 NomaCook 已经在运行；
- busy 不是这份记录写的、busy 里的进程还活着、或者核实不了 → 不动，提示设备正忙；
- 命令行带 `--config <NomaCook 专用配置>` 的 o5-harness-rs、它的进程组、记录里没收干净的进程
  → 先 SIGTERM，再 SIGKILL，核实都退出了；收不掉就不启动，busy 和记录都留着；
- 都收干净后才删除旧 busy（删之前再核对一次内容）、旧日志和旧记录，然后正常启动。

首页 O5 Harness（用 /root/o5_config.json）和其他应用的 busy 一律不碰。
"""

from __future__ import annotations

import json
import os
from typing import Any

from .harness import (
    Notice,
    Paths,
    boot_id,
    group_members,
    harness_pids,
    process_identity,
    running,
    terminate,
    uses_our_config,
)
from .logs import remove_log

BUSY_NOTICE = ("设备正忙", "另一个应用正在使用摄像头或麦克风，请先退出它。")


def _read_json(path: str) -> dict[str, Any] | None:
    try:
        fd = os.open(path, os.O_RDONLY | getattr(os, "O_NOFOLLOW", 0))
    except OSError:
        return None
    try:
        with os.fdopen(fd, "rb") as file:
            value = json.loads(file.read(64 * 1024))
    except (OSError, ValueError):
        return None
    return value if isinstance(value, dict) else None


def _pair(value: Any) -> tuple[int, str] | None:
    if (
        isinstance(value, list)
        and len(value) == 2
        and isinstance(value[0], int)
        and isinstance(value[1], str)
        and value[0] > 1
    ):
        return value[0], value[1]
    return None


class OwnerRecord:
    def __init__(self, paths: Paths, pid: int | None = None) -> None:
        self.paths = paths
        self.pid = os.getpid() if pid is None else pid
        self.data: dict[str, Any] | None = None

    def write(self, busy: str | None, log_inode: int | None = None, harness: dict | None = None) -> None:
        data = {
            "boot": boot_id(self.paths.proc),
            "page": [self.pid, process_identity(self.paths.proc, self.pid)],
            "busy": busy,
            "log": self.paths.log,
            "log_inode": log_inode,
            "harness": None,
            "survivors": [],
            **(harness or {}),
        }
        self.data = data
        path = self.paths.owner
        temporary = path + ".new"
        flags = os.O_WRONLY | os.O_CREAT | os.O_TRUNC | getattr(os, "O_NOFOLLOW", 0)
        with os.fdopen(os.open(temporary, flags, 0o600), "w", encoding="utf-8") as file:
            json.dump(data, file)
        os.chmod(temporary, 0o600)
        os.replace(temporary, path)

    def update(self, **values: Any) -> None:
        if self.data is None:
            return
        data = {**self.data, **values}
        self.write(data["busy"], data["log_inode"], {"harness": data["harness"], "survivors": data["survivors"]})

    def remove(self) -> None:
        """只删本进程写的记录。"""
        current = _read_json(self.paths.owner)
        if current is not None and _pair(current.get("page")) is not None and current["page"][0] != self.pid:
            return
        try:
            os.unlink(self.paths.owner)
        except OSError:
            pass
        self.data = None


def _read_busy(path: str) -> str | None:
    try:
        with open(path, encoding="utf-8", errors="replace") as file:
            return file.read(64).strip()
    except FileNotFoundError:
        return None
    except OSError:
        return "?"


def recover(paths: Paths, term_wait: float = 5.0, kill_wait: float = 2.0) -> None:
    """打开 NomaCook 前收拾上一次被强杀留下的东西。收拾不了时抛 Notice，什么都不删。"""
    proc = paths.proc
    record = _read_json(paths.owner)
    boot = boot_id(proc)
    same_boot = record is not None and (not boot or not record.get("boot") or record.get("boot") == boot)
    page = _pair(record.get("page")) if record else None
    if record is not None and same_boot:
        value = record.get("page")
        pid = value[0] if isinstance(value, list) and value and isinstance(value[0], int) else None
        # 上一个 NomaCook 还在；记录里没有启动时间时，只要那个进程号还有进程在用就当它还在。
        if (page is not None and running(proc, *page)) or (page is None and (pid is None or _exists(pid))):
            raise Notice("NomaCook 已经在运行", "请先退出正在运行的 NomaCook。")

    # 1. busy：只认这份记录写的、写它的页面已经不在、busy 里的进程号现在也没有进程在用。
    busy = _read_busy(paths.busy)
    ours = False
    if busy is not None:
        ours = (
            record is not None
            and isinstance(record.get("busy"), str)
            and busy == record["busy"]
            and busy.isdigit()
            and not _exists(int(busy))
        )
        if not ours:
            raise Notice(*BUSY_NOTICE)

    # 2. 残留的 NomaCook Harness、它的进程组，以及记录里没收干净的进程。
    targets: dict[int, str] = {}
    for pid in harness_pids(proc):
        if uses_our_config(proc, pid, paths.config):
            identity = process_identity(proc, pid)
            if identity is not None:
                targets[pid] = identity
                targets.update(group_members(proc, pid))
    if record is not None and same_boot:
        for value in [record.get("harness"), *(record.get("survivors") or [])]:
            pair = _pair(value)
            if pair is not None and process_identity(proc, pair[0]) == pair[1]:
                targets[pair[0]] = pair[1]
                targets.update(group_members(proc, pair[0]))
    targets.pop(os.getpid(), None)
    if targets and terminate(proc, targets, term_wait, kill_wait):
        raise Notice("上次的语音程序还没退出", "等一会儿再打开 NomaCook；还不行就重启设备。")

    # 3. 都收干净了：删旧 busy（删之前再核对一次）、旧日志和旧记录。
    if ours and _read_busy(paths.busy) == busy:
        try:
            os.unlink(paths.busy)
        except OSError:
            raise Notice(*BUSY_NOTICE) from None
    if record is not None:
        log = record.get("log")
        if log == paths.log:
            inode = record.get("log_inode")
            remove_log(log, inode if isinstance(inode, int) else None)
        try:
            os.unlink(paths.owner)
        except OSError:
            pass


def _exists(pid: int) -> bool:
    """进程号现在有没有进程在用（不管是谁，包括别的用户的进程）。"""
    if pid <= 1:
        return True
    try:
        os.kill(pid, 0)
    except ProcessLookupError:
        return False
    except OSError:
        return True
    return True
