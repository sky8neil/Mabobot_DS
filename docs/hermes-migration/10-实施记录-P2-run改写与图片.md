# 实施记录：P2 —— 改用 `/v1/runs`、图片/附件、`@` 成员

日期：2026-12-18 ／ 分支：`feat/hermes-engine`（未 commit）

P0/P1 时一个回合走 `POST /api/sessions/{id}/chat`：同步返回，**无法中途打断**，
在途补充也没有入口，图片只能整段文本化。这一轮把 HermesAdapter 整体换到
`/v1/runs` 异步运行通道，补齐这两个缺口，并修掉真机上发现的会话 id 复用问题。

## 1. 改动清单

| 文件 | 变化 |
| --- | --- |
| `app/services/hermes_client.py` | 新增 `start_run` / `get_run` / `stop_run` / `steer_run` / `wait_run`（原来只有 `chat`，已删）；409 细分为 `session_deleted`（Hermes 拒绝复用被删会话 id）与 `session_exists`；`/v1/runs` 的 409 归到 `session_missing`；非 2xx 的报错带上网关返回的 `error.message` |
| `app/services/hermes_input.py`（新） | 图片轮转 Hermes content parts：校验/限流/暂存目录复用 `opencode_input.prepare_prompt`，与 OpenCode 共用 `inputs/image-…png` 与 `images__generate` 的 reference 规则；输出 OpenAI 形状 `[{"role":"user","content":[...]}]` |
| `app/services/engine_adapters.py` | `HermesAdapter`：`execute` 改走 run + `wait_run` 轮询（取消即 `/stop`）、`cancel()` 真中断、新增 `append()`（`/steer`）、`_open_session()`（被删 id 自动轮换）、`_message()`（文字 / 图片 / 引用附件路径提示）、`_bind_mention_plan()`、`rotated_hermes_session_id()` |
| `app/services/engine_reply_gateway.py` | 定时投递的 `@` 成员计划从 `engine == "codex"` 放开到 `{"codex","hermes"}`（建计划、读 `at_users` 两处） |
| `app/services/engine_tools.py` | `allowed_tools(engine="hermes")` 与 opencode 一样用 `host_tool_support()` 解析权限（之前传 `None` 会落到 `runtime_support()`，没有 Codex worker 时工具会被砍）；`delivery_instructions` 去掉 “OpenCode host tools” 文案 |

## 2. 一轮的生命周期（改后）

```
ensure_session(session_id)          # 409 session_deleted → 换 id（见 §4.1）
POST /v1/runs  {session_id, input, instructions, model}  → run_id
handle.bind(session_id, run_id)     # turn_id = run_id，append/cancel 都用它
GET /v1/runs/{run_id}  每 0.5s      # 直到 completed / failed / cancelled / interrupted
  ├─ 主机取消   → POST /v1/runs/{id}/stop（一次）→ 轮询拿到 cancelled → 结果 status=cancelled
  ├─ 在途补充   → POST /v1/runs/{id}/steer {input: text}（`adapter.append(handle, text)`）
  └─ 超时       → /stop 后抛 deadline_exceeded
finally: retire 轮次令牌 + close 工具会话
```

- **令牌生命周期跟着轮次**：`_wait` 返回（run 终态）后才 retire，所以轮内多次工具调用、
  `steer` 之后继续调工具都有效；取消时 `cancel()` 立刻 retire，剩余调用一律被拒。
- **`GET /v1/runs/{id}` 404** → 抛 `interrupted_unknown`（run 消失，既非成功也非失败，需核对），
  不盲目重试。
- `interrupted`（网关关闭打断）→ `interrupted_unknown` + `native_interrupted`；
  `failed` → `provider_error` 带网关错误；`completed` → 用 `output` / `usage`（`/v1/runs`
  状态里 `model` 是 `hermes-agent`，不能当真模型名，`actual_model` 留空）。

## 3. 图片与附件

- **内联图片**：`data` 是消息列表且含 `image_url` 部件时，走 `hermes_input.content_parts`
  → `prepare_prompt`（与 OpenCode 同一套校验：仅 `data:image/…`、≤7MB、≤8 张、Pillow 验图）
  → 暂存到本请求的 `request_dir/inputs/` → 转成 Hermes content parts。
  `images__generate` 不在本轮工具里时不加 reference 提示。
- **引用附件**（微信引用文件，`assets_json`）：Hermes 不收文件，把 `名称 + 路径` 拼进本轮
  文本末尾（“本轮引用附件（宿主提供，只读…）”），模型用文件/终端类工具自己读。
- 没有宿主工具会话时遇到图片 → `capability_unavailable`（不静默丢图）。

## 4. 真机踩到的坑（都已修）

### 4.1 Hermes 不允许复用被删会话的 id

`POST /api/sessions` 对删过的 id 返回
`409 {"code":"session_deleted","message":"Session was deleted; its id cannot be reused: …"}`；
`GET /api/sessions/{id}` 404；`POST /v1/runs` 用不存在的 session 是 **409 而 not 404**
（`{"code":"not_found"}`）。

处理：`HermesAdapter` 从 `engine_sessions` 读 `native_session_id`（没有就用
`hermes_session_id(chat, profile)`）；`ensure_session` 遇 `session_deleted` 就换
`rotated_hermes_session_id()` 重新建，新 id 随本轮 `save_session` 写回。
宿主 `POST /sessions/hermes/reset|delete` 之后下一轮自动走这条路径。

### 4.2 `/v1/runs` 的 `input` 必须是消息列表

直接给 content-part 数组 → `400 {"message":"No user message found in input"}`
（`_run_user_message` 把 list 当消息列表取最后一条的 `content`）。
→ `content_parts` 返回 `[{"role":"user","content":[...]}]`。

### 4.3 其它

- 真机偶发一次 240s 模型无输出（网关日志 `Interrupted provider wait counted as stale after 239s`），
  属上游抖动；`wait_run` 的 deadline 把这类悬挂变成 `deadline_exceeded`（并 `/stop`）。
- 图片暂存 `open('xb')` 遇同名文件会 `FileExistsError`：`request_dir` 由 `attempt_id` 决定
  每请求唯一，生产路径不会撞；探针脚本自己写死了目录才撞的。

## 5. 真机验证（Win11 `Hermes_Gateway` v1.0.7，49 个宿主工具全量）

```
[1] tools turn 6.2s  status=completed  text={"pong":true,"tool":"diagnostics__ping"}
    usage 39840/371/40211  active bindings after turn = 0
[2] follow-up        text='mcp__mabobot__diagnostics__ping'  remembers=True
[3] cancel           status=cancelled  error=cancelled  778ms 后返回（/stop 真打断）
[4] steer            accepted=True → 最终输出 'STEERED'
[5] image            status=completed  text='红色'（16×16 纯红 PNG）
```

探针：`/tmp/hermes_e2e2.py`（宿主 MCP 8643 + `ssh -L 8642 -R 8643` + 重启网关）。
测试后 Win11 `config.yaml` 已从 `config.yaml.bak-mcp` 还原（`api_server: []`、无
`mcp_servers`、无 `tools:`），网关 PID 2400，`/health` ok；10 个 `mabobot_*` 测试会话已删。

## 6. 测试

`tests/hermes` **43 passed**（这轮 +11）：
- 适配器：run 起步与轮询、取消 → `/stop`、`append` 三种结果（接受 / `append_closed` /
  `not_started`）、run 404 → `interrupted_unknown`、failed run 带错误、图片 content parts + 暂存、
  引用附件提示、无工具会话拒图、删除会话 id 轮换
- 新增 `test_hermes_mention.py` 3 条：`MentionPlan` 绑到工具会话、无计划时拒绝、contextvar
  跨 `AccountScheduler` 线程保留

## 7. 还没做 / 部署前要定的事

1. **`workspace__*` 需要 WSL**：`RestrictedExecutor` 在 Windows 走 `wsl.exe` worker
   （`opencode_wsl.worker_command()`）。**Win11 上 `wsl.exe --status` 目前显示未安装**
   （`Microsoft-Windows-Subsystem-Linux`、`VirtualMachinePlatform` 两个功能均为 Disabled）。
   上机测试前要装一个 WSL 发行版，或明确禁用这组工具。
   > **2026-12-19 更新**：WSL 决定**彻底不用**（两个功能禁用、`wsl.exe` 改名、`lxss` 删）；改走「SSH 到宿主机 8c12g 执行」，见 **D12 / [12 号](12-方案-无WSL下的workspace执行-SSH到宿主机.md)**。
2. **Skills 管理面**：`codex_skill_service` → `wsl.exe` 跑 `manage_codex_skills.py`（含
   `fcntl` 锁、写 `config.toml` 的 `[[skills.config]]`），要按 Hermes 的
   `$HERMES_HOME/skills` + `hermes skills` 机制重写；`/api/codex/profiles/*/skills*`
   在 hermes-only 部署下会报「此部署未启用 Codex」。不影响聊天链路。
3. `last30days` / `ppt-master` 两个技能的实机回归（需要部署环境）。
4. 真实微信链路（`wx_bot`/`mabowx` → handler → hermes）整链回归——需要 Win11 上部署项目 + 微信客户端。
