"""macOS 后端：把六个能力拼成 :class:`core.platform.base.Backend`。

能力表里每一项都是**这台机器上真的能做到的事**，不是「理论上可以」：

* ``exclusive_hotkey=True`` —— ``CGEventTap`` 回调返回 NULL 就能吞事件；
* ``unicode_text=True`` —— ``CGEventKeyboardSetUnicodeString`` 能打任意字符；
* ``secure_input_detect=True`` —— ``IsSecureEventInputEnabled()`` 可查；
* ``message_input=False`` —— 没有 ``WM_CHAR`` 那种「直接往控件塞文本」的通道；
* ``elevation_check=False`` —— macOS 没有 UIPI，界面不该显示「以管理员运行」；
* ``poll_recording=False`` —— 腾讯系兼容轮询通道是 Windows 专有；
* ``cursor_in_window=False`` —— 没有窗口句柄，判断不了指针是否落在窗口内；
* ``secret_store`` 与 ``audio`` 是**运行时探测**出来的：拿不到 Keychain 就
  老实标成 ``plain``（并在界面提示），没有 afplay 就标 ``audio=False``。

⚠️ 本包无法在 Windows 上运行验证，只保证**导入**无副作用：所有系统框架
都在真正调用时才加载（见 :mod:`core.platform.macos.quartz`）。
"""

from __future__ import annotations

import logging
import subprocess
from typing import Callable, Optional

from core.platform.base import Backend, Capabilities
from core.platform.macos.audio import MacAudio
from core.platform.macos.hotkey import (MacHotkey, hook_supported,
                                        protected_vks, trusted)
from core.platform.macos.inject import MacInjector
from core.platform.macos.keymap import to_canonical, to_native
from core.platform.macos.screen import MacScreen
from core.platform.macos.secret import MacSecret
from core.platform.macos.shell import MacShell

log = logging.getLogger(__name__)


class MacKeys:
    """键码规范化：``CGKeyCode`` <-> Windows VK。"""

    def to_canonical(self, native_vk: int) -> Optional[int]:
        return to_canonical(native_vk)

    def to_native(self, canonical_vk: int) -> Optional[int]:
        return to_native(canonical_vk)


class MacClipboard:
    """剪贴板文本读取：``pbpaste``（系统自带，不需要框架绑定）。"""

    def read_text(self) -> str:
        try:
            result = subprocess.run(
                ["/usr/bin/pbpaste"], capture_output=True, timeout=2.0)
        except Exception:  # pragma: no cover - 极端环境
            log.debug("pbpaste 调用失败", exc_info=True)
            return ""
        if result.returncode != 0:
            return ""
        try:
            return result.stdout.decode("utf-8", "replace")
        except Exception:  # pragma: no cover
            return ""


class MacWindows:
    """窗口查询占位实现。

    窗口限定录制 / 回放 / 按键映射是 Windows 侧先落地的能力，macOS 上
    能力位 ``window_scope`` 为 ``False``，界面据此灰显与提示。
    这一层先把契约补齐（返回空值），等真正排期到 macOS 再实现，
    避免在 Windows 上先写一份无法验证的 CGWindowList 逻辑。
    """

    def list_windows(self, exclude_pid: int = 0) -> list:
        return []

    def info(self, handle: int) -> Optional[dict]:
        return None

    def foreground(self) -> int:
        return 0

    def window_at(self, x: int, y: int) -> int:
        return 0

    def root(self, handle: int) -> int:
        return 0

    def pid(self, handle: int) -> int:
        return 0

    def client_origin(self, handle: int):
        return None

    def set_rect(self, handle: int, rect, activate: bool = True) -> bool:
        return False

    def activate(self, handle: int) -> bool:
        return False

    def monitors(self) -> list:
        return []


def _make_hotkey(on_hotkey: Callable[[int], None],
                 should_block: Optional[Callable[[int], bool]] = None,
                 map_key: Optional[Callable[[int, int], bool]] = None,
                 on_mapped: Optional[Callable[[int, int], None]] = None
                 ) -> MacHotkey:
    # 窗口内按键映射依赖 ``window_scope`` 能力（macOS 为 False），这里收下
    # 参数只为签名一致；映射层永远不会在 macOS 上被启用。
    return MacHotkey(on_hotkey=on_hotkey, should_block=should_block)


def build_caps() -> Capabilities:
    """探测本机实际能力（Keychain / 提示音）。"""
    try:
        secret_store = "keychain" if MacSecret().available() else "plain"
    except Exception:  # pragma: no cover - 依赖系统框架
        secret_store = "plain"
    return Capabilities(
        name="macos",
        coord_unit="pt",
        secret_store=secret_store,
        audio=MacAudio().available(),
        exclusive_hotkey=True,
        unicode_text=True,
        secure_input_detect=True,
        elevation_check=False,
        process_integrity=False,
        message_input=False,
        click_first_for_focus=True,
        multi_monitor=True,
        poll_recording=False,
        window_scope=False,
        cursor_in_window=False,
        clipboard=True,
        script_coords_portable=False,
    )


def create() -> Backend:
    """组装 macOS 后端。"""
    injector = MacInjector()
    return Backend(
        caps=build_caps(),
        injector=injector,
        screen=MacScreen(injector),
        windows=MacWindows(),
        audio=MacAudio(),
        secret=MacSecret(),
        shell=MacShell(),
        keys=MacKeys(),
        clipboard=MacClipboard(),
        hotkey_factory=_make_hotkey,
        hotkey_supported=hook_supported,
        protected_vks=protected_vks,
    )


__all__ = ["create", "build_caps", "trusted"]
