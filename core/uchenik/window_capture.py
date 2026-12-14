"""Захват только выбранного HWND через Windows Graphics Capture.

WGC: windows-capture 2.0.1, window_hwnd → CreateForWindow; без монитора,
поиска по заголовку и резервного захвата рабочего стола.
Диагностический PrintWindow адаптирован из raliev/ushi (MIT),
ba9c38e1a0f5ea55e5c6f487006a6ee812bbb20b, screenshot_helper_win.py:303–332.
Лицензия: docs/licenses/ushi-MIT.txt. Автоматического fallback на него нет.
Однородный центр — отказ визуального канала, а не доказательство DRM.
"""
from __future__ import annotations

import io
import json
from pathlib import Path
import subprocess
import sys
import tempfile
import threading

MAX_PIXELS = 16_000_000
_WGC_TIMEOUT = 3.5
_WORKER_TIMEOUT = 5.0
_MAX_PNG_BYTES = MAX_PIXELS * 4 + 65536


class NativeWindowError(OSError):
    pass


def _video_png(image):
    """Фильтр пустого плеера; разнообразие рамки браузера не учитывается."""
    from PIL import ImageStat
    width, height = image.size
    if width < 4 or height < 4 or width * height > MAX_PIXELS:
        raise NativeWindowError("Размер окна вне разрешённого предела.")
    # Внешняя половина окна может включать меню и поля страницы даже при
    # пустом плеере. Проверяем внутреннюю четверть вокруг центра окна.
    left, top = 3 * width // 8, 3 * height // 8
    center = image.crop((left, top, width - left, height - top)).convert("L")
    low, high = center.getextrema()
    if high < 8 or high - low < 8 or ImageStat.Stat(center).stddev[0] < 2:
        raise NativeWindowError("Визуальный канал недоступен: центр плеера пустой или однородный. Звук и текст доступны отдельно.")
    output = io.BytesIO()
    image.save(output, format="PNG")
    return output.getvalue()


def _worker_command(selected, folder):
    args = ["--wgc-frame-worker", json.dumps(selected), str(folder)]
    if getattr(sys, "frozen", False):
        return [sys.executable, *args]
    return [sys.executable, "-m", "uchenik", *args]


def _render_isolated(selected):
    # Файлы вместо stdout: в Windows-сборке console=False и sys.stdout=None.
    with tempfile.TemporaryDirectory(prefix="uchenik-wgc-") as folder:
        try:
            completed = subprocess.run(
                _worker_command(selected, folder), stdin=subprocess.DEVNULL,
                stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
                timeout=_WORKER_TIMEOUT, check=False,
                creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0),
            )
            if completed.returncode:
                raise NativeWindowError(
                    "Дочерний захват WGC завершился с ошибкой "
                    f"0x{completed.returncode & 0xffffffff:08x}; ядро продолжает работу."
                )
            output = Path(folder) / "frame.png"
            if not output.is_file() or not 0 < output.stat().st_size <= _MAX_PNG_BYTES:
                raise NativeWindowError("Дочерний захват WGC не вернул допустимый кадр.")
            from PIL import Image
            payload = output.read_bytes()
            with Image.open(io.BytesIO(payload)) as image:
                if image.format != "PNG":
                    raise NativeWindowError("Дочерний захват WGC вернул не PNG.")
                return _video_png(image)
        except subprocess.TimeoutExpired as exc:
            # subprocess.run уже убил и дождался дочернего процесса.
            raise NativeWindowError("WGC не предоставил кадр выбранного окна за 5 секунд; ядро продолжает работу.") from exc
        except NativeWindowError:
            raise
        except (OSError, ValueError, subprocess.SubprocessError) as exc:
            raise NativeWindowError("Дочерний захват WGC недоступен; захват экрана вместо него запрещён.") from exc


def wgc_frame_worker(binding, folder):
    """Один строго привязанный кадр; вызывается только внутренним CLI."""
    try:
        selected = json.loads(binding)
        if (not isinstance(selected, dict) or set(selected) != {"hwnd", "pid", "created"}
                or any(type(value) is not int or value <= 0 for value in selected.values())):
            return 2
        workspace = Path(folder)
        if workspace.is_symlink() or not workspace.is_dir() or not workspace.name.startswith("uchenik-wgc-"):
            return 2
        api = _native()
        if api.identity(selected["hwnd"]) != selected:
            return 3
        payload = _render_wgc(selected["hwnd"])
        if api.identity(selected["hwnd"]) != selected:
            return 3
        with (workspace / "frame.png").open("xb") as output:
            output.write(payload)
        return 0
    except Exception:
        return 4


def _render_wgc(hwnd):
    # Нативное расширение импортируется ТОЛЬКО в коротком дочернем процессе.
    # Только прямой HWND. При отказе WGC не выбираем другой источник.
    try:
        from windows_capture import WindowsCapture
        from PIL import Image
        capture = WindowsCapture(window_hwnd=hwnd, monitor_index=None,
                                 window_name=None, cursor_capture=False,
                                 secondary_window=False)
        done = threading.Event()
        result, errors = [], []

        @capture.event
        def on_frame_arrived(frame, control):
            try:
                if not done.is_set():
                    if frame.width < 4 or frame.height < 4 or frame.width * frame.height > MAX_PIXELS:
                        raise NativeWindowError("Размер окна вне разрешённого предела.")
                    image = Image.fromarray(frame.frame_buffer[:, :, :3][:, :, ::-1].copy())
                    result.append(_video_png(image))
            except Exception as exc:
                errors.append(exc)
            finally:
                control.stop()
                done.set()

        @capture.event
        def on_closed():
            done.set()

        control = capture.start_free_threaded()
        try:
            if not done.wait(_WGC_TIMEOUT):
                raise NativeWindowError("WGC не предоставил кадр выбранного окна за отведённое время.")
        finally:
            # stop() завершает нативный поток; не оставляем сессию после снимка.
            control.stop()
        if errors:
            raise NativeWindowError(str(errors[0])) from errors[0]
        if not result:
            raise NativeWindowError("Выбранное окно закрыто или не предоставило кадр WGC.")
        return result[0]
    except NativeWindowError:
        raise
    except Exception as exc:
        raise NativeWindowError("Захват WGC выбранного окна недоступен; захват экрана вместо него запрещён.") from exc


class _Win32:
    def __init__(self):
        import ctypes
        from ctypes import wintypes as wt
        self.ctypes, self.wt = ctypes, wt
        self.user = ctypes.WinDLL("user32", use_last_error=True)
        self.gdi = ctypes.WinDLL("gdi32", use_last_error=True)
        self.kernel = ctypes.WinDLL("kernel32", use_last_error=True)
        self.callback = ctypes.WINFUNCTYPE(wt.BOOL, wt.HWND, wt.LPARAM)
        for function, args, result in (
            (self.user.EnumWindows, [self.callback, wt.LPARAM], wt.BOOL),
            (self.user.IsWindow, [wt.HWND], wt.BOOL),
            (self.user.IsWindowVisible, [wt.HWND], wt.BOOL),
            (self.user.IsIconic, [wt.HWND], wt.BOOL),
            (self.user.GetWindowTextLengthW, [wt.HWND], ctypes.c_int),
            (self.user.GetWindowTextW, [wt.HWND, wt.LPWSTR, ctypes.c_int], ctypes.c_int),
            (self.user.GetWindowThreadProcessId, [wt.HWND, ctypes.POINTER(wt.DWORD)], wt.DWORD),
            (self.user.GetWindowRect, [wt.HWND, ctypes.POINTER(wt.RECT)], wt.BOOL),
            (self.user.GetDC, [wt.HWND], wt.HDC),
            (self.user.ReleaseDC, [wt.HWND, wt.HDC], ctypes.c_int),
            (self.user.PrintWindow, [wt.HWND, wt.HDC, wt.UINT], wt.BOOL),
            (self.gdi.CreateCompatibleDC, [wt.HDC], wt.HDC),
            (self.gdi.CreateCompatibleBitmap, [wt.HDC, ctypes.c_int, ctypes.c_int], wt.HBITMAP),
            (self.gdi.SelectObject, [wt.HDC, wt.HGDIOBJ], wt.HGDIOBJ),
            (self.gdi.DeleteObject, [wt.HGDIOBJ], wt.BOOL),
            (self.gdi.DeleteDC, [wt.HDC], wt.BOOL),
            (self.gdi.PatBlt, [wt.HDC, ctypes.c_int, ctypes.c_int, ctypes.c_int, ctypes.c_int, wt.DWORD], wt.BOOL),
            (self.gdi.GetDIBits, [wt.HDC, wt.HBITMAP, wt.UINT, wt.UINT, ctypes.c_void_p, ctypes.c_void_p, wt.UINT], ctypes.c_int),
            (self.kernel.OpenProcess, [wt.DWORD, wt.BOOL, wt.DWORD], wt.HANDLE),
            (self.kernel.GetProcessTimes, [wt.HANDLE] + [ctypes.POINTER(wt.FILETIME)] * 4, wt.BOOL),
            (self.kernel.CloseHandle, [wt.HANDLE], wt.BOOL),
        ):
            function.argtypes, function.restype = args, result

    def identity(self, hwnd):
        c, wt = self.ctypes, self.wt
        if not self.user.IsWindow(hwnd) or not self.user.IsWindowVisible(hwnd) or self.user.IsIconic(hwnd):
            raise NativeWindowError("Окно недоступно или свёрнуто. Выбери доступное окно заново.")
        pid = wt.DWORD()
        if not self.user.GetWindowThreadProcessId(hwnd, c.byref(pid)) or not pid.value:
            raise NativeWindowError("Не удалось проверить процесс окна.")
        process = self.kernel.OpenProcess(0x1000, False, pid.value)
        if not process:
            raise NativeWindowError("Нет доступа для проверки процесса окна.")
        try:
            times = [wt.FILETIME() for _ in range(4)]
            if not self.kernel.GetProcessTimes(process, *[c.byref(item) for item in times]):
                raise NativeWindowError("Не удалось проверить время создания процесса.")
            created = (times[0].dwHighDateTime << 32) | times[0].dwLowDateTime
        finally:
            self.kernel.CloseHandle(process)
        return {"hwnd": int(hwnd), "pid": pid.value, "created": created}

    def windows(self):
        rows = []
        def visit(hwnd, unused):
            try:
                identity = self.identity(hwnd)
                count = self.user.GetWindowTextLengthW(hwnd)
                if not 0 < count <= 4096:
                    return True
                text = self.ctypes.create_unicode_buffer(count + 1)
                self.user.GetWindowTextW(hwnd, text, count + 1)
                if text.value.strip():
                    rows.append({"kind": "window", "id": "win:" + str(int(hwnd)),
                                 "title": text.value[:200], "native": identity})
            except (OSError, ValueError):
                pass
            return True
        if not self.user.EnumWindows(self.callback(visit), 0):
            raise NativeWindowError("Не удалось получить список окон.")
        return rows

    def render(self, selected):
        return _render_isolated(selected)

    def _render_printwindow(self, hwnd):
        # Только диагностика; не вызывается как fallback при отказе WGC.
        # Адаптация PrintWindow из Ushi. Получение DC не читает экранные пиксели.
        c, wt = self.ctypes, self.wt
        rect = wt.RECT()
        if not self.user.GetWindowRect(hwnd, c.byref(rect)):
            raise NativeWindowError("Размер окна недоступен.")
        width, height = rect.right - rect.left, rect.bottom - rect.top
        if width < 2 or height < 2 or width * height > MAX_PIXELS:
            raise NativeWindowError("Размер окна вне разрешённого предела.")
        class Header(c.Structure):
            _fields_ = [("size", wt.DWORD), ("width", wt.LONG), ("height", wt.LONG),
                        ("planes", wt.WORD), ("bits", wt.WORD), ("compression", wt.DWORD),
                        ("image_size", wt.DWORD), ("xppm", wt.LONG), ("yppm", wt.LONG),
                        ("colors", wt.DWORD), ("important", wt.DWORD)]
        screen_dc = self.user.GetDC(None)
        dc = bitmap = old = None
        try:
            if not screen_dc:
                raise NativeWindowError("Контекст изображения недоступен.")
            dc = self.gdi.CreateCompatibleDC(screen_dc)
            bitmap = self.gdi.CreateCompatibleBitmap(screen_dc, width, height)
            if not dc or not bitmap:
                raise NativeWindowError("Не удалось создать буфер кадра.")
            old = self.gdi.SelectObject(dc, bitmap)
            if not old or old == c.c_void_p(-1).value:
                old = None
                raise NativeWindowError("Не удалось подготовить буфер кадра.")
            # Обнулить буфер: незаполненная область не должна содержать старые пиксели.
            if not self.gdi.PatBlt(dc, 0, 0, width, height, 0x00000042):
                raise NativeWindowError("Не удалось очистить буфер кадра.")
            if not self.user.PrintWindow(hwnd, dc, 2):
                raise NativeWindowError("Окно не предоставило кадр. Снимок экрана вместо него не делается.")
            # GetDIBits запрещает bitmap, выбранный в DC. Сначала отсоединить.
            # https://learn.microsoft.com/en-us/windows/win32/api/wingdi/nf-wingdi-getdibits
            restored = self.gdi.SelectObject(dc, old)
            if not restored or restored == c.c_void_p(-1).value:
                raise NativeWindowError("Не удалось отсоединить буфер кадра.")
            old = None
            header = Header(size=c.sizeof(Header), width=width, height=-height, planes=1, bits=32)
            buffer = c.create_string_buffer(width * height * 4)
            if self.gdi.GetDIBits(dc, bitmap, 0, height, buffer, c.byref(header), 0) != height:
                raise NativeWindowError("Кадр окна неполный.")
            from PIL import Image
            image = Image.frombytes("RGB", (width, height), buffer.raw, "raw", "BGRX")
            return _video_png(image)
        finally:
            if old:
                self.gdi.SelectObject(dc, old)
            if bitmap:
                self.gdi.DeleteObject(bitmap)
            if dc:
                self.gdi.DeleteDC(dc)
            if screen_dc:
                self.user.ReleaseDC(None, screen_dc)


def _native():
    if sys.platform != "win32":
        raise NativeWindowError("Этот адаптер поддерживает только Windows.")
    return _Win32()


def list_windows():
    return _native().windows()


def capture_window(selected):
    if not isinstance(selected, dict) or set(selected) != {"hwnd", "pid", "created"}:
        raise NativeWindowError("Выбери окно из текущего списка системы.")
    if any(type(value) is not int or value <= 0 for value in selected.values()):
        raise NativeWindowError("Недействительная привязка окна.")
    api = _native()
    if api.identity(selected["hwnd"]) != selected:
        raise NativeWindowError("Процесс окна изменился. Повторно выбери окно.")
    result = api.render(selected)
    # При смене/исчезновении окна во время операции кадр не возвращается.
    if api.identity(selected["hwnd"]) != selected:
        raise NativeWindowError("Окно изменилось во время съёмки. Кадр отброшен.")
    return result


USHI_LICENSE = 'MIT License\n\nCopyright (c) 2026 Rauf Aliev\n\nPermission is hereby granted, free of charge, to any person obtaining a copy\nof this software and associated documentation files (the "Software"), to deal\nin the Software without restriction, including without limitation the rights\nto use, copy, modify, merge, publish, distribute, sublicense, and/or sell\ncopies of the Software, and to permit persons to whom the Software is\nfurnished to do so, subject to the following conditions:\n\nThe above copyright notice and this permission notice shall be included in all\ncopies or substantial portions of the Software.\n\nTHE SOFTWARE IS PROVIDED "AS IS", WITHOUT WARRANTY OF ANY KIND, EXPRESS OR\nIMPLIED, INCLUDING BUT NOT LIMITED TO THE WARRANTIES OF MERCHANTABILITY,\nFITNESS FOR A PARTICULAR PURPOSE AND NONINFRINGEMENT. IN NO EVENT SHALL THE\nAUTHORS OR COPYRIGHT HOLDERS BE LIABLE FOR ANY CLAIM, DAMAGES OR OTHER\nLIABILITY, WHETHER IN AN ACTION OF CONTRACT, TORT OR OTHERWISE, ARISING FROM,\nOUT OF OR IN CONNECTION WITH THE SOFTWARE OR THE USE OR OTHER DEALINGS IN THE\nSOFTWARE.\n'
