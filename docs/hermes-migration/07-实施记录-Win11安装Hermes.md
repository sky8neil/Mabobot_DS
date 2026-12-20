# 07 · 实施记录：Win11 上把 Hermes 装起来（2026-12-18）

目标机：`WIN11-8C12G`（8c12g 上的 QEMU/KVM 虚拟机，6 vCPU / 8 GB / C: 56 GB 空）
登录：`ssh -i /root/.ssh/mesh-2026-11-20 -p 2222 Administrator@199.47.241.134`（PowerShell 5.1 默认 shell）

## 1. 安装结果

| 项 | 值 |
| --- | --- |
| 版本 | Hermes **v1.0.7**，pin 在 commit `364f6582025d4c9c85690e1030924699f175b02d` |
| 位置 | `C:\Users\Administrator\AppData\Local\hermes`（`hermes.exe` 在 `…\hermes\bin\hermes.exe`，另有 `hermes-acp.exe`） |
| 运行时 | uv 0.13.5 + Python 3.14.9（uv 自管 venv），依赖按 `uv.lock` 哈希校验装 |
| 安装参数 | `-NonInteractive -SkipBrowser -NoGatewayService`（浏览器组件跳过，gateway 服务随后单独装） |
| 耗时 | 约 25 分钟（大多是 git clone / checkout：嵌套 VM 慢） |

> ⚠️ 安装器最后提示 `hermes command installed at …\bin`，但该目录里**没有 `hermes.cmd`**，只有 `hermes.exe`。用 `…\bin\hermes.exe` 调，别用 `.cmd`。
> ⚠️ 这个 VM 是 **PowerShell 5.1**（没有 PS7 的 `Join-String`/`??`），写脚本要按 5.1 语法。

## 2. 配置（`%LOCALAPPDATA%\hermes\config.yaml`，改前备份为 `config.yaml.bak-mabobot`）

| 配置 | 值 |
| --- | --- |
| `model.default` | `auto/deepseek-v4.1-flash` |
| `model.provider` | `custom:dai-deepseek` |
| `custom_providers[]` | `name=dai-deepseek`, `base_url=https://magpie.803866.xyz/v1`, `key_env=MAGPIE_DEEPSEEK_API_KEY`, `api_mode=chat_completions`, `discover_models=false`, `models.auto/deepseek-v4.1-flash.context_length=1000000` |
| `platform_toolsets.api_server` | `[]` → **不带任何 core 工具集**（terminal/file/memory/delegation 全关；MCP 工具另经 `mcp_servers` 注入） |
| `approvals.mode` | `off`（已无内置危险工具） |
| `memory.memory_enabled` / `user_profile_enabled` | `false`（避开 profile 级全局记忆跨群串数据） |

`.env` 追加（值不进文档）：

| 键 | 说明 |
| --- | --- |
| `MAGPIE_DEEPSEEK_API_KEY` | 模型 key（与 manager 机同一把） |
| `API_SERVER_ENABLED=1` | 打开 api_server 平台 |
| `API_SERVER_PORT=8642` | 默认值，已确认监听在 `127.0.0.1:8642` |
| `API_SERVER_KEY` | 48 位 hex；拷存在 manager 机 `/root/.mabobot-win11-hermes-gateway-key`（600 权限） |

## 3. Gateway 常驻

- `hermes.exe gateway install` → 注册 **Windows 计划任务 `Hermes_Gateway`**，脚本 `%LOCALAPPDATA%\hermes\gateway-service\Hermes_Gateway.cmd`；开机登录自启。
- 当前状态：`hermes gateway status` → `Scheduled Task registered: Hermes_Gateway` / `Gateway process running (PID: 7796)`。
- 监听：`127.0.0.1:8642`（只回环）。
- 健康：`GET /health` → `{"status": "ok", "platform": "hermes-agent", "version": "1.0.7"}`（带/不带 Bearer 都返回 ok）。

## 4. 端到端验证（真模型调用）

```
POST /api/sessions                       → {"object":"hermes.session","session":{"id":"api_…"}}
POST /api/sessions/{id}/chat  {"message":"Reply with exactly this token and nothing else: HERMES_OK"}
  → {"session_id":"api_1797594499_ed987ec4",
     "message":{"role":"assistant","content":"HERMES_OK"},
     "usage":{"input_tokens":1106,"output_tokens":6,"total_tokens":1112},
     "runtime":{"provider":"","model":"","route_source":"global"}}
```

说明：回复内容与用量都对；但响应里的 `runtime.provider` / `runtime.model` 是空串（`route_source=global`），需要时改看 session 记录里的 model 字段——**非阻塞**，记下来。

## 5. 几个踩到的细节（写 Mabobot 侧适配时用得上）

1. `POST /api/sessions` 的响应是 `{"object":"hermes.session","session":{…}}`，**session id 在 `session.id`**，不是顶层。
2. PS 5.1 里 `Invoke-RestMethod -Body` 给空对象会报 `Invalid JSON in request body` → 空体就别传 `-Body`。
3. `POST /api/sessions/{id}/chat` 的字段是 `message`（也接受 `input`），可选 `system_message` / `instructions`。
4. `/api/sessions` 需要 `Authorization: Bearer <API_SERVER_KEY>`；`/health` 不需要。
5. `API_SERVER_KEY` < 16 字符会拒绝启动（安全策略）。

## 6. 还没做的（下一步）

| # | 事 | 备注 |
| --- | --- | --- |
| 1 | `mcp_servers` 接 `mabobot` MCP server | 宿主侧 MCP server 还没写；写好后再加配置并重启 gateway |
| 2 | 3 个 chat 的 session 映射 | 等 `HermesAdapter` 上报 `chat_id → session_id` |
| 3 | skills（`last30days` / `ppt-master` 等） | 目前 `%LOCALAPPDATA%\hermes\skills` 只有自带的那份 |
| 4 | 计划任务的开机自启验证 | 需重启 VM 一次（可以晚点做，重启前记得 `virsh` 侧不用管） |
| 5 | `runtime.provider/model` 为空 | 若要用于用量统计，需从 session 记录或 usage 里取 |

## 7. 复现命令（如需重装）

```powershell
# 1) 安装（在 Win11 的 PowerShell 里）
Invoke-WebRequest https://hermes-agent.nousresearch.com/install.ps1 -OutFile $env:USERPROFILE\hermes-install.ps1
powershell -NoProfile -ExecutionPolicy Bypass -File $env:USERPROFILE\hermes-install.ps1 -NonInteractive -SkipBrowser -NoGatewayService

# 2) 配置（参考 §2 的键值；config.yaml 用 ruamel 改，见本次脚本）
# 3) 起服务
& "$env:LOCALAPPDATA\hermes\bin\hermes.exe" gateway install
& "$env:LOCALAPPDATA\hermes\bin\hermes.exe" gateway status
```

---

## 8. 2026-12-19：gateway 为什么没在 8642 上跑（已修）

**现象**：Win11 上 `GET http://127.0.0.1:8642/health` 连不上；没有 python 进程；8642 无监听。

**排查**

| 检查 | 结果 |
| --- | --- |
| `Get-ScheduledTask Hermes*` | `Hermes_Gateway` 存在，`State=Ready`（没在跑） |
| `Get-ScheduledTaskInfo` | `LastRunTime=04:54:05`、`LastTaskResult=1073807364`（`0x40010004`，进程被终止） |
| 触发器 | 只有一个 **MSFT_TaskLogonTrigger**（`Enabled=True`） |
| 本次开机 | `LastBootUpTime=10:37:51`，已运行 3.8h |
| 登录会话 | `qwinsta` 无用户登录、`explorer` 进程数 0 |
| 自动登录 | `Winlogon\AutoAdminLogon=0`（`DefaultUserName=Administrator`，无 `DefaultPassword`） |

**根因**：Hermes 的官方任务模板（`hermes_cli/gateway_windows.py`，任务 XML v1.4）只注册
**LogonTrigger + InteractiveToken**。这台 VM 10:37 重启后没人登录、自动登录又是关的 → 计划任务
从头到尾没被触发。04:54 那次的实例是上次登录时起的，10:37 关机把它杀了（所以结果是 `0x40010004`）。

**修复（两件都做了）**

1. **计划任务改成不依赖登录**：`LogonType=S4U`（运行时不要求用户登录）+ 两个触发器（`AtStartup` + `AtLogon`）。
   - 记两个坑：`Set-ScheduledTask -LogonType` 这个参数不存在（会报「参数集无法解析」）；
     `Register-ScheduledTask -User Administrator/-Password …` 用 `Administrator`、`.\Administrator`、
     `WIN11-8C12G\Administrator` 都报「用户名或密码不正确」（`LogonUser` 验过密码是对的），
     最后用 `-Principal (New-ScheduledTaskPrincipal -UserId "WIN11-8C12G\Administrator" -LogonType S4U -RunLevel Limited)` 成功。
   - 原任务导出备份：`C:\Users\Administrator\hermes-gateway-task-backup.xml`。
2. **开自动登录**：`HKLM\SOFTWARE\Microsoft\Windows NT\CurrentVersion\Winlogon` →
   `AutoAdminLogon=1`、`DefaultUserName=Administrator`、`DefaultDomainName=WIN11-8C12G`、
   `DefaultPassword=<同 /root/win11-vm-prep/autounattend.xml>`（密码不落文档）。
   理由：后续 Win11 上要跑微信客户端/桌面自动化，本来就需要桌面会话；Hermes 官方模板也是 logon 触发。

**验证（全部在 Win11 本机）**

| 项 | 结果 |
| --- | --- |
| `Start-ScheduledTask` 后 | `State=Running`，约 1 分钟后 `127.0.0.1:8642` Listen（PID 3368） |
| `GET /health` | `{"status": "ok", "platform": "hermes-agent", "version": "1.0.7"}` |
| 带 `API_SERVER_KEY`（48 hex，`/root/.mabobot-win11-hermes-gateway-key`）`GET /api/sessions` | `200`；不带 → `401` |
| S4U 会话的出网（临时任务探 `https://magpie.803866.xyz/v1`） | `401`（通，只是没带 key）→ S4U 会话有外网 |

**遗留 / 注意**

1. `hermes gateway status` 会告警 `registration predates the current template (missing: LogonTrigger Delay; LogonType S4U; version 1.3 vs 1.4)`。
   官方 v1.4 模板是 **InteractiveToken + LogonTrigger+Delay**，**不含 AtStartup**。以后若执行
   `hermes gateway install`，会用官方模板覆盖（丢掉 AtStartup，靠自动登录的 logon trigger 起）——也能跑；
   当前保留 S4U + 双触发器版本。
2. Win11 的 `config.yaml` **没有 `mcp_servers` 段** → P8 还要加 `mabobot` MCP（8643 + `MABOBOT_HERMES_MCP_TOKEN`）。
3. **未做**：重启一台验证「自动登录 + 触发器」在无人值守时确实能起来（等需要时再约时间窗）。
