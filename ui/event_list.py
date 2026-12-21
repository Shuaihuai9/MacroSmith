"""步骤编辑区 —— 步骤列表（表格）形态。

    步骤编辑  共 7 步  [已选 3 步]   [类型▾][全选此类型][全选][反选] [续录脚本][保存]
    ┌──────────────────────────────────────────────────────────────┐
    │ ☐  1  鼠标移动  移动到 (100,200)（合并 5 帧）      00:00 → 00:01 │
    │ ☐  2  鼠标点击  左键单击 @(760,468)                00:00 → 00:00 │
    └──────────────────────────────────────────────────────────────┘
    步骤 2 · 鼠标点击 — 左键单击 @(760,468) · 00:00 → 00:00   [编辑][删除][上移][下移]

* 2026-12-21：按用户要求取消剪辑台（时间轴），回到步骤列表排序
* 框选 / 拖拽交互逻辑按 v1.2.0 定下的那套恢复（见下）
* 时间列统一显示「分:秒 → 分:秒」（如 ``00:01 → 00:02``）
* 交互全部沿用 ``EventListWidget`` 的公开 API 与信号，主窗口接线不变

批量勾选四条路径，互不冲突（v1.2.0 定稿）：

* 点行首复选框 —— 切换这一行的勾选（``_on_cell_clicked``）
* 点行的其它列 —— 清空全部勾选，只留焦点行（``_on_cell_clicked``）
* 按住左键拖过若干行 —— 这些行高亮**并**勾上，以框为准
  （``eventFilter`` 记录拖动状态 + ``_on_table_selection_changed`` 同步勾选）
* 点列表空白处 —— 高亮解除 + 勾选全部取消（``eventFilter``）

关键点：Qt 的行选中态（``ExtendedSelection``）只服务于「框选」这一个手势。
单击产生的行选中会被立刻清掉，否则「点一下行身」会留下一行蓝色高亮却
没有勾选，看起来像状态错乱。
"""

from __future__ import annotations

from typing import Any, Optional, Sequence

from PySide6.QtCore import (QEvent, QModelIndex, QRectF, QSize, Qt, QTimer,
                            Signal)
from PySide6.QtGui import QColor, QFont, QKeySequence, QPainter, QShortcut
from PySide6.QtWidgets import (QAbstractItemView, QComboBox, QHBoxLayout,
                               QHeaderView, QLabel, QMenu, QPushButton,
                               QStyle, QStyledItemDelegate, QTableWidget,
                               QTableWidgetItem, QVBoxLayout, QWidget)

from core import event_parser as ep
from core.event_parser import Step
from ui import icons, styles
from ui.shell import IconActionButton

#: 列表列下标（勾选 / 序号 / 类型 / 内容 / 时间）
COL_CHECK, COL_INDEX, COL_TYPE, COL_DESC, COL_TIME = range(5)
HEADERS = ["", "序号", "类型", "内容", "时间"]
COLUMN_COUNT = 5

#: 自定义数据角色（v1.2.0 自绘代理读取）
ROLE_CHECKED = Qt.UserRole + 1
ROLE_CURRENT = Qt.UserRole + 2
ROLE_FOCUS = Qt.UserRole + 3

#: 「按类型全选」下拉的条目（顺序即下拉中的显示顺序）
KIND_CHOICES: tuple[tuple[str, str], ...] = (
    ("move", "鼠标移动"),
    ("click", "鼠标点击"),
    ("scroll", "鼠标滚轮"),
    ("key", "键盘按键"),
    ("combo", "组合键"),
    ("multi", "鼠标连击"),
)

#: 框选高亮色：比勾选行（#F7F9FF）明显、比「当前执行行」（ACCENT_LIGHT）浅一档，
#: 保证「框选中 / 已勾选 / 正在执行」三种底色一眼能分开。
_SELECTED_BG = "#E6EFFF"


class _RowDelegate(QStyledItemDelegate):
    """行背景 + 复选框的自绘代理（v1.2.0 交互配套）。

    样式表里的 ``QTableWidget::item`` 规则会覆盖 ``item.setBackground()``，
    所以行底色（当前执行行 = 浅蓝，框选行 = 浅蓝一档，勾选行 = 极浅蓝）
    必须在这里画，否则「当前执行到哪一步 / 框选了哪几行」在界面上看不出来。
    """

    def paint(self, painter: QPainter, option, index: QModelIndex) -> None:
        row = index.row()
        checked = bool(index.data(ROLE_CHECKED))
        current = bool(index.data(ROLE_CURRENT))
        focused = bool(index.data(ROLE_FOCUS))
        # 框选产生的行选中态：必须在清掉 State_Selected 之前读出来，
        # 否则 Windows 原生样式会画一层蓝底 + 蓝色焦点框，和自绘配色打架。
        selected = bool(option.state & QStyle.State_Selected)

        # 清掉焦点/选中状态，避免 Windows 原生样式再画一圈蓝色焦点框
        option.state &= ~QStyle.State_HasFocus
        option.state &= ~QStyle.State_Selected

        painter.save()
        painter.setRenderHint(QPainter.Antialiasing, True)

        # ---------------- 行底色 ----------------
        # 优先级：当前执行行 > 框选行 > 已勾选行 > 焦点行
        if current:
            base = QColor(styles.ACCENT_LIGHT)
        elif selected:
            base = QColor(_SELECTED_BG)
        elif checked:
            base = QColor("#F7F9FF")
        elif focused:
            base = QColor("#F4F4F5")
        else:
            base = QColor(styles.CARD)
        painter.fillRect(option.rect, base)

        # 当前执行行：左侧 3px 强调色竖条
        if current:
            painter.fillRect(QRectF(option.rect.left(), option.rect.top(), 3,
                                    option.rect.height()), QColor(styles.ACCENT))

        # 底部分割线
        painter.setPen(QColor(styles.BORDER))
        painter.drawLine(option.rect.left(), option.rect.bottom(),
                         option.rect.right(), option.rect.bottom())

        if index.column() == COL_CHECK:
            _draw_checkbox(painter, option.rect, checked)
        else:
            text = index.data(Qt.DisplayRole)
            if text:
                self._draw_text(painter, option, index, str(text))
        painter.restore()

    @staticmethod
    def _draw_text(painter: QPainter, option, index: QModelIndex, text: str) -> None:
        """按列的对齐方式与配色绘制文本。"""
        col = index.column()
        rect = QRectF(option.rect).adjusted(7, 0, -7, 0)
        align = Qt.AlignVCenter | (Qt.AlignLeft if col == COL_DESC else Qt.AlignRight)
        if col == COL_DESC:
            painter.setPen(QColor(styles.TEXT))
        elif col == COL_INDEX:
            painter.setPen(QColor(styles.TEXT_MUTED))
        else:
            painter.setPen(QColor(styles.TEXT_SECONDARY))
        font = painter.font()
        if col == COL_TIME:
            font.setFamily("Consolas")
        painter.setFont(font)
        painter.drawText(rect, int(align), text)

    def sizeHint(self, option, index) -> QSize:  # noqa: N802
        return QSize(34, 30)


def _draw_checkbox(painter: QPainter, cell: QRectF, checked: bool) -> None:
    """画一个 4px 圆角复选框，选中时填充强调色并打勾。"""
    size = 15.0
    box = QRectF(0, 0, size, size)
    box.moveCenter(QRectF(cell).center())

    pen = painter.pen()
    pen.setJoinStyle(Qt.RoundJoin)
    if checked:
        painter.setPen(Qt.NoPen)
        painter.setBrush(QColor(styles.ACCENT))
        painter.drawRoundedRect(box, 3.5, 3.5)
        pen.setColor(QColor("#FFFFFF"))
        pen.setWidthF(1.8)
        pen.setCapStyle(Qt.RoundCap)
        painter.setPen(pen)
        painter.drawLine(box.left() + 3.4, box.center().y() + 0.4,
                         box.center().x() - 0.6, box.bottom() - 3.6)
        painter.drawLine(box.center().x() - 0.6, box.bottom() - 3.6,
                         box.right() - 3.0, box.top() + 3.6)
    else:
        pen.setColor(QColor(styles.BORDER_STRONG))
        pen.setWidthF(1.2)
        painter.setPen(pen)
        painter.setBrush(QColor(styles.CARD))
        painter.drawRoundedRect(box, 3.5, 3.5)


class EventListWidget(QWidget):
    """步骤编辑器：步骤列表（表格）+ 批量操作 + 选中步骤操作栏。"""

    row_activated = Signal(int)          # 双击非时间列（跳步执行该步骤）
    edit_requested = Signal(str)         # 工具栏动作名
    selection_changed = Signal(int)      # 当前勾选数量
    hint = Signal(str)                   # 给主窗口状态栏的一句提示
    steps_changed = Signal(list)         # 步骤列表整体变化（主界面只读预览同步用）
    highlight_changed = Signal(int)      # 当前执行行变化（主界面预览同步用）

    def __init__(self, parent: QWidget | None = None) -> None:
        super().__init__(parent)
        self._steps: list[Step] = []
        self._checked: set[int] = set()
        self._current_row = -1      # 「当前执行行」（回放时高亮）
        self._focus_row = -1        # 「选中行」（操作栏显示的那一步）
        self._editing_enabled = True
        # —— 框选（鼠标拖选）相关的状态机（v1.2.0）——
        # ``_drag_active``：本次按下之后是否已经拖出了距离（决定 Qt 的行选中
        #   要不要同步成复选框勾选）；``_drag_just_ended``：刚结束一次拖选，
        #   用来吞掉拖选尾随的那一次 ``cellClicked``；``_syncing``：正在用代码
        #   改 Qt 选中态，屏蔽 ``itemSelectionChanged`` 回调，避免自激。
        self._drag_active = False
        self._drag_just_ended = False
        self._drag_press_pos = None
        self._syncing = False

        layout = QVBoxLayout(self)
        layout.setContentsMargins(0, 0, 0, 0)
        layout.setSpacing(0)

        card = QWidget(self)
        card.setObjectName("ListCard")
        card_layout = QVBoxLayout(card)
        card_layout.setContentsMargins(14, 8, 14, 8)
        card_layout.setSpacing(6)

        # ---------------- 标题与批量工具栏 ----------------
        head = QHBoxLayout()
        head.setSpacing(8)
        self.title = QLabel("步骤编辑")
        self.title.setObjectName("SectionTitle")
        head.addWidget(self.title)

        self.count_label = QLabel("共 0 步")
        self.count_label.setObjectName("Hint")
        head.addWidget(self.count_label)

        self.selection_label = QLabel("")
        self.selection_label.setObjectName("Badge")
        self.selection_label.setVisible(False)
        head.addWidget(self.selection_label)
        head.addStretch(1)

        # 批量选择组（轻量幽灵按钮）
        self.kind_combo = QComboBox(self)
        self.kind_combo.setObjectName("KindFilter")
        for kind, label in KIND_CHOICES:
            self.kind_combo.addItem(label, kind)
        self.kind_combo.setMinimumWidth(100)
        self.kind_combo.setCursor(Qt.PointingHandCursor)
        self.kind_combo.setToolTip("要批量勾选的步骤类型（鼠标移动 / 点击 / 滚轮 / 键盘 / 组合键 / 连击）")
        head.addWidget(self.kind_combo)

        self.btn_select_kind = self._tool_button(
            "全选此类型", "先清空当前勾选，再勾选列表里所有该类型的步骤", ghost=True)
        self.btn_select_all = self._tool_button("全选", "勾选全部步骤", ghost=True)
        self.btn_invert = self._tool_button("反选", "反转当前勾选状态", ghost=True)
        for btn in (self.btn_select_kind, self.btn_select_all, self.btn_invert):
            head.addWidget(btn)

        # 续录脚本：从「···」更多面板移到步骤编辑按钮栏（用户 2026-12-18 要求）
        self.btn_append_record = self._tool_button(
            "续录脚本", "在已有步骤后面接着录：新步骤追加到末尾，原有步骤一条不动。")
        self.btn_append_record.setObjectName("SecondaryButton")
        head.addWidget(self.btn_append_record)

        self.btn_save = self._tool_button("保存", "把编辑后的步骤序列写回脚本文件",
                                           icon_name=icons.ICON_SAVE, primary=True)
        head.addWidget(self.btn_save)
        card_layout.addLayout(head)

        # ---------------- 步骤列表（表格） ----------------
        self.table = QTableWidget(0, COLUMN_COUNT, card)
        self.table.setObjectName("EventTable")
        self.table.setHorizontalHeaderLabels(HEADERS)
        self.table.verticalHeader().setVisible(False)
        self.table.setShowGrid(False)
        self.table.setWordWrap(False)
        self.table.setEditTriggers(QAbstractItemView.NoEditTriggers)
        self.table.setSelectionBehavior(QAbstractItemView.SelectRows)
        # 扩展选择：按住左键拖过若干行 = 框选（视图自带范围选择），
        # 拖选结果会在 _on_table_selection_changed 里同步成复选框勾选。
        self.table.setSelectionMode(QAbstractItemView.ExtendedSelection)
        self.table.setFocusPolicy(Qt.StrongFocus)
        self.table.verticalHeader().setDefaultSectionSize(30)
        self.table.setMinimumHeight(170)
        self.table.setHorizontalScrollMode(QAbstractItemView.ScrollPerPixel)
        self.table.setVerticalScrollMode(QAbstractItemView.ScrollPerPixel)
        self.table.setContextMenuPolicy(Qt.CustomContextMenu)
        self.table.setToolTip(
            "按住左键拖过若干行 = 框选（行高亮并同步勾选）· 点复选框 = 切换该行勾选\n"
            "双击「时间」列编辑参数 · 双击其它列跳步执行该步骤 · 右键更多\n"
            "空格键切换勾选 · 上下方向键移动焦点 · Delete 删除勾选 · Ctrl+A 全选")
        # 整行统一用自定义代理绘制（背景 + 复选框 + 文本配色）。
        # 这里清空 QTableWidget::item 的样式，避免它覆盖代理画出来的行底色。
        self._delegate = _RowDelegate(self.table)
        self.table.setItemDelegate(self._delegate)
        self.table.setStyleSheet(
            "QTableWidget#EventTable, QTableWidget#EventTable::item "
            "{ outline: none; padding: 0px; border: none; }"
        )
        header = self.table.horizontalHeader()
        header.setSectionResizeMode(COL_CHECK, QHeaderView.Fixed)
        header.setSectionResizeMode(COL_INDEX, QHeaderView.Fixed)
        header.setSectionResizeMode(COL_TYPE, QHeaderView.Fixed)
        header.setSectionResizeMode(COL_DESC, QHeaderView.Stretch)
        header.setSectionResizeMode(COL_TIME, QHeaderView.Fixed)
        self.table.setColumnWidth(COL_CHECK, 34)
        self.table.setColumnWidth(COL_INDEX, 46)
        self.table.setColumnWidth(COL_TYPE, 78)
        self.table.setColumnWidth(COL_TIME, 156)
        card_layout.addWidget(self.table, 1)

        # ---------------- 选中步骤操作栏 ----------------
        self.detail_card = QWidget(card)
        self.detail_card.setObjectName("DetailCard")
        self.detail_card.setFixedHeight(56)
        detail_layout = QHBoxLayout(self.detail_card)
        detail_layout.setContentsMargins(12, 0, 8, 0)
        detail_layout.setSpacing(6)

        self.detail_label = QLabel("点选列表里的步骤查看详情", self.detail_card)
        self.detail_label.setObjectName("DetailText")
        self.detail_label.setTextFormat(Qt.PlainText)
        detail_layout.addWidget(self.detail_label, 1)

        self.btn_edit_step = IconActionButton(
            icons.ICON_EDIT, "编辑这一步（双击时间列同效）", self.detail_card, 16)
        self.btn_edit_step.setToolTip(
            "修改这一步的参数、时间、长按与连击设置：\n"
            "· 鼠标：单击/双击/三击/左中右键 + 坐标\n"
            "· 键盘：改键；组合键可改修饰键与目标键\n"
            "· 时间：起始时间 + 持续时长\n"
            "· 高级：长按 / 无限连击\n"
            "（也可在行上右键选择）")
        self.btn_delete = IconActionButton(
            icons.ICON_TRASH, "删除勾选 / 选中的步骤", self.detail_card, 16)
        self.btn_up = IconActionButton(
            icons.ICON_ARROW_UP, "把勾选的步骤整体上移一格", self.detail_card, 16)
        self.btn_down = IconActionButton(
            icons.ICON_ARROW_DOWN, "把勾选的步骤整体下移一格", self.detail_card, 16)
        for btn in (self.btn_edit_step, self.btn_delete, self.btn_up, self.btn_down):
            detail_layout.addWidget(btn)
        card_layout.addWidget(self.detail_card)

        layout.addWidget(card, 1)

        # ---------------- 信号接线 ----------------
        self.btn_select_all.clicked.connect(self.select_all)
        self.btn_invert.clicked.connect(self.invert_selection)
        self.btn_select_kind.clicked.connect(self.select_by_kind)
        self.btn_delete.clicked.connect(self._emit_delete)
        self.btn_up.clicked.connect(lambda: self._emit_move(-1))
        self.btn_down.clicked.connect(lambda: self._emit_move(1))
        self.btn_save.clicked.connect(lambda: self.edit_requested.emit("save"))
        self.btn_append_record.clicked.connect(
            lambda: self.edit_requested.emit("append"))
        self.btn_edit_step.clicked.connect(self._emit_edit)

        self.table.cellClicked.connect(self._on_cell_clicked)
        # 框选：视图自己维护行选中态，这里把它翻译成复选框勾选
        self.table.itemSelectionChanged.connect(self._on_table_selection_changed)
        # 空白处点击不会触发 cellClicked，需要在 viewport 上补一次拦截
        self.table.viewport().installEventFilter(self)
        # 表格本身也要拦键盘：改成 StrongFocus 后方向键/空格会被 QTableView 吃掉
        self.table.installEventFilter(self)
        self.table.doubleClicked.connect(self._on_double_clicked)
        self.table.customContextMenuRequested.connect(self._on_context_menu)

        self._install_shortcuts()
        self._update_toolbar()

    # ==================================================================
    # 列表交互（v1.2.0 框选 / 拖拽 / 键盘）
    # ==================================================================
    def _install_shortcuts(self) -> None:
        """列表键盘快捷键（只在焦点位于本控件树内时生效）。"""
        def sc(seq: str, handler):
            shortcut = QShortcut(QKeySequence(seq), self)
            shortcut.setContext(Qt.WidgetWithChildrenShortcut)
            shortcut.activated.connect(handler)
            return shortcut

        def if_editing(fn):
            def run() -> None:
                if self._editing_enabled:
                    fn()
            return run

        self._shortcuts = [
            sc("Delete", if_editing(self._emit_delete)),
            sc("Ctrl+A", if_editing(self.select_all)),
        ]

    def _on_double_clicked(self, index: QModelIndex) -> None:
        """双击：时间列 -> 编辑参数；其它列 -> 跳步执行该步骤。"""
        if not index.isValid():
            return
        if index.column() == COL_TIME:
            self.set_focus_row(index.row())
            self.edit_requested.emit("edit_step")
            return
        self.row_activated.emit(index.row())

    def _on_cell_clicked(self, row: int, column: int = COL_DESC) -> None:
        """单元格点击：复选框列切换该行勾选，其它列一律清空全部勾选。

        勾选是为批量操作服务的临时状态，点到别处就失效——符合「点哪里
        就只关注哪里」的直觉。正因如此，工具栏不再需要单独的「取消选择」。
        """
        if self._drag_just_ended:
            # 框选结束时视图可能还会补发一次 clicked，别让它把刚同步好的
            # 复选框又清掉（这是「框选」和「单击」两种交互唯一的冲突点）。
            self._drag_just_ended = False
            return
        self.set_focus_row(row)
        if column == COL_CHECK:
            self.toggle_row(row)
        elif self._checked:
            self.clear_selection()
        # 单击不保留框选高亮：行选中态只服务于「框选」这一个手势
        self._clear_table_selection()

    def eventFilter(self, watched, event) -> bool:  # noqa: N802
        """viewport 上的鼠标事件：框选状态机 + 点击空白处清空勾选。

        ``cellClicked`` 只在有效单元格上触发，表格下方留白不会发出信号，
        所以额外在 viewport 上拦一次鼠标按下。拖选的方向、范围、橡皮筋
        全部交给 ``QAbstractItemView`` 自己处理，这里只负责：

        * 记录「本次按下之后是否真的拖过」（决定要不要同步复选框）
        * 空白处按下 → 解除高亮 + 清空勾选
        * 松手后延后一拍收尾，并在状态栏说一句框选结果
        """
        if watched is self.table.viewport():
            etype = event.type()
            if etype not in (QEvent.MouseButtonPress, QEvent.MouseMove,
                             QEvent.MouseButtonRelease):
                # 视口上还有绘制/滚动等一堆事件，别在这里碰鼠标 API
                return super().eventFilter(watched, event)
            pos = event.position().toPoint()
            if etype == QEvent.MouseButtonPress and event.button() == Qt.LeftButton:
                self._drag_active = False
                self._drag_just_ended = False
                self._drag_press_pos = pos
                if (not self.table.indexAt(pos).isValid() and self._checked):
                    self.clear_selection()
            elif etype == QEvent.MouseMove and self._drag_press_pos is not None:
                if (event.buttons() & Qt.LeftButton
                        and (pos - self._drag_press_pos).manhattanLength() >= 4):
                    self._drag_active = True
            elif (etype == QEvent.MouseButtonRelease
                  and event.button() == Qt.LeftButton):
                self._drag_press_pos = None
                if self._drag_active:
                    self._drag_just_ended = True
                # 视图会在本事件之后再动一次选中态，延后一拍再收尾
                QTimer.singleShot(0, self._finish_drag)
        elif watched is self.table and event.type() == QEvent.KeyPress:
            if self._handle_table_key(event):
                return True
        return super().eventFilter(watched, event)

    def _handle_table_key(self, event) -> bool:
        """表格拿到焦点时的键盘操作：空格切换勾选、上下方向键移动焦点行。

        表格改成 ``StrongFocus``（框选要用）之后，箭头和空格会被 ``QTableView``
        自己处理掉：方向键会在不勾选的情况下留下一条蓝色「选中」行，空格则去
        切换 Qt 的选中态。这里统一接管，保证界面上「高亮 = 勾选」的语义不被
        键盘破坏。
        """
        key = event.key()
        if key == Qt.Key_Space:
            row = self._focus_row
            if not (0 <= row < len(self._steps)):
                row = self.table.currentRow()
            if 0 <= row < len(self._steps):
                self.set_focus_row(row)
                self.toggle_row(row)
            return True
        if key in (Qt.Key_Up, Qt.Key_Down):
            row = self._focus_row
            if row < 0:
                row = self.table.currentRow()
            if key == Qt.Key_Up:
                row = max(0, row - 1)
            else:
                row = min(len(self._steps) - 1, row + 1)
            self.set_focus_row(row)
            if 0 <= row < self.table.rowCount():
                self.table.scrollTo(self.table.model().index(row, COL_DESC))
            self._clear_table_selection()
            return True
        return False

    def _on_context_menu(self, pos) -> None:
        """列表右键：编辑 / 删除 / 上移 / 下移 / 全选 / 反选 / 取消选择。"""
        if not self._editing_enabled:
            return
        index = self.table.indexAt(pos)
        row = index.row() if index.isValid() else -1
        if row >= 0:
            self.set_focus_row(row)

        menu = QMenu(self)
        act_edit = menu.addAction("编辑这一步…")
        act_edit.setEnabled(row >= 0)
        menu.addSeparator()

        checked = self.checked_indices()
        targets = checked if checked else ([row] if row >= 0 else [])
        act_delete = menu.addAction(
            f"删除{'勾选的 ' + str(len(checked)) + ' 步' if checked else '这一步'}")
        act_delete.setEnabled(bool(targets))
        act_up = menu.addAction("上移")
        act_up.setEnabled(bool(targets))
        act_down = menu.addAction("下移")
        act_down.setEnabled(bool(targets))
        menu.addSeparator()
        act_all = menu.addAction("全选")
        act_invert = menu.addAction("反选")
        act_none = menu.addAction("取消选择")

        chosen = menu.exec(self.table.viewport().mapToGlobal(pos))
        if chosen is None:
            return
        if chosen is act_edit:
            self.edit_requested.emit("edit_step")
        elif chosen is act_delete:
            self._emit_delete()
        elif chosen is act_up:
            self._emit_move(-1)
        elif chosen is act_down:
            self._emit_move(1)
        elif chosen is act_all:
            self.select_all()
        elif chosen is act_invert:
            self.invert_selection()
        elif chosen is act_none:
            self.clear_selection()

    # ==================================================================
    # 构建辅助
    # ==================================================================
    def _tool_button(self, text: str, tip: str, *, icon_name: str = "",
                     ghost: bool = False, primary: bool = False) -> QPushButton:
        """工具栏按钮（紧凑高度 28px）；幽灵档用于批量选择组。"""
        button = QPushButton(text, self)
        button.setObjectName("PrimaryButton" if primary else "GhostButton")
        button.setToolTip(tip)
        button.setCursor(Qt.PointingHandCursor)
        button.setFixedHeight(28)
        if icon_name:
            color = styles.ICON_ON_PRIMARY if primary else styles.ICON_ON_GHOST
            button.setIcon(_cached_icon(name=icon_name, color=color))
            button.setIconSize(QSize(14, 14))
        return button

    def minimumSizeHint(self):  # noqa: N802 - Qt 命名
        return QSize(460, 280)

    # ==================================================================
    # 数据
    # ==================================================================
    @property
    def steps(self) -> list[Step]:
        """当前步骤列表（副本）。"""
        return list(self._steps)

    @property
    def row_count(self) -> int:
        """步骤行数。"""
        return len(self._steps)

    @property
    def events(self) -> list[dict[str, Any]]:
        """把步骤摊平回原始事件序列（供回放与保存使用）。"""
        return ep.steps_to_events(self._steps)

    def set_steps(self, steps: Sequence[Step]) -> None:
        """整体替换步骤列表并重建表格。"""
        self._steps = list(steps)
        self._reindex()
        self._checked.clear()
        self._current_row = -1
        self._focus_row = -1
        self._clear_table_selection()
        self._rebuild()
        self.steps_changed.emit(list(self._steps))
        self.highlight_changed.emit(-1)

    def set_events(self, events: Sequence[dict[str, Any]],
                   steps: Optional[Sequence[Step]] = None) -> None:
        """用原始事件刷新（自动分组）。"""
        self.set_steps(list(steps) if steps is not None else ep.build_steps(events))

    def clear(self) -> None:
        """清空列表。"""
        self._steps = []
        self._checked.clear()
        self._current_row = -1
        self._focus_row = -1
        self._clear_table_selection()
        self._rebuild()
        self.steps_changed.emit([])
        self.highlight_changed.emit(-1)

    def _reindex(self) -> None:
        """按当前顺序刷新步骤的显示序号。"""
        for i, step in enumerate(self._steps):
            step.index = i + 1

    # ==================================================================
    # 文本（展示与测试共用）
    # ==================================================================
    @staticmethod
    def describe_step(step: Step) -> str:
        """步骤的内容描述（含合并帧数 / 连击次数 / 长按 / 无限连击后缀）。"""
        desc = step.description
        if step.kind == "move" and step.event_count > 1:
            desc = f"{desc}（合并 {step.event_count} 帧）"
        elif step.kind == "combo":
            desc = f"{desc}（一次触发）"
        elif step.kind == "multi":
            desc = f"{desc}（{step.click_count} 连击）"
        hold_ms = int(getattr(step, "explicit_hold_ms", 0))
        infinite = bool(getattr(step, "infinite_repeat", False))
        if hold_ms > 0:
            desc = f"{desc} · 长按 {EventListWidget._ms_sec(hold_ms)}s"
        if infinite:
            interval = int(getattr(step, "repeat_interval_ms", 50))
            desc = f"{desc} · 连击 间隔 {EventListWidget._ms_sec(interval)}s"
        return desc

    @staticmethod
    def _format_clock(ms: int) -> str:
        """毫秒 → 「分:秒」文本（如 ``00:01``、``01:30``；超过 1 小时分钟数不截断）。"""
        total_seconds = max(0, int(ms)) // 1000
        minutes, seconds = divmod(total_seconds, 60)
        return f"{minutes:02d}:{seconds:02d}"

    @staticmethod
    def _format_step_time(step: Step) -> str:
        """时间列显示：起始 → 结束，统一「分:秒 → 分:秒」（如 ``00:01 → 00:02``）。"""
        start = EventListWidget._format_clock(step.t_start)
        end_ms = max(int(step.t_start), int(step.t_end))
        end = EventListWidget._format_clock(end_ms)
        if step.kind == "multi" and step.click_count > 3:
            return f"{start} → {end} ({step.click_count}击)"
        return f"{start} → {end}"

    @staticmethod
    def _ms_sec(ms: int) -> str:
        """毫秒 → 秒文本：最多 3 位小数并去掉尾随 0（1150 -> "1.15"）。"""
        text = f"{int(ms) / 1000:.3f}".rstrip("0").rstrip(".")
        return text or "0"

    def step_time_text(self, row: int) -> str:
        """第 ``row`` 步的时间文本（分:秒 → 分:秒）。"""
        if 0 <= row < len(self._steps):
            return self._format_step_time(self._steps[row])
        return ""

    # ==================================================================
    # 勾选
    # ==================================================================
    def checked_indices(self) -> list[int]:
        """已勾选的步骤下标（升序）。"""
        return sorted(i for i in self._checked if 0 <= i < len(self._steps))

    @property
    def checked_count(self) -> int:
        return len(self.checked_indices())

    def current_row(self) -> int:
        """界面焦点行；没有焦点行时取最后勾选的行；都没有返回 -1。"""
        if 0 <= self._focus_row < len(self._steps):
            return self._focus_row
        checked = self.checked_indices()
        return checked[-1] if checked else -1

    def insert_position(self) -> int:
        """插入位置：勾选项之前，或焦点行之后，否则追加到末尾。"""
        checked = self.checked_indices()
        if checked:
            return checked[0]
        row = self.current_row()
        if 0 <= row < len(self._steps):
            return row + 1
        return len(self._steps)

    def set_focus_row(self, row: int) -> None:
        """设置界面焦点行（选中行，操作栏随之刷新）。"""
        row = row if 0 <= row < len(self._steps) else -1
        if row == self._focus_row:
            return
        previous = self._focus_row
        self._focus_row = row
        for target in (previous, self._focus_row):
            if 0 <= target < self.table.rowCount():
                self._set_focus_data(target, target == self._focus_row)
        self._update_detail()
        self._update_toolbar()

    def select_all(self) -> None:
        self._checked = set(range(len(self._steps)))
        self._clear_table_selection()
        self._refresh_checks()

    def select_by_kind(self) -> None:
        """先清空勾选，再勾选下拉里选中的那一种类型（其余类型不保留）。"""
        kind = self.kind_combo.currentData()
        label = self.kind_combo.currentText()
        if not kind:
            return
        self._checked = {i for i, step in enumerate(self._steps)
                         if step.kind == kind}
        self._refresh_checks()
        if self._checked:
            self.hint.emit(f"已按类型全选：勾选 {len(self._checked)} 步「{label}」"
                           f"（其余类型的勾选已清空）")
        elif self._steps:
            self.hint.emit(f"当前列表里没有「{label}」类型的步骤。")
        else:
            self.hint.emit("步骤列表是空的，先录制或载入一个脚本。")

    def clear_selection(self) -> None:
        self._checked.clear()
        self._clear_table_selection()
        self._refresh_checks()

    def invert_selection(self) -> None:
        self._checked = {i for i in range(len(self._steps)) if i not in self._checked}
        self._clear_table_selection()
        self._refresh_checks()

    def set_checked(self, indices: Sequence[int]) -> None:
        """外部设置勾选（编辑后恢复选择状态用）。"""
        self._checked = {i for i in indices if 0 <= i < len(self._steps)}
        self._clear_table_selection()
        self._refresh_checks()

    def toggle_row(self, row: int) -> None:
        if row < 0 or row >= len(self._steps):
            return
        if row in self._checked:
            self._checked.discard(row)
        else:
            self._checked.add(row)
        self._refresh_checks()

    def is_checked(self, row: int) -> bool:
        return row in self._checked

    # ---- 框选（Qt 行选中）→ 复选框勾选（v1.2.0） ----
    def selected_rows(self) -> list[int]:
        """表格里当前被 Qt 选中的行（升序）。框选高亮用的就是这个集合。"""
        model = self.table.selectionModel()
        if model is None:
            return []
        return sorted(index.row() for index in model.selectedRows(COL_DESC))

    def _clear_table_selection(self) -> None:
        """清掉框选高亮（不动 ``_checked``，避免误触发同步回调）。"""
        if self.table.selectionModel() is None:
            return
        self._syncing = True
        try:
            self.table.clearSelection()
        finally:
            self._syncing = False

    def _on_table_selection_changed(self) -> None:
        """把框选出来的行同步成勾选状态。

        只在「用户按住左键拖过」的时候同步（``_drag_active``）：单击产生的
        行选中不改变勾选，保持「点行身 = 清空勾选、只留焦点行」的老手感。
        """
        if self._syncing or not self._drag_active or not self._editing_enabled:
            return
        rows = set(self.selected_rows())
        if not rows or rows == self._checked:
            return
        self._checked = rows
        self._refresh_checks()

    def _finish_drag(self) -> None:
        """拖选收尾：撤销拖选标记，并在状态栏说一句结果。

        ``_drag_just_ended`` 必须在这里清掉：视图的 ``mouseReleaseEvent`` 是
        同步执行的，等这个 0ms 定时器跑起来时，拖选尾随的那次 ``clicked``
        早就发完了。留着它只会让用户的下一次单击被白白吃掉。
        """
        with_click = self._drag_just_ended
        self._drag_active = False
        self._drag_just_ended = False
        if with_click and self._checked:
            self.hint.emit(f"框选 {len(self._checked)} 步，复选框已同步勾选。")

    def _refresh_checks(self) -> None:
        """把勾选集合刷进复选框列的数据（供自绘代理读取）。"""
        for row in range(self.table.rowCount()):
            self._set_checked_data(row, row in self._checked)
        self.table.viewport().update()
        self._update_toolbar()
        self._update_detail()

    # ==================================================================
    # 信号发出
    # ==================================================================
    def _emit_delete(self) -> None:
        self.edit_requested.emit("delete")

    def _emit_move(self, delta: int) -> None:
        self.edit_requested.emit("move_up" if delta < 0 else "move_down")

    def _emit_edit(self) -> None:
        """请求编辑当前聚焦/勾选的步骤参数。"""
        if self.mode_row() < 0:
            return
        self.edit_requested.emit("edit_step")

    def mode_row(self) -> int:
        """当前要操作的步骤行：优先勾选的第一行，其次焦点行。"""
        checked = self.checked_indices()
        if checked:
            return checked[0]
        return self.current_row()

    # ==================================================================
    # 刷新：表格 / 操作栏 / 按钮状态
    # ==================================================================
    def _rebuild(self) -> None:
        """按当前步骤重建表格行。"""
        self.table.setUpdatesEnabled(False)
        try:
            self.table.setRowCount(len(self._steps))
            for row, step in enumerate(self._steps):
                self._fill_row(row, step)
            if self._current_row >= len(self._steps):
                self._current_row = -1
            self._refresh_check_column()
        finally:
            self.table.setUpdatesEnabled(True)

        self.count_label.setText(f"共 {len(self._steps)} 步")
        self._update_detail()
        self._update_toolbar()

    def _fill_row(self, row: int, step: Step) -> None:
        values = (
            "",                                  # 复选框由代理绘制
            str(row + 1),
            step.kind_label,
            self.describe_step(step),
            self._format_step_time(step),
        )
        for col, text in enumerate(values):
            item = QTableWidgetItem(text)
            if col == COL_INDEX:
                item.setTextAlignment(Qt.AlignRight | Qt.AlignVCenter)
            elif col == COL_TYPE:
                item.setTextAlignment(Qt.AlignCenter)
            elif col == COL_TIME:
                item.setTextAlignment(Qt.AlignRight | Qt.AlignVCenter)
                font = QFont(item.font())
                font.setFamily("Consolas")
                item.setFont(font)
                item.setToolTip(
                    f"起始 {ep.format_duration(step.t_start)}"
                    + (f" · 按住 {self._ms_sec(step.hold_ms)}s" if step.hold_ms else "")
                    + "\n双击可直接修改这一步的参数与时间"
                )
            elif col == COL_DESC:
                item.setToolTip(text)
                item.setTextAlignment(Qt.AlignLeft | Qt.AlignVCenter)
            elif col == COL_CHECK:
                item.setTextAlignment(Qt.AlignCenter)
            self.table.setItem(row, col, item)
        self._set_checked_data(row, row in self._checked)
        self._set_current_data(row, row == self._current_row)
        self._set_focus_data(row, row == self._focus_row)

    def _set_checked_data(self, row: int, checked: bool) -> None:
        item = self.table.item(row, COL_CHECK)
        if item is not None:
            item.setData(ROLE_CHECKED, checked)

    def _refresh_check_column(self) -> None:
        """只刷新复选框列与当前行的数据（比重建整表快）。"""
        for row in range(self.table.rowCount()):
            self._set_checked_data(row, row in self._checked)
            self._set_current_data(row, row == self._current_row)

    def _set_current_data(self, row: int, current: bool) -> None:
        """把「当前执行行」标记写到整行，供代理高亮。"""
        self._set_role(row, ROLE_CURRENT, current)

    def _set_focus_data(self, row: int, focused: bool) -> None:
        """把「界面焦点行」标记写到整行。"""
        self._set_role(row, ROLE_FOCUS, focused)

    def _set_role(self, row: int, role: int, value: bool) -> None:
        if row < 0 or row >= self.table.rowCount():
            return
        for col in range(COLUMN_COUNT):
            item = self.table.item(row, col)
            if item is not None:
                item.setData(role, value)
        self.table.viewport().update()

    def _update_detail(self) -> None:
        """刷新底部操作栏（选中 / 勾选中的那一步）。"""
        row = self.mode_row()
        if not (0 <= row < len(self._steps)):
            self.detail_label.setText("点选列表里的步骤查看详情（双击编辑 · 右键更多）")
            return
        step = self._steps[row]
        rows = self.checked_indices()
        prefix = f"已选 {len(rows)} 步 · " if len(rows) > 1 else ""
        self.detail_label.setText(
            f"{prefix}步骤 {row + 1} · {step.kind_label} — "
            f"{self.describe_step(step)} · {self._format_step_time(step)}")

    def _update_toolbar(self) -> None:
        has_steps = bool(self._steps)
        count = self.checked_count
        editing = self._editing_enabled
        self.btn_select_all.setEnabled(editing and has_steps and count < len(self._steps))
        self.btn_invert.setEnabled(editing and has_steps)
        self.kind_combo.setEnabled(editing and has_steps)
        self.btn_select_kind.setEnabled(editing and has_steps)
        self.btn_delete.setEnabled(editing and count > 0)
        self.btn_up.setEnabled(editing and count > 0)
        self.btn_down.setEnabled(editing and count > 0)
        self.btn_append_record.setEnabled(editing and has_steps)
        self.btn_save.setEnabled(editing and has_steps)
        self.btn_edit_step.setEnabled(editing and has_steps and self.mode_row() >= 0)

        if count:
            self.selection_label.setText(f"已选 {count} 步")
            self.selection_label.setVisible(True)
        else:
            self.selection_label.setVisible(False)
        self.selection_changed.emit(count)

    # ==================================================================
    # 高亮（当前执行行）
    # ==================================================================
    def highlight(self, row: int) -> None:
        """设置「当前执行行」（-1 表示取消）。"""
        row = row if 0 <= row < len(self._steps) else -1
        if row == self._current_row:
            return
        previous = self._current_row
        self._current_row = row
        if 0 <= previous < self.table.rowCount():
            self._set_current_data(previous, False)
        if self._current_row >= 0:
            self._set_current_data(self._current_row, True)
            self.table.scrollTo(self.table.model().index(self._current_row, COL_DESC),
                                QAbstractItemView.PositionAtCenter)
        self.table.viewport().update()
        self.highlight_changed.emit(row)

    @property
    def highlighted(self) -> int:
        return self._current_row

    @property
    def current_block_row(self) -> int:
        return self._current_row

    # ==================================================================
    # 编辑开关
    # ==================================================================
    def set_editing_enabled(self, enabled: bool) -> None:
        """录制/回放过程中禁用编辑动作，避免中途改到正在执行的数据。"""
        self._editing_enabled = enabled
        if not enabled:
            # 录制/回放中不允许出现「框选高亮」，否则看起来像可编辑状态
            self._drag_active = False
            self._clear_table_selection()
        for button in (self.btn_select_all, self.btn_invert,
                       self.btn_select_kind, self.kind_combo,
                       self.btn_delete, self.btn_up, self.btn_down,
                       self.btn_save, self.btn_edit_step,
                       self.btn_append_record):
            button.setEnabled(enabled)
        if enabled:
            self._update_toolbar()


def _make_icon(name: str, color: str):  # pragma: no cover - 历史兼容工具
    """把自绘图标包成 QIcon（保留给外部脚本引用）。"""
    from PySide6.QtGui import QIcon, QPixmap

    size = 30
    pixmap = QPixmap(size, size)
    pixmap.fill(Qt.transparent)
    painter = QPainter(pixmap)
    painter.setRenderHint(QPainter.Antialiasing, True)
    icons.paint_icon(painter, name, QRectF(0, 0, size, size), color)
    painter.end()
    return QIcon(pixmap)


_TOOL_ICON_CACHE: dict[tuple[str, str], Any] = {}


def _cached_icon(name: str, color: str):
    """缓存 (图标名, 颜色) → QIcon，避免每次刷新重复建像素图（§11 性能红线）。"""
    key = (name, color)
    icon = _TOOL_ICON_CACHE.get(key)
    if icon is None:
        icon = _make_icon(name, color)
        _TOOL_ICON_CACHE[key] = icon
    return icon
