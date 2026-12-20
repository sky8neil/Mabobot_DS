# 17 · 实施记录 P8：真机端到端验证 + Codex 灰度退役

日期：2026-12-19 ／ 分支：`feat/hermes-engine`（未 commit）
前置：16 号 §5「P8 前的前置」；用户定：**先重启 Win11，然后直接做 P8，P8 做完再看重启结果**。

---

## 0. 一句话

重启后 Hermes gateway 自动拉起（S4U + AtStartup + 自动登录）；Win11 上测通了
**app → Hermes gateway(8642) → 模型 → MCP(8643) → 宿主工具** 与 **workspace SSH 执行端**；
Codex 引擎在代码层 fail-closed 退役，真机部署后 `/api/engines` 与工具总览都不再有 Codex。
真机备份（`state`）实测发现并修掉一个真实 bug：**Hermes 的分组 Skill 布局**。

---

## 1. 重启验证（14:37 下发）

| 项 | 结果 |
| --- | --- |
| 开机 | 14:37:24 |
| 计划任务 | `Hermes_Gateway` Running、`Mabobot_App` Running（都是 S4U） |
| 端口 | 8642（gateway，PID 8044）、8888 + 8643（app，PID 6268）都 Listen |
| `/health` | `{"status":"ok","platform":"hermes-agent","version":"1.0.7"}` |
| 自动登录 | 生效（console 会话 = Administrator，`explorer` 有进程） |

## 2. Win11 真机验证（P8 验收）

### 2.1 Hermes 全链路：verified

走的不是另起脚本，而是 **app 自己的端点**：
`POST /api/engines/profiles/hermes-main/test`（`model=auto/deepseek-v4.1-flash`、`mode=tools`）

```
status: verified   mcp_roundtrip: true
engine_version: hermes-gateway   transport: http   adapter_version: 1.0.0
host_tool_calls: ["diagnostics__ping"]
```

结论：上一轮「探针另起进程 → token 注册表不共享」的判断成立，产品链路本身正常。
（备用复核：重启 app、删除 `.env` 里 33 行 `CODEX_*` 之后再跑一次 → 仍 `verified`。）

### 2.2 workspace__* 执行端：不可用 → 已修

`GET /api/engines/workspace-exec` 一开始返回
`{"status":"unavailable","mode":"ssh","code":"interrupted_unknown","detail":"OpenCode Linux worker disconnected"}`。

**根因**：Win11 上 `C:\Users\Administrator\.ssh\known_hosts` **不存在** → ssh 报
`Host key verification failed`（BatchMode 不会问），worker 进程立刻退出，
`ProcessBridge` 把它归成 `interrupted_unknown`。

**修复**：用 8c12g 的 host key 写入 `C:\Users\Administrator\.ssh\known_hosts`（端口在键里）：

```
[192.168.122.1]:19981 ssh-ed25519 AAAAC3NzaC1lZDI1NTE5AAAAIH99wCAvnRP1WrkKdqtAZsi5/GF6kPwV+RucmZUq6n7x
[192.168.122.1]:19981 ecdsa-sha2-nistp256 AAAAE2VjZHNh...
```

**修复后**：worker 直连 ping → `{"bwrap":"bubblewrap 0.12.0","mount":true,"ok":true,"uid":994}`；
端点 → `{"status":"ok","mode":"ssh","detail":"bubblewrap 0.12.0"}`。

> 部署清单要加一条：**换机/重建用户后必须预置 `known_hosts`**，否则 workspace 会在 ssh 这一步失败
> （R-W1…R-W7 的真机验收是在 4c6g 上做的，当时 known_hosts 已有）。

### 2.3 引擎与工具目录

| 接口 | 结果 |
| --- | --- |
| `GET /api/engines` → `deployment.engines` | 只剩 `antigravity`(disabled) / `hermes`(ready 1.0.7, runtime=gateway) / `opencode`(disabled) —— **没有 codex** |
| `GET /api/system/tools` | 6 张卡（不再是 7 张）；`hermes` = 已就绪；**codex 卡不再出现** |
| `GET /api/engines/profiles/hermes-main/skills` | `supported: true`，列出 `last30days` 等 Hermes skills |
| `GET /api/codex/profiles` | 200，`profiles: []`、`disabled: true`、「此部署未启用 Codex」——不报 500 |
| `GET /api/backups/` | overview 正常，`security.warning` 已含 Hermes `config.yaml`（含 MCP 令牌） |

### 2.4 真机备份（state）与发现的 bug

`POST /api/backups/ {"profile":"state"}` → 365 s、13 755 文件、27.5 MB、`valid: true`；
归档内 `.hermes/` 有 **13 732** 个成员，含 `.hermes/config.yaml` 与
`skills/{last30days,ppt-master,productivity,software-development,…}`；
manifest 含 `hermes_home{version,archive_root,includes,sessions,credentials,restore_target}` 与
`options.include_hermes_home=true`。

**第一次跑在 98% 失败**：`Hermes Skill productivity 备份不完整`。

- 原因：Hermes 自带的分组 Skill 是 `skills/<category>/<skill>/SKILL.md`
  （如 `skills/productivity/pdf/SKILL.md`，还有 `skills/productivity/DESCRIPTION.md`），
  而 P7.1 的 `validate_members()` 假设扁平 `<name>/SKILL.md`。
- 修复（`app/services/backup_hermes_home.py`）：`_skill_dirs()` 收集「含 `SKILL.md` 的目录」，
  成员只要落在某个 skill 目录之下即合法；`DESCRIPTION.md` / `.bundled_manifest` 单独放行；
  返回的名字扁平为 `<name>`、分组为 `<category>/<name>`。
- 加测试 `test_grouped_skill_layout_is_supported`（含反例）。
- 重跑 → `completed / valid: true`。

> 测试用的两个备份归档含明文 `.env` 与 `config.yaml`（MCP 令牌），验证完**已删除**。

---

## 3. Codex 灰度退役（代码）

| 文件 | 改动 |
| --- | --- |
| `app/services/engine_deployment.py` | `ENGINES` 去掉 codex、新增 `RETIRED_ENGINES={"codex"}`；`enabled_engines()` 默认 `hermes`；`require_engine("codex")` → `engine_retired`；`inspect_engine` 删掉 Codex 二进制/WSL 探测分支 |
| `app/services/engine_adapters.py` | `create_adapter("codex")` → `engine_retired`（不再造一个死适配器） |
| `app/services/system_tool_service.py` | `overview()` 不再列 Codex 卡；`_codex_card()` 文案改「已退役（P8）」 |
| `.env.example` | 删全部 `CODEX_*`（含 `CODEX_PROXY_KEY`）；`MABOBOT_ENABLED_ENGINES=hermes`；`SYSTEM_BACKUP_PPT_MASTER_DIR=` 置空（无 WSL） |
| `scripts/launcher/prepare_linux.sh` | 默认 mode 由 `codex` 改 `file-tools`；`codex` 参数直接 `exit 2` 并提示已退役；删 `chatgpt.com/codex/install.sh` 分支 |
| Win11 `.env` | 删掉 33 行 `CODEX_*`（余下只有 `ENGINE_EXECUTION_DB=data/codex_runtime.db`，是共享执行账本的文件名，保留） |

**测试**：`tests/hermes/test_p8_codex_retired.py`（新，9 个）——`require_engine` 拒绝、
`inspect_engine` 不再认识、默认只启用 hermes、环境变量**不能**再启用 codex、
`create_adapter` 拒绝、卡片「已退役」、overview 不含 codex、`.env.example` 无 `CODEX_`、
`prepare_linux.sh` 无 codex 安装器。

**全套**：`pytest tests/hermes -q` → **107 passed**（P7.2 后 97 + 9 + 分组 skill 1）。

---

## 5. P8 收尾补充（用户确认「不要旧数据，先把能做的做了」）

### 5.1 wx_bot（5555）纳入自启

- 现状：Win11 上只跑了 `start.py`（8888 + 8643），`wx_bot.py` 没跑 → app `/health` 的
  `wechat_manager: false`，日志里 5555 连接被拒、`wechat_monitor_service` 反复报离线。
  （正常安装包是 `mabobot_launcher` supervisor 同时管 `wx_bot.py` 与 `start.py`。）
- 做法：新写 `C:\Users\Administrator\Mabobot\start-bot.cmd`（同 start-app.cmd：`PYTHONIOENCODING=utf-8` +
  `PYTHONUTF8=1`，日志写 `logs\bot-stdout.log` / `bot-stderr.log`）；
  计划任务 `Mabobot_Bot` 由 **`Mabobot_App` 的任务 XML 导出→替换脚本名→Register** 克隆而来
  （S4U 主体 + AtStartup + AtLogon，设置完全一致）。
- **关键点：`MABOBOT_WECHAT_INGRESS_KEY`**。`app/utils/wechat_ingress_auth.py` 要 app 与 wx_bot
  **共用同一个 ≥32 字符 HMAC 密钥**（内部投递、回执、`/api/antigravity_image` 都验签）。
  supervisor 模式下由 supervisor 每轮随机生成并注入；拆成两个独立计划任务就没有这层，
  必须写进 `.env` 固定下来。已在 Win11 `.env` 生成 64 位 hex，并在 `.env.example` 加占位与说明。
- 起服务后验证：`5555 /health` 200（`health_status: "unavailable"`＝微信未登录，预期）；
  8888 `/health` → `{"status":"live","version":"4.3.0","components":{"event_bus":true,"plugin_manager":true,"wechat_manager":false}}`
  —— `wechat_manager:false` 仍是因为**微信未登录**（`WeChatManager.start()` 只在 `wechat_connected` 时置 `_running`，
  但已启动连接监控线程，登录后会自动恢复；`sync_all_listeners` 也只在连上后执行）。
- 三个计划任务当前都 Running：`Hermes_Gateway`、`Mabobot_App`、`Mabobot_Bot`。

### 5.2 `selected_engine()` 的 codex 回退

`app/services/engine_permissions.py` 原来在「执行账本 DB 不存在 / 读不到 / 配置未 enabled /
没有默认引擎」四种情况下 `return 'codex'`。Codex 退役后这些路径会撞 `engine_retired`。
改为模块常量 `FALLBACK_ENGINE = 'hermes'`，四处都走它；新增 2 个测试（缺库 / 配置无 default）。
**全套 109 passed**（P8 后 107 + 2）。

### 5.3 剩下卡在「微信登录测试」前面的唯一硬阻塞

**Win11 上没装微信客户端**（`Get-Process` 无 wechat/weixin；`Program Files` 下没有 Tencent/WeChat/Weixin；
桌面只有 Edge 快捷方式）。`mabowx` 找的是 `mmui::MainWindow` → 对应 **微信 Windows 4.x**。
装上并扫码登录后，bot 的 `wechat_connected` 变 true → app 的 `wechat_manager` 自动恢复 → 可以开测。

### 5.4 `/api/codex/*` 收敛：jobs / v1 → 410，前端补 Hermes Profile 卡片

**不能一刀切 48 个路由都 410**——同一前缀下有 3 组活路由仍被 Hermes 用：

| 路由 | 为什么留 |
|---|---|
| `/api/codex/permissions/*` | Hermes 共用同一套权限默认值（`CodexPermissionService` 被 `chat_policy_service` / `permissions` / `assistant_capabilities` 调用） |
| `/api/codex/profiles/{id}/skills*` | P3 起按 Profile 的 engine 分发，Hermes 走 `HermesSkillService` |
| `/api/codex/profiles/wechat-final-author` | Gemini 最终回复设置（D5 保留 API 渠道） |

- 新增 `app/api/codex_retirement.py`：`is_retired_path()` + ASGI `RetiredEngineMiddleware`，
  对 `/api/codex/jobs`、`/api/codex/v1` 两个前缀返回 **410** + `{"detail":{"code":"engine_retired", ...}}`；
  `app/main.py` 在 CORS 之后注册该中间件。
- 前端（隐藏 Codex 入口）：
  - `web/assets/js/codex_center.js`：`renderProfiles` 增加 `profile.engine === 'hermes'` 分支
    （Hermes 由 gateway 托管，只留 **Skills** / **设为默认**，不再渲染登录 / 编辑 / 本机登录同步 / 删除）；
    `enabledEngines` 只有 hermes 时不渲染「新建 Profile」；`syncProfileEngineOptions` 从只处理 antigravity
    改成按 `enabled_engines` 收拢 codex / opencode / antigravity 三个选项。
  - `web/assets/js/llm_manager.js`：运行状态条的「默认引擎」用 `{codex, opencode, hermes, antigravity}`
    映射（原来写死 `opencode ? 'OpenCode' : 'Codex'`，Hermes 会显示成 Codex）。
- 测试 `tests/hermes/test_p8_codex_routes_retired.py`（7 个：路径分类 / 410 契约 / 活路由不被拦 /
  中间件已注册 / 前端 hermes 分支静态断言）→ **`pytest tests/hermes -q` → 116 passed**。
- Win11 实测（重启后）：
  `/api/codex/jobs` → **410**、`/api/codex/jobs/runtime` → **410**、`/api/codex/v1/health` → **410**；
  `/api/codex/permissions/schema`、`/api/codex/profiles/hermes-main/skills`、`/api/codex/profiles/wechat-final-author`、
  `/api/ai/profiles`、`/api/engines/workspace-exec` → 全 **200**。
- 重启 Win11 验证无人值守（15:51:20 `Restart-Computer` → 15:52:36 SSH 回）：
  三任务 `Hermes_Gateway` / `Mabobot_App` / `Mabobot_Bot` 全 Running；
  8888 / 8643 / 5555 / 8642 全 Listen；`8642 /health` → `ok 1.0.7`；
  `workspace-exec` → `ok ssh bubblewrap 0.12.0`；`hermes-main` 探针 → **verified**。

---

## 6. 还没做 / 诚实清单

1. **01 §8 场景 1–8 没有做真机回归**：Win11 这套是全新部署（用户确认不带旧数据），
   `data/database.db` 里 `wechat_users` 0 行、`chat_archive` 无会话数据，且 **Win11 未装微信客户端**
   （见 §5.3）。`wx_bot` 已在跑（§5.1），装上微信、扫码登录后即可开测；
2. `/api/codex/profiles`（非 skills 部分）与 `dashboard` 里的 codex-status 仍是「禁用但返回 200」，
   前端 `codex_center.js` 的 Codex 编辑/登录分支（model/oauth/setup 端点）仍在——Hermes-only 部署下
   入口已隐藏（§5.4），要彻底删代码还得连前端表单一起拆，留作下一批；
3. `backup_service` 的选项 `include_codex_profiles` 还在（语义已无意义，但改动会动到备份契约字段，暂留）。
4. `data/codex_runtime.db`、`data/codex_chat_scopes` 这类**文件名**沿用旧名（共享运行时 + 备份契约），未改名。
5. 备份 13 755 文件要跑 ~6 分钟（`ppt-master` 40 MB / 13 215 文件 + 分组 skills），
   这次是 `state` 档也带上了 `.hermes/`；如果嫌慢可以考虑给 skills 的 node_modules/大资产做排除（未做）。
6. Win11 上 `pip-install.log/err`、`start-app.cmd`、计划任务 `Mabobot_App` 这些部署产物留着（有用）；
   临时探针脚本、`mabobot-win11.zip`、测试归档已清。
7. **`DEEPSEEK_API_KEY` / `DEEPSEEK_API_BASE` 不在 Win11 `.env`**：`data/llm_models.json` 里
   `deepseek` / `deepseek-followup` 两张卡引用它们，`llm_mappings.json` 的 `assistant.judge` 与
   `assistant.followup_judge` 指向这两张卡 → 接话判断/追问判断会缺 key。要么补这两个环境变量，
   要么把映射改到已有 key 的卡。
8. `chat_plugin_configs` 0 行：`Weekly` / `game_release_calendar` 两个插件没有配置。

