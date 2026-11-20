"""창 제목 줄 색을 화면 테마에 맞춘다 (Windows, 2026-11-20, 사용자: "상단 title 패널 부분도 색깔 맞춰줄 수 있나").

제목 줄은 Windows(DWM)가 그리는 곳이라 화면 CSS로는 못 바꾼다 → DwmSetWindowAttribute:
- Windows 11(빌드 22000+): 제목 줄 색(35)·글자색(36)·테두리 색(34)을 탭 줄과 같은 색으로.
- Windows 10(1809+): 어두운 제목 줄(20, 옛 빌드는 19)만 — 색은 시스템의 어두운 색(#202020 근처).
이 프로세스의 보이는 최상위 창(본 창·▶ 실행해서 보기 창·claude.ai 링크 창) 모두에. 다른 OS에선 아무 일도 하지 않는다.
"""
from __future__ import annotations

import sys
import threading

# ui/index.html의 탭 줄(--bg-sidebar)·글자(--text-primary)·테두리(--border-subtle)와 같은 색
COLORS = {
    "dark": {"caption": "#262626", "text": "#dadada", "border": "#363636"},
    "light": {"caption": "#f6f6f6", "text": "#222222", "border": "#e0e0e0"},
}
_theme = "dark"
_lock = threading.Lock()


def _colorref(hex_color: str) -> int:
    h = hex_color.lstrip("#")
    r, g, b = int(h[0:2], 16), int(h[2:4], 16), int(h[4:6], 16)
    return r | (g << 8) | (b << 16)   # COLORREF = 0x00BBGGRR


_api = None


def _dll():
    """user32·dwmapi 함수에 인자 형식을 정해 둔다 — 안 정하면 64비트 창 핸들이 int로 잘려 넘어갈 수 있다"""
    global _api
    if _api is None:
        import ctypes
        from ctypes import wintypes
        user32 = ctypes.WinDLL("user32", use_last_error=True)
        dwm = ctypes.WinDLL("dwmapi")
        user32.GetWindowThreadProcessId.argtypes = [wintypes.HWND, ctypes.POINTER(wintypes.DWORD)]
        user32.GetWindowThreadProcessId.restype = wintypes.DWORD
        user32.IsWindowVisible.argtypes = [wintypes.HWND]
        user32.IsWindowVisible.restype = wintypes.BOOL
        user32.GetWindow.argtypes = [wintypes.HWND, wintypes.UINT]
        user32.GetWindow.restype = wintypes.HWND
        user32.SetWindowPos.argtypes = [wintypes.HWND, wintypes.HWND, ctypes.c_int, ctypes.c_int, ctypes.c_int, ctypes.c_int, wintypes.UINT]
        user32.SetWindowPos.restype = wintypes.BOOL
        dwm.DwmSetWindowAttribute.argtypes = [wintypes.HWND, wintypes.DWORD, ctypes.c_void_p, wintypes.DWORD]
        dwm.DwmSetWindowAttribute.restype = ctypes.c_long
        _api = (user32, dwm)
    return _api


def _our_windows():
    import ctypes
    from ctypes import wintypes
    user32, _ = _dll()
    pid = ctypes.windll.kernel32.GetCurrentProcessId()
    found = []

    @ctypes.WINFUNCTYPE(wintypes.BOOL, wintypes.HWND, wintypes.LPARAM)
    def cb(hwnd, _):
        p = wintypes.DWORD()
        user32.GetWindowThreadProcessId(hwnd, ctypes.byref(p))
        if p.value == pid and user32.IsWindowVisible(hwnd) and not user32.GetWindow(hwnd, 4):   # GW_OWNER: 떠 있는 작은 창은 빼고
            found.append(hwnd)
        return True
    user32.EnumWindows(cb, 0)
    return found


def _apply(hwnd, theme: str) -> None:
    import ctypes
    user32, dwm = _dll()
    c = COLORS.get(theme, COLORS["dark"])

    def set_attr(attr: int, value: int) -> bool:
        v = ctypes.c_int(value)
        return dwm.DwmSetWindowAttribute(hwnd, attr, ctypes.byref(v), ctypes.sizeof(v)) == 0

    dark = 1 if theme == "dark" else 0
    if not set_attr(20, dark):          # DWMWA_USE_IMMERSIVE_DARK_MODE
        set_attr(19, dark)              # Windows 10 1809~1909
    if sys.getwindowsversion().build >= 22000:
        set_attr(35, _colorref(c["caption"]))   # DWMWA_CAPTION_COLOR
        set_attr(36, _colorref(c["text"]))      # DWMWA_TEXT_COLOR
        set_attr(34, _colorref(c["border"]))    # DWMWA_BORDER_COLOR
    # Windows 10은 다시 그려야 바로 바뀐다(SWP_NOMOVE|NOSIZE|NOZORDER|NOACTIVATE|FRAMECHANGED)
    user32.SetWindowPos(hwnd, None, 0, 0, 0, 0, 0x0001 | 0x0002 | 0x0004 | 0x0010 | 0x0020)


def apply_all(theme: str | None = None) -> int:
    """이 프로세스의 창 모두에 지금(또는 주어진) 테마 색. 바꾼 창 수"""
    global _theme
    if theme in COLORS:
        _theme = theme
    if sys.platform != "win32":
        return 0
    n = 0
    with _lock:
        try:
            for hwnd in _our_windows():
                try:
                    _apply(hwnd, _theme)
                    n += 1
                except Exception:
                    pass
        except Exception as e:
            print(f"[WARN] title bar color: {e}")
    return n


def follow(window) -> None:
    """pywebview 창이 뜨면 지금 테마 색으로(새로 띄우는 창마다 부른다)"""
    if sys.platform != "win32":
        return
    try:
        window.events.shown += lambda: threading.Timer(0.15, apply_all).start()
    except Exception:
        pass
