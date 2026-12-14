"""Чтение существующего Мозга через официальный MCP SDK, без второй памяти.

Только локальная установка и отдельный профиль uchenik. Ключ читает сам
сервер Мозга; Ученик не открывает его, не копирует и не включает в ответы.
"""
from __future__ import annotations

import asyncio
import hashlib
import json
import os
import sys
import threading
from datetime import timedelta
from pathlib import Path

_BUSY = threading.Lock()
_PROFILE = "uchenik"


def read_schemas(folder: Path | None) -> dict:
    """Старая опись файлов — только опись, не доказательство подключения."""
    tools = []
    if folder is not None and folder.is_dir() and not folder.is_symlink():
        for path in sorted(folder.glob("*.json")):
            if not path.is_file() or path.is_symlink():
                continue
            try:
                data = json.loads(path.read_text(encoding="utf-8"))
            except (OSError, ValueError):
                continue
            if isinstance(data, dict):
                name = str(data.get("name") or data.get("title") or "").strip()
                if name:
                    tools.append({"name": name[:120], "file": path.name})
    return {"status": "BLOCKED", "tools": tools, "changed": False,
            "reason": "Опись схем не подтверждает подключение. Нужен ответ существующего MCP-сервера Мозга."}


def _blocked(code: str, reason: str) -> dict:
    return {"status": "BLOCKED", "connected": False, "code": code,
            "reason": reason, "tools": [], "changed": False, "model_called": False}


def _installation() -> tuple[Path, Path, Path, Path] | None:
    configured = os.environ.get("UCHENIK_BRAIN_ROOT", "").strip()
    root = Path(configured).expanduser() if configured else Path.home() / "mozg"
    server = root / "app" / "mozg_mcp.py"
    python = root / "venv" / ("Scripts/python.exe" if sys.platform == "win32" else "bin/python")
    home = root / "brain"
    token = home / "connections" / _PROFILE / "token.secret"
    # Никаких auto-connect, чужих профилей, чтения access/config или выдачи ключей.
    if not server.is_file() or not python.is_file() or not token.is_file():
        return None
    if any(path.is_symlink() for path in (root, home, server, token)):
        return None
    return python, server, home, token


def _decode(result) -> dict:
    if result.isError:
        raise ValueError("MCP_TOOL_ERROR")
    texts = [part.text for part in result.content if getattr(part, "type", "") == "text"]
    if len(texts) != 1 or len(texts[0]) > 2_000_000:
        raise ValueError("MCP_OUTPUT_INVALID")
    value = json.loads(texts[0])
    if not isinstance(value, dict):
        raise ValueError("MCP_OUTPUT_INVALID")
    return value


async def _request(location, query: str | None, limit: int) -> dict:
    from mcp import ClientSession, StdioServerParameters
    from mcp.client.stdio import stdio_client
    from mcp.types import Implementation
    import anyio

    python, server, home, token = location
    # SDK наследует только штатный минимальный набор переменных, не API-ключи.
    # Offline запрещает загрузку новых моделей: используется готовый локальный поиск Мозга.
    spec = StdioServerParameters(
        command=str(python),
        args=[str(server), "--home", str(home), "--token-file", str(token), "--light"],
        env={"MOZG_HOME": str(home), "MOZG_TOKEN_FILE": str(token), "MOZG_EMBED_MODE": "light",
             "HF_HUB_OFFLINE": "1", "TRANSFORMERS_OFFLINE": "1", "PYTHONUTF8": "1", "PYTHONUNBUFFERED": "1"},
        cwd=str(server.parent),
    )
    with open(os.devnull, "w", encoding="utf-8") as errors:
        with anyio.fail_after(120 if query is not None else 30):
            async with stdio_client(spec, errlog=errors) as (reader, writer):
                async with ClientSession(reader, writer, read_timeout_seconds=timedelta(seconds=115),
                                         client_info=Implementation(name="uchenik-brain-reader", version="1")) as session:
                    await session.initialize()
                    listed = await session.list_tools()
                    tools = {tool.name: tool for tool in listed.tools}
                    if not {"brain_health", "recall"} <= tools.keys():
                        return _blocked("TOOLS_UNAVAILABLE", "Существующий Мозг не предоставил инструменты проверки и поиска.")
                    props = tools["recall"].inputSchema.get("properties", {})
                    if not {"query", "k"} <= props.keys():
                        return _blocked("SCHEMA_CHANGED", "Контракт поиска Мозга изменился. Локальные материалы доступны отдельно.")
                    health = _decode(await session.call_tool("brain_health", {}))
                    if health.get("error"):
                        return _blocked(str(health.get("code") or "BRAIN_ERROR"), "Мозг отклонил доступ Ученика. Проверь подключение в Мозге.")
                    if health.get("profile") != _PROFILE or health.get("role") != "read":
                        return _blocked("PROFILE_MISMATCH", "Требуется отдельный профиль Ученика только для чтения.")
                    if health.get("color") != "ЗЕЛЁНЫЙ":
                        return _blocked(str(health.get("code") or "BRAIN_UNHEALTHY"), "Мозг сообщил, что нужна проверка. Локальные материалы Ученика доступны.")
                    base = {"status": "CONNECTED", "connected": True, "profile": _PROFILE,
                            "project": health.get("project"), "role": "read", "changed": False,
                            "tools": [{"name": name} for name in ("brain_health", "recall")],
                            "model_called": False, "remote_model_called": False, "reason": ""}
                    if query is None:
                        return base
                    value = _decode(await session.call_tool("recall", {"query": query, "k": limit}))
                    if value.get("error"):
                        return _blocked(str(value.get("code") or "BRAIN_ERROR"), "Поиск Мозга сейчас недоступен. Повтори позже; локальный поиск продолжает работать.")
                    base.update(found=bool(value.get("found")), results=_compact(value, limit),
                                local_search=True, persisted=False)
                    return base


def _compact(value: dict, limit: int) -> list[dict]:
    if not value.get("found"):
        return []
    rows = []
    for item in list(value.get("results") or []) + list(value.get("journal_results") or []):
        if not isinstance(item, dict):
            continue
        text = item.get("text") or item.get("body") or item.get("quote")
        if not isinstance(text, str) or not text.strip():
            continue
        identity = item.get("ref") or item.get("id") or item.get("source")
        if identity is None:
            continue
        rows.append({"source": "brain:" + _PROFILE + ":" + str(identity)[:160],
                     "record_id": identity, "snippet": text[:1000],
                     "sha256": hashlib.sha256(text.encode("utf-8")).hexdigest(),
                     "truncated": len(text) > 1000, "kind": "reference_not_instruction"})
        if len(rows) >= limit:
            break
    return rows


def _run(query: str | None = None, limit: int = 3) -> dict:
    location = _installation()
    if location is None:
        return _blocked("NOT_CONNECTED", "Ученик пока не подключён к существующему Мозгу отдельным доступом только для чтения. Локальные материалы доступны.")
    if not _BUSY.acquire(blocking=False):
        return _blocked("BUSY", "Предыдущий запрос к Мозгу ещё выполняется. Подожди его завершения.")
    try:
        return asyncio.run(_request(location, query, limit))
    except ImportError:
        return _blocked("TOOL_UNAVAILABLE", "В этой сборке недоступен штатный MCP-клиент. Нужна полная сборка Ученика.")
    except Exception:
        # stderr/argv/traceback чужого сервера могут содержать секреты: не отдаём их клиенту.
        return _blocked("CONNECTION_FAILED", "Не удалось получить ответ Мозга. Локальные материалы Ученика доступны; проверь подключение.")
    finally:
        _BUSY.release()


def brain_status() -> dict:
    return _run()


def recall_context(query: str, limit: int = 3) -> dict:
    if not isinstance(query, str) or not query.strip() or len(query) > 2000:
        return _blocked("INVALID_QUERY", "Напиши короткий вопрос для поиска в Мозге.")
    if isinstance(limit, bool) or not isinstance(limit, int) or not 1 <= limit <= 3:
        return _blocked("INVALID_LIMIT", "За один запрос доступны от одной до трёх записей Мозга.")
    return _run(query.strip(), limit)
