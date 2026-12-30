"""Native adapters. Provider identity and actual results never use global last-model state."""
from __future__ import annotations

import hashlib
import json
import os
from pathlib import Path
import secrets
import threading
import time

from app.services.execution_contracts import ExecutionError, ExecutionResult, canonical, run_handle_scope
from app.services.opencode_usage import normalize_usage as normalize_opencode_usage


def result_for(request, *, status="completed", text="", actual_model="", usage=None, **values):
    ctx, candidate = request.context, request.candidate
    source = "engine_reported" if usage is not None else "unknown"
    if isinstance(usage, dict) and usage.get("estimated"):
        source = "estimated"
    return ExecutionResult(ctx.task_id, ctx.run_id, request.attempt_id, status, text=text,
        target_model=candidate.model, actual_model=actual_model, engine=candidate.engine,
        profile_id=candidate.profile_id, channel=candidate.channel, usage_json=canonical(usage),
        usage_source=source, **values)


class CodexAdapter:
    def __init__(self, candidate, route, runtime=None):
        self.candidate, self.route, self.runtime = candidate, route, runtime
        self._owns_runtime = runtime is None
        self._direct_runtime = None
        self._direct_billing_provider = ""
        self._start_lock = threading.Lock()

    def start(self):
        # Registry entries are shared by Profile/generation across task modes.
        # Initialize the required native path lazily for each actual request.
        pass

    def _start_agent(self):
        if self.runtime is None:
            from app.services.codex_profile_service import get_codex_profile_service, _managed_profile_permission_roots
            from app.services.agent_runtime import CodexAgentRuntime
            profile = get_codex_profile_service().get_profile(self.candidate.profile_id)
            if not profile or not profile.get("available"):
                raise ExecutionError("profile_unavailable", "Pinned Codex account is unavailable")
            options = json.loads(self.candidate.profile_config_json)
            gemini = profile.get("api_provider") == "gemini"
            search_capability = profile.get("supports_web_search")
            self.runtime = CodexAgentRuntime(codex_bin=profile["wrapper_path"],
                managed_profile_id=self.candidate.profile_id, permission_read_roots=_managed_profile_permission_roots(profile),
                service_tier="fast" if options.get("fast_mode") else "default",
                model_supports_web_search=bool(search_capability if gemini else
                                               options.get("supports_web_search", search_capability)),
                billing_provider="gemini" if gemini else "")
            self.runtime.start()

    def stop(self):
        if self.runtime is not None and self._owns_runtime:
            self.runtime.stop()
        if self._direct_runtime is not None:
            self._direct_runtime.stop()

    def force_stop(self):
        if self.runtime is not None:
            self.runtime.stop()
        if self._direct_runtime is not None:
            self._direct_runtime.stop()

    def execute(self, request, handle):
        if request.route.mode == "direct":
            return self._direct(request, handle)
        with self._start_lock:
            self._start_agent()
        from app.services.execution_authority import chat_name
        name = chat_name(request.context) if request.context.source_chat_id else ""
        data = json.loads(request.envelope.input_json)
        reply_options = json.loads(request.envelope.reply_options_json)
        # Older envelopes contain only flattened instructions. New assistant
        # envelopes retain names and roles used by native persona composition.
        messages = list(reply_options.get("instruction_messages", [
            {"role": "system", "content": request.envelope.instructions}]))
        messages.extend(data if isinstance(data, list) else [{"role": "user", "content": data if isinstance(data, str) else canonical(data)}])
        payload = {"model": request.candidate.model, "messages": messages,
            "timeout": max(1, int(request.context.deadline - time.time())),
            **json.loads(request.candidate.parameters_json), "codex_source_chat_name": name,
            "codex_runtime_profile": request.candidate.profile_id}
        context_window = json.loads(request.candidate.profile_config_json).get("context_window")
        if context_window:
            payload["codex_model_context_window"] = context_window
        for key in ("mabobot_allow_image_input", "mabobot_history_enabled",
                    "mabobot_history_request_id", "mabobot_history_max_calls",
                    "mabobot_history_max_bytes", "mabobot_incremental_context",
                    "mabobot_fresh_context", "mabobot_execution_handoff",
                    "codex_reasoning_summary", "output_schema"):
            if key in reply_options:
                payload[key] = reply_options[key]
        assets = json.loads(request.envelope.assets_json)
        if assets:
            payload["mabobot_input_files"] = assets
        # Auxiliary vision calls also carry inline images without file assets.
        # Only the current human request may supply images, not history blocks.
        from app.services.codex_proxy.client import extract_image_urls
        if extract_image_urls(messages, allow_image_input=True):
            payload["mabobot_allow_image_input"] = True
        from app.services.codex_app_server import CodexAttachmentDeliveryError
        try:
            with run_handle_scope(handle):
                if request.context.depth or request.context.component != "assistant":
                    response = self.runtime.run(payload, profile_name="child" if request.context.depth else "batch", allow_exec_fallback=False)
                else:
                    response = self.runtime.chat(payload, chat_id=name, allow_exec_fallback=False)
        except CodexAttachmentDeliveryError as exc:
            billing = getattr(exc, "billing_response", {})
            return result_for(request, status="failed", error_code="invalid_artifact_output", error=str(exc),
                actual_model=str(billing.get("model") or ""), usage=billing.get("usage"),
                usage_segments_json=canonical(billing.get("billing_usage_segments") or []),
                billing_provider=str(billing.get("billing_provider") or ""))
        message = ((response.get("choices") or [{}])[0].get("message") or {})
        from app.services.assistant_reply_gateway import CodexReplyGateway
        assets = CodexReplyGateway._extract_attachments(response)
        return result_for(request, text=str(message.get("content") or ""),
            actual_model=str(response.get("model") or ""), usage=response.get("usage"), assets_json=canonical(assets),
            usage_segments_json=canonical(response.get("billing_usage_segments") or []),
            generation_timing_json=canonical(response.get("generation_timing")), codex_job_id=response.get("codex_job_id", ""),
            billing_provider=str(response.get("billing_provider") or ""))

    def _direct(self, request, handle):
        from app.services.codex_direct import direct_spec
        direct_spec(request)  # Reject unsupported parameters before starting Codex.
        with self._start_lock:
            if self._direct_runtime is None:
                from app.services.codex_direct_runtime import CodexDirectRuntime
                from app.services.codex_profile_service import get_codex_profile_service
                profile = get_codex_profile_service().get_profile(request.candidate.profile_id)
                if not profile or not profile.get("available"):
                    raise ExecutionError("profile_unavailable", "Pinned Codex account is unavailable")
                self._direct_runtime = CodexDirectRuntime(profile["wrapper_path"])
                try:
                    self._direct_runtime.start()
                    self._direct_billing_provider = "gemini" if profile.get("api_provider") == "gemini" else ""
                except Exception:
                    self._direct_runtime.stop()
                    self._direct_runtime = None
                    raise
        handle.direct_runtime = self._direct_runtime
        # Per-request evidence must not be shared by concurrent calls.
        native = self._direct_runtime.execute(request, handle)
        handle.direct_evidence = native.get("evidence", {})
        shape = handle.direct_evidence.get("outbound_shape", {})
        status = native.get("status", "failed")
        if status == "completed" and not (shape.get("verified") is True and shape.get("forwarded_count") == 1):
            raise ExecutionError("outbound_unverified", "Codex direct result has no verified outbound request")
        return result_for(request, status=status, text=native.get("text", ""), actual_model=native.get("actual_model", ""),
            usage=native.get("usage"), error_code=native.get("error_code", ""), error=native.get("error", ""),
            retry_after_seconds=native.get("retry_after_seconds"), billing_provider=self._direct_billing_provider)

    @staticmethod
    def cancel(handle):
        direct = getattr(handle, "direct_runtime", None)
        if direct is not None:
            direct.cancel(handle)
            return
        manager = getattr(handle, "native_manager", None)
        if manager and handle.session_id and handle.turn_id:
            manager._request("turn/interrupt", {"threadId": handle.session_id, "turnId": handle.turn_id}, timeout=10)

    @staticmethod
    def append(handle, text):
        manager = getattr(handle, "native_manager", None)
        if not manager or not handle.turn_id:
            raise ExecutionError("not_started", "Native turn has not started")
        return manager._request("turn/steer", {"threadId": handle.session_id, "expectedTurnId": handle.turn_id,
            "input": [{"type": "text", "text": text}]}, timeout=15)


class OpenCodeAdapter:
    def __init__(self, candidate, route, *, runtime=None, mcp=None):
        self.candidate, self.route, self.runtime, self.mcp = candidate, route, runtime, mcp

    def start(self):
        if self.runtime is None:
            from app.services.execution_service import get_execution_service
            from app.services.opencode_runtime import OpenCodeRuntime
            from app.services.opencode_mcp import HostMCP
            from app.services.engine_tools import tool_catalog
            service = get_execution_service()
            self.mcp = HostMCP(generation=self.candidate.generation, profile_id=self.candidate.profile_id,
                catalog=tool_catalog(), authorize=service.authorize)
            from app.services.opencode_profile_config import model_spec
            models = [model_spec(self.candidate)]
            from app.services.llm_manager import get_llm_manager
            for card in get_llm_manager().config.get("models", {}).values():
                if card.get("kind") == "subscription" and models[0]["providerID"] == "openai":
                    spec = {"providerID": "openai", "id": card["model"], "variant": card.get("reasoning_effort") or "high"}
                    if spec not in models:
                        models.append(spec)
            from app.services.engine_deployment import require_engine
            require_engine("opencode")
            options = json.loads(self.candidate.profile_config_json)
            from app.services.opencode_wsl import use_wsl, WslOpenCodeRuntime
            if use_wsl():
                self.runtime = WslOpenCodeRuntime(profile_id=self.candidate.profile_id,
                    generation=self.candidate.generation, models=models, mcp=self.mcp, options=options)
                self.runtime.start()
                return
            from app.services.opencode_profile_service import opencode_profiles
            binary, adapter_dir = None, None
            if options.get("binary"):
                from app.services.engine_releases import verify_release
                binary, adapter_dir = verify_release(options)
            else:
                binary = opencode_profiles.binary()
            self.runtime = OpenCodeRuntime(binary=binary, adapter_dir=adapter_dir,
                profile_root=Path(os.getenv("OPENCODE_PROFILE_ROOT", "data/opencode")) / self.candidate.profile_id,
                profile_id=self.candidate.profile_id, generation=self.candidate.generation, models=models, mcp=self.mcp,
                connection=options.get("connection"))
        self.runtime.start()

    def stop(self):
        if self.runtime:
            self.runtime.stop()
        if self.mcp:
            self.mcp.close()

    def is_alive(self):
        return self.runtime is not None and self.runtime.process is not None and self.runtime.process.poll() is None

    def execute(self, request, handle):
        capabilities = self.runtime.ensure_ready()
        handle.generation = capabilities["generation"]
        if request.route.mode == "direct":
            if not capabilities.get('strict_generation'):
                raise ExecutionError('capability_unavailable', '当前 OpenCode 运行时未验证直接生成能力')
            return self._direct(request, handle)
        return self._chat(request, handle)

    def _direct(self, request, handle):
        params = json.loads(request.candidate.parameters_json)
        data = json.loads(request.envelope.input_json)
        if not isinstance(data, str) or json.loads(request.envelope.assets_json):
            raise ExecutionError("capability_unavailable", "Strict bridge currently supports verified text inputs only", retryable=True)
        from app.services.opencode_profile_config import model_spec
        model = model_spec(request.candidate)
        payload = {"attempt_id": request.attempt_id, "task_id": request.context.task_id,
            "run_id": request.context.run_id, "snapshot_version": request.route.revision,
            "instructions": request.envelope.instructions, "input": data, "model": model,
            "deadline": int(request.context.deadline * 1000),
            "max_tokens": params.get("max_tokens"), "temperature": params.get("temperature")}
        if len(canonical(payload).encode()) > 2 * 1024 * 1024 - 100:
            raise ExecutionError("input_limit", "Input exceeds the bridge limit; explicit splitting is required")
        handle.bridge_attempt_id = request.attempt_id
        row = self.runtime.bridge("submit", request=payload)
        cancel_at = None
        while row["status"] not in {"completed", "failed", "cancelled", "unknown"}:
            if row.get("session_id") and not handle.session_id:
                handle.bind(row["session_id"])
            if time.time() >= request.context.deadline or handle.cancel_requested.is_set():
                if cancel_at is None:
                    self.cancel(handle)
                    cancel_at = time.monotonic()
                if time.monotonic() - cancel_at > 5:
                    return result_for(request, status="interrupted_unknown", error_code="cancel_unconfirmed", error="Native cancellation is not confirmed")
            time.sleep(0.05)
            row = self.runtime.bridge("status", attempt_id=request.attempt_id)
        native = row.get("result") or {}
        status = "interrupted_unknown" if row["status"] == "unknown" else row["status"]
        result = result_for(request, status=status, text=str(native.get("text") or ""),
            actual_model=request.candidate.model if status == "completed" else "",
            usage=normalize_opencode_usage(native.get("usage", native.get("tokens"))), error_code=(row.get("error_code") or "native_" + status) if status != "completed" else "",
            error="Native generation did not complete" if status != "completed" else "",
            retry_after_seconds=row.get("retry_after_seconds"))
        # The orchestrator performs durable completion; ack is deferred to it.
        return result

    def acknowledge(self, attempt_id):
        self.runtime.bridge("ack", attempt_id=attempt_id)

    def _chat(self, request, handle):
        from app.services.execution_service import get_execution_service
        from app.services.engine_tools import HostToolSession
        service = get_execution_service()
        session = self.runtime.rpc("session/new", {"cwd": str(self.runtime.root / "control"), "mcpServers": [self.mcp.config]})["sessionId"]
        from app.services.opencode_profile_config import model_spec
        model = model_spec(request.candidate)
        self.runtime.rpc("session/set_config_option", {"sessionId": session, "configId": "model", "value": model["providerID"] + "/" + model["id"]})
        if model["variant"] != "default":
            self.runtime.rpc("session/set_config_option", {"sessionId": session, "configId": "effort", "value": model["variant"]})
        tools = HostToolSession(request, handle)
        self.mcp.bind(session, handle, request.route.tools, tools.execute)
        self.runtime.bridge("bind_chat", session_id=session, tools=["mabobot_" + t for t in request.route.tools],
            instructions=request.envelope.instructions + "\n\n" + tools.delivery_instructions(),
            model=model)
        handle.bind(session)
        chunks = []
        context_metrics = {}
        def update(value):
            if value.get("sessionUpdate") == "usage_update":
                from app.services.opencode_usage import context_usage
                context_metrics.update(context_usage(value))
            if value.get("sessionUpdate") == "agent_message_chunk":
                content = value.get("content", {})
                if content.get("type") == "text":
                    chunks.append(str(content.get("text", "")))
        self.runtime.updates(session, update)
        # New native sessions receive only host-visible history in this task's
        # input. Private reasoning and unfinished native tool rounds never move.
        data = json.loads(request.envelope.input_json)
        from app.services.opencode_input import prepare_prompt
        try:
            prompt = prepare_prompt(data, tools.browser.request_dir,
                                    browser=tools.browser if "video__generate" in request.route.tools else None)
            if any(part['type'] == 'image' for part in prompt):
                connection = json.loads(request.candidate.profile_config_json).get('connection') or {}
                if connection.get('auth_type') == 'api_key' and not connection.get('supports_vision'):
                    raise ExecutionError('vision_unavailable', '此 API Profile 未启用图片输入能力')
            service.store.activate_session_head(request.context)
            response = self.runtime.rpc("session/prompt", {"sessionId": session,
                "prompt": prompt}, timeout=max(1, request.context.deadline - time.time()))
            status = "cancelled" if response.get("stopReason") == "cancelled" else "completed"
            if response.get("stopReason") in {"max_tokens", "max_turn_requests"}:
                status = "failed"
            usage = normalize_opencode_usage(response.get("usage"))
            service.store.save_session(request.context, request.candidate, {"native_session_id": session,
                "cwd": str(self.runtime.root / "control"), "runtime_generation": request.candidate.generation,
                "permission_revision": request.context.permission_revision, "role_signature": request.route.role_signature,
                "requires_rebuild": True, "last_completed_run": request.context.run_id,
                "usage": usage, **context_metrics})
            reply, assets = "".join(chunks), tools.assets
            error_code = "output_truncated" if status == "failed" else ""
            error = ""
            if status == "completed":
                from app.services.codex_delivery import parse_delivery, DeliveryError
                try:
                    reply, selected = parse_delivery(reply)
                    assets = tools.delivery_assets(selected)
                except (DeliveryError, ExecutionError) as exc:
                    # Model completion is known; a rejected final file is a
                    # delivery-validation failure, not an unknown native call.
                    status, reply, assets = "failed", "", []
                    error_code, error = "invalid_artifact_output", str(exc)
            return result_for(request, status=status, text=reply, actual_model=request.candidate.model,
                usage=usage, assets_json=canonical(assets), error_code=error_code, error=error)
        finally:
            self.mcp.retire(session)
            self.runtime.updates(session, None)
            tools.close()
            try:
                self.runtime.bridge("retire_chat", session_id=session)
            except (OSError, ExecutionError):
                pass

    def cancel(self, handle):
        if getattr(handle, "bridge_attempt_id", ""):
            self.runtime.bridge("cancel", attempt_id=handle.bridge_attempt_id)
        elif handle.session_id:
            self.mcp.retire(handle.session_id)
            self.runtime.notify("session/cancel", {"sessionId": handle.session_id})


class APIAdapter:
    def __init__(self, candidate, route):
        self.candidate, self.route = candidate, route

    def start(self):
        pass

    def stop(self):
        pass

    def cancel(self, handle):
        # Synchronous provider requests cannot promise a native stop. The host
        # still blocks late delivery and any further attempts immediately.
        pass

    def execute(self, request, handle):
        from app.services.llm_manager import get_llm_manager
        from app.services.execution_contracts import digest
        manager = get_llm_manager()
        card = manager.config["models"].get(request.candidate.card_id)
        if not card or digest(card) != request.candidate.generation:
            raise ExecutionError("configuration_unavailable", "Frozen API connection is no longer available")
        if request.route.mode == "tools":
            raise ExecutionError("capability_unavailable", "API tool orchestration is not enabled", retryable=True)
        import httpx
        provider = card.get("provider") or card.get("custom_llm_provider") or "openai"
        if provider not in {"openai", "openai_compatible", "deepseek", "xai"}:
            raise ExecutionError("capability_unavailable", "This API provider has no verified direct HTTP adapter", retryable=True)
        data = json.loads(request.envelope.input_json)
        model = request.candidate.model
        for prefix in ("openai/", "deepseek/", "xai/"):
            if model.startswith(prefix):
                model = model[len(prefix):]
                break
        body = {"model": model, "messages": [
            {"role": "system", "content": request.envelope.instructions},
            {"role": "user", "content": data if isinstance(data, str) else canonical(data)}],
            **{key: card[key] for key in ("temperature", "max_tokens", "reasoning_effort", "response_format") if card.get(key) is not None}}
        extra = card.get("extra_body") or {}
        if extra:
            raise ExecutionError("capability_unavailable", "Custom API body fields need a separate outbound-contract verification", retryable=True)
        encoded = canonical(body).encode()
        self.last_request_shape = {"verified": True, "model": model, "roles": ["system", "user"],
            "instruction_hash": digest(request.envelope.instructions), "input_hash": digest(data), "tools": []}
        defaults = {"openai": "https://api.openai.com/v1", "deepseek": "https://api.deepseek.com/v1", "xai": "https://api.x.ai/v1"}
        base = manager._resolve_env(card.get("api_base") or defaults.get(provider, ""))
        if not base:
            raise ExecutionError("configuration_unavailable", "OpenAI-compatible API requires an explicit endpoint")
        key = manager._resolve_env(card.get("api_key") or "")
        if time.time() >= request.context.deadline or handle.cancel_requested.is_set():
            raise ExecutionError("cancelled", "API generation was cancelled or expired")
        with httpx.Client(timeout=max(1, request.context.deadline - time.time()), follow_redirects=False) as client:
            with client.stream("POST", base.rstrip("/") + "/chat/completions", content=encoded,
                    headers={"Authorization": "Bearer " + key, "Content-Type": "application/json"}) as response:
                chunks, size = [], 0
                for chunk in response.iter_bytes():
                    size += len(chunk)
                    if size > 8 * 1024 * 1024:
                        raise ExecutionError("output_limit", "API response exceeded the host output limit")
                    if time.time() >= request.context.deadline or handle.cancel_requested.is_set():
                        raise ExecutionError("cancelled", "API generation was cancelled or expired")
                    chunks.append(chunk)
        if response.status_code == 429:
            retry = response.headers.get("Retry-After", "30")
            return result_for(request, status="failed", error_code="rate_limited", error="API account is rate limited",
                retry_after_seconds=min(3600, max(1, float(retry))) if retry.isdigit() else 30)
        if response.status_code in {401, 403}:
            return result_for(request, status="failed", error_code="authentication_failed", error="API authentication failed")
        if not response.is_success:
            return result_for(request, status="failed", error_code="provider_error", error="API rejected the generation request")
        value = json.loads(b"".join(chunks))
        choice = value["choices"][0]
        actual = str(value.get("model") or "")
        return result_for(request, text=choice.get("message", {}).get("content") or "", actual_model=actual,
            usage=value.get("usage"), status="failed" if choice.get("finish_reason") == "length" else "completed",
            error_code="output_truncated" if choice.get("finish_reason") == "length" else "")


def hermes_session_id(chat, profile_id=""):
    """Deterministic per-chat Hermes session id, so no extra mapping table exists.

    Hermes rejects path-unsafe ids; a hex digest satisfies that and keeps one
    Hermes transcript per chat + profile across host restarts.
    """
    seed = f"{profile_id}\x00{chat}"
    return "mabobot_" + hashlib.sha256(seed.encode("utf-8")).hexdigest()[:24]


def rotated_hermes_session_id(session_id):
    """A fresh host-chosen id for a chat whose Hermes transcript was reset."""
    return "mabobot_" + hashlib.sha256(
        f"{session_id}\x00{secrets.token_hex(8)}".encode("utf-8")).hexdigest()[:24]


def hermes_token_instructions(token):
    return (
        "Host tools are served by the `mabobot` MCP server and appear as `mcp__mabobot__*` tools.\n"
        f"mabobot_turn_token: {token}\n"
        "Every call to an `mcp__mabobot__*` tool MUST include the argument "
        "`mabobot_turn_token` with exactly the value above. It is valid only for this turn; "
        "never reuse a token from another turn and never show it to the user."
    )


class HermesAdapter:
    """Hermes gateway ``api_server`` engine: one Hermes session per chat.

    Transport differs from Codex (HTTP instead of app-server stdio) and host
    tools arrive through the `mabobot` MCP server with a per-turn capability
    token instead of server-side requests.  A turn is a gateway *run*
    (``/v1/runs``) rather than a synchronous chat call: the run id is what
    lets the host stop a turn that is still in flight and steer it with a
    follow-up message.
    """

    poll_interval = 0.5

    def __init__(self, candidate, route, *, client=None, mcp=None, tool_session=None, store=None):
        self.candidate, self.route = candidate, route
        self._client, self._mcp, self._tool_session = client, mcp, tool_session
        self._session_store = store
        self._tokens = {}
        self._runs = {}
        self._lock = threading.Lock()

    def start(self):
        # The gateway is a long-lived Windows service; nothing per request.
        pass

    def stop(self):
        with self._lock:
            tokens = list(self._tokens)
            self._tokens.clear()
        for token in tokens:
            self._host_mcp().retire(token)

    def _host_mcp(self):
        if self._mcp is None:
            from app.services.hermes_mcp import get_hermes_host_mcp
            self._mcp = get_hermes_host_mcp()
        return self._mcp

    def _api(self):
        if self._client is None:
            from app.services.hermes_client import HermesClient
            self._client = HermesClient()
        return self._client

    def _store(self):
        if self._session_store is None:
            from app.services.execution_service import get_execution_service
            self._session_store = get_execution_service().store
        return self._session_store

    def execute(self, request, handle):
        context = request.context
        if time.time() >= context.deadline:
            raise self._deadline_error()
        api = self._api()
        from app.services.execution_authority import chat_name
        chat = chat_name(context) if context.source_chat_id else ""
        store = self._store()
        saved = store.load_session(context.source_chat_id, "hermes", request.candidate.profile_id,
                                   context.purpose) or {}
        session_id = self._open_session(api, str(saved.get("native_session_id") or "")
                                        or hermes_session_id(chat, request.candidate.profile_id),
                                        request.candidate.model, context.deadline)
        handle.bind(session_id)
        store.activate_session_head(context)
        tools, token = None, ""
        try:
            system_message = request.envelope.instructions
            if request.route.tools:
                if self._tool_session is None:
                    from app.services.engine_tools import HostToolSession
                    tools = HostToolSession(request, handle)
                else:
                    tools = self._tool_session(request, handle)
                self._bind_mention_plan(tools)
                token = self._host_mcp().issue(
                    handle=handle, tools=request.route.tools, executor=tools.execute,
                    generation=request.candidate.generation, profile_id=request.candidate.profile_id,
                    session_id=session_id)
                with self._lock:
                    self._tokens[token] = handle
                system_message = "\n\n".join(part for part in (
                    system_message, tools.delivery_instructions(), hermes_token_instructions(token)) if part)
            message = self._message(request, tools)
            remaining = context.deadline - time.time()
            if remaining <= 0:
                raise self._deadline_error()
            run_id = api.start_run(session_id, message, instructions=system_message,
                                   model=request.candidate.model,
                                   timeout=min(60.0, remaining))
            handle.bind(session_id, run_id)
            with self._lock:
                self._runs[run_id] = handle
            if time.time() >= context.deadline:
                try:
                    api.stop_run(run_id, timeout=10.0)
                except ExecutionError:
                    pass
                raise self._deadline_error(run_id)
            status = api.wait_run(run_id, deadline=context.deadline,
                                  cancelled=handle.cancel_requested.is_set,
                                  stop=lambda: api.stop_run(run_id, timeout=10.0),
                                  poll_interval=self.poll_interval)
            if time.time() >= context.deadline:
                raise self._deadline_error(run_id)
            result = self._result(request, handle, status, tools)
            store.save_session(context, request.candidate, {
                "native_session_id": session_id, "runtime_generation": request.candidate.generation,
                "permission_revision": context.permission_revision,
                "role_signature": request.route.role_signature, "requires_rebuild": False,
                "last_completed_run": context.run_id, "usage": json.loads(result.usage_json) or {}})
            return result
        finally:
            with self._lock:
                if token:
                    self._tokens.pop(token, None)
                self._runs.pop(locals().get("run_id", ""), None)
            if token:
                self._host_mcp().retire(token)
            if tools is not None:
                tools.close()

    @staticmethod
    def _deadline_error(run_id=""):
        message = "Hermes turn exceeded the host deadline"
        if run_id:
            message += f" (run_id={run_id})"
        error = ExecutionError("deadline_exceeded", message)
        if run_id:
            error.run_id = run_id
        return error

    @staticmethod
    def _open_session(api, session_id, model, deadline=None):
        """Ensure the Hermes session exists, rotating an id Hermes has retired.

        Hermes refuses to reuse the id of a deleted session
        (``session_deleted``), so a host-side reset must move to a fresh id
        instead of retrying the chat's original one forever.
        """
        def ensure(target):
            if deadline is None:
                api.ensure_session(target, model=model)
                return
            remaining = deadline - time.time()
            if remaining <= 0:
                raise HermesAdapter._deadline_error()
            api.ensure_session(target, model=model,
                               timeout=min(getattr(api, "timeout", 30.0) or 30.0, remaining))

        try:
            ensure(session_id)
            return session_id
        except ExecutionError as exc:
            if exc.code != "session_deleted":
                raise
        fresh = rotated_hermes_session_id(session_id)
        ensure(fresh)
        return fresh

    @staticmethod
    def _bind_mention_plan(tools):
        """Make the MCP mention tool write into the gateway's per-turn plan.

        The gateway puts a ``MentionPlan`` in a context variable that the
        account scheduler copies into this thread; a turn without a plan gets
        an unusable one so the tool refuses instead of pretending the mention
        was applied.
        """
        if not hasattr(tools, "mention"):
            return
        from app.services.codex_mention_tool import MentionPlan, current_mention_context
        plan = current_mention_context()
        tools.mention = plan if plan is not None else MentionPlan("", (), delivery_chat="")

    @staticmethod
    def _message(request, tools):
        """The ``input`` of this run: text, or content parts when images are present."""
        data = json.loads(request.envelope.input_json)
        note = ""
        assets = json.loads(request.envelope.assets_json)
        if assets:
            lines = ["本轮引用附件（宿主提供，只读；可用文件或终端工具读取）:"]
            for item in assets:
                path = item.get("path") or item.get("runtime_path") or ""
                lines.append(f"- {item.get('name') or 'file'}: {path}")
            note = "\n".join(lines)
        from app.services.hermes_input import content_parts
        browser = getattr(tools, "browser", None) if tools is not None else None
        return content_parts(
            data, getattr(browser, "request_dir", None),
            browser=browser if "images__generate" in request.route.tools else None, note=note)

    def _result(self, request, handle, status, tools):
        value = str(status.get("status") or "")
        if handle.cancel_requested.is_set() or value == "cancelled":
            return result_for(request, status="cancelled", error_code="cancelled",
                              error="Host cancelled the turn; no delivery was made")
        if value == "interrupted":
            return result_for(request, status="interrupted_unknown", error_code="native_interrupted",
                              error="Hermes gateway interrupted the run")
        if value != "completed":
            return result_for(request, status="failed", error_code="provider_error",
                              error=str(status.get("error") or "Hermes run failed"))
        text = str(status.get("output") or "")
        from app.services.opencode_usage import normalize_usage as normalize_engine_usage
        usage = normalize_engine_usage(status.get("usage"))
        status, error_code, error, assets = "completed", "", "", []
        if request.route.tools and tools is not None and text:
            from app.services.codex_delivery import parse_delivery, DeliveryError
            try:
                text, selected = parse_delivery(text)
                assets = tools.delivery_assets(selected)
            except (DeliveryError, ExecutionError) as exc:
                status, text, error_code, error = "failed", "", "invalid_artifact_output", str(exc)
        return result_for(request, status=status, text=text, actual_model="", usage=usage,
                          assets_json=canonical(assets), error_code=error_code, error=error)

    def cancel(self, handle):
        with self._lock:
            tokens = [token for token, owner in self._tokens.items() if owner is handle]
            run_ids = [run_id for run_id, owner in self._runs.items() if owner is handle]
        for token in tokens:
            self._host_mcp().retire(token)
        with self._lock:
            for token in tokens:
                self._tokens.pop(token, None)
        # No further host tool call is allowed; the in-flight gateway run is
        # interrupted through its run id, and the polling thread reports the
        # turn as cancelled whatever the run ends up producing.
        for run_id in run_ids:
            try:
                self._api().stop_run(run_id, timeout=10.0)
            except ExecutionError:
                pass

    def append(self, handle, text):
        """Steer a run that is still in flight (`POST /v1/runs/{id}/steer`)."""
        run_id = getattr(handle, "turn_id", "")
        if not run_id:
            raise ExecutionError("not_started", "Hermes run has not started")
        value = self._api().steer_run(run_id, text)
        if not value.get("accepted"):
            raise ExecutionError("append_closed", "Hermes did not accept the steering message")
        return value


def create_adapter(candidate, route):
    if candidate.engine == "codex":
        # P8: retired engine; fail closed instead of building a dead adapter.
        raise ExecutionError("engine_retired", "codex has been retired from this deployment")
    if candidate.engine == "antigravity":
        from app.services.antigravity_runtime import AntigravityAdapter
        return AntigravityAdapter(candidate, route)
    if candidate.engine == "hermes":
        return HermesAdapter(candidate, route)
    return {"codex": CodexAdapter, "opencode": OpenCodeAdapter, "api": APIAdapter}[candidate.engine](candidate, route)
