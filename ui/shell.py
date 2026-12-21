"""应用外壳（App Shell）：顶栏、Tab 导航、·· · 更多面板。

设计语言（DESIGN_LANGUAGE.md）§2 布局骨架 / §3 图标 / §4 按钮 / §7.3 菜单：

    ┌ 顶栏 52px：宏匠 wordmark │ 脚本 chip ▾ …… │ 主题切换 ··· 设置 ┐
    ├ Tab 行 40px：脚本 | 步骤 | 按键映射 | 快捷输入                 ┤
    ├ 主舞台 + 剪辑台 + 详情卡（页面内容）                            ┤
    └ 状态行 36px：chips + 热键                                     ┘

* 不再有左侧栏（旧 ``ui/sidebar.py`` 保留文件但不再使用）
* 顶栏右侧固定三枚图标钮：主题切换（日/月）、「···」更多、设置
* 「···」是一个弹出面板（``MorePanel``，Qt.Popup）：收纳 续录脚本 / 另存为 /
  打开脚本文件 / 重置指针 / 重设总时长 / 清空 / 关于
* 图标全部由 ``ui/icons.py`` QPainter 自绘（16/20 两档），在 paint 时读取
  ``styles`` token → 深浅主题自动跟随
"""

from __future__ import annotations

from PySide6.QtCore import QPoint, QRectF, QSize, Qt, Signal
from PySide6.QtGui import QColor, QFont, QPainter, QPen
from PySide6.QtWidgets import (QFrame, QHBoxLayout, QLabel, QPushButton,
                               QSizePolicy, QVBoxLayout, QWidget)

from ui import icons, styles

#: 顶栏高度（§2 冻结尺寸）
TOPBAR_HEIGHT = 52
#: Tab 行高度
TABBAR_HEIGHT = 40
#: 状态行高度
STATUSROW_HEIGHT = 36


# ---------------------------------------------------------------------------
# 图标钮（顶栏右侧 3 枚；32×32 热区，paint 时取当前主题色）
# ---------------------------------------------------------------------------
class IconActionButton(QPushButton):
    """透明图标钮：32×32 热区 + 20px 自绘图标，hover 浮 ``hoverBg``。

    自绘而非 QIcon：图标颜色在 paint 时读 ``styles`` token，
    切深浅主题后自动跟随，无需重建 pixmap。
    """

    def __init__(self, icon_name: str, tooltip: str = "",
                 parent: QWidget | None = None, icon_size: int = 20) -> None:
        super().__init__(parent)
        self._icon_name = icon_name
        self._icon_size = icon_size
        self._hover = False
        self._pressed = False
        self.setFixedSize(32, 32)
        self.setCursor(Qt.PointingHandCursor)
        self.setToolTip(tooltip)
        self.setFlat(True)
        # 自绘图标钮：全局 QPushButton 的 padding / min-height 会覆盖 setFixedSize，
        # 内联 QSS 把 32×32 写死（内联优先级高于应用级样式表）
        self.setStyleSheet(
            "background: transparent; border: none; padding: 0px;"
            " min-width: 32px; max-width: 32px; min-height: 32px; max-height: 32px;")
        self.setAttribute(Qt.WA_Hover, True)

    def set_icon(self, icon_name: str) -> None:
        if icon_name != self._icon_name:
            self._icon_name = icon_name
            self.update()

    # 用 paintEvent 完全接管绘制（QSS 不再参与）
    def enterEvent(self, event) -> None:  # noqa: N802
        self._hover = True
        self.update()
        super().enterEvent(event)

    def leaveEvent(self, event) -> None:  # noqa: N802
        self._hover = False
        self._pressed = False
        self.update()
        super().leaveEvent(event)

    def mousePressEvent(self, event) -> None:  # noqa: N802
        if event.button() == Qt.LeftButton:
            self._pressed = True
            self.update()
        super().mousePressEvent(event)

    def mouseReleaseEvent(self, event) -> None:  # noqa: N802
        self._pressed = False
        self.update()
        super().mouseReleaseEvent(event)

    def paintEvent(self, event) -> None:  # noqa: N802
        painter = QPainter(self)
        painter.setRenderHint(QPainter.Antialiasing, True)
        rect = QRectF(self.rect()).adjusted(0.5, 0.5, -0.5, -0.5)
        # 按钮统一带 1px 描边（2026-12-18）；与主题胶囊同样的浅底 + 描边语言
        if not self.isEnabled():
            bg = QColor(styles.BTN_DISABLED_BG)
            border = QColor(styles.BTN_DISABLED_BORDER)
        elif self._pressed or self._hover:
            bg = QColor(styles.HOVER_BG if self._hover else styles.BTN_GHOST_PRESS_BG)
            border = QColor(styles.ACCENT)
        else:
            bg = QColor(styles.SURFACE2)
            border = QColor(styles.BORDER_STRONG)
        painter.setPen(QPen(border, 1))
        painter.setBrush(bg)
        painter.drawRoundedRect(rect, 8, 8)
        color = QColor(styles.TEXT if self._hover else styles.TEXT_SECONDARY)
        if not self.isEnabled():
            color = QColor(styles.TEXT_MUTED)
        icon_rect = QRectF(0, 0, self._icon_size, self._icon_size)
        icon_rect.moveCenter(rect.center())
        icons.paint_icon(painter, self._icon_name, icon_rect, color)
        painter.end()


class ThemeToggleButton(QPushButton):
    """主题切换胶囊钮：「☾ 深色」/「☀ 浅色」。

    与齿轮状的「设置」图标钮区分开：带文字标签的胶囊 + 月相 / 太阳图标，
    一眼就能分辨是「切深浅色」还是「打开设置」。
    """

    def __init__(self, parent: QWidget | None = None) -> None:
        super().__init__(parent)
        self._icon_name = icons.ICON_MOON
        self._label = "深色"
        self._hover = False
        self._pressed = False
        self.setObjectName("ThemePill")
        self.setCursor(Qt.PointingHandCursor)
        self.setFixedHeight(32)
        self.setFlat(True)
        # 内联 QSS 写死高度（全局 QPushButton 的 padding/min-height 会覆盖 setFixedHeight）
        self.setStyleSheet(
            "background: transparent; border: none; padding: 0px;"
            " min-height: 32px; max-height: 32px;")
        self.setAttribute(Qt.WA_Hover, True)
        self.refresh()

    def refresh(self) -> None:
        """按当前主题决定「显示什么图标 / 文字 / 提示」。"""
        dark = styles.current_theme() == "dark"
        self._icon_name = icons.ICON_SUN if dark else icons.ICON_MOON
        self._label = "浅色" if dark else "深色"
        self.setToolTip(
            "切换到浅色模式（当前为深色）" if dark else "切换到深色模式（当前为浅色）")
        font = self.font()
        font.setPixelSize(12)
        width = self.fontMetrics().horizontalAdvance(self._label)
        # 左 10 边距 + 16 图标 + 6 间距 + 文字宽 + 右 12 边距
        self.setFixedWidth(10 + 16 + 6 + width + 12)
        self.update()

    def enterEvent(self, event) -> None:  # noqa: N802
        self._hover = True
        self.update()
        super().enterEvent(event)

    def leaveEvent(self, event) -> None:  # noqa: N802
        self._hover = False
        self._pressed = False
        self.update()
        super().leaveEvent(event)

    def mousePressEvent(self, event) -> None:  # noqa: N802
        if event.button() == Qt.LeftButton:
            self._pressed = True
            self.update()
        super().mousePressEvent(event)

    def mouseReleaseEvent(self, event) -> None:  # noqa: N802
        self._pressed = False
        self.update()
        super().mouseReleaseEvent(event)

    def paintEvent(self, event) -> None:  # noqa: N802
        painter = QPainter(self)
        painter.setRenderHint(QPainter.Antialiasing, True)
        rect = QRectF(self.rect()).adjusted(0.5, 0.5, -0.5, -0.5)
        bg = QColor(styles.HOVER_BG if (self._hover or self._pressed) else styles.SURFACE2)
        border = QColor(styles.ACCENT if self._hover else styles.BORDER)
        painter.setPen(QPen(border, 1))
        painter.setBrush(bg)
        painter.drawRoundedRect(rect, 16, 16)
        ink = QColor(styles.TEXT if self._hover else styles.TEXT_SECONDARY)
        icon_rect = QRectF(rect.left() + 10, rect.center().y() - 8, 16, 16)
        icons.paint_icon(painter, self._icon_name, icon_rect, ink)
        painter.setPen(ink)
        font = painter.font()
        font.setPixelSize(12)
        font.setWeight(QFont.Medium)
        painter.setFont(font)
        text_rect = QRectF(rect.left() + 10 + 16 + 6, rect.top(),
                           rect.width() - (10 + 16 + 6 + 10), rect.height())
        painter.drawText(text_rect, int(Qt.AlignVCenter | Qt.AlignLeft), self._label)
        painter.end()


# ---------------------------------------------------------------------------
# 顶栏
# ---------------------------------------------------------------------------
class TopBar(QWidget):
    """顶栏 52px：宏匠 wordmark │ 脚本 chip ▾ …… │ 主题 · ··· · 设置。"""

    theme_clicked = Signal()
    more_clicked = Signal()
    settings_clicked = Signal()

    def __init__(self, parent: QWidget | None = None) -> None:
        super().__init__(parent)
        self.setObjectName("TopBar")
        self.setFixedHeight(TOPBAR_HEIGHT)
        self.setSizePolicy(QSizePolicy.Expanding, QSizePolicy.Fixed)

        layout = QHBoxLayout(self)
        layout.setContentsMargins(16, 0, 12, 0)
        layout.setSpacing(10)

        # 品牌
        mark = QLabel("宏", self)
        mark.setObjectName("BrandMark")
        mark.setFixedSize(26, 26)
        mark.setAlignment(Qt.AlignCenter)
        layout.addWidget(mark)
        name = QLabel("宏匠", self)
        name.setObjectName("BrandName")
        layout.addWidget(name)

        layout.addSpacing(6)
        sep = QFrame(self)
        sep.setObjectName("TopBarSep")
        sep.setFixedSize(1, 20)
        layout.addWidget(sep)
        layout.addSpacing(2)

        # 脚本 chip 与新建钮由 MainWindow 传入（复用既有 script_name_edit）
        self._script_slot = QHBoxLayout()
        self._script_slot.setContentsMargins(0, 0, 0, 0)
        self._script_slot.setSpacing(6)
        layout.addLayout(self._script_slot, 1)

        # 右侧：主题切换胶囊（带文字，与齿轮设置钮明显区分）+ 「···」 + 设置
        self.btn_theme = ThemeToggleButton(self)
        self.btn_theme.clicked.connect(self.theme_clicked.emit)
        self.btn_more = IconActionButton(
            icons.ICON_MORE, "更多操作（重置指针 / 另存为 / 打开脚本文件 / 重设总时长 / 清空 / 关于）", self)
        self.btn_more.clicked.connect(self.more_clicked.emit)
        self.btn_settings = IconActionButton(
            icons.ICON_SETTINGS, "设置（快捷键方案 / 回放 / 录制 / 界面主题）", self)
        self.btn_settings.clicked.connect(self.settings_clicked.emit)
        layout.addWidget(self.btn_theme, 0, Qt.AlignVCenter)
        sep2 = QFrame(self)
        sep2.setObjectName("TopBarSep")
        sep2.setFixedSize(1, 20)
        layout.addWidget(sep2, 0, Qt.AlignVCenter)
        layout.addWidget(self.btn_more, 0, Qt.AlignVCenter)
        layout.addWidget(self.btn_settings, 0, Qt.AlignVCenter)

    def add_script_widgets(self, combo: QWidget, new_button: QWidget) -> None:
        """把脚本下拉 chip 与「新建脚本」按钮安放到顶栏（由 MainWindow 提供）。"""
        self._script_slot.addWidget(combo, 1)
        self._script_slot.addWidget(new_button, 0)

    def refresh_theme_icon(self) -> None:
        """按当前主题刷新 主题胶囊（浅色显示「☾ 深色」=切深色，深色显示「☀ 浅色」）。"""
        self.btn_theme.refresh()


# ---------------------------------------------------------------------------
# Tab 导航
# ---------------------------------------------------------------------------
class _TabButton(QPushButton):
    """下划线式 Tab：选中 = accent 文字 + 底部 2px accent 线。"""

    def __init__(self, text: str, tooltip: str = "",
                 parent: QWidget | None = None) -> None:
        super().__init__(text, parent)
        self.setObjectName("TabButton")
        self.setCheckable(True)
        self.setAutoExclusive(True)
        self.setCursor(Qt.PointingHandCursor)
        self.setToolTip(tooltip)
        self.setFixedHeight(TABBAR_HEIGHT)

    @property
    def is_active(self) -> bool:
        return self.isChecked()


class TabBar(QWidget):
    """Tab 行 40px：脚本 | 步骤 | 按键映射 | 快捷输入。

    四个 Tab 对应页码范围 0..3（PAGE_SCRIPTS / PAGE_RECORD / PAGE_KEYMAP /
    PAGE_QUICK）；设置与关于不占 Tab（顶栏图标 / 「···」菜单进入）。
    """

    library_clicked = Signal()
    record_clicked = Signal()
    keymap_clicked = Signal()
    quick_clicked = Signal()

    def __init__(self, parent: QWidget | None = None) -> None:
        super().__init__(parent)
        self.setObjectName("TabBar")
        self.setFixedHeight(TABBAR_HEIGHT)
        self.setSizePolicy(QSizePolicy.Expanding, QSizePolicy.Fixed)

        layout = QHBoxLayout(self)
        layout.setContentsMargins(16, 0, 16, 0)
        layout.setSpacing(4)

        self.btn_library = _TabButton(
            "脚本", "脚本库\n浏览、加载、重命名、删除脚本 · 循环与回放控制", self)
        self.btn_record = _TabButton(
            "步骤", "录制与步骤编辑\n录制 · 剪辑台 · 插入/编辑/批量操作", self)
        self.btn_keymap = _TabButton(
            "按键映射", "按键映射\n窗口内一个键对应一个鼠标动作", self)
        self.btn_quick = _TabButton(
            "快捷输入", "快捷输入\n把一段文本逐字符敲进当前输入框", self)

        self._buttons = {
            "library": self.btn_library,
            "record": self.btn_record,
            "keymap": self.btn_keymap,
            "quick": self.btn_quick,
        }
        for btn in self._buttons.values():
            layout.addWidget(btn)
        layout.addStretch(1)

        self.btn_library.clicked.connect(self.library_clicked.emit)
        self.btn_record.clicked.connect(self.record_clicked.emit)
        self.btn_keymap.clicked.connect(self.keymap_clicked.emit)
        self.btn_quick.clicked.connect(self.quick_clicked.emit)

    def set_active(self, key: str) -> None:
        """高亮当前选中的 Tab；``key`` 为空 / 非 Tab 页（设置、关于）时全不选中。"""
        for name, btn in self._buttons.items():
            btn.setChecked(name == key)

    def active_key(self) -> str:
        for name, btn in self._buttons.items():
            if btn.isChecked():
                return name
        return ""


# ---------------------------------------------------------------------------
# 「···」更多面板（§7.3 菜单卡）
# ---------------------------------------------------------------------------
class MenuIconButton(QPushButton):
    """菜单行按钮：16px 图标 + 13px 文字（左对齐），高度 34。"""

    def __init__(self, text: str, icon_name: str, tooltip: str = "",
                 danger: bool = False, parent: QWidget | None = None) -> None:
        super().__init__(text, parent)
        self.setObjectName("MenuRowDanger" if danger else "MenuRow")
        self._icon_name = icon_name
        self._danger = danger
        self.setFixedHeight(34)
        self.setCursor(Qt.PointingHandCursor)
        self.setToolTip(tooltip)
        self.setFlat(True)
        self.setStyleSheet("background: transparent; border: none; text-align: left;")

    def paintEvent(self, event) -> None:  # noqa: N802
        painter = QPainter(self)
        painter.setRenderHint(QPainter.Antialiasing, True)
        rect = QRectF(self.rect())
        hovered = self.underMouse() and self.isEnabled()
        if hovered:
            painter.setPen(Qt.NoPen)
            painter.setBrush(QColor(styles.HOVER_BG))
            painter.drawRoundedRect(rect.adjusted(4, 1, -4, -1), 6, 6)
        if not self.isEnabled():
            color = QColor(styles.TEXT_MUTED)
        elif self._danger:
            color = QColor(styles.DANGER)
        else:
            color = QColor(styles.TEXT)
        icon_rect = QRectF(12, (rect.height() - 16) / 2.0, 16, 16)
        icons.paint_icon(painter, self._icon_name, icon_rect, color)
        painter.setPen(color)
        font = painter.font()
        font.setPixelSize(13)
        painter.setFont(font)
        text_rect = rect.adjusted(38, 0, -12, 0)
        painter.drawText(text_rect, int(Qt.AlignVCenter | Qt.AlignLeft), self.text())
        painter.end()


class MorePanel(QFrame):
    """顶栏「···」弹出的菜单卡（Qt.Popup）：重置指针 / 另存为 / 打开文件夹 /
    重设总时长 / 清空 / 关于（「续录脚本」已移到步骤编辑按钮栏）。

    内部全是真正的 QPushButton（``MenuIconButton``），由 MainWindow 接线。
    """

    def __init__(self, parent: QWidget | None = None) -> None:
        super().__init__(parent, Qt.Popup)
        self.setObjectName("MorePanel")
        self.setAttribute(Qt.WA_StyledBackground, True)
        self.setFixedWidth(232)

        layout = QVBoxLayout(self)
        layout.setContentsMargins(6, 6, 6, 6)
        layout.setSpacing(2)

        title = QLabel("更多操作", self)
        title.setObjectName("MorePanelTitle")
        layout.addWidget(title)

        # 注：「续录脚本」已移到「步骤编辑」按钮栏（ui/event_list.py），不在此面板
        self.btn_reset_step = MenuIconButton(
            "重置指针", icons.ICON_REFRESH,
            "模式二：把步骤指针复位到开头", parent=self)
        self.btn_save_as = MenuIconButton(
            "另存为…", icons.ICON_SAVE,
            "把当前脚本另存为新的文件", parent=self)
        self.btn_load = MenuIconButton(
            "打开脚本文件", icons.ICON_FOLDER,
            "在资源管理器中打开脚本存放文件夹", parent=self)
        self.btn_duration = MenuIconButton(
            "重设总时长…", icons.ICON_TIMELINE,
            "输入目标总时长，把整段脚本的步骤均匀重排", parent=self)

        self._sep1 = self._make_sep()
        self.btn_clear = MenuIconButton(
            "清空", icons.ICON_TRASH,
            "清空当前脚本的全部步骤", danger=True, parent=self)
        self._sep2 = self._make_sep()
        self.btn_about = MenuIconButton(
            "关于宏匠", icons.ICON_ABOUT, "查看版本与功能概览", parent=self)

        for widget in (self.btn_reset_step,
                       self.btn_save_as, self.btn_load, self.btn_duration,
                       self._sep1, self.btn_clear, self._sep2, self.btn_about):
            layout.addWidget(widget)

        # 兼容：旧代码/测试按 objectName 找危险按钮
        self.btn_clear.setObjectName("DangerButton")
        self.btn_clear._danger = True

    def _make_sep(self) -> QWidget:
        sep = QFrame(self)
        sep.setObjectName("MenuSep")
        sep.setFixedHeight(1)
        return sep

    def popup_at(self, global_pos: QPoint) -> None:
        """在按钮下方弹出（自动贴边）。"""
        self.adjustSize()
        x = global_pos.x() - self.width() + 16
        self.move(max(0, x), global_pos.y() + 4)
        self.show()
