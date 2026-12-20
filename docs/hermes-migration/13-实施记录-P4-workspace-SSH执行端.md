# 13 · 实施记录 P4：`workspace__*` 执行端走 SSH 到宿主机（D12）

日期：2026-12-19 ／ 分支：`feat/hermes-engine`（未 commit）
前置：12 号方案；P0–P3 已完成（08–11 号）。本次只动「谁跑 bwrap」这一层，模型/工具看到的 `/workspace` 虚拟路径没变。

---

## 0. 一句话

Win11 侧 `RestrictedExecutor` 的 nt 分支改成走 `ssh -T` 拉宿主机 8c12g 上的**精简 worker**，宿主机用 `RestrictedExecutor`（bwrap）跑，Win11 的 C 盘经 cifs 挂在 `/mnt/win11`。宿主机侧账号/密钥/强制命令/挂载已就位并做了真机验收。

---

## 1. 代码改动（4c6g 工作区）

| 文件 | 改动 |
| --- | --- |
| `app/services/workspace_exec.py`（新） | 执行端选择：`exec_mode()`（`ssh`/`none`/`local`，无效值 fail-closed）、`mount_point()`、`map_windows_path()`、`executor_path()`、`worker_command()`（拼 `ssh -T …`，对 host/user/port/key 全部正则校验，host 不许以 `-` 开头）、`self_check()`（ssh 连通 + bwrap + 挂载点） |
| `scripts/launcher/workspace_worker.py`（新，精简 worker） | 只认 `ping` / `workspace` 两个方法；JSON 行协议与旧 worker 相同；stdin EOF → `closing.set()` → bwrap 进程组被杀；**`_checked_workspace()` 要求 workspace 必须在 `MABOBOT_WORKSPACE_MOUNT` 之下**（R-W6） |
| `app/services/restricted_executor.py` | nt 分支抽成 `_execute_ssh()`：`none` → `workspace_disabled`；桥断/ssh 不通（`interrupted_unknown`）→ 统一映射成 `sandbox_unavailable`；posix 循环里 `_size()` 从每 50 ms 改为 **1 Hz**（cifs 上递归统计是网络往返，2300 文件一次 ~55 ms） |
| `app/services/engine_tools.py` | `tool_catalog()`：`exec_mode() == "none"`（或取值非法）时过滤掉全部 `workspace__*`（R-W7）；`workspace__execute` 描述改为「宿主沙箱端点」口径 |
| `app/services/file_tools_runtime.py` | 新增 `_as_executor_path()`（转发到 `workspace_exec.executor_path`）；`_as_wsl_path` 原样保留给已退役调用方 |
| `app/api/endpoints/engines.py` | 新增 `GET /api/engines/workspace-exec` → `workspace_exec.self_check()` |
| `.env.example` | 新增 `MABOBOT_WORKSPACE_EXEC` / `_SSH_HOST` / `_SSH_PORT` / `_SSH_USER` / `_SSH_KEY` / `MABOBOT_WORKSPACE_MOUNT` |
| `tests/hermes/test_workspace_ssh.py`（新） | 23 个测试：模式默认值与 fail-closed、路径映射/越界拒绝、命令拼装与注入拒绝、`self_check` 三种失败、`_execute_ssh` 往返/错误透传/端点不可用/禁用、Windows 分支分派、目录过滤（none / 非法值）、worker 协议（ping / 拒绝 mount 之外路径 / 拒绝未知方法 / 非法 project-id） |

**测试**：`python -m pytest tests/hermes -q` → **74 passed**（P3 的 51 + 本次 23）。

### 与 12 号方案的 3 处偏差（均为有意）

1. **没有复用 `opencode_worker.py`**，新写了 `workspace_worker.py`。原因：`opencode_worker.py` 顶层要 import `opencode_runtime`/`opencode_mcp` 整套 OpenCode 栈；精简 worker 只依赖 `restricted_executor` + `execution_contracts`，宿主机副本小、可攻击面小，也不必装 OpenCode 的依赖。协议帧与旧 worker 完全一致（`ProcessBridge` 无改动）。
2. **没有改 `opencode_wsl.worker_command()`**，而是放进了新模块 `workspace_exec.py`。原因：`worker_command()` 还被 OpenCode 引擎（`WslOpenCodeRuntime`）共用，改它会把 OpenCode profile 也带去 SSH；12 号里的「要拆开」就是这条。
3. **`RestrictedExecutor._size()` 改成 1 Hz 采样**。原因：12 号风险 1 实测确认了——cifs 上 2300 个文件一次 `os.walk` ≈ 55 ms，原来 50 ms 一轮循环等于半个核白烧。

---

## 2. 宿主机 8c12g 侧实际配置（已做）

| 项 | 内容 |
| --- | --- |
| 账号 | `mabobot-worker`（系统账号，uid 994 / gid 984，home `/var/lib/mabobot-worker` 700，shell `/bin/sh`，密码锁定；不在 sudo/docker 组） |
| key | 私钥在 4c6g 工作区 `data/workspace-ssh/id_ed25519`（600，`data/` 已 gitignore；**部署 Win11 时要拷到 Win11 项目同一个相对路径**），公钥写进 `/var/lib/mabobot-worker/.ssh/authorized_keys`，带 `restrict,command="/opt/mabobot-worker/forced.sh"` |
| 强制命令 | `/opt/mabobot-worker/forced.sh`（755 root）：`SSH_ORIGINAL_COMMAND` 必须精确等于 `python3 -u /opt/mabobot-worker/scripts/launcher/workspace_worker.py --project-id <8位hex>`，否则退出 1；然后 exec venv 的 python 跑 worker |
| 代码副本 | `/opt/mabobot-worker/{app,scripts}`（root:root，a+rX、去组/其他写），`/opt/mabobot-worker/.venv`（python3.13 + `pydantic` + `tiktoken`——`public_network=True` 时 `WorkspaceNetwork` 的 import 链需要） |
| cifs | `//192.168.122.11/C$ → /mnt/win11`，`credentials=/etc/mabobot/win11.cred`（600 root），`uid=994,gid=984,file_mode=0600,dir_mode=0700,nofail,_netdev`，**已写入 `/etc/fstab` 并验证 `umount && mount /mnt/win11` 可用** |
| 端口 | 沿用现有 sshd（`0.0.0.0:19981`，仅密钥登录），没有另起 sshd |

首次配好后的冒烟（4c6g → 8c12g）：

```text
$ ssh -T -i data/workspace-ssh/id_ed25519 -p 19981 mabobot-worker@8c12g 'echo hi'
mabobot-worker: only the workspace worker is allowed          # 拒绝 shell

$ printf '{"id":1,"method":"ping","params":{"mount":"/mnt/win11"}}\n' | ssh -T -i … mabobot-worker@8c12g \
    'python3 -u /opt/mabobot-worker/scripts/launcher/workspace_worker.py --project-id deadbeef'
{"id":1,"result":{"bwrap":"bubblewrap 0.12.0","mount":true,"ok":true,"uid":994}}
```

---

## 3. 真机验收（4c6g 用真实代码 + 真实 SSH 打到 8c12g；测试 workspace `/mnt/win11/mabobot-ws-test`，验收后已删）

| # | 验收点 | 结果 | 证据 |
| --- | --- | --- | --- |
| R-W1 | 跑 python3 / 读写 / 文件真落到 Win11 | 通过 | `workspace__execute` 返回 `/workspace｜Python 3.13.5｜hi-from-sandbox`；宿主机侧 `cat /mnt/win11/mabobot-ws-test/out.txt` = `hi-from-sandbox`；`_execute_ssh(['/bin/echo','executor-path-ok'])` → 0 |
| R-W2 | 越界 / 符号链接被拒 | 通过 | 把 workspace 指到指向 `/etc` 的符号链接 → `unsafe_workspace`；worker 层 `/etc` → `unsafe_workspace: Workspace is outside the configured mount` |
| R-W3 | 配额 / 超时 / 取消 | 通过 | 写 2 KB 且 `max_workspace_bytes=100` → `workspace_quota`；`sleep 30` + `timeout=3` → `tool_timeout`；起 `sleep 30` 后关 stdin → ssh 退出码 0，宿主机 `pgrep -u mabobot-worker` 里 sshd-session / forced.sh / worker 全消失（只剩 PAM 的 systemd --user） |
| R-W4 | 未授权聊天被拒 | 权限体系未改（`allowed_tools` 未动）；本次只加了「无端点时从目录里过滤」 | 既有权限测试仍全绿 |
| R-W5 | 执行端不可用要明确 | 通过 | 端口改 19982 → `_execute_ssh` 抛 `sandbox_unavailable`；`self_check` 三种失败分别给 `sandbox_unavailable` / `workspace_mount_missing` / `sandbox_unavailable`（bwrap 空） |
| R-W6 | worker 账号除 worker 外啥也做不了 | 通过 | 无命令登录 → 被 forced.sh 拒；`--project-id deadbeef; cat /etc/passwd` → `invalid project id`；多一个参数 → 同样拒；`ssh -tt` → `PTY allocation request failed`；`-L 12399:127.0.0.1:22` → sshd `administratively prohibited`、实际连过去 `ConnectionResetError` |
| R-W7 | `MABOBOT_WORKSPACE_EXEC=none` | 通过 | 工具目录里 `workspace__*` 消失（49 → 45；非法取值也隐藏）；`_execute_ssh` → `workspace_disabled`；`GET /api/engines/workspace-exec` → `{"status":"disabled","mode":"none"}` |

附带验证：`public_network=True` 在宿主机可用（bwrap 内 `urllib` 走 `http://127.0.0.1:<port>` 代理拿到 `https://example.com` 200）——说明副本里的 `workspace_network` + venv 依赖是齐的。

### 12 号留下的三个待验证项，结论

1. **cifs 上 `_size()` 慢**：确认慢（2300 文件 ≈ 55 ms/次），已用 1 Hz 采样解决（见 §1 偏差 3）。真正的大 workspace（几万文件）仍需观察，但 128 MiB 配额本身会把文件数限住。
2. **`ssh -T` 关 stdin 能否让远端 worker 退出**：能。stdin EOF → worker 主循环退出 → `closing.set()` → bwrap 进程组被 `os.killpg` 杀干净；整个 ssh 进程 < 1 s 退出。
3. **bwrap 在宿主机可用**：可用（bubblewrap 0.12.0，AppArmor 在 enforce 模式也不拦 `--unshare-all`）；用 `nobody` 身份实测过同一条 bwrap 命令行。

---

## 4. 还没做 / 留给后面

1. **Win11 侧部署**（项目还没部署到 Win11）：`.env` 按 `.env.example` 写 6 个 `MABOBOT_WORKSPACE_*`；私钥放 `data/workspace-ssh/id_ed25519`（ACL 只限管理员）；Win11 上跑一次 `GET /api/engines/workspace-exec` 应为 `{"status":"ok","mode":"ssh"}`。
2. **`mabobot-worker` 的 PAM 会话**：每次 `ssh -T` 会起一个用户级 `systemd --user`（`sd-pam`），session 关闭即退。不影响隔离（bwrap 里没有 `/run`），如果有洁癖可以在 `sshd_config.d` 里 `Match User mabobot-worker` + `UsePAM no`，本次没动。
3. **单点**：宿主机挂了 `workspace__*` 全部不可用（返回 `sandbox_unavailable`，不悬挂）；隔离弱于 WSL 这条降级仍在 12 号 §3.3 记着。
4. **`allowed_tools` 的 R-W4 回归**没有单独新测：权限过滤逻辑没动，且 `workspace__*` 在 `none` 模式是直接从 `tool_catalog()` 消失（不是靠 allowed_tools 再过滤）。想补可加一条带 `codex_access_service.for_chat` 的用例。
