"""录制进程：从交接目录取最新的摄像头整帧和界面层，压缩后追加到录像文件。只在开了录屏时由页面启动。

    python3 recorder.py <交接目录> <状态文件> <录像目录> <这次录制的编号> <最长分钟数>

做菜优先：nice 19，自己到交接目录里取，谁也不用等它。跟不上时最新的盖掉前面的，按序号数出丢了几帧。它出错、
被杀都不影响页面、摄像头和语音。画面用 PIL 软件压 JPEG，**不 import maix**：板上实测另一个进程再用 MaixPy 编码
会去重新配置芯片的公共内存池（AX_POOL_SetConfig fail），可能影响正在用的摄像头和屏幕。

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
QUALITY = 90
POLL = 0.01
SYNC_EVERY = 3.0  # 断电最多丢这么多秒


def say(text: str) -> None:
    try:
        print(f"[nomacook_recorder] {text}", file=sys.stderr, flush=True)
    except (OSError, ValueError):
        pass


def jpeg_encoder() -> Callable[[int, int, memoryview], bytes]:
    from PIL import Image

    def encode(width: int, height: int, data: memoryview) -> bytes:
        out = io.BytesIO()
        Image.frombuffer("RGB", (width, height), data, "raw", "RGB", 0, 1).save(out, "JPEG", quality=QUALITY)
        return out.getvalue()

    return encode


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


class Recorder:
    def __init__(self, room: str, status: str, folder: str, ident: str, minutes: int) -> None:
        self.room, self.status, self.folder, self.ident = room, status, folder, ident
        self.longest = minutes * 60.0
        self.asked = False
        self.reason = ""
        self.path = ""
        self.fd = -1
        self.size = 0
        self.frames = self.dropped = self.screens = self.screens_dropped = 0
        self.single = False
        self.started = time.monotonic()
        self.wall = time.time()
        self._last: dict[str, tuple[int, int]] = {}  # 每路最近一份的 (序号, 时间)
        self._screen = tape.Screen()
        self._sync_failed = ""
        self._over = threading.Event()
        self._syncing = threading.Thread(target=self._keep_syncing, daemon=True)

    # 文件

    def _open(self) -> None:
        private_folder(self.folder)
        stem = time.strftime("nomacook-%Y%m%d-%H%M%S", time.localtime(self.wall))
        flags = os.O_WRONLY | os.O_CREAT | os.O_EXCL | os.O_APPEND | os.O_NOFOLLOW | os.O_CLOEXEC
        for number in range(1, 100):
            self.path = os.path.join(self.folder, stem + (f"-{number}" if number > 1 else "") + ".ncr")
            try:
                self.fd = os.open(self.path, flags, 0o600)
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

    def _add(self, kind: bytes, seq: int, t: int, body: bytes) -> bool:
        raw = tape.entry(kind, seq, t, body)
        try:
            preview.write_all(self.fd, raw)
        except OSError as exc:
            self.reason = f"写不进去（{type(exc).__name__}）"
            try:
                os.ftruncate(self.fd, self.size)  # 去掉写了一半的那条
            except OSError:
                pass
            return False
        self.size += len(raw)
        return True

    def _keep_syncing(self) -> None:
        """单独一个线程落盘：卡在存储上时最多丢几帧。落了盘的页缓存马上让出来，板子内存很紧。"""
        while not self._over.wait(SYNC_EVERY):
            try:
                size = self.size
                _sync(self.fd)
                if hasattr(os, "posix_fadvise"):
                    os.posix_fadvise(self.fd, 0, size, os.POSIX_FADV_DONTNEED)
            except OSError as exc:
                self._sync_failed = type(exc).__name__
                return

    # 取和写

    def _missed(self, name: str, meta: dict) -> int | None:
        """和上一份之间漏了几份；不是新的返回 None。序号变小是摄像头重开过，不算漏。"""
        seq, t = meta["seq"], meta["t"]
        last = self._last.get(name)
        if last is not None and t <= last[1]:
            return None
        self._last[name] = seq, t
        return max(0, seq - last[0] - 1) if last is not None else 0

    def take(self, screen: tape.Slot, frame: tape.Slot, encode) -> bool:  # noqa: ANN001
        """各取最新的一份写进去。什么都没有返回 False。"""
        got = False
        found = screen.take()
        if found is not None:
            meta, data = found
            missed = self._missed(tape.UI, meta)
            if missed is not None:
                got = True
                self.single = meta["format"] == "RGB"
                seq, t = meta.pop("seq"), meta.pop("t")
                if not self._add(tape.SCREEN, seq, t, self._screen.encode(meta, bytes(data))):
                    return True
                self.screens += 1
                self.screens_dropped += missed
        found = frame.take()
        if found is not None:
            meta, data = found
            missed = self._missed(tape.FRAME, meta)
            if missed is not None:
                got = True
                if self._add(tape.PICTURE, meta["seq"], meta["t"], encode(meta["width"], meta["height"], data)):
                    self.frames += 1
                    self.dropped += missed
        return got

    def _why_stop(self, parent: int) -> str:
        if self.reason:
            return self.reason
        if self.asked or os.getppid() != parent:
            return "正常停止"
        if self._sync_failed:
            return f"写不进去（{self._sync_failed}）"
        if time.monotonic() - self.started >= self.longest:
            return f"录满 {self.longest / 60:.0f} 分钟"
        return ""

    def _report(self, state: str) -> None:
        """给 record_cam.py status 看的。只有数字和文件名，没有画面；放内存，不写卡。"""
        try:
            free = free_space(self.folder)
        except OSError:
            free = 0
        value = {
            "id": self.ident, "state": state, "reason": self.reason, "file": self.path, "bytes": self.size,
            "seconds": round(time.monotonic() - self.started, 1), "updated": time.monotonic(),
            "frames": self.frames, "dropped": self.dropped,
            "screens": self.screens, "screens_dropped": self.screens_dropped, "single": self.single, "free": free,
        }  # fmt: skip
        try:
            preview.atomic(self.status, json.dumps(value).encode())
        except OSError:
            pass

    def run(self) -> int:
        parent = os.getppid()
        try:
            encode = jpeg_encoder()
            private_folder(self.folder)
            if free_space(self.folder) < FREE_MIN:
                self.reason = "剩余空间不够"
                self._report("finished")
                say("剩余空间不够，没有开始录")
                return 0
            self._open()
        except (ImportError, OSError) as exc:
            self.reason = f"开不了（{type(exc).__name__}）"
            self._report("failed")
            say(self.reason)
            return 1
        try:
            return self._record(parent, encode)
        except Exception as exc:
            self.reason = f"出错了（{type(exc).__name__}）"
            say(self.reason)
            return 1
        finally:
            self._finish()

    def _record(self, parent: int, encode) -> int:  # noqa: ANN001
        say("开始录屏")
        self._syncing.start()
        screen, frame = tape.Slot(self.room, tape.UI), tape.Slot(self.room, tape.FRAME)
        about = {"format": 1, "wall": self.wall}
        self._add(tape.START, 0, time.monotonic_ns(), json.dumps(about).encode())
        looked = 0.0
        while not (reason := self._why_stop(parent)):
            now = time.monotonic()
            if now - looked >= 1.0:
                looked = now
                self._report("recording")
                if free_space(self.folder) < FREE_MIN:
                    self.reason = "剩余空间不够"
                    continue
            if not self.take(screen, frame, encode):
                time.sleep(POLL)
        self.reason = reason
        return 0

    def _finish(self) -> None:
        self._over.set()
        if self._syncing.ident is not None:
            self._syncing.join()  # 它手上那次的结果也要算
        self._add(tape.END, 0, time.monotonic_ns(), json.dumps({"reason": self.reason}, ensure_ascii=False).encode())
        for step in (_sync, os.close):
            try:
                step(self.fd)
            except OSError as exc:
                self._sync_failed = self._sync_failed or type(exc).__name__
        if self._sync_failed and not self.reason.startswith("写不进去"):
            # 已经写好的都留着，但不能让人以为整段都存好了。
            self.reason += f"，但有内容没能落盘（{self._sync_failed}），末尾可能不全"
        self._report("finished")
        say(f"录屏停了：{self.reason}。{self.frames} 帧，丢 {self.dropped} 帧")


def main(argv: list[str]) -> int:
    room, status, folder, ident, minutes = argv
    recorder = Recorder(room, status, folder, ident, int(minutes))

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
