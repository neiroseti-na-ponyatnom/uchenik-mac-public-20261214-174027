"""Адаптер готовых pypdf/python-docx/openpyxl/python-pptx. Не OCR.

Недоверенный документ обрабатывается отдельным процессом с таймаутом.
Это не заявляется полноценной ОС-песочницей или ограничением памяти.
"""
from __future__ import annotations
import hashlib
import io
import json
import os
from pathlib import Path
import subprocess
import sys
import tempfile
import zipfile

FORMATS = {".pdf", ".docx", ".xlsx", ".pptx"}
MAX_INPUT = 8_000_000
MAX_TEXT = 1_000_000
MAX_UNITS = 200
MAX_ARCHIVE = 32_000_000


class DocumentError(ValueError):
    pass


def _check_zip(data: bytes) -> None:
    with zipfile.ZipFile(io.BytesIO(data)) as archive:
        entries = archive.infolist()
        if len(entries) > 5000 or sum(item.file_size for item in entries) > MAX_ARCHIVE:
            raise DocumentError("Слишком большой объём внутри документа.")
        for item in entries:
            if item.flag_bits & 1:
                raise DocumentError("Документ защищён паролем.")
            if item.file_size > 8_000_000 or item.file_size > 200 * max(1, item.compress_size):
                raise DocumentError("Сжатая часть документа слишком велика для безопасного чтения.")


def extract_bytes(suffix: str, data: bytes) -> dict:
    suffix = suffix.lower()
    if suffix not in FORMATS or not data or len(data) > MAX_INPUT:
        raise DocumentError("Формат или размер документа не поддерживается (до 8 МБ).")
    if suffix != ".pdf":
        _check_zip(data)
    units, warnings, used = [], [], 0
    def add(locator, title, text):
        nonlocal used
        text = str(text or "").strip()
        if not text:
            warnings.append(locator + ": текст не извлечён; изображение не распознавалось.")
            return
        size = len(text.encode("utf-8"))
        if len(units) >= MAX_UNITS or used + size > MAX_TEXT:
            raise DocumentError("Документ превышает предел извлечения: 200 частей или 1 МБ текста.")
        units.append({"locator": locator, "title": title[:180], "text": text})
        used += size
    if suffix == ".pdf":
        if not data.startswith(b"%PDF-"):
            raise DocumentError("Это не PDF-файл.")
        from pypdf import PdfReader
        reader = PdfReader(io.BytesIO(data), strict=True)
        if reader.is_encrypted:
            raise DocumentError("PDF защищён паролем. Автоматического обхода защиты нет.")
        if len(reader.pages) > MAX_UNITS:
            raise DocumentError("PDF длиннее 200 страниц. Раздели документ.")
        for index, page in enumerate(reader.pages, 1):
            add("page=" + str(index), "Страница " + str(index), page.extract_text())
    elif suffix == ".docx":
        from docx import Document
        document = Document(io.BytesIO(data))
        lines = []
        for block in document.iter_inner_content():
            if hasattr(block, "rows"):
                lines.extend(" | ".join(cell.text for cell in row.cells) for row in block.rows)
            else:
                lines.append(block.text)
        add("document", "Документ", "\n".join(lines))
    elif suffix == ".xlsx":
        from openpyxl import load_workbook
        book = load_workbook(io.BytesIO(data), read_only=True, data_only=False, keep_links=False)
        try:
            if len(book.sheetnames) > MAX_UNITS:
                raise DocumentError("В книге больше 200 листов.")
            for index, sheet in enumerate(book.worksheets, 1):
                if sheet.max_row is None or sheet.max_column is None or sheet.max_row * sheet.max_column > 100_000:
                    raise DocumentError("Лист слишком большой или его размер не определён.")
                lines = []
                for row_number, row in enumerate(sheet.iter_rows(values_only=True), 1):
                    values = ["" if value is None else str(value) for value in row]
                    if any(values):
                        lines.append(str(row_number) + ": " + " | ".join(values))
                add("sheet=" + str(index), "Лист: " + sheet.title, "\n".join(lines))
            warnings.append("Формулы сохранены как текст, не вычислялись. Внешние связи не открывались.")
        finally:
            book.close()
    elif suffix == ".pptx":
        from pptx import Presentation
        presentation = Presentation(io.BytesIO(data))
        if len(presentation.slides) > MAX_UNITS:
            raise DocumentError("В презентации больше 200 слайдов.")
        for index, slide in enumerate(presentation.slides, 1):
            lines = []
            def shapes(items):
                for shape in items:
                    if getattr(shape, "has_text_frame", False):
                        lines.append(shape.text_frame.text)
                    if getattr(shape, "has_table", False):
                        lines.extend(" | ".join(cell.text for cell in row.cells) for row in shape.table.rows)
                    if hasattr(shape, "shapes"):
                        shapes(shape.shapes)
            shapes(slide.shapes)
            add("slide=" + str(index), "Слайд " + str(index), "\n".join(lines))
    return {"units": units, "warnings": warnings[:MAX_UNITS], "file_sha256": hashlib.sha256(data).hexdigest(),
            "format": suffix, "model_called": False, "ocr_performed": False}


def extract_file(path: Path) -> dict:
    if path.is_symlink() or not path.is_file() or path.stat().st_size > MAX_INPUT:
        raise DocumentError("Файл недоступен, является ссылкой или превышает 8 МБ.")
    with path.open("rb") as handle:
        data = handle.read(MAX_INPUT + 1)
    if len(data) > MAX_INPUT:
        raise DocumentError("Файл превышает 8 МБ.")
    suffix = path.suffix.lower()
    env = {key: value for key, value in os.environ.items() if key.upper() in {
        "SYSTEMROOT", "WINDIR", "SYSTEMDRIVE", "PATH", "PATHEXT", "TEMP", "TMP", "TMPDIR", "LANG"}}
    env["PYTHONUTF8"] = "1"
    if getattr(sys, "frozen", False):
        # Worker того же живого onefile-процесса должен использовать уже
        # распакованный runtime. Удаление этих служебных переменных заставляет
        # bootloader заново распаковать весь EXE внутри 25-секундного лимита.
        # Передаём значения неизменными, только для этого sys.executable;
        # ключи, настройки провайдеров и пользовательский home не наследуются.
        for name in ("_PYI_ARCHIVE_FILE", "_PYI_APPLICATION_HOME_DIR", "_PYI_PARENT_PROCESS_LEVEL"):
            if name in os.environ:
                env[name] = os.environ[name]
    try:
        with tempfile.TemporaryDirectory(prefix="uchenik-document-") as temp:
            env.update(HOME=temp, USERPROFILE=temp, APPDATA=temp, LOCALAPPDATA=temp)
            incoming, outgoing = Path(temp) / "input.bin", Path(temp) / "output.json"
            incoming.write_bytes(data)
            if getattr(sys, "frozen", False):
                command = [sys.executable, "--extract-document", suffix, str(incoming), str(outgoing)]
            else:
                command = [sys.executable, "-I", str(Path(__file__).resolve()), "--worker", suffix, str(incoming), str(outgoing)]
            run = subprocess.run(command, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
                                 timeout=25, cwd=temp, env=env, creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0))
            if not outgoing.is_file() or outgoing.stat().st_size > 2_000_000:
                raise DocumentError("Результат чтения документа отсутствует или слишком велик.")
            raw_output = outgoing.read_bytes()
    except subprocess.TimeoutExpired:
        raise DocumentError("Чтение документа превысило 25 секунд. Файл не импортирован.") from None
    try:
        result = json.loads(raw_output)
    except (ValueError, UnicodeError):
        raise DocumentError("Не удалось прочитать документ. Нужен доступный файл поддерживаемого формата.") from None
    if run.returncode or not isinstance(result, dict) or "error" in result:
        raise DocumentError(result.get("error", "Не удалось прочитать документ.") if isinstance(result, dict) else "Не удалось прочитать документ.")
    if result.get("file_sha256") != hashlib.sha256(data).hexdigest():
        raise DocumentError("Происхождение извлечённого текста не подтверждено.")
    return result


def worker(suffix: str, incoming: str, outgoing: str) -> int:
    # Библиотеки не должны запускать команды, открывать сеть или модель из файла.
    def audit(event, args):
        if event in {"socket.connect", "socket.bind", "socket.getaddrinfo", "subprocess.Popen", "os.system", "os.posix_spawn"}:
            raise DocumentError("Документ попытался выполнить запрещённое внешнее действие.")
    sys.addaudithook(audit)
    try:
        data = Path(incoming).read_bytes()
        result = extract_bytes(suffix, data)
        code = 0
    except ImportError:
        result, code = {"error": "В сборке нет библиотеки чтения этого формата."}, 1
    except DocumentError as error:
        result, code = {"error": str(error)}, 1
    except Exception:
        result, code = {"error": "Документ повреждён или его содержимое не поддерживается."}, 1
    Path(outgoing).write_bytes(json.dumps(result, ensure_ascii=False).encode("utf-8"))
    return code


if __name__ == "__main__":
    raise SystemExit(worker(*sys.argv[2:]) if len(sys.argv) == 5 and sys.argv[1] == "--worker" else 2)
