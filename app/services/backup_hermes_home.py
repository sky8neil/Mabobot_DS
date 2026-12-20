"""Portable backup of the Hermes home: ``config.yaml`` and ``skills/``.

Hermes keeps its state outside the project tree (``$HERMES_HOME``, on Windows
``%LOCALAPPDATA%\\hermes``).  Two pieces travel with a migration archive:

* ``config.yaml`` — model routing, toolsets, ``skills.disabled``;
* ``skills/`` — the installed Hermes Skills (``<name>/SKILL.md`` + assets).

Everything else in the Hermes home is deliberately *not* archived: session
databases, logs, cron, caches and ``auth.json``/``.env`` are machine-bound or
credentials the destination re-creates.  Archived members live under the
``.hermes/`` prefix so manifest validation treats them like the managed Codex
profiles (outside the project tree, restored into the destination home).
"""
from __future__ import annotations

import re
from pathlib import Path, PurePosixPath

ARCHIVE_ROOT = PurePosixPath(".hermes")
SKILL_NAME = re.compile(r"^(?=.{1,64}$)[a-z0-9]+(?:-[a-z0-9]+)*$")
SKIP_PARTS = frozenset(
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
ROOT_SKIP_NAMES = frozenset((".mabobot-skills-audit.jsonl", ".mabobot-skills.lock"))
BUNDLED_MANIFEST = ".bundled_manifest"
SKILL_MARKER = "SKILL.md"
# Hermes ships grouped skills as ``skills/<category>/<skill>/SKILL.md``
# (e.g. ``skills/productivity/pdf/SKILL.md``); categories may also carry a
# ``DESCRIPTION.md``.  Flat ``skills/<name>/SKILL.md`` stays supported.
CATEGORY_DESCRIPTION = "DESCRIPTION.md"


def allowed(relative: str) -> bool:
    """Whether an archive member belongs to the Hermes home contract."""
    if not relative or "\\" in relative or "\x00" in relative:
        return False
    path = PurePosixPath(relative)
    if path.is_absolute() or ".." in path.parts:
        return False
    if path.parts[: len(ARCHIVE_ROOT.parts)] != ARCHIVE_ROOT.parts:
        return False
    rest = path.parts[len(ARCHIVE_ROOT.parts) :]
    if rest == ("config.yaml",):
        return True
    if not rest or rest[0] != "skills" or len(rest) < 2:
        return False
    if len(rest) == 2:
        return rest[1] == BUNDLED_MANIFEST
    if not SKILL_NAME.fullmatch(rest[1]):
        return False
    return not any(part in SKIP_PARTS for part in rest)


def sources(home: Path):
    """Yield the portable files of a Hermes home; symlinks are refused."""
    root = Path(home)
    if root.is_symlink():
        raise ValueError("Hermes home 不能是符号链接")
    config = root / "config.yaml"
    if config.is_symlink():
        raise ValueError("Hermes config.yaml 不能是符号链接")
    if config.is_file():
        yield config
    skills = root / "skills"
    if skills.is_symlink():
        raise ValueError("Hermes skills 目录不能是符号链接")
    if not skills.is_dir():
        return
    for item in sorted(skills.iterdir()):
        if item.name in ROOT_SKIP_NAMES or item.name in SKIP_PARTS:
            continue
        if item.is_symlink():
            raise ValueError(f"Hermes skills 包含符号链接: {item.name}")
        if item.is_file():
            if item.name == BUNDLED_MANIFEST:
                yield item
            continue
        if item.name.startswith(".") or not SKILL_NAME.fullmatch(item.name):
            continue
        for child in sorted(item.rglob("*")):
            relative = child.relative_to(root).as_posix()
            if not allowed((ARCHIVE_ROOT / relative).as_posix()):
                continue
            if child.is_symlink():
                raise ValueError(f"Hermes skills 包含符号链接: {relative}")
            if child.is_file():
                yield child


def _skill_dirs(archived: set[str]) -> set[str]:
    """Directories that hold a ``SKILL.md`` (flat or ``<category>/<name>``)."""
    dirs = set()
    for relative in archived:
        if not allowed(relative):
            continue
        parts = PurePosixPath(relative).parts
        if len(parts) >= 4 and parts[1] == "skills" and parts[-1] == SKILL_MARKER:
            dirs.add(PurePosixPath(*parts[:-1]).as_posix())
    return dirs


def validate_members(relatives) -> set[str]:
    """Every archived Hermes Skill must carry its ``SKILL.md``.

    A member belongs to a skill when an ancestor directory contains
    ``SKILL.md``.  Category ``DESCRIPTION.md`` files and ``.bundled_manifest``
    are allowed on their own.
    """
    archived = set(relatives)
    dirs = _skill_dirs(archived)
    for relative in archived:
        if not allowed(relative):
            continue
        parts = PurePosixPath(relative).parts
        if len(parts) < 3 or parts[1] != "skills":
            continue
        if parts[-1] in {BUNDLED_MANIFEST, CATEGORY_DESCRIPTION}:
            continue
        path = PurePosixPath(relative)
        if not any(PurePosixPath(directory) in (path.parent, *path.parents) for directory in dirs):
            raise ValueError(f"Hermes Skill {path.parent.as_posix()} 备份不完整")
    names = set()
    for directory in dirs:
        parts = PurePosixPath(directory).parts
        names.add(parts[-1] if len(parts) == 3 else f"{parts[2]}/{parts[3]}")
    return names
