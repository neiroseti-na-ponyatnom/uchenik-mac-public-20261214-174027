"""Подключение одного ядра к программам с MCP.

Перед записью показываем точную правку. Пишем только после подтверждения.
Каждый затронутый файл копируем и умеем вернуть. Общие CLAUDE.md и AGENTS.md не трогаем.
~/.claude.json пишем целиком, не теряя повторяющиеся ключи вроде C:/ и c:/.
"""

from __future__ import annotations

import base64
import hashlib
import json
import os
import shutil
import subprocess
import sys
import time
import urllib.parse
from contextlib import contextmanager
from pathlib import Path

from uchenik.paths import data_dir

SNIPPET_NOTE = (
    "Это тот же Ученик и та же база на этом компьютере. "
    "Адрес только 127.0.0.1. Чужой сервер и 0.0.0.0 не используются."
)

_SKILL = """---
name: uchenik
description: Ученик на этом компьютере. Знания, курс, вебинар и проекты развития. Не для посторонних задач.
---

Вызывай инструменты Ученика, когда человек спрашивает изученное, просит пройти курс или вебинар, применить навык или подготовить проект развития.
Не вызывай их для задач, которые не про учёбу и не про знания Ученика.

- uchenik_search — найти изученное
- uchenik_read — открыть запись с источником
- uchenik_submit_task — поручить задачу. Это ещё не результат
- uchenik_task_status — статус задачи
- uchenik_get_result — результат, если он уже есть
- uchenik_dialog — сказать Ученику
- uchenik_cancel_task — отменить задачу
- uchenik_list_proposals и uchenik_get_proposal — проекты. Одобрить отсюда нельзя
- uchenik_status — жив ли Ученик
- uchenik_open_course — открыть кабинет курса. Пароль не просить
- uchenik_course_catalog — карточки уроков
- uchenik_course_inventory — опись
- uchenik_course_excerpts — выжимки
- uchenik_webinar_start и uchenik_webinar_stop — вебинар

Пароль не проси и не сохраняй. Не выдумывай уроки и цитаты.
"""

_AGENT = """---
name: uchenik
description: Ученик на этом компьютере. Знания, курс, вебинар и проекты развития. Не для посторонних задач.
tools: mcp__uchenik__uchenik_status, mcp__uchenik__uchenik_search, mcp__uchenik__uchenik_read, mcp__uchenik__uchenik_submit_task, mcp__uchenik__uchenik_task_status, mcp__uchenik__uchenik_get_result, mcp__uchenik__uchenik_dialog, mcp__uchenik__uchenik_cancel_task, mcp__uchenik__uchenik_list_proposals, mcp__uchenik__uchenik_get_proposal, mcp__uchenik__uchenik_open_course, mcp__uchenik__uchenik_course_catalog, mcp__uchenik__uchenik_course_inventory, mcp__uchenik__uchenik_course_excerpts, mcp__uchenik__uchenik_webinar_start, mcp__uchenik__uchenik_webinar_stop
---

Ты Ученик. Пароль не проси и не сохраняй.
Просят изученное — вызывай uchenik_search и uchenik_read.
Просят пройти курс — вызывай uchenik_open_course.
Просят задачу — вызывай uchenik_submit_task, потом uchenik_task_status. Готовым не называй, пока статус не завершён.
Одобрить проект отсюда нельзя.
Не вызывай инструменты для задач, которые не про учёбу и не про знания.
"""


class _Change:
    def __init__(self, app_id: str, path: Path, before: str, after: str, display: str):
        self.app_id = app_id
        self.path = path
        self.before = before
        self.after = after
        self.display = display


class _Refuse(Exception):
    def __init__(self, summary: str):
        super().__init__(summary)
        self.summary = summary


class _Pairs(list):
    """Пары ключ-значение. Одинаковые ключи не схлопываются."""


def installed_core() -> str:
    """Ядро из латинской папки установки, не из старой «Ученик»."""
    exe = Path(sys.executable)
    local = os.environ.get("LOCALAPPDATA")
    if local:
        folder = Path(local) / "Uchenik"
        for candidate in (folder / exe.name, folder / "uchenik-core.exe"):
            if candidate.is_file():
                return str(candidate)
        found = sorted(folder.glob("uchenik-core*.exe"))
        if found:
            return str(found[0])
    return str(exe)


def core_launch() -> dict:
    # Клиент следует тому же корню и его persisted active-instance после restart.
    # Не закреплять data_dir(): это превратило бы восстановленную копию в новый
    # корень и потеряло бы последующие переключения original/instance.
    from uchenik.paths import root_dir
    env = {"UCHENIK_HOME": str(root_dir()), "PYTHONUNBUFFERED": "1"}
    if getattr(sys, "frozen", False):
        # Уже запущенный standalone/frozen не подменять другой установленной версией.
        return {"command": sys.executable, "args": ["mcp"], "env": env}
    root = str(Path(__file__).resolve().parents[1])
    env["PYTHONPATH"] = root
    return {"command": sys.executable, "args": ["-m", "uchenik", "mcp"], "env": env}


def listening_port() -> int:
    from uchenik.lifecycle import read_instance

    port = read_instance().get("port")
    if isinstance(port, int) and 1 <= port <= 65535:
        return port
    raw = os.environ.get("UCHENIK_PORT", "").strip()
    if raw.isdigit() and 1 <= int(raw) <= 65535:
        return int(raw)
    return 8765


def snippet() -> dict:
    launch = core_launch()
    stdio = {"mcpServers": {"uchenik": {"command": launch["command"], "args": launch["args"]}}}
    if launch["env"]:
        stdio["mcpServers"]["uchenik"]["env"] = launch["env"]
    port = listening_port()
    http = {"mcpServers": {"uchenik": {"url": f"http://127.0.0.1:{port}/mcp"}}}
    return {
        "stdio": json.dumps(stdio, ensure_ascii=False, indent=2),
        "http": json.dumps(http, ensure_ascii=False, indent=2),
        "note": (
            SNIPPET_NOTE
            + f" Порт ядра сейчас {port}, он записан в instance.json. "
            + "Адрес HTTP без секрета получает отказ. Нужен заголовок Authorization: Bearer. "
            + "Сам секрет в этот текст не вставляется. Программам подходит запуск stdio."
        ),
    }


def list_apps(home: Path | None = None, system: str | None = None) -> list[dict]:
    home = home or Path.home()
    system = system or _system()
    found = []
    for spec in _specs(home, system):
        installed = _installed(spec, home)
        config = spec.get("config")
        connected = _connected(config, spec.get("marker")) if config else False
        found.append(
            {
                "id": spec["id"],
                "title": spec["title"],
                "installed": installed,
                "connected": connected,
                "can_write": bool(spec.get("planner")) and installed,
                "can_connect": bool(spec.get("planner") or spec.get("protocol")),
                "install": spec.get("install") or "",
                "note": spec["plain"],
                "plain": spec["plain"],
                "detail": "",
            }
        )
    return found


def handle_request(payload: dict, home: Path | None = None, system: str | None = None) -> dict:
    if payload.get("confirm_restart"):
        return restart_app(str(payload.get("id") or ""), home, system)
    if payload.get("install"):
        return open_install(str(payload.get("install") or ""), home, system)
    if payload.get("undo"):
        return undo_app(str(payload.get("id") or ""), home, system)
    if payload.get("vscode"):
        if payload.get("confirm"):
            return _apply_id("vscode-bundle", str(payload.get("confirm")), home, system)
        return prepare_vscode_bundle(home, system)
    app_id = str(payload.get("id") or "")
    if payload.get("confirm"):
        return _apply_id(app_id, str(payload.get("confirm")), home, system)
    return prepare_app(app_id, home, system)


def prepare_app(app_id: str, home: Path | None = None, system: str | None = None) -> dict:
    spec = _one(app_id, home, system)
    if spec is None:
        return {"status": "failed", "summary": "Такой программы в списке нет."}
    if spec.get("protocol") == "cherry":
        return _prepare_cherry(home or Path.home(), system or _system())
    if not spec.get("planner"):
        return {"status": "failed", "summary": spec["plain"]}
    home = home or Path.home()
    system = system or _system()
    if not _installed(spec, home):
        return {"status": "failed", "summary": f"{spec['title']} на этом компьютере не найден."}
    try:
        changes = _changes_for(app_id, home, system, core_launch())
    except _Refuse as exc:
        return {"status": "failed", "summary": exc.summary}
    return _store_preview(app_id, changes, home, system)


def prepare_vscode_bundle(home: Path | None = None, system: str | None = None) -> dict:
    home = home or Path.home()
    system = system or _system()
    try:
        changes = _bundle_changes(home, system, core_launch())
    except _Refuse as exc:
        return {"status": "failed", "summary": exc.summary}
    if not changes:
        return {"status": "failed", "summary": "Не нашёл VS Code, Claude Code, Codex или Kimi."}
    return _store_preview("vscode-bundle", changes, home, system)


def undo_app(app_id: str, home: Path | None = None, system: str | None = None) -> dict:
    spec = _one(app_id, home, system)
    if spec is None and app_id != "vscode-bundle":
        return {"status": "failed", "summary": "Такой программы в списке нет."}
    title = spec["title"] if spec else "VS Code"
    try:
        with _lock():
            state = _state()
            item = state.get(app_id)
            if not item:
                return {"status": "failed", "summary": "Возвращать нечего: Ученик ещё не менял эти файлы."}
            files = _state_files(item)
            _restore_files(files)
            state.pop(app_id, None)
            _write_state(state)
    except OSError:
        return {"status": "failed", "summary": "Не удалось вернуть файлы. Они остались как были, если копия не читается."}
    return _finish([app_id], home or Path.home(), system or _system(), f"Вернул настройки {title}.")


def open_install(app_id: str, home: Path | None = None, system: str | None = None) -> dict:
    spec = _one(app_id, home, system)
    if spec is None:
        return {"status": "failed", "summary": "Такой программы в списке нет."}
    url = str(spec.get("install") or "")
    if not url.startswith("https://"):
        return {"status": "failed", "summary": "Страницы установки нет."}
    try:
        _open_page(url)
    except OSError:
        return {"status": "failed", "summary": "Не удалось открыть страницу установки."}
    return {"status": "completed", "summary": "Открыл страницу, где её можно поставить."}


def _finish(app_ids: list[str], home: Path, system: str, lead: str) -> dict:
    running = _running_ids(app_ids)
    parts = [lead]
    restart = []
    for app_id in app_ids:
        spec = _one(app_id, home, system)
        title = spec["title"] if spec else app_id
        label = (spec.get("label") or title) if spec else title
        is_on = bool(running.get(app_id))
        restart.append({"id": app_id, "title": title, "running": is_on})
        if is_on:
            parts.append(f"{label} сейчас открыта. Перезапуск только по кнопке «Перезапустить {title}».")
        else:
            parts.append(f"Открой {label}.")
    return {"status": "completed", "summary": " ".join(parts), "restart": restart}


def _prepare_cherry(home: Path, system: str) -> dict:
    spec = _one("cherry", home, system)
    if spec is None or not _installed(spec, home):
        return {"status": "failed", "summary": "Cherry Studio на этом компьютере не найден."}
    url = _cherry_url(core_launch())
    preview_id = hashlib.sha256(url.encode("utf-8")).hexdigest()[:32]
    display = (
        "Файл Cherry не пишется. Откроется её собственная ссылка.\n"
        "Нажми «Установить», затем включи Ученика переключателем в списке MCP.\n"
        + _cherry_server_text(core_launch())
    )
    record = {"app_id": "cherry", "preview_id": preview_id, "at": time.time(), "changes": [], "open_url": url}
    with _lock():
        stored = _previews()
        now = time.time()
        stored = {key: value for key, value in stored.items() if now - float(value.get("at") or 0) < 3600}
        stored[preview_id] = record
        _write_previews(stored)
    return {
        "status": "needs_confirm",
        "summary": "Вот что откроется в Cherry Studio. Если так и нужно, нажми «Открыть Cherry».",
        "preview_id": preview_id,
        "preview": display,
        "confirm_label": "Открыть Cherry",
        "proposal": {"id": preview_id, "summary": "Ссылка Cherry Studio.", "files": [{"path": "cherrystudio://mcp/install", "display": display}]},
    }


def _cherry_server_text(launch: dict) -> str:
    return json.dumps({"mcpServers": {"uchenik": _cherry_server(launch)}}, ensure_ascii=False, indent=2)


def _cherry_server(launch: dict) -> dict:
    server = {"name": "uchenik", "type": "stdio", "command": launch["command"], "args": list(launch["args"])}
    if launch.get("env"):
        server["env"] = {str(key): str(value) for key, value in launch["env"].items()}
    return server


def _cherry_url(launch: dict) -> str:
    raw = json.dumps({"mcpServers": {"uchenik": _cherry_server(launch)}}, ensure_ascii=False, separators=(",", ":")).encode("utf-8")
    token = base64.b64encode(raw).decode("ascii")
    return "cherrystudio://mcp/install?servers=" + urllib.parse.quote(token, safe="")


def _open_recorded_link(record: dict, preview_id: str) -> dict:
    url = str(record.get("open_url") or "")
    if record.get("preview_id") != preview_id or not url.startswith("cherrystudio://mcp/install?servers="):
        return {"status": "failed", "summary": "Ссылка Cherry устарела. Открой её ещё раз."}
    _drop_preview(preview_id)
    try:
        _open_scheme(url)
    except OSError:
        return {"status": "failed", "summary": "Cherry Studio не открылась. Поставь её и нажми ещё раз.", "open_url": url}
    return {
        "status": "completed",
        "summary": "Открыл Cherry Studio. Нажми «Установить», затем включи Ученика переключателем в списке MCP.",
        "open_url": url,
        "restart": [],
    }


def _open_scheme(url: str) -> None:
    if not url.startswith("cherrystudio://mcp/install?servers="):
        raise OSError("scheme")
    if os.environ.get("UCHENIK_SKIP_OPEN") == "1":
        return
    if sys.platform == "win32":
        os.startfile(url)  # noqa: S606 — только собранная нами ссылка cherrystudio://
        return
    opener = "open" if sys.platform == "darwin" else "xdg-open"
    subprocess.Popen([opener, url], stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)


def restart_app(app_id: str, home: Path | None = None, system: str | None = None) -> dict:
    home = home or Path.home()
    system = system or _system()
    spec = _one(app_id, home, system)
    if spec is None:
        return {"status": "failed", "summary": "Такой программы в списке нет."}
    title = spec["title"]
    if not _running_ids([app_id]).get(app_id):
        return {"status": "failed", "summary": f"{title} сейчас не запущена. Открой {title}."}
    if os.environ.get("UCHENIK_RUNNING_FOR_TEST") is not None:
        return {"status": "completed", "summary": f"Перезапустил {title}."}
    ok, reason = _restart_process(app_id, spec, system)
    if not ok:
        return {"status": "failed", "summary": reason or f"Не смог закрыть {title} и открыть снова. Закрой её сам и открой."}
    if app_id in {"claude-code", "codex", "kimi"}:
        return {"status": "completed", "summary": f"Закрыл {title}. Открой его снова."}
    return {"status": "completed", "summary": f"Перезапустил {title}."}


def connect_app(app_id: str, home: Path | None = None, system: str | None = None) -> dict:
    """Без подтверждения ничего не пишет: только показывает правку."""
    return prepare_app(app_id, home, system)


_IMAGES = {
    "vscode": ("Code", "Code.exe"),
    "claude-code": ("claude", "claude.exe"),
    "codex": ("codex", "codex.exe"),
    "kimi": ("kimi", "kimi.exe"),
    "cursor": ("Cursor", "Cursor.exe"),
    "claude-desktop": ("Claude", "Claude.exe"),
    "chatgpt": ("ChatGPT", "ChatGPT.exe"),
    "windsurf": ("Windsurf", "Windsurf.exe"),
    "lmstudio": ("LM Studio", "LM Studio.exe"),
    "jan": ("Jan", "Jan.exe"),
    "zed": ("zed", "Zed", "zed.exe"),
}

# Имена, которые на Windows не пересекаются. claude.exe сюда не входит.
_UNIQUE_EXE = {
    "vscode": {"code.exe"},
    "codex": {"codex.exe"},
    "kimi": {"kimi.exe"},
    "cursor": {"cursor.exe"},
    "chatgpt": {"chatgpt.exe"},
    "windsurf": {"windsurf.exe"},
    "lmstudio": {"lm studio.exe"},
    "jan": {"jan.exe"},
    "zed": {"zed.exe"},
}

_MAC_APP = {
    "vscode": "Visual Studio Code",
    "cursor": "Cursor",
    "claude-desktop": "Claude",
    "chatgpt": "ChatGPT",
    "windsurf": "Windsurf",
    "lmstudio": "LM Studio",
    "jan": "Jan",
    "zed": "Zed",
}


def _running_ids(app_ids: list[str]) -> dict[str, bool]:
    override = os.environ.get("UCHENIK_RUNNING_FOR_TEST")
    if override is not None:
        allowed = {item for item in override.split(",") if item}
        return {app_id: app_id in allowed for app_id in app_ids}
    return {app_id: _process_running(app_id) for app_id in app_ids}


def _process_running(app_id: str) -> bool:
    for name in _IMAGES.get(app_id, ()):
        try:
            if sys.platform == "win32":
                if not name.lower().endswith(".exe"):
                    continue
                result = subprocess.run(
                    ["tasklist", "/FI", f"IMAGENAME eq {name}", "/NH"],
                    capture_output=True,
                    text=True,
                    check=False,
                )
                if name.lower() in (result.stdout or "").lower():
                    return True
            else:
                result = subprocess.run(
                    ["pgrep", "-x", name],
                    stdout=subprocess.DEVNULL,
                    stderr=subprocess.DEVNULL,
                    check=False,
                )
                if result.returncode == 0:
                    return True
        except OSError:
            continue
    return False


def windows_pids(app_id: str, processes: list[dict]) -> list[int]:
    """Какие PID закрывать. Claude Code и Claude Desktop различаются путём exe, не именем."""
    found = []
    unique = _UNIQUE_EXE.get(app_id)
    for proc in processes:
        try:
            pid = int(proc.get("pid") or 0)
        except (TypeError, ValueError):
            continue
        if pid <= 0:
            continue
        path = str(proc.get("path") or "")
        name = str(proc.get("name") or "")
        if app_id in {"claude-code", "claude-desktop"}:
            if _claude_role(path) == app_id:
                found.append(pid)
            continue
        if unique and name.lower() in unique:
            found.append(pid)
    return found


def _claude_role(path: str) -> str | None:
    folded = path.replace("/", "\\").lower()
    if not folded:
        return None
    if "claude-code" in folded or "anthropic.claude-code" in folded or "\\npm\\" in folded or "\\.local\\bin\\claude.exe" in folded:
        return "claude-code"
    if "\\programs\\claude\\" in folded or "\\anthropicclaude\\" in folded:
        return "claude-desktop"
    return None


def wait_until_gone(still, timeout: float = 15, now=None, sleep=None) -> bool:
    """Ждёт, пока старая копия выйдет. Новую до этого не запускаем."""
    clock = now or time.monotonic
    pause = sleep or time.sleep
    deadline = clock() + timeout
    while still():
        if clock() >= deadline:
            return False
        pause(0.2)
    return True


def _restart_process(app_id: str, spec: dict, system: str) -> tuple[bool, str]:
    title = spec.get("title") or app_id
    if system == "Darwin" and app_id in _MAC_APP:
        app = _MAC_APP[app_id]
        subprocess.run(
            ["osascript", "-e", f'tell application "{app}" to quit'],
            stdout=subprocess.DEVNULL,
            stderr=subprocess.DEVNULL,
            check=False,
        )
        subprocess.Popen(["open", "-a", app], stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
        return True, ""
    if system == "Darwin":
        for name in _IMAGES.get(app_id, ()):
            subprocess.run(["pkill", "-x", name], stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL, check=False)
        return True, ""
    if system != "Windows":
        return False, f"Отсюда {title} не перезапускается. Закрой её сам и открой."
    return _restart_windows(app_id, spec, title)


def _restart_windows(app_id: str, spec: dict, title: str) -> tuple[bool, str]:
    from uchenik.winquiet import run as quiet_run

    processes = _windows_processes(quiet_run)
    pids = windows_pids(app_id, processes)
    if not pids:
        return False, f"Не нашёл {title} по пути программы. По имени файл не закрываю."
    for pid in pids:
        quiet_run(["taskkill", "/PID", str(pid)], stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL, check=False)

    def still() -> bool:
        live = {int(item.get("pid") or 0) for item in _windows_processes(quiet_run)}
        return any(pid in live for pid in pids)

    if not wait_until_gone(still, timeout=15):
        return False, f"{title} ещё закрывается. Новую копию не открыл."
    exe = spec.get("app")
    if isinstance(exe, Path) and exe.is_file() and app_id not in {"claude-code", "codex", "kimi"}:
        flags = getattr(subprocess, "CREATE_NO_WINDOW", 0) | getattr(subprocess, "DETACHED_PROCESS", 0)
        subprocess.Popen([str(exe)], stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL, creationflags=flags)
    return True, ""


def _windows_processes(run) -> list[dict]:
    script = (
        "Get-CimInstance Win32_Process | "
        "Select-Object ProcessId, Name, ExecutablePath | "
        "ConvertTo-Json -Compress"
    )
    try:
        result = run(
            ["powershell", "-NoProfile", "-Command", script],
            capture_output=True,
            text=True,
            timeout=20,
            check=False,
        )
    except (OSError, subprocess.TimeoutExpired):
        return []
    raw = (result.stdout or "").strip()
    if not raw:
        return []
    try:
        found = json.loads(raw)
    except json.JSONDecodeError:
        return []
    rows = found if isinstance(found, list) else [found]
    processes = []
    for row in rows:
        if not isinstance(row, dict):
            continue
        processes.append(
            {
                "pid": row.get("ProcessId") or 0,
                "name": row.get("Name") or "",
                "path": row.get("ExecutablePath") or "",
            }
        )
    return processes


def connect_vscode_bundle(home: Path | None = None, system: str | None = None) -> dict:
    """Без подтверждения ничего не пишет: только показывает правку."""
    return prepare_vscode_bundle(home, system)


def _apply_id(app_id: str, preview_id: str, home: Path | None, system: str | None) -> dict:
    home = home or Path.home()
    try:
        with _lock():
            record = _previews().get(preview_id)
            if not record or record.get("app_id") != app_id:
                return {"status": "failed", "summary": "Правка устарела. Открой её ещё раз."}
            if record.get("open_url"):
                return _open_recorded_link(record, preview_id)
            changes = [_change_from(item) for item in record["changes"]]
            if _preview_id(app_id, changes) != preview_id:
                return {"status": "failed", "summary": "Правка устарела. Открой её ещё раз."}
            for change in changes:
                _ensure_allowed(change.path, home)
            written: list[dict] = []
            try:
                for index, change in enumerate(changes):
                    current = _read_text(change.path)
                    if current != change.before:
                        raise _Refuse("Файл изменился, пока ты смотрел правку. Открой правку ещё раз. Я ничего не записал.")
                    backup = _backup_file(change.app_id, change.path, index)
                    _atomic_write(change.path, change.after)
                    written.append(
                        {
                            "app_id": change.app_id,
                            "path": str(change.path),
                            "backup": str(backup) if backup else "",
                            "existed": backup is not None,
                        }
                    )
            except _Refuse:
                _restore_files(written)
                raise
            except OSError:
                _restore_files(written)
                raise _Refuse("Не записал настройку и вернул файлы, которые успел затронуть.") from None
            groups: dict[str, list[dict]] = {}
            for item in written:
                groups.setdefault(item["app_id"], []).append(item)
            state = _state()
            for key, files in groups.items():
                state[key] = {"files": files}
            _write_state(state)
            _drop_preview(preview_id)
    except _Refuse as exc:
        return {"status": "failed", "summary": exc.summary}
    except (OSError, ValueError, json.JSONDecodeError):
        return {"status": "failed", "summary": "Не записал настройку и вернул файлы, которые успел затронуть."}
    titles = _titles(changes, home, system or _system())
    names = ", ".join(titles)
    app_ids = []
    for change in changes:
        if change.app_id not in app_ids:
            app_ids.append(change.app_id)
    return _finish(app_ids, home, system or _system(), f"Подключено: {names}.")


def _store_preview(app_id: str, changes: list[_Change], home: Path, system: str) -> dict:
    for change in changes:
        _ensure_allowed(change.path, home)
    preview_id = _preview_id(app_id, changes)
    record = {
        "app_id": app_id,
        "preview_id": preview_id,
        "at": time.time(),
        "changes": [
            {
                "app_id": change.app_id,
                "path": str(change.path),
                "before": change.before,
                "after": change.after,
                "display": change.display,
            }
            for change in changes
        ],
    }
    with _lock():
        stored = _previews()
        now = time.time()
        stored = {key: value for key, value in stored.items() if now - float(value.get("at") or 0) < 3600}
        stored[preview_id] = record
        _write_previews(stored)
    titles = _titles(changes, home, system)
    return {
        "status": "needs_confirm",
        "summary": "Вот точная правка. Если так и нужно, нажми «Записать».",
        "preview_id": preview_id,
        "preview": "\n\n".join(change.display for change in changes),
        "proposal": {
            "id": preview_id,
            "summary": "Точная правка перед записью.",
            "files": [{"path": str(change.path), "display": change.display} for change in changes],
        },
        "restart": ", ".join(titles),
    }


def _titles(changes: list[_Change], home: Path, system: str) -> list[str]:
    order = []
    for change in changes:
        spec = _one(change.app_id, home, system)
        title = (spec.get("label") or spec["title"]) if spec else change.app_id
        if title not in order:
            order.append(title)
    return order


def _bundle_changes(home: Path, system: str, launch: dict) -> list[_Change]:
    changes = []
    if _installed(_one("vscode", home, system) or {}, home):
        changes.extend(_changes_for("vscode", home, system, launch))
    if _found(home, "anthropic.claude-code-*", home / ".claude.json", home / ".claude", "claude"):
        changes.extend(_changes_for("claude-code", home, system, launch))
    if _found(home, "openai.chatgpt-*", home / ".codex", None, "codex"):
        changes.extend(_changes_for("codex", home, system, launch))
    if _found(home, "moonshot-ai.kimi-code-*", home / ".kimi-code", home / ".kimi", "kimi"):
        changes.extend(_changes_for("kimi", home, system, launch))
    return changes


def _changes_for(app_id: str, home: Path, system: str, launch: dict) -> list[_Change]:
    if app_id == "vscode":
        return [_plan_section(_one(app_id, home, system)["config"], "servers", _entry(launch, typed=True), app_id)]
    if app_id == "claude-code":
        return [
            _plan_section(home / ".claude.json", "mcpServers", _entry(launch), app_id),
            _plan_text(home / ".claude" / "agents" / "uchenik.md", _AGENT, app_id),
            _plan_text(home / ".claude" / "skills" / "uchenik" / "SKILL.md", _SKILL, app_id),
        ]
    if app_id in {"codex", "chatgpt"}:
        return [_plan_codex(home / ".codex" / "config.toml", launch, app_id)]
    if app_id == "kimi":
        return [_plan_section(_kimi_config(home), "mcpServers", _entry(launch), app_id)]
    if app_id == "cursor":
        return [_plan_section(home / ".cursor" / "mcp.json", "mcpServers", _entry(launch), app_id)]
    if app_id == "claude-desktop":
        return [_plan_section(_support(home, system) / "Claude" / "claude_desktop_config.json", "mcpServers", _entry(launch), app_id)]
    if app_id == "windsurf":
        return [_plan_section(path, "mcpServers", _entry(launch), app_id) for path in _windsurf_configs(home, system)]
    if app_id == "lmstudio":
        return [_plan_section(home / ".lmstudio" / "mcp.json", "mcpServers", _entry(launch), app_id)]
    if app_id == "jan":
        return [_plan_section(_jan_config(home, system), "mcpServers", _entry(launch, active=True), app_id)]
    if app_id == "zed":
        changes = [_plan_section(_zed_settings(home, system), "context_servers", _entry(launch), app_id, zed=True)]
    else:
        raise _Refuse("Такой программы в списке нет.")
    for change in changes:
        _ensure_allowed(change.path, home)
    return changes


def _entry(launch: dict, *, typed: bool = False, active: bool = False) -> dict:
    entry: dict = {}
    if typed or active:
        entry["type"] = "stdio"
    entry["command"] = launch["command"]
    entry["args"] = list(launch["args"])
    if launch.get("env"):
        entry["env"] = dict(launch["env"])
    if active:
        entry["active"] = True
    return entry


def _plan_section(path: Path, section: str, entry: dict, app_id: str, *, zed: bool = False) -> _Change:
    before = _read_text(path)
    try:
        root = _load_pairs(before)
    except json.JSONDecodeError:
        if zed:
            raise _Refuse("В настройках Zed есть комментарии или нестандартный JSON. Переписать файл и не потерять их нельзя. Я его не менял.") from None
        raise _Refuse("Файл настроек повреждён. Я его не менял.") from None
    found = False
    for key, value in list(root):
        if key != section:
            continue
        if not isinstance(value, _Pairs):
            raise _Refuse("Файл настроек повреждён. Я его не менял.")
        _upsert(value, "uchenik", _as_pairs(entry))
        found = True
    if not found:
        root.append((section, _Pairs([("uchenik", _as_pairs(entry))])))
    after = _dump_pairs(root) + "\n"
    shared = ""
    if app_id == "chatgpt":
        shared = "Файл общий с Codex.\n"
    display = (
        f"{shared}Файл: {path}\n"
        f"Меняю только запись «uchenik» в «{section}». Остальные записи остаются.\n"
        + json.dumps({"uchenik": entry}, ensure_ascii=False, indent=2)
    )
    return _Change(app_id, path, before, after, display)


def _plan_text(path: Path, text: str, app_id: str) -> _Change:
    before = _read_text(path)
    after = text if text.endswith("\n") else text + "\n"
    display = f"Файл: {path}\nБудет записано целиком:\n{after}"
    return _Change(app_id, path, before, after, display)


def _plan_codex(path: Path, launch: dict, app_id: str) -> _Change:
    before = _read_text(path)
    text = _strip_table(before, "mcp_servers.uchenik")
    block = (
        "\n[mcp_servers.uchenik]\n"
        f"command = {json.dumps(launch['command'], ensure_ascii=False)}\n"
        f"args = {json.dumps(launch['args'], ensure_ascii=False)}\n"
    )
    if launch.get("env"):
        block += "\n[mcp_servers.uchenik.env]\n"
        for key, value in launch["env"].items():
            if not str(key).isidentifier():
                continue
            block += f"{key} = {json.dumps(value, ensure_ascii=False)}\n"
    after = (text + block).strip() + "\n"
    shared = (
        "Файл Codex. Его же читает Codex внутри программы ChatGPT. Обычный чат ChatGPT этот файл не читает.\n"
        if app_id == "codex"
        else "Это файл Codex, не обычного чата ChatGPT. Его читает Codex и Codex внутри программы ChatGPT.\n"
    )
    display = f"{shared}Файл: {path}\nМеняю только таблицу [mcp_servers.uchenik]. Остальное остаётся.\n{block.strip()}\n"
    return _Change(app_id, path, before, after, display)


def _read_text(path: Path) -> str:
    if path.is_symlink():
        raise _Refuse("Это ссылка, а не файл настроек. Я его не менял.")
    if not path.exists():
        return ""
    try:
        return path.read_text(encoding="utf-8")
    except UnicodeError:
        raise _Refuse("Файл настроек не в текстовой кодировке. Я его не менял.") from None


def _ensure_allowed(path: Path, home: Path) -> None:
    resolved = path.resolve()
    home_root = home.resolve()
    parents = {
        home_root,
        (home_root / ".claude"),
        (home_root / ".codex"),
        (home_root / ".kimi-code"),
        (home_root / ".kimi"),
    }
    if resolved in _forbidden(home) or (path.name in {"AGENTS.md", "CLAUDE.md"} and path.parent.resolve() in parents):
        raise _Refuse("Это общие инструкции. Ученик их не меняет.")


def _forbidden(home: Path) -> set[Path]:
    home = home.resolve()
    names = [
        home / "AGENTS.md",
        home / ".claude" / "CLAUDE.md",
        home / ".codex" / "AGENTS.md",
        home / ".kimi-code" / "AGENTS.md",
        home / ".kimi" / "AGENTS.md",
    ]
    return {path.resolve() for path in names}


def _kimi_config(home: Path) -> Path:
    raw = os.environ.get("KIMI_CODE_HOME", "").strip()
    if raw:
        candidate = Path(raw)
        if _inside(candidate, home) or _real_home(home):
            return candidate / "mcp.json"
    return home / ".kimi-code" / "mcp.json"


def _jan_config(home: Path, system: str) -> Path:
    if system == "Windows":
        return _support(home, system) / "Jan" / "data" / "mcp_config.json"
    if system == "Darwin":
        return home / "Library" / "Application Support" / "Jan" / "data" / "mcp_config.json"
    root = home / ".local" / "share"
    raw = os.environ.get("XDG_DATA_HOME", "").strip()
    if raw:
        candidate = Path(raw)
        if _inside(candidate, home) or _real_home(home):
            root = candidate
    return root / "Jan" / "data" / "mcp_config.json"


def _zed_settings(home: Path, system: str) -> Path:
    if system == "Windows":
        return _support(home, system) / "Zed" / "settings.json"
    return _config(home, system) / "zed" / "settings.json"


def _windsurf_configs(home: Path, system: str) -> list[Path]:
    editor = home / ".codeium" / "windsurf" / "mcp_config.json"
    if system == "Windows":
        cascade = _support(home, system) / "devin" / "mcp_config.json"
    else:
        root = home / ".config"
        raw = os.environ.get("XDG_CONFIG_HOME", "").strip()
        if raw:
            candidate = Path(raw)
            if _inside(candidate, home) or _real_home(home):
                root = candidate
        cascade = root / "devin" / "mcp_config.json"
    return [editor, cascade]


def _inside(path: Path, home: Path) -> bool:
    try:
        path.resolve().relative_to(home.resolve())
    except ValueError:
        return False
    return True


def _real_home(home: Path) -> bool:
    try:
        return home.resolve() == Path.home().resolve()
    except OSError:
        return False


def _system() -> str:
    if sys.platform == "win32":
        return "Windows"
    if sys.platform == "darwin":
        return "Darwin"
    return "Linux"


def _open_page(url: str) -> None:
    if sys.platform == "win32":
        os.startfile(url)  # noqa: S606 — только заранее известный https-адрес
        return
    opener = "open" if sys.platform == "darwin" else "xdg-open"
    subprocess.Popen([opener, url], stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)


def _one(app_id: str, home: Path | None, system: str | None) -> dict | None:
    home = home or Path.home()
    system = system or _system()
    for spec in _specs(home, system):
        if spec["id"] == app_id:
            return spec
    return None


def _specs(home: Path, system: str) -> list[dict]:
    support = _support(home, system)
    local = _local(home, system)
    config = _config(home, system)
    zed_dir = _zed_settings(home, system).parent
    return [
        {
            "id": "vscode",
            "title": "VS Code",
            "app": _first(
                support / "Code",
                *_install_dirs("Microsoft VS Code"),
                local / "Programs" / "Microsoft VS Code",
                Path("/Applications/Visual Studio Code.app"),
                *_bins("code"),
            ),
            "config": support / "Code" / "User" / "mcp.json",
            "marker": ("servers", "uchenik"),
            "planner": "vscode",
            "install": "https://code.visualstudio.com/Download",
            "plain": "Ученик появится в чате VS Code и будет помнить те же занятия.",
        },
        {
            "id": "claude-code",
            "title": "Claude Code",
            "app": _first(home / ".claude", home / ".claude.json", *_bins("claude")),
            "config": home / ".claude.json",
            "marker": ("mcpServers", "uchenik"),
            "planner": "claude",
            "extension": "anthropic.claude-code-*",
            "install": "https://marketplace.visualstudio.com/items?itemName=anthropic.claude-code",
            "plain": "Ученик появится в Claude Code и в VS Code, и в командной строке, и будет помнить те же занятия.",
        },
        {
            "id": "codex",
            "title": "Codex",
            "app": _first(home / ".codex", *_bins("codex")),
            "config": home / ".codex" / "config.toml",
            "marker": ("toml", "uchenik"),
            "planner": "codex",
            "extension": "openai.chatgpt-*",
            "install": "https://marketplace.visualstudio.com/items?itemName=openai.chatgpt",
            "plain": "Ученик появится в Codex и будет помнить те же занятия.",
        },
        {
            "id": "kimi",
            "title": "Kimi Code",
            "app": _first(home / ".kimi-code", home / ".kimi", *_bins("kimi")),
            "config": _kimi_config(home),
            "marker": ("mcpServers", "uchenik"),
            "planner": "kimi",
            "extension": "moonshot-ai.kimi-code-*",
            "install": "https://marketplace.visualstudio.com/items?itemName=moonshot-ai.kimi-code",
            "plain": "Ученик появится в Kimi Code и будет помнить те же занятия.",
        },
        {
            "id": "cursor",
            "title": "Cursor",
            "app": _first(home / ".cursor", *_install_dirs("Cursor", "cursor"), Path("/Applications/Cursor.app"), local / "Programs" / "cursor"),
            "config": home / ".cursor" / "mcp.json",
            "marker": ("mcpServers", "uchenik"),
            "planner": "cursor",
            "install": "https://cursor.com/download",
            "plain": "Ученик появится в Cursor и будет помнить те же занятия.",
        },
        {
            "id": "claude-desktop",
            "title": "Claude Desktop",
            "app": _first(
                support / "Claude",
                *_install_dirs("Claude"),
                local / "AnthropicClaude",
                Path("/Applications/Claude.app"),
            ),
            "config": support / "Claude" / "claude_desktop_config.json",
            "marker": ("mcpServers", "uchenik"),
            "planner": "claude-desktop",
            "install": "https://claude.com/download",
            "plain": "Ученик появится в Claude и будет помнить те же занятия.",
        },
        {
            "id": "chatgpt",
            "title": "ChatGPT",
            "label": "Codex в ChatGPT",
            "app": _first(Path("/Applications/ChatGPT.app"), *_install_dirs("ChatGPT"), local / "Programs" / "ChatGPT"),
            "config": home / ".codex" / "config.toml",
            "marker": ("toml", "uchenik"),
            "planner": "chatgpt",
            "install": "https://chatgpt.com/download",
            "plain": "Кнопка подключает Codex, в том числе Codex внутри программы ChatGPT. Обычный чат ChatGPT так не подключается.",
        },
        {
            "id": "windsurf",
            "title": "Windsurf",
            "app": _first(home / ".codeium" / "windsurf", *_install_dirs("Windsurf"), Path("/Applications/Windsurf.app")),
            "config": home / ".codeium" / "windsurf" / "mcp_config.json",
            "marker": ("mcpServers", "uchenik"),
            "planner": "windsurf",
            "install": "https://windsurf.com/download",
            "plain": "Ученик появится в Windsurf и будет помнить те же занятия.",
        },
        {
            "id": "lmstudio",
            "title": "LM Studio",
            "app": _first(home / ".lmstudio", *_install_dirs("LM Studio"), support / "LM Studio", Path("/Applications/LM Studio.app")),
            "config": home / ".lmstudio" / "mcp.json",
            "marker": ("mcpServers", "uchenik"),
            "planner": "lmstudio",
            "install": "https://lmstudio.ai/",
            "plain": "Ученик появится в LM Studio и будет помнить те же занятия.",
        },
        {
            "id": "cherry",
            "title": "Cherry Studio",
            "app": _first(
                support / "cherry-studio",
                support / "Cherry Studio",
                *_install_dirs("Cherry Studio", "cherry-studio"),
                Path("/Applications/Cherry Studio.app"),
            ),
            "config": None,
            "marker": None,
            "planner": None,
            "protocol": "cherry",
            "install": "https://www.cherry-ai.com/",
            "plain": "Кнопка откроет Cherry Studio. Нажми «Установить», затем включи Ученика переключателем в списке MCP.",
        },
        {
            "id": "jan",
            "title": "Jan",
            "app": _first(_jan_config(home, system).parents[1], *_install_dirs("Jan"), home / ".jan", Path("/Applications/Jan.app")),
            "config": _jan_config(home, system),
            "marker": ("mcpServers", "uchenik"),
            "planner": "jan",
            "install": "https://jan.ai/",
            "plain": "Ученик появится в Jan и будет помнить те же занятия.",
        },
        {
            "id": "zed",
            "title": "Zed",
            "app": _first(zed_dir, *_install_dirs("Zed"), Path("/Applications/Zed.app"), *_bins("zed")),
            "config": _zed_settings(home, system),
            "marker": ("context_servers", "uchenik"),
            "planner": "zed",
            "install": "https://zed.dev/download",
            "plain": "Ученик появится в Zed и будет помнить те же занятия.",
        },
    ]


def _support(home: Path, system: str) -> Path:
    if system == "Windows":
        return Path(os.environ.get("APPDATA") or home / "AppData" / "Roaming")
    if system == "Darwin":
        return home / "Library" / "Application Support"
    return home / ".config"


def _local(home: Path, system: str) -> Path:
    if system == "Windows":
        return Path(os.environ.get("LOCALAPPDATA") or home / "AppData" / "Local")
    if system == "Darwin":
        return home / "Library" / "Application Support"
    return home / ".local" / "share"


def _config(home: Path, system: str) -> Path:
    if system == "Windows":
        return Path(os.environ.get("APPDATA") or home / "AppData" / "Roaming")
    return home / ".config"


def _install_dirs(*names: str) -> list[Path]:
    """Каталоги установки Windows: Local\\Programs и Program Files. На Mac список пуст."""
    roots: list[Path] = []
    local = os.environ.get("LOCALAPPDATA", "").strip()
    if local:
        roots.append(Path(local) / "Programs")
    for key in ("PROGRAMFILES", "PROGRAMFILES(X86)"):
        raw = os.environ.get(key, "").strip()
        if raw:
            roots.append(Path(raw))
    return [root / name for root in roots for name in names]


def _bins(*names: str) -> list[Path]:
    found = []
    for name in names:
        path = shutil.which(name)
        if path:
            found.append(Path(path))
    return found


def _extension_binary(home: Path, folder_glob: str, names: tuple[str, ...]) -> str:
    root = home / ".vscode" / "extensions"
    if not root.is_dir():
        return ""
    try:
        folders = list(root.glob(folder_glob))
    except OSError:
        return ""
    for folder in folders:
        for pattern in names:
            try:
                matches = [item for item in folder.glob(pattern) if item.is_file() and not item.is_symlink()]
            except OSError:
                continue
            if matches:
                return str(matches[0])
    return ""


def _claude_binary(home: Path) -> str:
    found = shutil.which("claude")
    if found:
        return found
    return _extension_binary(home, "anthropic.claude-code-*", ("**/claude.exe", "**/claude"))


def _cli_env(home: Path) -> dict:
    env = os.environ.copy()
    env["HOME"] = str(home)
    env["USERPROFILE"] = str(home)
    env["NO_PROXY"] = "*"
    return env


def cli_sees(home: Path, program: str) -> bool | None:
    if program == "claude":
        exe = _claude_binary(home)
        args = ["mcp", "list"]
    elif program == "codex":
        exe = shutil.which("codex") or _extension_binary(home, "openai.chatgpt-*", ("**/codex.exe", "**/codex"))
        args = ["mcp", "list"]
    else:
        return None
    if not exe:
        return None
    from uchenik.winquiet import run as quiet_run

    try:
        result = quiet_run(
            [exe, *args],
            timeout=20,
            cwd=str(home),
            env=_cli_env(home),
            stdin=subprocess.DEVNULL,
            capture_output=True,
            text=True,
            check=False,
        )
    except (OSError, subprocess.TimeoutExpired):
        return False
    return "uchenik" in ((result.stdout or "") + (result.stderr or "")).lower()


def _found(home: Path, extension: str, marker: Path | None, extra: Path | None, binary: str) -> bool:
    if _extension_ready(home, extension):
        return True
    if marker is not None and marker.exists():
        return True
    if extra is not None and extra.exists():
        return True
    return bool(shutil.which(binary))


def _first(*paths: Path) -> Path | None:
    for path in paths:
        if path.exists():
            return path
    return paths[0] if paths else None


def _installed(spec: dict, home: Path) -> bool:
    if not spec:
        return False
    if _exists(spec.get("app")):
        return True
    pattern = str(spec.get("extension") or "")
    return _extension_ready(home, pattern)


def _extension_ready(home: Path, pattern: str) -> bool:
    root = home / ".vscode" / "extensions"
    try:
        return bool(pattern) and root.is_dir() and any(root.glob(pattern))
    except OSError:
        return False


def _exists(path: Path | None) -> bool:
    return bool(path and path.exists())


def _as_pairs(value):
    if isinstance(value, _Pairs):
        return value
    if isinstance(value, dict):
        return _Pairs((key, _as_pairs(item) if isinstance(item, dict) else item) for key, item in value.items())
    return value


def _load_pairs(text: str) -> _Pairs:
    if not text.strip():
        return _Pairs()
    loaded = json.loads(text, object_pairs_hook=lambda pairs: _Pairs(pairs))
    if not isinstance(loaded, _Pairs):
        raise json.JSONDecodeError("object", text, 0)
    return loaded


def _dump_pairs(value, level: int = 0) -> str:
    if isinstance(value, _Pairs):
        pad = "  " * level
        lines = ["{"]
        last = len(value) - 1
        for index, (key, item) in enumerate(value):
            comma = "," if index < last else ""
            lines.append(f"{pad}  {json.dumps(key, ensure_ascii=False)}: {_dump_pairs(item, level + 1)}{comma}")
        lines.append(pad + "}")
        return "\n".join(lines)
    if isinstance(value, list):
        if not value:
            return "[]"
        pad = "  " * level
        lines = ["["]
        last = len(value) - 1
        for index, item in enumerate(value):
            comma = "," if index < last else ""
            lines.append(f"{pad}  {_dump_pairs(item, level + 1)}{comma}")
        lines.append(pad + "]")
        return "\n".join(lines)
    if isinstance(value, dict):
        return _dump_pairs(_as_pairs(value), level)
    return json.dumps(value, ensure_ascii=False)


def _upsert(pairs: _Pairs, key: str, value) -> None:
    for index, (found, _) in enumerate(pairs):
        if found == key:
            pairs[index] = (key, value)
            return
    pairs.append((key, value))


def _strip_table(text: str, table: str) -> str:
    lines = text.splitlines()
    kept = []
    skip = False
    for line in lines:
        stripped = line.strip()
        if stripped.startswith("[") and stripped.endswith("]"):
            name = stripped[1:-1].strip()
            skip = name == table or name.startswith(table + ".")
            if skip:
                continue
        if not skip:
            kept.append(line)
    return "\n".join(kept).strip()


def _connected(path: Path | None, marker) -> bool:
    if path is None or marker is None or not path.exists() or path.is_symlink():
        return False
    kind, name = marker
    try:
        text = path.read_text(encoding="utf-8")
    except (OSError, UnicodeError):
        return False
    if kind == "toml":
        return f"[mcp_servers.{name}]" in text
    try:
        payload = json.loads(text)
    except json.JSONDecodeError:
        return False
    section = payload.get(kind)
    return isinstance(section, dict) and name in section


def _atomic_write(path: Path, text: str) -> None:
    if path.is_symlink():
        raise _Refuse("Это ссылка, а не файл настроек. Я его не менял.")
    path.parent.mkdir(parents=True, exist_ok=True)
    temporary = path.with_name(f".{path.name}.uchenik-tmp")
    with temporary.open("w", encoding="utf-8", newline="\n") as handle:
        handle.write(text)
        handle.flush()
        os.fsync(handle.fileno())
    os.replace(temporary, path)


def _backup_file(app_id: str, path: Path, index: int) -> Path | None:
    if not path.exists():
        return None
    folder = data_dir() / "connect-backups" / app_id
    folder.mkdir(parents=True, exist_ok=True)
    target = folder / f"{index}-{path.name}.bak"
    shutil.copy2(path, target)
    return target


def _restore_files(files: list[dict]) -> None:
    for item in reversed(files):
        path = Path(item["path"])
        if path.is_symlink():
            continue
        backup = Path(item["backup"]) if item.get("backup") else None
        if item.get("existed") and backup and backup.is_file():
            path.parent.mkdir(parents=True, exist_ok=True)
            shutil.copy2(backup, path)
            continue
        if not item.get("existed") and path.is_file():
            path.unlink()


def _state_files(item: dict) -> list[dict]:
    if isinstance(item.get("files"), list):
        return [dict(row) for row in item["files"] if isinstance(row, dict)]
    return [{"path": item.get("path") or "", "backup": item.get("backup") or "", "existed": bool(item.get("backup"))}]


def _state_path() -> Path:
    return data_dir() / "connect-state.json"


def _state() -> dict:
    path = _state_path()
    if not path.exists():
        return {}
    try:
        found = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError):
        return {}
    return found if isinstance(found, dict) else {}


def _write_state(payload: dict) -> None:
    path = _state_path()
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps(payload, ensure_ascii=False, indent=2), encoding="utf-8")


def _preview_path() -> Path:
    return data_dir() / "connect-previews.json"


def _previews() -> dict:
    path = _preview_path()
    if not path.exists():
        return {}
    try:
        found = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError):
        return {}
    return found if isinstance(found, dict) else {}


def _write_previews(payload: dict) -> None:
    path = _preview_path()
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps(payload, ensure_ascii=False), encoding="utf-8")
    try:
        os.chmod(path, 0o600)
    except OSError:
        return


def _drop_preview(preview_id: str) -> None:
    stored = _previews()
    stored.pop(preview_id, None)
    _write_previews(stored)


def _change_from(item: dict) -> _Change:
    return _Change(str(item["app_id"]), Path(item["path"]), str(item["before"]), str(item["after"]), str(item["display"]))


def _preview_id(app_id: str, changes: list[_Change]) -> str:
    payload = [{"path": str(change.path), "before": change.before, "after": change.after} for change in changes]
    raw = json.dumps({"app": app_id, "files": payload}, ensure_ascii=False, sort_keys=True).encode("utf-8")
    return hashlib.sha256(raw).hexdigest()[:32]


@contextmanager
def _lock():
    path = data_dir() / "connect.lock"
    deadline = time.time() + 5
    descriptor = None
    while descriptor is None:
        try:
            descriptor = os.open(path, os.O_CREAT | os.O_EXCL | os.O_WRONLY)
        except FileExistsError:
            try:
                if time.time() - path.stat().st_mtime > 30:
                    path.unlink()
                    continue
            except OSError:
                pass
            if time.time() > deadline:
                raise _Refuse("Сейчас записывается другая настройка. Повтори через несколько секунд.") from None
            time.sleep(0.05)
    try:
        yield
    finally:
        os.close(descriptor)
        try:
            path.unlink()
        except OSError:
            return
