# 12 · 无 WSL 之后的 `workspace__*`：改走「SSH 到宿主机」执行（方案）

日期：2026-12-19 ／ 分支：`feat/hermes-engine`（未 commit）
**状态：已实施 → 见 [13-实施记录-P4-workspace-SSH执行端.md](13-实施记录-P4-workspace-SSH执行端.md)（含 3 处有意偏差与验收结果）。**
前置：D2「Hermes 原生跑 Win11、不部署 WSL」；2026-12-19 已把 Win11 的 WSL 两个功能**禁用**、`wsl.exe`/`wslapi.dll` 改名、`lxss` 删除（见对话记录，无独立文档）。**保留 WSL 只做沙箱（Q1①）已作废。**

---

## 0. 一句话

Win11 上没有 Linux 了 → `workspace__*` 的执行端搬到**宿主机 8c12g**：Win11 用 `ssh -T` 拉起同一个 `opencode_worker.py`，宿主机侧跑 `RestrictedExecutor`（bwrap）；Windows 的 C 盘通过 cifs 挂到宿主机，路径映射由 `/mnt/c/...` 换成 `/mnt/win11/...`。

---

## 1. 三处 WSL 依赖，逐条「能不能走 SSH」

| # | 依赖 | 能否 SSH 到宿主机 | 结论 |
| --- | --- | --- | --- |
| 1 | `workspace__execute/read_file/write_file/export` + `RestrictedExecutor` | **能**，但要先跨过 3 个关键难点（路径 / 隔离 / 取消，见 §3） | **采纳**（本文件） |
| 2 | 终端页 `terminal_service`（ttyd + tmux） | 能，而且最容易（宿主上本来就跑着 ttyd/tmux） | **不做**：Q2 已定「去掉终端页」，Hermes 下 `terminal_service` 只认 codex/opencode，直接判「引擎或 Profile 无效」，符合该决定 |
| 3 | `last30days` 早间新闻技能 | 能，最贴合这种「跑个脚本拿文本」的用法 | **采纳**（不用 SSH：迁到 Hermes skills 后本机原生跑，见 Q3①；`bird.py` 仍需实测） |

> 顺序：**3 → 1**，2 不动。

---

## 2. 现在的链路（为什么必须改）

```text
模型调 workspace__execute
  → EngineToolsToolSet(engine_tools.py:214) → RestrictedExecutor(workdir=…)(:218)
  → RestrictedExecutor._execute() os.name == "nt" 分支（restricted_executor.py:48-68）
      → opencode_wsl.worker_command()（opencode_wsl.py:30-44）
          → ["wsl.exe","--exec","python3","-u","<...>/opencode_worker.py","--project-id","xxxxxxxx"]
      → ProcessBridge 走 stdin/stdout JSON 行
      → worker 的 workspace 方法（scripts/launcher/opencode_worker.py:174）
          → RestrictedExecutor(workspace=<_as_wsl_path() 得到的 /mnt/c/...>)
          → posix 分支：bwrap --unshare-all … --bind <workspace> /workspace -- /bin/sh -c <cmd>
```

关键点：

- `restricted_executor.py:56` 传的是 `_as_wsl_path(self.workspace)`（`file_tools_runtime.py:39`，**写死** `C:\x` → `/mnt/c/x`）。
- 模型和工具看到的路径永远是虚拟的 **`/workspace/...`**（bwrap 里 bind 过去的），`history__files` 返回的 `directory` 也是 `/workspace/<rel>`（`engine_tools.py:286`）。
- `workspace__read_file` / `write_file` 也**不是本地读写**，同样走 executor（`engine_tools.py:224` 往 python 里塞 `assert p.is_relative_to('/workspace')`）。
- 只有 `workspace__export`（`engine_tools.py:309` `_export_workspace_files`）是**本地**读 `self.access.workdir`。

⇒ 所以换执行端时**只影响「谁跑 bwrap」这一层**，`/workspace` 这套虚拟路径完全不用动。

---

## 3. SSH 方案设计

### 3.1 拓扑

```text
Win11 (app/Mabobot)
   └─ ProcessBridge(["ssh","-T","-o","BatchMode=yes","-o","LogLevel=ERROR",
                     "-i", <key>, "-p",19981, "mabobot-worker@192.168.122.1",
                     "python3 -u /opt/mabobot-worker/opencode_worker.py --project-id xxxxxxxx"])
         │  stdin/stdout JSON 行（和 WSL 时完全一样）
         ▼
8c12g（宿主机，libvirt 宿主）
   ├─ sshd:19981（已有）— forced command，只允许 worker
   ├─ /opt/mabobot-worker/opencode_worker.py + app/services/* 只读副本
   ├─ /mnt/win11  ← cifs 挂载  //192.168.122.11/C$
   └─ RestrictedExecutor(posix) → bwrap --unshare-all … --bind /mnt/win11/Users/... /workspace
```

实测前提（今天已确认）：

- 8c12g：`/usr/bin/bwrap` 存在、`/proc/sys/kernel/unprivileged_userns_clone = 1`、`virbr0 = 192.168.122.1/24`、`sshd` 监听 `0.0.0.0:19981`。
- Win11：`C:\Windows\System32\OpenSSH\ssh.exe` 存在。
- 之前实测：从 8c12g 用 `smbclient` 读 `C$` 成功（可用 Administrator 凭据挂 cifs）。

### 3.2 难点 A：路径能不能对得上

| 步骤 | 做法 |
| --- | --- |
| 宿主看得见 Win11 的目录 | `mount -t cifs //192.168.122.11/C$ /mnt/win11 -o username=Administrator,password=…,vers=3.0`（systemd mount，开机自动挂） |
| 映射函数 | 新增 `_as_executor_path()`：`C:\a\b` → `/mnt/win11/a/b`（替换 `_as_wsl_path` 的 `/mnt/c` 前缀；改用 `MABOBOT_WORKSPACE_MOUNT` 配置，默认 `/mnt/win11`） |
| `RestrictedExecutor._execute` nt 分支 | 传 `_as_executor_path(self.workspace)` 给 worker |
| 模型/工具侧 | **零改动**：bwrap 里仍是 `/workspace`，`history__files`、`/workspace/...` 虚拟路径不变 |
| `workspace__export` | 本地（Win11）读 `self.access.workdir`，本来就不经过 Linux，不用改 |

坑（要写进实现）：

- **大小写**：cifs 不区分大小写，但 `RestrictedExecutor` 里 `p.is_relative_to('/workspace')` 是纯字符串比较（`/workspace/X` vs `/workspace/x`）。Windows 侧给的相对路径沿用原样即可，不要做规范化。
- **`_size()` 会走 SMB**：`restricted_executor._size()` 递归 `os.walk` workspace 统计 128 MiB 配额——在 cifs 上每步都是网络往返。要么缓存、要么限深度、要么改用 `stat` 前先看目录 mtime。要实测。
- **挂载权限**：cifs 用的是 administrator 凭据 → 挂载点本身只在宿主 root/worker 账号可读。要确认 `mabobot-worker` 能进（`chmod 750` + 组）。
- 备选（不选）：把 workspace 根挪到宿主机（SMB 共享回 Win11）——要改 `access.workdir` 的生成逻辑，牵动面大。

### 3.3 难点 B：隔离（这是安全模型的重设）

**现状（WSL）**：`RestrictedExecutor` 假定「命令在 WSL 里跑，宿主 socket 不转发」——所以模型能跑到的最多是 WSL 的 bash。

**改 SSH 之后**：Win11 上的进程直接拿到了 8c12g 的 shell。8c12g 上还跑着 opencode、agy、两个 node 服务、x-ui、docker……所以必须把这条通道单独锁死：

| 层 | 做法 |
| --- | --- |
| 账号 | 新建 `mabobot-worker`（无 sudo、不在 docker 组、shell `/usr/sbin/nologin`） |
| sshd | `authorized_keys` 里该 key 加 `restrict,command="/opt/mabobot-worker/forced.sh"`：`restrict` 禁 pty / 端口转发 / agent 转发 / X11；forced command 只允许跑 worker（检查 `SSH_ORIGINAL_COMMAND`，只接受 `python3 -u …/opencode_worker.py --project-id <8位hex>` 这一种） |
| 执行 | 仍是 `RestrictedExecutor` 的 posix 分支：`bwrap --unshare-all --ro-bind /usr /usr --bind <workspace> /workspace --clearenv --setenv PATH /usr/bin:/bin` + `RLIMIT_CPU/FSIZE/NOFILE/AS` —— 和 WSL 时期同一套隔离 |
| 网络 | `public_network=True` 时 `WorkspaceNetwork`（`workspace_network.py`，unix socket 代理 bind 到 `/run/mabobot-egress.sock`）在宿主机上跑；只在授权时开 |
| 不泄漏 | 不 bind `/home`、不 bind docker.sock、不给 `/etc`；`--clearenv` |

⚠️ **明确接受的降级**：隔离强度**低于**「在 WSL 里跑」——bwrap 是进程级命名空间（不是 VM），且 worker 账号与宿主其他服务同机。要写进 01 的验收里（R-W6）。

### 3.4 难点 C：取消语义

- 现状：`cancelled()` = worker 的 `closing.is_set`（ProcessBridge 关闭 / stdin 断）。
- 改 SSH 后：`ProcessBridge.close()` → 关掉本地 `ssh` 的 stdin → ssh 退出 → 远端 sshd 给 worker 的 stdin 送 EOF → worker 主循环退出、`closing.set()` → `RestrictedExecutor` 的 `cancelled()` 触发 → kill bwrap 进程组。
- **待验证**：`ssh -T` 在 stdin EOF 时是否立刻断开（不是 `-N`；`-T` 无 pty）。以及远端 worker 超时后是否把 bwrap 子进程清干净（现在靠 `os.killpg`）。
- 兜底：worker 自带 `timeout`（`RestrictedExecutor(timeout=…)` 20 s 上限），不依赖「取消传播」也能收尾。

### 3.5 时延 / 依赖面

- 每次 `workspace__*` 调用都要起一次 ssh（ProcessBridge 每次新建）→ 首次握手 0.2–0.5 s（`ControlMaster` 可摊薄，但先不做）。
- 断链 = 立即报错（和现在 WSL 熔断一样：`ExecutionError`），不拖死本轮。
- Win11 需要**一把通往宿主的 SSH 私钥**（放进 `data/` 或 `$HERMES_HOME` 同级，权限收紧）；宿主机是单点。

---

## 4. 改动清单（文件级）

| 文件 | 改动 |
| --- | --- |
| `app/services/opencode_wsl.py` | `worker_command()`：nt 分支按 `MABOBOT_WORKSPACE_EXEC`（`ssh` / `none`）分派；ssh 时拼 `ssh -T -o BatchMode=yes -o LogLevel=ERROR -i <key> -p <port> <user>@<host> python3 -u /opt/mabobot-worker/opencode_worker.py --project-id <id>`。注意 `worker_command()` 也被 OpenCode 引擎的 worker 用（`WslOpenCodeRuntime`）——**要拆开**，别让 OpenCode profile 走错 |
| `app/services/file_tools_runtime.py` | 新增 `_as_executor_path()`（按 `MABOBOT_WORKSPACE_MOUNT` 映射 `C:\` → `<mount>/`）；保留 `_as_wsl_path` 给已退役的调用方 |
| `app/services/restricted_executor.py` | nt 分支：`_as_wsl_path` → `_as_executor_path`；其余不动（posix 分支原样） |
| `scripts/launcher/opencode_worker.py` | 不动（`workspace` 方法已存在） |
| `app/services/engine_tools.py` | 不动（`/workspace` 虚拟路径语义不变）；但 `workspace__*` 的 **description** 要改口径（「isolated Linux workspace」→ 说明执行端是宿主机沙箱） |
| `.env.example` | 新增：`MABOBOT_WORKSPACE_EXEC`（`ssh`/`none`）、`MABOBOT_WORKSPACE_SSH_HOST`、`…_PORT`、`…_USER`、`…_KEY`、`MABOBOT_WORKSPACE_MOUNT`（默认 `/mnt/win11`） |
| host（8c12g） | 建账号 `mabobot-worker` + key + `restrict,command=` forced command；`/opt/mabobot-worker/` 放 `opencode_worker.py` + `app/services/{restricted_executor,workspace_network,execution_contracts}.py` 只读副本；cifs 挂载 `/mnt/win11`；确认 `bwrap` |
| `app/services/engine_probe.py` / 启动检查 | 新增「workspace 执行端自检」：ssh 连通性 + `bwrap --version` + 挂载点存在，缺失时 `workspace__*` 明确 `unavailable` 而不是抛 500 |
| `tests/hermes/` | 新增 `test_workspace_ssh.py`：路径映射、命令拼装（含注入字符拒绝）、`MABOBOT_WORKSPACE_EXEC=none` 时 `workspace__*` 返回明确错误、worker 命令只接受合法 project-id |

---

## 5. 部署步骤（待做）

1. 8c12g：`useradd mabobot-worker -m -s /usr/sbin/nologin`；生成 key（私钥放 Win11）；写 `~/.ssh/authorized_keys` 加 `restrict,command=…`。
2. 8c12g：`/opt/mabobot-worker/` 放 worker + 三个服务模块（只读，worker 账号可读）。
3. 8c12g：cifs 挂 `/mnt/win11`（凭据放 `/etc/mabobot/win11.cred`，600 root）；确认 `mabobot-worker` 可读写 workspace 子目录。
4. Win11：把 ssh key 放到项目 `data/workspace-ssh/`（ACL 只限管理员）；`.env` 写 `MABOBOT_WORKSPACE_EXEC=ssh` 等。
5. Win11：`ssh -T mabobot-worker@192.168.122.1 -p 19981 'python3 -u /opt/mabobot-worker/opencode_worker.py --project-id deadbeef'` 手工冒烟（应能收发一行 JSON）。
6. 跑验收（§6）。

---

## 6. 验收（R-W 需求条目）

- **R-W1**：聊天里 `workspace__execute` 能跑 `python3`、能读 `history__files` 摊出的目录并 `workspace__export` 出文件（= 既有端到端场景仍成立）。
- **R-W2**：越界/符号链接被拒（`outside workspace`、`unsafe_workspace`），写入只能落在 workspace 内。
- **R-W3**：128 MiB 配额、20 s 超时、取消（`cancel` 后不再有进程残留）。
- **R-W4**：未授权聊天调用被拒（权限体系不变）。
- **R-W5**：执行端不可用（ssh 不通 / bwrap 缺失 / 挂载丢失）时返回**明确**错误（`sandbox_unavailable` 之类），不悬挂、不落半成品。
- **R-W6**：`mabobot-worker` 除了 worker 命令之外什么也做不了：不能登 shell、不能 `cat` 宿主其他文件、不能端口转发、不能读别的目录。
- **R-W7**：`MABOBOT_WORKSPACE_EXEC=none` 时 `workspace__*` 从工具目录里消失（或返回固定的「本部署未启用」文案），聊天其余能力不受影响。

---

## 7. 风险与待验证

| # | 风险 | 验证方法 |
| --- | --- | --- |
| 1 | cifs 上 `_size()` 太慢（128 MiB 配额每轮 os.walk） | 实测一次真实 workspace 的 `workspace__execute` 耗时 |
| 2 | `ssh -T` 的 stdin EOF 是否真的让远端 worker 退出（取消语义） | 手工起 ssh，Ctrl-D，看远端进程是否消失 |
| 3 | bwrap 在宿主机（有 docker/其他服务）是否受 AppArmor/userns 策略影响 | 直接跑一条 `bwrap --unshare-all … true` |
| 4 | 宿主机是单点，且与其它服务同机（隔离弱化，见 §3.3） | 由你确认可接受；若要更强，退路是另起一台小 VM 专跑 worker |
| 5 | Win11 → 192.168.122.1:19981 是否被宿主防火墙放行 | 实测 `ssh -T` 冒烟 |
| 6 | 凭据落盘（cifs 密码、worker 私钥） | 600 权限 + 不进 git；`data/` 已 gitignore |
