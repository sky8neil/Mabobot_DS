"""Engine-neutral base-instruction source for Hermes chats (P7.2a).

The console's "Profile default instructions" come from Codex's model catalog:
only Codex has a per-Profile instruction file it can read back and edit.  A
Hermes Profile only *selects a model* — the model route and its provider live
in the gateway's own ``config.yaml`` — so for a Hermes chat the source is
reported as available, empty and **not editable**: base instructions are
composed from the global/chat settings only.

The HTTP preview and the chat test lab already work with a ``source`` dict of
this shape; returning one here is what lets both stop special-casing Codex.
"""
from __future__ import annotations

import hashlib


def _chat_key(user) -> str:
    return f"wechat:{user.id}"


def hermes_profile_for_chat(user):
    """Return ``(profile_id, profile)`` for a Hermes chat, or ``(_, {})``."""
    from app.services.execution_service import get_execution_service

    service = get_execution_service()
    _, config = service.config.read()
    chat = (config.get("chats") or {}).get(_chat_key(user), {})
    policy = getattr(user, "assistant_policy", None)
    explicit = str(getattr(policy, "codex_profile_id", "") or "")
    profile = (config.get("profiles") or {}).get(explicit) or {}
    profile_id = explicit if profile.get("engine") == "hermes" else ""
    if not profile_id:
        profile_id = str((chat.get("profiles") or {}).get("hermes") or (config.get("defaults") or {}).get("hermes") or "")
        profile = (config.get("profiles") or {}).get(profile_id) or {}
    if not profile_id or profile.get("engine") != "hermes" or profile.get("retiring") or profile.get("revoked"):
        return "", {}
    return profile_id, profile


def hermes_base_source(user):
    """A Codex-compatible ``read-base-instructions`` answer for a Hermes chat."""
    try:
        profile_id, profile = hermes_profile_for_chat(user)
    except Exception as exc:  # noqa: BLE001 - surface the reason to the console
        return {"available": False, "notice": f"无法读取 Hermes Profile：{exc}"}
    if not profile:
        return {"available": False, "notice": "此聊天尚未配置可用的 Hermes Profile"}
    return {
        "available": True,
        "content": "",
        "profile_id": profile_id,
        "model": str(profile.get("model") or ""),
        "source": "",
        "source_kind": "hermes_gateway",
        "fingerprint": hashlib.sha256(b"").hexdigest(),
        "modified_at": None,
        "editable": False,
        "persistent_instructions": None,
        "notice": "Hermes Profile 只选择模型；基础指令由全局基础指令与聊天设置决定。",
    }


def hermes_profile_view(profile_id: str, profile: dict) -> dict:
    """The subset of a Codex profile record the preview and test lab read."""
    return {
        "name": profile_id,
        "profile_id": profile_id,
        "engine": "hermes",
        "model": str(profile.get("model") or ""),
        "available": True,
        "auth_type": "gateway",
        "auth_source": "hermes_gateway",
        "setup_status": "ready",
        "reasoning_effort": profile.get("reasoning_effort") or "high",
        "fast_mode": False,
        "supports_web_search": True,
        "supports_vision": False,
    }
