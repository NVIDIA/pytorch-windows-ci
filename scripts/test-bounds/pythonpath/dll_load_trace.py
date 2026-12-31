"""Find out what closes a test process's ``\\KnownDlls`` handle.

Temporary. The loader checks this handle before it loads any DLL by name, so once
it is closed the process dies importing torch with "The handle is invalid" (see
Note [One more process after a transient DLL load failure] in sitecustomize.py).
Windows can log every handle a process opens and closes, with the process and
stack of whoever did it. Delete this module once the closer is known.

``sitecustomize.py`` starts it when ``DLL_LOAD_TRACE`` is ``1``. It runs from
interpreter startup until ``torch._C`` has loaded, so never during a test.

While it runs, using a bad handle raises an exception, and the call that did it
returns junk instead of its error code. So the first one ends the trace: a broken
process still dies of the DLL load error, and any other gets one odd return value
at most.
"""

import ctypes
import ctypes.wintypes as wt
import os
import sys

_PROCESS_HANDLE_TRACING = 32
_CLOSE = 2
# Importing torch logs about 12,000 events; the default log holds 4,096.
_SLOTS = 0x20000
_INVALID_HANDLE = 0xC0000008
_THIS_PROCESS = wt.HANDLE(-1)

_ntdll = ctypes.WinDLL("ntdll")
_kernel32 = ctypes.WinDLL("kernel32")
_ntdll.NtQueryObject.argtypes = [wt.HANDLE, ctypes.c_int, ctypes.c_void_p, wt.ULONG, ctypes.c_void_p]
_ntdll.NtSetInformationProcess.argtypes = [wt.HANDLE, ctypes.c_int, ctypes.c_void_p, wt.ULONG]
_ntdll.NtQueryInformationProcess.argtypes = [
    wt.HANDLE, ctypes.c_int, ctypes.c_void_p, wt.ULONG, ctypes.c_void_p,
]
_Handler = ctypes.WINFUNCTYPE(ctypes.c_long, ctypes.POINTER(ctypes.POINTER(wt.ULONG)))
_kernel32.AddVectoredExceptionHandler.argtypes = [wt.ULONG, _Handler]
_kernel32.AddVectoredExceptionHandler.restype = ctypes.c_void_p
_kernel32.RemoveVectoredExceptionHandler.argtypes = [ctypes.c_void_p]
_kernel32.OpenProcess.argtypes = [wt.DWORD, wt.BOOL, wt.DWORD]
_kernel32.OpenProcess.restype = wt.HANDLE
_kernel32.QueryFullProcessImageNameW.argtypes = [
    wt.HANDLE, wt.DWORD, wt.LPWSTR, ctypes.POINTER(wt.DWORD),
]
_kernel32.CloseHandle.argtypes = [wt.HANDLE]
_kernel32.GetModuleHandleExW.argtypes = [wt.DWORD, ctypes.c_void_p, ctypes.POINTER(ctypes.c_void_p)]
_kernel32.GetModuleFileNameW.argtypes = [ctypes.c_void_p, wt.LPWSTR, wt.DWORD]
_kernel32.K32EnumDeviceDrivers.argtypes = [ctypes.c_void_p, wt.DWORD, ctypes.POINTER(wt.DWORD)]
_kernel32.K32GetDeviceDriverBaseNameW.argtypes = [ctypes.c_void_p, wt.LPWSTR, wt.DWORD]


class _UnicodeString(ctypes.Structure):
    _fields_ = [("length", wt.USHORT), ("max_length", wt.USHORT), ("buffer", ctypes.c_void_p)]


class _Enable(ctypes.Structure):
    _fields_ = [("flags", wt.ULONG), ("slots", wt.ULONG)]


class _Event(ctypes.Structure):
    _fields_ = [
        ("handle", ctypes.c_void_p),
        ("pid", ctypes.c_void_p),
        ("tid", ctypes.c_void_p),
        ("type", wt.ULONG),
        ("stack", ctypes.c_void_p * 16),
    ]


class _Query(ctypes.Structure):
    _fields_ = [("handle", ctypes.c_void_p), ("count", wt.ULONG), ("events", _Event * _SLOTS)]


def _query_object(handle, what):
    """The type (2) or name (1) of ``handle``, or ``""``."""
    buf = ctypes.create_string_buffer(2048)
    if _ntdll.NtQueryObject(handle, what, buf, len(buf), None) != 0:
        return ""
    text = _UnicodeString.from_buffer(buf)
    return ctypes.wstring_at(text.buffer, text.length // 2) if text.buffer else ""


def _find_known_dlls():
    # Only directories are asked for their name: that query can block on a pipe.
    for handle in range(4, 0x400, 4):
        if _query_object(handle, 2) == "Directory" and _query_object(handle, 1).endswith("\\KnownDlls"):
            return handle
    return None


def _image_name(pid):
    process = _kernel32.OpenProcess(0x1000, False, pid)  # PROCESS_QUERY_LIMITED_INFORMATION
    if not process:
        return None
    buf, size = ctypes.create_unicode_buffer(1024), wt.DWORD(1024)
    ok = _kernel32.QueryFullProcessImageNameW(process, 0, buf, ctypes.byref(size))
    _kernel32.CloseHandle(process)
    return os.path.basename(buf.value) if ok else None


def _driver(address):
    """The driver at a kernel address, or ``kernel`` without the rights to know."""
    bases, size = (ctypes.c_void_p * 2048)(), wt.DWORD()
    _kernel32.K32EnumDeviceDrivers(bases, ctypes.sizeof(bases), ctypes.byref(size))
    base = max((b for b in bases if b and b <= address), default=None)
    buf = ctypes.create_unicode_buffer(260)
    if base is None or not _kernel32.K32GetDeviceDriverBaseNameW(base, buf, 260):
        return "kernel"
    return f"{buf.value}+{address - base:#x}"


def _frame(address):
    """``module+offset``. The raw address is left out: the artifact is public.

    System DLLs sit at the same address in every process, so this also names
    those frames of another process's stack.
    """
    if address >= 1 << 47:
        return _driver(address)
    module = ctypes.c_void_p()
    # FROM_ADDRESS | UNCHANGED_REFCOUNT
    if not _kernel32.GetModuleHandleExW(6, address, ctypes.byref(module)):
        return "unknown"
    buf = ctypes.create_unicode_buffer(1024)
    _kernel32.GetModuleFileNameW(module, buf, 1024)
    return f"{os.path.basename(buf.value)}+{address - module.value:#x}"


class Trace:
    """Logs this process's handle events until torch has loaded.

    On ``sys.meta_path`` it finds nothing; it is there to see the first import
    after ``torch._C``.
    """

    def __init__(self):
        self.handle = _find_known_dlls()
        self.running = False
        self.result = None
        if self.handle is None:
            self.result = {"known_dlls": "not open at startup"}
            return
        self._callback = _Handler(self._on_exception)
        self._handler = _kernel32.AddVectoredExceptionHandler(1, self._callback)
        enable = _Enable(0, _SLOTS)
        status = _ntdll.NtSetInformationProcess(
            _THIS_PROCESS, _PROCESS_HANDLE_TRACING, ctypes.byref(enable), ctypes.sizeof(enable)
        )
        if status != 0:
            _kernel32.RemoveVectoredExceptionHandler(self._handler)
            raise OSError(f"handle tracing: NTSTATUS {status & 0xFFFFFFFF:#x}")
        self.running = True
        sys.meta_path.insert(0, self)

    def _end(self):
        self.running = False
        _ntdll.NtSetInformationProcess(_THIS_PROCESS, _PROCESS_HANDLE_TRACING, None, 0)

    def _on_exception(self, info):
        if info[0][0] != _INVALID_HANDLE or not self.running:
            return 0
        self.report()
        return -1  # resume

    def find_spec(self, name, path=None, target=None):
        if "torch._C" in sys.modules:
            if self.running:
                self._end()
            sys.meta_path.remove(self)
            _kernel32.RemoveVectoredExceptionHandler(self._handler)
        return None

    def report(self):
        """What happened to the handle, as fields for the retry's record."""
        if self.running:
            try:
                self.result = self._inspect()
            except Exception as e:
                self.result = {"known_dlls": f"trace failed: {type(e).__name__}: {e}"}
            self._end()
        return self.result or {"known_dlls": "torch._C had loaded"}

    def _inspect(self):
        query = _Query(handle=self.handle)
        status = _ntdll.NtQueryInformationProcess(
            _THIS_PROCESS, _PROCESS_HANDLE_TRACING, ctypes.byref(query), ctypes.sizeof(query), None
        )
        if status != 0:
            return {"known_dlls": f"trace query: NTSTATUS {status & 0xFFFFFFFF:#x}"}
        closes = [e for e in query.events[: min(query.count, _SLOTS)] if e.type == _CLOSE]
        if not closes:
            return {"known_dlls": "no close in the trace"}
        # Newest first, and the value can be reused, so the last one is ours.
        first = closes[-1]
        return {
            "known_dlls": "closed",
            "closed_by_pid": first.pid,
            "closed_by_self": first.pid == os.getpid(),
            "closed_by_image": _image_name(first.pid),
            "closed_by_stack": [_frame(a) for a in first.stack if a],
        }
