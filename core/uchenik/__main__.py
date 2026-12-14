from __future__ import annotations

import json
import os
import sys
import time


def _rss_mib() -> float | None:
    try:
        if sys.platform == "win32":
            import subprocess

            output = subprocess.check_output(
                ["powershell", "-NoProfile", "-Command", f"(Get-Process -Id {os.getpid()}).WorkingSet64"],
                text=True,
                timeout=15,
            )
            return int(output.strip()) / (1024 * 1024)
        if sys.platform == "darwin":
            import subprocess

            output = subprocess.check_output(["ps", "-o", "rss=", "-p", str(os.getpid())], text=True, timeout=10)
            return int(output.strip()) / 1024
        for line in open("/proc/self/status", encoding="utf-8"):
            if line.startswith("VmRSS:"):
                return int(line.split()[1]) / 1024
    except (OSError, ValueError, subprocess.SubprocessError):
        return None
    return None


def measure() -> int:
    started = time.perf_counter()
    from uchenik.store import connect

    db = connect()
    db.execute("select 1").fetchone()
    db.close()
    time.sleep(0.2)
    elapsed = time.perf_counter() - started
    rss = _rss_mib()
    report = {
        "cold_start_seconds": round(elapsed, 3),
        "idle_rss_mib": None if rss is None else round(rss, 2),
        "goal_cold_start_seconds": 4,
        "goal_idle_rss_mib": 150,
        "product": True,
        "paid_calls": 0,
    }
    report["ok"] = elapsed <= 4 and (rss is None or rss <= 150)
    print(json.dumps(report, ensure_ascii=False))
    return 0 if report["ok"] else 1


def profile() -> int:
    """Замер покоя ядра против порогов комплекта. Числа пишем как есть, платных вызовов нет."""
    started = time.perf_counter()
    from uchenik.store import connect

    db = connect()
    db.execute("select 1").fetchone()
    db.close()
    elapsed = time.perf_counter() - started
    rss = _rss_mib()
    report = {
        "idle_rss_mib": None if rss is None else round(rss, 2),
        "startup_seconds": round(elapsed, 3),
        "goal_idle_rss_mib": 450,
        "goal_active_rss_mib": 1800,
        "goal_startup_seconds": 10,
        "cpu_note": "Доля CPU всего занятия измеряется на Windows и Mac в сборке, не одним ядром.",
        "paid_calls": 0,
    }
    report["ok"] = (rss is None or rss <= 450) and elapsed <= 10
    print(json.dumps(report, ensure_ascii=False))
    return 0 if report["ok"] else 1


def session() -> int:
    """Короткий замер занятия: локальная база, без нейросети. Порог комплекта 1800 МиБ."""
    started = time.perf_counter()
    samples = []
    from uchenik.store import connect

    for _ in range(3):
        db = connect()
        db.execute("select 1").fetchone()
        db.close()
        samples.append(_rss_mib())
        time.sleep(0.2)
    numbers = [item for item in samples if item is not None]
    peak = max(numbers) if numbers else None
    report = {
        "kind": "session",
        "seconds": round(time.perf_counter() - started, 3),
        "peak_rss_mib": None if peak is None else round(peak, 2),
        "goal_active_rss_mib": 1800,
        "paid_calls": 0,
    }
    report["ok"] = peak is None or peak <= 1800
    print(json.dumps(report, ensure_ascii=False))
    return 0 if report["ok"] else 1


def _bundle_check(out_path: str) -> int:
    report = {"shtirlits": False, "sherpa": False, "browser": False, "mcp": False, "audio": True, "telegram_bot": False}
    try:
        from aiogram import Bot, Dispatcher, Router
        report["telegram_bot"] = all(callable(item) for item in (Bot, Dispatcher, Router))
    except Exception as exc:
        report["telegram_bot_error"] = exc.__class__.__name__
    try:
        from uchenik.telegram_use import tools_dir

        folder = tools_dir()
        report["shtirlits"] = (folder / "desktop_login.py").is_file()
    except Exception as exc:
        report["shtirlits_error"] = exc.__class__.__name__
    try:
        import sherpa_onnx  # noqa: F401

        report["sherpa"] = True
    except Exception as exc:
        report["sherpa_error"] = exc.__class__.__name__
    try:
        from uchenik.browser import find_browser
        from playwright.sync_api import sync_playwright
        from importlib.resources import files
        driver = files("playwright") / "driver"
        report["browser"] = (callable(find_browser) and callable(sync_playwright)
                             and (driver / ("node.exe" if sys.platform == "win32" else "node")).is_file()
                             and (driver / "package" / "cli.js").is_file())
    except Exception as exc:
        report["browser_error"] = exc.__class__.__name__
    try:
        import mcp.server.fastmcp  # noqa: F401
        from mcp import ClientSession, StdioServerParameters
        from mcp.client.stdio import stdio_client

        report["mcp"] = all(callable(item) for item in (ClientSession, StdioServerParameters, stdio_client))
    except Exception as exc:
        report["mcp_error"] = exc.__class__.__name__
    if sys.platform == "win32":
        try:
            import pyaudiowpatch  # noqa: F401
            from uchenik.process_loopback_win import _loopback_api
            report["audio"] = callable(_loopback_api()["open"])
        except Exception as exc:
            report["audio"] = False
            report["audio_error"] = exc.__class__.__name__
    report["ok"] = all(report[name] for name in ("shtirlits", "sherpa", "browser", "mcp", "audio", "telegram_bot"))
    Path = __import__("pathlib").Path
    Path(out_path).write_text(json.dumps(report, ensure_ascii=False), encoding="utf-8")
    return 0 if report["ok"] else 1


def _telegram_probe(folder: str, out_path: str) -> int:
    from uchenik.telegram_use import probe_login

    message = probe_login(folder)
    bad = ("не лежат в поставке", "ImportError", "ModuleNotFoundError", "зависимости комплекта")
    ok = message != "connected" and not any(part in message for part in bad)
    Path = __import__("pathlib").Path
    Path(out_path).write_text(json.dumps({"ok": ok, "message": message}, ensure_ascii=False), encoding="utf-8")
    return 0 if ok else 1


def main() -> None:
    # Не спрашивать системный прокси: на macOS это запрос локальной сети.
    os.environ["NO_PROXY"] = "*"
    os.environ["no_proxy"] = "*"
    if hasattr(sys.stdout, "reconfigure"):
        sys.stdout.reconfigure(encoding="utf-8")
    args = sys.argv[1:]
    if len(args) == 3 and args[0] == '--mac-vad-probe':
        from uchenik.mac_probe import vad_file
        raise SystemExit(vad_file(args[1], args[2]))
    if args and args[0] == "--wgc-frame-worker":
        from uchenik.window_capture import wgc_frame_worker
        # Немедленный выход исключает повторный вход/разрушение WGC в ядре.
        os._exit(wgc_frame_worker(*args[1:]) if len(args) == 3 else 2)
    if len(args) == 2 and args[0] == "--practice-probe":
        from pathlib import Path
        from uchenik.kb.sandbox import run_job
        job = {"batches": [{"name": "probe", "spec": {"checks": [{"op": "nonempty", "field": "title"}]},
                             "cards": [{"id": "synthetic", "title": "Проверочная карточка"}]}]}
        result = run_job(job)
        Path(args[1]).write_text(json.dumps(result, ensure_ascii=False), encoding="utf-8")
        raise SystemExit(0 if result.get("ok") else 1)
    if len(args) == 2 and args[0] == "--practice-worker":
        from pathlib import Path
        from uchenik.kb.sandbox import _WORKER
        workspace = Path(args[1])
        if workspace.is_symlink() or not workspace.is_dir() or not workspace.name.startswith("uchenik-practice-"):
            raise SystemExit(2)
        # Только встроенный worker, не исполнение скрипта или команды из задания.
        exec(compile(_WORKER, "<uchenik-practice-worker>", "exec"), {"__name__": "__main__", "__file__": str(workspace / "worker.py")})
        raise SystemExit(0)
    if len(args) == 4 and args[0] == "--extract-document":
        from uchenik.document_text import worker
        raise SystemExit(worker(*args[1:]))
    if args == ["mcp"]:
        from uchenik.mcp_server import main as mcp_main

        mcp_main()
        return
    if args == ["--measure"]:
        raise SystemExit(measure())
    if args == ["--profile"]:
        raise SystemExit(profile())
    if args == ["--session"]:
        raise SystemExit(session())
    if args == ["voice-fetch"]:
        from uchenik.voice.audio import VoiceError
        from uchenik.voice.model import ensure_model

        try:
            ensure_model()
        except VoiceError as exc:
            print(str(exc), file=sys.stderr)
            raise SystemExit(1) from exc
        raise SystemExit(0)
    if args and args[0] == "bundle-check" and len(args) == 2:
        raise SystemExit(_bundle_check(args[1]))
    if args and args[0] == "telegram-probe" and len(args) == 3:
        raise SystemExit(_telegram_probe(args[1], args[2]))
    if len(args) == 3 and args[0] == "voice-transcribe":
        from uchenik.voice.worker import transcribe_cli

        raise SystemExit(transcribe_cli(args[1], args[2]))
    from uchenik.server import serve

    serve()


if __name__ == "__main__":
    main()
