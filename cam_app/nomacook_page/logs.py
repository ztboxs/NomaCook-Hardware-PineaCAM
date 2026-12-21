"""跟随无界面 Harness 的日志，解析成屏幕用的事件。

日志文案对照拍学机源码（预装 Harness 的旧版）：
- 行格式 `HH:MM:SS LEVEL 模块: 内容`，见 crates/o5-app/src/logging.rs；
- `o5.main: [口播回合] <文字>`：一轮口播结束时写入，见 crates/o5-app/src/app.rs on_turn_end；
- `o5.main: [打断] 让位收束，清口播积压`、`o5.audio_io: 打断：播放缓冲已清空（aplay 重建）`；
- `o5.session: tool_call: <工具名> <参数>`、`o5.main: 前台工具 <工具名>: <结果>`；
- `o5.session: 连接 <地址>…`、`session.created: id=…`、`state -> Ready (会话就绪)`、
  `state -> Failed (…)`、`state -> Closed (…)`、`会话失败: …`。
预装 1.1.13 的写法可能略有不同（例如 `前台工具 <名> ok=true`、`main.网络恢复检查`），这里都接受。

字幕只放在内存里给屏幕显示，不写文件、不打印、不进日志。
"""

from __future__ import annotations

import os
import re
import stat
from dataclasses import dataclass

LINE = re.compile(
    r"^(?:\S+\s+){0,2}?(?:TRACE|DEBUG|INFO|WARNING|WARN|ERROR)\s+(?P<name>[\w.\-]+):\s?(?P<msg>.*)$"
)
TOOL_NAME = r"([A-Za-z0-9_\-]{1,64})"
TOOL_CALL = re.compile(r"^tool_call[:\s]\s*" + TOOL_NAME + r"(?:\s|$)")
TOOL_DONE = re.compile(r"^前台工具\s+" + TOOL_NAME + r"(?::|\s|$)")
TOOL_OK = re.compile(r"\bok=(true|false|True|False|1|0)\b")
STATE = re.compile(r"state\s*->\s*(Ready|Failed|Closed)\b")
SPEECH = "[口播回合]"
SPEECH_MODULE = "o5.main"
IGNORED_PREFIXES = ("[ASR", "[测试]")
MAX_LINE = 8192
MAX_READ = 256 * 1024


@dataclass(frozen=True)
class Event:
    kind: str  # speech / interrupt / tool_start / tool_done / link
    text: str = ""
    ok: bool | None = None


def parse_line(line: str) -> Event | None:
    match = LINE.match(line.strip())
    name, msg = (match.group("name"), match.group("msg")) if match else ("", line.strip())
    if msg.startswith(IGNORED_PREFIXES):
        # 用户语音（含回声过滤、去重）和测试通道的文字不显示，也不解析。
        return None
    if msg.startswith(SPEECH):
        # 只认 o5.main 消息开头的口播标记（app.rs on_turn_end）；整行剩下的都是字幕，
        # 不再当成连接或工具事件。别的模块或不在开头的同样标记不显示。
        if name != SPEECH_MODULE:
            return None
        text = " ".join(msg[len(SPEECH) :].split())
        return Event("speech", text) if text else None
    if msg.startswith("[打断]") or msg.startswith("打断：") or "打断清缓冲" in msg:
        return Event("interrupt")
    found = TOOL_CALL.match(msg)
    if found and not msg.startswith("tool_call 放弃"):
        return Event("tool_start", found.group(1))
    found = TOOL_DONE.match(msg)
    if found:
        ok = TOOL_OK.search(msg)
        return Event("tool_done", found.group(1), None if ok is None else ok.group(1) in {"true", "True", "1"})
    session = "session" in name or not name
    state = STATE.search(msg)
    if state:
        return Event("link", state.group(1).lower())
    if "会话失败" in msg or (session and re.search(r"\bFailed\b", msg)):
        return Event("link", "failed")
    if session and re.search(r"\bClosed\b", msg):
        return Event("link", "closed")
    if msg.startswith("session.created") or (session and re.search(r"\bReady\b", msg)):
        return Event("link", "ready")
    if "网络恢复检查" in msg:
        return Event("link", "reconnecting")
    if (session and msg.startswith("连接")) or "WebSocket 已连接" in msg:
        return Event("link", "connecting")
    return None


def reset_log(path: str) -> int:
    """启动 Harness 前清空它的日志，只跟随这次启动之后的内容，也不留旧字幕。返回文件的 inode。"""
    flags = os.O_WRONLY | os.O_CREAT | os.O_TRUNC | getattr(os, "O_NOFOLLOW", 0)
    fd = os.open(path, flags, 0o600)
    try:
        # 已有的文件保留原来的权限，这里收紧：日志里有口播文字。
        os.fchmod(fd, 0o600)
        return os.fstat(fd).st_ino
    finally:
        os.close(fd)


def remove_log(path: str, inode: int | None = None) -> None:
    """删除 Harness 日志（里面有口播文字）。只删普通文件，不跟随链接。

    给了 inode 时只删这一个文件：同名的新文件（别的实例建的）不动。
    """
    try:
        info = os.lstat(path)
    except OSError:
        return
    if not stat.S_ISREG(info.st_mode) or (inode is not None and info.st_ino != inode):
        return
    try:
        os.unlink(path)
    except OSError:
        pass


class LogFollower:
    """从文件当前末尾开始读新行。文件被截短或换成新文件时从头读。"""

    def __init__(self, path: str) -> None:
        self.path = path
        self.offset = 0
        self.inode: int | None = None
        self.partial = b""

    def start_at_end(self) -> None:
        try:
            info = os.stat(self.path)
        except OSError:
            self.offset, self.inode = 0, None
        else:
            self.offset, self.inode = info.st_size, info.st_ino
        self.partial = b""

    def lines(self) -> list[str]:
        try:
            info = os.stat(self.path)
        except OSError:
            return []
        if info.st_ino != self.inode or info.st_size < self.offset:
            self.offset, self.inode, self.partial = 0, info.st_ino, b""
        if info.st_size == self.offset:
            return []
        try:
            with open(self.path, "rb") as file:
                file.seek(self.offset)
                data = file.read(MAX_READ)
        except OSError:
            return []
        self.offset += len(data)
        chunks = (self.partial + data).split(b"\n")
        self.partial = chunks.pop()
        if len(self.partial) > MAX_LINE:
            self.partial = b""
        return [chunk[:MAX_LINE].decode("utf-8", "replace").rstrip("\r") for chunk in chunks]

    def events(self) -> list[Event]:
        return [event for event in map(parse_line, self.lines()) if event is not None]


# 在说/在听：日志没有“说完”事件，按字幕长度估计口播时长。
CHARS_PER_SECOND = 4.0
MIN_SPEAK = 1.5
MAX_SPEAK = 20.0
TOOL_TIMEOUT = 20.0


def speaking_seconds(text: str) -> float:
    count = sum(1 for char in text if not char.isspace())
    return min(MAX_SPEAK, max(MIN_SPEAK, count / CHARS_PER_SECOND))


class Voice:
    """Harness 的连接、在说/在听、正在调用的工具。"""

    def __init__(self) -> None:
        self.link = "starting"
        self.ever_ready = False
        self.subtitle = ""
        self.speaking_until = 0.0
        self.tool = ""
        self.tool_since = 0.0
        self.finished_tools = 0

    def apply(self, event: Event, now: float) -> None:
        if event.kind == "speech":
            # 新一轮口播：重新计时，字幕换成这一轮。
            self.subtitle = event.text
            self.speaking_until = now + speaking_seconds(event.text)
        elif event.kind == "interrupt":
            self.speaking_until = 0.0
            self.subtitle = ""
        elif event.kind == "tool_start":
            self.tool, self.tool_since = event.text, now
        elif event.kind == "tool_done":
            self.tool = ""
            self.finished_tools += 1
        elif event.kind == "link":
            self.link = event.text
            if event.text == "ready":
                self.ever_ready = True
            if event.text in {"failed", "closed"}:
                self.speaking_until, self.subtitle, self.tool = 0.0, "", ""

    def speaking(self, now: float) -> bool:
        return now < self.speaking_until

    def current_tool(self, now: float) -> str:
        if self.tool and now - self.tool_since > TOOL_TIMEOUT:
            self.tool = ""
        return self.tool
