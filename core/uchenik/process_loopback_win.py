"""Минимальный process-loopback Ushi, без списка приложений и системного fallback.

Источник: raliev/ushi, ba9c38e1a0f5ea55e5c6f487006a6ee812bbb20b,
audio_helper_win.py:57–183. MIT, Copyright (c) 2026 Rauf Aliev.
Лицензия: docs/licenses/ushi-MIT.txt.
Изменения: флаги пропусков, ограничение чтения, ReleaseBuffer в finally,
явное освобождение COM. PID передаёт только внутренняя capability занятия.
"""
import threading
import numpy as np

RATE = 16000

_api = None


def _loopback_api():
    """COM declarations for ActivateAudioInterfaceAsync + IAudioClient, built on first use."""
    global _api
    if _api is not None:
        return _api
    import ctypes
    from ctypes import POINTER, Structure, byref, c_float, c_int, c_long, c_longlong, c_ubyte, c_uint32, \
        c_uint64, c_ulong, c_ushort, c_void_p, c_wchar_p
    from ctypes.wintypes import DWORD, HANDLE, WORD
    import comtypes
    from comtypes import COMMETHOD, GUID, HRESULT, COMObject, IUnknown

    class WAVEFORMATEX(Structure):
        _fields_ = [("wFormatTag", WORD), ("nChannels", WORD), ("nSamplesPerSec", DWORD),
                    ("nAvgBytesPerSec", DWORD), ("nBlockAlign", WORD), ("wBitsPerSample", WORD), ("cbSize", WORD)]

    class IAudioClient(IUnknown):
        _iid_ = GUID("{1CB9AD4C-DBFA-4c32-B178-C2F568A703B2}")
        _methods_ = [
            COMMETHOD([], HRESULT, "Initialize", (["in"], c_int, "mode"), (["in"], DWORD, "flags"),
                      (["in"], c_longlong, "duration"), (["in"], c_longlong, "period"),
                      (["in"], POINTER(WAVEFORMATEX), "fmt"), (["in"], POINTER(GUID), "session")),
            COMMETHOD([], HRESULT, "GetBufferSize", (["out"], POINTER(c_uint32), "n")),
            COMMETHOD([], HRESULT, "GetStreamLatency", (["out"], POINTER(c_longlong), "t")),
            COMMETHOD([], HRESULT, "GetCurrentPadding", (["out"], POINTER(c_uint32), "n")),
            COMMETHOD([], HRESULT, "IsFormatSupported", (["in"], c_int, "mode"), (["in"], POINTER(WAVEFORMATEX), "f"),
                      (["out"], POINTER(POINTER(WAVEFORMATEX)), "closest")),
            COMMETHOD([], HRESULT, "GetMixFormat", (["out"], POINTER(POINTER(WAVEFORMATEX)), "f")),
            COMMETHOD([], HRESULT, "GetDevicePeriod", (["out"], POINTER(c_longlong), "a"),
                      (["out"], POINTER(c_longlong), "b")),
            COMMETHOD([], HRESULT, "Start"),
            COMMETHOD([], HRESULT, "Stop"),
            COMMETHOD([], HRESULT, "Reset"),
            COMMETHOD([], HRESULT, "SetEventHandle", (["in"], HANDLE, "h")),
            COMMETHOD([], HRESULT, "GetService", (["in"], POINTER(GUID), "riid"), (["out"], POINTER(c_void_p), "ppv")),
        ]

    class IAudioCaptureClient(IUnknown):
        _iid_ = GUID("{C8ADBD64-E71E-48a0-A4DE-185C395CD317}")
        _methods_ = [
            COMMETHOD([], HRESULT, "GetBuffer", (["out"], POINTER(POINTER(c_ubyte)), "data"),
                      (["out"], POINTER(c_uint32), "frames"), (["out"], POINTER(DWORD), "flags"),
                      (["out"], POINTER(c_uint64), "pos"), (["out"], POINTER(c_uint64), "qpc")),
            COMMETHOD([], HRESULT, "ReleaseBuffer", (["in"], c_uint32, "frames")),
            COMMETHOD([], HRESULT, "GetNextPacketSize", (["out"], POINTER(c_uint32), "frames")),
        ]

    class IActivateAudioInterfaceAsyncOperation(IUnknown):
        _iid_ = GUID("{72A22D78-CDE4-431D-B8CC-843A71199B6D}")
        _methods_ = [COMMETHOD([], HRESULT, "GetActivateResult", (["out"], POINTER(c_long), "hr"),
                               (["out"], POINTER(POINTER(IUnknown)), "unk"))]

    class IActivateAudioInterfaceCompletionHandler(IUnknown):
        _iid_ = GUID("{41D949AB-9862-444A-80F6-C261334DA5EB}")
        _methods_ = [COMMETHOD([], HRESULT, "ActivateCompleted",
                               (["in"], POINTER(IActivateAudioInterfaceAsyncOperation), "op"))]

    class IAgileObject(IUnknown):   # the completion arrives on another thread
        _iid_ = GUID("{94ea2b94-e9cc-49e0-c0ff-ee64ca8f5b90}")
        _methods_ = []

    class Done(COMObject):
        _com_interfaces_ = [IActivateAudioInterfaceCompletionHandler, IAgileObject]

        def __init__(self):
            super().__init__()
            self.event = threading.Event()

        def ActivateCompleted(self, this, op):
            self.event.set()
            return 0

    class LOOPBACK_PARAMS(Structure):
        _fields_ = [("ActivationType", c_int), ("TargetProcessId", DWORD), ("ProcessLoopbackMode", c_int)]

    class BLOB(Structure):
        _fields_ = [("cbSize", c_ulong), ("pBlobData", c_void_p)]

    class PROPVARIANT(Structure):
        _fields_ = [("vt", c_ushort), ("r1", c_ushort), ("r2", c_ushort), ("r3", c_ushort), ("blob", BLOB)]

    activate = ctypes.WinDLL("Mmdevapi").ActivateAudioInterfaceAsync
    activate.argtypes = [c_wchar_p, POINTER(GUID), POINTER(PROPVARIANT),
                         POINTER(IActivateAudioInterfaceCompletionHandler),
                         POINTER(POINTER(IActivateAudioInterfaceAsyncOperation))]
    activate.restype = HRESULT

    def open_client(pid: int):
        """An IAudioClient capturing pid and its child processes, started, 16 kHz mono float."""
        params = LOOPBACK_PARAMS(1, pid, 0)   # PROCESS_LOOPBACK, INCLUDE_TARGET_PROCESS_TREE
        pv = PROPVARIANT(vt=65, blob=BLOB(ctypes.sizeof(params), ctypes.cast(byref(params), c_void_p)))  # VT_BLOB
        done = Done()
        op = POINTER(IActivateAudioInterfaceAsyncOperation)()
        activate("VAD\\Process_Loopback", byref(IAudioClient._iid_), byref(pv),
                 done.QueryInterface(IActivateAudioInterfaceCompletionHandler), byref(op))
        if not done.event.wait(5):
            raise RuntimeError("process loopback activation timed out")
        hr, unk = op.GetActivateResult()
        if hr < 0:
            raise OSError(hr & 0xFFFFFFFF, f"process loopback activation failed (0x{hr & 0xFFFFFFFF:08X})")
        client = unk.QueryInterface(IAudioClient)
        fmt = WAVEFORMATEX(3, 1, RATE, RATE * 4, 4, 32, 0)    # IEEE float, mono, 16 kHz
        # LOOPBACK | AUTOCONVERTPCM | SRC_DEFAULT_QUALITY: Windows resamples and downmixes for us
        client.Initialize(0, 0x00020000 | 0x80000000 | 0x08000000, 2_000_000, 0, byref(fmt), None)
        cap = ctypes.cast(c_void_p(client.GetService(byref(IAudioCaptureClient._iid_))),
                          POINTER(IAudioCaptureClient))
        client.Start()
        return client, cap

    def read(cap) -> list[tuple[np.ndarray, bool]]:
        out = []
        n = cap.GetNextPacketSize()
        while n and len(out) < 64:
            data, frames, flags, _, _ = cap.GetBuffer()
            try:
                if flags & 2 or not frames:  # AUDCLNT_BUFFERFLAGS_SILENT
                    block = np.zeros(frames, np.float32)
                else:
                    block = np.ctypeslib.as_array(ctypes.cast(data, POINTER(c_float)), shape=(frames,)).copy()
                out.append((block, bool(flags & 1)))  # DATA_DISCONTINUITY
            finally:
                cap.ReleaseBuffer(frames)
            n = cap.GetNextPacketSize()
        return out

    _api = {"open": open_client, "read": read, "com_init": lambda: comtypes.CoInitializeEx(0), "com_uninit": comtypes.CoUninitialize}
    return _api

