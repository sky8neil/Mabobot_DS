"""HTTP client for a Hermes gateway ``api_server`` (default 127.0.0.1:8642).

Only the endpoints the host needs are modelled:

* ``GET /health`` — the engine probe;
* ``POST /api/sessions`` / ``DELETE /api/sessions/{id}`` — the session id is
  chosen by the host so the chat mapping needs no extra table;
* ``POST /v1/runs`` and its status/stop/steer siblings — one agent turn.  The
  run API returns immediately with a ``run_id``, which is what lets the host
  stop a turn that is still in flight (``/api/sessions/{id}/chat`` cannot be
  interrupted) and steer one with a follow-up message.

The gateway is loopback-only; the API key is a bearer secret read from the
environment, never logged.
"""
from __future__ import annotations

import os
import time

import httpx

from app.services.execution_contracts import ExecutionError

DEFAULT_BASE_URL = "http://127.0.0.1:8642"
# Statuses ``GET /v1/runs/{id}`` reports once the turn is over for good.
TERMINAL_RUN_STATUSES = frozenset({"completed", "failed", "cancelled", "interrupted"})


class HermesClient:
    def __init__(self, base_url=None, api_key=None, *, transport=None, timeout=30.0):
        self.base_url = (base_url or os.getenv("HERMES_API_URL") or DEFAULT_BASE_URL).rstrip("/")
        self.api_key = api_key if api_key is not None else (os.getenv("HERMES_API_KEY") or "")
        self.transport = transport
        self.timeout = timeout

    def _client(self, timeout):
        headers = {"Authorization": "Bearer " + self.api_key} if self.api_key else {}
        return httpx.Client(base_url=self.base_url, timeout=timeout, transport=self.transport,
                            headers=headers, follow_redirects=False)

    @staticmethod
    def _check(response, *, missing="session_missing", conflict="session_exists"):
        if response.status_code in {401, 403}:
            raise ExecutionError("authentication_failed", "Hermes gateway rejected the API key")
        if response.status_code == 429:
            raise ExecutionError("rate_limited", "Hermes gateway is rate limited", retryable=True)
        if response.status_code == 409:
            # Hermes refuses to reuse the id of a deleted session
            # (``session_deleted``) and answers 409 for an id it never had.
            detail = ""
            try:
                detail = str(((response.json() or {}).get("error") or {}).get("code") or "")
            except Exception:
                pass
            if detail == "session_deleted":
                raise ExecutionError("session_deleted",
                                     "Hermes refuses to reuse the id of a deleted session")
            raise ExecutionError(conflict, "Hermes gateway reported a conflict")
        if response.status_code == 404:
            raise ExecutionError(missing, "Hermes gateway found no such row")
        if not response.is_success:
            detail = ""
            try:
                detail = str(((response.json() or {}).get("error") or {}).get("message") or "")[:300]
            except Exception:
                pass
            raise ExecutionError("provider_error",
                                 f"Hermes gateway returned {response.status_code}"
                                 + (f": {detail}" if detail else ""),
                                 retryable=response.status_code >= 500)
        return response

    def _request(self, method, path, *, timeout=None, missing="session_missing",
                 conflict="session_exists", **kwargs):
        try:
            with self._client(timeout or self.timeout) as client:
                return self._check(client.request(method, path, **kwargs),
                                   missing=missing, conflict=conflict)
        except httpx.TimeoutException:
            raise ExecutionError("provider_timeout", "Hermes gateway timed out", retryable=True)
        except httpx.HTTPError as exc:
            raise ExecutionError("transport_unknown", f"Hermes gateway is unreachable: {type(exc).__name__}")

    def health(self):
        return self._request("GET", "/health").json()

    def ensure_session(self, session_id, *, model=None, system_prompt=None, timeout=None):
        """Create the host-chosen session id once; an existing row is reused."""
        body = {"id": session_id}
        if model:
            body["model"] = model
        if system_prompt:
            body["system_prompt"] = system_prompt
        if timeout is not None:
            timeout = min(timeout, self.timeout)
        try:
            self._request("POST", "/api/sessions", json=body, timeout=timeout)
        except ExecutionError as exc:
            if exc.code != "session_exists":
                raise
        return session_id

    def delete_session(self, session_id):
        """Delete one Hermes transcript; a missing row is not an error."""
        try:
            self._request("DELETE", f"/api/sessions/{session_id}")
        except ExecutionError as exc:
            if exc.code != "session_missing":
                raise
            return False
        return True

    # -- asynchronous runs -------------------------------------------------

    def start_run(self, session_id, message, *, instructions=None, model=None, timeout=None):
        """Start one agent turn and return its run id (202 from the gateway)."""
        body = {"session_id": session_id, "input": message}
        if instructions:
            body["instructions"] = instructions
        if model:
            body["model"] = model
        if timeout is not None:
            timeout = min(timeout, 60.0)
        value = self._request("POST", "/v1/runs", json=body,
                              timeout=timeout or self.timeout,
                              conflict="session_missing").json()
        run_id = str(value.get("run_id") or "")
        if not run_id:
            raise ExecutionError("provider_error", "Hermes gateway accepted a run without an id")
        return run_id

    def get_run(self, run_id, timeout=None):
        return self._request("GET", f"/v1/runs/{run_id}", timeout=timeout or self.timeout,
                             missing="run_missing").json()

    def stop_run(self, run_id, timeout=None):
        """Ask the gateway to interrupt a run; terminal runs answer with their status."""
        return self._request("POST", f"/v1/runs/{run_id}/stop", json={},
                             timeout=timeout or 15.0, missing="run_missing").json()

    def steer_run(self, run_id, text, timeout=None):
        """Append a follow-up instruction to a run that is still in flight."""
        return self._request("POST", f"/v1/runs/{run_id}/steer", json={"input": text},
                             timeout=timeout or 15.0, missing="run_missing",
                             conflict="append_closed").json()

    def wait_run(self, run_id, *, deadline=None, cancelled=None, stop=None, poll_interval=0.5):
        """Poll a run until it reaches a terminal status.

        ``cancelled()`` is asked on every poll; the first True answer calls
        ``stop()`` once (the host's ``/v1/runs/{id}/stop``).  A run the gateway
        no longer knows about is reported as ``interrupted_unknown``: neither
        success nor failure is proven, so the host must reconcile instead of
        retrying blindly.
        """
        stopping = False

        def stop_once():
            nonlocal stopping
            if stopping:
                return
            stopping = True
            if stop is not None:
                try:
                    stop()
                except ExecutionError:
                    pass

        def deadline_error():
            error = ExecutionError(
                "deadline_exceeded",
                f"Hermes turn exceeded the host deadline (run_id={run_id})")
            error.run_id = run_id
            return error

        def remaining():
            if deadline is None:
                return None
            left = deadline - time.time()
            if left <= 0:
                stop_once()
                raise deadline_error()
            return left

        while True:
            if cancelled is not None and not stopping and cancelled():
                stop_once()
            left = remaining()
            timeout = min(15.0, left) if left is not None else 15.0
            try:
                status = self.get_run(run_id, timeout=timeout)
            except ExecutionError as exc:
                remaining()
                if exc.code == "run_missing":
                    raise ExecutionError(
                        "interrupted_unknown",
                        "Hermes no longer knows this run; the result requires reconciliation")
                raise
            remaining()
            if str(status.get("status") or "") in TERMINAL_RUN_STATUSES:
                return status
            if deadline is not None:
                left = remaining()
                time.sleep(min(poll_interval, left))
            else:
                time.sleep(poll_interval)
