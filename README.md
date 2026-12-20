# NomaCook PineaCAM Bridge

设备侧 CAM Bridge 为 CPM Harness 提供本地 HTTP 自定义工具，并使用私有设备令牌调用 NomaCook Backend 的 CAM 工具接口。Backend 仍是做菜会话、步骤、确认、计时、暂停、继续和结束的唯一状态权威。

## 当前状态

已实现主机可测试的第一阶段 Bridge。仓库没有 MAP API Key、设备令牌、Wi-Fi 信息、原始音视频或运行数据库。当前证据来自假 Backend 和主机测试，不代表真实 PineaCAM、MAP、Backend 部署或完整做菜验收已经完成。

## CPM Harness 工具清单

`schemas/cpm-tools.json` 是可以直接合并到 `/root/o5_config.json` 的配置片段，结构为 `tools.custom.http`。每项已经包含 `name`、`description`、`url`、`parameters`、`foreground: true`、`background: false`、`timeoutSeconds` 和 `maxResultChars`。工具 URL 默认指向 `127.0.0.1:8765`。

Bridge 提供以下工具。

- `get_cooking_context`
- `submit_step_confirmation`
- `submit_step_correction`
- `report_observation`
- `set_wait_timer`
- `pause_cooking`
- `resume_cooking`
- `finish_cooking`

模型只接收 `context_ref` 和业务参数。编号、版本、焦点、步骤版本和观察元数据都由 Bridge 生成或保存。

`context_ref` 的规则如下。

- `get_cooking_context` 返回步骤说明、可纠正的目标、计时和一个 `context_ref`。
- 动作成功后返回新的 `context_ref` 和新步骤，下一个动作用新的。观察不改变步骤，原引用继续有效。
- 用过的引用只能原样重放同一个动作，其他动作会被 Bridge 拒绝。重放返回 `replayed=true`，不代表当前状态。
- 返回 `reread_required=true`、`CONTEXT_REQUIRED`，或者 Bridge 重启、换了做菜会话时，都要重新读取。
- 动作结果未知后，下一次 `get_cooking_context` 会附上 `previous_action`，写明动作、提交时的步骤和状态是否已变化。

### taskPrompt

以下提示词可以直接放入 CPM Harness 的任务提示词配置。

```text
你是 NomaCook 厨房陪伴助手。先调用 get_cooking_context 读取当前做菜步骤，再用中文简短回答。

只有用户明确说出已经完成当前步骤、确认继续、纠正步骤、需要等待、暂停、继续或结束时，才调用对应工具。confirmation=explicit 由 Bridge 固定发送。只有用户明确说完成才允许调用 submit_step_confirmation，画面判断、你的猜测或用户只说“看起来可以”都不算明确确认。画面判断只能用于回答，或调用 report_observation。report_observation 不会推进步骤。

每次动作都使用最新的 context_ref，它来自最近一次 get_cooking_context 或最近一次成功的动作。不要自行生成编号、版本或会话 ID。返回 reread_required=true 或 CONTEXT_REQUIRED 时，先重新读取上下文。

accepted=true 且 replayed=false 时才播报操作成功。replayed=true 表示这个操作之前已经提交过，要重新读取后再说当前步骤。

收到冲突、离线或服务不可用时，明确告诉用户操作没有成功，并重新读取当前步骤。结果未知时，告诉用户不确定是否成功，然后重新读取一次。返回里有 previous_action 时，把它的情况告诉用户。不得把用户的同一句确认再次提交，必须等用户知道当前步骤后重新明确表示完成。

只有看清楚画面时才调用 report_observation，看不清就直接告诉用户，不要调用。纠正步骤时，target_goal_id 只能取 correctable_goals 里的值。
```

## 主机测试

开发依赖已经固定版本。

```bash
python3 -m venv .venv
. .venv/bin/activate
python -m pip install -e '.[dev]'
pytest -q
python -m unittest discover -s tests -v
ruff check cam_bridge tests
python -m compileall -q cam_bridge tests
git diff --check
```

假 Backend 的返回结构来自 `tests/fixtures/backend_ea98a3d.json`，由 Backend `ea98a3d` 的真实 handler 抓取后脱敏。

运行时只有 Python 标准库依赖。若当前主机未安装开发工具，应明确记录未运行结果，不要把它们标记为通过。

## 配置和运行

设备令牌只放在持久的私有运行目录，文件权限必须是 `0600`，目录建议是 `0700`。默认令牌路径是 `/var/lib/nomacook-cam-bridge/device_access_token`。令牌内容不应写入 shell 历史、Harness 配置或 Git。

```bash
sudo install -d -m 700 /var/lib/nomacook-cam-bridge
sudo install -m 600 /path/to/provisioned/device_access_token \
  /var/lib/nomacook-cam-bridge/device_access_token

export NOMACOOK_BACKEND_URL=https://backend.example.test
export NOMACOOK_DEVICE_TOKEN_FILE=/var/lib/nomacook-cam-bridge/device_access_token
export NOMACOOK_BRIDGE_HOST=127.0.0.1
export NOMACOOK_BRIDGE_PORT=8765
export NOMACOOK_TOOL_TIMEOUT=10
nomacook-cam-bridge --check-config
nomacook-cam-bridge
```

`NOMACOOK_BACKEND_URL` 只能写协议、主机和端口，不能带路径。使用 HTTPS 时允许受控 Backend 主机。主机测试可以使用精确的 `http://127.0.0.1` 或 `http://localhost`。`http://localhost.evil.example` 和 `http://127.0.0.1.evil.example` 会被拒绝。Bridge 只监听回环地址，连接 Backend 时不使用系统代理。

## Backend 调用

Bridge 只调用以下路径，并为动作同时发送 `Authorization: Bearer <device_access_token>`、`Idempotency-Key` 和 JSON 请求体。

- `GET /api/hardware/v1/cooking-session-assignments/current`
- `GET /api/hardware/v1/cooking-sessions/{session_id}/control-snapshot`
- `POST /api/hardware/v1/cooking-sessions/{session_id}/cam-actions`

每个工具的总时限是 10 秒，包含等待和读取响应，最多可配置到 12 秒，小于 Harness 的 15 秒。这个时限不覆盖 DNS 解析和响应头逐字节缓慢到达。动作发出后，只要没有收到可信结果，就返回 `ACTION_RESULT_UNKNOWN`，不会自动重试，也不会标记可重试。Bridge 不跟随 HTTP 跳转，不会把设备令牌发送到另一个主机。

Bridge 不调用 `/api/ai/v1`、MAP 图像 API 或 NomaCook LiveKit，不启动 AI Worker，也不复制 Backend 状态机。`report_observation` 固定使用 `source_type=vision` 和 `availability=available`，每个会话和生成号使用独立的 `stream_id`，序号从 1 开始，在 Backend 接受后递增。结果未知时换新的 `stream_id`，不重试旧观察。

## 板端步骤（待负责人批准的测试环境）

1. 在 Ubuntu 22.04 aarch64 的 PineaCAM 上准备 Python 3.10+ 和本仓库的无密钥代码包。
2. 由受控设备注册流程写入令牌到 `/var/lib/nomacook-cam-bridge`，确认目录、文件权限和 Backend HTTPS 证书链。
3. 启动 Bridge，调用 `/health` 和 `--check-config`。
4. 只启动 CPM Harness 与 Bridge，不同时启动预装模型应用，不修改 `/maixapp/modelbest/` OTA 管理目录。
5. 在测试 Backend 验证无会话、读取上下文、视觉观察、明确确认、纠正、计时、暂停、继续、结束、重复动作、过期版本、断网和恢复读取。
6. 断网或超时期间确认 Bridge 只报告未知或失败，不自动确认、开始采集、推进步骤或结束会话。恢复后先重新读取上下文。
7. 录制演示前移除令牌、密钥、Wi-Fi 信息、原始音视频和完整日志。真机、MAP、Backend 部署和物理做菜结果要单独记录证据。

本仓库没有声明已完成上述板端步骤。实际板端依赖、证书、CPM Harness 版本和设备绑定状态仍待现场验证。
