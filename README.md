# Mabobot

运行在 Windows 上的本地微信自动化与 AI 助手。内置 `mabowx` 连接微信，提供 Web 控制台、AI 助手、插件、模型路由、聊天档案与文件处理能力。

当前版本：`4.3.0`　｜　状态更新：2026-12-28

## 当前状态

| 项 | 值 |
| --- | --- |
| 部署 | Windows 11（`win11nas`）；计划任务 `Mabobot_App`、`Mabobot_Bot`、`Mabobot_Weixin`、`Hermes_Gateway` |
| 引擎 | Hermes（`MABOBOT_ENABLED_ENGINES=hermes`），gateway `http://127.0.0.1:8642`（Hermes 1.0.7） |
| 对话模型 | `auto/deepseek-v4.1-flash`（经 magpie 网关） |
| 微信 | 4.2.1.11，bot 昵称 `sky11111` |
| 监听群 | `ttttt`、`饭否xbox`（@ 触发） |
| Web 控制台 | `http://127.0.0.1:8888/`（健康检查 `/health`） |
| 微信 Bot | `:5555`（健康检查 `/health`） |
| MCP 桥 | `:8643` |
| 浏览器 | ego lite（CDP `:19223`，shared_chrome） |

## 能力

- **对话**：Hermes 引擎 + magpie 网关；每轮只带最近 20 条会话历史
- **生图**：`magpie-grok47`（grok/grok-4.7）
- **搜索**：SearXNG；`search__web` 每次 ≤ 2 个 query
- **文档沙箱**：`workspace__execute` / `write_file` / `read_file` / `export` → SSH 到 NAS 宿主机（`192.168.1.3:19981`，用户 `mabobot-worker`，bwrap 隔离，`/mnt/win11` 挂载 106 的 C 盘）；沙箱内 `python-pptx 1.0.2`，可直接生成 `.pptx`
- **语音转写**：NAS `asr-bot`（faster-whisper GPU）
- **视频下载**：落盘 NAS `/mnt/1T/bot/video`，每 12 小时清空（`asr-bot-cleanup.timer`）
- **浏览器**：ego lite（CDP `:19223`，shared_chrome）；每次调用新开标签页、用完自动关闭（复用的已有标签页不动）
- **插件**：`summary_plus`、`builtin_chat_logger`、`menu_translator`、`magnet_check`、`ebook_downloader`、`image_editor`、`game_release_calendar`、`Weekly`、`boc_rate` 启用；`builtin_translation`（翻译助手）停用

## 聊天档案

- 聊天记录、撤回提示、图片消息统一存放在 `data/chat_archive/index.sqlite3`，原始底账为 `data/chat_archive/raw/<scope>/<日期>-*.jsonl`
- 图片原图归档到 `data/chat_archive/media/<chat_hash>/`，可在聊天档案页直接查看
- 保留策略：
  - 消息记录 **40 天**（`MABOBOT_ARCHIVE_MESSAGE_RETENTION_DAYS=40`，到期连同 raw 日志分片一起清理）
  - 归档原图 **24 小时**（`MABOBOT_ARCHIVE_MEDIA_RETENTION_HOURS`，默认 24）
  - 旧版 jsonl 聊天日志 **7 天 / 100 MB**（插件配置 `max_log_days` / `max_log_size_mb`）
  - 微信收到的文件 **30 天**（`WECHAT_FILE_RETENTION_DAYS=30`）

## 撤回处理

- 群成员撤回消息后，档案记录一条 `"xxx" 撤回了一条消息`，并给同一发送者最近的消息打 `recalled` 标记（不删除原记录）
- 被撤回的图片：下载按 5 / 6 / 10 / 13 秒逐次重试（共 4 次，间隔 0.8 秒，总预算 40 秒），拿到文件即收下
- 撤回导致尾锚点丢失时自动重建交付基线，并在 app 日志与「概览—事件时间线」输出 `已重新上线`

## 启动与运行

`START.bat` 是用户启动入口（环境检查、依赖安装、拉起桌面面板）。开发时仍可分别运行两个内部服务：

```powershell
.\.venv\Scripts\python.exe wx_bot.py
.\.venv\Scripts\python.exe start.py --host 127.0.0.1 --port 8888
```

## 架构

```text
START.bat
   ↓ 环境检查与首次安装
mabobot_launcher/                 独立桌面窗口、进程监管、托盘与登录启动
   ├── wx_bot.py + mabowx         微信监听、读取与发送（:5555）
   └── start.py + app/ + web/     应用服务与 Web 控制台（:8888）
```

主要目录：

```text
mabobot_launcher/  桌面启动器及本地界面
app/               应用核心、AI 助手、服务与插件
mabowx/            微信 UI 自动化、选择器与消息模型
web/               Web 控制台
scripts/           安装、运维与文件工具
docs/              设计与使用文档
```

## 文档

- [Hermes 引擎迁移](docs/hermes-migration/README.md)
- [聊天档案与线程上下文](docs/CHAT_ARCHIVE_OPERATIONS.md)
- [图片生成、编辑与资产恢复](docs/IMAGE_GENERATION.md)
- [计划任务与聊天反馈改进](docs/SCHEDULED_TASKS.md)
- [Web 控制台架构](docs/WEB_CONSOLE_ARCHITECTURE.md)
- [模型用量与计价](docs/LLM_USAGE.md)
- [存储空间管理](docs/STORAGE_MANAGEMENT.md)
- [日志标准](docs/LOGGING_STANDARD.md)
- [安全策略](SECURITY.md)
- 其余见 `docs/` 目录

真实密钥、Cookie、数据库、聊天记录和下载文件不提交到 Git；运行数据位于 `data/`、`logs/`、`tmp/`。

项目主体使用 [MIT License](LICENSE)，内置第三方代码许可证见 [THIRD_PARTY_NOTICES.md](THIRD_PARTY_NOTICES.md)。
