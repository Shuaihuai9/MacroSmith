"""步骤工作台的右侧共用编辑区（方案三）。

同一块区域承载三种状态，全程不弹窗：

* **空态**：没有选中步骤时的一句引导。
* **插入面板**：「＋ 插入新步骤」后显示全部步骤类型，一列平铺，点一下即插入。
* **步骤表单**：选中某一步（或刚插入一步）后的参数表单，改字段即生效；
  左上角「← 返回」回到插入面板。

坐标是一个「x, y」框 + 一个「取点」按钮：一次取点同时写入 X 和 Y。
鼠标移动分「起点」「终点」两行，各有一个取点按钮；步骤列表里写的
「移动到 (x, y)」指的是**终点**。

时间一律显示成「分:秒」（``mm:ss.xx``，见 :func:`core.event_parser.format_clock`）。
"""

from __future__ import annotations

import re
from dataclasses import dataclass
from typing import Optional

from PySide6.QtCore import QSize, Qt, Signal
from PySide6.QtGui import QCursor
from PySide6.QtWidgets import (QCheckBox, QComboBox, QFrame, QGridLayout,
                               QHBoxLayout, QLabel, QLineEdit, QPushButton,
                               QScrollArea, QSizePolicy, QVBoxLayout, QWidget)

from core import event_parser as ep
from core.hotkey_manager import display_name
from ui import icons, styles
from ui.event_list import _make_icon
from ui.step_edit import KeyCaptureEdit, StepEdit, to_physical_point
from ui.spin_box import NumberField

# ---------------------------------------------------------------------------
# 步骤类型（与设计稿 STEP_TYPES 一致：没有三击，多击默认 3 击）。
# 2026-12-27 用户要求：类型只写文字，不带图标、×N 标志、「默认 3 击」和数量。
# ---------------------------------------------------------------------------
#: 「插入新步骤」面板里的全部类型，一列平铺
@dataclass(frozen=True)
class StepTile:
    id: str
    label: str
    kind: str                 # click | move | scroll | key | combo
    button: str = "left"
    clicks: int = 1
    dx: int = 0
    dy: int = 0


STEP_TILES: tuple[StepTile, ...] = (
    StepTile("l1", "左键单击", "click", "left", 1),
    StepTile("l2", "左键双击", "click", "left", 2),
    StepTile("l3", "左键多击", "click", "left", 3),
    StepTile("r1", "右键单击", "click", "right", 1),
    StepTile("r2", "右键双击", "click", "right", 2),
    StepTile("r3", "右键多击", "click", "right", 3),
    StepTile("m1", "中键单击", "click", "middle", 1),
    StepTile("m2", "中键双击", "click", "middle", 2),
    StepTile("m3", "中键多击", "click", "middle", 3),
    StepTile("mv", "鼠标移动", "move"),
    StepTile("su", "滚轮上滚", "scroll", dy=3),
    StepTile("sd", "滚轮下滚", "scroll", dy=-3),
    StepTile("k", "键盘按键", "key"),
    StepTile("cb", "组合键", "combo"),
)
TILE_BY_ID: dict[str, StepTile] = {tile.id: tile for tile in STEP_TILES}

_BUTTON_CN = {"left": "左键", "right": "右键", "middle": "中键"}


def _token_vk(token: str) -> Optional[int]:
    """从键名里取出虚拟键码：``"vk:66"`` → ``66``；命名键（如 ``"f1"``）返回 None。

    改键时键名和 vk 码要一起交给核心，否则步骤描述仍按旧键名生成。
    """
    match = re.fullmatch(r"vk:(\d+)", str(token or ""))
    return int(match.group(1)) if match else None

_BUTTONS: tuple[tuple[str, str], ...] = (("left", "左键"), ("right", "右键"),
                                           ("middle", "中键"))
_SCROLL_DIRS: tuple[tuple[str, str, int, int], ...] = (
    ("上", "up", 0, 1), ("下", "down", 0, -1),
    ("左", "left", -1, 0), ("右", "right", 1, 0),
)
_COORD_RE = re.compile(r"^\s*(-?\d+)\s*[,，]\s*(-?\d+)\s*$")


def _fmt_ms(ms: int) -> str:
    """时间文本：``分:秒``（``00:01.48``）。"""
    return ep.format_clock(ms)


def _first_event(step: ep.Step) -> dict:
    return dict(step.events[0]) if step.events else {}


def _last_event(step: ep.Step) -> dict:
    return dict(step.events[-1]) if step.events else {}


def tile_for_step(step: ep.Step) -> StepTile:
    """按步骤内容找出对应的类型（用于表单标题 / 类型计数）。"""
    kind = step.kind
    if kind in ("click", "multi"):
        button = str(_first_event(step).get("button") or "left")
        count = int(step.click_count or ep.click_count_from_events(step.events) or 1)
        count = 1 if count <= 1 else (2 if count == 2 else 3)
        for tile in STEP_TILES:
            if tile.kind == "click" and tile.button == button and tile.clicks == count:
                return tile
        return TILE_BY_ID["l1"]
    if kind == "move":
        return TILE_BY_ID["mv"]
    if kind == "scroll":
        total_dy = sum(int(e.get("dy") or 0) for e in step.events)
        return TILE_BY_ID["su"] if total_dy > 0 else TILE_BY_ID["sd"]
    if kind == "combo":
        return TILE_BY_ID["cb"]
    return TILE_BY_ID["k"]


def step_title(step: ep.Step) -> str:
    """表单标题里的动作名：「左键双击」「鼠标移动」「Ctrl+C」……"""
    kind = step.kind
    if kind in ("click", "multi"):
        button = _BUTTON_CN.get(str(_first_event(step).get("button") or "left"), "鼠标")
        count = int(step.click_count or ep.click_count_from_events(step.events) or 1)
        verb = {1: "单击", 2: "双击"}.get(count, f"{count} 连击")
        return f"{button}{verb}"
    if kind == "combo":
        return step.description.replace(ep.COMBO_PREFIX, "").strip() or "组合键"
    return step.kind_label


def edit_for_tile(tile: StepTile, *, x: int, y: int) -> StepEdit:
    """按类型直接生成一份「默认参数」（刚插入的步骤用它预填表单）。"""
    edit = StepEdit(kind=tile.kind if tile.kind != "click" or tile.clicks < 2
                    else "multi", x=x, y=y, button=tile.button,
                    click_count=tile.clicks, explicit_hold_ms=0,
                    infinite_repeat=False, repeat_interval_ms=50)
    if tile.kind == "scroll":
        edit.dx, edit.dy = tile.dx, tile.dy
    return edit


class ClockEdit(QLineEdit):
    """「分:秒」时间输入框（显示 ``mm:ss.xx``）。

    可以直接输入 ``1:05``、``1:05.50``，也可以只写秒数（``95``、``95.5``）。
    输入看不懂时框标红并还原成上一次的合法值。
    """

    valueChanged = Signal(int)        # 毫秒

    def __init__(self, parent: Optional[QWidget] = None) -> None:
        super().__init__(parent)
        self.setObjectName("CoordField")
        self._ms = 0
        self._show()
        self.setToolTip("格式 分:秒，例如 1:05.50；只填数字时按秒算（95 = 1 分 35 秒）")
        self.editingFinished.connect(self._on_editing_finished)

    def value_ms(self) -> int:
        return self._ms

    def set_value_ms(self, ms: int) -> None:
        self._ms = max(0, int(ms))
        self._set_invalid(False)
        self._show()

    def _show(self) -> None:
        self.setText(ep.format_clock(self._ms))

    def _on_editing_finished(self) -> None:
        try:
            ms = ep.parse_duration(self.text())
        except ep.StepEditError:
            self._set_invalid(True)
            self._show()
            return
        self._set_invalid(False)
        if ms == self._ms:
            self._show()
            return
        self._ms = ms
        self._show()
        self.valueChanged.emit(ms)

    def _set_invalid(self, invalid: bool) -> None:
        self.setProperty("hotkeyConflict", "true" if invalid else "false")
        style = self.style()
        style.unpolish(self)
        style.polish(self)


class StepInspector(QWidget):
    """右侧共用编辑区：空态 / 插入面板 / 步骤表单 三态共用。"""

    insert_requested = Signal(str)        # 点了某个类型（tile id）
    apply_requested = Signal(object)      # 表单字段改动 → 应用到当前行（StepEdit）
    back_requested = Signal()             # 「← 返回」→ 回到插入面板
    run_requested = Signal(int)           # 「只执行这步」
    duplicate_requested = Signal(int)     # 「复制」
    delete_requested = Signal(int)        # 「删除」
    undo_insert_requested = Signal(int)   # 「撤销这次插入」
    split_requested = Signal(int)         # 「拆成 N 个单击」

    def __init__(self, parent: QWidget | None = None) -> None:
        super().__init__(parent)
        self.setObjectName("Inspector")
        self.setSizePolicy(QSizePolicy.Expanding, QSizePolicy.Expanding)
        self._loading = False
        self._enabled = True
        self._row = -1
        self._step: Optional[ep.Step] = None
        self._inserted_row = -1
        self._mode = "empty"

        root = QVBoxLayout(self)
        root.setContentsMargins(0, 0, 0, 0)
        root.setSpacing(0)

        # ---------------- 头部：「← 返回」+ 标题 + 右侧时间 ----------------
        self.head = QWidget(self)
        head_layout = QHBoxLayout(self.head)
        head_layout.setContentsMargins(14, 12, 14, 10)
        head_layout.setSpacing(8)
        self.btn_back = QPushButton("← 返回", self.head)
        self.btn_back.setObjectName("BackButton")
        self.btn_back.setCursor(Qt.PointingHandCursor)
        self.btn_back.setToolTip("回到插入新步骤")
        self.btn_back.clicked.connect(self.back_requested.emit)
        head_layout.addWidget(self.btn_back)
        self.lbl_title = QLabel("", self.head)
        self.lbl_title.setObjectName("InspectorTitle")
        head_layout.addWidget(self.lbl_title, 1)
        self.lbl_time = QLabel("", self.head)
        self.lbl_time.setObjectName("InspectorMono")
        head_layout.addWidget(self.lbl_time)
        root.addWidget(self.head)

        line = QFrame(self)
        line.setObjectName("InspectorLine")
        line.setFixedHeight(1)
        root.addWidget(line)

        # ---------------- 内容区（三态切换） ----------------
        self.body_stack = QWidget(self)
        self.body_layout = QVBoxLayout(self.body_stack)
        self.body_layout.setContentsMargins(0, 0, 0, 0)
        self.body_layout.setSpacing(0)
        root.addWidget(self.body_stack, 1)

        self.empty_pane = self._build_empty()
        self.pick_pane = self._build_pick()
        self.form_pane = self._build_form()
        for pane in (self.empty_pane, self.pick_pane, self.form_pane):
            self.body_layout.addWidget(pane)
        self._show_pane(self.empty_pane)

        self.set_editing_enabled(True)

    # ==================================================================
    # 三种状态
    # ==================================================================
    def _show_pane(self, pane: QWidget) -> None:
        for item in (self.empty_pane, self.pick_pane, self.form_pane):
            item.setVisible(item is pane)

    def show_empty(self) -> None:
        """空态：没有选中步骤。"""
        self._loading = True
        self._mode = "empty"
        self._row = -1
        self._step = None
        self._inserted_row = -1
        self.btn_back.setVisible(False)
        self.lbl_title.setText("步骤")
        self.lbl_time.setText("")
        self._show_pane(self.empty_pane)
        self._loading = False

    def show_pick(self, position_text: str, counts: Optional[dict[str, int]] = None
                  ) -> None:
        """插入面板：全部类型一列平铺。

        ``counts``（各类型在当前脚本里的数量）已不再显示——用户要求按钮上只留类型名；
        参数保留是为了不改调用方。
        """
        self._loading = True
        self._mode = "pick"
        self._inserted_row = -1
        self.btn_back.setVisible(False)
        self.lbl_title.setText("插入新步骤")
        self.lbl_time.setText("")
        self._position_label.setText(position_text)
        for tile_id, button in self._tile_buttons.items():
            button.setText(TILE_BY_ID[tile_id].label)
        self._show_pane(self.pick_pane)
        self._loading = False

    def show_step(self, step: ep.Step, row: int, *, inserted: bool = False) -> None:
        """步骤表单：把某一步的参数填进表单（``inserted`` 表示刚插入的新步骤）。"""
        self._loading = True
        self._mode = "form"
        self._row = row
        self._step = step
        self._inserted_row = row if inserted else -1
        self.btn_back.setVisible(True)
        prefix = "新步骤" if inserted else f"步骤 {row + 1}"
        self.lbl_title.setText(f"{prefix} · {step_title(step)}")
        self.lbl_time.setText(
            f"{_fmt_ms(step.t_start)} → {_fmt_ms(step.t_end)}")
        self._load_step(step)
        self._foot_insert.setVisible(inserted)
        self._foot_form.setVisible(not inserted)
        self._show_pane(self.form_pane)
        self._loading = False

    @property
    def mode(self) -> str:
        return self._mode

    @property
    def current_row(self) -> int:
        return self._row

    def set_editing_enabled(self, enabled: bool) -> None:
        """录制 / 回放中禁用全部编辑控件。"""
        self._enabled = enabled
        for pane in (self.pick_pane, self.form_pane):
            pane.setEnabled(enabled)

    # ==================================================================
    # 构建：空态
    # ==================================================================
    def _build_empty(self) -> QWidget:
        pane = QWidget(self.body_stack)
        layout = QVBoxLayout(pane)
        layout.setContentsMargins(16, 16, 16, 16)
        layout.setSpacing(6)
        layout.addStretch(1)
        title = QLabel("没有选中步骤", pane)
        title.setObjectName("InspectorEmptyTitle")
        title.setAlignment(Qt.AlignCenter)
        layout.addWidget(title)
        hint = QLabel("点左侧任意一步查看并编辑 · 或点「＋ 插入新步骤」", pane)
        hint.setObjectName("InspectorSub")
        hint.setAlignment(Qt.AlignCenter)
        hint.setWordWrap(True)
        layout.addWidget(hint)
        layout.addStretch(1)
        return pane

    # ==================================================================
    # 构建：插入面板
    # ==================================================================
    def _build_pick(self) -> QWidget:
        pane = QWidget(self.body_stack)
        layout = QVBoxLayout(pane)
        layout.setContentsMargins(0, 0, 0, 0)
        layout.setSpacing(0)

        tip = QLabel("点一下类型即插入，右侧直接改参数", pane)
        tip.setObjectName("InspectorSub")
        tip.setContentsMargins(14, 8, 14, 4)
        layout.addWidget(tip)

        scroll = QScrollArea(pane)
        scroll.setWidgetResizable(True)
        scroll.setFrameShape(QFrame.NoFrame)
        scroll.setHorizontalScrollBarPolicy(Qt.ScrollBarAlwaysOff)
        inner = QWidget(scroll)
        grid = QVBoxLayout(inner)
        grid.setContentsMargins(10, 4, 10, 8)
        grid.setSpacing(2)
        self._tile_buttons: dict[str, QPushButton] = {}
        for tile in STEP_TILES:
            button = QPushButton(tile.label, inner)
            button.setObjectName("StepTile")
            button.setCursor(Qt.PointingHandCursor)
            button.setFixedHeight(26)
            button.clicked.connect(
                lambda _checked=False, tid=tile.id: self.insert_requested.emit(tid))
            grid.addWidget(button)
            self._tile_buttons[tile.id] = button
        grid.addStretch(1)
        scroll.setWidget(inner)
        layout.addWidget(scroll, 1)

        self._position_label = QLabel("", pane)
        self._position_label.setObjectName("InspectorSub")
        self._position_label.setContentsMargins(14, 6, 14, 12)
        layout.addWidget(self._position_label)
        return pane

    # ==================================================================
    # 构建：步骤表单
    # ==================================================================
    def _build_form(self) -> QWidget:
        pane = QWidget(self.body_stack)
        layout = QVBoxLayout(pane)
        layout.setContentsMargins(0, 0, 0, 0)
        layout.setSpacing(0)

        scroll = QScrollArea(pane)
        scroll.setWidgetResizable(True)
        scroll.setFrameShape(QFrame.NoFrame)
        scroll.setHorizontalScrollBarPolicy(Qt.ScrollBarAlwaysOff)
        inner = QWidget(scroll)
        grid = QGridLayout(inner)
        grid.setContentsMargins(14, 10, 14, 10)
        grid.setHorizontalSpacing(8)
        grid.setVerticalSpacing(8)
        grid.setColumnStretch(1, 1)
        self._grid = grid
        self._rows: dict[str, QWidget] = {}
        self._row_labels: dict[str, QLabel] = {}
        self._row_index = 0

        # ---- 动作 ----
        self.action_combo = QComboBox(inner)
        self.action_combo.setCursor(Qt.PointingHandCursor)
        for tile in STEP_TILES:
            self.action_combo.addItem(tile.label, tile.id)
        self.action_combo.currentIndexChanged.connect(
            lambda _i: self._on_action_changed())
        self._add_row("action", "动作", self.action_combo)

        self.button_combo = QComboBox(inner)
        self.button_combo.setCursor(Qt.PointingHandCursor)
        for value, label in _BUTTONS:
            self.button_combo.addItem(label, value)
        self.button_combo.currentIndexChanged.connect(
            lambda _i: self._changed("button"))
        self._add_row("button", "鼠标键", self.button_combo)

        self.clicks_field = NumberField(3, ep.MAX_CLICK_COUNT, 3, inner)
        self.clicks_field.valueChanged.connect(lambda _v: self._changed("clicks"))
        self._add_row("clicks", "连击次数", self.clicks_field)

        self.hold_field = NumberField(0, 10000, 0, inner, step=10)
        self.hold_field.valueChanged.connect(lambda _v: self._changed("hold"))
        self._add_row("hold", "按住时长", self._wrap_ms(self.hold_field, "ms · 0 为不启用"))

        # ---- 坐标（鼠标移动 = 起点 + 终点两行；其它鼠标步骤只有一行「坐标」）----
        # 起点行排在终点行前面。非移动类型时起点行整行隐藏。
        self.start_coord_edit = QLineEdit(inner)
        self.start_coord_edit.setObjectName("CoordField")
        self.start_coord_edit.setPlaceholderText("x, y")
        self.start_coord_edit.editingFinished.connect(
            lambda: self._changed("start_coord"))
        self.btn_pick_start = QPushButton("取点", inner)
        self.btn_pick_start.setObjectName("SecondaryButton")
        self.btn_pick_start.setCursor(Qt.PointingHandCursor)
        self.btn_pick_start.clicked.connect(
            lambda: self._pick_point(self.start_coord_edit))
        self._add_row("start_coord", "起点",
                      self._pair(self.start_coord_edit, self.btn_pick_start))

        self.coord_edit = QLineEdit(inner)
        self.coord_edit.setObjectName("CoordField")
        self.coord_edit.setPlaceholderText("x, y")
        self.coord_edit.editingFinished.connect(lambda: self._changed("coord"))
        self.btn_pick = QPushButton("取点", inner)
        self.btn_pick.setObjectName("SecondaryButton")
        self.btn_pick.setCursor(Qt.PointingHandCursor)
        self.btn_pick.clicked.connect(lambda: self._pick_point(self.coord_edit))
        self._add_row("coord", "坐标", self._pair(self.coord_edit, self.btn_pick))

        # ---- 滚轮 ----
        self.scroll_dir_combo = QComboBox(inner)
        self.scroll_dir_combo.setCursor(Qt.PointingHandCursor)
        for label, _key, _dx, _dy in _SCROLL_DIRS:
            self.scroll_dir_combo.addItem(label, label)
        self.scroll_dir_combo.currentIndexChanged.connect(
            lambda _i: self._changed("scroll"))
        self.scroll_amount = NumberField(1, 50, 3, inner)
        self.scroll_amount.valueChanged.connect(lambda _v: self._changed("scroll"))
        self._add_row("scroll", "滚轮",
                      self._pair(self.scroll_dir_combo, self.scroll_amount))

        # ---- 键盘按键 ----
        self.key_edit = KeyCaptureEdit(inner)
        self.key_edit.setPlaceholderText("点这里后按一个键")
        self.key_edit.token_changed.connect(lambda _t: self._changed("key"))
        self._add_row("key", "按键", self.key_edit)

        # ---- 组合键 ----
        combo_row = QWidget(inner)
        combo_layout = QHBoxLayout(combo_row)
        combo_layout.setContentsMargins(0, 0, 0, 0)
        combo_layout.setSpacing(6)
        self.mod_checks: dict[str, QCheckBox] = {}
        for name in ep.all_modifier_names():
            check = QCheckBox(name, combo_row)
            check.setCursor(Qt.PointingHandCursor)
            check.toggled.connect(lambda _c: self._changed("combo"))
            combo_layout.addWidget(check)
            self.mod_checks[name] = check
        self.combo_key_edit = KeyCaptureEdit(combo_row)
        self.combo_key_edit.setPlaceholderText("主键")
        self.combo_key_edit.token_changed.connect(lambda _t: self._changed("combo"))
        combo_layout.addWidget(self.combo_key_edit, 1)
        self._add_row("combo", "组合键", combo_row)

        # ---- 时间 ----
        self.start_field = ClockEdit(inner)
        self.start_field.valueChanged.connect(lambda _ms: self._changed("start"))
        self._add_row("start", "起始", self.start_field)

        self.duration_field = NumberField(0, 600000, 0, inner, step=10)
        self.duration_field.valueChanged.connect(lambda _v: self._changed("duration"))
        self._add_row("duration", "持续",
                      self._wrap_ms(self.duration_field, "ms"))

        # ---- 高级：无限连击 ----
        adv_row = QWidget(inner)
        adv_layout = QHBoxLayout(adv_row)
        adv_layout.setContentsMargins(0, 0, 0, 0)
        adv_layout.setSpacing(8)
        self.chk_infinite = QCheckBox("无限连击", adv_row)
        self.chk_infinite.setCursor(Qt.PointingHandCursor)
        self.chk_infinite.toggled.connect(lambda _c: self._changed("infinite"))
        adv_layout.addWidget(self.chk_infinite)
        self.repeat_field = NumberField(10, 1000, 50, adv_row, step=10)
        self.repeat_field.valueChanged.connect(lambda _v: self._changed("infinite"))
        adv_layout.addWidget(self.repeat_field)
        unit = QLabel("ms 间隔", adv_row)
        unit.setObjectName("FormLabel")
        adv_layout.addWidget(unit)
        adv_layout.addStretch(1)
        self._add_row("advanced", "高级", adv_row)

        grid.setRowStretch(self._row_index, 1)
        scroll.setWidget(inner)
        layout.addWidget(scroll, 1)

        # ---------------- 底部按钮 ----------------
        self._foot_insert = QWidget(pane)
        foot_layout = QHBoxLayout(self._foot_insert)
        foot_layout.setContentsMargins(14, 10, 14, 12)
        foot_layout.setSpacing(8)
        self.btn_done = QPushButton("✓ 完成", self._foot_insert)
        self.btn_done.setObjectName("PrimaryButton")
        self.btn_done.setCursor(Qt.PointingHandCursor)
        self.btn_done.clicked.connect(self._on_done)
        foot_layout.addWidget(self.btn_done, 1)
        self.btn_undo = QPushButton("↩ 撤销这次插入", self._foot_insert)
        self.btn_undo.setObjectName("SecondaryButton")
        self.btn_undo.setCursor(Qt.PointingHandCursor)
        self.btn_undo.clicked.connect(
            lambda: self.undo_insert_requested.emit(self._inserted_row))
        foot_layout.addWidget(self.btn_undo)
        layout.addWidget(self._foot_insert)

        self._foot_form = QWidget(pane)
        form_foot = QHBoxLayout(self._foot_form)
        form_foot.setContentsMargins(14, 10, 14, 12)
        form_foot.setSpacing(8)
        self.btn_run = QPushButton("▶ 只执行这步", self._foot_form)
        self.btn_run.setObjectName("SecondaryButton")
        self.btn_run.setCursor(Qt.PointingHandCursor)
        self.btn_run.clicked.connect(lambda: self.run_requested.emit(self._row))
        form_foot.addWidget(self.btn_run)
        self.btn_duplicate = QPushButton("⧉ 复制", self._foot_form)
        self.btn_duplicate.setObjectName("SecondaryButton")
        self.btn_duplicate.setCursor(Qt.PointingHandCursor)
        self.btn_duplicate.clicked.connect(
            lambda: self.duplicate_requested.emit(self._row))
        form_foot.addWidget(self.btn_duplicate)
        self.btn_split = QPushButton("拆成单击", self._foot_form)
        self.btn_split.setObjectName("SecondaryButton")
        self.btn_split.setCursor(Qt.PointingHandCursor)
        self.btn_split.setToolTip("把这一步的 N 连击拆成 N 个独立的单击步骤（拆开后不会再被自动合并）")
        self.btn_split.clicked.connect(lambda: self.split_requested.emit(self._row))
        form_foot.addWidget(self.btn_split)
        form_foot.addStretch(1)
        self.btn_delete = QPushButton("删除", self._foot_form)
        self.btn_delete.setObjectName("DangerButton")
        self.btn_delete.setIcon(_make_icon(icons.ICON_TRASH, styles.ICON_ON_DANGER))
        self.btn_delete.setIconSize(QSize(15, 15))
        self.btn_delete.setCursor(Qt.PointingHandCursor)
        self.btn_delete.clicked.connect(
            lambda: self.delete_requested.emit(self._row))
        form_foot.addWidget(self.btn_delete)
        layout.addWidget(self._foot_form)
        return pane

    # ---------------- 表单行的小工具 ----------------
    def _add_row(self, key: str, label: str, field: QWidget) -> None:
        """加一行「标签 | 控件」；``key`` 用来按步骤类型整行显示 / 隐藏。"""
        caption = QLabel(label, self._grid.parentWidget())
        caption.setObjectName("FormLabel")
        caption.setFixedWidth(60)
        self._grid.addWidget(caption, self._row_index, 0)
        self._grid.addWidget(field, self._row_index, 1)
        self._rows[key] = field
        self._row_labels[key] = caption
        self._row_index += 1

    @staticmethod
    def _pair(left: QWidget, right: QWidget) -> QWidget:
        box = QWidget(left.parentWidget() if left.parentWidget() else None)
        lay = QHBoxLayout(box)
        lay.setContentsMargins(0, 0, 0, 0)
        lay.setSpacing(6)
        lay.addWidget(left, 1)
        lay.addWidget(right)
        return box

    @staticmethod
    def _wrap_ms(field: QWidget, suffix: str) -> QWidget:
        box = QWidget()
        lay = QHBoxLayout(box)
        lay.setContentsMargins(0, 0, 0, 0)
        lay.setSpacing(6)
        lay.addWidget(field, 1)
        label = QLabel(suffix, box)
        label.setObjectName("FormLabel")
        lay.addWidget(label)
        return box

    def _set_row_visible(self, key: str, visible: bool) -> None:
        field = self._rows.get(key)
        label = self._row_labels.get(key)
        if field is not None:
            field.setVisible(visible)
        if label is not None:
            label.setVisible(visible)

    # ==================================================================
    # 表单：填充 / 读取
    # ==================================================================
    def _load_step(self, step: ep.Step) -> None:
        kind = step.kind
        tile = tile_for_step(step)
        self.action_combo.setCurrentIndex(
            max(0, self.action_combo.findData(tile.id)))

        first = _first_event(step)
        last = _last_event(step)
        is_click = kind in ("click", "multi")
        is_mouse = is_click or kind in ("move", "scroll")

        if is_click:
            self.button_combo.setCurrentIndex(
                max(0, self.button_combo.findData(
                    str(first.get("button") or "left"))))
            count = int(step.click_count or ep.click_count_from_events(step.events) or 1)
            self.clicks_field.setValue(max(3, count))
            self.hold_field.setValue(int(step.explicit_hold_ms or 0))
            self.coord_edit.setText(f"{int(first.get('x') or 0)}, {int(first.get('y') or 0)}")
        elif kind == "move":
            self.coord_edit.setText(f"{int(last.get('x') or 0)}, {int(last.get('y') or 0)}")
            self.start_coord_edit.setText(
                f"{int(first.get('x') or 0)}, {int(first.get('y') or 0)}")
        elif kind == "scroll":
            total_dx = sum(int(e.get("dx") or 0) for e in step.events)
            total_dy = sum(int(e.get("dy") or 0) for e in step.events)
            label = "上" if total_dy > 0 else ("下" if total_dy < 0 else
                                                  ("左" if total_dx < 0 else "右"))
            self.scroll_dir_combo.setCurrentIndex(max(0, self.scroll_dir_combo.findData(label)))
            self.scroll_amount.setValue(max(1, abs(total_dy or total_dx or 1)))
            self.coord_edit.setText(f"{int(first.get('x') or 0)}, {int(first.get('y') or 0)}")
        elif kind == "key":
            self.key_edit.set_token(str(first.get("key") or "vk:65"))
        elif kind == "combo":
            for name, check in self.mod_checks.items():
                check.setChecked(name in (step.modifiers or []))
            target = ep._combo_target_event(step.events) or {}  # noqa: SLF001
            self.combo_key_edit.set_token(str(target.get("key") or "vk:86"))

        self.start_field.set_value_ms(int(step.t_start))
        self.duration_field.setValue(max(0, int(step.t_end) - int(step.t_start)))
        self.chk_infinite.setChecked(bool(getattr(step, "infinite_repeat", False)))
        self.repeat_field.setValue(int(getattr(step, "repeat_interval_ms", 50)))
        self.repeat_field.setEnabled(self.chk_infinite.isChecked())
        self._apply_visibility(tile, count=self._click_count())
        self._set_row_visible("start_coord", kind == "move")
        # 只有连击步骤才能「拆成单击」
        self.btn_split.setVisible(is_click and (step.click_count or 0) >= 2)
        if is_click and (step.click_count or 0) >= 2:
            self.btn_split.setText(f"拆成 {step.click_count} 个单击")

    def _apply_visibility(self, tile: StepTile, *, count: int) -> None:
        kind = tile.kind
        is_click = kind == "click"
        # 行标签随类型变：鼠标移动的「坐标」行就是终点
        self._row_labels["coord"].setText("终点" if kind == "move" else "坐标")
        if kind == "move":
            tip = "终点：鼠标最后停下的位置，也就是步骤列表里「移动到 (x, y)」的那个坐标。"
            self.btn_pick.setToolTip("到屏幕上点一下，作为移动的终点")
        else:
            tip = "输入 x, y，或点「取点」到屏幕上取（一次写入 X 和 Y）。"
            self.btn_pick.setToolTip("到屏幕上点一下，取这个坐标")
        self.coord_edit.setToolTip(tip)
        self.btn_pick_start.setToolTip("到屏幕上点一下，作为移动的起点")
        self.start_coord_edit.setToolTip(
            "起点：鼠标从哪里开始移动。")
        self._set_row_visible("button", is_click)
        self._set_row_visible("clicks", is_click and tile.clicks >= 3)
        self._set_row_visible("hold", is_click)
        self._set_row_visible("coord", kind in ("click", "move", "scroll"))
        self._set_row_visible("scroll", kind == "scroll")
        self._set_row_visible("key", kind == "key")
        self._set_row_visible("combo", kind == "combo")
        self._set_row_visible("advanced", is_click)

    def _current_tile(self) -> StepTile:
        return TILE_BY_ID.get(str(self.action_combo.currentData()), TILE_BY_ID["l1"])

    def _click_count(self) -> int:
        tile = self._current_tile()
        if tile.clicks >= 3:
            return max(3, int(self.clicks_field.value()))
        return tile.clicks

    def _parse_coord(self, text: str) -> Optional[tuple[int, int]]:
        match = _COORD_RE.match(text or "")
        if not match:
            return None
        return int(match.group(1)), int(match.group(2))

    def _scroll_value(self) -> tuple[int, int]:
        label = str(self.scroll_dir_combo.currentData())
        amount = max(1, int(self.scroll_amount.value()))
        for name, _key, dx, dy in _SCROLL_DIRS:
            if name == label:
                return dx * amount, dy * amount
        return 0, amount

    def collect(self, source: str = "") -> StepEdit:
        """把表单读成 :class:`StepEdit`。

        ``source`` 是触发本次应用的字段名：起始时间 / 持续时长只在该字段
        自己改动时才写入（否则改动作后会把旧时长硬套回去）。
        """
        tile = self._current_tile()
        step = self._step
        old_kind = step.kind if step is not None else tile.kind
        same_family = self._same_family(tile.kind, old_kind)
        edit = StepEdit(kind=tile.kind)
        if tile.kind == "click":
            edit.kind = "multi" if self._click_count() >= 2 else "click"
            edit.button = str(self.button_combo.currentData())
            edit.click_count = self._click_count()
            edit.explicit_hold_ms = int(self.hold_field.value())
            edit.infinite_repeat = bool(self.chk_infinite.isChecked())
            edit.repeat_interval_ms = int(self.repeat_field.value())
        if tile.kind in ("click", "move", "scroll"):
            coord = self._parse_coord(self.coord_edit.text())
            if coord is not None:
                edit.x, edit.y = coord
        if tile.kind == "move" and self._rows["start_coord"].isVisible():
            # 单帧移动（录制时只有一个点）不显示起点行，只改终点；
            # 否则核心会把旧起点当成「起点 → 终点」生成两帧。
            start = self._parse_coord(self.start_coord_edit.text())
            if start is not None:
                edit.start_x, edit.start_y = start
        if tile.kind == "scroll":
            edit.dx, edit.dy = self._scroll_value()
        if tile.kind == "key":
            edit.key = self.key_edit.token() or "vk:65"
            edit.vk = _token_vk(edit.key)
        if tile.kind == "combo":
            mods = [name for name, check in self.mod_checks.items() if check.isChecked()]
            edit.modifiers = mods or ["Ctrl"]
            edit.key = self.combo_key_edit.token() or "vk:86"
            edit.vk = _token_vk(edit.key)
        if source == "start":
            edit.start_ms = self.start_field.value_ms()
        if source == "duration":
            edit.duration_ms = int(self.duration_field.value())
        # 同族编辑保留原有时间；跨族由主窗口用 make_step_events 重建
        edit.description = "" if same_family else "rebuild"
        return edit

    @staticmethod
    def _same_family(a: str, b: str) -> bool:
        if a in ("click", "multi") and b in ("click", "multi"):
            return True
        return a == b

    # ==================================================================
    # 交互
    # ==================================================================
    def _on_action_changed(self) -> None:
        if self._loading:
            return
        tile = self._current_tile()
        if tile.clicks >= 3 and int(self.clicks_field.value()) < 3:
            self.clicks_field.setValue(3)
        self._apply_visibility(tile, count=self._click_count())
        self._set_row_visible("start_coord", tile.kind == "move")
        self._changed("action")

    def _changed(self, source: str) -> None:
        """表单字段改动 → 立即应用到当前行。"""
        if self._loading or self._mode != "form" or not self._enabled:
            return
        if source == "coord" and self._parse_coord(self.coord_edit.text()) is None:
            return
        self.apply_requested.emit(self.collect(source))

    def _pick_point(self, target: QLineEdit) -> None:
        """全屏取点：一次点击同时写入 X 和 Y。"""
        from ui.screen_picker import pick_screen_point

        point = pick_screen_point(self)
        if point is None:
            return
        x, y = to_physical_point(point)
        self._loading = True
        target.setText(f"{x}, {y}")
        self._loading = False
        self._changed("coord" if target is self.coord_edit else "start_coord")

    def _on_done(self) -> None:
        """「✓ 完成」：新步骤留在脚本里，表单切回普通编辑态。"""
        self._inserted_row = -1
        self._foot_insert.setVisible(False)
        self._foot_form.setVisible(True)
        if self._step is not None:
            self.lbl_title.setText(
                f"步骤 {self._row + 1} · {step_title(self._step)}")


def cursor_position() -> tuple[int, int]:
    """当前指针位置（物理像素）：新插入的鼠标步骤默认落在指针所在处。"""
    point = QCursor.pos()
    return to_physical_point((point.x(), point.y()))


__all__ = ["StepInspector", "StepTile", "STEP_TILES", "TILE_BY_ID",
           "tile_for_step", "step_title", "edit_for_tile", "cursor_position"]
