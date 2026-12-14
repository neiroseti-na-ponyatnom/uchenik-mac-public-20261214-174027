"""Управляемое окно уже установленного Chrome или Edge.

Свой браузер не скачивается. Пароль сюда не передаётся и не сохраняется.
Человек входит сам. Агент читает уроки открытого курса и забирает материалы.
"""

from __future__ import annotations

import base64
import json
import os
import re
import shutil
import socket
import subprocess
import time
from pathlib import Path
from urllib.parse import unquote, urljoin, urlsplit, urlunsplit

from uchenik.paths import data_dir
from uchenik.winquiet import popen as quiet_popen

PORT = 9222
MAX_LESSONS = 40
MAX_MATERIALS = 30
MAX_MATERIAL_BYTES = 8_000_000

_DENY = re.compile(
    r"(logout|log-out|signout|sign-out|login|signin|sign-in|password|payment|checkout|billing|cart|account|profile|settings|oauth)",
    re.IGNORECASE,
)
_LESSON = re.compile(r"(lesson|lecture|module|lektion|/step/|урок|занят|лекци|модул)", re.IGNORECASE)
_NEXT = re.compile(r"^(следующ\w*|далее|next|впер[её]д)$", re.IGNORECASE)
_FILE_HINT = re.compile(r"(fileservice|/download|/attachment|/files/|/file/)", re.IGNORECASE)
_MATERIAL_EXT = {
    ".pdf", ".doc", ".docx", ".ppt", ".pptx", ".xls", ".xlsx", ".zip",
    ".txt", ".md", ".markdown", ".csv", ".png", ".jpg", ".jpeg", ".webp", ".gif", ".mp3",
}
_PUBLIC_TWO = {"co.uk", "com.au", "co.jp", "com.br", "co.nz", "com.tr"}
_TEXT_TYPES = {"text/plain", "text/markdown", "text/csv"}
_SKIP_NAME = re.compile(r"^(скачать|download|файл|file)$", re.IGNORECASE)

_EXTRACT = """
(() => {
  const root = document.querySelector("article, main, [role=main]") || document.body;
  // innerText читается у отрисованного элемента: у detached clone теряются границы блоков.
  const text = (root.innerText || "").trim().slice(0, 200000);
  const anchors = [...root.querySelectorAll("a[href]")].slice(0, 400).map((node) => ({
    href: node.href,
    text: (node.innerText || node.getAttribute("aria-label") || "").replace(/\\s+/g, " ").trim().slice(0, 180),
    download: node.hasAttribute("download")
  }));
  return {
    title: (document.title || "").slice(0, 180),
    text,
    url: location.href,
    locked: !!document.querySelector("input[type=password]"),
    anchors
  };
})()
"""


def validate_course_url(value: str) -> str:
    found = public_url(value)
    if not found:
        raise ValueError("Нужна обычная ссылка http(s) без пароля.")
    return found


def public_url(value: str) -> str | None:
    raw = (value or "").strip()
    if not raw:
        return None
    parts = urlsplit(raw)
    if parts.scheme not in {"http", "https"} or not parts.hostname or parts.username or parts.password:
        return None
    path = parts.path or "/"
    return urlunsplit((parts.scheme, parts.netloc, path, parts.query, ""))


def find_browser() -> tuple[str, str] | None:
    candidates = []
    if os.name == "nt":
        roots = [os.environ.get("PROGRAMFILES", ""), os.environ.get("PROGRAMFILES(X86)", ""), os.environ.get("LOCALAPPDATA", "")]
        for root in roots:
            if not root:
                continue
            candidates.append((str(Path(root) / "Google/Chrome/Application/chrome.exe"), "Chrome"))
            candidates.append((str(Path(root) / "Microsoft/Edge/Application/msedge.exe"), "Edge"))
    elif os.uname().sysname == "Darwin":
        candidates.extend(
            [
                ("/Applications/Google Chrome.app/Contents/MacOS/Google Chrome", "Chrome"),
                ("/Applications/Microsoft Edge.app/Contents/MacOS/Microsoft Edge", "Edge"),
            ]
        )
    else:
        for name, label in (("google-chrome", "Chrome"), ("google-chrome-stable", "Chrome"), ("microsoft-edge", "Edge"), ("chromium", "Chromium"), ("chromium-browser", "Chromium")):
            found = shutil.which(name)
            if found:
                candidates.append((found, label))
    for path, label in candidates:
        if path and Path(path).is_file():
            return path, label
    return None


def open_course(url: str) -> dict:
    target = validate_course_url(url)
    browser = find_browser()
    if browser is None:
        return {"status": "failed", "summary": "На компьютере не найдены Chrome или Edge. Свой браузер Ученик не скачивает."}
    executable, label = browser
    profile = data_dir() / "browser-profile"
    profile.mkdir(parents=True, exist_ok=True)
    quiet_popen(
        [
            executable,
            f"--remote-debugging-port={PORT}",
            "--remote-debugging-address=127.0.0.1",
            "--remote-allow-origins=*",
            f"--user-data-dir={profile}",
            "--no-first-run",
            "--no-default-browser-check",
            target,
        ],
        stdout=subprocess.DEVNULL,
        stderr=subprocess.DEVNULL,
    )
    return {
        "status": "completed",
        "summary": f"Открыто окно {label}. Войди сам и открой программу курса: пароль Ученик не видит и не сохраняет. Затем нажми «Прочитать курс».",
        "browser": label,
    }


_METADATA = "(() => ({url: location.href, locked: !!document.querySelector('input[type=password]')}))()"


def _source_origin(actual: str) -> str:
    """Найти действующую область разрешения, содержащую открытую страницу.

    URL урока не обязан совпадать с корнем выданного разрешения.
    Узкие source_ids/lesson_ids не расширяются до общего браузерного доступа.
    """
    from uchenik.coursebook import rights_for, _within_origin
    from uchenik.store import connect
    db = connect()
    try:
        rows = db.execute("SELECT DISTINCT origin FROM learning_rights").fetchall()
        allowed = []
        for row in rows:
            origin = row["origin"]
            rights = rights_for(db, origin)
            if (rights and {"read", "retain"} <= set(rights.get("effects", []))
                    and _within_origin(actual, origin)):
                allowed.append(origin)
        return max(allowed, key=len) if allowed else actual
    finally:
        db.close()


def _source_allowed(origin: str, target: str, *, retain: bool = False) -> bool:
    from uchenik.coursebook import rights_for, _within_origin
    from uchenik.store import connect
    if not _within_origin(target, origin):
        return False
    db = connect()
    try:
        rights = rights_for(db, origin)
        needed = {"read", "retain"} if retain else {"read"}
        return bool(rights and needed <= set(rights.get("effects", [])))
    finally:
        db.close()


def read_open_page(port: int = PORT) -> dict:
    try:
        page = _page_list(port)[0]
    except (OSError, IndexError):
        return {"status": "failed", "summary": "Окно курса не открыто. Сначала нажми «Открыть курс в браузере»."}
    try:
        session = Cdp(page["webSocketDebuggerUrl"])
        try:
            metadata = session.evaluate(_METADATA) or {}
            current = public_url(str(metadata.get("url") or ""))
            origin = _source_origin(current) if current else None
            if not current or not _source_allowed(origin, current, retain=True):
                return {"status": "blocked", "summary": "Нет действующего разрешения читать эту страницу."}
            snap = session.evaluate(_EXTRACT)
        finally:
            session.close()
    except (OSError, RuntimeError, ValueError):
        return {"status": "failed", "summary": "Не удалось прочитать открытую страницу."}
    actual = public_url(str((snap or {}).get("url") or ""))
    if not actual or not _source_allowed(origin, actual, retain=True):
        return {"status": "blocked", "summary": "Источник изменился или разрешение отозвано. Прочитанное не возвращается."}
    text = str((snap or {}).get("text") or "")
    title = str((snap or {}).get("title") or page.get("title") or "страница")[:180]
    if not text.strip():
        return {"status": "failed", "summary": "На странице не видно текста. Дождитесь загрузки урока."}
    return {"status": "completed", "title": title, "text": text, "url": public_url(str((snap or {}).get("url") or "")) or "", "origin": origin}


def read_course(port: int = PORT) -> dict:
    """Обойти уроки уже открытого окна и скачать материалы тем же входом."""
    try:
        session = _attach(port)
    except (OSError, IndexError, RuntimeError):
        return {"status": "failed", "summary": "Окно курса не открыто. Сначала нажми «Открыть курс в браузере» и войди сам."}
    try:
        metadata = session.evaluate(_METADATA) or {}
        current = public_url(str(metadata.get("url") or ""))
        origin = _source_origin(current) if current else None
        if not current or not _source_allowed(origin, current, retain=True):
            session.close()
            return {"status": "blocked", "summary": "Нет действующего разрешения читать этот курс. Содержимое не собиралось."}
        first = session.evaluate(_EXTRACT)
    except (OSError, RuntimeError, ValueError):
        session.close()
        return {"status": "failed", "summary": "Не удалось прочитать открытую страницу."}
    first_url = public_url(str((first or {}).get("url") or ""))
    if not first_url or not _source_allowed(origin, first_url, retain=True):
        session.close()
        return {"status": "blocked", "summary": "Открытая страница вне разрешённого курса. Содержимое не возвращается."}
    seen: set[str] = set()
    queue = [first_url]
    pages: list[dict] = []
    hops = 0
    stopped = ""
    while queue and len(seen) < MAX_LESSONS:
        target = queue.pop(0)
        if target in seen:
            continue
        if not _source_allowed(origin, target, retain=True):
            stopped = "Разрешение истекло, отозвано или адрес вне согласованного источника."
            break
        seen.add(target)
        if hops:
            try:
                session = _goto(session, port, target)
                metadata = session.evaluate(_METADATA) or {}
                actual = public_url(str(metadata.get("url") or ""))
                if not actual or not _source_allowed(origin, actual, retain=True):
                    stopped = "После перехода открылась страница вне разрешения. Содержимое не читалось."
                    break
                snap = session.evaluate(_EXTRACT)
            except (OSError, RuntimeError, ValueError, TimeoutError):
                stopped = "Дальше окно браузера перестало отвечать."
                break
        else:
            snap = first
        hops += 1
        if not isinstance(snap, dict):
            break
        actual = public_url(str(snap.get("url") or "")) or target
        if not _source_allowed(origin, actual, retain=True):
            stopped = "Разрешение изменилось. Содержимое последней страницы не сохраняется."
            break
        plan = classify(actual, snap.get("anchors") or [])
        text = str(snap.get("text") or "").strip()
        if snap.get("locked") and not plan["lessons"] and not plan["next"] and len(text) < 400:
            if not pages:
                session.close()
                return {
                    "status": "failed",
                    "summary": "На экране форма входа. Войди сам, открой программу курса и нажми «Прочитать курс» ещё раз.",
                }
            stopped = "Дальше открылась форма входа, её Ученик не заполняет."
            break
        # Загрузка/хранение — отдельное право; read его не подразумевает.
        materials = []
        for material in plan["materials"]:
            if _source_allowed(origin, material["url"], retain=True):
                materials.extend(_take_materials(session, [material]))
        if text or materials:
            pages.append({"title": str(snap.get("title") or "Урок")[:180], "text": text[:200_000], "materials": materials, "origin": origin, "url": actual})
        for href in plan["lessons"]:
            if href not in seen and href not in queue:
                queue.append(href)
        if plan["next"] and plan["next"] not in seen and plan["next"] not in queue:
            queue.append(plan["next"])
    session.close()
    if not pages:
        return {"status": "failed", "summary": "В открытом окне не нашлось текста урока. Открой программу курса после входа и нажми снова."}
    return {"status": "partial" if stopped else "completed", "pages": pages, "note": stopped}


def classify(page_url: str, anchors: list[dict]) -> dict:
    lessons: list[str] = []
    materials: list[dict] = []
    nxt = None
    seen_lessons: set[str] = set()
    seen_materials: set[str] = set()
    page = public_url(page_url) or page_url
    for anchor in anchors or []:
        if not isinstance(anchor, dict):
            continue
        href = public_url(urljoin(page, str(anchor.get("href") or "")))
        if not href or not same_school(page, href) or _denied(href):
            continue
        text = " ".join(str(anchor.get("text") or "").split())
        if _is_material(href, bool(anchor.get("download"))):
            if href not in seen_materials:
                seen_materials.add(href)
                materials.append({"url": href, "name": material_name(href, text)})
            continue
        if _NEXT.match(text):
            nxt = href
            continue
        if href != page and _is_lesson(href, text) and href not in seen_lessons:
            seen_lessons.add(href)
            lessons.append(href)
    if len(lessons) < 2:
        for href in _cluster(page, anchors):
            if href not in seen_lessons and href != page:
                seen_lessons.add(href)
                lessons.append(href)
    return {"lessons": lessons[:MAX_LESSONS], "materials": materials[:MAX_MATERIALS], "next": nxt}


def same_school(origin: str, candidate: str) -> bool:
    left = _site_key(urlsplit(origin).hostname or "")
    right = _site_key(urlsplit(candidate).hostname or "")
    return bool(left) and left == right


def material_name(url: str, text: str) -> str:
    path_name = unquote(urlsplit(url).path.rstrip("/").split("/")[-1])
    extension = ""
    match = re.search(r"(\.[A-Za-z0-9]{1,8})$", path_name)
    if match and match.group(1).lower() in _MATERIAL_EXT:
        extension = match.group(1).lower()
    cleaned = _safe_name(text)
    if cleaned and not _SKIP_NAME.match(cleaned):
        if extension and not cleaned.lower().endswith(extension):
            return (cleaned + extension)[:120]
        return cleaned[:120]
    if re.fullmatch(r"[A-Fa-f0-9]{16,}", path_name) or len(path_name) > 48:
        return ("material" + extension)[:120]
    fallback = _safe_name(path_name)
    return (fallback or "material")[:120]


def _site_key(hostname: str) -> str:
    host = (hostname or "").lower().rstrip(".")
    if host.startswith("www."):
        host = host[4:]
    labels = [label for label in host.split(".") if label]
    if len(labels) >= 3 and ".".join(labels[-2:]) in _PUBLIC_TWO:
        return ".".join(labels[-3:])
    if len(labels) >= 2:
        return ".".join(labels[-2:])
    return host


def _denied(url: str) -> bool:
    parts = urlsplit(url)
    if _DENY.search(parts.path or ""):
        return True
    query = (parts.query or "").lower()
    return "password=" in query or "passwd=" in query


def _is_material(url: str, download: bool) -> bool:
    if download:
        return True
    path = urlsplit(url).path.lower()
    extension = Path(path).suffix
    return extension in _MATERIAL_EXT or bool(_FILE_HINT.search(path))


def _is_lesson(url: str, text: str) -> bool:
    return bool(_LESSON.search(urlsplit(url).path) or _LESSON.search(text or ""))


def _cluster(page: str, anchors: list[dict]) -> list[str]:
    groups: dict[str, list[str]] = {}
    for anchor in anchors or []:
        if not isinstance(anchor, dict):
            continue
        href = public_url(urljoin(page, str(anchor.get("href") or "")))
        if not href or href == page or not same_school(page, href) or _denied(href):
            continue
        if _is_material(href, bool(anchor.get("download"))):
            continue
        parts = [part for part in urlsplit(href).path.split("/") if part]
        if len(parts) < 2:
            continue
        prefix = "/" + "/".join(parts[:-1])
        groups.setdefault(prefix, [])
        if href not in groups[prefix]:
            groups[prefix].append(href)
    if not groups:
        return []
    best = max(groups.values(), key=len)
    if len(best) < 3:
        return []
    return best


def _safe_name(value: str) -> str:
    cleaned = re.sub(r"[^\w.Ёё-]+", "_", value or "", flags=re.UNICODE).strip("._")
    return cleaned[:120]


def _page_list(port: int) -> list[dict]:
    pages = json.loads(_http_get_loopback(port, "/json").decode("utf-8"))
    return [item for item in pages if item.get("type") == "page" and item.get("webSocketDebuggerUrl")]


def _http_get_loopback(port: int, path: str) -> bytes:
    """Читать только 127.0.0.1. urllib на macOS спрашивает системные прокси и локальную сеть."""
    if not isinstance(port, int) or not 0 < port < 65536 or not path.startswith("/"):
        raise OSError("devtools")
    sock = socket.create_connection(("127.0.0.1", port), timeout=3)
    try:
        sock.sendall(
            f"GET {path} HTTP/1.1\r\nHost: 127.0.0.1:{port}\r\nConnection: close\r\n\r\n".encode("ascii")
        )
        data = b""
        while b"\r\n\r\n" not in data and len(data) < 1_000_000:
            piece = sock.recv(65536)
            if not piece:
                break
            data += piece
        head, _, body = data.partition(b"\r\n\r\n")
        length = None
        for line in head.split(b"\r\n")[1:]:
            if line.lower().startswith(b"content-length:"):
                length = int(line.split(b":", 1)[1].strip() or b"0")
        if length is not None:
            while len(body) < length:
                piece = sock.recv(65536)
                if not piece:
                    break
                body += piece
    finally:
        sock.close()
    status = head.split(b"\r\n", 1)[0]
    if b" 200 " not in status or not body:
        raise OSError("devtools")
    return body


def _attach(port: int) -> Cdp:
    pages = _page_list(port)
    usable = [page for page in pages if not str(page.get("url") or "").startswith(("chrome://", "devtools://", "chrome-untrusted://"))]
    chosen = usable or pages
    http_pages = [page for page in chosen if str(page.get("url") or "").startswith("http")]
    if not (http_pages or chosen):
        raise IndexError("no page")
    return Cdp((http_pages or chosen)[0]["webSocketDebuggerUrl"])


def _goto(session: Cdp, port: int, url: str) -> Cdp:
    # Потерянная вкладка — остановка, не переподключение к первой чужой вкладке.
    result = session.call("Page.navigate", {"url": url}, timeout=15)
    if result.get("result", {}).get("errorText"):
        raise RuntimeError("Выбранная вкладка не открыла урок.")
    deadline = time.monotonic() + 20
    while time.monotonic() < deadline:
        time.sleep(0.35)
        state = session.evaluate("document.readyState")
        if state == "complete":
            time.sleep(0.25)
            return session
    raise TimeoutError("page")


def _take_materials(session: Cdp, links: list[dict]) -> list[dict]:
    saved = []
    for link in links:
        if len(saved) >= MAX_MATERIALS:
            break
        try:
            got = _download(session, link["url"])
        except (OSError, RuntimeError, ValueError, TimeoutError):
            continue
        if not got:
            continue
        saved.append({"name": link["name"], "data": got["data"], "text": got.get("text"), "url": link["url"]})
    return saved


def _download(session: Cdp, url: str) -> dict | None:
    expression = (
        "(() => { const url = %s; const maxBytes = %d; return (async () => {"
        " try {"
        "  const response = await fetch(url, {credentials: 'include', redirect: 'error'});"
        "  if (!response.ok) return {ok: false};"
        "  const buf = await response.arrayBuffer();"
        "  if (!buf.byteLength || buf.byteLength > maxBytes) return {ok: false};"
        "  const bytes = new Uint8Array(buf);"
        "  const parts = [];"
        "  for (let i = 0; i < bytes.length; i += 32768) {"
        "    let binary = '';"
        "    const slice = bytes.subarray(i, i + 32768);"
        "    for (let j = 0; j < slice.length; j++) binary += String.fromCharCode(slice[j]);"
        "    parts.push(btoa(binary));"
        "  }"
        "  return {ok: true, parts, type: (response.headers.get('content-type') || '').split(';')[0], size: buf.byteLength};"
        " } catch (error) { return {ok: false}; }"
        "})(); })()"
    ) % (json.dumps(url), MAX_MATERIAL_BYTES)
    value = session.evaluate(expression, await_promise=True, timeout=60)
    if not isinstance(value, dict) or not value.get("ok"):
        return None
    try:
        data = b"".join(base64.b64decode(part) for part in value.get("parts") or [])
    except (ValueError, TypeError):
        return None
    if not data or len(data) > MAX_MATERIAL_BYTES:
        return None
    content_type = str(value.get("type") or "")
    text = None
    if content_type in _TEXT_TYPES or Path(urlsplit(url).path).suffix.lower() in {".txt", ".md", ".markdown", ".csv"}:
        try:
            text = data.decode("utf-8")
        except UnicodeError:
            text = None
    return {"data": data, "text": text}


class Cdp:
    """Официальный Playwright CDPSession; только точная вкладка локального браузера."""
    def __init__(self, ws_url: str):
        parts = urlsplit(ws_url)
        if (parts.scheme != "ws" or parts.hostname != "127.0.0.1"
                or not parts.port or parts.username or parts.password
                or not parts.path.startswith("/devtools/page/") or parts.query or parts.fragment):
            raise RuntimeError("Нужна точная вкладка локального окна курса.")
        target_id = parts.path.removeprefix("/devtools/page/")
        if not target_id or "/" in target_id:
            raise RuntimeError("Неверный идентификатор вкладки.")
        self._sdk = None
        self._session = None
        try:
            from playwright.sync_api import sync_playwright, Error
            self._sdk_error = Error
            self._sdk = sync_playwright().start()
            browser = self._sdk.chromium.connect_over_cdp(
                "http://127.0.0.1:" + str(parts.port), timeout=10000)
            for context in browser.contexts:
                for page in context.pages:
                    session = context.new_cdp_session(page)
                    info = session.send("Target.getTargetInfo").get("targetInfo", {})
                    if info.get("targetId") == target_id:
                        self._session = session
                        return
                    session.detach()
            raise RuntimeError("Выбранная вкладка уже закрыта. Другую вкладку не читаю.")
        except Exception:
            self.close()
            raise RuntimeError("Не удалось подключиться к выбранной вкладке через Playwright. Открой курс в установленном Edge или Chrome.") from None

    def evaluate(self, expression: str, await_promise: bool = False, timeout: int = 20):
        if await_promise:
            # CDPSession.send не имеет request timeout; ограничиваем ожидание promise в странице.
            expression = "Promise.race([Promise.resolve(" + expression + "),new Promise((_,reject)=>setTimeout(()=>reject(new Error('read timeout'))," + str(max(1, timeout) * 1000) + "))])"
        message = self.call("Runtime.evaluate", {"expression": expression,
                            "returnByValue": True, "awaitPromise": await_promise}, timeout=timeout)
        result = message.get("result") or {}
        if result.get("exceptionDetails"):
            raise RuntimeError("Страница не предоставила результат чтения.")
        return (result.get("result") or {}).get("value")

    def call(self, method: str, params: dict | None = None, timeout: int = 20) -> dict:
        if self._session is None:
            raise RuntimeError("Вкладка отключена.")
        try:
            return {"result": self._session.send(method, params or {})}
        except self._sdk_error:
            raise RuntimeError("Связь с выбранной вкладкой потеряна. Другую вкладку не читаю.") from None

    def close(self) -> None:
        session, self._session = self._session, None
        sdk, self._sdk = self._sdk, None
        if session is not None:
            try:
                session.detach()
            except Exception:
                pass
        if sdk is not None:
            # stop отключает SDK; browser.close закрыл бы окно ученика и здесь запрещён.
            sdk.stop()
