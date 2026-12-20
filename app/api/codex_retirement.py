"""Codex 引擎退役后的 HTTP 护栏（410 Gone）。

Codex 已从部署里退役（``app.services.engine_deployment.RETIRED_ENGINES``）。
``/api/codex/jobs`` 和 ``/api/codex/v1`` 这两个前缀只服务于 Codex CLI 进程
（任务/会话/升级、LiteLLM 代理），退役后没有调用方，统一返回 ``410 Gone``，
让调用方立刻知道接口已经下线，而不是读到一份写着 ``disabled: true`` 的 200。

**不要**拦的路由（Hermes 仍在用，前缀相同只是历史命名）：

* ``/api/codex/permissions/*`` —— Hermes 共用同一套权限默认值（``CodexPermissionService``）；
* ``/api/codex/profiles/{id}/skills*`` —— P3 起按 Profile 的 engine 分发，Hermes 走 ``HermesSkillService``；
* ``/api/codex/profiles/wechat-final-author`` —— Gemini 最终回复设置。
"""

from __future__ import annotations

import json
from typing import Any

CODEX_RETIRED_DETAIL: dict[str, Any] = {
    "code": "engine_retired",
    "message": "Codex 引擎已退役，相关接口已下线。请改用 /api/engines/* 或 /api/ai/*。",
}

# 只拦这两个前缀：它们 100% 是 Codex 运行时 / 代理。
RETIRED_PREFIXES: tuple[str, ...] = ("/api/codex/jobs", "/api/codex/v1")


def is_retired_path(path: str) -> bool:
    """True 表示 ``path`` 属于已退役的 Codex 运行时接口。"""
    normalized = (path or "").rstrip("/") or "/"
    return any(
        normalized == prefix or normalized.startswith(prefix + "/")
        for prefix in RETIRED_PREFIXES
    )


class RetiredEngineMiddleware:
    """ASGI 中间件：退役前缀直接返回 410，不再进路由。"""

    def __init__(self, app):
        self.app = app

    async def __call__(self, scope, receive, send):
        if scope.get("type") == "http" and is_retired_path(scope.get("path", "")):
            body = json.dumps({"detail": CODEX_RETIRED_DETAIL}, ensure_ascii=False).encode("utf-8")
            await send({
                "type": "http.response.start",
                "status": 410,
                "headers": [
                    (b"content-type", b"application/json; charset=utf-8"),
                    (b"content-length", str(len(body)).encode("ascii")),
                ],
            })
            await send({"type": "http.response.body", "body": body})
            return
        await self.app(scope, receive, send)
