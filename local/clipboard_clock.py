"""Opt-in per-desktop clock. No clipboard data, history, disk log or input hooks."""
import ctypes
from ctypes import wintypes
import hashlib
import mmap
from pathlib import Path
import struct
import subprocess
import sys
import time

# A single volatile slot. Matching bookends reject a concurrent update.
_SLOT = struct.Struct('<IdI')
_WM_UPDATE = 0x031D
_WM_TIMER = 0x0113


def _enabled(path):
    if tuple(path.parts[-4:-1]) != ('.work', 'x11', 'transport-queue'):
        return False
    marker = path.parents[3]/'.private/x11/session/priority-clock.enabled'
    return marker.is_file() and not marker.is_symlink() and marker.stat().st_size == 0


def _name(path):
    return 'Local\\ETX_CopyClock_v1_' + hashlib.sha256(str(path).lower().encode()).hexdigest()


def _age(raw, sequence):
    first, tick, last = _SLOT.unpack(raw)
    if first != sequence or last != sequence or not sequence or not tick > 0:
        return None
    elapsed = time.monotonic() - tick
    return elapsed if 0 <= elapsed < float('inf') else None


def age(path, sequence):
    """Missing, mismatched or future events always mean full protection."""
    try:
        with mmap.mmap(-1, _SLOT.size, tagname=_name(path), access=mmap.ACCESS_READ) as slot:
            raw = slot[:]
            if raw == slot[:]:
                return _age(raw, sequence)
    except (OSError, ValueError):
        pass
    return None


def start(path):
    """Called under the packet mutex. A failed clock never blocks user protection."""
    try:
        if not _enabled(path):
            return False
        name = _name(path)
        kernel = ctypes.WinDLL('kernel32', use_last_error=True)
        kernel.OpenMutexW.argtypes = (wintypes.DWORD, wintypes.BOOL, wintypes.LPCWSTR)
        kernel.OpenMutexW.restype = wintypes.HANDLE
        kernel.CloseHandle.argtypes = (wintypes.HANDLE,)
        handle = kernel.OpenMutexW(0x00100000, False, name + '_running')
        if handle:
            kernel.CloseHandle(handle)
            return True
        subprocess.Popen([sys.executable, '-I', '-S', '-B', str(Path(__file__).resolve()), str(path)],
                         creationflags=subprocess.CREATE_NO_WINDOW, close_fds=True,
                         stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
    except (OSError, ValueError):
        return False
    return True


def _listen(path):
    if not _enabled(path):
        return
    name = _name(path)
    kernel = ctypes.WinDLL('kernel32', use_last_error=True)
    kernel.CreateMutexW.argtypes = (ctypes.c_void_p, wintypes.BOOL, wintypes.LPCWSTR)
    kernel.CreateMutexW.restype = wintypes.HANDLE
    kernel.CloseHandle.argtypes = (wintypes.HANDLE,)
    handle = kernel.CreateMutexW(None, False, name + '_running')
    try:
        if handle and ctypes.get_last_error() != 183:  # ERROR_ALREADY_EXISTS
            with mmap.mmap(-1, _SLOT.size, tagname=name) as slot:
                _messages(path, slot)
    finally:
        if handle:
            kernel.CloseHandle(handle)


def _messages(path, slot):
    user = ctypes.WinDLL('user32')
    user.CreateWindowExW.argtypes = (wintypes.DWORD, wintypes.LPCWSTR, wintypes.LPCWSTR,
        wintypes.DWORD, ctypes.c_int, ctypes.c_int, ctypes.c_int, ctypes.c_int, wintypes.HWND,
        wintypes.HMENU, wintypes.HINSTANCE, ctypes.c_void_p)
    user.CreateWindowExW.restype = wintypes.HWND
    user.GetClipboardSequenceNumber.restype = wintypes.DWORD
    user.GetMessageW.argtypes = (ctypes.POINTER(wintypes.MSG), wintypes.HWND, wintypes.UINT, wintypes.UINT)
    user.SetTimer.argtypes = (wintypes.HWND, ctypes.c_size_t, wintypes.UINT, ctypes.c_void_p)
    for fn in (user.AddClipboardFormatListener, user.RemoveClipboardFormatListener, user.DestroyWindow):
        fn.argtypes = (wintypes.HWND,)
    hwnd = user.CreateWindowExW(0, 'STATIC', None, 0, 0, 0, 0, 0, ctypes.c_void_p(-3), None, None, None)
    if not hwnd:
        return
    try:
        if not user.SetTimer(hwnd, 1, 10000, None) or not user.AddClipboardFormatListener(hwnd):
            return
        msg = wintypes.MSG()
        previous = None
        while user.GetMessageW(ctypes.byref(msg), None, 0, 0) > 0:
            if msg.message == _WM_UPDATE:
                sequence = user.GetClipboardSequenceNumber()
                if sequence and sequence != previous:
                    slot[:] = _SLOT.pack(sequence, time.monotonic(), sequence)
                    previous = sequence
            elif msg.message == _WM_TIMER:
                if not _enabled(path):
                    return
            else:
                user.DispatchMessageW(ctypes.byref(msg))
    finally:
        user.RemoveClipboardFormatListener(hwnd)
        user.DestroyWindow(hwnd)


if __name__ == '__main__' and len(sys.argv) == 2:
    _listen(Path(sys.argv[1]))
