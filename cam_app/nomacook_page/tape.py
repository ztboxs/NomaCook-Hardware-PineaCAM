"""录屏用的两种格式（手机预览也用第一种，另有自己的目录，只交 frame）：/dev/shm 里的交接文件，和落盘的录像文件。只用标准库，电脑上合成时也用这一份。

**交接目录**（默认 /dev/shm/nomacook_record，权限 700）：页面开录时建、停录时删。录制进程准备好取了，才在里面写
rate（每秒要几帧）；有了它，摄像头进程和页面才开始往里交，录制进程启动的那一两秒不白拷贝。交的只有两个文件，
各只留最新的一份，后来的盖掉前面的，不排队：frame 是摄像头进程写的整帧，ui 是页面写的界面层。

**录像文件**（.ncr）：一条接一条往后追加，每条是 [头][内容]，头里有种类、序号、单调时钟的时间和校验。断电或
强杀只会坏最后那一点：读到长度不够或校验不对的地方为止，前面的都能用。
"""

from __future__ import annotations

import json
import os
import re
import stat
import struct
import time
import zlib
from typing import Any, BinaryIO, Iterator, NamedTuple

try:
    from . import preview
except ImportError:  # 以脚本方式运行：同目录导入
    import preview  # type: ignore[no-redef]

FRAME, UI, RATE = "frame", "ui", "rate"
SECOND = 1_000_000_000
MAX_SLOT = 16 << 20

MAGIC = b"NCRT"
HEAD = struct.Struct("<4scIQII")  # 标记、种类、序号、时间（纳秒）、内容长度、校验
START, PICTURE, SCREEN, END = b"S", b"F", b"U", b"E"
LENGTH = struct.Struct("<I")


def pack(meta: dict[str, Any]) -> bytes:
    """放在数据前面的说明：[长度][JSON]。"""
    raw = json.dumps(meta, separators=(",", ":")).encode()
    return LENGTH.pack(len(raw)) + raw


def unpack(raw: bytes) -> tuple[dict[str, Any], memoryview]:
    (length,) = LENGTH.unpack_from(raw)
    at = LENGTH.size + length
    return json.loads(raw[LENGTH.size : at]), memoryview(raw)[at:]


# 交接目录


def identity(room: str) -> int | None:
    """交接目录在，是真目录，而且是自己建的：返回它的 inode。否则返回 None。"""
    try:
        st = os.lstat(room)
    except OSError:
        return None
    return st.st_ino if stat.S_ISDIR(st.st_mode) and st.st_uid == os.geteuid() else None


def ours(room: str) -> bool:
    return identity(room) is not None


def begin(room: str, fps: int) -> None:
    """录制或预览进程：准备好了，可以交了。"""
    preview.atomic(os.path.join(room, RATE), str(fps).encode())


def rate(room: str) -> int | None:
    """每秒要几帧；录制进程还没准备好时是 None。"""
    try:
        with open(os.path.join(room, RATE), "rb") as file:
            return int(file.read(8)) or None
    except (OSError, ValueError):
        return None


class Pace:
    """摄像头进程：这一帧要不要交。

    按时间挑，不按「每几帧取一帧」：摄像头的帧率不固定（板上实测平均约 35，前后波动大）。按固定的
    节拍，每拍取到点后的第一帧，平均正好是要的帧率，每张离自己的拍子不超过摄像头的一帧。"""

    def __init__(self, room: str) -> None:
        self.room = room
        self._room_id: int | None = None
        self._gap = 0
        self._next = 0

    def due(self, t: int) -> bool:
        found = identity(self.room)
        if found is None:
            self._room_id = None
            return False
        if found != self._room_id:
            fps = rate(self.room)
            if fps is None:
                return False
            self._room_id, self._gap, self._next = found, SECOND // fps, t
        if t < self._next - self._gap // 8:  # 早到一点点就算到点：两边帧率相同时，抖动不会让它隔帧漏掉
            return False
        self._next += self._gap
        if self._next <= t:  # 摄像头停顿过：从现在重新打拍子，不连着补
            self._next = t + self._gap
        return True


def put(room: str, name: str, meta: dict[str, Any], data: bytes) -> None:
    """换上最新的一份。读的人拿到的总是完整的一份，写的人从不等它。"""
    preview.atomic(os.path.join(room, name), pack(meta), data)


class Slot:
    """录制、预览进程读：有新的一份就返回，没有返回 None。"""

    def __init__(self, room: str, name: str) -> None:
        self.path = os.path.join(room, name)
        self._key: tuple[int, int] | None = None

    def take(self) -> tuple[dict[str, Any], memoryview] | None:
        try:
            st = os.stat(self.path)
            key = st.st_ino, st.st_mtime_ns
            if key == self._key or st.st_size > MAX_SLOT:
                return None
            with open(self.path, "rb") as file:
                raw = file.read()
        except OSError:
            return None
        self._key = key
        return unpack(raw)


def _empty(folder: str) -> None:
    if not ours(folder):
        return
    try:
        for name in os.listdir(folder):
            preview.remove(os.path.join(folder, name))
        os.rmdir(folder)
    except OSError:
        pass  # 摄像头进程正好写到一半：下次再删


def close(room: str) -> bool:
    """删掉交接目录，返回它是不是真的不在了。只有持着运行锁的页面，和它起的预览进程（退出时，
    只收自己那个）能调用。

    先挪开再删：摄像头进程找不到它，下一帧就不写了。每次挪到不同的名字，不会被别的文件挡住；
    挪不开就在原地删。"""
    if ours(room):
        try:
            os.rename(room, f"{room}.{os.getpid()}-{time.monotonic_ns()}.old")
        except OSError:
            _empty(room)
    parent, name = os.path.split(room)
    try:
        around = os.listdir(parent)
    except OSError:
        around = []
    for other in around:  # 包括以前没删完的；只认上面起的名字，别人放的不动
        if re.fullmatch(re.escape(name) + r"\.\d+-\d+\.old", other):
            _empty(os.path.join(parent, other))
    return not ours(room)


# 录像文件


def entry(kind: bytes, seq: int, t: int, body: bytes) -> bytes:
    check = zlib.crc32(body, zlib.crc32(struct.pack("<cIQ", kind, seq, t)))
    return HEAD.pack(MAGIC, kind, seq, t, len(body), check) + body


class Entry(NamedTuple):
    kind: bytes
    seq: int
    t: int
    at: int  # 内容在文件里的位置
    body: bytes


def entries(file: BinaryIO) -> Iterator[Entry]:
    """从头读到第一处不完整的地方。"""
    size = file.seek(0, os.SEEK_END)
    at = 0
    while True:
        file.seek(at)
        raw = file.read(HEAD.size)
        if len(raw) < HEAD.size:
            break
        magic, kind, seq, t, length, check = HEAD.unpack(raw)
        start = at + HEAD.size
        if magic != MAGIC or start + length > size:
            break
        body = file.read(length)
        if len(body) < length or zlib.crc32(body, zlib.crc32(struct.pack("<cIQ", kind, seq, t))) != check:
            break
        yield Entry(kind, seq, t, start, body)
        at = start + length


class Screen:
    """界面层的增量：只存变化的那几行。写的时候 encode，读的时候按顺序 decode。

    倒计时每秒变一次，变的只有卡片那一段，不用每次都压整张。"""

    def __init__(self) -> None:
        self.meta: dict[str, Any] = {}
        self.data: bytes | bytearray = b""

    def encode(self, meta: dict[str, Any], data: bytes) -> bytes:
        """meta 至少有 format、width、height。"""
        stride = len(data) // meta["height"]
        top, bottom = 0, meta["height"]
        if all(meta[name] == self.meta.get(name) for name in ("format", "width", "height")):
            old = self.data
            while top < bottom and data[top * stride : (top + 1) * stride] == old[top * stride : (top + 1) * stride]:
                top += 1
            while bottom > top and data[(bottom - 1) * stride : bottom * stride] == old[(bottom - 1) * stride : bottom * stride]:
                bottom -= 1
        self.meta, self.data = meta, data
        return pack({**meta, "top": top}) + zlib.compress(data[top * stride : bottom * stride], 1)

    def decode(self, body: bytes) -> None:
        meta, packed = unpack(body)
        part = zlib.decompress(packed)
        start = meta.pop("top") * meta["width"] * len(meta["format"])
        size = meta["width"] * meta["height"] * len(meta["format"])
        if not isinstance(self.data, bytearray) or len(self.data) != size:
            self.data = bytearray(size)
        self.data[start : start + len(part)] = part
        self.meta = meta
