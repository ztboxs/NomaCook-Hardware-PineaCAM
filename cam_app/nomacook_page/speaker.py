"""设置页的试听：放一声短提示音，音量算法和 Harness 一样。只用标准库。

喇叭是独占的（plughw:0,1，没有混音）：语音在运行时不能放；aplay 放完自己退出就释放，启动 Harness 之前
还在放就先停掉。设备、格式和音量曲线对照拍学机源码（预装 Harness 的旧版）：aplay 24 kHz 单声道 16 位，
音量是软件增益 (v/100)^1.6，不改声卡的音量控件。
"""

from __future__ import annotations

import array
import math
import subprocess
import sys

RATE = 24000
COMMAND = ["aplay", "-q", "-D", "plughw:0,1", "-t", "raw", "-r", str(RATE), "-f", "S16_LE", "-c", "1"]
NOTES = ((660.0, 0.16), (880.0, 0.3))  # 频率、秒
PEAK = 0.5  # 满音量时的幅度，和说话的响度差不多（估计，要上板听）
FADE = 0.02


def gain(volume: int) -> float:
    return (max(0, min(100, volume)) / 100) ** 1.6


def tone(volume: int) -> bytes:
    level = 32767 * PEAK * gain(volume)
    samples = array.array("h")
    for freq, seconds in NOTES:
        count = int(seconds * RATE)
        for i in range(count):
            edge = min(1.0, i / (FADE * RATE), (count - i) / (FADE * RATE))  # 两头渐变，没有爆音
            samples.append(round(level * edge * math.sin(2 * math.pi * freq * i / RATE)))
    if sys.byteorder == "big":
        samples.byteswap()
    return samples.tobytes()


class Speaker:
    def __init__(self, popen=subprocess.Popen) -> None:  # noqa: ANN001
        self.popen = popen
        self.process: subprocess.Popen | None = None

    def play(self, volume: int) -> bool:
        """不等放完。连着点时只放最新的一声。返回放没放出去。"""
        self.stop()
        try:
            self.process = self.popen(
                COMMAND, stdin=subprocess.PIPE, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL
            )
            self.process.stdin.write(tone(volume))  # 不到 64 KiB，一次进管道，不会卡住
            self.process.stdin.close()
            return True
        except OSError:
            self.stop()
            return False

    def failed(self) -> bool:
        """这一声是不是没放成（喇叭被占着）。只报一次。"""
        if self.process is None or self.process.poll() is None:
            return False
        code, self.process = self.process.returncode, None
        return code != 0

    def stop(self) -> None:
        """停掉并等它退出：返回时喇叭已经放开。"""
        process, self.process = self.process, None
        if process is None:
            return
        try:
            process.stdin.close()
        except OSError:
            pass
        if process.poll() is None:
            process.kill()
        process.wait()
