"""Windows AppContainer: права только на временную папку упражнения.

Не меняет ACL установленного Python, пакета Ученика или чужих каталогов.
Любая ошибка создания контейнера/JobObject блокирует запуск, без fallback.
"""
from __future__ import annotations
import os
import shutil
import subprocess
import sys
import uuid
from pathlib import Path

ALREADY_EXISTS = 0x800700B7

def hresult_code(hr: int) -> int:
    return int(hr) & 0xFFFFFFFF

def hresult_ok(hr: int) -> bool:
    return hresult_code(hr) == 0


def _local_runtime(workspace: Path) -> tuple[list[str], bool]:
    """Копия только программного runtime внутрь области упражнения; не личного home."""
    folder = workspace / "runtime"
    folder.mkdir()
    if getattr(sys, "frozen", False):
        supplied = Path(getattr(sys, "_MEIPASS", "")) / "practice-runtime"
        if not (supplied / "python.exe").is_file() or not (supplied / "Lib" / "encodings").is_dir():
            raise OSError("В поставке отсутствует отдельный runtime практики")
        shutil.copytree(supplied, folder, dirs_exist_ok=True, symlinks=False)
        return [str(folder / "python.exe"), "-I", "-S", str(workspace / "worker.py")], True
    base = Path(sys.base_prefix)
    original = base / "python.exe"
    if not original.is_file() or original.is_symlink() or not (base / "Lib").is_dir():
        raise OSError("нет локального runtime для отдельной копии")
    shutil.copy2(original, folder / "python.exe")
    for pattern in ("python*.dll", "vcruntime*.dll"):
        for source in base.glob(pattern):
            if source.is_file() and not source.is_symlink():
                shutil.copy2(source, folder / source.name)
    shutil.copytree(base / "Lib", folder / "Lib", symlinks=False,
                    ignore=shutil.ignore_patterns("site-packages", "__pycache__", "test", "tests", "idlelib", "tkinter", "turtledemo", "ensurepip"))
    if (base / "DLLs").is_dir():
        shutil.copytree(base / "DLLs", folder / "DLLs", symlinks=False)
    return [str(folder / "python.exe"), "-I", "-S", str(workspace / "worker.py")], False


def run_in_container(workspace: Path, python: str, timeout: int) -> dict:
    if sys.platform != "win32":
        return {"ok": False, "detail": "Это не Windows. Проверку не запускаю."}
    try:
        root = workspace.resolve(strict=True)
        if workspace.is_symlink() or not root.name.startswith("uchenik-practice-"):
            raise OSError("неподходящая отдельная папка упражнения")
        command, frozen = _local_runtime(root)
        return _run(root, command, timeout)
    except (OSError, ValueError, subprocess.SubprocessError):
        return {"ok": False, "detail": "Не удалось запустить изолированную проверку Windows. Общие права компьютера не менялись; обычный запуск вместо контейнера не выполнялся."}


def _run(workspace: Path, command: list[str], timeout: int) -> dict:
    import ctypes as c
    from ctypes import wintypes as w
    kernel = c.WinDLL("kernel32", use_last_error=True)
    userenv = c.WinDLL("userenv", use_last_error=True)
    advapi = c.WinDLL("advapi32", use_last_error=True)

    class CAPS(c.Structure):
        _fields_ = [("sid", c.c_void_p), ("capabilities", c.c_void_p), ("count", w.DWORD), ("reserved", w.DWORD)]
    class STARTUP(c.Structure):
        _fields_ = [("cb", w.DWORD), ("reserved", w.LPWSTR), ("desktop", w.LPWSTR), ("title", w.LPWSTR),
                    ("x",w.DWORD),("y",w.DWORD),("xsize",w.DWORD),("ysize",w.DWORD),("xchars",w.DWORD),("ychars",w.DWORD),
                    ("fill",w.DWORD),("flags",w.DWORD),("show",w.WORD),("reserved2size",w.WORD),("reserved2",c.c_void_p),
                    ("stdin",w.HANDLE),("stdout",w.HANDLE),("stderr",w.HANDLE)]
    class STARTUP_EX(c.Structure):
        _fields_ = [("startup", STARTUP), ("attributes", c.c_void_p)]
    class PROCESS(c.Structure):
        _fields_ = [("process",w.HANDLE),("thread",w.HANDLE),("pid",w.DWORD),("tid",w.DWORD)]
    class IO_COUNTERS(c.Structure):
        _fields_ = [(key,c.c_ulonglong) for key in ("readops","writeops","otherops","readbytes","writebytes","otherbytes")]
    class BASIC_LIMIT(c.Structure):
        _fields_ = [("process_time",c.c_longlong),("job_time",c.c_longlong),("flags",w.DWORD),
                    ("min_working",c.c_size_t),("max_working",c.c_size_t),("active",w.DWORD),
                    ("affinity",c.c_size_t),("priority",w.DWORD),("scheduling",w.DWORD)]
    class LIMIT(c.Structure):
        _fields_ = [("basic",BASIC_LIMIT),("io",IO_COUNTERS),("process_memory",c.c_size_t),
                    ("job_memory",c.c_size_t),("peak_process",c.c_size_t),("peak_job",c.c_size_t)]
    signatures = [
        (userenv.CreateAppContainerProfile,[w.LPCWSTR,w.LPCWSTR,w.LPCWSTR,c.c_void_p,w.DWORD,c.POINTER(c.c_void_p)],c.c_long),
        (userenv.DeleteAppContainerProfile,[w.LPCWSTR],c.c_long),
        (advapi.ConvertSidToStringSidW,[c.c_void_p,c.POINTER(c.c_void_p)],w.BOOL),
        (advapi.FreeSid,[c.c_void_p],c.c_void_p),
        (kernel.LocalFree,[c.c_void_p],c.c_void_p),
        (kernel.CloseHandle,[w.HANDLE],w.BOOL),
        (kernel.InitializeProcThreadAttributeList,[c.c_void_p,w.DWORD,w.DWORD,c.POINTER(c.c_size_t)],w.BOOL),
        (kernel.UpdateProcThreadAttribute,[c.c_void_p,w.DWORD,c.c_size_t,c.c_void_p,c.c_size_t,c.c_void_p,c.c_void_p],w.BOOL),
        (kernel.DeleteProcThreadAttributeList,[c.c_void_p],None),
        (kernel.CreateProcessW,[w.LPCWSTR,w.LPWSTR,c.c_void_p,c.c_void_p,w.BOOL,w.DWORD,c.c_void_p,w.LPCWSTR,c.POINTER(STARTUP_EX),c.POINTER(PROCESS)],w.BOOL),
        (kernel.CreateJobObjectW,[c.c_void_p,w.LPCWSTR],w.HANDLE),
        (kernel.SetInformationJobObject,[w.HANDLE,c.c_int,c.c_void_p,w.DWORD],w.BOOL),
        (kernel.AssignProcessToJobObject,[w.HANDLE,w.HANDLE],w.BOOL),
        (kernel.ResumeThread,[w.HANDLE],w.DWORD),
        (kernel.WaitForSingleObject,[w.HANDLE,w.DWORD],w.DWORD),
        (kernel.GetExitCodeProcess,[w.HANDLE,c.POINTER(w.DWORD)],w.BOOL),
        (kernel.TerminateProcess,[w.HANDLE,w.UINT],w.BOOL),
        (kernel.TerminateJobObject,[w.HANDLE,w.UINT],w.BOOL),
    ]
    for function, args, result in signatures:
        function.argtypes, function.restype = args, result
    name = "UchenikPractice-" + uuid.uuid4().hex
    sid, sid_text = c.c_void_p(), c.c_void_p()
    process = PROCESS()
    job = None
    attributes = None
    profile_created = False
    try:
        hr = userenv.CreateAppContainerProfile(name, name, "Временная практика Ученика", None, 0, c.byref(sid))
        if not hresult_ok(hr) or not sid.value:
            raise OSError("контейнер не создан")
        profile_created = True
        if not advapi.ConvertSidToStringSidW(sid, c.byref(sid_text)):
            raise OSError("SID контейнера недоступен")
        principal = c.wstring_at(sid_text)
        icacls = str(Path(os.environ.get("SystemRoot", r"C:\Windows")) / "System32" / "icacls.exe")
        # Единственная цель изменения ACL — созданная папка упражнения.
        for arguments in ([icacls, str(workspace), "/grant", "*" + principal + ":(OI)(CI)M", "/T", "/C"],
                          [icacls, str(workspace), "/setintegritylevel", "(OI)(CI)L", "/T", "/C"]):
            done = subprocess.run(arguments, capture_output=True, timeout=60, creationflags=0x08000000)
            if done.returncode != 0:
                raise OSError("локальные права упражнения не установлены")
        size = c.c_size_t()
        kernel.InitializeProcThreadAttributeList(None, 1, 0, c.byref(size))
        attributes = c.create_string_buffer(size.value)
        if not kernel.InitializeProcThreadAttributeList(attributes, 1, 0, c.byref(size)):
            attributes = None
            raise OSError("атрибуты контейнера недоступны")
        caps = CAPS(sid, None, 0, 0)
        if not kernel.UpdateProcThreadAttribute(attributes, 0, 0x20009, c.byref(caps), c.sizeof(caps), None, None):
            raise OSError("сеть контейнера не ограничена")
        startup = STARTUP_EX();startup.startup.cb = c.sizeof(startup)
        startup.attributes = c.cast(attributes, c.c_void_p)
        env = {"SystemRoot":os.environ.get("SystemRoot",r"C:\Windows"),"TEMP":str(workspace),"TMP":str(workspace),
               "USERPROFILE":str(workspace),"APPDATA":str(workspace),"LOCALAPPDATA":str(workspace),
               "HOME":str(workspace),"PYTHONUTF8":"1","PYTHONNOUSERSITE":"1"}
        environment = c.create_unicode_buffer("\0".join(key + "=" + value for key,value in sorted(env.items())) + "\0\0")
        cmdline = c.create_unicode_buffer(subprocess.list2cmdline(command))
        if not kernel.CreateProcessW(command[0], cmdline, None, None, False, 0x08000000|0x00080000|0x00000004|0x400,
                                     environment, str(workspace), c.byref(startup), c.byref(process)):
            raise OSError("контейнер не запустился")
        job = kernel.CreateJobObjectW(None, None)
        if not job:
            raise OSError("JobObject не создан")
        limits = LIMIT();limits.basic.flags=0x2000|0x100 # KILL_ON_JOB_CLOSE + PROCESS_MEMORY
        limits.process_memory=512*1024*1024
        if not kernel.SetInformationJobObject(job,9,c.byref(limits),c.sizeof(limits)) or not kernel.AssignProcessToJobObject(job,process.process):
            raise OSError("процесс не привязан к лимитам")
        if kernel.ResumeThread(process.thread) == 0xFFFFFFFF:
            raise OSError("процесс не запущен")
        waited=kernel.WaitForSingleObject(process.process,max(1,min(timeout,120))*1000)
        if waited != 0:
            kernel.TerminateJobObject(job,1)
            kernel.WaitForSingleObject(process.process,5000)
            return {"ok":False,"detail":"Проверка остановлена по таймауту."}
        code=w.DWORD()
        if not kernel.GetExitCodeProcess(process.process,c.byref(code)) or code.value != 0:
            return {"ok":False,"detail":"Процесс в контейнере завершился с ошибкой. Результат не принимается."}
        return {"ok":True,"runtime_scope":"workspace_only","memory_limit_mib":512}
    finally:
        if job:
            kernel.TerminateJobObject(job,1)
        if process.process:
            kernel.TerminateProcess(process.process,1)
            kernel.WaitForSingleObject(process.process,5000)
        if process.thread:kernel.CloseHandle(process.thread)
        if process.process:kernel.CloseHandle(process.process)
        if job:kernel.CloseHandle(job)
        if attributes is not None:kernel.DeleteProcThreadAttributeList(attributes)
        if sid_text.value:kernel.LocalFree(sid_text)
        if sid.value:advapi.FreeSid(sid)
        if profile_created:userenv.DeleteAppContainerProfile(name)
