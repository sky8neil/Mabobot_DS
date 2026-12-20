# 03 · 用 Hermes 替换 Codex：改造方案（读法 A · Win11 原生 · 无 WSL）

已定决策：**D1** 保留 Windows 微信、只换引擎；**D2** Hermes 原生跑 Win11、不部署 WSL；**D3** 模型走 Hermes 自定义配置（不迁 ChatGPT 订阅）；**D4** skills 不迁数据只保留能力；**D5** Codex 内置生图渠道不留。读法 B（连 Windows 一起去掉）已否决，不再展开。

---

## 1. 目标架构

```text
Win11（原生，无 WSL）
├─ wx_bot.py + mabowx ─────────── 微信收发（保留，UIA）
├─ app/ + web/（FastAPI :8888）─── 宿主：策略/队列/工具/回执/控制台（保留）
│    └─ EngineAdapter[hermes] ─── 新增，HTTP 客户端 + SSE
│          │  回环 + API_SERVER_KEY
│          ▼
└─ Hermes Gateway（api_server 平台，默认 :8642）  ←── 替代 Codex app-server
     ├─ 安装位置 %LOCALAPPDATA%\hermes（自带 uv / Python 3.11 / Node / ripgrep / ffmpeg / MinGit）
     ├─ 常驻方式：Windows 计划任务（pythonw.exe -m hermes_cli.main gateway …）
     ├─ 会话：session_id（state.db，SQLite）
     ├─ 工具：只开 MCP（Mabobot 起的宿主 MCP server）+ 白名单
     └─ 模型：config.yaml 的 model.* / model_routes（你的自定义配置）
```

**Hermes 在 Windows 原生的事实（已从源码/README 核实）**

- 安装：PowerShell `iex (irm https://hermes-agent.nousresearch.com/install.ps1)`；装到 `%LOCALAPPDATA%\hermes`，与 Mabobot 的 `.venv` 互不相干；自带 MinGit，Hermes 的 shell 命令走 bundled Git Bash。
- 常驻：`hermes gateway install` 在 Windows 上落 **Windows 计划任务**（`pythonw.exe -m hermes_cli.main gateway`）。
- 需注意的 Windows 坑：`config.yaml` 不能带 UTF-8 BOM；`execute_code` 沙箱子进程曾因缺 `SYSTEMROOT` 报 `WinError 10106`（已修）；测试脚本是 POSIX 的。我们自己不看 `execute_code`，但前两条要写进部署文档。

**建议的 `config.yaml` 关键项（草案，待验证后定稿）**

```yaml
model:                      # D3：自定义模型
  default: <你的模型>
  provider: custom
  base_url: <你的网关>
  api_key: <走 .env>
  # 需要多模型路由时用 model_routes，Mabobot 按请求的 model 字段选中

mcp_servers:
  mabobot:                  # 宿主工具入口
    command: <project venv python>
    args: [scripts/hermes/mcp_server.py]
    timeout: 300

platform_toolsets:
  api_server: [mabobot]     # MCP server 名（别写 mcp）：只给宿主 MCP，不给 terminal/file/browser/memory/delegation

approvals:
  mode: off                 # 无内置危险工具，权限已收口到 MCP 侧
```

---

## 2. Hermes 侧可用接口（源码已确认）

| 能力 | 接口 | 出处 |
| --- | --- | --- |
| 建/查/改/删会话 | `POST/GET/PATCH/DELETE /api/sessions`，`GET /api/sessions/{id}/messages`，`POST /api/sessions/{id}/fork` | `gateway/platforms/api_server.py` 11–16 行 |
| 一轮对话 | `POST /api/sessions/{id}/chat`（同步）、`/chat/stream`（SSE） | 同上 |
| 长任务 | `POST /v1/runs`（202 + run_id）、`GET /v1/runs/{id}/events`（SSE）、`/stop`、`/approval` | 同上 |
| 每轮系统指令 | 请求体 `system_message` / `instructions` → `ephemeral_system_prompt` | `_handle_session_chat` 1888 行 |
| 会话键 / 记忆作用域 | 请求头 `X-Hermes-Session-Id`、`X-Hermes-Session-Key` | `_create_agent` 1245 行注释 |
| 每请求选模型 | `model_routes` + 请求 `model` 字段 → `route` 覆盖本次 agent | `_run_agent(route=…)` 4032 行 |
| 流式事件 | `assistant.delta`、`tool.started/completed/failed`、`tool.progress`、`run.started`、`assistant.completed` | `_handle_session_chat_stream` 1911+ |
| 工具来源 | `mcp_servers`（stdio：`command`/`args`/`env`；HTTP：`url`/`headers`），注册名 `mcp_<server>_<tool>` | `native-mcp` skill |
| 工具集开关 | `platform_toolsets.<platform>`（**平台级全局**，不能按请求收窄） | `hermes_cli/tools_config.py:1413` |
| Skills | `$HERMES_HOME/skills`、`hermes skills list/install/config/uninstall`、会话内 `/skill` | CLI 参考 |
| 审批 | `approvals.mode: manual|smart|off`，gateway `/approve`，api_server `/v1/runs/{id}/approval` | skill + api_server 注释 |
| 账号/模型 | `hermes auth`（凭据池）、`hermes model`、`hermes config set model.*`、profiles | CLI 参考 |
| 定时 | `hermes cron`（**本方案不用**） | skill 文档 |
| 版本 | `hermes update` / `hermes --version` / `hermes doctor` | CLI 参考 |

---

## 3. 机制映射表（Codex → Hermes，按决策修订）

| # | 现行机制 | Hermes 对应 | 差距 / 必须做的改造 |
| --- | --- | --- | --- |
| 1 | `codex app-server` stdio JSON-RPC | Gateway `api_server` HTTP（SSE） | 新建 `HermesAdapter`（HTTP + SSE + run 生命周期）；`engine_adapters.create_adapter` 注册 `hermes` |
| 2 | 每聊天一条 thread + `CodexThreadStateStore` | Hermes `session_id`（state.db） | 新建 chat→session 映射表（复用同一 SQLite）；处理压缩触发 **session 轮换**（响应里的 `session_id` 可能变，需回写） |
| 3 | 动态工具（12 组，server request 回调宿主） | MCP 工具（宿主 MCP server，Hermes 作客户端） | **核心改造**，见 §4.1 |
| 4 | 按聊天工具授权（`codex_access_service`） | Hermes 无按请求工具过滤 | **核心改造**，见 §4.1（每轮令牌 + 服务端反查） |
| 5 | 隔离工作区 `workspace__*`（`restricted_executor`，**原在 WSL 里跑**） | Hermes `terminal` 工具（必须关闭） | **无 WSL 后要重新定沙箱**，见 §5 第 1 项 |
| 6 | 权限 Profile 注入 + 回读校验 | Hermes 无等价物 | 权限语义改为「MCP 工具自查 + 关内置工具 + 沙箱」；`codex_permission_*` 三文件退役 |
| 7 | 会话记忆禁用（`features.memories=false`） | Hermes `memory` 工具集 / `memory_enabled` | 必须在 `platform_toolsets.api_server` 关闭（profile 级全局，跨群会串） |
| 8 | 逐 turn 用量段、上下文剩余 %、计费来源 | `/chat`、`/chat/stream` 末尾 `usage{input,output,total}` | 粒度变粗（无分段时间线 / 无上下文剩余）；`engine_telemetry`、`llm_manager` 适配并如实标注精度 |
| 9 | 取消（`_interrupt_turn`）、未知结果不重放 | `POST /v1/runs/{id}/stop` | 可用；把「已派发未确认=未知」的账本规则接到 run 状态机 |
| 10 | direct 无工具单次生成（`codex_direct`） | 待验证（空 toolsets 的 `hermes chat -q`），或直接用 `APIAdapter` 调模型 | **待验证**；偏推荐 `APIAdapter`（更便宜、无 agent 开销） |
| 11 | ChatGPT OAuth（`codex_oauth_service`） | **D3：不用**，改 `model.*` 自定义 provider/base_url/api_key | `codex_oauth_service` 退役；Profile 表单重做成「模型 + provider + base_url + key」 |
| 12 | Codex 内置生图（`images` native 模式） | **D5：不留** | `image_mode=native` 分支、`imagegen` 技能、相关提示词一并退役；`images` 只走 API 渠道 |
| 13 | Codex Skills（`CODEX_HOME/skills`） | Hermes skills（`$HERMES_HOME/skills`） | 能力（非数据）重建：`codex_skill_service` 搬成 Windows 原生 `hermes_skill_service`；管理脚本里的 `fcntl` 锁不能用了，要换 Windows 文件锁 |
| 14 | 升级/版本监控（`codex_upgrade_service`） | `hermes --version` / `hermes update` | 简化成版本探针 + 手动升级（pin 版本） |
| 15 | 终端（ttyd + tmux，**原在 WSL 里**） | 无 WSL 后 **ttyd/tmux 不可用** | 见 §5 第 2 项（建议删除终端页，或保留 WSL 专供终端） |
| 16 | 多 Profile（`CODEX_HOME`） | Hermes profiles（`~/.hermes/profiles/<name>`）或 `model_routes` | 一个 profile 一个 gateway 实例（各自端口）比较重；建议先单实例 + `model_routes` |
| 17 | 计划任务（宿主 `scheduled_tasks` + `schedules.manage`） | 可继续宿主；Hermes `cron` **不用** | 保留宿主：要写微信、要按聊天权限、要回执 |
| 18 | 审批（on-request + auto_review） | `approvals.mode: off` | 审批点转移到 MCP 工具自身（`wx_browser` 出站、`workspace__execute` 网络） |
| 19 | 备份三代际（`mabowx-v2-engines-v1`） | 增加 hermes profile / skills / config.yaml | `backup_service` 清单调整；`backup_codex_profiles` 的 wslpath 逻辑退役 |

---

## 4. 三个硬骨头（不变，细节见原分析）

### 4.1 动态工具 → MCP，且必须保住「按聊天鉴权」

现状：Codex 每次调工具都是宿主「服务端请求」，宿主天然知道哪个聊天、哪一轮。Hermes 侧 `mcp_servers` 是进程级静态配置，**MCP 调用不携带 Hermes 的 session/platform 上下文**（`tools/mcp_tool.py` 只在 elicitation 时重放 contextvars；stdio 服务端长驻、env 固定）。

推荐做法：**每轮一次性能力令牌**。
- 宿主每轮生成 `turn_token = HMAC(chat_id, turn_id, 到期时间)`，写进 `system_message`（ephemeral system prompt），要求每次工具调用都带。
- MCP server 校验令牌 → 反查 chat_id → 走现有 `codex_access_service` 判权限、记审计。
- 令牌单轮有效、用后即弃、session 内轮换，服务端记已用集合。
- 备选：每聊天一个 Hermes 实例（强隔离，代价大）；不推荐用 `hermes mcp serve`（方向相反）。

连带改动：`engine_tools.tool_catalog()` 的工具名会被 Hermes 加前缀（`mcp_mabobot_*`）；`history.read_attachment` 的图片要改成 MCP `ImageContent`；`schedules` 依赖的「本轮是否定时轮」上下文需由令牌携带；原先「本轮可撤销」（turn 上下文）在 MCP 下靠令牌到期 + 会话重置。

### 4.2 关闭 Hermes 自带工具，把权限收口回宿主

- `platform_toolsets.api_server` 只留 `mabobot`（MCP 工具注册在 toolset `mcp-<server>`，别名即 server 名，`[mcp]` 是无效名，tools/list 会是空的）：不给 `terminal`/`file`/`code_execution`/`browser`/`memory`/`delegation`/`cronjob`。Hermes 的本地终端是 Windows 账户全权限（走 bundled Git Bash），会绕过宿主隔离。
- 关闭记忆：Hermes 记忆是 profile 级，会跨聊天串数据。
- 只开 `api_server` 平台适配器，别开 Telegram/Discord/weixin（避免双通道）。
- `security.redact_secrets` 保持开启。

### 4.3 toolsets 是平台级全局 → 用实例或令牌分层

需要不同工具组合时起第二个 profile/gateway（不同端口），宿主按聊天路由；细粒度仍靠 §4.1 令牌。

---

## 5. 无 WSL 之后的遗留依赖（**Q1–Q3，需你拍板**）

Codex 走了之后，仓库里还有三处 WSL 依赖：

| # | 依赖 | 现在怎么用 | 不用 WSL 的选项 |
| --- | --- | --- | --- |
| 1 | `workspace__execute/read_file/write_file/export` + `RestrictedExecutor` | 每聊天独立 workspace，**在 WSL/Linux 里跑**：禁符号链接、128 MiB 上限、超时、可取消、公网走受控代理、不转发宿主 socket | ① 保留 WSL 只做沙箱 ~~（原建议）~~ ② 换 Docker Desktop 容器 ③ 取消 `workspace__*` ④ **SSH 到宿主机 8c12g 执行（已定，见 12 号）** |
| 2 | 终端（`terminal_service`：ttyd ≥1.7 + tmux） | 在 WSL 发行版里起会话，最多 4 个，Tailscale 可访问 | ① 删除终端页（管理员的 Codex CLI 入口随 D3 也没了）② 保留 WSL 专供终端 ③ 另做 Windows ConPTY 版（要新写） |
| 3 | `last30days` 技能（早间新闻任务） | 技能装在 `~/.codex/mabobot-profiles/<p>/skills/last30days`（WSL home）；`run_last30days.py` 有 `_WINDOWS` 分支可原生跑，但 `bird.py` 未验证 Windows | ① 迁到 Hermes skills 目录 + 本机原生跑并实测 ② 先关掉早间新闻任务 ③ 保留 WSL 跑它 |

其余 WSL 依赖（`file_tools_runtime` 探针、`codex_skill_service`、`backup_*` 的 `wslpath`、`wsl_probe_guard`、`shared_chrome_runtime` 的 `wslpath` 分支）随 Codex 一起退役或改成 Windows 原生路径。

**已定（2026-12-19）**：Win11 的 WSL 已彻底禁用/删除，**「保留 WSL 只做沙箱」（原建议 ①）作废**。
- **Q1 → SSH 到宿主机**：`workspace__*` 的执行端搬到 8c12g，Win11 用 `ssh -T` 拉 worker，宿主机跑 bwrap；C 盘 cifs 挂载。设计与验收见 [12 号](12-方案-无WSL下的workspace执行-SSH到宿主机.md)。
- **Q2 → ① 去掉终端页**（不变；Hermes 下 `terminal_service` 只认 codex/opencode，直接判无效）。
- **Q3 → ① 迁到 Hermes skills 后本机原生跑**（不变；`bird.py` 仍需实测）。

---

## 6. 改造清单

### P0 —— 打通一条链路（1 个聊天的回复 + 1 个工具）

| 动作 | 位置 |
| --- | --- |
| 新增 `HermesAdapter`（`start/is_alive/stop/cancel/execute`）：`ExecutionRequest → /api/sessions/{id}/chat/stream` | 新 `app/services/hermes_adapter.py`；`engine_adapters.py:439` 分发 |
| `ENGINES` 加 `hermes`；`MABOBOT_ENABLED_ENGINES` 解析 | `engine_deployment.py` |
| chat→session 映射（沿用 SQLite/rotation 思路，处理 session 轮换回写） | 新 `hermes_session_store.py` 或扩 `engine_session_store.py` |
| 宿主 MCP server（stdio 起步），桥接 `engine_tools.tool_catalog()` 现有分发 | 新 `app/services/hermes_mcp_server.py` + `scripts/hermes/mcp_server.py` |
| 每轮令牌签发/校验；`system_message` 拼令牌与工具约定 | 回复组装处 + MCP server |
| Hermes 安装脚本：`install.ps1` → `config.yaml`（`mcp_servers`、`platform_toolsets.api_server: [mcp]`、`model.*` 自定义、api_server 端口/密钥）→ `hermes gateway install`（计划任务） | `scripts/` + 启动器新增环境检查 |
| 用量/统计改读 Hermes `usage`（并标注精度下降） | `engine_telemetry.py`、`llm_manager.py` |
| 控制台「AI 运行中心」加 Hermes 引擎与 Profile 表单（模型/provider/base_url/key，**不再有 OAuth**） | `web/assets/js/engine_center.js`、`codex_center.js`、端点 |

### P1 —— 补齐能力面

| 动作 | 位置 |
| --- | --- |
| `images`（仅 API 渠道）/ `wx_lens` / `wx_browser` / `news` / `wechat.mention_reply` 逐个过 MCP 形态（含图片 content block） | 各 `codex_*_tool.py` |
| `music`/`video`/`media` 创作、`work`/`artifacts` 交付回执 | `creation/tools.py`、`codex_delivery.py` |
| 取消/超时/未知结果语义接 `/v1/runs/{id}/stop` | `hermes_adapter.py`、`codex_job_manager.py` |
| 系统提示改造：Codex code-mode 写法 → MCP 工具 + 令牌；删除内置生图相关段落 | `assistant/prompt_*`、`capabilities.py`、`codex_delivery.py` 提示块 |
| Skills 管理面重建（Windows 原生，无 `fcntl`；能力清单见 01 §7） | 新 `hermes_skill_service.py`、`codex_skills.js` 重做 |
| 聊天测试台走 Hermes adapter | `chat_test_lab.py` |

### P2 —— 运维与迁移

| 动作 | 位置 |
| --- | --- |
| 退役清单：`codex_app_server`/`codex_oauth_service`/`codex_proxy`/`codex_upgrade_service`/`codex_skill_service`/`backup_codex_profiles` 等；`codex` 引擎先默认关闭再删 | `app/services/codex_*`、`scripts/file_tools/*` |
| 沙箱（D12，SSH 到宿主机）：`worker_command()` 的 nt 分支改走 `ssh`、新增 `_as_executor_path()`、宿主侧 `mabobot-worker` 账号 + cifs 挂载 `/mnt/win11` | `restricted_executor.py`、`file_tools_runtime.py`、`opencode_wsl.py`、见 [12 号](12-方案-无WSL下的workspace执行-SSH到宿主机.md) |
| 版本/健康探测：`hermes --version` + gateway `/health` | `engine_probe.py`、`engine_recovery.py` |
| 备份：引擎配置迁移包加入 hermes profile 概要 + skills 清单 | `backup_service.py` |
| 迁移脚本：Codex Profile 的模型配置 → Hermes `model_routes`；chat 映射重建 | 新 `scripts/migrate_to_hermes.py` |

### 粗估（单人，含自测）

| 阶段 | 估工 |
| --- | --- |
| P0 | 4–6 人日 |
| P1 | 6–9 人日 |
| P2 | 4–6 人日（无 WSL 后少了 Codex 备份/终端改造，但多了沙箱决策） |
| 合计 | **14–21 人日** |

---

## 7. 待验证项

| # | 问题 | 验证方法 | 不成立的后果 |
| --- | --- | --- | --- |
| 1 | api_server 能否按请求限制工具 | 已确认 toolsets 来自 `platform_toolsets`（全局）；确认请求体无额外字段生效 | 只能「多实例 + 令牌」 |
| 2 | 无工具单次生成走什么路 | 试空 toolsets 的 `hermes chat -q`；或直接用 `APIAdapter` | 直接文本任务改走 `APIAdapter`（可接受） |
| 3 | MCP 工具调用能否携带聊天身份 | 已确认 `mcp_servers` 无动态头/无 session 注入；验 `X-Hermes-Session-Key` 是否透传 HTTP MCP | 只能用令牌方案 |
| 4 | 流式事件里工具入参/结果是否够做回执 | 跑一次带工具调用的 `/chat/stream`，看 `tool.started/completed` 的 `args`/`preview` | 审计与回执要从 Hermes 日志/SQLite 补取 |
| 5 | Hermes 原生 Windows 的 gateway 常驻（计划任务）是否稳 | Win11 装最小实例，跑 24h + 重启自启 | 回退到 WSL 部署（违背 D2，需要重新讨论） |
| 6 | Hermes skills 的生效时机 | 改 `$HERMES_HOME/skills` 后是否需要新会话/重启 gateway | 管理面「启停立即生效」要求要放宽（R-S4） |
| 7 | 无 WSL 沙箱方案（Q1）落地成本 | ~~保留 WSL 只跑 `RestrictedExecutor` 是否可接受~~ → **已定 D12：SSH 到宿主机**（见 12 号） | 实测 cifs / bwrap / ssh 三件事（12 号 §7）；不行则退 Docker 或砍 `workspace__*` |
| 8 | `bird.py`（last30days）能否 Windows 原生 | 迁 skill 到 Hermes 目录后跑一次 `news.research` | 早间新闻任务停用或留 WSL |

---

## 8. 验收方式

1. 契约测试：宿主 ↔ Hermes gateway（sessions / chat / stream / runs / stop / approval）6 条；MCP 令牌正反例（过期、跨聊天、重放、无令牌）。
2. 工具面回归：01 §8 的 9 个端到端场景逐个跑（场景 5 只跑 API 渠道、场景 9 按 Q2 决定），比对「工具调用序列 + 回执」与 Codex 时期一致（允许工具名变化）。
3. 权限回归：未授权聊天调用被禁工具必须拒绝且不落盘；关掉 Hermes 内置 terminal 后 `workspace__execute`（或所选沙箱方案）是唯一执行路径。
4. 并跑灰度：`engine_routing` 按聊天切 `codex`/`hermes`，同群对比一周输出质量与成本，再全量切换。
