# 重构调研：把 Codex 换成 Hermes（Win11 原生，无 WSL）

调研对象：`/home/Mabobot_DS`（Mabobot v4.3.0，git `1a2cdc4`）
撰写日期：2026-12-18 ／ 更新：2026-12-18（第一轮决策回填）

## 文档索引

| 文件 | 内容 |
| --- | --- |
| [01-Codex能力需求清单.md](01-Codex能力需求清单.md) | 需求文档：项目把哪些「事」交给了 Codex，逐条列出行为、入口、约束与验收点（含 Skills 功能清单） |
| [02-代码调研-Codex与Windows依赖.md](02-代码调研-Codex与Windows依赖.md) | 代码调研：Codex 相关文件、WSL 桥、Windows 独占组件、虚拟机相关结论 |
| [03-Hermes替换改造方案.md](03-Hermes替换改造方案.md) | 改造方案：机制映射表、必须改的模块、分期、风险与待验证项 |
| [05-多gateway隔离可行性.md](05-多gateway隔离可行性.md) | Q6 的调研：多 Hermes gateway 做聊天隔离（Linux 实测 / Win11 源码确认 / 资源账） |
| [06-二次开发前准备与确认清单.md](06-二次开发前准备与确认清单.md) | 开工前的准备与确认：待拍板、待提供素材、代码枚举改造点、Win11 环境准备、Spike 清单 |
| [07-实施记录-Win11安装Hermes.md](07-实施记录-Win11安装Hermes.md) | 实施记录：Win11 上 Hermes v1.0.7 已装好，配置/计划任务/健康检查/端到端验证；§8（2026-12-19）记了 gateway 没在 8642 跑的原因与修复（LogonTrigger + 无登录 + AutoAdminLogon=0 → 改 S4U + AtStartup、开自动登录） |
| [08-实施记录-P0编码.md](08-实施记录-P0编码.md) | 实施记录：`HermesAdapter` + 每轮令牌 MCP 桥 + stdio 桥已写完，22 个契约测试通过；含 4 条设计细化与 P0 遗留 |
| [09-实施记录-P1路由与控制台.md](09-实施记录-P1路由与控制台.md) | 实施记录：hermes 成为一等引擎（路由/控制台/探针/工具页），30 个测试；含 49 工具触发 `tool_search` 与模型复读旧令牌两个真机坑 |
| [10-实施记录-P2-run改写与图片.md](10-实施记录-P2-run改写与图片.md) | 实施记录：改用 `/v1/runs`（真取消 + 在途 `steer`）、图片/引用附件、定时投递 `@` 成员、被删会话 id 轮换；43 个测试，Win11 五项真机验证 |
| [11-实施记录-P3-Skills管理面与向导.md](11-实施记录-P3-Skills管理面与向导.md) | 实施记录：Hermes Skills 管理面（`$HERMES_HOME/skills` + `config.yaml` 启停 + GitHub 安装）、提示词去 Codex 化、配置向导 Hermes 路径；51 个测试 |
| [12-方案-无WSL下的workspace执行-SSH到宿主机.md](12-方案-无WSL下的workspace执行-SSH到宿主机.md) | 方案（D12）：`workspace__*` 的执行端改到宿主机 8c12g（`ssh -T` 拉 worker + bwrap）；三处 WSL 依赖逐条「能不能走 SSH」、路径/隔离/取消三难点、改动清单与 R-W1…R-W7 |
| [13-实施记录-P4-workspace-SSH执行端.md](13-实施记录-P4-workspace-SSH执行端.md) | 实施记录：P4 已落地——精简 worker + `workspace_exec.py` + `_execute_ssh()`；宿主机账号/强制命令/cifs 挂载/端口已验证；R-W1…R-W7 真机验收；23 个测试（全套 74 passed） |
| [14-实施记录-P5-终端页退役.md](14-实施记录-P5-终端页退役.md) | 实施记录：P5 已落地——终端页/`/api/terminal/*`/`terminal_service`/`manage_terminal.py`/前端资产全删；`terminal_access.py` 保留（来源校验仍被取消任务接口用）；5 个新测试（全套 79 passed） |
| [15-实施记录-P6-skills收尾.md](15-实施记录-P6-skills收尾.md) | 实施记录：P6 已落地——`last30days`/`ppt-master` 装进 Win11 `%LOCALAPPDATA%\hermes\skills`（GitHub codeload + zip 搬运）；runner 优先 Hermes skills 并补 Hermes 自带 Node 到 PATH；S8 实测启停下一次扫描即生效；5 个新测试（全套 84 passed） |
| [16-实施记录-P7-备份纳入Hermes.md](16-实施记录-P7-备份纳入Hermes.md) | 实施记录：P7 已落地——①迁移包纳入 `$HERMES_HOME` 的 `config.yaml` + `skills/`（归档前缀 `.hermes/`，恢复重定基）②聊天测试台接 Hermes（引擎中立 `base_source`/`prepare_comparison` + `HermesLabSession` 走 `HermesAdapter` + `authorize_context` 的 lab 分支）；13 个新测试（全套 97 passed） |
| [17-实施记录-P8-真机端到端与Codex退役.md](17-实施记录-P8-真机端到端与Codex退役.md) | 实施记录：P8 已落地——重启后 gateway 自动拉起；真机 `hermes-main` 探针 `verified`（`mcp_roundtrip=true`）；workspace SSH 端点 `ok`（根因是 Win11 缺 `known_hosts`）；真机 state 备份实测发现并修掉**分组 Skill 布局** bug；Codex 引擎 fail-closed 退役（`engine_retired`），`.env.example`/Win11 `.env` 清掉 `CODEX_*`；107 passed。§4 诚实清单：01 §8 场景 1–8 待真实微信数据、`/api/codex/*` 48 路由仍在 |

## 已定决策（本轮）

| # | 决策 | 影响 |
| --- | --- | --- |
| D1 | **方案走读法 A**：保留 Windows 微信（`wx_bot.py` + `mabowx`），只换推理执行层 | 微信接入、插件、宿主工具面、计划任务全部保留 |
| D2 | **Hermes 部署不使用 WSL**：Hermes 原生跑在 Win11 | Hermes 用官方 PowerShell 安装（`iex (irm …/install.ps1)`，装到 `%LOCALAPPDATA%\\hermes`，自带 uv/Python 3.11/Node/ripgrep/ffmpeg/MinGit）；Codex 的 `wsl.exe` 桥整条退役；三处 WSL 遗留依赖已定：**Q1 → SSH 到宿主机（D12）**、**Q2 → 删终端页**、**Q3 → 迁 Hermes skills 后本机实测** |
| D3 | **模型不迁 ChatGPT 订阅**：用 Hermes 的自定义模型配置（`model.*` / `model_routes`） | `codex_oauth_service` 退役；Profile 表单重做为「模型 + provider/base_url/api_key」 |
| D4 | **Codex Skills 不迁移数据，只保留能力**：现有 skills 的功能写入 01 需求清单 | skills 管理服务重写为 Windows 原生；旧 `CODEX_HOME/skills` 资产不自动导入 |
| D5 | **Codex 内置生图渠道不留** | `images` 工具只保留 API 渠道；`image_mode=native` 分支与 `imagegen` 技能随渠道退役 |

## 仍需你确认（按影响排序）

| # | 问题 | 选项 / 我的建议 |
| --- | --- | --- |
| Q1 | **`workspace__*` 隔离沙箱怎么办？**（原 04 号文件已删：最终定为 SSH 到宿主机） 它现在跑在 WSL 里（`RestrictedExecutor`：禁用符号链接、128 MiB 配额、超时、可取消、公网走受控代理）。Hermes 不上 WSL 后，这条执行路径没有 Windows 等价物 | ① 保留 WSL 只做沙箱（~~原建议~~ 已作废）②换 Docker Desktop 容器 ③取消 `workspace__*`。**→ 已定：④ SSH 到宿主机 8c12g（D12，见 [12 号](12-方案-无WSL下的workspace执行-SSH到宿主机.md)）** |
| Q2 | **终端页面（ttyd + tmux）留不留？** ttyd 是 POSIX 程序，Windows 上没有官方构建；tmux 同理 | ① 去掉终端页 ②保留 WSL 里的终端（同 Q1 的 WSL）③改 Windows 原生 ConPTY 方案（要另做） |
| Q3 | **`last30days` 新闻技能**：仓库里的 runner 有 `_WINDOWS` 分支可原生跑，但技能目录在 WSL 的 `~/.codex/mabobot-profiles/<profile>/skills/`，且脚本 `bird.py` 未验证 Windows 可用 | ① 迁到 Hermes skills 目录后实测 ②先关掉早间新闻任务 ③保留 WSL 跑它 |
| Q4 | **Hermes 的记忆与子代理**：`memory` 是 profile 级全局，跨群会串数据；`delegation`、`kanban` 也都会给模型多出工具 | 建议在 `platform_toolsets.api_server` 里**全部关掉**，只留 `mcp`；聊天记忆继续用宿主的 `history` 档案 |
| Q5 | **Hermes 自己接不接消息平台** | 建议**只开 `api_server`**，别开 Telegram/Discord/weixin 适配器，避免同一份消息出现两条通道 |
| Q6 | **Hermes 实例怎么分**（可行性见 [05](05-多gateway隔离可行性.md)：技术上可行，但不建议 1 聊天 1 实例）：所有聊天共用一个 gateway（工具集固定，靠每轮令牌做细粒度授权），还是每个 Profile 一个 gateway 实例（独立端口/进程） | 建议先「单实例 + 令牌」，需要按聊天切工具集时再加第二个实例 |
| Q7 | **Codex 代码是删是留** | 建议保留 `codex` 引擎并 `MABOBOT_ENABLED_ENGINES` 默认关闭，灰度对比一周后再删（`engine_routing` 支持按聊天切引擎） |
| Q8 | **MCP 传输**：stdio（Hermes 拉起宿主脚本）vs HTTP（宿主起服务，Hermes 连回环） | 建议 stdio 起步（无端口、随 gateway 生命周期），需要并发/审计再看 HTTP |
| Q9 | **Hermes 版本策略**：api_server 不是稳定公开契约 | 建议 pin 版本 + 对 6 个端点写契约测试，升级走人工窗口 |

## 第二轮确认（2026-12-18）

| # | 确认结果 |
| --- | --- |
| D6 | **聊天规模：2 个群 + 1 个私聊，均非敏感群** → 1 个 gateway、3 个 session（原 Q6 定为「单实例」，敏感群单开这条暂时用不上） |
| D7 | **模型沿用 manager 机现在这一套**：`custom:dai-deepseek`，`base_url=https://magpie.803866.xyz/v1`，模型 `auto/deepseek-v4.1-flash`，`api_mode=chat_completions`，上下文 1,000,000，key 走 `.env` 的 `MAGPIE_DEEPSEEK_API_KEY`。Hermes 侧就把这段 `custom_providers` + `model` 搬过去（key 值不进文档） |
| D8 | **没有存量数据可迁**：项目尚未部署（Win11 也是空机），没有 Codex Profile / skills / 会话 / 测试 → 一律从 0 建。「Codex Profile 清单」问题关闭（见 06 §1 的解释） |
| D9 | **测试自建**：上游把 `tests/` 放进了 `.gitignore`，没有可用的既有回归基线 → 本次自建最小测试集（契约 + MCP 令牌反例 + 路由冒烟），见 06 §3.3 |
| D10 | **Win11 由我远程操作**：`ssh -i /root/.ssh/mesh-2026-11-20 -p 2222 Administrator@199.47.241.134`（8c12g DNAT 到 192.168.122.11:22）。已实测：`WIN11-8C12G`、NT 10.0.26300、**8 GB 内存**、C: 56 GB 可用、PowerShell 5.1、**无 Python / 无 Hermes / 无项目**、外网通 |
| D11 | **分支已建**：`feat/hermes-engine`（未 commit / 未 push，按你的规矩） |

仍待你一句话确认（我先按建议默认往下做，不同意随时叫停）：**Q1①** 保留一个 WSL 发行版专做沙箱、**Q2①** 删终端页、**Q3①** skills 迁到 Hermes 后本机实测；**Q4/Q5/Q7/Q8/Q9 采纳默认**（关 memory/delegation、只开 api_server、codex 留灰度、MCP stdio、pin 版本）。

## 第三轮确认（2026-12-19）

| # | 确认结果 |
| --- | --- |
| D12 | **`workspace__*` 的执行端改走「SSH 到宿主机」**：Win11 的 WSL 已彻底禁用/删除（`wsl.exe` 改名、`lxss` 删、DISM 功能 Disabled），原 Q1① 「留 WSL 只做沙箱」作废。新链路：Win11 `ssh -T` 拉 `opencode_worker.py` → 8c12g 的 `RestrictedExecutor`(bwrap)；Win11 的 C 盘 cifs 挂到 `/mnt/win11`。设计、改动清单、验收 R-W1…R-W7 见 [12 号](12-方案-无WSL下的workspace执行-SSH到宿主机.md)；**接受「隔离强度低于 WSL」的降级**（bwrap 是进程级命名空间，非 VM） |
| — | Q1 关闭（→ D12）；Q2 = ① 终端页删掉；Q3 = ① `last30days` 迁 Hermes skills 后本机实测。**「仍待确认」这一段到此作废** |

## 结论摘要

1. **Codex 在本项目里不是「写代码的工具」，而是通用执行引擎。** 它承担所有需要「想 + 动手」的助手任务：翻聊天档案、联网查证、生图、做歌做视频、跑计划任务、交付文件、真实 @ 群成员。宿主通过 `codex app-server --listen stdio://` 以 JSON-RPC 拉起它，并把十二组宿主工具以动态工具注入，由宿主执行与鉴权。
2. **「Win11 虚拟机」在代码里不存在。** 仓库零命中 `virtualbox/qemu/kvm/hyperv/vmrun/winrm`。Windows 依赖只有两处：`mabowx` 对微信 4.1 的 UIA 自动化；三个引擎用 `wsl.exe` 跑在 WSL（74 个 `.py` 提到 wsl）。D2 之后，前者保留，后者随 Codex 一起退役——**剩下的 WSL 依赖只有 Q1/Q2/Q3 三处**。
3. **Hermes 有对位接口，但不是换二进制。** Hermes Gateway 的 `api_server` 平台（`/api/sessions`、`/chat/stream`、`/v1/runs`+SSE+stop+approval、`ephemeral_system_prompt`）对 Codex 的 app-server。三处硬改造：**① 动态工具 → MCP 工具，且 MCP 调用不带聊天身份（必须每轮令牌 + 服务端反查）；② 必须关掉 Hermes 自带 shell/文件/记忆工具，否则绕过宿主隔离；③ `platform_toolsets` 是平台级全局，不能按请求收窄。**
4. Hermes 原生 Windows 已核实：官方 PowerShell 安装器、自带 MinGit（shell 命令走 bundled Git Bash）、gateway 以 **Windows 计划任务**（`pythonw.exe -m hermes_cli.main gateway`）常驻，装到 `%LOCALAPPDATA%\hermes`，与 Mabobot 的 `.venv` 互不相干。
