import ast
from pathlib import Path
from unittest.mock import Mock

import pytest
from fastapi import HTTPException

import app.services.terminal_access as terminal_access
from app.api.endpoints import ai_profiles, engines


def test_no_endpoint_imports_retired_terminal_module():
    app_dir = Path(__file__).resolve().parents[1] / "app"
    offenders = []
    for path in sorted(app_dir.rglob("*.py")):
        tree = ast.parse(path.read_text(encoding="utf-8-sig"), filename=str(path))
        for node in ast.walk(tree):
            if isinstance(node, ast.ImportFrom) and node.module:
                if node.module == "app.api.endpoints.terminal" or "endpoints.terminal" in node.module:
                    offenders.append(f"{path.relative_to(app_dir)}:{node.lineno}: {node.module}")
    assert not offenders, "Found imports of retired terminal endpoint module:\n" + "\n".join(offenders)


def test_terminal_access_import_is_callable():
    from app.services.terminal_access import require_terminal_access

    assert callable(require_terminal_access)


def test_pending_interactions_uses_terminal_access(monkeypatch):
    def raiser(*args, **kwargs):
        raise HTTPException(403, "denied")

    monkeypatch.setattr(terminal_access, "require_terminal_access", raiser)
    with pytest.raises(HTTPException) as exc_info:
        engines.pending_interactions("run-1", Mock(), Mock())
    assert exc_info.value.status_code == 403


def test_install_antigravity_browser_uses_terminal_access(monkeypatch):
    def raiser(*args, **kwargs):
        raise HTTPException(403, "denied")

    monkeypatch.setattr(terminal_access, "require_terminal_access", raiser)
    with pytest.raises(HTTPException) as exc_info:
        ai_profiles.install_antigravity_browser(Mock())
    assert exc_info.value.status_code == 403
