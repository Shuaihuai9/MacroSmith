"""总开关按钮（2026-12-27 用户要求：由「已停用 | 已启用」两段改成一个按钮）。

一个按钮两种状态：

* **已启用**：蓝底白字（套用 ``PrimaryButton`` 的范式），按钮上写「已启用」；
* **已停用**：中性描边（套用 ``SecondaryButton``），按钮上写「已停用」。

点一下切换状态。对外的接口与原来的两段控件保持一致
（:attr:`changed` / :meth:`current` / :meth:`set_current`），页面代码不用改。
"""


from __future__ import annotations

from typing import Optional

from PySide6.QtCore import Qt, Signal
from PySide6.QtWidgets import QPushButton, QWidget

OFF_TEXT = "已停用"
ON_TEXT = "已启用"


class ToggleButton(QPushButton):
    """单个按钮的总开关：``0`` = 已停用，``1`` = 已启用。"""

    changed = Signal(int)

    def __init__(self, parent: Optional[QWidget] = None, on: bool = False) -> None:
        super().__init__(ON_TEXT if on else OFF_TEXT, parent)
        self.setObjectName("PrimaryButton" if on else "SecondaryButton")
        self.setCheckable(True)
        self.setCursor(Qt.PointingHandCursor)
        self._muted = False
        self.toggled.connect(self._on_toggled)
        self.setChecked(bool(on))

    def _on_toggled(self, checked: bool) -> None:
        self.setText(ON_TEXT if checked else OFF_TEXT)
        # 两套状态借用现成的按钮范式：换了 objectName 必须重新套一次样式才生效
        self.setObjectName("PrimaryButton" if checked else "SecondaryButton")
        style = self.style()
        style.unpolish(self)
        style.polish(self)
        if not self._muted:
            self.changed.emit(1 if checked else 0)

    def current(self) -> int:
        """当前状态：``0`` = 已停用，``1`` = 已启用。"""
        return 1 if self.isChecked() else 0

    def set_current(self, index: int, emit: bool = False) -> None:
        """设置状态（默认不触发 :attr:`changed`，``emit=True`` 才发）。"""
        self._muted = not emit
        try:
            self.setChecked(index == 1)
        finally:
            self._muted = False
