"""窗口捕获遮罩：像截图工具那样，蒙住整个桌面，指到哪个窗口就框哪个。

交互（与 PixPin 的取窗口一致）
------------------------------
1. 点「选择窗口」→ 全部显示器被半透明蒙罩盖住；
2. 指针移到哪个窗口上，就把那个窗口亮出来并描边，标题显示在框边上；
3. **单击**（或双击）确认捕获，Esc / 右键取消。

为什么不用「列表选窗口」
------------------------
列表里同名的窗口分不清（两个资源管理器、两个浏览器窗口），而且用户还得先在
一堆标题里找。指哪打哪没有歧义，操作也少一步。

实现要点
--------
* 遮罩本身盖在一切上面，所以**不能**用 ``WindowFromPoint`` 找窗口（命中的是遮罩自己）。
  这里改为：打开时枚举一次可见顶层窗口（EnumWindows 的顺序就是 Z 序，从最上面开始），
  取"包含指针位置的第一个"，等价于"最上层可交互窗口"。
* 窗口矩形是**屏幕物理像素**，而 Qt 画图用逻辑坐标。换算依赖每个显示器的物理原点
  与缩放比（见 :func:`core.window_scope.physical_to_logical`），高 DPI 屏也不会偏。
"""

from __future__ import annotations

import os
from typing import Optional

from PySide6.QtCore import QPoint, QRect, Qt, QTimer
from PySide6.QtGui import (QColor, QCursor, QGuiApplication, QKeyEvent,
                           QMouseEvent, QPainter, QPen)
from PySide6.QtWidgets import QDialog, QWidget

from core import window_scope as ws
from core.window_scope import WindowInfo, WindowRef
from ui import styles

#: 蒙罩底色（与取点遮罩同一套视觉）
_DIM = QColor(15, 17, 21, 128)
#: 文字底色
_LABEL_BG = QColor(20, 22, 26, 225)
#: 正文颜色
_TEXT = QColor(255, 255, 255, 240)
#: 目标窗口最小尺寸（像素），过滤掉那些一像素的辅助窗
_MIN_SIZE = 24
#: 桌面 / 任务栏这类"窗口"，不该被当成目标
_SHELL_CLASSES = {
    "progman", "workerw", "shell_traywnd", "shell_secondarytraywnd",
    "tasklistthumbnailwnd", "windows.ui.core.corewindow",
    "toplevelwindowforapplicationframehost",
}


class WindowCaptureOverlay(QDialog):
    """全屏窗口捕获遮罩（单击确认、Esc/右键取消）。"""

    def __init__(self, parent: QWidget | None = None) -> None:
        super().__init__(parent)
        self.setWindowFlags(Qt.FramelessWindowHint | Qt.WindowStaysOnTopHint
                            | Qt.Tool)
        self.setAttribute(Qt.WA_TranslucentBackground)
        self.setCursor(Qt.ArrowCursor)
        self.setMouseTracking(True)
        self.setModal(True)

        #: 捕获结果；取消时为 ``None``
        self.picked: Optional[WindowRef] = None
        self._monitors = ws.monitors()
        self._screens: list[dict] = []
        for screen in QGuiApplication.screens():
            geometry = screen.geometry()
            self._screens.append({
                "name": screen.name(),
                "x": geometry.x(),
                "y": geometry.y(),
                "ratio": float(screen.devicePixelRatio() or 1.0),
            })
        #: 候选窗口（逻辑坐标矩形, 快照），保持 Z 序：越靠前越上层
        self._candidates: list[tuple[QRect, WindowInfo]] = []
        self._hover: Optional[WindowInfo] = None
        self._hover_rect: Optional[QRect] = None      # 遮罩内局部坐标

        self.setGeometry(self._virtual_geometry())
        self._reload_candidates()

    # ------------------------------------------------------------------
    # 几何
    # ------------------------------------------------------------------
    @staticmethod
    def _virtual_geometry() -> QRect:
        rect = QRect()
        for screen in QGuiApplication.screens():
            rect = rect.united(screen.geometry())
        if rect.isNull():  # pragma: no cover - 理论上总有主屏
            rect = QGuiApplication.primaryScreen().geometry()
        return rect

    def _to_logical(self, rect: tuple[int, int, int, int]) -> Optional[QRect]:
        """物理像素矩形 → Qt 逻辑坐标矩形；换算不了返回 ``None``。"""
        left, top, right, bottom = (int(v) for v in rect)
        first = ws.physical_to_logical(left, top, self._monitors, self._screens)
        last = ws.physical_to_logical(max(left, right - 1), max(top, bottom - 1),
                                      self._monitors, self._screens)
        if first is None or last is None:
            return None
        return QRect(QPoint(*first), QPoint(*last))

    def _reload_candidates(self) -> None:
        """枚举候选窗口（跳过宏匠自己、桌面/任务栏、过小的辅助窗）。"""
        exclude = os.getpid()
        self._candidates = []
        for info in ws.list_windows(exclude_pid=exclude):
            if (info.class_name or "").strip().lower() in _SHELL_CLASSES:
                continue
            width = abs(int(info.rect[2]) - int(info.rect[0]))
            height = abs(int(info.rect[3]) - int(info.rect[1]))
            if width < _MIN_SIZE or height < _MIN_SIZE:
                continue
            rect = self._to_logical(info.rect)
            if rect is None or rect.isNull():
                continue
            self._candidates.append((rect, info))

    # ------------------------------------------------------------------
    # 悬停
    # ------------------------------------------------------------------
    def _update_hover(self, global_point: QPoint) -> None:
        hit: Optional[WindowInfo] = None
        hit_rect: Optional[QRect] = None
        for rect, info in self._candidates:
            if rect.contains(global_point):
                hit, hit_rect = info, rect
                break
        if hit is None:
            changed = self._hover is not None
            self._hover, self._hover_rect = None, None
            if changed:
                self.update()
            return
        origin = self.geometry().topLeft()
        self._hover = hit
        self._hover_rect = hit_rect.translated(-origin.x(), -origin.y())
        self.update()

    def _sync_hover(self) -> None:
        self._update_hover(QCursor.pos())

    # ------------------------------------------------------------------
    # 绘制
    # ------------------------------------------------------------------
    def paintEvent(self, event) -> None:  # noqa: N802 - Qt 命名
        painter = QPainter(self)
        target = self._hover_rect
        if target is None:
            painter.fillRect(self.rect(), _DIM)
        else:
            # 只画目标窗口四周的四条带子：窗口本身不压暗，等于"把目标亮出来"。
            # 不用 CompositionMode 打洞，避免逐像素透明在部分显卡驱动上出条纹。
            full = self.rect()
            painter.fillRect(QRect(full.left(), full.top(), full.width(),
                                   max(0, target.top() - full.top())), _DIM)
            painter.fillRect(QRect(full.left(), target.bottom() + 1, full.width(),
                                   max(0, full.bottom() - target.bottom() - 1)), _DIM)
            painter.fillRect(QRect(full.left(), target.top(),
                                   max(0, target.left() - full.left()),
                                   target.height()), _DIM)
            painter.fillRect(QRect(target.right() + 1, target.top(),
                                   max(0, full.right() - target.right()),
                                   target.height()), _DIM)

            pen = QPen(QColor(styles.ACCENT))
            pen.setWidth(2)
            painter.setPen(pen)
            painter.setBrush(Qt.NoBrush)
            painter.drawRect(target.adjusted(1, 1, -1, -1))

            # 目标区域必须留一点点不透明度（alpha=1，肉眼看不出来）。
            # 蒙罩是逐像素透明的分层窗口，**全透明像素不参与命中测试**：
            # 如果这块完全不画，点在目标窗口上会直接穿透到下层窗口，
            # 遮罩收不到点击，表现就是"双击、回车都没反应，只能用 Esc 退出"。
            painter.fillRect(target, QColor(0, 0, 0, 1))
            self._paint_target_label(painter, target)
        self._paint_hint(painter)
        painter.end()

    def _paint_target_label(self, painter: QPainter, target: QRect) -> None:
        """在框边上方显示"标题（进程）+ 尺寸"。"""
        info = self._hover
        if info is None:
            return
        title = info.title or info.exe_basename or info.class_name or "未命名窗口"
        size = info.client_size
        text = f"{title}  ·  {info.exe_basename}"
        if size:
            text += f"  ·  {size[0]}×{size[1]}"
        metrics = painter.fontMetrics()
        width = min(metrics.horizontalAdvance(text) + 20, max(240, self.width() - 16))
        height = metrics.height() + 10
        x = max(self.rect().left() + 8, min(target.left(), self.width() - width - 8))
        y = target.top() - height - 6
        if y < self.rect().top() + 8:
            y = min(target.top() + 6, self.height() - height - 8)
        painter.setPen(Qt.NoPen)
        painter.setBrush(_LABEL_BG)
        painter.drawRoundedRect(x, y, width, height, 5, 5)
        painter.setPen(_TEXT)
        painter.drawText(QRect(x + 10, y, width - 20, height),
                         Qt.AlignVCenter | Qt.AlignLeft,
                         metrics.elidedText(text, Qt.ElideRight, max(40, width - 20)))

    def _paint_hint(self, painter: QPainter) -> None:
        text = "把指针移到目标窗口上 · 单击捕获 · Esc 或右键取消"
        metrics = painter.fontMetrics()
        width = metrics.horizontalAdvance(text) + 32
        height = metrics.height() + 14
        x = (self.width() - width) // 2
        painter.setPen(Qt.NoPen)
        painter.setBrush(_LABEL_BG)
        painter.drawRoundedRect(x, 24, width, height, 7, 7)
        painter.setPen(_TEXT)
        painter.drawText(QRect(x, 24, width, height), Qt.AlignCenter, text)

    # ------------------------------------------------------------------
    # 交互
    # ------------------------------------------------------------------
    def showEvent(self, event) -> None:  # noqa: N802 - Qt 命名
        super().showEvent(event)
        self.raise_()
        self.activateWindow()
        QTimer.singleShot(0, self._sync_hover)

    def mouseMoveEvent(self, event: QMouseEvent) -> None:  # noqa: N802
        self._update_hover(event.globalPosition().toPoint())

    def mousePressEvent(self, event: QMouseEvent) -> None:  # noqa: N802
        if event.button() == Qt.LeftButton:
            # 兜底：万一没有收到对应的移动事件（比如遮罩刚弹出、光标没动过），
            # 也按这次点击的位置重新判定一次，避免"点了没反应"。
            self._update_hover(event.globalPosition().toPoint())
            self._confirm()
        else:
            self.reject()

    def mouseDoubleClickEvent(self, event: QMouseEvent) -> None:  # noqa: N802
        if event.button() == Qt.LeftButton:
            self._update_hover(event.globalPosition().toPoint())
            self._confirm()

    def keyPressEvent(self, event: QKeyEvent) -> None:  # noqa: N802
        if event.key() == Qt.Key_Escape:
            self.reject()
            return
        if event.key() in (Qt.Key_Return, Qt.Key_Enter):
            self._confirm()
            return
        super().keyPressEvent(event)

    def _confirm(self) -> None:
        if self._hover is None:
            return
        self.picked = self._hover.as_ref()
        self.accept()


def pick_window(parent: QWidget | None = None,
                current: Optional[WindowRef] = None) -> Optional[WindowRef]:
    """弹出窗口捕获遮罩；选定返回窗口描述，取消返回 ``None``。

    ``current`` 只为保持调用方签名稳定（例如"重新选择"时传入旧目标），
    捕获遮罩是"指哪打哪"，不需要预选。
    """
    overlay = WindowCaptureOverlay(parent)
    if overlay.exec() == QDialog.Accepted and overlay.picked is not None:
        return overlay.picked
    return None


__all__ = ["WindowCaptureOverlay", "pick_window"]
