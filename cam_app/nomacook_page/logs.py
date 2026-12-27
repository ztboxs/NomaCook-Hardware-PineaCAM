"""跟随无界面 Harness 的日志，解析成屏幕用的事件。

日志文案对照拍学机源码（预装 Harness 的旧版）：
- 行格式 `HH:MM:SS LEVEL 模块: 内容`，见 crates/o5-app/src/logging.rs；
- `o5.main: [口播回合] <文字>`：一轮口播结束时写入，见 crates/o5-app/src/app.rs on_turn_end；
- `o5.main: [打断] 让位收束，清口播积压`、`o5.audio_io: 打断：播放缓冲已清空（aplay 重建）`；
- `o5.session: tool_call: <工具名> <参数>`、`o5.main: 前台工具 <工具名>: <结果>`；
- `o5.session: 连接 <地址>…`、`session.created: id=…`、`state -> Ready (会话就绪)`、
  `state -> Failed (…)`、`state -> Closed (…)`、`会话失败: …`；
- `o5.audio_io: 播放通道就绪: <采样率> Hz`：aplay 新建或重建后第一次出声（启动后的第一句、打断后的下一句开头），
  见 crates/o5-audio/src/audio_io.rs ensure_sink；
- 调试开关 PAXUEJI_TRACE=1 时的 `[trace] <unix 毫秒> dl bytes=<n> rate=<hz>`（每收到一块语音，16 位单声道）
  和 `[trace] <unix 毫秒> flush`（打断清播放缓冲），见 o5-perf trace_ev、o5-session session.rs、audio_io.rs。
  预装 1.1.13 里查不到这个开关，所以它只是附加信号：没有 trace 行时按上面几种日志估算。其余 trace 行（mic_unit 等）忽略。
- `o5.custom: 跳过 tools.custom.http[<序号>]: <原因>`（预装 1.1.13 板上原文）：配置里的工具不合格，没有加载。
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
TRACE = re.compile(r"^\[trace\]\s+(?P<ms>\d{1,16})\s+(?P<ev>dl|flush)(?:\s|$)(?P<rest>.*)$")
TRACE_FIELD = re.compile(r"\b(bytes|rate)=(\d{1,9})\b")
PLAYBACK = "播放通道就绪"
SKIPPED = "跳过 tools.custom"
SPEECH = "[口播回合]"
SPEECH_MODULE = "o5.main"
IGNORED_PREFIXES = ("[ASR", "[测试]")
MAX_LINE = 8192
MAX_READ = 256 * 1024


@dataclass(frozen=True)
class Event:
    kind: str  # speech / interrupt / playback / dl / flush / tool_start / tool_done / link / skipped
    text: str = ""
    ok: bool | None = None
    at_ms: int | None = None  # trace 行自带的 unix 毫秒
    seconds: float = 0.0  # dl：这一块语音的时长


def _trace(msg: str) -> Event | None:
    """只认 dl 和 flush 两种 trace，其余（mic_unit、gate、ack…）和格式不对的都忽略。"""
    found = TRACE.match(msg)
    if not found:
        return None
    at_ms = int(found.group("ms"))
    if found.group("ev") == "flush":
        return Event("flush", at_ms=at_ms)
    fields = dict(TRACE_FIELD.findall(found.group("rest")))
    size, rate = int(fields.get("bytes", "0")), int(fields.get("rate", "0"))
    if size <= 0 or rate <= 0:
        return None
    return Event("dl", at_ms=at_ms, seconds=size / 2 / rate)


def parse_line(line: str) -> Event | None:
    match = LINE.match(line.strip())
    name, msg = (match.group("name"), match.group("msg")) if match else ("", line.strip())
    if msg.startswith("[trace]"):
        return _trace(msg)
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
    if msg.startswith(SKIPPED):
        return Event("skipped", msg)
    if msg.startswith("[打断]") or msg.startswith("打断：") or "打断清缓冲" in msg:
        return Event("interrupt")
    if msg.startswith(PLAYBACK):
        return Event("playback")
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


def remove_log(path: str, inode: int | None) -> None:
    """删除 Harness 日志（里面有口播文字）。只删 inode 对得上的普通文件，不跟随链接。

    没有 inode（不知道是哪个文件）就不删：同名的文件可能是别的实例建的。
    """
    try:
        info = os.lstat(path)
    except OSError:
        return
    if not stat.S_ISREG(info.st_mode) or info.st_ino != inode:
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


# 在说/在听。预装 Harness 没有“开始说”“说完”的日志，按这些信号估算：
# - 播放通道就绪：开始出声。之后一直算在说，直到这一轮的口播回合到来（最多 OPEN_SPEAK 秒）；
# - [口播回合]：一轮文字收齐。服务器下发约为实时的 DELIVERY 倍，文字收齐时 CAM 往往还没说完：
#   知道开始时间就按「开始 + 估算总时长」结束，不知道就按总时长的 1 - 1/DELIVERY 估算剩下的；
#   至少再算 MIN_SPEAK 秒，所以收到口播回合立刻显示在说；
# - [打断]、打断清缓冲：立刻回到在听；
# - 有 trace 时（PAXUEJI_TRACE=1 且 Harness 支持）改用实际收到的语音时长，上面的估算停用。
CHARS_PER_SECOND = 4.5  # 中文语音合成常见语速，约每分钟 270 字
SHORT_PAUSE = 0.15  # ，、：
LONG_PAUSE = 0.35  # 。！？；…
DELIVERY = 1.5
MIN_SPEAK = 1.5
MAX_SPEAK = 50.0  # 口播回合最多 200 字（app.rs truncate_chars）
OPEN_SPEAK = 30.0
MAX_LAG = 2.0  # trace 时间戳和本机读到的时间最多差这么多才拿来校正，超出就当刚到
# 字幕：保留到下一句出现，或说完后 SUBTITLE_HOLD 秒没有新内容。
SUBTITLE_HOLD = 20.0
TOOL_TIMEOUT = 20.0
WAIT_TOOL = "wait_for_timer"  # 一直挂到计时到点，不是在提交，不显示


def speaking_seconds(text: str) -> float:
    """估算一轮口播的总时长：字数按语速，标点按停顿。"""
    seconds = 0.0
    for char in text:
        if char.isspace():
            continue
        if char in "，、：,:":
            seconds += SHORT_PAUSE
        elif char in "。！？；…!?;":
            seconds += LONG_PAUSE
        else:
            seconds += 1 / CHARS_PER_SECOND
    return min(MAX_SPEAK, max(MIN_SPEAK, seconds))


class Voice:
    """Harness 的连接、在说/在听、字幕、正在调用的工具。"""

    def __init__(self) -> None:
        self.link = "starting"
        self.ever_ready = False
        self.subtitle = ""
        self.subtitle_at = 0.0
        self.cut = False  # 这句字幕已经被打断
        self.speaking_until = 0.0
        self.turn_start: float | None = None  # 这一轮开始出声的时间（播放通道就绪），不知道就是 None
        self.traced = False  # 见过 dl/flush trace：改用实际语音时长
        self.tool = ""
        self.tool_since = 0.0
        self.tool_done_at = float("-inf")

    def apply(self, event: Event, now: float, wall: float | None = None) -> None:
        """now 是本机单调时钟；wall 是读到这一行时的 unix 时间，用来按 trace 时间戳校正读取延迟。"""
        kind = event.kind
        if event.text == WAIT_TOOL and kind in {"tool_start", "tool_done"}:
            return
        if kind == "speech":
            # 新一句：字幕换成这一句，保留时间重新算。
            self.subtitle, self.subtitle_at, self.cut = event.text, now, False
            if not self.traced:
                total = speaking_seconds(event.text)
                start = self.turn_start
                if start is not None and now - start <= MAX_SPEAK:
                    end = start + total
                else:
                    end = now + total * (1 - 1 / DELIVERY)
                self.speaking_until = min(now + MAX_SPEAK, max(now + MIN_SPEAK, end))
            self.turn_start = None
        elif kind == "playback":
            if not self.traced:
                self.turn_start = now
                self.speaking_until = max(self.speaking_until, now + OPEN_SPEAK)
        elif kind == "interrupt":
            # 立刻回到在听；字幕留着，让人看清刚才那句。
            self.speaking_until = min(self.speaking_until, now)
            self.turn_start = None
            self.cut = True
        elif kind in {"dl", "flush"}:
            at = self._arrival(event, now, wall)
            if not self.traced:
                # 第一次见到 trace：丢掉估算出来的结束时间，从实际到达的语音算起。
                self.traced = True
                self.speaking_until = min(self.speaking_until, at)
            self.turn_start = None
            if kind == "dl":
                # 播放是排队的：上一块没放完就接在后面，放完了就从这一块到达时开始。
                self.speaking_until = max(self.speaking_until, at) + event.seconds
            else:
                self.speaking_until = min(self.speaking_until, at)
                self.cut = True
        elif kind == "tool_start":
            self.tool, self.tool_since = event.text, now
        elif kind == "tool_done":
            self.tool, self.tool_done_at = "", now
        elif kind == "link":
            self.link = event.text
            if event.text == "ready":
                self.ever_ready = True
            if event.text in {"failed", "closed"}:
                self.speaking_until, self.subtitle, self.tool, self.turn_start = 0.0, "", "", None

    @staticmethod
    def _arrival(event: Event, now: float, wall: float | None) -> float:
        if wall is None or event.at_ms is None:
            return now
        lag = wall - event.at_ms / 1000
        return now - lag if 0 <= lag <= MAX_LAG else now

    def speaking(self, now: float) -> bool:
        return now < self.speaking_until

    def caption(self, now: float) -> str:
        """当前要显示的字幕。说完 SUBTITLE_HOLD 秒后清掉。"""
        if now >= max(self.subtitle_at, self.speaking_until) + SUBTITLE_HOLD:
            self.subtitle = ""
        return self.subtitle

    def current_tool(self, now: float) -> str:
        if self.tool and now - self.tool_since > TOOL_TIMEOUT:
            self.tool = ""
        return self.tool
