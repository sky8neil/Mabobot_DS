# 02 · 代码调研：Codex、WSL、Windows、虚拟机

口径：只读 `/home/Mabobot_DS`（git `1a2cdc4`，v4.3.0）。`tests/` 被 `.gitignore` 排除，本快照无测试代码。

> 第一轮决策（见 README）：走读法 A；**Hermes 原生 Win11、不部署 WSL**；模型走 Hermes 自定义配置；skills 不迁数据只保留能力；Codex 内置生图渠道不留。**决策后仍保留的 WSL 依赖只剩三处**（`workspace__*` 沙箱、终端 ttyd/tmux、last30days 技能），见 03 §5。

## 0. 规模数字（实测）

| 指标 | 值 | 口径 |
| --- | --- | --- |
| Python 文件总数 | 487 | 排除 `.git` |
| 提到 `codex` 的 `.py` | 144，合计 **67,664 行** | 文本命中 |
| 文件名含 `codex` 的文件 | 43（其中 `.py` 38） | `find -name "*codex*"` |
| 提到 `wsl` 的 `.py` | 74 | 文本命中 |
| `app/` 内 `wsl.exe`/`use_wsl`/`wslpath` 出现次数 | 214 | grep 行数 |
| Windows 专用关键字命中的 `.py` | 59 | win32/comtypes/uiautomation/pywinauto/win32gui |
| FastAPI 端点模块 | 31 | `app/api/endpoints/*.py` |
| 虚拟机相关命中 | **0** | virtualbox/qemu/kvm/hyperv/vmrun/winrm |

---

## 1. 虚拟机：代码里没有，只有部署假设

| 搜索词 | 命中文件数 |
| --- | --- |
| `virtualbox` / `qemu` / `kvm` / `hyper-v` / `hyperv` / `vmrun` / `winrm` / `virt-manager` | 0 |
| `rdp` | 6（仅文档/描述性文字） |
| `docker` | 1（File tools 探测相关） |

**结论**：仓库里没有任何虚拟机管理代码。Win11 虚拟机只是运行载体，被代码硬依赖的其实是两件事：

1. **Windows 可交互桌面会话** —— `mabowx` 用 UIAutomation 驱动微信 4.1 客户端（`mabowx/_vendor/uiautomation/uiautomation.py` 10,852 行；`mabowx/core/win32.py`、`mabowx/ui/*`），另需 `pywin32`/`comtypes`/`pyautogui`/`PyGetWindow`（`requirements.txt` 标注 `sys_platform == "win32"`）。
2. **WSL** —— Codex / OpenCode / Antigravity 三个引擎都以 `wsl.exe` 进入 Linux 运行；终端也是 WSL 里的 ttyd+tmux。

所以「替换 Win11 虚拟机 + Codex」在代码层面等于：**替换 WSL 里的 Codex 这一层**（若不动微信），或**连 `mabowx` 一起替换**（若要去掉 Windows）。

---

## 2. Codex 专属代码（43 个文件）

### 2.1 引擎内核与生命周期（`app/services/`）

| 文件 | 行数 | 职责 | 重构后可复用性 |
| --- | --- | --- | --- |
| `codex_app_server.py` | 4,129 | JSON-RPC 客户端：进程管理、thread/turn、通知、动态工具回调、用量段、权限回读校验 | **模式可复用，实现不可复用**（协议是 Codex 专属） |
| `codex_profile_service.py` | 633 | 受管 Profile 的创建/凭据/包装脚本/`CODEX_HOME` | 概念可复用（Hermes profile 同构） |
| `codex_oauth_service.py` | 506 | ChatGPT OAuth 流程 | 需替换为 Hermes auth |
| `codex_upgrade_service.py` / `codex_update_monitor.py` | 787 / 小 | 版本检测、升级、回退 | 需替换 |
| `codex_direct.py` / `codex_direct_runtime.py` | 640 / 小 | 无工具单次生成 + 出站校验 | **接口可复用**，内部要换 |
| `codex_job_manager.py` | 415 | 任务派发、取消、未知结果处理 | 可复用 |
| `codex_access_service.py` | 291 | 按聊天计算允许工具集 | **直接复用**（宿主侧） |
| `codex_permission_service.py` / `codex_permission_runtime.py` / `codex_permission_instructions.py` | 16.7KB + … | 权限中心、权限 Profile 注入与说明 | 部分复用（权限语义要重映射） |
| `codex_skill_service.py` | 7KB | Profile-local skills 管理 | 换成 Hermes skills 目录 |
| `codex_proxy/client.py` | 2,605 | Responses 兼容转换（Gemini 走 Codex Profile） | 若不再用 Codex 可整体退役 |
| `backup_codex_profiles.py` | 9KB | 账号备份/迁移 | 需为 Hermes 重写 |

### 2.2 工具面（宿主工具，**与引擎无关，可复用**）

| 文件 | 行数 | 工具命名空间 |
| --- | --- | --- |
| `app/history/tools.py` | 421 | `history`（9 个工具） |
| `codex_browser_tool.py` + `codex_browser_proxy.py` | 1,542 + 324 | `wx_browser` |
| `codex_lens_tool.py` | 372 | `wx_lens` |
| `codex_image_tool.py` | 756 | `images` |
| `codex_news_tool.py` | 139 | `news` / `research` |
| `codex_mention_tool.py` | 3.7KB | `wechat` |
| `codex_schedule_tool.py` | 17KB | `schedules` |
| `codex_work_tool.py` + `codex_delivery.py` | 3.3KB + 426 | `work` / `artifacts` |
| `app/services/creation/tools.py` | — | `music` / `video` / `media` |
| `advisor.py` | — | `advisor` |

> 这些文件虽然以 `codex_` 命名，但逻辑是「宿主执行、Codex 只是调用方」。换引擎后**本体保留**，只需更换对外暴露方式（动态工具 → MCP 工具）。

### 2.3 引擎抽象层（**新引擎要接进来的位置**）

| 文件 | 关键符号 | 说明 |
| --- | --- | --- |
| `app/services/execution_contracts.py` | `ExecutionRequest` `ExecutionResult` `RouteCandidate` `RouteSnapshot` `ExecutionError` | 适配器契约 |
| `app/services/engine_adapters.py` | `CodexAdapter` `OpenCodeAdapter` `APIAdapter` + `AntigravityAdapter`，`create_adapter()` 439 行处按 `candidate.engine` 分发 | 新引擎在这里注册 |
| `app/services/engine_routing.py` | `EngineConfigService`（版本化 revision + 冲突检测）、`MODEL_PARAMETERS`、`BACKGROUND_ENGINES` | 路由/主备/聊天覆盖 |
| `app/services/engine_deployment.py` | `ENGINES = {codex, opencode, antigravity}`、`enabled_engines()` | 部署开关需加 `hermes` |
| `engine_probe.py` `engine_recovery.py` `engine_telemetry.py` `engine_session_store.py` `engine_reply_gateway.py` `engine_tools.py`(工具目录/权限过滤) `engine_permissions.py` | — | 通用层，按引擎分支处需逐个补 |

### 2.4 脚本与启动器

`scripts/file_tools/manage_codex_profiles.py`(1,515)、`manage_codex_skills.py`(1,063)、`run_codex.py`、`codex_gemini_gateway.py`、`scripts/launcher/codex_direct_worker.py`、`scripts/backfill_codex_usage_segments.py`、`scripts/check_codex_permissions.py`、`mabobot_launcher/codex_environment.py`（启动器里的环境检查/安装）。

### 2.5 前端与接口

- 前端：`web/assets/js/codex_center.js`、`codex_permissions.js`、`codex_skills.js`、`engine_center.js`、`terminal.js`、`image_generation.js`、`gemini_reply_settings.js`。
- 端点：`/api/codex/*`（`app/api/codex_jobs.py`、`codex_proxy.py`）、`/api/engines/*`（31 个端点模块之一，含 `deployment` `profiles` `cards` `routes` `runs` `interactions`）、`/api/terminal/*`、`/api/assistant_capabilities`。

---

## 3. WSL 桥（74 个 `.py` 提到 wsl）

| 位置 | 作用 |
| --- | --- |
| `app/services/file_tools_runtime.py` | `get_file_tools_runtime(use_wsl=…)`：`wsl.exe python3 -X utf8 probe_runtime.py` 探针；`build_codex_runtime_command()` 把 argv 包成 WSL 命令；`runtime_permission_roots()`；`CODEX_PROXY_USE_WSL` 开关 |
| `app/services/wsl_probe_guard.py` | 探针限流/并发保护，避免频繁拉起 `wsl.exe` 卡住 |
| `app/services/codex_app_server.py` (`_command`, `use_wsl`) | 引擎进程经 WSL 启动 |
| `app/services/terminal_service.py` | ttyd/tmux 会话在 WSL 发行版内；`wslpath` 转换项目路径 |
| `app/services/opencode_wsl.py`、`antigravity_wsl.py`、`antigravity_release.py` | 其它引擎的发行版选择/安装 |
| `app/services/codex_profile_service.py`、`codex_job_manager.py`、`codex_direct*.py`、`codex_news_tool.py`、`codex_skill_service.py`、`codex_upgrade_service.py` | 路径转换、命令包装 |
| `app/services/backup_service.py`、`backup_codex_profiles.py` | 备份时 `wsl.exe wslpath -w` 取 Windows 路径 |
| `app/services/shared_chrome_runtime.py` | 共享 Chrome 的 `wslpath` 转换 |
| `scripts/file_tools/probe_runtime.py` | WSL 内运行环境探测（codex 二进制、所有权、可写根） |

**含义**：WSL 是「引擎层的执行环境」，不是 Codex 私有依赖。若 Hermes 原生跑在 Windows 上，这一整层对 Hermes 不再需要，但对 `workspace__*` 隔离沙箱、浏览器、终端仍然需要（除非一并改）。注意：探针里有 `~/.hermes/node/bin` 路径——这是 Codex npm 包（`@openai/codex`）的安装位置，**历史命名巧合，与 Hermes Agent 无关**。

---

## 4. Windows 独占组件

| 位置 | 为什么必须 Windows |
| --- | --- |
| `mabowx/`（含 vendor 的 uiautomation 10,852 行） | 微信 4.1 桌面客户端 UIA 自动化、消息模型、媒体、浏览器会话 |
| `wx_bot.py`（127KB） | 微信监听/发送服务，:5555 |
| `wechat_auto_login.py`（20KB） | 启动前自动确认微信登录 |
| `mabobot_launcher/`（`application.py` 869 行、`supervisor.py` 627 行等） | pywebview/pystray/pywin32 桌面面板、托盘、开机自启 |
| `START.bat`、`start.py` | 启动入口、Python/WebView2 安装 |
| `app/services/shared_chrome_runtime.py` | 共享 Chrome 用户数据目录（Windows 侧 Chrome + CDP） |
| `app/services/file_tools_runtime.py` | `wsl.exe` 桥本身 |

`app/`、`web/`、`app/plugins/` 的其余部分是跨平台的（`docs/AI_ENGINES.md`：「Windows 启动器…Web 和微信服务继续运行在 Windows，模型、认证及受限执行进程运行在 WSL；Linux 后端仍可直接运行」）。

---

## 5. 运行状态与数据（重构要迁移/新建的表）

`data/` 在仓库中为空，以下路径来自代码与文档约定：

| 文件 | 内容 |
| --- | --- |
| `data/codex_runtime.db`（`ENGINE_EXECUTION_DB` / `CODEX_RUNTIME_STATE_DB`） | 引擎执行账本、chat→thread 映射（`CodexThreadStateStore`） |
| engine config 表（`engine_config_versions` / `engine_capabilities`，存于上述库） | 路由配置 revision、能力验证证据 |
| `data/shared_work.sqlite3` | 作品/续作跨任务协调 |
| `data/scheduled_tasks.sqlite3` | 计划任务与版本历史 |
| `data/assistant_capabilities.sqlite3` | 能力授权、最近两万条步骤 |
| `data/opencode-installation.json`、`data/opencode-wsl-target.json` | 本机安装观察（非可移植） |
| `~/.codex` 下受管 Profile 的 `CODEX_HOME` | config.toml、认证、skills、模型目录 |
| `data/terminal-tools/ttyd` | 本机终端二进制 |

---

## 6. 关键依赖（`requirements.txt` 视角）

- 跨平台主体：fastapi/uvicorn、sqlalchemy、pydantic、httpx、playwright、patchright、ddgs、litellm、openai、google-genai、Pillow、PyMuPDF、opencv、yt-dlp、psutil、loguru、PyYAML。
- Windows 专用：`pywin32>=311; sys_platform == "win32"`、`comtypes`、`pyautogui`、`PyGetWindow`、`pywebview`、`pystray`（后四个未加平台限定，Linux 上需自行规避）。
- 外部二进制：`wsl.exe`、`ttyd ≥ 1.7.0`、`tmux`、ffmpeg、Chrome/Chromium。

---

## 7. 与「Hermes」字样的历史混淆点（避免误导）

- `app/services/codex_proxy/client.py:160`、`codex_direct.py:410`、`scripts/file_tools/probe_runtime.py:216` 出现 `~/.hermes/node/bin`：这是 `@openai/codex` 的 npm 安装路径。
- `docs/releases/v3.2.2.md`、`app/services/retired_model_routes.py` 提到 "Hermes 模型路由"：是被清理的旧功能名，与 Hermes Agent 无关。

即：本仓库与 Hermes Agent 目前**没有任何代码级关联**，属全新接入。
