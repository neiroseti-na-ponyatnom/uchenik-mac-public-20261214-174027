"""Маленькая русская модель. Лежит в установщике. Если её там нет — скачивается один раз.

Исходная модель alphacep/vosk-model-small-streaming-ru — Apache-2.0, поэтому
запасная копия допустима. Сначала официальный адрес, затем зеркало Hugging Face.
Закрытый резервный выпуск — только если пользователь явно указал свой репозиторий
в UCHENIK_ASR_REPOSITORY и ранее самостоятельно выполнил вход в gh.
Каждый файл сверяется контрольной суммой. В интерфейс не попадают адреса и пути.
"""

from __future__ import annotations

import hashlib
import io
import json
import os
import shutil
import socket
import subprocess
import sys
import tarfile
from pathlib import Path
from urllib.parse import urlsplit

from uchenik.paths import data_dir
from uchenik.voice.audio import VoiceError
from uchenik.winquiet import run as quiet_run

MODEL_NAME = "sherpa-onnx-streaming-zipformer-small-ru-vosk-int8-2025-08-16"
MODEL_URL = (
    "https://github.com/k2-fsa/sherpa-onnx/releases/download/asr-models/"
    + MODEL_NAME
    + ".tar.bz2"
)
MODEL_SHA256 = "6ba68a01ff3c5445aaf2d61e9b97b026f1149dcc9049d11af3f44f55176341d8"
MODEL_FILES = ("tokens.txt", "encoder.int8.onnx", "decoder.onnx", "joiner.int8.onnx", "bpe.model")
FILE_SIZES = {
    "tokens.txt": 6388,
    "encoder.int8.onnx": 26_214_060,
    "decoder.onnx": 2_093_080,
    "joiner.int8.onnx": 259_417,
    "bpe.model": 246_184,
}
FILE_SHA256 = {
    "tokens.txt": "93bbbc0bae6b78c0bbb743d4aa9fded3bb5ff3aac5f0200e3a769a5a05e0fdf6",
    "encoder.int8.onnx": "e0db705e94ec35d803b1df4f40cda23d064e1142977c80ab288430b109777a9d",
    "decoder.onnx": "89b3088a9e20e1ef7f2e85ce1a3478afe6a9c4ac57369cabcc4beb8e95328ea0",
    "joiner.int8.onnx": "b55784b071ab7512eab4c7c44e4f5478284ef33c83562cc6a249b972515a31e5",
    "bpe.model": "c7a756aeb3550417d6b2ed3efde9a7aa3eea54787d4eac011e9cce6090c9c64a",
}
FILE_MIRROR_ROOTS = (
    "https://hf-mirror.com/csukuangfj/" + MODEL_NAME + "/resolve/main/",
    "https://huggingface.co/csukuangfj/" + MODEL_NAME + "/resolve/main/",
)
ASR_REPOSITORY_ENV = "UCHENIK_ASR_REPOSITORY"
GH_TAG = "voice-ru-model"
GH_ASSET = MODEL_NAME + ".tar.bz2"
MODEL_HINT = "около 23 МБ"
ARCHIVE_BYTES = 24_110_855
MAX_ARCHIVE_BYTES = 40_000_000
MAX_MEMBER_BYTES = 40_000_000
MAX_EXTRACT_BYTES = 80_000_000
_TOKEN_ENV = ("GH_TOKEN", "GITHUB_TOKEN", "GH_ENTERPRISE_TOKEN", "GITHUB_ENTERPRISE_TOKEN")
_OFFLINE = "Нет интернета. Распознавание не скачалось. Писать текстом можно сразу."
_UNREACHABLE = "Сайт с распознаванием не открывается. Писать текстом можно сразу."
_BOTH = "Не удалось скачать распознавание: сайт недоступен, запасные адреса тоже. Писать текстом можно сразу."
_CHECKSUM = "Файл распознавания скачался с ошибкой. Контрольная сумма не сошлась."


def _ascii_path(path: Path) -> bool:
    try:
        str(path).encode("ascii")
    except UnicodeEncodeError:
        return False
    return True


def _bundled_model() -> Path | None:
    if not getattr(sys, "frozen", False):
        return None
    folder = Path(getattr(sys, "_MEIPASS", "")) / "models" / MODEL_NAME
    if all((folder / name).is_file() for name in MODEL_FILES):
        return folder
    return None


def _public_model_root() -> Path:
    if sys.platform == "win32":
        base = Path(os.environ.get("PUBLIC") or r"C:\Users\Public")
        return base / "Uchenik" / "models"
    return data_dir() / "models"


def model_root() -> Path:
    return data_dir() / "models"


def model_dir() -> Path:
    """Каталог модели. На Windows с кириллицей в пути копия лежит в латинском каталоге."""
    bundled = _bundled_model()
    downloaded = model_root() / MODEL_NAME
    source = bundled or downloaded
    if _ascii_path(source):
        return source
    dest = _public_model_root() / MODEL_NAME
    try:
        if not all((dest / name).is_file() for name in MODEL_FILES) and source.is_dir():
            dest.mkdir(parents=True, exist_ok=True)
            for name in MODEL_FILES:
                src = source / name
                if src.is_file():
                    shutil.copy2(src, dest / name)
    except OSError:
        return source
    return dest


def model_ready() -> bool:
    folder = model_dir()
    if all((folder / name).is_file() and (folder / name).stat().st_size == FILE_SIZES[name] for name in MODEL_FILES):
        return True
    marker = model_root() / f"{MODEL_NAME}.sha256"
    if not marker.is_file():
        return False
    try:
        stamp = marker.read_text(encoding="utf-8").strip()
    except OSError:
        return False
    return stamp == MODEL_SHA256 and all((folder / name).is_file() for name in MODEL_FILES)


def download_state() -> dict:
    path = _progress_path()
    if not path.is_file() or path.is_symlink():
        return {"phase": "idle", "received": 0, "total": 0, "message": ""}
    try:
        found = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return {"phase": "idle", "received": 0, "total": 0, "message": ""}
    if not isinstance(found, dict):
        return {"phase": "idle", "received": 0, "total": 0, "message": ""}
    message = str(found.get("message") or "")
    if "http://" in message or "https://" in message or "\\" in message or "/" in message:
        message = _BOTH
    return {
        "phase": str(found.get("phase") or "idle"),
        "received": int(found.get("received") or 0),
        "total": int(found.get("total") or 0),
        "message": message,
    }


def ensure_model(*, fetch=None, url: str = MODEL_URL, digest: str = MODEL_SHA256, sources=None) -> Path:
    if digest == MODEL_SHA256 and model_ready():
        _progress("ready", 0, 0, "")
        return model_dir()
    if fetch is not None:
        payload = fetch(url)
        return _install_archive(payload, digest)
    plan = sources if sources is not None else _sources()
    errors: list[VoiceError] = []
    for source in plan:
        try:
            kind, payload = source()
        except VoiceError as exc:
            errors.append(exc)
            _progress("failed", 0, 0, str(exc))
            continue
        try:
            if kind == "files":
                return _install_files(payload)
            return _install_archive(payload, digest)
        except VoiceError as exc:
            errors.append(exc)
            _progress("failed", 0, 0, str(exc))
    message = _combined(errors)
    _progress("failed", 0, 0, message)
    raise VoiceError(message)


def extract_model(payload: bytes, folder: Path) -> None:
    folder.mkdir(parents=True, exist_ok=True)
    try:
        archive = tarfile.open(fileobj=io.BytesIO(payload), mode="r:*")
    except tarfile.TarError as exc:
        raise VoiceError("Файл распознавания скачался с ошибкой. Попробуй ещё раз.") from exc
    total = 0
    with archive:
        members = []
        for member in archive.getmembers():
            if member.issym() or member.islnk() or member.isdev():
                raise VoiceError("Файл распознавания скачался с ошибкой. Попробуй ещё раз.")
            pure = Path(member.name)
            if pure.is_absolute() or ".." in pure.parts:
                raise VoiceError("Файл распознавания скачался с ошибкой. Попробуй ещё раз.")
            if member.isdir():
                continue
            relative = _safe_relative(member.name)
            if relative is None:
                raise VoiceError("Файл распознавания скачался с ошибкой. Попробуй ещё раз.")
            if not member.isfile():
                raise VoiceError("Файл распознавания скачался с ошибкой. Попробуй ещё раз.")
            if member.size > MAX_MEMBER_BYTES or member.size < 0:
                raise VoiceError("Файл распознавания слишком большой. Попробуй ещё раз позже.")
            total += member.size
            if total > MAX_EXTRACT_BYTES:
                raise VoiceError("Файл распознавания слишком большой. Попробуй ещё раз позже.")
            member.name = relative.as_posix()
            members.append(member)
        kwargs = {"filter": "data"} if hasattr(tarfile, "data_filter") else {}
        archive.extractall(folder, members=members, **kwargs)


def _safe_relative(name: str) -> Path | None:
    pure = Path(name)
    if pure.is_absolute() or ".." in pure.parts:
        return None
    parts = [part for part in pure.parts if part not in {"", "."}]
    if not parts:
        return None
    if parts[0] == MODEL_NAME:
        parts = parts[1:]
    if not parts or ".." in parts:
        return None
    return Path(*parts)


def _check_url(url: str) -> None:
    parts = urlsplit(url)
    host = (parts.hostname or "").lower()
    if parts.scheme == "https" and host:
        return
    if parts.scheme == "http" and host in {"127.0.0.1", "localhost"}:
        return
    raise VoiceError("Не удалось скачать распознавание речи.")


def progress_text(received: int, total: int) -> str:
    whole = max(1, round((total or ARCHIVE_BYTES) / (1024 * 1024)))
    got = max(0, round(received / (1024 * 1024)))
    if got > whole:
        got = whole
    return f"Скачано {got} из {whole} МБ"


def _sources():
    plan = [_github_archive, _mirror_files]
    repository = os.environ.get(ASR_REPOSITORY_ENV, "").strip()
    if repository and _safe_repo(repository) and shutil.which("gh"):
        plan.append(_gh_release)
    return tuple(plan)


def _github_archive():
    _progress("downloading", 0, ARCHIVE_BYTES, "Скачиваю распознавание речи…")
    return "archive", _download(MODEL_URL, ARCHIVE_BYTES)


def _mirror_files():
    _progress("downloading", 0, _file_total(), "Основной адрес не открылся. Пробую запасной.")
    blobs = {}
    done = 0
    total = _file_total()
    for name in MODEL_FILES:
        blobs[name] = _mirror_file(name, done, total)
        done += len(blobs[name])
    return "files", blobs


def _file_total() -> int:
    return sum(FILE_SIZES[name] for name in MODEL_FILES)


def _mirror_file(name: str, done: int, total: int) -> bytes:
    last: VoiceError | None = None
    for root in FILE_MIRROR_ROOTS:
        try:
            return _download(root + name, total, already=done, limit=FILE_SIZES[name] + 1024)
        except VoiceError as exc:
            last = exc
    raise last or VoiceError(_UNREACHABLE)


def _gh_release():
    _progress("downloading", 0, ARCHIVE_BYTES, "Пробую копию из твоего закрытого выпуска.")
    gh = shutil.which("gh")
    repository = os.environ.get(ASR_REPOSITORY_ENV, "").strip()
    if not gh or not repository or not _safe_repo(repository) or not _safe_name(GH_TAG) or not _safe_name(GH_ASSET):
        raise VoiceError("Запасная копия через вход ученика недоступна.")
    folder = model_root() / "incoming"
    if folder.is_symlink():
        raise VoiceError("Запасная копия через вход ученика недоступна.")
    folder.mkdir(parents=True, exist_ok=True)
    target = folder / GH_ASSET
    if target.is_symlink():
        raise VoiceError("Запасная копия через вход ученика недоступна.")
    env = {key: value for key, value in os.environ.items() if key not in _TOKEN_ENV}
    env["GH_PROMPT_DISABLED"] = "1"
    try:
        result = quiet_run(
            [gh, "release", "download", GH_TAG, "--repo", repository, "--pattern", GH_ASSET, "--dir", str(folder), "--clobber"],
            capture_output=True,
            text=True,
            timeout=180,
            env=env,
            check=False,
        )
    except subprocess.TimeoutExpired as exc:
        raise VoiceError(_OFFLINE) from exc
    except OSError as exc:
        raise VoiceError("Запасная копия в закрытом выпуске не открылась.") from exc
    if result.returncode != 0 or not target.is_file() or target.is_symlink():
        raise VoiceError("Запасная копия в закрытом выпуске не открылась.")
    try:
        target.resolve().relative_to(folder.resolve())
    except ValueError as exc:
        raise VoiceError("Запасная копия в закрытом выпуске не открылась.") from exc
    data = target.read_bytes()
    try:
        target.unlink()
    except OSError:
        pass
    return "archive", data


def _download(url: str, total_hint: int, already: int = 0, limit: int | None = None) -> bytes:
    import urllib.request

    _check_url(url)
    ceiling = limit or MAX_ARCHIVE_BYTES
    request = urllib.request.Request(url, headers={"User-Agent": "UchenikVoice/0.1"})
    try:
        response = urllib.request.urlopen(request, timeout=20)
    except VoiceError:
        raise
    except Exception as exc:
        raise _network_error(exc) from exc
    try:
        length = response.headers.get("Content-Length")
        total = int(length) if length and length.isdigit() else total_hint
        chunks = []
        received = 0
        while True:
            try:
                chunk = response.read(1 << 16)
            except Exception as exc:
                raise _network_error(exc) from exc
            if not chunk:
                break
            received += len(chunk)
            if received > ceiling or already + received > MAX_ARCHIVE_BYTES:
                raise VoiceError("Файл распознавания слишком большой. Попробуй ещё раз позже.")
            chunks.append(chunk)
            _progress("downloading", already + received, max(total, already + total_hint), progress_text(already + received, max(total_hint, already + total)))
    finally:
        response.close()
    return b"".join(chunks)


def _install_archive(payload, digest: str) -> Path:
    if not isinstance(payload, (bytes, bytearray)):
        raise VoiceError(_CHECKSUM)
    if len(payload) > MAX_ARCHIVE_BYTES:
        raise VoiceError("Файл распознавания слишком большой. Попробуй ещё раз позже.")
    _progress("checking", len(payload), len(payload), "Проверяю контрольную сумму…")
    if hashlib.sha256(payload).hexdigest() != digest:
        raise VoiceError(_CHECKSUM)
    folder = model_dir()
    if folder.exists():
        _clear_dir(folder)
    extract_model(bytes(payload), folder)
    if not all((folder / name).is_file() for name in MODEL_FILES):
        _clear_dir(folder)
        raise VoiceError("В скачанном распознавании не хватает файлов. Попробуй ещё раз.")
    _finish(folder, digest)
    return folder


def _install_files(blobs) -> Path:
    if not isinstance(blobs, dict):
        raise VoiceError(_CHECKSUM)
    _progress("checking", 0, 0, "Проверяю контрольную сумму…")
    folder = model_dir()
    if folder.exists():
        _clear_dir(folder)
    folder.mkdir(parents=True, exist_ok=True)
    for name in MODEL_FILES:
        data = blobs.get(name)
        if not isinstance(data, (bytes, bytearray)) or hashlib.sha256(data).hexdigest() != FILE_SHA256[name]:
            _clear_dir(folder)
            raise VoiceError(_CHECKSUM)
        (folder / name).write_bytes(data)
    _finish(folder, MODEL_SHA256)
    return folder


def _finish(folder: Path, digest: str) -> None:
    (folder / "NOTICE.txt").write_text(
        "Модель речи alphacep/vosk-model-small-streaming-ru, лицензия Apache-2.0.\n"
        "Сборка для распознавания на этом компьютере. В установщик не входит.\n",
        encoding="utf-8",
    )
    (model_root() / f"{MODEL_NAME}.sha256").write_text(digest + "\n", encoding="utf-8")
    _progress("ready", 0, 0, "")


def _combined(errors: list[VoiceError]) -> str:
    if errors and all(str(item) == _OFFLINE for item in errors):
        return _OFFLINE
    if any(str(item) == _CHECKSUM for item in errors):
        return _CHECKSUM
    return _BOTH


def _network_error(exc: BaseException) -> VoiceError:
    if _is_offline(exc):
        return VoiceError(_OFFLINE)
    return VoiceError(_UNREACHABLE)


def _is_offline(exc: BaseException) -> bool:
    import urllib.error

    if isinstance(exc, (TimeoutError, socket.timeout, socket.gaierror, ConnectionError)):
        return True
    if isinstance(exc, urllib.error.URLError) and not isinstance(exc, urllib.error.HTTPError):
        return _is_offline(exc.reason) or True
    text = str(exc).lower()
    return "timed out" in text or "name or service not known" in text or "network is unreachable" in text


def _progress(phase: str, received: int, total: int, message: str) -> None:
    path = _progress_path()
    path.parent.mkdir(parents=True, exist_ok=True)
    temporary = path.with_suffix(".tmp")
    temporary.write_text(
        json.dumps({"phase": phase, "received": received, "total": total, "message": message}, ensure_ascii=False),
        encoding="utf-8",
    )
    temporary.replace(path)


def _progress_path() -> Path:
    return model_root() / "download.json"


def _safe_repo(value: str) -> bool:
    parts = value.split("/")
    return len(parts) == 2 and all(part and all(ch.isalnum() or ch in "._-" for ch in part) for part in parts)


def _safe_name(value: str) -> bool:
    return bool(value) and all(ch.isalnum() or ch in "._-" for ch in value)


def _clear_dir(folder: Path) -> None:
    if not folder.exists():
        return
    for path in sorted(folder.rglob("*"), reverse=True):
        if path.is_file() or path.is_symlink():
            path.unlink()
        elif path.is_dir():
            path.rmdir()
    if folder.exists():
        folder.rmdir()
