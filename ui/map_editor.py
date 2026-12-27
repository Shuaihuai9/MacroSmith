"""映射编辑遮罩（方案三「工作台」第 7 份）：选完窗口**不退出**，直接在遮罩上编辑。

为什么是"遮罩即编辑器"
--------------------
旧做法是「主界面弹编辑弹窗 → 点按钮再弹一次全屏取点遮罩」。取点时主界面在最前面，
用户只能在主界面上点，取到的点当然不在目标窗口里。现在：打开 → 全屏遮罩 →
第一次单击选中目标窗口 → 右侧出现编辑面板，所有编辑都在这一层完成。

交互（方案三）
--------------
* **右侧面板两态**：``list``（映射列表，点一行 → 进编辑）↔ ``form``（编辑 / 新建，
  左上 ``← 返回``）；
* **窗口内右键 → 17 项一层动作菜单**（3 列 × 6 行，无类别、无二级）；
* **选完动作直接进入绑定**（2026-12-27 用户要求，不用再点第二次）：该坐标出
  定位圈 + 气泡「请按下要绑定的按键…」，按键即绑定。快捷键冲突时气泡变红并抖动，
  **焦点不离开**，直到用户换一个键，或点气泡上的 ``×`` 取消这个取点；
* 单击 / 双击绑定完就进列表；带参数的（多击 / 长按 / 拖动 / 滚轮 / 键盘按键 /
  组合键）绑定完再进右侧 ``form`` 细化，``✓ 保存到映射列表``；
* **右键或单击已有的定位圈** → 同一个动作菜单：选别的动作 = 替换原动作和快捷键；
  菜单里另有「取消该取点」直接删掉它；
* 窗口任意处再右键 = 换坐标重开菜单；按住定位圈拖动可微调；空白左键单击取点；
* ``Esc`` 与右键**都不退出遮罩**（编辑期间任何键都可能要录进映射）。

坐标口径（★ 这里是修掉旧 bug 的关键）
--------------------------------------
窗口矩形来自系统，是**物理像素**；Qt 鼠标事件给的是**逻辑坐标**（125% 缩放下
两者差 1.25 倍）。本模块统一在**逻辑坐标**里比较和换算比例：
比例 = (点击点 - 客户区左上角) / 客户区宽高，分子分母同一坐标系，
缩放在两边约掉；存进文件的仍是比例，回放时再按当前客户区换成物理像素。
"""

from __future__ import annotations

import logging
from dataclasses import dataclass, replace
from typing import Callable, Optional

from PySide6.QtCore import (QAbstractAnimation, QEasingCurve, QEvent, QPoint,
                            QPropertyAnimation, QRect, Qt, Signal)
from PySide6.QtGui import (QColor, QFont, QKeyEvent, QMouseEvent, QPainter,
                           QPen)
from PySide6.QtWidgets import (QApplication, QFrame, QGridLayout, QHBoxLayout,
                               QLabel, QLineEdit, QListWidget, QMessageBox,
                               QPushButton, QScrollArea, QStackedWidget,
                               QVBoxLayout, QWidget)

from core import key_map as km
from core import window_scope as ws
from core.hotkey_manager import probe_hotkey
from ui import styles
from ui.key_map_page import action_text, position_text
from ui.settings import HotkeyEdit
from ui.spin_box import NumberField
from ui.window_picker import WindowCaptureOverlay

log = logging.getLogger(__name__)

#: 蒙罩与文字（与外层遮罩保持同一套视觉）
_DIM = QColor(15, 17, 21, 128)
_LABEL_BG = QColor(20, 22, 26, 225)
_TEXT = QColor(255, 255, 255, 240)
#: 已保存映射的定位圈颜色。
#: ★ 2026-12-17 用户反馈"原来的蓝圈太浅看不清"：改成高饱和琥珀色 + 白描边，
#: 在压暗的桌面和浅色窗口上都能一眼看到。
_MARK = QColor(255, 176, 32, 240)
#: 定位圈的白描边
_MARK_BORDER = QColor(255, 255, 255, 240)
#: 面板宽度（逻辑像素）
_PANEL_WIDTH = 360
#: 面板两态
STATE_LIST = "list"
STATE_FORM = "form"


# ---------------------------------------------------------------------------
# 动作菜单
# ---------------------------------------------------------------------------
@dataclass(frozen=True)
class ActionItem:
    """右键菜单里的一项动作（菜单项 = 默认参数，带参数的进表单后还能改）。"""

    label: str
    kind: str
    button: str = ""
    clicks: int = 1
    #: 滚轮格数：正数向上、负数向下（菜单里固定 3 格，表单可改）
    amount: int = 0
    #: 一步就完整的动作（单击 / 双击）：选完当场绑定按键，不进表单
    simple: bool = False

    @property
    def title(self) -> str:
        """``左键双击`` / ``滚轮上滚`` / ``键盘按键``。"""
        if self.kind in (km.KIND_SCROLL, km.KIND_KEY, km.KIND_COMBO):
            return self.label
        return f"{km.BUTTON_LABELS.get(self.button, '')}{self.label}"

    def draft(self, x: float, y: float) -> km.KeyMapping:
        """按这一项的默认值生成一条待编辑映射（触发键留空，等用户绑定）。"""
        return km.KeyMapping(
            key="", kind=self.kind, x=x, y=y, x2=x, y2=y,
            button=self.button or "left", clicks=int(self.clicks),
            amount=int(self.amount or 1),
            duration_ms=500 if self.kind in (km.KIND_HOLD, km.KIND_DRAG) else 60,
        )


def _column(button: str, scroll_label: str, scroll_amount: int) -> tuple[ActionItem, ...]:
    return (
        ActionItem("单击", km.KIND_CLICK, button, 1, simple=True),
        ActionItem("双击", km.KIND_CLICK, button, 2, simple=True),
        ActionItem("多击", km.KIND_CLICK, button, 3),
        ActionItem("长按", km.KIND_HOLD, button),
        ActionItem("拖动", km.KIND_DRAG, button),
        ActionItem(scroll_label, km.KIND_SCROLL, amount=scroll_amount),
    )


#: 17 项动作，3 列（左键 / 右键 / 中键）× 最多 6 行
ACTION_COLUMNS: tuple[tuple[ActionItem, ...], ...] = (
    _column("left", "滚轮上滚", 3),
    _column("right", "滚轮下滚", -3),
    (
        ActionItem("单击", km.KIND_CLICK, "middle", 1, simple=True),
        ActionItem("双击", km.KIND_CLICK, "middle", 2, simple=True),
        ActionItem("多击", km.KIND_CLICK, "middle", 3),
        ActionItem("键盘按键", km.KIND_KEY),
        ActionItem("组合键", km.KIND_COMBO),
    ),
)
COLUMN_CAPTIONS = ("左键", "右键", "中键")
ALL_ACTIONS: tuple[ActionItem, ...] = tuple(
    item for column in ACTION_COLUMNS for item in column)

#: 修饰键 chip：按钮文字 → 修饰键位
_MOD_CHIPS = (("Ctrl", km.MOD_CTRL), ("Alt", km.MOD_ALT),
              ("Shift", km.MOD_SHIFT), ("Win", km.MOD_WIN))

_MODIFIER_KEYS = (Qt.Key_Shift, Qt.Key_Control, Qt.Key_Alt, Qt.Key_Meta,
                  Qt.Key_AltGr, Qt.Key_CapsLock)


class _ActionMenu(QWidget):
    """右键动作菜单：17 项一层平铺（自绘 QWidget——``QMenu`` 做 3 列网格很别扭）。"""

    chosen = Signal(object)
    cancel_clicked = Signal()       # 「取消该取点」
    dismissed = Signal()            # 菜单关掉了但什么都没选（点到了别处）

    def __init__(self, parent: QWidget | None = None) -> None:
        super().__init__(parent, Qt.Popup | Qt.FramelessWindowHint
                         | Qt.NoDropShadowWindowHint)
        self._picked = False
        self.setObjectName("ActionMenu")
        self.setAttribute(Qt.WA_StyledBackground, True)
        self.setStyleSheet(
            f"#ActionMenu {{ background: {styles.CARD}; border: 1px solid {styles.BORDER};"
            " border-radius: 10px; }")
        box = QVBoxLayout(self)
        box.setContentsMargins(10, 8, 10, 10)
        box.setSpacing(6)
        self._title = QLabel("在此坐标插入动作", self)
        self._title.setObjectName("Muted")
        box.addWidget(self._title)
        grid = QGridLayout()
        grid.setSpacing(4)
        for col, column in enumerate(ACTION_COLUMNS):
            caption = QLabel(COLUMN_CAPTIONS[col], self)
            caption.setObjectName("Muted")
            grid.addWidget(caption, 0, col)
            for row, item in enumerate(column, start=1):
                button = QPushButton(item.label, self)
                button.setObjectName("ActionMenuItem")
                button.setCursor(Qt.PointingHandCursor)
                button.setMinimumWidth(96)
                button.setToolTip(item.title)
                button.clicked.connect(
                    lambda _checked=False, chosen=item: self._pick(chosen))
                grid.addWidget(button, row, col)
        box.addLayout(grid)
        self.btn_cancel = QPushButton("取消该取点", self)
        self.btn_cancel.setObjectName("DangerButton")
        self.btn_cancel.setCursor(Qt.PointingHandCursor)
        self.btn_cancel.setToolTip("删掉这个坐标上的映射（点「完成编辑」才写盘）")
        self.btn_cancel.clicked.connect(self._cancel)
        self.btn_cancel.setVisible(False)
        box.addWidget(self.btn_cancel)

    def set_target(self, has_target: bool) -> None:
        """菜单开在已有定位圈上时：标题改成「更换」，并给出「取消该取点」。"""
        self._title.setText("更换这个点的动作" if has_target else "在此坐标插入动作")
        self.btn_cancel.setVisible(bool(has_target))

    @staticmethod
    def actions() -> tuple[ActionItem, ...]:
        return ALL_ACTIONS

    def _cancel(self) -> None:
        self._picked = True
        self.close()
        self.cancel_clicked.emit()

    def _pick(self, item: ActionItem) -> None:
        self._picked = True
        self.close()
        self.chosen.emit(item)

    def hideEvent(self, event) -> None:  # noqa: N802 - Qt 命名
        super().hideEvent(event)
        if not self._picked:
            self.dismissed.emit()
        self._picked = False


class _BindBubble(QFrame):
    """定位圈旁的气泡：``请按下要绑定的按键…`` + ``×``（取消这个取点）。

    快捷键冲突时整框变红并左右抖一下（:meth:`shake`），提示文字换成原因。
    """

    cancel_clicked = Signal()

    def __init__(self, parent: QWidget) -> None:
        super().__init__(parent)
        self.setObjectName("BindBubble")
        self.setAttribute(Qt.WA_StyledBackground, True)
        box = QHBoxLayout(self)
        box.setContentsMargins(10, 6, 4, 4)
        box.setSpacing(6)
        self._text = QLabel("", self)
        box.addWidget(self._text)
        self.btn_cancel = QPushButton("×", self)
        self.btn_cancel.setObjectName("BubbleClose")
        self.btn_cancel.setFixedSize(22, 22)
        self.btn_cancel.setCursor(Qt.PointingHandCursor)
        self.btn_cancel.setToolTip("取消这个取点（不保存）")
        self.btn_cancel.clicked.connect(self.cancel_clicked.emit)
        box.addWidget(self.btn_cancel)
        # 抖动动画只建一次并复用。★ 不能用 DeleteWhenStopped：播完 C++ 对象就被删掉，
        # 下一次冲突再调 stop() 会抛 "Internal C++ object ... already deleted"
        # （2026-12-27 实测：连续按两个重复键必崩，弹窗还被置顶遮罩压住点不到）。
        self._shake_anim = QPropertyAnimation(self, b"pos", self)
        self._shake_anim.setEasingCurve(QEasingCurve.OutQuad)
        #: 抖动开始前的静止位置（连续冲突时从同一处重新抖，不会越抖越偏）
        self._rest = QPoint()
        self.setVisible(False)

    def show_capturing(self, text: str = "请按下要绑定的按键…") -> None:
        self._set_conflict(False)
        self._text.setText(text)
        self._text.setToolTip("")
        self._reshow()

    def show_conflict(self, text: str, detail: str = "") -> None:
        self._set_conflict(True)
        self._text.setText(text)
        self._text.setToolTip(detail or text)
        self._reshow()

    def _reshow(self) -> None:
        """文字变了要按新内容重新量尺寸（否则冲突提示会被旧宽度截断）。"""
        self._text.adjustSize()
        self.adjustSize()
        self.setVisible(True)

    def _set_conflict(self, conflict: bool) -> None:
        self.setProperty("conflict", "true" if conflict else "false")
        style = self.style()
        style.unpolish(self)
        style.polish(self)

    def settle(self, pos: QPoint) -> None:
        """摆到静止位置（重新定位气泡时用）：停掉还在播的抖动，免得抖到一半被挪走。"""
        if self._shake_anim.state() == QAbstractAnimation.Running:
            self._shake_anim.stop()
        self.move(pos)
        self._rest = QPoint(pos)

    def shake(self, amplitude: int = 7, msecs: int = 320) -> None:
        """左右抖一下再回到原位（偏移量随时间衰减）。"""
        anim = self._shake_anim
        if anim.state() == QAbstractAnimation.Running:
            anim.stop()
            self.move(self._rest)      # 上一次还没抖完：先复位再从静止位置重抖
        else:
            self._rest = QPoint(self.pos())
        anim.setDuration(msecs)
        # 同样的关键帧时间点再次 setKeyValueAt 是「替换」不是追加，可以放心复用
        for step, factor in ((0.0, 0.0), (0.15, -1.0), (0.35, 1.0), (0.55, -0.6),
                             (0.75, 0.4), (1.0, 0.0)):
            anim.setKeyValueAt(step, self._rest + QPoint(int(amplitude * factor), 0))
        anim.start()


class ComboEdit(QLineEdit):
    """组合键捕获框：点击后按键，可带 Ctrl / Alt / Shift / Win。

    只读、点击聚焦即捕获。Esc 会被当成普通按键**录入**（2026-12-17 用户要求
    Esc 可以作为映射键），但不会退出编辑器、也不动焦点。基键换算复用
    :meth:`ui.settings.HotkeyEdit._token_from_event`，不另建一张 Qt 键名表。
    """

    def __init__(self, combo: str = "", parent: QWidget | None = None) -> None:
        super().__init__(parent)
        self.setReadOnly(True)
        self.setAlignment(Qt.AlignCenter)
        self.setPlaceholderText("点击后按键")
        self.setMinimumWidth(130)
        self.setToolTip("点击此框后按下想用的按键，可以带 Ctrl / Alt / Shift / Win。\n"
                        "Esc 可以作为映射键（按 Esc 不会退出编辑器）；Win 不能单独作为映射键。")
        self._combo = km.normalize_combo(combo)
        self._show()

    def combo(self) -> str:
        return self._combo

    def set_combo(self, combo: str) -> None:
        self._combo = km.normalize_combo(combo)
        self._show()

    def _show(self) -> None:
        self.setText(km.combo_display(self._combo) if self._combo else "")

    def keyPressEvent(self, event: QKeyEvent) -> None:  # noqa: N802
        if event.key() == Qt.Key_Escape:
            # Esc 现在可以当映射键：录入 "escape"，但不会退出编辑器（外面那层
            # 遮罩也不退出）。注意它只对"映射"生效，功能热键永远碰不到它。
            self.set_combo("escape")
            self.clearFocus()
            event.accept()
            return
        if event.key() == Qt.Key_unknown:
            event.accept()
            return
        if event.key() in _MODIFIER_KEYS:
            event.accept()
            return
        base = HotkeyEdit._token_from_event(event)
        if not base or not probe_hotkey(base):
            event.accept()
            return
        self.set_combo(km.combo_from_parts(_modifier_mask(event), base))
        self.clearFocus()
        event.accept()


def _modifier_mask(event: QKeyEvent) -> int:
    """Qt 修饰键 → :mod:`core.key_map` 的修饰键位掩码。"""
    mask = 0
    mods = event.modifiers()
    if mods & Qt.ControlModifier:
        mask |= km.MOD_CTRL
    if mods & Qt.AltModifier:
        mask |= km.MOD_ALT
    if mods & Qt.ShiftModifier:
        mask |= km.MOD_SHIFT
    if mods & Qt.MetaModifier:
        mask |= km.MOD_WIN
    return mask


class MapEditorOverlay(WindowCaptureOverlay):
    """全屏映射编辑器（继承窗口捕获遮罩的"指哪打哪"选窗口）。

    参数
    ----
    target:
        已绑定的窗口；``None``（或窗口已不在）时先进入捕获状态，单击选窗口。
    mappings:
        当前映射（工作副本，编辑过程不会动调用方的列表）。
    hotkeys / labels:
        全局热键 ``{动作名: token}`` 与中文名，用来在绑定时提示冲突。
    name:
        这份映射的用户自定义名称（可留空，留空时列表回落到窗口标题）。
    validator:
        ``fn(WindowRef, list[KeyMapping], str) -> str``，点「完成编辑」时调用；
        返回空串表示已保存可关闭，非空串作为错误显示在面板上（不关闭）。
    focus_index:
        打开后直接进到第几条映射的编辑表单（-1 = 停在列表）。
    """

    def __init__(self,
                 parent: QWidget | None = None,
                 target: Optional[ws.WindowRef] = None,
                 mappings: Optional[list[km.KeyMapping]] = None,
                 hotkeys: Optional[dict[str, str]] = None,
                 labels: Optional[dict[str, str]] = None,
                 name: str = "",
                 validator: Optional[Callable[[ws.WindowRef, list[km.KeyMapping], str], str]] = None,
                 focus_index: int = -1) -> None:
        super().__init__(parent)
        self.setWindowTitle("按键映射")
        self._target: Optional[ws.WindowRef] = None
        self._info: Optional[ws.WindowInfo] = None
        self._validator = validator
        self._hotkeys = dict(hotkeys or {})
        self._labels = dict(labels or {})
        self._mappings: list[km.KeyMapping] = [
            km.KeyMapping.from_dict(m.to_dict()) for m in (mappings or [])
            if isinstance(m, km.KeyMapping)
        ]
        #: 初始名称（与当前输入框比对，判断"只改了名字"也算未保存改动）
        self._initial_name = km.clean_map_name(name)
        self._edit_mode = False
        self._pick_mode: Optional[str] = None
        #: 表单正在编辑的那一条在列表里的下标（``None`` = 新建）
        self._selected: Optional[int] = None
        #: 正在编辑的映射（新建时还不在列表里）
        self._pending: Optional[km.KeyMapping] = None
        #: 表单里是新建（True）还是编辑列表里已有的一条
        self._pending_new = True
        #: 右键落点（窗口内比例）与遮罩内坐标
        self._menu_point: Optional[tuple[float, float]] = None
        self._menu_local: Optional[QPoint] = None
        #: 正在拖动第几条映射（``None`` = 没在拖；拖的是待编辑的圈时为 -1）
        self._drag_index: Optional[int] = None
        #: 拖着哪个把手：``start`` = 整体移动，``end`` = 只改拖动终点
        self._drag_part = "start"
        self._cursor_local: Optional[QPoint] = None
        #: 按下定位圈的位置与「是否已经拖动过」（区分单击与拖动）
        self._press_local: Optional[QPoint] = None
        self._drag_moved = False
        #: 正在捕获哪一种按键：``""`` / ``trigger`` / ``send`` / ``combo_base``
        self._capture = ""
        self._send_key = ""
        self._combo_base = ""
        #: 右键 / 单击已有定位圈后：被换掉的那一条 ``(原下标, 映射)``。
        #: 新动作绑定成功才真正丢弃它；取消则原样放回去。
        self._replaced: Optional[tuple[int, km.KeyMapping]] = None
        #: 选中的动作是否一步就完整（单击 / 双击）：绑定完直接进列表，不进表单
        self._pending_simple = True
        #: 完成编辑后由主窗口取走的映射；未保存时为 ``None``
        #: ★ 不能叫 ``result``：QDialog 自己有 result() 方法，覆盖掉会出怪问题。
        self.result_mappings: Optional[list[km.KeyMapping]] = None
        #: 完成编辑后由主窗口取走的映射名称
        self.result_name: str = ""

        self._initial_signature = self._signature()
        self._build_panel()
        self._panel.setVisible(False)
        self._menu = _ActionMenu(self)
        self._menu.chosen.connect(self._choose_action)
        self._menu.cancel_clicked.connect(self._remove_target)
        self._menu.dismissed.connect(self._cancel_pending)
        self._bubble = _BindBubble(self)
        self._bubble.cancel_clicked.connect(self._cancel_pending)
        # 绑定按键期间，按键事件无论落在哪个子控件上都先交给遮罩（焦点不移开）
        QApplication.instance().installEventFilter(self)

        if target is not None:
            info = ws.resolve(target)
            if info is not None:
                self._target, self._info = target, info
                self._enter_edit_mode()
                if 0 <= int(focus_index) < len(self._mappings):
                    self.edit_mapping(int(focus_index))

    # ==================================================================
    # 面板
    # ==================================================================
    def _build_panel(self) -> None:
        panel = QWidget(self)
        panel.setObjectName("MapEditorPanel")
        panel.setAttribute(Qt.WA_StyledBackground, True)
        panel.setStyleSheet(
            f"#MapEditorPanel {{ background: {styles.CARD}; border: 1px solid {styles.BORDER};"
            " border-radius: 10px; }")
        panel.setFixedWidth(_PANEL_WIDTH)
        self._panel = panel

        box = QVBoxLayout(panel)
        box.setContentsMargins(0, 0, 0, 0)
        box.setSpacing(0)
        self._stack = QStackedWidget(panel)
        box.addWidget(self._stack, 1)

        # 两个状态共用的提示 / 错误区
        messages = QVBoxLayout()
        messages.setContentsMargins(12, 4, 12, 6)
        messages.setSpacing(4)
        self._lbl_hint = QLabel("", panel)
        self._lbl_hint.setObjectName("Hint")
        self._lbl_hint.setWordWrap(True)
        messages.addWidget(self._lbl_hint)
        self._lbl_error = QLabel("", panel)
        self._lbl_error.setWordWrap(True)
        self._lbl_error.setStyleSheet(f"color: {styles.DANGER};")
        self._lbl_error.setVisible(False)
        messages.addWidget(self._lbl_error)
        box.addLayout(messages)

        self._foot = QStackedWidget(panel)
        box.addWidget(self._foot)

        self._build_list_page()
        self._build_form_page()

        # 面板里的按钮一律不做"默认按钮"：遮罩里按回车是取点/什么都不做，
        # 绝不能变成"回车 = 点了某个按钮"（QDialog 里 autoDefault 默认是 True）。
        for button in panel.findChildren(QPushButton):
            button.setAutoDefault(False)
            button.setDefault(False)

    # ---- 状态一：映射列表 ----
    def _build_list_page(self) -> None:
        page = QWidget(self._panel)
        layout = QVBoxLayout(page)
        layout.setContentsMargins(12, 10, 12, 8)
        layout.setSpacing(8)
        self._list_page = page

        head = QHBoxLayout()
        head.setSpacing(8)
        title = QLabel("映射列表", page)
        title.setObjectName("CardTitle")
        head.addWidget(title)
        self._lbl_count = QLabel("", page)
        self._lbl_count.setObjectName("Hint")
        head.addWidget(self._lbl_count)
        head.addStretch(1)
        self._btn_repick = QPushButton("重新选择窗口", page)
        self._btn_repick.setObjectName("GhostButton")
        self._btn_repick.setCursor(Qt.PointingHandCursor)
        self._btn_repick.setToolTip("回到「指哪打哪」状态：单击另一个窗口继续编辑当前列表")
        self._btn_repick.clicked.connect(self._start_repick)
        head.addWidget(self._btn_repick)
        layout.addLayout(head)

        self._lbl_window = QLabel("", page)
        self._lbl_window.setObjectName("Muted")
        self._lbl_window.setWordWrap(True)
        layout.addWidget(self._lbl_window)

        name_row = QHBoxLayout()
        name_row.setSpacing(6)
        name_caption = QLabel("名称", page)
        name_caption.setObjectName("FormLabel")
        name_caption.setFixedWidth(44)
        name_row.addWidget(name_caption)
        self._edit_name = QLineEdit(page)
        self._edit_name.setMaxLength(km.MAX_NAME_LEN)
        self._edit_name.setPlaceholderText("给这份映射起个名字（可留空）")
        self._edit_name.setToolTip("名字只用于「按键映射」页左侧列表的显示；"
                                   "文件仍按窗口（进程名-类名）保存，一个窗口一份。")
        self._edit_name.setText(self._initial_name)
        name_row.addWidget(self._edit_name, 1)
        layout.addLayout(name_row)

        self._list = QListWidget(page)
        self._list.setMinimumHeight(120)
        self._list.itemClicked.connect(lambda item: self.edit_mapping(self._list.row(item)))
        layout.addWidget(self._list, 1)

        tip = QLabel("点一行进入编辑；或到窗口里右键某个坐标，插入新动作。", page)
        tip.setObjectName("Muted")
        tip.setWordWrap(True)
        layout.addWidget(tip)

        foot = QWidget(self._panel)
        foot_row = QHBoxLayout(foot)
        foot_row.setContentsMargins(12, 0, 12, 10)
        foot_row.setSpacing(6)
        self._btn_new = QPushButton("＋ 新建映射", foot)
        self._btn_new.setObjectName("SecondaryButton")
        self._btn_new.setToolTip("在目标窗口正中打开动作菜单；也可以直接在窗口里右键")
        self._btn_new.clicked.connect(self._new_at_center)
        self._btn_finish = QPushButton("✓ 完成编辑", foot)
        self._btn_finish.setObjectName("PrimaryButton")
        self._btn_finish.clicked.connect(self._on_finish)
        self._btn_exit = QPushButton("退出编辑", foot)
        self._btn_exit.setObjectName("SecondaryButton")
        self._btn_exit.clicked.connect(self._on_exit)
        for button in (self._btn_new, self._btn_finish, self._btn_exit):
            button.setCursor(Qt.PointingHandCursor)
            foot_row.addWidget(button, 1)
        self._foot.addWidget(foot)
        self._stack.addWidget(page)

    # ---- 状态二：编辑 / 新建表单 ----
    def _build_form_page(self) -> None:
        page = QWidget(self._panel)
        layout = QVBoxLayout(page)
        layout.setContentsMargins(0, 0, 0, 0)
        layout.setSpacing(0)
        self._form_page = page

        head = QHBoxLayout()
        head.setContentsMargins(10, 8, 12, 8)
        head.setSpacing(8)
        self._btn_back = QPushButton("← 返回", page)
        self._btn_back.setObjectName("BackButton")
        self._btn_back.setCursor(Qt.PointingHandCursor)
        self._btn_back.clicked.connect(self._back_to_list)
        head.addWidget(self._btn_back)
        self._lbl_form_title = QLabel("", page)
        self._lbl_form_title.setObjectName("SectionTitle")
        head.addWidget(self._lbl_form_title, 1)
        layout.addLayout(head)

        scroll = QScrollArea(page)
        scroll.setWidgetResizable(True)
        scroll.setFrameShape(QFrame.NoFrame)
        body = QWidget(scroll)
        form = QVBoxLayout(body)
        form.setContentsMargins(12, 4, 12, 8)
        form.setSpacing(10)
        self._rows: dict[str, QWidget] = {}

        form.addWidget(self._group_title("动作", body))
        self._lbl_action = self._label(body, "")
        form.addWidget(self._row("动作", self._lbl_action, body, "action"))
        self._lbl_button = self._label(body, "")
        form.addWidget(self._row("鼠标键", self._lbl_button, body, "button"))
        self._spin_clicks = NumberField(km.MIN_CLICKS, km.MAX_CLICKS, 3, body)
        self._spin_clicks.setFixedWidth(96)
        form.addWidget(self._row("次数", self._with_unit(self._spin_clicks, "次", body),
                                 body, "clicks"))
        self._spin_seconds = NumberField(0.05, km.MAX_DURATION_MS / 1000.0, 0.5,
                                         body, decimals=2, step=0.1)
        self._spin_seconds.setFixedWidth(96)
        form.addWidget(self._row("时长", self._with_unit(self._spin_seconds, "秒", body),
                                 body, "seconds"))
        self._spin_scroll = NumberField(1, km.MAX_SCROLL, 3, body)
        self._spin_scroll.setFixedWidth(96)
        form.addWidget(self._row("格数", self._with_unit(self._spin_scroll, "格", body),
                                 body, "scroll"))
        self._btn_send_key = QPushButton("点击后按键", body)
        self._btn_send_key.setObjectName("SecondaryButton")
        self._btn_send_key.setCursor(Qt.PointingHandCursor)
        self._btn_send_key.setToolTip("按下要发送给目标窗口的按键（可以带 Ctrl / Alt / Shift）")
        self._btn_send_key.clicked.connect(lambda: self._start_capture("send"))
        form.addWidget(self._row("发送按键", self._btn_send_key, body, "send"))
        self._chips: dict[str, QPushButton] = {}
        chips = QHBoxLayout()
        chips.setSpacing(4)
        for text, _bit in _MOD_CHIPS:
            chip = QPushButton(text, body)
            chip.setObjectName("ModChip")
            chip.setCheckable(True)
            chip.setCursor(Qt.PointingHandCursor)
            chips.addWidget(chip)
            self._chips[text] = chip
        chips.addStretch(1)
        chips_box = QWidget(body)
        chips_box.setLayout(chips)
        form.addWidget(self._row("修饰键", chips_box, body, "mods"))
        self._btn_combo_base = QPushButton("点击后按键", body)
        self._btn_combo_base.setObjectName("SecondaryButton")
        self._btn_combo_base.setCursor(Qt.PointingHandCursor)
        self._btn_combo_base.clicked.connect(lambda: self._start_capture("combo_base"))
        form.addWidget(self._row("主键", self._btn_combo_base, body, "combo_base"))
        form.addStretch(1)

        form.addWidget(self._group_title("快捷键", body))
        self._edit_key = ComboEdit("", body)
        form.addWidget(self._row("触发键", self._edit_key, body, "key"))

        form.addWidget(self._group_title("坐标（窗口内比例）", body, "pos_title"))
        point = QHBoxLayout()
        point.setSpacing(6)
        self._lbl_point = QLabel("未设置", body)
        self._lbl_point.setObjectName("InspectorMono")
        self._lbl_point.setMinimumWidth(120)
        point.addWidget(self._lbl_point, 1)
        self._btn_pick = QPushButton("取点", body)
        self._btn_pick.setObjectName("SecondaryButton")
        self._btn_pick.setCursor(Qt.PointingHandCursor)
        self._btn_pick.clicked.connect(lambda: self._arm_pick("start"))
        point.addWidget(self._btn_pick)
        point_box = QWidget(body)
        point_box.setLayout(point)
        form.addWidget(self._row("坐标", point_box, body, "pos"))
        end = QHBoxLayout()
        end.setSpacing(6)
        self._lbl_end = QLabel("未设置", body)
        self._lbl_end.setObjectName("InspectorMono")
        self._lbl_end.setMinimumWidth(120)
        end.addWidget(self._lbl_end, 1)
        self._btn_pick_end = QPushButton("取终点", body)
        self._btn_pick_end.setObjectName("SecondaryButton")
        self._btn_pick_end.setCursor(Qt.PointingHandCursor)
        self._btn_pick_end.clicked.connect(lambda: self._arm_pick("end"))
        end.addWidget(self._btn_pick_end)
        end_box = QWidget(body)
        end_box.setLayout(end)
        form.addWidget(self._row("终点", end_box, body, "end"))
        tip = QLabel("也可以直接拖动窗口里的定位圈微调位置。", body)
        tip.setObjectName("Muted")
        tip.setWordWrap(True)
        form.addWidget(self._row("", tip, body, "pos_tip"))

        self._edit_note = QLineEdit(body)
        self._edit_note.setMaxLength(km.MAX_NOTE_LEN)
        self._edit_note.setPlaceholderText("备注（可留空）")
        form.addWidget(self._row("备注", self._edit_note, body, "note"))
        form.addStretch(1)

        scroll.setWidget(body)
        layout.addWidget(scroll, 1)
        self._stack.addWidget(page)

        foot = QWidget(self._panel)
        foot_row = QHBoxLayout(foot)
        foot_row.setContentsMargins(12, 0, 12, 10)
        foot_row.setSpacing(6)
        self._btn_save = QPushButton("✓ 保存到映射列表", foot)
        self._btn_save.setObjectName("PrimaryButton")
        self._btn_save.setCursor(Qt.PointingHandCursor)
        self._btn_save.clicked.connect(self._save_form)
        self._btn_cancel = QPushButton("取消", foot)
        self._btn_cancel.setObjectName("SecondaryButton")
        self._btn_cancel.setCursor(Qt.PointingHandCursor)
        self._btn_cancel.clicked.connect(self._back_to_list)
        self._btn_delete = QPushButton("删除", foot)
        self._btn_delete.setObjectName("DangerButton")
        self._btn_delete.setCursor(Qt.PointingHandCursor)
        self._btn_delete.clicked.connect(self._delete_form)
        foot_row.addWidget(self._btn_save, 1)
        foot_row.addWidget(self._btn_cancel)
        foot_row.addWidget(self._btn_delete)
        self._foot.addWidget(foot)
        self._form_foot = foot

    def _group_title(self, text: str, parent: QWidget, key: str = "") -> QLabel:
        title = QLabel(text, parent)
        title.setObjectName("SectionTitle")
        if key:
            self._rows[key] = title
        return title

    @staticmethod
    def _label(parent: QWidget, text: str) -> QLabel:
        label = QLabel(text, parent)
        label.setObjectName("InspectorMono")
        return label

    def _row(self, caption: str, field: QWidget, parent: QWidget, key: str) -> QWidget:
        row = QHBoxLayout()
        row.setSpacing(8)
        label = QLabel(caption, parent)
        label.setObjectName("FormLabel")
        label.setFixedWidth(52)
        label.setAlignment(Qt.AlignRight | Qt.AlignTop)
        label.setContentsMargins(0, 6, 0, 0)
        row.addWidget(label)
        row.addWidget(field, 1)
        box = QWidget(parent)
        box.setLayout(row)
        self._rows[key] = box
        return box

    @staticmethod
    def _with_unit(field: QWidget, unit: str, parent: QWidget) -> QWidget:
        row = QHBoxLayout()
        row.setContentsMargins(0, 0, 0, 0)
        row.setSpacing(6)
        row.addWidget(field)
        unit_label = QLabel(unit, parent)
        unit_label.setObjectName("FormLabel")
        row.addWidget(unit_label)
        row.addStretch(1)
        box = QWidget(parent)
        box.setLayout(row)
        return box

    def _show_state(self, state: str) -> None:
        self._stack.setCurrentWidget(self._list_page if state == STATE_LIST
                                     else self._form_page)
        self._foot.setCurrentIndex(0 if state == STATE_LIST else 1)
        if state == STATE_LIST:
            self._pick_mode = None

    @property
    def state(self) -> str:
        """面板当前状态：:data:`STATE_LIST` / :data:`STATE_FORM`。"""
        return STATE_FORM if self._stack.currentWidget() is self._form_page else STATE_LIST

    # ==================================================================
    # 进入 / 退出编辑
    # ==================================================================
    def _enter_edit_mode(self) -> None:
        self._edit_mode = True
        self._drag_index = None
        self._pending = None
        self._selected = None
        self._menu.close()
        self._cancel_pending()
        self._menu_point = self._menu_local = None
        self._capture = ""
        self._bubble.setVisible(False)
        self._panel.setVisible(True)
        self._show_state(STATE_LIST)
        self._place_panel()
        self._panel.raise_()
        self.setFocusPolicy(Qt.StrongFocus)
        self.setFocus()
        self._lbl_window.setText(self._target.describe() if self._target else "")
        self._set_hint("在窗口里右键选一个动作，选完直接按要绑定的键；"
                       "带参数的动作绑定后再到右侧面板细化。")
        self._refresh_list()
        self.update()

    def _place_panel(self) -> None:
        """把面板摆在目标窗口旁边，摆不下就压到窗口上（仍可编辑）。"""
        self._panel.adjustSize()
        height = min(max(420, self._panel.sizeHint().height()),
                     max(200, self.height() - 40))
        self._panel.resize(_PANEL_WIDTH, height)
        rect = self._client_logical()
        x = 16
        if rect is not None:
            if rect.left() >= _PANEL_WIDTH + 32:
                x = rect.left() - _PANEL_WIDTH - 16
            elif rect.right() + _PANEL_WIDTH + 32 <= self.width():
                x = rect.right() + 16
            else:
                x = 16
            y = max(16, min(rect.top(), self.height() - height - 16))
        else:
            y = (self.height() - height) // 2
        self._panel.move(max(0, x), max(0, y))

    def resizeEvent(self, event) -> None:  # noqa: N802
        super().resizeEvent(event)
        if self._edit_mode:
            self._place_panel()
            self._place_bubble()

    def done(self, result: int) -> None:  # noqa: N802 - Qt 命名
        self._menu.close()
        app = QApplication.instance()
        if app is not None:
            app.removeEventFilter(self)
        self._capture = ""
        super().done(result)

    def eventFilter(self, watched, event) -> bool:  # noqa: N802 - Qt 命名
        """绑定快捷键期间接管本遮罩内的全部按键事件。

        气泡 / 面板上的按钮被点到时会抢走键盘焦点；不走应用级过滤器的话，
        用户按下的键会被那个按钮吃掉，看起来像「按了没反应」。
        """
        if self._capture == "trigger" and event.type() in (QEvent.KeyPress,
                                                           QEvent.KeyRelease):
            widget = watched if isinstance(watched, QWidget) else None
            inside = widget is not None and (widget is self or widget.window() is self)
            if inside:
                if event.type() == QEvent.KeyPress:
                    self.capture_key(event)
                return True
        return super().eventFilter(watched, event)

    def _cancel_pending(self, * _args) -> None:
        """放弃当前这个还没绑好的取点（气泡上的 ``×``、菜单点空、``← 返回`` 都走这里）。

        如果它是在替换一条已有映射，把原来那条原样放回去。
        """
        self._capture = ""
        self._pending = None
        self._menu_point = None
        if self._replaced is not None:
            index, old = self._replaced
            self._replaced = None
            self._mappings.insert(min(index, len(self._mappings)), old)
            self._refresh_list()
        if hasattr(self, "_bubble"):
            self._bubble.setVisible(False)
        self.update()

    def _remove_target(self) -> None:
        """动作菜单里的「取消该取点」：删掉右键 / 单击的那一条已有映射。"""
        self._pending = None
        self._menu_point = None
        self._capture = ""
        self._replaced = None
        self._bubble.setVisible(False)
        self._refresh_list()
        self._set_hint("已取消该取点（点「完成编辑」才写盘）。")
        self.setFocus()
        self.update()

    def _on_exit(self) -> None:
        if self._dirty():
            # 不用 QMessageBox.question：它的标准按钮在没装 Qt 翻译时是
            # 英文 Yes / No（用户截图里就是这个）。这里手写中文按钮，
            # 打包后翻译文件缺失也不会变回英文。
            box = QMessageBox(self)
            box.setWindowTitle("按键映射")
            box.setIcon(QMessageBox.Question)
            box.setText("有还没保存的改动，确定退出编辑吗？")
            box.setInformativeText("点「退出编辑」会丢弃本次修改。")
            quit_btn = box.addButton("退出编辑", QMessageBox.DestructiveRole)
            keep_btn = box.addButton("继续编辑", QMessageBox.RejectRole)
            box.setDefaultButton(keep_btn)
            box.exec()
            if box.clickedButton() is not quit_btn:
                return
        self.reject()

    def _start_repick(self) -> None:
        """回到"指哪打哪"：隐藏面板，下一次单击重新选窗口（列表先保留）。"""
        self._menu.close()
        self._cancel_pending()
        self._edit_mode = False
        self._panel.setVisible(False)
        self._bubble.setVisible(False)
        self._info = None
        self._hover = None
        self._cursor_local = None
        # 窗口可能在遮罩打开期间关掉/新开，重新枚举一次候选
        self._reload_candidates()
        self.update()

    def _on_finish(self) -> None:
        if self._target is None:
            self._set_error("请先在遮罩上点击选择一个目标窗口。")
            return
        if self._pending is not None:
            self._set_error("还有一条新映射没绑定按键：直接按下要绑定的键，"
                            "或点气泡上的 × 取消它。")
            return
        name = km.clean_map_name(self._edit_name.text())
        for mapping in self._mappings:
            error = mapping.validate()
            if error:
                self._set_error(f"「{mapping.display_key or '未命名'}」不合法：{error}")
                return
        if self._validator is not None:
            error = self._validator(self._target, list(self._mappings), name)
            if error:
                self._set_error(error)
                return
        self.result_mappings = list(self._mappings)
        self.result_name = name
        self.accept()

    # ==================================================================
    # 动作菜单 → 新建映射
    # ==================================================================
    def menu_actions(self) -> tuple[ActionItem, ...]:
        """右键菜单的全部动作项（17 项）。"""
        return ALL_ACTIONS

    def open_menu(self, local_point: QPoint) -> bool:
        """在遮罩内坐标 ``local_point`` 处打开动作菜单（窗口外不打开）。"""
        if not self._edit_mode:
            return False
        ratio = self._ratio_at(local_point)
        if ratio is None:
            self._set_error("这个位置在目标窗口外面，请点在窗口里面。")
            return False
        self._set_error("")
        if self.state == STATE_FORM and self._pending is not None \
                and self._pending.needs_mouse:
            # 表单开着时右键 = 给正在编辑的这一条换坐标（菜单不选也不丢表单）
            self._menu.close()
            self._pending.x, self._pending.y = ratio
            if self._pending.kind == km.KIND_DRAG:
                self._pending.x2, self._pending.y2 = ratio
            self._menu_point = ratio
            self._menu_local = QPoint(local_point)
            self._menu.set_target(False)
        else:
            self._menu.close()
            self._cancel_pending()
            hit = self._hit_handle(local_point)
            target = hit[0] if hit is not None and hit[0] >= 0 else None
            if target is not None:
                # 开在已有定位圈上：先把它从列表里拿出来，选了动作就是「替换」，
                # 不选（点别处）则原样放回去（见 _cancel_pending）
                self._replaced = (target, self._mappings.pop(target))
                self._menu_point = (self._replaced[1].x, self._replaced[1].y)
                self._refresh_list()
            else:
                self._menu_point = ratio
            self._menu_local = QPoint(local_point)
            self._menu.set_target(target is not None)
        self._bubble.setVisible(False)
        self._capture = ""
        top_left = self.mapToGlobal(local_point)
        self._menu.adjustSize()
        x = top_left.x() + 14
        y = top_left.y() + 12
        screen = self.screen().availableGeometry()
        if x + self._menu.width() > screen.right() - 8:
            x = top_left.x() - self._menu.width() - 14
        if y + self._menu.height() > screen.bottom() - 8:
            y = top_left.y() - self._menu.height() - 12
        self._menu.move(max(screen.left() + 8, x), max(screen.top() + 8, y))
        self._menu.show()
        self.update()
        return True

    def _new_at_center(self) -> None:
        """列表页的「＋ 新建映射」：在目标窗口正中打开动作菜单。"""
        rect = self._client_logical()
        if rect is None:
            self._set_error("目标窗口找不到了，请先「重新选择窗口」。")
            return
        center = rect.center() - self.geometry().topLeft()
        self.open_menu(QPoint(center.x(), center.y()))

    def choose_action(self, item: ActionItem) -> Optional[km.KeyMapping]:
        """选中菜单里的一项（测试也可直接调用，不必真的弹出菜单）。

        选完**直接进入绑定按键**：该坐标出定位圈 + 气泡，按下要绑定的键即完成；
        单击 / 双击当场进列表，带参数的动作绑定后再进右侧表单。
        """
        if self._menu_point is None:
            return None
        draft = item.draft(self._menu_point[0], self._menu_point[1])
        self._pending = draft
        self._pending_simple = bool(item.simple)
        self._selected = None
        self._show_state(STATE_LIST)
        self._bubble.show_capturing()
        self._place_bubble()
        self._set_hint(f"已选「{item.title}」：现在直接按下要绑定的按键"
                       "（不想绑了就点气泡上的 ×）。")
        self._start_capture("trigger")
        self.update()
        return draft

    def _choose_action(self, item: ActionItem) -> None:
        self.choose_action(item)

    # ==================================================================
    # 捕获按键（触发键 / 发送按键 / 组合键主键）
    # ==================================================================
    def _start_capture(self, what: str) -> None:
        self._capture = what
        self.setFocusPolicy(Qt.StrongFocus)
        self.setFocus()
        if what == "trigger":
            self._bubble.show_capturing()
        elif what == "send":
            self._btn_send_key.setText("请按下按键…")
        elif what == "combo_base":
            self._btn_combo_base.setText("请按下按键…")
        self._set_hint("请按下要绑定的按键…（Esc 也可以当按键；纯修饰键会被忽略）"
                       if what == "trigger" else
                       "请按下要发送给目标窗口的按键…（Esc 也可以当按键）")
        self.setFocus()

    def capture_key(self, event: QKeyEvent) -> str:
        """处理一次捕获到的按键；返回错误说明（空串 = 已录入）。"""
        key = event.key()
        if key == Qt.Key_unknown or key in _MODIFIER_KEYS:
            return ""
        base = "escape" if key == Qt.Key_Escape else HotkeyEdit._token_from_event(event)
        if not base or not probe_hotkey(base):
            error = "无法识别这个按键，请换一个。"
            if self._capture == "trigger":
                self._reject_trigger(error, error)
            return error
        combo = km.combo_from_parts(_modifier_mask(event), base)
        what = self._capture
        if what != "trigger":
            # 绑定失败时 trigger 保持捕获态，等用户换一个键
            self._capture = ""
        if what == "trigger":
            return self._bind_trigger(combo)
        if what == "send":
            self._send_key = combo
            self._btn_send_key.setText(km.combo_display(combo) or "点击后按键")
        elif what == "combo_base":
            self._combo_base = base
            self._btn_combo_base.setText(km.combo_display(base) or "点击后按键")
        self._set_hint("")
        return ""

    def _trigger_error(self, mapping: km.KeyMapping) -> tuple[str, str]:
        """只检查触发键本身：合法、不撞全局热键、不与列表里的重复。

        返回 ``(完整说明, 气泡上的短句)``；没有问题时两者都是空串。
        带参数的动作此时还没填参数，所以这里不跑整条的 ``validate()``。
        """
        probe = km.KeyMapping(key=mapping.key)
        error = probe.validate()
        if error:
            return f"这个键不能用：{error}", "这个键不能用，请换一个"
        name = mapping.display_key or "未命名"
        conflict = self._conflict(mapping)
        if conflict:
            full = (f"{name} 已被「{self._labels.get(conflict, conflict)}」"
                    "占用：功能热键优先，映射永远不会触发。请换一个键，"
                    "或先到设置页改掉那个热键。")
            return full, f"{name} 已被功能热键占用，请换一个键"
        for existing in self._mappings:
            if existing.key == mapping.key:
                return (f"{name} 已有一条映射，请换一个键。",
                        f"{name} 已经映射过了，请换一个键")
        return "", ""

    def _reject_trigger(self, full: str, short: str) -> None:
        """绑定失败：气泡变红抖动、面板写明原因，焦点留在遮罩上等下一个按键。"""
        self._bubble.show_conflict(short, full)
        self._place_bubble()
        self._bubble.shake()
        self._set_error(full)
        self.setFocus()
        self.update()

    def _bind_trigger(self, combo: str) -> str:
        """选完动作后按下按键：通过检查就落下来，失败则留在捕获态等下一次按键。"""
        if self._pending is None:
            self._capture = ""
            return ""
        draft = replace(self._pending, key=combo)
        full, _short = self._trigger_error(draft)
        if full:
            self._reject_trigger(full, _short)
            return full
        self._capture = ""
        self._pending = None
        self._menu_point = None
        self._bubble.setVisible(False)
        self._set_error("")
        if self._pending_simple:
            # 一步就完整：直接进列表
            self._replaced = None
            self._mappings.append(draft)
            self._mappings.sort(key=lambda m: m.key)
            self._refresh_list()
            self._set_hint(f"已加入：{draft.display_key}（{draft.display_kind}）。"
                           "继续添加，或点「完成编辑」保存。")
        else:
            # 带参数：按键已绑定，接着到表单里调参数（返回 = 放弃，原映射放回）
            self._pending = draft
            self._pending_new = True
            self._fill_form(draft, new=True)
            self._show_state(STATE_FORM)
            self._set_hint(f"已绑定 {draft.display_key}：确认参数后点「保存到映射列表」。")
        self.update()
        return ""

    def _check(self, mapping: km.KeyMapping, exclude: Optional[int]) -> str:
        """一条映射加入列表前的全部检查：合法 → 不撞全局热键 → 不与列表里的重复。"""
        error = mapping.validate()
        if error:
            return f"「{mapping.display_key or '未命名'}」不合法：{error}"
        conflict = self._conflict(mapping)
        if conflict:
            return (f"{mapping.display_key} 已被「{self._labels.get(conflict, conflict)}」"
                    "占用：功能热键优先，映射永远不会触发。请换一个键，"
                    "或先到设置页改掉那个热键。")
        for index, existing in enumerate(self._mappings):
            if existing.key == mapping.key and index != exclude:
                return (f"{mapping.display_key} 已有一条映射，"
                        "请先在列表里点它修改，或删除后再加。")
        return ""

    def _conflict(self, mapping: km.KeyMapping) -> str:
        base = mapping.base
        for action, token in self._hotkeys.items():
            if km._normalize_base(str(token or "")) == base:  # noqa: SLF001
                return action
        return ""

    # ==================================================================
    # 表单
    # ==================================================================
    def _fill_form(self, draft: km.KeyMapping, new: bool) -> None:
        self._pending = draft
        kind = draft.kind
        self._lbl_form_title.setText(
            ("新映射 · " if new else "编辑映射 · ")
            + (draft.display_key if not new else self._pending_title()))
        self._lbl_action.setText(draft.display_kind)
        self._lbl_button.setText(
            km.BUTTON_LABELS.get(draft.button, draft.button)
            if kind in km.MOUSE_KINDS else "—")
        self._spin_clicks.setValue(int(draft.clicks))
        self._spin_seconds.setValue(max(0.05, draft.duration_ms / 1000.0))
        self._spin_scroll.setValue(abs(int(draft.amount)) or 1)
        self._send_key = draft.send_key
        self._btn_send_key.setText(km.combo_display(self._send_key) or "点击后按键")
        mask, self._combo_base = km.split_combo(draft.combo)
        self._btn_combo_base.setText(km.combo_display(self._combo_base) or "点击后按键")
        for text, bit in _MOD_CHIPS:
            self._chips[text].setChecked(bool(mask & bit))
        self._edit_key.set_combo(draft.key)
        self._edit_note.setText(draft.note)
        self._pick_mode = None
        self._sync_point_labels()
        self._update_fields()
        self._btn_save.setText("✓ 保存到映射列表" if new else "✓ 更新映射")
        self._btn_cancel.setVisible(new)
        self._btn_delete.setVisible(not new)
        self._set_error("")

    def _pending_title(self) -> str:
        pending = self._pending
        return pending.display_kind if pending is not None else ""

    def _update_fields(self) -> None:
        kind = self._pending.kind if self._pending is not None else km.KIND_CLICK
        mouse = kind in km.MOUSE_KINDS
        visible = {
            "button": kind not in (km.KIND_KEY, km.KIND_COMBO),
            "clicks": kind == km.KIND_CLICK,
            "seconds": kind in (km.KIND_HOLD, km.KIND_DRAG),
            "scroll": kind == km.KIND_SCROLL,
            "send": kind == km.KIND_KEY,
            "mods": kind == km.KIND_COMBO,
            "combo_base": kind == km.KIND_COMBO,
            "pos_title": kind not in km.KEYBOARD_KINDS,
            "pos": mouse,
            "end": kind == km.KIND_DRAG,
            "pos_tip": mouse,
        }
        for key, widget in self._rows.items():
            widget.setVisible(visible.get(key, True))

    def _form_mapping(self) -> km.KeyMapping:
        """表单当前内容 → 一条映射（位置取待编辑那一条的最新坐标）。"""
        draft = replace(self._pending) if self._pending is not None else km.KeyMapping()
        draft.key = self._edit_key.combo()
        kind = draft.kind
        if kind == km.KIND_CLICK:
            draft.clicks = int(self._spin_clicks.value())
        if kind in (km.KIND_HOLD, km.KIND_DRAG):
            draft.duration_ms = max(km.MIN_DURATION_MS,
                                    int(round(float(self._spin_seconds.value()) * 1000)))
        if kind == km.KIND_SCROLL:
            sign = 1 if draft.amount >= 0 else -1
            draft.amount = sign * int(self._spin_scroll.value())
        if kind == km.KIND_KEY:
            draft.send_key = self._send_key
        if kind == km.KIND_COMBO:
            mask = 0
            for text, bit in _MOD_CHIPS:
                if self._chips[text].isChecked():
                    mask |= bit
            draft.combo = km.combo_from_parts(mask, self._combo_base)
        draft.note = self._edit_note.text().strip()[:km.MAX_NOTE_LEN]
        return draft

    def _save_form(self) -> None:
        draft = self._form_mapping()
        if not draft.key:
            self._set_error("请先绑定触发键（点「触发键」框，再按下想用的按键）。")
            return
        error = self._check(draft, exclude=self._selected)
        if error:
            self._set_error(error)
            return
        index = self._selected
        if index is not None and 0 <= index < len(self._mappings):
            self._mappings[index] = draft
        else:
            self._mappings.append(draft)
        self._mappings.sort(key=lambda m: m.key)
        self._pending = None
        self._selected = None
        self._menu_point = None
        self._replaced = None
        self._show_state(STATE_LIST)
        self._refresh_list(select=draft.key)
        self._set_hint(f"已保存：{draft.display_key}（{draft.display_kind}）。"
                       "点「完成编辑」写盘。")
        self._set_error("")
        self.update()

    def _delete_form(self) -> None:
        index = self._selected
        if index is None or not (0 <= index < len(self._mappings)):
            return
        removed = self._mappings.pop(index)
        self._pending = None
        self._selected = None
        self._show_state(STATE_LIST)
        self._refresh_list()
        self._set_hint(f"已删除：{removed.display_key}（点「完成编辑」才写盘）")
        self.update()

    def _back_to_list(self) -> None:
        """``← 返回`` / ``取消``：放弃表单里还没保存的改动，回到映射列表。"""
        self._selected = None
        self._cancel_pending()
        self._show_state(STATE_LIST)
        self._set_error("")
        self._refresh_list()
        self.update()

    def edit_mapping(self, row: int) -> None:
        """列表第 ``row`` 行 → 进入编辑表单（``focus_index`` 与点行都走这里）。"""
        if not self._edit_mode or not (0 <= row < len(self._mappings)):
            return
        self._menu.close()
        self._bubble.setVisible(False)
        self._selected = row
        self._fill_form(km.KeyMapping.from_dict(self._mappings[row].to_dict()), new=False)
        self._show_state(STATE_FORM)
        self._set_hint("改好后点「✓ 更新映射」；拖动窗口里的定位圈也能直接移动它。")
        self.update()

    def _arm_pick(self, which: str) -> None:
        self._pick_mode = which
        self._sync_point_labels()
        self._set_hint("现在到目标窗口里点一下，放下" +
                       ("起点" if which == "start" else "终点") + "。")

    def _set_pick(self, which: Optional[str]) -> None:
        self._pick_mode = which
        self._sync_point_labels()

    def _sync_point_labels(self) -> None:
        pending = self._pending
        if pending is None:
            return
        for which, label, value in (("start", self._lbl_point, (pending.x, pending.y)),
                                    ("end", self._lbl_end, (pending.x2, pending.y2))):
            text = "未设置" if value is None else \
                f"{value[0] * 100:.1f}% , {value[1] * 100:.1f}%"
            if self._pick_mode == which:
                text += "（点击窗口）"
            label.setText(text)

    def _refresh_list(self, select: str = "") -> None:
        self._list.blockSignals(True)
        self._list.clear()
        for mapping in self._mappings:
            text = f"{mapping.display_key}   {action_text(mapping)}"
            if mapping.needs_mouse and mapping.kind != km.KIND_SCROLL:
                text += f"   {position_text(mapping)}"
            self._list.addItem(text)
        row = -1
        if select:
            row = next((i for i, m in enumerate(self._mappings) if m.key == select), -1)
        self._list.setCurrentRow(row)
        self._list.blockSignals(False)
        self._lbl_count.setText(f"共 {len(self._mappings)} 条" if self._mappings else "")

    def _set_hint(self, text: str) -> None:
        self._lbl_hint.setText(text or "")

    def _set_error(self, text: str) -> None:
        self._lbl_error.setText(text or "")
        self._lbl_error.setVisible(bool(text))

    def _signature(self) -> str:
        name = self._edit_name.text().strip() if hasattr(self, "_edit_name") \
            else self._initial_name
        return f"name:{name}|" + "|".join(
            f"{m.key}:{m.kind}:{m.x:.6f}:{m.y:.6f}:{m.x2:.6f}:{m.y2:.6f}:"
            f"{m.button}:{m.duration_ms}:{m.amount}:{m.clicks}:{m.send_key}:"
            f"{m.combo}:{m.note}"
            for m in self._mappings)

    def _dirty(self) -> bool:
        return self._signature() != self._initial_signature

    # ==================================================================
    # 遮罩交互
    # ==================================================================
    def _client_logical(self) -> Optional[QRect]:
        """目标窗口**客户区**的逻辑坐标矩形（取不到退回整窗矩形）。"""
        if self._info is None:
            return None
        rect = self._info.client_rect or self._info.rect
        return self._to_logical(rect)

    def _client_local(self) -> Optional[QRect]:
        """客户区矩形换到遮罩自己的坐标系（绘制与摆气泡用）。"""
        rect = self._client_logical()
        if rect is None:
            return None
        return rect.translated(-self.geometry().x(), -self.geometry().y())

    def _ratio_at(self, local_point: QPoint) -> Optional[tuple[float, float]]:
        """遮罩内坐标 -> 客户区比例；点在客户区外返回 ``None``。"""
        rect = self._client_logical()
        if rect is None:
            return None
        global_point = self.mapToGlobal(local_point)
        if not rect.contains(global_point):
            return None
        width = max(1, rect.width())
        height = max(1, rect.height())
        return (min(1.0, max(0.0, (global_point.x() - rect.left()) / width)),
                min(1.0, max(0.0, (global_point.y() - rect.top()) / height)))

    def _confirm(self) -> None:
        """捕获状态下单击：选中窗口并**留在遮罩上**进入编辑。"""
        if self._edit_mode or self._hover is None:
            return
        self._target = self._hover.as_ref()
        self._info = self._hover
        self._enter_edit_mode()

    def _ratio_at_clamped(self, local_point: QPoint) -> Optional[tuple[float, float]]:
        """遮罩内坐标 -> 客户区比例，越界钳到 0~1（拖着点滑出窗口时用）。"""
        rect = self._client_logical()
        if rect is None:
            return None
        global_point = self.mapToGlobal(local_point)
        width = max(1, rect.width())
        height = max(1, rect.height())
        return (min(1.0, max(0.0, (global_point.x() - rect.left()) / width)),
                min(1.0, max(0.0, (global_point.y() - rect.top()) / height)))

    def _hit_handle(self, local_point: QPoint) -> Optional[tuple[int, str]]:
        """命中定位圈时返回 ``(下标, "start"/"end")``；待编辑的圈用下标 ``-1``。"""
        rect = self._client_logical()
        if rect is None:
            return None
        point = self.mapToGlobal(local_point)
        radius = 14
        pending = self._pending
        if pending is not None and pending.needs_mouse:
            handles = [("start", pending.x, pending.y)]
            if pending.kind == km.KIND_DRAG:
                handles.append(("end", pending.x2, pending.y2))
            for part, rx, ry in handles:
                if self._near(point, rect, rx, ry, radius):
                    return -1, part
        # 后画的在上层：从后往前找，点击时命中的是看得见的那一个
        for index in range(len(self._mappings) - 1, -1, -1):
            mapping = self._mappings[index]
            if not mapping.needs_mouse:
                continue
            handles = [("start", mapping.x, mapping.y)]
            if mapping.kind == km.KIND_DRAG:
                handles.append(("end", mapping.x2, mapping.y2))
            for part, rx, ry in handles:
                if self._near(point, rect, rx, ry, radius):
                    return index, part
        return None

    @staticmethod
    def _near(point: QPoint, rect: QRect, rx: float, ry: float, radius: int) -> bool:
        x = rect.left() + rx * rect.width()
        y = rect.top() + ry * rect.height()
        return (point.x() - x) ** 2 + (point.y() - y) ** 2 <= radius * radius

    def _drag_to(self, local_point: QPoint) -> None:
        """把正在拖的把手挪到 ``local_point``（比例坐标，越界钳住）。"""
        ratio = self._ratio_at_clamped(local_point)
        if ratio is None:
            return
        index = self._drag_index
        if index == -1:
            target = self._pending
        elif index is not None and 0 <= index < len(self._mappings):
            target = self._mappings[index]
        else:
            return
        if target is None:
            return
        if self._drag_part == "end":
            target.x2, target.y2 = ratio
        else:
            dx, dy = ratio[0] - target.x, ratio[1] - target.y
            target.x, target.y = ratio
            # 拖动动作的终点跟着整体平移，只有抓终点时才单独改终点
            if target.kind == km.KIND_DRAG:
                target.x2 = min(1.0, max(0.0, target.x2 + dx))
                target.y2 = min(1.0, max(0.0, target.y2 + dy))
        # 表单正在编辑的就是这一条时，表单里的坐标要跟着走
        if (index != -1 and self._selected == index and self._pending is not None
                and self._pending is not target):
            self._pending.x, self._pending.y = target.x, target.y
            self._pending.x2, self._pending.y2 = target.x2, target.y2
        self._sync_point_labels()
        self._place_bubble()
        self.update()

    def mouseMoveEvent(self, event: QMouseEvent) -> None:  # noqa: N802
        if not self._edit_mode:
            super().mouseMoveEvent(event)
            return
        point = event.position().toPoint()
        if self._drag_index is not None:
            if (self._press_local is not None
                    and (point - self._press_local).manhattanLength() > 4):
                self._drag_moved = True
            self._drag_to(point)
            self.setCursor(Qt.ClosedHandCursor)
            event.accept()
            return
        self._cursor_local = point
        self.setCursor(Qt.OpenHandCursor if self._hit_handle(point)
                       else Qt.ArrowCursor)
        self.update()

    def _take_point(self, local_point: QPoint) -> None:
        """空白左键单击取点：给表单里正在编辑的那一条放下起点（拖动再点一下放终点）。"""
        ratio = self._ratio_at(local_point)
        if ratio is None:
            self._set_error("这个位置在目标窗口外面，请点在窗口里面。")
            return
        pending = self._pending
        if pending is None or not pending.needs_mouse:
            return
        self._set_error("")
        if self._pick_mode == "end" and pending.kind == km.KIND_DRAG:
            pending.x2, pending.y2 = ratio
            self._set_pick(None)
            self._set_hint("终点已设置。确认参数后点「保存到映射列表」。")
        else:
            pending.x, pending.y = ratio
            if pending.kind == km.KIND_DRAG and (pending.x2, pending.y2) == ratio:
                # 终点还落在起点上：接着让用户点一下放终点
                self._arm_pick("end")
            else:
                self._set_pick(None)
                self._set_hint("起点已设置。确认参数后点保存。")
        self._sync_point_labels()
        self.update()

    def mousePressEvent(self, event: QMouseEvent) -> None:  # noqa: N802
        if not self._edit_mode:
            super().mousePressEvent(event)
            return
        point = event.position().toPoint()
        if event.button() == Qt.RightButton:
            # 右键 = 在这个坐标重开动作菜单；不退出遮罩（出口只有面板上的按钮）
            self.open_menu(point)
            event.accept()
            return
        if event.button() != Qt.LeftButton:
            # 遮罩里的鼠标键同样可能被用户当成"要映射的那个键"，不该有副作用。
            event.accept()
            return
        if self._capture:
            # 捕获按键期间：点击不取点（避免误改坐标）
            event.accept()
            return
        hit = self._hit_handle(point)
        if hit is not None:
            # 点在已有的圈上 = 拖动它，不再新建一个点；没拖就松手 = 更换这个点的动作
            self._press_local = QPoint(point)
            self._drag_moved = False
            self._drag_index, self._drag_part = hit
            if hit[0] >= 0:
                self._list.setCurrentRow(hit[0])
            self._set_error("")
            self._set_hint("拖动中……松手后点「完成编辑」保存位置。")
            self.setCursor(Qt.ClosedHandCursor)
            event.accept()
            self.update()
            return
        if self.state == STATE_FORM:
            self._take_point(point)
        else:
            self.open_menu(point)
        event.accept()

    def mouseReleaseEvent(self, event: QMouseEvent) -> None:  # noqa: N802
        if not self._edit_mode:
            super().mouseReleaseEvent(event)
            return
        if self._drag_index is not None and event.button() == Qt.LeftButton:
            index = self._drag_index
            self._drag_index = None
            self.setCursor(Qt.ArrowCursor)
            if index >= 0:
                # 列表行里的描述要跟着新坐标更新
                self._refresh_list()
                self._list.setCurrentRow(index)
            if index >= 0 and not self._drag_moved:
                # 点了一下已有定位圈（没拖）：打开动作菜单，可更换动作或取消该取点
                self.open_menu(event.position().toPoint())
            else:
                self._set_hint("位置已调整，点「完成编辑」保存。")
            self.update()
            event.accept()
            return
        super().mouseReleaseEvent(event)

    def keyPressEvent(self, event: QKeyEvent) -> None:  # noqa: N802
        if self._edit_mode:
            # Esc 不绑定"退出编辑"：编辑遮罩里任何键都可能被用户当成要录进
            # 映射的键，遮罩自己不占用任何键盘快捷键。退出只认面板上的
            # 「退出编辑」按钮。其余按键也一律吃掉——基类把回车当成"确认捕获"，
            # 不拦的话会在编辑时把目标窗口换成上一次悬停的那个。
            if self._capture:
                error = self.capture_key(event)
                if error and self._capture != "trigger":
                    self._set_error(error)
            event.accept()
            return
        if event.key() == Qt.Key_Escape:
            # 捕获阶段同样释放 Esc（只在遮罩内部放行，不影响目标程序）；
            # 不想选窗口就点右键取消（此时还没进编辑，右键只关闭遮罩、不动映射）。
            event.accept()
            return
        super().keyPressEvent(event)

    # ==================================================================
    # 绘制
    # ==================================================================
    def paintEvent(self, event) -> None:  # noqa: N802
        if not self._edit_mode:
            super().paintEvent(event)
            return
        painter = QPainter(self)
        target = self._client_logical()
        full = self.rect()
        if target is None:
            painter.fillRect(full, _DIM)
        else:
            local = target.translated(-self.geometry().x(), -self.geometry().y())
            # 四带压暗（与窗口捕获同一手法，不打洞）
            painter.fillRect(QRect(full.left(), full.top(), full.width(),
                                   max(0, local.top() - full.top())), _DIM)
            painter.fillRect(QRect(full.left(), local.bottom() + 1, full.width(),
                                   max(0, full.bottom() - local.bottom() - 1)), _DIM)
            painter.fillRect(QRect(full.left(), local.top(),
                                   max(0, local.left() - full.left()),
                                   local.height()), _DIM)
            painter.fillRect(QRect(local.right() + 1, local.top(),
                                   max(0, full.right() - local.right()),
                                   local.height()), _DIM)
            pen = QPen(QColor(styles.ACCENT))
            pen.setWidth(2)
            painter.setPen(pen)
            painter.setBrush(Qt.NoBrush)
            painter.drawRect(local.adjusted(1, 1, -1, -1))
            # alpha=1 让这块参与命中测试（全透明像素会穿透到下层窗口）
            painter.fillRect(local, QColor(0, 0, 0, 1))
            self._paint_marks(painter, local)
            if self._cursor_local is not None:
                self._paint_crosshair(painter)
        self._paint_edit_hint(painter)
        painter.end()

    @staticmethod
    def _ring_point(local: QRect, x: float, y: float) -> QPoint:
        return QPoint(local.left() + int(round(x * local.width())),
                      local.top() + int(round(y * local.height())))

    def _paint_marks(self, painter: QPainter, local: QRect) -> None:
        """把已有映射画成"定位圈 + 键位气泡"，正在编辑的那条高亮。

        圈：琥珀实心 + 白描边（只描一圈线在压暗背景上几乎看不见）。
        气泡：圈右上写「触发键 · 动作」，不用回头翻面板就知道这个点绑了什么；
        靠右/靠上放不下时自动翻到另一侧，保证气泡始终在屏幕内。
        """
        base_font = painter.font()
        label_font = QFont(base_font)
        if base_font.pointSizeF() > 0:
            label_font.setPointSizeF(max(7.5, base_font.pointSizeF() - 1.5))

        for index, mapping in enumerate(self._mappings):
            if not mapping.needs_mouse:
                continue
            x = local.left() + int(round(mapping.x * local.width()))
            y = local.top() + int(round(mapping.y * local.height()))
            selected = index == self._selected and self.state == STATE_FORM
            radius = 9 if selected else 7
            painter.setPen(QPen(_MARK_BORDER, 2))
            painter.setBrush(QColor(styles.ACCENT) if selected else _MARK)
            painter.drawEllipse(QPoint(x, y), radius, radius)

            if mapping.kind == km.KIND_DRAG:
                ex = local.left() + int(round(mapping.x2 * local.width()))
                ey = local.top() + int(round(mapping.y2 * local.height()))
                painter.setPen(QPen(QColor(255, 255, 255, 200), 1))
                painter.drawLine(QPoint(x, y), QPoint(ex, ey))
                painter.setPen(QPen(_MARK, 2))
                painter.drawLine(QPoint(x, y), QPoint(ex, ey))
                painter.setPen(QPen(_MARK_BORDER, 2))
                painter.setBrush(_MARK)
                painter.drawEllipse(QPoint(ex, ey), 5, 5)

            self._paint_mark_label(painter, x, y, mapping, label_font, selected)

        # 待绑定 / 待编辑的那一条：强调蓝的圈（与已保存的琥珀圈区分开）
        pending = self._pending
        if pending is not None and pending.needs_mouse:
            point = self._ring_point(local, pending.x, pending.y)
            if pending.kind == km.KIND_DRAG and (pending.x2, pending.y2) != (pending.x, pending.y):
                end = self._ring_point(local, pending.x2, pending.y2)
                pen = QPen(QColor(styles.ACCENT), 2, Qt.DashLine)
                painter.setPen(pen)
                painter.drawLine(point, end)
                painter.setPen(QPen(_MARK_BORDER, 2))
                painter.setBrush(QColor(styles.ACCENT))
                painter.drawEllipse(end, 6, 6)
            painter.setPen(QPen(_MARK_BORDER, 2))
            painter.setBrush(QColor(styles.ACCENT))
            painter.drawEllipse(point, 11, 11)
        elif self._menu_point is not None:
            # 右键落点：空心小圈 + 十字
            point = self._ring_point(local, *self._menu_point)
            painter.setPen(QPen(QColor(styles.ACCENT), 2))
            painter.setBrush(Qt.NoBrush)
            painter.drawEllipse(point, 8, 8)
            painter.drawLine(point + QPoint(-14, 0), point + QPoint(14, 0))
            painter.drawLine(point + QPoint(0, -14), point + QPoint(0, 14))

        painter.setFont(base_font)

    def _paint_mark_label(self, painter: QPainter, x: int, y: int,
                          mapping: km.KeyMapping, font: QFont,
                          selected: bool) -> None:
        """定位圈旁边的小气泡：``触发键 · 动作``。"""
        text = f"{mapping.display_key} · {mapping.display_kind}"
        painter.setFont(font)
        metrics = painter.fontMetrics()
        width = metrics.horizontalAdvance(text) + 16
        height = metrics.height() + 8
        left = x + 14
        top = y - height - 6
        if left + width > self.width() - 4:
            left = x - width - 14
        if top < 4:
            top = y + 12
        if top + height > self.height() - 4:
            top = self.height() - height - 4
        left = max(4, left)
        border = QColor(styles.ACCENT) if selected else QColor(255, 255, 255, 170)
        painter.setPen(QPen(border, 1))
        painter.setBrush(_LABEL_BG)
        painter.drawRoundedRect(left, top, width, height, 6, 6)
        painter.setPen(_TEXT)
        painter.drawText(QRect(left, top, width, height), Qt.AlignCenter, text)

    def _place_bubble(self) -> None:
        """把「⌨ 绑定快捷键」气泡摆在待绑定定位圈的右上（放不下就翻到另一侧）。"""
        pending = self._pending
        local = self._client_local()
        if (pending is None or local is None or not self._bubble.isVisible()
                or not pending.needs_mouse):
            return
        self._bubble.adjustSize()
        point = self._ring_point(local, pending.x, pending.y)
        x = point.x() + 18
        y = point.y() - self._bubble.height() - 10
        if x + self._bubble.width() > self.width() - 8:
            x = point.x() - self._bubble.width() - 18
        if y < 8:
            y = point.y() + 18
        self._bubble.settle(QPoint(max(8, x), max(8, y)))
        self._bubble.raise_()

    def _paint_crosshair(self, painter: QPainter) -> None:
        point = self._cursor_local
        if point is None:
            return
        pen = QPen(_TEXT)
        pen.setWidth(1)
        painter.setPen(pen)
        painter.drawLine(0, point.y(), self.width(), point.y())
        painter.drawLine(point.x(), 0, point.x(), self.height())

        ratio = self._ratio_at(point)
        text = "在窗口外" if ratio is None else \
            f"{ratio[0] * 100:.1f}% , {ratio[1] * 100:.1f}%"
        metrics = painter.fontMetrics()
        width = metrics.horizontalAdvance(text) + 20
        height = metrics.height() + 10
        x = point.x() + 14
        y = point.y() + 14
        if x + width > self.width() - 4:
            x = point.x() - width - 14
        if y + height > self.height() - 4:
            y = point.y() - height - 14
        painter.setPen(Qt.NoPen)
        painter.setBrush(_LABEL_BG)
        painter.drawRoundedRect(x, y, width, height, 5, 5)
        painter.setPen(_TEXT)
        painter.drawText(QRect(x, y, width, height), Qt.AlignCenter, text)

    def _paint_hint(self, painter: QPainter) -> None:
        """捕获态提示。★ 文案不再提 Esc：Esc 已从退出快捷键里释放。"""
        if self._edit_mode:
            return
        text = "把指针移到目标窗口上 · 单击选择 · 右键取消"
        metrics = painter.fontMetrics()
        width = metrics.horizontalAdvance(text) + 32
        height = metrics.height() + 14
        x = (self.width() - width) // 2
        painter.setPen(Qt.NoPen)
        painter.setBrush(_LABEL_BG)
        painter.drawRoundedRect(x, 24, width, height, 7, 7)
        painter.setPen(_TEXT)
        painter.drawText(QRect(x, 24, width, height), Qt.AlignCenter, text)

    def _paint_edit_hint(self, painter: QPainter) -> None:
        text = ("窗口里右键选动作，选完直接按键绑定 · 点定位圈可更换或取消 · "
                "按住定位圈拖动微调 · 「完成编辑」保存")
        metrics = painter.fontMetrics()
        width = metrics.horizontalAdvance(text) + 32
        height = metrics.height() + 14
        x = (self.width() - width) // 2
        y = 24
        painter.setPen(Qt.NoPen)
        painter.setBrush(_LABEL_BG)
        painter.drawRoundedRect(x, y, width, height, 7, 7)
        painter.setPen(_TEXT)
        painter.drawText(QRect(x, y, width, height), Qt.AlignCenter, text)


def edit_key_map(parent: QWidget | None,
                 target: Optional[ws.WindowRef],
                 mappings: Optional[list[km.KeyMapping]] = None,
                 hotkeys: Optional[dict[str, str]] = None,
                 labels: Optional[dict[str, str]] = None,
                 name: str = "",
                 validator: Optional[Callable[[ws.WindowRef, list[km.KeyMapping], str], str]] = None,
                 force_pick: bool = False,
                 focus_index: int = -1
                 ) -> tuple[Optional[ws.WindowRef], Optional[list[km.KeyMapping]], str]:
    """打开映射编辑遮罩。

    ``force_pick=True`` 时即使已绑定窗口也先进入"选窗口"状态（页面上
    「选择新窗口」用）；否则直接编辑 ``target``。``focus_index`` 指定打开后直接
    进到第几条映射的编辑表单（-1 = 停在列表）。

    返回 ``(目标窗口, 保存后的映射, 名称)``：

    * 选中了窗口但没点「完成编辑」：映射与名称为空（窗口绑定照样生效）；
    * 直接退出且没选过窗口：三者都为 ``None`` / 空串。
    """
    overlay = MapEditorOverlay(parent, None if force_pick else target,
                               mappings, hotkeys, labels, name, validator,
                               focus_index=-1 if force_pick else int(focus_index))
    overlay.exec()
    return (overlay._target, overlay.result_mappings,  # noqa: SLF001
            overlay.result_name)


__all__ = ["ACTION_COLUMNS", "ALL_ACTIONS", "ActionItem", "ComboEdit",
           "MapEditorOverlay", "edit_key_map"]
