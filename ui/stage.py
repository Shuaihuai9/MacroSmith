"""主舞台（聚光区）：五态换脸（DESIGN_LANGUAGE §2 / §9）。

    空闲      两枚 72px 圆钮「录制(危险红描边环) / 回放(主色实心)」+ 下标热键
    录制中    红色呼吸点（全场唯一常驻动画）+ 大计时 + 已捕获计数 + 暂停/停止
    录制暂停  琥珀双竖条 + 计时保持 + 继续/停止
    回放中    进度环（环内「第 2/5 轮」）+ 步骤进度 + 暂停/停止
    回放暂停  双竖条 + 环冻结 + 当前步骤 + 继续/停止

内部按三张脸组织（空闲 / 录制 / 回放），录制暂停与回放暂停只是对应脸上的
「暂停子态」——同一组按钮、同一个计时/进度环，切态只换文案与图标，
保证 `btn_pause_record` / `btn_pause_play` 等对象唯一、接线简单。

按钮对象由本组件创建并暴露（``stage.btn_start_record`` 等），MainWindow
直接把别名挂到 ``self.btn_*`` 上，现有信号接线全部沿用。
"""

from __future__ import annotations

from PySide6.QtCore import QEasingCurve, QPointF, QRectF, Qt, QVariantAnimation
from PySide6.QtGui import QColor, QFont, QLinearGradient, QPainter, QPen
from PySide6.QtWidgets import (QHBoxLayout, QLabel, QPushButton, QSizePolicy,
                               QStackedWidget, QVBoxLayout, QWidget)

from ui import icons, styles

#: 舞台高度（§2：240–260）
STAGE_HEIGHT = 236


def format_timer(ms: int) -> str:
    """毫秒 → ``HH:MM:SS.d``（mono 大计时，如 00:01:23.4）。"""
    total_tenths = max(0, int(ms) // 100)
    tenths = total_tenths % 10
    total_seconds = total_tenths // 10
    seconds = total_seconds % 60
    minutes = (total_seconds // 60) % 60
    hours = total_seconds // 3600
    return f"{hours:02d}:{minutes:02d}:{seconds:02d}.{tenths}"


class RoundButton(QPushButton):
    """舞台空闲态 72px 圆钮（自绘：危险红描边环 = 录制；主色实心 = 回放）。"""

    def __init__(self, kind: str, tooltip: str = "",
                 parent: QWidget | None = None) -> None:
        super().__init__(parent)
        self._kind = kind          # "record" | "play"
        self._hover = False
        self._pressed = False
        self.setFixedSize(72, 72)
        self.setCursor(Qt.PointingHandCursor)
        self.setToolTip(tooltip)
        self.setFlat(True)
        # 自绘圆钮：全局 QPushButton 的 padding / min-height 会覆盖 setFixedSize，
        # 这里用内联 QSS 把 72×72 写死（内联优先级高于应用级样式表）
        self.setStyleSheet(
            "background: transparent; border: none; padding: 0px;"
            " min-width: 72px; max-width: 72px; min-height: 72px; max-height: 72px;")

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
        rect = QRectF(self.rect()).adjusted(2, 2, -2, -2)
        enabled = self.isEnabled()
        if self._kind == "play":
            if enabled and self._hover:
                # hover 外发光：一圈极淡的主色光晕，让圆钮「活」起来
                glow = QColor(styles.ACCENT)
                glow.setAlphaF(0.14)
                painter.setPen(Qt.NoPen)
                painter.setBrush(glow)
                painter.drawEllipse(rect.adjusted(-3, -3, 3, 3))
            if not enabled:
                fill = QColor(styles.BTN_DISABLED_BG)
                ink = QColor(styles.BTN_DISABLED_TEXT)
                painter.setBrush(fill)
            else:
                base = QColor(styles.ACCENT_PRESS if self._pressed else
                              styles.ACCENT_HOVER if self._hover else styles.ACCENT)
                ink = QColor("#FFFFFF")
                # 顶部微亮的纵向渐变：平涂圆 → 有「球面」质感
                grad = QLinearGradient(rect.topLeft(), rect.bottomLeft())
                grad.setColorAt(0.0, QColor(base).lighter(112))
                grad.setColorAt(1.0, base)
                painter.setBrush(grad)
            border = QColor(styles.BTN_DISABLED_BORDER if not enabled
                            else styles.ACCENT_PRESS)
            painter.setPen(QPen(border, 1.2))
            painter.drawEllipse(rect)
            icon_rect = QRectF(0, 0, 24, 24)
            icon_rect.moveCenter(QPointF(rect.center().x() + 2, rect.center().y()))
            icons.paint_icon(painter, icons.ICON_PLAY, icon_rect, ink)
        else:
            if enabled and self._hover:
                glow = QColor(styles.DANGER)
                glow.setAlphaF(0.10)
                painter.setPen(Qt.NoPen)
                painter.setBrush(glow)
                painter.drawEllipse(rect.adjusted(-3, -3, 3, 3))
            if not enabled:
                ring = QColor(styles.BTN_DISABLED_TEXT)
                ink = ring
                fill = QColor(styles.HOVER_BG)
            else:
                ring = QColor(styles.DANGER)
                ink = QColor(styles.DANGER)
                fill = QColor(styles.DANGER_LIGHT if (self._hover or self._pressed)
                              else styles.CARD)
            painter.setPen(QPen(ring, 2.4))
            painter.setBrush(fill)
            painter.drawEllipse(rect.adjusted(1, 1, -1, -1))
            icon_rect = QRectF(0, 0, 26, 26)
            icon_rect.moveCenter(rect.center())
            icons.paint_icon(painter, icons.ICON_RECORD, icon_rect, ink)
        painter.end()


class PulseDot(QWidget):
    """录制呼吸点：全场唯一常驻动画（§11 R1：≤32px 局部重绘，周期 2s）。"""

    def __init__(self, parent: QWidget | None = None) -> None:
        super().__init__(parent)
        self._phase = 0.0
        self.setFixedSize(18, 18)
        self.setAttribute(Qt.WA_TransparentForMouseEvents, True)
        self._anim = QVariantAnimation(self)
        self._anim.setStartValue(0.0)
        self._anim.setEndValue(1.0)
        self._anim.setDuration(2000)
        self._anim.setEasingCurve(QEasingCurve.InOutSine)
        self._anim.setLoopCount(-1)
        self._anim.valueChanged.connect(self._on_phase)

    def set_pulsing(self, on: bool) -> None:
        if on:
            if self._anim.state() != QVariantAnimation.Running:
                self._anim.start()
        else:
            self._anim.stop()
            self._phase = 0.0
            self.update()

    @property
    def pulse_running(self) -> bool:
        return self._anim.state() == QVariantAnimation.Running

    def _on_phase(self, value) -> None:
        self._phase = float(value)
        self.update()

    def paintEvent(self, event) -> None:  # noqa: N802
        painter = QPainter(self)
        painter.setRenderHint(QPainter.Antialiasing, True)
        center = QRectF(self.rect()).center()
        glow = QColor(styles.DANGER)
        strength = 1.0 - abs(0.5 - self._phase) * 2.0
        glow.setAlphaF(0.10 + 0.30 * strength)
        painter.setPen(Qt.NoPen)
        painter.setBrush(glow)
        radius = 4.0 + 3.2 * self._phase
        painter.drawEllipse(center, radius * 1.7, radius * 1.7)
        painter.setBrush(QColor(styles.DANGER))
        painter.drawEllipse(center, 4.6, 4.6)
        painter.end()


class PauseGlyph(QWidget):
    """暂停双竖条（琥珀 / 主色由 ``color_token`` 决定）。"""

    def __init__(self, color_token: str = "warn", size: int = 34,
                 parent: QWidget | None = None) -> None:
        super().__init__(parent)
        self._color_token = color_token
        self.setFixedSize(size, size)
        self.setAttribute(Qt.WA_TransparentForMouseEvents, True)

    def paintEvent(self, event) -> None:  # noqa: N802
        painter = QPainter(self)
        painter.setRenderHint(QPainter.Antialiasing, True)
        color = QColor(styles.WARN if self._color_token == "warn" else styles.ACCENT)
        painter.setPen(Qt.NoPen)
        painter.setBrush(color)
        w = self.width()
        bar_w = w * 0.20
        bar_h = w * 0.62
        left = w * 0.28
        top = (w - bar_h) / 2.0
        painter.drawRoundedRect(QRectF(left, top, bar_w, bar_h), 2.4, 2.4)
        painter.drawRoundedRect(QRectF(w - left - bar_w, top, bar_w, bar_h), 2.4, 2.4)
        painter.end()


class ProgressRing(QWidget):
    """回放进度环 140px：底环 + 主色进度弧 + 环内文字（轮次 / 模式）。"""

    def __init__(self, parent: QWidget | None = None) -> None:
        super().__init__(parent)
        self._progress = 0.0
        self._main = ""
        self._sub = ""
        self._paused = False
        self.setFixedSize(140, 140)
        self.setAttribute(Qt.WA_TransparentForMouseEvents, True)

    def set_state(self, progress: float, main_text: str, sub_text: str = "",
                  paused: bool = False) -> None:
        self._progress = max(0.0, min(1.0, float(progress)))
        self._main = main_text or ""
        self._sub = sub_text or ""
        self._paused = paused
        self.update()

    def paintEvent(self, event) -> None:  # noqa: N802
        painter = QPainter(self)
        painter.setRenderHint(QPainter.Antialiasing, True)
        rect = QRectF(14, 14, self.width() - 28, self.height() - 28)
        painter.setPen(QPen(QColor(styles.SURFACE2), 8))
        painter.setBrush(Qt.NoBrush)
        painter.drawEllipse(rect)
        if self._progress > 0.001:
            painter.setPen(QPen(QColor(styles.ACCENT), 8, Qt.SolidLine, Qt.RoundCap))
            painter.drawArc(rect, 90 * 16, int(-self._progress * 360 * 16))

        center = QRectF(self.rect()).center()
        shift = 0
        if self._paused:
            shift = 14
            painter.setPen(Qt.NoPen)
            painter.setBrush(QColor(styles.ACCENT))
            painter.drawRoundedRect(QRectF(center.x() - 9, center.y() - 38, 6, 20), 1.6, 1.6)
            painter.drawRoundedRect(QRectF(center.x() + 3, center.y() - 38, 6, 20), 1.6, 1.6)

        painter.setPen(QColor(styles.TEXT))
        font = QFont(painter.font())
        font.setPixelSize(16)
        font.setBold(True)
        painter.setFont(font)
        painter.drawText(QRectF(0, center.y() - 16 + shift, self.width(), 24),
                         int(Qt.AlignCenter), self._main)
        if self._sub:
            painter.setPen(QColor(styles.TEXT_SECONDARY))
            font2 = QFont(painter.font())
            font2.setPixelSize(11)
            font2.setBold(False)
            painter.setFont(font2)
            painter.drawText(QRectF(0, center.y() + 8 + shift, self.width(), 18),
                             int(Qt.AlignCenter), self._sub)
        painter.end()


class StageWidget(QWidget):
    """主舞台：三张脸（空闲 / 录制 / 回放）+ 两个暂停子态。

    ``set_state(key)`` 的 key 与 ``MainWindow.State.value`` 一致：
    ``idle / recording / record_paused / replaying / paused``。
    """

    def __init__(self, parent: QWidget | None = None) -> None:
        super().__init__(parent)
        self.setObjectName("Stage")
        self.setAttribute(Qt.WA_StyledBackground, True)
        self.setFixedHeight(STAGE_HEIGHT)
        self.setSizePolicy(QSizePolicy.Expanding, QSizePolicy.Fixed)
        self._state = "idle"
        self._playing_hint_text = "步骤 0/0 · 模式一 · 原速"
        self._paused_hint_text = "当前：—"

        outer = QVBoxLayout(self)
        outer.setContentsMargins(0, 0, 0, 0)
        outer.setSpacing(0)
        self._stack = QStackedWidget(self)
        self._stack.setStyleSheet("background: transparent;")
        outer.addWidget(self._stack)

        self._faces: dict[str, QWidget] = {}
        self._build_idle_face()
        self._build_record_face()
        self._build_replay_face()
        self._stack.setCurrentWidget(self._faces["idle"])

    # ------------------------------------------------------------------
    # 三张脸
    # ------------------------------------------------------------------
    def _face(self, key: str) -> QWidget:
        face = QWidget(self._stack)
        face.setStyleSheet("background: transparent;")
        self._faces[key] = face
        self._stack.addWidget(face)
        return face

    def _build_idle_face(self) -> None:
        face = self._face("idle")
        lay = QVBoxLayout(face)
        lay.setContentsMargins(24, 16, 24, 12)
        lay.setSpacing(6)
        lay.addStretch(1)

        self.idle_summary = QLabel("未加载脚本", face)
        self.idle_summary.setObjectName("StageSub")
        self.idle_summary.setAlignment(Qt.AlignCenter)
        lay.addWidget(self.idle_summary)

        actions = QHBoxLayout()
        actions.setSpacing(48)
        actions.addStretch(1)

        # 录制圆钮
        rec_col = QVBoxLayout()
        rec_col.setSpacing(4)
        rec_col.setAlignment(Qt.AlignHCenter)
        self.btn_start_record = RoundButton(
            "record", "开始录制（全新录制，会覆盖当前步骤列表）", face)
        self.btn_start_record.setObjectName("PrimaryButton")
        self.btn_start_record.setText("开始录制")
        rec_col.addWidget(self.btn_start_record, 0, Qt.AlignHCenter)
        self.lbl_record_key = QLabel("F12 录制", face)
        self.lbl_record_key.setObjectName("StageKey")
        self.lbl_record_key.setAlignment(Qt.AlignCenter)
        rec_col.addWidget(self.lbl_record_key)
        actions.addLayout(rec_col)

        # 回放圆钮
        play_col = QVBoxLayout()
        play_col.setSpacing(4)
        play_col.setAlignment(Qt.AlignHCenter)
        self.btn_start_play = RoundButton(
            "play", "开始原速回放（从暂停处继续）", face)
        self.btn_start_play.setObjectName("PrimaryButton")
        self.btn_start_play.setText("开始回放")
        play_col.addWidget(self.btn_start_play, 0, Qt.AlignHCenter)
        self.lbl_play_key = QLabel("F6 回放", face)
        self.lbl_play_key.setObjectName("StageKey")
        self.lbl_play_key.setAlignment(Qt.AlignCenter)
        play_col.addWidget(self.lbl_play_key)
        actions.addLayout(play_col)

        actions.addStretch(1)
        lay.addLayout(actions)

        hint = QLabel("其余操作收进顶栏「···」，录制范围见下方", face)
        hint.setObjectName("StageHint")
        hint.setAlignment(Qt.AlignCenter)
        lay.addWidget(hint)
        lay.addStretch(1)

    def _build_record_face(self) -> None:
        face = self._face("recording")
        lay = QVBoxLayout(face)
        lay.setContentsMargins(24, 12, 24, 12)
        lay.setSpacing(4)
        lay.addStretch(1)

        badge_row = QHBoxLayout()
        badge_row.setSpacing(8)
        badge_row.addStretch(1)
        self.pulse_dot = PulseDot(face)
        badge_row.addWidget(self.pulse_dot, 0, Qt.AlignVCenter)
        self.rec_pause_glyph = PauseGlyph("warn", 26, face)
        self.rec_pause_glyph.setVisible(False)
        badge_row.addWidget(self.rec_pause_glyph, 0, Qt.AlignVCenter)
        self.rec_badge_label = QLabel("正在录制", face)
        self.rec_badge_label.setObjectName("RecBadge")
        badge_row.addWidget(self.rec_badge_label)
        badge_row.addStretch(1)
        lay.addLayout(badge_row)

        self.rec_timer_label = QLabel("00:00:00.0", face)
        self.rec_timer_label.setObjectName("StageTimer")
        self.rec_timer_label.setAlignment(Qt.AlignCenter)
        lay.addWidget(self.rec_timer_label)

        self.rec_captured_label = QLabel("已捕获 0 条事件 · 0 步", face)
        self.rec_captured_label.setObjectName("StageSub")
        self.rec_captured_label.setAlignment(Qt.AlignCenter)
        lay.addWidget(self.rec_captured_label)

        actions = QHBoxLayout()
        actions.setSpacing(10)
        actions.addStretch(1)
        self.btn_pause_record = QPushButton("暂停录制", face)
        self.btn_pause_record.setObjectName("SecondaryButton")
        self.btn_pause_record.setCursor(Qt.PointingHandCursor)
        self.btn_pause_record.setMinimumHeight(32)
        self.btn_pause_record.setToolTip("暂停 / 继续录制（暂停期间的输入不会记入脚本）")
        self.btn_stop_record = QPushButton("停止录制", face)
        self.btn_stop_record.setObjectName("DangerButton")
        self.btn_stop_record.setCursor(Qt.PointingHandCursor)
        self.btn_stop_record.setMinimumHeight(32)
        self.btn_stop_record.setToolTip("停止录制并保存事件序列")
        actions.addWidget(self.btn_pause_record)
        actions.addWidget(self.btn_stop_record)
        actions.addStretch(1)
        lay.addSpacing(2)
        lay.addLayout(actions)
        lay.addStretch(1)

    def _build_replay_face(self) -> None:
        face = self._face("replay")
        lay = QVBoxLayout(face)
        lay.setContentsMargins(24, 8, 24, 10)
        lay.setSpacing(2)
        lay.addStretch(1)

        ring_row = QHBoxLayout()
        ring_row.addStretch(1)
        self.replay_ring = ProgressRing(face)
        ring_row.addWidget(self.replay_ring)
        ring_row.addStretch(1)
        lay.addLayout(ring_row)

        self.replay_hint = QLabel("步骤 0/0 · 模式一 · 原速", face)
        self.replay_hint.setObjectName("StageSub")
        self.replay_hint.setAlignment(Qt.AlignCenter)
        lay.addWidget(self.replay_hint)

        actions = QHBoxLayout()
        actions.setSpacing(10)
        actions.addStretch(1)
        self.btn_pause_play = QPushButton("暂停回放", face)
        self.btn_pause_play.setObjectName("SecondaryButton")
        self.btn_pause_play.setCursor(Qt.PointingHandCursor)
        self.btn_pause_play.setMinimumHeight(32)
        self.btn_pause_play.setToolTip("暂停 / 继续回放")
        self.btn_stop_play = QPushButton("停止回放", face)
        self.btn_stop_play.setObjectName("DangerButton")
        self.btn_stop_play.setCursor(Qt.PointingHandCursor)
        self.btn_stop_play.setMinimumHeight(32)
        self.btn_stop_play.setToolTip("停止回放并把执行指针归零")
        actions.addWidget(self.btn_pause_play)
        actions.addWidget(self.btn_stop_play)
        actions.addStretch(1)
        lay.addLayout(actions)
        lay.addStretch(1)

    # ------------------------------------------------------------------
    # 状态切换与数据更新
    # ------------------------------------------------------------------
    @property
    def state_key(self) -> str:
        return self._state

    def set_state(self, key: str) -> None:
        """切换五态之一（未知值回落 idle）。"""
        if key not in ("idle", "recording", "record_paused", "replaying", "paused"):
            key = "idle"
        self._state = key
        if key == "idle":
            self._stack.setCurrentWidget(self._faces["idle"])
        elif key in ("recording", "record_paused"):
            self._stack.setCurrentWidget(self._faces["recording"])
            paused = key == "record_paused"
            self.pulse_dot.setVisible(not paused)
            self.rec_pause_glyph.setVisible(paused)
            self.rec_badge_label.setText(
                "录制已暂停 · 暂停中的输入不会被记录" if paused else "正在录制")
        else:
            self._stack.setCurrentWidget(self._faces["replay"])
            paused = key == "paused"
            self.btn_pause_play.setText("继续回放" if paused else "暂停回放")
            self.replay_hint.setText(
                self._paused_hint_text if paused else self._playing_hint_text)
            self._ring_paused = paused
            # 重绘环（暂停态多一枚双竖条）
            self.replay_ring.set_state(
                self._ring_progress, self._ring_main, self._ring_sub, paused=paused)
        self.pulse_dot.set_pulsing(key == "recording")

    @property
    def pulse_running(self) -> bool:
        """录制呼吸动画是否在跑（替代旧侧栏脉冲的测试探针）。"""
        return self.pulse_dot.pulse_running

    def set_summary(self, text: str) -> None:
        self.idle_summary.setText(text)

    def set_record_stats(self, elapsed_ms: int, captured_text: str) -> None:
        self.rec_timer_label.setText(format_timer(elapsed_ms))
        self.rec_captured_label.setText(captured_text)

    def set_replay(self, progress: float, main_text: str, sub_text: str,
                   playing_hint: str, paused_hint: str) -> None:
        self._ring_progress = max(0.0, min(1.0, float(progress)))
        self._ring_main = main_text
        self._ring_sub = sub_text
        self._playing_hint_text = playing_hint
        self._paused_hint_text = paused_hint
        paused = self._state == "paused"
        self.replay_ring.set_state(self._ring_progress, main_text, sub_text, paused=paused)
        self.replay_hint.setText(paused_hint if paused else playing_hint)

    #: 环状态缓存（切态时重绘用）
    _ring_progress = 0.0
    _ring_main = ""
    _ring_sub = ""
    _ring_paused = False

    def set_hotkey_labels(self, record_key: str, play_key: str) -> None:
        self.lbl_record_key.setText(f"{record_key} 录制" if record_key else "录制")
        self.lbl_play_key.setText(f"{play_key} 回放" if play_key else "回放")
