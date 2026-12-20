#!/usr/bin/env python3
"""把松果 CAM 绑定到自己的 NomaCook 账号。在电脑上运行，不要在板子上运行。

先在板子上运行 nomacook-cam-bridge claim 取得设备 ID 和绑定码。
账号、密码和绑定码只能按提示输入，不会保存。只用 Python 标准库，支持 Python 3.9 以上。
"""

from __future__ import annotations

import argparse
import getpass
import sys
import warnings
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from cam_bridge.config import DEVICE_ID, backend_origin, valid_token  # noqa: E402
from cam_bridge.errors import BridgeError  # noqa: E402
from cam_bridge.transport import call  # noqa: E402


def check_input(backend_url: str, device_id: str, claim_token: str) -> str:
    if not DEVICE_ID.fullmatch(device_id):
        raise BridgeError("INPUT_INVALID", "设备 ID 格式不对，应为 nmc- 加 12 位十六进制。")
    if not valid_token(claim_token):
        raise BridgeError("INPUT_INVALID", "绑定码不能为空，也不能有空格。")
    return backend_origin(backend_url)


def bind(
    backend_url: str, email: str, password: str, device_id: str, claim_token: str, name: str
) -> dict:
    origin = check_input(backend_url, device_id, claim_token)
    login = call(
        origin,
        "POST",
        "/api/app/v1/auth/login",
        {"email": email, "password": password},
        explain={
            "INVALID_CREDENTIALS": "邮箱或密码不对。",
            "USER_DISABLED": "这个账号已停用。",
        },
    )
    tokens = login.get("tokens")
    token = tokens.get("access_token") if isinstance(tokens, dict) else None
    if not valid_token(token):
        raise BridgeError("RESPONSE_INVALID", "Backend 的登录结果无法识别。")
    # 不调用登出：Backend 的登出会撤销该账号的所有端点，并结束正在进行的做菜。
    result = call(
        origin,
        "POST",
        "/api/app/v1/device-bindings",
        {"device_id": device_id, "claim_token": claim_token, "name": name},
        authorization=f"Bearer {token}",
        explain={
            "CLAIM_INVALID": "绑定码无效、已过期或已用过，请在板子上重新运行 claim。",
            "DEVICE_ALREADY_BOUND": "设备已经绑定到另一个账号。",
            "DEVICE_NOT_FOUND": "没有这台设备，请先在板子上运行 register。",
        },
    )
    if result.get("device_id") != device_id:
        raise BridgeError("RESPONSE_INVALID", "Backend 的绑定结果无法识别。")
    return result


def main() -> int:
    parser = argparse.ArgumentParser(
        description="把松果 CAM 绑定到自己的 NomaCook 账号", allow_abbrev=False
    )
    parser.add_argument("--backend", required=True, help="Backend 地址，例如 https://主机")
    parser.add_argument("--name", default="松果 CAM", help="设备在 App 里显示的名字")
    args = parser.parse_args()
    # 没有终端时 getpass 会改为明文读取，这里直接拒绝。
    warnings.simplefilter("error", getpass.GetPassWarning)
    try:
        if not sys.stdin.isatty():
            raise BridgeError("TERMINAL_REQUIRED", "请在终端里运行，按提示输入。")
        backend_origin(args.backend)
        device_id = input("设备 ID：").strip()
        claim_token = getpass.getpass("绑定码（不显示）：").strip()
        check_input(args.backend, device_id, claim_token)
        email = input("账号邮箱：").strip()
        password = getpass.getpass("账号密码（不显示）：")
        result = bind(args.backend, email, password, device_id, claim_token, args.name)
    except BridgeError as exc:
        print(f"绑定失败：{exc.message}（{exc.code}）", file=sys.stderr)
        if exc.code == "NO_RESPONSE":
            print("结果不确定。可以用同一个绑定码再运行一次，不会重复绑定。", file=sys.stderr)
        return 1
    except (getpass.GetPassWarning, EOFError, KeyboardInterrupt):
        print("\n已取消，没有绑定。", file=sys.stderr)
        return 1
    print("绑定成功。")
    if "cam_harness" not in (result.get("capabilities") or []):
        print("注意：Backend 没有返回 cam_harness 能力，App 会要求标定。")
    return 0


if __name__ == "__main__":
    sys.exit(main())
