# 15 · 实施记录 P6：Skills 收尾（last30days / ppt-master → Hermes skills，Q3 / S8）

日期：2026-12-19 ／ 分支：`feat/hermes-engine`（未 commit）
前置：01 §7（R-S1…R-S8）、Q3 = ① 迁到 Hermes skills 后本机实测；11 号「还没做 3/5」。

---

## 0. 一句话

两个技能按 P3 的 GitHub 安装链路重新装进了 Win11 的 Hermes skills 目录（`%LOCALAPPDATA%\hermes\skills\`），`last30days` 的 runner 改成先找 Hermes skills、再回退旧 Codex 路径；Win11 上 `hermes skills list` 能列出两者且启用；S8（启停是否立即生效）在 Win11 用 `hermes config set skills.disabled` 实测过：**改完下一次扫描就生效，不用重启**。

---

## 1. 代码改动

| 文件 | 改动 |
| --- | --- |
| `scripts/file_tools/run_last30days.py` | 新增 `_hermes_home()`（HERMES_HOME → Windows `%LOCALAPPDATA%\hermes` → `~/.hermes`，与 `hermes_skill_service.default_hermes_home` 同规则）、`_skill_candidates()`、`find_skill()`：先找 `<hermes>/skills/last30days`，没有再回退 `~/.codex/mabobot-profiles/<profile>/skills/last30days`（Codex 灰度期仍可用）；符号链接目录不认 |
| `scripts/file_tools/probe_runtime.py` | `_candidate_path()` 增加 `_hermes_node_dirs()`：把 Hermes 自带的 Node（Windows 下 `%LOCALAPPDATA%\hermes\tools\node-<ver>-win32-x64`，4c6g/Win11 实测为 `node-26.15.1-win32-x64`）按版本倒序排进 PATH；原来的 `~/.hermes/node/bin` 只覆盖 Linux 布局 |
| `tests/hermes/test_p6_last30days_hermes.py`（新） | 5 个测试：优先 Hermes skills、回退旧 Codex 路径、符号链接被拒、缺失时报错（`find_skill`/`run`）、Hermes 自带 node 出现在 PATH 且新版本优先 |

**测试**：`pytest tests/hermes -q` → **84 passed**（P5 后 79 + 本次 5）。

---

## 2. Win11 实机安装（两个 Skill）

用 P3 的 `hermes_skill_service.install_github_skill()` 在 4c6g 的临时 `HERMES_HOME` 走了一遍**真实 codeload 安装**，再拷进 Win11：

| Skill | 仓库 / 子路径 | commit | 文件数 / 大小 |
| --- | --- | --- | --- |
| `last30days` | `mvanhorn/last30days-skill` → `skills/last30days`（main） | `ceebdb425d4b` | 209 / 5.1 MB（含 `scripts/lib/vendor/bird-search/package.json`，**未装依赖、未执行脚本**） |
| `ppt-master` | `hugohe3/ppt-master` → `skills/ppt-master`（main） | `5286e184c60c` | 13215 / 40 MB（含 `requirements.txt`，同样未装依赖） |

落地位置：`C:\Users\Administrator\AppData\Local\hermes\skills\{last30days,ppt-master}`。

**搬运方式踩过的坑**：`tar -xzf -` 走 PowerShell 的 bsdtar 遇到中文文件名会报 `Invalid empty pathname` 并半途中止（`ppt-master/templates/brands/...` 里有中文目录名）。改成 **Python `zipfile` 打 zip（带 UTF-8 标志）→ scp → PowerShell `Expand-Archive`** 才完整（13k 文件大约 3–4 分钟，Expand-Archive 很慢，跑完记得确认 zip 已删）。

---

## 3. 验收

| 项 | 结果 | 证据 |
| --- | --- | --- |
| Hermes 认得这两个 Skill | 通过 | Win11 `hermes skills list`：`last30days … local … enabled`、`ppt-master … local … enabled` |
| Q3：last30days 在 Hermes skills 路径下能跑 | 通过（Linux 侧） | 4c6g 用 `.venv`（Py3.13 + node v24）`HERMES_HOME=<staging>` 跑 `scripts/file_tools/run_last30days.py --profile dai-hermes`：`elapsed 6.8s`，`hackernews: ok, 6 items`；`reddit: unreachable`（来源状态如实返回，不报错） |
| Q3：Windows 上 bird.py | **未验证** | Win11 目前没有 Python 3.12+ 也没有 Mabobot 项目（见 §4） |
| S8：启停是否下一轮立即生效 | 通过（CLI 实测） | `hermes config set skills.disabled '["ppt-master"]'` → 立刻 `hermes skills list --enabled-only --source local` 只剩 `last30days`；`hermes config unset skills.disabled` → 两者都回来。全程未重启 gateway |
| P3 的 config 形态与 Hermes 源码一致 | 通过 | Win11 `hermes-agent\hermes_cli\skills_config.py`：`skills.disabled` / `skills.platform_disabled.<platform>`；`agent\skill_utils.py` 按 config.yaml 版本做缓存，文件一变缓存即失效 |

> 注：`hermes config set skills.disabled …` 会提示「not a recognized config key — it was saved anyway」，但它确实被读取（见上表 S8 那行）；P3 直接写 `config.yaml` 的 `skills.disabled` 是同一条路径。

---

## 4. 还没做 / 部署时要做的

1. **Win11 上真跑一次 `news.research`**（需要 Mabobot 项目部署到 Win11）：runner 要求 `sys.executable` 是 Python ≥ 3.12（项目自己的 venv / .env 都还没在 Win11 建），还需要 `data/last30days.json` 配 `enabled/profile_id/task_ids`；X 源还需要本机 Firefox 登录态。
2. **Node 依赖**：runner 要求 PATH 里能找到 Node ≥ 22；Win11 目前系统 PATH 里没有 node，但 Hermes 自带 `%LOCALAPPDATA%\hermes\tools\node-26.15.1-win32-x64\node.exe`（v26.15.1），本次已让 `probe_runtime._candidate_path()` 把这目录排进去 —— 部署后跑一次 `run_last30days.py` 确认能取到。
3. **Hermes gateway 目前没在 8642 上跑**（`/health` 连不上，计划任务 `Hermes_Gateway_*` 应该是停了/没自启成功），不属于 P6，留给 P8 真机联调时查。
4. **`ppt-master` 的 Python 依赖**（`requirements.txt`）按策略没自动装；真正要用时再按技能文档装。
5. `last30days` 的 X 源（bird）在 Windows 上的 Cookie 读取仍是老问题（Firefox 登录态），4c6g 上没测 X 源（无 Firefox），等 Win11 部署后再测。
