"""Hermes turn message: inline images become content parts, text stays text.

The gateway's ``/v1/runs`` input accepts either a plain string or a list of
OpenAI-style content parts (``text`` / ``image_url``), so an assistant turn
that carries inline images is sent as parts.  Image validation, size limits
and the per-request staging directory are shared with the OpenCode path
(``opencode_input.prepare_prompt``) so both engines accept exactly the same
inputs and hand the same ``inputs/...`` references to ``images__generate``.
"""
from __future__ import annotations

from app.services.execution_contracts import ExecutionError, canonical


def has_inline_images(data):
    """True when any message carries an ``image_url`` content part."""
    if not isinstance(data, list):
        return False
    for message in data:
        if not isinstance(message, dict):
            continue
        content = message.get("content")
        if isinstance(content, list) and any(
                isinstance(part, dict) and part.get("type") == "image_url" for part in content):
            return True
    return False


def content_parts(data, request_dir=None, *, browser=None, note=""):
    """Build the ``input`` value for one Hermes run.

    Returns a string for text-only turns (the canonical JSON of the message
    list, matching OpenCode's prompt shape) and a one-message content-part
    list when the turn carries images.
    """
    if not has_inline_images(data):
        text = data if isinstance(data, str) else canonical(data)
        return f"{text}\n\n{note}" if note else text
    if request_dir is None:
        raise ExecutionError("capability_unavailable",
                             "本轮包含图片，但当前路由没有宿主工具会话，无法暂存图片")
    try:
        from app.services.opencode_input import prepare_prompt
    except ImportError as exc:  # Pillow is required to validate inline images.
        raise ExecutionError("capability_unavailable", "图片输入需要 Pillow，当前环境未安装") from exc
    prompt = prepare_prompt(data, request_dir, browser=browser)
    parts = []
    for part in prompt:
        kind = part.get("type")
        if kind == "text":
            parts.append({"type": "text", "text": str(part.get("text") or "")})
        elif kind == "image":
            parts.append({"type": "image_url", "image_url": {
                "url": "data:" + str(part.get("mimeType") or "image/png")
                       + ";base64," + str(part.get("data") or "")}})
    if note:
        parts.append({"type": "text", "text": note})
    # `/v1/runs` takes the OpenAI chat shape: a message list whose last
    # entry carries the content parts (a bare part list is read as messages
    # and yields "No user message found in input").
    return [{"role": "user", "content": parts}]
