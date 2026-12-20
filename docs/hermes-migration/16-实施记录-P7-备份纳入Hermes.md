# 16 · 实施记录 P7：备份迁移包纳入 Hermes（config.yaml + skills）

日期：2026-12-19 ／ 分支：`feat/hermes-engine`（未 commit）
前置：11 号 §4「还没做 2/5」；用户定：**Hermes 的 skills 要进备份迁移包**。

---

## 0. 一句话

迁移包（`mabowx-v2-engines-v1`）现在会把 `$HERMES_HOME` 里的 **`config.yaml` + `skills/`** 一起打包进归档的 `.hermes/` 前缀下；恢复时按目标机的 `$HERMES_HOME` 重新落位。

## 1. 代码改动

| 文件 | 改动 |
| --- | --- |
| `app/services/backup_hermes_home.py`（新） | 归档契约：`ARCHIVE_ROOT = .hermes`、`allowed()`（只放行 `.hermes/config.yaml`、`.hermes/skills/<name>/**`、`.hermes/skills/.bundled_manifest`）、`sources(home)`（拒符号链接、跳 `node_modules`/`__pycache__`/`.mabobot-skills-trash|history|staging`/`.mabobot-skills-audit.jsonl`/`.mabobot-skills.lock`）、`validate_members()`（每个 Skill 必须有 `SKILL.md`，否则报「备份不完整」） |
| `app/services/backup_service.py` | `BackupOptions.include_hermes_home`（默认 True）；`BackupService(hermes_home=...)` + `_require_hermes_home()`（走 `hermes_skill_service.default_hermes_home()`：`HERMES_HOME` → Win `%LOCALAPPDATA%\hermes` → `~/.hermes`）；`_relative()` 映射到 `.hermes/…`；`collect_sources()` 在 `"hermes" in enabled_engines()` 时加入；`_classification()` 标 `sensitive=True` / `owner="hermes-home"`；manifest 校验、`_is_allowed_manifest_member`、`_restore_target()`（重定基到目标 `$HERMES_HOME`，逐级拒符号链接/越界）；manifest 新增 `hermes_home{version,archive_root,includes,sessions,credentials,restore_target}` 与 `options.include_hermes_home`；`security.warning` 补上 Hermes `config.yaml`（含 MCP 令牌） |
| `tests/hermes/test_p7_backup_hermes.py`（新） | 6 个测试：允许/拒绝清单、`sources()` 收集与跳过、符号链接被拒、缺 `SKILL.md` 被拒、**迁移包端到端**（含 `.hermes/config.yaml` 与两个 Skill 文件、owner/sensitive、无 node_modules/trash/sessions、`validate_archive` 复验、`_restore_target` 落位）、引擎未启用时 `.hermes/` 不进场 |

**测试**：`pytest tests/hermes -q` → **90 passed**（P6 后 84 + 本次 6）。

## 2. 进 / 不进

| 进迁移包 | 不进（机器绑定或凭据，目标机重建） |
| --- | --- |
| `config.yaml`（模型路由、`skills.disabled`、toolsets） | `sessions/`、`logs/`、`cron/`、`cache/`、`backups/` |
| `skills/<name>/**` + `skills/.bundled_manifest` | `.env`、`auth.json`、`*.bak-*`、`SKILL` 的 `node_modules`/`__pycache__` |
|  | 回收站/历史/暂存（`.mabobot-skills-*`）、审计与锁文件 |

体积参考（Win11 实机）：`ppt-master` ≈40 MB / 13 215 文件，`last30days` ≈5.1 MB / 209 文件 → 迁移包约增大 **~45 MB 未压缩**（zip deflate 后更小）。

## 3. 运维注意

1. `state` 备份现在也会带 Hermes 的 `config.yaml` + `skills/`（与 Codex Profile 同策略，`include_hermes_home` 默认 True）。不想要时在调用侧传 `include_hermes_home=False`。
2. **`config.yaml` 是明文进包**（里面有 `mcp_servers.*.env` / `headers` 的令牌，如 Vikunja API token、n8n Bearer）。已在 `security.warning` 写明。恢复后要核对目标机的 MCP 令牌是否与目标环境一致。
3. 归档里这些成员 `sensitive=True`、`owner="hermes-home"`，`_code_rollback_member` 返回 False → **code-only 回退不会动 `.hermes/`**。

## 4. P7.2：聊天测试台接 Hermes（**已做**，2026-12-19 追加）

按 §4 的三步拆法全部落地，`POST /api/assistant/test-lab/sessions` 对 Hermes 聊天不再 422。

### P7.2a 引擎中立的基础指令来源

| 文件 | 改动 |
| --- | --- |
| `app/services/hermes_base_source.py`（新） | `hermes_profile_for_chat(user)`（`assistant_policy.codex_profile_id` → `chats.wechat:<id>.profiles.hermes` → `defaults.hermes`，只看 `engine=="hermes"` 且未 retiring/revoked）；`hermes_base_source(user)` 返回与 Codex `read-base-instructions` 同形的 source 字典：`available=True`、`content=""`、`editable=False`、`source_kind="hermes_gateway"`；`hermes_profile_view()` 给出预览/测试台读的 profile 字段（model / reasoning_effort / auth_type=gateway / supports_web_search=True） |
| `app/api/endpoints/assistant_prompts.py` | `base_source(db, chat_id)`：`selected_engine(user) == "hermes"` 时直接返回上面的 source，不再走 `codex_profile_service._run("read-base-instructions")` |
| `app/services/bot_reply_comparison.py` | `prepare_comparison` 按 engine 分支取 profile（hermes 走 `hermes_profile_view`，其余仍走 Codex `get_profile`），返回的 `prepared` 增加 `'engine'` |

已知限制：聊天基础指令设为 `mode='persona'` 时 Hermes 没有「Profile 原生指令」可拼（保持 422 的原有语义）；`editable=False` → 「保存 Profile 默认指令」对 Hermes 聊天返回 422。

### P7.2b `HermesLabSession`

| 文件 | 改动 |
| --- | --- |
| `app/services/chat_test_lab_hermes.py`（新） | 继承 `LabSession`，复用 `WebChatIngress` / `WebTurnTools` / `ScheduledTaskService` / `LiveHistoryReader`；`HermesLabSession._run()` 直接造 `ExecutionRequest`（`source_kind="lab"`、`component="chat_test_lab"`、`authorization_ref="lab:<id>"`）并交给生产 `HermesAdapter`（`/v1/sessions` + `/v1/runs`，`client=` / `mcp=` / `store=` 可注入）；执行存储是**会话私有的** `root/hermes-execution.sqlite3`，不碰生产账本；工具集由 `tool_catalog()` ∩ 测试台策略得出（history 只读子集、`wechat__mention_reply`、`artifacts__list`、`images__*` 按 mode 过滤、`schedules__manage`、`wx_browser__*`、`search__web`）；`search__web` 直接走 `LocalWebSearchService`；`review_schedule` 改成一次无工具的 Hermes run（不再用 `codex_direct.worker_command`）；`cancel()` 通过 `RunHandle.cancel()` → `HermesAdapter.cancel()` 真实中断 run |
| `app/services/chat_test_lab.py` | `ChatTestLab.create` 按 `prepared['engine']=='hermes'` 选 `HermesLabSession` |
| `app/api/endpoints/chat_test_lab.py` | 拦截条件改为 `engine not in ('codex','hermes')` |

适配细节：Hermes 测试轮要求模型按 `codex_delivery.delivery_instructions(reply_is_json=False)` 输出 `{"_mabobot_reply": "...", "_mabobot_files": [...]}` 信封（字符串回复），`HermesLabTools.delivery_assets()` 把解析出的文件清单记到 `session.declared`，避免二次解析；`HermesLabEngine` 只是 `use_wsl=False` / `browser_tool` / `_tracker` 的 stub，给 `WebTurnTools` 用。

### P7.2c 工具授权面

| 文件 | 改动 |
| --- | --- |
| `app/services/execution_authority.py` | `authorize_context` 增加 lab 分支：`source_kind=="lab" and component=="chat_test_lab" and authorization_ref.startswith("lab:")` → 允许；不再要求 `WeChatUser.listening_enabled` / `permission_revision`。lab 上下文的 `delivery_chat_id` 恒为空、工具执行器是宿主侧测试会话，**不产生任何生产投递权限** |

### 测试

`tests/hermes/test_p7_lab_hermes.py`（新，7 个）：`hermes_base_source` 可用/不可编辑 + 与 `compose_chat_base` 合成不报错、缺 Profile 时 `available=False`、`authorize_context` 的 lab 分支（以及它拒绝 component/authorization_ref 不匹配、拒绝 system/lab 混用）、工具集随权限变化（schedules/联网开关）、未列入工具被拒、`ChatTestLab.create` 选到 Hermes 会话、**真走 `HermesAdapter`** 的一轮（假 client + 假 MCP：校验 instructions/message/tools、token 发放与回收、`declared`、私有账本生成）。

**全套**：`pytest tests/hermes -q` → **97 passed**（P7.1 后 90 + 7）。

### 还没验证 / 已知差异（诚实清单）

1. **未在真机（Win11 + 真 gateway）跑过**：需要 8642 的 Hermes gateway 起来（§5），且 Win11 侧项目部署后才有 `MABOBOT_HERMES_MCP_TOKEN` 与 8643 MCP 端点。真机联调属于 P8。
2. **Hermes 测试台工具面比 Codex 少两个**：`preview__stage`（`chat_test_tools.external_preview_spec` 是测试台私有工具，不在 `tool_catalog()` 里，进不了 MCP 目录）与 `wx_lens__*`（同前，仅 Codex 实验室有）；`workspace__*` 也没放进 Hermes 测试台（测试台的 `WebTurnTools` 没有 workspace 分支）。
3. **图片附件**：Hermes 测试台本轮把上传文件以「本轮测试附件：<路径>」告诉模型，未走多模态 `image_url` 入参。
4. `CAPABILITIES` 文案仍是共用的（里面提到 Shell/Python/预览），Hermes 会话的实际可用工具以模型拿到的工具列表为准。

## 5. P8 前的前置（已解决，见 17 号）

- ~~Win11 上 **Hermes gateway 没在 8642 上跑**~~ → 已查清并修复（07 号 §8：LogonTrigger + 未登录 + 自动登录关闭 → 改 S4U + AtStartup、开自动登录），重启后自动拉起（17 号 §1）。
- P7.1 的分组 Skill 布局问题已在 P8 真机备份里发现并修复（17 号 §2.4）。
