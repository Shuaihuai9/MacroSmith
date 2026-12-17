"""Win32 窗口查询（ctypes）：枚举、信息、前台、坐标取窗口、几何还原。

为什么单独一个模块
------------------
窗口限定录制、按键映射、回放几何还原三件事都要问同一批问题：
「这是哪个窗口」「它现在是不是前台」「指针落在谁身上」「它有多大」。
以前这类查询只有零散两个函数（``win_input.window_rect`` /
``cursor_in_window``），不足以支撑新的判定逻辑，所以集中到这里，
由 :mod:`core.window_scope` 做纯逻辑的封装，平台层只负责转发。

设计约束
--------
* **不 import Qt，也不 import 平台层**：避免与 ``core.platform`` 形成环。
* 每个函数都**不抛异常**，失败返回 ``None`` / ``False`` / 空列表；
  调用方（录制、回放）不能因为一次查询失败就中断。
* 所有矩形都是**屏幕物理像素**的 ``(left, top, right, bottom)``，
  与 ``SendInput`` 的注入坐标同一个坐标系（进程是 Per-Monitor DPI 感知）。
* 非 Windows 平台上所有函数安全返回空值，便于在 macOS 上做静态检查。
"""

from __future__ import annotations

import ctypes
import logging
import sys
from ctypes import wintypes
from pathlib import Path
from typing import Any, Optional

log = logging.getLogger(__name__)

IS_WINDOWS = sys.platform == "win32"

#: ``GetAncestor`` 的取值：取根窗口（弹出菜单、子控件都归到它所属的顶层窗口）
GA_ROOT = 2
#: ``ShowWindow`` 的取值：从最小化/最大化恢复成普通状态
SW_RESTORE = 9
#: ``SetWindowPos`` 的取值
SWP_NOZORDER = 0x0004
SWP_NOACTIVATE = 0x0010
#: ``GetWindowLongPtrW`` 的索引：扩展样式
GWL_EXSTYLE = -20
#: 工具窗口样式（不该出现在选择器里）
WS_EX_TOOLWINDOW = 0x00000080
#: ``DwmGetWindowAttribute`` 的索引：窗口是否被系统隐藏（UWP 常见）
DWMWA_CLOAKED = 14

_api: Optional["_WinApi"] = None


class _WinApi:
    """user32 / kernel32 / dwmapi 的函数签名（只声明一次，避免 x64 截断）。"""

    def __init__(self) -> None:
        self.user32 = ctypes.WinDLL("user32", use_last_error=True)
        self.kernel32 = ctypes.WinDLL("kernel32", use_last_error=True)
        try:
            self.dwmapi = ctypes.WinDLL("dwmapi", use_last_error=True)
        except OSError:  # pragma: no cover - 极老系统
            self.dwmapi = None

        u = self.user32
        u.IsWindow.argtypes = [wintypes.HWND]
        u.GetForegroundWindow.restype = wintypes.HWND
        u.WindowFromPoint.restype = wintypes.HWND
        u.WindowFromPoint.argtypes = [wintypes.POINT]
        u.GetAncestor.restype = wintypes.HWND
        u.GetAncestor.argtypes = [wintypes.HWND, ctypes.c_uint]
        u.GetWindowRect.argtypes = [wintypes.HWND, ctypes.POINTER(wintypes.RECT)]
        u.GetClientRect.argtypes = [wintypes.HWND, ctypes.POINTER(wintypes.RECT)]
        u.ClientToScreen.argtypes = [wintypes.HWND, ctypes.POINTER(wintypes.POINT)]
        u.GetWindowThreadProcessId.argtypes = [wintypes.HWND, ctypes.POINTER(wintypes.DWORD)]
        u.GetWindowTextLengthW.argtypes = [wintypes.HWND]
        u.GetWindowTextW.argtypes = [wintypes.HWND, wintypes.LPWSTR, ctypes.c_int]
        u.GetClassNameW.argtypes = [wintypes.HWND, wintypes.LPWSTR, ctypes.c_int]
        u.IsWindowVisible.argtypes = [wintypes.HWND]
        u.IsIconic.argtypes = [wintypes.HWND]
        u.IsZoomed.argtypes = [wintypes.HWND]
        u.ShowWindow.argtypes = [wintypes.HWND, ctypes.c_int]
        u.SetForegroundWindow.argtypes = [wintypes.HWND]
        u.BringWindowToTop.argtypes = [wintypes.HWND]
        u.SetWindowPos.argtypes = [
            wintypes.HWND, wintypes.HWND, ctypes.c_int, ctypes.c_int,
            ctypes.c_int, ctypes.c_int, ctypes.c_uint]
        u.GetWindowLongPtrW.restype = ctypes.c_ssize_t
        u.GetWindowLongPtrW.argtypes = [wintypes.HWND, ctypes.c_int]
        u.EnumWindows.argtypes = [ctypes.c_void_p, wintypes.LPARAM]

        try:
            u.GetDpiForWindow.restype = ctypes.c_uint
            u.GetDpiForWindow.argtypes = [wintypes.HWND]
        except AttributeError:  # pragma: no cover - Win10 1607 之前
            pass

        k = self.kernel32
        k.OpenProcess.restype = wintypes.HANDLE
        k.OpenProcess.argtypes = [wintypes.DWORD, wintypes.BOOL, wintypes.DWORD]
        k.QueryFullProcessImageNameW.argtypes = [
            wintypes.HANDLE, wintypes.DWORD, wintypes.LPWSTR,
            ctypes.POINTER(wintypes.DWORD)]
        k.CloseHandle.argtypes = [wintypes.HANDLE]


def _api_or_none() -> Optional[_WinApi]:
    """惰性加载 WinAPI；非 Windows 或加载失败时返回 ``None``。"""
    global _api
    if not IS_WINDOWS:
        return None
    if _api is None:
        try:
            _api = _WinApi()
        except Exception:  # pragma: no cover - 依赖系统库
            log.exception("加载 Win32 窗口查询接口失败")
            return None
    return _api


# ---------------------------------------------------------------------------
# 单项查询
# ---------------------------------------------------------------------------
def is_alive(handle: int) -> bool:
    """句柄是否仍然指向一个存在的窗口。"""
    api = _api_or_none()
    if api is None or not handle:
        return False
    try:
        return bool(api.user32.IsWindow(wintypes.HWND(int(handle))))
    except Exception:  # pragma: no cover
        return False


def foreground_window() -> int:
    """当前前台窗口句柄；取不到返回 0。"""
    api = _api_or_none()
    if api is None:
        return 0
    try:
        return int(api.user32.GetForegroundWindow() or 0)
    except Exception:  # pragma: no cover
        return 0


def root_window(handle: int) -> int:
    """取根窗口（弹出菜单、子控件都归到所属的顶层窗口）。"""
    api = _api_or_none()
    if api is None or not handle:
        return 0
    try:
        root = api.user32.GetAncestor(wintypes.HWND(int(handle)), GA_ROOT)
        return int(root or 0) or int(handle)
    except Exception:  # pragma: no cover
        return int(handle)


def window_at(x: int, y: int) -> int:
    """屏幕坐标处最上层的窗口，并向上取到根窗口；没有返回 0。"""
    api = _api_or_none()
    if api is None:
        return 0
    try:
        point = wintypes.POINT(int(x), int(y))
        found = api.user32.WindowFromPoint(point)
        if not found:
            return 0
        return root_window(int(found))
    except Exception:  # pragma: no cover
        return 0


def window_rect(handle: int) -> Optional[tuple[int, int, int, int]]:
    """窗口外框矩形（屏幕坐标，含标题栏与边框）。"""
    api = _api_or_none()
    if api is None or not handle:
        return None
    try:
        rect = wintypes.RECT()
        if not api.user32.GetWindowRect(wintypes.HWND(int(handle)), ctypes.byref(rect)):
            return None
        return (int(rect.left), int(rect.top), int(rect.right), int(rect.bottom))
    except Exception:  # pragma: no cover
        return None


def client_rect(handle: int) -> Optional[tuple[int, int, int, int]]:
    """客户区矩形（屏幕坐标，去掉标题栏与边框）。

    鼠标坐标真正的基准是客户区：外框一致但标题栏高度不同（换了主题、
    缩放比例、窗口阴影）时，内容区其实已经偏了几个像素。
    """
    api = _api_or_none()
    if api is None or not handle:
        return None
    try:
        rect = wintypes.RECT()
        if not api.user32.GetClientRect(wintypes.HWND(int(handle)), ctypes.byref(rect)):
            return None
        origin = wintypes.POINT(0, 0)
        if not api.user32.ClientToScreen(wintypes.HWND(int(handle)), ctypes.byref(origin)):
            return None
        width = int(rect.right - rect.left)
        height = int(rect.bottom - rect.top)
        return (int(origin.x), int(origin.y),
                int(origin.x) + width, int(origin.y) + height)
    except Exception:  # pragma: no cover
        return None


def window_title(handle: int) -> str:
    """窗口标题；取不到返回空串。"""
    api = _api_or_none()
    if api is None or not handle:
        return ""
    try:
        length = int(api.user32.GetWindowTextLengthW(wintypes.HWND(int(handle))))
        if length <= 0:
            return ""
        buf = ctypes.create_unicode_buffer(length + 1)
        api.user32.GetWindowTextW(wintypes.HWND(int(handle)), buf, length + 1)
        return buf.value or ""
    except Exception:  # pragma: no cover
        return ""


def class_name(handle: int) -> str:
    """窗口类名；取不到返回空串。"""
    api = _api_or_none()
    if api is None or not handle:
        return ""
    try:
        buf = ctypes.create_unicode_buffer(256)
        api.user32.GetClassNameW(wintypes.HWND(int(handle)), buf, 256)
        return buf.value or ""
    except Exception:  # pragma: no cover
        return ""


def window_pid(handle: int) -> int:
    """窗口所属进程号；取不到返回 0。"""
    api = _api_or_none()
    if api is None or not handle:
        return 0
    try:
        pid = wintypes.DWORD(0)
        api.user32.GetWindowThreadProcessId(
            wintypes.HWND(int(handle)), ctypes.byref(pid))
        return int(pid.value)
    except Exception:  # pragma: no cover
        return 0


def process_exe(pid: int) -> str:
    """进程映像的完整路径；取不到返回空串（普通权限即可查询）。"""
    api = _api_or_none()
    if api is None or not pid:
        return ""
    handle = None
    try:
        # PROCESS_QUERY_LIMITED_INFORMATION：普通权限即可，无需管理员
        handle = api.kernel32.OpenProcess(0x1000, False, int(pid))
        if not handle:
            return ""
        size = wintypes.DWORD(1024)
        buf = ctypes.create_unicode_buffer(size.value)
        if not api.kernel32.QueryFullProcessImageNameW(
                handle, 0, buf, ctypes.byref(size)):
            return ""
        return buf.value or ""
    except Exception:  # pragma: no cover
        return ""
    finally:
        if handle:
            try:
                api.kernel32.CloseHandle(handle)
            except Exception:  # pragma: no cover
                pass


def is_minimized(handle: int) -> bool:
    api = _api_or_none()
    if api is None or not handle:
        return False
    try:
        return bool(api.user32.IsIconic(wintypes.HWND(int(handle))))
    except Exception:  # pragma: no cover
        return False


def is_maximized(handle: int) -> bool:
    api = _api_or_none()
    if api is None or not handle:
        return False
    try:
        return bool(api.user32.IsZoomed(wintypes.HWND(int(handle))))
    except Exception:  # pragma: no cover
        return False


def dpi_for(handle: int) -> int:
    """窗口所在屏幕的 DPI；取不到按 96 处理。"""
    api = _api_or_none()
    if api is None or not handle:
        return 96
    try:
        return int(api.user32.GetDpiForWindow(wintypes.HWND(int(handle))) or 96)
    except Exception:  # pragma: no cover
        return 96


def _is_cloaked(handle: int) -> bool:
    """窗口是否被系统隐藏（UWP 的"幽灵窗口"常常可见标志为真但被披风遮住）。"""
    api = _api_or_none()
    if api is None or api.dwmapi is None:
        return False
    try:
        value = ctypes.c_int(0)
        result = api.dwmapi.DwmGetWindowAttribute(
            wintypes.HWND(int(handle)), DWMWA_CLOAKED,
            ctypes.byref(value), ctypes.sizeof(value))
        return result == 0 and bool(value.value)
    except Exception:  # pragma: no cover
        return False


def _is_tool_window(handle: int) -> bool:
    api = _api_or_none()
    if api is None:
        return False
    try:
        style = int(api.user32.GetWindowLongPtrW(wintypes.HWND(int(handle)), GWL_EXSTYLE))
        return bool(style & WS_EX_TOOLWINDOW)
    except Exception:  # pragma: no cover
        return False


# ---------------------------------------------------------------------------
# 枚举与信息汇总
# ---------------------------------------------------------------------------
def window_info(handle: int) -> Optional[dict[str, Any]]:
    """把一个句柄整理成字典（字段见 :class:`core.window_scope.WindowInfo`）。"""
    handle = int(handle or 0)
    if not handle or not is_alive(handle):
        return None
    rect = window_rect(handle)
    if rect is None:
        return None
    pid = window_pid(handle)
    return {
        "handle": handle,
        "pid": pid,
        "exe": process_exe(pid),
        "class_name": class_name(handle),
        "title": window_title(handle),
        "rect": rect,
        "client_rect": client_rect(handle),
        "maximized": is_maximized(handle),
        "dpi": dpi_for(handle),
    }


def list_top_level_windows(exclude_pid: int = 0) -> list[dict[str, Any]]:
    """枚举可见的顶层窗口。

    过滤掉三类噪音：没有标题的、工具窗口、被系统披风遮住的幽灵窗口。
    ``exclude_pid`` 用于把宏匠自己排除在选择器之外。
    """
    api = _api_or_none()
    if api is None:
        return []
    handles: list[int] = []

    def _collect(hwnd: Any, _lparam: Any) -> bool:
        try:
            handle = int(hwnd)
            if not handle:
                return True
            if not api.user32.IsWindowVisible(wintypes.HWND(handle)):
                return True
            if api.user32.GetWindowTextLengthW(wintypes.HWND(handle)) <= 0:
                return True
            if _is_tool_window(handle) or _is_cloaked(handle):
                return True
            handles.append(handle)
        except Exception:  # pragma: no cover
            pass
        return True

    try:
        callback = ctypes.WINFUNCTYPE(
            wintypes.BOOL, wintypes.HWND, wintypes.LPARAM)(_collect)
        api.user32.EnumWindows(callback, 0)
    except Exception:  # pragma: no cover - 依赖系统 API
        log.exception("枚举顶层窗口失败")
        return []

    result: list[dict[str, Any]] = []
    for handle in handles:
        info = window_info(handle)
        if info is None:
            continue
        if exclude_pid and info.get("pid") == exclude_pid:
            continue
        result.append(info)
    return result


# ---------------------------------------------------------------------------
# 几何还原 / 激活（阶段二使用，本阶段只提供能力）
# ---------------------------------------------------------------------------
def set_window_rect(handle: int, rect: tuple[int, int, int, int],
                    activate: bool = True) -> bool:
    """把窗口摆到指定外框矩形，必要时先取消最小化/最大化。

    返回是否真的调用成功。窗口不接受这个尺寸时（固定尺寸面板、商店应用）
    系统会装作成功但实际尺寸不变，所以调用方必须**重新读客户区校验**。
    """
    api = _api_or_none()
    if api is None or not handle:
        return False
    hwnd = wintypes.HWND(int(handle))
    try:
        if is_minimized(handle) or is_maximized(handle):
            api.user32.ShowWindow(hwnd, SW_RESTORE)
        left, top, right, bottom = (int(v) for v in rect)
        width = max(1, right - left)
        height = max(1, bottom - top)
        flags = SWP_NOZORDER | (0 if activate else SWP_NOACTIVATE)
        ok = bool(api.user32.SetWindowPos(
            hwnd, None, left, top, width, height, flags))
        if activate:
            activate_window(handle)
        return ok
    except Exception:  # pragma: no cover
        log.debug("设置窗口矩形失败", exc_info=True)
        return False


def activate_window(handle: int) -> bool:
    """把窗口切到前台。Windows 的前台锁会让它失败，失败返回 ``False``。"""
    api = _api_or_none()
    if api is None or not handle:
        return False
    hwnd = wintypes.HWND(int(handle))
    try:
        if is_minimized(handle):
            api.user32.ShowWindow(hwnd, SW_RESTORE)
        if api.user32.SetForegroundWindow(hwnd):
            return True
        api.user32.BringWindowToTop(hwnd)
        return foreground_window() == int(handle)
    except Exception:  # pragma: no cover
        log.debug("激活窗口失败", exc_info=True)
        return False


def client_origin(handle: int) -> tuple[int, int] | None:
    """客户区左上角在屏幕上的坐标；取不到返回 ``None``。

    ``ClientToScreen`` 直接把客户区原点 (0, 0) 换算到屏幕，一次调用搞定，
    比"取窗口矩形再算边框厚度"可靠（边框厚度随主题/DPI 变）。
    """
    api = _api_or_none()
    if api is None or not handle:
        return None
    try:
        point = wintypes.POINT(0, 0)
        if api.user32.ClientToScreen(wintypes.HWND(int(handle)),
                                     ctypes.byref(point)):
            return (int(point.x), int(point.y))
    except Exception:  # pragma: no cover
        pass
    return None


def cursor_pos() -> tuple[int, int]:
    """光标位置（屏幕物理像素）；取不到返回 ``(0, 0)``。"""
    api = _api_or_none()
    if api is None:
        return (0, 0)
    try:
        point = wintypes.POINT(0, 0)
        if api.user32.GetCursorPos(ctypes.byref(point)):
            return (int(point.x), int(point.y))
    except Exception:  # pragma: no cover
        pass
    return (0, 0)


class _MONITORINFOEXW(ctypes.Structure):
    _fields_ = [
        ("cbSize", wintypes.DWORD),
        ("rcMonitor", wintypes.RECT),
        ("rcWork", wintypes.RECT),
        ("dwFlags", wintypes.DWORD),
        ("szDevice", ctypes.c_wchar * 32),
    ]


def list_monitors() -> list[dict[str, Any]]:
    """物理显示器列表：``[{"device": r"\\\\.\\DISPLAY1", "rect": (l, t, r, b)}]``。

    用途是把屏幕物理坐标换算成 Qt 的逻辑坐标。Qt 的虚拟桌面坐标是按每块屏幕
    各自的缩放比算出来的，只有拿到"这块屏幕在系统里的物理原点"才能精确换算，
    否则高 DPI 屏上高亮框会偏。
    """
    api = _api_or_none()
    if api is None:
        return []
    result: list[dict[str, Any]] = []

    def _collect(hmonitor: Any, _hdc: Any, _rect: Any, _data: Any) -> bool:
        try:
            info = _MONITORINFOEXW()
            info.cbSize = ctypes.sizeof(_MONITORINFOEXW)
            if api.user32.GetMonitorInfoW(hmonitor, ctypes.byref(info)):
                rect = info.rcMonitor
                result.append({
                    "device": str(info.szDevice),
                    "rect": (int(rect.left), int(rect.top),
                             int(rect.right), int(rect.bottom)),
                })
        except Exception:  # pragma: no cover
            pass
        return True

    try:
        callback = ctypes.WINFUNCTYPE(
            wintypes.BOOL, wintypes.HMONITOR, wintypes.HDC,
            ctypes.POINTER(wintypes.RECT), wintypes.LPARAM)(_collect)
        api.user32.EnumDisplayMonitors(None, None, callback, 0)
    except Exception:  # pragma: no cover
        log.debug("枚举显示器失败", exc_info=True)
    return result


__all__ = [
    "IS_WINDOWS",
    "activate_window",
    "class_name",
    "client_origin",
    "client_rect",
    "cursor_pos",
    "dpi_for",
    "foreground_window",
    "is_alive",
    "is_maximized",
    "is_minimized",
    "list_monitors",
    "list_top_level_windows",
    "process_exe",
    "root_window",
    "set_window_rect",
    "window_at",
    "window_info",
    "window_pid",
    "window_rect",
    "window_title",
]
