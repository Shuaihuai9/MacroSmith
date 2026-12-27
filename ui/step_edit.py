"""步骤编辑的三个基础件（表单 / 检查器共用，不含任何弹窗）。

* :class:`StepEdit` —— 一份编辑结果，只带用户真正改过的字段；
* :func:`to_physical_point` —— 屏幕取点：Qt 逻辑坐标 → 物理像素；
* :class:`KeyCaptureEdit` —— 单键捕获输入框（聚焦后按任意键即录入）。

真正的编辑界面在 :mod:`ui.step_inspector`（步骤页右侧的属性面板）；
旧的「插入步骤 / 鼠标 / 移动 / 键盘 / 组合键」弹窗已随方案三删除。
"""

from __future__ import annotations

from dataclasses import dataclass
from typing import Optional

from PySide6.QtCore import QPoint, Qt, Signal
from PySide6.QtGui import QKeyEvent
from PySide6.QtWidgets import QLineEdit, QWidget

from core.hotkey_manager import display_name, normalize_token, probe_hotkey


@dataclass
class StepEdit:
    """编辑结果：只带用户真正改过的字段。"""

    kind: str                       # 新的步骤类型（click / multi / key / combo / move / scroll）
    x: Optional[int] = None
    y: Optional[int] = None
    button: Optional[str] = None
    click_count: Optional[int] = None
    key: Optional[str] = None
    vk: Optional[int] = None
    modifiers: Optional[list[str]] = None
    dx: Optional[int] = None
    dy: Optional[int] = None
    description: str = ""
    #: True 表示「把这个连击步骤拆成 N 个独立单击步骤」
    split_clicks: bool = False
    # ---- 时间（任务 2：从独立弹窗合并进来）----
    start_ms: Optional[int] = None        # 新的起始时间（None 表示不改）
    duration_ms: Optional[int] = None     # 新的持续时长（None 表示不改）
    # ---- 长按 + 无限连击（任务 3）----
    explicit_hold_ms: Optional[int] = None    # 长按持续时间（0=关闭）
    infinite_repeat: Optional[bool] = None    # 是否无限连击
    repeat_interval_ms: Optional[int] = None  # 连击间隔
    # ---- 鼠标移动：起始坐标（优化 2）----
    start_x: Optional[int] = None
    start_y: Optional[int] = None
    # ---- 步间空白间隔（第十一阶段）：None 表示用户没改 ----
    gap_before_ms: Optional[int] = None   # 与上一步的间隔（毫秒）
    gap_after_ms: Optional[int] = None    # 与下一步的间隔（毫秒；最后一步无此项）


def to_physical_point(point: tuple[int, int]) -> tuple[int, int]:
    """屏幕取点结果：Qt 逻辑坐标 → 物理像素。

    进程是 Per-Monitor DPI Aware（win_utils）+ Qt PassThrough 缩放，
    ScreenPicker 的 globalPosition 是逻辑像素；而录制/回放（pynput、
    SetCursorPos）用物理像素。显示缩放 ≠100% 时若不换算，取到的点
    回放会偏移缩放倍数（表现为「点击了其他坐标」）。
    """
    from PySide6.QtGui import QGuiApplication

    x, y = int(point[0]), int(point[1])
    screen = QGuiApplication.screenAt(QPoint(x, y))
    ratio = float(screen.devicePixelRatio()) if screen is not None else 1.0
    if ratio <= 0:
        ratio = 1.0
    return int(round(x * ratio)), int(round(y * ratio))


class KeyCaptureEdit(QLineEdit):
    """单键捕获输入框：聚焦后按任意键即录入。"""

    #: 键名变化时发出（token）；供编辑对话框实时刷新预览
    token_changed = Signal(str)

    def __init__(self, parent: QWidget | None = None) -> None:
        super().__init__(parent)
        self.setReadOnly(True)
        self.setAlignment(Qt.AlignCenter)
        self.setPlaceholderText("点击后按键")
        self.setToolTip("点击此框后按下要模拟的按键（如 A、F5、Enter）")
        self._token = "a"
        self._text_display = "A"
        self._set_display("a")

    def _set_display(self, token: str) -> None:
        self._token = normalize_token(token)
        self._text_display = display_name(self._token)
        self.setText(self._text_display)

    def set_token(self, token: str) -> None:
        """外部设置当前按键（不会触发 ``token_changed``，避免递归）。"""
        text = str(token or "").strip()
        if text and probe_hotkey(text):
            self._set_display(text)
        elif text:
            # 无法解析（例如老脚本里的未知键）：原样展示，避免静默丢失
            self._token = text
            self._text_display = display_name(text)
            self.setText(self._text_display)

    def token(self) -> str:
        return self._token

    def keyPressEvent(self, event: QKeyEvent) -> None:  # noqa: N802
        key = event.key()
        if key in (Qt.Key_Escape, Qt.Key_unknown):
            self.clearFocus()
            event.accept()
            return
        if key in (Qt.Key_Shift, Qt.Key_Control, Qt.Key_Alt, Qt.Key_Meta, Qt.Key_CapsLock):
            event.accept()
            return
        token = _token_from_event(event)
        if token and probe_hotkey(token):
            self._set_display(token)
            self.token_changed.emit(self._token)
        event.accept()


def _token_from_event(event: QKeyEvent) -> str:
    """把 Qt 按键事件转成键名 token（与热键设置页保持一致的规则）。"""
    key = event.key()
    if Qt.Key_F1 <= key <= Qt.Key_F35:
        return f"f{key - Qt.Key_F1 + 1}"
    specials = {
        Qt.Key_Space: "space", Qt.Key_Return: "enter", Qt.Key_Enter: "enter",
        Qt.Key_Tab: "tab", Qt.Key_Backspace: "backspace", Qt.Key_Delete: "delete",
        Qt.Key_Insert: "insert", Qt.Key_Home: "home", Qt.Key_End: "end",
        Qt.Key_PageUp: "page_up", Qt.Key_PageDown: "page_down",
        Qt.Key_Up: "up", Qt.Key_Down: "down", Qt.Key_Left: "left", Qt.Key_Right: "right",
        Qt.Key_Escape: "escape",
    }
    if key in specials:
        return specials[key]
    text = event.text() or ""
    if len(text) == 1 and not text.isspace():
        return text.lower()
    return ""
