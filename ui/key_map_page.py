"""按键映射页（方案三「工作台」第 5 份）：左「窗口映射列表」、右「当前绑定 + 映射行」。

布局::

    ┌ 窗口映射列表  共 2 个窗口 ┐  ┌ 当前绑定：游戏窗口   共 3 条映射   总开关 [已启用] ┐
    │ 登录流程（game.exe）  3 条 │  ├──────────────────────────────────────────────────┤
    │ 记事本（notepad.exe） 1 条 │  │ 触发键     动作                 位置                │
    │                            │  │ Ctrl + J   单击 · 左键           50.0%, 50.0%        │
    └────────────────────────────┘  │ F9   与全局热键冲突 — 不可用（红字，不给编辑）    │
      [＋ 选择新窗口] [删除此映射]   └──────────────────────────────────────────────────┘
                                   [⌖ 在窗口上编辑映射…]
                                   位置按窗口内的比例记录……

* 左边一行 = 一个窗口的一份映射（``maps/<进程名>-<类名>.json``），点一下切到那个窗口；
* 右边是当前窗口的映射明细：``触发键 | 动作 | 位置``，悬停才出行内操作 ``✎``（进遮罩改这条）
  / ``✕``（删除这条并立即落盘）；与全局热键冲突的行整行红字、不给行内操作；
* 真正的取点编辑在**全屏遮罩**上完成（见 :mod:`ui.map_editor`）。

坐标口径（★ 别改成屏幕绝对坐标）
--------------------------------
映射记的是**目标窗口客户区内的比例**（0~1）+ 像素微调，见
:mod:`core.key_map`。回放用的是屏幕绝对坐标，两者不能混。
"""

from __future__ import annotations

from typing import Any

from PySide6.QtCore import QEvent, QRectF, QSize, Qt, Signal
from PySide6.QtGui import QColor, QFont, QPainter
from PySide6.QtWidgets import (QAbstractItemView, QCheckBox, QHBoxLayout,
                               QHeaderView, QLabel, QListWidget,
                               QListWidgetItem, QPushButton, QStyle,
                               QStyledItemDelegate, QTableWidget,
                               QTableWidgetItem, QVBoxLayout, QWidget)

from core import key_map as km
from ui import icons, styles
from ui.event_list import _make_icon
from ui.toggle_button import ToggleButton

#: 映射明细列：触发键 / 动作 / 位置 / 行内操作
MAP_COL_KEY, MAP_COL_ACTION, MAP_COL_POS, MAP_COL_OPS = range(4)
_COLUMNS = ("触发键", "动作", "位置", "")

#: 冲突行的标记文字（动作后面红字）
CONFLICT_TEXT = "与全局热键冲突 — 不可用"

#: 明细卡的完整说明（2026-12-29 收进标题与表格的悬浮提示，不再常驻显示）
MAP_DETAIL_TIP = (
    "一个窗口一份映射：窗口在前台时按下映射键，动作立刻发生，而且窗口本身收不到这个键；"
    "切到别的窗口，这些键恢复成普通按键。\n\n"
    "位置按窗口内的比例记录，窗口挪了、拉大拉小都还点得准。\n\n"
    "悬停一行可改这一条或删除（行尾出现编辑 / 删除按钮）。"
)

#: 明细行角色标记（写在整行每一格上，自绘代理据此决定底色 / 红字）
ROLE_HOVER = Qt.UserRole + 1
ROLE_CONFLICT = Qt.UserRole + 2
#: 窗口列表行：条数
ROLE_COUNT = Qt.UserRole + 3


def action_text(mapping: km.KeyMapping) -> str:
    """动作列文字：``单击 · 左键`` / ``长按 0.5s · 左键`` / ``滚轮 · 下 3 格`` / ``组合键 · Ctrl + Alt + V``。"""
    kind = mapping.display_kind
    button = km.BUTTON_LABELS.get(mapping.button, mapping.button)
    if mapping.kind == km.KIND_HOLD:
        return f"{kind} {mapping.duration_ms / 1000.0:g}s · {button}"
    if mapping.kind == km.KIND_DRAG:
        return f"{kind} · {button}"
    if mapping.kind == km.KIND_SCROLL:
        return f"{kind} · {'上' if mapping.amount > 0 else '下'} {abs(int(mapping.amount))} 格"
    if mapping.kind == km.KIND_KEY:
        return f"{kind} · {km.combo_display(mapping.send_key)}"
    if mapping.kind == km.KIND_COMBO:
        return f"{kind} · {km.combo_display(mapping.combo)}"
    return f"{kind} · {button}"


def position_text(mapping: km.KeyMapping) -> str:
    """位置列文字：窗口内的比例；滚轮跟指针走、键盘类不看位置。"""
    if mapping.kind == km.KIND_SCROLL:
        return "当前指针位置"
    if mapping.kind in km.KEYBOARD_KINDS:
        return "—"
    text = f"{mapping.x * 100:.1f}%, {mapping.y * 100:.1f}%"
    if mapping.kind == km.KIND_DRAG:
        text += f" → {mapping.x2 * 100:.1f}%, {mapping.y2 * 100:.1f}%"
    return text


def _mono(item: QTableWidgetItem) -> None:
    font = QFont(item.font())
    font.setFamily("Consolas")
    item.setFont(font)


class _MapRowDelegate(QStyledItemDelegate):
    """映射明细行：悬停底色、冲突整行红字、动作列带备注、行内操作图标。"""

    HOVER_OPS = (icons.ICON_EDIT, icons.ICON_TRASH)
    OP_SIZE = 16
    OP_GAP = 8
    #: 录制 / 回放期间关闭：行尾不出操作图标
    ops_enabled = True

    def paint(self, painter, option, index) -> None:
        col = index.column()
        hovered = bool(index.data(ROLE_HOVER))
        conflict = bool(index.data(ROLE_CONFLICT))
        # 清掉选中 / 焦点状态：行底色全由这里按 token 画，深浅主题才不会打架
        option.state &= ~QStyle.State_HasFocus
        option.state &= ~QStyle.State_Selected

        painter.save()
        painter.setRenderHint(QPainter.Antialiasing, True)
        painter.fillRect(option.rect, QColor(styles.ROW_HOVER) if hovered
                         else QColor(styles.CARD))
        painter.setPen(QColor(styles.BORDER))
        painter.drawLine(option.rect.left(), option.rect.bottom(),
                         option.rect.right(), option.rect.bottom())

        color = QColor(styles.DANGER if conflict else styles.TEXT)
        if col == MAP_COL_KEY:
            self._draw_text(painter, option.rect, str(index.data(Qt.DisplayRole) or ""),
                            color, bold=True)
        elif col == MAP_COL_ACTION:
            self._draw_action(painter, option.rect, index, color, conflict)
        elif col == MAP_COL_POS:
            self._draw_text(painter, option.rect, str(index.data(Qt.DisplayRole) or ""),
                            QColor(styles.DANGER if conflict else styles.TEXT_SECONDARY))
        elif hovered and self.ops_enabled and not conflict:
            for position, name in enumerate(self.HOVER_OPS):
                icons.paint_icon(painter, name, self.op_rect(QRectF(option.rect), position),
                                 styles.TEXT_SECONDARY)
        painter.restore()

    @staticmethod
    def _draw_text(painter, rect, text: str, color: QColor,
                   bold: bool = False) -> None:
        rect = rect.adjusted(12, 0, -8, 0)
        painter.setPen(color)
        if bold:
            font = QFont(painter.font())
            font.setWeight(QFont.DemiBold)
            painter.setFont(font)
        text = painter.fontMetrics().elidedText(text, Qt.ElideRight, rect.width())
        painter.drawText(rect, int(Qt.AlignVCenter | Qt.AlignLeft), text)

    def _draw_action(self, painter, rect, index, color: QColor, conflict: bool) -> None:
        """动作文字（+ 灰字备注）；冲突行后面跟红字说明。"""
        rect = rect.adjusted(12, 0, -8, 0)
        metrics = painter.fontMetrics()
        action = str(index.data(Qt.DisplayRole) or "")
        note = str(index.data(Qt.UserRole + 4) or "")
        tail = f" · {CONFLICT_TEXT}" if conflict else (f" · {note}" if note else "")
        tail_color = QColor(styles.DANGER if conflict else styles.TEXT_MUTED)
        width = metrics.horizontalAdvance(action)
        painter.setPen(color)
        painter.drawText(rect, int(Qt.AlignVCenter | Qt.AlignLeft),
                         metrics.elidedText(action, Qt.ElideRight, rect.width()))
        painter.setPen(tail_color)
        painter.drawText(rect.adjusted(width + 4, 0, 0, 0),
                         int(Qt.AlignVCenter | Qt.AlignLeft),
                         metrics.elidedText(tail, Qt.ElideRight,
                                            max(0, rect.width() - width - 4)))

    @classmethod
    def op_rect(cls, cell: QRectF, position: int) -> QRectF:
        """第 ``position`` 个操作图标在该格内的矩形（右对齐排列）。"""
        total = len(cls.HOVER_OPS) * cls.OP_SIZE + (len(cls.HOVER_OPS) - 1) * cls.OP_GAP
        x = cell.right() - 12 - total + position * (cls.OP_SIZE + cls.OP_GAP)
        y = cell.center().y() - cls.OP_SIZE / 2
        return QRectF(x, y, cls.OP_SIZE, cls.OP_SIZE)

    @classmethod
    def op_at(cls, cell: QRectF, x: float, y: float) -> int:
        """命中检测：坐标落在第几个操作图标上（-1 = 没点到）。"""
        for position in range(len(cls.HOVER_OPS)):
            if cls.op_rect(cell, position).contains(QRectF(x, y, 1, 1)):
                return position
        return -1


class _MapListDelegate(QStyledItemDelegate):
    """左侧窗口列表行：``名字`` 在左、``N 条`` 灰字在右；选中行强调蓝。"""

    ROW_HEIGHT = 36

    def sizeHint(self, option, index):  # noqa: N802 - Qt 命名
        return QSize(option.rect.width() or 200, self.ROW_HEIGHT)

    def paint(self, painter, option, index) -> None:
        selected = bool(option.state & QStyle.State_Selected)
        hovered = bool(option.state & QStyle.State_MouseOver)
        option.state &= ~QStyle.State_HasFocus
        option.state &= ~QStyle.State_Selected

        painter.save()
        painter.setRenderHint(QPainter.Antialiasing, True)
        painter.fillRect(option.rect, QColor(
            styles.ACCENT_LIGHT if selected
            else styles.ROW_HOVER if hovered else styles.CARD))
        if selected:
            painter.fillRect(
                QRectF(option.rect.left(), option.rect.top() + 6, 3,
                       option.rect.height() - 12),
                QColor(styles.ACCENT))
        painter.setPen(QColor(styles.BORDER))
        painter.drawLine(option.rect.left(), option.rect.bottom(),
                         option.rect.right(), option.rect.bottom())

        metrics = painter.fontMetrics()
        count = f"{int(index.data(ROLE_COUNT) or 0)} 条"
        count_width = metrics.horizontalAdvance(count)
        text_rect = option.rect.adjusted(14, 0, -14 - count_width - 12, 0)
        painter.setPen(QColor(styles.TEXT))
        painter.drawText(text_rect, int(Qt.AlignVCenter | Qt.AlignLeft),
                         metrics.elidedText(str(index.data(Qt.DisplayRole) or ""),
                                            Qt.ElideRight, text_rect.width()))
        painter.setPen(QColor(styles.TEXT_MUTED))
        painter.drawText(option.rect.adjusted(0, 0, -14, 0),
                         int(Qt.AlignVCenter | Qt.AlignRight), count)
        painter.restore()


class KeyMapPage(QWidget):
    """按键映射页：窗口列表 + 当前窗口的映射明细 + 总开关 + 冲突提示。"""

    #: 编辑当前目标的映射（打开编辑遮罩）
    edit_requested = Signal()
    #: 编辑某一条映射（打开编辑遮罩并直接进这一条）：参数是明细行号
    edit_mapping_requested = Signal(int)
    #: 选择一个新窗口并编辑（遮罩从"选窗口"开始）
    new_window_requested = Signal()
    #: 在左侧列表里选中了某个窗口的映射（参数：文件主干名）
    map_selected = Signal(str)
    #: 删除左侧选中的映射文件（参数：文件主干名）
    delete_map_requested = Signal(str)
    #: 删除明细里的某一条映射并落盘（参数：明细行号）
    remove_mapping_requested = Signal(int)
    #: 行内悬停操作：``(edit / delete, 行号)``
    hover_op = Signal(str, int)
    #: 总开关被切换
    enabled_toggled = Signal(bool)

    #: 行内操作的名字，顺序与 :attr:`_MapRowDelegate.HOVER_OPS` 一一对应
    HOVER_OP_ACTIONS = ("edit", "delete")

    def __init__(self, parent: QWidget | None = None) -> None:
        super().__init__(parent)
        self._mappings: list[km.KeyMapping] = []
        self._editable = True
        self._conflict_keys: set[str] = set()
        self._current_stem = ""
        self._selected_row = -1
        self._hover_row = -1

        outer = QVBoxLayout(self)
        outer.setContentsMargins(styles.CONTENT_MARGIN, 12, styles.CONTENT_MARGIN,
                                 styles.CONTENT_MARGIN)
        outer.setSpacing(styles.CARD_SPACING)

        body = QHBoxLayout()
        body.setSpacing(styles.CARD_SPACING)
        body.addWidget(self._build_list_card(), 2)
        body.addWidget(self._build_detail_card(), 5)
        outer.addLayout(body, 1)

        self.lbl_state = QLabel("", self)
        self.lbl_state.setObjectName("Muted")
        outer.addWidget(self.lbl_state)

        self._refresh_table()
        self.hover_op.connect(self._on_hover_op)

    # ==================================================================
    # 构建
    # ==================================================================
    def _build_list_card(self) -> QWidget:
        card = QWidget(self)
        card.setObjectName("Card")
        box = QVBoxLayout(card)
        box.setContentsMargins(14, 12, 14, 12)
        box.setSpacing(10)

        head = QHBoxLayout()
        head.setSpacing(8)
        title = QLabel("窗口映射列表", card)
        title.setObjectName("CardTitle")
        head.addWidget(title)
        self.lbl_map_count = QLabel("", card)
        self.lbl_map_count.setObjectName("Hint")
        head.addWidget(self.lbl_map_count)
        head.addStretch(1)
        box.addLayout(head)

        self.list_maps = QListWidget(card)
        self.list_maps.setObjectName("MapList")
        self.list_maps.setMinimumWidth(220)
        self.list_maps.setItemDelegate(_MapListDelegate(self.list_maps))
        self.list_maps.setMouseTracking(True)
        self.list_maps.setVerticalScrollMode(QAbstractItemView.ScrollPerPixel)
        self.list_maps.currentRowChanged.connect(self._on_row_changed)
        box.addWidget(self.list_maps, 1)

        self.lbl_list_empty = QLabel(
            "点「＋ 选择新窗口」添加第一个映射。", card)
        self.lbl_list_empty.setObjectName("Hint")
        self.lbl_list_empty.setWordWrap(True)
        box.addWidget(self.lbl_list_empty)

        buttons = QHBoxLayout()
        buttons.setSpacing(6)
        self.btn_new_window = self._button("选择新窗口", icons.ICON_PLUS, card,
                                           "打开遮罩，单击要映射的窗口；选完直接在遮罩上编辑",
                                           secondary=True)
        self.btn_new_window.clicked.connect(self.new_window_requested.emit)
        self.btn_delete_map = self._button("删除此映射", icons.ICON_TRASH, card,
                                           "删除选中窗口的整份映射文件（不可撤销）")
        self.btn_delete_map.clicked.connect(self._on_delete_clicked)
        buttons.addWidget(self.btn_new_window)
        buttons.addWidget(self.btn_delete_map)
        buttons.addStretch(1)
        box.addLayout(buttons)
        return card

    def _build_detail_card(self) -> QWidget:
        card = QWidget(self)
        card.setObjectName("Card")
        box = QVBoxLayout(card)
        box.setContentsMargins(14, 12, 14, 12)
        box.setSpacing(10)

        head = QHBoxLayout()
        head.setSpacing(8)
        self.lbl_target = QLabel("当前绑定：未绑定窗口", card)
        self.lbl_target.setObjectName("CardTitle")
        # 2026-12-29：卡片底部的成段说明收进标题 / 表格的悬浮提示
        self.lbl_target.setToolTip(MAP_DETAIL_TIP)
        head.addWidget(self.lbl_target, 1)
        self.lbl_count = QLabel("", card)
        self.lbl_count.setObjectName("Hint")
        head.addWidget(self.lbl_count)
        switch_caption = QLabel("总开关", card)
        switch_caption.setObjectName("Muted")
        head.addWidget(switch_caption)
        # 总开关按钮只是外壳：状态与信号仍走隐藏的 chk_enabled（公开 API 不变）
        self.chk_enabled = QCheckBox("启用按键映射", card)
        self.chk_enabled.setToolTip(
            "开启后，目标窗口在前台时映射键会被独占吞掉（窗口收不到）。\n"
            "录制与回放期间自动停用；默认关闭，需要时再打开。")
        self.chk_enabled.toggled.connect(self._on_enabled_toggled)
        self.chk_enabled.setVisible(False)
        self.switch_enabled = ToggleButton(card)
        self.switch_enabled.setToolTip(self.chk_enabled.toolTip())
        self.switch_enabled.changed.connect(
            lambda index: self.chk_enabled.setChecked(index == 1))
        head.addWidget(self.switch_enabled)
        box.addLayout(head)

        self.lbl_hint = QLabel("", card)
        self.lbl_hint.setObjectName("Hint")
        self.lbl_hint.setWordWrap(True)
        box.addWidget(self.lbl_hint)

        self.table = QTableWidget(0, len(_COLUMNS), card)
        self.table.setObjectName("MapTable")
        self.table.setHorizontalHeaderLabels(_COLUMNS)
        self.table.verticalHeader().setVisible(False)
        self.table.setShowGrid(False)
        self.table.setWordWrap(False)
        self.table.setEditTriggers(QAbstractItemView.NoEditTriggers)
        # 行底色全由自绘代理画（悬停 / 冲突），不用 Qt 的选中高亮
        self.table.setSelectionMode(QAbstractItemView.NoSelection)
        self.table.setFocusPolicy(Qt.NoFocus)
        self.table.verticalHeader().setDefaultSectionSize(34)
        header = self.table.horizontalHeader()
        header.setSectionResizeMode(QHeaderView.ResizeToContents)
        header.setSectionResizeMode(MAP_COL_ACTION, QHeaderView.Stretch)
        header.setSectionResizeMode(MAP_COL_OPS, QHeaderView.Fixed)
        header.setStretchLastSection(False)
        self.table.setColumnWidth(MAP_COL_OPS, 64)
        self.table.setMinimumHeight(160)
        self.table.setMouseTracking(True)
        self.table.viewport().setMouseTracking(True)
        self._delegate = _MapRowDelegate(self.table)
        self.table.setItemDelegate(self._delegate)
        self.table.viewport().installEventFilter(self)
        box.addWidget(self.table, 1)

        self.lbl_empty = QLabel(
            "还没有映射：点「在窗口上编辑映射…」开始。", card)
        self.lbl_empty.setObjectName("Hint")
        self.lbl_empty.setWordWrap(True)
        box.addWidget(self.lbl_empty)

        self.lbl_conflict = QLabel("", card)
        self.lbl_conflict.setObjectName("Hint")
        self.lbl_conflict.setWordWrap(True)
        self.lbl_conflict.setStyleSheet(f"color: {styles.DANGER};")
        self.lbl_conflict.setVisible(False)
        box.addWidget(self.lbl_conflict)

        foot = QHBoxLayout()
        foot.setSpacing(8)
        self.btn_edit = QPushButton("在窗口上编辑映射…", card)
        self.btn_edit.setObjectName("PrimaryButton")
        self.btn_edit.setIcon(_make_icon(icons.ICON_CURSOR, styles.ICON_ON_PRIMARY))
        self.btn_edit.setIconSize(QSize(15, 15))
        self.btn_edit.setCursor(Qt.PointingHandCursor)
        self.btn_edit.setToolTip(
            "打开全屏遮罩：在窗口里右键选动作、取点、绑定按键，完成编辑即保存。\n"
            "遮罩里可点「重新选择窗口」换成别的窗口。")
        self.btn_edit.clicked.connect(self.edit_requested.emit)
        foot.addWidget(self.btn_edit)
        foot.addStretch(1)
        box.addLayout(foot)
        return card

    @staticmethod
    def _button(text: str, icon_name: str, parent: QWidget, tooltip: str,
                secondary: bool = False) -> QPushButton:
        """卡片内按钮：次操作 = 浅蓝填充，其余 = 透明幽灵。"""
        name, icon_color = (("SecondaryButton", styles.ICON_ON_SECONDARY)
                            if secondary else ("GhostButton", styles.ICON_ON_GHOST))
        button = QPushButton(text, parent)
        button.setObjectName(name)
        button.setToolTip(tooltip)
        button.setIcon(_make_icon(icon_name, icon_color))
        button.setIconSize(QSize(15, 15))
        button.setCursor(Qt.PointingHandCursor)
        return button

    def minimumSizeHint(self):  # noqa: N802 - Qt 命名
        return QSize(640, 360)

    # ==================================================================
    # 与主窗口的数据交换
    # ==================================================================
    def set_target_text(self, text: str, ready: bool = True,
                        bound: bool = True) -> None:
        """``bound`` 只影响按钮文案；未绑定时用普通灰字，不标红（还没选而已）。

        ``ready`` 表示"绑定的窗口现在找得到"，找不到才用红色警告。
        """
        self.lbl_target.setText(f"当前绑定：{text or '未绑定窗口'}")
        # 窗口提示 + 卡片说明共用一个 tooltip（说明不再常驻在卡底）
        self.lbl_target.setToolTip(
            f"{text}\n\n{MAP_DETAIL_TIP}" if text else MAP_DETAIL_TIP)
        self.lbl_target.setStyleSheet(
            "" if (ready or not bound) else f"color: {styles.DANGER};")
        self.btn_edit.setText("在窗口上编辑映射…" if bound else "在窗口上编辑映射…（先选窗口）")

    def set_enabled(self, enabled: bool) -> None:
        self.chk_enabled.blockSignals(True)
        self.chk_enabled.setChecked(bool(enabled))
        self.chk_enabled.blockSignals(False)
        self.switch_enabled.set_current(1 if enabled else 0)

    def set_notice(self, text: str) -> None:
        self.lbl_hint.setText(text or "")
        self.lbl_hint.setVisible(bool(text))

    def set_status(self, text: str) -> None:
        self.lbl_state.setText(text or "")

    def set_editable(self, editable: bool) -> None:
        """录制/回放期间禁掉编辑（映射本身由主窗口停用）。"""
        self._editable = bool(editable)
        self._delegate.ops_enabled = self._editable
        self.table.viewport().update()
        for widget in (self.btn_edit, self.btn_new_window, self.chk_enabled,
                       self.switch_enabled):
            widget.setEnabled(self._editable)
        self._update_delete_button()

    def set_mappings(self, mappings: list[km.KeyMapping]) -> None:
        self._mappings = list(mappings or [])
        self._refresh_table()

    def mappings(self) -> list[km.KeyMapping]:
        return list(self._mappings)

    def set_map_entries(self, entries: list[Any], current_stem: str = "") -> None:
        """刷新左侧窗口列表；``current_stem`` 命中的那一行会被选中。"""
        self._current_stem = str(current_stem or "")
        self.list_maps.blockSignals(True)
        self.list_maps.clear()
        selected = -1
        for row, entry in enumerate(entries or []):
            stem = str(getattr(entry, "stem", "") or "")
            name = str(getattr(entry, "display_name", "") or stem)
            item = QListWidgetItem(name)
            item.setData(Qt.UserRole, stem)
            item.setData(ROLE_COUNT, int(getattr(entry, "count", 0) or 0))
            item.setToolTip(str(getattr(entry, "describe", lambda: name)()))
            self.list_maps.addItem(item)
            if stem and stem == self._current_stem:
                selected = row
        if selected >= 0:
            self.list_maps.setCurrentRow(selected)
        self.list_maps.blockSignals(False)
        total = len(entries or [])
        self.lbl_map_count.setText(f"共 {total} 个窗口" if total else "")
        self.lbl_list_empty.setVisible(not total)
        self._selected_row = selected
        self._update_delete_button()

    def set_conflicts(self, conflicts: list[tuple[str, str]]) -> None:
        """``[(组合键, 热键中文名), ...]``：整行标红、不给行内操作，并在下方说明。"""
        self._conflict_keys = {str(combo) for combo, _name in conflicts}
        if conflicts:
            names = "、".join(
                f"{km.combo_display(combo)}（{name}）" for combo, name in conflicts)
            self.lbl_conflict.setText(
                f"以下按键与全局热键冲突，映射永远不会生效：{names}。"
                "请先在设置页改掉那些热键，或换一个映射键。")
        self.lbl_conflict.setVisible(bool(conflicts))
        self._refresh_table()

    # ==================================================================
    # 明细表
    # ==================================================================
    def _refresh_table(self) -> None:
        self._hover_row = -1
        self.table.setRowCount(len(self._mappings))
        for row, mapping in enumerate(self._mappings):
            conflict = mapping.key in self._conflict_keys
            values = (
                mapping.display_key,
                action_text(mapping),
                position_text(mapping),
                "",
            )
            for col, text in enumerate(values):
                item = QTableWidgetItem(str(text))
                item.setFlags(item.flags() & ~Qt.ItemIsEditable)
                item.setData(ROLE_HOVER, False)
                item.setData(ROLE_CONFLICT, conflict)
                item.setData(Qt.UserRole + 4, mapping.note)
                if mapping.note:
                    item.setToolTip(mapping.note)
                if col in (MAP_COL_KEY, MAP_COL_POS):
                    _mono(item)
                self.table.setItem(row, col, item)
        self.lbl_empty.setVisible(not self._mappings)
        self.lbl_count.setText(f"共 {len(self._mappings)} 条" if self._mappings else "")

    def is_conflict(self, row: int) -> bool:
        """明细第 ``row`` 行是否与全局热键冲突（冲突行不给行内操作）。"""
        item = self.table.item(row, MAP_COL_KEY) if row >= 0 else None
        return bool(item.data(ROLE_CONFLICT)) if item is not None else False

    # ==================================================================
    # 鼠标：悬停行 + 行内操作
    # ==================================================================
    def eventFilter(self, watched, event) -> bool:  # noqa: N802
        if watched is self.table.viewport():
            etype = event.type()
            if etype == QEvent.Leave:
                self._set_hover_row(-1)
                return False
            if etype == QEvent.MouseMove:
                pos = event.position().toPoint()
                self._set_hover_row(self.table.rowAt(pos.y()))
                over_op = self._hover_op_at(pos) >= 0
                self.table.viewport().setCursor(
                    Qt.PointingHandCursor if over_op else Qt.ArrowCursor)
                return False
            if (etype == QEvent.MouseButtonPress
                    and event.button() == Qt.LeftButton):
                pos = event.position().toPoint()
                position = self._hover_op_at(pos)
                if position >= 0:
                    self._run_hover_op(self.table.rowAt(pos.y()), position)
                    return True
        return super().eventFilter(watched, event)

    def _set_hover_row(self, row: int) -> None:
        if row == self._hover_row:
            return
        for candidate in (self._hover_row, row):
            if 0 <= candidate < self.table.rowCount():
                for col in range(self.table.columnCount()):
                    item = self.table.item(candidate, col)
                    if item is not None:
                        item.setData(ROLE_HOVER, candidate == row)
        self._hover_row = row
        self.table.viewport().update()

    def _hover_op_at(self, pos) -> int:
        """视口坐标 ``pos`` 落在悬停行行尾的第几个操作图标上（-1 = 没点到）。"""
        row = self.table.rowAt(pos.y())
        if row < 0 or row != self._hover_row or not self._editable or self.is_conflict(row):
            return -1
        cell = QRectF(self.table.visualRect(
            self.table.model().index(row, MAP_COL_OPS)))
        if not cell.contains(pos):
            return -1
        return _MapRowDelegate.op_at(cell, pos.x(), pos.y())

    def _run_hover_op(self, row: int, position: int) -> None:
        if not self._editable or not (0 <= row < len(self._mappings)) or self.is_conflict(row):
            return
        self.hover_op.emit(self.HOVER_OP_ACTIONS[position], row)

    def hover_op_rect(self, row: int, position: int) -> QRectF:
        """第 ``row`` 行行尾第 ``position`` 个操作图标在**视口**里的矩形（测试用）。"""
        return _MapRowDelegate.op_rect(QRectF(self.table.visualRect(
            self.table.model().index(row, MAP_COL_OPS))), position)

    def hover_op_count(self, row: int) -> int:
        """这一行行尾有几个操作：正常 2 个（✎ ✕）；冲突行、录制 / 回放期间为 0。"""
        if not self._editable or self.is_conflict(row):
            return 0
        return len(_MapRowDelegate.HOVER_OPS)

    def _on_hover_op(self, action: str, row: int) -> None:
        if action == "edit":
            self.edit_mapping_requested.emit(row)
        elif action == "delete":
            self.remove_mapping_requested.emit(row)

    # ==================================================================
    # 交互
    # ==================================================================
    def _on_enabled_toggled(self, checked: bool) -> None:
        if not self._editable:
            return
        self.enabled_toggled.emit(bool(checked))

    def _update_delete_button(self) -> None:
        self.btn_delete_map.setEnabled(self._selected_row >= 0 and self._editable)

    def _on_row_changed(self, row: int) -> None:
        if not self._editable:
            return
        self._selected_row = row
        self._update_delete_button()
        item = self.list_maps.item(row) if row >= 0 else None
        stem = str(item.data(Qt.UserRole) or "") if item is not None else ""
        if stem and stem != self._current_stem:
            self._current_stem = stem
            self.map_selected.emit(stem)

    def _on_delete_clicked(self) -> None:
        if not self._editable:
            return
        item = self.list_maps.currentItem()
        stem = str(item.data(Qt.UserRole) or "") if item is not None else ""
        if stem:
            self.delete_map_requested.emit(stem)
