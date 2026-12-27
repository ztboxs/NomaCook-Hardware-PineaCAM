from __future__ import annotations

import logging
import subprocess
import threading
import time
import uuid
from pathlib import Path
from typing import Callable

from .config import Config
from .errors import BridgeError
from .transport import call

LOG = logging.getLogger("nomacook.cam_bridge")

INTERVAL = 15.0
CHECK_TIMEOUT = 3.0
WIRELESS = Path("/proc/net/wireless")


def harness_running(command: tuple[str, ...]) -> bool:
    """运行配置的检测命令，退出码 0 表示 Harness 正在运行。没有配置或检测失败都算没有运行。"""
    if not command:
        return False
    try:
        done = subprocess.run(
            command,
            stdin=subprocess.DEVNULL,
            stdout=subprocess.DEVNULL,
            stderr=subprocess.DEVNULL,
            timeout=CHECK_TIMEOUT,
        )
    except (OSError, subprocess.SubprocessError):
        return False
    return done.returncode == 0


def wifi_rssi() -> int | None:
    """读不到或数值不像 dBm 时返回 None，不填假数字。"""
    try:
        for line in WIRELESS.read_text(encoding="ascii").splitlines()[2:]:
            level = int(float(line.split()[3]))
            if -127 <= level < 0:
                return level
    except (OSError, ValueError, IndexError):
        pass
    return None


class Heartbeat:
    """在独立线程里上报在线，和工具调用不共用连接或锁。

    camera_ready、mic_ready：NomaCook 页面开着时按页面说的报。点开始之前语音不运行，但摄像头已经在工作、
    语音随时能启动；手机 App 要这两项都为真才让点开始，只看 Harness 在不在运行就永远开始不了。
    页面没开时照旧看 Harness。
    """

    def __init__(
        self,
        config: Config,
        interval: float = INTERVAL,
        page_ready: Callable[[], bool | None] = lambda: None,
    ) -> None:
        self.config = config
        self.interval = interval
        self.page_ready = page_ready
        self.boot_id = uuid.uuid4().hex
        self._stop = threading.Event()
        self._thread = threading.Thread(target=self._run, name="heartbeat", daemon=True)

    def start(self) -> None:
        if not self.config.harness_check:
            LOG.warning("NOMACOOK_HARNESS_CHECK is not set; camera and mic are reported not ready")
        self._thread.start()

    def stop(self) -> None:
        """不等待卡住的请求，它在守护线程里，会随进程结束。"""
        self._stop.set()
        self._thread.join(timeout=1)

    def beat(self, page: bool | None = None) -> bool:
        ready = harness_running(self.config.harness_check) if page is None else page
        body = {
            "status": "online",
            "boot_id": self.boot_id,
            "camera_ready": ready,
            "mic_ready": ready,
        }
        rssi = wifi_rssi()
        if rssi is not None:
            body["wifi_rssi"] = rssi
        # 每次重新读取，重新登记后不用重启就能用上新令牌。
        device_id, _ = self.config.read_identity()
        call(
            self.config.backend_url,
            "PUT",
            f"/api/hardware/v1/devices/{device_id}/health",
            body,
            authorization=f"Bearer {self.config.read_token()}",
            timeout=self.config.timeout_seconds,
        )
        return ready

    def _run(self) -> None:
        last = ""
        while True:
            started = time.monotonic()
            page = self.page_ready()
            try:
                ready = self.beat(page)
                if page is None:
                    state = f"online, harness {'running' if ready else 'not detected'}"
                else:
                    state = f"online, page {'ready' if ready else 'not ready'}"
            except BridgeError as exc:
                state = f"failed: {exc.code}"
            except Exception as exc:
                # 异常文字可能带请求路径，路径里有设备 ID，所以只记录类型。
                state = f"failed: {type(exc).__name__}"
            if state != last:
                LOG.log(logging.WARNING if "failed" in state else logging.INFO, "presence %s", state)
                last = state
            # 页面开了、关了或就绪变了：不等满一个周期，最多 1 秒后就报，手机上马上能点开始。
            while (left := self.interval - (time.monotonic() - started)) > 0 and self.page_ready() == page:
                if self._stop.wait(min(1.0, left)):
                    return
            if self._stop.is_set():
                return
