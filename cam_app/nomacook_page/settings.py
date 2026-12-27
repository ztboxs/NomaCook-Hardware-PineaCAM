"""NomaCook 自己的设置 /root/nomacook_cam_settings.json（权限 600）：音量、麦克风，和摄像头上次实际用的参数。

只属于 NomaCook：不放在 OTA 管理的 /maixapp/modelbest/ 下，不读也不写首页 O5 的 /root/o5_config.json。
调完马上写盘；启动 Harness 之前再写进 NomaCook 专用配置的 audio 一节（只动 FIELDS 里的字段），所以重新
生成那份配置也不会丢。文件没有、坏了或值不对就用默认值，不影响打开。
"""

from __future__ import annotations

import json
import os
from typing import Any

# 麦克风那一项在预装 1.1.13 上有没有实际作用还没证实。上板确认没有用，就把它改成 False：
# 设置页不显示，也不再写 audio.inputVolume。
MIC = True
# 设置项 → 配置里 audio 的字段。
FIELDS = {"volume": "outputVolume"} | ({"mic": "inputVolume"} if MIC else {})
# 没调过时的值。官方示例的 outputVolume 只有 14（约 4% 的幅度），所以声音小；85 是示例的 inputVolume。
DEFAULTS = {"volume": 70, "mic": 85}
STEP = 10
# 最低 10，不给 0：拍学机源码（预装 Harness 的旧版）把 0 当成没填，会变回它自己的默认值，反而很大声。
LOWEST, HIGHEST = 10, 100


def read_json(path: str) -> dict[str, Any]:
    """读一个 JSON 对象；没有、坏了或者是链接，返回空的。NomaCook 专用配置只从这里读。"""
    try:
        fd = os.open(path, os.O_RDONLY | getattr(os, "O_NOFOLLOW", 0))  # 不跟随链接：不会读到首页 O5 的配置
        with os.fdopen(fd, encoding="utf-8") as file:
            value = json.load(file)
    except (OSError, ValueError):
        return {}
    return value if isinstance(value, dict) else {}


def _write(path: str, value: dict[str, Any]) -> None:
    """落盘后再改名：刚调完就断电，也不会剩半个文件。"""
    temporary = path + ".new"
    flags = os.O_WRONLY | os.O_CREAT | os.O_TRUNC | getattr(os, "O_NOFOLLOW", 0)
    with os.fdopen(os.open(temporary, flags, 0o600), "w", encoding="utf-8") as file:
        json.dump(value, file, ensure_ascii=False, indent=2)
        file.write("\n")
        file.flush()
        os.fsync(file.fileno())
    os.replace(temporary, path)


def step(value: int, up: bool) -> int:
    """加减一档，落在整十上。"""
    moved = value // STEP * STEP + STEP if up else -(-value // STEP) * STEP - STEP
    return min(HIGHEST, max(LOWEST, moved))


class Settings:
    def __init__(self, path: str, config: str) -> None:
        self.path = path
        self.config = config
        saved = read_json(path)
        self.levels = {}
        for name in FIELDS:
            value = saved.get(name)
            self.levels[name] = value if type(value) is int and LOWEST <= value <= HIGHEST else DEFAULTS[name]
        args = saved.get("camera")
        good = isinstance(args, list) and args and all(isinstance(arg, str) for arg in args)
        self.camera: list[str] | None = args if good else None

    def save(self) -> None:
        _write(self.path, self.levels | ({"camera": self.camera} if self.camera else {}))

    def apply(self) -> None:
        """写进 NomaCook 专用配置，启动 Harness 之前调用。配置读不了就不动它。"""
        value = read_json(self.config)
        if not value:
            raise ValueError("config")
        audio = value.get("audio")
        audio = audio if isinstance(audio, dict) else {}
        wanted = audio | {field: self.levels[name] for name, field in FIELDS.items()}
        if wanted != audio:
            _write(self.config, {**value, "audio": wanted})
