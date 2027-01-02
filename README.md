# Agent Session Bridge

将本机运行中的多个 AI 编程 Agent（**Antigravity (`agy`) / Claude Code / Codex CLI / Cursor CLI**）统一桥接到个人飞书妙搭（Miaoda）全栈应用，在手机飞书随时查看最新对话、流式输出与工具进度、下发续轮指令、随时取消任务，并在需要你处理时接收飞书卡片提醒。

- **零手工填参一键部署**：仓库本身是完全解耦的通用模板，不含任何个人账号、租户域名或密钥；只需一次 `lark-cli` 登录 + 一条 `./scripts/bootstrap.sh` 命令即可完成建应用、建库迁移、生成最小权限 OpenAPI Key、上线发布与安装本机守护进程。
- **统一多 Agent 抽象**：自动探测本机已安装的 Agent CLI，以 `<agent>:<native_id>` 统一路由并在同一移动端界面展示。
- **隐私脱敏与纵深防御**：所有本机消息与工具输出在离开本机前强制脱敏；拒绝 `--force` / `--yolo` 等跳过审批的高危参数。

---

## 快速开始（3 步上线）

### 前置依赖

- 本机已安装 `git`、`python3`（3.10+）和 `lark-cli`
- 至少安装了一个受支持的本地 Agent CLI（`agy`、`claude`、`codex` 或 `cursor-agent`）

### 第 1 步：克隆仓库

```bash
git clone <your-repo-url> agent-session-bridge
cd agent-session-bridge
```

### 第 2 步：登录飞书 `lark-cli`

```bash
lark-cli auth login --domain apps
# 如需在任务等待/异常/长耗时完成时接收飞书提醒卡片，建议同时授权 im 域：
lark-cli auth login --domain apps --domain im
```

### 第 3 步：一键初始化并部署

```bash
./scripts/bootstrap.sh
```

常用可选参数：

```bash
# 预览全流程（不改动云端或本机配置）
./scripts/bootstrap.sh --dry-run

# 复用已有的妙搭应用，或自定义启用的 Agent 列表
./scripts/bootstrap.sh --app-id app_xxx --agents agy,claude,codex,cursor

# 仅本机无机器人身份时可显式降级为 user（详见下方推送通知说明）
./scripts/bootstrap.sh --notify-as user
```

脚本会自动完成：
1. 校验 `lark-cli` 登录态并检测本机用户 `open_id` 与 Bot 身份；
2. 创建（或复用）你的个人妙搭全栈应用，将实例元数据写入 `~/.config/agent-session-bridge/instance.json`（`0600`）；
3. 启用云端 PostgreSQL 并执行 `cloud/migrations/*.sql` 幂等迁移；
4. 写入 `BRIDGE_ALLOWED_HOST_ID` 并创建仅限 3 个 `/openapi/bridge/*` 路由的最小权限 OpenAPI Key；
5. 通过 `.bridge-state/miaoda-app/` 同步 `cloud/` 源码并发布线上版本；
6. 写入 `~/.config/agent-session-bridge/.env`（`0600`），并安装/启动本机守护进程（Linux `systemd --user` / macOS `launchd`）。

> **安全提醒**：首次部署完成后，请在妙搭控制台设置环境变量 `BRIDGE_ALLOWED_USER_IDS`（填入你自己的飞书 `userId`），并在应用可见范围仅勾选你自己。服务端 `BridgeOwnerGuard` 在线上未配置白名单时会严格 fail-closed 拒绝访问。

---

## 4 大 AI Agent 能力对比（含 CLI 与桌面/GUI 共享实情）

各 Agent 本地架构不同，桥接能力如实按底层机制分级展示（移动端也会依据 `capabilities` 自动隐藏不支持的交互按钮）：

| Agent | 标识 | 会话发现来源（只读） | 远程执行协议 | CLI ↔ 桌面/GUI 实时共享实情 | 浏览 / 流式草稿 | 发指令 (`accept-edits` / `plan`) | 中途取消 | 权限审批 / 多选交互卡 |
| :--- | :--- | :--- | :--- | :--- | :---: | :---: | :---: | :---: |
| **Antigravity** | `agy` | `~/.gemini/antigravity-cli/conversation_summaries.db` + `brain/.../transcript.jsonl` | 共享 `agy server` PTY（优先）/ `agy acp` JSON-RPC 降级 | **共享 `agy server` 模式下与本机 CLI TUI 实时双向同步**；若会话被旧版独立终端独占锁住，守护进程会安全拒绝并提示接入共享服务，避免历史分叉 | ✅ / ✅ | ✅ | ✅ | ✅ / ✅（共享服务模式） |
| **Claude Code** | `claude` | `~/.claude/projects/<slug>/<uuid>.jsonl` | `claude -p --resume <uuid> --output-format stream-json` | **仅限 CLI 磁盘会话续接，不与本机已打开的 TUI 内存实时镜像，也不接管 Claude Desktop GUI**；手机发出的轮次会写入同一 JSONL，回到终端执行 `claude --resume <uuid>` 即可无缝衔接 | ✅ / ✅ | ✅ | ✅ | ❌（headless `-p` 模式无交互回调） |
| **Codex CLI** | `codex` | `~/.codex/sessions/YYYY/MM/DD/rollout-*.jsonl` | `codex exec resume <uuid> --json` | **仅限 CLI 磁盘会话续接，不与本机已打开的 TUI/IDE 插件实时共享内存状态**；手机续轮记录写入同一 rollout 日志，回到本机 `codex resume <uuid>` 可继续 | ✅ / ✅ | ✅ | ✅ | ❌（非交互 `exec` 模式无远程审批回调） |
| **Cursor CLI** | `cursor` | `~/.cursor/projects/<slug>/agent-transcripts/<uuid>/<uuid>.jsonl` | `cursor-agent --resume <uuid> --print --output-format stream-json` | **严格仅支持 Cursor CLI 会话，绝不读写 Cursor IDE GUI 的 `state.vscdb`，与 Cursor IDE 桌面窗口不共享**；若本机未装 `cursor-agent` 或仅为悬空软链，自动降级为**只读浏览已有 CLI 记录**并在发送指令时 fail-closed 拒绝 | ✅ / ✅ | ✅（需有效 CLI） | ✅（需有效 CLI） | ❌（`--print` 模式无远程审批回调） |

---

## 移动端系统弹窗通知指南（`BRIDGE_NOTIFY_AS=bot` vs `user`）

守护进程内置边沿触发的状态监测器，针对**在手机端主动开启了提醒开关**的会话，在以下 5 类事件发生时推送飞书 Card 2.0 通知（并附带一键直达会话按钮）：

- **等待确认（橙色，立即推送）**：会话进入 `waiting` 或弹出权限/多选交互卡片；
- **待你决策（橙色，立即推送）**：本轮回复末尾包含明确待确认/选择问题（零额外 LLM 成本启发式识别，不受 3 分钟耗时限制）；
- **执行异常（红色，立即推送）**：会话进入 `error` 或远程指令执行失败；
- **长耗时输出就绪（蓝色）**：本轮持续运行达到 `BRIDGE_NOTIFY_LONG_TURN_SEC`（默认 `180` 秒，设为 `0` 可关闭）后停下待你查看；
- **系统看门狗告警与恢复（红 / 绿）**：当本机断网失联超 `BRIDGE_WATCHDOG_SEC`（默认 `180` 秒）后重连恢复，或先前就绪的底层 Agent 服务持续异常超阈值与恢复时，自动推送状态卡（设为 `0` 可关闭）。

### 移动端排队管理与媒体轻量化预览

- **排队指令托盘（支持编辑 / 撤回）**：当某会话正在执行当前轮次时，移动端后续发送的指令保持 `pending` 排队态，可直接在消息流末尾的排队托盘中**在线修改文案/执行模式**或**一键撤回**；待当前轮结束才由守护进程按序认领执行。
- **图片压缩与视频 4 关键帧灯箱预览**：守护进程自动识别助手回复中引用的本机会话工作区/产物目录图片（自动缩放压缩 ≤ 140 KB JPEG）与视频（`ffmpeg` 抽取 5%/35%/65%/90% 位置 4 张关键帧），严格限制仅读取会话允许目录内的常规文件、拒绝路径穿越与符号链接逃逸；移动端点击缩略图可全屏灯箱切换预览（`BRIDGE_MEDIA_PREVIEW=false` 可关闭）。

### 如何确保飞书提醒触发手机系统通知弹窗？

| 通道 / 模式 | 触发方式 | 手机锁屏 / 顶部横幅系统通知 | 说明 |
| :--- | :--- | :---: | :--- |
| **自定义机器人 Webhook（推荐，免审）** | 配置 `BRIDGE_NOTIFY_WEBHOOK_URL`（+ 可选 `BRIDGE_NOTIFY_WEBHOOK_SECRET` 签名校验） | **✅ 正常触发系统推送弹窗** | 在飞书建个人单人群 → 添加「自定义机器人」，1 分钟配通，无需开放平台 `im:message:send_as_bot` 权限审批 |
| **`BRIDGE_NOTIFY_AS=bot`（默认回退）** | `lark-cli im +messages-send --as bot` 向 `BRIDGE_NOTIFY_USER_OPEN_ID` 发私信 | **✅ 正常触发系统推送弹窗** | 需当前 `lark-cli` 对应飞书自建应用已开通并发布应用身份权限 `im:message:send_as_bot` |
| **`BRIDGE_NOTIFY_AS=user`（降级备选）** | 你自己的飞书账号给自己发私信（Self-DM） | **❌ 不会弹出系统通知横幅** | 飞书客户端默认将「自己发给自己」标记为已读，仅在聊天列表留痕，无法唤醒手机锁屏提醒 |

在 `~/.config/agent-session-bridge/.env` 中配置（当设置了 `BRIDGE_NOTIFY_WEBHOOK_URL` 时优先走自定义机器人 Webhook）：

```ini
# 推荐：个人提醒群自定义机器人 Webhook（可选开启签名校验）
BRIDGE_NOTIFY_WEBHOOK_URL=https://open.feishu.cn/open-apis/bot/v2/hook/xxx
BRIDGE_NOTIFY_WEBHOOK_SECRET=

# 或使用 lark-cli 私信通道
BRIDGE_NOTIFY_USER_OPEN_ID=ou_xxx
BRIDGE_NOTIFY_AS=bot
BRIDGE_NOTIFY_LONG_TURN_SEC=180
BRIDGE_NOTIFY_COOLDOWN_SEC=30
BRIDGE_WATCHDOG_SEC=180
BRIDGE_MEDIA_PREVIEW=true
BRIDGE_NOTIFY_DESKTOP=true
```

---

## 安全与脱敏保障

1. **统一出站脱敏边界**：所有会话标题、工作区路径、摘要、消息正文、流式草稿及工具参数/输出在上传云端前均强制经过 `daemon/core/redactor.py` 与 `daemon/core/models.py` 清洗：
   - 自动掩码 PEM 私钥、HTTP `Authorization: Bearer/Basic`、`Cookie` / `Set-Cookie`、URL 内嵌账密与敏感查询参数、`curl -u`、常见 `*_KEY`/`*_TOKEN`/`*_SECRET`/`*_PASSWORD` 键值对、JWT 以及主流云/代码库/AI/飞书 Token 前缀；
   - 自动将本机用户家目录前缀替换为 `~`，并严格截断超长正文与工具输出。
2. **最小权限与防逃逸**：
   - 本机配置文件 `~/.config/agent-session-bridge/.env` 强制 `0600` 权限、属主校验与 `O_NOFOLLOW` 打开，拒绝软链；
   - 所有 Transcript 读取均逐级校验路径穿越与符号链接，Cursor CLI 可执行文件探测显式验证 `os.path.isfile(os.path.realpath(...))` 与 `X_OK`，精准识别悬空软链；
   - 子进程启动前剥离全部 `BRIDGE_*` 与 `ANTIGRAVITY_*` 环境变量，隔离守护进程密钥，并在独立进程组（`start_new_session=True`）内执行与 `SIGTERM -> SIGKILL` 清理；
   - 执行模式严格白名单仅允许 `accept-edits` 与 `plan`，**永不传递** `--force`、`--yolo` 或跳过审批/沙箱参数。
3. **云端纵深防御**：
   - 守护进程客户端强制 HTTPS（除显式本地回环调试）且**禁止跟随 3xx 重定向**，防止 `Authorization: Bearer` 泄漏；
   - 妙搭 OpenAPI Key 仅授权 3 个 `/openapi/bridge/*` 路由，并叠加 `BRIDGE_ALLOWED_HOST_ID`、`BridgeSystemAccountGuard`、`BridgeOwnerGuard`（`BRIDGE_ALLOWED_USER_IDS` fail-closed）以及 PostgreSQL RLS 与字段更新触发器。

---

## 日常运维与升级

### 升级云端全栈应用

拉取最新代码后，一行同步纯模板并触发妙搭线上发布：

```bash
git pull
./scripts/deploy_cloud.sh --reason "Upgrade cloud template"
```

### 安装或升级本机守护进程

```bash
./scripts/install_daemon.sh

# Linux (systemd user service)
systemctl --user enable --now agent-session-bridge.service
systemctl --user restart agent-session-bridge.service
journalctl --user -u agent-session-bridge.service -f

# macOS (launchd)
launchctl unload ~/Library/LaunchAgents/com.agent-session-bridge.daemon.plist 2>/dev/null || true
launchctl load -w ~/Library/LaunchAgents/com.agent-session-bridge.daemon.plist
```

### 常用排障与发布前自检

```bash
# 单次同步自检（不常驻）
PYTHONDONTWRITEBYTECODE=1 python3 daemon/main.py --once

# 运行 Cursor provider 单元测试（零 __pycache__）
PYTHONDONTWRITEBYTECODE=1 python3 -m unittest daemon/tests/test_cursor_provider.py -v

# 提交/发布前隐私与解耦扫描
./scripts/privacy_preflight.sh
```

更多分层架构、Provider 契约与扩展第 5 个 Agent 的说明，请参见 [docs/ARCHITECTURE.md](docs/ARCHITECTURE.md)。
