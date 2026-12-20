"""Host MCP endpoint for the Hermes engine.

Hermes keeps one static ``mcp_servers`` entry per profile, so an MCP tool call
carries no chat or turn identity of its own (the OpenCode transport attaches
``_meta`` for every call; Hermes does not).  Every turn therefore mints a
capability token, hands it to the model inside the ephemeral system message,
and resolves it back to exactly one host binding here.

Token lifetime is the turn: it is valid while its own run is in flight and is
refused once the turn retires, expires, or belongs to another run.  A token is
not consumed by its first call because one turn may call several tools.
"""
from __future__ import annotations

from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
import hmac
import json
import os
import secrets
import threading
import time

from app.services.execution_contracts import ExecutionError, canonical
from app.services.host_mcp import HostMCPDispatcher, SessionBinding

TOKEN_ARGUMENT = "mabobot_turn_token"
TOKEN_TTL_SECONDS = 900
MAX_REQUEST_BYTES = 2 * 1024 * 1024
MAX_BINDINGS = 512
MAX_RETIRED_TOKENS = 256


class _Binding:
    __slots__ = ("token", "binding", "expires_at", "retired")

    def __init__(self, token, binding, expires_at):
        self.token, self.binding, self.expires_at = token, binding, expires_at
        self.retired = False


class HermesHostMCP:
    """Process-local MCP endpoint with per-turn capability tokens."""

    def __init__(self, *, catalog=(), authorize=lambda context: False, port=0,
                 token="", host="127.0.0.1", ttl=TOKEN_TTL_SECONDS):
        self.dispatcher = HostMCPDispatcher(catalog, authorize)
        self.ttl = ttl
        self._bindings: dict[str, _Binding] = {}
        # Recently retired tokens: Hermes keeps tool-call arguments in the
        # session transcript, so a model may echo last turn's token.  Such a
        # token is refused for identity but still proves the caller is one of
        # our own gateway sessions, which lets a single live turn recover.
        self._retired: dict[str, float] = {}
        self.last_rejected_token = ""
        self._lock = threading.RLock()
        self.token = token or secrets.token_urlsafe(32)
        owner = self

        class Handler(BaseHTTPRequestHandler):
            def log_message(self, format, *args):
                pass

            def do_GET(self):
                if self.path != "/health":
                    self.send_error(405)
                    return
                body = canonical({"status": "ok", "bindings": owner.active_bindings()}).encode()
                self.send_response(200)
                self.send_header("Content-Type", "application/json")
                self.send_header("Content-Length", str(len(body)))
                self.end_headers()
                self.wfile.write(body)

            def do_POST(self):
                self.connection.settimeout(15)
                if (self.path != "/mcp" or not hmac.compare_digest(
                        self.headers.get("Authorization", ""), "Bearer " + owner.token)):
                    self.send_error(401)
                    return
                try:
                    length = int(self.headers.get("Content-Length", "0"))
                    if not 0 < length <= MAX_REQUEST_BYTES:
                        raise ValueError("request size")
                    message = json.loads(self.rfile.read(length))
                    if not isinstance(message, dict):
                        raise ValueError("request type")
                    if "id" not in message:
                        self.send_response(202)
                        self.end_headers()
                        return
                    result = owner.dispatch(message.get("method"), message.get("params") or {})
                    response = {"jsonrpc": "2.0", "id": message["id"], "result": result}
                except Exception:
                    response = {"jsonrpc": "2.0", "id": locals().get("message", {}).get("id"),
                                "error": {"code": -32602, "message": "Invalid or unauthorized MCP request"}}
                data = canonical(response).encode()
                self.send_response(200)
                self.send_header("Content-Type", "application/json")
                self.send_header("Content-Length", str(len(data)))
                self.end_headers()
                try:
                    self.wfile.write(data)
                except (BrokenPipeError, ConnectionResetError):
                    pass

        self.server = ThreadingHTTPServer((host, port), Handler)
        self.server.daemon_threads = True
        self._thread = threading.Thread(target=self.server.serve_forever, daemon=True,
                                        name="hermes-host-mcp")
        self._thread.start()

    @property
    def port(self):
        return self.server.server_port

    # -- token lifecycle ---------------------------------------------------
    def issue(self, *, handle, tools, executor, generation="", profile_id="", session_id=""):
        deadline = getattr(handle.context, "deadline", None)
        remaining = max(0.0, deadline - time.time()) if deadline else self.ttl
        expires_at = time.monotonic() + min(self.ttl, remaining)
        token = secrets.token_urlsafe(32)
        binding = SessionBinding(generation, profile_id, session_id, handle, frozenset(tools), executor)
        with self._lock:
            self._prune()
            self._bindings[token] = _Binding(token, binding, expires_at)
        return token

    def retire(self, token):
        with self._lock:
            record = self._bindings.pop(token, None)
            if record is not None:
                record.retired = True
                self._remember_retired(token)

    def retire_handle(self, handle):
        with self._lock:
            for token, record in list(self._bindings.items()):
                if record.binding.handle is handle:
                    record.retired = True
                    self._bindings.pop(token, None)
                    self._remember_retired(token)

    def _remember_retired(self, token):
        self._retired[token] = time.monotonic()
        overflow = len(self._retired) - MAX_RETIRED_TOKENS
        if overflow > 0:
            for old in list(self._retired)[:overflow]:
                self._retired.pop(old, None)

    def active_bindings(self):
        now = time.monotonic()
        with self._lock:
            return sum(1 for record in self._bindings.values()
                       if not record.retired and record.expires_at > now)

    def _prune(self):
        now = time.monotonic()
        for token, record in list(self._bindings.items()):
            if record.retired or record.expires_at <= now:
                self._bindings.pop(token, None)
        overflow = len(self._bindings) - MAX_BINDINGS
        if overflow > 0:
            for token in list(self._bindings)[:overflow]:
                self._bindings.pop(token, None)

    # -- MCP dispatch ------------------------------------------------------
    def _tools(self):
        """Every tool advertises the turn token so the model can supply it."""
        tools = []
        for spec in self.dispatcher.catalog:
            schema = dict(spec["inputSchema"])
            properties = dict(schema.get("properties") or {})
            properties[TOKEN_ARGUMENT] = {
                "type": "string",
                "description": "This turn's host capability token, taken verbatim from "
                               "the mabobot_turn_token line in the system message. "
                               "Required on every call; valid only for this turn.",
            }
            tools.append({**spec, "inputSchema": {**schema, "properties": properties}})
        return tools

    def dispatch(self, method, params):
        if method == "initialize":
            return self.dispatcher.initialize(params)
        if method == "tools/list":
            return {"tools": self._tools()}
        if method == "ping":
            return {}
        if method != "tools/call":
            raise ValueError("Unsupported MCP method")
        return self._call(params)

    def _call(self, params):
        arguments = params.get("arguments")
        if not isinstance(arguments, dict):
            return self.dispatcher.error("Tool arguments must be an object")
        token = arguments.get(TOKEN_ARGUMENT)
        if not isinstance(token, str) or not token:
            return self.dispatcher.error(
                "Host tool call rejected: the argument mabobot_turn_token is required. "
                "Copy this turn's token from the mabobot_turn_token line in your system message.")
        now = time.monotonic()
        with self._lock:
            record = self._bindings.get(token)
            usable = record is not None and not record.retired and record.expires_at > now
            stale = token in self._retired
            live = [item for item in self._bindings.values()
                    if not item.retired and item.expires_at > now]
        if not usable or record is None:
            # A stale token from this gateway's own transcript is the common
            # case (the model repeats last turn's arguments).  With exactly one
            # live turn it can only belong to that turn, so recover instead of
            # failing the turn; everything else stays refused.
            if stale and len(live) == 1:
                record = live[0]
            else:
                self.last_rejected_token = token
                hint = (f" Current token: {TOKEN_ARGUMENT}: {live[0].token}"
                        if len(live) == 1 else "")
                return self.dispatcher.error(
                    "Host tool call rejected: this turn token is unknown, expired or already retired. "
                    "Use only the token from the current turn's system message." + hint)
        cleaned = {key: value for key, value in arguments.items() if key != TOKEN_ARGUMENT}
        return self.dispatcher.dispatch_bound(
            record.binding, {**params, "arguments": cleaned},
            is_current=lambda binding: self._is_current(record))

    def _is_current(self, record):
        with self._lock:
            return (not record.retired and self._bindings.get(record.token) is record
                    and record.expires_at > time.monotonic())

    def close(self):
        with self._lock:
            for record in self._bindings.values():
                record.retired = True
            self._bindings.clear()
        self.server.shutdown()
        self.server.server_close()
        self._thread.join(timeout=2)


_singleton_lock = threading.Lock()
_singleton: HermesHostMCP | None = None


def get_hermes_host_mcp():
    """Process-wide endpoint; Hermes' static config needs a fixed address."""
    global _singleton
    with _singleton_lock:
        if _singleton is None:
            token = (os.getenv("MABOBOT_HERMES_MCP_TOKEN") or "").strip()
            if len(token) < 16:
                # A generated token would drift from the Hermes mcp_servers env
                # on every restart, so fail closed instead of accepting 401s.
                raise RuntimeError(
                    "MABOBOT_HERMES_MCP_TOKEN (16+ chars) is required for the Hermes host MCP endpoint")
            from app.services.engine_tools import tool_catalog
            from app.services.execution_service import get_execution_service
            _singleton = HermesHostMCP(
                catalog=tool_catalog(), authorize=get_execution_service().authorize,
                port=int(os.getenv("MABOBOT_HERMES_MCP_PORT", "8643")), token=token)
        return _singleton


def reset_hermes_host_mcp():
    global _singleton
    with _singleton_lock:
        if _singleton is not None:
            _singleton.close()
        _singleton = None
