#!/usr/bin/env python3
"""Slim workspace worker reached over SSH (D12, host 8c12g).

Reads JSON lines on stdin and answers on stdout, the same framing the host
uses for the OpenCode worker.  It only knows two methods:

``ping``       endpoint self-check (bwrap version, mount point present)
``workspace``  run one command inside ``RestrictedExecutor`` (bwrap)

The SSH key is bound to a forced command that only starts this script with a
valid ``--project-id``, so the ``mabobot-worker`` account can never reach a
shell, port forwarding or any other host file.
"""
from __future__ import annotations

import argparse
from concurrent.futures import ThreadPoolExecutor
import json
import os
import re
import shutil
import subprocess
import sys
import threading
from pathlib import Path

MAX_FRAME = 8 * 1024 * 1024
PROJECT_ID = re.compile(r"[a-f0-9]{8}")
DEFAULT_MOUNT = "/mnt/win11"


def _bwrap_version() -> str:
    binary = shutil.which("bwrap")
    if not binary:
        return ""
    try:
        return subprocess.check_output([binary, "--version"], text=True, timeout=5).strip()
    except (OSError, subprocess.SubprocessError):
        return ""


def _workspace_root() -> Path:
    return Path(os.getenv("MABOBOT_WORKSPACE_MOUNT") or DEFAULT_MOUNT).resolve()


def _checked_workspace(value, root: Path) -> str:
    """R-W6: the worker only ever binds a directory inside the Win11 mount."""
    from app.services.execution_contracts import ExecutionError
    path = Path(str(value))
    if not path.is_absolute() or any(part in {".", ".."} for part in path.parts):
        raise ExecutionError("unsafe_workspace", "Workspace path must be absolute")
    if not path.resolve().is_relative_to(root):
        raise ExecutionError("unsafe_workspace", "Workspace is outside the configured mount")
    return str(path)


def main() -> int:
    parser = argparse.ArgumentParser()
    parser.add_argument("--project-id", required=True)
    arguments = parser.parse_args()
    if not PROJECT_ID.fullmatch(arguments.project_id):
        print("Invalid project", file=sys.stderr)
        return 2
    for stream in (sys.stdin, sys.stdout):
        try:
            stream.reconfigure(encoding="utf-8", errors="replace", newline="\n")
        except AttributeError:
            pass
    sys.path.insert(0, str(Path(__file__).resolve().parents[2]))
    from app.services.execution_contracts import ExecutionError, canonical
    from app.services.restricted_executor import RestrictedExecutor

    closing, write_lock = threading.Event(), threading.Lock()

    def send(value):
        try:
            with write_lock:
                sys.stdout.write(canonical(value) + "\n")
                sys.stdout.flush()
        except (BrokenPipeError, OSError):
            closing.set()

    def handle(message):
        identifier = message.get("id")
        try:
            method, params = message.get("method"), message.get("params") or {}
            if method == "ping":
                mount = params.get("mount") or ""
                send({"id": identifier, "result": {
                    "ok": True, "bwrap": _bwrap_version(),
                    "mount": bool(mount) and Path(mount).is_dir(), "uid": os.getuid()}})
                return
            if method == "workspace":
                workspace = _checked_workspace(params["workspace"], _workspace_root())
                executor = RestrictedExecutor(workspace, writable=params["writable"],
                    public_network=params.get("public_network", False), cancelled=closing.is_set,
                    timeout=params.get("timeout", 20),
                    max_workspace_bytes=params.get("max_workspace_bytes", 128 * 1024 * 1024))
                send({"id": identifier, "result": executor.execute(params["argv"])})
                return
            raise ExecutionError("unsupported_method", "Unsupported workspace worker method")
        except ExecutionError as exc:
            send({"id": identifier, "error": {"code": exc.code, "message": str(exc)}})
        except Exception:
            send({"id": identifier, "error": {"code": "native_error", "message": "Workspace worker failed"}})

    pool = ThreadPoolExecutor(4, thread_name_prefix="workspace-worker")
    try:
        while True:
            line = sys.stdin.readline(MAX_FRAME + 1)
            if not line or len(line.encode("utf-8", "replace")) > MAX_FRAME:
                break
            try:
                message = json.loads(line)
            except ValueError:
                continue
            if isinstance(message, dict):
                pool.submit(handle, message)
    finally:
        # stdin EOF (host cancelled or disconnected): stop bwrap descendants.
        closing.set()
        pool.shutdown(wait=True, cancel_futures=True)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
