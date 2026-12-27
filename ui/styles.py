"""设计语言 token 与双主题 QSS（2026-12-17 设计语言第 1 期落地）。

权威规范见项目根目录 ``DESIGN_LANGUAGE.md``（§1 色板 / §10 深色模式 / §11 性能预算）。

设计基调
--------
* 浅色 + 深色两套完整 token，切换 = 整表替换 QSS 一次（§11 R5：不预渲染双主题、
  不常驻双样式，切换瞬间一次性 ``setStyleSheet``）
* 颜色一律来自 token 表；模块级常量（ACCENT/TEXT/…）在 ``set_theme()`` 时同步刷新，
  自绘控件（sidebar/event_list/icons 等）在 paint 时按属性读取，因此能跟随换肤
* 色族 ≤3：蓝主族 + 中性灰阶 + 状态三色（danger/ok/warn），不引入其它色相
* 按钮六档语义（§4）：主实心 / 次浅填充 / 幽灵 / 图标钮 / 传输圆钮 / 危险描边
* 阴影克制：QSS 不用投影，层次靠 1px 边框 + 底色分层（§11 R4 禁阴影特效）
"""

from __future__ import annotations

# ---------------------------------------------------------------------------
# 双主题 token 表（DESIGN_LANGUAGE §1.1 / §1.3 / §8 轨道类型色）
# ---------------------------------------------------------------------------
# 值全部是 QColor 可解析的十六进制（rgba 合成已折算成不透明近似色）。
THEME_LIGHT: dict[str, str] = {
    # —— 基础面 ——
    "bg":            "#F6F7F9",   # 窗口底
    "surface":       "#FFFFFF",   # 卡片 / 弹窗 / 输入框底
    "surface2":      "#EFF2F8",   # 次级底（轨道床、表头、禁用底）——带一丝蓝调更透气
    "border":        "#E2E6EE",   # 1px 分隔与描边（偏冷的柔灰，与蓝主族同族）
    "borderStrong":  "#C9D1DD",   # 输入框描边（比 border 明显）
    "text":          "#17181C",   # 主文字
    # 小字 / 辅助文字（2026-12-18 换更清晰的一套）：对比度 ≥ 4.5:1（12px 也看得清）
    "textSub":       "#4A5260",   # 辅助文字 / 小字统一（约 7.3:1）
    "textMuted":     "#6B7382",   # 弱提示 / 禁用文字（约 4.5:1）
    # —— 主族（蓝）——
    "accent":        "#2B5CE6",
    "accentHover":   "#2450D6",
    "accentPress":   "#1C46C4",
    "accentSoft":    "#E7EDFB",   # 次操作按钮底 / 选中行底
    "accentSoftHover": "#D9E3FA",
    "accentSoftPress": "#C7D6F7",
    "accentBorder":  "#C9D4FB",   # 浅蓝描边（DialogPreview 等）
    # —— 状态色（方案三双色纪律：全应用只有「强调蓝 + 录制红」两种彩色，其余灰阶）——
    "danger":        "#E5484D",
    "dangerHover":   "#D93B40",
    "dangerSoft":    "#FDEBEC",
    # —— 步骤列表行底色（自绘代理读取；深浅各一套，不能写死浅色值）——
    "rowHover":      "#E9EEF7",   # 鼠标悬停行
    "rowFocused":    "#F1F3F7",   # 焦点行（未勾选、未框选）
    "rowChecked":    "#F3F5FA",   # 已勾选行
    "rowSelected":   "#E6EFFF",   # 框选产生的行选中态
    # —— 侧边栏 ——
    "sidebarBg":     "#F0F2F8",
    "sidebarHover":  "#E4E9F2",
    "sidebarActive": "#E7EDFB",
    # —— 悬停 / 滚动条 / 表头 等内部面 ——
    "hoverBg":       "#E9EEF7",   # 悬停带淡蓝，不再是死灰
    "pressBg":       "#DCE4F2",
    "fieldDisabled": "#EFF2F8",
    "headerBg":      "#F7F9FC",
    "scrollHandle":  "#C9D0DB",
    "scrollHandleHover": "#ADB7C5",
    "tooltipBg":     "#2A2F36",   # 浅色下 tooltip 与页面反色（§6）
    "tooltipText":   "#FFFFFF",
    "tooltipBorder": "#2A2F36",
    "onAccent":      "#FFFFFF",   # 实心蓝上的文字 / 图标
    "onDanger":      "#FFFFFF",   # 实心录制红上的文字
    # —— 舞台渐变底（§9：自上而下微微沉入淡蓝，聚光感）——
    "stageGlow":     "#F2F7FE",
    # —— 按钮六档（§4）——
    "btnPrimary":    "#2B5CE6",
    "btnPrimaryHover": "#2450D6",
    "btnPrimaryPress": "#1C46C4",
    "btnSecondary":  "#E7EDFB",
    "btnSecondaryHover": "#D9E3FA",
    "btnSecondaryPress": "#C7D6F7",
    "btnGhostText":  "#4F5765",   # 2026-12-18：幽灵档文字加深（原 #6B7280 偏浅）
    "btnGhostHover": "#E9EEF7",
    "btnGhostPress": "#DCE4F2",
    "btnDisabledBg": "#EEF1F6",
    "btnDisabledText": "#9AA0A9",
    # —— 按钮描边（2026-12-18：全部按钮统一带 1px 边框）——
    "btnPrimaryBorder": "#1C46C4",
    "btnSecondaryBorder": "#B9C8F5",
    "btnGhostBorder": "#C9CED6",
    "btnDisabledBorder": "#E1E4E9",
}

THEME_DARK: dict[str, str] = dict(THEME_LIGHT)
THEME_DARK.update({
    # —— 基础面 ——
    "bg":            "#0F1216",
    "surface":       "#171B21",
    "surface2":      "#202836",
    "border":        "#2C3542",
    "borderStrong":  "#414D5E",
    "text":          "#E8EBEF",
    # 小字 / 辅助文字（暗色配对，同样保证 ≥ 4.5:1）
    "textSub":       "#AEB6C4",   # 辅助文字 / 小字统一（约 8.4:1）
    "textMuted":     "#848D9C",   # 弱提示 / 禁用文字（约 5.2:1）
    # —— 主族（蓝，暗色提亮保对比度）——
    "accent":        "#5B8DEF",
    "accentHover":   "#7BA3F7",
    "accentPress":   "#4577E0",
    "accentSoft":    "#222D42",   # rgba(91,141,239,.16) over surface 的不透明近似
    "accentSoftHover": "#2B3A54",
    "accentSoftPress": "#35476A",
    "accentBorder":  "#3A4C6E",
    # —— 状态色 / 行底色（暗色配对）——
    "danger":        "#FF6B6E",
    "dangerHover":   "#FF8285",
    "dangerSoft":    "#31262C",   # rgba(255,107,110,.14) over surface 近似
    "rowHover":      "#28323F",
    "rowFocused":    "#1F2732",
    "rowChecked":    "#1E2836",
    "rowSelected":   "#2B3A54",
    # —— 侧边栏 ——
    "sidebarBg":     "#151B24",
    "sidebarHover":  "#263040",
    "sidebarActive": "#222D42",
    # —— 悬停 / 滚动条 / 表头 ——
    "hoverBg":       "#28323F",
    "pressBg":       "#333F4F",
    "fieldDisabled": "#202836",
    "headerBg":      "#1D232D",
    "scrollHandle":  "#3D4856",
    "scrollHandleHover": "#4F5C6E",
    "tooltipBg":     "#242C36",
    "tooltipText":   "#E8EBEF",
    "tooltipBorder": "#414D5E",
    "onAccent":      "#FFFFFF",
    "onDanger":      "#1A0F11",   # 深色下录制红更亮，改用深字保证对比
    # —— 舞台渐变底 ——
    "stageGlow":     "#121A26",
    # —— 按钮 ——
    "btnPrimary":    "#5B8DEF",
    "btnPrimaryHover": "#7BA3F7",
    "btnPrimaryPress": "#4577E0",
    "btnSecondary":  "#222D42",
    "btnSecondaryHover": "#2B3A54",
    "btnSecondaryPress": "#35476A",
    "btnGhostText":  "#A0A9B8",
    "btnGhostHover": "#28323F",
    "btnGhostPress": "#333F4F",
    "btnDisabledBg": "#252D3A",
    "btnDisabledText": "#5A6270",
    # —— 按钮描边（暗色配对）——
    "btnPrimaryBorder": "#4577E0",
    "btnSecondaryBorder": "#3A4C6E",
    "btnGhostBorder": "#414D5E",
    "btnDisabledBorder": "#2A323E",
})

#: 合法主题名（"light" / "dark"；"system" 由配置层解析后再进来）
THEME_NAMES: tuple[str, ...] = ("light", "dark")

_current: dict[str, str] = THEME_LIGHT


# ---------------------------------------------------------------------------
# 模块级常量（兼容全部既有调用点：QSS 引用 + 自绘控件 paint 时读取）
# ---------------------------------------------------------------------------
# set_theme() 会整批重写这些全局名；paint 代码用 ``styles.ACCENT`` 属性访问
# （调用时求值）因此能跟随换肤。**禁止** ``from ui.styles import ACCENT``。
ACCENT = ""
ACCENT_HOVER = ""
ACCENT_PRESS = ""
ACCENT_LIGHT = ""          # = accentSoft（历史名保留）
ACCENT_BORDER = ""

ROOT_BG = ""
CARD = ""
SURFACE2 = ""
SIDEBAR_BG = ""
SIDEBAR_HOVER = ""
SIDEBAR_ACTIVE = ""

TEXT = ""
TEXT_SECONDARY = ""
TEXT_MUTED = ""
BORDER = ""
BORDER_STRONG = ""
HOVER_BG = ""
FIELD_BG = ""

DANGER = ""
DANGER_HOVER = ""
DANGER_LIGHT = ""          # = dangerSoft（历史名保留）
SUCCESS = ""                 # 双色纪律下 = ACCENT（兼容旧名）
RECORD_RED = ""
WARN = ""                    # 双色纪律下 = TEXT_SECONDARY（灰阶，兼容旧名）

#: 步骤列表行底色（浅 / 深各一套，见 THEME_* 的 row* token）
ROW_HOVER = ""
ROW_FOCUSED = ""
ROW_CHECKED = ""
ROW_SELECTED = ""

BTN_PRIMARY = ""
BTN_PRIMARY_HOVER = ""
BTN_PRIMARY_PRESS = ""
BTN_SECONDARY = ""
BTN_SECONDARY_HOVER = ""
BTN_SECONDARY_PRESS = ""
BTN_GHOST_TEXT = ""
BTN_GHOST_HOVER_BG = ""
BTN_GHOST_PRESS_BG = ""
BTN_DISABLED_BG = ""
BTN_DISABLED_TEXT = ""
BTN_DISABLED_BORDER = ""

ICON_ON_PRIMARY = ""
ICON_ON_SECONDARY = ""
ICON_ON_GHOST = ""
ICON_ON_DANGER = ""

#: 兼容旧调用点的别名（老版本用 GREEN 表示主色）
GREEN = ACCENT
GREEN_HOVER = ACCENT_HOVER
GREEN_PRESS = ACCENT_PRESS
GREEN_LIGHT = ACCENT_LIGHT
GREEN_BORDER = ACCENT_BORDER
SIDEBAR_ICON = BTN_DISABLED_TEXT
SIDEBAR_ICON_ACTIVE = BTN_PRIMARY
SIDEBAR_TEXT = BTN_DISABLED_TEXT
BG = ROOT_BG

# ---------------------------------------------------------------------------
# 尺寸常量（与主题无关）
# ---------------------------------------------------------------------------
RADIUS_WINDOW = 12           # 窗口圆角
RADIUS_CARD = 12             # 卡片圆角（2026-12-19：10→12，弱化「方盒子」呆板感）
RADIUS_BUTTON = 6            # 按钮圆角
RADIUS_FIELD = 6             # 输入控件圆角
SIDEBAR_WIDTH = 64           # 侧边栏宽度
CARD_SPACING = 14            # 卡片之间的间距
CONTENT_MARGIN = 16          # 内容区外边距


def set_theme(name: str) -> None:
    """切换当前主题（"light" / "dark"）。

    只改模块级 token，**不碰任何控件**——调用方随后用
    ``build_stylesheet()`` 一次性整表替换（§11 R5）。
    """
    global _current
    _current = THEME_DARK if name == "dark" else THEME_LIGHT
    _sync_constants()


def current_theme() -> str:
    """当前生效的主题名（"light" / "dark"）。"""
    return "dark" if _current is THEME_DARK else "light"


def theme_tokens() -> dict[str, str]:
    """当前主题的 token 表（副本）。"""
    return dict(_current)


def _sync_constants() -> None:
    """把 token 表刷进模块级常量名（历史调用点兼容层）。"""
    t = _current
    g = globals()
    g["ACCENT"] = t["accent"]
    g["ACCENT_HOVER"] = t["accentHover"]
    g["ACCENT_PRESS"] = t["accentPress"]
    g["ACCENT_LIGHT"] = t["accentSoft"]
    g["ACCENT_BORDER"] = t["accentBorder"]
    g["ROOT_BG"] = t["bg"]
    g["CARD"] = t["surface"]
    g["SURFACE2"] = t["surface2"]
    g["SIDEBAR_BG"] = t["sidebarBg"]
    g["SIDEBAR_HOVER"] = t["sidebarHover"]
    g["SIDEBAR_ACTIVE"] = t["sidebarActive"]
    g["TEXT"] = t["text"]
    g["TEXT_SECONDARY"] = t["textSub"]
    g["TEXT_MUTED"] = t["textMuted"]
    g["BORDER"] = t["border"]
    g["BORDER_STRONG"] = t["borderStrong"]
    g["HOVER_BG"] = t["hoverBg"]
    g["FIELD_BG"] = t["surface"]
    g["DANGER"] = t["danger"]
    g["DANGER_HOVER"] = t["dangerHover"]
    g["DANGER_LIGHT"] = t["dangerSoft"]
    # 双色纪律：没有绿色 / 橙色 token。「成功」就是强调蓝，「暂停类」用灰阶。
    g["SUCCESS"] = t["accent"]
    g["RECORD_RED"] = t["danger"]
    g["WARN"] = t["textSub"]
    # 步骤列表行底色
    g["ROW_HOVER"] = t["rowHover"]
    g["ROW_FOCUSED"] = t["rowFocused"]
    g["ROW_CHECKED"] = t["rowChecked"]
    g["ROW_SELECTED"] = t["rowSelected"]
    g["BTN_PRIMARY"] = t["btnPrimary"]
    g["BTN_PRIMARY_HOVER"] = t["btnPrimaryHover"]
    g["BTN_PRIMARY_PRESS"] = t["btnPrimaryPress"]
    g["BTN_SECONDARY"] = t["btnSecondary"]
    g["BTN_SECONDARY_HOVER"] = t["btnSecondaryHover"]
    g["BTN_SECONDARY_PRESS"] = t["btnSecondaryPress"]
    g["BTN_GHOST_TEXT"] = t["btnGhostText"]
    g["BTN_GHOST_HOVER_BG"] = t["btnGhostHover"]
    g["BTN_GHOST_PRESS_BG"] = t["btnGhostPress"]
    g["BTN_DISABLED_BG"] = t["btnDisabledBg"]
    g["BTN_DISABLED_TEXT"] = t["btnDisabledText"]
    g["BTN_DISABLED_BORDER"] = t["btnDisabledBorder"]
    g["ICON_ON_PRIMARY"] = t["onAccent"]
    g["ICON_ON_SECONDARY"] = t["btnPrimary"]
    g["ICON_ON_GHOST"] = t["btnGhostText"]
    g["ICON_ON_DANGER"] = t["danger"]
    # 兼容别名跟随刷新
    g["GREEN"] = t["accent"]
    g["GREEN_HOVER"] = t["accentHover"]
    g["GREEN_PRESS"] = t["accentPress"]
    g["GREEN_LIGHT"] = t["accentSoft"]
    g["GREEN_BORDER"] = t["accentBorder"]
    g["SIDEBAR_ICON"] = t["btnDisabledText"]
    g["SIDEBAR_ICON_ACTIVE"] = t["btnPrimary"]
    g["SIDEBAR_TEXT"] = t["btnDisabledText"]
    g["BG"] = t["bg"]


# ---------------------------------------------------------------------------
# 全局样式表
# ---------------------------------------------------------------------------
def build_stylesheet(theme: str | None = None) -> str:
    """生成整个应用的 QSS。

    :param theme: ``"light"`` / ``"dark"`` / ``None``（None = 当前主题）。
        无参调用保持兼容（main.py 启动自检与历史测试都是无参调用）。

    弹窗（QDialog / QMessageBox）的控件与主界面共用同一套规则，
    所以「步骤编辑」「时间设置」「脚本命名」这些对话框会自动继承，
    不会退化成原生灰色按钮。
    """
    if theme is None:
        t = _current
    else:
        t = THEME_DARK if theme == "dark" else THEME_LIGHT
    return _render_qss(t)


def _render_qss(t: dict[str, str]) -> str:
    return f"""
/* ===================== 基础 ===================== */
QWidget {{
    font-family: "Microsoft YaHei UI", "Microsoft YaHei", "Segoe UI", "PingFang SC", sans-serif;
    font-size: 13px;
    color: {t['text']};
}}
QMainWindow {{
    background: {t['bg']};
}}
#RootContainer {{
    background: {t['bg']};
    border: none;
}}

/* ===================== 侧边栏 ===================== */
#Sidebar {{
    background: {t['sidebarBg']};
    border-right: 1px solid {t['border']};
}}
#SidebarSection {{
    color: {t['textMuted']};
    font-size: 10px;
    background: transparent;
}}

/* ===================== 内容区与卡片 ===================== */
#ContentArea {{
    background: {t['bg']};
}}
#Card, #ListCard, #StatusCard, #SettingsCard, #ManagerCard, #PreviewCard {{
    background: {t['surface']};
    border: 1px solid {t['border']};
    border-radius: {RADIUS_CARD}px;
}}
#CardTitle {{
    font-size: 15px;
    font-weight: 600;
    color: {t['text']};
    background: transparent;
}}
#SectionTitle {{
    font-size: 13px;
    font-weight: 600;
    color: {t['text']};
    background: transparent;
}}
/* 小字统一一种范式：Hint / Muted 都是 12px + 500 字重 + textSub（DESIGN_LANGUAGE §1.2）
   2026-12-18：textSub 加深为高对比度（≥4.5:1），小字不再「轻飘飘看不清」 */
#Hint, #Muted {{
    color: {t['textSub']};
    font-size: 12px;
    font-weight: 500;
    background: transparent;
}}
#StatusLabel {{
    color: {t['text']};
    font-size: 12px;
    background: transparent;
}}
#StatusHint {{
    color: {t['textSub']};
    font-size: 11px;
    font-weight: 500;
    background: transparent;
}}
#StepProgress {{
    color: {t['accent']};
    font-size: 11px;
    font-weight: 600;
    background: transparent;
}}
#Badge {{
    background: {t['accentSoft']};
    color: {t['accent']};
    border-radius: 9px;
    padding: 2px 8px;
    font-size: 11px;
    font-weight: 600;
}}
#Divider {{
    background: {t['border']};
    max-height: 1px;
    min-height: 1px;
    border: none;
}}

/* ===================== 按钮：六档语义（DESIGN_LANGUAGE §4）===================== */
/*   PrimaryButton   主操作 —— 实心主色（每屏至多 1 个）
     SecondaryButton 次操作 —— 浅主色填充
     GhostButton     工具   —— 透明幽灵（ToolButton 为旧别名）
     DangerButton    危险   —— danger 描边 + danger 字，悬停反色
     QPushButton 默认档 = 次操作（浅主色填充） */
QPushButton {{
    background: {t['btnSecondary']};
    color: {t['btnPrimary']};
    border: 1px solid {t['btnSecondaryBorder']};
    border-radius: {RADIUS_BUTTON}px;
    padding: 6px 14px;
    min-height: 22px;
}}
QPushButton:hover {{
    background: {t['btnSecondaryHover']};
    border-color: {t['accent']};
}}
QPushButton:pressed {{
    background: {t['btnSecondaryPress']};
    border-color: {t['btnPrimaryPress']};
}}
QPushButton:disabled {{
    background: {t['btnDisabledBg']};
    color: {t['btnDisabledText']};
    border-color: {t['btnDisabledBorder']};
}}

/* —— 主操作：实心主色（白字加粗）+ 同族深一档描边 —— */
QPushButton#PrimaryButton {{
    background: {t['btnPrimary']};
    color: {t['onAccent']};
    border: 1px solid {t['btnPrimaryBorder']};
    font-weight: 600;
}}
QPushButton#PrimaryButton:hover {{
    background: {t['btnPrimaryHover']};
    border-color: {t['btnPrimaryPress']};
}}
QPushButton#PrimaryButton:pressed {{
    background: {t['btnPrimaryPress']};
}}
QPushButton#PrimaryButton:disabled {{
    background: {t['btnSecondaryPress']};
    color: {t['onAccent']};
    border-color: {t['btnDisabledBorder']};
}}

/* —— 次操作：浅主色填充 + 浅蓝描边 —— */
QPushButton#SecondaryButton {{
    background: {t['btnSecondary']};
    color: {t['btnPrimary']};
    border: 1px solid {t['btnSecondaryBorder']};
}}
QPushButton#SecondaryButton:hover {{
    background: {t['btnSecondaryHover']};
    border-color: {t['accent']};
}}
QPushButton#SecondaryButton:pressed {{
    background: {t['btnSecondaryPress']};
    border-color: {t['btnPrimaryPress']};
}}
QPushButton#SecondaryButton:disabled {{
    background: {t['btnDisabledBg']};
    color: {t['btnDisabledText']};
    border-color: {t['btnDisabledBorder']};
}}

/* —— 工具：透明幽灵 + 中性细描边 —— */
QPushButton#GhostButton, QPushButton#ToolButton {{
    background: transparent;
    color: {t['btnGhostText']};
    border: 1px solid {t['btnGhostBorder']};
}}
QPushButton#GhostButton:hover, QPushButton#ToolButton:hover {{
    background: {t['btnGhostHover']};
    color: {t['btnPrimary']};
    border-color: {t['accent']};
}}
QPushButton#GhostButton:pressed, QPushButton#ToolButton:pressed {{
    background: {t['btnGhostPress']};
    color: {t['btnPrimary']};
    border-color: {t['btnPrimaryPress']};
}}
QPushButton#GhostButton:disabled, QPushButton#ToolButton:disabled {{
    background: transparent;
    color: {t['btnDisabledText']};
    border-color: {t['btnDisabledBorder']};
}}

/* —— 危险：danger 描边 + danger 字，悬停反色（设计语言 §4 危险档） —— */
QPushButton#DangerButton {{
    background: {t['surface']};
    color: {t['danger']};
    border: 1px solid {t['danger']};
}}
QPushButton#DangerButton:hover {{
    background: {t['danger']};
    color: #FFFFFF;
}}
QPushButton#DangerButton:pressed {{
    background: {t['dangerHover']};
    color: #FFFFFF;
}}
QPushButton#DangerButton:disabled {{
    background: {t['surface']};
    color: {t['btnDisabledText']};
    border-color: {t['borderStrong']};
}}

/* —— 录制页顶部动作行：10 个按钮同一行，需要比全局更窄的左右内边距 ——
   全局 padding 是 6px 14px；本行按 14px 排会超出卡片可用宽度，按钮被压
   到比理想宽度更窄，文字左右被裁（实测「打开脚本文件」→「开脚本文」）。
   收到 9px 后 10 个按钮正好排得下，字号与高度都不变。 */
QWidget#RecordActionBar QPushButton {{
    padding: 6px 9px;
}}

/* ===================== 输入控件 ===================== */
QLineEdit, QComboBox, QSpinBox, QDoubleSpinBox {{
    background: {t['surface']};
    border: 1px solid {t['borderStrong']};
    border-radius: {RADIUS_FIELD}px;
    padding: 5px 9px;
    min-height: 20px;
    selection-background-color: {t['accent']};
    selection-color: {t['onAccent']};
}}
QLineEdit:hover, QComboBox:hover, QSpinBox:hover, QDoubleSpinBox:hover {{
    border-color: {t['textMuted']};
}}
QLineEdit:focus, QComboBox:focus, QSpinBox:focus, QDoubleSpinBox:focus {{
    border-color: {t['accent']};
}}
QLineEdit:disabled, QComboBox:disabled, QSpinBox:disabled, QDoubleSpinBox:disabled {{
    background: {t['fieldDisabled']};
    color: {t['textMuted']};
}}

/* 热键框：冲突时整框标红。用动态属性而不是内联样式，
   这样清空/换方案时只要 unpolish/polish 一下就能复位。 */
QLineEdit[hotkeyConflict="true"] {{
    border: 1px solid {t['danger']};
    background: {t['dangerSoft']};
    color: {t['danger']};
}}

/* 热键框右侧的「清空」小按钮：**常显**（空值时置灰不可点） */
QToolButton#HotkeyClear {{
    border: none;
    background: transparent;
    color: {t['textMuted']};
    font-size: 13px;
    font-weight: 600;
    padding: 0px;
}}
QToolButton#HotkeyClear:disabled {{
    background: transparent;
    color: {t['borderStrong']};
}}
QToolButton#HotkeyClear:hover {{
    background: {t['hoverBg']};
    border-radius: 9px;
    color: {t['danger']};
}}
QToolButton#HotkeyClear:pressed {{
    background: {t['dangerSoft']};
    color: {t['dangerHover']};
}}
QComboBox::drop-down {{
    border: none;
    width: 20px;
}}
QComboBox::down-arrow {{
    image: none;
    border-left: 3px solid transparent;
    border-right: 3px solid transparent;
    border-top: 4px solid {t['textSub']};
    width: 0px;
    height: 0px;
    margin-right: 6px;
}}
QComboBox QAbstractItemView {{
    background: {t['surface']};
    border: 1px solid {t['border']};
    border-radius: 8px;
    padding: 4px;
    selection-background-color: {t['accentSoft']};
    selection-color: {t['text']};
    outline: none;
}}
/* 步骤编辑器工具栏里的「类型」下拉：要和 28px 高的工具栏按钮齐平 */
QComboBox#KindFilter {{
    padding: 6px 8px;
    min-height: 20px;
}}

/* QSpinBox 上下调节按钮 */
QSpinBox, QDoubleSpinBox {{
    /* 给右侧调节按钮留位（全写四值：Qt QSS 对 padding 简写与
       padding-right 单边混用不生效）。带长后缀（如“毫秒”）的窄
       SpinBox 应改用「数字框 + 独立单位标签」，不要依赖后缀 */
    padding: 5px 26px 5px 9px;
}}
QSpinBox::up-button, QDoubleSpinBox::up-button {{
    subcontrol-origin: border;
    subcontrol-position: top right;
    width: 20px;
    background: {t['surface2']};
    border-left: 1px solid {t['border']};
    border-bottom: 1px solid {t['border']};
    border-top-right-radius: 5px;
}}
QSpinBox::down-button, QDoubleSpinBox::down-button {{
    subcontrol-origin: border;
    subcontrol-position: bottom right;
    width: 20px;
    background: {t['surface2']};
    border-left: 1px solid {t['border']};
    border-bottom-right-radius: 5px;
}}
QSpinBox::up-button:hover, QDoubleSpinBox::up-button:hover,
QSpinBox::down-button:hover, QDoubleSpinBox::down-button:hover {{
    background: {t['hoverBg']};
}}
QSpinBox::up-button:pressed, QDoubleSpinBox::up-button:pressed,
QSpinBox::down-button:pressed, QDoubleSpinBox::down-button:pressed {{
    background: {t['pressBg']};
}}
QSpinBox::up-button:disabled, QDoubleSpinBox::up-button:disabled,
QSpinBox::down-button:disabled, QDoubleSpinBox::down-button:disabled {{
    background: {t['fieldDisabled']};
}}
/* 用 CSS 三角形替换原生箭头图标 */
QSpinBox::up-arrow, QDoubleSpinBox::up-arrow {{
    image: none;
    width: 0px;
    height: 0px;
    border-left: 3px solid transparent;
    border-right: 3px solid transparent;
    border-bottom: 5px solid {t['textSub']};
}}
QSpinBox::down-arrow, QDoubleSpinBox::down-arrow {{
    image: none;
    width: 0px;
    height: 0px;
    border-left: 3px solid transparent;
    border-right: 3px solid transparent;
    border-top: 5px solid {t['textSub']};
}}
QSpinBox::up-arrow:hover, QDoubleSpinBox::up-arrow:hover {{
    border-bottom-color: {t['text']};
}}
QSpinBox::down-arrow:hover, QDoubleSpinBox::down-arrow:hover {{
    border-top-color: {t['text']};
}}
QSpinBox::up-arrow:disabled, QDoubleSpinBox::up-arrow:disabled,
QSpinBox::up-arrow:off, QDoubleSpinBox::up-arrow:off {{
    border-bottom-color: {t['borderStrong']};
}}
QSpinBox::down-arrow:disabled, QDoubleSpinBox::down-arrow:disabled,
QSpinBox::down-arrow:off, QDoubleSpinBox::down-arrow:off {{
    border-top-color: {t['borderStrong']};
}}

/* ===================== NumberField（自绘数字框） ===================== */
QWidget#NumberField {{
    background: {t['surface']};
    border: 1px solid {t['borderStrong']};
    border-radius: {RADIUS_FIELD}px;
}}
QWidget#NumberField:hover {{
    border-color: {t['textMuted']};
}}
QWidget#NumberField[focused="true"] {{
    border-color: {t['accent']};
}}
QWidget#NumberField:disabled {{
    background: {t['fieldDisabled']};
}}
QLineEdit#NumberFieldEdit {{
    border: none;
    background: transparent;
    padding: 4px 0px;
    min-height: 20px;
    selection-background-color: {t['accent']};
    selection-color: {t['onAccent']};
}}
QLineEdit#NumberFieldEdit:disabled {{
    color: {t['textMuted']};
}}
QToolButton#NumberFieldUp, QToolButton#NumberFieldDown {{
    border: none;
    background: transparent;
    color: {t['textSub']};
    font-size: 8px;
    padding: 0px;
    min-width: 18px;
    max-width: 18px;
    min-height: 12px;
    max-height: 13px;
    border-radius: 3px;
}}
QToolButton#NumberFieldUp:hover, QToolButton#NumberFieldDown:hover {{
    background: {t['hoverBg']};
    color: {t['text']};
}}
QToolButton#NumberFieldUp:pressed, QToolButton#NumberFieldDown:pressed {{
    background: {t['pressBg']};
}}
QToolButton#NumberFieldUp:disabled, QToolButton#NumberFieldDown:disabled {{
    color: {t['borderStrong']};
}}
/* 开关类控件（复选框 / 单选框）统一同一套方形指示器；
   两者的尺寸、圆角、配色完全一致，单选性质由 QButtonGroup 保证。 */
QCheckBox, QRadioButton {{
    background: transparent;
    spacing: 7px;
    color: {t['text']};
}}
QCheckBox::indicator, QRadioButton::indicator {{
    width: 15px;
    height: 15px;
    border: 1px solid {t['borderStrong']};
    border-radius: 4px;
    background: {t['surface']};
}}
QCheckBox::indicator:hover, QRadioButton::indicator:hover {{
    border-color: {t['accent']};
}}
QCheckBox::indicator:checked, QRadioButton::indicator:checked {{
    background: {t['accent']};
    border-color: {t['accent']};
}}
QCheckBox::indicator:disabled, QRadioButton::indicator:disabled {{
    background: {t['surface2']};
    border-color: {t['border']};
}}

/* ===================== 列表 / 表格 ===================== */
QTableWidget#EventTable, QTableWidget#ScriptTable, QTableWidget#MapTable,
QTableWidget#PreviewTable {{
    background: {t['surface']};
    border: none;
    gridline-color: {t['border']};
    outline: none;
    selection-background-color: {t['accentSoft']};
}}
QTableWidget#EventTable::item, QTableWidget#ScriptTable::item,
QTableWidget#MapTable::item, QTableWidget#PreviewTable::item {{
    padding: 4px 6px;
    border-bottom: 1px solid {t['border']};
    color: {t['text']};
}}
QTableWidget#EventTable::item:selected, QTableWidget#ScriptTable::item:selected,
QTableWidget#PreviewTable::item:selected {{
    background: {t['accentSoft']};
    color: {t['text']};
}}
QHeaderView::section {{
    background: {t['headerBg']};
    color: {t['textSub']};
    border: none;
    border-bottom: 1px solid {t['border']};
    padding: 7px 6px;
    font-size: 12px;
    font-weight: 500;
}}
QHeaderView::section:last {{
    border-right: none;
}}
QTableCornerButton::section {{
    background: {t['headerBg']};
    border: none;
}}
QScrollBar:vertical {{
    background: transparent;
    width: 9px;
    margin: 2px;
}}
QScrollBar::handle:vertical {{
    background: {t['scrollHandle']};
    border-radius: 4px;
    min-height: 28px;
}}
QScrollBar::handle:vertical:hover {{
    background: {t['scrollHandleHover']};
}}
QScrollBar::add-line:vertical, QScrollBar::sub-line:vertical,
QScrollBar::add-page:vertical, QScrollBar::sub-page:vertical {{
    background: none;
    height: 0px;
}}
QScrollBar:horizontal {{
    background: transparent;
    height: 9px;
    margin: 2px;
}}
QScrollBar::handle:horizontal {{
    background: {t['scrollHandle']};
    border-radius: 4px;
    min-width: 28px;
}}
QScrollBar::add-line:horizontal, QScrollBar::sub-line:horizontal,
QScrollBar::add-page:horizontal, QScrollBar::sub-page:horizontal {{
    background: none;
    width: 0px;
}}
QAbstractScrollArea::corner {{
    background: transparent;
}}

/* ===================== 其它 ===================== */
QGroupBox {{
    border: 1px solid {t['border']};
    border-radius: {RADIUS_CARD}px;
    margin-top: 16px;
    padding: 12px 14px 10px 14px;
    background: {t['surface']};
    font-weight: 600;
}}
QGroupBox::title {{
    subcontrol-origin: margin;
    left: 12px;
    padding: 0 5px;
    color: {t['text']};
}}
QToolTip {{
    background: {t['tooltipBg']};
    color: {t['tooltipText']};
    border: 1px solid {t['tooltipBorder']};
    border-radius: 6px;
    padding: 6px 10px;
    font-size: 12px;
}}
QScrollArea {{
    border: none;
    background: transparent;
}}
QScrollArea > QWidget > QWidget {{
    background: transparent;
}}
QMenu {{
    background: {t['surface']};
    border: 1px solid {t['border']};
    border-radius: 10px;
    padding: 6px;
}}
QMenu::item {{
    padding: 7px 22px 7px 14px;
    border-radius: 6px;
    color: {t['text']};
}}
QMenu::item:selected {{
    background: {t['accentSoft']};
    color: {t['text']};
}}
QMenu::item:disabled {{
    color: {t['textMuted']};
}}
QMenu::separator {{
    height: 1px;
    background: {t['border']};
    margin: 4px 8px;
}}
QDialog {{
    background: {t['surface']};
}}
#DialogCard {{
    background: {t['surface']};
    border: 1px solid {t['border']};
    border-radius: {RADIUS_CARD}px;
}}

/* ===================== 对话框（步骤编辑 / 时间 / 命名） ===================== */
QLabel#DialogHeading {{
    color: {t['text']};
    font-size: 15px;
    font-weight: 600;
}}
QLabel#DialogPreview {{
    color: {t['accent']};
    background: {t['accentSoft']};
    border: 1px solid {t['accentBorder']};
    border-radius: 6px;
    padding: 7px 10px;
}}
QLabel#DialogWarn {{
    color: {t['danger']};
    background: {t['dangerSoft']};
    border: 1px solid {t['danger']};
    border-radius: 6px;
    padding: 7px 10px;
}}
QDialog QGroupBox {{
    border: 1px solid {t['border']};
    border-radius: 10px;
    margin-top: 9px;
    padding: 10px 10px 8px 10px;
    background: {t['surface']};
}}
QDialog QGroupBox::title {{
    subcontrol-origin: margin;
    left: 10px;
    padding: 0 4px;
    color: {t['textSub']};
}}
/* 弹窗底部按钮：至少要有一定宽度，避免「确定/取消」挤成一小块 */
QDialogButtonBox {{
    button-layout: 0;
}}
QDialogButtonBox QPushButton {{
    min-width: 76px;
    min-height: 26px;
    padding: 6px 18px;
}}
QDialog QLabel#Hint, QDialog QLabel#Muted {{
    color: {t['textSub']};
}}
QMessageBox {{
    background: {t['surface']};
}}
QMessageBox QLabel {{
    color: {t['text']};
}}
QMessageBox QPushButton {{
    min-width: 76px;
    min-height: 26px;
    padding: 6px 18px;
}}

/* ===================== 应用外壳（DESIGN_LANGUAGE §2）===================== */
#TopBar {{
    background: {t['surface']};
    border-bottom: 1px solid {t['border']};
}}
#BrandMark {{
    background: {t['accent']};
    color: {t['onAccent']};
    border-radius: 8px;
    font-weight: 700;
    font-size: 13px;
}}
#BrandName {{
    font-size: 15px;
    font-weight: 700;
    color: {t['text']};
    background: transparent;
}}
#TopBarSep {{
    background: {t['border']};
    border: none;
}}
QComboBox#ScriptChip {{
    background: {t['surface2']};
    border: 1px solid {t['border']};
    border-radius: 999px;
    padding: 4px 24px 4px 12px;
    min-height: 20px;
    color: {t['text']};
}}
QComboBox#ScriptChip:hover {{
    border-color: {t['accent']};
}}
QComboBox#ScriptChip:disabled {{
    color: {t['textMuted']};
}}
/* 顶栏文字 Tab（方案三）：选中 = 实心强调蓝 + 白字；未选 = 灰字透明底 */
#TopTabBar {{
    background: transparent;
}}
QPushButton#TopTab {{
    background: transparent;
    border: 1px solid transparent;
    border-radius: 6px;
    padding: 0 12px;
    min-height: 28px;   /* QSS 盒模型不含 1px 边框：28 + 2 = 视觉 30px */
    max-height: 28px;
    color: {t['textSub']};
    font-size: 13px;
    font-weight: 500;
}}
QPushButton#TopTab:hover {{
    background: {t['hoverBg']};
    color: {t['text']};
}}
QPushButton#TopTab:checked {{
    background: {t['btnPrimary']};
    border-color: {t['btnPrimary']};
    color: {t['onAccent']};
    font-weight: 600;
}}
QPushButton#TopTab:checked:hover {{
    background: {t['btnPrimaryHover']};
    border-color: {t['btnPrimaryHover']};
}}
/* 「未保存」徽标：虚线描边的中性徽标（不用彩色，彩色只留给强调蓝与录制红） */
QLabel#UnsavedBadge {{
    color: {t['textSub']};
    border: 1px dashed {t['borderStrong']};
    border-radius: 6px;
    padding: 1px 7px;
    font-size: 11px;
    font-weight: 600;
    background: transparent;
}}
#MorePanel {{
    background: {t['surface']};
    border: 1px solid {t['border']};
    border-radius: 12px;
}}
#MorePanelTitle {{
    color: {t['textMuted']};
    font-size: 11px;
    padding: 4px 10px 2px 10px;
    background: transparent;
}}
#MenuSep {{
    background: {t['border']};
    border: none;
    margin: 3px 8px;
}}

/* ===================== 传输条（方案三：任何页面常驻）=====================
   ● 录制 = 录制红实心；▶ 回放 = 强调蓝实心；暂停 / 停止 = 灰阶次按钮。
   全应用只有这两种彩色，其余一律灰阶。 */
#TransportBar {{
    background: {t['surface']};
    border-bottom: 1px solid {t['border']};
}}
QPushButton#RecordButton {{
    background: {t['danger']};
    border: 1px solid {t['danger']};
    border-radius: 6px;
    padding: 0 16px;
    min-height: 28px;   /* QSS 盒模型不含 1px 边框：28 + 2 = 视觉 30px */
    max-height: 28px;
    color: {t['onDanger']};
    font-size: 13px;
    font-weight: 600;
}}
QPushButton#RecordButton:hover {{
    background: {t['dangerHover']};
    border-color: {t['dangerHover']};
}}
QPushButton#RecordButton:pressed {{
    background: {t['dangerHover']};
}}
QPushButton#RecordButton:disabled {{
    background: {t['btnDisabledBg']};
    border-color: {t['btnDisabledBorder']};
    color: {t['btnDisabledText']};
}}
QPushButton#PlayButton {{
    background: {t['btnPrimary']};
    border: 1px solid {t['btnPrimary']};
    border-radius: 6px;
    padding: 0 16px;
    min-height: 28px;   /* QSS 盒模型不含 1px 边框：28 + 2 = 视觉 30px */
    max-height: 28px;
    color: {t['onAccent']};
    font-size: 13px;
    font-weight: 600;
}}
QPushButton#PlayButton:hover {{
    background: {t['btnPrimaryHover']};
    border-color: {t['btnPrimaryHover']};
}}
QPushButton#PlayButton:pressed {{
    background: {t['btnPrimaryPress']};
}}
QPushButton#PlayButton:disabled {{
    background: {t['btnDisabledBg']};
    border-color: {t['btnDisabledBorder']};
    color: {t['btnDisabledText']};
}}
QPushButton#TransportSecondary {{
    background: {t['surface']};
    border: 1px solid {t['borderStrong']};
    border-radius: 6px;
    padding: 0 8px;
    min-height: 28px;   /* QSS 盒模型不含 1px 边框：28 + 2 = 视觉 30px */
    max-height: 28px;
    color: {t['text']};
    font-size: 13px;
    font-weight: 500;
}}
QPushButton#TransportSecondary:hover {{
    border-color: {t['accent']};
    color: {t['accent']};
}}
QPushButton#TransportSecondary:pressed {{
    background: {t['pressBg']};
}}
QPushButton#TransportSecondary:disabled {{
    background: {t['btnDisabledBg']};
    border-color: {t['btnDisabledBorder']};
    color: {t['btnDisabledText']};
}}
QLabel#TransportStatus {{
    color: {t['text']};
    font-size: 12.5px;
    background: transparent;
}}

/* 录制范围 chip 行：选中 = 强调蓝浅底 + 蓝字，未选 = 灰字透明底 */
QRadioButton#ScopeChip {{
    background: transparent;
    border: 1px solid transparent;
    border-radius: 6px;
    padding: 3px 12px;
    color: {t['textSub']};
    font-size: 12.5px;
}}
QRadioButton#ScopeChip:hover {{
    background: {t['hoverBg']};
    color: {t['text']};
}}
QRadioButton#ScopeChip:checked {{
    background: {t['accentSoft']};
    border-color: {t['accent']};
    color: {t['accent']};
    font-weight: 600;
}}
QRadioButton#ScopeChip::indicator {{
    width: 0px;
    height: 0px;
}}
QCheckBox#ScopeChip {{
    background: transparent;
    border: 1px solid transparent;
    border-radius: 6px;
    padding: 3px 10px 3px 8px;
    color: {t['textSub']};
    font-size: 12.5px;
}}
QCheckBox#ScopeChip:hover {{
    background: {t['hoverBg']};
    color: {t['text']};
}}
QCheckBox#ScopeChip:checked {{
    background: {t['accentSoft']};
    border-color: {t['accent']};
    color: {t['accent']};
    font-weight: 600;
}}
QCheckBox#ScopeChip::indicator {{
    width: 13px;
    height: 13px;
    border-radius: 3px;
}}
#RecBadge {{
    color: {t['danger']};
    font-size: 12px;
    font-weight: 600;
    background: transparent;
}}

/* ===================== 剪辑台详情卡（§8.6）===================== */
#DetailCard {{
    background: {t['surface2']};
    border-radius: 12px;
}}
#DetailText {{
    color: {t['text']};
    font-size: 13px;
    background: transparent;
}}

/* ===================== 状态行 chips（§2 / §6）=====================
   2026-12-18：状态行 36px 一条线，字体降到 11px 并收紧内边距，避免被截断 */
QLabel#StatusChip {{
    background: {t['surface2']};
    color: {t['textSub']};
    border-radius: 999px;
    padding: 1px 8px;
    font-size: 11px;
}}

/* ===================== 步骤工作台：右侧共用编辑区（方案三）===================== */
QWidget#Inspector {{
    background: {t['surface']};
    border: 1px solid {t['border']};
    border-radius: 12px;
}}
QFrame#InspectorLine {{
    background: {t['border']};
    border: none;
}}
QLabel#InspectorTitle {{
    color: {t['text']};
    font-size: 13.5px;
    font-weight: 600;
    background: transparent;
}}
QLabel#InspectorMono {{
    color: {t['textMuted']};
    font-family: "Consolas", "Cascadia Mono", monospace;
    font-size: 12px;
    background: transparent;
}}
QLabel#InspectorSub {{
    color: {t['textMuted']};
    font-size: 11.5px;
    background: transparent;
}}
QLabel#InspectorEmptyTitle {{
    color: {t['text']};
    font-size: 14px;
    font-weight: 600;
    background: transparent;
}}
QLabel#FormLabel {{
    color: {t['textSub']};
    font-size: 12.5px;
    background: transparent;
}}
QPushButton#BackButton {{
    border: 1px solid {t['border']};
    border-radius: 7px;
    padding: 4px 9px;
    background: {t['surface']};
    color: {t['textSub']};
    font-size: 12px;
}}
QPushButton#BackButton:hover {{
    border: 1px solid {t['accent']};
    background: {t['accentSoft']};
    color: {t['accent']};
}}
QPushButton#StepTile {{
    text-align: left;
    border: 1px solid {t['border']};
    border-radius: 7px;
    padding: 2px 8px;
    min-height: 20px;
    background: {t['surface']};
    color: {t['text']};
    font-size: 12px;
}}
QPushButton#StepTile:hover {{
    border: 1px solid {t['accent']};
    background: {t['accentSoft']};
    color: {t['accent']};
}}
QLineEdit#CoordField {{
    border: 1px solid {t['borderStrong']};
    border-radius: 6px;
    padding: 0 8px;
    min-height: 30px;
    background: {t['surface']};
    color: {t['text']};
    font-family: "Consolas", "Cascadia Mono", monospace;
    font-size: 13px;
    selection-background-color: {t['accent']};
}}
QLineEdit#CoordField:focus {{
    border: 1px solid {t['accent']};
}}
QLineEdit#CoordField:disabled {{
    background: {t['fieldDisabled']};
    color: {t['textMuted']};
}}

/* ===================== 映射编辑遮罩：右键动作菜单 / 修饰键 chip / 绑定气泡 ===================== */
QPushButton#ActionMenuItem {{
    background: transparent;
    border: 1px solid transparent;
    border-radius: 6px;
    padding: 4px 10px;
    color: {t['text']};
    font-size: 12.5px;
    text-align: left;
}}
QPushButton#ActionMenuItem:hover {{
    background: {t['accentSoft']};
    border-color: {t['accent']};
    color: {t['accent']};
}}
QPushButton#ModChip {{
    background: transparent;
    border: 1px solid {t['borderStrong']};
    border-radius: 6px;
    padding: 3px 10px;
    min-height: 18px;
    max-height: 18px;
    color: {t['textSub']};
    font-size: 12px;
}}
QPushButton#ModChip:hover {{
    color: {t['text']};
}}
QPushButton#ModChip:checked {{
    background: {t['accentSoft']};
    border-color: {t['accent']};
    color: {t['accent']};
    font-weight: 600;
}}
QFrame#BindBubble {{
    background: {t['surface']};
    border: 1px solid {t['borderStrong']};
    border-radius: 8px;
}}
/* 气泡上的「×」：取消这个取点（无边框的灰色小按钮，悬停变红） */
QPushButton#BubbleClose {{
    border: none;
    border-radius: 5px;
    padding: 0;
    background: transparent;
    color: {t['textSub']};
    font-size: 14px;
    font-weight: 600;
}}
QPushButton#BubbleClose:hover {{
    background: {t['dangerSoft']};
    color: {t['danger']};
}}
/* 快捷键冲突：气泡整框变红（配合左右抖动） */
QFrame#BindBubble[conflict="true"] {{
    border: 1px solid {t['danger']};
    background: {t['dangerSoft']};
}}
QListWidget#MapList {{
    background: transparent;
    border: none;
    outline: none;
}}
"""


def apply_to_dialog(dialog) -> None:
    """给对话框显式套一次**当前主题**的全局样式表。

    Qt 在 Windows 上不保证 ``QDialog`` 一定继承应用级样式
    （尤其是用 ``QDialog(parent)`` 创建、又自行设置过 palette 的情况），
    这里显式设置一次，保证弹窗里的按钮/输入框与主界面完全一致，
    不会退化成原生的灰色按钮。
    """
    try:
        dialog.setStyleSheet(build_stylesheet())
    except Exception:  # pragma: no cover - 样式失败不应影响功能
        pass


# ---------------------------------------------------------------------------
# 主题解析（system → light/dark）
# ---------------------------------------------------------------------------
def resolve_theme(mode: str) -> str:
    """把配置里的 ``system`` / ``light`` / ``dark`` 解析成实际主题名。

    ``system`` 读取 Windows「深色应用模式」注册表；读不到或非 Windows
    时回落浅色。切换系统主题不会实时跟随（仅启动时解析一次，
    见 DESIGN_LANGUAGE §10）。
    """
    mode = (mode or "system").strip().lower()
    if mode in ("light", "dark"):
        return mode
    if mode == "system":
        try:
            from utils.win_utils import windows_prefers_dark

            return "dark" if windows_prefers_dark() else "light"
        except Exception:  # pragma: no cover - 注册表读取失败按浅色
            return "light"
    return "light"


# 模块导入时用浅色初始化全部常量（main.py 启动早期会按配置再 set_theme）
_sync_constants()
