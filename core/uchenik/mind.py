"""Explicit student-provider route; installed CLIs are not financial authority.

Discovery is retained for compatibility, but never used to choose a hidden route.
OpenAI-compatible integration stays in dialogue.openai_complete. All starts first
pass the shared financial gate; this build has no approved reservation adapter.
"""
from __future__ import annotations

import shutil
from pathlib import Path

from uchenik.model_policy import require_model_start


def find_claude() -> str:
    return _find("claude", "anthropic.claude-code-*", ("**/claude.exe", "**/claude"))


def find_codex() -> str:
    return _find("codex", "openai.chatgpt-*", ("**/codex.exe", "**/codex"))


def route_label() -> str:
    from uchenik.model_policy import status
    return "выбранный поставщик, с разрешённым резервом" if status()["model_starts_allowed"] else "запуск модели заблокирован: проверь разрешение расходов"


def check_route() -> dict:
    from uchenik.model_policy import status
    current = status()
    return {"status": "configured" if current["model_starts_allowed"] else "blocked",
            "summary": route_label(), "label": route_label(), "provider_tested": False, **current}


def complete_user(prompt: str, *, purpose: str = "unscoped") -> str:
    text = " ".join((prompt or "").split())
    if not text:
        return ""
    require_model_start("mind.complete_user")
    # Kept as the explicit provider integration seam. No automatic CLI selection,
    # no fallback after a failed/unknown request. Gate currently always denies.
    from uchenik.dialogue import openai_complete
    from uchenik.settings import load_provider_route
    public = load_provider_route()
    base = str(public.get("base_url") or "").strip()
    model = str(public.get("model") or "").strip()
    if not (base and model):
        raise RuntimeError("no-key")
    return openai_complete(base, None, model, [{"role": "user", "content": text}], purpose=purpose)


def _find(name: str, extension_glob: str, patterns: tuple[str, ...]) -> str:
    found = shutil.which(name)
    if found:
        return found
    root = Path.home() / ".vscode" / "extensions"
    if not root.is_dir():
        return ""
    try:
        for folder in root.glob(extension_glob):
            for pattern in patterns:
                for path in folder.glob(pattern):
                    if path.is_file() and not path.is_symlink():
                        return str(path)
    except OSError:
        return ""
    return ""


def _run(exe: str, args: list[str], prompt: str, timeout: int = 45) -> str:
    # Compatibility entry must not retain an unguarded subprocess route.
    require_model_start("mind.cli")
    raise RuntimeError("CLI financial adapter not integrated")
