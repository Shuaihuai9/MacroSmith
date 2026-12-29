"""侧边栏与操作图标（全部用 QPainter 线性绘制，无图片资源依赖）。

风格统一：2px 线性描边、圆头端点、不填充色块，符合现代极简的视觉语言。
新增 ``cursor`` / ``library`` / ``plus`` / ``minus`` / ``arrow_up`` / ``arrow_down``
等编辑与脚本库图标。
"""


import math

from PySide6.QtCore import QPointF, QRectF, Qt
from PySide6.QtGui import QColor, QPainter, QPainterPath, QPen

from ui import styles

# 导航图标
ICON_RECORD = "record"
ICON_CURSOR = "cursor"
ICON_PLAY = "play"
ICON_STEP = "step"
ICON_LIBRARY = "library"
ICON_SETTINGS = "settings"
ICON_ABOUT = "about"
ICON_KEYBOARD = "keyboard"
ICON_MAP = "map"
ICON_BACK = "back"

# 编辑工具栏图标
ICON_CHECK_ALL = "check_all"
ICON_CHECK_NONE = "check_none"
ICON_INVERT = "invert"
ICON_TRASH = "trash"
ICON_ARROW_UP = "arrow_up"
ICON_ARROW_DOWN = "arrow_down"
ICON_PLUS = "plus"
ICON_SAVE = "save"
ICON_REFRESH = "refresh"
ICON_FOLDER = "folder"
ICON_CLOCK = "clock"
ICON_TIMELINE = "timeline"
ICON_EDIT = "edit"

# 设计语言新增：顶栏 / 舞台 / 剪辑台（DESIGN_LANGUAGE §3）
ICON_SUN = "sun"
ICON_MOON = "moon"
ICON_MORE = "more"
ICON_PAUSE = "pause"
ICON_STOP = "stop"
ICON_MOUSE = "mouse"
ICON_WHEEL = "wheel"
ICON_COMBO = "combo"
ICON_CHECK = "check"
ICON_THEME = "theme"
# —— 剪辑台工具行图标（2026-12-18）——
ICON_ZOOM_IN = "zoom_in"
ICON_ZOOM_OUT = "zoom_out"
ICON_FIT = "fit"
ICON_UNDO = "undo"
ICON_REDO = "redo"
ICON_ALIGN = "align"
# —— 快捷输入页：密码框「显示 / 隐藏」（2026-12-27）——
ICON_EYE = "eye"
# —— 卡片标题后的说明入口（2026-12-29 说明文字收进悬浮提示）——
ICON_INFO = "info"


def paint_icon(painter: QPainter, name: str, rect: QRectF,
               color: str | QColor, pulse: float = 0.0) -> None:
    """在 ``rect`` 内绘制指定图标。

    参数
    ----
    pulse:
        0~1 的脉冲强度，仅对 ``record`` 生效：录制时在图标右下角画一个
        红色圆点，半径与透明度随该值呼吸变化。
    """
    painter.save()
    painter.setRenderHint(QPainter.Antialiasing, True)
    col = QColor(color) if not isinstance(color, QColor) else color
    side = min(rect.width(), rect.height())
    box = QRectF(
        rect.center().x() - side / 2.0,
        rect.center().y() - side / 2.0,
        side, side,
    )
    stroke = max(1.4, side * 0.09)
    pen = QPen(col)
    pen.setWidthF(stroke)
    pen.setCapStyle(Qt.RoundCap)
    pen.setJoinStyle(Qt.RoundJoin)
    painter.setPen(pen)
    painter.setBrush(Qt.NoBrush)

    drawer = _DRAWERS.get(name)
    if drawer is None:
        return
    try:
        if name == ICON_RECORD:
            drawer(painter, box, pen, col, pulse)
        else:
            drawer(painter, box, pen, col)
    finally:
        painter.restore()


# ---------------------------------------------------------------------------
# 各个图标（统一约定：函数签名 (painter, box, pen, color)）
# ---------------------------------------------------------------------------
def _r(box: QRectF, fx: float, fy: float) -> QPointF:
    """按 0~1 的比例取 box 内的点，方便按比例描点。"""
    return QPointF(box.left() + box.width() * fx, box.top() + box.height() * fy)


def _circle(painter: QPainter, box: QRectF, scale: float = 0.36) -> None:
    r = box.width() * scale
    painter.drawEllipse(box.center(), r, r)


def _paint_record(painter: QPainter, box: QRectF, pen: QPen, color: QColor,
                  pulse: float = 0.0) -> None:
    """录制：同心圆（镜头感），录制中右下角加红色脉冲圆点。"""
    painter.setPen(pen)
    _circle(painter, box, 0.37)
    r2 = box.width() * 0.15
    painter.save()
    painter.setPen(Qt.NoPen)
    painter.setBrush(pen.color())
    painter.drawEllipse(box.center(), r2, r2)
    painter.restore()

    if pulse > 0.001:
        dot_c = QPointF(box.right() - box.width() * 0.10, box.bottom() - box.height() * 0.10)
        radius = box.width() * (0.12 + 0.07 * pulse)
        glow = QColor(styles.RECORD_RED)
        glow.setAlphaF(0.18 + 0.5 * pulse)
        painter.save()
        painter.setPen(Qt.NoPen)
        painter.setBrush(glow)
        painter.drawEllipse(dot_c, radius * 1.9, radius * 1.9)
        painter.setBrush(QColor(styles.RECORD_RED))
        painter.drawEllipse(dot_c, radius, radius)
        painter.restore()


def _paint_cursor(painter: QPainter, box: QRectF, pen: QPen, color: QColor) -> None:
    """鼠标指针（箭头轮廓），表示“点击坐标”。"""
    painter.setPen(pen)
    path = QPainterPath()
    path.moveTo(_r(box, 0.28, 0.18))
    path.lineTo(_r(box, 0.28, 0.80))
    path.lineTo(_r(box, 0.45, 0.63))
    path.lineTo(_r(box, 0.56, 0.85))
    path.lineTo(_r(box, 0.68, 0.79))
    path.lineTo(_r(box, 0.57, 0.57))
    path.lineTo(_r(box, 0.78, 0.53))
    path.closeSubpath()
    painter.drawPath(path)


def _paint_play(painter: QPainter, box: QRectF, pen: QPen, color: QColor) -> None:
    """回放：描边三角形。"""
    painter.setPen(pen)
    path = QPainterPath()
    path.moveTo(_r(box, 0.34, 0.24))
    path.lineTo(_r(box, 0.76, 0.50))
    path.lineTo(_r(box, 0.34, 0.76))
    path.closeSubpath()
    painter.drawPath(path)


def _paint_edit(painter: QPainter, box: QRectF, pen: QPen, color: QColor) -> None:
    """编辑：一支斜放的铅笔。"""
    painter.setPen(pen)
    # 笔身：从左上到右下的平行四边形
    path = QPainterPath()
    path.moveTo(_r(box, 0.22, 0.66))
    path.lineTo(_r(box, 0.60, 0.24))
    path.lineTo(_r(box, 0.78, 0.40))
    path.lineTo(_r(box, 0.38, 0.80))
    path.closeSubpath()
    painter.drawPath(path)
    # 笔尖：左下角的小三角
    painter.drawLine(_r(box, 0.22, 0.66), _r(box, 0.38, 0.80))
    # 底部横线（“写在纸上”）
    painter.drawLine(_r(box, 0.20, 0.88), _r(box, 0.80, 0.88))


def _paint_step(painter: QPainter, box: QRectF, pen: QPen, color: QColor) -> None:
    """单步：播放三角 + 右侧竖条。"""
    painter.setPen(pen)
    path = QPainterPath()
    path.moveTo(_r(box, 0.28, 0.26))
    path.lineTo(_r(box, 0.64, 0.50))
    path.lineTo(_r(box, 0.28, 0.74))
    path.closeSubpath()
    painter.drawPath(path)
    painter.drawLine(_r(box, 0.74, 0.28), _r(box, 0.74, 0.72))


def _paint_library(painter: QPainter, box: QRectF, pen: QPen, color: QColor) -> None:
    """脚本库：叠放的书本 / 图层。"""
    painter.setPen(pen)
    painter.drawRoundedRect(QRectF(_r(box, 0.20, 0.22), _r(box, 0.80, 0.48)), 1.6, 1.6)
    painter.drawLine(_r(box, 0.14, 0.62), _r(box, 0.86, 0.62))
    painter.drawLine(_r(box, 0.20, 0.75), _r(box, 0.80, 0.75))
    painter.drawLine(_r(box, 0.30, 0.34), _r(box, 0.70, 0.34))


def _paint_settings(painter: QPainter, box: QRectF, pen: QPen, color: QColor) -> None:
    """设置：三条横向滑杆（Lucide sliders 风格，§3）。

    2026-12-18：原先的六齿齿轮在小尺寸下像太阳，和顶栏主题切换的日/月
    图标混淆；改成滑杆图形后与主题胶囊一眼可辨。
    """
    painter.setPen(pen)
    rows = ((0.24, 0.34), (0.50, 0.68), (0.76, 0.44))   # (y 比例, 滑钮 x 比例)
    for fy, fx in rows:
        painter.drawLine(_r(box, 0.12, fy), _r(box, 0.88, fy))
        painter.save()
        painter.setBrush(pen.color())
        painter.setPen(Qt.NoPen)
        painter.drawEllipse(_r(box, fx, fy), box.width() * 0.10, box.width() * 0.10)
        painter.restore()


def _paint_about(painter: QPainter, box: QRectF, pen: QPen, color: QColor) -> None:
    """关于：圆圈里一个 i。"""
    painter.setPen(pen)
    r = box.width() * 0.38
    painter.drawEllipse(box.center(), r, r)
    painter.save()
    painter.setBrush(pen.color())
    painter.setPen(Qt.NoPen)
    dot_r = max(1.0, box.width() * 0.045)
    painter.drawEllipse(QPointF(box.center().x(), box.center().y() - r * 0.44), dot_r, dot_r)
    painter.restore()
    painter.setPen(pen)
    painter.drawLine(
        QPointF(box.center().x(), box.center().y() - r * 0.06),
        QPointF(box.center().x(), box.center().y() + r * 0.46),
    )


def _paint_keyboard(painter: QPainter, box: QRectF, pen: QPen,
                    color: QColor) -> None:
    """快捷输入：键盘轮廓 + 两排键位点。

    画的是一个「扁圆角矩形 + 内部小方块」的经典键盘剪影；键位用实心小方块，
    在 21px 的尺寸下仍然分得清，不会糊成一片。
    """
    painter.setPen(pen)
    body = QRectF(_r(box, 0.08, 0.26), _r(box, 0.92, 0.74))
    painter.drawRoundedRect(body, box.width() * 0.10, box.width() * 0.10)

    painter.save()
    painter.setPen(Qt.NoPen)
    painter.setBrush(pen.color())
    size = box.width() * 0.075
    for row, fy in enumerate((0.40, 0.55)):
        count = 4 if row == 0 else 3
        start = 0.20 if row == 0 else 0.28
        step = 0.60 / max(1, count - 1)
        for i in range(count):
            center = _r(box, start + step * i, fy)
            painter.drawRect(QRectF(center.x() - size / 2,
                                    center.y() - size / 2, size, size))
    # 空格键：一条短横
    painter.drawRoundedRect(
        QRectF(_r(box, 0.34, 0.635), _r(box, 0.66, 0.665)),
        size * 0.5, size * 0.5)
    painter.restore()


def _paint_map(painter: QPainter, box: QRectF, pen: QPen, color: QColor) -> None:
    """按键映射：一个键帽 + 指向定位点的箭头。

    画法刻意和「快捷输入」的整块键盘区分开：这里是单个键帽 + 一个定位十字，
    表达"按一个键 = 点窗口里某个位置"。
    """
    painter.setPen(pen)
    cap = QRectF(_r(box, 0.10, 0.16), _r(box, 0.62, 0.62))
    painter.drawRoundedRect(cap, box.width() * 0.10, box.width() * 0.10)
    # 键帽里的一个字符位（横条）
    painter.drawLine(_r(box, 0.22, 0.39), _r(box, 0.50, 0.39))
    # 指向右下角定位点
    painter.drawLine(_r(box, 0.52, 0.50), _r(box, 0.76, 0.74))
    painter.drawLine(_r(box, 0.76, 0.74), _r(box, 0.62, 0.72))
    painter.drawLine(_r(box, 0.76, 0.74), _r(box, 0.74, 0.60))


def _paint_back(painter: QPainter, box: QRectF, pen: QPen, color: QColor) -> None:
    """返回：左向箭头。"""
    painter.setPen(pen)
    painter.drawLine(_r(box, 0.26, 0.50), _r(box, 0.78, 0.50))
    painter.drawLine(_r(box, 0.26, 0.50), _r(box, 0.48, 0.28))
    painter.drawLine(_r(box, 0.26, 0.50), _r(box, 0.48, 0.72))


def _paint_check_all(painter: QPainter, box: QRectF, pen: QPen, color: QColor) -> None:
    """全选：方框 + 勾。"""
    painter.setPen(pen)
    painter.drawRoundedRect(QRectF(_r(box, 0.18, 0.18), _r(box, 0.82, 0.82)), 2.0, 2.0)
    painter.drawLine(_r(box, 0.32, 0.52), _r(box, 0.45, 0.66))
    painter.drawLine(_r(box, 0.45, 0.66), _r(box, 0.70, 0.36))


def _paint_check_none(painter: QPainter, box: QRectF, pen: QPen, color: QColor) -> None:
    """取消全选：空方框。"""
    painter.setPen(pen)
    painter.drawRoundedRect(QRectF(_r(box, 0.18, 0.18), _r(box, 0.82, 0.82)), 2.0, 2.0)


def _paint_invert(painter: QPainter, box: QRectF, pen: QPen, color: QColor) -> None:
    """反选：方框 + 对角斜线。"""
    painter.setPen(pen)
    painter.drawRoundedRect(QRectF(_r(box, 0.18, 0.18), _r(box, 0.82, 0.82)), 2.0, 2.0)
    painter.drawLine(_r(box, 0.32, 0.68), _r(box, 0.68, 0.32))


def _paint_trash(painter: QPainter, box: QRectF, pen: QPen, color: QColor) -> None:
    """删除：垃圾桶轮廓。"""
    painter.setPen(pen)
    painter.drawLine(_r(box, 0.18, 0.30), _r(box, 0.82, 0.30))
    painter.drawLine(_r(box, 0.40, 0.30), _r(box, 0.40, 0.20))
    painter.drawLine(_r(box, 0.40, 0.20), _r(box, 0.60, 0.20))
    painter.drawLine(_r(box, 0.60, 0.20), _r(box, 0.60, 0.30))
    path = QPainterPath()
    path.moveTo(_r(box, 0.26, 0.30))
    path.lineTo(_r(box, 0.31, 0.82))
    path.lineTo(_r(box, 0.69, 0.82))
    path.lineTo(_r(box, 0.74, 0.30))
    painter.drawPath(path)


def _paint_arrow_up(painter: QPainter, box: QRectF, pen: QPen, color: QColor) -> None:
    painter.setPen(pen)
    painter.drawLine(_r(box, 0.50, 0.22), _r(box, 0.50, 0.78))
    painter.drawLine(_r(box, 0.50, 0.22), _r(box, 0.28, 0.44))
    painter.drawLine(_r(box, 0.50, 0.22), _r(box, 0.72, 0.44))


def _paint_arrow_down(painter: QPainter, box: QRectF, pen: QPen, color: QColor) -> None:
    painter.setPen(pen)
    painter.drawLine(_r(box, 0.50, 0.22), _r(box, 0.50, 0.78))
    painter.drawLine(_r(box, 0.50, 0.78), _r(box, 0.28, 0.56))
    painter.drawLine(_r(box, 0.50, 0.78), _r(box, 0.72, 0.56))


def _paint_plus(painter: QPainter, box: QRectF, pen: QPen, color: QColor) -> None:
    painter.setPen(pen)
    painter.drawLine(_r(box, 0.22, 0.50), _r(box, 0.78, 0.50))
    painter.drawLine(_r(box, 0.50, 0.22), _r(box, 0.50, 0.78))


def _paint_save(painter: QPainter, box: QRectF, pen: QPen, color: QColor) -> None:
    """保存：软盘轮廓。"""
    painter.setPen(pen)
    path = QPainterPath()
    path.moveTo(_r(box, 0.22, 0.22))
    path.lineTo(_r(box, 0.68, 0.22))
    path.lineTo(_r(box, 0.78, 0.34))
    path.lineTo(_r(box, 0.78, 0.78))
    path.lineTo(_r(box, 0.22, 0.78))
    path.closeSubpath()
    painter.drawPath(path)
    painter.drawLine(_r(box, 0.36, 0.22), _r(box, 0.36, 0.42))
    painter.drawLine(_r(box, 0.36, 0.42), _r(box, 0.62, 0.42))
    painter.drawLine(_r(box, 0.62, 0.42), _r(box, 0.62, 0.22))
    painter.drawRect(QRectF(_r(box, 0.34, 0.56), _r(box, 0.66, 0.78)))


def _paint_refresh(painter: QPainter, box: QRectF, pen: QPen, color: QColor) -> None:
    """刷新：带缺口圆环 + 箭头。"""
    painter.setPen(pen)
    arc = QRectF(_r(box, 0.22, 0.22), _r(box, 0.78, 0.78))
    painter.drawArc(arc, 60 * 16, 280 * 16)
    painter.drawLine(_r(box, 0.62, 0.16), _r(box, 0.78, 0.30))
    painter.drawLine(_r(box, 0.78, 0.30), _r(box, 0.66, 0.36))


def _paint_folder(painter: QPainter, box: QRectF, pen: QPen, color: QColor) -> None:
    painter.setPen(pen)
    path = QPainterPath()
    path.moveTo(_r(box, 0.16, 0.74))
    path.lineTo(_r(box, 0.16, 0.28))
    path.lineTo(_r(box, 0.42, 0.28))
    path.lineTo(_r(box, 0.50, 0.38))
    path.lineTo(_r(box, 0.84, 0.38))
    path.lineTo(_r(box, 0.84, 0.74))
    path.closeSubpath()
    painter.drawPath(path)


def _paint_clock(painter: QPainter, box: QRectF, pen: QPen, color: QColor) -> None:
    """时间：圆形表盘 + 指针。"""
    painter.setPen(pen)
    r = box.width() * 0.38
    painter.drawEllipse(box.center(), r, r)
    painter.drawLine(box.center(), QPointF(box.center().x(), box.center().y() - r * 0.55))
    painter.drawLine(box.center(), QPointF(box.center().x() + r * 0.45, box.center().y()))


def _paint_timeline(painter: QPainter, box: QRectF, pen: QPen, color: QColor) -> None:
    """总时长：一条横向时间轴 + 三个刻度点。"""
    painter.setPen(pen)
    painter.drawLine(_r(box, 0.16, 0.50), _r(box, 0.84, 0.50))
    painter.save()
    painter.setBrush(pen.color())
    for fx in (0.16, 0.50, 0.84):
        painter.drawEllipse(_r(box, fx, 0.50), box.width() * 0.075, box.width() * 0.075)
    painter.restore()


def _paint_sun(painter: QPainter, box: QRectF, pen: QPen, color: QColor) -> None:
    """太阳：实心圆 + 8 条射线（切浅色主题用）。"""
    painter.setPen(pen)
    r = box.width() * 0.17
    painter.drawEllipse(box.center(), r, r)
    for i in range(8):
        angle = math.radians(i * 45)
        c = math.cos(angle)
        s = math.sin(angle)
        painter.drawLine(
            QPointF(box.center().x() + c * box.width() * 0.28,
                    box.center().y() + s * box.width() * 0.28),
            QPointF(box.center().x() + c * box.width() * 0.41,
                    box.center().y() + s * box.width() * 0.41),
        )


def _paint_moon(painter: QPainter, box: QRectF, pen: QPen, color: QColor) -> None:
    """月亮：缺口圆（切深色主题用）。"""
    painter.setPen(pen)
    path = QPainterPath()
    path.moveTo(_r(box, 0.62, 0.18))
    path.cubicTo(_r(box, 0.24, 0.20), _r(box, 0.14, 0.66), _r(box, 0.52, 0.84))
    path.cubicTo(_r(box, 0.70, 0.92), _r(box, 0.84, 0.84), _r(box, 0.86, 0.72))
    path.cubicTo(_r(box, 0.60, 0.80), _r(box, 0.42, 0.44), _r(box, 0.62, 0.18))
    path.closeSubpath()
    painter.drawPath(path)


def _paint_more(painter: QPainter, box: QRectF, pen: QPen, color: QColor) -> None:
    """更多：横排三个圆点。"""
    painter.save()
    painter.setPen(Qt.NoPen)
    painter.setBrush(pen.color())
    r = max(1.2, box.width() * 0.075)
    for fx in (0.26, 0.50, 0.74):
        painter.drawEllipse(_r(box, fx, 0.50), r, r)
    painter.restore()


def _paint_pause(painter: QPainter, box: QRectF, pen: QPen, color: QColor) -> None:
    """暂停：两条竖杠。"""
    painter.save()
    painter.setPen(Qt.NoPen)
    painter.setBrush(pen.color())
    for fx in (0.34, 0.66):
        painter.drawRoundedRect(
            QRectF(_r(box, fx - 0.09, 0.22), _r(box, fx + 0.09, 0.78)), 1.2, 1.2)
    painter.restore()


def _paint_stop(painter: QPainter, box: QRectF, pen: QPen, color: QColor) -> None:
    """停止：实心圆角方块。"""
    painter.save()
    painter.setPen(Qt.NoPen)
    painter.setBrush(pen.color())
    painter.drawRoundedRect(
        QRectF(_r(box, 0.24, 0.24), _r(box, 0.76, 0.76)), 1.8, 1.8)
    painter.restore()


def _paint_mouse(painter: QPainter, box: QRectF, pen: QPen, color: QColor) -> None:
    """鼠标：圆角胶囊 + 中缝。"""
    painter.setPen(pen)
    painter.drawRoundedRect(
        QRectF(_r(box, 0.28, 0.08), _r(box, 0.72, 0.92)), box.width() * 0.22, box.width() * 0.22)
    painter.drawLine(_r(box, 0.50, 0.26), _r(box, 0.50, 0.44))


def _paint_wheel(painter: QPainter, box: QRectF, pen: QPen, color: QColor) -> None:
    """滚轮：窄圆角竖条 + 短横。"""
    painter.setPen(pen)
    painter.drawRoundedRect(
        QRectF(_r(box, 0.34, 0.10), _r(box, 0.66, 0.90)), box.width() * 0.16, box.width() * 0.16)
    painter.drawLine(_r(box, 0.50, 0.32), _r(box, 0.50, 0.50))


def _paint_combo(painter: QPainter, box: QRectF, pen: QPen, color: QColor) -> None:
    """组合键：两个并排的键帽。"""
    painter.setPen(pen)
    painter.drawRoundedRect(
        QRectF(_r(box, 0.08, 0.24), _r(box, 0.46, 0.76)), 1.5, 1.5)
    painter.drawRoundedRect(
        QRectF(_r(box, 0.54, 0.24), _r(box, 0.92, 0.76)), 1.5, 1.5)


def _paint_check(painter: QPainter, box: QRectF, pen: QPen, color: QColor) -> None:
    """勾：对号。"""
    painter.setPen(pen)
    painter.drawLine(_r(box, 0.20, 0.52), _r(box, 0.42, 0.74))
    painter.drawLine(_r(box, 0.42, 0.74), _r(box, 0.82, 0.28))


def _paint_theme(painter: QPainter, box: QRectF, pen: QPen, color: QColor) -> None:
    """主题：半明半暗的圆（兼容别名）。"""
    _paint_sun(painter, box, pen, color)


def _paint_magnifier(painter: QPainter, box: QRectF, pen: QPen,
                     color: QColor, plus: bool) -> None:
    """放大 / 缩小：放大镜 + 镜内加/减号。"""
    painter.setPen(pen)
    painter.setBrush(Qt.NoBrush)
    r = box.width() * 0.23
    painter.drawEllipse(_r(box, 0.44, 0.44), r, r)
    painter.drawLine(_r(box, 0.62, 0.62), _r(box, 0.82, 0.82))
    painter.drawLine(_r(box, 0.34, 0.44), _r(box, 0.54, 0.44))
    if plus:
        painter.drawLine(_r(box, 0.44, 0.34), _r(box, 0.44, 0.54))


def _paint_zoom_in(painter: QPainter, box: QRectF, pen: QPen, color: QColor) -> None:
    _paint_magnifier(painter, box, pen, color, True)


def _paint_zoom_out(painter: QPainter, box: QRectF, pen: QPen, color: QColor) -> None:
    _paint_magnifier(painter, box, pen, color, False)


def _paint_fit(painter: QPainter, box: QRectF, pen: QPen, color: QColor) -> None:
    """适应窗口：四角取景框。"""
    painter.setPen(pen)
    for fx, fy in ((0.18, 0.18), (0.82, 0.18), (0.18, 0.82), (0.82, 0.82)):
        dx = 0.16 if fx < 0.5 else -0.16
        dy = 0.16 if fy < 0.5 else -0.16
        painter.drawLine(_r(box, fx, fy), _r(box, fx + dx, fy))
        painter.drawLine(_r(box, fx, fy), _r(box, fx, fy + dy))


def _paint_undo(painter: QPainter, box: QRectF, pen: QPen, color: QColor) -> None:
    """撤销：向左弯回的箭头。"""
    painter.setPen(pen)
    painter.setBrush(Qt.NoBrush)
    path = QPainterPath()
    path.moveTo(_r(box, 0.30, 0.42))
    path.cubicTo(_r(box, 0.42, 0.22), _r(box, 0.78, 0.26), _r(box, 0.78, 0.56))
    path.cubicTo(_r(box, 0.78, 0.68), _r(box, 0.68, 0.78), _r(box, 0.52, 0.80))
    painter.drawPath(path)
    painter.drawLine(_r(box, 0.30, 0.42), _r(box, 0.22, 0.28))
    painter.drawLine(_r(box, 0.30, 0.42), _r(box, 0.46, 0.40))


def _paint_redo(painter: QPainter, box: QRectF, pen: QPen, color: QColor) -> None:
    """重做：撤销的水平镜像。"""
    painter.save()
    painter.translate(box.center())
    painter.scale(-1.0, 1.0)
    painter.translate(-box.center())
    _paint_undo(painter, box, pen, color)
    painter.restore()


def _paint_align(painter: QPainter, box: QRectF, pen: QPen, color: QColor) -> None:
    """对齐：左对齐参考线 + 三条长短不一的横条。"""
    painter.setPen(pen)
    painter.drawLine(_r(box, 0.22, 0.16), _r(box, 0.22, 0.84))
    for fy, fx2 in ((0.30, 0.78), (0.50, 0.62), (0.70, 0.82)):
        painter.drawLine(_r(box, 0.22, fy), _r(box, fx2, fy))


def _paint_eye(painter: QPainter, box: QRectF, pen: QPen, color: QColor) -> None:
    """眼睛：杏仁形眼眶 + 圆瞳（密码框「显示 / 隐藏」）。"""
    painter.setPen(pen)
    path = QPainterPath()
    path.moveTo(_r(box, 0.08, 0.50))
    path.cubicTo(_r(box, 0.32, 0.16), _r(box, 0.68, 0.16), _r(box, 0.92, 0.50))
    path.cubicTo(_r(box, 0.68, 0.84), _r(box, 0.32, 0.84), _r(box, 0.08, 0.50))
    painter.drawPath(path)
    r = box.width() * 0.15
    painter.drawEllipse(box.center(), r, r)


def _paint_info(painter: QPainter, box: QRectF, pen: QPen, color: QColor) -> None:
    """信息：一个圆圈 + 上圆点 + 下竖笔（卡片说明收进悬浮提示后的入口）。"""
    painter.setPen(pen)
    painter.setBrush(Qt.NoBrush)
    inset = box.width() * 0.08
    painter.drawEllipse(box.adjusted(inset, inset, -inset, -inset))
    painter.drawLine(_r(box, 0.50, 0.46), _r(box, 0.50, 0.72))
    r = box.width() * 0.05
    painter.setBrush(color)
    painter.setPen(Qt.NoPen)
    painter.drawEllipse(_r(box, 0.50, 0.31), r, r)
    painter.setPen(pen)
    painter.setBrush(Qt.NoBrush)


_DRAWERS = {
    ICON_RECORD: _paint_record,
    ICON_CURSOR: _paint_cursor,
    ICON_PLAY: _paint_play,
    ICON_STEP: _paint_step,
    ICON_LIBRARY: _paint_library,
    ICON_SETTINGS: _paint_settings,
    ICON_ABOUT: _paint_about,
    ICON_KEYBOARD: _paint_keyboard,
    ICON_MAP: _paint_map,
    ICON_BACK: _paint_back,
    ICON_CHECK_ALL: _paint_check_all,
    ICON_CHECK_NONE: _paint_check_none,
    ICON_INVERT: _paint_invert,
    ICON_TRASH: _paint_trash,
    ICON_ARROW_UP: _paint_arrow_up,
    ICON_ARROW_DOWN: _paint_arrow_down,
    ICON_PLUS: _paint_plus,
    ICON_SAVE: _paint_save,
    ICON_REFRESH: _paint_refresh,
    ICON_FOLDER: _paint_folder,
    ICON_CLOCK: _paint_clock,
    ICON_TIMELINE: _paint_timeline,
    ICON_EDIT: _paint_edit,
    ICON_SUN: _paint_sun,
    ICON_MOON: _paint_moon,
    ICON_MORE: _paint_more,
    ICON_PAUSE: _paint_pause,
    ICON_STOP: _paint_stop,
    ICON_MOUSE: _paint_mouse,
    ICON_WHEEL: _paint_wheel,
    ICON_COMBO: _paint_combo,
    ICON_CHECK: _paint_check,
    ICON_THEME: _paint_theme,
    ICON_ZOOM_IN: _paint_zoom_in,
    ICON_ZOOM_OUT: _paint_zoom_out,
    ICON_FIT: _paint_fit,
    ICON_UNDO: _paint_undo,
    ICON_REDO: _paint_redo,
    ICON_ALIGN: _paint_align,
    ICON_EYE: _paint_eye,
    ICON_INFO: _paint_info,
}
