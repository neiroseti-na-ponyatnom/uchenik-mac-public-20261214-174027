"""Шаги урока только из речи. Кадр сам по себе шаг не создаёт."""

from __future__ import annotations

import re

_NUMBERED = re.compile(r"^(?:\d+[\.\)]\s+|[-•]\s+)(.+)$")


def read_lesson(transcript: str, frames: list | None = None) -> dict:
    """Скрытое действие не выдумывается. Пропуск и неразобранный кадр остаются пометками."""
    text = transcript or ""
    steps: list[str] = []
    for line in text.splitlines():
        piece = line.strip()
        numbered = _NUMBERED.match(piece)
        if numbered:
            step = numbered.group(1).strip()
            if step and step not in steps:
                steps.append(step)
    visual: list[str] = []
    unreadable: list[str] = []
    gaps: list[str] = []
    for frame in frames or []:
        if not isinstance(frame, dict):
            continue
        if frame.get("gap"):
            label = str(frame.get("label") or "Пропуск записи").strip()
            gaps.append(label[:180])
            continue
        if frame.get("readable") is False:
            unreadable.append(str(frame.get("id") or "кадр")[:180])
            continue
        action = str(frame.get("action") or "").strip()
        if not action:
            continue
        if action.lower() in text.lower():
            if action not in steps:
                steps.append(action)
        else:
            visual.append(action[:180])
    return {
        "steps": steps,
        "visual_only": visual,
        "unreadable": unreadable,
        "gaps": gaps,
        "invented": False,
    }
