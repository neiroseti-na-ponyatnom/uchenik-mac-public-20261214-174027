"""Только чтение реестра агентов и навыков ученика.

Глобальные инструкции (CLAUDE.md, AGENTS.md) видны в описи и никогда не пишутся.
Чужие папки не обходятся: только известные места Claude Code, Codex и Kimi.
"""

from __future__ import annotations

import hashlib
import os
from pathlib import Path

_PLACES = (
    (".claude/agents", "agent", "claude-code"),
    (".claude/skills", "skill", "claude-code"),
    (".codex/agents", "agent", "codex"),
    (".codex/skills", "skill", "codex"),
    (".kimi-code/agents", "agent", "kimi"),
    (".kimi-code/skills", "skill", "kimi"),
    (".kimi/agents", "agent", "kimi"),
)
_INSTRUCTIONS = (
    ".claude/CLAUDE.md",
    "AGENTS.md",
    ".codex/AGENTS.md",
    ".kimi-code/AGENTS.md",
)
_SKIP = ("secret", "cookie", "token", "credential", ".env")
_MAX_FILES = 200
_MAX_BYTES = 200_000


def agent_home() -> Path:
    override = os.environ.get("UCHENIK_AGENT_HOME")
    if override:
        return Path(override)
    return Path.home()


def scan() -> dict:
    root = agent_home()
    agents: list[dict] = []
    if root.is_dir():
        for rel, kind, client in _PLACES:
            folder = root / rel
            if not folder.is_dir() or folder.is_symlink():
                continue
            agents.extend(_folder(root, folder, kind, client))
            if len(agents) >= _MAX_FILES:
                break
    instructions = []
    for rel in _INSTRUCTIONS:
        path = root / rel
        item = {"rel": rel, "present": False, "sha256": hashlib.sha256(b"").hexdigest(), "writable": False}
        if path.is_file() and not path.is_symlink():
            data = _read(path)
            if data is not None:
                item["present"] = True
                item["sha256"] = hashlib.sha256(data).hexdigest()
        instructions.append(item)
    return {"agents": agents[:_MAX_FILES], "instructions": instructions, "count": len(agents)}


def file_sha(rel: str) -> str:
    path = _under_home(rel)
    if path is None or not path.is_file() or path.is_symlink():
        return hashlib.sha256(b"").hexdigest()
    data = _read(path)
    if data is None:
        return hashlib.sha256(b"").hexdigest()
    return hashlib.sha256(data).hexdigest()


def file_text(rel: str) -> str:
    path = _under_home(rel)
    if path is None or not path.is_file() or path.is_symlink():
        return ""
    data = _read(path)
    if data is None:
        return ""
    return data.decode("utf-8", "replace")


def _folder(root: Path, folder: Path, kind: str, client: str) -> list[dict]:
    found = []
    pattern = "*/SKILL.md" if kind == "skill" else "*.md"
    for path in sorted(folder.glob(pattern)):
        if len(found) >= _MAX_FILES:
            break
        if not path.is_file() or path.is_symlink():
            continue
        if any(word in path.name.lower() for word in _SKIP):
            continue
        try:
            rel = path.resolve().relative_to(root.resolve()).as_posix()
        except (OSError, ValueError):
            continue
        data = _read(path)
        if data is None:
            continue
        text = data.decode("utf-8", "replace")
        found.append(
            {
                "id": hashlib.sha256(rel.encode()).hexdigest()[:16],
                "client": client,
                "kind": kind,
                "rel": rel,
                "name": _name(text, path),
                "sha256": hashlib.sha256(data).hexdigest(),
                "excerpt": " ".join(text.split())[:240],
            }
        )
    return found


def _read(path: Path) -> bytes | None:
    try:
        if path.stat().st_size > _MAX_BYTES:
            return None
        return path.read_bytes()
    except OSError:
        return None


def _under_home(rel: str) -> Path | None:
    if not isinstance(rel, str) or rel.startswith(("/", "\\")) or ".." in rel.split("/"):
        return None
    root = agent_home().resolve()
    path = (root / rel).resolve()
    try:
        path.relative_to(root)
    except ValueError:
        return None
    return path


def _name(text: str, path: Path) -> str:
    for line in text.splitlines():
        stripped = line.strip()
        if stripped.startswith("name:"):
            return stripped.split(":", 1)[1].strip()[:80] or path.stem
        if stripped.startswith("#"):
            return stripped.lstrip("#").strip()[:80] or path.stem
    return path.stem[:80]
