"""手机预览进程：开一个只给手机看的临时地址，送摄像头画面，好戴着 CAM 调角度。页面在 Bridge 要的时候才启动它。

    python3 viewer.py <交接目录> <本机 Bridge 地址> <这次预览的编号>

顺序是定死的（见 cam_bridge/preview.py）：先连上本机 Bridge 报到，拿到该监听的局域网地址；等第一张 JPEG 压好，
再开端口；最后在同一条连接上把地址报给 Bridge。这条连接断了，或收到 SIGTERM、页面没了，就关端口、断开手机、退出。
端口开着的时候这条连接一定在，所以 Bridge 看到它断了，就知道地址已经关了。断开之前还要收掉交接目录：摄像头进程找不到
它就不再拷贝画面，不用等页面来收。

从开端口前到全部断开后，一直握着 <交接目录>.lock 这把锁（被强杀时内核会放开）。Bridge 重启后没有以前那条连接，靠它知道
以前的预览进程还在不在。锁文件是空的，留着不删：删了重建就不是同一把锁了。

画面来自摄像头进程（见 camera_host.py、tape.py 的交接目录），约 10 fps，原尺寸、不裁切、不翻转、不叠界面。只留最新
一张：手机慢就跳帧，不排队，也不等它。没有手机连着时不压缩。只用 cv2 压 JPEG，**不 import maix**（会动到摄像头用的
内存池）。最多一个客户端，断开后同一个地址可以再连。画面只放内存；地址、路径不打印。
"""

from __future__ import annotations

import contextlib
import fcntl
import http.client
import io
import json
import os
import secrets
import select
import signal
import socket
import sys
import threading
import time
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from urllib.parse import urlsplit

try:
    from . import recorder, tape
except ImportError:  # 以脚本方式运行：同目录导入
    import recorder  # type: ignore[no-redef]
    import tape  # type: ignore[no-redef]

FPS = 10
POLL = 0.01
BOUNDARY = "nomacook"
HEADER_WAIT = 2.0  # 整个请求头要在这么久之内发完
MAX_HEADER = 8 << 10  # 也不能比这长
SEND_WAIT = 3.0  # 手机这么久收不下一张，就当它不在了
TURN_WAIT = 0.5  # 上一个客户端刚断开时，等它让出位置
BUFFER = 64 << 10  # 发送缓冲只放得下一两张，网慢时旧画面不会攒在里面
MAX_CONNECTIONS = 4


def say(text: str) -> None:
    try:
        print(f"[nomacook_viewer] {text}", file=sys.stderr, flush=True)
    except (OSError, ValueError):
        pass


class Latest:
    """最新的一张 JPEG。"""

    def __init__(self) -> None:
        self.cv = threading.Condition()
        self.number = 0
        self.jpeg = b""
        self.watching = False  # 有手机连着
        self.over = False

    def put(self, jpeg: bytes) -> None:
        with self.cv:
            self.number += 1
            self.jpeg = jpeg
            self.cv.notify_all()

    def after(self, number: int) -> tuple[int, bytes] | None:
        """比 number 新的一张；要停了返回 None。"""
        with self.cv:
            self.cv.wait_for(lambda: self.over or self.number > number)
            return None if self.over else (self.number, self.jpeg)

    def end(self) -> None:
        with self.cv:
            self.over = True
            self.cv.notify_all()


def read_head(conn: socket.socket) -> bytes:
    """收下整个请求头。时间和长度都按总数算：一个字节一个字节地发，也占不住位置。"""
    until = time.monotonic() + HEADER_WAIT
    head = b""
    while (end := head.find(b"\r\n\r\n")) < 0:
        left = until - time.monotonic()
        if left <= 0 or len(head) >= MAX_HEADER:
            raise ConnectionError
        conn.settimeout(left)
        chunk = conn.recv(4096)
        if not chunk:
            raise ConnectionError
        head += chunk
    if end + 4 > MAX_HEADER:
        raise ConnectionError
    conn.settimeout(SEND_WAIT)
    return head


class Handler(BaseHTTPRequestHandler):
    server: "Server"
    server_version, sys_version = "NomaCook", ""

    def handle(self) -> None:
        self.rfile = io.BytesIO(read_head(self.connection))
        super().handle()

    def log_message(self, *_args: object) -> None:
        pass  # 请求行里有随机路径

    def _refuse(self, status: int) -> None:
        self.send_response(status)
        self.send_header("Content-Length", "0")
        self.send_header("Connection", "close")
        self.end_headers()

    def do_GET(self) -> None:  # noqa: N802
        server = self.server
        if not secrets.compare_digest(self.path.encode("latin-1", "replace"), server.path.encode()):
            self._refuse(404)
            return
        if not server.turn.acquire(timeout=TURN_WAIT):
            self._refuse(503)
            return
        try:
            self._stream(server.latest)
        except OSError:
            pass  # 手机断开了，或收不动
        finally:
            server.latest.watching = False
            server.turn.release()

    def _other(self) -> None:
        self._refuse(404)

    do_HEAD = do_POST = do_PUT = do_DELETE = do_OPTIONS = do_PATCH = _other  # noqa: N815

    def _stream(self, latest: Latest) -> None:
        self.connection.setsockopt(socket.IPPROTO_TCP, socket.TCP_NODELAY, 1)
        self.connection.setsockopt(socket.SOL_SOCKET, socket.SO_SNDBUF, BUFFER)
        self.send_response(200)
        self.send_header("Content-Type", f"multipart/x-mixed-replace; boundary={BOUNDARY}")
        self.send_header("Cache-Control", "no-store")
        self.send_header("Connection", "close")
        self.end_headers()
        number = latest.number  # 之前压的那张可能是很久以前的：从下一张开始
        latest.watching = True
        while (found := latest.after(number)) is not None:
            number, jpeg = found
            head = f"--{BOUNDARY}\r\nContent-Type: image/jpeg\r\nContent-Length: {len(jpeg)}\r\n\r\n"
            self.connection.sendall(head.encode() + jpeg + b"\r\n")


class Server(ThreadingHTTPServer):
    daemon_threads = True

    def __init__(self, address: str, latest: Latest) -> None:
        super().__init__((address, 0), Handler)
        self.latest = latest
        self.path = "/" + secrets.token_hex(16)  # 128 位
        self.turn = threading.Lock()  # 正在看的那一个
        self.open: set[socket.socket] = set()
        self._lock = threading.Lock()

    def server_bind(self) -> None:
        self.socket.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
        self.socket.bind(self.server_address)
        self.server_address = self.socket.getsockname()
        self.server_name, self.server_port = self.server_address[:2]  # 不像父类那样反查主机名，会卡住

    def verify_request(self, request, _client) -> bool:  # noqa: ANN001
        with self._lock:
            if len(self.open) >= MAX_CONNECTIONS:
                return False
            self.open.add(request)
            return True

    def shutdown_request(self, request) -> None:  # noqa: ANN001
        with self._lock:
            self.open.discard(request)
        super().shutdown_request(request)

    def handle_error(self, _request, _client) -> None:  # noqa: ANN001
        pass  # 默认会把对方地址打出来

    @property
    def endpoint(self) -> str:
        return f"http://{self.server_address[0]}:{self.server_port}{self.path}"

    def finish(self) -> None:
        """关端口，断开所有连接，等它们的线程都退出。"""
        self.latest.end()
        self.shutdown()
        self.socket.close()
        with self._lock:
            left = list(self.open)
        for request in left:
            try:
                request.shutdown(socket.SHUT_RDWR)
            except OSError:
                pass
        until = time.monotonic() + 2.0
        while self.open and time.monotonic() < until:
            time.sleep(0.005)


class Line:
    """和本机 Bridge 之间的那条连接。"""

    def __init__(self, base: str, number: int) -> None:
        origin = urlsplit(base)
        self.number = number
        self.http = http.client.HTTPConnection(origin.hostname or "", origin.port, timeout=5)

    def _post(self, step: str, **values: str) -> None:
        body = json.dumps({"id": self.number, **values}).encode()
        self.http.request("POST", f"/preview/{step}", body=body, headers={"Content-Type": "application/json"})

    def hello(self) -> None:
        self._post("hello")

    def address(self) -> str | None:
        """报到的结果：该监听的地址；不要了就是 None。"""
        with self.http.getresponse() as response:
            value = json.loads(response.read(4096))
        return value["address"] if response.status == 200 else None

    def ready(self, endpoint: str) -> None:
        self._post("ready", endpoint=endpoint)  # 不会有回应

    def cut(self, wait: float) -> bool:
        """最多等 wait 秒；断了（该停了）返回 True。"""
        return self.http.sock is None or bool(select.select([self.http.sock], [], [], wait)[0])

    def close(self) -> None:
        self.http.close()


def watch(room: str, line: Line, parent: int, stop: Stop) -> None:
    line.hello()
    encode = recorder.cv2_encoder()  # 载入 cv2 要一会儿，和等回应同时进行
    address = line.address()
    if address is None:
        return
    slot, latest, server = tape.Slot(room, tape.FRAME), Latest(), None
    lock = os.open(room + ".lock", os.O_RDWR | os.O_CREAT | os.O_CLOEXEC | os.O_NOFOLLOW, 0o600)
    try:
        fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)  # 握不住就是以前的还没停：不开，也不动它的目录
        try:
            tape.begin(room, FPS)  # 准备好了：从现在起摄像头进程才往里交
            while not line.cut(POLL) and not stop.asked and os.getppid() == parent:
                if server is not None and not latest.watching:
                    continue
                found = slot.take()
                if found is None:
                    continue
                meta, data = found
                latest.put(encode(meta["width"], meta["height"], data))
                if server is None:
                    stop.holding = True
                    server = Server(address, latest)
                    threading.Thread(target=server.serve_forever, args=(0.05,), daemon=True).start()
                    line.ready(server.endpoint)
        finally:
            stop.holding = True
            if server is not None:
                server.finish()
            tape.close(room)
    finally:
        os.close(lock)


class Stop:
    """收到 SIGTERM。没开端口之前直接退出；开了之后只记下来，由主循环收尾：打断收尾的话，和 Bridge 的连接会比
    端口先断，Bridge 就会以为地址已经关了。"""

    asked = holding = False

    def __call__(self, _signum: int, _frame: object) -> None:
        self.asked = True
        if not self.holding:
            raise SystemExit(0)


def main(argv: list[str]) -> int:
    parent = os.getppid()
    room, base, number = argv
    with contextlib.suppress(OSError):
        os.nice(5)  # 和摄像头进程一样，给页面让路
    stop = Stop()
    signal.signal(signal.SIGTERM, stop)
    signal.signal(signal.SIGINT, stop)
    line = Line(base, int(number))
    try:
        watch(room, line, parent, stop)
    except Exception as exc:  # 文字可能带地址，只写类型
        say(f"手机预览停了：{type(exc).__name__}")
        return 1
    finally:
        line.close()  # 最后才断：断了就等于端口已经关了
    return 0


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
