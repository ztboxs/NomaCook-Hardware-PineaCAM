"""取景画面：feeder 写、页面读的内存文件。只用标准库（feeder 由 Harness 以脚本方式运行）。

文件 /dev/shm/nomacook_preview.rgb（内存文件系统，不写闪存，权限 600）：
12 字节头（b"NCPV"、宽、高 各 2 字节，序号 4 字节，小端）+ 宽×高×3 字节 RGB888。
feeder 每次先写临时文件再改名，页面读到的总是一整帧。画面不打印、不记录、不上传，
feeder 退出、页面退出收尾和下次启动时都会删掉。
"""

from __future__ import annotations

import os
import struct
from dataclasses import dataclass

PATH = "/dev/shm/nomacook_preview.rgb"
MAGIC = b"NCPV"
HEAD = struct.Struct("<4sHHI")
MAX_SIDE = 1024
STALE = 1.0  # 超过 1 秒没有新画面（feeder 停了或被强杀）就当没有画面


@dataclass(frozen=True)
class Frame:
    width: int
    height: int
    seq: int
    data: bytes


def shrink(data: bytes, width: int, height: int) -> tuple[bytes, int, int]:
    """隔行隔列取点，长宽各缩一半。整行用切片在 C 里复制，不逐像素循环。"""
    w, h = (width + 1) // 2, (height + 1) // 2
    stride, row_out = width * 3, w * 3
    out = bytearray(w * h * 3)
    at = 0
    for y in range(0, height, 2):
        row = data[y * stride : (y + 1) * stride]
        for channel in range(3):
            out[at + channel : at + row_out : 3] = row[channel::6]
        at += row_out
    return bytes(out), w, h


def write_all(fd: int, data: bytes) -> None:
    view = memoryview(data)
    while view:
        view = view[os.write(fd, view) :]


def atomic(path: str, *parts: bytes) -> None:
    """原子写：同目录临时文件写完再改名。临时文件先删再排他新建（权限 600），同名的文件或链接
    不会被沿用。失败时删掉临时文件再抛出。"""
    temporary = f"{path}.{os.getpid()}.tmp"
    flags = os.O_WRONLY | os.O_CREAT | os.O_EXCL | getattr(os, "O_NOFOLLOW", 0) | getattr(os, "O_CLOEXEC", 0)
    try:
        remove(temporary)
        fd = os.open(temporary, flags, 0o600)
        try:
            for part in parts:
                write_all(fd, part)
        finally:
            os.close(fd)
        os.replace(temporary, path)
    except OSError:
        remove(temporary)
        raise


def write(path: str, frame: Frame) -> None:
    atomic(path, HEAD.pack(MAGIC, frame.width, frame.height, frame.seq & 0xFFFFFFFF), frame.data)


def read(path: str) -> Frame | None:
    """读一整帧；文件不在、格式不对或长度不符都返回 None。"""
    try:
        fd = os.open(path, os.O_RDONLY | getattr(os, "O_NOFOLLOW", 0) | getattr(os, "O_CLOEXEC", 0))
    except OSError:
        return None
    with os.fdopen(fd, "rb") as file:
        size = os.fstat(file.fileno()).st_size
        if size > HEAD.size + MAX_SIDE * MAX_SIDE * 3:
            return None
        raw = file.read(size)  # 按文件实际大小读，不按上限分配（文件改名后不再变）
    if len(raw) < HEAD.size:
        return None
    magic, width, height, seq = HEAD.unpack_from(raw)
    if magic != MAGIC or not (0 < width <= MAX_SIDE and 0 < height <= MAX_SIDE):
        return None
    if len(raw) != HEAD.size + width * height * 3:
        return None
    return Frame(width, height, seq, raw[HEAD.size :])


def remove(path: str) -> None:
    try:
        os.unlink(path)
    except OSError:
        pass


class Reader:
    """页面每帧调用 poll：有新画面、或画面过期变成「没有画面」时返回 True。"""

    def __init__(self, path: str = PATH) -> None:
        self.path = path
        self.frame: Frame | None = None
        self._key: tuple[int, int, int] | None = None
        self._fresh = float("-inf")

    def recent(self, now: float, seconds: float) -> bool:
        """最近这么多秒内有没有真的来过新画面。"""
        return now - self._fresh < seconds

    def poll(self, now: float) -> bool:
        try:
            st = os.stat(self.path)
            key: tuple[int, int, int] | None = (st.st_ino, st.st_mtime_ns, st.st_size)
        except OSError:
            key = None
        if key is not None and key != self._key:
            self._key = key
            frame = read(self.path)
            if frame is not None and (self.frame is None or frame.seq != self.frame.seq):
                self.frame, self._fresh = frame, now
                return True
        if self.frame is not None and now - self._fresh > STALE:
            self.frame = None
            return True
        return False
