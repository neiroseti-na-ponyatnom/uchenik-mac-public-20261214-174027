"""Проход кабинета: опись, видео, расшифровка, предложения.

Окно — уже установленный Chrome или Edge, свой профиль, вход остаётся.
Пароль сюда не приходит и не пишется. Опасные адреса (оплата, выход, удаление)
не открываются. В сохранённом тексте нет token, password, secret, cookie.
"""

from __future__ import annotations

import json
import re
import threading
import time
from urllib.parse import parse_qsl, urlencode, urlsplit, urlunsplit

from uchenik.browser import (
    PORT,
    _attach,
    _goto,
    _page_list,
    open_course,
    public_url,
)
from uchenik.coursebook import rights_for, save_lessons, stop_reason, walk
from uchenik.paths import data_dir

# Как в старом окне: эти адреса не открываем.
OPASNYE = re.compile(
    r"logout|log-out|signout|sign-out|exit|delete|remove|unsubscribe|"
    r"/pay|payment|checkout|billing|buy|purchase|subscri.*cancel|password",
    re.I,
)
TAINOE = re.compile(r"token|password|secret|cookie|authorization", re.I)
TAINOE_STROKA = re.compile(
    r"(?i)\b(token|password|secret|cookie|authorization)\b\s*[:=]\s*\S+"
)
MIN = re.compile(r"\[(\d{1,2}):(\d{2}):(\d{2})\]")
RAZDELY_S_MINUTOY = ("правила", "чек-лист", "шаблон", "цифры", "микро", "ошибки", "инструмент")

_lock = threading.Lock()
_pause = threading.Event()
_thread: threading.Thread | None = None
_state: dict = {
    "status": "idle",
    "summary": "",
    "lessons": [],
    "offers": [],
    "schools": {},
    "coverage": {"status": "idle", "known": 0, "unknown": 0},
}


def dangerous(url: str) -> bool:
    return bool(OPASNYE.search(url or ""))


def zateret(value):
    """Затереть ключи token/password/secret/cookie/authorization, как в старом окне."""
    if isinstance(value, dict):
        return {key: ("***" if TAINOE.search(str(key)) else zateret(item)) for key, item in value.items()}
    if isinstance(value, list):
        return [zateret(item) for item in value]
    return value


def clean_url(url: str) -> str:
    found = public_url(url) or ""
    if not found:
        return ""
    parts = urlsplit(found)
    query = [(key, val) for key, val in parse_qsl(parts.query, keep_blank_values=True) if not TAINOE.search(key)]
    return urlunsplit((parts.scheme, parts.netloc, parts.path, urlencode(query), ""))


def scrub_text(text: str) -> str:
    return TAINOE_STROKA.sub(lambda match: match.group(1) + ": ***", text or "")


def norm(text: str) -> list[str]:
    return re.sub(r"[^\wё ]+", " ", (text or "").lower().replace("ё", "е")).split()


def sek_groups(groups) -> int:
    return int(groups[0]) * 3600 + int(groups[1]) * 60 + int(groups[2])


def proverit_vyzhimku(text: str, transcript: str) -> list[str]:
    """Минуты и дословные цитаты. Красный список — выжимку не показываем."""
    lines = []
    for raw in (transcript or "").splitlines():
        mark = MIN.match(raw.strip())
        if mark:
            lines.append((sek_groups(mark.groups()), norm(raw[mark.end():])))
    if not lines and transcript.strip():
        lines.append((0, norm(transcript)))
    end = max((stamp for stamp, _words in lines), default=0)
    starts = sorted({stamp for stamp, _words in lines})
    whole = " " + " ".join(word for _stamp, words in lines for word in words) + " "
    errors = []
    section = ""
    for number, line in enumerate(text.splitlines(), 1):
        if line.startswith("#") or (line.startswith("**") and line.rstrip().endswith("**")):
            section = line.lower()
            continue
        bullet = re.match(r"^\s*([-*]|\d+[.)])\s+", line)
        minutes = [sek_groups(item) for item in MIN.findall(line)]
        if bullet and any(key in section for key in RAZDELY_S_MINUTOY) and not minutes:
            errors.append(f"стр. {number}: пункт без минуты")
        for stamp in minutes:
            if stamp > end + 5:
                errors.append(f"стр. {number}: минута дальше конца записи")
        for quote in re.findall(r"«([^«»]{8,})»", line):
            words = norm(quote)
            if 2 <= len(words) <= 3:
                if " " + " ".join(words) + " " not in whole:
                    errors.append(f"стр. {number}: короткая цитата не найдена")
                continue
            if len(words) < 4:
                continue
            window = []
            for stamp, line_words in lines:
                if not minutes or any(abs(stamp - item) <= 90 for item in minutes):
                    window.extend(line_words)
            blob = " " + " ".join(window) + " "
            if " " + " ".join(words) + " " not in blob:
                errors.append(f"стр. {number}: цитата не найдена рядом с минутой")
    return errors


def view() -> dict:
    with _lock:
        if _state["status"] == "idle":
            _load()
        return _public_state()


def open_cabinet(url: str) -> dict:
    target = clean_url(url)
    if not target:
        raise ValueError("Нужна обычная ссылка на кабинет.")
    if dangerous(target):
        raise ValueError("Этот адрес не открываю: там оплата, выход или удаление.")
    try:
        _page_list(PORT)
        alive = True
    except OSError:
        alive = False
    if not alive:
        opened = open_course(target)
        if opened.get("status") != "completed":
            _remember(status="failed", summary=opened.get("summary") or "Окно не открылось.", lessons=[], offers=[])
            return view()
        if not _wait_port():
            _remember(status="failed", summary="Окно браузера не ответило.", lessons=[], offers=[])
            return view()
    else:
        session = _attach(PORT)
        try:
            _goto(session, PORT, target)
        finally:
            session.close()
    _remember(
        status="login",
        summary="Окно открыто. Войди сам и нажми «Я вошёл». Пароль я не вижу и не храню.",
        lessons=[],
        offers=[],
    )
    return view()


def entered() -> dict:
    global _thread
    with _lock:
        if _thread is not None and _thread.is_alive():
            return view_locked()
    try:
        session = _attach(PORT)
    except (OSError, IndexError, RuntimeError):
        _remember(status="failed", summary="Сначала нажми «Пройти курс» и дождись окна.", lessons=[], offers=[])
        return view()
    try:
        snap = _metadata(session)
    finally:
        session.close()
    if not snap:
        _remember(status="failed", summary="Страница кабинета не прочиталась.", lessons=[], offers=[])
        return view()
    if snap.get("locked"):
        _remember(status="login", summary="На экране ещё вход. Войди сам и снова нажми «Я вошёл».", lessons=[], offers=[])
        return view()
    _pause.clear()
    _remember(status="working", summary="Собираю опись и смотрю уроки.", lessons=[], offers=[])
    _thread = threading.Thread(target=_walk, name="uchenik-kurs", daemon=True)
    _thread.start()
    return view()


def set_pause(paused: bool) -> dict:
    if paused:
        _pause.set()
        with _lock:
            if _state["status"] == "working":
                _state["summary"] = "Пауза. Нажми «Дальше», когда можно продолжать."
                _state["status"] = "paused"
                _save()
    else:
        _pause.clear()
        with _lock:
            if _state["status"] == "paused":
                _state["status"] = "working"
                _state["summary"] = "Снова смотрю уроки."
                _save()
    return view()


def adopt(offer_id: str) -> dict:
    """Старая кнопка «Внедрять» больше не пишет файл в папку Ученика."""
    del offer_id
    with _lock:
        _state["summary"] = "В папку Ученика ничего не записано. Кому добавить метод — в разделе «Развитие», и только после подтверждения."
        _save()
        return view_locked()


def drop(offer_id: str) -> dict:
    with _lock:
        offer = next((item for item in _state["offers"] if item.get("id") == offer_id), None)
        if offer is None:
            raise ValueError("Такого предложения нет.")
        offer["state"] = "off"
        _save()
        return view_locked()


def view_locked() -> dict:
    return _public_state()


def _public_state() -> dict:
    return {
        "status": _state["status"],
        "summary": _state["summary"],
        "lessons": list(_state["lessons"]),
        "offers": list(_state["offers"]),
        "schools": list((_state.get("schools") or {}).keys()),
        "coverage": dict(_state.get("coverage") or {}),
        "written": False,
    }


class _Page:
    """Уже открытое окно школы. Видео отсюда не скачивается."""

    def __init__(self, session):
        self.session = session
        self.gotos: list[str] = []
        self.expected_url: str | None = None

    def metadata(self) -> dict | None:
        metadata = _metadata(self.session)
        self.expected_url = str(metadata.get("url") or "") if metadata else None
        return metadata

    def goto(self, url: str) -> None:
        while _pause.is_set():
            time.sleep(0.2)
        if dangerous(url):
            raise RuntimeError("Этот адрес не открываю: там оплата, выход или удаление.")
        self.gotos.append(url)
        self.expected_url = None
        self.session = _goto(self.session, PORT, url)

    def snap(self) -> dict | None:
        # Смена страницы между metadata и evaluate не даёт прочитать новый документ.
        if not self.expected_url:
            return None
        return _snap(self.session, expected_url=self.expected_url)

    def player(self) -> dict:
        try:
            value = self.session.evaluate(_PLAYER)
        except (OSError, RuntimeError, ValueError, TimeoutError):
            return {"present": False}
        return value if isinstance(value, dict) else {"present": False}


def _walk() -> None:
    session = None
    try:
        session = _attach(PORT)
        page = _Page(session)
        first = page.metadata()
        if not first or first.get("locked"):
            _remember(status="login", summary="Вход ещё на экране. Войди сам и нажми «Я вошёл».", lessons=[], offers=[])
            return
        origin = clean_url(str(first.get("url") or ""))
        from uchenik.store import connect

        db = connect()
        try:
            rights = rights_for(db, origin)
            if not rights or "read" not in rights.get("effects", []):
                _remember(status="blocked", summary="Нужно действующее разрешение читать этот источник. Ссылки уроков и медиа не собирались.", lessons=[], offers=[])
                return
            first = page.snap() or {}
            rights = rights_for(db, origin)
            if not rights or "read" not in rights.get("effects", []) or clean_url(str(first.get("url") or "")) != origin:
                _remember(status="blocked", summary="Источник или разрешение изменились. Опись не сохраняется.", lessons=[], offers=[])
                return
            schools = _state.get("schools") or {}
            previous = (schools.get(origin) or {}).get("lessons") or []
            result = walk(page, rights, first.get("anchors") or [], previous=previous,
                          rights_reader=lambda lesson_id: rights_for(db, origin, lesson_id=lesson_id))
            save_lessons(db, origin or "school", result["lessons"])
            db.commit()
        finally:
            db.close()
        schools = dict(_state.get("schools") or {})
        schools[origin or "school"] = {"status": result["status"], "summary": result["summary"], "lessons": result["lessons"]}
        _remember(
            status=result["status"],
            summary=result["summary"],
            lessons=result["lessons"],
            offers=[],
            schools=schools,
            coverage=result["coverage"],
        )
    except Exception as exc:
        _remember(status="failed", summary=stop_reason(exc), lessons=[], offers=[])
    finally:
        if session is not None:
            # Окно и его вкладки принадлежат ученику. Отсоединяем только наш
            # Playwright/CDP-сеанс, как в browser.read_course; Browser.close запрещён.
            try:
                session.close()
            except Exception:
                pass


_PLAYER = r"""
(() => {
  const node = document.querySelector("video, audio");
  if (!node) return {present: false};
  const ranges = [];
  try {
    for (let i = 0; i < node.played.length; i++) ranges.push([node.played.start(i), node.played.end(i)]);
  } catch (error) {}
  return {
    present: true,
    current: node.currentTime || 0,
    duration: Number.isFinite(node.duration) ? node.duration : null,
    paused: !!node.paused,
    ranges
  };
})()
"""


_SNAP = r"""
(() => {
  const root = document.querySelector("article, main, [role=main]") || document.body;
  const box = root.cloneNode(true);
  box.querySelectorAll("script,style,noscript,input").forEach((node) => node.remove());
  const anchors = [...document.querySelectorAll("a[href]")].slice(0, 400).map((node) => ({
    href: node.href,
    text: (node.innerText || "").replace(/\s+/g, " ").trim().slice(0, 180),
    download: node.hasAttribute("download")
  }));
  const videos = [...document.querySelectorAll("video")].map((node) => node.currentSrc || node.src || "").filter(Boolean);
  document.querySelectorAll("video source").forEach((node) => { if (node.src) videos.push(node.src); });
  const iframes = [...document.querySelectorAll("iframe")].map((node) => node.src || "").filter((src) => /kinescope|m3u8|mp4/i.test(src));
  const net = performance.getEntriesByType("resource").map((item) => item.name).filter((name) => /\.mp4|\.m3u8|kinescope/i.test(name));
  return {
    title: (document.title || "").slice(0, 180),
    url: location.href,
    locked: !!document.querySelector("input[type=password]"),
    anchors, videos, iframes, net
  };
})()
"""


def _metadata(session) -> dict | None:
    try:
        value = session.evaluate("(() => ({title: document.title.slice(0,180), url: location.href, locked: !!document.querySelector('input[type=password]')}))()")
    except (OSError, RuntimeError, ValueError, TimeoutError):
        return None
    return value if isinstance(value, dict) else None


def _snap(session, *, expected_url: str) -> dict | None:
    # Проверка и извлечение в одной синхронной JS-задаче; содержимое иной страницы не возвращается.
    expression = "(() => { if (location.href !== " + json.dumps(expected_url) + ") return null; return " + _SNAP.strip() + "; })()"
    try:
        value = session.evaluate(expression)
    except (OSError, RuntimeError, ValueError, TimeoutError):
        return None
    return value if isinstance(value, dict) else None


def _wait_if_paused() -> None:
    while _pause.is_set():
        time.sleep(0.4)


def _wait_port() -> bool:
    for _ in range(40):
        try:
            _page_list(PORT)
            return True
        except OSError:
            time.sleep(0.25)
    return False


def _remember(status: str, summary: str, lessons: list, offers: list, schools: dict | None = None, coverage: dict | None = None) -> None:
    with _lock:
        _state["status"] = status
        _state["summary"] = summary
        _state["lessons"] = lessons
        _state["offers"] = offers
        if schools is not None:
            _state["schools"] = schools
        if coverage is not None:
            _state["coverage"] = coverage
        _save()


def _save() -> None:
    path = data_dir() / "kurs" / "state.json"
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(
        json.dumps(
            {
                "status": _state["status"],
                "summary": _state["summary"],
                "lessons": _state["lessons"],
                "offers": _state["offers"],
                "schools": _state.get("schools") or {},
                "coverage": _state.get("coverage") or {},
            },
            ensure_ascii=False,
        ),
        encoding="utf-8",
    )


def _load() -> None:
    path = data_dir() / "kurs" / "state.json"
    if not path.is_file() or path.is_symlink():
        return
    try:
        found = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return
    if not isinstance(found, dict):
        return
    _state["status"] = str(found.get("status") or "idle")
    _state["summary"] = str(found.get("summary") or "")
    _state["lessons"] = found.get("lessons") if isinstance(found.get("lessons"), list) else []
    _state["offers"] = found.get("offers") if isinstance(found.get("offers"), list) else []
    _state["schools"] = found.get("schools") if isinstance(found.get("schools"), dict) else {}
    _state["coverage"] = found.get("coverage") if isinstance(found.get("coverage"), dict) else {"status": _state["status"], "known": 0, "unknown": 0}
