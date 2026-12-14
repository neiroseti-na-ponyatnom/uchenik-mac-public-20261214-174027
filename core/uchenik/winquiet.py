"""На Windows дочерние процессы не открывают чёрное окно консоли."""

from __future__ import annotations

import subprocess
import sys


def _flags(kwargs: dict) -> dict:
    flag = getattr(subprocess, "CREATE_NO_WINDOW", 0)
    if sys.platform == "win32" and flag:
        kwargs["creationflags"] = int(kwargs.get("creationflags") or 0) | flag
    return kwargs


def run(args, **kwargs):
    return subprocess.run(args, **_flags(kwargs))


def popen(args, **kwargs):
    return subprocess.Popen(args, **_flags(kwargs))


def check_output(args, **kwargs):
    return subprocess.check_output(args, **_flags(kwargs))
