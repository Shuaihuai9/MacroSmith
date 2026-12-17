"""按键映射页（侧边栏第三项）：窗口映射列表 + 总开关 + 当前窗口的一览。

一个窗口一张映射表，存在 ``<配置目录>/maps/<进程名>-<类名>.json``。本页左侧
按窗口列出所有已保存的映射（点一下即切换到那个窗口的映射），右侧展示当前
窗口的映射明细；真正的位置编辑在**全屏遮罩**上完成（见 :mod:`ui.map_editor`）。

坐标口径（★ 别改成屏幕绝对坐标）
--------------------------------
映射记的是**目标窗口客户区内的比例**（0~1）+ 像素微调，见
:mod:`core.key_map`。回放用的是屏幕绝对坐标，两者不能混。
"""

from __future__ import annotations

from typing import Any, Optional

from PySide6.QtCore import Qt, Signal
from PySide6.QtWidgets import (QAbstractItemView, QCheckBox, QGroupBox,
                               QHBoxLayout, QHeaderView, QLabel, QListWidget,
                               QListWidgetItem, QPushButton, QTableWidget,
                               QTableWidgetItem, QVBoxLayout, QWidget)

from core import key_map as km
from ui import styles

#: 表格列：触发键 / 动作 / 位置 / 鼠标键 / 时长 / 备注
_COLUMNS = ("触发键", "动作", "位置", "鼠标键", "时长", "备注")


class KeyMapPage(QWidget):
    """按键映射页：窗口列表 + 总开关 + 映射明细 + 冲突提示。"""

    #: 编辑当前目标的映射（打开编辑遮罩）
    edit_requested = Signal()
    #: 选择一个新窗口并编辑（遮罩从"选窗口"开始）
    new_window_requested = Signal()
    #: 在左侧列表里选中了某个窗口的映射（参数：文件主干名）
    map_selected = Signal(str)
    #: 删除左侧选中的映射文件（参数：文件主干名）
    delete_map_requested = Signal(str)
    #: 总开关被勾选/取消
    enabled_toggled = Signal(bool)

    def __init__(self, parent: QWidget | None = None) -> None:
        super().__init__(parent)
        self._mappings: list[km.KeyMapping] = []
        self._editable = True
        self._conflict_keys: set[str] = set()
        self._current_stem = ""

        outer = QVBoxLayout(self)
        outer.setContentsMargins(styles.CONTENT_MARGIN, 14, styles.CONTENT_MARGIN, 14)
        outer.setSpacing(10)

        title = QLabel("按键映射")
        title.setObjectName("CardTitle")
        outer.addWidget(title)

        hint = QLabel(
            "一个窗口一份映射：窗口在前台时按下映射键，动作立刻发生，而且窗口"
            "本身收不到这个键；切到别的窗口，这些键恢复成普通按键。位置按窗口"
            "内的比例记录，窗口挪了、拉大拉小都还点得准。")
        hint.setObjectName("Hint")
        hint.setWordWrap(True)
        outer.addWidget(hint)

        outer.addWidget(self._build_target_group())

        body = QHBoxLayout()
        body.setSpacing(10)
        body.addWidget(self._build_list_card(), 2)
        body.addWidget(self._build_detail_card(), 5)
        outer.addLayout(body, 1)

        self.lbl_state = QLabel("")
        self.lbl_state.setObjectName("Muted")
        outer.addWidget(self.lbl_state)

        self._refresh_table()

    # ==================================================================
    # 构建
    # ==================================================================
    def _build_target_group(self) -> QGroupBox:
        group = QGroupBox("当前绑定的窗口")
        box = QVBoxLayout(group)
        box.setContentsMargins(10, 8, 10, 8)
        box.setSpacing(6)

        self.lbl_target = QLabel("未绑定窗口")
        self.lbl_target.setObjectName("Muted")
        box.addWidget(self.lbl_target)

        self.chk_enabled = QCheckBox("启用按键映射")
        self.chk_enabled.setToolTip(
            "开启后，目标窗口在前台时映射键会被独占吞掉（窗口收不到）。\n"
            "录制与回放期间自动停用；默认关闭，需要时再打开。")
        self.chk_enabled.toggled.connect(self._on_enabled_toggled)
        box.addWidget(self.chk_enabled)

        self.lbl_hint = QLabel("")
        self.lbl_hint.setObjectName("Hint")
        self.lbl_hint.setWordWrap(True)
        box.addWidget(self.lbl_hint)
        return group

    def _build_list_card(self) -> QWidget:
        card = QWidget(self)
        card.setObjectName("Card")
        box = QVBoxLayout(card)
        box.setContentsMargins(12, 10, 12, 10)
        box.setSpacing(8)

        title = QLabel("窗口映射列表", card)
        title.setObjectName("CardTitle")
        box.addWidget(title)

        self.list_maps = QListWidget(card)
        self.list_maps.setMinimumWidth(220)
        self.list_maps.currentRowChanged.connect(self._on_row_changed)
        box.addWidget(self.list_maps, 1)

        self.lbl_list_empty = QLabel(
            "还没有保存过映射。点「选择新窗口」，在遮罩上点一下目标窗口，"
            "取点、设键后「完成编辑」。", card)
        self.lbl_list_empty.setObjectName("Hint")
        self.lbl_list_empty.setWordWrap(True)
        box.addWidget(self.lbl_list_empty)

        self.btn_new_window = QPushButton("选择新窗口", card)
        self.btn_new_window.setObjectName("SecondaryButton")
        self.btn_new_window.setToolTip("打开遮罩，单击要映射的窗口；选完直接在遮罩上编辑")
        self.btn_new_window.clicked.connect(self.new_window_requested.emit)
        box.addWidget(self.btn_new_window)

        self.btn_delete_map = QPushButton("删除此映射", card)
        self.btn_delete_map.setObjectName("SecondaryButton")
        self.btn_delete_map.setToolTip("删除选中窗口的整份映射文件（不可撤销）")
        self.btn_delete_map.clicked.connect(self._on_delete_clicked)
        box.addWidget(self.btn_delete_map)
        return card

    def _build_detail_card(self) -> QWidget:
        card = QWidget(self)
        card.setObjectName("Card")
        box = QVBoxLayout(card)
        box.setContentsMargins(12, 10, 12, 10)
        box.setSpacing(8)

        tools = QHBoxLayout()
        tools.setSpacing(6)
        self.btn_edit = QPushButton("在窗口上编辑映射", card)
        self.btn_edit.setObjectName("PrimaryButton")
        self.btn_edit.setToolTip(
            "打开全屏遮罩：在窗口里点位置、填按键，完成编辑即保存。\n"
            "遮罩里可点「重新选择窗口」换成别的窗口。")
        self.btn_edit.clicked.connect(self.edit_requested.emit)
        tools.addWidget(self.btn_edit)
        tools.addStretch(1)
        self.lbl_count = QLabel("", card)
        self.lbl_count.setObjectName("Muted")
        tools.addWidget(self.lbl_count)
        box.addLayout(tools)

        self.table = QTableWidget(0, len(_COLUMNS), card)
        self.table.setHorizontalHeaderLabels(_COLUMNS)
        self.table.verticalHeader().setVisible(False)
        self.table.setSelectionBehavior(QAbstractItemView.SelectRows)
        self.table.setSelectionMode(QAbstractItemView.SingleSelection)
        self.table.setEditTriggers(QAbstractItemView.NoEditTriggers)
        self.table.setAlternatingRowColors(False)
        header = self.table.horizontalHeader()
        header.setSectionResizeMode(QHeaderView.ResizeToContents)
        header.setStretchLastSection(True)
        self.table.setMinimumHeight(160)
        box.addWidget(self.table, 1)

        self.lbl_empty = QLabel(
            "这个窗口还没有映射。点「在窗口上编辑映射」→ 在窗口里点击取点 → "
            "填好触发键 →「添加到列表」→「完成编辑」。", card)
        self.lbl_empty.setObjectName("Hint")
        self.lbl_empty.setWordWrap(True)
        box.addWidget(self.lbl_empty)

        self.lbl_conflict = QLabel("", card)
        self.lbl_conflict.setObjectName("Hint")
        self.lbl_conflict.setWordWrap(True)
        self.lbl_conflict.setStyleSheet(f"color: {styles.DANGER};")
        self.lbl_conflict.setVisible(False)
        box.addWidget(self.lbl_conflict)
        return card

    # ==================================================================
    # 与主窗口的数据交换
    # ==================================================================
    def set_target_text(self, text: str, ready: bool = True,
                        bound: bool = True) -> None:
        """``bound`` 只影响按钮文案；未绑定时用普通灰字，不标红（还没选而已）。

        ``ready`` 表示"绑定的窗口现在找得到"，找不到才用红色警告。
        """
        self.lbl_target.setText(text or "未绑定窗口")
        self.lbl_target.setStyleSheet(
            "" if (ready or not bound) else f"color: {styles.DANGER};")
        self.btn_edit.setText("在窗口上编辑映射" if bound else "在窗口上编辑映射（先选窗口）")

    def set_enabled(self, enabled: bool) -> None:
        self.chk_enabled.blockSignals(True)
        self.chk_enabled.setChecked(bool(enabled))
        self.chk_enabled.blockSignals(False)

    def set_notice(self, text: str) -> None:
        self.lbl_hint.setText(text or "")
        self.lbl_hint.setVisible(bool(text))

    def set_status(self, text: str) -> None:
        self.lbl_state.setText(text or "")

    def set_editable(self, editable: bool) -> None:
        """录制/回放期间禁掉编辑（映射本身由主窗口停用）。"""
        self._editable = bool(editable)
        for widget in (self.btn_edit, self.btn_new_window, self.btn_delete_map,
                       self.chk_enabled):
            widget.setEnabled(self._editable)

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
            text = str(getattr(entry, "describe", lambda: stem)())
            item = QListWidgetItem(text, self.list_maps)
            item.setData(Qt.UserRole, stem)
            if stem and stem == self._current_stem:
                selected = row
        if selected >= 0:
            self.list_maps.setCurrentRow(selected)
        self.list_maps.blockSignals(False)
        self.lbl_list_empty.setVisible(not entries)
        self.btn_delete_map.setEnabled(self._editable and selected >= 0)

    def set_conflicts(self, conflicts: list[tuple[str, str]]) -> None:
        """``[(组合键, 热键中文名), ...]``：表格里标红，并在下方说明。"""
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
    # 表格
    # ==================================================================
    def _refresh_table(self) -> None:
        self.table.setRowCount(len(self._mappings))
        for row, mapping in enumerate(self._mappings):
            values = (
                mapping.display_key,
                mapping.display_kind,
                self._position_text(mapping),
                km.BUTTON_LABELS.get(mapping.button, mapping.button)
                if mapping.kind != km.KIND_SCROLL else "—",
                "—" if mapping.kind == km.KIND_SCROLL
                else f"{mapping.duration_ms} ms",
                mapping.note,
            )
            for col, text in enumerate(values):
                item = QTableWidgetItem(str(text))
                item.setFlags(item.flags() & ~Qt.ItemIsEditable)
                if mapping.key in self._conflict_keys:
                    item.setForeground(Qt.red)
                self.table.setItem(row, col, item)
        self.lbl_empty.setVisible(not self._mappings)
        self.lbl_count.setText(f"共 {len(self._mappings)} 条")

    @staticmethod
    def _position_text(mapping: km.KeyMapping) -> str:
        if mapping.kind == km.KIND_SCROLL:
            return "当前指针位置"
        text = f"{mapping.x * 100:.0f}% , {mapping.y * 100:.0f}%"
        if mapping.kind == km.KIND_DRAG:
            text += f" → {mapping.x2 * 100:.0f}% , {mapping.y2 * 100:.0f}%"
        return text

    # ==================================================================
    # 交互
    # ==================================================================
    def _on_enabled_toggled(self, checked: bool) -> None:
        if not self._editable:
            return
        self.enabled_toggled.emit(bool(checked))

    def _on_row_changed(self, row: int) -> None:
        if not self._editable:
            return
        item = self.list_maps.item(row) if row >= 0 else None
        stem = str(item.data(Qt.UserRole) or "") if item is not None else ""
        self.btn_delete_map.setEnabled(bool(stem) and self._editable)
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
