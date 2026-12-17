"""映射编辑遮罩：选完窗口**不退出**，直接在遮罩上取点和编辑映射。

为什么改成"遮罩即编辑器"
------------------------
旧做法是「主界面弹编辑弹窗 → 点按钮再弹一次全屏取点遮罩」。问题是取点时
主界面在最前面，用户只能在主界面上点，取到的点当然不在目标窗口里；而且
弹两次遮罩、切两次焦点，完全没法"边看窗口边调位置"。

现在：点「在窗口上编辑映射」→ 全屏遮罩；第一次单击选中目标窗口，**遮罩保留**，
一侧出现编辑面板；之后在窗口里点击就是取点，所有编辑都在这一层完成，
「完成编辑」保存并关闭、「退出编辑」放弃退出。

坐标口径（★ 这里是修掉旧 bug 的关键）
--------------------------------------
窗口矩形来自系统，是**物理像素**；Qt 鼠标事件给的是**逻辑坐标**（125% 缩放下
两者差 1.25 倍）。旧代码拿逻辑坐标去比物理矩形，于是"明明点在窗口里"也报
"不在客户区"。本模块统一在**逻辑坐标**里比较和换算比例：
比例 = (点击点 - 客户区左上角) / 客户区宽高，分子分母同一坐标系，
缩放在两边约掉；存进文件的仍是比例，回放时再按当前客户区换成物理像素。
"""

from __future__ import annotations

import logging
from typing import Callable, Optional

from PySide6.QtCore import QPoint, QRect, Qt
from PySide6.QtGui import (QColor, QFont, QKeyEvent, QMouseEvent, QPainter,
                           QPen)
from PySide6.QtWidgets import (QComboBox, QHBoxLayout, QLabel, QLineEdit,
                               QListWidget, QMessageBox, QPushButton, QSpinBox,
                               QVBoxLayout, QWidget)

from core import key_map as km
from core import window_scope as ws
from core.hotkey_manager import probe_hotkey
from ui import styles
from ui.settings import HotkeyEdit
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
_PANEL_WIDTH = 336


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
        if event.key() in (Qt.Key_Shift, Qt.Key_Control, Qt.Key_Alt, Qt.Key_Meta,
                           Qt.Key_AltGr, Qt.Key_CapsLock):
            event.accept()
            return
        base = HotkeyEdit._token_from_event(event)
        if not base or not probe_hotkey(base):
            event.accept()
            return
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
        self.set_combo(km.combo_from_parts(mask, base))
        self.clearFocus()
        event.accept()


class MapEditorOverlay(WindowCaptureOverlay):
    """全屏映射编辑器（继承窗口捕获遮罩的"指哪打哪"选窗口）。

    参数
    ----
    target:
        已绑定的窗口；``None``（或窗口已不在）时先进入捕获状态，单击选窗口。
    mappings:
        当前映射（工作副本，编辑过程不会动调用方的列表）。
    hotkeys / labels:
        全局热键 ``{动作名: token}`` 与中文名，用来在添加时提示冲突。
    name:
        这份映射的用户自定义名称（可留空，留空时列表回落到窗口标题）。
    validator:
        ``fn(WindowRef, list[KeyMapping], str) -> str``，点「完成编辑」时调用；
        返回空串表示已保存可关闭，非空串作为错误显示在面板上（不关闭）。
    """

    def __init__(self,
                 parent: QWidget | None = None,
                 target: Optional[ws.WindowRef] = None,
                 mappings: Optional[list[km.KeyMapping]] = None,
                 hotkeys: Optional[dict[str, str]] = None,
                 labels: Optional[dict[str, str]] = None,
                 name: str = "",
                 validator: Optional[Callable[[ws.WindowRef, list[km.KeyMapping], str], str]] = None
                 ) -> None:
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
        self._initial_signature = self._signature()
        self._edit_mode = False
        self._pick_mode: Optional[str] = "start"
        self._pending_start: Optional[tuple[float, float]] = None
        self._pending_end: Optional[tuple[float, float]] = None
        self._selected: Optional[int] = None
        #: 正在拖动第几条映射（``None`` = 没在拖）
        self._drag_index: Optional[int] = None
        #: 拖着哪个把手：``start`` = 整体移动，``end`` = 只改拖动终点
        self._drag_part = "start"
        self._cursor_local: Optional[QPoint] = None
        #: 完成编辑后由主窗口取走的映射；未保存时为 ``None``
        #: ★ 不能叫 ``result``：QDialog 自己有 result() 方法，覆盖掉会出怪问题。
        self.result_mappings: Optional[list[km.KeyMapping]] = None
        #: 完成编辑后由主窗口取走的映射名称
        self.result_name: str = ""

        self._build_panel()
        self._panel.setVisible(False)

        if target is not None:
            info = ws.resolve(target)
            if info is not None:
                self._target, self._info = target, info
                self._enter_edit_mode()

    # ==================================================================
    # 面板
    # ==================================================================
    def _build_panel(self) -> None:
        panel = QWidget(self)
        panel.setObjectName("MapEditorPanel")
        panel.setAttribute(Qt.WA_StyledBackground, True)
        panel.setStyleSheet(
            "#MapEditorPanel { background: #FFFFFF; border: 1px solid #DCDCDC;"
            " border-radius: 10px; }")
        panel.setFixedWidth(_PANEL_WIDTH)
        self._panel = panel

        box = QVBoxLayout(panel)
        box.setContentsMargins(12, 12, 12, 12)
        box.setSpacing(6)

        title = QLabel("按键映射", panel)
        title.setObjectName("CardTitle")
        box.addWidget(title)
        self._lbl_window = QLabel("", panel)
        self._lbl_window.setObjectName("Muted")
        self._lbl_window.setWordWrap(True)
        box.addWidget(self._lbl_window)

        self._edit_name = QLineEdit(panel)
        self._edit_name.setMaxLength(km.MAX_NAME_LEN)
        self._edit_name.setPlaceholderText("给这份映射起个名字（可留空）")
        self._edit_name.setToolTip("名字只用于「按键映射」页左侧列表的显示；"
                                   "文件仍按窗口（进程名-类名）保存，一个窗口一份。")
        self._edit_name.setText(self._initial_name)
        box.addLayout(self._row("名称", self._edit_name, panel))

        self._btn_repick = QPushButton("重新选择窗口", panel)
        self._btn_repick.setObjectName("SecondaryButton")
        self._btn_repick.setToolTip("回到「指哪打哪」状态：单击另一个窗口继续编辑当前列表")
        self._btn_repick.clicked.connect(self._start_repick)
        box.addWidget(self._btn_repick)

        self._edit_key = ComboEdit("", panel)
        box.addLayout(self._row("触发键", self._edit_key, panel))

        self._kind_combo = QComboBox(panel)
        for name in km.KINDS:
            self._kind_combo.addItem(km.KIND_LABELS[name], name)
        self._kind_combo.currentIndexChanged.connect(self._update_fields)
        box.addLayout(self._row("动作", self._kind_combo, panel))

        self._button_combo = QComboBox(panel)
        for name in km.BUTTONS:
            self._button_combo.addItem(km.BUTTON_LABELS[name], name)
        box.addLayout(self._row("鼠标键", self._button_combo, panel))

        self._spin_duration = QSpinBox(panel)
        self._spin_duration.setRange(km.MIN_DURATION_MS, km.MAX_DURATION_MS)
        self._spin_duration.setSingleStep(10)
        self._spin_duration.setSuffix(" 毫秒")
        self._spin_duration.setValue(60)
        box.addLayout(self._row("时长", self._spin_duration, panel))

        self._spin_amount = QSpinBox(panel)
        self._spin_amount.setRange(km.MIN_SCROLL, km.MAX_SCROLL)
        self._spin_amount.setValue(1)
        self._spin_amount.setSuffix(" 格")
        box.addLayout(self._row("滚轮", self._spin_amount, panel))

        self._lbl_start = QLabel("未设置", panel)
        self._btn_start = QPushButton("取起点", panel)
        self._btn_start.setObjectName("SecondaryButton")
        self._btn_start.clicked.connect(lambda: self._arm_pick("start"))
        box.addLayout(self._row("起点", self._point_row(self._lbl_start,
                                                        self._btn_start, panel),
                                panel))

        self._lbl_end = QLabel("未设置", panel)
        self._btn_end = QPushButton("取终点", panel)
        self._btn_end.setObjectName("SecondaryButton")
        self._btn_end.clicked.connect(lambda: self._arm_pick("end"))
        box.addLayout(self._row("终点", self._point_row(self._lbl_end,
                                                        self._btn_end, panel),
                                panel))

        self._edit_note = QLineEdit(panel)
        self._edit_note.setMaxLength(km.MAX_NOTE_LEN)
        self._edit_note.setPlaceholderText("备注（可留空）")
        box.addLayout(self._row("备注", self._edit_note, panel))

        self._btn_commit = QPushButton("添加到列表", panel)
        self._btn_commit.setObjectName("PrimaryButton")
        self._btn_commit.clicked.connect(self._on_commit_mapping)
        box.addWidget(self._btn_commit)

        self._list = QListWidget(panel)
        self._list.setMinimumHeight(120)
        self._list.currentRowChanged.connect(self._on_select)
        box.addWidget(self._list, 1)

        row = QHBoxLayout()
        row.setSpacing(6)
        self._btn_remove = QPushButton("删除选中", panel)
        self._btn_remove.setObjectName("SecondaryButton")
        self._btn_remove.clicked.connect(self._on_remove)
        row.addWidget(self._btn_remove)
        self._btn_reset = QPushButton("清空表单", panel)
        self._btn_reset.setObjectName("SecondaryButton")
        self._btn_reset.clicked.connect(self._reset_form)
        row.addWidget(self._btn_reset)
        box.addLayout(row)

        self._lbl_hint = QLabel("", panel)
        self._lbl_hint.setObjectName("Hint")
        self._lbl_hint.setWordWrap(True)
        box.addWidget(self._lbl_hint)
        self._lbl_error = QLabel("", panel)
        self._lbl_error.setWordWrap(True)
        self._lbl_error.setStyleSheet(f"color: {styles.DANGER};")
        box.addWidget(self._lbl_error)

        bottom = QHBoxLayout()
        bottom.setSpacing(6)
        self._btn_finish = QPushButton("完成编辑", panel)
        self._btn_finish.setObjectName("PrimaryButton")
        self._btn_finish.clicked.connect(self._on_finish)
        bottom.addWidget(self._btn_finish, 1)
        self._btn_exit = QPushButton("退出编辑", panel)
        self._btn_exit.setObjectName("SecondaryButton")
        self._btn_exit.clicked.connect(self._on_exit)
        bottom.addWidget(self._btn_exit, 1)
        box.addLayout(bottom)

        self._update_fields()
        # 面板里的按钮一律不做"默认按钮"：遮罩里按回车是取点/什么都不做，
        # 绝不能变成"回车 = 点了某个按钮"（QDialog 里 autoDefault 默认是 True）。
        for button in panel.findChildren(QPushButton):
            button.setAutoDefault(False)
            button.setDefault(False)

    @staticmethod
    def _row(title: str, field: QWidget | QVBoxLayout | QHBoxLayout,
             parent: QWidget) -> QHBoxLayout:
        row = QHBoxLayout()
        row.setSpacing(6)
        label = QLabel(title, parent)
        label.setFixedWidth(48)
        label.setAlignment(Qt.AlignRight | Qt.AlignVCenter)
        row.addWidget(label)
        if isinstance(field, QWidget):
            row.addWidget(field, 1)
        else:
            row.addLayout(field, 1)
        return row

    @staticmethod
    def _point_row(value: QLabel, button: QPushButton,
                   parent: QWidget) -> QHBoxLayout:
        inner = QHBoxLayout()
        inner.setSpacing(6)
        value.setMinimumWidth(110)
        inner.addWidget(value, 1)
        inner.addWidget(button)
        return inner

    # ==================================================================
    # 进入 / 退出编辑
    # ==================================================================
    def _enter_edit_mode(self) -> None:
        self._edit_mode = True
        self._drag_index = None
        self._panel.setVisible(True)
        self._place_panel()
        self._panel.raise_()
        self.setFocusPolicy(Qt.StrongFocus)
        self.setFocus()
        self._lbl_window.setText(self._target.describe() if self._target else "")
        self._arm_pick("start")
        self._set_hint("在窗口里单击取点；拖住已有的圈可以移动它（拖动终点单独可拖）。")
        self._refresh_list()
        self.update()

    def _place_panel(self) -> None:
        """把面板摆在目标窗口旁边，摆不下就压到窗口上（仍可编辑）。"""
        self._panel.adjustSize()
        height = min(self._panel.sizeHint().height(), max(200, self.height() - 40))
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
        self._edit_mode = False
        self._panel.setVisible(False)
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
    # 编辑表单
    # ==================================================================
    def _kind(self) -> str:
        return str(self._kind_combo.currentData() or km.KIND_CLICK)

    def _update_fields(self) -> None:
        kind = self._kind()
        self._button_combo.setEnabled(kind != km.KIND_SCROLL)
        self._spin_duration.setEnabled(kind != km.KIND_SCROLL)
        self._spin_amount.setEnabled(kind == km.KIND_SCROLL)
        self._btn_end.setEnabled(kind == km.KIND_DRAG)

    def _arm_pick(self, which: str) -> None:
        self._pick_mode = which
        self._sync_points()
        self._set_hint("现在到目标窗口里点一下，放下" +
                       ("起点" if which == "start" else "终点") + "。")

    def _set_pick(self, which: Optional[str]) -> None:
        self._pick_mode = which
        self._sync_points()

    def _sync_points(self) -> None:
        for which, label in (("start", self._lbl_start), ("end", self._lbl_end)):
            value = self._pending_start if which == "start" else self._pending_end
            text = "未设置" if value is None else \
                f"{value[0] * 100:.1f}% , {value[1] * 100:.1f}%"
            if self._pick_mode == which:
                text += "（点击窗口）"
            label.setText(text)

    def _reset_form(self) -> None:
        self._selected = None
        self._list.setCurrentRow(-1)
        self._edit_key.set_combo("")
        self._kind_combo.setCurrentIndex(0)
        self._button_combo.setCurrentIndex(0)
        self._spin_duration.setValue(60)
        self._spin_amount.setValue(1)
        self._edit_note.setText("")
        self._pending_start = self._pending_end = None
        self._btn_commit.setText("添加到列表")
        self._lbl_error.setText("")
        self._arm_pick("start")

    def _load_mapping(self, mapping: km.KeyMapping) -> None:
        self._edit_key.set_combo(mapping.key)
        index = self._kind_combo.findData(mapping.kind)
        self._kind_combo.setCurrentIndex(max(0, index))
        index = self._button_combo.findData(mapping.button)
        self._button_combo.setCurrentIndex(max(0, index))
        self._spin_duration.setValue(int(mapping.duration_ms))
        self._spin_amount.setValue(int(mapping.amount))
        self._edit_note.setText(mapping.note)
        self._pending_start = (mapping.x, mapping.y)
        self._pending_end = (mapping.x2, mapping.y2)
        self._btn_commit.setText("更新选中")
        self._set_pick(None)
        self._sync_points()

    def _on_select(self, row: int) -> None:
        if row < 0 or row >= len(self._mappings):
            self._selected = None
            return
        self._selected = row
        self._load_mapping(self._mappings[row])
        self._lbl_error.setText("")

    def _form_mapping(self) -> km.KeyMapping:
        start = self._pending_start or (0.5, 0.5)
        end = self._pending_end or start
        return km.KeyMapping(
            key=self._edit_key.combo(),
            kind=self._kind(),
            x=start[0], y=start[1],
            x2=end[0], y2=end[1],
            button=str(self._button_combo.currentData() or "left"),
            duration_ms=int(self._spin_duration.value()),
            amount=int(self._spin_amount.value()),
            note=self._edit_note.text().strip(),
        )

    def _on_commit_mapping(self) -> None:
        mapping = self._form_mapping()
        if self._pending_start is None:
            self._set_error("请先在窗口里点击放置起点（点面板上的「取起点」再点窗口）。")
            return
        error = mapping.validate()
        if error:
            self._set_error(error)
            return
        conflict = self._conflict(mapping)
        if conflict:
            self._set_error(
                f"{mapping.display_key} 已被「{self._labels.get(conflict, conflict)}」"
                "占用：功能热键优先，映射永远不会触发。请换一个键，"
                "或先到设置页改掉那个热键。")
            return
        for index, existing in enumerate(self._mappings):
            if existing.key == mapping.key and index != self._selected:
                self._set_error(f"{mapping.display_key} 已有一条映射，"
                                "请先在列表里选中它修改，或删除后再加。")
                return
        if self._selected is not None and 0 <= self._selected < len(self._mappings):
            self._mappings[self._selected] = mapping
        else:
            self._mappings.append(mapping)
        self._mappings.sort(key=lambda m: m.key)
        self._selected = None
        self._list.setCurrentRow(-1)
        self._refresh_list()
        self._btn_commit.setText("添加到列表")
        self._lbl_error.setText("")
        self._set_hint(f"已加入：{mapping.display_key}。继续添加或点「完成编辑」保存。")
        self.update()

    def _conflict(self, mapping: km.KeyMapping) -> str:
        base = mapping.base
        for action, token in self._hotkeys.items():
            if km._normalize_base(str(token or "")) == base:  # noqa: SLF001
                return action
        return ""

    def _on_remove(self) -> None:
        if self._selected is None or not (0 <= self._selected < len(self._mappings)):
            self._set_error("先在下面的列表里选中一条映射。")
            return
        removed = self._mappings.pop(self._selected)
        self._selected = None
        self._list.setCurrentRow(-1)
        self._refresh_list()
        self._set_hint(f"已删除：{removed.display_key}（点「完成编辑」才写盘）")
        self.update()

    def _refresh_list(self) -> None:
        self._list.blockSignals(True)
        self._list.clear()
        for mapping in self._mappings:
            self._list.addItem(f"{mapping.display_key}   {mapping.describe()}")
        self._list.blockSignals(False)

    def _set_hint(self, text: str) -> None:
        self._lbl_hint.setText(text or "")

    def _set_error(self, text: str) -> None:
        self._lbl_error.setText(text or "")

    def _signature(self) -> str:
        name = self._edit_name.text().strip() if hasattr(self, "_edit_name") \
            else self._initial_name
        return f"name:{name}|" + "|".join(
            f"{m.key}:{m.kind}:{m.x:.6f}:{m.y:.6f}:{m.x2:.6f}:{m.y2:.6f}:"
            f"{m.button}:{m.duration_ms}:{m.amount}:{m.note}"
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
        """命中已有的定位圈/拖动终点时返回 ``(下标, "start"/"end")``。"""
        rect = self._client_logical()
        if rect is None:
            return None
        point = self.mapToGlobal(local_point)
        radius = 14
        # 后画的在上层：从后往前找，点击时命中的是看得见的那一个
        for index in range(len(self._mappings) - 1, -1, -1):
            mapping = self._mappings[index]
            handles = [("start", mapping.x, mapping.y)]
            if mapping.kind == km.KIND_DRAG:
                handles.append(("end", mapping.x2, mapping.y2))
            for part, rx, ry in handles:
                x = rect.left() + rx * rect.width()
                y = rect.top() + ry * rect.height()
                if (point.x() - x) ** 2 + (point.y() - y) ** 2 <= radius * radius:
                    return index, part
        return None

    def _drag_to(self, local_point: QPoint) -> None:
        """把正在拖的把手挪到 ``local_point``（比例坐标，越界钳住）。"""
        if self._drag_index is None or not (0 <= self._drag_index < len(self._mappings)):
            return
        ratio = self._ratio_at_clamped(local_point)
        if ratio is None:
            return
        mapping = self._mappings[self._drag_index]
        if self._drag_part == "end":
            mapping.x2, mapping.y2 = ratio
        else:
            dx, dy = ratio[0] - mapping.x, ratio[1] - mapping.y
            mapping.x, mapping.y = ratio
            # 拖动动作的终点跟着整体平移，只有抓终点时才单独改终点
            if mapping.kind == km.KIND_DRAG:
                mapping.x2 = min(1.0, max(0.0, mapping.x2 + dx))
                mapping.y2 = min(1.0, max(0.0, mapping.y2 + dy))
        # 面板表单跟着走，否则点「更新选中」会用旧坐标把它改回去
        if self._selected == self._drag_index:
            self._pending_start = (mapping.x, mapping.y)
            self._pending_end = (mapping.x2, mapping.y2)
            self._sync_points()
        self.update()

    def mouseMoveEvent(self, event: QMouseEvent) -> None:  # noqa: N802
        if not self._edit_mode:
            super().mouseMoveEvent(event)
            return
        point = event.position().toPoint()
        if self._drag_index is not None:
            self._drag_to(point)
            self.setCursor(Qt.ClosedHandCursor)
            event.accept()
            return
        self._cursor_local = point
        self.setCursor(Qt.OpenHandCursor if self._hit_handle(point)
                       else Qt.ArrowCursor)
        self.update()

    def mousePressEvent(self, event: QMouseEvent) -> None:  # noqa: N802
        if not self._edit_mode:
            super().mousePressEvent(event)
            return
        if event.button() != Qt.LeftButton:
            # 编辑态右键也不退出：右侧面板的「退出编辑」才是唯一出口。
            # 遮罩里的鼠标键同样可能被用户当成"要映射的那个键"，不该有副作用。
            event.accept()
            return
        point = event.position().toPoint()
        hit = self._hit_handle(point)
        if hit is not None:
            # 点在已有的圈上 = 拖动它，不再新建一个点（用户要的"二次移动位置"）
            self._drag_index, self._drag_part = hit
            self._selected = hit[0]
            self._list.setCurrentRow(hit[0])
            self._set_error("")
            self._set_hint("拖动中……松手后点「完成编辑」保存位置。")
            self.setCursor(Qt.ClosedHandCursor)
            event.accept()
            self.update()
            return
        ratio = self._ratio_at(point)
        if ratio is None:
            self._set_error("这个位置在目标窗口外面，请点在窗口里面。")
            return
        self._set_error("")
        if self._pick_mode == "end":
            self._pending_end = ratio
            self._set_pick(None)
            self._set_hint("终点已设置。点「添加到列表」或「更新选中」。")
        else:
            self._pending_start = ratio
            if self._pick_mode != "start" and self._kind() != km.KIND_DRAG:
                self._set_pick(None)
            elif self._kind() == km.KIND_DRAG and self._pending_end is None:
                self._arm_pick("end")
            else:
                self._set_pick(None)
                self._set_hint("起点已设置。点「添加到列表」或「更新选中」。")
        self._sync_points()
        self.update()

    def mouseReleaseEvent(self, event: QMouseEvent) -> None:  # noqa: N802
        if not self._edit_mode:
            super().mouseReleaseEvent(event)
            return
        if self._drag_index is not None and event.button() == Qt.LeftButton:
            index = self._drag_index
            self._drag_index = None
            self.setCursor(Qt.ArrowCursor)
            # 列表行里的描述要跟着新坐标更新，选中行保持在这条上
            self._refresh_list()
            self._list.setCurrentRow(index)
            self._set_hint("位置已调整，点「完成编辑」保存。")
            self.update()
            event.accept()
            return
        super().mouseReleaseEvent(event)

    def keyPressEvent(self, event: QKeyEvent) -> None:  # noqa: N802
        if self._edit_mode:
            # Esc 不再绑定"退出编辑"：编辑遮罩里任何键都可能被用户当成要录进
            # 映射的键，遮罩自己不占用任何键盘快捷键。退出只认面板上的
            # 「退出编辑」按钮。其余按键也一律吃掉——基类把回车当成"确认捕获"，
            # 不拦的话会在编辑时把目标窗口换成上一次悬停的那个。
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

    def _paint_marks(self, painter: QPainter, local: QRect) -> None:
        """把已有映射画成"定位圈 + 键位气泡"，选中的那条高亮。

        圈：琥珀实心 + 白描边（只描一圈线在压暗背景上几乎看不见）。
        气泡：圈右上写「触发键 · 动作」，不用回头翻面板就知道这个点绑了什么；
        靠右/靠上放不下时自动翻到另一侧，保证气泡始终在屏幕内。
        """
        base_font = painter.font()
        label_font = QFont(base_font)
        if base_font.pointSizeF() > 0:
            label_font.setPointSizeF(max(7.5, base_font.pointSizeF() - 1.5))

        for index, mapping in enumerate(self._mappings):
            x = local.left() + int(round(mapping.x * local.width()))
            y = local.top() + int(round(mapping.y * local.height()))
            selected = index == self._selected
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
        text = "在窗口里单击取点 · 面板上选动作 · 完成编辑保存 · 退出编辑放弃"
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
                 force_pick: bool = False
                 ) -> tuple[Optional[ws.WindowRef], Optional[list[km.KeyMapping]], str]:
    """打开映射编辑遮罩。

    ``force_pick=True`` 时即使已绑定窗口也先进入"选窗口"状态（页面上
    「选择新窗口」用）；否则直接编辑 ``target``。

    返回 ``(目标窗口, 保存后的映射, 名称)``：

    * 选中了窗口但没点「完成编辑」：映射与名称为空（窗口绑定照样生效）；
    * 直接退出且没选过窗口：三者都为 ``None`` / 空串。
    """
    overlay = MapEditorOverlay(parent, None if force_pick else target,
                               mappings, hotkeys, labels, name, validator)
    overlay.exec()
    return (overlay._target, overlay.result_mappings,  # noqa: SLF001
            overlay.result_name)


__all__ = ["ComboEdit", "MapEditorOverlay", "edit_key_map"]
