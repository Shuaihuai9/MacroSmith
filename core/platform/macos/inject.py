"""macOS 输入注入：``CGEventPost``。

和 Windows 那边的取舍一致：不能只挪光标（``CGWarpMouseCursorPosition``
只改位置、不产生事件流，悬浮菜单、拖拽都收不到东西），必须发真实的
``kCGEventMouseMoved``。因此鼠标控制器也要把 ``position`` setter 换掉。

坐标单位是 point（不是像素）：Retina 屏上 1 point = 2 像素，但系统 API
与 ``CGEvent`` 全程都用 point，直接传即可。

键码契约见 :mod:`core.platform.base`：本模块的 ``vk`` 参数是 **Windows VK**，
内部用 :mod:`core.platform.macos.keymap` 翻成 ``CGKeyCode``。
"""

from __future__ import annotations

import ctypes
import logging
import time
from typing import Any, Optional

from core.platform.macos import keymap, quartz

log = logging.getLogger(__name__)

#: 本程序注入的每条事件都写进 ``kCGEventSourceUserData`` 的标记（"MS"）。
#: 与 Windows 的 ``core.win_input.INJECT_TAG`` 同值，日志里能一眼对上。
INJECT_TAG = 0x4D53


class MacInjector:
    """CGEvent 注入实现。"""

    def __init__(self) -> None:
        self._warned = False

    # ------------------------------------------------------------------
    # 内部
    # ------------------------------------------------------------------
    def _post(self, event: Optional[int]) -> bool:
        """给事件打上标记并投递；失败返回 False（只告警一次）。"""
        if not event:
            self._warn_once("CGEvent 创建失败")
            return False
        try:
            cg = quartz.libs().cg
            cg.CGEventSetIntegerValueField(
                event, quartz.FIELD_SOURCE_USER_DATA, INJECT_TAG)
            cg.CGEventPost(quartz.HID_EVENT_TAP, event)
            return True
        except Exception:  # pragma: no cover - 依赖系统框架
            self._warn_once("CGEventPost 调用异常")
            log.debug("CGEventPost 异常", exc_info=True)
            return False
        finally:
            quartz.cf_release(event)

    def _warn_once(self, message: str) -> None:
        """失败告警只打一次：回放有几万条事件，逐条打日志会淹掉日志文件。"""
        if self._warned:
            return
        self._warned = True
        log.warning("%s（后续同类告警已省略）", message)

    def _mouse_event(self, kind: int, x: float, y: float,
                     button: int = quartz.BUTTON_LEFT) -> bool:
        try:
            cg = quartz.libs().cg
            event = cg.CGEventCreateMouseEvent(
                None, kind, quartz.CGPoint(x, y), button)
        except Exception:  # pragma: no cover - 依赖系统框架
            self._warn_once("CGEventCreateMouseEvent 失败")
            return False
        return self._post(event)

    # ------------------------------------------------------------------
    # 协议实现
    # ------------------------------------------------------------------
    def move(self, x: int, y: int) -> bool:
        return self._mouse_event(quartz.EVENT_MOUSE_MOVED, int(x), int(y))

    def click(self, hold_ms: int = 10) -> bool:
        """在**当前指针位置**补一次左键单击（不移动指针）。"""
        pos = self.cursor_pos()
        if pos is None:
            return False
        x, y = pos
        if not self._mouse_event(quartz.EVENT_LEFT_MOUSE_DOWN, x, y):
            return False
        time.sleep(max(0, int(hold_ms)) / 1000.0)
        return self._mouse_event(quartz.EVENT_LEFT_MOUSE_UP, x, y)

    def key(self, vk: int, up: bool = False) -> bool:
        keycode = keymap.to_native(vk)
        if keycode is None:
            self._warn_once(f"键码 {vk} 在 macOS 上没有对应键")
            return False
        try:
            cg = quartz.libs().cg
            event = cg.CGEventCreateKeyboardEvent(None, keycode, not up)
        except Exception:  # pragma: no cover - 依赖系统框架
            self._warn_once("CGEventCreateKeyboardEvent 失败")
            return False
        return self._post(event)

    def key_scancode(self, vk: int, up: bool = False) -> bool:
        """macOS 没有「只给扫描码」的概念，与 :meth:`key` 等价。"""
        return self.key(vk, up=up)

    def key_physical(self, vk: int, up: bool = False) -> bool:
        """同上：CGEvent 本身就是「物理键盘事件」的形态。"""
        return self.key(vk, up=up)

    def char(self, ch: str, up: bool = False) -> bool:
        """注入单个 Unicode 字符（不经过键码映射，中文/emoji 也能打）。

        做法：造一个 keycode=0 的键盘事件，用
        ``CGEventKeyboardSetUnicodeString`` 把字符直接填进去。这是 Apple
        文档里的标准做法，不受当前键盘布局影响。
        """
        if len(ch) != 1:
            return False
        units = ch.encode("utf-16-le")
        count = len(units) // 2
        try:
            cg = quartz.libs().cg
            event = cg.CGEventCreateKeyboardEvent(None, 0, not up)
            if not event:
                self._warn_once("CGEventCreateKeyboardEvent 失败")
                return False
            buf = (ctypes.c_uint16 * count)(
                *[int.from_bytes(units[i * 2:i * 2 + 2], "little")
                  for i in range(count)])
            cg.CGEventKeyboardSetUnicodeString(event, count, buf)
        except Exception:  # pragma: no cover - 依赖系统框架
            self._warn_once("Unicode 字符注入失败")
            log.debug("CGEventKeyboardSetUnicodeString 异常", exc_info=True)
            return False
        return self._post(event)

    def delivered(self, *, scancode: bool = False) -> bool:
        """投递是否可能真正生效：看辅助功能授权 + 安全键盘输入状态。

        和 Windows 的「按键回读」不同，macOS 拿不到「刚注入的键有没有被
        系统接受」的可靠回读。这里退一步给出**前置条件**判断：

        * 没有辅助功能授权 → ``CGEventPost`` 基本无效；
        * 前台开着安全键盘输入（``Secure Input``，常见于密码框）→ 注入会被
          系统丢弃，任何模拟输入都进不去。
        """
        return self.trusted() and not self.secure_input()

    def trusted(self) -> bool:
        """是否已获得「辅助功能」授权（没授权时注入与 tap 都会静默失效）。"""
        try:
            return bool(quartz.libs().as_.AXIsProcessTrusted())
        except Exception:  # pragma: no cover - 依赖系统框架
            return False

    def secure_input(self) -> bool:
        """系统是否处于安全键盘输入状态（密码框）。"""
        try:
            return bool(quartz.libs().carbon.IsSecureEventInputEnabled())
        except Exception:  # pragma: no cover - 依赖系统框架
            return False

    def cursor_pos(self) -> Optional[tuple[int, int]]:
        """当前光标坐标（point）。"""
        try:
            cg = quartz.libs().cg
            event = cg.CGEventCreate(None)
            if not event:
                return None
            point = cg.CGEventGetLocation(event)
            quartz.cf_release(event)
            return int(point.x), int(point.y)
        except Exception:  # pragma: no cover - 依赖系统框架
            return None

    def mouse_controller(self) -> Any:
        """pynput 风格的鼠标控制器：``position`` setter 走 CGEvent。"""
        from pynput import mouse as _mouse

        injector = self

        class CGEventMouse(_mouse.Controller):
            """移动通过 ``CGEventPost`` 注入的鼠标控制器。"""

            def _position_set(self, pos) -> None:
                x, y = int(pos[0]), int(pos[1])
                injector.move(x, y)
                try:
                    self._emit("on_move", x, y, True)
                except Exception:  # pragma: no cover - 无监听器时
                    pass

        return CGEventMouse()
