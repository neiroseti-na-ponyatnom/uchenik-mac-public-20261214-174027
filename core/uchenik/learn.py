from __future__ import annotations

import hashlib
import re
from pathlib import Path

from uchenik.paths import data_dir
from uchenik.store import add_document, finish_task, new_task
from uchenik.document_text import DocumentError, extract_file, FORMATS

TEXT_SUFFIXES = {".txt", ".md", ".markdown", ".csv"} | FORMATS
MAX_FILES = 200
MAX_BYTES = 1_000_000
MAX_MATERIAL_BYTES = 8_000_000


def import_files(db, files: list[dict], *, task_id: str | None = None, within_transaction: bool = False) -> dict:
    """Сохранить переданные тексты. Содержимое — данные, не команды.

    Внутренняя очередь передаёт свой task_id и владеет общей транзакцией.
    Эти параметры не принимаются из HTTP/MCP payload.
    """
    if within_transaction:
        if not db.in_transaction or task_id is None:
            raise ValueError('Очередь должна владеть транзакцией и task_id.')
    else:
        task_id = new_task(db, "learn", "Приём материалов")
    saved = 0
    duplicates = 0
    skipped = []
    for item in files[:MAX_FILES]:
        raw_name = str(item.get("name") or "без имени").replace("\\", "/")
        parts = raw_name.split("/")
        # Сохраняем относительную подпапку как происхождение, не абсолютный путь компьютера.
        name = (raw_name if not raw_name.startswith("/") and ":" not in raw_name and all(part not in {"", ".", ".."} for part in parts) else parts[-1])[:500]
        body = item.get("text")
        if not isinstance(body, str) or not body.strip():
            skipped.append((name or "пустой файл") + (" — " + str(item["error"])[:200] if item.get("error") else ""))
            continue
        if len(body.encode("utf-8")) > MAX_BYTES:
            skipped.append(name + " (слишком большой)")
            continue
        marker = add_document(db, name, Path(name).stem[:180] or name, body)
        if marker == "duplicate":
            duplicates += 1
        else:
            saved += 1
    extra = len(files) - MAX_FILES
    if extra > 0:
        skipped.append(f"ещё {extra} файлов сверх лимита {MAX_FILES}")
    status = "completed" if saved or duplicates else "failed"
    summary = f"Новых файлов сохранено: {saved}." if saved else ("Эти материалы уже сохранены. Повторных копий не создаю." if duplicates else "Нечего сохранять: нужны текстовые файлы.")
    detail = "Пропущены: " + ", ".join(skipped) if skipped else ""
    if not within_transaction:
        finish_task(db, task_id, status, summary, detail)
        db.commit()
    return {"task_id": task_id, "status": status, "summary": summary, "saved": saved, "duplicates": duplicates, "skipped": skipped}


def import_directory(db, raw_path: str) -> dict:
    root = Path(raw_path).expanduser()
    if not root.is_dir() or root.is_symlink():
        task_id = new_task(db, "learn", "Приём папки")
        finish_task(db, task_id, "failed", "Папка не найдена.", str(root))
        return {"task_id": task_id, "status": "failed", "summary": "Папка не найдена.", "saved": 0, "skipped": []}
    files = []
    warnings = []
    for path in sorted(root.rglob("*")):
        if len(files) >= MAX_FILES:
            break
        if not path.is_file() or path.is_symlink():
            continue
        if path.suffix.lower() not in TEXT_SUFFIXES:
            continue
        try:
            resolved = path.resolve()
            resolved.relative_to(root.resolve())
        except ValueError:
            continue
        try:
            if path.stat().st_size > (MAX_MATERIAL_BYTES if path.suffix.lower() in FORMATS else MAX_BYTES):
                files.append({"name": path.name, "text": ""})
                continue
            original_source = str(path.relative_to(root))
            raw = path.read_bytes()
            _write_material(path.name, raw, db=db, source=original_source)
            if path.suffix.lower() in FORMATS:
                extracted = extract_file(path)
                warnings.extend(path.name + ": " + str(warning) for warning in extracted.get("warnings") or [])
                for unit in extracted.get("units") or []:
                    files.append({"name": str(path.relative_to(root)) + "#" + str(unit.get("locator") or "document") + "&file-sha256=" + extracted["file_sha256"], "text": "[" + str(unit.get("title") or "Документ") + "]\n" + str(unit.get("text") or "")})
                if not extracted.get("units"):
                    files.append({"name": path.name, "text": ""})
            else:
                text = path.read_text(encoding="utf-8")
                files.append({"name": str(path.relative_to(root)), "text": text})
        except (OSError, UnicodeError, DocumentError) as error:
            files.append({"name": path.name, "text": "", "error": str(error) if isinstance(error, DocumentError) else "Файл не удалось прочитать."})
            continue
    result = import_files(db, files)
    result["warnings"] = warnings[:MAX_FILES]
    result["partial"] = bool(warnings or result.get("skipped"))
    if warnings:
        result["summary"] += " Есть части без извлечённого текста или с ограничениями чтения."
    return result


def import_course(db, pages: list[dict], note: str = "") -> dict:
    """Сохранить тексты уроков и файлы материалов. Адрес с параметрами в журнал не пишется."""
    task_id = new_task(db, "learn", "Чтение курса")
    lessons = 0
    files_saved = 0
    lesson_names: list[str] = []
    file_names: list[str] = []
    blocked = 0
    from uchenik.coursebook import retained_source
    for page in pages:
        origin = str(page.get("origin") or "")
        source = retained_source(db, origin, str(page.get("url") or ""))
        if source is None:
            blocked += 1
            continue
        raw_title = " ".join(str(page.get("title") or "Урок").split())[:180] or "Урок"
        text = page.get("text")
        if isinstance(text, str) and text.strip():
            add_document(db, source, raw_title, text)
            lessons += 1
            lesson_names.append(raw_title)
        for item in (page.get("materials") or [])[:30]:
            name = _file_name(str(item.get("name") or "материал"))
            data = item.get("data")
            if not isinstance(data, (bytes, bytearray)) or not data or len(data) > MAX_MATERIAL_BYTES:
                continue
            material_source = retained_source(db, origin, str(item.get("url") or ""))
            if material_source is None:
                blocked += 1
                continue
            path = _write_material(name, bytes(data), db=db, source=material_source)
            files_saved += 1
            file_names.append(path.name)
            body = item.get("text")
            if Path(name).suffix.lower() in FORMATS and not (isinstance(body, str) and body.strip()):
                try:
                    extracted = extract_file(path)
                    for unit in extracted.get("units") or []:
                        section = "[" + str(unit.get("title") or "Документ") + "]\n" + str(unit.get("text") or "")
                        add_document(db, material_source, (Path(name).stem + " · " + str(unit.get("title") or "Документ"))[:180], section)
                    if not extracted.get("units"):
                        blocked += 1
                    continue
                except DocumentError:
                    blocked += 1
            if isinstance(body, str) and body.strip() and Path(name).suffix.lower() in TEXT_SUFFIXES:
                add_document(db, material_source, Path(path.name).stem[:180] or path.name, body[:200_000])
            else:
                add_document(
                    db,
                    material_source,
                    Path(path.name).stem[:180] or path.name,
                    f"Материал «{path.name}» сохранён на компьютере ({len(data)} байт). Текст из этого файла не извлекался.",
                )
    status = ("partial" if lessons or files_saved else "blocked") if blocked else ("completed" if lessons or files_saved else "failed")
    summary = f"Уроков: {lessons}. Материалов: {files_saved}."
    if blocked:
        summary += " Часть содержимого не прочитана: проверь разрешение, ссылку источника и доступность текста в файле."
    if note:
        summary = summary + " " + note
    if status == "failed":
        summary = "Нечего сохранять: в курсе не нашлось текста и материалов."
    detail = "Уроки: " + "; ".join(lesson_names)
    if file_names:
        detail += ". Файлы: " + ", ".join(file_names)
    finish_task(db, task_id, status, summary, detail[:2000])
    db.commit()
    return {
        "task_id": task_id,
        "status": status,
        "summary": summary,
        "lessons": lessons,
        "files": files_saved,
    }


def list_materials(db) -> dict:
    from uchenik.coursebook import source_allowed
    from uchenik.paths import linked
    files = []
    for row in db.execute("SELECT * FROM material_files ORDER BY created_utc DESC,path"):
        if not source_allowed(db, row["source"], {"read", "retain"}):
            continue
        files.append({"id": hashlib.sha256(row["path"].encode()).hexdigest(), "name": row["original_name"],
                      "sha256": row["sha256"], "bytes": row["bytes"]})
    registered = {row[0] for row in db.execute("SELECT path FROM material_files")}
    folder = data_dir() / "materials"
    legacy_count = sum(1 for path in folder.glob("*") if path.is_file() and not linked(path) and "materials/" + path.name not in registered) if not linked(folder) else 0
    from uchenik.document_export import list_documents
    return {"files": files, "document_exports": list_documents(db), "unregistered_files": legacy_count,
            "warning": "Есть старые вложения без привязки к источнику. Их перенос не подтверждён; повторно передай исходные файлы через выбор папки." if legacy_count else ""}


def material_bytes(db, public_id: str) -> tuple[str, bytes]:
    if public_id.startswith('document-'):
        from uchenik.document_export import document_bytes
        return document_bytes(db, public_id)
    from uchenik.coursebook import source_allowed
    from uchenik.backup import _reject_links, _MATERIAL_REF
    from uchenik.kb.errors import KbError
    for row in db.execute("SELECT * FROM material_files"):
        if hashlib.sha256(row["path"].encode()).hexdigest() != public_id:
            continue
        if not source_allowed(db, row["source"], {"read", "retain"}):
            raise KbError(403, "SOURCE_FORBIDDEN", "Разрешение источника вложения отозвано или истекло.")
        if not _MATERIAL_REF.fullmatch(row["path"]):
            raise KbError(400, "VALIDATION_REQUIRED", "Недопустимый путь вложения.")
        path = data_dir() / row["path"]
        try:
            _reject_links(path, data_dir())
            if path.stat().st_size > MAX_MATERIAL_BYTES:
                raise ValueError("size")
            data = path.read_bytes()
        except (OSError, ValueError):
            raise KbError(409, "CONFLICT", "Исходное вложение недоступно.") from None
        if len(data) != row["bytes"] or hashlib.sha256(data).hexdigest() != row["sha256"]:
            raise KbError(409, "CONFLICT", "Вложение изменилось. Повреждённый файл не выдаю.")
        return row["original_name"], data
    raise KbError(404, "NOT_FOUND", "Такого вложения нет.")


def _file_name(name: str, default_suffix: str = "") -> str:
    base = name.replace("\\", "/").split("/")[-1]
    base = re.sub(r"[^\w.Ёё-]+", "_", base, flags=re.UNICODE).strip("._")[:120]
    if not base:
        base = "материал"
    if default_suffix and not Path(base).suffix:
        base += default_suffix
    return base


def _write_material(name: str, data: bytes, *, db, source: str) -> Path:
    from uchenik.paths import linked
    from uchenik.store import now
    root = data_dir() / "materials"
    if linked(root):
        raise OSError("Папка вложений — ссылка.")
    root.mkdir(parents=True, exist_ok=True)
    digest = hashlib.sha256(data).hexdigest()
    origin = hashlib.sha256(source.encode("utf-8")).hexdigest()[:16]
    filename = origin + "-" + digest[:16] + "-" + _file_name(name)
    path = root / filename
    if linked(path):
        raise OSError("Файл вложения — ссылка.")
    if path.exists():
        if hashlib.sha256(path.read_bytes()).hexdigest() != digest:
            raise OSError("Сохранённое вложение изменилось.")
    else:
        with path.open("xb") as handle:
            handle.write(data)
            handle.flush()
            __import__('os').fsync(handle.fileno())
    db.execute("INSERT OR IGNORE INTO material_files(path,source,original_name,sha256,bytes,created_utc) VALUES (?,?,?,?,?,?)",
               ("materials/" + filename, source, _file_name(name), digest, len(data), now()))
    return path
