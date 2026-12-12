"""macOS 屏幕几何：多显示器虚拟桌面、光标位置。

坐标单位是 point。多显示器的虚拟桌面是所有活动屏幕外接矩形的并集，
原点可能为负（副屏在左侧/上方时），这一点与 Windows 的
``SM_*VIRTUALSCREEN`` 一致，所以 :meth:`clamp` 的语义可以完全照搬。
"""

from __future__ import annotations

import ctypes
import logging
from typing import Optional

from core.platform.macos import quartz

log = logging.getLogger(__name__)

#: 一次最多枚举多少块屏幕（超出部分忽略，实际不会有人接这么多）
_MAX_DISPLAYS = 16


class MacScreen:
    """基于 ``CGDisplayBounds`` 的屏幕几何。"""

    def __init__(self, injector=None) -> None:
        self._injector = injector

    def virtual_rect(self) -> tuple[int, int, int, int]:
        """虚拟桌面 ``(left, top, width, height)``（point）。"""
        try:
            cg = quartz.libs().cg
            ids = (quartz.CGDirectDisplayID * _MAX_DISPLAYS)()
            count = ctypes.c_uint32(0)
            err = cg.CGGetActiveDisplayList(_MAX_DISPLAYS, ids,
                                            ctypes.byref(count))
            if err != 0 or count.value <= 0:
                return self._fallback()
            left = top = None
            right = bottom = None
            for index in range(min(count.value, _MAX_DISPLAYS)):
                rect = cg.CGDisplayBounds(ids[index])
                x0, y0 = float(rect.origin.x), float(rect.origin.y)
                x1 = x0 + float(rect.size.width)
                y1 = y0 + float(rect.size.height)
                left = x0 if left is None else min(left, x0)
                top = y0 if top is None else min(top, y0)
                right = x1 if right is None else max(right, x1)
                bottom = y1 if bottom is None else max(bottom, y1)
            if left is None or right is None:
                return self._fallback()
            width = int(round(right - left))
            height = int(round(bottom - top))
            if width <= 0 or height <= 0:
                return self._fallback()
            return int(round(left)), int(round(top)), width, height
        except Exception:  # pragma: no cover - 依赖系统框架
            log.debug("读取虚拟桌面失败", exc_info=True)
            return self._fallback()

    def primary_size(self) -> tuple[int, int]:
        """主屏尺寸（point）。"""
        try:
            cg = quartz.libs().cg
            rect = cg.CGDisplayBounds(cg.CGMainDisplayID())
            width = int(round(float(rect.size.width)))
            height = int(round(float(rect.size.height)))
            if width > 0 and height > 0:
                return width, height
        except Exception:  # pragma: no cover - 依赖系统框架
            log.debug("读取主屏尺寸失败", exc_info=True)
        left, top, width, height = self._fallback()
        return width, height

    def clamp(self, x: int, y: int) -> tuple[int, int, bool]:
        """把坐标钳制进虚拟桌面，返回 ``(x, y, changed)``。"""
        left, top, width, height = self.virtual_rect()
        max_x = left + width - 1
        max_y = top + height - 1
        try:
            src_x, src_y = int(x), int(y)
        except (TypeError, ValueError):
            return left, top, True
        clamped_x = min(max(src_x, left), max_x)
        clamped_y = min(max(src_y, top), max_y)
        return clamped_x, clamped_y, (clamped_x != src_x or clamped_y != src_y)

    def cursor_pos(self) -> Optional[tuple[int, int]]:
        if self._injector is not None:
            return self._injector.cursor_pos()
        return None

    def window_rect(self, handle: int) -> Optional[tuple[int, int, int, int]]:
        """macOS 没有「窗口句柄」这一层，取不到矩形时返回 ``None``。"""
        return None

    def cursor_in_window(self, handle: int) -> bool:
        """没有窗口矩形就无从判断；能力表里 ``cursor_in_window`` 已置 False。"""
        return False

    @staticmethod
    def _fallback() -> tuple[int, int, int, int]:
        """极端情况下退化成一块 1440x900 的桌面，保证注入不会整体失效。"""
        return 0, 0, 1440, 900
