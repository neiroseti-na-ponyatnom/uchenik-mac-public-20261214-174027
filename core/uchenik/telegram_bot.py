"""Бот ученика: свой токен, привязка кодом, исходящий long polling.

Входящий порт не открывается. Токен не пишется в журнал и в ответы.
Голос уходит в общий приёмник файлом, без распознавания.
"""

from __future__ import annotations

import hashlib
import json
import re
import secrets
import threading
import uuid
from datetime import datetime, timedelta, timezone

from uchenik.dialogue import reply
from uchenik.intake import accept_file
from uchenik.store import add_document, finish_task, list_documents, list_tasks, new_task
from uchenik.telegram_read import study_from_phrase
from uchenik.telegram_state import load, update
from uchenik.telegram_vault import VaultError, secret_present, vault

_TOKEN = re.compile(r"^[0-9]{6,16}:[A-Za-z0-9_-]{20,}$")
_SECRET = re.compile(r"[0-9]{6,16}:[A-Za-z0-9_-]{20,}")
_SAVE = re.compile(r"^\s*(вот\s+это\s+сохрани|сохрани|запомни)\b", re.IGNORECASE)
_REMIND = re.compile(r"напомни", re.IGNORECASE)
_APPROVE = re.compile(r"^\s*(одобряю|подтверждаю|разрешаю)\b", re.IGNORECASE)
_URL = re.compile(r"https?://[^\s<>]+", re.IGNORECASE)
_BUTTONS = ("Моё обучение", "Что нового?", "Проекты развития", "Задать задачу")

_PLAIN: dict[str, str] = {}
_STOP = threading.Event()
_THREAD: threading.Thread | None = None
_WORKER_LOCK = threading.Lock()
_AUTOSTART = False
_API = None


class Unauthorized(Exception):
    pass


class BotFlood(Exception):
    def __init__(self, seconds: int) -> None:
        super().__init__("flood")
        self.seconds = seconds


class AiogramTransport:
    """Живой Bot API через aiogram. Для проверки адрес можно подменить на локальный макет."""

    def __init__(self, api_base: str = "https://api.telegram.org") -> None:
        self.api_base = api_base.rstrip("/")
        self._loop = __import__("asyncio").new_event_loop()
        self._bots: dict = {}

    def close(self) -> None:
        for bot in self._bots.values():
            try:
                self._loop.run_until_complete(bot.session.close())
            except Exception:
                pass
        if not self._loop.is_closed():
            self._loop.close()

    def _bot(self, token: str):
        bot = self._bots.get(token)
        if bot is not None:
            return bot
        from aiogram import Bot
        from aiogram.client.session.aiohttp import AiohttpSession
        from aiogram.client.telegram import TelegramAPIServer

        session = AiohttpSession(api=TelegramAPIServer.from_base(self.api_base))
        bot = Bot(token, session=session)
        self._bots[token] = bot
        return bot

    def get_me(self, token: str) -> dict:
        async def run():
            me = await self._bot(token).get_me()
            return me.model_dump(mode="json")

        found = self._run(run)
        return found if isinstance(found, dict) else {}

    def get_updates(self, token: str, offset: int, timeout: int) -> list:
        async def run():
            updates = await self._bot(token).get_updates(
                offset=offset or None,
                timeout=int(timeout),
                allowed_updates=["message", "edited_message", "callback_query"],
            )
            return [item.model_dump(mode="json") for item in updates]

        return self._run(run)

    def send_message(self, token: str, chat_id: int, text: str, keyboard: bool = False, inline: str | None = None) -> None:
        async def run():
            markup = None
            if inline:
                from aiogram.types import InlineKeyboardButton, InlineKeyboardMarkup

                markup = InlineKeyboardMarkup(inline_keyboard=[[InlineKeyboardButton(text="Разрешить", callback_data=inline[:64])]])
            elif keyboard:
                from aiogram.types import KeyboardButton, ReplyKeyboardMarkup

                markup = ReplyKeyboardMarkup(
                    keyboard=[
                        [KeyboardButton(text="Моё обучение"), KeyboardButton(text="Что нового?")],
                        [KeyboardButton(text="Проекты развития"), KeyboardButton(text="Задать задачу")],
                    ],
                    resize_keyboard=True,
                )
            await self._bot(token).send_message(chat_id, text[:3500], reply_markup=markup)

        self._run(run)

    def get_file_bytes(self, token: str, file_id: str) -> bytes:
        async def run():
            from io import BytesIO

            bot = self._bot(token)
            found = await bot.get_file(file_id)
            path = str(found.file_path or "")
            if not path or path.startswith("/") or ".." in path or "://" in path or "\\" in path:
                raise OSError("Нет связи с Telegram.")
            buffer = BytesIO()
            await bot.download_file(path, buffer)
            data = buffer.getvalue()
            if len(data) > 8_000_000:
                raise OSError("Файл больше 8 МБ и не сохранён.")
            return data

        return self._run(run)

    def _run(self, call):
        try:
            return self._loop.run_until_complete(call())
        except Unauthorized:
            raise
        except BotFlood:
            raise
        except OSError:
            raise
        except Exception as exc:
            name = type(exc).__name__
            if "Unauthorized" in name:
                raise Unauthorized() from None
            retry = getattr(exc, "retry_after", None)
            if "Retry" in name or "Flood" in name:
                raise BotFlood(int(retry or 1)) from None
            raise OSError("Нет связи с Telegram.") from None


class UrllibTransport:
    """Исходящие вызовы Bot API. Адрес с токеном в ошибку не попадает."""

    def __init__(self, opener=None) -> None:
        import urllib.request

        self._request = urllib.request
        self._opener = opener or urllib.request.urlopen

    def get_updates(self, token: str, offset: int, timeout: int) -> list:
        parsed = self._call(
            token,
            "getUpdates",
            {"offset": offset, "timeout": timeout, "allowed_updates": ["message", "edited_message", "callback_query"]},
            max(5, int(timeout) + 5),
        )
        result = parsed.get("result")
        if not isinstance(result, list):
            raise OSError("Нет связи с Telegram.")
        return result

    def send_message(self, token: str, chat_id: int, text: str, keyboard: bool = False, inline: str | None = None) -> None:
        payload: dict = {"chat_id": chat_id, "text": text[:3500]}
        if inline:
            payload["reply_markup"] = {"inline_keyboard": [[{"text": "Разрешить", "callback_data": inline[:64]}]]}
        elif keyboard:
            payload["reply_markup"] = {
                "keyboard": [
                    [{"text": "Моё обучение"}, {"text": "Что нового?"}],
                    [{"text": "Проекты развития"}, {"text": "Задать задачу"}],
                ],
                "resize_keyboard": True,
            }
        self._call(token, "sendMessage", payload, 20)

    def get_file_bytes(self, token: str, file_id: str) -> bytes:
        parsed = self._call(token, "getFile", {"file_id": file_id}, 20)
        path = str((parsed.get("result") or {}).get("file_path") or "")
        if not path or path.startswith("/") or ".." in path or "://" in path or "\\" in path:
            raise OSError("Нет связи с Telegram.")
        url = f"https://api.telegram.org/file/bot{token}/{path}"
        request = self._request.Request(url, method="GET")
        try:
            with self._opener(request, timeout=30) as response:
                data = response.read(8_000_001)
        except OSError:
            raise OSError("Нет связи с Telegram.") from None
        if len(data) > 8_000_000:
            raise OSError("Файл больше 8 МБ и не сохранён.")
        return data

    def _call(self, token: str, method: str, payload: dict, timeout: int) -> dict:
        import urllib.error

        url = f"https://api.telegram.org/bot{token}/{method}"
        request = self._request.Request(
            url,
            data=json.dumps(payload).encode("utf-8"),
            headers={"Content-Type": "application/json"},
            method="POST",
        )
        try:
            with self._opener(request, timeout=timeout) as response:
                body = response.read(1_000_000)
        except urllib.error.HTTPError as exc:
            code = getattr(exc, "code", 0)
            raw = b""
            try:
                raw = exc.read(10_000)
            except Exception:
                raw = b""
            if code == 401:
                raise Unauthorized() from None
            if code == 429:
                raise BotFlood(_retry_after(raw)) from None
            raise OSError("Нет связи с Telegram.") from None
        except OSError:
            raise OSError("Нет связи с Telegram.") from None
        try:
            parsed = json.loads(body.decode("utf-8"))
        except ValueError:
            raise OSError("Нет связи с Telegram.") from None
        if not isinstance(parsed, dict) or not parsed.get("ok"):
            if isinstance(parsed, dict) and parsed.get("error_code") == 401:
                raise Unauthorized()
            if isinstance(parsed, dict) and parsed.get("error_code") == 429:
                raise BotFlood(_retry_after(body))
            raise OSError("Нет связи с Telegram.")
        return parsed


def _retry_after(raw: bytes) -> int:
    try:
        parsed = json.loads(raw.decode("utf-8", "replace"))
        seconds = int((parsed.get("parameters") or {}).get("retry_after") or 1)
    except (ValueError, TypeError, AttributeError):
        seconds = 1
    return max(1, min(seconds, 3600))


def _now(now: datetime | None) -> datetime:
    if now is None:
        return datetime.now(timezone.utc).replace(microsecond=0)
    if now.tzinfo is None:
        raise ValueError("Нужно время с часовым поясом.")
    return now.astimezone(timezone.utc).replace(microsecond=0)


def _hash(value: str) -> str:
    return hashlib.sha256(value.encode("utf-8")).hexdigest()


def redact(text: str) -> str:
    secrets_found = []
    try:
        token = vault().get("bot-token")
    except VaultError:
        token = None
    if token:
        secrets_found.append(token)
    try:
        raw = vault().get("api")
    except VaultError:
        raw = None
    if raw:
        try:
            parsed = json.loads(raw)
            digest = str(parsed.get("api_hash") or "")
            if len(digest) >= 16:
                secrets_found.append(digest)
        except ValueError:
            if len(raw) >= 16:
                secrets_found.append(raw)
    for secret in secrets_found:
        if secret and secret in text:
            text = text.replace(secret, "…")
    return text


def bot_public() -> dict:
    data = load()["bot"]
    token_set = secret_present("bot-token")
    paired = bool(data.get("bound_user_id")) and token_set
    pairing = False
    code = None
    expires = data.get("pairing_expires")
    if data.get("pairing_hash") and expires and not paired:
        try:
            pairing = datetime.fromisoformat(expires) > datetime.now(timezone.utc)
        except ValueError:
            pairing = False
        if pairing:
            code = _PLAIN.get("code")
    if data.get("last_error") == "auth_lost":
        note = "Telegram не принял токен. Введи его ещё раз."
    elif paired:
        note = "Подключён. Бот отвечает только тебе. Компьютер должен быть включён."
    elif pairing:
        note = "Открой своего бота и отправь код из этого окна."
    elif token_set:
        note = "Токен сохранён. Нажми «Подключить» ещё раз, чтобы получить новый код."
    else:
        note = "Не подключён."
    if data.get("gaps"):
        note += " Часть сообщений за время выключения уже недоступна."
    return {
        "connected": paired,
        "token_set": token_set,
        "paired": paired,
        "pairing": pairing,
        "pairing_code": code,
        "worker": data.get("worker") or "stopped",
        "last_error": data.get("last_error") or "",
        "gaps": list(data.get("gaps") or []),
        "note": note,
        "isolation": "Токен лежит в защищённом хранилище этой учётной записи. Программа, которую ты сам запустишь от своего имени, может его прочитать.",
    }


def reminders_public() -> list[dict]:
    items = []
    for item in load().get("reminders") or []:
        if not isinstance(item, dict):
            continue
        items.append(
            {
                "id": item.get("id"),
                "text": item.get("text") or "Практика",
                "due_utc": item.get("due_utc"),
                "sent": bool(item.get("sent")),
            }
        )
    return items


def set_autostart(enabled: bool) -> None:
    global _AUTOSTART
    _AUTOSTART = bool(enabled)


def reset_runtime() -> None:
    global _API
    stop_worker()
    _API = None
    _PLAIN.clear()
    from uchenik.telegram_vault import MemoryVault, use_vault

    use_vault(MemoryVault())


def use_api(factory) -> None:
    global _API
    _API = factory


def connect_bot(token: str, *, now: datetime | None = None, autostart: bool | None = None) -> dict:
    raw = (token or "").strip()
    if not _TOKEN.fullmatch(raw):
        raise ValueError("Токен не похож на токен бота. Скопируй его у BotFather целиком, без пробелов.")
    checker = _API() if _API is not None else AiogramTransport()
    try:
        me = checker.get_me(raw)
    except Unauthorized:
        raise ValueError("Telegram не подтвердил токен. Скопируй его у @BotFather ещё раз.") from None
    finally:
        if _API is None and hasattr(checker, "close"):
            checker.close()
    if not isinstance(me, dict) or not me.get("is_bot"):
        raise ValueError("Telegram не подтвердил токен. Скопируй его у @BotFather ещё раз.")
    fingerprint = _hash(raw)
    vault().set("bot-token", raw)

    def mutate(data: dict) -> None:
        if data["bot"].get("token_fingerprint") != fingerprint:
            data["bot"]["offset"] = 0
            data["bot"]["seen_updates"] = []
            data["bot"]["bound_user_id"] = None
            data["bot"]["bound_chat_id"] = None
            data["bot"]["gaps"] = []
        data["bot"]["token_fingerprint"] = fingerprint
        data["bot"]["last_error"] = ""
        data["bot"]["worker"] = "stopped"

    update(mutate)
    begin_pairing(now)
    if autostart if autostart is not None else _AUTOSTART:
        start_worker()
    return bot_public()


def begin_pairing(now: datetime | None = None) -> str:
    if not secret_present("bot-token"):
        raise ValueError("Сначала введи токен.")
    moment = _now(now)
    code = f"{secrets.randbelow(1_000_000):06d}"
    expires = moment + timedelta(minutes=10)

    def mutate(data: dict) -> None:
        data["bot"]["pairing_hash"] = _hash(code)
        data["bot"]["pairing_expires"] = expires.isoformat()

    update(mutate)
    _PLAIN["code"] = code
    return code


def disconnect_bot() -> dict:
    stop_worker()
    try:
        vault().delete("bot-token")
    except VaultError:
        pass
    _PLAIN.pop("code", None)

    def mutate(data: dict) -> None:
        data["bot"]["bound_user_id"] = None
        data["bot"]["bound_chat_id"] = None
        data["bot"]["pairing_hash"] = None
        data["bot"]["pairing_expires"] = None
        data["bot"]["token_fingerprint"] = None
        data["bot"]["offset"] = 0
        data["bot"]["seen_updates"] = []
        data["bot"]["worker"] = "stopped"
        data["bot"]["last_error"] = ""

    update(mutate)
    return bot_public()


def add_reminder(*, text: str, due: datetime | None = None, now: datetime | None = None) -> dict:
    moment = _now(now)
    when = moment + timedelta(hours=24) if due is None else _now(due)
    if when <= moment:
        raise ValueError("Это время уже прошло.")
    if when > moment + timedelta(days=366):
        raise ValueError("Напоминание можно поставить не дальше чем на год.")
    item = {
        "id": str(uuid.uuid4()),
        "text": (text or "Практика").strip()[:300] or "Практика",
        "due_utc": when.isoformat(),
        "sent": False,
        "created_utc": moment.isoformat(),
    }

    def mutate(data: dict) -> None:
        data["reminders"].append(item)

    update(mutate)
    return {"id": item["id"], "text": item["text"], "due_utc": item["due_utc"], "sent": False}


def open_challenge(*, title: str, version: str, digest: str, now: datetime | None = None) -> dict:
    if not load()["bot"].get("bound_user_id"):
        raise ValueError("Сначала привяжи Telegram.")
    moment = _now(now)
    nonce = f"{secrets.randbelow(1_000_000):06d}"
    item = {
        "nonce_hash": _hash(nonce),
        "title": str(title or "Подтверждение")[:160],
        "version": str(version or "")[:80],
        "digest": str(digest or "")[:80],
        "expires": (moment + timedelta(minutes=10)).isoformat(),
        "consumed": False,
    }

    def mutate(data: dict) -> None:
        data["challenges"].append(item)
        data["challenges"] = data["challenges"][-20:]

    update(mutate)
    _PLAIN["challenge"] = nonce
    return {"code": nonce, "title": item["title"], "version": item["version"]}


def handle_phrase(
    db,
    phrase: str,
    *,
    origin: str = "окно",
    now: datetime | None = None,
    allow_model: bool = True,
    complete=None,
) -> dict:
    moment = _now(now)
    text = (phrase or "").strip()
    if _SECRET.search(text):
        return {
            "reason": "secret",
            "replies": ["Похоже на токен. Я его не сохраняю. Вставь токен только в поле со звёздочками в окне Ученика."],
            "model_called": False,
        }
    answer = _interpret(db, text, now=moment, allow_model=allow_model, complete=complete, origin=origin)
    answer["replies"] = [redact(item) for item in answer.get("replies") or []]
    return answer


def handle_update(
    db,
    update: dict,
    *,
    now: datetime | None = None,
    file_loader=None,
    allow_model: bool = True,
    complete=None,
) -> dict:
    moment = _now(now)
    update_id = update.get("update_id") if isinstance(update, dict) else None
    if type(update_id) is not int:
        return {"dropped": True, "reason": "bad_update", "replies": []}
    state = load()["bot"]
    if update_id in (state.get("seen_updates") or []) or (state.get("offset") and update_id < int(state["offset"])):
        return {"dropped": True, "reason": "duplicate", "replies": []}
    if isinstance(update.get("callback_query"), dict):
        from uchenik.kb.phone_approval import accept_callback

        result = accept_callback(update)
        _remember(update_id)
        return result
    message = update.get("message") or update.get("edited_message")
    if not isinstance(message, dict):
        _remember(update_id)
        return {"dropped": True, "reason": "not_a_message", "replies": []}
    chat = message.get("chat") if isinstance(message.get("chat"), dict) else {}
    raw_sender = message.get("from") if isinstance(message.get("from"), dict) else message.get("from_user")
    sender = raw_sender if isinstance(raw_sender, dict) else {}
    if chat.get("type") != "private" or sender.get("is_bot"):
        _remember(update_id)
        return {"dropped": True, "reason": "not_private", "replies": []}
    user_id = sender.get("id")
    chat_id = chat.get("id")
    if type(user_id) is not int or type(chat_id) is not int:
        _remember(update_id)
        return {"dropped": True, "reason": "bad_sender", "replies": []}
    text = str(message.get("text") or message.get("caption") or "")
    if _SECRET.search(text):
        _remember(update_id)
        return {
            "dropped": False,
            "reason": "secret",
            "chat_id": chat_id,
            "replies": ["Похоже на токен. Я его не сохраняю. Вставь токен только в поле со звёздочками в окне Ученика."],
            "model_called": False,
        }
    bound = load()["bot"].get("bound_user_id")
    if bound is None:
        result = _try_pair(user_id, chat_id, text, moment)
        _remember(update_id)
        result["chat_id"] = chat_id
        return result
    if user_id != bound:
        _remember(update_id)
        return {
            "dropped": True,
            "reason": "foreign",
            "chat_id": chat_id,
            "replies": [],
            "model_called": False,
        }
    forwarded = _save_forward(db, message, text)
    if forwarded:
        _remember(update_id)
        forwarded["chat_id"] = chat_id
        return forwarded
    file_note = _save_media(db, message, file_loader)
    result = _interpret(db, text, now=moment, allow_model=allow_model, complete=complete, origin="telegram", file_note=file_note)
    _remember(update_id)
    result["chat_id"] = chat_id
    result["replies"] = [redact(item) for item in result.get("replies") or []]
    return result


def _try_pair(user_id: int, chat_id: int, text: str, now: datetime) -> dict:
    data = load()["bot"]
    code = text.strip()
    expires = data.get("pairing_expires")
    ok_time = False
    if expires:
        try:
            ok_time = datetime.fromisoformat(expires) >= now
        except ValueError:
            ok_time = False
    start = code.lower() in {"/start", "start"}
    code_ok = bool(re.fullmatch(r"\d{6}", code) and _hash(code) == data.get("pairing_hash"))
    if data.get("pairing_hash") and ok_time and (start or code_ok):

        def mutate(state: dict) -> None:
            state["bot"]["bound_user_id"] = user_id
            state["bot"]["bound_chat_id"] = chat_id
            state["bot"]["pairing_hash"] = None
            state["bot"]["pairing_expires"] = None

        update(mutate)
        _PLAIN.pop("code", None)
        return {
            "reason": "paired",
            "replies": [
                "Готово. Теперь этот бот отвечает только тебе. Можно задать вопрос, написать «вот это сохрани» или «напомни о практике»."
            ],
            "model_called": False,
        }
    if data.get("pairing_hash") and ok_time:
        return {
            "reason": "bad_code",
            "replies": ["Код не подошёл. Возьми код из окна Ученика и отправь его одним сообщением."],
            "model_called": False,
        }
    return {
        "reason": "no_pairing",
        "replies": ["Сначала нажми «Подключить» в окне Ученика и отправь сюда код."],
        "model_called": False,
    }


def _remember(update_id: int) -> None:
    def mutate(data: dict) -> None:
        expected = int(data["bot"].get("offset") or 0)
        if expected and update_id > expected:
            data["bot"]["gaps"].append(
                {
                    "from_update": expected,
                    "to_update": update_id - 1,
                    "note": "Эти обновления уже недоступны. Они не восстановлены.",
                }
            )
            data["bot"]["gaps"] = data["bot"]["gaps"][-20:]
        seen = [item for item in data["bot"].get("seen_updates") or [] if isinstance(item, int)]
        if update_id not in seen:
            seen.append(update_id)
        data["bot"]["seen_updates"] = seen[-200:]
        data["bot"]["offset"] = max(expected, update_id + 1)

    update(mutate)


def _channel_title(message: dict) -> str:
    origin = message.get("forward_origin")
    if isinstance(origin, dict) and origin.get("type") == "channel":
        chat = origin.get("chat") if isinstance(origin.get("chat"), dict) else {}
        return str(chat.get("title") or "канал")
    chat = message.get("forward_from_chat")
    if isinstance(chat, dict) and chat.get("type") == "channel":
        return str(chat.get("title") or "канал")
    return ""


def _save_forward(db, message: dict, text: str) -> dict | None:
    title = _channel_title(message)
    if not title:
        return None
    body = text.strip()
    if not body:
        return {
            "reason": "forward",
            "replies": ["В пересланном посте нет текста. Я сохраняю текст."],
            "model_called": False,
        }
    from uchenik.store import add_document

    add_document(db, f"telegram:канал:{title}"[:180], title[:180], body[:8000])
    db.commit()
    return {
        "reason": "forward",
        "replies": [f"Сохранил пост из канала «{title}»."],
        "model_called": False,
    }


def _save_media(db, message: dict, file_loader) -> str:
    voice = message.get("voice") if isinstance(message.get("voice"), dict) else None
    document = message.get("document") if isinstance(message.get("document"), dict) else None
    if voice is None and document is None:
        return ""
    kind = "voice" if voice is not None else "file"
    meta = voice or document or {}
    file_id = str(meta.get("file_id") or "")
    if not file_id or file_loader is None:
        return "Вложение не удалось забрать. Оно не сохранено."
    try:
        data = file_loader(file_id)
    except (OSError, ValueError):
        return "Вложение не удалось забрать. Оно не сохранено."
    filename = "голосовое.ogg" if kind == "voice" else str(meta.get("file_name") or "файл")
    source = "telegram:голосовое" if kind == "voice" else "telegram:файл"
    try:
        saved = accept_file(db, kind=kind, filename=filename, data=data, source=source)
    except ValueError as exc:
        return str(exc)
    return saved["summary"]


def _interpret(db, text: str, *, now: datetime, allow_model: bool, complete, origin: str, file_note: str = "") -> dict:
    stripped = text.strip()
    pieces = [file_note] if file_note else []
    if not stripped and file_note:
        return {"reason": "file", "replies": pieces, "model_called": False}
    continued = _continue_task(stripped)
    if continued is not None:
        pieces.append(continued["summary"])
        return {
            "reason": "continue",
            "replies": pieces,
            "model_called": False,
            "task_id": continued.get("task_id"),
            "status": continued.get("status"),
        }
    menu = _menu(db, stripped)
    if menu is not None:
        pieces.append(menu)
        return {"reason": "menu", "replies": pieces, "model_called": False}
    if _APPROVE.match(stripped):
        pieces.append("Подтверждать нечего. Фраза сама ничего не включает. Код появляется в окне для конкретной версии.")
        return {"reason": "fake_approval", "replies": pieces, "model_called": False}
    challenge = _consume_challenge(stripped, now)
    if challenge is not None:
        pieces.append(challenge)
        return {"reason": "challenge", "replies": pieces, "model_called": False}
    if _SAVE.match(stripped):
        pieces.append(_save_text(db, _SAVE.sub("", stripped, count=1)))
        return {"reason": "save", "replies": pieces, "model_called": False}
    reminder = _reminder_from_text(db, stripped, now, origin)
    if reminder is not None:
        pieces.append(reminder)
        return {"reason": "reminder", "replies": pieces, "model_called": False}
    studied = study_from_phrase(db, stripped, now=now, origin=origin)
    if studied is not None:
        pieces.append(studied["summary"])
        return {"reason": "study", "replies": pieces, "model_called": False, "task_id": studied["task_id"], "status": studied["status"]}
    if not stripped:
        return {"reason": "empty", "replies": pieces or ["Напиши вопрос."], "model_called": False}
    result = reply(db, stripped, complete=complete, use_model=allow_model)
    pieces.append(result["answer"])
    return {
        "reason": "question",
        "replies": pieces,
        "model_called": bool(result.get("model_called")),
        "answer": result["answer"],
        "context_id": result.get("context_id") or "default",
    }


_CONTINUE = re.compile(r"^(?:продолжи|продолжить)\s+([A-Za-z0-9_-]{8,80})\s*$", re.IGNORECASE)


def _continue_task(text: str) -> dict | None:
    found = _CONTINUE.match(text.strip())
    if found is None:
        return None
    from uchenik.mcp_tasks import resume_task, task_status

    view = task_status(found.group(1))
    if view.get("error") == "NOT_FOUND":
        return view
    if view.get("status") == "queued":
        view["summary"] = "Та же задача. Она всё ещё в очереди."
        return view
    version = view.get("version") or 1
    return resume_task(found.group(1), int(version))


def _menu(db, text: str) -> str | None:
    if text == "Моё обучение":
        docs = list_documents(db, limit=8)
        if not docs:
            return "В обучении пока пусто."
        lines = ["Что уже сохранено:"]
        for item in docs:
            lines.append(f"— {item['title']}")
        return "\n".join(lines)
    if text == "Что нового?":
        tasks = list_tasks(db, limit=5)
        if not tasks:
            return "Новых задач нет."
        lines = ["Последние задачи:"]
        for task in tasks:
            lines.append(f"— {task['id']}: {task['summary']}")
        return "\n".join(lines)
    if text == "Проекты развития":
        return "Проектов развития пока нет. Сам Ученик ничего не меняет на компьютере."
    if text == "Задать задачу":
        return "Напиши задачу следующим сообщением, начиная со слов «Задать задачу»."
    if text.lower().startswith("задать задачу"):
        body = text.split(":", 1)[1].strip() if ":" in text else text[len("Задать задачу") :].strip(" :")
        if not body:
            return "Напиши саму задачу после слов «Задать задачу»."
        task_id = new_task(db, "task", "Задача из Telegram")
        finish_task(db, task_id, "queued", body[:300], "Та же очередь, что и в окне.")
        db.commit()
        return "Задача записана. Она видна в окне, в разделе деятельности."
    return None


def _consume_challenge(text: str, now: datetime) -> str | None:
    code = text.strip()
    if not re.fullmatch(r"\d{6}", code):
        return None
    digest = _hash(code)
    found = None
    for item in load().get("challenges") or []:
        if item.get("nonce_hash") == digest:
            found = item
            break
    if found is None:
        return None
    try:
        expires = datetime.fromisoformat(found.get("expires") or "")
    except ValueError:
        expires = now - timedelta(seconds=1)
    if found.get("consumed") or expires < now:
        return "Этот код подтверждения уже не действует."

    def mutate(data: dict) -> None:
        for item in data["challenges"]:
            if item.get("nonce_hash") == digest:
                item["consumed"] = True

    update(mutate)
    _PLAIN.pop("challenge", None)
    return f"Подтверждение принято: {found.get('title')} ({found.get('version')}). Само изменение этим не применяется."


def _save_text(db, text: str) -> str:
    body = " ".join(text.split())
    if not body:
        return "Нечего сохранять. Напиши текст или ссылку после «вот это сохрани»."
    links = _URL.findall(body)
    source = "telegram:ссылка" if links and body.strip() in {link.strip() for link in links} or (len(links) == 1 and body.replace(links[0], "").strip() == "") else "telegram:сообщение"
    title = "Ссылка" if source.endswith("ссылка") else "Сообщение"
    task_id = new_task(db, "save", "Сохранение из Telegram")
    marker = add_document(db, source, title, body)
    summary = "Это уже сохранено." if marker == "duplicate" else "Сохранено. В окне это тоже видно."
    finish_task(db, task_id, "completed", summary, "")
    db.commit()
    return summary


def _reminder_from_text(db, text: str, now: datetime, origin: str) -> str | None:
    if not _REMIND.search(text) or "практик" not in text.lower():
        return None
    minutes = None
    hours = re.search(r"через\s+(\d{1,4})\s*час", text.lower())
    mins = re.search(r"через\s+(\d{1,5})\s*мин", text.lower())
    if hours:
        minutes = int(hours.group(1)) * 60
    elif mins:
        minutes = int(mins.group(1))
    due = now + timedelta(minutes=minutes if minutes is not None else 24 * 60)
    if minutes == 0:
        return "Это время уже прошло."
    item = add_reminder(text="Практика", due=due, now=now)
    task_id = new_task(db, "reminder", "Напоминание о практике")
    finish_task(db, task_id, "queued", "Напоминание поставлено.", f"Откуда: {origin}. Срок: {item['due_utc']}")
    db.commit()
    return "Напоминание о практике поставлено. Его видно и в окне."


def _due(now: datetime) -> list[dict]:
    moment = _now(now)
    ready = []
    for item in load().get("reminders") or []:
        if not isinstance(item, dict) or item.get("sent"):
            continue
        try:
            due = datetime.fromisoformat(item.get("due_utc") or "")
        except ValueError:
            continue
        if due <= moment:
            ready.append(item)
    return ready


def _mark_sent(reminder_id: str) -> None:
    def mutate(data: dict) -> None:
        for item in data["reminders"]:
            if item.get("id") == reminder_id:
                item["sent"] = True

    update(mutate)


def poll_once(transport, *, now: datetime | None = None, timeout: int = 0, db=None, complete=None) -> dict:
    try:
        token = vault().get("bot-token")
    except VaultError as exc:
        return {"polled": False, "note": str(exc)}
    if not token:
        return {"polled": False}
    moment = _now(now)
    offset = int(load()["bot"].get("offset") or 0)
    try:
        updates = transport.get_updates(token, offset, timeout)
    except Unauthorized:
        _set_worker("auth_lost", "auth_lost")
        return {"polled": True, "auth_lost": True, "replies": []}
    except BotFlood as exc:
        _set_worker(load()["bot"].get("worker") or "running", "flood")
        return {"polled": True, "flood": exc.seconds, "replies": []}
    except OSError:
        _set_worker(load()["bot"].get("worker") or "stopped", "offline")
        return {"polled": True, "offline": True, "replies": []}
    own = db is None
    if own:
        from uchenik.store import connect

        db = connect()
    replies = []
    try:
        for update in updates:
            result = handle_update(
                db,
                update,
                now=moment,
                file_loader=lambda file_id, token=token: transport.get_file_bytes(token, file_id),
                complete=complete,
            )
            chat_id = result.get("chat_id")
            for text in result.get("replies") or []:
                if chat_id is None:
                    continue
                transport.send_message(token, chat_id, text, keyboard=result.get("reason") in {"paired", "menu", "question", "save"})
                replies.append(text)
        from uchenik.kb.phone_approval import flush_outbox

        flush_outbox(transport, token)
        if load()["bot"].get("bound_chat_id") is not None:
            chat_id = int(load()["bot"]["bound_chat_id"])
            for item in _due(moment):
                text = redact(f"Напоминание о практике. {item.get('text') or 'Практика'}")
                transport.send_message(token, chat_id, text, keyboard=False)
                _mark_sent(str(item.get("id")))
                replies.append(text)
    finally:
        if own:
            db.close()
    return {"polled": True, "replies": replies, "auth_lost": False}


def _set_worker(worker: str, error: str) -> None:
    def mutate(data: dict) -> None:
        data["bot"]["worker"] = worker
        data["bot"]["last_error"] = error

    update(mutate)


def start_worker(transport=None) -> bool:
    global _THREAD
    if not secret_present("bot-token"):
        return False
    with _WORKER_LOCK:
        if _THREAD is not None and _THREAD.is_alive():
            return False
        _STOP.clear()
        transport = transport or AiogramTransport()
        _THREAD = threading.Thread(target=_run, args=(transport,), name="uchenik-telegram", daemon=True)
        _THREAD.start()
        return True


def stop_worker(timeout: float = 1) -> None:
    _STOP.set()
    thread = _THREAD
    if thread is not None and thread.is_alive() and thread is not threading.current_thread():
        thread.join(timeout)


def resume_worker() -> bool:
    set_autostart(True)
    return start_worker()


def _run(transport) -> None:
    _set_worker("running", "")
    while not _STOP.is_set():
        try:
            poll_once(transport, timeout=25)
        except Exception as exc:
            _set_worker("running", type(exc).__name__)
        _STOP.wait(2)
    if load()["bot"].get("last_error") != "auth_lost":
        _set_worker("stopped", load()["bot"].get("last_error") or "")
