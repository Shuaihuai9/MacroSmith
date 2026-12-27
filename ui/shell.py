"""应用外壳（App Shell）：顶栏（含文字 Tab）、传输条、「···」更多面板。

方案三「工作台」（2026-12-27，``gui_redesign2/index.html`` 的 ``mainP3``）：

    ┌ 顶栏 52px：宏匠 │ 脚本 chip ▾ │ 未保存 ……  [步骤][脚本库][按键映射][快捷输入][设置] │ ☾ ··· ┐
    ├ 传输条 54px：● 录制  ▶ 回放  ‖ 暂停  ■ 停止   ● 空闲 · 7 步 · 1.48s        [回放设置 ▾] ┤
    ├ 页面内容（步骤页 = 录制范围 chip 行 + 左列表 / 右共用编辑区）                       ┤
    └ 状态行 36px：模式 / 步骤 / 轮次 / 消息 / 事件数 / 热键                              ┘

* 顶栏 5 个**文字 Tab**（选中 = 实心蓝底白字，未选 = 灰字）；设置从齿轮图标变成 Tab
* **传输条**（``TransportBar``）在任何页面常驻：录制 / 回放 / 暂停 / 停止 1 击可达，
  录制与回放各有一套暂停 / 停止按钮（对象不变、接线不变），用 ``QStackedWidget``
  共用同一个位置，按状态切换显示哪一套
* 旧的 230px「主舞台」大圆钮（``ui/stage.py``）退场，状态灯 + 摘要文字取代进度环
* 图标全部由 ``ui/icons.py`` QPainter 自绘，paint 时读 ``styles`` token → 深浅主题自动跟随
"""


from __future__ import annotations

from PySide6.QtCore import (QEasingCurve, QPoint, QRectF, QSize, Qt,
                            QVariantAnimation, Signal)
from PySide6.QtGui import QColor, QFont, QPainter, QPen
from PySide6.QtWidgets import (QFrame, QHBoxLayout, QLabel, QPushButton,
                               QSizePolicy, QStackedWidget, QVBoxLayout,
                               QWidget)

from ui import icons, styles

#: 顶栏高度（§2 冻结尺寸；文字 Tab 并入顶栏）
TOPBAR_HEIGHT = 52
#: 顶栏内文字 Tab 的高度
TABBAR_HEIGHT = 36
#: 传输条高度（录制 / 回放 / 暂停 / 停止 + 状态灯，任何页面常驻）
TRANSPORT_HEIGHT = 54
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
# 顶栏（品牌 + 脚本 chip + 未保存徽标 + 文字 Tab + 主题 / 更多）
# ---------------------------------------------------------------------------
class TopBar(QWidget):
    """顶栏 52px：宏匠 │ 脚本 chip ▾ │ 未保存 …… [5 个文字 Tab] │ 主题 ···。"""

    theme_clicked = Signal()
    more_clicked = Signal()
    #: 「设置」现在是顶栏文字 Tab；这个信号由 :class:`TabBar` 桥接过来（外部接线不变）
    settings_clicked = Signal()

    def __init__(self, parent: QWidget | None = None) -> None:
        super().__init__(parent)
        self.setObjectName("TopBar")
        self.setFixedHeight(TOPBAR_HEIGHT)
        self.setSizePolicy(QSizePolicy.Expanding, QSizePolicy.Fixed)

        layout = QHBoxLayout(self)
        layout.setContentsMargins(16, 0, 10, 0)
        layout.setSpacing(8)

        # 品牌
        mark = QLabel("宏", self)
        mark.setObjectName("BrandMark")
        mark.setFixedSize(26, 26)
        mark.setAlignment(Qt.AlignCenter)
        layout.addWidget(mark)
        name = QLabel("宏匠", self)
        name.setObjectName("BrandName")
        layout.addWidget(name)
        self._brand_name = name

        layout.addSpacing(4)
        sep = QFrame(self)
        sep.setObjectName("TopBarSep")
        sep.setFixedSize(1, 20)
        layout.addWidget(sep)
        layout.addSpacing(2)

        # 脚本 chip 与新建钮由 MainWindow 传入（复用既有 script_name_edit）
        self._script_slot = QHBoxLayout()
        self._script_slot.setContentsMargins(0, 0, 0, 0)
        self._script_slot.setSpacing(6)
        layout.addLayout(self._script_slot, 0)
        self._new_button: QPushButton | None = None
        self._new_button_text = ""
        self._new_button_tip = ""
        self._compact = False

        # 「未保存」徽标：虚线描边的中性徽标，有未写盘的改动时才出现
        self.unsaved_badge = QLabel("未保存", self)
        self.unsaved_badge.setObjectName("UnsavedBadge")
        self.unsaved_badge.setToolTip("当前脚本有尚未写回磁盘的修改")
        self.unsaved_badge.setVisible(False)
        layout.addWidget(self.unsaved_badge)

        layout.addStretch(1)

        # 5 个文字 Tab：步骤 / 脚本库 / 按键映射 / 快捷输入 / 设置
        self.tab_bar = TabBar(self)
        self.tab_bar.settings_clicked.connect(self.settings_clicked.emit)
        layout.addWidget(self.tab_bar)

        # 右侧：主题切换胶囊（带文字）+「···」
        sep2 = QFrame(self)
        sep2.setObjectName("TopBarSep")
        sep2.setFixedSize(1, 20)
        layout.addWidget(sep2, 0, Qt.AlignVCenter)
        self.btn_theme = ThemeToggleButton(self)
        self.btn_theme.clicked.connect(self.theme_clicked.emit)
        self.btn_more = IconActionButton(
            icons.ICON_MORE, "更多操作（重置指针 / 另存为 / 打开脚本文件 / 重设总时长 / 清空 / 关于）", self)
        self.btn_more.clicked.connect(self.more_clicked.emit)
        layout.addWidget(self.btn_theme, 0, Qt.AlignVCenter)
        layout.addWidget(self.btn_more, 0, Qt.AlignVCenter)

    def add_script_widgets(self, combo: QWidget, new_button: QWidget) -> None:
        """把脚本下拉 chip 与「新建脚本」按钮安放到顶栏（由 MainWindow 提供）。"""
        self._script_slot.addWidget(combo, 1)
        if new_button is not None:
            self._new_button = new_button
            self._new_button_text = new_button.text()
            self._new_button_tip = new_button.toolTip()
            self._script_slot.addWidget(new_button, 0)

    #: 顶栏窄于此宽度时进入紧凑模式（窗口最小 820）：藏起「宏匠」字样，
    #: 「新建脚本」只留 + 号，把宽度让给 5 个文字 Tab，免得 Tab 被压到裁字
    COMPACT_WIDTH = 980

    def _apply_compact(self, compact: bool) -> None:
        """紧凑模式开 / 关（见 :attr:`COMPACT_WIDTH`）。"""
        compact = bool(compact)
        if compact == self._compact:
            return
        self._compact = compact
        self._brand_name.setVisible(not compact)
        button = self._new_button
        if button is not None:
            button.setText("" if compact else self._new_button_text)
            button.setToolTip(self._new_button_tip)
            button.setAccessibleName(self._new_button_text)
            button.setIconSize(button.iconSize())

    @property
    def compact(self) -> bool:
        """顶栏当前是否处于紧凑模式（测试探针）。"""
        return self._compact

    def resizeEvent(self, event) -> None:  # noqa: N802
        super().resizeEvent(event)
        self._apply_compact(self.width() < self.COMPACT_WIDTH)

    def set_unsaved(self, unsaved: bool) -> None:
        """显示 / 隐藏「未保存」徽标。"""
        self.unsaved_badge.setVisible(bool(unsaved))

    def refresh_theme_icon(self) -> None:
        """按当前主题刷新 主题胶囊（浅色显示「☾ 深色」=切深色，深色显示「☀ 浅色」）。"""
        self.btn_theme.refresh()


# ---------------------------------------------------------------------------
# 文字 Tab（并入顶栏）
# ---------------------------------------------------------------------------
class _TabButton(QPushButton):
    """胶囊式文字 Tab：选中 = 实心强调蓝 + 白字；未选 = 灰字透明底。"""

    def __init__(self, text: str, tooltip: str = "",
                 parent: QWidget | None = None) -> None:
        super().__init__(text, parent)
        self.setObjectName("TopTab")
        self.setCheckable(True)
        self.setAutoExclusive(True)
        self.setCursor(Qt.PointingHandCursor)
        self.setToolTip(tooltip)
        self.setFixedHeight(30)
        # 文字 Tab 不参与被压窄：宽度不够时由顶栏进紧凑模式让位（见 TopBar）
        self.setMinimumWidth(self.sizeHint().width())

    @property
    def is_active(self) -> bool:
        return self.isChecked()


class TabBar(QWidget):
    """顶栏里的 5 个文字 Tab：步骤 | 脚本库 | 按键映射 | 快捷输入 | 设置。

    ``_buttons`` 的顺序就是界面上的显示顺序（``record`` 在最前）；
    页码仍由 ``PAGE_*`` 常量决定，二者互不影响。
    """

    library_clicked = Signal()
    record_clicked = Signal()
    keymap_clicked = Signal()
    quick_clicked = Signal()
    settings_clicked = Signal()

    def __init__(self, parent: QWidget | None = None) -> None:
        super().__init__(parent)
        self.setObjectName("TopTabBar")
        self.setFixedHeight(TABBAR_HEIGHT)
        self.setSizePolicy(QSizePolicy.Maximum, QSizePolicy.Fixed)

        layout = QHBoxLayout(self)
        layout.setContentsMargins(0, 0, 0, 0)
        layout.setSpacing(4)

        self.btn_record = _TabButton(
            "步骤", "步骤\n录制 · 步骤列表 · 插入/编辑/批量操作", self)
        self.btn_library = _TabButton(
            "脚本库", "脚本库\n浏览、加载、重命名、删除脚本", self)
        self.btn_keymap = _TabButton(
            "按键映射", "按键映射\n窗口内一个键对应一个鼠标 / 键盘动作", self)
        self.btn_quick = _TabButton(
            "快捷输入", "快捷输入\n把一段文本逐字符敲进当前输入框", self)
        self.btn_settings = _TabButton(
            "设置", "设置\n快捷键方案 · 录制与回放 · 智能合并 · 界面主题", self)

        self._buttons = {
            "record": self.btn_record,
            "library": self.btn_library,
            "keymap": self.btn_keymap,
            "quick": self.btn_quick,
            "settings": self.btn_settings,
        }
        for btn in self._buttons.values():
            layout.addWidget(btn)

        self.btn_record.clicked.connect(self.record_clicked.emit)
        self.btn_library.clicked.connect(self.library_clicked.emit)
        self.btn_keymap.clicked.connect(self.keymap_clicked.emit)
        self.btn_quick.clicked.connect(self.quick_clicked.emit)
        self.btn_settings.clicked.connect(self.settings_clicked.emit)

    def set_active(self, key: str) -> None:
        """高亮当前选中的 Tab；``key`` 为空 / 非 Tab 页（关于）时全不选中。"""
        if not key:
            # autoExclusive 不许把「当前选中的那一枚」直接取消勾选：
            # 先摘掉互斥，清空，再装回去
            for btn in self._buttons.values():
                btn.setAutoExclusive(False)
            for btn in self._buttons.values():
                btn.setChecked(False)
            for btn in self._buttons.values():
                btn.setAutoExclusive(True)
            return
        if not key:
            # autoExclusive 不许把「当前选中的那一枚」直接取消勾选：
            # 先摘掉互斥，全部清空，再把互斥装回去
            for btn in self._buttons.values():
                btn.setAutoExclusive(False)
            for btn in self._buttons.values():
                btn.setChecked(False)
            for btn in self._buttons.values():
                btn.setAutoExclusive(True)
            return
        for name, btn in self._buttons.items():
            btn.setChecked(name == key)

    def active_key(self) -> str:
        for name, btn in self._buttons.items():
            if btn.isChecked():
                return name
        return ""


# ---------------------------------------------------------------------------
# 传输条（任何页面常驻：录制 / 回放 / 暂停 / 停止 + 状态灯 + 回放设置）
# ---------------------------------------------------------------------------
class StateLamp(QWidget):
    """状态灯（10px）：录制中 = 红点呼吸（全场唯一常驻动画）；录制暂停 = 红点常亮；
    回放中 / 回放暂停 = 蓝；空闲 = 灰。"""

    PALETTE = {
        "recording": "danger", "record_paused": "danger",
        "replaying": "accent", "paused": "accent",
    }

    def __init__(self, parent: QWidget | None = None) -> None:
        super().__init__(parent)
        self._phase = 0.0
        self._key = "idle"
        self.setFixedSize(18, 18)
        self.setAttribute(Qt.WA_TransparentForMouseEvents, True)
        self._anim = QVariantAnimation(self)
        self._anim.setStartValue(0.0)
        self._anim.setEndValue(1.0)
        self._anim.setDuration(2000)
        self._anim.setEasingCurve(QEasingCurve.InOutSine)
        self._anim.setLoopCount(-1)
        self._anim.valueChanged.connect(self._on_phase)

    def set_state(self, key: str) -> None:
        self._key = key if key in self.PALETTE else "idle"
        if self._key == "recording":
            if self._anim.state() != QVariantAnimation.Running:
                self._anim.start()
        else:
            self._anim.stop()
            self._phase = 0.0
        self.update()

    @property
    def pulse_running(self) -> bool:
        """录制呼吸动画是否在跑（测试探针：录制时必须有、停止后必须没有）。"""
        return self._anim.state() == QVariantAnimation.Running

    def _on_phase(self, value) -> None:
        self._phase = float(value)
        self.update()

    def paintEvent(self, event) -> None:  # noqa: N802
        painter = QPainter(self)
        painter.setRenderHint(QPainter.Antialiasing, True)
        center = QRectF(self.rect()).center()
        token = self.PALETTE.get(self._key)
        if token == "danger":
            color = QColor(styles.RECORD_RED)
        elif token == "accent":
            color = QColor(styles.ACCENT)
        else:
            color = QColor(styles.TEXT_MUTED)
            color.setAlphaF(0.55)
        if self._key == "recording":
            glow = QColor(color)
            strength = 1.0 - abs(0.5 - self._phase) * 2.0
            glow.setAlphaF(0.10 + 0.26 * strength)
            painter.setPen(Qt.NoPen)
            painter.setBrush(glow)
            radius = 4.0 + 2.6 * self._phase
            painter.drawEllipse(center, radius * 1.7, radius * 1.7)
        painter.setPen(Qt.NoPen)
        painter.setBrush(color)
        painter.drawEllipse(center, 4.2, 4.2)
        painter.end()


class _SwapStack(QStackedWidget):
    """录制 / 回放两套按钮共用一个位置。

    ``QStackedWidget`` 默认只给「当前那一页」摆几何，且切页时不重新摆
    （实测量过：先显示的那一套会停在布局生效前的 100px 宽，被 92px 的槽位裁掉）。
    这里让每一页始终铺满整个槽位，切到谁都是完整的一枚按钮。
    """

    def __init__(self, parent: QWidget | None = None) -> None:
        super().__init__(parent)
        self.currentChanged.connect(lambda _i: self._arrange())

    def _arrange(self) -> None:
        for index in range(self.count()):
            self.widget(index).setGeometry(self.rect())

    def resizeEvent(self, event) -> None:  # noqa: N802
        super().resizeEvent(event)
        self._arrange()

    def showEvent(self, event) -> None:  # noqa: N802
        super().showEvent(event)
        self._arrange()


def format_elapsed(ms: int) -> str:
    """毫秒 → ``m:ss``（传输条上的录制计时）。"""
    total = max(0, int(ms)) // 1000
    return f"{total // 60}:{total % 60:02d}"


class TransportBar(QWidget):
    """传输条：录制 / 回放 / 暂停 / 停止 + 状态灯 + 摘要 + 「回放设置 ▾」弹出面板。

    按钮对象由本组件创建并暴露（``btn_start_record`` 等），MainWindow 把别名挂到
    ``self.btn_*`` 上，既有的信号接线与可用性刷新一行不用改。

    暂停与停止各只有**一个位置**，但录制 / 回放是两套按钮：用 ``QStackedWidget``
    叠放，``set_state()`` 负责把属于当前状态的那一枚翻到最上面。
    """

    def __init__(self, parent: QWidget | None = None) -> None:
        super().__init__(parent)
        self.setObjectName("TransportBar")
        self.setAttribute(Qt.WA_StyledBackground, True)
        self.setFixedHeight(TRANSPORT_HEIGHT)
        self.setSizePolicy(QSizePolicy.Expanding, QSizePolicy.Fixed)
        self._state = "idle"
        self._idle_summary = ""
        self._record_text = ""
        self._replay_playing = ""
        self._replay_paused = ""

        layout = QHBoxLayout(self)
        layout.setContentsMargins(styles.CONTENT_MARGIN, 0, 12, 0)
        layout.setSpacing(8)

        self.btn_start_record = QPushButton("● 录制", self)
        self.btn_start_record.setObjectName("RecordButton")
        self.btn_start_record.setToolTip("开始录制（全新录制，会覆盖当前步骤列表）")
        self.btn_start_play = QPushButton("▶ 回放", self)
        self.btn_start_play.setObjectName("PlayButton")
        self.btn_start_play.setToolTip("开始原速回放（从暂停处继续）")
        for btn in (self.btn_start_record, self.btn_start_play):
            btn.setCursor(Qt.PointingHandCursor)
            btn.setMinimumWidth(92)
            layout.addWidget(btn)

        self.pause_stack = _SwapStack(self)
        self.pause_stack.setFixedSize(92, 30)
        self.btn_pause_record = QPushButton("暂停录制", self.pause_stack)
        self.btn_pause_play = QPushButton("暂停回放", self.pause_stack)
        self.stop_stack = _SwapStack(self)
        self.stop_stack.setFixedSize(92, 30)
        self.btn_stop_record = QPushButton("停止录制", self.stop_stack)
        self.btn_stop_play = QPushButton("停止回放", self.stop_stack)
        self.btn_pause_record.setToolTip("暂停 / 继续录制（暂停期间的输入不会记入脚本）")
        self.btn_stop_record.setToolTip("停止录制并保存事件序列")
        self.btn_pause_play.setToolTip("暂停 / 继续回放")
        self.btn_stop_play.setToolTip("停止回放并把执行指针归零")
        for btn in (self.btn_pause_record, self.btn_pause_play,
                    self.btn_stop_record, self.btn_stop_play):
            btn.setObjectName("TransportSecondary")
            btn.setCursor(Qt.PointingHandCursor)
        self.pause_stack.addWidget(self.btn_pause_record)
        self.pause_stack.addWidget(self.btn_pause_play)
        self.stop_stack.addWidget(self.btn_stop_record)
        self.stop_stack.addWidget(self.btn_stop_play)
        layout.addWidget(self.pause_stack)
        layout.addWidget(self.stop_stack)

        self.lamp = StateLamp(self)
        layout.addWidget(self.lamp, 0, Qt.AlignVCenter)
        self.status_label = QLabel("空闲", self)
        self.status_label.setObjectName("TransportStatus")
        self.status_label.setSizePolicy(QSizePolicy.Ignored, QSizePolicy.Preferred)
        self.status_label.setMinimumWidth(80)
        layout.addWidget(self.status_label, 1)

        # 「回放设置 ▾」：弹出面板里放回放模式 / 循环 / 轮数（控件由脚本库页提供）
        self.btn_play_settings = QPushButton("回放设置 ▾", self)
        self.btn_play_settings.setObjectName("TransportSecondary")
        self.btn_play_settings.setCursor(Qt.PointingHandCursor)
        self.btn_play_settings.setToolTip("回放模式（原速 / 单步）、循环方式与轮数")
        self.btn_play_settings.setFixedHeight(30)
        layout.addWidget(self.btn_play_settings)
        self.play_settings_panel = QFrame(self, Qt.Popup)
        self.play_settings_panel.setObjectName("MorePanel")
        self.play_settings_panel.setAttribute(Qt.WA_StyledBackground, True)
        panel_layout = QVBoxLayout(self.play_settings_panel)
        panel_layout.setContentsMargins(12, 10, 12, 12)
        panel_layout.setSpacing(8)
        self._settings_slot = QVBoxLayout()
        self._settings_slot.setContentsMargins(0, 0, 0, 0)
        self._settings_slot.setSpacing(8)
        panel_layout.addLayout(self._settings_slot)
        self.btn_play_settings.clicked.connect(self.toggle_play_settings)

    # ------------------------------------------------------------------
    # 回放设置弹出面板
    # ------------------------------------------------------------------
    def attach_play_settings(self, *widgets: QWidget) -> None:
        """把回放模式 / 循环 / 轮数控件装进「回放设置」面板（控件所有权不变）。"""
        for widget in widgets:
            self._settings_slot.addWidget(widget)

    def toggle_play_settings(self) -> None:
        panel = self.play_settings_panel
        if panel.isVisible():
            panel.hide()
            return
        panel.adjustSize()
        pos = self.mapToGlobal(self.btn_play_settings.geometry().bottomRight())
        panel.move(max(0, pos.x() - panel.width()), pos.y() + 6)
        panel.show()

    # ------------------------------------------------------------------
    # 状态与摘要
    # ------------------------------------------------------------------
    @property
    def state_key(self) -> str:
        return self._state

    def set_state(self, key: str) -> None:
        """切换五态之一（未知值回落 idle）：翻出对应的暂停 / 停止按钮并点亮状态灯。"""
        if key not in ("idle", "recording", "record_paused", "replaying", "paused"):
            key = "idle"
        self._state = key
        record_side = key in ("recording", "record_paused")
        self.pause_stack.setCurrentWidget(
            self.btn_pause_record if record_side else self.btn_pause_play)
        self.stop_stack.setCurrentWidget(
            self.btn_stop_record if record_side else self.btn_stop_play)
        self.lamp.set_state(key)
        # 状态前缀立刻换掉：不等下一次计时 / 进度刷新（否则切到录制后会有一拍
        # 仍写着「空闲」）。回放文案由 set_replay() 提供，没给过就先只写状态。
        if key == "idle":
            self._show(self._idle_summary or "未加载脚本")
        elif key in ("recording", "record_paused"):
            self._show(self._record_text or self._idle_summary or "尚未捕获事件",
                       "录制中" if key == "recording" else "录制已暂停")
        elif key == "replaying":
            self._show(self._replay_playing, "回放中")
        elif key == "paused":
            self._show(self._replay_paused, "已暂停")

    @property
    def pulse_running(self) -> bool:
        """录制呼吸动画是否在跑。"""
        return self.lamp.pulse_running

    def _show(self, summary: str, prefix: str = "空闲") -> None:
        self.status_label.setText(f"{prefix} · {summary}" if summary else prefix)
        self.status_label.setToolTip(self.status_label.text())

    def set_summary(self, text: str) -> None:
        """空闲摘要（如 ``7 步 · 1.48s`` / ``未加载脚本``）。"""
        self._idle_summary = text or ""
        if self._state == "idle":
            self._show(self._idle_summary or "未加载脚本")

    def set_record_stats(self, elapsed_ms: int, captured_text: str) -> None:
        self._record_text = f"{format_elapsed(elapsed_ms)} · {captured_text}"
        if self._state in ("recording", "record_paused"):
            self._show(self._record_text,
                       "录制中" if self._state == "recording" else "录制已暂停")

    def set_replay(self, progress: float, playing_text: str, paused_text: str = "") -> None:
        """回放摘要：``回放中 · 步骤 3/7 · 第 1/5 轮``；暂停时换成 ``paused_text``。"""
        self._replay_playing = playing_text or ""
        self._replay_paused = paused_text or playing_text or ""
        if self._state == "replaying":
            self._show(self._replay_playing, "回放中")
        elif self._state == "paused":
            self._show(self._replay_paused, "已暂停")

    _replay_playing = ""
    _replay_paused = ""
    _record_text = ""

    def set_hotkey_labels(self, record_key: str, play_key: str) -> None:
        """录制 / 回放按钮的提示跟随当前热键绑定（没绑就不写键名）。"""
        self.btn_start_record.setToolTip(
            f"开始录制{'（' + record_key + '）' if record_key else ''}"
            "：全新录制，会覆盖当前步骤列表")
        self.btn_start_play.setToolTip(
            f"开始原速回放{'（' + play_key + '）' if play_key else ''}"
            "：从暂停处继续")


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
