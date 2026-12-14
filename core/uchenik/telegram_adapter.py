"""Bounded synchronous bridge to existing vendor vault + Telethon 1.44.

Reuses personal.read_credentials/desktop identity and TelegramClient.iter_messages.
No login, discovery, SDK, background worker, bot, dialogs, joins or sends.
Runtime entry is explicit pull_desktop only. Tests inject fake credentials/client.
"""
from __future__ import annotations

import asyncio
import os
import logging
import re
import time
import threading
from copy import deepcopy

from telethon.tl.types import Channel, Chat, InputPeerChannel, PeerChannel, PeerChat


class LocalReadLimit(Exception):
    def __init__(self, reason: str):
        self.reason = reason
        super().__init__(reason)


def source_metadata(source: dict) -> dict:
    """No resolution by name, raw number or a guessed group/channel kind."""
    if not isinstance(source, dict):
        raise ValueError("Нет точных данных источника.")
    ident = source.get("id")
    if not isinstance(ident, str) or not re.fullmatch(r"[1-9][0-9]{0,18}", ident) or int(ident) >= 2**63:
        raise ValueError("Нужен точный положительный ID источника.")
    kind, peer_type = source.get("kind"), source.get("peer_type")
    if kind not in {"broadcast", "group"} or peer_type not in {"channel", "chat"}:
        raise ValueError("Не указан точный тип разрешённого источника.")
    if kind == "broadcast" and peer_type != "channel":
        raise ValueError("Канал не может иметь тип обычной группы.")
    result = {"peer_type": peer_type}
    if peer_type == "channel":
        raw = source.get("access_hash")
        if type(raw) not in {str, int} or not re.fullmatch(r"-?[0-9]{1,20}", str(raw)):
            raise ValueError("Для канала или супергруппы нужны точные metadata доступа. Поиск всех диалогов не выполняется.")
        value = int(raw)
        if value == 0 or not -(2**63) <= value < 2**63:
            raise ValueError("Неверные metadata доступа к источнику.")
        result["access_hash"] = str(value)
    elif source.get("access_hash") not in (None, ""):
        raise ValueError("У обычной группы нет channel access_hash.")
    return result


class _PrivateLogger(logging.Logger):
    """SDK children share this sink, never the global logging manager/root."""
    def getChild(self, suffix):
        return self


class _ConsentSender:
    """Instance-local Telethon 1.44 final dispatch seam, not a transport engine.

    connect() sends its init envelope directly; UserMethods._call sends here
    after async request.resolve and on every SDK retry. Delegate both unchanged,
    but check the same frozen consent immediately before dispatch. No await
    separates this check and the original sender.send call. Cleanup is ungated.
    """
    def __init__(self, sender, check):
        self._sender, self._check = sender, check

    def __getattr__(self, name):
        return getattr(self._sender, name)

    def send(self, request, ordered=False):
        self._check()
        return self._sender.send(request, ordered=ordered)


class _ScopedReadClient:
    """Telethon 1.44/OpenTele 1.2.1 bridge: no account update synchronisation.

    Keep the SDK's real connect/transport/authentication and selected history.
    Its default _on_login performs account-wide GetDifference even with
    receive_updates=False. Reading existing credentials is not a fresh login.
    """
    def _check_read_consent(self):
        check = getattr(self, "_read_consent_check", None)
        if not callable(check):
            raise LocalReadLimit("consent_guard_required")
        check()

    async def connect(self):
        self._check_read_consent()
        # Only this pull's client changes. SDK classes/functions remain intact.
        if not isinstance(self._sender, _ConsentSender):
            self._sender = _ConsentSender(self._sender, self._check_read_consent)
        return await super().connect()

    async def get_me(self, input_peer=False):
        # connect invokes this internally; even a cached self-user needs consent.
        self._check_read_consent()
        return await super().get_me(input_peer=input_peer)

    async def _on_login(self, user):
        # A reply that was dispatched before revoke must not authorize after it.
        self._check_read_consent()
        self._mb_entity_cache.set_self_user(user.id, user.bot, user.access_hash)
        self._authorized = True
        return user

    async def _update_loop(self):
        # Explicit finite GetHistory only; no subscriptions or gap recovery.
        return


def client_factory(credentials: dict, timeout: float):
    """The two existing personal.connected_client branches, with strict read settings.

    The vendor context manager is not used directly: it configures one retry and
    leaves auto_reconnect enabled. Session stays in memory; it is never saved.
    """
    from telethon.sessions import StringSession

    options = dict(connection_retries=0, request_retries=0, retry_delay=0,
                   auto_reconnect=False, flood_sleep_threshold=0,
                   raise_last_call_error=True, receive_updates=False,
                   catch_up=False, timeout=min(10, timeout))
    # Private logger: no global logger mutation or RPC parameters in normal logs.
    logger = _PrivateLogger("uchenik.telegram.read", level=logging.CRITICAL + 1)
    logger.addHandler(logging.NullHandler())
    logger.propagate = False
    options["base_logger"] = logger
    if (set(credentials) == {"format", "method", "session"}
            and credentials.get("format") == 2 and credentials.get("method") == "telegram_desktop"):
        # SDK-supported process-local offline fingerprint; never inherit opt-out.
        os.environ["OPENTELE_NO_FETCH"] = "1"
        from opentele2.tl import TelegramClient
        from opentele2.api import API
        options["auto_post_login"] = False
        class ScopedDesktop(_ScopedReadClient, TelegramClient):
            pass
        return ScopedDesktop(StringSession(credentials["session"]), api=API.TelegramDesktop, **options)
    # Existing vendor legacy vaults remain usable, but no legacy login is called.
    if (set(credentials) == {"api_id", "api_hash", "session"}
            and type(credentials["api_id"]) is int and 0 < credentials["api_id"] < 2**31
            and isinstance(credentials["api_hash"], str)
            and re.fullmatch(r"[a-fA-F0-9]{32}", credentials["api_hash"])):
        from telethon import TelegramClient
        class ScopedLegacy(_ScopedReadClient, TelegramClient):
            pass
        return ScopedLegacy(StringSession(credentials["session"]), credentials["api_id"], credentials["api_hash"], **options)
    raise ValueError("Сохранённое подключение не распознано. Чтение не начато.")


class ReadAdapter:
    """One local pull, one loop, finite awaits, bounded scan and text payload.

    It deliberately exposes only the three operations needed by collect_allowed.
    No raw client, session, arbitrary RPC or outgoing method is returned by API.
    """
    def __init__(self, sources, credentials_loader, factory=client_factory, *,
                 budget_seconds=30, max_scanned=1000, max_bytes=2_000_000, consent_check=None):
        if type(budget_seconds) not in {int, float} or not 0 < budget_seconds <= 60:
            raise ValueError("Локальное чтение ограничено 60 секундами.")
        if type(max_scanned) is not int or not 1 <= max_scanned <= 2000:
            raise ValueError("Лимит просмотра от 1 до 2000 сообщений.")
        if type(max_bytes) is not int or not 1 <= max_bytes <= 2_000_000:
            raise ValueError("Лимит текста до 2 МБ.")
        if not isinstance(sources, list) or not 1 <= len(sources) <= 32:
            raise ValueError("Нужно от 1 до 32 явно выбранных источников.")
        self.sources = deepcopy(sources)
        for source in self.sources:
            source_metadata(source)
        self._loader, self._factory = credentials_loader, factory
        self._consent_check = consent_check
        self._client = None
        self._loop = asyncio.new_event_loop()
        self._deadline = time.monotonic() + budget_seconds
        self._budget = budget_seconds
        self._max_scanned, self._max_bytes = max_scanned, max_bytes
        self.scanned = self.bytes = 0
        self.closed = False

    def _run(self, coroutine, *, cleanup=False):
        remaining = 2.0 if cleanup else self._deadline - time.monotonic()
        if remaining <= 0:
            coroutine.close()
            raise TimeoutError("read deadline")
        return self._loop.run_until_complete(asyncio.wait_for(coroutine, timeout=remaining))

    def open(self):
        async def start():
            credentials = self._loader()
            try:
                if (not isinstance(credentials, dict) or not isinstance(credentials.get("session"), str)
                        or not credentials["session"]):
                    raise ValueError("Подключение не распознано.")
                self._client = self._factory(credentials, self._budget)
            finally:
                credentials = None
            if isinstance(self._client, _ScopedReadClient):
                self._client._read_consent_check = self._consent_check
            await self._client.connect()
        self._run(start())
        return self

    def is_user_authorized(self):
        return self._run(self._client.is_user_authorized())

    def resolve_source(self, source):
        if source not in self.sources:
            raise ValueError("Источник вне подтверждённого списка.")
        metadata = source_metadata(source)
        # PeerChannel carries the exact namespace; StringSession has no cached
        # access_hash. InputPeerChannel prevents Telethon's hash=0 fallback lookup.
        typed = PeerChannel(int(source["id"])) if metadata["peer_type"] == "channel" else PeerChat(int(source["id"]))
        target = (InputPeerChannel(typed.channel_id, int(metadata["access_hash"]))
                  if isinstance(typed, PeerChannel) else typed)
        entity = self._run(self._client.get_entity(target))
        if str(getattr(entity, "id", "")) != source["id"]:
            raise ValueError("ID источника изменился.")
        if metadata["peer_type"] == "chat":
            valid = isinstance(entity, Chat) and not getattr(entity, "migrated_to", None)
        elif source["kind"] == "broadcast":
            valid = isinstance(entity, Channel) and entity.broadcast is True and not entity.megagroup
        else:
            valid = isinstance(entity, Channel) and entity.megagroup is True and not entity.broadcast
        if not valid:
            raise ValueError("Тип источника не совпал с отдельным разрешением.")
        return entity

    def iter_messages(self, entity, **kwargs):
        remaining = self._max_scanned - self.scanned
        if remaining <= 0:
            raise LocalReadLimit("scan_limit")
        # Ready Telethon pagination. wait_time=0 disables automatic inter-page
        # sleep; the finite local cap is below the default long-history threshold.
        iterator = self._client.iter_messages(entity, limit=remaining, wait_time=0, **kwargs).__aiter__()
        while self.scanned < self._max_scanned:
            try:
                message = self._run(iterator.__anext__())
            except StopAsyncIteration:
                return
            self.scanned += 1
            # Message peer must also match exactly, not merely the resolved title.
            peer = getattr(message, "peer_id", None)
            expected = PeerChannel(entity.id) if isinstance(entity, Channel) else PeerChat(entity.id)
            if type(peer) is not type(expected) or peer != expected:
                raise ValueError("Сообщение пришло не из выбранного источника.")
            body = getattr(message, "message", None) or getattr(message, "text", None) or ""
            if not isinstance(body, str):
                raise ValueError("Неизвестный формат сообщения.")
            # Check characters first, before allocating a potentially huge encoding.
            if len(body) > 32_768:
                raise LocalReadLimit("message_size_limit")
            size = len(body.encode("utf-8"))
            if self.bytes + size > self._max_bytes:
                raise LocalReadLimit("byte_limit")
            self.bytes += size
            yield message
        # Hitting our cap is NOT evidence that the Telegram history is complete.
        raise LocalReadLimit("scan_limit")

    def close(self):
        if self.closed:
            return
        self.closed = True
        try:
            if self._client is not None:
                async def disconnect():
                    # Telethon.disconnect is a hybrid sync method. Evaluate it
                    # INSIDE our running loop or it may run a different loop
                    # itself, outside the timeout (unlike a simple async fake).
                    await self._client.disconnect()
                self._run(disconnect(), cleanup=True)
        except Exception:
            pass
        finally:
            pending = asyncio.all_tasks(self._loop)
            for task in pending:
                task.cancel()
            if pending:
                self._loop.run_until_complete(asyncio.wait(pending, timeout=0.2))
            self._loop.close()
            self._client = None


_PULL_LOCK = threading.Lock()


def pull_desktop(db, request: dict, *, now=None, factory=client_factory,
                 credentials_loader=None, fingerprint=None):
    """One pull per application process; revocation is never blocked by this lock."""
    if not _PULL_LOCK.acquire(blocking=False):
        return {"saved": 0, "reason": "pull_in_progress", "complete": False,
                "live": False, "model_called": False, "read_only": True}
    try:
        return _pull_desktop(db, request, now=now, factory=factory,
                             credentials_loader=credentials_loader, fingerprint=fingerprint)
    finally:
        _PULL_LOCK.release()


def _pull_desktop(db, request: dict, *, now=None, factory=client_factory,
                  credentials_loader=None, fingerprint=None):
    """Existing POST /v1/telegram -> explicit bounded pull -> existing store.

    Login never calls this. No plan, stale version, revoked rights or missing
    exact metadata stop BEFORE opening credentials/client. Output has no texts.
    """
    from uchenik import telegram_read as reader
    from uchenik.telegram_use import read_client_credentials, desktop_fingerprint

    plan, rights = reader.confirmed_read(request)
    binding = plan.get("connection") or {}
    if binding.get("method") != "desktop_vault" or not re.fullmatch(r"[a-f0-9]{64}", str(binding.get("sha256", ""))):
        raise ValueError("Нужно отдельно подтвердить список для сохранённого подключения.")
    blocked = reader._read_block_reason(plan, rights, reader._now(now))
    if blocked:
        return {"saved": 0, "reason": blocked, "live": False, "complete": False, "model_called": False, "read_only": True}
    fp = fingerprint or desktop_fingerprint
    if fp() != binding["sha256"]:
        raise ValueError("Подключение сменилось. Старый список не разрешает чтение нового аккаунта.")
    posts = request.get("max_posts", 200)
    budget = request.get("budget_seconds", 30)
    if type(posts) is not int or not 1 <= posts <= 200:
        raise ValueError("Один локальный запуск — от 1 до 200 текстов.")
    if type(budget) is not int or not 1 <= budget <= 60:
        raise ValueError("Один локальный запуск — от 1 до 60 секунд.")
    def check_consent():
        # The detached plan/rights captured by confirmed_read are never replaced
        # by a newer plan. Existing deadline/flood/fingerprint checks stay active.
        blocked = reader._read_block_reason(plan, rights, reader._now(now))
        if blocked:
            raise LocalReadLimit(blocked)
        # Fingerprinting above may yield to another request or test callback.
        # Finish with a local snapshot comparison, with no further external call.
        current = reader.load()["source"]
        active_rights = current.get("rights") or {}
        if (current.get("revoked") or not current.get("consent")
                or not active_rights.get("read") or active_rights.get("send")):
            raise LocalReadLimit("forbidden")
        if (current.get("plan") != plan or active_rights != rights
                or current.get("generation", 0) != plan.get("generation", 0)):
            raise LocalReadLimit("selection_changed")

    adapter = ReadAdapter(plan.get("sources"), credentials_loader or read_client_credentials,
                          factory, budget_seconds=budget, consent_check=check_consent)
    phase = "opening"
    try:
        # Recheck after all local validation and before any credential access.
        blocked = reader._read_block_reason(plan, rights, reader._now(now))
        if blocked or fp() != binding["sha256"]:
            return {"saved": 0, "reason": blocked or "connection_changed", "live": False, "complete": False, "model_called": False, "read_only": True}
        # Fingerprint checks can yield to another request: recheck before loader.
        blocked = reader._read_block_reason(plan, rights, reader._now(now))
        if blocked:
            return {"saved": 0, "reason": blocked, "live": False, "complete": False, "model_called": False, "read_only": True}
        adapter.open()
        collected = reader.collect_allowed(adapter, now=now, max_posts=posts, budget_seconds=budget,
                                           expected_plan=plan, expected_rights=rights)
        blocked = reader._read_block_reason(plan, rights, reader._now(now), local_only=True)
        if blocked or fp() != binding["sha256"]:
            collected["posts"] = []
            collected.update(reason=blocked or "connection_changed", complete=False, stopped=True)
        if collected.get("reason"):
            return {key: value for key, value in dict(collected, saved=0, live=False, model_called=False).items() if key != "posts"}
        partial_reason = next((row.get("reason") for row in collected.get("coverage", [])
                               if row.get("status") != "complete"), None)
        if not collected.get("complete") and not collected.get("posts") and not collected.get("scan_progress"):
            # An unavailable source is not an empty, successfully read history.
            return {"saved": 0, "reason": partial_reason or "source_unavailable", "status": "stopped",
                    "coverage": collected.get("coverage", []), "complete": False, "live": False,
                    "network_attempted": True, "model_called": False, "read_only": True}
        phase = "storing"
        stored = reader.ingest_messages(db, collected.get("posts") or [], now=now,
                                        expected_plan=plan, expected_rights=rights,
                                        scan_progress=collected.get("scan_progress"))
        stored.update(coverage=collected.get("coverage", []), complete=bool(collected.get("complete")),
                      live=False, network_attempted=True, model_called=False, read_only=True,
                      scanned=adapter.scanned, text_bytes=adapter.bytes,
                      collection_reason=partial_reason)
        if stored.get("reason") not in {"stored", "not_retained"}:
            stored["complete"] = False
        return stored
    except Exception as exc:
        # Never publish arbitrary error messages, session data or RPC parameters.
        if phase == "storing":
            db.rollback()
            # A failed acknowledgement may follow an already durable commit.
            # Never misreport this as saved=0 or retry automatically.
            return {"saved": None, "reason": "local_commit_or_ack_failed", "commit_state": "unknown",
                    "error_type": type(exc).__name__, "complete": False, "live": False,
                    "model_called": False, "read_only": True}
        if "Flood" in type(exc).__name__:
            reader.note_flood(max(1, int(getattr(exc, "seconds", 1))), now)
        return {"saved": 0, "reason": exc.reason if isinstance(exc, LocalReadLimit) else "read_stopped", "error_type": type(exc).__name__,
                "complete": False, "live": False, "network_attempted": True,
                "model_called": False, "read_only": True}
    finally:
        adapter.close()
