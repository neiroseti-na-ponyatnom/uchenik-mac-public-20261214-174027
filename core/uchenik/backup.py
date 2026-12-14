"""Резерв через SQLite online backup. Живой файл не копируется поверх себя.

Секреты и папка runtime в резерв не входят. Восстановление открывает
отдельный экземпляр и не заменяет текущую базу.
"""

from __future__ import annotations

import hashlib
import json
import os
import re
import tempfile
import shutil
import sqlite3
import uuid
import zipfile
from datetime import datetime, timezone
from pathlib import Path

from uchenik import __version__
from uchenik.lifecycle import append_event, instance_id
from uchenik.migrate import current_version
from uchenik.paths import data_dir, root_dir, instance_home, linked, selection_warning
from uchenik.store import connect

_DB = "uchenik.sqlite"


def list_backups() -> dict:
    folder = data_dir() / "backups"
    names = sorted(path.name for path in folder.glob("uchenik-*.sqlite")) if folder.is_dir() else []
    instances = [{"id": "original", "title": "Исходные данные", "active": data_dir() == root_dir()}]
    for path in sorted((root_dir() / "instances").glob("*")):
        try:
            home = instance_home(root_dir(), path.name)
            instances.append({"id": path.name, "title": "Восстановленная копия · " + path.name[:8], "active": home == data_dir()})
        except (OSError, ValueError, TypeError, AttributeError):
            continue
    return {
        "version": __version__,
        "backups": names,
        "instances": instances,
        "selection_warning": selection_warning(),
        "note": "Копия хранит занятия, навыки и учебные вложения. Ключи в неё не входят. Исходные данные не заменяются.",
    }


def select_instance(selected: str, confirmation: bool) -> dict:
    """Human HTTP выбирает только собственную восстановленную копию, не путь."""
    if confirmation is not True:
        return {"status": "blocked", "summary": "Подтверди открытие другого набора данных. Текущие данные не изменены."}
    try:
        root = root_dir()
        if linked(root) or linked(root / "active-instance.json"):
            raise ValueError("Ссылка вместо выбора.")
        home = root if selected == "original" else instance_home(root, selected)
        if _integrity(home / _DB) != "ok":
            raise ValueError("Целостность базы не подтверждена.")
        with tempfile.NamedTemporaryFile(mode="w", encoding="utf-8", dir=root, prefix="instance-choice-", suffix=".tmp", delete=False) as handle:
            temporary = Path(handle.name)
            json.dump({"schema_version": 1, "instance_id": selected}, handle)
            handle.flush()
            os.fsync(handle.fileno())
        try:
            os.replace(temporary, root / "active-instance.json")
        finally:
            temporary.unlink(missing_ok=True)
    except (OSError, ValueError, TypeError, AttributeError, sqlite3.Error):
        return {"status": "failed", "summary": "Копия не прошла проверку. Текущие данные не изменены."}
    return {"status": "completed", "restart_required": True, "selected_instance": selected,
            "summary": "Выбор сохранён. Перезапусти Ученика, чтобы открыть эти данные. Текущие данные не заменены."}


def _stamp_from(name: str) -> str:
    if not name.startswith("uchenik-") or not name.endswith(".sqlite"):
        return ""
    stamp = name[len("uchenik-"):-len(".sqlite")]
    if not stamp or stamp.startswith(".") or "/" in stamp or "\\" in stamp:
        return ""
    return stamp


def _frames_folder(backup_name: str) -> Path | None:
    stamp = _stamp_from(backup_name)
    if not stamp:
        return None
    return data_dir() / "backups" / f"uchenik-{stamp}-frames"


def _manifest_path(backup_name: str) -> Path | None:
    stamp = _stamp_from(backup_name)
    if not stamp:
        return None
    return data_dir() / "backups" / f"uchenik-{stamp}.manifest.json"


def _sha256(path: Path) -> str:
    digest = hashlib.sha256()
    with path.open("rb") as handle:
        for chunk in iter(lambda: handle.read(1024 * 1024), b""):
            digest.update(chunk)
    return digest.hexdigest()


def _online_backup(source: Path, target: Path) -> None:
    _reject_links(source, Path(source.absolute().anchor))
    _reject_links(target, Path(target.absolute().anchor))
    if target.exists():
        target.unlink()
    src = sqlite3.connect(source.absolute().as_uri() + "?mode=ro", uri=True, timeout=5)
    dst = sqlite3.connect(target, timeout=5)
    try:
        src.backup(dst)
    finally:
        dst.close()
        src.close()


def _integrity(path: Path) -> str:
    _reject_links(path, Path(path.absolute().anchor))
    if not path.is_file() or path.stat().st_size < 100:
        raise ValueError("База отсутствует или пуста.")
    # mode=ro не создаст новую базу, даже если файл исчез после проверки.
    db = sqlite3.connect(path.absolute().as_uri() + "?mode=ro", uri=True, timeout=5)
    try:
        row = db.execute("PRAGMA integrity_check").fetchone()
    finally:
        db.close()
    return str(row[0] if row else "")


def _copy_frames(dest: Path) -> list[dict]:
    source = data_dir() / "captures"
    files: list[dict] = []
    if dest.is_symlink() or not source.is_dir() or source.is_symlink():
        return files
    dest.mkdir(parents=True, exist_ok=True)
    for path in sorted(source.glob("urok-*.png")):
        if not path.is_file() or path.is_symlink():
            continue
        shutil.copy2(path, dest / path.name)
        saved = dest / path.name
        files.append({"name": f"frames/{path.name}", "sha256": _sha256(saved), "bytes": saved.stat().st_size})
    return files


_AUDIO_REF = re.compile(r"webinar/[0-9a-f-]{36}/[0-9]+\.wav\Z")
_FRAME_REF = re.compile(r"frames/urok-[0-9A-Za-z-]+\.png\Z")
_SKILL_REF = re.compile(r"skills/[a-z0-9][a-z0-9-]{0,59}/(?:SKILL\.md|manifest\.json)\Z")
_MATERIAL_REF = re.compile(r"materials/[0-9a-f]{16}-[0-9a-f]{16}-[\w.Ёё-]{1,120}\Z")


def _material_refs(database: Path) -> dict[str, str]:
    db = sqlite3.connect(database, timeout=5)
    try:
        if not db.execute("SELECT 1 FROM sqlite_master WHERE type='table' AND name='material_files'").fetchone():
            return {}
        refs = {}
        for relative, digest in db.execute("SELECT path,sha256 FROM material_files"):
            if not isinstance(relative, str) or not _MATERIAL_REF.fullmatch(relative) or not isinstance(digest, str) or not re.fullmatch(r"[0-9a-f]{64}", digest):
                raise ValueError("Повреждена запись вложения.")
            refs[relative] = digest
        return refs
    finally:
        db.close()


def _check_materials(database: Path, names, resolve) -> None:
    refs = _material_refs(database)
    if {name for name in names if name.startswith("materials/")} != set(refs):
        raise ValueError("Неполный набор исходных вложений.")
    for relative, digest in refs.items():
        if _sha256(resolve(relative)) != digest:
            raise ValueError("Вложение не совпало с записью в базе.")


def _copy_materials(database: Path, dest: Path) -> list[dict]:
    refs = _material_refs(database)
    files = []
    for relative, digest in refs.items():
        source = data_dir() / relative
        _reject_links(source, data_dir())
        if not source.is_file() or _sha256(source) != digest:
            raise ValueError("Вложение отсутствует или изменилось.")
        saved = dest / relative
        _reject_links(saved, dest.parent)
        saved.parent.mkdir(parents=True, exist_ok=True)
        shutil.copy2(source, saved)
        if _sha256(saved) != digest:
            raise ValueError("Вложение изменилось при копировании.")
        files.append({"name": relative, "sha256": digest, "bytes": saved.stat().st_size})
    return files


def _reject_links(path: Path, root: Path) -> None:
    # Проверяем лексический путь ДО resolve: resolve скрывает junction/symlink.
    path = path.absolute()
    root = root.absolute()
    Path(os.path.abspath(path)).relative_to(Path(os.path.abspath(root)))
    # Проверяем и исходные компоненты до нормализации '..'.
    if any(linked(node) for node in (path, *path.parents)):
        raise ValueError("Ссылка в копии.")


def _skill_refs(database: Path) -> dict[str, str]:
    """Файлы выбирает зафиксированная копия базы, не живая папка навыков."""
    db = sqlite3.connect(database, timeout=5)
    try:
        if not db.execute("SELECT 1 FROM sqlite_master WHERE type='table' AND name='kb_competencies'").fetchone():
            return {}
        refs = {}
        for slug, digest in db.execute("SELECT skill_slug, skill_sha FROM kb_competencies"):
            relative = f"skills/{slug}/SKILL.md"
            if not _SKILL_REF.fullmatch(relative) or not isinstance(digest, str) or not re.fullmatch(r"[0-9a-f]{64}", digest):
                raise ValueError("Повреждена запись навыка.")
            if relative in refs and refs[relative] != digest:
                raise ValueError("Противоречащие версии навыка.")
            refs[relative] = digest
            refs[f"skills/{slug}/manifest.json"] = ""
        return refs
    finally:
        db.close()


def _check_skills(database: Path, names, resolve) -> None:
    refs = _skill_refs(database)
    if {name for name in names if name.startswith("skills/")} != set(refs):
        raise ValueError("В копии неполный набор файлов навыков.")
    for relative, digest in refs.items():
        path = resolve(relative)
        if digest:
            # skill_sha создаётся из UTF-8 текста до write_text: Windows
            # добавляет CRLF. Байты отдельно проверяет манифест самой копии.
            if hashlib.sha256(path.read_text(encoding="utf-8").encode("utf-8")).hexdigest() != digest:
                raise ValueError("Навык не совпал с записью в базе.")
        else:
            manifest = json.loads(path.read_text(encoding="utf-8"))
            if not isinstance(manifest, dict) or manifest.get("sha256") != refs[relative.replace("manifest.json", "SKILL.md")]:
                raise ValueError("Манифест навыка не совпал с записью в базе.")


def _copy_skills(database: Path, dest: Path) -> list[dict]:
    refs = _skill_refs(database)
    files = []
    for relative in refs:
        source = data_dir() / relative
        _reject_links(source, data_dir())
        if not source.is_file():
            raise ValueError("Файл навыка отсутствует.")
        saved = dest / relative
        _reject_links(saved, dest.parent)
        saved.parent.mkdir(parents=True, exist_ok=True)
        shutil.copy2(source, saved)
        files.append({"name": relative, "sha256": _sha256(saved), "bytes": saved.stat().st_size})
    _check_skills(database, refs, lambda relative: dest / relative)
    return files


def _artifact_path(folder: Path, name: str, relative: str) -> Path:
    """Манифест не даёт права читать произвольный путь или ссылку."""
    if relative == name:
        path = folder / name
    elif _FRAME_REF.fullmatch(relative):
        path = folder / f"uchenik-{_stamp_from(name)}-frames" / relative.split("/", 1)[1]
    elif _AUDIO_REF.fullmatch(relative):
        path = folder / f"uchenik-{_stamp_from(name)}-audio" / relative
    elif _SKILL_REF.fullmatch(relative):
        path = folder / f"uchenik-{_stamp_from(name)}-skills" / relative
    elif _MATERIAL_REF.fullmatch(relative):
        path = folder / f"uchenik-{_stamp_from(name)}-materials" / relative
    else:
        raise ValueError("Недопустимый файл копии.")
    _reject_links(path, folder)
    return path


def _copy_audio(dest: Path) -> list[dict]:
    source = data_dir() / "webinar"
    if not source.is_dir() or source.is_symlink():
        return []
    files = []
    for path in sorted(source.glob("*/*.wav")):
        relative = "webinar/" + path.relative_to(source).as_posix()
        if not _AUDIO_REF.fullmatch(relative) or not path.is_file() or path.is_symlink() or path.parent.is_symlink():
            continue
        if any(getattr(node.lstat(), "st_file_attributes", 0) & 0x400 for node in (source, path.parent, path)):
            raise ValueError("Ссылка в источнике аудио.")
        saved = dest / relative
        saved.parent.mkdir(parents=True, exist_ok=True)
        shutil.copy2(path, saved)
        if _sha256(path) != _sha256(saved):
            raise OSError("Аудио изменилось во время копирования.")
        files.append({"name": relative, "sha256": _sha256(saved), "bytes": saved.stat().st_size})
    return files


def create_backup() -> dict:
    from uchenik.loopback import sound_status
    if sound_status().get("hear"):
        return {"status": "blocked", "summary": "Сначала останови запись звука, чтобы копия содержала законченные фрагменты."}
    source = data_dir() / _DB
    folder = data_dir() / "backups"
    try:
        _reject_links(source, data_dir())
        _reject_links(folder, data_dir())
    except (OSError, ValueError):
        return {"status": "failed", "summary": "Ссылка или недоступный путь в данных. Создание копии остановлено."}
    if not source.is_file():
        return {"status": "failed", "summary": "Базы ещё нет. Сначала сохрани материалы."}
    folder.mkdir(parents=True, exist_ok=True)
    stamp = datetime.now(timezone.utc).strftime("%Y%m%d-%H%M%S-%f")
    name = f"uchenik-{stamp}.sqlite"
    target = folder / name
    try:
        _online_backup(source, target)
    except sqlite3.Error:
        if target.exists() and not target.is_symlink():
            target.unlink()
        return {"status": "failed", "summary": "Не удалось снять согласованную копию базы."}
    try:
        check = _integrity(target)
    except (OSError, ValueError, sqlite3.Error):
        check = "bad"
    if check != "ok":
        target.unlink(missing_ok=True)
        return {"status": "failed", "summary": "Копия базы не прошла проверку целостности."}
    skill_folder = folder / f"uchenik-{stamp}-skills"
    material_folder = folder / f"uchenik-{stamp}-materials"
    try:
        skills = _copy_skills(target, skill_folder)
        materials = _copy_materials(target, material_folder)
    except (OSError, ValueError, sqlite3.Error):
        target.unlink()
        # Только файлы этой новой незавершённой копии, не исходные навыки.
        if skill_folder.is_dir() and not skill_folder.is_symlink():
            shutil.rmtree(skill_folder)
        if material_folder.is_dir() and not linked(material_folder):
            shutil.rmtree(material_folder)
        return {"status": "failed", "summary": "Файлы навыков или вложений отсутствуют или изменились. Неполную копию не сохраняю. Исходные данные не изменены."}
    frames = _copy_frames(folder / f"uchenik-{stamp}-frames")
    audio = _copy_audio(folder / f"uchenik-{stamp}-audio")
    db = sqlite3.connect(target, timeout=5)
    try:
        schema = current_version(db)
    finally:
        db.close()
    files = [{"name": name, "sha256": _sha256(target), "bytes": target.stat().st_size}, *frames, *audio, *skills, *materials]
    manifest = {
        "schema_version": 3,
        "db_schema": schema,
        "app_version": __version__,
        "created_utc": datetime.now(timezone.utc).replace(microsecond=0).isoformat(),
        "instance_id": instance_id(),
        "files": files,
        "integrity": "ok",
        "secrets_included": False,
    }
    manifest_path = folder / f"uchenik-{stamp}.manifest.json"
    manifest_path.write_text(json.dumps(manifest, ensure_ascii=False, indent=2), encoding="utf-8")
    db = connect()
    try:
        append_event(db, "backup", "backup.created", {"name": name, "integrity": "ok"})
    finally:
        db.close()
    summary = f"Копия сохранена: {name}. Целостность проверена. Ключи в неё не входят."
    if frames:
        summary += f" Кадров урока: {len(frames)}."
    return {"status": "completed", "summary": summary, "name": name, "frames": len(frames), "audio_files": len(audio), "skill_files": len(skills), "material_files": len(materials), "integrity": "ok"}


def _load_manifest(name: str) -> tuple[dict | None, str]:
    path = _manifest_path(name)
    folder = data_dir() / "backups"
    if path is None:
        return None, "Такой копии нет."
    try:
        _reject_links(path, folder)
        folder = folder.resolve()
        target = path.resolve()
        target.relative_to(folder)
    except (OSError, ValueError):
        return None, "Такой копии нет."
    if not target.is_file() or target.is_symlink():
        return None, "У копии нет манифеста. Восстановление остановлено."
    try:
        found = json.loads(target.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return None, "Манифест копии не читается."
    if (not isinstance(found, dict) or found.get("secrets_included") is not False
            or type(found.get("schema_version", 1)) is not int or found.get("schema_version", 1) not in {1, 2, 3}):
        return None, "Манифест копии не подходит."
    return found, ""


def _check_files(name: str, manifest: dict) -> str:
    folder = data_dir() / "backups"
    files = manifest.get("files")
    if not isinstance(files, list) or not files:
        return "Манифест копии пустой."
    for item in files:
        if not isinstance(item, dict):
            return "Манифест копии повреждён."
        rel = str(item.get("name") or "")
        digest = str(item.get("sha256") or "")
        try:
            path = _artifact_path(folder, name, rel)
        except ValueError:
            return "Манифест ссылается на недопустимый файл."
        if not path.is_file() or path.is_symlink() or _sha256(path) != digest:
            return "Файл копии не совпал с манифестом."
    try:
        names = [item["name"] for item in files]
        if len(names) != len(set(names)) or name not in names:
            raise ValueError("Неполный манифест.")
        # Наличие зарегистрированных файлов определяет snapshot базы,
        # а не редактируемый номер версии манифеста.
        _check_skills(folder / name, names, lambda relative: _artifact_path(folder, name, relative))
        _check_materials(folder / name, names, lambda relative: _artifact_path(folder, name, relative))
    except (OSError, ValueError, sqlite3.Error):
        return "Файлы навыков или вложений не совпали с базой копии."
    return ""


def restore_backup(name: str) -> dict:
    folder = data_dir() / "backups"
    if not _stamp_from(name) or (folder / name).name != name:
        return {"status": "failed", "summary": "Такой копии нет."}
    try:
        _reject_links(folder / name, folder)
        folder = folder.resolve()
        target = (folder / name).resolve()
        target.relative_to(folder)
    except (OSError, ValueError):
        return {"status": "failed", "summary": "Такой копии нет."}
    if target.name != name or not target.is_file() or target.is_symlink() or not _stamp_from(name):
        return {"status": "failed", "summary": "Такой копии нет."}
    manifest, error = _load_manifest(name)
    if error or manifest is None:
        return {"status": "failed", "summary": error or "Манифест копии не подходит."}
    mismatch = _check_files(name, manifest)
    if mismatch:
        return {"status": "failed", "summary": mismatch}
    try:
        check = _integrity(target)
    except (OSError, ValueError, sqlite3.Error):
        check = "bad"
    if check != "ok":
        return {"status": "failed", "summary": "Копия не прошла проверку целостности. Текущие занятия не тронуты."}
    instance = str(uuid.uuid4())
    home = root_dir() / "instances" / instance
    try:
        _reject_links(home, root_dir())
    except (OSError, ValueError):
        return {"status": "failed", "summary": "Папка восстановленных копий — ссылка или недоступна. Текущие данные не изменены."}
    if home.exists():
        return {"status": "failed", "summary": "Не удалось открыть отдельную копию."}
    home.mkdir(parents=True)
    restored = home / _DB
    try:
        _online_backup(target, restored)
        if _integrity(restored) != "ok":
            raise ValueError("Целостность не подтверждена.")
    except (OSError, ValueError, sqlite3.Error):
        shutil.rmtree(home, ignore_errors=True)
        return {"status": "failed", "summary": "Отдельная копия не прошла проверку. Текущие занятия не тронуты."}
    frame_count, audio_count, skill_count, material_count = 0, 0, 0, 0
    for item in manifest["files"]:
        relative = item["name"]
        if relative == name:
            continue
        source = _artifact_path(folder, name, relative)
        target_relative = relative.replace("frames/", "captures/", 1) if relative.startswith("frames/") else relative
        dest = home / target_relative
        dest.parent.mkdir(parents=True, exist_ok=True)
        shutil.copy2(source, dest)
        if _sha256(dest) != item["sha256"]:
            return {"status": "failed", "summary": "Файл не совпал после восстановления. Текущие занятия не изменены."}
        if relative.startswith("frames/"):
            frame_count += 1
        elif relative.startswith("skills/"):
            skill_count += 1
        elif relative.startswith("materials/"):
            material_count += 1
        else:
            audio_count += 1
    opened = sqlite3.connect(restored, timeout=5)
    opened.row_factory = sqlite3.Row
    try:
        knowledge = [row["sha256"] for row in opened.execute("SELECT sha256 FROM documents ORDER BY id")]
        tasks = [row["id"] for row in opened.execute("SELECT id FROM tasks ORDER BY created_utc")]
    except sqlite3.Error:
        knowledge, tasks = [], []
    finally:
        opened.close()
    (home / "restore.json").write_text(json.dumps({"schema_version": 1, "instance_id": instance,
        "created_utc": datetime.now(timezone.utc).isoformat(), "backup_name": name}, ensure_ascii=False), encoding="utf-8")
    summary = f"Копия {name} восстановлена отдельно. Нажми «Открыть восстановленную копию». Текущие занятия не заменены."
    if frame_count:
        summary += f" Кадров урока: {frame_count}."
    return {
        "status": "completed",
        "summary": summary,
        "instance_id": instance,
        "frames": frame_count,
        "audio_files": audio_count,
        "skill_files": skill_count,
        "material_files": material_count,
        "integrity": "ok",
        "knowledge_ids": knowledge,
        "task_ids": tasks,
        "live_replaced": False,
    }


def export_instance(dest: Path) -> dict:
    """Готовые SQLite backup и zipfile; источники входят, секреты и допуски — нет."""
    try:
        _reject_links(dest, Path(dest.absolute().anchor))
    except (OSError, ValueError):
        return {"status": "failed", "summary": "Путь архива содержит ссылку или недоступен. Запись остановлена."}
    if dest.exists():
        return {"status": "failed", "summary": "Выбери новое имя архива. Существующий файл не заменён."}
    saved = create_backup()
    if saved.get("status") != "completed":
        return saved
    name = saved["name"]
    manifest, error = _load_manifest(name)
    if manifest is None or error or _check_files(name, manifest):
        return {"status": "failed", "summary": "Исходная копия не прошла проверку."}
    dest.parent.mkdir(parents=True, exist_ok=True)
    with zipfile.ZipFile(dest, "x", compression=zipfile.ZIP_DEFLATED) as archive:
        for item in manifest["files"]:
            archive.write(_artifact_path(data_dir() / "backups", name, item["name"]),
                          _DB if item["name"] == name else item["name"])
        portable = dict(manifest, database_name=name)
        archive.writestr("manifest.json", json.dumps(portable, ensure_ascii=False))
    return {"status": "completed", "summary": "Архив базы и учебных источников готов. Ключи и разрешения расходов не включены.",
            "path": str(dest), "integrity": "ok", "audio_files": saved["audio_files"], "skill_files": saved["skill_files"], "material_files": saved["material_files"]}


def import_instance(archive: Path, home: Path) -> dict:
    """Только новый/пустой экземпляр. ZIP проверяется до извлечения; без extractall."""
    try:
        # Включая предков новой папки: junction исчез бы после resolve.
        _reject_links(home, Path(home.absolute().anchor))
        _reject_links(archive, Path(archive.absolute().anchor))
        if home.resolve() == data_dir().resolve() or home.exists() and any(home.iterdir()):
            raise ValueError("Нужна новая пустая папка.")
        if not archive.is_file():
            raise ValueError("Архива нет.")
        with zipfile.ZipFile(archive) as packed:
            members = packed.infolist()
            names = [item.filename for item in members]
            if len(names) != len(set(names)) or len(names) > 100000 or sum(x.file_size for x in members) > 2000000000:
                raise ValueError("archive limit")
            if "manifest.json" not in names or packed.getinfo("manifest.json").file_size > 16000000:
                raise ValueError("manifest limit")
            manifest = json.loads(packed.read("manifest.json"))
            if (not isinstance(manifest, dict) or manifest.get("secrets_included") is not False
                    or type(manifest.get("schema_version", 1)) is not int or manifest.get("schema_version", 1) not in {1, 2, 3}):
                raise ValueError("manifest")
            # Совместимость с прежним архивом только базы.
            if "files" not in manifest:
                expected = [{"name": _DB, "sha256": manifest["sha256"]}]
            else:
                old_name = manifest.get("database_name", "")
                expected = [dict(item, name=_DB if item["name"] == old_name else item["name"]) for item in manifest["files"]]
            expected_names = {item["name"] for item in expected}
            if set(names) != expected_names | {"manifest.json"} or len(expected) != len(expected_names) or _DB not in expected_names:
                raise ValueError("manifest members")
            for relative in expected_names:
                if relative != _DB and not _FRAME_REF.fullmatch(relative) and not _AUDIO_REF.fullmatch(relative) and not _SKILL_REF.fullmatch(relative) and not _MATERIAL_REF.fullmatch(relative):
                    raise ValueError("archive path")
            home.parent.mkdir(parents=True, exist_ok=True)
            with tempfile.TemporaryDirectory(prefix="uchenik-restore-", dir=home.parent) as temporary:
                scratch = Path(temporary)
                for item in expected:
                    info = packed.getinfo(item["name"])
                    if info.flag_bits & 1 or info.file_size > 256000000 or (info.external_attr >> 16) & 0o170000 == 0o120000:
                        raise ValueError("unsafe archive member")
                    destination = scratch / item["name"]
                    destination.parent.mkdir(parents=True, exist_ok=True)
                    with packed.open(info) as incoming, destination.open("xb") as output:
                        shutil.copyfileobj(incoming, output)
                    if _sha256(destination) != item["sha256"]:
                        raise ValueError("hash mismatch")
                if _integrity(scratch / _DB) != "ok":
                    raise ValueError("database integrity")
                _check_skills(scratch / _DB, expected_names, lambda relative: scratch / relative)
                _check_materials(scratch / _DB, expected_names, lambda relative: scratch / relative)
                home.mkdir(parents=True, exist_ok=True)
                for item in expected:
                    relative = item["name"]
                    target = home / (relative.replace("frames/", "captures/", 1) if relative.startswith("frames/") else relative)
                    target.parent.mkdir(parents=True, exist_ok=True)
                    shutil.copy2(scratch / relative, target)
    except (OSError, ValueError, KeyError, TypeError, sqlite3.Error, zipfile.BadZipFile, json.JSONDecodeError):
        return {"status": "failed", "summary": "Архив не прошёл проверку. Существующие данные не изменены."}
    return {"status": "completed", "summary": "Знания и исходные записи открыты в отдельном экземпляре. Доступы и расходы нужно разрешить заново.",
            "integrity": "ok", "live_replaced": False,
            "skill_files": sum(name.startswith("skills/") for name in expected_names),
            "material_files": sum(name.startswith("materials/") for name in expected_names)}
