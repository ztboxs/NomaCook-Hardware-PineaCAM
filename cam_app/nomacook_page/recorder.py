"""录制进程：从交接目录取最新的摄像头整帧和界面层，压缩后追加到录像文件。只在开了录屏时由页面启动。

    python3 recorder.py <交接目录> <状态文件> <录像目录> <这次录制的编号> <最长分钟数> <每秒几帧> <pil|cv2>

做菜优先：nice 19，自己到交接目录里取，谁也不用等它。跟不上时最新的盖掉前面的，按序号数出丢了几帧。它出错、
被杀都不影响页面、摄像头和语音。画面用 PIL 或 cv2 软件压 JPEG（start 时在板上比过，选快的），**不 import maix**：板上实测另一个进程再用 MaixPy 编码
会去重新配置芯片的公共内存池（AX_POOL_SetConfig fail），可能影响正在用的摄像头和屏幕。

取帧和压缩在主线程，**主线程不碰存储卡**：SD 卡落盘偶尔要卡一两秒，写文件、落盘、查剩余空间都在 Writer 线程里，
主线程只把压好的数据交给它。它最多攒 BUFFER 这么多（压缩后的，约 5 秒），再多就先不取帧，按丢帧算。

「画面不落盘」只在这里破例，而且只在负责人从终端开了录屏时：录像只写到板子上 root 才能读的目录（目录 700、
文件 600），不上传、不进日志。没开录屏时本进程不存在。

自己停下的情况：收到 SIGTERM（关了录屏、退出 NomaCook，或页面被强杀时内核发的）、页面没了、录满时长、剩余空间
不够、写不进去。前几种都会写好结尾。
"""

from __future__ import annotations

import io
import json
import os
import shutil
import signal
import stat
import sys
import threading
import time
from typing import Callable

try:
    from . import preview, tape
except ImportError:  # 以脚本方式运行：同目录导入
    import preview  # type: ignore[no-redef]
    import tape  # type: ignore[no-redef]

FREE_MIN = 5 << 30  # 剩余空间低于 5 GiB 就停
QUALITY = 85  # 和 90 看不出差别，压得更快，数据少约四分之一
BUFFER = 4 << 20
SYNC_EVERY = 3.0  # 断电最多丢这么多秒


def say(text: str) -> None:
    try:
        print(f"[nomacook_recorder] {text}", file=sys.stderr, flush=True)
    except (OSError, ValueError):
        pass


Encode = Callable[[int, int, memoryview], bytes]


def pil_encoder() -> Encode:
    from PIL import Image

    def encode(width: int, height: int, data: memoryview) -> bytes:
        out = io.BytesIO()
        Image.frombuffer("RGB", (width, height), data, "raw", "RGB", 0, 1).save(out, "JPEG", quality=QUALITY)
        return out.getvalue()

    return encode


def cv2_encoder() -> Encode:
    import cv2
    import numpy

    cv2.setNumThreads(1)  # 不占另一个核

    def encode(width: int, height: int, data: memoryview) -> bytes:
        picture = numpy.frombuffer(data, numpy.uint8).reshape(height, width, 3)
        done, out = cv2.imencode(".jpg", cv2.cvtColor(picture, cv2.COLOR_RGB2BGR), [cv2.IMWRITE_JPEG_QUALITY, QUALITY])
        if not done:
            raise ValueError("imencode")
        return out.tobytes()

    return encode


ENCODERS: dict[str, Callable[[], Encode]] = {"pil": pil_encoder, "cv2": cv2_encoder}


def compare_encoders(width: int, height: int, data: bytes, times: int = 5) -> dict[str, float]:
    """能用的几种压这一张各要多少毫秒 CPU。由 start 和自检脚本调用：录制进程自己不比，不多占内存。"""
    found = {}
    for name, make in ENCODERS.items():
        try:
            encode = make()
            encode(width, height, memoryview(data))  # 第一次要载入编码器，不算
        except Exception:  # 没装，或装坏了
            continue
        start = time.thread_time()
        for _ in range(times):
            encode(width, height, memoryview(data))
        found[name] = (time.thread_time() - start) / times * 1000
    return found


def free_space(folder: str) -> int:
    return shutil.disk_usage(folder).free


def private_folder(path: str) -> None:
    """录像目录：没有就建，权限 700；是链接、不是目录或不是自己的，不用它。"""
    try:
        os.mkdir(path, 0o700)
    except FileExistsError:
        pass
    st = os.lstat(path)
    if not stat.S_ISDIR(st.st_mode) or st.st_uid != os.geteuid():
        raise PermissionError(path)
    if stat.S_IMODE(st.st_mode) != 0o700:
        os.chmod(path, 0o700)


def _sync(fd: int) -> None:
    getattr(os, "fdatasync", os.fsync)(fd)


class Writer(threading.Thread):
    """唯一碰存储卡的线程：追加、落盘、查剩余空间。出错记在 failed、unsynced 里，不往外抛。"""

    def __init__(self, folder: str, fd: int) -> None:
        super().__init__(daemon=True)
        self.folder, self.fd = folder, fd
        self.size = 0  # 已经写进文件的完整记录
        self.free = free_space(folder)
        self.failed = ""  # 写不进去
        self.unsynced = ""  # 没能落盘
        self._waiting: list[bytes] = []
        self._held = 0  # 还没写完的字节
        self._last: bytes | None = None
        self._more = threading.Condition()

    def full(self, times: int = 1) -> bool:
        return self._held >= BUFFER * times

    def add(self, raw: bytes) -> None:
        with self._more:
            self._waiting.append(raw)
            self._held += len(raw)
            self._more.notify()

    def finish(self, raw: bytes) -> None:
        """写完手上的，再写这条结尾，落盘，关文件。"""
        with self._more:
            self._last = raw
            self._more.notify()
        self.join()

    def _write(self, raw: bytes) -> None:
        try:
            preview.write_all(self.fd, raw)
            self.size += len(raw)
        except OSError as exc:
            self.failed = self.failed or type(exc).__name__
            try:
                os.ftruncate(self.fd, self.size)  # 去掉写了一半的那条
            except OSError:
                pass

    def _sync(self) -> None:
        """落了盘的页缓存马上让出来，板子内存很紧。"""
        try:
            _sync(self.fd)
            if hasattr(os, "posix_fadvise"):
                os.posix_fadvise(self.fd, 0, self.size, os.POSIX_FADV_DONTNEED)
        except OSError as exc:
            # 内核对同一个错误可能只报一次：记住，后面成功了也不算没事。
            self.unsynced = self.unsynced or type(exc).__name__

    def run(self) -> None:
        synced = checked = time.monotonic()
        over = False
        while not over:
            with self._more:
                self._more.wait_for(lambda: self._waiting or self._last is not None, timeout=0.5)
                batch, self._waiting = self._waiting, []
                over = self._last is not None
            for raw in batch:
                if not self.failed:  # 界面是增量：断过一条，后面的就接不上了
                    self._write(raw)
                with self._more:
                    self._held -= len(raw)
            now = time.monotonic()
            if now - checked >= 1.0:
                checked = now
                try:
                    self.free = free_space(self.folder)
                except OSError:
                    pass
            if not over and now - synced >= SYNC_EVERY:
                self._sync()
                synced = time.monotonic()
        assert self._last is not None
        self._write(self._last)
        self._sync()
        try:
            os.close(self.fd)
        except OSError as exc:
            self.unsynced = self.unsynced or type(exc).__name__


class Recorder:
    def __init__(self, room: str, status: str, folder: str, ident: str, minutes: int, fps: int = 15, encoder: str = "pil") -> None:
        self.room, self.status, self.folder, self.ident = room, status, folder, ident
        self.longest = minutes * 60.0
        self.fps, self.encoder = fps, encoder
        self.poll = 0.25 / fps  # 一帧的时间里看四次就够
        self.asked = False
        self.reason = ""
        self.path = ""
        self.writer: Writer | None = None
        self.frames = self.dropped = self.screens = self.screens_dropped = 0
        self.single = False
        self.started = time.monotonic()
        self.wall = time.time()
        self._last: dict[str, tuple[int, int]] = {}  # 每路最近一份的 (序号, 时间)
        self._screen = tape.Screen()

    def _open(self) -> int:
        stem = time.strftime("nomacook-%Y%m%d-%H%M%S", time.localtime(self.wall))
        flags = os.O_WRONLY | os.O_CREAT | os.O_EXCL | os.O_APPEND | os.O_NOFOLLOW | os.O_CLOEXEC
        for number in range(1, 100):
            self.path = os.path.join(self.folder, stem + (f"-{number}" if number > 1 else "") + ".ncr")
            try:
                fd = os.open(self.path, flags, 0o600)
                break
            except FileExistsError:
                continue
        else:
            raise FileExistsError(stem)
        folder = os.open(self.folder, os.O_RDONLY)
        try:
            os.fsync(folder)  # 断电后文件名也在
        finally:
            os.close(folder)
        return fd

    # 取

    def _missed(self, name: str, meta: dict) -> int | None:
        """和上一份之间漏了几份；不是新的返回 None。序号变小是摄像头重开过，不算漏。"""
        seq, t = meta["seq"], meta["t"]
        last = self._last.get(name)
        if last is not None and t <= last[1]:
            return None
        self._last[name] = seq, t
        return max(0, seq - last[0] - 1) if last is not None else 0

    def take(self, screen: tape.Slot, frame: tape.Slot, encode: Encode) -> bool:
        """各取最新的一份交给 Writer。什么都没有返回 False。"""
        writer = self.writer
        assert writer is not None
        got = False
        # 卡住太久时界面也先不取（很少见）：留在交接目录里，缓过来取到的还是最新一页，增量不会断。
        found = screen.take() if not writer.full(2) else None
        if found is not None:
            meta, data = found
            missed = self._missed(tape.UI, meta)
            if missed is not None:
                got = True
                self.single = meta["format"] == "RGB"
                seq, t = meta.pop("seq"), meta.pop("t")
                writer.add(tape.entry(tape.SCREEN, seq, t, self._screen.encode(meta, bytes(data))))
                self.screens += 1
                self.screens_dropped += missed
        found = frame.take() if not writer.full() else None
        if found is not None:
            meta, data = found
            missed = self._missed(tape.FRAME, meta)
            if missed is not None:
                got = True
                writer.add(tape.entry(tape.PICTURE, meta["seq"], meta["t"], encode(meta["width"], meta["height"], data)))
                self.frames += 1
                self.dropped += missed
        return got

    def _why_stop(self, parent: int) -> str:
        writer = self.writer
        assert writer is not None
        if writer.failed:
            return f"写不进去（{writer.failed}）"
        if self.asked or os.getppid() != parent:
            return "正常停止"
        if writer.unsynced:
            return f"写不进去（{writer.unsynced}）"
        if writer.free < FREE_MIN:
            return "剩余空间不够"
        if time.monotonic() - self.started >= self.longest:
            return f"录满 {self.longest / 60:.0f} 分钟"
        return ""

    def _report(self, state: str) -> None:
        """给 record_cam.py status 看的。只有数字和文件名，没有画面；放内存，不写卡。"""
        writer = self.writer
        value = {
            "id": self.ident, "state": state, "reason": self.reason, "file": self.path,
            "bytes": writer.size if writer else 0, "free": writer.free if writer else 0,
            "seconds": round(time.monotonic() - self.started, 1), "updated": time.monotonic(),
            "fps": self.fps, "encoder": self.encoder, "frames": self.frames, "dropped": self.dropped,
            "screens": self.screens, "screens_dropped": self.screens_dropped, "single": self.single,
        }  # fmt: skip
        try:
            preview.atomic(self.status, json.dumps(value).encode())
        except OSError:
            pass

    def run(self) -> int:
        parent = os.getppid()
        try:
            encode = ENCODERS[self.encoder]()
            private_folder(self.folder)
            if free_space(self.folder) < FREE_MIN:
                self.reason = "剩余空间不够"
                self._report("finished")
                say("剩余空间不够，没有开始录")
                return 0
            self.writer = Writer(self.folder, self._open())
        except (ImportError, OSError) as exc:
            self.reason = f"开不了（{type(exc).__name__}）"
            self._report("failed")
            say(self.reason)
            return 1
        self.writer.start()
        code = 0
        try:
            self.reason = self._record(parent, encode)
        except Exception as exc:
            self.reason = f"出错了（{type(exc).__name__}）"
            code = 1
        self._finish(self.writer, time.monotonic_ns())  # 结束时间是停止取帧的这一刻，不算后面落盘等的时间
        return code

    def _record(self, parent: int, encode: Encode) -> str:
        """录到该停为止，返回为什么停。"""
        assert self.writer is not None
        say(f"开始录屏，每秒 {self.fps} 帧，用 {self.encoder} 压缩")
        screen, frame = tape.Slot(self.room, tape.UI), tape.Slot(self.room, tape.FRAME)
        about = {"format": 1, "wall": self.wall, "fps": self.fps}
        self.started = time.monotonic()
        self.writer.add(tape.entry(tape.START, 0, time.monotonic_ns(), json.dumps(about).encode()))
        try:
            tape.begin(self.room, self.fps)  # 准备好了：从现在起才往里交
        except OSError:
            if not self.asked and tape.ours(self.room):
                raise  # 目录已经没了就是刚开又关：下面正常停
        looked = 0.0
        while not (reason := self._why_stop(parent)):
            now = time.monotonic()
            if now - looked >= 1.0:
                looked = now
                self._report("recording")
            if not self.take(screen, frame, encode):
                time.sleep(self.poll)
        return reason

    def _finish(self, writer: Writer, ended: int) -> None:
        writer.finish(tape.entry(tape.END, 0, ended, json.dumps({"reason": self.reason}, ensure_ascii=False).encode()))
        trouble = writer.failed or writer.unsynced
        if trouble and not self.reason.startswith("写不进去"):
            # 已经写好的都留着，但不能让人以为整段都存好了。
            self.reason += f"，但有内容没能落盘（{trouble}），末尾可能不全"
        self._report("finished")
        say(f"录屏停了：{self.reason}。{self.frames} 帧，丢 {self.dropped} 帧")


def main(argv: list[str]) -> int:
    room, status, folder, ident, minutes, fps, encoder = argv
    recorder = Recorder(room, status, folder, ident, int(minutes), int(fps), encoder)

    def ask(_signum: int, _frame: object) -> None:
        recorder.asked = True  # 写完手上这条再停

    for signum in (signal.SIGTERM, signal.SIGINT, signal.SIGHUP):
        signal.signal(signum, ask)
    try:
        os.nice(19)
    except OSError:
        pass
    return recorder.run()


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
