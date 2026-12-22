#!/usr/bin/env python3
"""生成 NomaCook 专用的 Harness 配置 /root/nomacook_o5_config.json。在板上用 root 运行。

以预装程序目录里的 config.example.json 为底，写入 README 的 taskPrompt 和
schemas/cpm-tools.json 的 11 个工具，打开 autoStartSession，摄像头 feeder 换成 NomaCook 的转发 feeder
（device.cameraFeederPath，取景画面用；它再启动官方 feeder_camera.py）。只读官方示例，
不读也不改首页 O5 Harness 用的 /root/o5_config.json。文件权限 600，不打印配置内容。
只用 Python 标准库。

    python3 scripts/make_harness_config.py
"""

from __future__ import annotations

import argparse
import json
import os
import re
import sys
from pathlib import Path

SRC = Path(__file__).resolve().parent.parent
EXAMPLE = "/maixapp/modelbest/current/apps/map_omni_cam2/config.example.json"
OUT = "/root/nomacook_o5_config.json"
# install_cam_app.py 装好的转发 feeder。
FEEDER = "/maixapp/apps/nomacook/nomacook_page/feeder.py"
# 首页 O5 Harness 的配置，任何情况下都不读也不写。
HOME_CONFIG = "o5_config.json"
# OTA 管理的目录，生成的配置不能放在里面（会被升级覆盖或干扰升级）。
OTA_DIR = Path("/maixapp/modelbest")
# 预装 Harness 1.1.13 板上实测（2026-12-22）：timeoutSeconds 从 121 起整个工具被跳过，只在日志里记一行。
MAX_TIMEOUT = 120


def task_prompt(readme: str) -> str:
    found = re.search(r"### taskPrompt.*?```text\n(.*?)\n```", readme, re.S)
    if found is None:
        raise SystemExit("README 里没有找到 taskPrompt 代码块。")
    return found.group(1)


def check_timeouts(tools: list[dict]) -> None:
    for tool in tools:
        value = tool.get("timeoutSeconds")
        if type(value) is not int or not 1 <= value <= MAX_TIMEOUT:
            raise SystemExit(
                f"工具 {tool.get('name')} 的 timeoutSeconds 是 {value!r}，必须是 1–{MAX_TIMEOUT} 的整数。"
                "预装 Harness 1.1.13 实测，超出时整个工具会被跳过，模型看不到它。没有生成配置。"
            )


def build(example: dict, prompt: str, tools: list[dict]) -> dict:
    config = json.loads(json.dumps(example))
    front = config.setdefault("foreground", {})
    front["taskPrompt"] = prompt
    front["mode"] = "omni"
    front["autoStartSession"] = True
    names = {tool["name"] for tool in tools}
    custom = config.setdefault("tools", {}).setdefault("custom", {})
    custom["http"] = [t for t in custom.get("http") or [] if t.get("name") not in names] + tools
    config.setdefault("device", {})["cameraFeederPath"] = FEEDER
    return config


def write_private(path: Path, config: dict) -> None:
    temporary = path.with_name(path.name + ".new")
    flags = os.O_WRONLY | os.O_CREAT | os.O_TRUNC | getattr(os, "O_NOFOLLOW", 0)
    with os.fdopen(os.open(temporary, flags, 0o600), "w", encoding="utf-8") as file:
        json.dump(config, file, ensure_ascii=False, indent=2)
        file.write("\n")
    os.chmod(temporary, 0o600)
    os.replace(temporary, path)


def generate(src: Path, example: Path, out: Path) -> dict:
    # 名字和链接解析后的真实路径都要查：链接到 o5_config.json 的文件同样不碰。
    if HOME_CONFIG in (out.name, out.resolve().name):
        raise SystemExit("不能写首页 O5 Harness 的配置 o5_config.json。")
    if HOME_CONFIG in (example.name, example.resolve().name):
        raise SystemExit("底稿只能用官方 config.example.json，不能读首页 O5 Harness 的配置。")
    for path in (Path(os.path.abspath(out)), out.resolve()):
        if path == OTA_DIR or OTA_DIR in path.parents:
            raise SystemExit("不能写到 OTA 管理的 /maixapp/modelbest/ 下，请用默认的 /root/nomacook_o5_config.json。")
    with example.open(encoding="utf-8") as file:
        base = json.load(file)
    prompt = task_prompt((src / "README.md").read_text(encoding="utf-8"))
    with (src / "schemas" / "cpm-tools.json").open(encoding="utf-8") as file:
        tools = json.load(file)["tools"]["custom"]["http"]
    check_timeouts(tools)
    config = build(base, prompt, tools)
    write_private(out, config)
    return config


def main() -> None:
    parser = argparse.ArgumentParser(description="生成 NomaCook 专用的 Harness 配置")
    parser.add_argument("--src", default=str(SRC), help="本仓库目录（读 README 和工具清单）")
    parser.add_argument("--example", default=EXAMPLE, help="预装程序目录里的 config.example.json")
    parser.add_argument("--out", default=OUT)
    args = parser.parse_args()
    try:
        config = generate(Path(args.src), Path(args.example), Path(args.out))
    except OSError as exc:
        sys.exit(f"错误：{exc.strerror or type(exc).__name__}：{exc.filename or ''}")
    tools = config["tools"]["custom"]["http"]
    print(f"已生成 {args.out}（权限 600）：工具 {len(tools)} 个，提示词 {len(config['foreground']['taskPrompt'])} 字。")
    print(f"摄像头 feeder：{FEEDER}（转发给 Harness，同时给屏幕取景画面）。")
    print("首页 O5 Harness 的 /root/o5_config.json 没有改动。")


if __name__ == "__main__":
    main()
