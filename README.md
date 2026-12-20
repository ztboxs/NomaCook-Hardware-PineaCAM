# NomaCook PineaCAM Bridge

设备侧 CAM Bridge 为 CPM Harness 提供本地 HTTP 自定义工具，并使用私有设备令牌调用 NomaCook Backend 的 CAM 工具接口。Backend 仍是做菜会话、步骤、确认、计时、暂停、继续和结束的唯一状态权威。

## 当前状态

已实现主机可测试的第一阶段 Bridge。仓库没有 MAP API Key、设备令牌、Wi-Fi 信息、原始音视频或运行数据库。当前证据来自假 Backend 和主机测试，不代表真实 PineaCAM、MAP、Backend 部署或完整做菜验收已经完成。

## 范围

- `POST /tools/get_cooking_context`
- `POST /tools/submit_step_confirmation`
- `POST /tools/submit_step_correction`
- `POST /tools/report_observation`
- `POST /tools/set_wait_timer`
- `POST /tools/pause_cooking`
- `POST /tools/resume_cooking`
- `POST /tools/finish_cooking`
- `GET /health`

工具输入 JSON Schema 位于 `schemas/cpm-tools.json`。动作工具都需要 `session_id`、`request_id`、`input_turn_ref`、`session_generation`、`base_world_model_version`、`base_goal_graph_version` 和 `base_control_revision`。确认、纠正、等待计时和结束固定使用 `confirmation = explicit`。暂停和继续不要求显式确认。`report_observation` 只能写观察，不会推进步骤，也不上传原始图片、音频或完整对话。

## 主机测试

```bash
python3 -m venv .venv
. .venv/bin/activate
python -m pip install -e .
pytest -q
ruff check cam_bridge tests
python -m compileall -q cam_bridge
```

运行时只有 Python 标准库依赖。`ruff` 和 `pytest` 是开发机检查工具，板端可以使用系统 Python 或由板端镜像提供的测试工具。

## 配置和运行

设备令牌只放在私有运行目录，文件权限必须是 `0600`，目录建议是 `0700`。下面的路径示例适合开发板测试，令牌内容不应写入 shell 历史、Harness 配置或 Git。

```bash
sudo install -d -m 700 /run/nomacook-cam-bridge
sudo install -m 600 /path/to/provisioned/device_access_token \
  /run/nomacook-cam-bridge/device_access_token

export NOMACOOK_BACKEND_URL=https://backend.example.test
export NOMACOOK_DEVICE_TOKEN_FILE=/run/nomacook-cam-bridge/device_access_token
export NOMACOOK_BRIDGE_HOST=127.0.0.1
export NOMACOOK_BRIDGE_PORT=8765
export NOMACOOK_BACKEND_TIMEOUT=8
nomacook-cam-bridge --check-config
nomacook-cam-bridge
```

`NOMACOOK_BACKEND_URL` 只能使用 HTTPS。为主机假 Backend 测试，允许 `http://127.0.0.1` 或 `http://localhost`。Bridge 监听回环地址，CPM Harness 的自定义 HTTP 工具 URL 使用 `http://127.0.0.1:8765/tools/<tool_name>`。不在 Harness 可分享配置中放设备令牌。

## Backend 调用

Bridge 只调用以下路径，并为动作同时发送 `Authorization: Bearer <device_access_token>`、`Idempotency-Key: <request_id>` 和 JSON 请求体。

- `GET /api/hardware/v1/cooking-session-assignments/current`
- `GET /api/hardware/v1/cooking-sessions/{session_id}/control-snapshot`
- `POST /api/hardware/v1/cooking-sessions/{session_id}/cam-actions`

Bridge 不调用 `/api/ai/v1`、MAP 图像 API 或 NomaCook LiveKit，不启动 AI Worker，也不复制 Backend 状态机。GET 读取失败和 POST 动作失败会返回结构化 `error_code`、`message`、`speech` 和 `retryable`。动作不会自动重试，避免网络恢复后重复推进步骤。

## CPM Harness 配置

从 `schemas/cpm-tools.json` 逐项注册工具，URL 指向本机回环地址。提示词应要求模型先读取 `get_cooking_context`，只有用户明确确认后才调用确认、纠正、设置计时或结束工具，视觉判断只能调用 `report_observation` 或作为回答依据。Bridge 不负责摄像头、麦克风、扬声器的占用管理，实时媒体仍由 CPM Harness 独占。

## 板端步骤（待负责人批准的测试环境）

1. 在 Ubuntu 22.04 aarch64 的 PineaCAM 上准备 Python 3.10+ 和本仓库的无密钥代码包。
2. 由受控设备注册流程写入令牌到私有运行目录，确认权限和 Backend HTTPS 证书链。
3. 启动 Bridge，调用 `/health` 和 `--check-config`。
4. 只启动 CPM Harness 与 Bridge，不同时启动预装模型应用，不修改 `/maixapp/modelbest/` OTA 管理目录。
5. 在测试 Backend 验证无会话、读取上下文、视觉观察、明确确认、纠正、计时、暂停、继续、结束、重复 `request_id`、过期版本、断网和恢复读取。
6. 断网或超时期间确认 Bridge 只报错，不自动确认、开始采集、推进步骤或结束会话。网络恢复后先重新读取上下文。
7. 录制演示前移除令牌、密钥、Wi-Fi 信息、原始音视频和完整日志。真机、MAP、Backend 部署和物理做菜结果要单独记录证据。

本仓库没有声明已完成上述板端步骤。实际板端依赖、证书、CPM Harness 版本和设备绑定状态仍待现场验证。
