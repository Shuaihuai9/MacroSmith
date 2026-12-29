"""卡片标题旁的说明入口（2026-12-29）。

界面上不再常驻成段说明，改成标题后面一个 14px 的小圆点：鼠标停上去
（或点一下）弹出该功能的完整说明。图标走 ``ui/icons`` 的自绘约定，
不使用 emoji / 字形符号，跟随主题切换颜色。
"""

from __future__ import annotations

from PySide6.QtCore import QRectF, Qt
from PySide6.QtGui import QPainter
from PySide6.QtWidgets import QWidget

from . import icons, styles


class InfoDot(QWidget):
    """14px 的「i」小标：鼠标悬浮显示 ``tip``，不占版面。"""

    def __init__(self, tip: str, parent: QWidget | None = None,
                 size: int = 14) -> None:
        super().__init__(parent)
        self._hover = False
        self.setFixedSize(size, size)
        self.setToolTip(tip)
        self.setCursor(Qt.WhatsThisCursor)

    def tip_text(self) -> str:
        """当前挂着的说明文字（测试用）。"""
        return self.toolTip()

    # ------------------------------------------------------------------
    # 悬停高亮：灰 → 次文本色，提示「这里能看说明」
    # ------------------------------------------------------------------
    def enterEvent(self, event) -> None:  # noqa: N802 - Qt 命名
        self._hover = True
        self.update()
        super().enterEvent(event)

    def leaveEvent(self, event) -> None:  # noqa: N802 - Qt 命名
        self._hover = False
        self.update()
        super().leaveEvent(event)

    def paintEvent(self, event) -> None:  # noqa: N802 - Qt 命名
        painter = QPainter(self)
        color = styles.TEXT_SECONDARY if self._hover else styles.TEXT_MUTED
        icons.paint_icon(painter, icons.ICON_INFO, QRectF(self.rect()), color)
