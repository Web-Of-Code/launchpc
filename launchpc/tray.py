"""A notification-area (tray) icon while a game runs, with the Win32 API through ctypes.

No extra package: Shell_NotifyIconW on a hidden message-only window, in its own thread with
its own message loop. Clicking the icon calls on_click (the app restores its window).
`update` changes the tooltip; `notify` shows a Windows notification balloon; `close` removes
the icon. Every call is safe from any thread and does nothing if the icon failed to start.
"""

from __future__ import annotations

import ctypes
import threading
from ctypes import wintypes
from pathlib import Path

WM_APP = 0x8000
WM_TRAY = WM_APP + 1      # icon events
WM_UPDATE = WM_APP + 2    # tooltip / balloon change queued from another thread
WM_CLOSE = 0x0010
WM_DESTROY = 0x0002
WM_LBUTTONUP = 0x0202
WM_LBUTTONDBLCLK = 0x0203
NIM_ADD, NIM_MODIFY, NIM_DELETE = 0, 1, 2
NIF_MESSAGE, NIF_ICON, NIF_TIP, NIF_INFO = 0x1, 0x2, 0x4, 0x10
IMAGE_ICON, LR_LOADFROMFILE = 1, 0x10
HWND_MESSAGE = -3

LRESULT = ctypes.c_ssize_t
WNDPROC = ctypes.WINFUNCTYPE(LRESULT, wintypes.HWND, wintypes.UINT, wintypes.WPARAM, wintypes.LPARAM)


class GUID(ctypes.Structure):
    _fields_ = [("a", ctypes.c_uint32), ("b", ctypes.c_uint16), ("c", ctypes.c_uint16), ("d", ctypes.c_ubyte * 8)]


class NOTIFYICONDATAW(ctypes.Structure):
    _fields_ = [("cbSize", wintypes.DWORD), ("hWnd", wintypes.HWND), ("uID", wintypes.UINT),
                ("uFlags", wintypes.UINT), ("uCallbackMessage", wintypes.UINT), ("hIcon", wintypes.HICON),
                ("szTip", wintypes.WCHAR * 128), ("dwState", wintypes.DWORD), ("dwStateMask", wintypes.DWORD),
                ("szInfo", wintypes.WCHAR * 256), ("uVersion", wintypes.UINT), ("szInfoTitle", wintypes.WCHAR * 64),
                ("dwInfoFlags", wintypes.DWORD), ("guidItem", GUID), ("hBalloonIcon", wintypes.HICON)]


class WNDCLASSW(ctypes.Structure):
    _fields_ = [("style", wintypes.UINT), ("lpfnWndProc", WNDPROC), ("cbClsExtra", ctypes.c_int),
                ("cbWndExtra", ctypes.c_int), ("hInstance", wintypes.HINSTANCE), ("hIcon", wintypes.HICON),
                ("hCursor", wintypes.HANDLE), ("hbrBackground", wintypes.HBRUSH), ("lpszMenuName", wintypes.LPCWSTR),
                ("lpszClassName", wintypes.LPCWSTR)]


def _api():
    user32 = ctypes.WinDLL("user32", use_last_error=True)
    shell32 = ctypes.WinDLL("shell32", use_last_error=True)
    kernel32 = ctypes.WinDLL("kernel32", use_last_error=True)
    user32.DefWindowProcW.restype = LRESULT
    user32.DefWindowProcW.argtypes = (wintypes.HWND, wintypes.UINT, wintypes.WPARAM, wintypes.LPARAM)
    user32.CreateWindowExW.restype = wintypes.HWND
    user32.CreateWindowExW.argtypes = (wintypes.DWORD, wintypes.LPCWSTR, wintypes.LPCWSTR, wintypes.DWORD,
                                       ctypes.c_int, ctypes.c_int, ctypes.c_int, ctypes.c_int, wintypes.HWND,
                                       wintypes.HMENU, wintypes.HINSTANCE, wintypes.LPVOID)
    user32.LoadImageW.restype = wintypes.HANDLE
    user32.LoadImageW.argtypes = (wintypes.HINSTANCE, wintypes.LPCWSTR, wintypes.UINT, ctypes.c_int, ctypes.c_int, wintypes.UINT)
    user32.PostMessageW.argtypes = (wintypes.HWND, wintypes.UINT, wintypes.WPARAM, wintypes.LPARAM)
    user32.RegisterClassW.argtypes = (ctypes.POINTER(WNDCLASSW),)
    user32.GetMessageW.argtypes = (ctypes.POINTER(wintypes.MSG), wintypes.HWND, wintypes.UINT, wintypes.UINT)
    user32.DispatchMessageW.argtypes = (ctypes.POINTER(wintypes.MSG),)
    user32.TranslateMessage.argtypes = (ctypes.POINTER(wintypes.MSG),)
    user32.DestroyWindow.argtypes = (wintypes.HWND,)
    user32.DestroyIcon.argtypes = (wintypes.HICON,)
    shell32.Shell_NotifyIconW.argtypes = (wintypes.DWORD, ctypes.POINTER(NOTIFYICONDATAW))
    kernel32.GetModuleHandleW.restype = wintypes.HMODULE
    kernel32.GetModuleHandleW.argtypes = (wintypes.LPCWSTR,)
    return user32, shell32, kernel32


class TrayIcon:
    _count = 0

    def __init__(self, icon: Path, tip: str, on_click=None):
        self._icon_path, self._tip, self._on_click = Path(icon), tip, on_click
        self._hwnd = None
        self._pending: dict = {}
        self._lock = threading.Lock()
        self._ready = threading.Event()
        self.ok = False
        threading.Thread(target=self._loop, daemon=True, name="launchpc-tray").start()
        self._ready.wait(3)

    # -------------------------------------------------------------- any thread

    def update(self, tip: str) -> None:
        self._post(tip=tip)

    def notify(self, title: str, text: str) -> None:
        self._post(title=title, info=text)

    def close(self) -> None:
        if self._hwnd:
            self._user32.PostMessageW(self._hwnd, WM_CLOSE, 0, 0)

    def _post(self, **change) -> None:
        if not self._hwnd:
            return
        with self._lock:
            self._pending.update(change)
        self._user32.PostMessageW(self._hwnd, WM_UPDATE, 0, 0)

    # -------------------------------------------------------------- tray thread

    def _loop(self) -> None:
        try:
            self._user32, self._shell32, kernel32 = _api()
            hinst = kernel32.GetModuleHandleW(None)
            TrayIcon._count += 1
            name = f"LaunchPCTray{TrayIcon._count}"
            self._proc = WNDPROC(self._wndproc)  # keep a reference: the callback must outlive the window
            wc = WNDCLASSW(lpfnWndProc=self._proc, hInstance=hinst, lpszClassName=name)
            if not self._user32.RegisterClassW(ctypes.byref(wc)):
                raise OSError(ctypes.get_last_error(), "RegisterClassW failed")
            self._hwnd = self._user32.CreateWindowExW(0, name, name, 0, 0, 0, 0, 0, HWND_MESSAGE, None, hinst, None)
            if not self._hwnd:
                raise OSError(ctypes.get_last_error(), "CreateWindowExW failed")
            self._hicon = self._user32.LoadImageW(None, str(self._icon_path), IMAGE_ICON, 16, 16, LR_LOADFROMFILE)
            self._nid = NOTIFYICONDATAW(cbSize=ctypes.sizeof(NOTIFYICONDATAW), hWnd=self._hwnd, uID=1,
                                        uFlags=NIF_MESSAGE | NIF_ICON | NIF_TIP, uCallbackMessage=WM_TRAY,
                                        hIcon=self._hicon, szTip=self._tip[:127])
            self.ok = bool(self._shell32.Shell_NotifyIconW(NIM_ADD, ctypes.byref(self._nid)))
        except (OSError, AttributeError):
            self._hwnd, self.ok = None, False
        finally:
            self._ready.set()
        if not self._hwnd:
            return
        msg = wintypes.MSG()
        while self._user32.GetMessageW(ctypes.byref(msg), None, 0, 0) > 0:
            self._user32.TranslateMessage(ctypes.byref(msg))
            self._user32.DispatchMessageW(ctypes.byref(msg))

    def _wndproc(self, hwnd, msg, wparam, lparam):
        if msg == WM_TRAY and lparam in (WM_LBUTTONUP, WM_LBUTTONDBLCLK):
            if self._on_click:
                threading.Thread(target=self._on_click, daemon=True).start()
            return 0
        if msg == WM_UPDATE:
            with self._lock:
                change, self._pending = self._pending, {}
            flags = NIF_TIP
            if "tip" in change:
                self._nid.szTip = change["tip"][:127]
            if "info" in change:
                flags |= NIF_INFO
                self._nid.szInfo = change["info"][:255]
                self._nid.szInfoTitle = change.get("title", "")[:63]
            self._nid.uFlags = flags
            self._shell32.Shell_NotifyIconW(NIM_MODIFY, ctypes.byref(self._nid))
            return 0
        if msg == WM_CLOSE:
            self._shell32.Shell_NotifyIconW(NIM_DELETE, ctypes.byref(self._nid))
            if self._hicon:
                self._user32.DestroyIcon(self._hicon)
            self._user32.DestroyWindow(hwnd)
            return 0
        if msg == WM_DESTROY:
            self._hwnd = None
            ctypes.windll.user32.PostQuitMessage(0)
            return 0
        return self._user32.DefWindowProcW(hwnd, msg, wparam, lparam)
