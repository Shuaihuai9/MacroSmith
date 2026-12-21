"""步骤精细编辑（二级窗口）。

用户 2026-12-18 要求：精细编辑放进二级窗口，软件主界面只留简单预览。
2026-12-21：取消剪辑台（时间轴）回到步骤列表；「插入新步骤」的选项从弹窗
改成窗口左侧的树形栏（两级：类别 → 类型，括号里是当前脚本里该类型的步骤数）。

* 非模态：编辑时主窗口预览与二级窗口共享同一份数据（即刻同步）
* 关闭只是隐藏，不销毁；再次点「精细编辑…」只是重新显示
"""

from __future__ import annotations

from typing import Sequence

from PySide6.QtCore import Qt, Signal
from PySide6.QtWidgets import (QDialog, QHBoxLayout, QHeaderView, QLabel,
                               QTreeWidget, QTreeWidgetItem, QVBoxLayout,
                               QWidget)

#: 「插入新步骤」树形栏：类别 → 具体步骤类型（与 core 的 kind 一一对应）
INSERT_TREE: tuple[tuple[str, tuple[tuple[str, str], ...]], ...] = (
    ("鼠标", (("click", "鼠标点击"), ("move", "鼠标移动"), ("scroll", "鼠标滚轮"))),
    ("键盘", (("key", "键盘按键"),)),
)


class StepStudioDialog(QDialog):
    """二级窗口：步骤列表精细编辑 + 左侧「插入新步骤」树形栏。"""

    #: 用户在树形栏里双击了某个步骤类型 → 请求在当前选中位置插入该类型
    insert_kind_requested = Signal(str)

    def __init__(self, editor: QWidget, parent: QWidget | None = None) -> None:
        super().__init__(parent)
        self.setObjectName("StepStudio")
        self.setWindowTitle("步骤 · 精细编辑")
        # 非模态：可一边开着二级窗口一边看主窗口状态栏反馈
        self.setModal(False)
        self.setWindowFlag(Qt.WindowContextHelpButtonHint, False)
        self.setMinimumSize(900, 460)
        self.resize(1040, 600)

        self.editor = editor

        outer = QVBoxLayout(self)
        outer.setContentsMargins(14, 12, 14, 12)
        outer.setSpacing(8)

        body = QHBoxLayout()
        body.setSpacing(10)

        # ---------------- 左侧：插入新步骤（树形） ----------------
        side = QWidget(self)
        side.setObjectName("InsertSidebar")
        side.setFixedWidth(188)
        side_layout = QVBoxLayout(side)
        side_layout.setContentsMargins(10, 10, 10, 10)
        side_layout.setSpacing(6)

        side_title = QLabel("插入新步骤", side)
        side_title.setObjectName("SectionTitle")
        side_layout.addWidget(side_title)

        self.tree = QTreeWidget(side)
        self.tree.setObjectName("InsertTree")
        self.tree.setHeaderHidden(True)
        self.tree.setRootIsDecorated(True)
        self.tree.setUniformRowHeights(True)
        self.tree.setIndentation(14)
        self.tree.header().setSectionResizeMode(QHeaderView.ResizeToContents)
        self.tree.itemDoubleClicked.connect(self._on_item_activated)
        side_layout.addWidget(self.tree, 1)

        side_hint = QLabel("双击类型 → 插到当前选中位置", side)
        side_hint.setObjectName("Hint")
        side_hint.setWordWrap(True)
        side_layout.addWidget(side_hint)

        body.addWidget(side)
        body.addWidget(editor, 1)
        outer.addLayout(body, 1)

        footer = QHBoxLayout()
        footer.setSpacing(8)
        hint = QLabel(
            "按住左键拖过若干行 = 框选（行高亮并同步勾选）· 点第一列复选框 = 切换该行勾选 · "
            "单击行身 = 选中 · 双击时间列 = 编辑参数 · 双击其它列 = 执行该步骤 · "
            "右键 = 更多 · 空格 = 勾选焦点行 · Del 删除 · Ctrl+A 全选")
        hint.setObjectName("Hint")
        hint.setWordWrap(True)
        footer.addWidget(hint, 1)
        outer.addLayout(footer)

        self._category_items: dict[str, QTreeWidgetItem] = {}
        self._kind_items: dict[str, QTreeWidgetItem] = {}
        self._build_tree()
        self.refresh_counts(())

    # ------------------------------------------------------------------
    # 树形栏
    # ------------------------------------------------------------------
    def _build_tree(self) -> None:
        """搭两级树：类别 → 类型（数量在 refresh_counts 里刷新）。"""
        self.tree.clear()
        self._category_items.clear()
        self._kind_items.clear()
        for category, kinds in INSERT_TREE:
            parent = QTreeWidgetItem(self.tree, [category])
            parent.setFlags(Qt.ItemIsEnabled)
            parent.setToolTip(0, f"{category}类步骤：展开选择具体类型")
            self._category_items[category] = parent
            for kind, label in kinds:
                child = QTreeWidgetItem(parent, [label])
                child.setData(0, Qt.UserRole, kind)
                child.setToolTip(0, f"双击在当前选中位置插入一个「{label}」步骤")
                self._kind_items[kind] = child
            parent.setExpanded(True)

    def refresh_counts(self, steps: Sequence) -> None:
        """刷新每个类别 / 类型的步骤数量（括号里显示）。"""
        counts: dict[str, int] = {}
        for step in steps:
            kind = getattr(step, "kind", "")
            counts[kind] = counts.get(kind, 0) + 1
        for category, kinds in INSERT_TREE:
            total = 0
            for kind, label in kinds:
                count = counts.get(kind, 0)
                total += count
                item = self._kind_items.get(kind)
                if item is not None:
                    item.setText(0, f"{label} ({count})")
            parent = self._category_items.get(category)
            if parent is not None:
                parent.setText(0, f"{category} ({total})")

    def _on_item_activated(self, item: QTreeWidgetItem, _column: int) -> None:
        """双击叶子（具体类型）→ 请求插入；类别节点只展开 / 收起。"""
        kind = item.data(0, Qt.UserRole)
        if not kind:
            item.setExpanded(not item.isExpanded())
            return
        self.insert_kind_requested.emit(str(kind))

    # ------------------------------------------------------------------
    def set_script_name(self, name: str) -> None:
        """标题跟随当前脚本名（空名时只显示窗口名）。"""
        clean = (name or "").strip()
        self.setWindowTitle(
            f"步骤 · 精细编辑 — {clean}" if clean else "步骤 · 精细编辑")
