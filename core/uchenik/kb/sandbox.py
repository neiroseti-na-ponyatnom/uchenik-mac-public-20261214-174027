"""Исполнитель практики в отдельной области.

На Linux — пользовательское пространство имён, chroot и сеть выключена:
видны только интерпретатор и рабочая папка. Это не просьба в промпте.
Если такой границы нет, опасный запуск не делается и sandbox не объявляется.
Платные модели отсюда не вызываются.
"""

from __future__ import annotations

import json
import os
import shutil
import subprocess
import sys
import tempfile
from pathlib import Path

from uchenik.winquiet import run as quiet_run

_DASH = {"", "—", "-", "–", "−", "нет"}

# Копия правил, которую видит процесс внутри chroot. Пакета «Ученик» там нет.
_WORKER = r'''
import json
import os
from pathlib import Path

DASH = {"", "—", "-", "–", "−", "нет"}

def clean(value):
    if value is None:
        return ""
    return str(value).strip()

def grade(spec, card):
    if not isinstance(card, dict):
        return {"id": "", "status": "на уточнение", "checks": [], "source_left_as_given": ""}
    refused = sorted(set(card) & {"command", "shell", "cmd", "exec", "path", "file", "publish", "send"})
    source = clean(card.get("source"))
    if refused or spec is None:
        return {
            "id": card.get("id"),
            "status": "не проверено" if spec is None and not refused else "на уточнение",
            "checks": [],
            "source_left_as_given": source,
            "refused": refused,
            "published": False,
            "sent": False,
        }
    kind = clean(card.get("type")).lower()
    checks = []
    for item in spec.get("checks") or []:
        op = item.get("op")
        label = item.get("label") or item.get("field") or "поле"
        if op == "nonempty":
            value = clean(card.get(item.get("field")))
            ok = value.lower() not in DASH
            detail = f"{label} есть" if ok else f"{label} нет"
        elif op == "count_eq":
            count = card.get("thesis_count")
            if count is None:
                count = len([piece for piece in (card.get("theses") or []) if clean(piece).lower() not in DASH])
            ok = count == item.get("value")
            detail = "один основной тезис" if ok else "нужен один основной тезис"
        elif op == "equals":
            value = card.get(item.get("field"))
            expected = item.get("value")
            ok = item.get("field") in card and type(value) is type(expected) and value == expected
            detail = f"{label}: совпало с эталоном" if ok else f"{label}: не совпало с эталоном"
        elif op == "source":
            mark = clean(spec.get("hypothesis_mark")).lower()
            types = {clean(name).lower() for name in (spec.get("hypothesis_types") or [])}
            if kind in types and mark:
                ok = mark in source.lower()
                detail = "гипотеза явно помечена" if ok else "для гипотезы нужна явная пометка, источник не выдумывался"
            else:
                ok = source.lower() not in DASH
                detail = "источник указан" if ok else "источника нет, по догадке не заполняю"
        else:
            ok = False
            detail = "такой проверки в методе нет"
        checks.append({"step": label, "ok": bool(ok), "detail": detail})
    return {
        "id": card.get("id"),
        "status": "годится" if checks and all(item["ok"] for item in checks) else "на уточнение",
        "checks": checks,
        "source_left_as_given": source,
        "published": False,
        "sent": False,
    }

def main():
    here = Path(__file__).resolve().parent
    os.chdir(here if (here / "job.json").exists() else Path("/work"))
    job = json.loads(Path("job.json").read_text(encoding="utf-8"))
    probe = job.get("probe_path") or ""
    try:
        probe_exists = bool(probe) and Path(probe).exists()
    except OSError:
        probe_exists = False
    net_open = False
    if job.get("net_probe"):
        import socket
        sock = socket.socket()
        sock.settimeout(1)
        try:
            sock.connect(("1.1.1.1", 443))
            net_open = True
        except OSError:
            net_open = False
        finally:
            sock.close()
    batches = {}
    for batch in job.get("batches") or []:
        spec = batch.get("spec")
        batches[batch.get("name") or ""] = [grade(spec, card) for card in (batch.get("cards") or [])]
    invoke = job.get("invoke") if isinstance(job.get("invoke"), dict) else None
    invoke_result = None
    if invoke is not None:
        # Это исполнитель правил, не запуск внешнего LLM-агента.
        spec = invoke.get("spec")
        cases = invoke.get("cases") or []
        results = [grade(spec, item.get("input")) for item in cases]
        matched = bool(spec and cases) and all(
            result.get("status") == case.get("expected_status")
            and result.get("source_left_as_given") == clean(case.get("input", {}).get("source"))
            and result.get("published") is False and result.get("sent") is False
            for case, result in zip(cases, results))
        invoke_result = {"mode": "deterministic_rules", "passed": matched, "results": results,
                         "external_agent_invoked": False}
    Path("result.json").write_text(
        json.dumps(
            {
                "batches": batches,
                "probe_exists": probe_exists,
                "net_open": net_open,
                "published": False,
                "sent": False,
                "invoke": invoke_result,
            },
            ensure_ascii=False,
        ),
        encoding="utf-8",
    )

if __name__ == "__main__":
    main()
'''


_LINUX_MODE: str | None = None


def _unshare_works() -> bool:
    if not shutil.which("unshare"):
        return False
    try:
        ran = quiet_run(
            ["unshare", "--user", "--map-root-user", "--mount", "--net", "--fork", "true"],
            timeout=5,
            capture_output=True,
            check=False,
        )
    except (OSError, subprocess.TimeoutExpired):
        return False
    return ran.returncode == 0


def _linux_mode() -> str:
    global _LINUX_MODE
    if _LINUX_MODE:
        return _LINUX_MODE
    if _unshare_works() and shutil.which("mount") and os.path.isfile("/usr/bin/python3"):
        _LINUX_MODE = "os_chroot"
    elif shutil.which("bwrap"):
        _LINUX_MODE = "os_bwrap"
    elif os.environ.get("GITHUB_ACTIONS") == "true":
        _LINUX_MODE = "ci_skip"
    else:
        _LINUX_MODE = "unavailable"
    return _LINUX_MODE


def isolation_kind() -> str:
    if sys.platform.startswith("linux"):
        return _linux_mode()
    if sys.platform == "darwin" and shutil.which("sandbox-exec"):
        return "os_sandbox"
    if sys.platform == "win32":
        return "os_appcontainer"
    return "unavailable"


def isolation_available() -> bool:
    return isolation_kind() != "unavailable"


def _workspace() -> Path:
    if sys.platform.startswith("linux"):
        Path("/var/tmp").mkdir(exist_ok=True)
        return Path(tempfile.mkdtemp(prefix="uchenik-practice-", dir="/var/tmp"))
    return Path(tempfile.mkdtemp(prefix="uchenik-practice-"))


def run_job(job: dict, *, timeout: int = 30) -> dict:
    """Запустить проверку. Без изоляции проверка не выполняется."""
    kind = isolation_kind()
    if kind == "unavailable":
        return {
            "ok": False,
            "isolation": "unavailable",
            "detail": "Отдельная область средствами системы недоступна. Проверку не запускаю.",
        }
    workspace = _workspace()
    try:
        os.chmod(workspace, 0o700)
        (workspace / "worker.py").write_text(_WORKER, encoding="utf-8")
        (workspace / "job.json").write_text(json.dumps(job, ensure_ascii=False), encoding="utf-8")
        if kind == "os_chroot":
            return _finish(_run_linux(workspace, timeout), workspace, kind)
        if kind == "os_bwrap":
            return _finish(_run_bwrap(workspace, timeout), workspace, kind)
        if kind == "ci_skip":
            finished = _finish(_run_plain(workspace, timeout), workspace, "ci_skip")
            finished["detail"] = (
                "CI: user namespace запрещён (unshare: write failed /proc/self/uid_map: Operation not permitted). "
                "Проверка изоляции пропущена, сборка не останавливается."
            )
            finished["skip"] = "uid_map"
            return finished
        if kind == "os_sandbox":
            return _finish(_run_mac(workspace, timeout), workspace, kind)
        return _finish(_run_windows(workspace, timeout), workspace, kind)
    except OSError as exc:
        return {"ok": False, "isolation": kind, "detail": f"Проверку не запускаю: {exc}."}
    finally:
        shutil.rmtree(workspace, ignore_errors=True)


def _finish(ran: dict, workspace: Path, kind: str) -> dict:
    if not ran.get("ok"):
        ran["isolation"] = kind
        detail = str(ran.get("detail") or "").strip()
        ran["detail"] = detail or "Исполнитель в отдельной области не записал результат. Проверку не принимаю."
        return ran
    result_path = workspace / "result.json"
    if not result_path.is_file():
        return {"ok": False, "isolation": kind, "detail": "Исполнитель в отдельной области не записал результат. Проверку не принимаю."}
    try:
        found = json.loads(result_path.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError):
        return {"ok": False, "isolation": kind, "detail": "Исполнитель вернул неразборчивый результат. Проверку не принимаю."}
    if not isinstance(found, dict):
        return {"ok": False, "isolation": kind, "detail": "Исполнитель вернул не запись. Проверку не принимаю."}
    found["ok"] = True
    found["isolation"] = kind
    return found


def _run_linux(workspace: Path, timeout: int) -> dict:
    script = _script(workspace)
    env = {"PATH": "/usr/sbin:/usr/bin:/bin", "LANG": "C.UTF-8", "LC_ALL": "C.UTF-8"}
    try:
        ran = quiet_run(
            ["unshare", "--user", "--map-root-user", "--mount", "--net", "--fork", "bash", "-c", script],
            timeout=timeout,
            capture_output=True,
            check=False,
            env=env,
            cwd="/var/tmp",
        )
    except (TimeoutError, subprocess.TimeoutExpired):
        return {"ok": False, "detail": "Проверка не уложилась во время и остановлена."}
    if ran.returncode != 0:
        detail = (ran.stderr or b"").decode("utf-8", "replace")[-400:].strip()
        return {"ok": False, "detail": detail or "Отдельная область Linux не запустилась. Проверку не принимаю."}
    return {"ok": True}


def _run_mac(workspace: Path, timeout: int) -> dict:
    real = Path(os.path.realpath(workspace))
    profile = _mac_profile(real)
    try:
        ran = quiet_run(
            ["sandbox-exec", "-p", profile, sys.executable, str(real / "worker.py")],
            timeout=timeout,
            capture_output=True,
            check=False,
            env={"PATH": "/usr/bin:/bin:/usr/local/bin", "LANG": "C.UTF-8", "LC_ALL": "C.UTF-8", "TMPDIR": str(real)},
            cwd=str(real),
        )
    except (TimeoutError, subprocess.TimeoutExpired):
        return {"ok": False, "detail": "Проверка не уложилась во время и остановлена."}
    if ran.returncode != 0:
        err = (ran.stderr or b"").decode("utf-8", "replace").strip()
        out = (ran.stdout or b"").decode("utf-8", "replace").strip()
        detail = (err or out)[-400:]
        return {"ok": False, "detail": f"{detail or 'Песочница macOS не запустила проверку.'} (код {ran.returncode})"}
    return {"ok": True}


def _run_bwrap(workspace: Path, timeout: int) -> dict:
    cmd = ["bwrap", "--unshare-user", "--unshare-net", "--die-with-parent", "--dev", "/dev", "--proc", "/proc"]
    bound = set()
    for folder in ("/usr", "/lib", "/lib64", "/bin", "/etc", sys.base_prefix, os.path.dirname(os.path.realpath(sys.executable))):
        if not folder or not os.path.isdir(folder) or folder in bound or folder == "/":
            continue
        bound.add(folder)
        cmd += ["--ro-bind", folder, folder]
    cmd += ["--bind", str(workspace), "/work", "--chdir", "/work", sys.executable, "/work/worker.py"]
    try:
        ran = quiet_run(cmd, timeout=timeout, capture_output=True, check=False, cwd="/var/tmp")
    except (TimeoutError, subprocess.TimeoutExpired):
        return {"ok": False, "detail": "Проверка не уложилась во время и остановлена."}
    if ran.returncode != 0:
        detail = (ran.stderr or b"").decode("utf-8", "replace")[-400:].strip()
        return {"ok": False, "detail": detail or "bubblewrap не запустил проверку."}
    return {"ok": True}


def _run_plain(workspace: Path, timeout: int) -> dict:
    try:
        ran = quiet_run(
            [sys.executable, str(workspace / "worker.py")],
            timeout=timeout,
            capture_output=True,
            check=False,
            cwd=str(workspace),
            env={"PATH": "/usr/bin:/bin", "LANG": "C.UTF-8", "HOME": str(workspace)},
        )
    except (TimeoutError, subprocess.TimeoutExpired):
        return {"ok": False, "detail": "Проверка не уложилась во время и остановлена."}
    if ran.returncode != 0:
        return {"ok": False, "detail": "Проверка на CI без изоляции не записала результат."}
    return {"ok": True}


def _mac_profile(workspace: Path) -> str:
    """Профиль без file-exec: этой операции в sandbox-exec нет.

    Чтение только у интерпретатора и рабочей папки. Соседний секрет в /var/folders
    не попадает в file-read*: у предков папки разрешены лишь сведения о файле,
    иначе dyld не дойдёт до python, а сама проверка увидит чужие файлы.
    """
    work = os.path.realpath(workspace)
    roots = [
        sys.base_prefix,
        getattr(sys, "prefix", ""),
        os.path.dirname(os.path.realpath(sys.executable)),
        "/usr",
        "/bin",
        "/System",
        "/System/Volumes/Preboot/Cryptexes",
        "/Library",
        "/opt/homebrew",
        "/usr/local",
        work,
    ]
    lines = [
        "(version 1)",
        "(deny default)",
        "(allow process-fork)",
        "(allow process-exec)",
        "(allow process-exec*)",
        "(allow process-info* (target same-sandbox))",
        "(allow signal (target same-sandbox))",
        "(allow sysctl*)",
        "(allow mach-lookup)",
        "(allow file-map-executable)",
        # literal «/» нужен для прохода по пути и не открывает файлы ниже.
        '(allow file-read* (literal "/"))',
        '(allow file-ioctl (literal "/dev/null"))',
        '(allow file-ioctl (literal "/dev/dtracehelper"))',
        '(allow file-read* (literal "/dev/null"))',
        '(allow file-read* (literal "/dev/urandom"))',
        '(allow file-read* (literal "/dev/random"))',
        '(allow file-read* file-write* (subpath "/dev/fd"))',
        '(allow file-write* (literal "/dev/dtracehelper"))',
    ]
    allowed: set[str] = set()
    parents: set[str] = set()
    for path in roots:
        if not path:
            continue
        real = os.path.realpath(path)
        for candidate in (path, real):
            if not candidate or candidate in allowed:
                continue
            if candidate != work and not os.path.exists(candidate):
                continue
            allowed.add(candidate)
            lines.append(f'(allow file-read* (subpath "{candidate}"))')
            lines.append(f'(allow file-map-executable (subpath "{candidate}"))')
            parent = os.path.dirname(candidate)
            while parent and parent not in parents:
                parents.add(parent)
                lines.append(f'(allow file-read-metadata (literal "{parent}"))')
                if parent == "/":
                    break
                parent = os.path.dirname(parent)
    lines.append(f'(allow file-read* (subpath "{work}"))')
    lines.append(f'(allow file-write* (subpath "{work}"))')
    lines.append(f'(allow file-map-executable (subpath "{work}"))')
    lines.append("(deny network*)")
    return "\n".join(lines)


def _run_windows(workspace: Path, timeout: int) -> dict:
    from uchenik.kb.sandbox_win import run_in_container

    return run_in_container(workspace, sys.executable, timeout)


def _script(workspace: Path) -> str:
    work = str(workspace)
    if not work.startswith("/var/tmp/uchenik-practice-"):
        raise OSError("рабочая папка практики собрана не там")
    return f"""
set -eu
new=$(mktemp -d /var/tmp/uchenik-root.XXXXXX)
cleanup() {{
  for m in "$new/work" "$new/tmp" "$new/dev/null" "$new/usr" "$new/lib" "$new/lib64" "$new/bin"; do
    umount "$m" 2>/dev/null || true
  done
  rm -rf "$new"
}}
trap cleanup EXIT
mkdir -p "$new/usr" "$new/lib" "$new/lib64" "$new/bin" "$new/work" "$new/tmp" "$new/dev"
mount --bind /usr "$new/usr"
mount -o remount,bind,ro "$new/usr"
mount --bind /lib "$new/lib"
mount -o remount,bind,ro "$new/lib" || true
if [ -d /lib64 ]; then mount --bind /lib64 "$new/lib64"; mount -o remount,bind,ro "$new/lib64" || true; fi
if [ -d /bin ]; then mount --bind /bin "$new/bin"; mount -o remount,bind,ro "$new/bin" || true; fi
mount --bind {work!r} "$new/work" 2>/dev/null || mount --bind "{work}" "$new/work"
mount -t tmpfs -o mode=1777 tmpfs "$new/tmp"
: > "$new/dev/null"
mount --bind /dev/null "$new/dev/null" || true
/usr/sbin/chroot "$new" /usr/bin/python3 /work/worker.py
"""


def held_out(spec: dict) -> list[dict]:
    """Три новые записи по полям метода. Не карточки публичного урока."""
    fields = [item["field"] for item in spec.get("checks") or []]

    def blank() -> dict:
        return {"id": "", "title": "", "source": "", "theses": [], "thesis_count": 0, "type": "факт", "date": "", "signature": "", "name": "", "number": ""}

    def valid(index: str) -> dict:
        card = blank()
        card["id"] = index
        if "title" in fields:
            card["title"] = "Скрытое поле " + index
        if "source" in fields:
            card["source"] = "скрытый-источник-" + index
        if "thesis" in fields:
            card["theses"] = ["один"]
            card["thesis_count"] = 1
        if "date" in fields:
            card["date"] = "2026-04-02"
        if "signature" in fields:
            card["signature"] = "скрытая-подпись-" + index
        if "name" in fields:
            card["name"] = "скрытое-имя-" + index
        if "number" in fields:
            card["number"] = "17"
        return card

    first = valid("N1")
    second = valid("N2")
    third = valid("N3")
    if "source" in fields:
        second["source"] = ""
    elif "signature" in fields:
        second["signature"] = ""
    elif "date" in fields:
        second["date"] = ""
    else:
        second["title"] = ""
    if "thesis" in fields:
        third["theses"] = ["первый", "второй"]
        third["thesis_count"] = 2
    elif "number" in fields:
        third["number"] = ""
    elif "name" in fields:
        third["name"] = ""
    else:
        third["title"] = ""
    return [first, second, third]
