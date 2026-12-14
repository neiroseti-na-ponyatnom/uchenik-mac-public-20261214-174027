"""Кого окно имеет право остановить.

Закрытие окна не останавливает никого. «Выход» и смена версии
останавливают только PID из замка ядра. Процесс с аргументом mcp — мост
клиента, его не трогаем даже если в имени есть uchenik-core.
"""

from __future__ import annotations


def is_mcp_bridge(command: str) -> bool:
    parts = command.replace("\x00", " ").split()
    return any(part.lower() == "mcp" for part in parts)


def pids_window_may_stop(
    reason: str,
    *,
    lock_pid: int | None,
    spawned_pid: int | None,
    commands: dict[int, str],
) -> list[int]:
    if reason == "close":
        return []
    if reason not in {"exit", "replace"}:
        return []
    chosen: list[int] = []
    for pid in (lock_pid, spawned_pid):
        if not pid or pid in chosen:
            continue
        if is_mcp_bridge(commands.get(pid, "")):
            continue
        chosen.append(pid)
    return chosen
