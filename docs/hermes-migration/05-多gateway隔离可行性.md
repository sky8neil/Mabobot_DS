# 05 · 多个 Hermes gateway 做聊天隔离：可行性调研

问题：不用 WSL 之后，能不能**每个聊天一个 Hermes gateway** 来做隔离？Linux 上已知可行，Win11 上行不行。

## 1. 结论

1. **技术上可行，而且是 Hermes 官方设计支持的用法。** 一个 profile = 一个 `HERMES_HOME` = 一个 gateway 进程；单实例锁是**按 `HERMES_HOME`** 的（`gateway.pid`），服务名/计划任务名按 profile 加后缀，`hermes gateway list` 还能跨 profile 巡检。所以同机跑 N 个 gateway 不冲突——只要**端口和 API key 各自独立**。
2. **Linux 侧已用本机实测；Windows 侧是源码级确认，未在 Win11 上跑过**（本文只检查了本机已有进程，没新起实例）。
3. **但「按聊天 1:1 开 gateway」不划算。** 实测一个空载 api_server-only gateway 约 **267 MB**，本机 11 个在跑的 profile gateway 在 **54–446 MB**（中位 ~165 MB）。10 个聊天 ≈ 1.6–2.7 GB，还要再乘上每个 gateway 各自拉起的 MCP 子进程。**建议：默认单 gateway + 每聊天 session；只有少数敏感群才单开 gateway。**

## 2. 机制事实（源码 / 实测）

| 事实 | 依据 |
| --- | --- |
| 单实例锁按 `HERMES_HOME` | `gateway/run.py`：「Another gateway instance is already running (PID %d, **HERMES_HOME**=%s)」；锁文件是 `<HERMES_HOME>/gateway.pid` |
| 服务名按 profile 分 | `hermes_cli/gateway.py: get_service_name()` → 默认 `hermes-gateway`，`profiles/<name>` → `hermes-gateway-<name>`，其它路径取 hash 前 8 位 |
| **Windows 计划任务也按 profile 分** | `hermes_cli/gateway_windows.py: _task_name()` → 默认 `Hermes_Gateway`，命名 profile → **`Hermes_Gateway_<profile>`**；每个 profile 在 `<HERMES_HOME>/gateway-service/<task_name>.cmd` 生成自己的启动脚本，`/TR` 里带 `--profile X` |
| 端口要自己错开 | `gateway/platforms/api_server.py: DEFAULT_PORT = 8642`；每 profile 的 `.env` 里设 `API_SERVER_PORT` / `API_SERVER_KEY`（**key 少于 16 字符会被拒绝启动**） |
| 同平台凭据有跨 profile 互斥 | `status.acquire_scoped_lock("telegram-bot-token", …)`：两个 profile 用同一个 bot token，后起的会被拒。我们的每个实例只开 `api_server`、各自 key，不触发 |
| 定时任务不冲突 | cron 的 `.tick.lock` 在 `<HERMES_HOME>/cron/` 下，跟着 profile 走 |
| 多实例有官方视图 | `hermes gateway list`；`hermes gateway status` 末尾会打印「其它 profile 的 gateway 状态」 |
| 实测并发 | 本机现有 **11 个** profile gateway 同时在跑（最长 5 天），互不干扰 |

## 3. 资源账（Linux 实测，Win11 未测）

| 样本 | RSS |
| --- | --- |
| 新建、仅 `api_server`、空载（启动 ~40 秒后） | **267 MB**（两个实例各 267 MB） |
| 本机在跑的 11 个 profile gateway（含 telegram/discord 等适配器，跑了 5 天） | 54、84、122、127、157、165、179、242、370、394、446 MB（**中位 ~165 MB**） |
| 仅 `import gateway.run`（光导入，不起服务） | 46.6 MB（说明大头在运行时初始化，不是解释器本身） |

还要乘上的系数：

- **每个 gateway 会自己拉一份 MCP stdio 子进程**（我们设计的 `mabobot` MCP server）。N 个 gateway = N 个 MCP 进程，每个再加几十 MB，并且各自持有一份 SQLite 连接。
- 每个 gateway 自带 cron scheduler、skills 扫描、session DB、platform 适配器。启动时还有 MCP 发现等一次性开销。
- Win11 上 Python 进程的常驻内存一般与 Linux 同量级（估计 +10~30%，未实测）；没有 WSL 的 Vmmem 之后，这部分就是纯进程内存。

估算（按 267 MB + MCP 50 MB ≈ 320 MB/实例）：

| 聊天数 | 每聊天一个 gateway | 单 gateway |
| --- | --- | --- |
| 3 | ~1 GB | ~0.3–0.6 GB（随会话增长） |
| 10 | ~3.2 GB | 同上 |
| 30 | ~9.6 GB | 同上（反而可能因为会话累积到 1 GB 左右就封顶了） |

## 4. 按聊天开 gateway，到底多隔离了什么

| 隔离到了 | 没隔离到 |
| --- | --- |
| session 历史（`state.db` 分文件） | 同一份 venv / Python 安装 |
| Hermes memory（若开启；我们计划关） | 同一个 Windows 用户权限 |
| skills 目录（每 profile 一份） | 同一个文件系统（沙箱隔离是另一回事） |
| 模型配置（每 profile `config.yaml`） | 模型额度/计费（同一账号） |
| API 端口与密钥 | 崩溃范围（反而变大了：N 个进程都要看护） |
| 并发队列、cron | — |

**关键点**：单 gateway 里不同 session 本来就把对话上下文隔开了（session 是按 `X-Hermes-Session-Key` / session_id 分的）。真正会造成「跨聊天串数据」的只有两样，都能处理：

1. **Hermes 的 memory 工具**（profile 级全局）→ 按 D4/Q4 关掉，聊天记忆继续用宿主的 `history` 档案；
2. **profile 级 skills/config**（本来就是要共享的）。

所以「按聊天开 gateway」买到的是**进程级故障隔离**和**每聊天独立的模型/skills 配置**，不是买到了「数据不串」——那是令牌 + 会话机制负责的。

## 5. 建议的落地方式

1. **默认：1 个 gateway 服务全部聊天**，每聊天 = 1 个 session，工具权限由每轮令牌 + 宿主 `codex_access_service` 判。
2. **敏感群单独开 gateway**（比如只开一两个）：各自 profile、各自 `API_SERVER_PORT`（如 8642/8643/8644）、各自 `API_SERVER_KEY`、`platform_toolsets.api_server` 可能不同（敏感群连 `mabobot` MCP 之外的能力都给更少）。
3. **不要按聊天 1:1 开**：N 个 gateway 的内存、启动时间、MCP 子进程数、SQLite 并发写都会线性放大，还多出 N 个计划任务要巡检。
4. 如果确实要多实例，运维要点：
   - 每 profile 独立 `.env`（`API_SERVER_PORT`、`API_SERVER_KEY`）；
   - Windows 上每个实例一条计划任务：`Hermes_Gateway_<profile>`；
   - 开机同时拉起会有一段内存尖峰，可错峰或用「登录后延迟启动」；
   - 用 `hermes gateway list` 巡检，不要只盯一个 profile；
   - N 个 MCP 子进程会并发读同一个 SQLite（`archive.sqlite3`、`scheduled_tasks.sqlite3`）→ 必须 WAL + `busy_timeout`，或 MCP server 侧加单写者。

## 6. Windows 上还要验的（一次就好）

本机是 Linux，Win11 上没跑过；这些在源码里看是支持的，但落地前最好实测一遍：

| # | 验证 | 方法 |
| --- | --- | --- |
| 1 | 两个 profile 各自 gateway 并存 | `hermes profile create a` / `create b`；各自 `.env` 写不同 `API_SERVER_PORT`/`API_SERVER_KEY`；`hermes -p a gateway run`、`hermes -p b gateway run` 同时起；两个 `/health` 都通 |
| 2 | 计划任务不打架 | `hermes -p a gateway install`、`-p b gateway install`；`schtasks /query /tn Hermes_Gateway_a` 与 `_b` 各一条 |
| 3 | 内存读数 | 任务管理器看 `pythonw.exe` 的「内存(活动工作集)」，对比 Linux 的 267 MB |
| 4 | 开机自启 | 重启一次，看两个任务是否都起来 |
| 5 | 并发 SQLite | 两个实例同时写同一个库，看是否 `database is locked` |

## 7. 一句话回答

- **Linux**：行，本机现在就有 11 个 profile gateway 同时跑着。
- **Win11**：源码里按 profile 起了独立的计划任务和 pid 文件，设计上就行；只是没在 Windows 实机验证过，要跑一次 §6 的 5 条。
- **要不要这么干**：不建议按聊天 1:1；**默认单 gateway，敏感群单开**，内存省一个数量级，隔离也够。
