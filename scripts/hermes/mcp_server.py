#!/usr/bin/env python3
"""stdio <-> HTTP bridge for the Mabobot host MCP endpoint.

Hermes spawns this process from its static ``mcp_servers`` entry.  It is
deliberately stdlib-only: the Hermes runtime may use a different Python than
the project venv, and the bridge must never import project code.

Environment:
  MABOBOT_HOST_MCP_URL    e.g. http://127.0.0.1:8643/mcp
  MABOBOT_HOST_MCP_TOKEN  bearer secret shared with the host endpoint
"""
from __future__ import annotations

import json
import os
import sys
import urllib.error
import urllib.request

TIMEOUT_SECONDS = 300


def _error(message_id, text):
    return {"jsonrpc": "2.0", "id": message_id,
            "error": {"code": -32000, "message": text}}


def _forward(url, token, message):
    # Tool-call arguments can carry lone surrogates (mojibake from chat text);
    # encoding with strict utf-8 raises UnicodeEncodeError and made the whole
    # host MCP endpoint look "unavailable". Replace them instead of failing.
    body = json.dumps(message, ensure_ascii=False).encode("utf-8", "replace")
    request = urllib.request.Request(
        url, data=body, method="POST",
        headers={"Content-Type": "application/json", "Authorization": "Bearer " + token})
    with urllib.request.urlopen(request, timeout=TIMEOUT_SECONDS) as response:
        payload = response.read()
    if not payload:
        return None
    return json.loads(payload.decode("utf-8"))


def main():
    # Windows pipes default to the ANSI code page (gbk): reading Hermes' JSON-RPC
    # and writing results back then dies with UnicodeEncodeError/DecodeError.
    # Force UTF-8 with replacement so one odd character can never kill the bridge.
    for stream in (sys.stdin, sys.stdout, sys.stderr):
        try:
            stream.reconfigure(encoding="utf-8", errors="replace")
        except Exception:
            pass
    url = os.environ.get("MABOBOT_HOST_MCP_URL", "").strip()
    token = os.environ.get("MABOBOT_HOST_MCP_TOKEN", "").strip()
    if not url or not token:
        print("MABOBOT_HOST_MCP_URL and MABOBOT_HOST_MCP_TOKEN are required", file=sys.stderr)
        return 2
    for line in sys.stdin:
        line = line.strip()
        if not line:
            continue
        try:
            message = json.loads(line)
        except ValueError:
            print("host-mcp-bridge: invalid JSON input", file=sys.stderr)
            continue
        if not isinstance(message, dict):
            continue
        message_id = message.get("id")
        try:
            reply = _forward(url, token, message)
        except urllib.error.HTTPError as exc:
            print(f"host-mcp-bridge: host returned HTTP {exc.code}", file=sys.stderr)
            reply = _error(message_id, "Host MCP endpoint rejected the request") if message_id is not None else None
        except Exception as exc:
            print(f"host-mcp-bridge: {type(exc).__name__}: {exc}", file=sys.stderr)
            reply = _error(message_id, "Host MCP endpoint is unavailable") if message_id is not None else None
        if message_id is None or reply is None:
            # Notifications expect no response.
            continue
        sys.stdout.write(json.dumps(reply, ensure_ascii=False) + "\n")
        sys.stdout.flush()
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
