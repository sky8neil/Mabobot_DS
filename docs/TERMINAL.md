# 本机终端接入（已退役）

> **状态：2026-12-19 退役（决策 Q2 + D3）**，原「网页终端 / Codex 完整访问」链路已整体删除。

## 为什么退役

- Hermes 改造把部署机定成 **Win11 原生、不部署 WSL**（D2）；终端页依赖的 `ttyd`（≥1.7）和 `tmux` 都是 POSIX 程序，Windows 上没有官方构建。
- D3 之后模型不再走 ChatGPT 订阅，Codex 引擎随灰度结束退役，「终端里的 Codex 完整访问（`full_access`）」失去承载对象。

## 删掉的东西

| 项 | 原位置 |
| --- | --- |
| 终端页面前端与样式 | `web/assets/js/terminal.js`、`web/assets/css/terminal.css`、`web/index.html` 的 `#terminal` 面板与导航入口、`/terminal` 路由 |
| 终端 HTTP / WebSocket 网关 | `app/api/endpoints/terminal.py`（`/api/terminal/*` 全部路由，含同源代理与私有 ttyd 凭据转发） |
| 终端服务 | `app/services/terminal_service.py`（Profile 选择、会话创建/停止、连接元数据） |
| 终端脚本 | `scripts/file_tools/manage_terminal.py`（ttyd + tmux 会话脚本） |
| 退出清理 | `app/main.py` 启动钩子里的 `stop_all()` 调用与路由注册 |

## 留下来的

- `app/services/terminal_access.py`：控制台来源校验（`verified_console_origin` / `origin_key` / `discover_serve_origins`）。仍被创作接口与「取消助手任务」接口使用；原 `require_terminal_access` 也一并搬到了这里（`app/api/endpoints/dashboard_tasks.py` 改从此处导入）。
- Tailscale Serve 的其它用途见 [TAILSCALE_SERVE.md](TAILSCALE_SERVE.md)。
