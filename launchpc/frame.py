r"""The window without a Windows title bar (frameless), and what that needs to work like one.

- Dragging: the page marks its top bar `app-region: drag`. WebView2 turns such regions into a
  native title bar (move, Snap, double-click) once `IsNonClientRegionSupportEnabled` is on,
  which has to be set as WebView2 finishes starting, before the page loads.
- Maximise: a borderless WinForms window maximises over the whole screen, taskbar included.
  `MaximizedBounds` keeps it to the screen's working area; it is set again whenever the window
  moves to another screen, and cleared for full screen (which should cover the taskbar).
Minimise, maximise and close are in the page's logo menu (Api.window_*).
"""

from __future__ import annotations


def prepare(window) -> None:
    """Hook a pywebview window before it is shown (window.events.before_show)."""
    form = getattr(window, "native", None)
    if form is None:
        return
    try:
        form.browser.webview.CoreWebView2InitializationCompleted += _enable_drag_regions
    except Exception:  # older WebView2 or another renderer: the window still works, without drag
        pass
    try:
        fit_maximized(form)
        form.LocationChanged += lambda sender, args: fit_maximized(sender)
    except Exception:
        pass


def _enable_drag_regions(sender, args) -> None:
    try:
        if args.IsSuccess:
            sender.CoreWebView2.Settings.IsNonClientRegionSupportEnabled = True
    except Exception:
        pass


def fit_maximized(form, full_screen: bool = False) -> None:
    """Keep a maximised frameless window off the taskbar (or let it cover all, for full screen).

    MaximizedBounds is relative to the screen the window is on, in physical pixels."""
    from System.Drawing import Rectangle  # type: ignore[import-not-found]

    if full_screen:
        form.MaximizedBounds = Rectangle.Empty
        return
    area = _monitor_areas(form.Handle.ToInt64())
    if area is None:
        return
    whole, work = area
    form.MaximizedBounds = Rectangle(work[0] - whole[0], work[1] - whole[1], work[2] - work[0], work[3] - work[1])


def _monitor_areas(hwnd: int):
    """(monitor, work area) rectangles of the screen a window is on, as Windows reports them to
    this process (Screen.WorkingArea can be a pixel off on a screen with other scaling)."""
    import ctypes
    from ctypes import wintypes

    class MONITORINFO(ctypes.Structure):
        _fields_ = [("cbSize", wintypes.DWORD), ("rcMonitor", wintypes.RECT),
                    ("rcWork", wintypes.RECT), ("dwFlags", wintypes.DWORD)]

    user32 = ctypes.windll.user32
    user32.MonitorFromWindow.restype = wintypes.HMONITOR
    user32.MonitorFromWindow.argtypes = [wintypes.HWND, wintypes.DWORD]
    user32.GetMonitorInfoW.argtypes = [wintypes.HMONITOR, ctypes.POINTER(MONITORINFO)]
    monitor = user32.MonitorFromWindow(hwnd, 2)  # MONITOR_DEFAULTTONEAREST
    info = MONITORINFO(cbSize=ctypes.sizeof(MONITORINFO))
    if not monitor or not user32.GetMonitorInfoW(monitor, ctypes.byref(info)):
        return None
    m, w = info.rcMonitor, info.rcWork
    return (m.left, m.top, m.right, m.bottom), (w.left, w.top, w.right, w.bottom)


def set_full_screen_bounds(window, on: bool) -> None:
    """Before full screen goes on: no limit. After it goes off: the working area again."""
    form = getattr(window, "native", None)
    if form is None:
        return
    try:
        from System import Action  # type: ignore[import-not-found]

        form.Invoke(Action(lambda: fit_maximized(form, full_screen=on)))
    except Exception:
        pass
