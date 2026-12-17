"""Windows 后端：把现有实现原样包起来，逻辑一行不改。

设计取向
--------
这一层**只做转发**，不复制、不重写、不"顺手优化"任何 Win32 逻辑。原因很
实际：``tests/test_core.py`` 直接 import ``core.win_input`` 并打桩它的内部
（``_call_send_input``、``to_absolute_xy``、``ctypes.windll.user32.GetAsyncKeyState``），
把实现搬进本模块会连带改掉几十处测试断言。适配层的价值在于「有替换点」，
不在于「目录好看」。

所有模块都在 :func:`create` 里延迟导入：非 Windows 平台导入本模块时不应
有任何副作用，也不能因为 ``win_input`` 里的 ctypes 结构体定义而报错。
"""

from __future__ import annotations

from typing import Any, Callable, Iterable, Optional

from core.platform.base import Backend, Capabilities

#: Windows 后端的能力表（全是 True —— 界面在 Windows 上的表现不允许变化）
WINDOWS_CAPS = Capabilities(
    name="windows",
    coord_unit="px",
    secret_store="dpapi",
    audio=True,
    exclusive_hotkey=True,
    unicode_text=True,
    secure_input_detect=False,
    elevation_check=True,
    process_integrity=True,
    message_input=True,
    click_first_for_focus=True,
    multi_monitor=True,
    poll_recording=True,
    window_scope=True,
    cursor_in_window=True,
    clipboard=True,
    script_coords_portable=False,
)


class _Injector:
    """转发到 :mod:`core.win_input`。"""

    def __init__(self, wi: Any) -> None:
        self._wi = wi

    def move(self, x: int, y: int) -> bool:
        return self._wi.send_mouse_move(x, y)

    def click(self, hold_ms: int = 10) -> bool:
        return self._wi.click_left(hold_ms=hold_ms)

    def key(self, vk: int, up: bool = False) -> bool:
        return self._wi.send_key(vk, up=up)

    def key_scancode(self, vk: int, up: bool = False) -> bool:
        return self._wi.send_key_scancode(vk, up=up)

    def key_physical(self, vk: int, up: bool = False) -> bool:
        return self._wi.send_physical_key(vk, up=up)

    def char(self, ch: str, up: bool = False) -> bool:
        return self._wi.send_char(ch, up=up)

    def delivered(self, *, scancode: bool = False) -> bool:
        return self._wi.injection_delivered(scancode=scancode)

    def mouse_controller(self) -> Any:
        return self._wi.make_sendinput_mouse()


class _Screen:
    """转发到 :mod:`core.win_input` 与 :mod:`utils.win_utils`。"""

    def __init__(self, wi: Any, wu: Any) -> None:
        self._wi = wi
        self._wu = wu

    def virtual_rect(self) -> tuple[int, int, int, int]:
        return self._wu.virtual_screen_rect()

    def primary_size(self) -> tuple[int, int]:
        return self._wu.primary_screen_size()

    def clamp(self, x: int, y: int) -> tuple[int, int, bool]:
        return self._wu.clamp_to_virtual_screen(x, y)

    def cursor_pos(self) -> Optional[tuple[int, int]]:
        return self._wi.get_cursor_pos()

    def window_rect(self, handle: int) -> Optional[tuple[int, int, int, int]]:
        return self._wi.window_rect(handle)

    def cursor_in_window(self, handle: int) -> bool:
        return self._wi.cursor_in_window(handle)


class _Windows:
    """转发到 :mod:`core.win_window`（窗口枚举 / 查询 / 几何还原）。"""

    def __init__(self, ww: Any) -> None:
        self._ww = ww

    def list_windows(self, exclude_pid: int = 0) -> list:
        return self._ww.list_top_level_windows(exclude_pid=exclude_pid)

    def info(self, handle: int) -> Optional[dict]:
        return self._ww.window_info(int(handle))

    def foreground(self) -> int:
        return self._ww.foreground_window()

    def window_at(self, x: int, y: int) -> int:
        return self._ww.window_at(int(x), int(y))

    def root(self, handle: int) -> int:
        return self._ww.root_window(int(handle))

    def pid(self, handle: int) -> int:
        return self._ww.window_pid(int(handle))

    def client_origin(self, handle: int):
        return self._ww.client_origin(int(handle))

    def set_rect(self, handle: int, rect, activate: bool = True) -> bool:
        return self._ww.set_window_rect(int(handle), tuple(rect), activate=activate)

    def activate(self, handle: int) -> bool:
        return self._ww.activate_window(int(handle))

    def monitors(self) -> list:
        return self._ww.list_monitors()


class _Audio:
    """转发到 :mod:`core.sound`（winsound）。"""

    def __init__(self, snd: Any) -> None:
        self._snd = snd

    def available(self) -> bool:
        return self._snd.is_available()

    def play(self, cue: str) -> bool:
        return self._snd.play(cue)

    def set_enabled(self, enabled: bool) -> None:
        self._snd.set_enabled(enabled)


class _Secret:
    """转发到 :mod:`core.quick_input`（DPAPI + 附加熵）。"""

    def __init__(self, qi: Any) -> None:
        self._qi = qi

    def protect(self, text: object) -> str:
        return self._qi.protect(text)

    def unprotect(self, value: object) -> str:
        return self._qi.unprotect(value)

    def is_protected(self, value: object) -> bool:
        return self._qi.is_protected(value)

    def needs_upgrade(self, value: object) -> bool:
        return self._qi.needs_upgrade(value)


class _Keys:
    """Windows 键码即规范键码，恒等映射。"""

    def to_canonical(self, native_vk: int) -> Optional[int]:
        return int(native_vk)

    def to_native(self, canonical_vk: int) -> Optional[int]:
        return int(canonical_vk)


class _Clipboard:
    """转发到 :mod:`core.quick_input` 的 Win32 剪贴板读取。"""

    def __init__(self, qi: Any) -> None:
        self._qi = qi

    def read_text(self) -> str:
        return self._qi.read_clipboard_text()


class _Shell:
    """转发到 :mod:`utils.win_utils`（互斥体 / DPI / 权限 / 前台标题）。"""

    def __init__(self, wu: Any) -> None:
        self._wu = wu

    def data_dir(self) -> Any:
        return self._wu.app_data_dir()

    def missing_permissions(self) -> tuple:
        """Windows 的权限是「以管理员运行」，没有需要授予的系统开关。"""
        return ()

    def request_permissions(self) -> None:
        return None

    def open_permission_settings(self) -> None:
        return None

    def acquire_single_instance(self) -> bool:
        return self._wu.acquire_single_instance()

    def release_single_instance(self) -> None:
        self._wu.release_single_instance()

    def enable_dpi_awareness(self) -> None:
        self._wu.enable_dpi_awareness()

    def is_admin(self) -> bool:
        return self._wu.is_admin()

    def foreground_window_title(self) -> str:
        return self._wu.foreground_window_title()


def _make_hotkey(on_hotkey: Callable[[int], None],
                 should_block: Optional[Callable[[int], bool]] = None,
                 map_key: Optional[Callable[[int, int], bool]] = None,
                 on_mapped: Optional[Callable[[int, int], None]] = None) -> Any:
    """构造 :class:`core.hotkey_hook.KeyboardHook`（延迟导入）。"""
    from core.hotkey_hook import KeyboardHook

    return KeyboardHook(on_hotkey=on_hotkey, should_block=should_block,
                        map_key=map_key, on_mapped=on_mapped)


def _hotkey_supported() -> bool:
    from core.hotkey_hook import hook_supported

    return bool(hook_supported())


def _protected_vks() -> Iterable[int]:
    from core.hotkey_hook import protected_vks

    return protected_vks()


def create() -> Backend:
    """组装 Windows 后端。"""
    from core import quick_input as qi
    from core import sound as snd
    from core import win_input as wi
    from core import win_window as ww
    from utils import win_utils as wu

    return Backend(
        caps=WINDOWS_CAPS,
        injector=_Injector(wi),
        screen=_Screen(wi, wu),
        windows=_Windows(ww),
        audio=_Audio(snd),
        secret=_Secret(qi),
        shell=_Shell(wu),
        keys=_Keys(),
        clipboard=_Clipboard(qi),
        hotkey_factory=_make_hotkey,
        hotkey_supported=_hotkey_supported,
        protected_vks=_protected_vks,
    )
