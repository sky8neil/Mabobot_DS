# 实施记录：P3 —— Hermes Skills 管理面、提示词与配置向导

日期：2026-12-18 ／ 分支：`feat/hermes-engine`（未 commit）

补齐 10 号 §7.2 留下的「Skills 管理面」缺口，并顺手把仍带 Codex 痕迹的提示词、
配置向导（06 号 §0）改成 Hermes 可用的路径。`tests/hermes` 从 43 → **51 passed**。

## 1. Hermes Skills 管理面

| 文件 | 变化 |
| --- | --- |
| `app/services/hermes_skill_service.py`（新） | 直接管理 `$HERMES_HOME/skills` 与 Hermes 自己的 `config.yaml`，**不再走 WSL / 子进程 / fcntl** |
| `app/api/endpoints/codex_skills.py` | 路由按 Profile 的 engine 分发：`hermes` → `HermesSkillService`，其余 → 原 `CodexSkillService`；HTTP 契约与错误码表不变（前端 `codex_skills.js` 零改动） |
| `app/api/endpoints/engines.py` | `GET /profiles/{id}/skills` 增加 `hermes` 分支（`engine=hermes, supported=True`） |

### 1.1 存储映射

| 概念 | Codex（旧） | Hermes（新） |
| --- | --- | --- |
| Skill 目录 | `CODEX_HOME/skills/<name>/SKILL.md` | `$HERMES_HOME/skills/<name>/SKILL.md`（默认 `%LOCALAPPDATA%\hermes`，可被 `HERMES_HOME` 覆盖，与 Hermes 自身 `get_hermes_home()` 一致） |
| 系统 Skill | `.system/` 子目录 | **`skills/.bundled_manifest` 里列出的名字**（Hermes 自带的 bundled skills 就种在同一个目录里，父目录可能是分类子目录如 `mlops/inference/...`），只读 |
| 启停 | `config.toml` 的 `[[skills.config]]` 块 | Hermes `config.yaml` 的 `skills.disabled`（全局）+ `skills.platform_disabled.api_server`（读时并集，写入时两处都去名）；第一次写前留 `config.yaml.bak-mabobot-skills` |
| 手改备份 | 历史目录 | `$HERMES_HOME/.mabobot-skills-history/<name>/<ts>-<rand>.md` |
| 回收站 / 暂存 / 锁 / 审计 | profile 目录内 | `$HERMES_HOME/.mabobot-skills-{trash,staging}`、`.mabobot-skills.lock`（`filelock`，Windows 可用）、`.mabobot-skills-audit.jsonl` —— 都在 `skills/` 之外，Hermes 扫描不会看到 |

### 1.2 操作与现状

- **list/get**：扫 `skills/**/SKILL.md`（沿用 Hermes 的排除规则：`.git/.hub/.venv/node_modules/__pycache__` 与 skill 内的 `references/templates/assets/scripts` 支持目录）；返回 `scope/enabled/editable/valid/origin/size/modified_at/has_supporting_files`，counts 里 `profile/system/disabled/trash`。
- **create**：instruction-only，name 规则与旧服务一致（小写字母数字 + 单连字符，≤64），frontmatter 用 JSON 字符串写 `name/description`；与已有/系统 Skill 重名 → 409。
- **update**：仅 `profile` 作用域；frontmatter `name` 必须等于目录名；改前把旧 `SKILL.md` 存历史目录。
- **set-enabled**：改 Hermes `config.yaml`（下一轮新会话生效 —— 待 Win11 上实测确认 `skills` 的加载时机）。
- **archive / trash / restore**：目录搬移 + `metadata.json`，恢复时带回 `was_enabled` 的禁用态。
- **install-github**（不依赖 git）：`api.github.com/repos/{o}/{r}/commits/{ref}` 取 commit SHA（ref 本身就是 40 位 hex 则直接用）→ `codeload.github.com/.../tar.gz/<sha>` 流式下载（≤512 MiB、5 分钟截止）→ **只解出 `<repo>-<sha>/<skill_path>/`**；遇到 symlink/硬链/设备文件/路径穿越直接拒绝；文件数 ≤25000、单文件 ≤64 MiB、解压总体积 ≤512 MiB；SHA-256、commit、文件数写进 `.mabobot-origin.json`；先落暂存目录、`os.replace` 原子移入；**不执行任何第三方代码、不装依赖**（`dependency_files` 只登记）。

### 1.3 已知边界（写进文档，不藏）

- 单 gateway 部署只有一个 Hermes home，**所有 Mabobot Hermes Profile 共用这一份 Skills**（Hermes Profile 在 Mabobot 里只是选模型的条目）。要按 Profile 隔离得开第二个 gateway（05 号文档的结论）。
- Hermes `platform_toolsets.api_server` 只开 mabobot，Skills 只是模型可读文档，不会带进额外工具（R-S7 的后半段天然成立）。

## 2. 测试

`tests/hermes/test_hermes_skills.py`（新，8 条）：
bundled/system 与自定义分离、create 校验与重名、update 备份与 name 不符拒绝、set_enabled 写 config.yaml 并识别 `platform_disabled.api_server`、archive→trash→restore 保留禁用态、GitHub 安装（mock `api.github.com` + `codeload`，只取子目录、记 commit）、拒绝 tar 内 symlink / 找不到路径 / 下载 404、API 层按引擎分发。

```
cd /home/Mabobot_DS && PYTHONPATH=. .venv/bin/python -m pytest tests/hermes -q
# 51 passed
```

## 3. 提示词与配置向导

| 文件 | 变化 |
| --- | --- |
| `app/assistant/prompt_defaults.py` | 默认规则文本去 Codex 化：`一条用户消息对应当前一个 Codex turn` → `…当前一个助手回合（turn）`；`代码模式返回的是元数据 JSON…` → 改为引擎中立（支持图像输入的引擎直接得到图像内容），原 code-mode 说明保留为“若返回 data:image/ URL 则提取给 image()” |
| `mabobot_launcher/setup_wizard.py` | 新增 `probe_hermes()`（`hermes.exe` 是否存在 + `/health` 是否 `ok` + 版本）、`_hermes_profile_status()`（默认 Hermes Profile 是否已建）；`ACTIONS` 加 `hermes`（Windows 下跑 `scripts/launcher/prepare_hermes.ps1`）；`codex` 未启用但 `hermes` 启用时，文案不再把用户赶去 OpenCode |
| `scripts/launcher/prepare_hermes.ps1`（新） | PS 5.1 兼容：官方 `install.ps1 -NonInteractive -SkipBrowser -NoGatewayService`，装完校验 `hermes.exe --version` |
| `mabobot_launcher/ui/setup_wizard.js` / `index.html` | 有 `checks.hermes` 时运行时卡片、按钮、汇总表走 Hermes 文案（不再一律显示 Codex/WSL）；`data-setup-link` 指到 `engines` |
| `.env.example` | 增加 `HERMES_HOME` 占位与默认值说明 |

## 4. 还没做（诚实清单）

1. ~~**聊天测试台走 Hermes adapter**~~ → **已做（16 号 §4）**：`base_source` / `prepare_comparison` 引擎中立 +
   `HermesLabSession`（复用 `HermesAdapter`）+ `authorize_context` 的 lab 分支；`POST /api/assistant/test-lab/sessions`
   对 Hermes 聊天不再 422（真机未验，见 16 号 §4「诚实清单」）。
2. ~~**备份迁移包**（`mabowx-v2-engines-v1`）未纳入 Hermes 的 `config.yaml` / skills~~ → **已做（16 号）**：
   归档前缀 `.hermes/`，含 `config.yaml` + `skills/`（`portable_config` 里的 hermes profile 是 P1 做的）。
3. `last30days` / `ppt-master` 的迁移与真机回归（要 Win11 起来后，用本文件 §1 的服务装进
   `$HERMES_HOME/skills` 再跑 `news.research`）——**P6 已装、skills 列表已能在真机列出（17 号 §2.3），
   但 `news.research` 那一步仍未跑**。
4. 真实微信链路回归——**P8 未做：Win11 无聊天数据、微信未登录（17 号 §4.1）**。
5. ~~Skills 启停的「下一轮立即生效」~~ → **P6 已真机实测（15 号）**。

## 5. Win11 状态（2026-12-18 23:22 更新：暂停恢复尝试）

**时间线**

| 时间 | 事件 |
| --- | --- |
| ~22:00 | 上次重启（启用 WSL 两个 Windows 功能后）→ 请稍候 → 欢迎（自动登录）→ 全黑；135/445/3389 通，**SSH 22 不通** |
| 22:27–22:30 | 本机 `virsh screenshot` 纯黑；`virsh domstate=running`、`cpu.time` 持续增长（guest 在忙）；端口 135/445/3389 通 |
| 22:45:56 | （原计划的 15 分钟 T+0 守护脚本提前退出，未执行到重启） |
| 22:59:34 | `virsh reboot win11` 下发，guest 未响应（后续 CPU/画面不变） |
| 23:01:43 | **`virsh reset win11` 强制重启一次**（唯一一次） |
| 23:02 | 画面：TianoCore UEFI 启动画面（转圈） |
| 23:05–23:11 | 「请稍候」 |
| 23:16 | 「**更新正在进行中。请不要关机。**」——Windows 在装更新（解释了长时间 CPU 占用） |
| 23:22 | 画面又变**纯黑**；22/3389/445 都不通，SSH 2222 不通；`cpu.time` 仍在增长（20805410626000） |

**按约定**：15 分钟未起 → 已强制重启一次；重启后再等 20 分钟（到 23:21:43）仍不可用 → **暂停对 Win11 的恢复尝试**（不再重启）。

**已确认的事实 / 可用线索**

- guest 不是死的：CPU 持续占用、磁盘读写活跃、曾显示更新提示与「请稍候」。
- 22:00 那次重启后 135/445/3389 曾通（说明 Windows 服务已起、RDP 已开）；**SSH 22 一直没起来**。
- Administrator 密码在 `/root/win11-vm-prep/autounattend.xml`（`wsxyhong`），RDP 曾用 3389 直连确认可通；
  本机已装 `smbclient` / `xfreerdp3` / `xvfb` / `python3-impacket`（smbclient 用 `-p 1445` 经 SSH 隧道
  `ssh -N -f -L 127.0.0.1:1445:192.168.122.11:445 8c12g` 实测可读 C$）。
- 下一步（下个时间窗再做）：先静置等更新跑完（嵌套 VM 慢）；起来后查 `C:\Windows\Logs\CBS`、
  `Get-WindowsOptionalFeature -Online -FeatureName Microsoft-Windows-Subsystem-Linux,VirtualMachinePlatform`
  和 `sshd` 服务启动类型；必要时用 RDP/SMB 通道排查黑屏（自动登录后的 shell 未起来）。
