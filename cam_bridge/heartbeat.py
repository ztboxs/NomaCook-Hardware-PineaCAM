from __future__ import annotations

import logging
import subprocess
import threading
import time
import uuid
from pathlib import Path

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
    """在独立线程里上报在线，和工具调用不共用连接或锁。"""

    def __init__(self, config: Config, interval: float = INTERVAL) -> None:
        self.config = config
        self.interval = interval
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

    def beat(self) -> bool:
        ready = harness_running(self.config.harness_check)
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
            try:
                state = f"online, harness {'running' if self.beat() else 'not detected'}"
            except BridgeError as exc:
                state = f"failed: {exc.code}"
            except Exception as exc:
                # 异常文字可能带请求路径，路径里有设备 ID，所以只记录类型。
                state = f"failed: {type(exc).__name__}"
            if state != last:
                LOG.log(logging.WARNING if "failed" in state else logging.INFO, "presence %s", state)
                last = state
            if self._stop.wait(max(0.0, self.interval - (time.monotonic() - started))):
                return
