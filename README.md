# NomaCook PineaCAM Bridge

设备侧 CAM Bridge 为 CPM Harness 提供本地 HTTP 自定义工具，并使用私有设备令牌调用 NomaCook Backend 的 CAM 工具接口。Backend 仍是做菜会话、步骤、确认、计时、暂停、继续和结束的唯一状态权威。

## 当前状态

已实现主机可测试的第一阶段 Bridge，设备登记、绑定和 HTTP 在线上报，以及 CAM 专属页面（`cam_app/`，见下文）。仓库没有 MAP API Key、设备令牌、Wi-Fi 信息、原始音视频或运行数据库。当前证据来自主机测试，不代表真实 PineaCAM、MAP、Backend 部署或完整做菜验收已经完成。

## CPM Harness 工具清单

`schemas/cpm-tools.json` 是可以直接合并到 `/root/o5_config.json` 的配置片段，结构为 `tools.custom.http`。每项已经包含 `name`、`description`、`url`、`parameters`、`foreground: true`、`background: false`、`timeoutSeconds` 和 `maxResultChars`。预装 Harness 1.1.13 板上实测，`timeoutSeconds` 最大 120：从 121 起整个工具被跳过，模型看不到它，日志里只有一行「跳过 tools.custom」。工具 URL 默认指向 `127.0.0.1:8765`。

Bridge 提供以下工具。

- `get_cooking_context`
- `submit_step_confirmation`
- `submit_step_correction`
- `report_observation`
- `set_wait_timer`
- `adjust_wait_timer`
- `cancel_wait_timer`
- `wait_for_timer`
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

### 计时到点由 CAM 开口提醒

预装 Harness 没有「主动说话」的接口，所以用一个会长时间挂着的工具：模型设完计时后调用 `wait_for_timer`，Bridge 到点才返回，模型拿到结果后开口。它只读，不向 Backend 提交任何动作，也不推进步骤。

| `status` | 什么时候 | 模型该做什么 |
|---|---|---|
| `elapsed` | 到点并核对过，不等 Backend 每 5 秒一次的扫描 | 马上原样说 `speech`，不得补充步骤已完成、已关火之类的话。只有两句固定的话：联网时「时间到了，请看一下锅里。」，断网时「时间到了，请去看一下。」 |
| `cancelled` | 没有计时、计时被取消、换步、会话结束或换了会话 | 不说话 |
| `already_handled` | 有更新的等待请求接手了，或这个计时已经提醒过 | 不说话，不再调用 |
| `waiting` | 等了 110 秒还没到点（工具的 `timeoutSeconds` 是 120，预装 Harness 的上限）。从调用算起 115 秒内能到点的一次等到底，不返回这个 | 只说 `speech`（剩余时间），然后马上再调用一次 |

- 等待按 Bridge 最后一次成功拿到的状态计时：后台拉取、`get_cooking_context` 和动作成功的返回都算，读取失败不影响它，所以设完计时马上断网也能按时提醒。
- 到点时再读一次 Backend，核对会话、步骤和计时（含版本），总共最多等 1 秒：已取消、换步、结束或换了会话就不说话，已延长就继续等，读不到才按断网提醒。
- 主动说的话里不出现「好了」「完成」「确认」：从喇叭回到麦克风，可能被当成用户确认（推测，未证实）。
- **语音确认先反问**：2026-12-22 板上见过模型在没人说话时自己调用 `submit_step_confirmation`。当前步骤的计时还在走，或到点提醒返回后 15 秒内，第一次语音确认不提交，返回 `CONFIRMATION_REQUIRED` 和反问（「计时还没到，这一步确定已经做完了吗？」或「请问这一步做完了吗？」），`context_ref` 仍可用。反问后满 4 秒、60 秒之内再来的照常提交；4 秒之内再来的仍然拦下，每拦一次都重新计时；过了 60 秒重新反问。到点提醒返回后，之前的反问作废，要重新反问。换步、换会话、改时或新计时也都重新算。
- 反问的那次没有发给 Backend，不占用引用，不算提交过；已经发出过的同一请求重试时不反问，照旧重放。屏幕按钮不反问，纠正、暂停、结束也不反问。
- `get_cooking_context` 在当前步骤的计时进行中带 `timer_remaining_seconds`（剩余秒数，不满一秒算一秒）。
- 不念菜谱的 `completion_prompt`：里面有「热源关闭已由你明确确认」这样的检查条件，用户还没确认。
- 延长或重设后按最新的计时继续等；到点后又延长的，到新的时间再提醒一次。暂停时 Backend 的计时照走，到点照样提醒。到点判断和 `/status` 的 `timer` 是同一个函数。
- 模型可能忘了调用：`set_wait_timer` 成功的返回，以及 `get_cooking_context` 发现有计时没人等、也没提醒过时，都带 `next_step`，要求现在就调用 `wait_for_timer`。语音重启后靠它接上，重启期间刚好到点的也会补提醒。
- Harness 断开后，等待的线程在 1 秒内退出。日志只记开始等、到点返回和取消。
- 模型会重叠调用，只留最新的那个请求：旧的在下一次检查时（最多半秒；正在到点核对时最多 1 秒）静默返回，不会两个都报到点。
- 2026-12-22 板上用预装 1.1.13、假服务和合成语音试过：时限改成 120 后，设完计时 3 次都自动去等，到点 3 次都完整说出提醒，等待中能正常问答，单次挂 115 秒没有断开。返回 `waiting` 时会续上，但试了三种写法，模型每次都会插一句，做不到不说话。
- 所以 `waiting` 改成报剩余时间：90 秒及以上说「还剩大约三分钟。」，按最近的整分钟；不到 90 秒说「还剩大约八十秒。」，按最近的 10 秒。返回前再读一次 Backend，按最新的计时算；断网时按最后一次成功拿到的到点时间算；从没读到过计时时不带 `speech`，不编数字。
- 核对 Backend 的线程同时最多一个：上一次卡住还没结束时，后来的最多等 1 秒，仍没结束就按断网处理，不再开新线程。

### 语音修改和取消计时

契约见中枢 CONTRACT-PINEACAM-TOOL-001「增量 2026-12-22」。**先部署带这两个动作的 Backend，再装这一版 Bridge**，旧 Backend 会用 `CONTRACT_INVALID` 拒绝。

- `adjust_wait_timer`：`adjustment` 为 `replace`（从现在起重新计）、`extend`（加）、`reduce`（减，减过头就立即到点）。`cancel_wait_timer`：取消。计时编号和版本由 Bridge 从 `context_ref` 对应的快照取，模型不能填。到点后还没换步时也能改。
- 计时进行中模型又调用 `set_wait_timer` 时，Bridge 按 `replace` 提交。
- 口播：「计时已经改了，还剩大约五分钟。」「计时取消了。」「现在没有计时。」减到立即到点时只说「计时已经改了。」，时间到由 `wait_for_timer` 说。
- 已经到点后再减：不提交，返回 `TIMER_ELAPSED`，说「时间已经到了。」。Backend 会接受这种请求并把计时版本加 1，等于再提醒一次。到点后加时间、改时间照常。
- 改时后，正在挂着的 `wait_for_timer` 按新时间接着等，只在新时间提醒一次；取消后静默返回。没有人在等时，改时成功的返回带 `next_step`。
- 版本冲突时，除了原有条件，计时编号和版本也都没变才重新提交一次；否则不提交，返回新的 `context_ref` 和最新剩余时间，由用户再说一次。结果未知后用同一个引用重试是重放，不会重复加时。

### taskPrompt

以下提示词可以直接放入 CPM Harness 的任务提示词配置。

```text
你是 NomaCook 厨房陪伴助手。先调用 get_cooking_context 读取当前做菜步骤，再用中文简短回答。

只有用户明确说出已经完成当前步骤、确认继续、纠正步骤、需要等待、修改或取消计时、暂停、继续或结束时，才调用对应工具。confirmation=explicit 由 Bridge 固定发送。只有用户明确说完成才允许调用 submit_step_confirmation，画面判断、你的猜测或用户只说“看起来可以”都不算明确确认。画面判断只能用于回答，或调用 report_observation。report_observation 不会推进步骤。

每次动作都使用最新的 context_ref，它来自最近一次 get_cooking_context 或最近一次动作的返回。不要自行生成编号、版本或会话 ID。返回 reread_required=true 或 CONTEXT_REQUIRED 时，先重新读取上下文。

确认、纠正、计时、暂停、继续和结束：调用前最多说“好的，稍等”，不要先说“已暂停”“已确认”这类结果。只有返回 accepted=true 且 replayed=false 后才能说成功。replayed=true 表示这个操作之前已经提交过，要重新读取后再说当前步骤。

失败时照返回的 speech 说，不要自己改成成功。失败结果带 context_ref 时，下一个动作直接用它。结果未知时，告诉用户不确定是否成功，然后重新读取一次。返回里有 previous_action 时，把它的情况告诉用户。不得把用户的同一句确认再次提交，必须等用户知道当前步骤后重新明确表示完成。

计时：set_wait_timer 成功后，或返回里有 next_step 时，马上调用 wait_for_timer。它到点才返回，等待时照常和用户对话。返回 status=elapsed 时马上把 speech 原样说给用户，不得补充步骤已完成、已关火之类的话，也不要提交确认。返回 waiting 时只说 speech，然后马上再调用一次。返回 cancelled 或 already_handled 时什么都不要说。

用户要改计时，用 adjust_wait_timer：改成多久用 replace，再加用 extend，减用 reduce。不要计时了，用 cancel_wait_timer。计时进行中和到点提醒后都能改，不得告诉用户要等它结束或暂停后才能改。

只有 wait_for_timer 返回 elapsed 才能说时间到，在那之前不得自己估算或宣布到点。用户问还剩多久，就调用 get_cooking_context，按 timer_remaining_seconds 回答。

提醒或反问之后，必须等用户开口。你自己说过的话不算用户确认。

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
ruff check cam_bridge cam_app tests scripts
python -m compileall -q cam_bridge cam_app tests scripts
git diff --check
```

页面渲染测试需要思源黑体。电脑上没有时用 `NOMACOOK_FONT=/path/SourceHanSansCN-Regular.otf` 指定，没有指定会跳过这一项。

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

- 日志出现 `presence online`。后面的 `page ready`、`page not ready` 是 NomaCook 页面开着时它自己报的；页面没开时是 `harness running` 或 `harness not detected`，即 Harness 的检测结果。用 systemd 时运行 `journalctl -u nomacook-cam-bridge -f` 查看。
- App 的设备列表显示设备在线。

Bridge 启动后立即上报一次，之后每 15 秒一次，页面的就绪状态变化后约 1 秒内补报一次。日志只在状态变化时记录，不含设备 ID 和令牌。断网时日志出现 `presence failed`，恢复后自动继续。停止或断网约 45 秒后，Backend 判定设备离线。

`camera_ready`、`mic_ready` 的意思：手机上要两个都为 true 才能点「开始」，而语音（Harness）要点了开始才启动，所以 NomaCook 页面开着时按页面说的报——最近 3 秒内摄像头真的出过画面、没有提示屏、语音没有出错，就是现在点开始能用。就绪由页面主循环每帧续期，主循环卡住 3 秒就不再报。页面 5 秒没来读 `/status` 就当它没开，照旧用 `harness_check` 看 Harness 在不在运行。字段和取值没变。

## Backend 调用

做菜工具只调用以下路径，并为动作同时发送 `Authorization: Bearer <device_access_token>`、`Idempotency-Key` 和 JSON 请求体。

- `GET /api/hardware/v1/cooking-session-assignments/current`
- `GET /api/hardware/v1/cooking-sessions/{session_id}/control-snapshot`
- `POST /api/hardware/v1/cooking-sessions/{session_id}/cam-actions`

登记、绑定码和在线上报调用以下路径。登记用登记密钥，其余用设备令牌。

- `POST /api/hardware/v1/device-activations`
- `POST /api/hardware/v1/devices/{device_id}/claim-sessions`
- `PUT /api/hardware/v1/devices/{device_id}/health`

除 `wait_for_timer` 外，每个工具的总时限是 10 秒，包含等待和读取响应，最多可配置到 12 秒，小于 Harness 的 15 秒。这个时限不覆盖 DNS 解析和响应头逐字节缓慢到达。动作发出后，只要没有收到可信结果，就返回 `ACTION_RESULT_UNKNOWN`，不会自动重试，也不会标记可重试。Bridge 不使用系统代理，也不跟随 HTTP 跳转，不会把设备令牌发送到另一个主机。

Bridge 不调用 `/api/ai/v1`、MAP 图像 API 或 NomaCook LiveKit，不启动 AI Worker，也不复制 Backend 状态机。`report_observation` 固定使用 `source_type=vision` 和 `availability=available`，每个会话和生成号使用独立的 `stream_id`，序号从 1 开始，在 Backend 接受后递增。结果未知时换新的 `stream_id`，不重试旧观察。

## 屏幕状态接口

Bridge 在同一个本机服务上为 CAM 页面提供两个接口，只监听 127.0.0.1。

### `GET /status`

Bridge 后台定时向 Backend 拉取上下文，用的是 `get_cooking_context` 已在用的 `cooking-session-assignments/current` 和 `control-snapshot`，不新增 Backend 接口。有进行中的会话时每 2 秒一次，没有时每 15 秒一次，NomaCook 页面开着时也是 2 秒（手机上点开始后很快就能发现）；语音动作和屏幕按钮之后立刻再拉一次。`/status` 只读内存，不会等 Backend。页面读的是 `/status?page=ready` 或 `/status?page=waiting`，顺便告诉 Bridge 页面开着、就没就绪（见「确认在线」）；还带 `&preview=<手上的预览编号>`，没在做菜时 Bridge 压住最多 0.7 秒，编号变了马上回。拉取不消耗模型的“刚才动作结果未知”提示，也不让模型手里的 `context_ref` 失效。

| 字段 | 说明 |
|---|---|
| `backend_reachable` | 最近一次拉取是否成功。启动后还没拉过时为 `null`。网络失败不报错，只把它标成 `false`，其余字段保留上一次成功的内容 |
| `last_refresh_at`、`refresh_age_seconds` | 最后一次成功拉取的时间（UTC）和距今秒数 |
| `refresh_started`、`refresh_ok` | 最近一次开始的、最近一次成功的拉取编号，从 1 起，开始拉的时候给，Bridge 重启后重来。页面据此认「打开之后」成功读到过没有 |
| `poll_seconds` | 当前拉取间隔，2 或 15 |
| `active` | 是否有进行中的会话 |
| `preview` | 现在该开着的手机预览的编号，0 是不要（见「手机预览」）。不含地址和租约编号 |
| `session` | 没有会话时为 `null`，否则见下表 |
| `ended` | 会话刚结束（30 分钟内）时为 `{"ref", "state", "dish_id", "stage_count", "ended_at"}`，`state` 是 `completed`（做完）、`stopped`（被结束）或 `ended`（读不到最后状态） |

`session` 的内容：

| 字段 | 说明 |
|---|---|
| `ref` | 这一单的代号，用来认出 `ended` 是不是同一单。会话 ID（随机 UUID）截短的摘要，推不回会话 ID；Bridge 重启后同一单不变 |
| `state` | `not_started`（Backend `bound_not_ready`、`calibrating`、`ready`）、`in_progress`（`cooking` 和各种 `waiting_*`）、`paused`、`completed`、`stopped`（`forced_stopped`） |
| `backend_status` | Backend 原始状态 |
| `dish_name`、`dish_id` | Backend 快照只有菜谱编号，没有菜名，所以 `dish_name` 目前总是 `null` |
| `step` | `index`、`count`、`title`、`instructions`、`completion_prompt`、`awaiting_confirmation` |
| `timer` | 没有进行中或已到点的计时、或计时已不再提醒（`reminder_active` 为 false：到点后被取消或已换步，这时 Backend 仍记 `elapsed`）时为 `null`；否则为 `status`（`scheduled` 或 `elapsed`）、`due_at`、`remaining_seconds`（按板上时间计算，到点后为 0）、`elapsed`、`for_current_step` |
| `buttons` | 屏幕可以显示的按钮：进行中为 `pause`、`confirm`，上一步做过时前面再加 `previous`；暂停时为 `resume`，其他状态为空。能否执行仍由 Backend 决定 |
| `view_ref` | 这一份状态的引用。状态没变时保持不变，触摸时原样传回 |

不含设备令牌、设备 ID、会话 ID、用户信息、计划引用或媒体端点。

### `POST /touch/<button>`

`button` 只能是 `pause`、`resume`、`confirm`（下一步，即 `confirm_stage`）、`previous`（上一步，即 `correct_stage`，目标是菜谱顺序里的上一个步骤），请求体为 `{"view_ref": "<屏幕显示的那份 /status 里的 view_ref>"}`。

- 和语音工具走同一条提交路径：同样带会话代数、全部版本字段、焦点和步骤版本，新的 `request_id`，`confirm` 和 `previous` 的 `confirmation` 为 `explicit`。每次点按生成新的 `input_turn_ref`，以 `touch-` 开头。
- 提交的是屏幕显示的那份状态，不是点按时 Bridge 刚拉到的新状态。冲突恢复规则和语音相同：只是计时到点等控制版本变化时重新提交一次（新的 `touch-` 话轮）；步骤已经被语音或手机确认过、会话在手机上继续过时不提交，如实返回原因。
- `view_ref` 不认识（过旧或会话已结束）时不提交，返回 `VIEW_STALE`。上一次点按还在提交时返回 `TOUCH_BUSY`。
- 屏幕显示的会话或会话代数已经不是 Bridge 最近从 Backend 读到的（语音或后台拉取已经看到手机上继续过、换了会话）时，不发给 Backend，返回 `GENERATION_STALE`（同一会话）或 `VIEW_STALE`（换了会话），也不改动语音手里的引用。核对和登记在同一把锁里完成。Bridge 记着最近读到的会话和代数：同一会话里代数只增不减，并发时晚到的旧代数读数不会把记录拉回去、也不会清掉语音的新引用；换了会话按开始读取的先后判断。读到「没有会话」和动作回执也按请求发起的先后登记，晚到的旧结果只保留它自己的引用，不覆盖当前会话。
- 成功返回 `{"ok": true, "accepted": true, "action", "replayed", "message"}`；失败返回 `{"ok": false, "error_code", "retryable", "message"}`，`message` 是给屏幕显示的一句话。结果未知时返回 `ACTION_RESULT_UNKNOWN`，不说成功。

- `previous` 的目标由 Bridge 按屏幕显示的那份状态算，页面不传步骤编号。Backend 会重新打开上一步和依赖它的步骤、取消当前步骤的计时；第一步、或上一步没做过时不提交。

## CAM 专属页面

`cam_app/` 是松果 CAM 首页应用 NomaCook：摄像头画面全屏打底，收起是一台摄像机，展开是浮在画面上的卡片和按钮（效果图见 [`docs/cam-page/`](docs/cam-page/)，画面怎么取见 [`docs/cam-page/viewfinder/`](docs/cam-page/viewfinder/)）。语音、看画面、回声消除和调用做菜工具仍由预装 O5 Harness 负责，它只在做菜进行中或暂停时以无界面模式运行：

```text
cd /maixapp/modelbest/current/apps/map_omni_cam2
./o5-harness-rs --headless --config /root/nomacook_o5_config.json --log-file /tmp/nomacook_o5.log
```

应用做的事：

1. 打开时检查：已有 `o5-harness-rs` 在运行时提示「请先退出 O5 Harness」并退出，不结束它；`/root/.config/modelbest/binding.json` 不存在时提示「请先在 O5 Harness 里扫码绑定」（只检查是否存在，不读内容）；没有 `/root/nomacook_o5_config.json` 时提示先生成配置；它是软链接时哪里都不读它，提示删掉链接重新生成，不启动。因别的应用占着设备而不启动时（已有 Harness 在运行、busy 是别人的、已有 NomaCook 实例；运行锁文件出错时还没查过谁占着设备，也算）**不开屏**：屏幕可能正被它用着，开屏会和它抢显示。这时只往 stderr 写一行（`last_run.log` 能看到）后正常退出。屏幕或触摸打不开时同样写一行后照常收尾退出，不以未处理异常结束。
2. 拿运行锁 `/root/nomacook_cam.lock`（锁被占说明已有 NomaCook 在运行，提示后退出，什么都不动；锁文件本身出错提示「无法取得运行锁」），收拾上一次被强杀留下的东西（见下面的「启动恢复」），再写 `/root/nomacook_cam_owner.json`（运行记录），然后写 `/maixapp/modelbest/run/busy`（本进程号）。已有别的标记时提示「摄像头或麦克风被占用」并说明怎么做（回到首页退出正在用的应用，还不行就重启板子），不删除它。
3. 从首页打开时先脱离首页服务（见下面的「首页」），再启动摄像头进程，等第一张画面（最多 12 秒）后打开屏幕和触摸：摄像头必须先于屏幕，Harness 的旧版源码记录过屏幕先占用时摄像头初始化失败。摄像头之后一直开着，直到退出。
4. **语音只在做菜进行中或暂停时运行。** 手机上点了「开始」，页面最多约 3 秒发现，马上清空 `/tmp/nomacook_o5.log`（权限 600），在程序目录以子进程启动无界面 Harness（新会话，进程组号就是它的进程号），标准输出丢弃；摄像头和屏幕都不动，连上之前屏幕显示「语音启动中…」。打开时已经在做菜或暂停就立即启动，但要等这次打开后 Bridge 至少成功读到一次 Backend（通常 1 秒内）：Bridge 手里的旧状态可能早就过时。没有会话、还没点开始时不启动，所以这时说话 CAM 不会应答。
   - 启动前和第一次打开一样重新检查，并把设置里的音量、麦克风写进 NomaCook 专用配置。
   - 做完或被结束后停掉：正在说的话说完再停，用语音结束的等它答完那一句，最多等 8 秒。停的时候屏幕照常画、照常响应。
   - 只有 Backend 确认会话结束才停。Backend、Bridge 暂时读不到，或 Bridge 刚重启还没读到，都按最近一次读到的算，不停。
   - 主动停不算意外退出：不出提示屏、不自动重启、不占用重启次数。停不干净和意外退出一样，如实提示，不再启动。
   - 同一次打开里再做一单会重新启动，对话从头开始。两次读取之间直接换成了另一单（没看到中间结束）时，马上收掉旧对话再启动。
5. 每 0.7 秒读一次 `/status`（没在做菜时改成由 Bridge 压住最多 0.7 秒再回，手机要看画面时马上知道），跟随 Harness 日志，每 0.5 秒重画一次，有变化时立即重画；网络请求都在后台线程，触摸不会卡住。取景画面有新的一张就推到屏幕底层，界面层不跟着重画（见下面的「取景画面」）。

**取景画面**：摄像头由页面启动的摄像头进程 `nomacook_page/camera_host.py` 打开，从打开 NomaCook 到退出一直开着，页面取景和 Harness 看画面都从它拿。没有让 Harness 和页面轮流开摄像头：官方手册写明没完全关闭就重新初始化会触发驱动错误、严重时整机重启，轮流开每做一单要开关几次，每次还得关屏。

- 打开摄像头之前先整理一次内存（见「排障」），每次打开 NomaCook 只有这一次。
- 它以 nice 5（和 Harness 启动 feeder 时一样）经 `launch.py` 启动官方 `/maixapp/modelbest/current/apps/map_omni_cam2/feeder_camera.py`。
- NomaCook 专用配置的 `device.cameraFeederPath` 是 `/maixapp/apps/nomacook/nomacook_page/feeder.py`。Harness 照常以 `nice -n 5 python3 <feeder> [宽 高] [--fps N] [--hmirror] [--vflip]` 启动它，它不开摄像头，只把 Harness 的那根管道连同参数经 `/dev/shm/nomacook_camera.sock`（权限 600）交给摄像头进程。从下一帧开头起，官方 feeder 的帧流（`[u32 LE 长度][RGB888 宽×高×3]`）逐字节原样直接写进这根管道，长度不符的帧也照转；Harness 一时不读就等着，和官方 feeder 直接写给它时一样。没有 Harness 连着时，帧只用来取景，读完就丢。
- 尺寸、帧率、镜像翻转由 Harness 说了算：摄像头先按配置的 `video` 打开（默认 512×384、15 fps），Harness 要的不一样时，关屏、按它的参数重开一次、再开屏，并记进设置文件，以后打开直接用对的。预装 1.1.13 实际给什么参数要上板看：`last_run.log` 里出现「Harness 要的画面参数和现在的不一样」就是猜错了，应该最多出现一次。
- 每 3 帧取一帧（15 fps 时约 5 fps），长宽各缩一半（默认 256×192），先写同目录临时文件再改名，原子写到 `/dev/shm/nomacook_preview.rgb`（内存文件系统，不写闪存；临时文件先删再排他新建，权限 600，同名的文件或链接不会被沿用）。画面不打印、不落盘、不上传；例外只有两个：负责人从终端开了录屏（见「录屏」）；手机打开预览时只送给那台手机，不落盘（见「手机预览」）。都没开时这一条不变。
- 提示写到 `last_run.log`：打开时一行「打开摄像头 宽x高」、一行「整理内存」，画面写不进去时提示一次。Harness 的 stderr 指向 `/dev/null`，所以页面经环境变量 `NOMACOOK_FEEDER_STDERR` 交给它一个指向页面 stderr 的描述符，一路传给 `feeder.py`，连不上摄像头进程时写一行。只有文字，没有画面。
- Harness 停、重启、被强杀（它停 feeder 用的是 SIGKILL）都只断开那一根管道，摄像头不动。摄像头进程没了时 Harness 当作相机停了，语音照常，屏幕明说没有画面，手机上暂时点不了开始；下次启动语音时关屏再试一次。
- 退出：页面发 SIGTERM，或发现页面没了 → 先 SIGTERM 官方 feeder，2 秒后仍在再 SIGKILL，回收后删掉画面文件和 socket。它自己被 SIGKILL 时官方 feeder 由父进程死亡信号跟着退出，文件由页面收尾时或下次打开时删。

页面读到新的一帧就推到显示的底层，`show(fit=FIT_COVER)` 由硬件放大到全屏；超过 1 秒没有新画面（摄像头进程停了或被强杀）就退回深色底，界面照常。界面画在 `Display.add_channel()` 开的 BGRA8888 叠加层上，没画到的地方全透明，由显示硬件露出底层，CPU 不做混合。叠加层上的颜色一律用 `Color.from_rgba` 明写 alpha（不透明就是 1.0），不依赖 RGB 转 BGRA 时怎么填 alpha。界面上只有磨砂玻璃是半透明的，用 `draw_edges(fill=True)` 直接替换像素，整块浓度一致；其余颜色不透明，因为 `draw_rect` 在 BGRA 图上遇到半透明颜色会和已有像素混合（MaixCDK `maix_image.cpp`），同一块底板会深浅不一。玻璃底下的模糊在底层做：推取景画面之前，把 256×192 小图上对应的区域裁下来、缩小到 1/6 再放大、按圆角一条条贴回去（只贴放大后整格都在玻璃里的部分，不露到外面），全走 MaixPy 的 C++ 接口；做不了时只剩均匀的半透明白（stderr 提示一次）。圆角和圆都由 `draw_rect` 逐行拼成，不用 `draw_circle`：它的直径是 2r+1，而且正中一行会凸出一个尖。`draw_string` 的基线在 y 下面「这段文字基线以上最高的字形」处，而 `string_size` 的高度还包括基线以下的部分，`MaixCanvas.text` 减掉后者，换算成固定基线，和电脑渲染的一致。**叠加层用不了时**：叠加层打不开，或建图、取色、上屏任何一步出错，就关掉它、退回单层（出错的那一帧马上按单层重画），画面并进界面那张图（有没有画面以这一帧实际并进来没有为准），随界面每 0.5 秒刷新一次，玻璃底换成不透明的浅色（stderr 提示一次）。退出时底层和界面层都先推黑帧再关，关掉界面层不会露出画面；Harness 没收干净、提示要留在屏上时，底层也先推黑。
6. 退出（点两次「退出」、首页让应用退出、收到 SIGTERM 或 SIGINT）：信号只设退出标记，由主循环收尾，清理途中再收到信号也不会打断。从要退出的那一帧起不再画任何东西；信号在画一帧的途中到达时，这一帧不上屏。顺序是：先往屏幕推一帧纯黑，立刻关屏幕和触摸（照开源拍学机：点退出后 UI 先停、显示先放，再停会话和摄像头；否则收尾的几秒里屏幕停在最后一帧，关屏时就像闪了一下待机屏）；停后台连接；先后停 Harness、摄像头进程、录制进程（开了录屏才有，它先收到通知，写好结尾再退）和手机预览进程（开着预览才有）：SIGTERM，5 秒后仍在再 SIGKILL，再结束它们留下的进程并核实都退出了；删除这次的 Harness 日志（只删本次建的那个文件，同名的新文件不动）；最后才归还 busy（只删内容是自己进程号的），busy 确实已经不在了才删除本实例写的运行记录；放开运行锁；本次杀过首页的，最后发后台命令在 NomaCook 退出后再拉起首页。这几项各自执行，前一项出错不影响后面。还有进程没退出、停的时候出错、或 busy 没删掉时，不删运行记录，交给下次打开时的启动恢复。例外：运行中 Harness 已经没收干净、屏幕上正提示「后台还有语音程序没退出」时，退出不先黑屏，提示留到收尾结束才关屏；刚发现没收干净、提示还没画出来就要退出时，先补画一次提示再停 Harness。MaixCAM2 的 `Display.close()` 只删显示通道（MaixCDK `maix_display_maixcam2.hpp` 的 `DisplayAx::close`），不关 VO 和背光，所以先推黑帧，关屏后留下的是黑屏。
7. Harness 在做菜时意外退出，先清掉它留下的进程。确认清理干净后**自动重启一次**：屏幕先提示「正在自动重启」，再启动 Harness，摄像头和屏幕都不动。做菜已经结束时它自己退出，收干净就算停好了，不重启。计数规则：每次打开 NomaCook，自动重启最多一次、手动「重新启动语音」最多一次，分开计；自动的用过又退出，回到提示屏由用户决定要不要手动重启；手动的用过又退出，只能退出，也不再自动，所以因出错重启最多两次，不会循环；做下一单的正常启动不算在内。下面几种不自动重启：用户点了「退出」（包括等第二次点按的 3 秒内）、首页或信号要求退出、没确认清理干净、屏幕连不上 Bridge 或 Bridge 连不上 Backend（断网时重启多半再失败，等网络恢复再自动重启，等的时候可以手动重启）。重启不重放任何触摸：没有结果的那次点按作废，按编号丢弃晚到的结果，步骤以 Backend 为准。自动和手动都重启前再停一次、并和第一次打开一样重新检查（别的 Harness、绑定、配置，busy 仍是自己的），不通过就显示原因并退出，别人的进程和标记不动。它留下的进程清不掉时屏幕如实说「后台还有语音程序没退出，不能重启」，没有重启按钮，只能退出；屏幕和触摸照样关闭。

**进程归属**：Harness、摄像头进程、录制进程和手机预览进程用同一套办法（后两个没有子进程，不用每秒去找）。运行中每秒记下它们的子孙进程和启动时间。Linux 上用 `waitid(WNOWAIT)` 发现 Harness 退出但先不回收，它的进程号在清理完之前不会被复用；清理对象是它的进程组和记下的进程，只杀启动时间仍然一致的。根进程号已被别的程序占用时，不按进程组或子进程去找。跟踪到的进程（进程号、启动时间、命令行）和清理后仍在的进程都写进运行记录，供下次启动时核实；已确认退出的（例如打断后重建的 aplay）随即从记录里拿掉，记录只留活着的。

Harness、摄像头进程、录制进程和手机预览进程都经 `nomacook_page/launch.py` 启动：这个小程序设好 `PR_SET_PDEATHSIG`（本应用被强杀时内核给它发 SIGTERM），核对父进程仍是本应用，再 `exec` 成目标程序，进程号不变。之所以不用 `preexec_fn`：本应用有后台线程，fork 之后在子进程里跑 Python 代码可能死锁。`prctl` 失败时照样启动，强杀后的残留由启动恢复收拾；父进程已经不在就不启动。

**首页**：首页（`launcher.service`，Type=simple、Restart=no）拉起的应用在它的 cgroup 里。Harness 1.1.13 启动时会自己逃逸（只移它自己到根 cgroup、setsid、`pkill -9 -f launcher_daemon`），首页主进程被杀后 systemd 清理整个 cgroup，NomaCook 留在里面就会被一起杀掉（板上实测：黑屏、首页不回来）。所以启动摄像头进程和 Harness 之前，NomaCook 照预装外壳的做法先检查 `/proc/self/cgroup`：含 `launcher.service` 时把自己的进程号写进 `/sys/fs/cgroup/cgroup.procs`，核实已经移出，`setsid`（失败忽略），再 `pkill -9 -f launcher_daemon`（必须 -9：daemon 处理 TERM 时会先杀它启动的应用）。只有写入后复读 `/proc/self/cgroup` 成功、每行都是「数字层级:控制器:绝对路径」、且确认已不含 `launcher.service` 才杀首页；第一次就读不了、写入失败、复读失败或内容解析不了，都不杀首页、不启动 Harness，提示「NomaCook 没能脱离首页」后退出。Harness 继承根 cgroup，它自己的逃逸检查会跳过。无界面的 Harness 退出时不会恢复首页，所以只有本实例这次真的杀过首页，退出的最后一步（屏幕和触摸已关、Harness 和辅助进程已收完）才发一条脱离本进程的后台命令：`sh -c` 在新会话里等 NomaCook 进程退出（最多约 20 秒；到时还在就放弃这次拉首页），再等 2 秒，然后 `systemctl start launcher.service`；NomaCook 发完立即退出。板上实测：NomaCook 还占着 `/dev/ax*`、`/dev/fb*` 时拉起首页，首页显示初始化失败退出，约 30 秒后才带着「App launcher error」回来。因已有实例、设备被占用等原因没走到这一步就退出的不拉首页：首页可能是别的前台应用让它停下的。

NomaCook 被强杀（SIGKILL）时来不及拉起首页，也就没法再从首页打开。恢复办法：重启板子（最简单，能清掉一切）；或者 SSH 登录后 `systemctl start launcher.service`，再打开 NomaCook，由下面的启动恢复收拾残留。启动恢复不依赖首页，也不会去拉首页。

**启动恢复**：原则是证据不足就不杀、不删，提示「请重启板子」后安全退出。本应用被强杀（SIGKILL）时来不及收尾，busy、日志、Harness 和摄像头进程（不理 SIGTERM 时）以及它们的辅助进程可能留下。拿到运行锁后（锁一直持有到退出，两个实例的检查、清理、写记录、写 busy、启动 Harness 不会交错），按运行记录 `/root/nomacook_cam_owner.json` 核实。记录权限 600、只属于 NomaCook，内容是开机编号、页面进程号和启动时间、写进 busy 的内容、日志 inode，以及 Harness、摄像头进程、录制进程、手机预览进程和平时跟踪到的辅助进程（进程号、启动时间、命令行）。只在两种情况下自动恢复：

1. 记录的开机编号和当前 `/proc/sys/kernel/random/boot_id` 都读得到且不同：上次开机留下的，旧进程必然已死。不发任何信号，只删内容与记录一致的 busy、inode 一致的日志和记录。
2. 同一次开机（两边都读得到且相同）：记录里每个还活着的进程都按进程号、启动时间、命令行逐一核实，命令行不能含 `/root/o5_config.json`，Harness 的命令行还要带 NomaCook 专用配置，摄像头进程的要带 `camera_host.py`，录制进程的要带 `recorder.py`，手机预览进程的要带 `viewer.py`；它们的会话或进程组里不能有记录之外的活进程（组长已死只剩辅助进程、组号被别的程序复用，都算核实不了）。只给核实过的进程发 SIGTERM，5 秒后仍在再 SIGKILL，核实都退出了，再删 busy、日志和记录。

其他情况一律不动手：开机编号缺失、记录读不了、核实不了、收不掉，提示「上次没有正常退出，请重启板子」；没有记录却有 busy、busy 与记录里的页面进程号对不上、这个进程号现在有进程在用（同次开机被复用，或下次开机被首页 O5 等用上），提示「摄像头或麦克风被占用」。日志 inode 不明的不删。首页 O5 用的是 `/root/o5_config.json`，不会被当成 NomaCook 的残留。记录和锁不放在 busy 旁边：`/maixapp/modelbest/` 由 OTA 管理，那里只写 busy。

字幕来自 Harness 日志里每一轮的口播文字，只显示在屏幕上，页面不另存、不打印、不写日志。只认 `o5.main` 模块、消息以 `[口播回合]` 开头的行；用户语音（`[ASR …]`）、测试通道和工具结果里即使出现同样的标记也不显示。Harness 自己的日志 `/tmp/nomacook_o5.log` 里有这些文字，打开应用时清空，退出时删除。

### 状态到屏幕

| 条件（按顺序） | 屏幕 |
|---|---|
| 打开时检查不通过（屏幕归自己时） | 提示屏，只有「退出」，1 分钟后自动退出。别的应用占着设备时不开屏，只写 stderr |
| Harness 意外退出 | 提示屏，自动重启一次；再退出时「重新启动语音」能手动用一次 |
| 运行中的 Bridge 低于 0.5.0 | 提示屏「Bridge 版本太旧」，写明现在的版本，要求重装 |
| 连不上本机 Bridge 超过 3 秒；Bridge 连不上 Backend 且上次成功已超过 5 秒；语音连上过之后又在重连 | 7 断网 |
| 做完或被结束，而且这次打开后成功读到过这一单在进行或暂停 | 6 做完（做完 / 已结束两种），30 分钟。没见过的不显示：退出再打开直接是待机 |
| 没有会话 | 5 待机。三个状态点：联网（Backend 可达）、扫码绑定、「开始后能对话」（灰点：现在语音没在运行；还没关完时是「语音正在关」）。右上有「设置」 |
| 会话还没在手机上开始 | 1 摆放确认（取景器）。四角角标标出实际拍摄范围。「收起」左边有「设置」 |
| 当前步骤的计时已到点（Backend 标了 `elapsed`，或本机倒数到零） | 4 时间到。断网、语音停了时也会到这一屏（优先于上面两行），写明原因，不能提交。显示 15 秒或点一下卡片就关掉，同一个计时不再弹，回到其他行对应的那一屏 |
| 当前步骤的计时进行中 | 3 计时中，倒计时在两次拉取之间按本机时钟走 |
| 其他（含暂停） | 2 做菜中。暂停时只有「继续」能点 |

**收起和展开**：摆放确认、做菜中、计时中三屏只有这两种状态。
- **收起**：整屏画面，只有右上角一个「展开」。摆放确认另有四角取景角标。没有步骤、字幕、计时。
- **展开**：左上是第几步、菜名、步骤名，下面是进度条；右上是「收起」「退出」；最下面三个一样大的按钮「上一步」「暂停 / 继续」「下一步」，任何状态下位置都不变，现在不能点的变浅、点了没反应。做菜中时按钮上方是「在听 / 在说」小签，CAM 说话时换成字幕。
- 每次打开是展开的，之后只听用户的：开始做菜、开始计时、换步、按钮结果都不自动展开。只有时间到、断网、语音停了会盖上来，过后回到用户选的样子。
- 没有画面（还没来、断了超过 1 秒、转不成图像或推不上屏）时，收起和展开都明说「没有摄像头画面」。
- 「上一步」「下一步」只在用户点按时提交。第一步的「上一步」、暂停时的「上一步」「下一步」不能点。
- 相邻按钮的热区从间隙中线分开，一个点最多算一个按钮；「上一步」右边不多收，点在它和「暂停」之间不响应，不会误退。

**外观**：以负责人 2026-12-22 的定稿为准，和定稿图的并排对比见 [`final-look-cooking.png`](docs/cam-page/final-look-cooking.png)、[`final-look-timer.png`](docs/cam-page/final-look-timer.png)（左边是定稿，右边是这里渲染的）。顶部没有背景，白字描深边。按钮实心珊瑚色、白字，等结果时深一档。字幕、小签、计时卡、断网页和提示用磨砂玻璃：底下画面模糊，盖约 62% 的白，字用深色。进度条每段高 8px、四角圆，做完的珊瑚色、没做的白色；超过 12 步画 12 段，按比例向下取整。圆角由 `canvas.round_rect` 逐行画，不超出条身，两端不鼓。

**计时中**：计时卡在屏幕正中，不显示字幕和「在听 / 在说」（CAM 照常出声）。点按失败、「再点一次退出」、没有画面这类必须知道的提示，显示在计时卡和按钮之间的一行里。Bridge 给的剩余秒数是向上取整的，页面按 `due_at` 记住到点时刻，数字不会来回跳。

**重画**：界面内容没变就不画、不推，每 0.5 秒只比一次内容。倒计时每秒、「时间到」每半秒，只在画好的那张上重画中间那张卡，时刻按下一次数字变化或换色安排，不受拉取状态的节奏影响。推送失败（抛异常或返回错误码）时缓存作废、马上重画，画成之前只能点「收起」和「退出」，不提交步骤；界面层连着 3 次返回错误码才退回单层。MaixCAM2 这版 MaixCDK 的 `Display::show` 不把底层推送的错误码传出来，只有显示没打开时才返回错误，所以有些推送失败页面仍然看不出来。取景底层不受影响，来一张推一张。单层显示时画面并在界面图里，仍要整张重画。

**摆放确认**：像拍照取景一样，看四个角有没有框住锅和操作台，歪了当场挪。四角的取景角标贴着屏幕边缘，底部一小行说明，文字和按钮都不压角标。没有画面时不画角标。摆放确认仍在手机上完成。

屏幕四角就是 AI 收到的画面四角，依据是逐段核对过的代码：官方 feeder 输出整帧（默认 512×384，配置里也可能是 640×480，都是 4:3），镜像、翻转参数由它在出帧前处理，所以两边一致；摄像头进程原样转发给 Harness，取景画面隔行隔列取点，不裁边、不翻转；Harness 开源代码把整帧直接编成 JPEG 上传；MaixCDK 的 `FIT_COVER` 对 256×192、320×240 算出的裁剪量是 0（与屏幕同为 4:3，宽是 16 的倍数）；单层时 `resize` 到 640×480 也是等比。预装 1.1.13 实际上传的范围、屏幕边框有没有遮住边缘，要上板核对。

**时间到**：本机倒数到零就换到这一屏，不等 Backend 标记（Backend 每 5 秒扫一次到点，加上 Bridge 2 秒、页面 0.7 秒的拉取间隔，以前会停在「计时中 00:00」好几秒）。收起着也自动弹出：屏幕正中一张大卡，头 10 秒在珊瑚底白字和白底珊瑚字之间每半秒换一次，之后停在珊瑚底；整屏不闪。从本页第一次显示这个计时算起 15 秒后自己关掉，点一下大卡立即关掉，回到这时该显示的那一屏（做菜中、断网或重启提示），收起着的回到收起。关掉只动屏幕：不提交动作、不推进步骤、不取消 Backend 的计时。关掉后同一个计时不再弹，语音重启后也不再弹；重设或延长后新的到点照常弹（按 Backend 的 `due_at` 认是不是同一个）。只是提醒，不提交任何动作：点「下一步」或口头确认后才换步。15 秒内换步、计时取消、延长计时、做完或结束，也马上离开这一屏。暂停时到点，只有「继续」能点。断网（Bridge 连不上 Backend、屏幕连不上 Bridge、语音在重连）或语音停了等重启时，按最近一次读到的当前步骤计时继续倒数，到零同样提醒：保留断网或语音停了的说明，步骤状态没同步时写明「步骤状态还没同步」，没有暂停、继续和确认按钮，只有「退出」和（允许时）「重新启动语音」。到点时只要最近一次读取失败就这样显示，不等断网页的 3 秒、5 秒；Bridge 刚重启、还没读到状态时也一样。恢复后以最新状态为准，已取消、延长或换步的不再提醒。倒计时按板上时间算，板上时间不准时会提前或推迟提醒。到点没有提示音：Harness 用 `plughw:0,1` 独占喇叭（开源代码 `o5-audio/src/device.rs`，没有混音），会话期间声卡一直是 RUNNING，没有依据说明能同时播放，待上板确认。

**字幕**：只在做菜中、摆放确认、待机和做完屏显示，做菜中最多 3 行，长句保留开头、末行截断加省略号，行首不放标点。CAM 最近说的那句一直保留，直到下一句出现，或说完后 20 秒没有新内容，换回「在听」；打断不清字幕。换了步骤之后，换步骤前 2 秒以前说的话不再显示（留 2 秒是因为确认步骤的那句可能比屏幕读到新步骤早一点到；这 2 秒里到的，换步前已被打断的立刻让开，没被打断的说完再留 3 秒）。按钮结果提示（成功 4 秒，失败 7 秒）占用同一块底板，结束后字幕回来。断网或步骤没同步时，原因一直在，结果提示另起一行。

**预装版的限制**：预装 Harness 只在一句话的文字收齐后才写 `[口播回合]`，服务器下发约为实时的 1.5 倍，所以字幕要等这句话收齐才出现，这时 CAM 往往已经说了一大半（上板日志里，播放通道就绪后约 15 秒才出现口播回合）。字幕没法提前。

**在说/在听**：做菜中没有字幕时显示在按钮上方的小签里，也用来算字幕留多久。小签还会显示语音启动中、正在读取步骤、正在提交。预装 Harness 没有「开始说」「说完」的日志，声卡状态也不能用，按这几种日志估算：
- `播放通道就绪: <采样率> Hz`（aplay 新建或重建后第一次出声，常在启动后第一句、打断后下一句的开头）：立刻显示在说，一直到这一句的口播回合到来，最多 30 秒；
- `[口播回合] <文字>`：立刻显示在说。估算这句话的总时长（每秒 4.5 个字，逗号停 0.15 秒、句号停 0.35 秒，最短 1.5 秒、最长 50 秒）。知道开始出声的时间就在「开始 + 总时长」结束；不知道（同一条播放通道上的后续几句）就按下发比例估计还剩总时长的 1/3。至少再显示 1.5 秒；
- `[打断]`、`打断：…`：立刻回到在听。
启动 Harness 时设了调试开关 `PAXUEJI_TRACE=1`。支持它的 Harness 会给每块语音写 `[trace] <unix 毫秒> dl bytes=<n> rate=<hz>`，打断时写 `[trace] <unix 毫秒> flush`。见到这两种行后，改按实际收到的语音时长判断：从第一块到达时起累加（16 位单声道，时长 = bytes / 2 / rate，用行里的时间戳校正读取延迟），flush 或打断时截断，上面的估算停用。其余 trace 行（`mic_unit` 等）忽略。语音块不马上触发重画，小签最多晚半秒。预装 1.1.13 里查不到这个开关，没有 trace 行时就用上面的估算，不报错；日志清理规则不变。日志行格式和文案对照拍学机源码（预装 Harness 的旧版），1.1.13 的写法以真机为准，解析规则见 `cam_app/nomacook_page/logs.py`。用户语音的识别文字（`[ASR …]`）不显示，也不解析。

**按钮**：点下立即显示「提交中…」，同一时间只提交一个；结果回来后显示 Bridge 给的一句话。每次点按有页面内部编号，只结算正在等的那一笔；语音重启或等待超时（16 秒）后才回来的旧结果直接丢弃，不会盖过新一笔的结果。超时由结算和画屏共用同一个截止时间判断，到点就提示「没有等到结果，不确定有没有生效，请看手机上的步骤」，按钮恢复可点。做菜进行中误触「退出」会停掉语音，所以要 3 秒内再点一次。

### 设置

待机和摆放确认屏右上有「设置」，做菜中的页面没有；设置开着时开始做菜会自己关上。只有两项，每次加减 10，范围 10–100，点了马上存：

- **音量**：没调过时 70（官方示例的 14 只有约 4% 的幅度，所以以前声音小）。加减都会放一声，也能点「试听」。提示音用 `aplay` 按和拍学机源码相同的算法缩放样本（(音量/100)^1.6）后播放，不动声卡的音量控件；喇叭独占，放完就释放，语音还没关完时不放、明说。
- **麦克风**：没调过时 85（示例的值）。**预装 1.1.13 用不用这个字段还没证实**，上板确认没有作用就把 `nomacook_page/settings.py` 的 `MIC` 改成 `False`，这一项整个去掉，也不再写配置。
- 最低是 10 不是 0：拍学机源码把 0 当成没填，会变回它自己的默认值，反而很大声。

存在 `/root/nomacook_cam_settings.json`（权限 600，先写临时文件落盘再改名），文件没有或坏了用上面的默认值。每次启动 Harness 之前写进 NomaCook 专用配置的 `audio.outputVolume`、`audio.inputVolume`，其他字段不动，所以重启、重新运行 `make_harness_config.py` 都不会丢。写不进去时语音照常启动，屏幕提示「这次还是原来的音量」。不读也不写首页 O5 的 `/root/o5_config.json`，两边音量互不影响。文件里还记着 Harness 上次实际用的摄像头参数。

### 安装

以下在板上用 root 运行，`/opt/nomacook-src` 是本仓库在板上的位置。先在首页退出 O5 Harness。

```bash
cd /opt/nomacook-src
python3 scripts/make_harness_config.py           # 生成 /root/nomacook_o5_config.json，不改 /root/o5_config.json
python3 scripts/install_cam_app.py install       # 装到 /maixapp/apps/nomacook/ 并刷新首页
```

- 配置以程序目录的 `config.example.json` 为底，写入上面的 taskPrompt 和 11 个工具，打开 `foreground.autoStartSession`，`mode` 为 `omni`，`device.cameraFeederPath` 设为装好的 `/maixapp/apps/nomacook/nomacook_page/feeder.py`（只影响 NomaCook 专用配置，首页 O5 照旧用官方 feeder）。没有这一项的旧配置打开时会提示重新生成、不启动：否则 Harness 会自己再开一次摄像头，和摄像头进程抢。重新运行会覆盖这份 NomaCook 专用配置。底稿或输出是 `o5_config.json`（包括链接到它的文件）时拒绝，输出不能放在 OTA 管理的 `/maixapp/modelbest/` 下。
- NomaCook 正在运行时 `install`、`uninstall` 都拒绝，什么都不改：先退出 NomaCook。新旧两版的 feeder 在同一个路径，运行中换掉文件，摄像头会被打开两次，严重时整机重启。旧版的安装脚本不会拒绝，所以页面每次启动 Harness 前还会核对自己的 `feeder.py` 和打开时是不是同一份，不是就不启动，提示「NomaCook 已经换了版本，请退出再打开」。
- `/maixapp/apps/nomacook/` 已存在时安装脚本停止，不覆盖。更新时先撤回再安装。
- 撤回：`python3 scripts/install_cam_app.py uninstall`，应用目录移到 `/root/nomacook_app_backup/` 下，不删除。
- **更新到 0.9.0（手机预览），按这个顺序，Bridge 和页面都要装**：
  1. 退出 NomaCook，更新 `/opt/nomacook-src` 的代码。
  2. 装 Bridge：重新 `pip install`，`systemctl restart nomacook-cam-bridge`。
  3. 确认**正在运行**的是新版：`curl -s http://127.0.0.1:8765/status`，`version` 必须是 `0.6.0`。不是就先别装页面。
  4. 装页面：`install_cam_app.py uninstall`，再 `install`。
  5. 打开 NomaCook，在手机上开一单，按下一条检查工具都加载了。

  NomaCook 专用配置在页面 0.5.0 之后生成过的不用重新生成。只装了一半时做菜照常，只是手机上看不了画面：新页面配 Bridge 0.5.0，手机会等到超时；Bridge 0.6.0 配旧页面，手机马上收到「不能提供」。Bridge 低于 0.5.0 时屏幕会提示「Bridge 版本太旧」。
- 不设开机自启。首页的 O5 Harness 和 NomaCook 不能同时开。

- 装完要**实际开始一单**（语音这时才启动，只打开待机页查不出来），等 CAM 能对话后确认 `last_run.log` 里没有「有工具没有加载」这一行（页面看到 Harness 日志里的「跳过 tools.custom」就会记下来，带原因，屏幕上不提示）。有就说明模型少了工具，先别用。生成配置时也会检查每个工具的 `timeoutSeconds` 是 1–120 的整数，超出就报错，不生成。

### 录屏

给负责人拍视频用，效果和手机录屏一样：正常用 CAM 做菜，后台把摄像头画面和界面录下来，拿到电脑上合成 MP4。**默认关闭**，只能从终端开；CAM 屏幕上没有按钮、没有标记，开和关看不出区别。没有声音。

板上用 root 运行，NomaCook 开着、关着都可以，不用重开应用：

```bash
cd /opt/nomacook-src
python3 scripts/record_cam.py start                # 最长 90 分钟、每秒 15 帧；--minutes 120、--fps 20（5–30）可以改
python3 scripts/record_cam.py status               # 时长、大小、实际帧率、丢帧、剩余空间
python3 scripts/record_cam.py stop                 # 停下并写好结尾
ls -lh /root/nomacook_recordings/
```

电脑上取文件、合成（需要 `brew install ffmpeg`，和开发依赖里的 Pillow）：

```bash
scp root@<CAM 的地址>:/root/nomacook_recordings/nomacook-20261227-153000.ncr .
python scripts/compose_recording.py nomacook-20261227-153000.ncr      # 输出到 nomacook-20261227-153000/
```

- `screen.mp4`：画面加界面，和 CAM 屏幕一致，磨砂玻璃的模糊和半透明都在。取景用摄像头原尺寸，每秒 15 帧（可调），所以比屏幕上清楚、流畅。
- `clean.mp4`：没有界面的纯画面，和 `screen.mp4` 一样长，可以逐帧对齐。开录后第一帧画面到之前是黑的，`screen.mp4` 这时照常显示界面。
- `summary.txt`：时长、实际帧率、丢帧数、最长间隔。

两个视频都是 1280×960、固定 30 fps、H.264、yuv420p。合成按录制时的时间戳取画面，丢了帧就多停一会儿，视频不会变快。

确认合成好了，再删板上的录像（删掉就找不回来了）：

```bash
rm /root/nomacook_recordings/nomacook-20261227-153000.ncr
```

规则：

- **开关**是 `/dev/shm/nomacook_record.on`，在内存里，重启板子自动回到关闭。只认 root 自己建的普通文件：软链接、硬链接、别人建的或别人能写的都当没开。没开时页面每半秒看一眼它、摄像头进程每帧看一眼交接目录在不在，此外不起进程、不写文件、不拷贝画面。
- **帧率**：摄像头实际出帧不固定（板上实测平均约 35 fps，前后波动大），所以按时间挑帧：每 1/15 秒取到点后的第一帧，平均正好 15 fps，每张离自己的节拍不超过摄像头的一帧。没挑中的只照常转发给 Harness，不多拷贝，也不算丢帧；「丢帧」只指该录而没录上的。
- **一次 start 录一段。** 退出 NomaCook 时正常收尾；再打开时开关还开着，就新起一段。录满时长、剩余空间低于 5 GiB 会自己停；这两种和录制进程意外停了以后不会自动再录，要重新 `start`。
- **做菜优先。** 压缩和写卡都在单独的录制进程 `recorder.py`（nice 19）里；它准备好了，才开始往里交画面。摄像头进程先把帧给 Harness，再把最新一帧放进 `/dev/shm/nomacook_record/`；页面在界面变化时把界面层也放进去。各只留最新一份，后来的盖掉前面的：录制进程跟不上就丢帧，按序号计数，谁也不等它。它出错、卡住、被杀，或因为录屏要更新运行记录时卡写满了，做菜照常，只在 `last_run.log` 里记一行；开录时登记不进运行记录就不录。
- 录制进程里只有一个线程碰 SD 卡，取帧和压缩不等它：卡落盘卡住时，压好的数据先在内存里攒着，最多 4 MiB（约 5 秒），再多就丢帧。
- 录制进程用 PIL 或 cv2 软件压 JPEG（质量 85），`start` 时在板上各压几帧、选快的，**不 `import maix`**：板上实测，另一个进程用 MaixPy 编码会报 `AX_POOL_SetConfig fail`，可能影响正在用的摄像头和屏幕。
- **「画面不落盘」只在这里破例**：录像只存在板子的 `/root/nomacook_recordings/`（目录 700、文件 600），不上传，不进日志，不要放进 Git（`.ncr`、`.mp4` 已忽略）。没开录屏时画面仍然不落盘。
- 录像文件一条接一条往后追加，每条带校验，每 3 秒落盘一次：断电或强杀最多丢最后几秒，前面的照样能合成。停的时候有内容没能落盘，`status` 会说明「末尾可能不全」。按约 50 KB 一帧、15 fps 估算，90 分钟约 4 GB。
- 板子处于单层显示（界面叠加层用不了）时，`status` 会说明：`screen.mp4` 和当时的屏幕一样，每 0.5 秒才换一次画面、没有模糊；`clean.mp4` 不受影响。

### 手机预览

CAM 戴在胸口看不到自己的屏幕。点「开始烹饪」之前，在 App 里打开预览，就能看着摄像头的实时画面调角度。契约是 CONTRACT-PINEACAM-TOOL-001「增量 2026-12-27」和 CONTRACT-CALIBRATION-001-v3 第 7、10、14 节。CAM 屏幕上没有任何变化。

谁做什么：

| 谁 | 做什么 |
|---|---|
| Bridge（`cam_bridge/preview.py`） | 有设备令牌，长轮询领任务，报 ready、failed、closed；决定什么时候停。不碰画面，不起进程，不载入 cv2 |
| 页面（`viewing.py`） | 从 `/status` 的 `preview` 看到编号就起预览进程，编号没了就停；写进运行记录，纳入启动恢复 |
| 预览进程（`viewer.py`） | 开临时地址，把画面压成 JPEG 送给手机。只在预览开着时存在 |

HTTP 服务放在页面起的子进程里，不放在 Bridge 里：Bridge 常驻，它的环境里没有 cv2，装进去会长期多占内存；页面本来就管着摄像头和录制进程，强杀后的残留有现成的恢复办法。

- **开**：预览进程先连上本机 Bridge 报到，压好第一张 JPEG 后才开端口，再把地址报给 Bridge，Bridge 才报 ready。
- **停**：Backend 让停、会话开始做菜、页面退出或 5 秒没来读状态、页面没有画面、连续 60 秒联系不上 Backend、从领任务起 8 秒还没有画面，都会停。Bridge 关掉和预览进程之间那条连接的自己这半边，预览进程就关端口、断开手机、退出；它先关端口、断开手机、收掉交接目录（摄像头进程随即不再拷贝画面），最后才断这条连接，Bridge 看到断了才报 closed。预览进程被强杀也一样会断，这时交接目录由页面收。停不等网络：正在等 Backend 回应 ready 时也马上停。
- **开始做菜不等它**：Bridge 和页面各自通知它停，语音照常启动。
- **不能提供时**（页面没有画面、没有局域网地址等）马上报 failed 再报 closed，手机不用等到超时。页面没开或正在做菜时 Bridge 每 15 秒才看一眼，手机可能先等到 Backend 的 10 秒启动超时。错误码统一用 `CALIBRATION_STREAM_UNAVAILABLE`，联系不上 Backend 用 `CALIBRATION_CONTROL_UNAVAILABLE`。
- **Bridge 重启**：新的 Bridge 看不到以前那条连接，所以预览进程从开端口前到全部断开后一直握着 `/dev/shm/nomacook_view.lock` 这把文件锁，Bridge 报 closed 之前先确认它放开了。锁文件是空的，一直留着，重启板子才没。
- **遗留的停止任务**：页面没开或正在做菜时，Bridge 每 15 秒看一眼有没有，有就报 closed，否则手机会一直收到 `CALIBRATION_CLOSE_UNCONFIRMED`。
- **画面**：原尺寸（默认 512×384），按时间挑帧，约 10 fps，标准 `multipart/x-mixed-replace`，每段带 `Content-Type` 和 `Content-Length`。只留最新一张，手机慢就跳帧，不排队，也不等它；没有手机连着时不压缩。
- **网络**：只监听访问 Backend 走的那个局域网 IPv4（每次现取，只认三个私网段），随机端口，128 位随机路径，路径不对一律 404。最多一个客户端，第二个得到 503；断开后同一个地址可以再连。整个请求头要在 2 秒、8 KiB 之内发完，否则断开。画面在局域网里是明文 HTTP。
- **日志**不写地址、路径、租约编号、令牌和画面；画面只在内存里（`/dev/shm/nomacook_view/`，目录 700），不落盘，不上传。
- 预览进程只用 cv2，**不 `import maix`**，原因同录屏。和录屏可以同时开，各挑各的帧。没开预览时页面每圈比一个数字、摄像头进程每帧看一眼交接目录在不在，此外不起进程、不拷贝画面。

开不了时看 `last_run.log` 里的「手机预览」和 `journalctl -u nomacook-cam-bridge` 里的 `preview …`：`refused: <原因>` 是没答应，`ready after N s` 是从领到任务到 ready 的时间，`stopping: <原因>` 是为什么停。

### 排障

- **症状**：打开 NomaCook 十几秒内，板子自己整机重启。2026-12-22 的一次记录是：摄像头驱动初始化时要不到 64 KiB 的连续内存，随后驱动非法访问，内核崩溃；两者的因果是推测。
- **缓解办法，不是根治**：摄像头进程在启动官方 feeder 之前写一次 `compact_memory`，把零碎的空闲内存拼成大块；64 KiB 以上的空闲块折合仍少于 128 个（经验值）时，再丢一次干净的页面缓存、重新整理。`last_run.log` 里有一行「整理内存」，写着前后的块数、是否丢了缓存和耗时。驱动没有改，内存之后还会变碎，仍有可能重启。

### 板上自检画法

```bash
python3 scripts/check_maix_canvas.py
```

只在内存里画图，不开显示、触摸和摄像头，别的程序在运行时也能跑。用正式的 `MaixCanvas` 画每一屏，逐像素核对按钮、文字、圆角两端、进度条每一段、矩形边界和单层退路，确认玻璃底整块浓度一致、每种按钮文字上下留白差不超过 2 像素，打印「通过」，或不一致的坐标和值（退出码 1）。另外分开打印每一屏的绘制耗时、只重画计时卡、每张画面的模糊、摄像头进程转发一帧（含缩小和写画面）和页面读一张画面的耗时，以及开录屏时多出来的几项（交一帧、交一页界面、压一帧 JPEG）；转发用随机数据和自己的临时目录，不碰正在用的取景文件。它会像其他 MaixPy 程序一样 `import maix`。

### 电脑上预览

```bash
python scripts/render_cam_pages.py --font /path/SourceHanSansCN-Regular.otf --out docs/cam-page
```

用和板上相同的状态和日志路径渲染所有屏幕，结果在 [`docs/cam-page/`](docs/cam-page/)。画面是 Pillow 画的示意厨房（不是照片），`-no-picture` 是没有画面时的深色底，`-collapsed` 是收起后。`light-counter-*`、`dark-counter-*`、`glare-*` 是说话时和计时中在浅色台面、深色台面、强光下的样子，`zoom-*` 是按钮端部和进度条端部放大 4 倍。板上用 MaixPy 的 `image` 绘制，字体是 `/maixapp/share/font/SourceHanSansCN-Regular.otf`，粗体用错开 1 像素重画模拟，细节会和 PNG 略有不同。

## 板端步骤（待负责人批准的测试环境）

1. 在 Ubuntu 22.04 aarch64 的 PineaCAM 上准备 Python 3.10+ 和本仓库的无密钥代码包。
2. 按上面的顺序登记、绑定和启动，确认目录、文件权限和 Backend HTTPS 证书链。
3. 调用 `/health`，确认设备在线，并确认 Harness 启动和退出时检测结果会变化。
4. 只启动 CPM Harness 与 Bridge，不同时启动预装模型应用，不修改 `/maixapp/modelbest/` OTA 管理目录。
5. 在测试 Backend 验证无会话、读取上下文、视觉观察、明确确认、纠正、计时、暂停、继续、结束、重复动作、过期版本、断网和恢复读取。
6. 断网或超时期间确认 Bridge 只报告未知或失败，不自动确认、开始采集、推进步骤或结束会话。恢复后先重新读取上下文。
7. 录制演示前移除令牌、密钥、Wi-Fi 信息、原始音视频和完整日志。真机、MAP、Backend 部署和物理做菜结果要单独记录证据。

本仓库没有声明已完成上述板端步骤。实际板端依赖、证书、CPM Harness 版本和设备绑定状态仍待现场验证。
