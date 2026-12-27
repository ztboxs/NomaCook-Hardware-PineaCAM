"""NomaCook 自己的运行锁、运行记录和启动恢复。

原则：证据不足就不杀、不删，提示「请重启板子」后安全退出。重启板子能清掉一切。

- 运行锁 /root/nomacook_cam.lock（flock）：NomaCook 运行期间一直持有，进程没了内核自动释放。
  拿不到锁说明已有 NomaCook 在运行，什么都不动。拿到锁后「检查残留 → 清理 → 写记录 → 写 busy →
  启动 Harness」都在锁内，两个实例不会交错。
- 运行记录 /root/nomacook_cam_owner.json（权限 600）：开机编号、页面进程号和启动时间、写进 busy
  的内容、日志 inode、Harness、摄像头进程、录制进程、手机预览进程和平时跟踪到的辅助进程（进程号、启动时间、命令行）。
- 只在两种情况下自动恢复：
  ① 记录的开机编号和当前的都读得到且不同：上次开机留下的，旧进程必然已死。不发信号，
     只删内容与记录一致的 busy、inode 一致的日志和记录。
  ② 同一次开机：记录里每个还活着的进程都按进程号、启动时间、命令行逐一核实（命令行不含
     /root/o5_config.json；Harness 的命令行带 NomaCook 专用配置，摄像头进程的带 camera_host.py，录制进程的带 recorder.py，
     手机预览进程的带 viewer.py），
     它们的会话或进程组里
     不能有记录之外的活进程。只给核实过的进程发 SIGTERM、SIGKILL，确认都退出后再删。
  其他情况（开机编号缺失、核实不了、收不掉、busy 与记录对不上）一律不动手，提示重启板子；
  busy 是别人的就提示摄像头或麦克风被占用。
"""

from __future__ import annotations

import fcntl
import json
import os
from typing import Any

from .harness import BUSY_NOTICE, CAMERA_HOST, Notice, Paths, _pids, _read, _stat_fields, boot_id, process_identity, running, terminate
from .logs import remove_log
from .recording import RECORDER
from .viewing import VIEWER

REBOOT_NOTICE = ("上次没有正常退出", "请重启板子后再打开 NomaCook。")
HOME_CONFIG = "/root/o5_config.json"


def hold_lock(path: str) -> int:
    """拿运行锁，返回文件描述符（关掉或进程退出即释放）。已有 NomaCook 在运行时抛 Notice。"""
    flags = os.O_RDWR | os.O_CREAT | getattr(os, "O_NOFOLLOW", 0) | getattr(os, "O_CLOEXEC", 0)
    # 没拿到锁就还没查过谁占着设备，屏幕可能正被前台的应用用着：按占用处理，不开屏，只写 stderr。
    failed = Notice("无法取得运行锁", "请重启板子后再打开 NomaCook。", occupied=True)
    try:
        fd = os.open(path, flags, 0o600)
    except OSError:
        raise failed from None
    try:
        fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
    except BlockingIOError:
        os.close(fd)
        raise Notice("NomaCook 已经在运行", "请先退出正在运行的 NomaCook。", occupied=True) from None
    except OSError:
        os.close(fd)
        raise failed from None
    return fd


def cmdline(proc: str, pid: int) -> str:
    return _read(f"{proc}/{pid}/cmdline")


def _read_json(path: str) -> dict[str, Any] | None:
    try:
        fd = os.open(path, os.O_RDONLY | getattr(os, "O_NOFOLLOW", 0))
    except FileNotFoundError:
        return None
    except OSError:
        return {}  # 有文件但读不了：当作核实不了
    try:
        with os.fdopen(fd, "rb") as file:
            value = json.loads(file.read())
    except (OSError, ValueError):
        return {}
    return value if isinstance(value, dict) else {}


def _read_busy(path: str) -> str | None:
    try:
        with open(path, encoding="utf-8", errors="replace") as file:
            return file.read(64).strip()
    except FileNotFoundError:
        return None
    except OSError:
        return "?"


class OwnerRecord:
    """本实例的运行记录。只有本实例这次写过（data 不为空），才会按完整身份删除它。"""

    def __init__(self, paths: Paths, pid: int | None = None) -> None:
        self.paths = paths
        self.pid = os.getpid() if pid is None else pid
        self.data: dict[str, Any] | None = None

    def write(self, busy: str | None) -> None:
        self._save({
            "boot": boot_id(self.paths.proc),
            "page": [self.pid, process_identity(self.paths.proc, self.pid)],
            "busy": busy,
            "log_inode": None,
            "harness": None,
            "camera": None,
            "recorder": None,
            "viewer": None,
            "procs": [],
        })

    def update(self, **values: Any) -> None:
        if self.data is not None:
            self._save({**self.data, **values})

    def _save(self, data: dict[str, Any]) -> None:
        path = self.paths.owner
        temporary = path + ".new"
        flags = os.O_WRONLY | os.O_CREAT | os.O_TRUNC | getattr(os, "O_NOFOLLOW", 0)
        with os.fdopen(os.open(temporary, flags, 0o600), "w", encoding="utf-8") as file:
            json.dump(data, file)
        os.replace(temporary, path)
        self.data = data

    def remove(self) -> None:
        if self.data is None:
            return
        current = _read_json(self.paths.owner)
        if current and current.get("page") == self.data["page"]:
            try:
                os.unlink(self.paths.owner)
            except OSError:
                return
        self.data = None


def _verified(paths: Paths, record: dict[str, Any]) -> dict[int, str]:
    """同一次开机：核实记录里还活着的进程，返回要收的（进程号 → 启动时间）。核实不了抛 Notice。"""
    proc = paths.proc
    # 旧版的记录里没有 camera、recorder、viewer。
    marks = {"harness": paths.config, "camera": CAMERA_HOST, "recorder": RECORDER, "viewer": VIEWER}
    roots = [(record[name], mark) for name, mark in marks.items() if record.get(name) is not None]
    entries = roots + [(entry, "") for entry in record.get("procs") or []]
    targets: dict[int, str] = {}
    for entry, mark in entries:
        if not (isinstance(entry, list) and len(entry) == 3 and isinstance(entry[0], int) and entry[0] > 1
                and all(isinstance(value, str) for value in entry[1:])):
            raise Notice(*REBOOT_NOTICE)
        pid, start, command = entry
        if not running(proc, pid, start):
            continue  # 已退出，或进程号已是别的进程（启动时间不同）：都不是我们的
        now = cmdline(proc, pid)
        if now != command or HOME_CONFIG in now.split("\0"):
            raise Notice(*REBOOT_NOTICE)
        if mark and mark not in command.split("\0"):
            raise Notice(*REBOOT_NOTICE)
        targets[pid] = start
    leaders = {str(root[0]) for root, _ in roots}
    # 旧 Harness、摄像头进程的会话或进程组里有记录之外的活进程：归属核实不了（也可能是复用了组号的新程序）。
    for pid in _pids(proc):
        fields = _stat_fields(proc, pid)
        member = len(fields) > 3 and not leaders.isdisjoint(fields[2:4])
        if member and pid not in targets and pid != os.getpid() and running(proc, pid, process_identity(proc, pid)):
            raise Notice(*REBOOT_NOTICE)
    return targets


def recover(paths: Paths, term_wait: float = 5.0, kill_wait: float = 2.0) -> None:
    """持锁时调用：收拾上一次被强杀留下的东西。证据不足时抛 Notice，什么都不动。"""
    record = _read_json(paths.owner)
    busy = _read_busy(paths.busy)
    if record is None:
        if busy is not None:
            raise Notice(*BUSY_NOTICE, occupied=True)
        return
    page = record.get("page")
    page_pid = page[0] if isinstance(page, list) and page and isinstance(page[0], int) else None
    if busy is not None and not (page_pid is not None and busy == record.get("busy") == str(page_pid)):
        raise Notice(*BUSY_NOTICE, occupied=True)
    # 页面已死（拿到了锁）；busy 里的号码现在有进程在用，说明被复用了（同次或下次开机），不删。
    if busy is not None and _exists(page_pid):
        raise Notice(*BUSY_NOTICE, occupied=True)
    old_boot, boot = record.get("boot"), boot_id(paths.proc)
    if not old_boot or not boot:
        raise Notice(*REBOOT_NOTICE)
    if old_boot == boot:
        targets = _verified(paths, record)
        if targets and terminate(paths.proc, targets, term_wait, kill_wait):
            raise Notice(*REBOOT_NOTICE)
    if busy is not None:
        if _read_busy(paths.busy) != busy:
            raise Notice(*BUSY_NOTICE, occupied=True)
        try:
            os.unlink(paths.busy)
        except OSError:
            raise Notice(*REBOOT_NOTICE) from None
    inode = record.get("log_inode")
    remove_log(paths.log, inode if isinstance(inode, int) else None)
    try:
        os.unlink(paths.owner)
    except OSError:
        raise Notice(*REBOOT_NOTICE) from None


def _exists(pid: int | None) -> bool:
    """进程号现在有没有进程在用（不管是谁，包括别的用户的进程）。"""
    if pid is None or pid <= 1:
        return True
    try:
        os.kill(pid, 0)
    except ProcessLookupError:
        return False
    except OSError:
        return True
    return True
