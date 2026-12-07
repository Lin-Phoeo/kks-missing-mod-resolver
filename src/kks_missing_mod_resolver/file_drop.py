"""Windows shell file drops, delivered to Tk without an additional runtime."""
import ctypes
from ctypes import wintypes
import os
from pathlib import Path


def card_inputs(paths):
    accepted, rejected = [], []
    seen = set()
    for raw in paths:
        path = Path(raw)
        key = os.path.normcase(str(path.absolute()))
        if key in seen:
            continue
        seen.add(key)
        if path.is_dir() or (path.is_file() and path.suffix.casefold() == ".png"):
            accepted.append(str(path.absolute()))
        else:
            rejected.append(str(path))
    return accepted, rejected


class FileDrop:
    def __init__(self, window, callback):
        self.window, self.callback = window, callback
        self.hwnd = None
        if os.name != "nt":
            return
        self.user = ctypes.WinDLL("user32", use_last_error=True)
        self.shell = ctypes.WinDLL("shell32", use_last_error=True)
        self.common = ctypes.WinDLL("comctl32", use_last_error=True)
        self.proc_type = ctypes.WINFUNCTYPE(ctypes.c_ssize_t, wintypes.HWND, wintypes.UINT,
                                            wintypes.WPARAM, wintypes.LPARAM,
                                            ctypes.c_size_t, ctypes.c_size_t)
        self.proc = self.proc_type(self._message)
        self.user.GetAncestor.argtypes = [wintypes.HWND, wintypes.UINT]
        self.user.GetAncestor.restype = wintypes.HWND
        self.common.SetWindowSubclass.argtypes = [wintypes.HWND, self.proc_type, ctypes.c_size_t, ctypes.c_size_t]
        self.common.SetWindowSubclass.restype = wintypes.BOOL
        self.common.RemoveWindowSubclass.argtypes = [wintypes.HWND, self.proc_type, ctypes.c_size_t]
        self.common.DefSubclassProc.argtypes = [wintypes.HWND, wintypes.UINT, wintypes.WPARAM, wintypes.LPARAM]
        self.common.DefSubclassProc.restype = ctypes.c_ssize_t
        self.shell.DragAcceptFiles.argtypes = [wintypes.HWND, wintypes.BOOL]
        self.shell.DragQueryFileW.argtypes = [wintypes.HANDLE, wintypes.UINT, wintypes.LPWSTR, wintypes.UINT]
        self.shell.DragQueryFileW.restype = wintypes.UINT
        self.shell.DragFinish.argtypes = [wintypes.HANDLE]
        window.update_idletasks()
        hwnd = self.user.GetAncestor(window.winfo_id(), 2)
        if not self.common.SetWindowSubclass(hwnd, self.proc, id(self), 0):
            raise ctypes.WinError(ctypes.get_last_error())
        self.hwnd = hwnd
        self.shell.DragAcceptFiles(hwnd, True)

    def _message(self, hwnd, message, wparam, lparam, _identity, _data):
        if message == 0x0233:
            paths = []
            try:
                count = self.shell.DragQueryFileW(wparam, 0xffffffff, None, 0)
                for index in range(min(count, 4096)):
                    size = self.shell.DragQueryFileW(wparam, index, None, 0)
                    buffer = ctypes.create_unicode_buffer(size + 1)
                    self.shell.DragQueryFileW(wparam, index, buffer, size + 1)
                    paths.append(buffer.value)
            finally:
                self.shell.DragFinish(wparam)
            if paths:
                self.window.after_idle(self.callback, paths)
            return 0
        if message == 0x0082:
            self.close()
        return self.common.DefSubclassProc(hwnd, message, wparam, lparam)

    def close(self):
        if self.hwnd:
            self.shell.DragAcceptFiles(self.hwnd, False)
            self.common.RemoveWindowSubclass(self.hwnd, self.proc, id(self))
            self.hwnd = None
