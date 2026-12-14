"""Откуда брать выпуски. Меняется одной константой. Токена в коде нет.

Закрытый репозиторий читается через уже выполненный вход gh на компьютере ученика.
"""

from __future__ import annotations

import json
import os
import platform
import re
import shutil
import subprocess
import sys
import tempfile
from pathlib import Path

from uchenik import __version__
from uchenik.lifecycle import _lock_file
from uchenik.paths import data_dir, linked
from uchenik.update_verify import verdict

UPDATE_REPOSITORY = "Margo1Di/uchenik"
INVITE = "Прими приглашение в кабинете"

_REPO_RE = re.compile(r"[A-Za-z0-9_.-]+/[A-Za-z0-9_.-]+\Z")
_VERSION_RE = re.compile(r"\d+\.\d+\.\d+\Z")
_TAG_RE = re.compile(r"uchenik-v?\d+\.\d+\.\d+(?:-[A-Za-z0-9._]+)?\Z")
_TOKEN_ENV = ("GH_TOKEN", "GITHUB_TOKEN", "GH_ENTERPRISE_TOKEN", "GITHUB_ENTERPRISE_TOKEN")


def version_from_tag(tag: str) -> str:
    for prefix in ("uchenik-v", "uchenik-"):
        if tag.startswith(prefix):
            number = tag[len(prefix):].split("-", 1)[0]
            if _VERSION_RE.fullmatch(number):
                return number
    return ""


def version_key(version: str) -> tuple[int, ...]:
    if not _VERSION_RE.fullmatch(version):
        return ()
    return tuple(int(part) for part in version.split("."))


def asset_name(version: str, platform_name: str | None = None, machine: str | None = None) -> str:
    if not _VERSION_RE.fullmatch(version):
        return ""
    system = platform_name if platform_name is not None else sys.platform
    cpu = (machine if machine is not None else platform.machine()).lower()
    if system == "win32":
        suffix = "windows-setup.exe"
    elif system == "darwin":
        suffix = "mac-apple-silicon.dmg" if cpu in {"arm64", "aarch64"} else "mac-intel.dmg"
    else:
        return ""
    return f"Uchenik_{version}_{suffix}"


def _gh_env() -> dict[str, str]:
    env = {key: value for key, value in os.environ.items() if key not in _TOKEN_ENV}
    env["GH_PROMPT_DISABLED"] = "1"
    return env


def _run_gh(args: list[str], timeout: int) -> subprocess.CompletedProcess[str] | None:
    if not _REPO_RE.fullmatch(UPDATE_REPOSITORY):
        return None
    gh = shutil.which("gh")
    if not gh:
        return None
    try:
        from uchenik.winquiet import run as quiet_run

        return quiet_run(
            [gh, *args],
            capture_output=True,
            text=True,
            timeout=timeout,
            env=_gh_env(),
            check=False,
        )
    except (OSError, UnicodeError, subprocess.TimeoutExpired):
        return None


def _invite(current: str) -> dict:
    return {"status": "failed", "summary": INVITE, "current": current}


def _releases() -> tuple[list[dict] | None, dict | None]:
    current = __version__
    if not _REPO_RE.fullmatch(UPDATE_REPOSITORY):
        return None, {"status": "failed", "summary": "Источник обновлений задан неверно.", "current": current}
    result = _run_gh(
        ["release", "list", "--repo", UPDATE_REPOSITORY, "--limit", "20", "--json", "tagName,isDraft"],
        timeout=30,
    )
    if result is None or result.returncode != 0:
        return None, _invite(current)
    try:
        found = json.loads(result.stdout)
    except json.JSONDecodeError:
        return None, _invite(current)
    if not isinstance(found, list):
        return None, _invite(current)
    return found, None


def _newest(found: list[dict]) -> tuple[str, str]:
    best_version = ""
    best_tag = ""
    for item in found:
        if not isinstance(item, dict) or item.get("isDraft"):
            continue
        tag = str(item.get("tagName") or "")
        version = version_from_tag(tag)
        if not version or not _TAG_RE.fullmatch(tag):
            continue
        if not best_version or version_key(version) > version_key(best_version):
            best_version = version
            best_tag = tag
    return best_version, best_tag


def check_update() -> dict:
    current = __version__
    found, error = _releases()
    if error:
        return error
    assert found is not None
    best_version, best_tag = _newest(found)
    if not best_version:
        return {"status": "completed", "summary": f"Сейчас {current}. Опубликованного выпуска не видно.", "current": current}
    current_key = version_key(current)
    if current_key and version_key(best_version) <= current_key:
        return {"status": "completed", "summary": f"У тебя уже {current}.", "current": current, "seen": best_version}
    asset = asset_name(best_version)
    if asset:
        summary = f"Сейчас {current}. Есть {best_version}. Файл можно скачать и поставить вручную."
    else:
        summary = f"Сейчас {current}. Есть {best_version}. Для этой системы установщик не задан."
    return {
        "status": "completed",
        "summary": summary,
        "current": current,
        "seen": best_version,
        "tag": best_tag,
        "asset": asset,
        "can_download": bool(asset),
    }


def _lesson_running() -> bool:
    try:
        from uchenik.capture import status as capture_status

        state = capture_status()
        # Неизвестное/повреждённое состояние не разрешает обновление.
        return not isinstance(state, dict) or type(state.get("running")) is not bool or state["running"]
    except Exception:
        return True


def _reject_links(path: Path) -> None:
    path = path.absolute()
    if any(linked(node) for node in (path, *path.parents)):
        raise ValueError("Ссылка в папке обновлений.")


def _keep_previous(ready: Path, previous: Path) -> None:
    _reject_links(ready)
    _reject_links(previous)
    if not ready.is_file():
        return
    previous.parent.mkdir(parents=True, exist_ok=True)
    # Не уничтожаем прежний файл до успешной записи его замены.
    with tempfile.NamedTemporaryFile(dir=previous.parent, prefix="previous-", delete=False) as handle:
        temporary = Path(handle.name)
    try:
        shutil.copy2(ready, temporary)
        os.replace(temporary, previous)
    finally:
        temporary.unlink(missing_ok=True)


def _download_locked(found: dict, current: str, folder: Path) -> dict:
    asset = str(found["asset"])
    tag = str(found["tag"])
    staging_root = folder / "staging"
    ready_dir = folder / "ready"
    previous = folder / "previous" / asset
    ready = ready_dir / asset
    for path in (staging_root, ready, previous):
        _reject_links(path)
    staging_root.mkdir(parents=True, exist_ok=True)
    ready_dir.mkdir(parents=True, exist_ok=True)
    # Своя пустая staging на каждую попытку; старые SHA/signature не читаются.
    with tempfile.TemporaryDirectory(prefix="download-", dir=staging_root) as temporary:
        staging = Path(temporary)
        target = staging / asset
        sums = staging / "SHA256SUMS"
        signature = staging / "SHA256SUMS.sig"
        for pattern, timeout in ((asset, 120), (sums.name, 60), (signature.name, 60)):
            result = _run_gh(
                ["release", "download", tag, "--repo", UPDATE_REPOSITORY, "--pattern", pattern,
                 "--dir", str(staging)], timeout=timeout,
            )
            if result is None or result.returncode != 0:
                # Не доверяем даже появившемуся файлу при ненулевом exit.
                return dict(_invite(current), verified=False)
        for path in (target, sums, signature):
            _reject_links(path)
        sums_text = sums.read_text(encoding="utf-8") if sums.is_file() else ""
        sig_bytes = signature.read_bytes() if signature.is_file() else None
        checked = verdict(target, asset, sums_text, sig_bytes)
        if not checked["verified"] or not target.is_file() or target.stat().st_size <= 0:
            return {
                "status": "failed",
                "summary": "Подпись или хеш выпуска не сошлись. Файл не сохранён и программа его не запускает.",
                "current": current, "verified": False,
                "hash_ok": checked["hash_ok"], "signature": checked["signature"],
                "ready_kept": ready.is_file(),
            }
        if _lesson_running():
            return {"status": "blocked", "summary": "Началось занятие. Установка файла обновления отложена.",
                    "current": current, "verified": False}
        for path in (target, ready, previous):
            _reject_links(path)
        _keep_previous(ready, previous)
        # Атомарная замена, без окна с удалённым ready.
        os.replace(target, ready)
    return {
        "status": "completed",
        "summary": f"Проверенный файл сохранён: {ready.name}. Поставь его сами. Программа его не запускает.",
        "current": current, "name": ready.name,
        "verified": True, "hash_ok": True, "signature": "ok",
    }


def download_update() -> dict:
    current = __version__
    if _lesson_running():
        return {"status": "failed", "summary": "Идёт занятие или его состояние неизвестно. Обновление отложено.", "current": current}
    found = check_update()
    current = str(found.get("current") or current)
    if found.get("status") != "completed" or not found.get("can_download"):
        return found
    tag = str(found.get("tag") or "")
    asset = str(found.get("asset") or "")
    if not _TAG_RE.fullmatch(tag) or not asset or asset != asset_name(version_from_tag(tag)):
        return _invite(current)
    try:
        folder = data_dir() / "updates"
        lock_path = folder / "writer.lock"
        for path in (lock_path, folder / "staging", folder / "ready" / asset, folder / "previous" / asset):
            _reject_links(path)
        folder.mkdir(parents=True, exist_ok=True)
        # Тот же stdlib byte/flock lock, что уже используется lifecycle.
        # Файл не удаляется: иначе параллельный писатель смог бы занять другой inode.
        with lock_path.open("a+b") as handle:
            try:
                _lock_file(handle)
            except OSError:
                return {"status": "blocked", "summary": "Обновление уже загружается или блокировка недоступна.", "current": current}
            return _download_locked(found, current, folder)
    except (OSError, ValueError):
        return {"status": "failed", "summary": "Файлы обновления недоступны или не прошли проверку. Программа их не запускает.",
                "current": current, "verified": False}
