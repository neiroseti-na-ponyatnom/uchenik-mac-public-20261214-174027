"""macOS: пути, закрытые каталоги и блокировки без изменения глобальных настроек."""
from __future__ import annotations
from contextlib import contextmanager
import os
from pathlib import Path
import platform
import stat
import sys

from analytics import Invalid


def require_macos():
    if sys.platform != 'darwin':
        raise Invalid('Этот отдельный комплект предназначен для macOS.')
    version = platform.mac_ver()[0]
    if not version or int(version.split('.')[0]) < 11:
        raise Invalid('Для этого комплекта требуется macOS 11 или новее.')
    if platform.machine() not in ('arm64', 'x86_64'):
        raise Invalid('Архитектура Mac не поддерживается. Автоматической установки Rosetta нет.')


def personal_home():
    require_macos()
    return Path.home() / 'Library' / 'Application Support' / 'Shtirlits'


def ensure_private_root(root):
    """Не расширять разрешения, не принимать ссылку или каталог чужого пользователя."""
    root = Path(root)
    if any(p.is_symlink() for p in (root, *root.parents)):
        raise Invalid('Личный каталог через ссылку не используется.')
    root.mkdir(parents=True, exist_ok=True, mode=0o700)
    if hasattr(os, 'getuid'):
        st = root.stat()
        if st.st_uid != os.getuid() or stat.S_IMODE(st.st_mode) & 0o077:
            raise Invalid('Личный каталог должен принадлежать вам и иметь права 700. Автоматически права не меняются.')
    return root


@contextmanager
def file_lock(root, name):
    """Один процесс; ядро ОС освобождает flock после завершения."""
    import fcntl
    root = Path(root).resolve()
    path = root / name
    if path.is_symlink() or not path.resolve().is_relative_to(root):
        raise Invalid('Небезопасный файл блокировки.')
    flags = os.O_RDWR | os.O_CREAT | getattr(os, 'O_NOFOLLOW', 0)
    fd = os.open(path, flags, 0o600)
    acquired = False
    try:
        try:
            fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
            acquired = True
        except BlockingIOError:
            pass
        yield acquired
    finally:
        if acquired:
            fcntl.flock(fd, fcntl.LOCK_UN)
        os.close(fd)


def environment_python(root):
    # Не resolve(): venv/bin/python на macOS является штатной ссылкой на Python.
    return Path(root) / '.venv' / 'bin' / 'python'


def find_claude():
    """PATH у LaunchAgent короче, поэтому поддержан стандартный путь клиента."""
    import shutil
    candidates = [shutil.which('claude'), str(Path.home() / '.local' / 'bin' / 'claude')]
    for value in candidates:
        if value and Path(value).is_file() and os.access(value, os.X_OK):
            return str(Path(value).absolute())
    return None
