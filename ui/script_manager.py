"""脚本库界面（方案三「工作台」第 4 份）：单卡列表，点行即加载，悬停才出行内操作。

布局::

    ┌ 脚本库  共 12 个脚本  当前：登录流程.json（18 步 · 8 条事件 · 3.42s）   [打开目录] ┐
    │ [＋ 新建脚本] [刷新] [释放当前脚本]        点一行即加载 · 悬停出行内操作            │
    ├──────────────────────────────────────────────────────────────────────────────┤
    │ ▌登录流程            18    3.42s     11-03 09:12        ↧  ✎  ⧉  🗑           │
    │  下单流程             9    1.10s     10-28 18:40        ↧  ✎  ⧉  🗑           │
    │  坏文件  文件损坏      —       —      11-05 10:01                       🗑     │
    └──────────────────────────────────────────────────────────────────────────────┘

* ``▌`` = 当前已加载的脚本（左侧 3px 强调蓝竖条 + 浅蓝底）；
* 行尾四个操作只在鼠标悬停该行时出现：``↧`` 加载 / ``✎`` 重命名 / ``⧉`` 另存一份 / ``🗑`` 删除；
* **点一行即加载**（停留在本页），内容在「步骤」页里看——所以这里不再有预览面板；
* 读不出来的脚本在名称后标红字「文件损坏」，不可加载，只留 ``🗑``。

回放控制（录制 / 回放 / 暂停 / 停止）在窗口级传输条上，不在本页；
回放模式 / 循环 / 轮数控件仍由本页创建（:attr:`play_settings`），由主窗口装进传输条的
「回放设置 ▾」弹出面板。

本组件只负责界面与交互，真正的文件操作通过信号交给主窗口执行
（主窗口掌握配置、脏标记与「当前脚本」状态）。
"""


from pathlib import Path
from typing import Any, Optional, Sequence

from PySide6.QtCore import QEvent, QRectF, QSize, Qt, Signal
from PySide6.QtGui import QColor, QFont, QPainter
from PySide6.QtWidgets import (QAbstractItemView, QComboBox, QHBoxLayout,
                               QHeaderView, QLabel, QPushButton, QStyle,
                               QStyledItemDelegate, QTableWidget,
                               QTableWidgetItem, QVBoxLayout, QWidget)

from core import event_parser as ep
from ui import icons, styles
from ui.event_list import _make_icon
from ui.spin_box import NumberField

SCRIPT_COL_NAME, SCRIPT_COL_STEPS, SCRIPT_COL_DURATION, SCRIPT_COL_MTIME, SCRIPT_COL_OPS = range(5)

#: 行内角色标记（写在整行每一格上，自绘代理据此决定底色）
ROLE_HOVER = Qt.UserRole + 1
ROLE_CURRENT = Qt.UserRole + 2
ROLE_BROKEN = Qt.UserRole + 3

#: 损坏脚本的标记文字（名称后面红字）
BROKEN_TEXT = "文件损坏"


class _ScriptRowDelegate(QStyledItemDelegate):
    """脚本行：当前脚本高亮、悬停行底色、名称列（含「文件损坏」）与行尾操作图标。"""

    #: 行尾操作图标，顺序与 :attr:`ScriptManagerPage.HOVER_OP_ACTIONS` 一一对应
    HOVER_OPS = (icons.ICON_ARROW_DOWN, icons.ICON_EDIT, icons.ICON_SAVE,
                 icons.ICON_TRASH)
    OP_SIZE = 16
    OP_GAP = 8
    #: 录制 / 回放期间关闭：行尾不出操作图标（图标本身也点不动）
    ops_enabled = True

    def paint(self, painter, option, index) -> None:
        col = index.column()
        hovered = bool(index.data(ROLE_HOVER))
        current = bool(index.data(ROLE_CURRENT))
        selected = bool(option.state & QStyle.State_Selected)
        # 清掉选中 / 焦点状态：行底色全由这里按 token 画，深浅主题才不会打架
        option.state &= ~QStyle.State_HasFocus
        option.state &= ~QStyle.State_Selected

        painter.save()
        painter.setRenderHint(QPainter.Antialiasing, True)
        # 优先级：当前脚本 > 键盘选中行 > 悬停行
        if current:
            base = QColor(styles.ACCENT_LIGHT)
        elif selected:
            base = QColor(styles.ROW_SELECTED)
        elif hovered:
            base = QColor(styles.ROW_HOVER)
        else:
            base = QColor(styles.CARD)
        painter.fillRect(option.rect, base)
        if current and col == SCRIPT_COL_NAME:
            painter.fillRect(
                QRectF(option.rect.left(), option.rect.top(), 3, option.rect.height()),
                QColor(styles.ACCENT))
        painter.setPen(QColor(styles.BORDER))
        painter.drawLine(option.rect.left(), option.rect.bottom(),
                         option.rect.right(), option.rect.bottom())

        if col == SCRIPT_COL_NAME:
            self._draw_name(painter, option, index)
        elif col == SCRIPT_COL_OPS:
            if hovered and self.ops_enabled:
                self._draw_ops(painter, option.rect, bool(index.data(ROLE_BROKEN)))
        else:
            super().paint(painter, option, index)
        painter.restore()

    @staticmethod
    def _draw_name(painter, option, index) -> None:
        text = str(index.data(Qt.DisplayRole) or "")
        rect = option.rect.adjusted(12, 0, -8, 0)
        painter.setPen(QColor(styles.TEXT))
        metrics = painter.fontMetrics()
        name = metrics.elidedText(text, Qt.ElideRight, rect.width())
        painter.drawText(rect, int(Qt.AlignVCenter | Qt.AlignLeft), name)
        if index.data(ROLE_BROKEN):
            width = metrics.horizontalAdvance(name)
            painter.setPen(QColor(styles.DANGER))
            tag = metrics.elidedText(
                BROKEN_TEXT, Qt.ElideRight, max(0, rect.width() - width - 8))
            painter.drawText(rect.adjusted(width + 8, 0, 0, 0),
                             int(Qt.AlignVCenter | Qt.AlignLeft), tag)

    @classmethod
    def ops_for(cls, broken: bool) -> tuple[str, ...]:
        """这一行允许的操作图标：损坏脚本只留删除。"""
        return (icons.ICON_TRASH,) if broken else cls.HOVER_OPS

    @classmethod
    def op_rect(cls, cell: QRectF, broken: bool, position: int) -> QRectF:
        """第 ``position`` 个操作图标在该格内的矩形（右对齐排列）。"""
        ops = cls.ops_for(broken)
        total = len(ops) * cls.OP_SIZE + (len(ops) - 1) * cls.OP_GAP
        x = cell.right() - 12 - total + position * (cls.OP_SIZE + cls.OP_GAP)
        y = cell.center().y() - cls.OP_SIZE / 2
        return QRectF(x, y, cls.OP_SIZE, cls.OP_SIZE)

    @classmethod
    def op_at(cls, cell: QRectF, broken: bool, x: float, y: float) -> int:
        """命中检测：坐标落在第几个操作图标上（-1 = 没点到）。"""
        for position in range(len(cls.ops_for(broken))):
            if cls.op_rect(cell, broken, position).contains(QRectF(x, y, 1, 1)):
                return position
        return -1

    def _draw_ops(self, painter, rect, broken: bool) -> None:
        for position, name in enumerate(self.ops_for(broken)):
            icon_rect = self.op_rect(QRectF(rect), broken, position)
            icons.paint_icon(painter, name, icon_rect, styles.TEXT_SECONDARY)


class ScriptManagerPage(QWidget):
    """「脚本库」页面：单卡列表 + 行内悬停操作。

    本组件只负责界面与交互，真正的文件操作通过信号交给主窗口执行；
    回放模式 / 循环 / 轮数控件由本页创建（:attr:`play_settings`），
    但显示在传输条的「回放设置 ▾」弹出面板里。
    """

    create_requested = Signal()
    rename_requested = Signal()
    delete_requested = Signal()
    #: 加载选中（刚点的那一行）的脚本：载入并准备回放，停留在本页
    load_requested = Signal()
    #: 「另存一份」：把选中的脚本文件复制成一个新脚本
    duplicate_requested = Signal()
    #: 「释放脚本」：卸载当前已加载脚本，清空回放内容并禁用回放热键
    release_requested = Signal()
    refresh_requested = Signal()
    #: 「打开目录」：在资源管理器里打开脚本目录
    open_dir_requested = Signal()
    #: 行内悬停操作：``(load / rename / duplicate / delete, 行号)``
    row_action = Signal(str, int)
    #: 循环设置变化：``(模式, 轮数)``，模式 ∈ {"none","fixed","infinite"}
    loop_changed = Signal(str, int)

    #: 行尾操作的名字，顺序与 :attr:`_ScriptRowDelegate.HOVER_OPS` 一一对应
    HOVER_OP_ACTIONS = ("load", "rename", "duplicate", "delete")

    def __init__(self, parent: QWidget | None = None) -> None:
        super().__init__(parent)
        self._scripts: list[Path] = []
        self._selected: Optional[Path] = None
        self._current_name = ""
        self._hover_row = -1
        self._editable = True
        self._playing = False   # 主窗口按回放状态回写（保留 API，本页不再放回放按钮）
        self._has_content = False

        outer = QVBoxLayout(self)
        outer.setContentsMargins(styles.CONTENT_MARGIN, 12, styles.CONTENT_MARGIN,
                                 styles.CONTENT_MARGIN)
        outer.setSpacing(styles.CARD_SPACING)

        # ---------------- 单卡：标题 + 工具行 + 列表 ----------------
        card = QWidget(self)
        card.setObjectName("ManagerCard")
        card_layout = QVBoxLayout(card)
        card_layout.setContentsMargins(14, 12, 14, 12)
        card_layout.setSpacing(10)

        head = QHBoxLayout()
        head.setSpacing(8)
        title = QLabel("脚本库", card)
        title.setObjectName("CardTitle")
        head.addWidget(title)
        self.count_label = QLabel("共 0 个脚本", card)
        self.count_label.setObjectName("Hint")
        head.addWidget(self.count_label)
        self.current_label = QLabel("当前：未加载脚本", card)
        self.current_label.setObjectName("Badge")
        self.current_label.setToolTip(
            "当前已载入、准备回放的脚本（列表里左侧带蓝条的那一行）")
        head.addWidget(self.current_label)
        head.addStretch(1)
        self.dir_label = QLabel("", card)
        self.dir_label.setObjectName("Muted")
        self.dir_label.setToolTip("脚本存放目录（由配置文件决定）")
        head.addWidget(self.dir_label)
        self.btn_open_dir = self._button("打开目录", icons.ICON_FOLDER, card,
                                         "在资源管理器中打开脚本目录")
        self.btn_open_dir.clicked.connect(self.open_dir_requested.emit)
        head.addWidget(self.btn_open_dir)
        card_layout.addLayout(head)

        tools = QHBoxLayout()
        tools.setSpacing(6)
        self.btn_new = self._button("新建脚本", icons.ICON_PLUS, card,
                                    "创建一个空脚本文件", primary=True)
        self.btn_refresh = self._button("刷新", icons.ICON_REFRESH, card,
                                        "重新扫描脚本目录")
        self.btn_release = self._button("释放当前脚本", None, card,
                                        "卸载当前已加载的脚本：清空步骤与回放内容，"
                                        "之后回放/单步热键将不再响应")
        self.btn_release.setEnabled(False)
        for button in (self.btn_new, self.btn_refresh, self.btn_release):
            tools.addWidget(button)
        tools.addStretch(1)
        hint = QLabel("点一行即加载 · 悬停出行内操作 · 红字「文件损坏」的脚本只能删除",
                      card)
        hint.setObjectName("Muted")
        tools.addWidget(hint)
        card_layout.addLayout(tools)

        self.table = QTableWidget(0, 5, card)
        self.table.setObjectName("ScriptTable")
        self.table.setHorizontalHeaderLabels(["名称", "步数", "时长", "修改时间", "操作"])
        self._setup_table(self.table)
        header = self.table.horizontalHeader()
        header.setSectionResizeMode(SCRIPT_COL_NAME, QHeaderView.Stretch)
        header.setSectionResizeMode(SCRIPT_COL_OPS, QHeaderView.Fixed)
        for col in (SCRIPT_COL_STEPS, SCRIPT_COL_DURATION, SCRIPT_COL_MTIME):
            header.setSectionResizeMode(col, QHeaderView.Fixed)
        self.table.setColumnWidth(SCRIPT_COL_STEPS, 56)
        self.table.setColumnWidth(SCRIPT_COL_DURATION, 72)
        self.table.setColumnWidth(SCRIPT_COL_MTIME, 112)
        self.table.setColumnWidth(
            SCRIPT_COL_OPS, len(self.HOVER_OP_ACTIONS) * _ScriptRowDelegate.OP_SIZE
            + (len(self.HOVER_OP_ACTIONS) - 1) * _ScriptRowDelegate.OP_GAP + 24)
        self.table.setTextElideMode(Qt.ElideRight)
        self.table.setToolTip("点一行即加载该脚本；悬停出行内操作")
        self._delegate = _ScriptRowDelegate(self.table)
        self.table.setItemDelegate(self._delegate)
        self.table.setMouseTracking(True)
        self.table.viewport().setMouseTracking(True)
        self.table.viewport().installEventFilter(self)
        self.table.itemSelectionChanged.connect(self._on_selection_changed)
        # 点行即加载（只认真实点击：代码里的 select_path / 自动选中不会触发）
        self.table.clicked.connect(self._on_row_clicked)
        card_layout.addWidget(self.table, 1)
        outer.addWidget(card, 1)

        # ---------------- 「回放设置」面板内容（显示在传输条的弹出面板里） ----------------
        self._build_play_settings()

        # 重命名 / 删除改由行内悬停操作触发；这两枚按钮不显示，
        # 对象留给主窗口按状态统一刷新可用性（外部接线不变）。
        self.btn_rename = self._button("重命名", icons.ICON_EDIT, self,
                                       "重命名选中的脚本文件")
        self.btn_delete = self._button("删除", icons.ICON_TRASH, self,
                                       "删除选中的脚本文件", danger=True)
        # 不显示（父控件是本页，不显式 hide 会浮在页面左上角）
        self.btn_rename.setVisible(False)
        self.btn_delete.setVisible(False)
        self.btn_rename.clicked.connect(self.rename_requested.emit)
        self.btn_delete.clicked.connect(self.delete_requested.emit)
        self.btn_new.clicked.connect(self.create_requested.emit)
        self.btn_refresh.clicked.connect(self.refresh_requested.emit)
        self.btn_release.clicked.connect(self.release_requested.emit)
        self.row_action.connect(self._on_row_action)

        self._update_actions()

    # ==================================================================
    # 「回放设置」面板内容
    # ==================================================================
    def _build_play_settings(self) -> None:
        """回放模式 / 循环 / 轮数控件（由 MainWindow 装进传输条的弹出面板）。

        控件仍由本页创建，主窗口通过 ``self.mode_combo = page_library.mode_combo``
        引用它，信号连接与配置读写一行不改。
        """
        from core.player import MODE_STEP, MODE_TIMED

        self.play_settings = QWidget(self)
        self.play_settings.setObjectName("PlaySettings")
        panel = QVBoxLayout(self.play_settings)
        panel.setContentsMargins(0, 0, 0, 0)
        panel.setSpacing(8)

        def caption(text: str) -> QLabel:
            label = QLabel(text, self.play_settings)
            label.setObjectName("Muted")
            label.setFixedWidth(56)
            return label

        line1 = QHBoxLayout()
        line1.setSpacing(8)
        line1.addWidget(caption("回放模式"))
        self.mode_combo = QComboBox(self.play_settings)
        self.mode_combo.addItem("模式一 · 原速回放", MODE_TIMED)
        self.mode_combo.addItem("模式二 · 单步热键", MODE_STEP)
        self.mode_combo.setToolTip(
            "模式一按录制时间间隔回放；模式二用 PageUp/PageDown 单步执行")
        line1.addWidget(self.mode_combo, 1)
        panel.addLayout(line1)

        line2 = QHBoxLayout()
        line2.setSpacing(8)
        line2.addWidget(caption("循环"))
        self.loop_combo = QComboBox(self.play_settings)
        self.loop_combo.addItem("不循环", "none")
        self.loop_combo.addItem("固定轮数", "fixed")
        self.loop_combo.addItem("无限循环", "infinite")
        self.loop_combo.setToolTip(
            "循环回放只作用于模式一（原速回放）。\n"
            "模式二由你手动按热键触发，不参与自动循环。"
        )
        self.loop_combo.currentIndexChanged.connect(self._on_loop_changed)
        line2.addWidget(self.loop_combo, 1)

        # 自绘数字框（QSpinBox 在高 DPI 下后缀会被按钮侧挡，见 spin_box.py）
        self.spin_rounds = NumberField(1, 9999, 1, self.play_settings)
        self.spin_rounds.setFixedWidth(86)
        self.spin_rounds.setToolTip("固定轮数模式下要执行的轮数")
        self.spin_rounds.valueChanged.connect(self._on_loop_changed)
        line2.addWidget(self.spin_rounds)

        rounds_label = QLabel("轮", self.play_settings)
        rounds_label.setObjectName("Muted")
        line2.addWidget(rounds_label)

        self.round_label = QLabel("", self.play_settings)
        self.round_label.setObjectName("Badge")
        self.round_label.setVisible(False)
        line2.addWidget(self.round_label)
        line2.addStretch(1)
        panel.addLayout(line2)

        self.loop_hint = QLabel("", self.play_settings)
        self.loop_hint.setObjectName("Hint")
        self.loop_hint.setWordWrap(True)
        panel.addWidget(self.loop_hint)

        self.mode_hint = QLabel("", self.play_settings)
        self.mode_hint.setObjectName("Muted")
        panel.addWidget(self.mode_hint)

        self.play_settings.setFixedWidth(360)
        self._update_loop_hint()

    def _on_loop_changed(self, _index: int = 0) -> None:
        self._update_loop_hint()
        self.loop_changed.emit(self.loop_mode(), self.loop_rounds())

    def _update_loop_hint(self) -> None:
        mode = self.loop_mode()
        self.spin_rounds.setEnabled(mode == "fixed")
        if mode == "none":
            self.loop_hint.setText("回放一遍后自动停止。")
        elif mode == "fixed":
            self.loop_hint.setText(
                f"回放 {self.spin_rounds.value()} 轮后自动停止；"
                "过程中仍可用 F7 暂停 / F8 停止。"
            )
        else:
            self.loop_hint.setText(
                "一直循环下去，直到按 F8（或点「停止回放」）；"
                "过程中仍可用 F7 暂停 / F8 停止。"
            )

    def loop_mode(self) -> str:
        data = self.loop_combo.currentData()
        return str(data) if data else "none"

    def loop_rounds(self) -> int:
        return int(self.spin_rounds.value())

    def set_loop(self, mode: str, rounds: int) -> None:
        """从配置回填循环设置（不触发 ``loop_changed``）。"""
        index = self.loop_combo.findData(str(mode))
        if index >= 0:
            self.loop_combo.blockSignals(True)
            self.loop_combo.setCurrentIndex(index)
            self.loop_combo.blockSignals(False)
        self.spin_rounds.blockSignals(True)
        self.spin_rounds.setValue(max(1, int(rounds or 1)))
        self.spin_rounds.blockSignals(False)
        self._update_loop_hint()

    # ==================================================================
    # 状态更新（由主窗口驱动）
    # ==================================================================
    def set_playing(self, playing: bool, paused: bool = False) -> None:
        """回放状态变化（保留的公开 API）：本页已不放回放按钮，只在面板里写一句状态。"""
        self._playing = bool(playing)
        if playing:
            self.mode_hint.setText("回放已暂停…" if paused else "回放中…")
        else:
            self.mode_hint.setText("")

    def set_round(self, text: str) -> None:
        """显示当前轮次，例如 ``第 2 / 5 轮``。"""
        self.round_label.setText(text or "")
        self.round_label.setVisible(bool(text))

    def set_current_script(self, name: str, events: int = 0, steps: int = 0,
                           duration_ms: int = 0) -> None:
        """显示当前已加载的脚本，并在列表里高亮它（左侧蓝条 + 浅蓝底）。"""
        self._current_name = str(name or "")
        if not self._current_name:
            self.current_label.setText("当前：未加载脚本")
        else:
            self.current_label.setText(
                f"当前：{self._current_name}（{steps} 步 · {events} 条事件 · "
                f"{ep.format_clock(duration_ms)}）"
            )
        self._apply_current_mark()

    def set_play_enabled(self, enabled: bool) -> None:
        """是否有可回放内容（保留的公开 API；回放按钮在传输条上）。"""
        self._has_content = bool(enabled)

    def set_editable(self, editable: bool) -> None:
        """录制 / 回放期间关闭行内操作与「点行即加载」，避免改到正在执行的数据。"""
        self._editable = bool(editable)
        self._delegate.ops_enabled = self._editable
        self.table.viewport().update()
        self._update_actions()

    # ==================================================================
    # 鼠标：悬停行 + 行内操作 + 点行即加载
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
                    return True      # 点在操作图标上：不触发行选中与「点行即加载」
        return super().eventFilter(watched, event)

    def _set_hover_row(self, row: int) -> None:
        """更新悬停行（-1 = 无）；只重写新旧两行的标记，避免整表重绘。"""
        if row == self._hover_row:
            return
        old, self._hover_row = self._hover_row, row
        self._mark_row(old, ROLE_HOVER, False)
        self._mark_row(row, ROLE_HOVER, row >= 0)

    def _mark_row(self, row: int, role: int, value: bool) -> None:
        if not (0 <= row < self.table.rowCount()):
            return
        for col in range(self.table.columnCount()):
            item = self.table.item(row, col)
            if item is not None:
                item.setData(role, value)
        self.table.viewport().update()

    def _row_is_broken(self, row: int) -> bool:
        item = self.table.item(row, SCRIPT_COL_NAME) if row >= 0 else None
        return bool(item.data(ROLE_BROKEN)) if item is not None else False

    def _hover_op_at(self, pos) -> int:
        """视口坐标 ``pos`` 落在悬停行行尾的第几个操作图标上（-1 = 没点到）。"""
        row = self.table.rowAt(pos.y())
        if row < 0 or row != self._hover_row or not self._editable:
            return -1
        cell = QRectF(self.table.visualRect(
            self.table.model().index(row, SCRIPT_COL_OPS)))
        if not cell.contains(pos):
            return -1
        return _ScriptRowDelegate.op_at(cell, self._row_is_broken(row),
                                        pos.x(), pos.y())

    def _run_hover_op(self, row: int, position: int) -> None:
        """执行第 ``row`` 行行尾的第 ``position`` 个操作（先选中该行，再发信号）。"""
        if not self._editable or not (0 <= row < len(self._scripts)):
            return
        self.select_path(self._scripts[row])
        icon = _ScriptRowDelegate.ops_for(self._row_is_broken(row))[position]
        action = self.HOVER_OP_ACTIONS[_ScriptRowDelegate.HOVER_OPS.index(icon)]
        self.row_action.emit(action, row)

    def hover_op_rect(self, row: int, position: int) -> QRectF:
        """第 ``row`` 行行尾第 ``position`` 个操作图标在**视口**里的矩形（测试用）。"""
        cell = QRectF(self.table.visualRect(
            self.table.model().index(row, SCRIPT_COL_OPS)))
        return _ScriptRowDelegate.op_rect(cell, self._row_is_broken(row), position)

    def hover_op_count(self, row: int) -> int:
        """这一行行尾有几个操作（损坏脚本只有 1 个：删除）。"""
        return len(_ScriptRowDelegate.ops_for(self._row_is_broken(row)))

    def _on_row_action(self, action: str, _row: int) -> None:
        signal = {
            "load": self.load_requested,
            "rename": self.rename_requested,
            "duplicate": self.duplicate_requested,
            "delete": self.delete_requested,
        }.get(action)
        if signal is not None:
            signal.emit()

    def _on_row_clicked(self, index) -> None:
        """点行即加载：只认真实点击，损坏脚本与录制 / 回放期间不加载。"""
        row = index.row()
        if not self._editable or self._row_is_broken(row):
            return
        if 0 <= row < len(self._scripts):
            self.select_path(self._scripts[row])
            self.load_requested.emit()

    # ==================================================================
    # 构建辅助
    # ==================================================================
    def _button(self, text: str, icon_name: Optional[str], parent: QWidget,
                tooltip: str, danger: bool = False,
                primary: bool = False) -> QPushButton:
        """卡片内按钮：主操作 = 浅蓝填充，危险 = danger 描边，其余 = 透明幽灵。"""
        if danger:
            name, icon_color = "DangerButton", styles.ICON_ON_DANGER
        elif primary:
            name, icon_color = "SecondaryButton", styles.ICON_ON_SECONDARY
        else:
            name, icon_color = "GhostButton", styles.ICON_ON_GHOST
        button = QPushButton(text, parent)
        button.setObjectName(name)
        button.setToolTip(tooltip)
        if icon_name:
            button.setIcon(_make_icon(icon_name, icon_color))
            button.setIconSize(QSize(15, 15))
        button.setCursor(Qt.PointingHandCursor)
        return button

    @staticmethod
    def _setup_table(table: QTableWidget) -> None:
        table.verticalHeader().setVisible(False)
        table.setShowGrid(False)
        table.setWordWrap(False)
        table.setEditTriggers(QAbstractItemView.NoEditTriggers)
        table.setSelectionBehavior(QAbstractItemView.SelectRows)
        table.setSelectionMode(QAbstractItemView.SingleSelection)
        table.verticalHeader().setDefaultSectionSize(34)
        table.setHorizontalScrollMode(QAbstractItemView.ScrollPerPixel)
        table.setVerticalScrollMode(QAbstractItemView.ScrollPerPixel)

    def minimumSizeHint(self):  # noqa: N802 - Qt 命名
        return QSize(520, 320)

    # ==================================================================
    # 数据
    # ==================================================================
    @property
    def scripts(self) -> list[Path]:
        return list(self._scripts)

    def selected_path(self) -> Optional[Path]:
        """当前选中的脚本路径（没有选中时返回 None）。"""
        row = self.table.currentRow()
        if 0 <= row < len(self._scripts):
            return self._scripts[row]
        return None

    def is_broken(self, path: Path) -> bool:
        """这个脚本是不是读不出来的（列表里标了「文件损坏」）。"""
        try:
            row = self._scripts.index(path)
        except ValueError:
            return False
        return self._row_is_broken(row)

    def set_directory_hint(self, directory: Path) -> None:
        self.dir_label.setText(f"脚本目录：{directory}")

    def set_scripts(self, scripts: Sequence[Path], keep_selection: bool = True) -> None:
        """刷新脚本列表。``keep_selection`` 为 True 时尽量保持原选中项。"""
        previous = self._selected if keep_selection else None
        self._scripts = list(scripts)

        self.table.setUpdatesEnabled(False)
        try:
            self._hover_row = -1
            self.table.setRowCount(len(self._scripts))
            for row, path in enumerate(self._scripts):
                self._fill_script_row(row, path)
            self.table.clearSelection()
            self.table.setCurrentCell(-1, -1)
        finally:
            self.table.setUpdatesEnabled(True)

        self.count_label.setText(f"共 {len(self._scripts)} 个脚本")
        self._apply_current_mark()

        # 恢复选中（只选中，不加载：加载只认真实点击或 ↧）
        target = -1
        if previous is not None:
            for row, path in enumerate(self._scripts):
                if path == previous:
                    target = row
                    break
        if target >= 0:
            self.table.selectRow(target)
            self.table.setCurrentCell(target, SCRIPT_COL_NAME)
        self._selected = self._scripts[target] if target >= 0 else None
        self._update_actions()

    def _apply_current_mark(self) -> None:
        """给「当前已加载的脚本」那一行打标记（左侧蓝条 + 浅蓝底）。"""
        for row, path in enumerate(self._scripts):
            is_current = bool(self._current_name) and path.name == self._current_name
            for col in range(self.table.columnCount()):
                item = self.table.item(row, col)
                if item is not None:
                    item.setData(ROLE_CURRENT, is_current)
        self.table.viewport().update()

    def _fill_script_row(self, row: int, path: Path) -> None:
        summary = _summarize(path)
        broken = bool(summary["error"])
        name_item = QTableWidgetItem(path.stem)
        name_item.setToolTip(f"读取失败：{summary['error']}" if broken else str(path))
        name_item.setData(ROLE_BROKEN, broken)
        name_item.setData(ROLE_HOVER, False)
        name_item.setData(ROLE_CURRENT, False)
        self.table.setItem(row, SCRIPT_COL_NAME, name_item)

        values = (
            "—" if broken else str(summary["steps"]),
            "—" if broken else ep.format_clock(summary["duration_ms"]),
            summary["mtime"],
        )
        for offset, text in enumerate(values):
            item = QTableWidgetItem(text)
            item.setData(ROLE_BROKEN, broken)
            item.setData(ROLE_HOVER, False)
            item.setData(ROLE_CURRENT, False)
            if offset == 2:     # 修改时间
                item.setTextAlignment(Qt.AlignCenter)
                item.setForeground(QColor(styles.TEXT_MUTED))
            else:
                item.setTextAlignment(Qt.AlignRight | Qt.AlignVCenter)
                item.setForeground(QColor(
                    styles.TEXT_MUTED if broken else styles.TEXT_SECONDARY))
            font = QFont(item.font())
            font.setFamily("Consolas")
            item.setFont(font)
            self.table.setItem(row, SCRIPT_COL_STEPS + offset, item)

        ops_item = QTableWidgetItem("")
        ops_item.setData(ROLE_BROKEN, broken)
        ops_item.setData(ROLE_HOVER, False)
        ops_item.setData(ROLE_CURRENT, False)
        self.table.setItem(row, SCRIPT_COL_OPS, ops_item)

    # ==================================================================
    # 状态
    # ==================================================================
    def _on_selection_changed(self) -> None:
        self._selected = self.selected_path()
        self._update_actions()

    def _update_actions(self) -> None:
        has_selection = self.selected_path() is not None
        for button in (self.btn_new, self.btn_refresh):
            button.setEnabled(self._editable)
        for button in (self.btn_rename, self.btn_delete):
            button.setEnabled(self._editable and has_selection)

    def select_path(self, path: Path) -> None:
        """按路径选中某一行（用于新建/重命名后定位）。只选中，不加载。"""
        for row, item_path in enumerate(self._scripts):
            if item_path == path:
                self.table.selectRow(row)
                self.table.setCurrentCell(row, SCRIPT_COL_NAME)
                return


def _summarize(path: Path) -> dict[str, Any]:
    """读取脚本概要信息（步数 / 时长 / 修改时间）；失败时返回错误说明。"""
    info: dict[str, Any] = {"steps": 0, "duration_ms": 0, "mtime": "", "error": ""}
    try:
        stat = path.stat()
        import time as _time

        info["mtime"] = _time.strftime("%m-%d %H:%M", _time.localtime(stat.st_mtime))
    except OSError as exc:
        info["error"] = str(exc)
        return info
    try:
        payload = ep.load_script(path)
    except ep.ScriptError as exc:
        info["error"] = str(exc)
        return info
    events = payload.get("events", [])
    info["steps"] = len(ep.build_steps(events))
    info["duration_ms"] = int(payload.get("duration_ms") or ep.events_duration_ms(events))
    return info
