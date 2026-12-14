"""Адаптированная рука сбора Ночной смены: только явно выбранные каналы.

Нет доступа к авторской сессии, поиска всех диалогов, вступлений или отправки.
Модуль принимает уже созданный клиент нового владельца. Живой вход подключается
отдельным согласованным этапом; тесты передают вымышленный клиент.
"""
from __future__ import annotations

import asyncio
from datetime import datetime, timezone

from analytics import Invalid, counter, profile, stamp


def reaction_count(message):
    reactions = getattr(message, "reactions", None)
    if reactions is None:
        return None
    result = getattr(reactions, "results", None)
    if result is None:
        return None
    total = 0
    for part in result:
        count = getattr(part, "count", None)
        if count is None:
            return None
        total += counter(count)
    return counter(total)


async def collect(client, settings, *, max_posts=20000, budget_seconds=240, pause_seconds=1.5):
    """Только чтение GetHistory через Telethon-совместимый интерфейс.

    settings содержат ID, ранее подтверждённые при настройке. Имя источника
    не заменяет идентичность: после get_entity повторно сверяем ID и broadcast.
    Пропуск медиа без текста явно учитывается и не выдаётся за анализ видео.
    """
    cfg = profile(settings)
    start, end = stamp(cfg["start"]), stamp(cfg["end"])
    if end > datetime.now(timezone.utc):
        raise Invalid("Будущий период нельзя выгрузить.")
    if type(max_posts) is not int or not 1 <= max_posts <= 20000:
        raise Invalid("Лимит постов от 1 до 20000.")
    if not 1 <= budget_seconds <= 3600 or not 0 <= pause_seconds <= 30:
        raise Invalid("Некорректный бюджет сбора.")
    loop = asyncio.get_running_loop()
    deadline = loop.time() + budget_seconds
    posts, coverage, seen = [], [], set()
    stopped = False
    for source in cfg["sources"]:
        row = {"channel_id": source["id"], "start": cfg["start"], "end": cfg["end"],
               "status": "unavailable", "reason": "not_attempted", "ignored_without_text": 0}
        coverage.append(row)
        if stopped or loop.time() >= deadline:
            row["reason"] = "budget_or_previous_stop"
            continue
        try:
            if not await asyncio.wait_for(client.is_user_authorized(), timeout=max(0.1, deadline - loop.time())):
                row["reason"] = "authorization_required"
                stopped = True
                continue
            # Не get_dialogs: не запрашиваем содержимое личных переписок ради списка.
            target = source["username"] or int(source["id"])
            entity = await asyncio.wait_for(client.get_entity(target), timeout=max(0.1, deadline - loop.time()))
            if not getattr(entity, "broadcast", False) or str(getattr(entity, "id", "")) != source["id"]:
                row["reason"] = "not_confirmed_broadcast_channel"
                continue
            row.update(status="partial", reason="reading")
            iterator = client.iter_messages(entity, offset_date=end, wait_time=1).__aiter__()
            exhausted = False
            while True:
                if loop.time() >= deadline:
                    row["reason"] = "time_budget"
                    stopped = True
                    break
                try:
                    message = await asyncio.wait_for(iterator.__anext__(), timeout=max(0.1, deadline - loop.time()))
                except StopAsyncIteration:
                    exhausted = True
                    break
                created = getattr(message, "date", None)
                if created is None or created.tzinfo is None:
                    raise Invalid("Сообщение без корректной даты.")
                created = created.astimezone(timezone.utc)
                if created < start:
                    exhausted = True
                    break
                if created >= end:
                    continue
                body = (getattr(message, "message", None) or "").strip()
                if not body:
                    row["ignored_without_text"] += 1
                    continue
                key = (source["id"], message.id)
                if key in seen:
                    continue
                if len(posts) >= max_posts:
                    row["reason"] = "post_limit"
                    stopped = True
                    break
                seen.add(key)
                replies = getattr(message, "replies", None)
                posts.append({"channel_id": source["id"], "message_id": message.id,
                              "published_at": created.isoformat(), "text": body,
                              "views": counter(getattr(message, "views", None)),
                              "reactions": reaction_count(message),
                              "comments": counter(getattr(replies, "replies", None)) if replies is not None else None})
            if exhausted:
                row.update(status="complete", reason="history_boundary_reached")
        except Exception as exc:
            # Не публикуем текст RPC-ошибки: он может содержать номер, приглашение и параметры доступа.
            row["reason"] = type(exc).__name__
            if row["status"] == "complete":
                row["status"] = "partial"
            if "FloodWait" in type(exc).__name__ or isinstance(exc, (TimeoutError, ConnectionError, OSError)):
                stopped = True  # Никакого обхода лимита и переключения на окно.
        if not stopped and pause_seconds:
            await asyncio.sleep(min(pause_seconds, max(0, deadline - loop.time())))
    return {"observed_at": datetime.now(timezone.utc).isoformat(), "posts": posts, "coverage": coverage,
            "scope": "text_posts_only", "read_only": True,
            "complete": all(row["status"] == "complete" for row in coverage)}
