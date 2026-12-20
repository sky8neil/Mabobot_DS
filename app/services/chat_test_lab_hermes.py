"""Hermes-backed chat test-lab sessions (P7.2b).

The Codex lab drives a Codex app-server.  Hermes has no app-server: host tools
arrive over the ``mabobot`` MCP bridge with a per-turn capability token and a
turn is a gateway *run* (``/v1/runs``).  ``HermesLabSession`` therefore reuses
the production ``HermesAdapter`` (same session/run/stop protocol) and plugs in
the lab's own tool executor and an isolated execution store, so a test turn
sees exactly the isolated toolset the Codex lab sees — live history
(read-only), wechat mention plan, lab-only schedules, image/browser tools —
and never touches production delivery or the production ledger.
"""
from __future__ import annotations

import base64
import json
import time
import uuid
from datetime import datetime
from pathlib import Path
from types import SimpleNamespace

from app.services.chat_test_lab import LAB_INSTRUCTIONS, LIVE_HISTORY_TOOLS, LabSession
from app.services.llm_usage_context import usage_context


class HermesLabEngine:
    """The parts of ``CodexAppServerManager`` that ``WebTurnTools`` touches."""

    use_wsl = False

    def __init__(self):
        from app.services.codex_browser_tool import get_codex_browser_tool

        self.browser_tool = get_codex_browser_tool()
        self._trackers = {}

    def _tracker(self, turn_id):
        return self._trackers.setdefault(turn_id or "current", SimpleNamespace(generated_image_paths=[]))

    def stop(self):
        pass


class HermesLabTools:
    """Host tool surface handed to ``HermesAdapter`` for one lab turn.

    Only the tools issued in the per-turn token can be called; the dispatcher
    already enforced the schema before ``execute`` is reached.
    """

    def __init__(self, session, names):
        self.session, self.names = session, frozenset(names)
        self.mention = None
        self.browser = None

    def delivery_instructions(self):
        return ""

    def execute(self, name, arguments):
        if name not in self.names:
            raise ValueError("本会话未启用该工具")
        namespace, tool = name.split("__", 1)
        return self.session.execute_tool(namespace, tool, arguments)

    def delivery_assets(self, selected):
        # The adapter already parsed the delivery envelope; remember the
        # selection so the lab can resolve files without parsing twice.
        self.session.declared = list(selected or [])
        return []

    def close(self):
        pass


class HermesLabSession(LabSession):
    engine = "hermes"

    def __init__(self, *args, hermes_client=None, hermes_mcp=None, **kwargs):
        super().__init__(*args, **kwargs)
        self.manager = HermesLabEngine()
        self.profile_id = str(self.profile.get("name") or "hermes")
        self.declared = []
        self.handle = None
        self._hermes_client = hermes_client
        self._hermes_mcp = hermes_mcp
        self._store = None

    # ── engine plumbing ────────────────────────────────────────────────────
    def _client(self):
        if self._hermes_client is None:
            from app.services.hermes_client import HermesClient

            self._hermes_client = HermesClient()
        return self._hermes_client

    def _execution_store(self):
        if self._store is None:
            from app.services.execution_store import ExecutionStore

            self._store = ExecutionStore(self.root / "hermes-execution.sqlite3")
        return self._store

    def _request(self, *, instructions, message_text, tools, timeout):
        from app.services.execution_contracts import (
            ExecutionRequest, InputEnvelope, RouteCandidate, RouteSnapshot, TaskContext, canonical,
        )

        profile = self.profile
        candidate = RouteCandidate(
            card_id="lab-" + self.profile_id,
            engine="hermes",
            profile_id=self.profile_id,
            generation=str(profile.get("generation") or "lab"),
            model=str(profile.get("model") or ""),
            account_key=str(profile.get("account_key") or "hermes:" + self.profile_id),
            auth_ref=str(profile.get("auth_ref") or "hermes:gateway"),
            parameters_json=canonical({}),
        )
        route = RouteSnapshot(revision="lab", mode="tools", candidates=(candidate,),
                              max_attempts=1, tools=tuple(tools))
        context = TaskContext.create(
            timeout=timeout,
            request_id=uuid.uuid4().hex,
            source_kind="lab",
            source_chat_id=f"wechat:{self.chat_id}",
            actor_id="test-lab",
            component="chat_test_lab",
            task_type="chat",
            delivery_chat_id="",
            delivery_owner="",
            authorization_ref=f"lab:{self.id}",
            permission_revision="lab",
            purpose="foreground",
        )
        return ExecutionRequest(context, route, InputEnvelope(instructions, canonical(message_text)),
                                uuid.uuid4().hex)

    def _run(self, *, instructions, message_text, tools=(), timeout=300, tools_object=None):
        from app.services.engine_adapters import HermesAdapter
        from app.services.execution_runtime import RunHandle

        request = self._request(instructions=instructions, message_text=message_text,
                                tools=tools, timeout=timeout)
        adapter = HermesAdapter(
            request.candidate, request.route, client=self._client(),
            mcp=self._hermes_mcp, store=self._execution_store(),
            tool_session=(lambda request, handle: tools_object) if tools_object is not None else None,
        )
        handle = RunHandle(request.context, request.attempt_id, request.candidate.generation,
                           persist_cancel=lambda run_id: None, cancel=adapter.cancel)
        self.handle = handle
        try:
            return adapter.execute(request, handle)
        finally:
            handle.complete(None)
            self.handle = None

    # ── tools ──────────────────────────────────────────────────────────────
    def _image_tools(self):
        from app.services.codex_image_tool import tools_for_mode
        from app.services.engine_tools import tool_catalog

        spec = {"name": "images", "description": "", "tools": [
            {"name": item["name"].split("__", 1)[1], "description": item["description"],
             "inputSchema": item["inputSchema"]}
            for item in tool_catalog() if item["name"].startswith("images__")]}
        return {tool["name"] for tool in tools_for_mode(spec, self.image_mode)["tools"]}

    def _tool_names(self):
        from app.services.engine_tools import tool_catalog

        images = self._image_tools()
        names = []
        for item in tool_catalog():
            name = item["name"]
            namespace, tool = name.split("__", 1)
            if namespace == "history" and tool in LIVE_HISTORY_TOOLS:
                names.append(name)
            elif namespace == "wechat" and tool == "mention_reply":
                names.append(name)
            elif namespace == "artifacts" and tool == "list":
                names.append(name)
            elif namespace == "schedules" and self.schedules_enabled:
                names.append(name)
            elif namespace == "wx_browser" and self.browser_allowed:
                names.append(name)
            elif namespace == "search" and self.browser_allowed:
                names.append(name)
            elif namespace == "images" and tool in images:
                names.append(name)
        return tuple(sorted(names))

    def execute_tool(self, namespace, name, arguments):
        if namespace == "search" and name == "web":
            from dataclasses import asdict

            from app.services.local_web_search import LocalWebSearchError, LocalWebSearchService

            try:
                return [asdict(item) for item in LocalWebSearchService().search(arguments["queries"])]
            except LocalWebSearchError:
                return {"status": "unavailable", "reason": "search_backend_unavailable"}
            except KeyError as exc:
                raise ValueError("search__web 需要 queries 参数") from exc
        return super().execute_tool(namespace, name, arguments)

    # ── turn ───────────────────────────────────────────────────────────────
    def _instructions(self):
        from app.services.codex_delivery import delivery_instructions, provider_instructions

        developer = str(self.spec.get("assistant_instructions") or self.spec.get("developer_instructions") or "")
        developer += "\n\n" + provider_instructions(reply_is_json=False, web_search_enabled=self.online,
                                                    image_mode=self.image_mode, lab=True)
        developer += "\n\n" + delivery_instructions(reply_is_json=False)
        return (developer + "\n\n" + LAB_INSTRUCTIONS
                + f"\n测试工作目录：{self.workspace}\n交付目录：{self.workspace / 'outputs'}")

    def run_turn(self, text, sender, uploads, kind="message", quote="", quote_sender=""):
        locked = False
        try:
            with self.model_source("trigger"):
                event, text, reason, locked = self.ingress.decide(
                    text or " ".join(item["name"] for item in uploads), sender, kind, quote, quote_sender,
                )
            if self.cancelled.is_set():
                raise ValueError("测试已停止")
            if reason:
                with self.lock:
                    self.pending_context.append({"role": "user", "name": "history_context",
                                                 "content": f"[{sender}]: {text}"})
                    self.messages.append({"turn": self.turn_number, "role": "notice",
                                          "content": "未接话 · " + reason, "time": time.time()})
                    self.event("reply_skipped", {"reason": reason})
                return
            previous_files = {f["path"]: f["modified_ns"] for f in self.files()}
            if self.cancelled.is_set():
                raise ValueError("测试已停止")
            from app.services.codex_mention_tool import MentionPlan
            from app.services.schedule_context import ScheduleContext
            from app.services.scheduled_tasks import ScheduleActor

            self.mentions = MentionPlan(self.chat)
            self.schedule_context = ScheduleContext(self.chat, ScheduleActor(1, sender), uuid.uuid4().hex, text)
            paths = []
            for item in uploads:
                name = Path(item["name"].replace("\\", "/")).name
                data = base64.b64decode(item["data"], validate=True)
                if len(data) > 6 * 1024 * 1024:
                    raise ValueError("单个上传文件不能超过6MB")
                path = self.inputs / (uuid.uuid4().hex + "-" + name[:120])
                path.parent.mkdir(exist_ok=True)
                path.write_bytes(data)
                paths.append(path)
            from app.services.chat_test_tools import WebTurnTools

            self.turn_tools = WebTurnTools(self, paths, text, previous_files)
            history, fingerprint = self.live_context()
            blocks = []
            if fingerprint != self.last_context_fingerprint:
                blocks.append("【近期聊天背景】\n" + history)
            blocks.extend(str(item.get("content") or "") for item in self.pending_context)
            current = f'[{datetime.now().strftime("%Y-%m-%d %H:%M:%S")}] [{sender}]: {text}'
            if paths:
                current += "\n本轮测试附件：\n" + "\n".join(str(path) for path in paths)
            blocks.append(current)
            tools = HermesLabTools(self, self._tool_names())
            tools.browser = self.turn_tools.context
            tools.mention = self.mentions
            self.declared = []
            with usage_context({"chat_name": self.chat, "chat_type": "test"}):
                result = self._run(instructions=self._instructions(), message_text="\n\n".join(blocks),
                                   tools=tools.names, tools_object=tools, timeout=300)
            self.pending_context.clear()
            self.last_context_fingerprint = fingerprint
            if self.cancelled.is_set():
                raise ValueError("测试已停止")
            if result.status != "completed":
                raise ValueError(result.error or f"Hermes 运行未完成：{result.status}")
            settings = self.spec.get("output_settings", {"enabled": True})
            parts = self.ingress._format_response_parts(result.text or "", settings)
            output_dir = self.workspace / "outputs"
            if self.declared:
                declared = list(self.declared)
            else:
                declared = [f["path"].removeprefix("outputs/") for f in self.files()
                            if previous_files.get(f["path"]) != f["modified_ns"]]
            from app.services.codex_delivery import collect_selected_files

            selected = collect_selected_files(
                declared, generated_paths=[], output_dir=output_dir, use_wsl=False,
                delivery_files=self.turn_tools.context.delivery_refs.snapshot(),
            )
            self.turn_tools.finalize_images(selected)
            changed_files = [{"name": f["name"], "path": Path(f["path"]).relative_to(self.workspace.resolve()).as_posix(),
                              "bytes": f["size"], "mime_type": f["mime_type"]} for f in selected]
            if not parts and not changed_files:
                raise ValueError("模型没有返回可交付的回复或文件")
            usage = json.loads(result.usage_json or "null") or {}
            with self.lock:
                for index, part in enumerate(parts or [""]):
                    self.messages.append({
                        "turn": self.turn_number, "role": "assistant", "content": part, "time": time.time(),
                        "mentions": list(self.mentions.users) if index == 0 else [],
                        "files": changed_files if index == len(parts or [""]) - 1 else [],
                        "usage": usage,
                    })
                self.event("reply_completed", {"tokens": int(usage.get("total_tokens") or 0), "parts": parts,
                                               "mentions": list(self.mentions.users), "files": changed_files})
            self.ingress.remember_reply(event, parts, self.ingress._get_user_role(self.source_chat))
        except Exception as exc:
            self.status = "cancelled" if self.cancelled.is_set() else "failed"
            self.error = str(exc)
            self.event("error", {"message": self.error})
        finally:
            if locked:
                self.ingress._clear_processing(self.source_chat)
            if self.turn_tools:
                self.turn_tools.close()
                self.turn_tools = None
            with self.lock:
                if self.status == "running":
                    self.status = "cancelled" if self.cancelled.is_set() else "idle"
                self.updated = time.time()

    # ── schedule role review ───────────────────────────────────────────────
    def review_schedule(self, definition):
        from app.services.schedule_role_policy import REVIEW_INSTRUCTIONS, REVIEW_SCHEMA, parse_review

        self.event("role_review_started", {"title": definition.get("title")})
        if self.cancelled.is_set():
            raise ValueError("测试已停止")
        payload = json.dumps({"role_prompt": self.persona, "task": definition}, ensure_ascii=False)
        instructions = REVIEW_INSTRUCTIONS + "\n返回 JSON 结构：" + json.dumps(REVIEW_SCHEMA, ensure_ascii=False)
        with usage_context({"chat_name": self.chat, "chat_type": "test"}):
            result = self._run(instructions=instructions, message_text=payload, tools=(), timeout=180)
        if result.status != "completed":
            raise ValueError("测试计划任务的角色边界核对失败")
        return parse_review(result.text, self.persona)

    # ── lifecycle ──────────────────────────────────────────────────────────
    def cancel(self):
        self.cancelled.set()
        if self.status == "idle":
            self.status = "cancelled"
        handle = self.handle
        if handle is not None:
            try:
                handle.cancel()
            except Exception:  # noqa: BLE001 - cancellation is best effort
                pass
        self.event("cancel_requested", {})
