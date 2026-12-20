"""Hermes gateway Skill management (native, no subprocess / no WSL).

Hermes keeps skills at ``$HERMES_HOME/skills/<name>/SKILL.md`` (bundled skills
are seeded into the same tree and recorded in ``skills/.bundled_manifest``).
Enable/disable state lives in Hermes' own ``config.yaml`` under
``skills.disabled`` (and ``skills.platform_disabled.<platform>``).

This service implements the same contract the Codex Skill manager exposes to
the console (list / get / create / install-github / update / set-enabled /
archive / trash / restore) directly against a Hermes home directory.
"""

from __future__ import annotations

import hashlib
import io
import json
import os
import re
import shutil
import sys
import tarfile
import tempfile
import time
from datetime import datetime, timezone
from pathlib import Path, PurePosixPath
from typing import Any, Optional
from urllib.parse import urlsplit
from uuid import uuid4

import httpx
import yaml
from filelock import FileLock

SKILL_NAME_RE = re.compile(r"^(?=.{1,64}$)[a-z0-9]+(?:-[a-z0-9]+)*$")
GITHUB_OWNER_RE = re.compile(r"^(?=.{1,39}$)[A-Za-z0-9](?:[A-Za-z0-9-]*[A-Za-z0-9])?$")
GITHUB_REPOSITORY_RE = re.compile(r"^(?=.{1,100}$)[A-Za-z0-9_.-]+$")
GITHUB_REF_RE = re.compile(r"^(?=.{1,128}$)[A-Za-z0-9][A-Za-z0-9._/-]*$")
COMMIT_SHA_RE = re.compile(r"^[0-9a-f]{40}$")
TRASH_ID_RE = re.compile(r"^[0-9]{8}T[0-9]{6}Z-[a-z0-9]+(?:-[a-z0-9]+)*-[0-9a-f]{8}$")

MAX_SKILL_BYTES = 256 * 1024
MAX_GITHUB_PACKAGE_BYTES = 512 * 1024 * 1024
MAX_GITHUB_PACKAGE_FILES = 25_000
MAX_GITHUB_FILE_BYTES = 64 * 1024 * 1024
GITHUB_INSTALL_TIMEOUT_SECONDS = 300
GITHUB_HTTP_TIMEOUT_SECONDS = 60

ORIGIN_NAME = ".mabobot-origin.json"
TRASH_DIR_NAME = ".mabobot-skills-trash"
HISTORY_DIR_NAME = ".mabobot-skills-history"
STAGING_DIR_NAME = ".mabobot-skills-staging"
AUDIT_NAME = ".mabobot-skills-audit.jsonl"
LOCK_NAME = ".mabobot-skills.lock"
CONFIG_BACKUP_SUFFIX = ".bak-mabobot-skills"
API_SERVER_PLATFORM = "api_server"

# Mirrors Hermes' agent.skill_utils scanning rules.
EXCLUDED_SKILL_DIRS = frozenset(
    (
        ".git",
        ".github",
        ".hub",
        ".archive",
        ".venv",
        "venv",
        "node_modules",
        "__pycache__",
        ".mabobot-skills-trash",
        ".mabobot-skills-history",
        ".mabobot-skills-staging",
    )
)
SUPPORT_DIRS = frozenset(("references", "templates", "assets", "scripts"))
DEPENDENCY_FILE_NAMES = frozenset(("requirements.txt", "pyproject.toml", "package.json"))


class HermesSkillError(RuntimeError):
    def __init__(self, message: str, *, code: str = "invalid") -> None:
        super().__init__(message)
        self.code = code


def _utc_now() -> str:
    return datetime.now(timezone.utc).isoformat()


def _stamp() -> str:
    return datetime.now(timezone.utc).strftime("%Y%m%dT%H%M%SZ")


def default_hermes_home() -> Path:
    """Resolve the Hermes home the gateway runs with.

    ``HERMES_HOME`` wins (same variable Hermes itself honors).  On Windows the
    official installer uses ``%LOCALAPPDATA%\\hermes``; elsewhere ``~/.hermes``.
    """
    override = (os.getenv("HERMES_HOME") or "").strip()
    if override:
        return Path(override).expanduser()
    if sys.platform == "win32":
        local = (os.getenv("LOCALAPPDATA") or "").strip()
        if local:
            return Path(local) / "hermes"
    return Path.home() / ".hermes"


def _atomic_write(path: Path, content: str) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    descriptor, temporary_name = tempfile.mkstemp(prefix=f".{path.name}.", dir=path.parent)
    try:
        with os.fdopen(descriptor, "w", encoding="utf-8", newline="\n") as handle:
            handle.write(content)
            handle.flush()
            os.fsync(handle.fileno())
        os.replace(temporary_name, path)
    finally:
        try:
            os.unlink(temporary_name)
        except FileNotFoundError:
            pass


def _read_limited(path: Path, limit: int, *, label: str) -> str:
    try:
        info = path.lstat()
    except FileNotFoundError as exc:
        raise HermesSkillError(f"{label}不存在", code="not_found") from exc
    if path.is_symlink() or info.st_size > limit:
        raise HermesSkillError(f"{label}不安全或超过大小限制", code="unsafe")
    try:
        content = path.read_bytes()
    except OSError as exc:
        raise HermesSkillError(f"无法读取{label}：{exc}", code="io_error") from exc
    if len(content) > limit:
        raise HermesSkillError(f"{label}超过大小限制", code="unsafe")
    try:
        return content.decode("utf-8")
    except UnicodeDecodeError as exc:
        raise HermesSkillError(f"{label}必须使用 UTF-8 编码") from exc


def _normalize_newlines(content: str) -> str:
    return content.replace("\r\n", "\n").replace("\r", "\n")


def _parse_frontmatter(content: str) -> dict[str, Any]:
    """Return the YAML frontmatter mapping, or ``{}`` when absent/invalid."""
    normalized = _normalize_newlines(content)
    if not normalized.startswith("---\n"):
        return {}
    end = normalized.find("\n---\n", 4)
    if end < 0:
        return {}
    raw = normalized[4:end]
    try:
        parsed = yaml.safe_load(raw)
    except yaml.YAMLError:
        return {}
    if not isinstance(parsed, dict):
        return {}
    return parsed


def _require_frontmatter(content: str, *, expected_name: str) -> dict[str, Any]:
    values = _parse_frontmatter(content)
    if not values:
        raise HermesSkillError("SKILL.md 必须以有效的 YAML frontmatter（---）开头")
    name = str(values.get("name") or "").strip()
    description = str(values.get("description") or "").strip()
    if not SKILL_NAME_RE.fullmatch(name):
        raise HermesSkillError("SKILL.md frontmatter 中的 name 格式不正确")
    if name != expected_name:
        raise HermesSkillError("SKILL.md frontmatter 中的 name 必须与 Skill 目录名一致")
    if not description:
        raise HermesSkillError("SKILL.md frontmatter 缺少 description")
    if len(description) > 1024:
        raise HermesSkillError("Skill description 不能超过 1024 个字符")
    return values


def _validate_skill_name(value: Any) -> str:
    name = str(value or "").strip()
    if not SKILL_NAME_RE.fullmatch(name):
        raise HermesSkillError(
            "Skill 名称只能使用小写字母、数字和单个连字符，不能以连字符开头或结尾，且最长 64 位"
        )
    return name


def _render_skill(name: str, description: str, instructions: str) -> str:
    body = _normalize_newlines(str(instructions or "")).strip()
    if not body:
        raise HermesSkillError("Skill 指令不能为空")
    content = (
        "---\n"
        f"name: {json.dumps(name, ensure_ascii=False)}\n"
        f"description: {json.dumps(description, ensure_ascii=False)}\n"
        "---\n\n"
        f"{body}\n"
    )
    _require_frontmatter(content, expected_name=name)
    return content


def _validate_content(content: Any, *, expected_name: str) -> str:
    if not isinstance(content, str):
        raise HermesSkillError("SKILL.md 内容必须是字符串")
    if "\x00" in content:
        raise HermesSkillError("SKILL.md 不能包含空字符")
    normalized = _normalize_newlines(content)
    if len(normalized.encode("utf-8")) > MAX_SKILL_BYTES:
        raise HermesSkillError("SKILL.md 不能超过 256 KiB")
    _require_frontmatter(normalized, expected_name=expected_name)
    return normalized.rstrip() + "\n"


def _validate_github_source(
    repository_url: Any, skill_path: Any, ref: Any
) -> dict[str, str]:
    url = str(repository_url or "").strip()
    if not url:
        raise HermesSkillError("GitHub 仓库地址不能为空")
    if len(url) > 512:
        raise HermesSkillError("GitHub 仓库地址不能超过 512 个字符")
    try:
        parsed = urlsplit(url)
    except ValueError as exc:
        raise HermesSkillError("GitHub 仓库地址格式不正确") from exc
    if (
        parsed.scheme != "https"
        or parsed.netloc.lower() != "github.com"
        or parsed.username
        or parsed.password
        or parsed.query
        or parsed.fragment
    ):
        raise HermesSkillError("目前只支持不带参数的公开 GitHub HTTPS 仓库地址")
    components = [item for item in parsed.path.split("/") if item]
    if len(components) != 2:
        raise HermesSkillError("GitHub 仓库地址应为 https://github.com/<owner>/<repo>")
    owner, repository = components
    if repository.endswith(".git"):
        repository = repository[:-4]
    if not GITHUB_OWNER_RE.fullmatch(owner) or not GITHUB_REPOSITORY_RE.fullmatch(repository):
        raise HermesSkillError("GitHub owner 或仓库名称格式不正确")

    raw_path = str(skill_path or "").strip()
    if not raw_path or len(raw_path) > 512:
        raise HermesSkillError("仓库内 Skill 路径不能为空且不能超过 512 个字符")
    if (
        raw_path.startswith("/")
        or "\\" in raw_path
        or "\x00" in raw_path
        or any(ord(character) < 32 for character in raw_path)
    ):
        raise HermesSkillError("仓库内 Skill 路径必须是安全的相对 POSIX 路径")
    path = PurePosixPath(raw_path)
    if not path.parts or any(part in {"", ".", ".."} for part in path.parts):
        raise HermesSkillError("仓库内 Skill 路径不能包含空段、. 或 ..")
    name = _validate_skill_name(path.name)

    raw_ref = str(ref or "main").strip() or "main"
    if (
        len(raw_ref) > 128
        or not GITHUB_REF_RE.fullmatch(raw_ref)
        or ".." in raw_ref
        or "//" in raw_ref
        or "@{" in raw_ref
        or raw_ref.endswith(("/", ".", ".lock"))
    ):
        raise HermesSkillError("GitHub 分支、标签或提交格式不正确")
    return {
        "repository_url": f"https://github.com/{owner}/{repository}",
        "repository": f"{owner}/{repository}",
        "owner": owner,
        "repo": repository,
        "skill_path": path.as_posix(),
        "name": name,
        "ref": raw_ref,
    }


class HermesSkillService:
    """Manage ``$HERMES_HOME/skills`` for the Hermes gateway.

    A single Hermes gateway owns one skills directory; Mabobot Hermes Profiles
    share it (they only select the model).  ``profile_id`` is kept in the
    response so the console keeps its existing shape.
    """

    def __init__(self, *, home: Optional[Path] = None, client: Optional[httpx.Client] = None) -> None:
        self._home = Path(home).expanduser() if home is not None else None
        self._client = client

    # ── paths & context ────────────────────────────────────────────────────
    @property
    def home(self) -> Path:
        if self._home is None:
            self._home = default_hermes_home()
        return self._home

    @property
    def skills_dir(self) -> Path:
        return self.home / "skills"

    @property
    def config_path(self) -> Path:
        return self.home / "config.yaml"

    @property
    def manifest_path(self) -> Path:
        return self.skills_dir / ".bundled_manifest"

    @property
    def trash_dir(self) -> Path:
        return self.home / TRASH_DIR_NAME

    @property
    def history_dir(self) -> Path:
        return self.home / HISTORY_DIR_NAME

    @property
    def staging_dir(self) -> Path:
        return self.home / STAGING_DIR_NAME

    @property
    def audit_path(self) -> Path:
        return self.home / AUDIT_NAME

    @property
    def lock_path(self) -> Path:
        return self.home / LOCK_NAME

    def _lock(self) -> FileLock:
        self.home.mkdir(parents=True, exist_ok=True)
        return FileLock(str(self.lock_path), timeout=60)

    def _ensure_skills_root(self) -> Path:
        root = self.skills_dir
        if root.is_symlink():
            raise HermesSkillError("Hermes Skill 根目录不安全", code="unsafe")
        if not root.exists():
            root.mkdir(parents=True, exist_ok=True)
        if not root.is_dir():
            raise HermesSkillError("Hermes Skill 根目录不可用", code="unavailable")
        return root

    # ── state (Hermes config.yaml) ─────────────────────────────────────────
    def _read_config(self) -> tuple[dict[str, Any], bool]:
        path = self.config_path
        if not path.exists():
            return {}, False
        if path.is_symlink():
            raise HermesSkillError("Hermes config.yaml 路径不安全", code="unsafe")
        try:
            text = _read_limited(path, 4 * 1024 * 1024, label="Hermes config.yaml")
            data = yaml.safe_load(text) or {}
        except HermesSkillError:
            raise
        except yaml.YAMLError as exc:
            raise HermesSkillError(f"Hermes config.yaml 解析失败：{exc}", code="unavailable") from exc
        if not isinstance(data, dict):
            raise HermesSkillError("Hermes config.yaml 结构不正确", code="unavailable")
        return data, True

    def _disabled_names(self, config: dict[str, Any]) -> set[str]:
        raw_skills = config.get("skills")
        skills: dict[str, Any] = raw_skills if isinstance(raw_skills, dict) else {}
        disabled = set(str(item) for item in (skills.get("disabled") or []) if isinstance(item, str))
        platform = skills.get("platform_disabled")
        if isinstance(platform, dict):
            extra = platform.get(API_SERVER_PLATFORM) or []
            if isinstance(extra, list):
                disabled.update(str(item) for item in extra if isinstance(item, str))
        return disabled

    def _write_config(self, config: dict[str, Any]) -> None:
        path = self.config_path
        if path.exists() and not Path(str(path) + CONFIG_BACKUP_SUFFIX).exists():
            try:
                shutil.copy2(path, str(path) + CONFIG_BACKUP_SUFFIX)
            except OSError:
                pass
        dumped = yaml.safe_dump(
            config, allow_unicode=True, sort_keys=False, default_flow_style=False
        )
        _atomic_write(path, dumped)

    def _set_disabled(self, name: str, *, disabled: bool) -> set[str]:
        config, existed = self._read_config()
        skills = config.get("skills")
        if not isinstance(skills, dict):
            skills = {}
        current = set(str(item) for item in (skills.get("disabled") or []) if isinstance(item, str))
        platform = skills.get("platform_disabled")
        platform_names: list[str] = []
        if isinstance(platform, dict):
            raw = platform.get(API_SERVER_PLATFORM) or []
            if isinstance(raw, list):
                platform_names = [str(item) for item in raw if isinstance(item, str)]
        if disabled:
            current.add(name)
            platform_names = [item for item in platform_names if item != name]
        else:
            current.discard(name)
            platform_names = [item for item in platform_names if item != name]
        skills["disabled"] = sorted(current)
        if isinstance(platform, dict) and API_SERVER_PLATFORM in platform:
            platform[API_SERVER_PLATFORM] = sorted(platform_names)
        config["skills"] = skills
        if existed or current:
            self._write_config(config)
        return self._disabled_names(config)

    # ── scanning ──────────────────────────────────────────────────────────
    def _bundled_names(self) -> set[str]:
        path = self.manifest_path
        if not path.is_file() or path.is_symlink():
            return set()
        try:
            text = path.read_text(encoding="utf-8", errors="replace")
        except OSError:
            return set()
        names: set[str] = set()
        for line in text.splitlines():
            line = line.strip()
            if not line or line.startswith("#") or ":" not in line:
                continue
            names.add(line.split(":", 1)[0].strip())
        return names

    def _iter_skill_dirs(self) -> list[Path]:
        root = self.skills_dir
        if not root.is_dir() or root.is_symlink():
            return []
        found: list[Path] = []
        for dirpath, dirnames, filenames in os.walk(root, followlinks=False):
            current = Path(dirpath)
            has_skill_md = "SKILL.md" in filenames
            dirnames[:] = sorted(
                name
                for name in dirnames
                if name not in EXCLUDED_SKILL_DIRS
                and not (has_skill_md and name in SUPPORT_DIRS)
            )
            if has_skill_md:
                found.append(current)
        return found

    def _index(self) -> dict[str, dict[str, Any]]:
        """Map skill name -> {"dir": Path, "scope": str, "frontmatter": dict}."""
        bundled = self._bundled_names()
        index: dict[str, dict[str, Any]] = {}
        for directory in self._iter_skill_dirs():
            if directory.is_symlink():
                continue
            skill_md = directory / "SKILL.md"
            try:
                content = _read_limited(skill_md, MAX_SKILL_BYTES, label="SKILL.md")
            except HermesSkillError:
                continue
            frontmatter = _parse_frontmatter(content)
            name = str(frontmatter.get("name") or directory.name).strip()
            if not name or name in index:
                continue
            scope = "system" if name in bundled else "profile"
            index[name] = {"dir": directory, "scope": scope, "frontmatter": frontmatter}
        return index

    def _locate(self, name: str, *, scope: Optional[str] = None) -> dict[str, Any]:
        validated = _validate_skill_name(name)
        entry = self._index().get(validated)
        if entry is None:
            raise HermesSkillError("Skill 不存在", code="not_found")
        if scope is not None and entry["scope"] != scope:
            raise HermesSkillError("Skill scope 不匹配", code="not_found")
        return entry

    def _read_origin(self, directory: Path) -> Optional[dict[str, Any]]:
        path = directory / ORIGIN_NAME
        if not path.exists() and not path.is_symlink():
            return None
        try:
            data = json.loads(_read_limited(path, 16 * 1024, label="Skill 来源记录"))
        except (HermesSkillError, ValueError, TypeError):
            return {"provider": "invalid", "validation_error": "Skill 来源记录已损坏或不安全"}
        if not isinstance(data, dict) or data.get("provider") != "github":
            return {"provider": "invalid", "validation_error": "Skill 来源记录格式不正确"}
        allowed = {
            "provider",
            "repository_url",
            "repository",
            "skill_path",
            "ref",
            "commit",
            "installed_at",
            "content_sha256",
            "file_count",
            "total_size",
            "dependency_files",
            "dependencies_installed_by_manager",
        }
        return {key: data[key] for key in allowed if key in data}

    def _metadata(
        self,
        name: str,
        directory: Path,
        scope: str,
        disabled: set[str],
        *,
        manifest_name: Optional[str] = None,
    ) -> dict[str, Any]:
        path = directory / "SKILL.md"
        content = _read_limited(path, MAX_SKILL_BYTES, label="SKILL.md")
        validation_error = ""
        try:
            values = _require_frontmatter(content, expected_name=directory.name)
        except HermesSkillError as exc:
            values = _parse_frontmatter(content)
            validation_error = str(exc)
        try:
            supporting = any(item.name != "SKILL.md" for item in directory.iterdir())
        except OSError:
            supporting = False
        info = path.stat()
        return {
            "name": name,
            "manifest_name": manifest_name or str(values.get("name") or name),
            "description": str(values.get("description") or "未提供 description"),
            "scope": scope,
            "enabled": scope == "system" or name not in disabled,
            "editable": scope == "profile",
            "valid": not validation_error,
            "validation_error": validation_error,
            "has_supporting_files": supporting,
            "size": info.st_size,
            "modified_at": datetime.fromtimestamp(info.st_mtime, timezone.utc).isoformat(),
            "origin": self._read_origin(directory) if scope == "profile" else None,
        }

    def _audit(self, action: str, name: str, **details: Any) -> None:
        record = {"at": _utc_now(), "action": action, "skill": name, **details}
        line = (json.dumps(record, ensure_ascii=False, separators=(",", ":")) + "\n").encode("utf-8")
        try:
            with open(self.audit_path, "ab") as handle:
                handle.write(line)
        except OSError:
            # The mutation already succeeded; audit storage must not fail the call.
            pass

    def _list_trash_records(self) -> list[dict[str, Any]]:
        root = self.trash_dir
        if root.is_symlink() or not root.is_dir():
            return []
        records: list[dict[str, Any]] = []
        for container in sorted(root.iterdir(), key=lambda item: item.name, reverse=True):
            if not TRASH_ID_RE.fullmatch(container.name) or container.is_symlink() or not container.is_dir():
                continue
            try:
                data = json.loads(_read_limited(container / "metadata.json", 16 * 1024, label="回收站记录"))
            except (HermesSkillError, ValueError, TypeError):
                continue
            if not isinstance(data, dict) or data.get("trash_id") != container.name:
                continue
            name = str(data.get("name") or "")
            if not SKILL_NAME_RE.fullmatch(name):
                continue
            skill_directory = container / "skill"
            if skill_directory.is_symlink() or not skill_directory.is_dir():
                continue
            records.append(
                {
                    "trash_id": container.name,
                    "name": name,
                    "deleted_at": str(data.get("deleted_at") or ""),
                    "was_enabled": bool(data.get("was_enabled", True)),
                }
            )
        return records

    # ── operations ────────────────────────────────────────────────────────
    def list_skills(self, profile_id: str) -> dict[str, Any]:
        index = self._index()
        config, _ = self._read_config()
        disabled = self._disabled_names(config)
        profile: list[dict[str, Any]] = []
        system: list[dict[str, Any]] = []
        for name in sorted(index, key=str.lower):
            entry = index[name]
            try:
                metadata = self._metadata(name, entry["dir"], entry["scope"], disabled)
            except HermesSkillError:
                continue
            (system if entry["scope"] == "system" else profile).append(metadata)
        trash = self._list_trash_records()
        return {
            "profile_id": profile_id,
            "storage": "hermes_gateway",
            "skills": profile + system,
            "counts": {
                "profile": len(profile),
                "system": len(system),
                "disabled": sum(1 for item in profile if not item["enabled"]),
                "trash": len(trash),
            },
        }

    def get_skill(self, profile_id: str, scope: str, name: str) -> dict[str, Any]:
        if scope not in {"profile", "system"}:
            raise HermesSkillError("Skill scope 必须是 profile 或 system")
        entry = self._locate(name, scope=scope)
        config, _ = self._read_config()
        metadata = self._metadata(name, entry["dir"], scope, self._disabled_names(config))
        content = _read_limited(entry["dir"] / "SKILL.md", MAX_SKILL_BYTES, label="SKILL.md")
        return {**metadata, "content": content}

    def create_skill(self, profile_id: str, *, name: str, description: str, instructions: str) -> dict[str, Any]:
        validated = _validate_skill_name(name)
        desc = str(description or "").strip()
        if not desc:
            raise HermesSkillError("Skill description 不能为空")
        if len(desc) > 1024:
            raise HermesSkillError("Skill description 不能超过 1024 个字符")
        content = _render_skill(validated, desc, instructions)
        with self._lock():
            root = self._ensure_skills_root()
            if validated in self._index():
                raise HermesSkillError("同名 Skill 已存在", code="conflict")
            directory = root / validated
            if directory.exists() or directory.is_symlink():
                raise HermesSkillError("同名 Skill 目录已存在", code="conflict")
            directory.mkdir()
            try:
                _atomic_write(directory / "SKILL.md", content)
            except Exception:
                try:
                    directory.rmdir()
                except OSError:
                    pass
                raise
            config, _ = self._read_config()
            self._audit("create", validated)
            return self._metadata(validated, directory, "profile", self._disabled_names(config))

    def update_skill(self, profile_id: str, name: str, *, content: str) -> dict[str, Any]:
        validated = _validate_skill_name(name)
        cleaned = _validate_content(content, expected_name=validated)
        with self._lock():
            entry = self._locate(validated, scope="profile")
            path = entry["dir"] / "SKILL.md"
            previous = _read_limited(path, MAX_SKILL_BYTES, label="SKILL.md")
            config, _ = self._read_config()
            disabled = self._disabled_names(config)
            if previous == cleaned:
                return self._metadata(validated, entry["dir"], "profile", disabled)
            history = self.history_dir / validated
            if history.is_symlink():
                raise HermesSkillError("Skill 历史目录不安全", code="unsafe")
            history.mkdir(parents=True, exist_ok=True)
            backup = history / f"{_stamp()}-{uuid4().hex[:8]}.md"
            _atomic_write(backup, previous)
            _atomic_write(path, cleaned)
            self._audit("update", validated, backup=backup.name)
            return self._metadata(validated, entry["dir"], "profile", disabled)

    def set_enabled(self, profile_id: str, name: str, *, enabled: bool) -> dict[str, Any]:
        if not isinstance(enabled, bool):
            raise HermesSkillError("enabled 必须是布尔值")
        validated = _validate_skill_name(name)
        with self._lock():
            entry = self._locate(validated, scope="profile")
            config, _ = self._read_config()
            before = self._disabled_names(config)
            was_disabled = validated in before
            if enabled == (not was_disabled):
                return self._metadata(validated, entry["dir"], "profile", before)
            disabled = self._set_disabled(validated, disabled=not enabled)
            self._audit("enable" if enabled else "disable", validated)
            return self._metadata(validated, entry["dir"], "profile", disabled)

    def archive_skill(self, profile_id: str, name: str) -> dict[str, Any]:
        validated = _validate_skill_name(name)
        with self._lock():
            entry = self._locate(validated, scope="profile")
            source = entry["dir"]
            if source.parent != self.skills_dir:
                raise HermesSkillError("仅支持归档 Hermes Skill 根目录下的自定义 Skill", code="unsafe")
            root = self.trash_dir
            if root.is_symlink():
                raise HermesSkillError("Skill 回收站目录不安全", code="unsafe")
            root.mkdir(parents=True, exist_ok=True)
            trash_id = f"{_stamp()}-{validated}-{uuid4().hex[:8]}"
            container = root / trash_id
            container.mkdir()
            destination = container / "skill"
            config, _ = self._read_config()
            was_enabled = validated not in self._disabled_names(config)
            metadata = {
                "trash_id": trash_id,
                "name": validated,
                "deleted_at": _utc_now(),
                "was_enabled": was_enabled,
            }
            try:
                os.replace(source, destination)
                _atomic_write(
                    container / "metadata.json",
                    json.dumps(metadata, ensure_ascii=False, indent=2) + "\n",
                )
                if validated in self._disabled_names(config):
                    self._set_disabled(validated, disabled=False)
            except Exception:
                if destination.exists() and not source.exists():
                    os.replace(destination, source)
                try:
                    (container / "metadata.json").unlink()
                except OSError:
                    pass
                try:
                    container.rmdir()
                except OSError:
                    pass
                raise
            self._audit("archive", validated, trash_id=trash_id)
            return metadata

    def list_trash(self, profile_id: str) -> dict[str, Any]:
        records = self._list_trash_records()
        return {"profile_id": profile_id, "items": records, "count": len(records)}

    def restore_skill(self, profile_id: str, trash_id: str) -> dict[str, Any]:
        validated_id = str(trash_id or "").strip()
        if not TRASH_ID_RE.fullmatch(validated_id):
            raise HermesSkillError("回收站记录 ID 格式不正确")
        with self._lock():
            container = self.trash_dir / validated_id
            if container.is_symlink() or not container.is_dir():
                raise HermesSkillError("回收站记录不存在", code="not_found")
            try:
                data = json.loads(_read_limited(container / "metadata.json", 16 * 1024, label="回收站记录"))
            except (ValueError, TypeError) as exc:
                raise HermesSkillError("回收站记录已损坏") from exc
            name = _validate_skill_name(data.get("name"))
            source = container / "skill"
            if source.is_symlink() or not source.is_dir():
                raise HermesSkillError("回收站中的 Skill 目录不安全", code="unsafe")
            target = self._ensure_skills_root() / name
            if target.exists() or target.is_symlink() or name in self._index():
                raise HermesSkillError("同名 Skill 已存在，无法恢复", code="conflict")
            try:
                os.replace(source, target)
                if not bool(data.get("was_enabled", True)):
                    self._set_disabled(name, disabled=True)
            except Exception:
                if target.exists() and not source.exists():
                    os.replace(target, source)
                raise
            try:
                (container / "metadata.json").unlink()
                container.rmdir()
            except OSError:
                pass
            self._audit("restore", name, trash_id=validated_id)
            config, _ = self._read_config()
            return self._metadata(name, target, "profile", self._disabled_names(config))

    # ── GitHub install ────────────────────────────────────────────────────
    def _http(self) -> httpx.Client:
        if self._client is not None:
            return self._client
        return httpx.Client(
            timeout=httpx.Timeout(GITHUB_HTTP_TIMEOUT_SECONDS),
            follow_redirects=True,
            headers={"User-Agent": "mabobot-hermes-skill-manager"},
        )

    def _resolve_commit(self, client: httpx.Client, source: dict[str, str]) -> Optional[str]:
        if COMMIT_SHA_RE.fullmatch(source["ref"]):
            return source["ref"]
        url = (
            f"https://api.github.com/repos/{source['owner']}/{source['repo']}"
            f"/commits/{source['ref']}"
        )
        try:
            response = client.get(url, headers={"Accept": "application/vnd.github+json"})
            if response.status_code == 200:
                sha = str(response.json().get("sha") or "").strip().lower()
                if COMMIT_SHA_RE.fullmatch(sha):
                    return sha
        except (httpx.HTTPError, ValueError):
            return None
        return None

    def _download_tarball(
        self, client: httpx.Client, source: dict[str, str], commit: Optional[str], destination: Path
    ) -> None:
        ref = commit or source["ref"]
        url = f"https://codeload.github.com/{source['owner']}/{source['repo']}/tar.gz/{ref}"
        deadline = time.monotonic() + GITHUB_INSTALL_TIMEOUT_SECONDS
        total = 0
        try:
            with client.stream("GET", url) as response:
                if response.status_code >= 400:
                    raise HermesSkillError(
                        f"GitHub Skill 下载失败：HTTP {response.status_code}", code="download_failed"
                    )
                with open(destination, "wb") as handle:
                    for chunk in response.iter_bytes(1024 * 1024):
                        if not chunk:
                            continue
                        total += len(chunk)
                        if total > MAX_GITHUB_PACKAGE_BYTES:
                            raise HermesSkillError("GitHub Skill 压缩包超过 512 MiB", code="unsafe")
                        if time.monotonic() > deadline:
                            raise HermesSkillError("GitHub Skill 下载超过 5 分钟，已取消", code="timeout")
                        handle.write(chunk)
        except httpx.TimeoutException as exc:
            raise HermesSkillError("GitHub Skill 下载超时", code="timeout") from exc
        except httpx.HTTPError as exc:
            raise HermesSkillError(f"GitHub Skill 下载失败：{exc}", code="download_failed") from exc

    def _extract_subdir(self, archive: Path, skill_path: str, destination: Path) -> None:
        """Extract only ``<repo-root>/<skill_path>/`` from a GitHub tarball."""
        parts_expected = PurePosixPath(skill_path).parts
        extracted = 0
        total_size = 0
        try:
            with tarfile.open(archive, mode="r:gz") as tar:
                for member in tar:
                    name = member.name
                    if not name or name in {"pax_global_header"}:
                        continue
                    path = PurePosixPath(name)
                    parts = path.parts
                    if len(parts) < 1:
                        continue
                    if member.issym() or member.islnk():
                        raise HermesSkillError("GitHub Skill 不能包含符号链接", code="unsafe")
                    if not (member.isfile() or member.isdir()):
                        raise HermesSkillError("GitHub Skill 不能包含特殊文件", code="unsafe")
                    if ".." in parts or path.is_absolute():
                        raise HermesSkillError("GitHub Skill 包含不安全的路径", code="unsafe")
                    relative_parts = parts[1:]  # strip the "<repo>-<sha>/" prefix
                    if len(relative_parts) < len(parts_expected):
                        continue
                    if relative_parts[: len(parts_expected)] != parts_expected:
                        continue
                    remainder = relative_parts[len(parts_expected):]
                    if not remainder:
                        continue
                    for segment in remainder:
                        if segment in {"", ".", ".."} or any(ord(ch) < 32 for ch in segment):
                            raise HermesSkillError("GitHub Skill 包含不安全的文件名", code="unsafe")
                    target = destination.joinpath(*remainder)
                    if member.isdir():
                        target.mkdir(parents=True, exist_ok=True)
                        continue
                    if member.size > MAX_GITHUB_FILE_BYTES:
                        raise HermesSkillError("GitHub Skill 中存在超过 64 MiB 的单个文件", code="unsafe")
                    extracted += 1
                    if extracted > MAX_GITHUB_PACKAGE_FILES:
                        raise HermesSkillError("GitHub Skill 文件数量超过 25000 个", code="unsafe")
                    total_size += member.size
                    if total_size > MAX_GITHUB_PACKAGE_BYTES:
                        raise HermesSkillError("GitHub Skill 解压后总大小超过 512 MiB", code="unsafe")
                    source_stream = tar.extractfile(member)
                    if source_stream is None:
                        raise HermesSkillError("GitHub Skill 压缩包内容无效", code="download_failed")
                    target.parent.mkdir(parents=True, exist_ok=True)
                    with open(target, "wb") as handle:
                        shutil.copyfileobj(source_stream, handle, length=1024 * 1024)
        except tarfile.TarError as exc:
            raise HermesSkillError(f"GitHub Skill 压缩包无法解析：{exc}", code="download_failed") from exc
        if extracted == 0:
            raise HermesSkillError("在仓库指定路径下没有找到 SKILL.md", code="not_found")

    def _inspect_package(self, directory: Path, *, expected_name: str) -> dict[str, Any]:
        if directory.is_symlink() or not directory.is_dir():
            raise HermesSkillError("GitHub Skill 暂存目录不安全", code="unsafe")
        if (directory / ORIGIN_NAME).exists() or (directory / ORIGIN_NAME).is_symlink():
            raise HermesSkillError(f"GitHub Skill 不能包含保留文件 {ORIGIN_NAME}", code="unsafe")
        content = _read_limited(directory / "SKILL.md", MAX_SKILL_BYTES, label="SKILL.md")
        _require_frontmatter(content, expected_name=expected_name)

        digest = hashlib.sha256()
        file_count = 0
        total_size = 0
        executable_files = 0
        dependency_files: list[str] = []
        for root, directories, files in os.walk(directory, topdown=True, followlinks=False):
            directories.sort()
            files.sort()
            root_path = Path(root)
            for name in directories:
                child = root_path / name
                if child.is_symlink():
                    raise HermesSkillError("GitHub Skill 不能包含符号链接或特殊目录", code="unsafe")
            for name in files:
                child = root_path / name
                relative = child.relative_to(directory).as_posix()
                if len(relative) > 1024 or any(ord(character) < 32 for character in relative):
                    raise HermesSkillError("GitHub Skill 包含不安全或过长的文件名", code="unsafe")
                if child.is_symlink() or not child.is_file():
                    raise HermesSkillError("GitHub Skill 不能包含符号链接或特殊文件", code="unsafe")
                info = child.stat()
                if info.st_size > MAX_GITHUB_FILE_BYTES:
                    raise HermesSkillError("GitHub Skill 中存在超过 64 MiB 的单个文件", code="unsafe")
                file_count += 1
                total_size += info.st_size
                if file_count > MAX_GITHUB_PACKAGE_FILES:
                    raise HermesSkillError("GitHub Skill 文件数量超过 25000 个", code="unsafe")
                if total_size > MAX_GITHUB_PACKAGE_BYTES:
                    raise HermesSkillError("GitHub Skill 解压后总大小超过 512 MiB", code="unsafe")
                if os.name != "nt" and info.st_mode & 0o111:
                    executable_files += 1
                if name.lower() in DEPENDENCY_FILE_NAMES and len(dependency_files) < 50:
                    dependency_files.append(relative)
                digest.update(relative.encode("utf-8"))
                digest.update(b"\0")
                with open(child, "rb") as handle:
                    for chunk in iter(lambda: handle.read(1024 * 1024), b""):
                        digest.update(chunk)
                digest.update(b"\0")
        return {
            "content_sha256": digest.hexdigest(),
            "file_count": file_count,
            "total_size": total_size,
            "executable_files": executable_files,
            "dependency_files": dependency_files,
        }

    def install_github_skill(
        self, profile_id: str, *, repository_url: str, skill_path: str, ref: str
    ) -> dict[str, Any]:
        source = _validate_github_source(repository_url, skill_path, ref)
        name = source["name"]
        with self._lock():
            self._ensure_skills_root()
            if name in self._index():
                raise HermesSkillError("同名 Skill 已存在", code="conflict")
            target = self.skills_dir / name
            if target.exists() or target.is_symlink():
                raise HermesSkillError("同名 Skill 目录已存在", code="conflict")

            staging_root = self.staging_dir
            if staging_root.is_symlink():
                raise HermesSkillError("GitHub Skill 暂存根目录不安全", code="unsafe")
            staging_root.mkdir(parents=True, exist_ok=True)
            container = staging_root / f"{_stamp()}-{uuid4().hex}"
            container.mkdir()
            archive = container / "source.tar.gz"
            staged = container / name
            staged.mkdir()
            client = self._http()
            try:
                commit = self._resolve_commit(client, source)
                self._download_tarball(client, source, commit, archive)
                self._extract_subdir(archive, source["skill_path"], staged)
                inventory = self._inspect_package(staged, expected_name=name)
                origin = {
                    "version": 1,
                    "provider": "github",
                    "repository_url": source["repository_url"],
                    "repository": source["repository"],
                    "skill_path": source["skill_path"],
                    "ref": source["ref"],
                    "commit": commit or "",
                    "installed_at": _utc_now(),
                    "content_sha256": inventory["content_sha256"],
                    "file_count": inventory["file_count"],
                    "total_size": inventory["total_size"],
                    "dependency_files": inventory["dependency_files"],
                    "dependencies_installed_by_manager": False,
                }
                _atomic_write(staged / ORIGIN_NAME, json.dumps(origin, ensure_ascii=False, indent=2) + "\n")
                if target.exists() or target.is_symlink():
                    raise HermesSkillError("安装期间出现同名 Skill", code="conflict")
                os.replace(staged, target)
            finally:
                self._cleanup_container(container, staging_root)
            if name in self._disabled_names(self._read_config()[0]):
                self._set_disabled(name, disabled=False)
            config, _ = self._read_config()
            metadata = self._metadata(name, target, "profile", self._disabled_names(config))
            self._audit(
                "install-github",
                name,
                repository=source["repository"],
                skill_path=source["skill_path"],
                ref=source["ref"],
                commit=commit or "",
                content_sha256=inventory["content_sha256"],
                file_count=inventory["file_count"],
                total_size=inventory["total_size"],
                executable_files=inventory["executable_files"],
                dependency_files=inventory["dependency_files"],
            )
            return {
                **metadata,
                "install": {
                    "executed_third_party_code": False,
                    "installed_dependencies": False,
                    "executable_files": inventory["executable_files"],
                    "dependency_files": inventory["dependency_files"],
                },
            }

    @staticmethod
    def _cleanup_container(container: Path, staging_root: Path) -> None:
        try:
            if container.is_symlink():
                container.unlink()
            elif container.exists():
                shutil.rmtree(container, ignore_errors=True)
        finally:
            try:
                staging_root.rmdir()
            except OSError:
                pass


_service: Optional[HermesSkillService] = None


def get_hermes_skill_service() -> HermesSkillService:
    global _service
    if _service is None:
        _service = HermesSkillService()
    return _service
