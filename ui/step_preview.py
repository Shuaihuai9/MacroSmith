"""步骤编辑 · 只读预览（主界面简化版）。

* 主界面「步骤」Tab 只显示：标题 + 共 N 步 + 「精细编辑…」按钮 + 只读步骤列表
* 列表按步骤序号排序，只读；双击任意行直接打开二级编辑窗口（``open_requested``）
* 数据由 MainWindow 的 ``event_list``（二级窗口里的编辑器）通过
  ``steps_changed`` / ``highlight_changed`` 信号同步过来
"""

from __future__ import annotations

from typing import Sequence

from PySide6.QtCore import QSize, Qt, Signal
from PySide6.QtGui import QColor
from PySide6.QtWidgets import (QAbstractItemView, QHBoxLayout, QHeaderView,
                               QLabel, QPushButton, QTableWidget,
                               QTableWidgetItem, QVBoxLayout, QWidget)

from core.event_parser import Step
from ui import icons, styles
from ui.event_list import EventListWidget, _make_icon

#: 预览列：序号 / 类型 / 内容 / 时间
_PREVIEW_HEADERS = ["序号", "类型", "内容", "时间"]
_PREVIEW_COLUMNS = 4


class StepPreviewWidget(QWidget):
    """主界面步骤区：只读步骤列表 + 打开二级编辑窗口的入口。"""

    open_requested = Signal()

    def __init__(self, parent: QWidget | None = None) -> None:
        super().__init__(parent)
        self._steps: list[Step] = []
        self._current_row = -1

        layout = QVBoxLayout(self)
        layout.setContentsMargins(0, 0, 0, 0)
        layout.setSpacing(0)

        card = QWidget(self)
        card.setObjectName("ListCard")
        card_layout = QVBoxLayout(card)
        card_layout.setContentsMargins(14, 10, 14, 10)
        card_layout.setSpacing(8)

        # ---------------- 标题行：共 N 步 + 「精细编辑…」 ----------------
        head = QHBoxLayout()
        head.setSpacing(8)
        self.title = QLabel("步骤预览", card)
        self.title.setObjectName("SectionTitle")
        head.addWidget(self.title)

        self.count_label = QLabel("共 0 步", card)
        self.count_label.setObjectName("Hint")
        head.addWidget(self.count_label)
        head.addStretch(1)

        self.btn_open_editor = QPushButton("精细编辑…", card)
        self.btn_open_editor.setObjectName("PrimaryButton")
        self.btn_open_editor.setIcon(
            _make_icon(icons.ICON_EDIT, styles.ICON_ON_PRIMARY))
        self.btn_open_editor.setIconSize(QSize(16, 16))
        self.btn_open_editor.setCursor(Qt.PointingHandCursor)
        self.btn_open_editor.setFixedHeight(28)
        self.btn_open_editor.setToolTip(
            "打开二级窗口进行精细编辑：\n"
            "勾选 / 按类型全选 / 双击编辑 / 右键菜单 / 插入 / 删除 / 上移下移 / 保存")
        self.btn_open_editor.clicked.connect(self.open_requested.emit)
        head.addWidget(self.btn_open_editor)
        card_layout.addLayout(head)

        # ---------------- 只读步骤列表 ----------------
        self.table = QTableWidget(0, _PREVIEW_COLUMNS, card)
        self.table.setObjectName("PreviewTable")
        self.table.setHorizontalHeaderLabels(_PREVIEW_HEADERS)
        self.table.verticalHeader().setVisible(False)
        self.table.setSelectionBehavior(QAbstractItemView.SelectRows)
        self.table.setSelectionMode(QAbstractItemView.NoSelection)
        self.table.setEditTriggers(QAbstractItemView.NoEditTriggers)
        self.table.setWordWrap(False)
        header = self.table.horizontalHeader()
        header.setSectionResizeMode(0, QHeaderView.Fixed)
        header.setSectionResizeMode(1, QHeaderView.Fixed)
        header.setSectionResizeMode(3, QHeaderView.Fixed)
        header.setSectionResizeMode(2, QHeaderView.Stretch)
        self.table.setColumnWidth(0, 52)
        self.table.setColumnWidth(1, 76)
        self.table.setColumnWidth(3, 156)
        self.table.cellDoubleClicked.connect(lambda *_: self.open_requested.emit())
        card_layout.addWidget(self.table, 1)

        # ---------------- 提示行 ----------------
        self.hint_label = QLabel(
            "只读预览 · 双击任意行或点「精细编辑…」打开二级窗口调整步骤", card)
        self.hint_label.setObjectName("Hint")
        card_layout.addWidget(self.hint_label)

        layout.addWidget(card, 1)

    # ------------------------------------------------------------------
    # 数据同步（由 MainWindow 接线）
    # ------------------------------------------------------------------
    @property
    def steps(self) -> list[Step]:
        return list(self._steps)

    @property
    def row_count(self) -> int:
        return len(self._steps)

    def set_steps(self, steps: Sequence[Step]) -> None:
        """刷新预览步骤（只读，不清除选中状态之类的编辑概念）。"""
        self._steps = list(steps)
        self.count_label.setText(f"共 {len(self._steps)} 步")
        self.table.setRowCount(len(self._steps))
        for row, step in enumerate(self._steps):
            index_item = QTableWidgetItem(str(row + 1))
            index_item.setTextAlignment(Qt.AlignCenter)
            self.table.setItem(row, 0, index_item)
            self.table.setItem(row, 1, QTableWidgetItem(step.kind_label))
            desc_item = QTableWidgetItem(EventListWidget.describe_step(step))
            desc_item.setToolTip(desc_item.text())
            self.table.setItem(row, 2, desc_item)
            time_item = QTableWidgetItem(EventListWidget._format_step_time(step))
            time_item.setTextAlignment(Qt.AlignRight | Qt.AlignVCenter)
            self.table.setItem(row, 3, time_item)
        self._apply_highlight()

    def set_highlight(self, row: int) -> None:
        """同步回放时的当前执行行（整行淡蓝底）。"""
        row = row if 0 <= row < len(self._steps) else -1
        if row == self._current_row:
            return
        self._current_row = row
        self._apply_highlight()

    def _apply_highlight(self) -> None:
        for row in range(self.table.rowCount()):
            color = (QColor(styles.ACCENT_LIGHT) if row == self._current_row
                     else QColor(0, 0, 0, 0))
            for col in range(_PREVIEW_COLUMNS):
                item = self.table.item(row, col)
                if item is not None:
                    item.setData(Qt.BackgroundRole, color)
