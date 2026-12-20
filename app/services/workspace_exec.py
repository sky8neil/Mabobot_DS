"""Execution endpoint for ``workspace__*`` (D12: SSH to the Linux host).

Win11 no longer has WSL, so ``RestrictedExecutor`` (bwrap) runs on the host
8c12g and is reached over SSH through a forced command that only allows the
slim workspace worker.  ``MABOBOT_WORKSPACE_EXEC`` selects the endpoint:

``ssh``    Win11 -> host (``ssh -T`` + forced command + bwrap)   [default on nt]
``none``   feature disabled: ``workspace__*`` leaves the tool catalog
``local``  in-process RestrictedExecutor (Linux dev / tests)     [default elsewhere]

Everything the model sees is unchanged: the workspace is still ``/workspace``
inside bwrap; only "who runs bwrap" moved.
"""
from __future__ import annotations

import hashlib
import os
import re
import shutil
import subprocess
from pathlib import Path, PureWindowsPath

from app.services.execution_contracts import ExecutionError

MODES = frozenset({"ssh", "none", "local"})
DEFAULT_MOUNT = "/mnt/win11"
REMOTE_WORKER = "/opt/mabobot-worker/scripts/launcher/workspace_worker.py"
PROJECT_ROOT = Path(__file__).resolve().parents[2]

_HOST = re.compile(r"[A-Za-z0-9_.-]{1,253}")
_USER = re.compile(r"[a-z_][a-z0-9_-]{0,31}")
_PROJECT_ID = re.compile(r"[a-f0-9]{8}")
_DRIVE = re.compile(r"[A-Za-z]:")


def exec_mode() -> str:
    """Return the configured endpoint mode; unknown values fail closed."""
    value = (os.getenv("MABOBOT_WORKSPACE_EXEC") or "").strip().lower()
    if not value:
        return "ssh" if os.name == "nt" else "local"
    if value not in MODES:
        raise ExecutionError("workspace_exec_invalid", f"MABOBOT_WORKSPACE_EXEC 取值无效：{value!r}")
    return value


def mount_point() -> str:
    value = (os.getenv("MABOBOT_WORKSPACE_MOUNT") or "").strip() or DEFAULT_MOUNT
    parts = value.split("/")
    if not value.startswith("/") or any(part in {"", ".", ".."} for part in parts[1:]):
        raise ExecutionError("workspace_exec_invalid", "MABOBOT_WORKSPACE_MOUNT 必须是绝对路径")
    return value.rstrip("/") or "/"


def project_id(root: Path | None = None) -> str:
    return hashlib.sha256(str(root or PROJECT_ROOT).lower().encode()).hexdigest()[:8]


def map_windows_path(value: str, mount: str | None = None) -> str:
    """Map ``C:\\a\\b`` to ``<mount>/a/b`` without touching case or separators."""
    windows = PureWindowsPath(value)
    if not _DRIVE.fullmatch(windows.drive):
        raise ExecutionError("unsafe_workspace", "Workspace path must be on a local drive")
    parts = windows.parts[1:]
    if any(part in {"", ".", ".."} or ":" in part or "\\" in part for part in parts):
        raise ExecutionError("unsafe_workspace", "Workspace path contains an unsafe segment")
    base = (mount or mount_point()).rstrip("/")
    return "/".join([base, *parts]) if parts else base


def executor_path(path: Path | str, *, mount: str | None = None) -> str:
    """Path handed to the sandbox endpoint for ``path``."""
    value = str(path)
    if os.name != "nt":
        return value.replace("\\", "/")
    return map_windows_path(value, mount)


def _setting(name: str) -> str:
    value = (os.getenv(name) or "").strip()
    if not value:
        raise ExecutionError("workspace_exec_unavailable", f"未配置 {name}")
    return value


def worker_command() -> list[str]:
    """argv that starts the slim workspace worker on the host over SSH."""
    host = _setting("MABOBOT_WORKSPACE_SSH_HOST")
    if not _HOST.fullmatch(host) or host.startswith("-"):
        raise ExecutionError("workspace_exec_invalid", "MABOBOT_WORKSPACE_SSH_HOST 无效")
    port = _setting("MABOBOT_WORKSPACE_SSH_PORT")
    if not port.isdigit() or not 1 <= int(port) <= 65535:
        raise ExecutionError("workspace_exec_invalid", "MABOBOT_WORKSPACE_SSH_PORT 无效")
    user = _setting("MABOBOT_WORKSPACE_SSH_USER")
    if not _USER.fullmatch(user):
        raise ExecutionError("workspace_exec_invalid", "MABOBOT_WORKSPACE_SSH_USER 无效")
    key = _setting("MABOBOT_WORKSPACE_SSH_KEY")
    if not Path(key).expanduser().is_file():
        raise ExecutionError("workspace_exec_unavailable", "workspace SSH 私钥不存在")
    identifier = project_id()
    if not _PROJECT_ID.fullmatch(identifier):
        raise ExecutionError("workspace_exec_invalid", "project id 无效")
    remote = f"python3 -u {REMOTE_WORKER} --project-id {identifier}"
    return ["ssh", "-T", "-o", "BatchMode=yes", "-o", "ConnectTimeout=5", "-o", "LogLevel=ERROR",
            "-o", "IdentitiesOnly=yes", "-o", "ServerAliveInterval=15", "-o", "ServerAliveCountMax=2",
            "-i", str(Path(key).expanduser()), "-p", port, f"{user}@{host}", remote]


def _local_bwrap() -> str:
    binary = shutil.which("bwrap")
    if not binary:
        return ""
    try:
        return subprocess.check_output([binary, "--version"], text=True, timeout=5).strip()
    except (OSError, subprocess.SubprocessError):
        return ""


def self_check(timeout: int = 12) -> dict:
    """Endpoint health for the console: ssh + bwrap + mount, never raises."""
    try:
        mode = exec_mode()
    except ExecutionError as exc:
        return {"status": "unavailable", "mode": "invalid", "code": exc.code, "detail": str(exc)}
    if mode == "none":
        return {"status": "disabled", "mode": mode}
    if mode == "local":
        version = _local_bwrap()
        if not version:
            return {"status": "unavailable", "mode": mode, "code": "sandbox_unavailable",
                    "detail": "bwrap 不可用"}
        return {"status": "ok", "mode": mode, "detail": version}
    try:
        from app.services.opencode_process_bridge import ProcessBridge
        bridge = ProcessBridge(worker_command())
        try:
            value = bridge.request("ping", {"mount": mount_point()}, timeout=timeout)
        finally:
            bridge.close()
    except ExecutionError as exc:
        return {"status": "unavailable", "mode": mode, "code": exc.code, "detail": str(exc)}
    if not value.get("bwrap"):
        return {"status": "unavailable", "mode": mode, "code": "sandbox_unavailable",
                "detail": "宿主机 bwrap 不可用"}
    if not value.get("mount"):
        return {"status": "unavailable", "mode": mode, "code": "workspace_mount_missing",
                "detail": f"宿主机挂载点 {mount_point()} 不存在"}
    return {"status": "ok", "mode": mode, "detail": value.get("bwrap", "")}
