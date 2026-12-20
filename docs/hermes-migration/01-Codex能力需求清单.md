# 01 · Codex 在本项目里能做的事（需求清单）

本文是重构的需求基线：把 Mabobot 现在**委托给 Codex** 的能力逐条列清。每条给出「用户看到什么 / 谁在实现 / 依赖什么 / 重构后必须仍然成立的验收点」。
不包含微信收发本身（`mabowx` + `wx_bot.py`）与插件体系。

> 依据：`README.md`、`docs/ASSISTANT_CAPABILITIES.md`、`docs/CODEX_PROFILE_ARCHITECTURE.md`、`docs/AI_ENGINES.md`、`docs/TERMINAL.md`、`docs/SCHEDULED_TASKS.md`，以及 `app/services/codex_*.py`、`app/history/tools.py`、`app/services/creation/tools.py`、`app/services/engine_*.py`。

---

## 1. 角色定位：Codex 是「带工具的推理执行器」

```text
微信消息 → wx_bot/mabowx（Windows，UIA）
        → 事件总线 / 聊天策略 / 角色
        → 助手任务队列 assistant/task_supervisor
        → 引擎路由 engine_routing（选 codex / opencode / antigravity / api 与 Profile）
        → EngineAdapter（codex_app_server）
        → codex app-server --listen stdio://  ⇄ JSON-RPC
             ↑ 宿主注入动态工具（12 组），由宿主执行并鉴权
        → 最终回复 → engine_reply_gateway → 微信分条 + 附件
```

三件事要分清（重构时不要混）：

| 层 | 归属 | 说明 |
| --- | --- | --- |
| 模型推理 + 工具编排 | **Codex（本次要换掉）** | 长驻 app-server，多轮、工具调用、会话续跑 |
| 工具实现 + 鉴权 | 宿主 `app/`（保留） | 聊天档案、图片、音乐、计划任务、微信 @、文件交付 |
| 消息通道与调度 | 宿主（保留） | 事件总线、队列、限流、计划任务 cron、回执 |

---

## 2. 引擎与账号层

| 项 | 现在的行为 | 代码 |
| --- | --- | --- |
| 多账号 Profile | 每个受管 Profile 有独立 `CODEX_HOME`（config.toml、认证、skills、模型目录）；启动包装脚本按 Profile 选账号，不切换全局默认 | `codex_profile_service.py`(633) |
| 认证方式 | ChatGPT OAuth 登录（含二维码/取消/登出），或第三方 Responses 兼容接口（含 Google Gemini）。**D3：不迁订阅，重构后只用自定义模型配置** | `codex_oauth_service.py`(506) |
| 模型与推理档位 | Profile 级默认模型、`reasoning_effort`、上下文窗口、`fast_mode`、`supports_web_search`、`service_tier`；单次请求可覆盖 | `ai_profiles.py` 路由、`engine_routing.MODEL_PARAMETERS` |
| 能力验证 | Profile/模型/档位需「单连接严格验证」后才标记可用；验证记录独立于安装成功 | `engine_capabilities` 表、`/api/engines/profiles/{id}/test` |
| 模型目录 | 按供应商拉取模型列表（Gemini 等） | `/api/engines/{profile_id}/models` |
| 版本升级/回退 | 检测 Codex 新版本、可升级/回退、保留旧发布。**D3 后此层随 Codex 退役，改为 Hermes 版本探针** | `codex_upgrade_service.py`(787)、`codex_update_monitor.py` |
| 健康探测与恢复 | 启动前探测、失败快照、恢复熔断（`recovery_hold`）、`MABOBOT_ENABLED_ENGINES` 开关 | `engine_probe.py`、`engine_recovery.py`、`engine_deployment.py` |

**验收点**：至少两个账号 Profile 并存且互不串号；单个 Profile 失效不得影响其它 Profile；切换 Profile 不自动提升聊天权限。

---

## 3. 会话与执行层（Codex app-server 的核心职责）

| 机制 | 现在的行为 | 代码 |
| --- | --- | --- |
| 长驻进程 | `<codex> app-server --listen stdio://`，附加权限配置、`features.memories=false` | `codex_app_server._command()` |
| 会话（thread） | 每个聊天一条 thread，可 resume；启动/续跑前后校验权限配置回读值（sandbox 类型、approvalPolicy、profile id、workspace roots） | `_start_thread/_resume_thread/_verify_thread_permissions` |
| 会话状态 | SQLite 持久化 chat→thread 映射，支持手动/紧凑触发轮换（rotation） | `CodexThreadStateStore`(663–788) |
| 流式 | item 通知 → 增量文本 delta、工具事件、图片附件登记 | `_handle_notification`(2041)、`_plan_message_delta` |
| 动态工具 | Codex 发 `server request`，宿主本地执行后回传结果；按 turn 绑定上下文，带权限过滤 | `_execute_dynamic_tool_request`(1429)、`_activate_dynamic_tool_context` |
| 用量 | 逐 turn 用量段、上下文剩余百分比、计费来源（engine_reported/unknown/estimated） | `_measured_usage_segments`、`engine_telemetry.py` |
| 取消/中断 | `_interrupt_turn`；取消≠上游已停止；断线/超时结果记「未知」不自动重放 | `codex_job_manager.py`(415) |
| 并发与排队 | 交互池 / 批处理池、聊级锁、任务监督 | `codex_job_manager.py`、`assistant/task_supervisor.py`(964) |
| direct 模式（无工具） | 同一引擎的「单次生成」路径：独立线程 + HTTP 出站校验 + 逐次校验「规则/原文/模型参数/无工具约定」，用于纯文本回复 | `codex_direct.py`(640)、`codex_direct_runtime.py` |
| 模型路由 | 版本化配置（revision + 期望版本冲突检测）、默认引擎、聊天级覆盖、主备候选、逐任务处理方式；`enabled` 默认关闭 | `engine_routing.py`、`engine_adapters.create_adapter` |

**验收点**：同一聊天连续多轮能记住上下文；进程崩溃后会话可恢复；取消后状态明确且不重复发送；用量与计费来源可查。

---

## 4. 工具面：12 组宿主工具（Codex 调用、Mabobot 执行）

| 命名空间 | 工具 | 用途 | 定义位置 |
| --- | --- | --- | --- |
| `history` | `files` `people` `add_alias` `merge_member` `research` `search` `range` `read` `read_attachment` | 当前聊天的档案检索；把该聊天的 archive.sqlite3/members.json 摊到隔离工作区做统计；看原图 | `app/history/tools.py` |
| `research`/`news` | 联网检索（`news` + `research`） | 公开检索、资讯查询；受 `online_research` 与计划任务上下文限制 | `codex_news_tool.py`(139) |
| `wx_browser` | `open` `fetch_json_pages` `render_html` `download` | 浏览器打开/渲染/下载；走宿主校验过的浏览器代理 | `codex_browser_tool.py`(1542)、`codex_browser_proxy.py` |
| `wx_lens` | `search` `read` | Google Lens 图片出处检索（受 `lens_management` 开关控制） | `codex_lens_tool.py`(372) |
| `images` | `generate` `read` `recent` `export` `avatars` `compose_gif` `capabilities` `select_mode` | 生图/改图/合 GIF/头像；注入模式随 `image_mode`（Codex 内置生图 / API 渠道）。**D5：内置生图渠道不留，重构后只有 API 渠道** | `codex_image_tool.py`(756) |
| `music` `video` `media` | 创作服务：Flow Music 作曲、Flow 做 MV、本地剪辑/合成 | `creation/tools.py`、`creation/`、`docs/MUSIC_VIDEO.md` |
| `work` | `list` `get` `prepare_redelivery` | 历史作品与续作/补发（不带版本号时要求确认） | `codex_work_tool.py` |
| `artifacts` | `list` | 本轮可交付文件；返回 `delivery_refs` 供 `_mabobot_files` 选择 | `codex_delivery.py`(426) |
| `schedules` | `manage` | 在聊天里读写计划任务（仅交互轮、未排除时可用） | `codex_schedule_tool.py` |
| `wechat` | `mention_reply` | 首段带真实微信 @；定位不到唯一成员就取消发送，不降级为文字 @ | `codex_mention_tool.py` |
| `advisor` | `plan` | 请 Gemini 独立出方案（默认关闭，按聊天勾选） | `advisor.py` |
| 内置（宿主补充） | `diagnostics__ping` `search__web` `workspace__execute` `workspace__read_file` `workspace__write_file` `workspace__export` | 能力探针、纯检索、每聊天隔离工作区（**执行端在宿主机 8c12g，SSH 网关 + bwrap**，见 §5.1 与 [12](12-方案-无WSL下的workspace执行-SSH到宿主机.md)；受代理与配额限制） | `engine_tools.tool_catalog()`、`restricted_executor.py` |

**验收点**：工具可发现（catalog 带 JSON Schema）、按权限过滤、每轮可撤销、结果可审计（步骤 + 回执）。

---

## 5. 权限与隔离（宿主所有权，Codex 不得绕过）

| 层 | 现在的做法 |
| --- | --- |
| 聊天级工具授权 | `codex_access_service.for_chat()` 读取管理员保存的聊天访问策略，构造允许工具集（能力中心 8 类开关：对话、人物档案、联网、方案策划、分析、图片、音乐视频、续作交付） |
| Codex 自身权限 Profile | `mabobot-chat-isolated`（隔离读写根 + approvalPolicy + 公网代理校验）+ `danger-full-access`（仅管理员终端）；启动时以 `-c` 注入，回读校验不一致即拒绝运行 |
| 工作区隔离 | 每聊天独立 workspace，`RestrictedExecutor`：禁止符号链接、大小上限 128 MiB、超时、可取消、公网访问走受控代理、不转发宿主 socket。**执行端：原在 WSL，D2 后本机无 WSL → 改到宿主机 8c12g，经 SSH 拉 worker（bwrap），见 §5.1** |
| 出站校验 | `codex_proxy/client.py` 对明文/私网/凭据做检查；direct 模式逐次校验 |
| 审批 | `on-request` + `approvalsReviewer=auto_review`；管理器仅放行宿主已声明的工具 |
| 记忆开关 | 强制 `features.memories=false`、`features.external_agent_memory_import=false`（聊天记忆由宿主档案负责，不让引擎自己攒） |

### 5.1 工作区隔离的落点（无 WSL 后 · 已定）

D2 已定 Win11 原生、不部署 WSL，且 2026-12-19 已把 WSL 两个功能禁用、`wsl.exe`/`wslapi.dll` 改名、`lxss` 删掉。`workspace__*` 的执行端改到**宿主机 8c12g**：Win11 用 `ssh -T` 拉起同一个 `opencode_worker.py`，宿主机跑 `RestrictedExecutor`（bwrap），Win11 的 C 盘经 cifs 挂到宿主机。设计全文见 [12](12-方案-无WSL下的workspace执行-SSH到宿主机.md)。

| 需求条目 | 内容 |
| --- | --- |
| **R-W1** | 聊天里 `workspace__execute` 能跑 `python3`、能读 `history__files` 摊出的目录，并能 `workspace__export` 出文件（既有端到端场景仍成立） |
| **R-W2** | 越界 / 符号链接被拒（`outside workspace`、`unsafe_workspace`）；写入只能落在 workspace 内 |
| **R-W3** | 128 MiB 配额、20 s 超时、取消（取消后不残留进程） |
| **R-W4** | 未授权聊天调用被拒（权限体系不变） |
| **R-W5** | 执行端不可用（ssh 不通 / bwrap 缺失 / 挂载丢失）时返回明确错误，不悬挂、不落半成品 |
| **R-W6** | `mabobot-worker` 除 worker 命令外什么也做不了：不能登 shell、不能读宿主其他文件、不能端口转发 |
| **R-W7** | 关闭该能力（`MABOBOT_WORKSPACE_EXEC=none`）时 `workspace__*` 从工具目录消失或返回固定文案，聊天其余能力不受影响 |

> **接受的安全降级**：SSH 方案的隔离强度低于「在 WSL 里跑」——bwrap 是进程级命名空间（不是 VM），且 worker 账号与宿主其他服务同机。这一点在 D12 里记明。

---

## 6. 运维面：终端、Skills、控制台

| 能力 | 现在的行为 | 代码 |
| --- | --- | --- |
| 网页终端 | ttyd ≥1.7 + tmux，按引擎/Profile 开会话，最多 4 个；同源代理 + Tailscale Serve 入口校验；不把 ttyd 口令下发浏览器。**已定 Q2：删终端页**（无 WSL 后 ttyd/tmux 这两个 POSIX 程序也不可用）。**→ 已于 2026-12-19 删除（P5，见 [14](14-实施记录-P5-终端页退役.md)）：`/api/terminal/*`、`terminal_service`、前端页与 `manage_terminal.py` 全删，`terminal_access.py` 保留** | ~~`terminal_service.py`、`web/assets/js/terminal.js`~~、`docs/TERMINAL.md` |
| Codex 完整访问 | 终端可选 `full_access`（同宿主账户系统权限）；OpenCode 不适用。**随终端页 + D3 一并退役（已删）** | 同上 |
| Codex Skills | Profile-local `skills/` 的列出/新建/安装（GitHub）/启停/回收站/恢复 | `codex_skill_service.py`、`/api/codex/profiles/{id}/skills*`、`codex_skills.js` |
| 控制台页面 | AI 运行中心（Profile/模型卡/路由）、权限中心、能力中心、终端、调用记录与用量 | `web/assets/js/codex_center.js` `engine_center.js` `codex_permissions.js` `terminal.js` |
| 聊天测试台 | 隔离模拟一轮对话（模拟引擎、不发微信、不计新付费策划） | `chat_test_lab.py`、`chat_test_tools.py` |
| 备份 | 三类：应用状态/完整迁移、引擎配置迁移包（`mabowx-v2-engines-v1`）、原 Codex 受管账号备份 | `backup_service.py`、`backup_codex_profiles.py` |

---

## 7. Codex Skills（技能）—— 功能清单与需求

Skills 是「写进模型可读文档里的做法」，Codex 只先读所有 Skill 的 `name` + `description`，命中任务后再加载完整 `SKILL.md`。**它不属于工具，也不属于模型；它是可编辑、可安装、可启停的运行时资产**，所以换引擎后必须重建这套管理面。

### 7.1 现在的能力（管理面，`docs/CODEX_SKILL_MANAGEMENT.md` + `scripts/file_tools/manage_codex_skills.py`）

| 能力 | 现在的行为 |
| --- | --- |
| 存放位置 | 每个 Profile 独立：`$CODEX_HOME/skills/<skill-name>/SKILL.md`（无头登录态下即 `~/.codex/mabobot-profiles/<profile>/skills/`） |
| 列表 | 区分「Profile 自定义 Skill」与「Codex 内置系统 Skill」（后者只读） |
| 新建 | 只做 instruction-only Skill，按 Agent Skills 规范自动生成 frontmatter（name / description） |
| 从 GitHub 安装 | 填仓库地址 + 仓库内路径 + 分支/标签/提交；WSL 里 Git sparse checkout 只取子目录；**不执行**第三方脚本、不安依赖；校验 frontmatter、名称一致、≤256 KiB、禁符号链接/特殊文件、≤25000 文件、≤512 MiB、单文件 ≤64 MiB；记录来源 repo/ref/SHA-256/文件数/大小/依赖声明；先落随机暂存目录再原子移入。<br>**换引擎后（11 号）不再用 git / WSL**：`hermes_skill_service.py` 走 codeload tar.gz + 纯 Python 裁子目录（先 API 解析 commit sha，再 tar 解压校验） |
| 编辑 | 控制台编辑自定义 `SKILL.md`（可含 `scripts/`、`references/`、`assets/`、`agents/openai.yaml`，但只编辑 SKILL.md）；编辑前自动备份旧版本；系统 Skill 只读 |
| 启停 | 按 Profile 写 `config.toml` 的 `[[skills.config]] path=… enabled=`，并定向重启该 Profile 运行时 |
| 删除/恢复 | 移入 Profile 回收站（时间戳 + 名称 + 哈希 ID），页面可恢复 |
| 审计 | 记录创建/编辑/启停/归档/恢复事件，**不记录 Skill 正文** |
| 权限 | 管理 API 只接受受管 Profile 根目录内的普通目录/文件，不跟符号链接，不拼 shell；聊天里的运行时对 skills **只有读权限** |
| 命名规则 | 1–64 字符、小写字母数字与单个连字符、不以连字符开头结尾；description ≤1024 字符、须写清「能做什么 + 何时触发」 |
| 隔离 | Profile 之间不共享页面创建的 Skill；跨 Profile 分发应走 Plugin |

### 7.2 现在已经装了什么（**已关闭：不用导出**）

**不需要再导出**：D8 已确认「没有存量数据可迁」；且 Win11 的 WSL 已于 2026-12-19 彻底禁用/删除（DISM 功能 Disabled、`wsl.exe` 改名、`lxss` 删），原先那条 `wsl.exe bash -lc "ls -1 ~/.codex/mabobot-profiles/*/skills/"` 的导出命令**已经跑不了**。下表只是从代码/文档里能确认存在过的 Skill，按 D4「不迁数据、只保留能力」处理。

从代码与文档里**能确认存在**的 Skill：

| Skill | 来源 | 作用 | 重构后 |
| --- | --- | --- | --- |
| `last30days` | GitHub 安装（文档有专章） | 早间新闻任务：免费后端检索 X / Reddit / Hacker News / GitHub；宿主 `news.research` 调用，凭据用宿主的 Firefox 登录态，不入聊天 | **保留能力**，改从 Hermes skills 目录加载、本机原生跑（Q3）→ **已重建（P6，见 [15](15-实施记录-P6-skills收尾.md)）：`mvanhorn/last30days-skill` 装到 `%LOCALAPPDATA%\hermes\skills\last30days`，runner 先找 Hermes skills** |
| `ppt-master` | GitHub 安装（`hugohe3/ppt-master`，文档示例即它） | 做 PPT；`backup_service.py` 对它做了专门备份（`.codex/skills/ppt-master`、`SYSTEM_BACKUP_PPT_MASTER_DIR=wsl`） | **保留能力**（Q3 一并处理）→ **已重建（P6）：装到 `%LOCALAPPDATA%\hermes\skills\ppt-master`** |
| `imagegen` | Codex 内置系统 Skill | Codex 内置生图/改图的流程指引 | **随 D5 退役**（内置生图渠道不留） |
| Codex 内置系统 Skills | Codex CLI 自带 | 只读展示 | 换成 Hermes 自带 skills |
| 其余 Profile 自定义 Skill | 用户/管理员过往创建或安装 | 未知 | 已关闭：D8 无存量数据，WSL 已删，不再导出 |

### 7.3 重构后必须仍然成立（需求条目）

- **R-S1 清单可查**：能列出当前生效的 skills（名称、描述、来源、启停状态、是否含支持文件）。
- **R-S2 新建 instruction-only**：自动生成合法 frontmatter，名称校验与现规则一致。
- **R-S3 从 GitHub 安装**（**不依赖 git、不依赖 WSL**）：从仓库内子路径安装；先解析固定 commit、再下 codeload tar.gz 裁出子目录（原 Codex 版是 WSL 里 git sparse-checkout，已废）；体积与文件数上限（512 MiB / 25000 文件 / 单文件 64 MiB）、符号链接/特殊文件/`..` 路径拒绝、SHA-256 记录、**不执行脚本、不自动装依赖**、暂存后原子移入。
- **R-S4 启停**：按 Profile 生效，且**下一轮对话立即反映**（Hermes 的 skills 在会话初始化时扫描，需确认是否需要重启/新会话来生效——待验证）。
- **R-S5 编辑与版本**：编辑前自动备份、可回滚；回收站可恢复；审计不落正文。
- **R-S6 只读边界**：运行时（Hermes）对 skills 只有读权限；写入只能经宿主管理接口。
- **R-S7 隔离**：Profile 之间不共享；不因 skills 让聊天获得额外工具权限（skills 只提供指令，不授予工具）。
- **R-S8 与 Hermes 的差异要显式处理**：Hermes 的 skills 是「自动列举、按需加载」且可被 `hermes skills config` 按平台启停；需要确认按 Profile/按聊天启停的等价做法（可能落到 profile 级或 MCP 侧过滤）。

---

## 8. 端到端场景（重构后要能逐条演示）

1. 「他今天怎么说的」→ `history.search/read`，出原话与日期。
2. 「群里为什么老拿这事笑他」→ `history.research` + `read`，跨期核对、区分转述与事实。
3. 「这张图哪来的」→ `history.read_attachment` → `wx_lens.search`。
4. 「写首歌，再配 MV」→ `music` → `video` → `media` 剪辑 → `artifacts` 交付 → 微信发送回执。
5. 「做张图」→ `images.generate`（**仅 API 渠道，D5**）→ 回执。
6. 「每天九点整理 AI 新闻发本群」→ `schedules.manage` 创建 → 计划任务运行时执行 → `news` 检索 → 微信投递。
7. 「叫一下张三」→ `wechat.mention_reply`，首段真 @。
8. 「把上次那部再发我」→ `work.list/get/prepare_redelivery` → 只重发原文件。
9. ~~管理员在终端里跑 Codex CLI，刷新/关浏览器不断线，可从 Tailscale 访问。~~ **已废弃**：Q2 已定删终端页（无 WSL 后 ttyd/tmux 也不可用），且 D3 不迁 ChatGPT 订阅、Codex 随 D3 退役 ⇒ 场景 9 不再要求。

---

## 9. 不属于本次重构范围（保留原样）

- `mabowx` 微信 UIA 自动化、`wx_bot.py` 消息收发、附件上传回执（submitted/confirmed）。
- 插件系统（10 个公开插件、Manifest/Runtime API v2）。
- 事件总线、聊天策略/角色/提示词合成、任务队列与限流。
- 模型用量账本、计费估算的存储结构（数据来源需要适配，见 03）。
- 计划任务调度器本身（`scheduled_tasks.sqlite3`、版本历史、补跑规则）。

---

## 10. 已定与未定

**已定（D1–D12）**：走读法 A（保留 Windows 微信）／Hermes 原生 Win11 不部署 WSL（**Win11 的 WSL 已于 2026-12-19 彻底卸载**）／模型改用 Hermes 自定义配置（不迁 ChatGPT 订阅）／skills 不迁数据只保留能力（见 §7）／Codex 内置生图渠道不留（`images` 只走 API 渠道）／**D12：`workspace__*` 执行端改走 SSH 到宿主机 8c12g**（见 §5.1 与 [12 号](12-方案-无WSL下的workspace执行-SSH到宿主机.md)）。Q1 关闭、Q2 = 删终端页、Q3 = `last30days` 迁 Hermes skills 后本机实测。

**未定**：Q4–Q9 已按 README 的默认采纳（关 memory/delegation、只开 api_server、codex 留灰度、MCP stdio、pin 版本）。**无 WSL 之后不存在「保留 WSL 只做沙箱」这个选项**（Q1 原 ① 已作废）。
