"""Проверка выпуска: хеш файла и подпись списка хешей.

Сертификат не покупается. Подпись — Ed25519. Закрытый ключ в программу
и в репозиторий не входит. Пока открытый ключ не положен рядом с программой,
выпуск не считается проверенным и к установке не предлагается.
"""

from __future__ import annotations

import hashlib
from pathlib import Path

_OVERRIDE: str | None = None
_OVERRIDE_SET = False


def use_public_key(raw: str | None) -> None:
    global _OVERRIDE, _OVERRIDE_SET
    _OVERRIDE = raw
    _OVERRIDE_SET = True


def reset_public_key() -> None:
    global _OVERRIDE, _OVERRIDE_SET
    _OVERRIDE = None
    _OVERRIDE_SET = False


def load_public_key() -> str:
    if _OVERRIDE_SET:
        return _OVERRIDE or ""
    path = Path(__file__).with_name("update_public.key")
    if not path.is_file() or path.is_symlink():
        return ""
    return path.read_text(encoding="utf-8")


def file_sha256(path: Path) -> str:
    digest = hashlib.sha256()
    with path.open("rb") as handle:
        for chunk in iter(lambda: handle.read(1024 * 1024), b""):
            digest.update(chunk)
    return digest.hexdigest()


def parse_sums(text: str, filename: str) -> str:
    # Один точный файл — одна строка: дубликат нельзя трактовать по порядку.
    import re

    matches = []
    for line in text.splitlines():
        parts = line.split()
        if parts and parts[-1] == filename:
            if len(parts) != 2 or not re.fullmatch(r"[0-9a-fA-F]{64}", parts[0]):
                return ""
            matches.append(parts[0].lower())
    return matches[0] if len(matches) == 1 else ""


def checksum_line(digest: str, filename: str) -> bytes:
    return f"{digest}  {filename}\n".encode("utf-8")


def _b64_line(text: str) -> bytes:
    import base64

    for line in text.splitlines():
        stripped = line.strip()
        if stripped and not stripped.startswith("untrusted comment:") and not stripped.startswith("trusted comment:"):
            try:
                return base64.b64decode(stripped)
            except Exception:
                continue
    return b""


def _public_key_bytes(public_text: str) -> bytes:
    raw = _b64_line(public_text)
    if len(raw) != 42 or raw[:2] != b"Ed":
        return b""
    return raw[10:]


def _secret_seed(secret_text: str) -> tuple[bytes, bytes]:
    """Секрет minisign без пароля. Содержимое ключа наружу не отдаём."""
    import base64

    lines = [
        line.strip()
        for line in secret_text.replace("\r\n", "\n").splitlines()
        if line.strip() and not line.strip().startswith("untrusted comment:")
    ]
    if not lines:
        raise ValueError("Секрет подписи не разобран.")
    try:
        raw = base64.b64decode(lines[0])
    except Exception as exc:
        raise ValueError("Секрет подписи не разобран.") from exc
    if len(raw) < 158 or raw[:2] != b"Ed" or raw[2:4] != b"\x00\x00":
        raise ValueError("Секрет подписи не разобран. Нужен ключ minisign без пароля.")
    return raw[62:94], raw[54:62]


def sign_minisign(message: bytes, secret_text: str, comment: str = "uchenik") -> str:
    """Подпись в формате minisign. Считает её библиотека cryptography, не своя арифметика."""
    import base64

    from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PrivateKey

    seed, keynum = _secret_seed(secret_text)
    private = Ed25519PrivateKey.from_private_bytes(seed)
    signature = private.sign(hashlib.blake2b(message).digest())
    comment_sig = private.sign(signature + comment.encode("utf-8"))
    blob = base64.b64encode(b"ED" + keynum + signature).decode("ascii")
    return "\n".join(
        [
            "untrusted comment: signature from minisign secret key",
            blob,
            "trusted comment: " + comment,
            base64.b64encode(comment_sig).decode("ascii"),
            "",
        ]
    )


def verify_minisign(message: bytes, signature: bytes | str | None, public_text: str) -> str:
    """Проверка подписи minisign (предхеш Blake2b). Подпись создаёт программа minisign."""
    if not signature:
        return "missing"
    if not public_text:
        return "no_key"
    try:
        text = signature.decode("utf-8") if isinstance(signature, bytes) else signature
    except UnicodeDecodeError:
        return "bad"
    lines = [line for line in text.splitlines() if line.strip()]
    if len(lines) < 4:
        return "bad"
    import base64

    try:
        blob = base64.b64decode(lines[1])
        comment = lines[2].split(": ", 1)[1]
        comment_sig = base64.b64decode(lines[3])
        public = _b64_line(public_text)
    except Exception:
        return "bad"
    if len(blob) != 74 or blob[:2] != b"ED" or len(public) != 42 or public[:2] != b"Ed":
        return "bad"
    if blob[2:10] != public[2:10] or len(comment_sig) != 64:
        return "bad"
    signature_bytes = blob[10:]
    try:
        from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PublicKey

        key = Ed25519PublicKey.from_public_bytes(public[10:])
        key.verify(signature_bytes, hashlib.blake2b(message).digest())
        key.verify(comment_sig, signature_bytes + comment.encode("utf-8"))
    except Exception:
        return "bad"
    return "ok"


def verdict(path: Path, filename: str, sums_text: str, signature: bytes | None) -> dict:
    digest = parse_sums(sums_text, filename)
    actual = file_sha256(path) if path.is_file() else ""
    hash_ok = bool(digest) and digest == actual
    signature_state = verify_minisign(sums_text.encode("utf-8"), signature, load_public_key()) if digest else "missing"
    verified = hash_ok and signature_state == "ok"
    return {
        "hash_ok": hash_ok,
        "signature": signature_state,
        "verified": verified,
    }
