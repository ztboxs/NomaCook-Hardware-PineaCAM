# NomaCook PineaCAM Bridge

设备侧 CAM Bridge 为 CPM Harness 提供本地 HTTP 自定义工具，并使用私有设备令牌调用 NomaCook Backend 的 CAM 工具接口。Backend 仍是做菜会话、步骤、确认、计时、暂停、继续和结束的唯一状态权威。

## 当前状态

已实现主机可测试的第一阶段 Bridge，以及设备登记、绑定和 HTTP 在线上报。仓库没有 MAP API Key、设备令牌、Wi-Fi 信息、原始音视频或运行数据库。当前证据来自主机测试，不代表真实 PineaCAM、MAP、Backend 部署或完整做菜验收已经完成。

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
- 动作因版本过期被拒（`REVISION_CONFLICT`）时，Bridge 自己取最新状态：优先用拒绝响应里的快照，没有时读一次控制快照。如果只是控制版本变了（例如计时到点），步骤、焦点、步骤版本、会话代数和状态都没变，Bridge 用新版本、新的 `request_id` 和 `input_turn_ref` 重新提交一次，最多一次。否则不提交，返回失败和新的 `context_ref`、`context`，口播说明没有提交、现在是第几步。用旧引用再提交会被拒绝。
- 会话代数变了（Backend 在手机上开始或继续做菜时加 1）时不重新提交：不论返回 `GENERATION_STALE` 还是 `REVISION_CONFLICT`，都同样返回新的 `context_ref`、`context`，口播说明“做菜刚刚继续过”（或“刚刚开始”）和现在是第几步。
- 会话还没在手机上开始（`ready`）时，读取和动作的口播都会提示先在手机上点开始。

### taskPrompt

以下提示词可以直接放入 CPM Harness 的任务提示词配置。

```text
你是 NomaCook 厨房陪伴助手。先调用 get_cooking_context 读取当前做菜步骤，再用中文简短回答。

只有用户明确说出已经完成当前步骤、确认继续、纠正步骤、需要等待、暂停、继续或结束时，才调用对应工具。confirmation=explicit 由 Bridge 固定发送。只有用户明确说完成才允许调用 submit_step_confirmation，画面判断、你的猜测或用户只说“看起来可以”都不算明确确认。画面判断只能用于回答，或调用 report_observation。report_observation 不会推进步骤。

每次动作都使用最新的 context_ref，它来自最近一次 get_cooking_context 或最近一次动作的返回。不要自行生成编号、版本或会话 ID。返回 reread_required=true 或 CONTEXT_REQUIRED 时，先重新读取上下文。

确认、纠正、计时、暂停、继续和结束：调用前最多说“好的，稍等”，不要先说“已暂停”“已确认”这类结果。只有返回 accepted=true 且 replayed=false 后才能说成功。replayed=true 表示这个操作之前已经提交过，要重新读取后再说当前步骤。

失败时照返回的 speech 说，不要自己改成成功。失败结果带 context_ref 时，下一个动作直接用它。结果未知时，告诉用户不确定是否成功，然后重新读取一次。返回里有 previous_action 时，把它的情况告诉用户。不得把用户的同一句确认再次提交，必须等用户知道当前步骤后重新明确表示完成。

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
ruff check cam_bridge tests scripts
python -m compileall -q cam_bridge tests scripts
git diff --check
```

假 Backend 的返回结构来自 `tests/fixtures/backend_ea98a3d.json`，由 Backend `ea98a3d` 的真实 handler 抓取后脱敏。

运行时只有 Python 标准库依赖。若当前主机未安装开发工具，应明确记录未运行结果，不要把它们标记为通过。

## 登记、绑定和上线

按下面的顺序做，每台设备只需要绑定一次。第 2、3、5 步在板子上用 root 运行，第 4 步在电脑上运行。以下步骤和 systemd 单元都还没有在真机验证。

### 1. 安装和配置

```bash
python3 -m venv /opt/nomacook-cam-bridge
/opt/nomacook-cam-bridge/bin/pip install .
```

新建 `/etc/nomacook-cam-bridge.env`。里面只有地址和检测命令，不放密钥。

```bash
NOMACOOK_BACKEND_URL=https://backend.example.test
NOMACOOK_HARNESS_CHECK=
```

| 变量 | 默认值 | 说明 |
|---|---|---|
| `NOMACOOK_BACKEND_URL` | 无，必填 | 只能写协议、主机和端口。必须是 HTTPS，主机测试可以用 `http://127.0.0.1` 或 `http://localhost` |
| `NOMACOOK_HARNESS_CHECK` | 空 | 检测 Harness 是否在运行的命令，见第 5 步 |
| `NOMACOOK_DEVICE_TOKEN_FILE` | `/var/lib/nomacook-cam-bridge/device_access_token` | 令牌路径，登记文件 `device_identity.json` 放在同一目录 |
| `NOMACOOK_BRIDGE_HOST`、`NOMACOOK_BRIDGE_PORT` | `127.0.0.1`、`8765` | 只允许监听回环地址 |
| `NOMACOOK_TOOL_TIMEOUT` | `10` | 每个工具的总时限，最多 12 秒 |

手动运行命令前，先载入同一份配置：

```bash
set -a; . /etc/nomacook-cam-bridge.env; set +a
export PATH=/opt/nomacook-cam-bridge/bin:$PATH
```

### 2. 登记

```bash
nomacook-cam-bridge register
```

首次运行会生成设备 ID 和登记密钥，再向 Backend 取得设备令牌。文件权限是 `0600`，目录是 `0700`。

重复运行会沿用原来的 ID 和密钥，只更新令牌，不影响绑定。正在运行的 Bridge 会自动使用新令牌。Backend 收到登记请求后，旧令牌立刻失效。如果这一步报错，再运行一次即可。

不要删除 `device_identity.json`。删除后再登记会变成一台新设备，需要重新绑定。

### 3. 取绑定码

```bash
nomacook-cam-bridge claim
```

终端会显示设备 ID、绑定码和剩余有效时间。绑定码 5 分钟内有效，只能用一次，重新取码后旧码失效。命令只在终端显示绑定码，重定向到文件时会拒绝运行。通过 SSH 直接执行时要用 `ssh -t`。

### 4. 在电脑上绑定

在电脑上拉取本仓库，用 Python 3.9 以上运行，不需要安装依赖：

```bash
python3 scripts/bind_device.py --backend https://backend.example.test
```

按提示输入设备 ID、绑定码、账号邮箱和密码。密码不能写在命令行里，也不会保存。

脚本绑定后丢弃用户令牌，但不调用登出接口，因为 Backend 的登出会结束该账号正在进行的做菜。这次登录在 Backend 上会保留到自然过期。

### 5. 启动

先确定怎样检测 Harness。`NOMACOOK_HARNESS_CHECK` 是一条命令，退出码为 0 时，Bridge 上报相机和麦克风可用。命令不经过 shell，超过 3 秒算检测失败。没有配置、命令不存在或检测失败时，都上报不可用。

松果文档里的无界面程序名是 `o5-harness-rs`，真机上的进程名还没有确认。确认后可以这样写，`进程名` 换成真机上看到的名字：

```bash
NOMACOOK_HARNESS_CHECK="pgrep -x 进程名"
```

然后检查配置并启动：

```bash
nomacook-cam-bridge --check-config
nomacook-cam-bridge
```

开机自启可以用示例单元 [`deploy/nomacook-cam-bridge.service`](deploy/nomacook-cam-bridge.service)：

```bash
install -m 644 deploy/nomacook-cam-bridge.service /etc/systemd/system/
systemctl daemon-reload
systemctl enable --now nomacook-cam-bridge
```

### 6. 确认在线

- 日志出现 `presence online`。后面的 `harness running` 或 `harness not detected` 是 Harness 的检测结果。用 systemd 时运行 `journalctl -u nomacook-cam-bridge -f` 查看。
- App 的设备列表显示设备在线。

Bridge 启动后立即上报一次，之后每 15 秒一次。日志只在状态变化时记录，不含设备 ID 和令牌。断网时日志出现 `presence failed`，恢复后自动继续。停止或断网约 45 秒后，Backend 判定设备离线。

## Backend 调用

做菜工具只调用以下路径，并为动作同时发送 `Authorization: Bearer <device_access_token>`、`Idempotency-Key` 和 JSON 请求体。

- `GET /api/hardware/v1/cooking-session-assignments/current`
- `GET /api/hardware/v1/cooking-sessions/{session_id}/control-snapshot`
- `POST /api/hardware/v1/cooking-sessions/{session_id}/cam-actions`

登记、绑定码和在线上报调用以下路径。登记用登记密钥，其余用设备令牌。

- `POST /api/hardware/v1/device-activations`
- `POST /api/hardware/v1/devices/{device_id}/claim-sessions`
- `PUT /api/hardware/v1/devices/{device_id}/health`

每个工具的总时限是 10 秒，包含等待和读取响应，最多可配置到 12 秒，小于 Harness 的 15 秒。这个时限不覆盖 DNS 解析和响应头逐字节缓慢到达。动作发出后，只要没有收到可信结果，就返回 `ACTION_RESULT_UNKNOWN`，不会自动重试，也不会标记可重试。Bridge 不使用系统代理，也不跟随 HTTP 跳转，不会把设备令牌发送到另一个主机。

Bridge 不调用 `/api/ai/v1`、MAP 图像 API 或 NomaCook LiveKit，不启动 AI Worker，也不复制 Backend 状态机。`report_observation` 固定使用 `source_type=vision` 和 `availability=available`，每个会话和生成号使用独立的 `stream_id`，序号从 1 开始，在 Backend 接受后递增。结果未知时换新的 `stream_id`，不重试旧观察。

## 板端步骤（待负责人批准的测试环境）

1. 在 Ubuntu 22.04 aarch64 的 PineaCAM 上准备 Python 3.10+ 和本仓库的无密钥代码包。
2. 按上面的顺序登记、绑定和启动，确认目录、文件权限和 Backend HTTPS 证书链。
3. 调用 `/health`，确认设备在线，并确认 Harness 启动和退出时检测结果会变化。
4. 只启动 CPM Harness 与 Bridge，不同时启动预装模型应用，不修改 `/maixapp/modelbest/` OTA 管理目录。
5. 在测试 Backend 验证无会话、读取上下文、视觉观察、明确确认、纠正、计时、暂停、继续、结束、重复动作、过期版本、断网和恢复读取。
6. 断网或超时期间确认 Bridge 只报告未知或失败，不自动确认、开始采集、推进步骤或结束会话。恢复后先重新读取上下文。
7. 录制演示前移除令牌、密钥、Wi-Fi 信息、原始音视频和完整日志。真机、MAP、Backend 部署和物理做菜结果要单独记录证据。

本仓库没有声明已完成上述板端步骤。实际板端依赖、证书、CPM Harness 版本和设备绑定状态仍待现场验证。
