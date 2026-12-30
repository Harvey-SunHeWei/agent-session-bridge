# Architecture & Extension Guide

本文档说明 `agent-session-bridge` 的三层解耦架构、多 Agent 统一适配契约（`AgentProvider`）、`<agent>:<native_id>` 会话路由机制、端到端安全边界，以及如何接入第 5 个 AI Agent 适配器。

---

## 1. 三层解耦架构（模板 / 实例配置 / 部署态彻底分离）

为保证仓库可直接公开发布且支持任意用户零手改配置一键部署，系统严格划分为三层，互不污染：

```text
┌─────────────────────────────────────────────────────────────────────────┐
│ Layer 1: Clean Git Template Repository (可公开、零个人/租户状态)          │
│   ├── cloud/          NestJS + React + Drizzle + SQL migrations         │
│   ├── daemon/         Python 3 stdlib 多 Agent 守护进程与 Provider 插件   │
│   ├── scripts/        bootstrap.sh / deploy_cloud.sh / install_daemon   │
│   └── docs/           架构与扩展文档                                      │
└───────────────────────────────┬──────────────────────────┬──────────────┘
                                │ overlay sync             │ reads at runtime
                                ▼                          ▼
┌──────────────────────────────────────────┐  ┌───────────────────────────┐
│ Layer 3: Ephemeral Deploy Workspace      │  │ Layer 2: User State (0700)│
│   .bridge-state/miaoda-app/ (gitignored) │  │ ~/.config/agent-session-  │
│   ├── .spark/       妙搭实例绑定元数据     │  │   bridge/                 │
│   ├── .git/         sprint/default 远端   │  │   ├── .env (0600)         │
│   └── client/server/shared (从 cloud/ 覆盖)│  │   └── instance.json (0600)│
└───────────────────┬──────────────────────┘  └─────────────┬─────────────┘
                    │ lark-cli apps +release-create         │ HTTPS Bearer
                    ▼                                       ▼
          ┌────────────────────────────────────────────────────────┐
          │ Feishu Miaoda Cloud App (PostgreSQL + RLS + NestJS)    │
          │   ├── /api/bridge/*      (@NeedLogin + BridgeOwnerGuard)│
          │   └── /openapi/bridge/*  (3-route Key + SystemAccount) │
          └────────────────────────────────────────────────────────┘
```

1. **模板层（Git 仓库内）**：`cloud/`、`daemon/`、`scripts/` 严禁包含 `.spark/meta.json`、`.env`、真实 `app_id`、个人 `open_id`、本机绝对路径或租户域名，由 `scripts/privacy_preflight.sh` 作为提交/发布前硬门禁把关。
2. **个人实例状态层（`~/.config/agent-session-bridge/`）**：目录权限 `0700`，内含 `0600` 的 `.env`（线上地址、最小权限 OpenAPI Key、主机标识、通知配置与 Agent 过滤/路径覆盖）和 `instance.json`（`app_id`、`online_url`、`last_release_id`），彻底位于仓库之外。
3. **部署工作区层（`.bridge-state/miaoda-app/`）**：已被 `.gitignore` 忽略。`scripts/deploy_cloud.sh` 首次通过 `lark-cli apps +init` 拉取你的妙搭实例仓库，后续每次发布仅将干净的 `cloud/` 覆盖同步进去，同时保留 `.spark/` 与 `.git/`，自动推送 `sprint/default` 并触发 `+release-create`。

---

## 2. 运行时数据流与云端模型

### 守护进程主循环（`daemon/core/engine.py`）

- **自适应同步频率**：空闲时每 10s 心跳/快照同步、每 3.5s 拉取指令；有活跃轮次或近 45s 有交互时自动加速至 2.5s 同步、1.2s 拉取指令。
- **快照去重（Snapshot Digest）**：通过 `blake2b` 摘要比对主机 Agent 健康度与顶层会话关键字段，无变化且未超 30s 保底窗口时仅发送轻量心跳。
- **按需与增量消息同步**：仅对被查看或活跃中的会话维护 `TranscriptTailState`（按文件 `inode` + 换行对齐字节 `offset` 增量读取），避免全量扫盘；检测到原子替换（`inode` 变化）或同 `inode` 截断（`size < offset`）时自动重置。
- **流式草稿隔离**：执行中的实时输出写入 `bridge_sessions.streaming_draft_json`，不污染规范化持久化的 `bridge_messages` 表；轮次结束后拉取最终 Transcript 落库并清空草稿。

### PostgreSQL 核心 4 表（`cloud/migrations/`）

| 表名 | 职责 | 关键约束与安全策略 |
| :--- | :--- | :--- |
| `bridge_hosts` | 本机守护进程在线状态、活跃轮次数与多 Agent 健康度 `meta_json` | `UNIQUE(host_id)`；`authenticated` 只读 |
| `bridge_sessions` | 顶层活跃会话元数据、运行状态、通知开关、待处理交互与流式草稿 | `UNIQUE(session_id)`；触发器限制 `authenticated` 仅可更新 `notify_enabled` |
| `bridge_messages` | 按需与增量同步的规范化消息及工具调用摘要 | `UNIQUE(session_id, step_index)` 幂等覆盖；`authenticated` 只读 |
| `bridge_commands` | 手机端下发的异步控制指令队列（`send_prompt` / `cancel_turn` / `load_recent` / `respond_interaction`） | 部分唯一索引防 `load_recent`/`cancel_turn` 并发重复入队；状态机 `pending -> claimed -> running -> done|failed` |

---

## 3. `AgentProvider` 抽象契约与注册表

### 抽象基类（`daemon/providers/base.py`）

每个本地 AI Agent 适配器均继承 `AgentProvider`，屏蔽不同 CLI 的存储格式、二进制探测和子进程协议差异：

- **健康与能力探测**：
  - `health() -> ProviderHealth`：非破坏性探测可执行文件与本地会话目录，返回 `installed`、`ready`、`transport`、`detail` 与 `AgentCapabilities`（`can_send_prompt`、`can_cancel`、`can_stream_draft`、`can_live_sync_desktop`、`can_interact_permission`、`can_interact_multiselect`、`supported_modes`）。
  - 典型降级示例：`CursorProvider` 会验证 `os.path.isfile(os.path.realpath(path))` 与 `os.access(path, os.X_OK)`，当本机仅存在悬空软链且有历史 CLI JSONL 时，如实上报 `installed=True, ready=False, can_send_prompt=False`，允许只读浏览并在远程发指令时 fail-closed 拒绝。
- **会话发现与只读解析**：
  - `list_active_sessions(limit, extra_native_ids)` / `get_session_summary(native_id)`：返回规范化摘要，其中 `_localWorkspace` 为供本机执行校验的真实目录路径（不会上传云端），`workspace` 为脱敏后的展示路径。
  - `read_recent_messages(native_id, limit)` / `read_incremental_messages(native_id, prev_state)`：返回 `(messages, TranscriptTailState, max_raw_step)`。
- **远程执行与生命周期**：
  - `run_prompt(native_id, workspace, prompt_text, mode, command_id, is_pre_cancelled)`：在工作线程池中阻塞执行一轮远程指令，并通过 `on_draft_update` / `on_interaction_change` / `on_turn_tick` 回调实时上报状态。
  - `is_running(native_id)` / `active_count()` / `cancel(native_id)` / `detach_all()`。
  - 可选交互扩展：`resolve_interaction(...)`、`is_observing_waiting(...)`、`ensure_waiting_observer(...)`、`clear_observer_backoff(...)`（默认 fail-closed 返回不支持，由具备实时交互能力的 Provider 如 `AgyProvider` 覆盖）。

### 统一聚合与路由（`daemon/providers/registry.py`）

`ProviderRegistry` 负责：
1. 根据 `BRIDGE_ENABLED_AGENTS`（`auto` 或逗号分隔白名单）加载启用中的 Provider；
2. 对所有 Provider 产出的摘要与消息再次执行中央强制脱敏边界（`sanitize_session_summary` / `sanitize_message_payload`）；
3. 聚合所有已安装 Agent 的活跃会话并按统一优先级排序：`waiting` > `running` > `pinned` > `sourceUpdatedAt DESC`，同时保留用户已开启提醒的 `extra_session_keys`；
4. 按 `<agent>:<native_id>` 做 O(1) 路由分发。

---

## 4. `<agent>:<native_id>` 会话键路由规范

定义在 `daemon/core/models.py`：

- **规范格式**：`<agent_type>:<native_id>`，例如：
  - `agy:11111111-2222-3333-4444-555555555555`
  - `claude:22222222-3333-4444-5555-666666666666`
  - `codex:33333333-4444-5555-6666-777777777777`
  - `cursor:44444444-5555-6666-7777-888888888888`
- **向后兼容**：`parse_session_key()` 遇到历史遗留的裸 UUID（不含 `:`）时自动规范化映射为 `("agy", uuid)`，保障老数据无缝升级。
- **输入边界校验**：
  - `agent_type` 必须命中 `AGENT_TYPE_SET` 白名单；
  - `native_id` 禁止包含 `..`、`/`、`\` 并必须匹配严格正则（各 Provider 内部可进一步收紧为严格 UUID 正则），从根源阻断路径穿越与命令行注入。

---

## 5. 五层安全边界

| 层级 | 防护措施 |
| :--- | :--- |
| **1. 本机文件系统与配置** | `.env` 强制 `0600` + 属主校验 + `O_NOFOLLOW`；systemd `UMask=0077` + `NoNewPrivileges=yes`；Transcript 读取逐段拒绝符号链接与根目录逃逸，使用 `O_NOFOLLOW` 打开并验证 `S_ISREG`；Cursor 严格仅读 CLI `agent-transcripts`，不碰 IDE `state.vscdb`。 |
| **2. 子进程与命令执行** | 剥离全部 `BRIDGE_*` / `ANTIGRAVITY_*` 环境变量；执行模式白名单仅 `accept-edits` / `plan`，严禁传递 `--force` / `--yolo` / 跳过沙箱参数；使用 `--` 隔断用户输入 prompt 与 CLI 选项；`start_new_session=True` 独立进程组管理，`cancel()` / `detach_all()` 完整清理孙进程。 |
| **3. 出站数据与传输层** | 所有摘要、正文、草稿、工具输入/输出与错误消息统一经过 `core.redactor.redact_text` 脱敏和长度截断，`$HOME` 替换为 `~`；`MiaodaBridgeClient` 强制 HTTPS、校验响应大小上限并**拒绝 3xx 重定向**防止 Bearer Token 外泄。 |
| **4. 云端接口与数据库** | OpenAPI 端采用 3 路由最小权限 Key + `BridgeSystemAccountGuard` + `BRIDGE_ALLOWED_HOST_ID` + `ValidationPipe(whitelist, forbidNonWhitelisted)`；用户端采用 `@NeedLogin()` + fail-closed `BridgeOwnerGuard(BRIDGE_ALLOWED_USER_IDS)`；PostgreSQL 开启 RLS 与 `enforce_bridge_sessions_authenticated_update` 触发器。 |
| **5. 仓库发布前门禁** | `scripts/privacy_preflight.sh` 自动扫描禁止入库的实例文件（`.spark/`、`.env`）、真实 `app_id`/`open_id`/`chat_id`、租户域名、个人绝对路径、私钥与 `__pycache__`。 |

---

## 6. 扩展指南：如何新增第 5 个 Agent Provider

假设要新增一个名为 `myagent` 的本地 CLI 适配器，按以下 5 步即可无侵入接入：

### 第 1 步：注册 Agent 类型常量

在 `daemon/core/models.py` 中将新标识加入白名单与展示名称映射：

```python
AGENT_TYPES: tuple[str, ...] = ("agy", "claude", "codex", "cursor", "myagent")
AGENT_DISPLAY_NAMES["myagent"] = "MyAgent"
```

（若云端前端需要专属图标/筛选标签，可同步更新 `cloud/shared/` 与前端会话列表徽章。）

### 第 2 步：创建 `daemon/providers/myagent/` 模块

推荐遵循与 `cursor/` 一致的三文件职责拆分：

- `store.py`：只读会话发现与增量 JSONL/日志解析。必须做到：
  - 严格校验 `native_id` 并拒绝路径穿越与符号链接（`O_NOFOLLOW` + `is_relative_to(root)`）；
  - 分配跨全量/增量读取稳定一致的 `stepIndex`（与 `bridge_messages (session_id, step_index)` 唯一索引对齐）；
  - 处理同 `inode` 截断与原子替换重置；
  - 所有标题、工作区、预览、正文与工具内容均通过 `core.redactor.redact_text` 脱敏。
- `executor.py`：可执行文件探测与子进程执行器。必须做到：
  - 校验 `os.path.isfile(os.path.realpath(path))` 与 `os.access(path, os.X_OK)`，拒绝悬空软链；
  - 剥离 `BRIDGE_*` / `ANTIGRAVITY_*` 环境变量；
  - 严格模式白名单（`ALLOWED_MODES`），绝不追加跳过权限/沙箱的高危 flag；
  - `start_new_session=True` + 后台 stderr 排空线程 + 实时 `on_draft_update` 节流推送 + 进程组级 `cancel()` / `detach_all()`。
- `provider.py`：实现 `MyAgentProvider(AgentProvider)`，将内部 `native_id` 统一包装为 `make_session_key("myagent", native_id)` 并如实声明 `AgentCapabilities` 与 `ProviderHealth`。
- `__init__.py`：导出 `MyAgentProvider`。

### 第 3 步：在守护进程引擎挂载

在 `daemon/core/engine.py` 中：
1. 将可选路径覆盖变量（如 `BRIDGE_MYAGENT_BIN`）加入 `ALLOWED_ENV_KEYS`；
2. 在 `main()` 中读取该配置并传入 `agent_bins`；
3. 在 `SessionBridgeDaemon.__init__()` 中实例化 `MyAgentProvider(...)` 并加入 `providers` 列表。

### 第 4 步：编写离线可重复单元测试

在 `daemon/tests/test_myagent_provider.py` 中使用临时目录与本地假 CLI 脚本覆盖：
- 会话发现、消息/工具解析与密钥脱敏；
- 符号链接与路径穿越拒绝；
- 增量 tailing、半行缓冲与同 `inode` 截断重置；
- 悬空软链/缺失 CLI 时的 `health()` 降级与 `run_prompt()` fail-closed；
- 严格模式白名单、环境变量剥离、流式草稿回调以及 `cancel()` 进程组回收。

### 第 5 步：运行验证与隐私门禁

```bash
PYTHONDONTWRITEBYTECODE=1 python3 -m unittest daemon/tests/test_myagent_provider.py -v
./scripts/privacy_preflight.sh
```
