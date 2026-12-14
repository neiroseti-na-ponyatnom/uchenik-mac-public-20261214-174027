"""Файл секрета Telegram.

На обычных системах его читает только владелец (режим 0600).
На Windows chmod так не работает: файл лежит в LOCALAPPDATA
этой учётной записи, содержимое закрывается DPAPI, а доступ — ACL
только текущего пользователя. Если DPAPI недоступен, остаётся ACL.
Без хотя бы одной из этих защит файл не оставляем.
"""

from __future__ import annotations

import os
import stat
import sys
from pathlib import Path

SEAL_PREFIX = b"UCHENIK-DPAPI1\n"
_API_NAME = "telegram.api"


def secret_root(platform: str, env: dict, home: Path) -> Path:
    override = env.get("UCHENIK_HOME")
    if override:
        return Path(override)
    if platform == "win32":
        base = env.get("LOCALAPPDATA") or str(home / "AppData" / "Local")
        return Path(base) / "Uchenik"
    if platform == "darwin":
        return home / "Library" / "Application Support" / "Uchenik"
    return home / ".local" / "share" / "uchenik"


def secret_dir() -> Path:
    path = secret_root(sys.platform, dict(os.environ), Path.home())
    path.mkdir(parents=True, exist_ok=True)
    return path


def secret_path(name: str = _API_NAME) -> Path:
    _check_name(name)
    return secret_dir() / name


def write_secret(name: str, payload: bytes) -> Path:
    _check_name(name)
    path = secret_path(name)
    if path.is_symlink():
        raise ValueError("Файл секрета — ссылка. Он не перезаписан.")
    blob, _sealed = _seal(payload)
    chosen = blob
    _write_bytes(path, chosen)
    if _read_back(name) != payload:
        chosen = payload
        _write_bytes(path, chosen)
    if _read_back(name) != payload:
        try:
            path.unlink()
        except OSError:
            pass
        raise ValueError("Секрет записан, но этот же пользователь его не открывает. Файл удалён.")
    try:
        tighten(path)
    except Exception:
        pass
    if _read_back(name) != payload:
        _write_bytes(path, chosen)
    return path


def _write_bytes(path: Path, blob: bytes) -> None:
    flags = os.O_WRONLY | os.O_CREAT | os.O_TRUNC
    if hasattr(os, "O_NOFOLLOW"):
        flags |= os.O_NOFOLLOW
    fd = os.open(path, flags, 0o600)
    try:
        view = memoryview(blob)
        while view:
            written = os.write(fd, view)
            if written <= 0:
                raise OSError("write")
            view = view[written:]
    finally:
        os.close(fd)


def _read_back(name: str) -> bytes | None:
    try:
        return read_secret(name)
    except Exception:
        return None


def read_secret(name: str = _API_NAME) -> bytes | None:
    path = secret_path(name)
    if path.is_symlink() or not path.is_file():
        return None
    try:
        return _open_seal(path.read_bytes())
    except OSError:
        return None


def delete_secret(name: str = _API_NAME) -> None:
    path = secret_path(name)
    if path.is_symlink():
        raise ValueError("Файл секрета — ссылка. Он не удалён.")
    if path.exists():
        path.unlink()


def is_private(path: Path) -> bool:
    """Файл не для чужих: на Windows DPAPI или ACL, иначе режим без группы и остальных."""
    if not path.is_file() or path.is_symlink():
        return False
    if sys.platform == "win32":
        try:
            sealed = path.read_bytes().startswith(SEAL_PREFIX)
        except OSError:
            sealed = False
        if sealed:
            return True
        return _user_only_safe(path)
    return path.stat().st_mode & 0o077 == 0


def is_user_only(path: Path) -> bool:
    if sys.platform != "win32":
        return path.is_file() and not path.is_symlink() and path.stat().st_mode & 0o077 == 0
    user = (os.environ.get("USERNAME") or "").lower()
    code, output = _icacls(path)
    lowered = output.lower()
    if code == 0 and user and user in lowered and "everyone" not in lowered:
        return True
    try:
        return _dacl_is_current_user(path)
    except (OSError, OverflowError, TypeError, ValueError):
        return False
    except Exception as exc:
        if exc.__class__.__name__ != "ArgumentError":
            raise
        return False


def _icacls(path: Path, *args: str) -> tuple[int, str]:
    import subprocess

    try:
        from uchenik.winquiet import run as quiet_run

        completed = quiet_run(
            ["icacls", str(path), *args],
            capture_output=True,
            text=True,
            check=False,
        )
    except OSError:
        return 1, ""
    return completed.returncode, (completed.stdout or "") + (completed.stderr or "")


def _grant_with_icacls(path: Path) -> bool:
    user = os.environ.get("USERNAME") or ""
    if not user:
        return False
    # Не снимаем наследование: на Windows это легко закрывает файл от того, кто его создал.
    return _icacls(path, "/grant", f"{user}:(R,W)")[0] == 0


def tighten(path: Path) -> None:
    if sys.platform == "win32":
        _grant_only_current_user(path)
        return
    os.chmod(path, stat.S_IRUSR | stat.S_IWUSR)


def _check_name(name: str) -> None:
    if not name or name != Path(name).name or name.startswith("."):
        raise ValueError("Некорректное имя файла.")


def _seal(payload: bytes) -> tuple[bytes, bool]:
    if sys.platform != "win32":
        return payload, False
    try:
        blob = _dpapi_encrypt(payload)
        opened = _bytes(_dpapi_decrypt(blob))
        if opened != payload:
            return payload, False
        return SEAL_PREFIX + _bytes(blob), True
    except Exception:
        return payload, False


def _bytes(value) -> bytes:
    if isinstance(value, bytes):
        return value
    if isinstance(value, bytearray):
        return bytes(value)
    if isinstance(value, str):
        return value.encode("latin1")
    return bytes(value)


def _open_seal(blob: bytes) -> bytes:
    if not blob.startswith(SEAL_PREFIX):
        return blob
    if sys.platform != "win32":
        raise OSError("Файл зашифрован средствами Windows.")
    return _dpapi_decrypt(blob[len(SEAL_PREFIX) :])


def _dpapi_encrypt(data: bytes) -> bytes:
    return _dpapi(data, protect=True)


def _dpapi_decrypt(data: bytes) -> bytes:
    return _dpapi(data, protect=False)


def _dpapi(data: bytes, *, protect: bool) -> bytes:
    try:
        import win32crypt
    except ImportError:
        win32crypt = None
    if win32crypt is not None:
        if protect:
            blob = win32crypt.CryptProtectData(data, None, None, None, None, 0x01)
            if not blob:
                raise OSError("DPAPI")
            return _bytes(blob)
        _description, plain = win32crypt.CryptUnprotectData(data, None, None, None, 0x01)
        return _bytes(plain)
    return _dpapi_ctypes(data, protect=protect)


def _dpapi_ctypes(data: bytes, *, protect: bool) -> bytes:
    import ctypes
    from ctypes import wintypes

    class DATA_BLOB(ctypes.Structure):
        _fields_ = [("cbData", wintypes.DWORD), ("pbData", ctypes.POINTER(ctypes.c_char))]

    crypt32 = ctypes.WinDLL("crypt32", use_last_error=True)
    kernel32 = ctypes.WinDLL("kernel32", use_last_error=True)
    kernel32.LocalFree.argtypes = [ctypes.c_void_p]
    kernel32.LocalFree.restype = ctypes.c_void_p
    call = crypt32.CryptProtectData if protect else crypt32.CryptUnprotectData
    call.argtypes = [
        ctypes.POINTER(DATA_BLOB),
        ctypes.c_void_p,
        ctypes.POINTER(DATA_BLOB),
        ctypes.c_void_p,
        ctypes.c_void_p,
        wintypes.DWORD,
        ctypes.POINTER(DATA_BLOB),
    ]
    call.restype = wintypes.BOOL
    source = ctypes.create_string_buffer(data)
    incoming = DATA_BLOB(len(data), ctypes.cast(source, ctypes.POINTER(ctypes.c_char)))
    outgoing = DATA_BLOB()
    flags = 0x01  # без окна
    if not call(ctypes.byref(incoming), None, None, None, None, flags, ctypes.byref(outgoing)):
        raise OSError("DPAPI")
    try:
        return ctypes.string_at(outgoing.pbData, outgoing.cbData)
    finally:
        kernel32.LocalFree(outgoing.pbData)


def _grant_only_current_user(path: Path) -> None:
    if _grant_with_icacls(path):
        return
    import ctypes
    from ctypes import wintypes

    advapi32 = ctypes.WinDLL("advapi32", use_last_error=True)
    kernel32 = ctypes.WinDLL("kernel32", use_last_error=True)
    _windows_ready(advapi32)
    token, sid, holder = _current_sid(advapi32, kernel32)
    try:
        sid_len = advapi32.GetLengthSid(sid)
        acl = ctypes.create_string_buffer(8 + 8 + sid_len)
        if not advapi32.InitializeAcl(acl, len(acl), 2):
            raise OSError("ACL")
        access = 0x00120089 | 0x00120116 | 0x00010000 | 0x00020000 | 0x00100000
        if not advapi32.AddAccessAllowedAce(acl, 2, access, sid):
            raise OSError("ACL")
        status = advapi32.SetNamedSecurityInfoW(
            str(path),
            1,
            0x4 | 0x80000000,
            None,
            None,
            ctypes.cast(acl, ctypes.c_void_p),
            None,
        )
        if status != 0:
            raise OSError("ACL")
    finally:
        kernel32.CloseHandle(token)
        del holder


def _dacl_is_current_user(path: Path) -> bool:
    import ctypes
    from ctypes import wintypes

    advapi32 = ctypes.WinDLL("advapi32", use_last_error=True)
    kernel32 = ctypes.WinDLL("kernel32", use_last_error=True)
    kernel32.LocalFree.argtypes = [ctypes.c_void_p]
    kernel32.LocalFree.restype = ctypes.c_void_p
    _windows_ready(advapi32)
    token, sid, holder = _current_sid(advapi32, kernel32)
    descriptor = ctypes.c_void_p()
    dacl = ctypes.c_void_p()
    try:
        status = advapi32.GetNamedSecurityInfoW(
            str(path),
            1,
            0x4,
            None,
            None,
            ctypes.byref(dacl),
            None,
            ctypes.byref(descriptor),
        )
        if status != 0 or not dacl:
            return False

        class ACL_SIZE(ctypes.Structure):
            _fields_ = [("AceCount", wintypes.DWORD), ("AclBytesInUse", wintypes.DWORD), ("AclBytesFree", wintypes.DWORD)]

        info = ACL_SIZE()
        if not advapi32.GetAclInformation(dacl, ctypes.byref(info), ctypes.sizeof(info), 2):
            return False
        if info.AceCount < 1:
            return False
        allowed = 0
        for index in range(info.AceCount):
            ace = ctypes.c_void_p()
            if not advapi32.GetAce(dacl, index, ctypes.byref(ace)):
                return False
            header = ctypes.cast(ace, ctypes.POINTER(ctypes.c_ubyte))
            ace_type = header[0]
            if ace_type != 0:
                continue
            ace_sid = ctypes.c_void_p(ace.value + 8)
            if not advapi32.EqualSid(ace_sid, sid):
                return False
            allowed += 1
        return allowed >= 1
    finally:
        if descriptor:
            kernel32.LocalFree(descriptor)
        kernel32.CloseHandle(token)
        del holder


def _user_only_safe(path: Path) -> bool:
    try:
        return is_user_only(path)
    except Exception:
        return False


def _pointer_size():
    import ctypes

    return ctypes.c_uint64 if ctypes.sizeof(ctypes.c_void_p) == 8 else ctypes.c_uint32


def _current_sid(advapi32, kernel32):
    import ctypes
    from ctypes import wintypes

    # Псевдодескриптор процесса — это -1. В знаковый HANDLE он не влезает.
    wide = _pointer_size()
    kernel32.GetCurrentProcess.argtypes = []
    kernel32.GetCurrentProcess.restype = wide
    kernel32.CloseHandle.argtypes = [wintypes.HANDLE]
    kernel32.CloseHandle.restype = wintypes.BOOL
    advapi32.OpenProcessToken.argtypes = [wide, wintypes.DWORD, ctypes.POINTER(wintypes.HANDLE)]
    advapi32.OpenProcessToken.restype = wintypes.BOOL
    token = wintypes.HANDLE()
    if not advapi32.OpenProcessToken(kernel32.GetCurrentProcess(), 0x0008, ctypes.byref(token)):
        raise OSError("SID")

    class SID_AND_ATTRIBUTES(ctypes.Structure):
        _fields_ = [("Sid", ctypes.c_void_p), ("Attributes", wintypes.DWORD)]

    class TOKEN_USER(ctypes.Structure):
        _fields_ = [("User", SID_AND_ATTRIBUTES)]

    needed = wintypes.DWORD()
    advapi32.GetTokenInformation(token, 1, None, 0, ctypes.byref(needed))
    holder = ctypes.create_string_buffer(needed.value)
    if not advapi32.GetTokenInformation(token, 1, holder, needed, ctypes.byref(needed)):
        kernel32.CloseHandle(token)
        raise OSError("SID")
    user = ctypes.cast(holder, ctypes.POINTER(TOKEN_USER)).contents
    return token, user.User.Sid, holder


# Сигнатуры ставим при вызове на Windows: на других системах этих библиотек нет.
def _bind_acl(advapi32) -> None:
    import ctypes
    from ctypes import wintypes

    advapi32.GetLengthSid.argtypes = [ctypes.c_void_p]
    advapi32.GetLengthSid.restype = wintypes.DWORD
    advapi32.InitializeAcl.argtypes = [ctypes.c_void_p, wintypes.DWORD, wintypes.DWORD]
    advapi32.InitializeAcl.restype = wintypes.BOOL
    advapi32.AddAccessAllowedAce.argtypes = [ctypes.c_void_p, wintypes.DWORD, wintypes.DWORD, ctypes.c_void_p]
    advapi32.AddAccessAllowedAce.restype = wintypes.BOOL
    advapi32.SetNamedSecurityInfoW.argtypes = [
        wintypes.LPWSTR,
        wintypes.DWORD,
        wintypes.DWORD,
        ctypes.c_void_p,
        ctypes.c_void_p,
        ctypes.c_void_p,
        ctypes.c_void_p,
    ]
    advapi32.SetNamedSecurityInfoW.restype = wintypes.DWORD
    advapi32.GetNamedSecurityInfoW.argtypes = [
        wintypes.LPWSTR,
        wintypes.DWORD,
        wintypes.DWORD,
        ctypes.c_void_p,
        ctypes.c_void_p,
        ctypes.POINTER(ctypes.c_void_p),
        ctypes.c_void_p,
        ctypes.POINTER(ctypes.c_void_p),
    ]
    advapi32.GetNamedSecurityInfoW.restype = wintypes.DWORD
    advapi32.GetAclInformation.argtypes = [ctypes.c_void_p, ctypes.c_void_p, wintypes.DWORD, wintypes.DWORD]
    advapi32.GetAclInformation.restype = wintypes.BOOL
    advapi32.GetAce.argtypes = [ctypes.c_void_p, wintypes.DWORD, ctypes.POINTER(ctypes.c_void_p)]
    advapi32.GetAce.restype = wintypes.BOOL
    advapi32.EqualSid.argtypes = [ctypes.c_void_p, ctypes.c_void_p]
    advapi32.EqualSid.restype = wintypes.BOOL
    advapi32.OpenProcessToken.argtypes = [wintypes.HANDLE, wintypes.DWORD, ctypes.POINTER(wintypes.HANDLE)]
    advapi32.OpenProcessToken.restype = wintypes.BOOL
    advapi32.GetTokenInformation.argtypes = [
        wintypes.HANDLE,
        wintypes.DWORD,
        ctypes.c_void_p,
        wintypes.DWORD,
        ctypes.POINTER(wintypes.DWORD),
    ]
    advapi32.GetTokenInformation.restype = wintypes.BOOL


_BOUND = False


def _windows_ready(advapi32) -> None:
    global _BOUND
    if not _BOUND:
        _bind_acl(advapi32)
        _BOUND = True
