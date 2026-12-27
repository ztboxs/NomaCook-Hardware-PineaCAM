"""页面和本机 Bridge 之间的读写。网络请求都在后台线程里，不卡画屏和触摸。"""

from __future__ import annotations

import json
import queue
import threading
import time
import urllib.request
from typing import Any

BASE = "http://127.0.0.1:8765"
STATUS_INTERVAL = 0.7
TIMEOUT = 3.0
TOUCH_TIMEOUT = 15.0
# 主循环这么久没续期，就不再替它报就绪：它卡住时手机上点了开始也启动不了语音。
READY_LEASE = 3.0

# 只连本机，不走系统代理。
_OPENER = urllib.request.build_opener(urllib.request.ProxyHandler({}))


def _get(url: str, timeout: float) -> dict[str, Any]:
    with _OPENER.open(url, timeout=timeout) as response:
        value = json.loads(response.read(1024 * 1024))
    if not isinstance(value, dict):
        raise ValueError("status is not an object")
    return value


def _post(url: str, body: dict[str, Any], timeout: float) -> dict[str, Any]:
    data = json.dumps(body).encode("utf-8")
    request = urllib.request.Request(
        url, data=data, method="POST", headers={"Content-Type": "application/json"}
    )
    with _OPENER.open(request, timeout=timeout) as response:
        value = json.loads(response.read(64 * 1024))
    if not isinstance(value, dict):
        raise ValueError("touch result is not an object")
    return value


class BridgeLink:
    def __init__(self, base: str = BASE, interval: float = STATUS_INTERVAL) -> None:
        self.base = base.rstrip("/")
        self.interval = interval
        self._lock = threading.Lock()
        self._status: dict[str, Any] | None = None
        self._fetched_at = 0.0
        self._last_ok: float | None = None
        self._failed_since: float | None = None
        self._wake = threading.Event()
        self._stop = threading.Event()
        # (页面给这次点按的编号, 结果)
        self.results: queue.Queue[tuple[int, dict[str, Any]]] = queue.Queue()
        self._ready_at = float("-inf")
        self.preview = 0  # Bridge 现在要开着的那次手机预览，0 是不要
        self._thread = threading.Thread(target=self._run, name="bridge-status", daemon=True)

    def start(self) -> None:
        self._thread.start()

    def stop(self) -> None:
        self._stop.set()
        self._wake.set()

    def refresh(self) -> None:
        self._wake.set()

    @property
    def ready(self) -> bool:
        """摄像头在工作、语音能启动：Bridge 据此上报，手机上才能点开始。主循环每帧设一次，不续期就失效。"""
        return time.monotonic() - self._ready_at < READY_LEASE

    @ready.setter
    def ready(self, value: bool) -> None:
        self._ready_at = time.monotonic() if value else float("-inf")

    def _run(self) -> None:
        """每 interval 秒读一次。没在做菜时 Bridge 会压住差不多这么久再回，要开、要停手机预览就马上回：
        这时立即接着读，下一次变化也能马上知道。"""
        while not self._stop.is_set():
            began, known = time.monotonic(), self.preview
            self.poll()
            if self.preview == known:
                self._wake.wait(max(0.0, self.interval - (time.monotonic() - began)))
            self._wake.clear()

    def poll(self) -> None:
        try:
            page = "ready" if self.ready else "waiting"
            status = _get(f"{self.base}/status?page={page}&preview={self.preview}", TIMEOUT)
        except Exception:
            with self._lock:
                if self._failed_since is None:
                    self._failed_since = time.monotonic()
            return
        number = status.pop("preview", 0)  # 旧版 Bridge 没有
        self.preview = number if type(number) is int else 0
        with self._lock:
            self._status = status
            self._fetched_at = self._last_ok = time.monotonic()
            self._failed_since = None

    def snapshot(self) -> tuple[dict[str, Any] | None, float, float | None]:
        """(最近一次状态, 取到它的时刻, 连续失败开始的时刻)。"""
        with self._lock:
            return self._status, self._fetched_at, self._failed_since

    def touch(self, button: str, view_ref: str, op: int) -> None:
        """后台提交，结果连同编号放进 results，由画屏循环按编号结算。"""

        def work() -> None:
            try:
                result = _post(f"{self.base}/touch/{button}", {"view_ref": view_ref}, TOUCH_TIMEOUT)
            except Exception:
                result = {
                    "ok": False,
                    "error_code": "BRIDGE_UNREACHABLE",
                    "message": "没有收到结果，不确定有没有生效，请看手机上的步骤。",
                }
            self.results.put((op, result))
            self.refresh()

        threading.Thread(target=work, name=f"touch-{button}", daemon=True).start()
