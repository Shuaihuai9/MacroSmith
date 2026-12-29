"""步骤列表（方案三「工作台」的左栏）。

    共 N 步 · M 条事件                      [续录脚本] [保存] [＋ 插入新步骤]
    ┌──────────────────────────────────────────────────────────────────┐
    │ ☐  1  点击   左键单击 @(760,468)              00:00.12 → 00:00.30 │
    │ ☐  2  移动   移动到 (100,200)（合并 5 帧）    00:00.30 → 00:00.30 │
    └──────────────────────────────────────────────────────────────────┘
    已选 3 步  [删除][上移][下移][拆成单击][编辑][清除空时间]   [全选][反选][清除选择][类型▾][全选此类型]
    单击 = 选中并编辑 · 双击 = 试执行这步 · 框选 = 批量 · 悬停行尾出 ✎ ↑ ↓ ✕

* 2026-12-27（方案三第 2 份）：删掉「选中步骤详情卡」与常驻批量栏；批量操作收进
  **底部批量条**（勾选 / 框选 ≥1 行才浮出）；鼠标悬停某行时行尾出现
  ``✎ ↑ ↓ ✕``（编辑 / 上移 / 下移 / 删除，``row_action`` 信号按行发出）；
  时间列显示为 ``分:秒``（``00:00.12 → 00:00.30``）；类型列只写文字、不带图标，列宽按最长文本自动算；0 步时给一句引导。
  编辑参数本身在右侧共用编辑区（``ui/step_inspector.py``）完成，本列表只负责
  「看 + 选 + 轻量行内操作」。
* 时间列：<60s 用 ``x.xxs``，≥60s 用 ``m:ss.xx``。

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

from PySide6.QtCore import (QEvent, QModelIndex, QPointF, QRectF, QSize, Qt,
                            QTimer, Signal)
from PySide6.QtGui import (QColor, QFont, QFontMetrics, QKeySequence, QPainter,
                            QShortcut)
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
ROLE_HOVER = Qt.UserRole + 4

#: 「按类型全选」下拉的条目（顺序即下拉中的显示顺序）
KIND_CHOICES: tuple[tuple[str, str], ...] = (
    ("move", "鼠标移动"),
    ("click", "鼠标点击"),
    ("scroll", "鼠标滚轮"),
    ("key", "键盘按键"),
    ("combo", "组合键"),
    ("multi", "鼠标连击"),
)

#: 类型列的短名（2026-12-27 用户要求：步骤上不带图标，只写文字）
TYPE_NAMES: dict[str, str] = {
    "move": "移动",
    "click": "点击",
    "multi": "连击",
    "scroll": "滚轮",
    "key": "按键",
    "combo": "组合",
}


def type_text(step: Step) -> str:
    """类型列文本：``"点击"`` 这种灰字短名（不带符号）。"""
    return TYPE_NAMES.get(step.kind, step.kind_label)


class _RowDelegate(QStyledItemDelegate):
    """行背景 + 复选框的自绘代理（v1.2.0 交互配套）。

    样式表里的 ``QTableWidget::item`` 规则会覆盖 ``item.setBackground()``，
    所以行底色（当前执行行 = 浅蓝，框选行 = 浅蓝一档，勾选行 = 极浅蓝）
    必须在这里画，否则「当前执行到哪一步 / 框选了哪几行」在界面上看不出来。
    """

    #: 悬停行行尾的操作图标（顺序 = 命中检测顺序）：编辑 / 上移 / 下移 / 删除
    HOVER_OPS = (icons.ICON_EDIT, icons.ICON_ARROW_UP,
                 icons.ICON_ARROW_DOWN, icons.ICON_TRASH)
    OP_SIZE = 16
    OP_GAP = 3
    #: 录制 / 回放期间关闭：行尾不出操作图标（图标本身也点不动）
    ops_enabled = True

    def paint(self, painter: QPainter, option, index: QModelIndex) -> None:
        row = index.row()
        checked = bool(index.data(ROLE_CHECKED))
        current = bool(index.data(ROLE_CURRENT))
        focused = bool(index.data(ROLE_FOCUS))
        hovered = bool(index.data(ROLE_HOVER))
        # 框选产生的行选中态：必须在清掉 State_Selected 之前读出来，
        # 否则 Windows 原生样式会画一层蓝底 + 蓝色焦点框，和自绘配色打架。
        selected = bool(option.state & QStyle.State_Selected)

        # 清掉焦点/选中状态，避免 Windows 原生样式再画一圈蓝色焦点框
        option.state &= ~QStyle.State_HasFocus
        option.state &= ~QStyle.State_Selected

        painter.save()
        painter.setRenderHint(QPainter.Antialiasing, True)

        # ---------------- 行底色 ----------------
        # 优先级：当前执行行 > 框选行 > 已勾选行 > 悬停行 > 焦点行
        # 全部取主题 token（styles.ROW_*），深浅主题各一套，不能写死浅色值。
        if current:
            base = QColor(styles.ACCENT_LIGHT)
        elif selected:
            base = QColor(styles.ROW_SELECTED)
        elif checked:
            base = QColor(styles.ROW_CHECKED)
        elif hovered:
            base = QColor(styles.ROW_HOVER)
        elif focused:
            base = QColor(styles.ROW_FOCUSED)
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
        elif index.column() == COL_TYPE:
            self._draw_type(painter, option.rect, str(index.data(Qt.DisplayRole) or ""))
        elif index.column() == COL_TIME and hovered and self.ops_enabled:
            self._draw_time_with_ops(painter, option, index)
        else:
            text = index.data(Qt.DisplayRole)
            if text:
                self._draw_text(painter, option, index, str(text))
        painter.restore()

    @classmethod
    def op_rect(cls, cell: QRectF, position: int) -> QRectF:
        """第 ``position`` 个悬停操作图标在时间格内的矩形（靠左排列）。

        图标画在时间格左半边（悬停时盖住起始时间，结束时间仍靠右可见），
        所以时间列不必为图标预留宽度，「内容」列能多出约 70px。
        """
        start_x = cell.left() + 7
        x = start_x + position * (cls.OP_SIZE + cls.OP_GAP)
        y = cell.center().y() - cls.OP_SIZE / 2
        return QRectF(x, y, cls.OP_SIZE, cls.OP_SIZE)

    @classmethod
    def op_at(cls, cell: QRectF, x: float) -> int:
        """命中检测：坐标 ``x`` 落在第几个悬停操作上（-1 = 没点到）。"""
        for position in range(len(cls.HOVER_OPS)):
            if cls.op_rect(cell, position).contains(QPointF(x, cell.center().y())):
                return position
        return -1

    @classmethod
    def _draw_time_with_ops(cls, painter: QPainter, option, index: QModelIndex) -> None:
        """时间列（悬停时）：左边画 ✎ ↑ ↓ ✕ 四个小图标，右边只留「→ 结束时间」。

        图标盖住的是起始时间；鼠标移开后恢复完整的「起始 → 结束」。
        结束时间始终靠右对齐，所以悬停进出时文字不会左右跳。
        """
        text = str(index.data(Qt.DisplayRole) or "")
        arrow = text.find(" → ")
        if arrow >= 0:
            text = "→" + text[arrow + 2:]
        cell = QRectF(option.rect)
        text_rect = cell.adjusted(7, 0, -7, 0)
        painter.setPen(QColor(styles.TEXT_SECONDARY))
        font = painter.font()
        font.setFamily("Consolas")
        painter.setFont(font)
        painter.drawText(text_rect, int(Qt.AlignVCenter | Qt.AlignRight), text)
        for position, name in enumerate(cls.HOVER_OPS):
            rect = cls.op_rect(cell, position)
            icons.paint_icon(painter, name, rect, styles.TEXT_SECONDARY)

    @staticmethod
    def _draw_type(painter: QPainter, rect: QRectF, text: str) -> None:
        """类型列：只有文字短名（弱提示色），整体居中，不靠颜色区分类型。"""
        label = text
        label_w = painter.fontMetrics().horizontalAdvance(label)
        x = rect.left() + max(0.0, (rect.width() - label_w) / 2)
        painter.setPen(QColor(styles.TEXT_MUTED))
        painter.drawText(QRectF(x, rect.top(), max(1.0, label_w + 2), rect.height()),
                         int(Qt.AlignVCenter | Qt.AlignLeft), label)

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
        # 内容列是自适应拉伸的：窗口窄时放不下就打省略号（完整文字在 tooltip 里），
        # 不能让文字画到格边界外被硬切——「移动到 (640,40(」这种断在半个字符上。
        text = painter.fontMetrics().elidedText(text, Qt.ElideRight, int(rect.width()))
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
    focus_changed = Signal(int)           # 「选中行」变化（-1 = 没有选中；右侧编辑区跟着切）
    insert_requested = Signal()          # 「＋ 插入新步骤」→ 右侧编辑区切到插入面板
    row_action = Signal(str, int)        # 行内悬停操作：(edit / up / down / delete, 行号)

    # 底部提示行平时显示的通用操作说明（置灰「清除空时间」时会被换成原因）
    _FOOTER_HINT_DEFAULT = "单击选中 · 双击试执行 · 框选批量"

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
        # 「清除空时间」的判定参数（主窗口按配置同步进来，见 set_idle_gap_params）
        self._idle_threshold_ms = 1500
        self._idle_keep_ms = 520

        layout = QVBoxLayout(self)
        layout.setContentsMargins(0, 0, 0, 0)
        layout.setSpacing(0)

        card = QWidget(self)
        card.setObjectName("ListCard")
        card_layout = QVBoxLayout(card)
        card_layout.setContentsMargins(14, 8, 14, 8)
        card_layout.setSpacing(6)

        # ---------------- 标题 + 插入 / 续录 / 保存 ----------------
        head = QHBoxLayout()
        head.setSpacing(8)
        self.title = QLabel("步骤")
        self.title.setObjectName("SectionTitle")
        head.addWidget(self.title)

        self.count_label = QLabel("共 0 步")
        self.count_label.setObjectName("Hint")
        head.addWidget(self.count_label)
        head.addStretch(1)

        # 续录脚本：从「···」更多面板移到步骤编辑按钮栏（用户 2026-12-18 要求）
        self.btn_append_record = self._tool_button(
            "续录脚本", "在已有步骤后面接着录：新步骤追加到末尾，原有步骤一条不动。")
        self.btn_append_record.setObjectName("SecondaryButton")
        head.addWidget(self.btn_append_record)

        self.btn_save = self._tool_button("保存", "把编辑后的步骤序列写回脚本文件",
                                           icon_name=icons.ICON_SAVE, primary=True)
        head.addWidget(self.btn_save)

        # 「＋ 插入新步骤」：主按钮放在列表头，点一下右侧编辑区就切到插入面板
        self.btn_insert = QPushButton("＋ 插入新步骤")
        self.btn_insert.setObjectName("PrimaryButton")
        self.btn_insert.setCursor(Qt.PointingHandCursor)
        self.btn_insert.setToolTip("在选中位置插入一个新步骤：选类型后直接在右侧编辑")
        head.addWidget(self.btn_insert)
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
        # 悬停行底色：需要鼠标追踪（没有按键移动时也会收到 MouseMove）
        self.table.setMouseTracking(True)
        self.table.viewport().setMouseTracking(True)
        self._hover_row = -1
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
        self.table.setColumnWidth(COL_TYPE, 58)
        self.table.setColumnWidth(COL_TIME, 116)
        card_layout.addWidget(self.table, 1)

        # ---------------- 底部批量条（默认隐藏，勾选 ≥1 行才浮出）----------------
        # 勾选是批量操作（删除 / 上移 / 下移 / 拆成单击）的临时状态，所有批量动作
        # 都集中在这一条里，勾选一清空就整条收起（点空白或「清除选择」都会隐藏）。
        self.batch_bar = QWidget(card)
        self.batch_bar.setObjectName("BatchBar")
        batch = QVBoxLayout(self.batch_bar)
        batch.setContentsMargins(10, 6, 6, 6)
        batch.setSpacing(4)
        # 两行：单行放不下（需要 816px，列表卡片在默认窗口宽度下只有约 500px，
        # 右端的控件会被切掉）。第一行 = 对选中步骤的动作，第二行 = 勾选辅助。
        actions = QHBoxLayout()
        actions.setContentsMargins(0, 0, 0, 0)
        actions.setSpacing(6)
        select = QHBoxLayout()
        select.setContentsMargins(0, 0, 0, 0)
        select.setSpacing(6)
        batch.addLayout(actions)
        batch.addLayout(select)

        self.selection_label = QLabel("已选 0 步")
        self.selection_label.setObjectName("Badge")
        actions.addWidget(self.selection_label)

        self.btn_delete = self._tool_button("删除", "删除勾选的步骤", icon_name=icons.ICON_TRASH)
        self.btn_up = self._tool_button("上移", "把勾选的步骤整体上移一格", icon_name=icons.ICON_ARROW_UP)
        self.btn_down = self._tool_button("下移", "把勾选的步骤整体下移一格", icon_name=icons.ICON_ARROW_DOWN)
        self.btn_split = self._tool_button("拆成单击", "把勾选里的连击步骤拆成 N 个独立单击（拆开后不会再被自动合并）")
        self.btn_edit_step = self._tool_button("编辑", "编辑第一个勾选的步骤（双击时间列同效）", icon_name=icons.ICON_EDIT)
        self.btn_clear_gap = self._tool_button(
            "清除空时间",
            "把勾选步骤之间超长的空白等待压短，正常节奏原样保留（参数见设置页「步骤编辑」）")
        for btn in (self.btn_delete, self.btn_up, self.btn_down,
                    self.btn_split, self.btn_edit_step, self.btn_clear_gap):
            actions.addWidget(btn)
        actions.addStretch(1)

        self.btn_select_all = self._tool_button("全选", "勾选全部步骤", ghost=True)
        self.btn_invert = self._tool_button("反选", "反转当前勾选状态", ghost=True)
        self.btn_clear = self._tool_button("清除选择", "取消所有勾选（批量条随之收起）", ghost=True)
        self.kind_combo = QComboBox(card)
        self.kind_combo.setObjectName("KindFilter")
        for kind, label in KIND_CHOICES:
            self.kind_combo.addItem(label, kind)
        self.kind_combo.setMinimumWidth(92)
        self.kind_combo.setCursor(Qt.PointingHandCursor)
        self.kind_combo.setToolTip("要批量勾选的步骤类型（鼠标移动 / 点击 / 滚轮 / 键盘 / 组合键 / 连击）")
        self.btn_select_kind = self._tool_button(
            "全选此类型", "先清空当前勾选，再勾选列表里所有该类型的步骤", ghost=True)
        for widget in (self.btn_select_all, self.btn_invert, self.btn_clear,
                       self.kind_combo, self.btn_select_kind):
            select.addWidget(widget)
        select.addStretch(1)

        card_layout.addWidget(self.batch_bar)
        self.batch_bar.setVisible(False)

        # ---------------- 空态引导（0 步时盖在表格区域上）----------------
        self.empty_hint = QLabel(
            "还没有步骤 —— 点右上角「＋ 插入新步骤」，或点上方「● 录制」录一段", self.table.viewport())
        self.empty_hint.setObjectName("EmptyHint")
        self.empty_hint.setAlignment(Qt.AlignCenter)
        self.empty_hint.setAttribute(Qt.WA_TransparentForMouseEvents, True)
        self.empty_hint.hide()

        # ---------------- 底部操作提示 ----------------
        # 平时显示通用操作提示；「清除空时间」置灰时改显示置灰原因
        #（置灰按钮在 Qt 里收不到悬停事件，tooltip 弹不出来，只能靠这行）。
        self.footer_hint = QLabel(self._FOOTER_HINT_DEFAULT)
        self.footer_hint.setObjectName("Hint")
        # 完整操作说明放悬停（2026-12-29：常驻只留最短一句）
        self.footer_hint.setToolTip(
            "单击 = 选中并编辑这一步；双击 = 试执行这步；框选 = 批量勾选。\n"
            "悬停行尾会出现编辑 / 上移 / 下移 / 删除按钮。")
        card_layout.addWidget(self.footer_hint)

        layout.addWidget(card, 1)

        # ---------------- 信号接线 ----------------
        self.btn_insert.clicked.connect(self.insert_requested.emit)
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
        self.btn_clear.clicked.connect(self.clear_selection)
        self.btn_split.clicked.connect(self._emit_split)
        self.btn_clear_gap.clicked.connect(self._emit_clear_gap)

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
            if etype == QEvent.Leave:
                self._set_hover_row(-1)
            elif etype == QEvent.MouseMove:
                pos = event.position().toPoint()
                self._set_hover_row(self.table.rowAt(pos.y()))
                # 悬停行尾的 ✎ ↑ ↓ ✕ 上显示手型
                over_op = (self._hover_op_at(pos) >= 0)
                self.table.viewport().setCursor(
                    Qt.PointingHandCursor if over_op else Qt.ArrowCursor)
            if etype not in (QEvent.MouseButtonPress, QEvent.MouseMove,
                             QEvent.MouseButtonRelease):
                # 视口上还有绘制/滚动等一堆事件，别在这里碰鼠标 API
                return super().eventFilter(watched, event)
            pos = event.position().toPoint()
            if etype == QEvent.MouseButtonPress and event.button() == Qt.LeftButton:
                # 点在悬停行尾的操作图标上：执行并吞掉，不进入框选 / 选中逻辑
                position = self._hover_op_at(pos)
                if position >= 0:
                    self._run_hover_op(self.table.rowAt(pos.y()), position)
                    return True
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

    def _set_hover_row(self, row: int) -> None:
        """更新悬停行（-1 = 无）；只重写新旧两行的标记，避免整表重绘。"""
        if row == self._hover_row:
            return
        old, self._hover_row = self._hover_row, row
        self._set_role(old, ROLE_HOVER, False)
        self._set_role(row, ROLE_HOVER, row >= 0)

    # ------------------------------------------------------------------
    # 行内悬停操作（✎ 编辑 / ↑ 上移 / ↓ 下移 / ✕ 删除）
    # ------------------------------------------------------------------
    #: 悬停图标的顺序与 :meth:`row_action` 的动作名一一对应
    HOVER_OP_ACTIONS = ("edit", "up", "down", "delete")

    def _hover_op_at(self, pos) -> int:
        """视口坐标 ``pos`` 落在第几个悬停操作图标上（-1 = 没点到）。"""
        row = self.table.rowAt(pos.y())
        if row < 0 or row != self._hover_row or not self._editing_enabled:
            return -1
        cell = QRectF(self.table.visualRect(self.table.model().index(row, COL_TIME)))
        if not cell.contains(QPointF(pos)):
            return -1
        return _RowDelegate.op_at(cell, pos.x())

    def _run_hover_op(self, row: int, position: int) -> None:
        """执行第 ``row`` 行行尾的第 ``position`` 个操作（交给主窗口按行处理）。"""
        if not self._editing_enabled or not (0 <= row < len(self._steps)):
            return
        action = self.HOVER_OP_ACTIONS[position]
        self.set_focus_row(row)
        self.row_action.emit(action, row)

    def hover_op_rect(self, row: int, position: int) -> QRectF:
        """第 ``row`` 行第 ``position`` 个悬停操作图标在**视口**里的矩形（测试用）。"""
        cell = QRectF(self.table.visualRect(self.table.model().index(row, COL_TIME)))
        return _RowDelegate.op_rect(cell, position)

    def resizeEvent(self, event) -> None:  # noqa: N802 - Qt 命名
        """空态引导铺满表格视口。"""
        super().resizeEvent(event)
        self._place_empty_hint()

    def _place_empty_hint(self) -> None:
        self.empty_hint.setGeometry(self.table.viewport().rect())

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
        self.focus_changed.emit(-1)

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
        self.focus_changed.emit(-1)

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
        """毫秒 → ``分:秒``（``00:00.12``）。全应用统一用这个格式。"""
        return ep.format_clock(ms)

    @staticmethod
    def _format_step_time(step: Step) -> str:
        """时间列显示：``00:00.12 → 00:00.30``（分:秒）。"""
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
        self._update_toolbar()
        self.focus_changed.emit(self._focus_row)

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

    def _emit_split(self) -> None:
        """请求把勾选里的连击步骤拆成独立单击（无连击时按钮本就不可见）。"""
        if self.checked_count:
            self.edit_requested.emit("split")

    def _emit_clear_gap(self) -> None:
        """请求清除勾选步骤里的超长空档（无可清时按钮本就置灰）。"""
        if self.checked_count:
            self.edit_requested.emit("clear_gap")

    def set_idle_gap_params(self, threshold_ms: int, keep_ms: int) -> None:
        """主窗口把配置里的「空时间判定阈值 / 保留间隔」同步进来。"""
        self._idle_threshold_ms = max(1, int(threshold_ms))
        self._idle_keep_ms = max(0, int(keep_ms))
        self._update_toolbar()

    def _idle_gap_preview(self) -> list[tuple[int, int]]:
        """当前勾选里超过阈值的空档清单（下标, 空档毫秒），供按钮预览与置灰。"""
        return ep.idle_gap_info(self._steps, self.checked_indices(),
                                self._idle_threshold_ms)

    def _has_multi_checked(self) -> bool:
        """勾选里是否包含可拆分的连击 / 多击步骤（决定「拆成单击」可见性）。"""
        return any(
            (self._steps[i].kind in ("multi", "click")
             and (self._steps[i].click_count or 1) >= 2)
            for i in self.checked_indices())


    def mode_row(self) -> int:
        """当前要操作的步骤行：优先勾选的第一行，其次焦点行。"""
        checked = self.checked_indices()
        if checked:
            return checked[0]
        return self.current_row()

    # ==================================================================
    # 刷新：表格 / 操作栏 / 按钮状态
    # ==================================================================
    # ==================================================================
    # 时间列宽度
    # ==================================================================
    def _time_column_width(self) -> int:
        """时间列宽度 = 最长文本 + 两侧留白。

        悬停操作（✎ ↑ ↓ ✕）画在本格左半边、盖住起始时间，不占列宽；
        结束时间靠右对齐，所以悬停进出时文字不会左右跳动。
        """
        font = QFont(self.table.font())
        font.setFamily("Consolas")
        metrics = QFontMetrics(font)
        widest = 0
        for step in self._steps:
            widest = max(widest, metrics.horizontalAdvance(self._format_step_time(step)))
        if widest == 0:
            widest = metrics.horizontalAdvance("00:00.00 → 00:00.00")
        return widest + 22

    def _update_time_column_width(self) -> None:
        """按最长时间文本重算时间列宽（不再用死值 116px）。"""
        self.table.setColumnWidth(COL_TIME, self._time_column_width())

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
            # 行是重建的，悬停标记要补回去（否则要再动一下鼠标才恢复）
            if not (0 <= self._hover_row < len(self._steps)):
                self._hover_row = -1
            self._set_role(self._hover_row, ROLE_HOVER, True)
        finally:
            self.table.setUpdatesEnabled(True)

        event_count = sum(int(step.event_count) for step in self._steps)
        self.count_label.setText(f"共 {len(self._steps)} 步 · {event_count} 条事件")
        self._update_time_column_width()
        self._update_empty_hint()
        self._update_toolbar()

    def _update_empty_hint(self) -> None:
        """空态引导：列表一行都没有时盖在表格区域上。"""
        self.empty_hint.setVisible(not self._steps)

    def _fill_row(self, row: int, step: Step) -> None:
        values = (
            "",                                  # 复选框由代理绘制
            str(row + 1),
            type_text(step),
            self.describe_step(step),
            self._format_step_time(step),
        )
        for col, text in enumerate(values):
            item = QTableWidgetItem(text)
            if col == COL_INDEX:
                item.setTextAlignment(Qt.AlignRight | Qt.AlignVCenter)
            elif col == COL_TYPE:
                item.setTextAlignment(Qt.AlignCenter)
                item.setToolTip(step.kind_label)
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
        """把「已勾选」标记写到整行（代理按格读取，只写复选框格会让行底色断开）。"""
        for col in range(COLUMN_COUNT):
            item = self.table.item(row, col)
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

    def _update_toolbar(self) -> None:
        """刷新底部批量条：勾选 ≥1 行才显示，并同步每个批量按钮的可用性。"""
        has_steps = bool(self._steps)
        count = self.checked_count
        editing = self._editing_enabled
        self.btn_select_all.setEnabled(editing and has_steps and count < len(self._steps))
        self.btn_invert.setEnabled(editing and has_steps)
        self.btn_clear.setEnabled(editing and count > 0)
        self.kind_combo.setEnabled(editing and has_steps)
        self.btn_select_kind.setEnabled(editing and has_steps)
        self.btn_delete.setEnabled(editing and count > 0)
        self.btn_up.setEnabled(editing and count > 0)
        self.btn_down.setEnabled(editing and count > 0)
        self.btn_split.setEnabled(editing and self._has_multi_checked())
        self.btn_append_record.setEnabled(editing and has_steps)
        self.btn_save.setEnabled(editing and has_steps)
        self.btn_edit_step.setEnabled(editing and has_steps and self.mode_row() >= 0)
        self.btn_insert.setEnabled(editing)

        # 「清除空时间」：勾选里有超阈值空档才可点，悬停 tooltip 顺带预览可清量
        idle = self._idle_gap_preview()
        self.btn_clear_gap.setEnabled(editing and bool(idle))
        self.btn_clear_gap.setToolTip(self._idle_gap_tooltip(idle))
        self._update_footer_hint(editing, count, idle)

        # 批量条只在有勾选时浮出；「拆成单击」只在勾选里含连击时露脸
        self.batch_bar.setVisible(editing and count > 0)
        self.btn_split.setVisible(self._has_multi_checked())
        if count:
            self.selection_label.setText(f"已选 {count} 步")
        self.selection_changed.emit(count)

    def _idle_gap_longest(self) -> int:
        """勾选步骤里最长的一段空档（毫秒），供置灰原因说明用。"""
        checked = sorted(i for i in self._checked if 0 <= i < len(self._steps))
        if not checked or not self._steps:
            return 0
        gaps = ep.step_gaps(self._steps)
        return max((gaps[i] for i in checked), default=0)

    def _update_footer_hint(self, editing: bool, count: int,
                            idle: list[tuple[int, int]]) -> None:
        """底部提示行：平时给操作说明，「清除空时间」置灰时直接说清原因。

        置灰按钮在 Qt 里收不到悬停事件，tooltip 根本弹不出来，所以把
        「为什么不能点」（没有超阈值空档、当前最长才多少）写在常驻提示行
        上，用户不用猜（方案甲，2026-12-29）。
        """
        if editing and count > 0 and not idle:
            longest = self._idle_gap_longest()
            # 文案压在一行内（提示行不换行，超宽会被裁掉尾巴）
            self.footer_hint.setText(
                f"清除空时间：这 {count} 步里没有超过 "
                f"{self._idle_threshold_ms / 1000:g} 秒的空档"
                f"（最长 {longest / 1000:.2f} 秒）· 阈值见 设置")
        else:
            self.footer_hint.setText(self._FOOTER_HINT_DEFAULT)

    def _idle_gap_tooltip(self, idle: list[tuple[int, int]]) -> str:
        """「清除空时间」的悬停预览：有几段可清、共多少秒、清完总时长多少。"""
        threshold_s = self._idle_threshold_ms / 1000
        keep_ms = self._idle_keep_ms
        if not idle:
            return (f"勾选的步骤之间没有超过 {threshold_s:g} 秒的空档，没有可清的死等。\n"
                    f"阈值可在 设置 → 步骤编辑 里调整。")
        total_ms = self._steps[-1].t_end if self._steps else 0
        saved_ms = sum(gap - keep_ms for _i, gap in idle)
        after_ms = max(0, total_ms - saved_ms)
        return (f"把勾选步骤之间 ≥{threshold_s:g} 秒 的空档压到 {keep_ms} 毫秒，"
                f"其余节奏原样保留。\n"
                f"选中的步骤里有 {len(idle)} 段空档，共 {saved_ms / 1000:g} 秒可清；"
                f"清后总时长 {total_ms / 1000:g} 秒 → {after_ms / 1000:g} 秒。\n"
                f"清除后未保存前，重新载入脚本可还原。")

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
        self._delegate.ops_enabled = bool(enabled)
        if not enabled:
            # 录制/回放中不允许出现「框选高亮」，否则看起来像可编辑状态
            self._drag_active = False
            self._clear_table_selection()
        for button in (self.btn_select_all, self.btn_invert,
                       self.btn_clear, self.btn_select_kind, self.kind_combo,
                       self.btn_delete, self.btn_up, self.btn_down,
                       self.btn_split, self.btn_save, self.btn_edit_step,
                       self.btn_insert, self.btn_append_record,
                       self.btn_clear_gap):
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
