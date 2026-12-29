"""主窗口：现代极简布局（侧边栏导航 + 卡片式内容区）。

职责边界
--------
* 本模块只做“界面 + 编排”，录制/回放/热键的具体逻辑都在 ``core/`` 里；
* pynput 的监听线程回调一律通过 **Qt 信号** 转发到主线程后再操作界面，
  绝不在监听线程里直接碰控件；
* 程序自己注入的事件由 ``MacroPlayer.is_executing`` 标志位过滤，
  状态栏与列表都不会被自我回放污染；
* **步骤编辑**（删除 / 上移 / 下移 / 插入）统一在 :meth:`_apply_step_edit`
  里完成：改数据 → 重排时间戳 → 同步回放器与列表 → 置脏标记。
"""


import logging
import os
import re
import threading
import time
import traceback
from enum import Enum
from pathlib import Path
from typing import Any, Optional

from PySide6.QtCore import QPoint, QSize, Qt, QTimer, Signal
from PySide6.QtWidgets import (QButtonGroup, QCheckBox, QComboBox, QFileDialog,
                               QFrame, QHBoxLayout, QLabel, QLineEdit,
                               QMessageBox, QPushButton, QRadioButton,
                               QScrollArea, QSizePolicy, QStackedWidget,
                               QVBoxLayout, QWidget)

from core import event_parser as ep
from core import key_map as km
from core import quick_input as qi
from core import window_scope as ws
from core.config import (Config, DEFAULT_HOTKEYS, HOTKEY_LABELS,
                         QUICK_HOTKEY_ACTIONS, QUICK_HOTKEY_LABELS,
                         QUICK_PASSWORD_SLOTS)
from core.hotkey_manager import HotkeyManager, display_name, key_to_vk, parse_key
from core.hotkey_sets import delete_set, find_set, suggest_name, USER_PREFIX
from core.key_mapper import KeyMapper, MappingRunner
from core.player import MODE_STEP, MODE_TIMED, MacroPlayer
from core.platform import get_backend
from core.recorder import DEFAULT_IGNORED_KEYS, Recorder
from core.poll_recorder import PollRecorder
from ui import icons, styles
from ui.event_list import EventListWidget, _make_icon
from ui.frameless import WindowShell
from ui.script_manager import ScriptManagerPage
from ui.quick_page import QuickInputPage
from ui.key_map_page import KeyMapPage
from ui.map_editor import edit_key_map
from ui.settings import SettingsPage
from ui.shell import MorePanel, TabBar, TopBar, TransportBar
from ui.step_inspector import (STEP_TILES, StepInspector, cursor_position,
                              tile_for_step)
from ui.name_dialog import ask_name, script_stems
from ui.window_picker import pick_window
from ui.step_edit import StepEdit
from ui.time_dialog import ask_total_duration
from utils.win_utils import WINDOW_TITLE, ensure_dir, is_admin

log = logging.getLogger(__name__)

APP_VERSION = "1.3.0"

#: 内容区页面下标
#: 页面下标。第六阶段把「脚本库」上移为第一页并改名为「回放与脚本」：
#: 日常使用的入口放在最前面，降低「停在录制页误覆写已保存脚本」的风险。
#: 2026-11-13：快捷输入从设置页独立出来，插在第三位，设置/关于顺延。
#: 2026-12-17：按键映射按需求上移到第三位，快捷输入/设置/关于顺延。
PAGE_SCRIPTS = 0      # 回放与脚本（默认页）
PAGE_RECORD = 1       # 录制与步骤编辑
PAGE_KEYMAP = 2       # 按键映射（窗口内一个键对应一个鼠标动作）
PAGE_QUICK = 3        # 快捷输入（文本模拟打字）
PAGE_SETTINGS = 4
PAGE_ABOUT = 5
#: 向后兼容别名（旧代码/测试里用 PAGE_LIBRARY 指脚本页）
PAGE_LIBRARY = PAGE_SCRIPTS

#: 按钮内图标尺寸
_TOOL_ICON_SIZE = QSize(15, 15)

#: 续录时在已有脚本末尾留出的空白间隔（毫秒）。
#: 不留间隔的话，回放到接缝处会「上一个动作刚结束就立刻蹦出下一个」，
#: 有些程序会把它当成连续双击；0.5 秒既自然、也能让用户看清接缝。
_APPEND_GAP_MS = 500


class State(Enum):
    """程序运行状态。"""

    IDLE = "idle"
    RECORDING = "recording"
    RECORD_PAUSED = "record_paused"   # 录制暂停（暂停/继续录制热键）
    REPLAYING = "replaying"
    PAUSED = "paused"


#: 标准按钮 -> 中文文案（消除原生英文 Yes/No/Save/Discard/Cancel）
_STANDARD_BUTTON_TEXT: dict[QMessageBox.StandardButton, str] = {
    QMessageBox.Yes: "确定",
    QMessageBox.No: "取消",
    QMessageBox.Save: "保存",
    QMessageBox.Discard: "不保存",
    QMessageBox.Cancel: "取消",
}


def ask_question(parent, title: str, text: str,
                 buttons: QMessageBox.StandardButtons,
                 default_button: QMessageBox.StandardButton,
                 icon=QMessageBox.Question) -> QMessageBox.StandardButton:
    """带中文按钮的确认框，返回值仍为 ``QMessageBox.StandardButton``。

    与 ``QMessageBox.question`` 语义一致，但把标准按钮的英文文案替换为中文，
    消除界面里出现的 ``Yes / No``。测试可直接 monkeypatch 本函数。
    """
    box = QMessageBox(parent)
    box.setWindowTitle(title)
    box.setIcon(icon)
    box.setText(text)
    box.setStandardButtons(buttons)
    for std_btn, label in _STANDARD_BUTTON_TEXT.items():
        if buttons & std_btn:
            box.setButtonText(std_btn, label)
    box.setDefaultButton(default_button)
    box.exec()
    return box.standardButton(box.clickedButton())


class MainWindow(WindowShell):
    """MacroSmith 主窗口。"""

    # --- 跨线程信号（pynput 监听线程 -> Qt 主线程）----------------------
    sig_recorded = Signal(dict)          # 录制到一条事件
    sig_recorder_error = Signal(str)
    sig_hotkey = Signal(str)             # 热键动作名
    sig_player_event = Signal(int, dict)  # 模式一执行到某条原始事件
    sig_player_finished = Signal(str)    # finished / stopped
    sig_player_error = Signal(str)
    sig_poll_stop = Signal()             # 兼容轮询通道检测到停止热键（轮询线程）
    sig_poll_pause = Signal()            # 兼容轮询通道检测到暂停/继续热键（轮询线程）
    sig_quick_done = Signal(str)         # 快捷输入敲完（打字线程 -> 主线程）
    sig_keymap_fired = Signal(str)       # 一条按键映射执行完（映射线程 -> 主线程）
    sig_keymap_error = Signal(str)       # 映射执行失败（目标窗口不在了等）

    def __init__(self, config: Optional[Config] = None) -> None:
        super().__init__(WINDOW_TITLE)
        self.config = config or Config()
        self.state = State.IDLE
        # 窗口限定录制的状态：``_scope_target`` 是当前选中的目标窗口描述，
        # ``_scope_loading`` 用于屏蔽「程序化勾选单选按钮」时的配置回写。
        self._scope_target: Optional[ws.WindowRef] = None
        self._scope_loading = False
        #: 当前脚本自带的窗口绑定（回放以此为准，不受录制范围单选影响）
        self._script_target: Optional[ws.WindowRef] = None
        #: 当前脚本的坐标系：client = 窗口内相对坐标，screen = 屏幕绝对坐标
        self._coord_space = ws.COORD_SPACE_SCREEN
        #: 本次回放的窗口摆位结论（:class:`core.window_scope.GeometryPlan`）
        self._play_geometry: Optional[ws.GeometryPlan] = None
        #: 本次回放的守门判定器
        self._play_scope: Optional[ws.WindowScope] = None
        self._scope_wait_shown = False
        #: 回放期间轮询守门状态（等待窗口时给用户提示）
        self._scope_timer = QTimer(self)
        self._scope_timer.setInterval(300)
        self._scope_timer.timeout.connect(self._on_scope_tick)
        # ---------------- 按键映射（第三阶段） ----------------
        #: 映射绑定的目标窗口（与录制范围、脚本绑定互不影响）
        self._map_target: Optional[ws.WindowRef] = None
        #: 当前窗口的映射表（从 maps/<进程名>-<类名>.json 读出）
        self._key_map = km.KeyMap()
        #: 目标窗口失焦后只 aborts 一次，回到前台再重新允许
        self._keymap_aborted = False
        self._keymap_last_status = ""
        #: 上次尝试重新找回目标窗口的时刻（找不到时别每 250ms 枚举一次窗口）
        self._keymap_resolve_ts = 0.0
        #: 轮询映射状态：窗口在前台吗、映射还生效吗
        self._keymap_timer = QTimer(self)
        self._keymap_timer.setInterval(250)
        self._keymap_timer.timeout.connect(self._on_keymap_tick)
        # 样式表同时挂到窗口上，保证子控件无论从哪一层都能取到样式；
        # 主题已由 main.py 按配置解析并 set_theme（设计语言第 1 期）
        self.setStyleSheet(styles.build_stylesheet())
        # 无边框窗口需要显式设置窗口图标（任务栏与 Alt+Tab 都用它）
        # 另存一份原图标：_apply_state_icon() 要在它上面叠「录制中/回放中」徽标
        self._base_icon = None
        try:
            from utils.win_utils import load_app_icon

            icon = load_app_icon()
            if icon is not None and not icon.isNull():
                self._base_icon = icon
                self.setWindowIcon(icon)
        except Exception:  # pragma: no cover - 图标缺失不应影响启动
            log.debug("设置窗口图标失败", exc_info=True)

        self._pending_records: list[dict[str, Any]] = []   # 录制事件缓冲
        # 当前回放模式（timed / step）。2026-12-28 起界面没有模式下拉，
        # 它只由热键（F6/F7 → 模式一，PageDown/PageUp → 模式二）与配置默认值改变。
        self._play_mode = MODE_TIMED
        # 待高亮的原始事件下标（-1 = 没有）。只保留「最近一条」：
        # 界面每次只画最后一条，以前存 list 会在无限循环回放时随轮数线性增长（6.6）
        self._pending_highlight: int = -1
        # 续录状态：_append_mode 为真时，停止录制只清洗本次新增的事件，
        # 再把它们接在 _script_events[:_append_base] 后面（原有步骤不动）
        self._append_mode = False
        self._append_base = 0
        self._unsaved = False
        self._script_events: list[dict[str, Any]] = []     # 当前载入/录制的事件
        self._script_steps: list[ep.Step] = []             # 当前步骤（编辑后的事实来源）
        self._current_script: Optional[Path] = None        # 当前脚本文件路径
        self._hotkey_failures: list[str] = []
        self._initializing = False                         # 初始化期间抑制模式切换提示

        # ---------------- 核心组件 ----------------
        self.recorder = Recorder(
            is_executing=lambda: self.player.is_executing,
            on_event=self._on_recorder_event,
            on_error=self.sig_recorder_error.emit,
        )
        # 兼容轮询通道：腾讯系（WeGame/QQ游戏大厅）前台时低层钩子被反作弊
        # 过滤，轮询通道自动接管；普通前台时它不产事件，与钩子通道互补。
        self.poll_recorder = PollRecorder(
            is_executing=lambda: self.player.is_executing,
            on_event=self._on_recorder_event,
            on_error=self.sig_recorder_error.emit,
            on_stop_hotkey=self.sig_poll_stop.emit,
            on_pause_hotkey=self.sig_poll_pause.emit,
        )
        # 轮询线程检测到「停止录制热键」按下沿 -> 切回主线程停止录制
        self.sig_poll_stop.connect(self.stop_recording)
        # 轮询线程检测到「暂停/继续录制热键」按下沿 -> 切回主线程切换暂停
        self.sig_poll_pause.connect(self.toggle_recording_pause)
        self.player = MacroPlayer(
            on_event=lambda idx, evt: self.sig_player_event.emit(idx, evt),
            on_finished=self.sig_player_finished.emit,
            on_error=self.sig_player_error.emit,
        )
        self.hotkeys = HotkeyManager(
            is_executing=lambda: self.player.is_executing,
            exclusive=self.config.hotkey_exclusive,
        )
        # 按键映射服务：几何查询延迟到运行时（那时才解析出目标窗口句柄），
        # 注入守卫直接复用回放器的同一个"自身事件"标志。
        self.key_mapper = KeyMapper(runner=MappingRunner(
            geometry=lambda: self._keymap_geometry(),
            guard=self.player.injection_guard,
            on_fired=lambda m: self.sig_keymap_fired.emit(
                f"{m.display_key}，{m.describe()}"),
            on_error=self.sig_keymap_error.emit,
        ))
        if get_backend().caps.window_scope:
            self.hotkeys.set_key_map(self.key_mapper.lookup, self.key_mapper.pressed)

        # ---------------- 界面 ----------------
        self._build_ui()
        self._connect_signals()
        self._apply_options_from_config()
        self._restore_window_geometry()
        self._refresh_profile_combo()     # 方案下拉：必须在建好界面之后
        self._register_hotkeys()
        self._refresh_hotkey_conflicts(notify=False)
        self._restore_key_map_ui()
        self._refresh_status()
        self._set_state(State.IDLE)
        self.refresh_script_library()

        # 录制事件与回放高亮都以 120ms 为周期批量刷新，避免高频 UI 重绘
        self._ui_timer = QTimer(self)
        self._ui_timer.setInterval(120)
        self._ui_timer.timeout.connect(self._flush_ui_buffers)
        self._ui_timer.start()

        self._record_timer = QTimer(self)
        self._record_timer.setInterval(200)
        self._record_timer.timeout.connect(self._on_record_tick)

        # 系统权限自检：macOS 缺「辅助功能」授权时把用户领到系统设置。
        # Windows 上没有这一层（missing_permissions 恒为空），因此这一步无副作用。
        QTimer.singleShot(0, self._check_permissions)

    # ==================================================================
    # 界面搭建
    # ==================================================================
    def _build_ui(self) -> None:
        """装配 App Shell（方案三「工作台」）：顶栏 52px → 传输条 54px → 页面栈 → 状态行 36px。

        顶栏 = 宏匠 wordmark + 脚本 chip + 未保存徽标 + 5 个文字 Tab
        （步骤 / 脚本库 / 按键映射 / 快捷输入 / 设置）+ 主题 / 「···」；
        传输条在任何页面常驻：录制 / 回放 / 暂停 / 停止 + 状态灯 + 循环设置（无模式下拉）；
        关于页不占 Tab，从「···」进入。
        """
        self.setWindowTitle(WINDOW_TITLE)

        self.content_host_layout = QVBoxLayout(self.content_host)
        self.content_host_layout.setContentsMargins(0, 0, 0, 0)
        self.content_host_layout.setSpacing(0)

        # ---------------- 顶栏 52px（5 个文字 Tab 并入顶栏） ----------------
        self.top_bar = TopBar(self.content_host)
        self.content_host_layout.addWidget(self.top_bar)
        # ``self.tab_bar`` 是全程序通用的名字：指向顶栏内嵌的那一个实例
        self.tab_bar = self.top_bar.tab_bar

        # ---------------- 传输条 54px（任何页面常驻） ----------------
        self.transport = TransportBar(self.content_host)
        self.content_host_layout.addWidget(self.transport)

        # ---------------- 页面栈 ----------------
        self.pages = QStackedWidget(self.content_host)
        self.pages.setObjectName("ContentArea")
        self.pages.setSizePolicy(QSizePolicy.Expanding, QSizePolicy.Expanding)
        self.content_host_layout.addWidget(self.pages, 1)

        self.page_record = self._build_record_page()
        self.page_library = ScriptManagerPage(self.pages)
        self.page_keymap = KeyMapPage(self.pages)
        self.page_quick = QuickInputPage(self.pages)
        self.page_settings = SettingsPage(self.pages)
        self.page_about = self._build_about_page()
        # 顺序必须与 PAGE_* 常量一致：索引写错不会报错，只会静默地把用户
        # 带到错误的页面。关于页不占 Tab，从「···」进入。
        for page in (self.page_library, self.page_record, self.page_keymap,
                     self.page_quick, self.page_settings, self.page_about):
            self.pages.addWidget(page)
        self.pages.setCurrentIndex(PAGE_SCRIPTS)
        self.tab_bar.set_active("library")     # 默认页「脚本库」Tab 高亮

        # 步骤编辑器就在「步骤」页里：左侧步骤列表 + 右侧共用编辑区（方案三）
        # 顶栏脚本 chip：复用既有 script_name_edit 下拉框对象（接线不改）
        self.top_bar.add_script_widgets(self.script_name_edit, self.btn_new_script)
        # 循环 / 轮数直接内联在传输条右侧（2026-12-28 起没有「回放设置 ▾」弹层）
        self.transport.attach_play_settings(self.page_library.play_settings)

        # 「···」更多面板（Qt.Popup）：续录 / 重置指针 / 另存为 / 打开文件夹 /
        # 重设总时长 / 清空 / 关于。按钮是真正的 QPushButton，既有信号接线全部沿用。
        self.more_panel = MorePanel(self)
        # 「续录脚本」在步骤编辑按钮栏里（ui/event_list.py），其余在「···」面板
        self.btn_append_record = self.event_list.btn_append_record
        self.btn_reset_step = self.more_panel.btn_reset_step
        self.btn_save_as = self.more_panel.btn_save_as
        self.btn_load = self.more_panel.btn_load
        self.btn_clear = self.more_panel.btn_clear
        self.btn_duration = self.more_panel.btn_duration
        self.btn_about = self.more_panel.btn_about

        # 窗口级状态行（36px，窗口级唯一）：挂在 content_host 底部、页面堆栈之下，
        # 所有页面共享同一份（见 PROJECT_BIBLE 6.2 的警示：只能创建一次）。
        status_wrap = QWidget(self.content_host)
        status_wrap_layout = QVBoxLayout(status_wrap)
        status_wrap_layout.setContentsMargins(styles.CONTENT_MARGIN, 4,
                                              styles.CONTENT_MARGIN, 8)
        status_wrap_layout.setSpacing(0)
        self.status_bar = self._build_status_bar(status_wrap)
        status_wrap_layout.addWidget(self.status_bar)
        self.content_host_layout.addWidget(status_wrap)

    # ------------------------------------------------------------------
    def _build_record_page(self) -> QWidget:
        """「步骤」页：录制范围 chip 行 + 左列表 / 右共用编辑区（顶部脚本 chip 对象在此创建）。

        录制 / 回放 / 暂停 / 停止不在本页：它们在窗口级传输条上，任何页面常驻。
        """
        page = QWidget(self.pages)
        layout = QVBoxLayout(page)
        layout.setContentsMargins(styles.CONTENT_MARGIN, 10, styles.CONTENT_MARGIN, 8)
        layout.setSpacing(8)

        # ---------------- 顶栏脚本 chip（对象在此创建，实际布局在 TopBar） ----------------
        self._script_name = self._default_script_name()
        self.script_name_edit = QComboBox(page)
        self.script_name_edit.setObjectName("ScriptChip")
        # 纯下拉选择：不再允许直接输入名称（重命名走「新建脚本」/另存为）
        self.script_name_edit.setEditable(False)
        # 顶栏宽度不够时这个 chip 先让位（最少 150，长脚本名自动省略号）
        self.script_name_edit.setMinimumWidth(150)
        self.script_name_edit.setMinimumHeight(30)
        self.script_name_edit.setSizePolicy(QSizePolicy.Expanding, QSizePolicy.Fixed)
        self.script_name_edit.setPlaceholderText("未加载脚本")
        self.script_name_edit.setToolTip("点击下拉选择历史脚本，加载到当前界面。")
        self.script_name_edit.activated.connect(self._on_script_combo_activated)

        self.btn_new_script = QPushButton("新建脚本", page)
        self.btn_new_script.setObjectName("SecondaryButton")
        self.btn_new_script.setIcon(_make_icon(icons.ICON_PLUS, styles.ICON_ON_SECONDARY))
        self.btn_new_script.setIconSize(_TOOL_ICON_SIZE)
        self.btn_new_script.setCursor(Qt.PointingHandCursor)
        self.btn_new_script.setToolTip("新建一个空脚本（会先让你确认名称）")

        # ---------------- 传输条按钮别名（控件在 TransportBar 里，任何页面常驻） ----------------
        transport = self.transport
        self.btn_start_record = transport.btn_start_record
        self.btn_start_play = transport.btn_start_play
        self.btn_pause_record = transport.btn_pause_record
        self.btn_stop_record = transport.btn_stop_record
        self.btn_pause_play = transport.btn_pause_play
        self.btn_stop_play = transport.btn_stop_play

        # ---------------- 录制范围（紧凑一行） ----------------
        scope_row = QHBoxLayout()
        scope_row.setSpacing(10)
        scope_tip = QLabel("录制范围", page)
        scope_tip.setObjectName("Hint")
        scope_row.addWidget(scope_tip)

        self.radio_scope_full = QRadioButton("全屏", page)
        self.radio_scope_window = QRadioButton("指定窗口", page)
        # 两个单选 + 严格模式复选统一做成 chip：选中 = 强调蓝底 / 蓝字，未选 = 灰字
        for chip in (self.radio_scope_full, self.radio_scope_window):
            chip.setObjectName("ScopeChip")
        self.radio_scope_full.setToolTip("录制整个桌面（原有行为）")
        self.radio_scope_window.setToolTip(
            "只录制指定窗口：切到别的窗口时的操作不会记入脚本")
        self._scope_group = QButtonGroup(page)
        self._scope_group.addButton(self.radio_scope_full)
        self._scope_group.addButton(self.radio_scope_window)
        for radio in (self.radio_scope_full, self.radio_scope_window):
            radio.setCursor(Qt.PointingHandCursor)
            scope_row.addWidget(radio)

        self.lbl_scope_target = QLabel("", page)
        self.lbl_scope_target.setObjectName("Hint")
        scope_row.addWidget(self.lbl_scope_target)

        self.btn_pick_window = QPushButton("选择窗口", page)
        self.btn_pick_window.setObjectName("GhostButton")
        self.btn_pick_window.setCursor(Qt.PointingHandCursor)
        self.btn_pick_window.setToolTip("选择目标窗口（可倒计时抓取当前前台窗口）")
        scope_row.addWidget(self.btn_pick_window)

        # 严格模式（第四阶段）：窗口判定是否只认目标窗口本身。
        self.chk_scope_strict = QCheckBox("严格模式", page)
        self.chk_scope_strict.setObjectName("ScopeChip")
        self.chk_scope_strict.setToolTip(
            "关（默认）：目标程序自己的右键菜单、下拉列表、对话框也算「在窗口里」，"
            "所以菜单操作录得到。\n"
            "开：只认目标那一个窗口，别的窗口（哪怕是同一个程序的）一律不算，"
            "适合同一个程序会到处弹窗的情况。")
        self.chk_scope_strict.setCursor(Qt.PointingHandCursor)
        self.chk_scope_strict.toggled.connect(self._on_scope_strict_toggled)
        scope_row.addWidget(self.chk_scope_strict)
        scope_row.addStretch(1)
        layout.addLayout(scope_row)

        # 两个单选都要接：只接「全屏」时，点「指定窗口」只会让全屏变成未选中，
        # 收到的是 toggled(False) 会被直接忽略——选择器与目标文案都不会刷新。
        self.radio_scope_full.toggled.connect(self._on_scope_mode_toggled)
        self.radio_scope_window.toggled.connect(self._on_scope_mode_toggled)
        self.btn_pick_window.clicked.connect(self._on_pick_scope_window)
        self._restore_scope_ui()

        # ---------------- 步骤工作台：左列表 + 右侧共用编辑区（方案三） ----------------
        # 左：步骤列表（单击选中 = 右侧出现它的表单；双击 = 执行这一步）
        # 右：同一块区域的空态 / 插入面板 / 步骤表单三态切换，全程不弹窗
        self.event_list = EventListWidget(page)
        self.step_inspector = StepInspector(page)
        # 刚插入、还没点「✓ 完成」的那一步（右侧表单显示「撤销这次插入」）
        self._inspector_inserted_row = -1
        work = QHBoxLayout()
        work.setSpacing(12)
        # 右侧编辑面板比列表窄（2026-12-27 用户要求收窄，给「内容」列多留宽度）
        work.addWidget(self.event_list, 5)
        work.addWidget(self.step_inspector, 3)
        layout.addLayout(work, 1)

        page.setMinimumHeight(380)
        return page

    def minimumSizeHint(self):  # noqa: N802 - Qt 命名
        """允许窗口缩到 820x560；默认初始尺寸是 1000x700（见 WindowShell.sizeHint）。"""
        from PySide6.QtCore import QSize

        return QSize(self.MIN_WIDTH, self.MIN_HEIGHT)

    def _build_status_bar(self, parent: QWidget) -> QWidget:
        """底部状态行 36px：chips（事件/步数/时长/模式）+ 消息 + 热键（§2 / §6）。"""
        card = QWidget(parent)
        card.setObjectName("StatusCard")
        card.setFixedHeight(36)
        layout = QHBoxLayout(card)
        layout.setContentsMargins(10, 3, 10, 3)
        layout.setSpacing(6)

        self.mode_label = QLabel("模式一 · 原速")
        self.mode_label.setObjectName("StatusChip")
        layout.addWidget(self.mode_label)

        self.step_label = QLabel("步骤 0 / 0")
        self.step_label.setObjectName("StatusChip")
        layout.addWidget(self.step_label)

        self.loop_label = QLabel("")
        self.loop_label.setObjectName("Badge")
        self.loop_label.setToolTip("循环回放的当前轮次（只作用于模式一）")
        self.loop_label.setVisible(False)
        layout.addWidget(self.loop_label)

        # 状态消息：占中间弹性区（放不下的部分悬停可看 tooltip 全文）
        self.message_label = QLabel("准备就绪")
        self.message_label.setObjectName("StatusHint")
        self.message_label.setSizePolicy(QSizePolicy.Ignored, QSizePolicy.Preferred)
        self.message_label.setMinimumWidth(60)
        layout.addWidget(self.message_label, 1)

        self.event_count_label = QLabel("0 条事件 · 0 步")
        self.event_count_label.setObjectName("StatusChip")
        layout.addWidget(self.event_count_label)

        self.hotkey_label = QLabel("")
        self.hotkey_label.setObjectName("StatusHint")
        self.hotkey_label.setSizePolicy(QSizePolicy.Maximum, QSizePolicy.Preferred)
        layout.addWidget(self.hotkey_label)
        return card

    def _build_about_page(self) -> QWidget:
        """关于页。"""
        page = QWidget(self.pages)
        layout = QVBoxLayout(page)
        layout.setContentsMargins(styles.CONTENT_MARGIN, styles.CONTENT_MARGIN,
                                 styles.CONTENT_MARGIN, styles.CONTENT_MARGIN)
        layout.setSpacing(styles.CARD_SPACING)

        card = QWidget(page)
        card.setObjectName("Card")
        card_layout = QVBoxLayout(card)
        card_layout.setContentsMargins(20, 18, 20, 18)
        card_layout.setSpacing(7)

        name = QLabel("宏匠")
        name.setObjectName("CardTitle")
        card_layout.addWidget(name)

        lines = [
            f"版本：v{APP_VERSION}",
            "定位：键鼠录制/回放工具，类似按键精灵，单步热键执行，图形化步骤编辑。",
            "",
            "功能概览",
            "· 录制鼠标移动、点击、滚轮与键盘按键，带毫秒级相对时间戳",
            "· 步骤编辑器：勾选、批量删除、上移 / 下移、插入新步骤、保存回写",
            "· 脚本库：浏览、预览、加载、重命名、删除、新建脚本",
            "· 模式一 原速回放：按录制时的间隔重现全部操作，支持暂停与停止",
            "· 模式二 单步热键：按操作单元逐步执行，PageUp/PageDown 控制进度",
            "· 窗口限定录制 / 回放：只录指定窗口里的操作，坐标按目标窗口客户区存，"
            "窗口挪位置也能回放；可选严格模式（只认目标窗口本身，同程序弹窗不算在内）",
            "· 窗口内按键映射：把一个窗口里的某个键映射成鼠标单击 / 长按 / 拖动 / 滚轮，"
            "一个窗口一份映射、可命名切换；只在目标窗口前台时生效",
            "· 回放期间程序注入的事件会被自动忽略，不会二次录制",
            "· 快捷键方案：出厂<b>不占用任何按键</b>，在「设置 → 快捷键方案」里选一个现成的"
            "（随软件附带「标准方案」），或直接改某个键——第一次改键会自动另存为"
            "一个新方案文件，之后随时切回",
            "· 快捷输入：按热键把一段文本逐字符「敲」进当前输入框，不走剪贴板，"
            "密码框 / 远程桌面 / 禁止粘贴的输入框都能用（默认关闭，需手动开启；"
            "热键可自定义，留空则该功能不占键）",
            "· 快捷密码：三个槽各配一个热键，密码经 DPAPI + 附加熵加密保存在本机，"
            "只有宏匠能解出明文",
        ]
        for text in lines:
            label = QLabel(text)
            label.setObjectName("SectionTitle" if text == "功能概览" else "Hint")
            label.setWordWrap(True)
            card_layout.addWidget(label)

        card_layout.addSpacing(8)
        for caption, value in (("配置文件", self.config.path),
                               ("脚本目录", self.config.scripts_path())):
            row = QHBoxLayout()
            row.setSpacing(8)
            tag = QLabel(caption)
            tag.setObjectName("SectionTitle")
            tag.setFixedWidth(64)
            row.addWidget(tag)
            path_label = QLabel(str(value))
            path_label.setObjectName("Hint")
            path_label.setWordWrap(True)
            path_label.setTextInteractionFlags(Qt.TextSelectableByMouse)
            row.addWidget(path_label, 1)
            card_layout.addLayout(row)

        #: 开发者 / GitHub / 反馈建议（脚本目录下方三行）
        info_rows = [
            ("开发者", "帅帅@Shuaihuai9"),
            ("GitHub",
             '<a href="https://github.com/Shuaihuai9/MacroSmith">'
             'https://github.com/Shuaihuai9/MacroSmith</a>'),
            ("反馈建议",
             "欢迎在 GitHub 提 Issue 或发送邮件至 2669850983@qq.com"),
        ]
        for caption, value in info_rows:
            row = QHBoxLayout()
            row.setSpacing(8)
            tag = QLabel(caption)
            tag.setObjectName("SectionTitle")
            tag.setFixedWidth(64)
            row.addWidget(tag)
            info_label = QLabel(value)
            info_label.setObjectName("Hint")
            info_label.setWordWrap(True)
            info_label.setTextFormat(Qt.RichText)
            info_label.setOpenExternalLinks(True)
            info_label.setTextInteractionFlags(Qt.TextBrowserInteraction)
            row.addWidget(info_label, 1)
            card_layout.addLayout(row)

        # 功能概览越来越长：放进滚动区，窗口矮的时候不会被裁掉底部
        scroll = QScrollArea(page)
        scroll.setWidgetResizable(True)
        scroll.setFrameShape(QFrame.NoFrame)
        scroll.setWidget(card)
        layout.addWidget(scroll, 1)
        return page

    # ==================================================================
    # 信号连接
    # ==================================================================
    def _connect_signals(self) -> None:
        # Tab 导航（脚本 / 步骤 / 按键映射 / 快捷输入）+ 顶栏图标钮
        self.tab_bar.library_clicked.connect(lambda: self._show_page(PAGE_SCRIPTS))
        self.tab_bar.record_clicked.connect(lambda: self._show_page(PAGE_RECORD))
        self.tab_bar.keymap_clicked.connect(lambda: self._show_page(PAGE_KEYMAP))
        self.tab_bar.quick_clicked.connect(lambda: self._show_page(PAGE_QUICK))
        self.top_bar.settings_clicked.connect(lambda: self._show_page(PAGE_SETTINGS))
        self.top_bar.theme_clicked.connect(self._on_theme_button_clicked)
        self.top_bar.more_clicked.connect(self._on_more_clicked)

        # 舞台传输控制 + 「···」更多面板
        # 用 lambda 包一层：clicked 信号带 checked 参数，直接连到带默认参数的
        # 槽会把 False 当 append 传进去，语义上是错的
        self.btn_start_record.clicked.connect(lambda: self.start_recording())
        # 续录脚本按钮在步骤编辑栏，通过 edit_requested("append") 走统一入口
        self.btn_pause_record.clicked.connect(self.toggle_recording_pause)
        self.btn_stop_record.clicked.connect(self.stop_recording)
        self.btn_start_play.clicked.connect(self.start_replay)
        self.btn_pause_play.clicked.connect(self._toggle_pause)
        self.btn_stop_play.clicked.connect(self.stop_replay)
        self.btn_reset_step.clicked.connect(self.reset_step_pointer)
        self.btn_load.clicked.connect(self.open_script_folder)
        self.btn_save_as.clicked.connect(self.save_script_as)
        self.btn_clear.clicked.connect(self.clear_events)
        self.btn_new_script.clicked.connect(self.create_script)
        self.btn_duration.clicked.connect(lambda: self._on_edit_action("duration"))
        self.btn_about.clicked.connect(lambda: self._show_page(PAGE_ABOUT))
        # 点「···」面板里的任意一项后收起面板
        for btn in (self.btn_reset_step, self.btn_save_as, self.btn_load,
                    self.btn_duration, self.btn_clear, self.btn_about):
            btn.clicked.connect(self.more_panel.hide)

        # 步骤工作台：左列表 + 右侧共用编辑区
        self.event_list.row_activated.connect(self._on_row_activated)
        self.event_list.edit_requested.connect(self._on_edit_action)
        # 框选 / 按类型全选的结果由列表自己算，主窗口只负责把提示显示到状态栏
        self.event_list.hint.connect(self._set_message)
        # 单击某一行 → 右侧编辑区切到这一步的表单；「＋ 插入新步骤」→ 插入面板
        self.event_list.focus_changed.connect(self._on_step_focused)
        self.event_list.insert_requested.connect(self.show_insert_panel)
        # 行内悬停操作 ✎ ↑ ↓ ✕：按行处理（不走「勾选」那套批量入口）
        self.event_list.row_action.connect(self._on_row_action)
        # 右侧编辑区：字段改动即应用；插入 / 执行 / 复制 / 删除 / 撤销
        ins = self.step_inspector
        ins.insert_requested.connect(self.insert_step_tile)
        ins.apply_requested.connect(self._on_inspector_apply)
        ins.back_requested.connect(self.show_insert_panel)
        ins.run_requested.connect(self._on_row_activated)
        ins.duplicate_requested.connect(self.duplicate_step)
        ins.split_requested.connect(self.split_step)
        ins.delete_requested.connect(self.delete_step)
        ins.undo_insert_requested.connect(self.undo_insert_step)
        # 二级窗口左侧树形栏的数量跟随编辑器数据同步

        # 「回放与脚本」页（原脚本库）
        self.page_library.create_requested.connect(self.create_script)
        self.page_library.rename_requested.connect(self.rename_selected_script)
        self.page_library.delete_requested.connect(self.delete_selected_script)
        self.page_library.load_requested.connect(self.load_selected_script)
        self.page_library.release_requested.connect(self.release_script)
        self.page_library.refresh_requested.connect(self.refresh_script_library)
        self.page_library.open_dir_requested.connect(self.open_script_folder)
        self.page_library.duplicate_requested.connect(self.duplicate_selected_script)
        self.page_library.loop_changed.connect(self.on_loop_changed)

        # 设置页
        self.page_settings.hotkeys_saved.connect(self._save_hotkeys)
        self.page_settings.hotkeys_reload.connect(self._reload_hotkeys_from_config)
        self.page_settings.hotkey_edited.connect(self._on_hotkey_edited)
        self.page_settings.hotkey_profile_changed.connect(self._apply_hotkey_profile)
        self.page_settings.hotkey_profile_save_as.connect(self._save_profile_as)
        self.page_settings.hotkey_profile_delete.connect(self._delete_profile)
        self.page_settings.options_saved.connect(self._save_options)
        self.page_settings.exclusive_toggled.connect(self._on_exclusive_toggled)
        self.page_settings.merge_changed.connect(self._on_merge_changed)
        self.page_settings.merge_thresholds_changed.connect(
            self._on_merge_thresholds_changed)
        self.page_settings.idle_gap_changed.connect(self._on_idle_gap_changed)
        self.page_settings.theme_changed.connect(self._on_theme_changed)
        # 快捷输入页：保存（含密码/通道/热键）与总开关（立即生效）
        self.page_quick.save_requested.connect(self._save_quick_page)
        self.page_quick.enabled_toggled.connect(self._on_quick_enabled_toggled)
        self.page_quick.hotkey_edited.connect(self._on_hotkey_edited)

        # 跨线程信号（Qt 会按 AutoConnection 自动排队到主线程执行）
        self.sig_recorded.connect(self._on_recorded_on_ui)
        self.sig_recorder_error.connect(self._on_error)
        self.sig_player_event.connect(self._on_player_event)
        self.sig_player_finished.connect(self._on_player_finished)
        self.sig_player_error.connect(self._on_error)
        self.sig_hotkey.connect(self._on_hotkey_action)
        self.sig_quick_done.connect(self._set_message)
        # 按键映射页
        self.page_keymap.edit_requested.connect(self._on_edit_key_map)
        self.page_keymap.new_window_requested.connect(self._on_new_map_window)
        self.page_keymap.map_selected.connect(self._on_map_selected)
        self.page_keymap.delete_map_requested.connect(self._on_delete_map)
        self.page_keymap.enabled_toggled.connect(self._on_key_map_enabled)
        # 明细行内的悬停操作：✎ 进遮罩改这一条 / ✕ 删除这一条并立即落盘
        self.page_keymap.edit_mapping_requested.connect(self._on_edit_key_mapping)
        self.page_keymap.remove_mapping_requested.connect(self._on_remove_key_mapping)
        self.sig_keymap_fired.connect(self._on_key_map_fired)
        self.sig_keymap_error.connect(self._set_message)

    # ==================================================================
    # 热键
    # ==================================================================
    def _hotkey_bindings(self) -> dict[str, str]:
        """当前**应当注册**的热键全表。

        快捷输入那四条不能无条件注册：F1/F2/F3 在多数软件里另有用途，
        总开关关着还去占键，用户会觉得「键盘坏了」。具体取舍见
        :meth:`core.config.Config.quick_hotkey_bindings`。
        """
        bindings = {action: token for action, token
                    in self.config.hotkeys.items()
                    if action not in QUICK_HOTKEY_ACTIONS}
        bindings.update(self.config.quick_hotkey_bindings())
        return bindings

    def _register_hotkeys(self) -> None:
        """按配置重新注册全部全局热键，失败时提示用户改键。"""
        callbacks = {
            "record_start": lambda: self.sig_hotkey.emit("record_start"),
            "record_stop": lambda: self.sig_hotkey.emit("record_stop"),
            "record_pause": lambda: self.sig_hotkey.emit("record_pause"),
            "play_toggle": lambda: self.sig_hotkey.emit("play_toggle"),
            "pause_toggle": lambda: self.sig_hotkey.emit("pause_toggle"),
            "play_stop": lambda: self.sig_hotkey.emit("play_stop"),
            "step_next": lambda: self.sig_hotkey.emit("step_next"),
            "step_prev": lambda: self.sig_hotkey.emit("step_prev"),
            "step_reset": lambda: self.sig_hotkey.emit("step_reset"),
        }
        # 快捷输入：四个动作走同一条分发，具体敲什么由 _handle_quick_input 判断
        for action in QUICK_HOTKEY_ACTIONS:
            callbacks[action] = (
                lambda a=action: self.sig_hotkey.emit(a))
        for action, callback in callbacks.items():
            self.hotkeys.set_callback(action, callback)

        # 独占模式由配置决定（用户可在设置页开关）
        self.hotkeys.set_exclusive(self.config.hotkey_exclusive)

        bindings = self._hotkey_bindings()
        failed = self.hotkeys.register_all(bindings)
        # register_all 内部会在需要时重挂；这里保证「首次启动」也走同一路径，
        # 独占失败时 restart() 会自动退化到普通监听，热键不会失效。
        started = True
        if not self.hotkeys.is_running:
            started = self.hotkeys.restart()
        degraded = started and not self.hotkeys.exclusive
        if not started:
            failed = list(bindings.keys())
            err = getattr(self.hotkeys, "_last_error", "") or "未知原因"
            self._set_message(f"全局热键启动失败（{err}），请到“设置”页检查。")
        self._hotkey_failures = sorted(set(failed))

        if self._hotkey_failures:
            names = "、".join(self._hotkey_name(a) for a in self._hotkey_failures)
            self._set_message(f"以下热键注册失败：{names}。请到“设置”页改用其它按键。")
            QTimer.singleShot(300, lambda: self._warn_hotkey_failure(names))
        elif self.hotkeys.exclusive:
            # 独占模式已启用：钩子若被更高权限程序压制（UIPI），主动提示
            QTimer.singleShot(1200, self._check_exclusive_health)
        elif degraded:
            # 退化提示必须保留：用户需要知道按键不再被独占
            self._set_message(
                "热键独占模式启动失败，已退化为普通监听："
                "热键可用，但按键仍会传给前台程序。"
            )
        self._refresh_hotkey_hint()
        self._refresh_sidebar_hints()

    @staticmethod
    def _hotkey_name(action: str) -> str:
        """动作名 -> 给人看的名字（两套标签表都查一遍）。"""
        label = HOTKEY_LABELS.get(action)
        if label:
            return label[0]
        return QUICK_HOTKEY_LABELS.get(action, action)

    def _check_exclusive_health(self) -> None:
        """检查独占钩子是否真的在生效，失效时给出可操作的建议。"""
        if not self.hotkeys.exclusive or self.state is not State.IDLE:
            return
        if self.hotkeys.is_running and not self.hotkeys.hook_alive:
            self._set_message(
                "热键独占可能未生效：前台有更高权限（管理员）的程序时，"
                "Windows 会忽略本程序的键盘钩子。可尝试以管理员身份运行 宏匠，"
                "或在设置页关闭独占模式。"
            )

    def _warn_hotkey_failure(self, names: str) -> None:
        exclusive = self.config.hotkey_exclusive
        try:
            missing = tuple(get_backend().shell.missing_permissions())
        except Exception:  # pragma: no cover
            missing = ()
        if missing:
            # macOS：热键装不上十有八九是没给「辅助功能」授权，别让用户去猜
            extra = (f"\n\n当前缺少「{'、'.join(missing)}」授权：请到"
                     "「系统设置 → 隐私与安全性 → 辅助功能」勾选本程序后重启。")
        elif exclusive:
            extra = (
                "\n\n当前已开启「热键独占模式」。若独占失败，"
                "可尝试以管理员身份运行本程序，或在设置页关闭独占模式。"
            )
        else:
            extra = ""
        QMessageBox.warning(
            self,
            "热键注册失败",
            f"以下全局热键无法注册：\n{names}\n\n"
            "可能被其它程序占用或被安全软件拦截。\n"
            "请进入“设置”页把失败的热键改成其它按键后保存。" + extra,
        )
        self._show_page(PAGE_SETTINGS)

    def _check_permissions(self) -> None:
        """检查系统权限；缺什么就把用户领到系统设置（目前只有 macOS 用到）。

        为什么要在启动时做：macOS 没有「辅助功能」授权时，事件注入与
        ``CGEventTap`` 会**静默失效**——用户只会看到「回放没反应、热键不响应」，
        日志里也只有一条失败，不给引导的话完全无从下手。
        """
        backend = get_backend()
        try:
            missing = tuple(backend.shell.missing_permissions())
        except Exception:  # pragma: no cover - 平台层异常不该影响启动
            log.debug("读取系统权限失败", exc_info=True)
            return
        if not missing:
            return
        names = "、".join(missing)
        log.warning("缺少系统权限：%s（热键与回放都不会生效）", names)
        # 先让系统自己弹一次授权提示（同一程序只会弹一次，之后靠下面的按钮）
        try:
            backend.shell.request_permissions()
        except Exception:  # pragma: no cover - 提示失败不影响下面的引导
            log.debug("请求系统权限失败", exc_info=True)
        self._set_message(
            f"缺少「{names}」授权：热键与回放都不会生效，请到系统设置里勾选本程序。")
        box = QMessageBox(self)
        box.setWindowTitle("需要系统授权")
        box.setIcon(QMessageBox.Warning)
        box.setText(f"宏匠需要「{names}」授权才能工作。")
        box.setInformativeText(
            "全局热键、录制与回放都依赖它。\n"
            "打开系统设置勾选本程序后，请重启宏匠使其生效。")
        open_btn = box.addButton("打开系统设置", QMessageBox.AcceptRole)
        box.addButton("稍后再说", QMessageBox.RejectRole)
        box.exec()
        if box.clickedButton() is open_btn:
            try:
                backend.shell.open_permission_settings()
            except Exception:  # pragma: no cover
                log.debug("打开系统设置失败", exc_info=True)

    def _on_hotkey_action(self, action: str) -> None:
        """热键动作分发（已在主线程执行）。

        第九阶段策略：**任何模式下所有热键都生效，并自动切到对应模式**。

        * F12 开始录制：仅空闲（编辑态）时生效，等同点「开始录制」；
          录制中再按不重开一段，回放中按不抢状态机（见
          :meth:`_start_recording_by_hotkey`）。
        * F6 开始回放：空闲时无论当前是模式一还是模式二，一律切到
          **模式一**并开始原速回放；已在回放/暂停中则是暂停/继续切换。
        * F7 暂停/继续：回放/暂停中切换暂停；**模式二空闲**时视为
          「切到模式一并开始回放」；模式一空闲时提示先按 F6。
        * F8 停止：回放/暂停中停止并指针归零；模式二空闲且指针不在
          开头时把执行指针归零。
        * PageDown / PageUp / Home：一律切到 **模式二** 再执行
          （切换由 _enter_step_mode 完成；若模式一正在回放，会先停止
          当前回放再单步，两个执行通道互斥，见 _enter_step_mode）。
        """
        if action == "record_start":
            self._start_recording_by_hotkey()
            return
        # 快捷输入：与录制/回放状态机完全解耦，先走自己的分支
        if action in QUICK_HOTKEY_ACTIONS:
            # 这一行是「按了热键没反应」的分水岭：钩子那侧有
            # 「钩子看到按键」的日志，能走到这里说明热键确实触发了，
            # 问题就只可能在下面的守卫或注入环节。
            log.info("热键动作：%s（状态=%s）", action, self.state.value)
            self._handle_quick_input(action)
            return
        if action == "record_stop":
            if self.state in (State.RECORDING, State.RECORD_PAUSED):
                self.stop_recording()
            return
        if action == "record_pause":
            if self.state in (State.RECORDING, State.RECORD_PAUSED):
                self.toggle_recording_pause()
            return
        # 已释放脚本（或从未加载）时，回放与单步热键一律静默忽略
        if action in ("play_toggle", "pause_toggle", "play_stop",
                      "step_next", "step_prev", "step_reset"):
            if not self._current_events():
                return
        if action == "play_toggle":
            if self.state in (State.RECORDING, State.RECORD_PAUSED):
                return
            if self.state in (State.REPLAYING, State.PAUSED):
                self._toggle_pause()
            else:
                # 模式二下按 F6：先切回模式一，再开始原速回放
                self._ensure_mode(MODE_TIMED, "开始回放")
                self.start_replay()
            return
        if action == "pause_toggle":
            if self.state in (State.RECORDING, State.RECORD_PAUSED):
                return
            if self.state in (State.REPLAYING, State.PAUSED):
                self._toggle_pause()
            elif self._play_mode == MODE_STEP:
                # 模式二下按 F7：视为「切到模式一并开始回放」
                self._ensure_mode(MODE_TIMED, "暂停/继续")
                self.start_replay()
            else:
                self._set_message("当前不在回放中，F7 无效（需要先按 F6 开始回放）。")
            return
        if action == "play_stop":
            if self.state in (State.REPLAYING, State.PAUSED):
                self.stop_replay()
            elif self.player.step_index > 0:
                # 模式二空闲时 F8 = 停止：执行指针归零
                self.reset_step_pointer()
            return
        if action == "step_next":
            self.step_next()
            return
        if action == "step_prev":
            self.step_prev()
            return
        if action == "step_reset":
            if self.state in (State.RECORDING, State.RECORD_PAUSED):
                self._set_message("正在录制中，无法重置指针。")
                return
            self._enter_step_mode()
            self.reset_step_pointer()
            return

    # ==================================================================
    # 录制
    # ==================================================================
    def _start_recording_by_hotkey(self) -> None:
        """开始录制热键（默认 F12）：等同点「开始录制」，但带状态守卫。

        按钮在录制/回放中本来就是禁用的，热键是全局的、随时可能被误按，
        所以这里把两种情况都挡掉并给一句话，而不是让 ``start_recording``
        在回放中途把数据改掉。
        """
        if self.state in (State.RECORDING, State.RECORD_PAUSED):
            self._set_message("已经在录制中了，按停止录制键结束这一段。")
            return
        if self.state in (State.REPLAYING, State.PAUSED):
            self._set_message("正在回放中，先停止回放再开始录制。")
            return
        self.start_recording()

    # ==================================================================
    # 快捷输入（文本模拟打字）
    # ==================================================================
    def _handle_quick_input(self, action: str) -> None:
        """快捷输入热键的统一入口（主线程）。

        三种情况一律拒绝执行并说明原因，绝不让用户「按了没反应」：
        录制中、总开关关闭、来源为空（剪贴板非文本 / 密码没填）。

        **录制期间直接忽略**：注入的按键本身带 ``LLKHF_INJECTED``，录制器本来
        就收不到；但让程序边录边往目标窗口里灌字符，用户会搞不清自己录到了
        什么，所以这里更彻底一点——一个字符都不打。
        """
        if self.state in (State.RECORDING, State.RECORD_PAUSED):
            log.info("快捷输入被忽略：正在录制（%s）", action)
            self._set_message("录制中已忽略快捷输入：这些按键不会录进脚本。")
            return
        if not self.config.quick_input_enabled:
            log.info("快捷输入被忽略：总开关关闭（%s）", action)
            self._set_message(
                "快捷输入总开关是关的。请到侧边栏「快捷输入」页勾选"
                "「启用快捷输入」后重新注册热键。")
            return

        if action == "quick_paste":
            source = "剪贴板"
            text = get_backend().clipboard.read_text()
            if not text:
                self._set_message(
                    "剪贴板里没有可敲入的文本（可能是图片/文件，或"
                    "剪贴板正被其它程序占用）。")
                return
        else:
            try:
                index = QUICK_HOTKEY_ACTIONS.index(action)
            except ValueError:                      # pragma: no cover - 防御
                return
            source = f"快捷密码 {index}"
            text = self.config.quick_password(QUICK_PASSWORD_SLOTS[index - 1])
            if not text:
                log.info("快捷输入被忽略：%s 为空（可能保存时没填，或 DPAPI 解不开）", source)
                self._set_message(
                    f"{source}还是空的。请到侧边栏「快捷输入」页填好密码并保存。")
                return

        if not qi.sanitize(text):
            log.info("快捷输入被忽略：%s 里没有可敲的 ASCII 字符", source)
            self._set_message(
                f"{source}里没有可模拟输入的字符：本功能只敲半角 ASCII，"
                f"中文、全角符号、Emoji 会被丢弃。")
            return

        self._set_message(f"正在敲入{source}：{qi.describe_strokes(text)}…")
        self._start_quick_typing(text, source)

    def _start_quick_typing(self, text: str, source: str) -> None:
        """在后台线程逐字符敲击（几十个字符 × 8ms，不该卡住界面）。"""
        delay = self.config.quick_delay_ms
        method = self.config.quick_method
        click_first = self.config.quick_click_first
        #: 本次实际用的通道，由 type_text 回填（用于状态栏说明）
        used: dict[str, str] = {}

        def should_stop() -> bool:
            """打字途中开始录制/回放就收手：剩下的字符不许再进目标窗口。"""
            return self.state in (State.RECORDING, State.RECORD_PAUSED,
                                  State.REPLAYING, State.PAUSED)

        def work() -> None:
            backend = get_backend()
            # 打之前先把目标记下来：投不进去时最先要回答的问题就是
            # 「到底往哪个窗口打的」——焦点跑到自己窗口/终端上是最常见的乌龙，
            # 而这在状态栏里看不出来，只能看日志。窗口句柄是 Windows 概念，
            # 没有这个通道的平台（macOS）直接跳过。
            target = 0
            if backend.caps.message_input:
                try:
                    from core import direct_input

                    target = direct_input.focus_window()
                    log.info("快捷输入目标：hwnd=%s class=%r 通道=%s",
                             target, direct_input.class_name(target), method)
                except Exception:  # pragma: no cover - 诊断信息不影响打字
                    log.debug("记录快捷输入目标失败", exc_info=True)

            # 先补一次左键单击：QQ / 腾讯微云 / WeGame 的登录框是页面内输入框
            # （CEF/Electron 自绘），只有收到真实鼠标按下才把键盘焦点交给页面里
            # 那个 input；不点它们就把按键直接丢掉，而 SendInput 照样返回成功，
            # 日志上一点异常都看不出来。代价是**指针必须放在要输入的框上**
            # （参考工具也是这个规矩）。关掉这个开关就退回「纯键盘」。
            if click_first:
                try:
                    # 有「指针是否在目标窗口内」这条能力时才做前置判断；
                    # 没有窗口句柄的平台（macOS）直接按用户放好的指针点一下。
                    if (not backend.caps.cursor_in_window
                            or backend.screen.cursor_in_window(target)):
                        clicked = backend.injector.click()
                        log.info("快捷输入：先点一下左键（%s），指针位置 %s",
                                 "已发出" if clicked else "发送失败",
                                 backend.screen.cursor_pos())
                        time.sleep(0.05)   # 给页面一点时间响应 mousedown
                    else:
                        # 指针不在目标窗口里：那一下会把焦点抢到别处，宁可不点。
                        # 把指针与窗口矩形的**实际坐标**都记下来，不然下次看到
                        # 「跳过补点击」还是不知道是用户手移开了还是判定算错了。
                        log.info("快捷输入：指针 %s 不在目标窗口 %s 内，跳过补点击"
                                 "（页面内输入框需要把指针放到输入框上）",
                                 backend.screen.cursor_pos(),
                                 backend.screen.window_rect(target))
                except Exception:  # pragma: no cover - 点击失败不该拦住打字
                    log.debug("补点击失败", exc_info=True)

            try:
                typed = qi.type_text(text, delay_ms=delay, method=method,
                                     should_stop=should_stop,
                                     report=lambda ch: used.setdefault("ch", ch))
            except Exception:  # pragma: no cover - 注入被拦截等极端情况
                log.exception("快捷输入执行失败")
                self.sig_quick_done.emit(f"{source}输入失败，详情见日志。")
                return
            channel = used.get("ch", "")
            if channel == "message-failed":
                # 三条注入通道 + 窗口消息全都不通：多半是权限不够（UIPI，
                # 目标以管理员身份运行而本程序没有）或目标完全不吃消息
                # （纯 DirectInput 引擎）。别让用户以为敲成功了。
                hint = ("请用「以管理员身份运行」启动宏匠后重试"
                        if not backend.shell.is_admin() else
                        "目标程序的权限比宏匠高，任何模拟输入都进不去")
                self.sig_quick_done.emit(
                    f"{source}没能送进去：字符注入、物理按键、扫描码、窗口消息"
                    f"这四条路都被拦了。{hint}；仍不行就只能复制粘贴。")
                return
            note = {"message": "（窗口消息通道）",
                    "simulate": "（仅扫描码通道）",
                    "physical": "（物理按键通道）"}.get(channel, "")
            if typed < len(qi.sanitize(text)):
                self.sig_quick_done.emit(
                    f"{source}中途停止（已敲入 {typed} 个字符）{note}。")
                return
            self.sig_quick_done.emit(f"{source}已敲入 {typed} 个字符{note}。")

        threading.Thread(target=work, name="quick-input", daemon=True).start()

    def _save_quick_input(self, payload: dict[str, Any]) -> None:
        """把「快捷输入」的一组值写进配置（**不含热键校验、不重注册**）。

        拆成两步是因为热键要整体查重：调用方先过 :meth:`_save_hotkeys`
        （``register=False``），再调本方法写密码/通道，最后统一重注册。
        否则要么绕开查重，要么一次保存重注册两遍（会出现两个钩子）。
        """
        self.config.set("quick_input.enabled", bool(payload.get("enabled", False)))
        self.config.set("quick_input.paste_enabled",
                        bool(payload.get("paste_enabled", True)))
        if payload.get("delay_ms") is not None:
            self.config.set("quick_input.delay_ms", int(payload["delay_ms"]))
        if payload.get("method"):
            # 通道必须过 normalize：写进配置的是白名单值，手工改坏的配置
            # 会在下次启动时被 _sanitize 折回 auto，不至于让打字直接哑掉
            self.config.set("quick_input.mode",
                            qi.normalize_method(payload["method"]))
        if payload.get("click_first") is not None:
            self.config.set("quick_input.click_first", bool(payload["click_first"]))
        for slot in QUICK_PASSWORD_SLOTS:
            if slot in payload.get("passwords", {}):
                self.config.set_quick_password(slot, payload["passwords"][slot])
        self.config.save()

    def _save_quick_page(self, payload: dict[str, Any]) -> None:
        """「快捷输入」页的保存按钮。

        顺序很关键：

        1. 把本页三条热键并进**全量**热键表再校验——只校验本页的话，
           用户能把 F6 同时绑给「开始回放」和「快捷密码 1」；
        2. 校验通过后写密码/通道/开关；
        3. 最后**只重注册一次**（注册什么取决于第 2 步的结果：
           密码从空变成有值会让对应热键从「不占用」变成「占用」）。
        """
        merged = {action: self.config.hotkey(action)
                  for action in set(DEFAULT_HOTKEYS) | set(self.config.hotkeys)}
        merged.update(payload.get("hotkeys") or {})
        if not self._save_hotkeys(merged, register=False):
            return                      # 校验没通过：一个字段都不写
        self._save_quick_input(payload)
        self._register_hotkeys()
        self.page_quick.load_from_config(self.config)
        if self.config.quick_input_enabled:
            active = list(self.config.quick_hotkey_bindings())
            enabled = "、".join(
                f"{self.hotkeys.binding_display(a)} {QUICK_HOTKEY_LABELS[a]}"
                for a in active)
            if enabled:
                self._set_message(
                    f"快捷输入已保存并生效：{enabled}。密码已加密保存在本机。")
            else:
                self._set_message(
                    "快捷输入已保存，但还没有可用的热键：请填一段密码，"
                    "或给「剪贴板」那一条设一个热键。")
        else:
            self._set_message("快捷输入已关闭（热键已释放，不再占用任何按键）。")

    def _on_quick_enabled_toggled(self, enabled: bool) -> None:
        """总开关**立即生效并落盘**，不等「保存」按钮。

        为什么不等：用户勾上开关就去试热键了，若此时还没落盘，重启后开关
        自己变回关闭，这种「我明明开过」的困惑极难自证。见 ``ui/quick_page``。
        """
        self.config.set("quick_input.enabled", bool(enabled))
        self.config.save()
        self._register_hotkeys()
        # ★ 不要在这里 load_from_config：那会把用户正在输入的密码清空
        if not enabled:
            self._set_message("快捷输入已关闭：相关按键恢复成普通按键。")
            return
        active = list(self.config.quick_hotkey_bindings())
        if active:
            enabled_text = "、".join(
                f"{self.hotkeys.binding_display(a)} {QUICK_HOTKEY_LABELS[a]}"
                for a in active)
            self._set_message(f"快捷输入已启用并保持：{enabled_text}。")
        else:
            # 开着但一条热键都没注册：必须说清楚为什么，否则用户以为功能坏了
            self._set_message(
                "快捷输入已启用，但还没有可用的热键：请填一段密码，"
                "或给「剪贴板」设一个热键后保存。")

    # ==================================================================
    # 窗口限定录制：目标窗口的选择与保存（阶段一）
    # ==================================================================
    def _restore_scope_ui(self) -> None:
        """按配置恢复「录制范围」的界面状态（默认全屏）。"""
        self._scope_target = self.config.record_target
        mode = self.config.record_scope_mode
        self._scope_loading = True
        try:
            self.radio_scope_window.setChecked(mode == "window")
            self.radio_scope_full.setChecked(mode != "window")
            self.chk_scope_strict.setChecked(self.config.scope_strict)
        finally:
            self._scope_loading = False
        self._update_scope_row()

    def _update_scope_row(self) -> None:
        """刷新范围行的可见性与目标窗口文案。"""
        window_mode = bool(self.radio_scope_window.isChecked())
        self.lbl_scope_target.setVisible(window_mode)
        self.btn_pick_window.setVisible(window_mode)
        self.chk_scope_strict.setVisible(window_mode)
        if not window_mode:
            return
        target = self._scope_target
        if target is None:
            self.lbl_scope_target.setText("：尚未选择窗口")
            return
        # 只在切换/选择时查一次，不参与录制时的逐帧刷新
        found = ws.resolve(target) is not None
        self.lbl_scope_target.setText(
            "：" + target.describe() + ("" if found else "（当前未找到）"))

    def _on_scope_mode_toggled(self, checked: bool) -> None:
        if not checked or self._scope_loading:
            return
        mode = "window" if self.radio_scope_window.isChecked() else "fullscreen"
        if mode == "window" and self._scope_target is None:
            # 不允许带着空绑定进入「指定窗口」，直接弹选择器
            self._on_pick_scope_window()
        self.config.set_record_scope_mode(
            "window" if self.radio_scope_window.isChecked() else "fullscreen")
        self.config.save()
        self._update_scope_row()

    def _on_scope_strict_toggled(self, checked: bool) -> None:
        """严格模式开关：立即落盘，下次录制/守门按新规则判定。"""
        if self._scope_loading:
            return
        self.config.set("player.scope_strict", bool(checked))
        self.config.save()
        self._set_message(
            "窗口判定：严格模式（只认目标窗口本身）"
            if checked else
            "窗口判定：同进程的菜单/对话框也算在窗口内")

    def _on_pick_scope_window(self) -> None:
        ref = pick_window(self, self._scope_target)
        if ref is None:
            if self._scope_target is None:
                # 取消了又没有历史目标：退回全屏，不留在半截状态
                self._scope_loading = True
                try:
                    self.radio_scope_full.setChecked(True)
                finally:
                    self._scope_loading = False
                self.config.set_record_scope_mode("fullscreen")
                self.config.save()
            self._update_scope_row()
            return
        self._scope_target = ref
        self.config.set_record_target(ref)
        self.config.set_record_scope_mode("window")
        self.config.save()
        self._scope_loading = True
        try:
            self.radio_scope_window.setChecked(True)
        finally:
            self._scope_loading = False
        self._update_scope_row()
        self._set_message(f"录制范围已限定为：{ref.describe()}")

    def _current_target_binding(self) -> Optional[ws.WindowRef]:
        """当前脚本该写入的窗口绑定；全屏模式下一律不写。"""
        if self.radio_scope_window.isChecked():
            ref = self._scope_target
            if ref is None:
                return None
            # 坐标系跟着脚本：窗口内录的就是相对坐标，全屏录的是屏幕坐标
            return ref.with_coord_space(self._coord_space)
        return None

    # ==================================================================
    # 按键映射（第三阶段：窗口内一个键对应一个鼠标动作）
    # ==================================================================
    def _restore_key_map_ui(self) -> None:
        """启动时恢复映射页：上次选过的窗口 + 总开关 + 该窗口的映射表。"""
        ref = self.config.record_target
        self._set_map_target(ref, remember=False)
        self.page_keymap.set_enabled(bool(self.config.get("key_map.enabled", False)))
        self._keymap_timer.start()

    def _map_hotkey_labels(self) -> dict[str, str]:
        """动作名 -> 中文名（映射冲突提示要说清撞了哪个功能）。"""
        labels: dict[str, str] = {}
        for action in self._hotkey_bindings():
            labels[action] = self._hotkey_name(action)
        return labels

    def _set_map_target(self, ref: Optional[ws.WindowRef],
                        remember: bool = False) -> None:
        """切换映射的目标窗口：重新解析句柄并载入该窗口的映射文件。"""
        self._map_target = ref
        if remember:
            self.config.set_record_target(ref)
            self.config.save()
        self._keymap_resolve_ts = time.monotonic()
        ready = False
        if ref is not None:
            ready = self.key_mapper.set_target(ref)
            self._key_map = km.load_map(self.config.base_dir, ref)
        else:
            self.key_mapper.set_target(None)
            self._key_map = km.KeyMap()
        self.key_mapper.set_map(self._key_map)
        self.page_keymap.set_mappings(self._key_map.items)
        self._apply_key_map_enabled()
        self._refresh_key_map_ui(ready=ready)
        self._refresh_map_list()

    def _keymap_geometry(self) -> Optional[tuple[int, int, int, int]]:
        """目标窗口**当前**客户区的屏幕矩形（映射坐标换算的基准）。"""
        handle = self.key_mapper.handle
        if not handle:
            return None
        info = ws.snapshot(handle)
        if info is None or info.client_rect is None:
            return None
        return info.client_rect

    def _apply_key_map_enabled(self) -> None:
        """按「配置开关 + 当前状态 + 是否绑定窗口」算映射是否真的生效。

        录制与回放期间必须停用：录制时映射注入的点击会被录成脚本步骤，
        回放时物理按键也不该在旁边乱点。
        """
        wanted = bool(self.config.get("key_map.enabled", False))
        active = (wanted and self.state is State.IDLE
                  and self._map_target is not None
                  and bool(self.key_mapper.handle))
        was = self.key_mapper.enabled
        self.key_mapper.set_enabled(active)
        if was and not active:
            self.key_mapper.abort()
        if not active:
            self._keymap_aborted = False

    def _refresh_key_map_ui(self, ready: Optional[bool] = None) -> None:
        """把映射的现状同步到页面（目标窗口、开关、表格、提示、冲突）。"""
        if not hasattr(self, "page_keymap"):
            return
        ref = self._map_target
        if ref is None:
            text = "未绑定窗口（点「在窗口上编辑映射」，在遮罩上单击目标窗口）"
        else:
            if ready is None:
                ready = bool(self.key_mapper.handle)
            text = ref.describe()
            if not ready:
                text += "（现在没找到这个窗口）"
        self.page_keymap.set_target_text(text, ready=bool(ref) and bool(ready),
                                         bound=ref is not None)

        caps = get_backend().caps
        if not caps.window_scope:
            notice = "当前系统不支持窗口查询，按键映射不可用（仅 Windows 支持）。"
        elif not self.hotkeys.exclusive:
            notice = ("热键独占模式未开启：映射必须吞键，"
                      "请到「设置」页开启独占模式后再用。")
        elif not self.hotkeys.is_running:
            notice = "全局热键没有启动，映射不会生效。"
        else:
            notice = ""
        self.page_keymap.set_notice(notice)
        self.page_keymap.set_enabled(bool(self.config.get("key_map.enabled", False)))
        self.page_keymap.set_mappings(self._key_map.items)
        self._refresh_key_map_conflicts()
        self._update_keymap_status()

    def _refresh_key_map_conflicts(self) -> None:
        """已保存的映射与全局热键的冲突（热键改了就重算，页面上直接标红）。"""
        if not hasattr(self, "page_keymap"):
            return
        pairs = [(combo, self._hotkey_name(action))
                 for combo, action in self._key_map.conflicts(self._hotkey_bindings())]
        self.page_keymap.set_conflicts(pairs)

    def _on_edit_key_map(self) -> None:
        self._open_key_map_editor(force_pick=False)

    def _on_edit_key_mapping(self, row: int) -> None:
        """明细行里的 ✎：打开遮罩并直接进到这一条映射的编辑表单。"""
        self._open_key_map_editor(force_pick=False, focus_index=int(row))

    def _on_remove_key_mapping(self, row: int) -> None:
        """明细行里的 ✕：删掉这一条映射并立即落盘（其余映射原样保留）。"""
        ref = self._map_target
        if ref is None or not (0 <= int(row) < len(self._key_map.items)):
            return
        removed = self._key_map.items[int(row)]
        items = [m for index, m in enumerate(self._key_map.items) if index != int(row)]
        error = self._commit_key_map(ref, items, self._key_map.name)
        if error:
            self._set_message(error)
        else:
            self._set_message(
                f"已删除映射「{removed.display_key}」（{removed.display_kind}）。")

    def _on_new_map_window(self) -> None:
        self._open_key_map_editor(force_pick=True)

    def _open_key_map_editor(self, force_pick: bool, focus_index: int = -1) -> None:
        """打开全屏编辑遮罩：选窗口 → 在窗口上取点编辑 → 完成编辑即保存。

        ``force_pick=True``：无论是否已绑定窗口，都先让用户点一个窗口
        （页面左侧「选择新窗口」）。``focus_index``：打开后直接进到第几条映射的
        编辑表单（-1 = 停在列表）。

        ★ 编辑期间**挂起全局热键**：用户要把 F6/F9 这类键录进映射，热键必须让路，
        否则按一下就开始录制/回放了。遮罩里的编辑也在此期间暂停映射本身。
        """
        if not get_backend().caps.window_scope:
            self._set_message("当前系统不支持窗口查询，按键映射不可用。")
            return
        if not self.hotkeys.exclusive:
            QMessageBox.information(
                self, "按键映射",
                "按键映射需要吞掉按键，只能在「热键独占模式」下工作。\n\n"
                "请到「设置」页开启独占模式后再编辑映射。")
            return
        ref = self._map_target
        restore_maximized = bool(self.windowState() & Qt.WindowMaximized)
        self.hotkeys.set_suspended(True)
        self.key_mapper.set_enabled(False)
        # 遮罩铺满全屏；主窗口留在最前面只会挡住目标窗口（用户上一次就是
        # 看到"资源管理器被挡在宏匠后面"）。先把主窗口最小化，编辑完再放回来。
        # ★ 遮罩的父窗口必须传 None：带父窗口的话，主窗口一最小化，
        #   子窗口会跟着一起消失，用户看到的就是"点了没反应"。
        self.showMinimized()
        try:
            target, saved, saved_name = edit_key_map(
                None, ref,
                # 「选择新窗口」：新窗口的映射从空表开始，不能把旧窗口的
                # 映射顺手带过去（否则用户会以为新窗口本来就有这些键）。
                [] if force_pick else self._key_map.items,
                self._hotkey_bindings(), self._map_hotkey_labels(),
                # 名称跟着窗口走：新窗口从空白开始起名
                "" if force_pick else self._key_map.name,
                validator=self._commit_key_map, force_pick=force_pick,
                focus_index=-1 if force_pick else int(focus_index))
        except Exception:
            # 遮罩打不开时必须让用户看到原因：否则表现就是"点了没反应"。
            log.exception("打开按键映射编辑遮罩失败")
            # 先把主窗口放回来，再弹错误框——否则父窗口还最小化着，
            # 提示框会孤零零挂在桌面上。
            self._restore_after_map_editor(restore_maximized)
            QMessageBox.warning(
                self, "按键映射",
                "打开编辑遮罩失败，详见日志：\n"
                f"{traceback.format_exc(limit=2)}")
            target, saved, saved_name = None, None, ""
        finally:
            self.hotkeys.set_suspended(False)
            self._apply_key_map_enabled()
            self._restore_after_map_editor(restore_maximized)
        if saved is None:
            # 只选了窗口、没保存映射：绑定照样生效（下次进这个窗口的映射）
            if target is not None and target != ref:
                self._set_map_target(target, remember=True)
                self._set_message(f"映射目标已切换：{target.describe()}")
        else:
            self._refresh_key_map_ui()
            label = f"映射「{saved_name}」" if saved_name else f"{len(saved)} 条映射"
            if self.config.get("key_map.enabled", False):
                self._set_message(f"已保存{label}，映射已生效。")
            else:
                self._set_message(
                    f"已保存{label}；勾选「启用按键映射」后生效。")
        self._refresh_map_list()

    def _restore_after_map_editor(self, maximized: bool) -> None:
        """编辑遮罩关掉后把主窗口放回来（原来最大化就还原最大化）。

        ``showNormal()`` 只会回到普通状态，所以最大化要单独走一次
        ``showMaximized()``，否则用户会看到窗口"变小了"。
        """
        if maximized:
            self.showMaximized()
        else:
            self.showNormal()
        self.raise_()
        self.activateWindow()

    def _refresh_map_list(self) -> None:
        """刷新左侧列表：maps 目录里所有窗口的映射（点一下即切换）。"""
        if not hasattr(self, "page_keymap"):
            return
        entries = km.list_maps(self.config.base_dir)
        stem = km.map_stem(self._map_target) if self._map_target is not None else ""
        self.page_keymap.set_map_entries(entries, stem)

    def _on_map_selected(self, stem: str) -> None:
        """左侧列表里点了某个窗口：把映射目标切到它并载入它的映射。"""
        for entry in km.list_maps(self.config.base_dir):
            if entry.stem != stem:
                continue
            ref = entry.ref()
            if ref is None:
                return
            self._set_map_target(ref, remember=True)
            self._set_message(f"已切换到：{entry.display_name}（{entry.count} 条映射）")
            return

    def _on_delete_map(self, stem: str) -> None:
        """删除某个窗口的整份映射（列表里的「删除此映射」）。"""
        entries = {entry.stem: entry for entry in km.list_maps(self.config.base_dir)}
        entry = entries.get(stem)
        if entry is None:
            self._refresh_map_list()
            return
        answer = ask_question(
            self, "按键映射",
            f"确定删除这个窗口的全部映射吗？\n\n{entry.display_name}"
            f"（{entry.count} 条）\n\n删除后不可撤销。",
            QMessageBox.Yes | QMessageBox.No, QMessageBox.No)
        if answer != QMessageBox.Yes:
            return
        if not km.delete_map(self.config.base_dir, stem):
            self._on_error("映射删除失败（详见日志）。")
            return
        current = km.map_stem(self._map_target) if self._map_target is not None else ""
        if current == stem:
            # 删的就是当前目标：解绑并清空，避免界面还显示已删的映射
            self._set_map_target(None, remember=True)
        self._refresh_map_list()
        self._set_message(f"已删除映射：{entry.display_name}")

    def _commit_key_map(self, ref: ws.WindowRef,
                        mappings: list, name: str = "") -> str:
        """编辑遮罩的保存回调：校验 → 查冲突 → 写盘 → 立即生效。

        ``name`` 是用户起的映射名称（可留空，留空时列表显示窗口标题）。

        返回空串表示成功；返回非空串会被遮罩显示在面板上，且**不关闭**，
        用户可以继续改（这样"撞了热键/点位没设"不会把一屏编辑全丢掉）。
        """
        key_map = km.KeyMap(mappings, name=name)
        for mapping in key_map.items:
            error = mapping.validate()
            if error:
                return f"「{mapping.display_key or '未命名'}」不合法：{error}"
        conflicts = key_map.conflicts(self._hotkey_bindings())
        if conflicts:
            names = "、".join(
                f"{km.combo_display(combo)}（{self._hotkey_name(action)}）"
                for combo, action in conflicts)
            return (f"这些键与全局热键冲突，映射永远不会触发：{names}。\n"
                    "请换一个映射键，或先到设置页改掉那些热键。")
        path = km.save_map(self.config.base_dir, ref, key_map)
        if path is None:
            return "保存失败：无法写入 maps 目录（详见日志）。"
        self._map_target = ref
        self.config.set_record_target(ref)
        self.config.save()
        self._key_map = key_map
        self.key_mapper.set_target(ref)
        self.key_mapper.set_map(key_map)
        self.page_keymap.set_mappings(key_map.items)
        self._keymap_resolve_ts = time.monotonic()
        self._apply_key_map_enabled()
        self._refresh_map_list()
        log.info("按键映射已保存：%s → %s", ref.describe(), path)
        return ""

    def _on_key_map_enabled(self, checked: bool) -> None:
        """映射总开关：勾选即落盘并生效（与快捷输入页同一原则）。"""
        if checked:
            if not get_backend().caps.window_scope:
                self.page_keymap.set_enabled(False)
                self._set_message("当前系统不支持窗口查询，按键映射不可用。")
                return
            if self._map_target is None:
                self.page_keymap.set_enabled(False)
                QMessageBox.information(
                    self, "按键映射",
                    "请先点「在窗口上编辑映射」指定要映射的窗口，"
                    "再启用按键映射。")
                return
            if not self.hotkeys.exclusive:
                self.page_keymap.set_enabled(False)
                QMessageBox.information(
                    self, "按键映射",
                    "按键映射需要吞掉按键，只能在「热键独占模式」下工作。\n\n"
                    "请到「设置」页开启独占模式后再启用映射。")
                return
        self.config.set("key_map.enabled", bool(checked))
        self.config.save()
        self._apply_key_map_enabled()
        self.page_keymap.set_enabled(bool(checked))
        self._update_keymap_status()
        self._set_message("按键映射已启用。" if checked else "按键映射已关闭。")

    def _on_keymap_tick(self) -> None:
        """250ms 轮询：目标窗口还在不在、前台变了没有、失焦立刻松开鼠标。"""
        if self._map_target is None:
            return
        mapper = self.key_mapper
        if not mapper.handle:
            # 窗口可能刚启动/重启：每 2 秒尝试重新找回一次，别每 tick 都枚举
            if time.monotonic() - self._keymap_resolve_ts >= 2.0:
                self._keymap_resolve_ts = time.monotonic()
                if mapper.refresh_target():
                    self._apply_key_map_enabled()
                    self._refresh_key_map_ui(ready=True)
            self._update_keymap_status()
            return
        if mapper.enabled:
            if mapper.is_foreground():
                self._keymap_aborted = False
            elif not self._keymap_aborted:
                # 失焦 → 立刻松开按着的鼠标键（长按/拖动做到一半切走窗口）
                self._keymap_aborted = True
                mapper.abort()
        self._update_keymap_status()

    def _update_keymap_status(self) -> None:
        if not hasattr(self, "page_keymap"):
            return
        text = self.key_mapper.status_text()
        if text != self._keymap_last_status:
            self._keymap_last_status = text
            self.page_keymap.set_status(text)

    def _on_key_map_fired(self, text: str) -> None:
        """一条映射执行完（映射线程 -> 主线程）：状态栏给一句反馈。"""
        self._set_message(f"已执行映射：{text}")

    def start_recording(self, append: bool = False) -> None:
        """开始录制。

        ``append=False``（默认）：全新录制。已有步骤时先确认覆盖。
        ``append=True``：**续录**——保留现有步骤，把本次录到的事件接在末尾。
        时间戳会整体偏移到「已有脚本结束时刻 + :data:`_APPEND_GAP_MS`」，
        所以回放时接缝处有一段自然停顿，不会像两段硬拼在一起。
        """
        if not self._ensure_mode(MODE_TIMED, "续录" if append else "开始录制"):
            return
        offset_ms = 0
        if append:
            # 续录必须有内容可接；按钮平时已禁用，这里再兜一层（热键/脚本调用）
            if not self._script_steps:
                self._set_message("当前没有步骤可续录，请先录制或载入一个脚本。")
                return
            offset_ms = ep.events_duration_ms(self._script_events) + _APPEND_GAP_MS
        else:
            # 只有当前确实有录制好的步骤时，才先问清楚再覆盖；空脚本（0 步）
            # 直接清空开始，不弹窗，避免「新建空脚本后点录制」被无谓打扰。
            if self._script_steps:
                if not self._confirm_replace_for_record():
                    return
        player = self.config.get("player", {}) or {}
        # 窗口限定录制：只有选了「指定窗口」才建判定器；建不出来就不开录，
        # 绝不在"用户以为是限定录制、实际全屏录制"的状态下开跑。
        scope = None
        if self.radio_scope_window.isChecked():
            ref = self._scope_target
            if ref is None:
                self._set_message("请先选择要录制的目标窗口。")
                return
            scope = ws.WindowScope(ref, strict=self.config.scope_strict)
            if not scope.ready:
                self._on_error(
                    f"未找到目标窗口『{ref.display_name}』：可能已关闭或换了窗口，"
                    "请重新选择，或把录制范围切回「全屏」。")
                return
        self.recorder.set_scope(scope)
        self.poll_recorder.set_scope(scope)
        # 窗口内录制 → 坐标存成"相对客户区"；全屏录制 → 屏幕绝对坐标
        self._coord_space = (ws.COORD_SPACE_CLIENT if scope is not None
                             else ws.COORD_SPACE_SCREEN)
        ok = self.recorder.start(
            min_interval_ms=int(player.get("move_min_interval_ms", 50)),
            min_distance_px=int(player.get("move_min_distance_px", 2)),
            time_offset_ms=offset_ms,
        )
        if not ok:
            self._on_error("录制启动失败：可能是监听器无法启动（权限或安全软件限制）。")
            return
        # 兼容通道与钩子通道共用时间基与参数；它只在腾讯系前台产出事件，
        # 启动失败不影响普通录制，仅记录日志。
        stop_vk = 0x78   # 默认 F9
        pause_vk = 0x7A  # 默认 F11
        start_vk = 0x7B  # 默认 F12
        hotkeys = self.config.get("hotkeys", {}) or {}
        try:
            vk = key_to_vk(hotkeys.get("record_stop", "f9"))
            if isinstance(vk, int):
                stop_vk = vk
        except Exception:
            log.debug("解析停止热键 VK 失败，兼容通道使用默认 F9", exc_info=True)
        try:
            vk = key_to_vk(hotkeys.get("record_pause", "f11"))
            if isinstance(vk, int):
                pause_vk = vk
        except Exception:
            log.debug("解析暂停热键 VK 失败，兼容通道使用默认 F11", exc_info=True)
        try:
            vk = key_to_vk(hotkeys.get("record_start", "f12"))
            if isinstance(vk, int):
                start_vk = vk
        except Exception:
            log.debug("解析开始录制热键 VK 失败，兼容通道使用默认 F12", exc_info=True)
        # 录制期间，把开始/停止/暂停控制键的 token 与 vk 两种写法都加入忽略名单，
        # 保证用户改键后同样不会把控制键录进脚本（录制中误按 F12 不该变成一步按键）。
        self.recorder.ignored_keys = set(DEFAULT_IGNORED_KEYS)
        for action in ("record_start", "record_stop", "record_pause"):
            token = str(hotkeys.get(action, "")).strip().lower()
            if token:
                self.recorder.ignored_keys.add(token)
            vk = key_to_vk(token) if token else None
            if isinstance(vk, int):
                self.recorder.ignored_keys.add(f"vk:{vk}")
        # 快捷输入热键同理：它们是「控制键」，一旦当了热键就不该再被录进脚本。
        # 只加**当前真正注册**的那几条——总开关关着时 F1/F2/F3 仍是普通按键，
        # 用户完全可能想录一段「按 F2 重命名文件」的操作，不能一并屏蔽。
        for token in self.config.quick_hotkey_bindings().values():
            token = str(token).strip().lower()
            if token:
                self.recorder.ignored_keys.add(token)
            vk = key_to_vk(token) if token else None
            if isinstance(vk, int):
                self.recorder.ignored_keys.add(f"vk:{vk}")
        # 兼容轮询通道是 Windows 专有的（GetAsyncKeyState 轮询），
        # 其它平台没有对应实现，能力表里 poll_recording 为 False。
        if get_backend().caps.poll_recording and not self.poll_recorder.start(
                t0=self.recorder.t0,
                stop_vk=stop_vk,
                pause_vk=pause_vk,
                start_vk=start_vk,
                min_interval_ms=int(player.get("move_min_interval_ms", 50)),
                min_distance_px=int(player.get("move_min_distance_px", 2)),
                time_offset_ms=offset_ms,
        ):
            log.warning("兼容轮询通道启动失败，普通窗口录制不受影响。")
        self._set_state(State.RECORDING)
        self._pending_records.clear()
        self._append_mode = bool(append)
        if append:
            # 续录：原样保留已有事件/步骤/脚本路径与回放器内容，
            # 只记下"原有事件到哪一条为止"，停止时据此切分新旧数据
            self._append_base = len(self._script_events)
            note = f"正在续录（接在第 {len(self._script_steps)} 步之后）… "
        else:
            self._append_base = 0
            self.event_list.clear()
            self._script_events = []
            self._script_steps = []
            self._current_script = None
            self.player.clear()
            self.is_dirty = False
            note = "正在录制… "
        self._record_timer.start()
        self._set_message(
            f"{note}按 "
            f"{self.hotkeys.binding_display('record_pause') or 'F11'} 暂停/继续，"
            f"{self.hotkeys.binding_display('record_stop') or 'F9'} 停止录制。"
        )

    def stop_recording(self) -> None:
        """停止录制，保存到内存并刷新界面。

        续录时只清洗**本次新增**的那一段，再拼回原有事件前面：
        旧数据一条都不重写，避免清洗规则变动时把历史步骤改掉。
        """
        if self.state not in (State.RECORDING, State.RECORD_PAUSED):
            return
        self._record_timer.stop()
        self.recorder.stop()
        self.poll_recorder.stop()
        # 本次录制的窗口范围到此结束，下一次开录重新判定
        skipped = self.recorder.skipped_events
        self.recorder.set_scope(None)
        self.poll_recorder.set_scope(None)
        # 两通道事件都经 on_event 管线实时进入 _script_events，此处统一清洗：
        # 补全未释放按键、剔除停止热键、保证时间戳单调（sanitize 幂等）。
        self._flush_ui_buffers()
        append = self._append_mode
        base = min(self._append_base, len(self._script_events)) if append else 0
        if append:
            added = ep.sanitize_events(
                self._script_events[base:], ignore_keys=self.recorder.ignored_keys)
            events = list(self._script_events[:base]) + added
        else:
            added = ep.sanitize_events(
                self._script_events, ignore_keys=self.recorder.ignored_keys)
            events = added
        self._append_mode = False
        self._append_base = 0
        if not events:
            # 兜底：清洗后为空时退回原始缓冲，保证界面流程走通
            events = list(self._script_events)
        self._sync_after_recording(events)
        duration = ep.events_duration_ms(events) if events else 0
        if append:
            self._set_message(
                f"续录完成：新增 {len(added)} 条事件、{len(self._script_steps)} 个步骤，"
                f"当前共 {len(events)} 条事件，总时长 {ep.format_clock(duration)}。"
                "可在下方勾选编辑，或直接回放。"
            )
        else:
            message = (
                f"录制完成：共 {len(events)} 条事件、"
                f"{len(self._script_steps)} 个步骤，时长 {ep.format_clock(duration)}。"
                "可在下方勾选编辑，或直接回放。"
            )
            if skipped:
                message += f"（已忽略 {skipped} 条不在目标窗口内的操作）"
            self._set_message(message)

    def toggle_recording_pause(self) -> None:
        """暂停/继续录制（对应 F11 或界面「暂停录制」按钮）。

        暂停时两个录制通道都停止采集、丢弃输入；继续时扣除累计暂停时长，
        保证恢复后的事件时间戳与暂停前无缝衔接。暂停期间仍可停止录制。
        """
        if self.state is State.RECORDING:
            self.recorder.pause()
            self.poll_recorder.pause()
            self._set_state(State.RECORD_PAUSED)
            pause_key = self.hotkeys.binding_display('record_pause') or 'F11'
            self._set_message(f"录制已暂停，按下 {pause_key} 或点击按钮继续。")
        elif self.state is State.RECORD_PAUSED:
            self.recorder.resume()
            self.poll_recorder.resume()
            self._set_state(State.RECORDING)

    def _sync_after_recording(self, events: Optional[list[dict[str, Any]]] = None) -> None:
        """把录制结果同步到界面与回放器（停止录制、或外部直接喂数据时使用）。

        ``events`` 为 None 时取缓冲里已经收到的事件，这样即使录制器因为
        权限问题没能真正启动，界面流程也能走通。
        """
        self._flush_ui_buffers()
        if events is None:
            events = list(self._script_events)
        self._script_events = list(events)
        self._script_steps = self._build_steps(self._script_events)
        self.player.load(self._script_events, self.script_name())
        self.event_list.set_steps(self._script_steps)
        self.is_dirty = bool(self._script_events)
        self._set_state(State.IDLE)
        self._refresh_status()

    def _on_recorder_event(self, event: dict[str, Any]) -> None:
        """录制回调（pynput 线程）——只入队，真正的界面更新在计时器里做。"""
        self._pending_records.append(event)

    def _on_recorded_on_ui(self, event: dict[str, Any]) -> None:
        """``sig_recorded`` 的槽：运行在主线程，把事件排进批量刷新缓冲。

        ``Recorder`` 的回调在监听线程里执行，直接 ``emit`` 会被 Qt 以
        QueuedConnection 排队到主线程，因此这里可以安全地碰数据。
        """
        self._pending_records.append(event)

    def stop_button_disabled(self) -> bool:
        """辅助判断：停止录制按钮是否处于禁用状态（供测试与自检使用）。"""
        return not self.btn_stop_record.isEnabled()

    def _on_record_tick(self) -> None:
        """录制中的状态栏计时刷新。"""
        if self.state is State.RECORDING:
            elapsed = self.recorder.elapsed_ms() / 1000.0
            total = self.recorder.event_count + self.poll_recorder.event_count
            verb = "续录" if self._append_mode else "录制"
            text = f"正在{verb}… 本次已录 {elapsed:.1f} 秒 / {total} 条事件"
            scope = self.recorder.scope
            if scope is not None:
                text += f" · 仅『{scope.ref.display_name}』"
                skipped = self.recorder.skipped_events
                if skipped:
                    text += f"（已跳过 {skipped} 条不在该窗口的操作）"
            if get_backend().caps.elevation_check and not is_admin():
                text += "（未以管理员运行：腾讯系界面可能录不到按键，请用管理员身份启动）"
            self.message_label.setText(text)
            self.event_count_label.setText(f"事件 {total} 条")
            # 传输条：录制计时 + 已捕获计数
            self.transport.set_record_stats(
                self.recorder.elapsed_ms(),
                f"已捕获 {total} 条事件 · {len(self._script_steps)} 步")

    # ==================================================================
    # 模式一：原速回放
    # ==================================================================
    # ==================================================================
    # 窗口限定回放：摆位 + 守门
    # ==================================================================
    def _ask_missing_target(self, ref: ws.WindowRef) -> str:
        """脚本绑定的窗口找不到时问怎么办；返回 repick / fullscreen / cancel。"""
        box = QMessageBox(self)
        box.setWindowTitle("找不到目标窗口")
        box.setIcon(QMessageBox.Warning)
        box.setText(f"脚本绑定的窗口『{ref.display_name}』现在找不到。")
        box.setInformativeText("可能是程序已关闭，或窗口标题变了。要怎么继续？")
        repick = box.addButton("重新选择窗口", QMessageBox.AcceptRole)
        full = box.addButton("本次按全屏回放", QMessageBox.DestructiveRole)
        box.addButton("取消回放", QMessageBox.RejectRole)
        box.setDefaultButton(repick)
        box.exec()
        clicked = box.clickedButton()
        if clicked is repick:
            return "repick"
        if clicked is full:
            return "fullscreen"
        return "cancel"

    def _prepare_scope_playback(self) -> bool:
        """回放前的窗口准备：摆回录制时的几何 + 装守门。

        返回 ``False`` 表示放弃本次回放（用户取消，或重新选择失败）。
        脚本没有窗口绑定时直接返回 ``True``，一切与改动前一致。
        """
        if self._play_geometry is not None:
            return True          # 已经摆好并装过守门，本轮回放沿用
        self._teardown_scope_playback(restore=False)
        ref = self._script_target
        if ref is None:
            return True
        player_cfg = self.config.get("player", {}) or {}
        info = ws.resolve(ref)
        if info is None:
            choice = self._ask_missing_target(ref)
            if choice == "cancel":
                return False
            if choice == "fullscreen":
                self._set_message(
                    f"本次按全屏回放（脚本仍绑定『{ref.display_name}』）。")
                return True
            picked = pick_window(self, ref)
            if picked is None:
                return False
            ref = picked
            # 重新选择就是明确改变了绑定，界面与脚本一起跟着变
            self._script_target = ref
            self._scope_target = ref
            self._scope_loading = True
            try:
                self.radio_scope_window.setChecked(True)
            finally:
                self._scope_loading = False
            self._update_scope_row()
            info = ws.resolve(ref)
            if info is None:
                self._on_error("重新选择的窗口已经不可用，请再试一次。")
                return False

        plan = ws.plan_geometry(info, ref)
        self._play_geometry = plan
        self.player.set_coord_offset(plan.offset_x, plan.offset_y)
        if bool(player_cfg.get("scope_guard", True)):
            scope = ws.WindowScope(ref, strict=self.config.scope_strict)
            if scope.ready:
                self._play_scope = scope
                self.player.set_scope_gate(scope.accept_key)
        self._set_message(plan.message)
        return True

    def _teardown_scope_playback(self, restore: bool = True) -> None:
        """收尾：关守门、清坐标偏移、（可选）把窗口放回原位。"""
        self.player.set_scope_gate(None)
        self.player.set_coord_offset(0, 0)
        self._play_scope = None
        self._scope_wait_shown = False
        if hasattr(self, "_scope_timer"):
            self._scope_timer.stop()
        plan, self._play_geometry = self._play_geometry, None
        if (restore and plan is not None and plan.original_rect
                and bool(self.config.get("player.scope_restore", True))):
            # 回放是"替你把动作演一遍"，不该在桌面上留下一个被挪过的窗口
            ws.set_window_rect(plan.handle, plan.original_rect, activate=False)

    def _on_scope_tick(self) -> None:
        """回放中定时检查守门状态，把"在等窗口"告诉用户。"""
        waiting = self.state is State.REPLAYING and self.player.scope_waiting
        if waiting and not self._scope_wait_shown:
            self._scope_wait_shown = True
            name = self._play_scope.ref.display_name if self._play_scope else "目标窗口"
            self._set_message(
                f"目标窗口『{name}』不在前台，回放已暂停等待。"
                f"切回该窗口会自动继续，按停止键可终止。")
        elif not waiting and self._scope_wait_shown:
            self._scope_wait_shown = False
            self._set_message("目标窗口已回到前台，继续回放…")

    def start_replay(self, from_index: Optional[int] = None) -> None:
        """开始回放：模式一走时间轴，模式二提示使用热键单步。

        ``from_index`` 不为 None 时从指定原始事件下标起播。
        """
        if self.state in (State.RECORDING, State.RECORD_PAUSED):
            self._set_message("正在录制中，无法回放。请先按停止录制。")
            return
        # 暂停中点「继续回放」：接着暂停处放，绝不能重新载入从头开始。
        # （按钮文案此时就是「继续回放」，语义必须对得上）
        if self.state is State.PAUSED and from_index is None:
            self._toggle_pause()
            return
        events = self._current_events()
        if not events:
            self._set_message("没有可回放的内容，请先录制或载入脚本。")
            return

        # 窗口限定回放：摆位 + 守门（脚本无绑定则原样返回 True）
        if not self._prepare_scope_playback():
            return

        if self._play_mode == MODE_STEP:
            self._enter_step_mode()
            self._set_message(
                f"模式二 · 单步热键执行：按 "
                f"{self.hotkeys.binding_display('step_next')} 执行下一步，"
                f"{self.hotkeys.binding_display('step_prev')} 回退，"
                f"{self.hotkeys.binding_display('step_reset')} 重置指针。"
            )
            self._refresh_status()
            return

        # 接力：模式二单步跑过几步后按回放，从「下一步」接着放（指针在末尾则从头）。
        # 必须在 player.load() 之前取，load 会把指针清零。
        if from_index is None:
            from_index = self.player.position_from_step_index()
            resume_step = self.player.step_index if from_index > 0 else 0
        else:
            from_index = max(0, min(int(from_index), len(events) - 1))
            resume_step = self._step_row_for_raw(from_index) + 1

        self.player.load(events, self.script_name())
        self.player.speed = float(self.config.get("player.speed", 1.0) or 1.0)
        # 循环设置来自配置（界面上的下拉框会写回配置）
        self.player.set_loop(self.config.loop_mode, self.config.loop_count)
        if not self.player.start_timed(from_index=from_index):
            self._set_message("回放启动失败。")
            return
        self._set_state(State.REPLAYING)
        if self._play_scope is not None:
            self._scope_timer.start(300)
        loop_note = self._loop_note()
        prefix = f"从第 {resume_step + 1} 步接着回放，" if resume_step else ""
        self._set_message(
            f"模式一 · {prefix}原速回放中（{self.player.speed:g}×）{loop_note}… "
            f"{self.hotkeys.binding_display('pause_toggle')} 暂停/继续，"
            f"{self.hotkeys.binding_display('play_stop')} 停止。"
        )
        self._refresh_status()

    def _loop_note(self) -> str:
        """回放提示里的循环说明片段（按本次真正生效的模式写，见 core/player.py 6.7 修复）。"""
        mode = self.player.active_loop_mode
        if mode == "fixed":
            return f"，循环 {self.player.loop_count} 轮"
        if mode == "infinite":
            return "，无限循环"
        return ""

    def on_loop_changed(self, mode: str, rounds: int) -> None:
        """界面上的循环设置变化：写配置 + 同步给回放器。"""
        self.config.set_loop(mode, rounds)
        self.config.save()
        self.player.set_loop(mode, rounds)
        text = {"none": "不循环", "fixed": f"固定 {rounds} 轮",
                "infinite": "无限循环"}.get(mode, mode)
        self._set_message(f"循环设置已更新：{text}（只作用于模式一原速回放）。")
        self._refresh_status()

    def stop_replay(self) -> None:
        """停止回放：终止线程并把指针归零。"""
        if self.state not in (State.REPLAYING, State.PAUSED):
            return
        rounds = self.player.loop_rounds_done
        self.player.stop()
        self._pending_highlight = -1
        self._set_state(State.IDLE)
        self.event_list.highlight(-1)
        self._teardown_scope_playback()
        prefix = f"已停止（已跑完 {rounds} 轮）。" if rounds > 1 else ""
        self._set_message(f"{prefix}回放已停止，执行指针已归零。")
        self._refresh_status()

    def _toggle_pause(self) -> None:
        """暂停 / 继续切换。"""
        paused = self.player.toggle_pause()
        if paused is None:
            return
        if paused:
            self._set_state(State.PAUSED)
            self._set_message(
                f"已暂停在第 {self.player.position} 条事件。"
                f"按 {self.hotkeys.binding_display('pause_toggle')} 继续。"
            )
        else:
            self._set_state(State.REPLAYING)
            self._set_message("已继续回放。")
        self._refresh_status()

    def _on_player_event(self, index: int, _event: dict[str, Any]) -> None:
        """模式一每执行一条事件（回放线程）——记下最近一条，等批量刷新。"""
        self._pending_highlight = index

    def _on_player_finished(self, reason: str) -> None:
        """回放结束（回放线程 -> 主线程）。"""
        rounds = self.player.loop_rounds_done
        if reason == "finished":
            self._set_state(State.IDLE)
            # 放完了就把指针收回开头：下次「开始回放」是从第一步放，
            # 不能沿用上一轮单步留下的位置（否则会莫名其妙从中间开始）
            self.player.step_reset()
            self._refresh_step_view()
            if rounds > 1:
                self._set_message(f"循环回放完成，共执行 {rounds} 轮。")
            else:
                self._set_message("回放完成。")
        self._pending_highlight = -1
        self._teardown_scope_playback()
        self._refresh_status()

    # ==================================================================
    # 模式二：单步热键执行
    # ==================================================================
    def step_next(self) -> None:
        """执行下一步操作单元。"""
        if self.state in (State.RECORDING, State.RECORD_PAUSED):
            self._set_message("正在录制中，无法单步执行。")
            return
        if not self._current_events():
            self._set_message("没有可执行的步骤，请先录制或载入脚本。")
            return
        if not self._prepare_scope_playback():
            return
        if not self.player.scope_ready:
            self._set_message("目标窗口不在前台，这一步没有执行。"
                              "切回目标窗口后再按一次。")
            return
        self._enter_step_mode()
        result = self.player.step_next()
        if result is None:
            self._set_message(
                f"已经到最后一步（共 {self.player.step_total} 步）。"
                f"按 {self.hotkeys.binding_display('step_reset')} 重置指针。"
            )
            self._refresh_status()
            return
        self._refresh_step_view()
        self._play_cue("step_next", step=True)
        if 0 <= result - 1 < len(self._script_steps):
            self._set_message(f"已执行步骤 {result}：{self._script_steps[result - 1].description}")
        else:
            self._set_message(f"已执行步骤 {result}。")

    def step_prev(self) -> None:
        """回退并重新执行上一步操作单元。"""
        if self.state in (State.RECORDING, State.RECORD_PAUSED):
            self._set_message("正在录制中，无法单步执行。")
            return
        if not self._current_events():
            self._set_message("没有可执行的步骤，请先录制或载入脚本。")
            return
        if not self._prepare_scope_playback():
            return
        if not self.player.scope_ready:
            self._set_message("目标窗口不在前台，这一步没有执行。"
                              "切回目标窗口后再按一次。")
            return
        self._enter_step_mode()
        result = self.player.step_prev()
        if result is None:
            self._set_message("已经回到开头，没有更早的步骤了。")
            self._refresh_status()
            return
        self._refresh_step_view()
        self._play_cue("step_prev", step=True)
        if result <= 0:
            # 指针退到开头：没有「所在的那一步」可重放
            self._set_message("已回到开头（步骤 0）。")
        elif 0 <= result - 1 < len(self._script_steps):
            self._set_message(
                f"已回退到步骤 {result} 并重新执行：{self._script_steps[result - 1].description}")
        else:
            self._set_message(f"已回退到步骤 {result} 并重新执行。")

    def reset_step_pointer(self) -> None:
        """把步骤指针复位到开头（不执行任何操作）。"""
        self.player.step_reset()
        # 丢弃还没被 120ms 批量刷新消费的滞留高亮（单步执行也走
        # on_event 回调置位 _pending_highlight）：不丢的话定时器会在
        # 重置之后才用它把状态栏「步骤 0」倒写回旧值（既有竞态，
        # 2026-12-29 由 test_page_up_steps_backward 的时序抖动暴露）。
        self._pending_highlight = -1
        self._refresh_step_view()
        self.event_list.highlight(-1)
        self._set_message("步骤指针已重置到开头（步骤 0）。")

    def _enter_step_mode(self) -> None:
        """切到模式二：同步状态（界面无模式下拉，靠 ``set_play_mode``）与回放器的步骤数据。

        第九阶段策略：模式一原速回放与模式二单步执行**互斥**。
        若切入模式二时模式一仍在回放/暂停，先停止当前回放
        （回放线程终止），再进入单步模式 —— 否则两个执行通道会
        同时向系统注入键鼠事件，行为不可预期。
        本方法是 step_next / step_prev / step_reset / 双击行跳转
        的共同入口，策略放在这里只维护一份。

        **接力（2026-11-11）**：停止回放时把单步指针对齐到当前回放位置
        并保留下来，所以「回放跑了几步 → 暂停 → 按下一步」是从暂停处
        往下走，而不是从第一步重来。暂停点落在某步中间时，该步算未完成，
        从这一步开头重跑（步骤是单步的最小单位）。
        """
        handoff = self.state in (State.REPLAYING, State.PAUSED)
        aligned: Optional[int] = None
        if handoff:
            # 先冻住线程，避免下面几步里回放还在推进位置
            self.player.pause()
            aligned = self.player.align_step_index_to_position()
            self.player.stop(preserve_pointer=True)
            self._pending_highlight = -1
            self.event_list.highlight(-1)

        if self._play_mode != MODE_STEP:
            self.set_play_mode(MODE_STEP, persist=False)
            self._sync_player_steps()

        if aligned is not None:
            # _sync_player_steps 可能重载过步骤（重载会把指针清零），
            # 所以对齐结果必须在同步之后再写回
            self.player.set_step_index(aligned)
            self._set_state(State.IDLE, silent=True)
            self._set_message(
                f"已从回放切到单步：接着第 {aligned + 1} 步开始"
                f"（前面 {aligned} 步已经跑过）。")
            self._refresh_status()

    def _sync_player_steps(self) -> None:
        """确保 ``_script_steps`` 与回放器持有最新（可能被编辑过）的步骤。

        正常情况下 :meth:`_set_steps` / :meth:`_sync_after_recording` 已经把两边
        对齐；这里主要兜住“外部直接改了事件、步骤列表还是空的”场景。
        """
        if not self._script_steps:
            self._script_steps = self._build_steps(self._current_events())
        events = self._current_events()
        if not events:
            return
        if (len(self.player.steps) != len(self._script_steps)
                or self.player.events != events):
            self.player.load(events, self.script_name())

    def _refresh_step_view(self) -> None:
        """刷新步骤进度与高亮。

        ``step_index`` 是「已执行步数」；回退到 0 时传 -1 取消列表高亮，
        否则会残留上一行的高亮（看起来像没退回去）。
        """
        index = self.player.step_index
        self.event_list.highlight(index - 1)
        self._refresh_status()

    def _on_row_activated(self, row: int) -> None:
        """双击列表行：直接跳到并执行该步骤（模式二语义）。"""
        if not self._current_events():
            return
        self._enter_step_mode()
        result = self.player.run_step_at(row)
        if result is None:
            return
        self._refresh_step_view()
        self._set_message(f"已跳转并执行步骤 {result}：{self._script_steps[result - 1].description}")

    # ==================================================================
    # 步骤编辑
    # ==================================================================
    def _build_steps(self, events: Optional[list[dict[str, Any]]] = None) -> list[ep.Step]:
        """按当前配置的自动合并开关把事件序列分组为步骤列表。

        统一入口：载入脚本、录制收尾、编辑后重算都走这里，
        保证「列表里看到的步骤」与设置页的开关始终一致。
        """
        return ep.build_steps(
            events if events is not None else self._script_events,
            self.config.merge_options(),
        )

    def _on_edit_action(self, action: str) -> None:
        """步骤编辑器工具栏动作统一入口。"""
        if self.state in (State.RECORDING, State.RECORD_PAUSED):
            self._set_message("正在录制中，无法编辑步骤。")
            return

        # 续录脚本（步骤编辑栏的「续录脚本」按钮）：在已有步骤末尾接着录；
        # 空脚本禁用按钮，走不到这里；回放中被点击时给一句提示
        if action == "append":
            if self.state in (State.REPLAYING, State.PAUSED):
                self._set_message("回放中，无法续录脚本。请先停止回放。")
                return
            self.start_recording(append=True)
            return

        if not self._script_steps:
            self._set_message("没有可编辑的步骤，请先录制或载入脚本。")
            return

        if action == "save":
            self.save_edited_steps()
            return

        if action == "duration":
            self.reset_total_duration()
            return

        if action == "edit_step":
            self.edit_step_params(self.event_list.mode_row())
            return

        selected = self.event_list.checked_indices()
        if not selected:
            self._set_message("请先勾选要操作的步骤（点行首复选框，或用「全选」/"
                              "「全选此类型」）。")
            return

        if action == "clear_gap":
            self._clear_idle_gaps(selected)
        elif action == "delete":
            self._apply_step_edit(lambda steps: ep.delete_steps(steps, selected),
                                  f"已删除 {len(selected)} 个步骤")
        elif action == "move_up":
            self._move_steps(selected, -1)
        elif action == "move_down":
            self._move_steps(selected, 1)

    def edit_step_params(self, row: int) -> None:
        """让右侧编辑区显示某一步的表单（动作 / 坐标 / 键 / 时间 / 高级选项）。

        第十阶段（任务 2）：时间编辑已合并进同一表单（起始时间 + 持续时长），
        不再有独立的「改这一步时间」按钮。

        方案三之后不再弹窗：参数表单就在「步骤」页右侧区域里，改字段即生效
        （应用逻辑见 :meth:`apply_step_edit_values`）。
        """
        if self.state in (State.RECORDING, State.RECORD_PAUSED):
            self._set_message("正在录制中，无法编辑步骤。")
            return
        if self.state in (State.REPLAYING, State.PAUSED):
            self._set_message("回放中无法编辑步骤，请先停止回放。")
            return
        if not (0 <= row < len(self._script_steps)):
            self._set_message("请先在列表里点选要编辑的步骤。")
            return

        step = self._script_steps[row]
        if step.kind not in ("click", "multi", "move", "scroll", "key", "combo"):
            self._set_message(f"暂不支持编辑「{step.kind_label}」类型的步骤。")
            return

        self.event_list.set_focus_row(row)
        # 焦点行本来就在这一行时 set_focus_row 不会发信号，这里补一次刷新
        self.step_inspector.show_step(step, row)

    def _on_row_action(self, action: str, row: int) -> None:
        """步骤行尾的悬停操作：``edit`` / ``up`` / ``down`` / ``delete``（只作用于这一行）。"""
        if self.state in (State.RECORDING, State.RECORD_PAUSED, State.REPLAYING, State.PAUSED):
            self._set_message("录制或回放中，无法编辑步骤。")
            return
        if not (0 <= row < len(self._script_steps)):
            return
        if action == "edit":
            self.edit_step_params(row)
        elif action == "up":
            self._move_steps([row], -1)
        elif action == "down":
            self._move_steps([row], 1)
        elif action == "delete":
            self.delete_step(row)

    def _on_step_focused(self, row: int) -> None:
        """列表选中行变化：右侧编辑区切到这一步的表单（-1 = 回到空态）。"""
        if not (0 <= row < len(self._script_steps)):
            if self.step_inspector.mode != "pick":
                self.step_inspector.show_empty()
            return
        step = self._script_steps[row]
        if step.kind not in ("click", "multi", "move", "scroll", "key", "combo"):
            self.step_inspector.show_empty()
            return
        self.step_inspector.show_step(
            step, row, inserted=self._inspector_inserted_row == row)

    def _on_inspector_apply(self, edit: StepEdit) -> None:
        """右侧表单里改了字段：立刻应用到当前行。"""
        row = self.step_inspector.current_row
        if not (0 <= row < len(self._script_steps)):
            return
        self.apply_step_edit_values(row, edit)

    def apply_step_edit_values(self, row: int, edit: StepEdit) -> None:
        """把一份 :class:`StepEdit` 应用到第 ``row`` 步（表单 / 插入后编辑共用）。

        编辑顺序：先重建事件内容（动作 / 坐标 / 键 / 高级选项）→ 再调持续时长
        → 最后调起始时间（后续步骤平移）。类型没跨族时沿用原步骤的内部节奏，
        跨族（如键盘 → 鼠标）时直接按新参数构造事件。
        """
        step = self._script_steps[row]
        same_family = (edit.kind == step.kind
                       or (edit.kind in ("click", "multi")
                           and step.kind in ("click", "multi")))

        # ---- 第一步：重建事件内容（动作/坐标/键 + 长按/无限连击元数据）----
        try:
            if same_family:
                new_events = ep.rebuild_step_events(
                    step,
                    x=edit.x, y=edit.y,
                    button=edit.button, click_count=edit.click_count,
                    key=edit.key, vk=edit.vk,
                    modifiers=edit.modifiers,
                    dx=edit.dx, dy=edit.dy,
                    explicit_hold_ms=edit.explicit_hold_ms,
                    infinite_repeat=edit.infinite_repeat,
                    repeat_interval_ms=edit.repeat_interval_ms,
                    start_x=edit.start_x, start_y=edit.start_y,
                    duration_ms=edit.duration_ms,
                )
            else:
                new_events, _desc = ep.make_step_events(
                    "click" if edit.kind in ("click", "multi") else edit.kind,
                    x=edit.x if edit.x is not None else 0,
                    y=edit.y if edit.y is not None else 0,
                    button=edit.button or "left",
                    key=edit.key or "vk:65",
                    dx=edit.dx or 0, dy=edit.dy if edit.dy is not None else -1,
                    repeat=max(1, int(edit.click_count or 1)),
                    modifiers=edit.modifiers,
                )
                new_events = ep.rebuild_step_events(
                    ep.build_steps(new_events)[0],
                    explicit_hold_ms=edit.explicit_hold_ms,
                    infinite_repeat=edit.infinite_repeat,
                    repeat_interval_ms=edit.repeat_interval_ms,
                )
        except ep.StepEditError as exc:
            self._set_message(str(exc))
            return

        def editor(steps: list[ep.Step]) -> list[dict[str, Any]]:
            return ep.replace_step(steps, row, new_events, kind=edit.kind)

        self._apply_step_edit(editor, "")

        # ---- 第二步：调整持续时长（内部等比缩放，后续平移）----
        old_duration = step.t_end - step.t_start
        events = self._script_events
        if edit.duration_ms is not None and edit.duration_ms != old_duration:
            try:
                events = ep.set_step_duration(events, row, edit.duration_ms)
            except ep.StepEditError as exc:
                self._set_message(str(exc))
                return
            self._set_steps(events, self._build_steps(events), [row])

        # ---- 第三步：调整起始时间（整体平移）----
        current_step = self._script_steps[row]
        if edit.start_ms is not None and edit.start_ms != current_step.t_start:
            try:
                events = ep.set_step_time(self._script_events, row, edit.start_ms)
            except ep.StepEditError as exc:
                self._set_message(str(exc))
                return
            self._set_steps(events, self._build_steps(events), [row])

        # ---- 第四步：调整步间间隔（任务 2 / 任务 4：手动修改优先）----
        # 只处理用户真正改过的方向；保持「动作时长」与「空白间隔」互不干扰。
        current_gaps = ep.step_gaps(self._script_steps)
        want_before = (edit.gap_before_ms
                       if (edit.gap_before_ms is not None and row > 0
                           and edit.gap_before_ms != current_gaps[row]) else None)
        want_after = (edit.gap_after_ms
                      if (edit.gap_after_ms is not None
                          and row + 1 < len(current_gaps)
                          and edit.gap_after_ms != current_gaps[row + 1]) else None)
        if want_before is not None or want_after is not None:
            try:
                events = ep.set_step_gap(self._script_events, row,
                                         gap_before_ms=want_before,
                                         gap_after_ms=want_after)
            except ep.StepEditError as exc:
                self._set_message(str(exc))
                return
            self._set_steps(events, self._build_steps(events), [row])

        new_step = self._script_steps[row]
        old_desc = step.description
        new_desc = new_step.description

        # 附加信息：长按 / 无限连击
        extras = []
        if (edit.explicit_hold_ms is not None
                and edit.explicit_hold_ms != step.explicit_hold_ms):
            if edit.explicit_hold_ms > 0:
                extras.append(f"长按 {edit.explicit_hold_ms}ms")
            else:
                extras.append("取消长按")
        if (edit.infinite_repeat is not None
                and edit.infinite_repeat != bool(getattr(step, "infinite_repeat", False))):
            if edit.infinite_repeat:
                extras.append(f"无限连击（{edit.repeat_interval_ms}ms 间隔）")
            else:
                extras.append("取消无限连击")
        extra_str = "，" + "、".join(extras) if extras else ""

        inserted = self._inspector_inserted_row == row
        self.event_list.set_checked([row])
        self.event_list.set_focus_row(row)
        # 右侧表单回填新值（标题 / 时间 / 持续时长跟着数据走）
        self.step_inspector.show_step(new_step, row, inserted=inserted)
        if not inserted:
            self._set_message(
                f"第 {row + 1} 步已修改：{old_desc} → {new_desc}{extra_str}"
                f"（{len(self._script_steps)} 步，时间戳已自动重排）。"
            )

    def _move_steps(self, selected: list[int], delta: int) -> None:
        """上移/下移选中的步骤，并在重排后恢复它们的勾选状态。"""
        before = list(self._script_steps)
        try:
            events, mapping = ep.move_steps(before, selected, delta)
        except ep.StepEditError as exc:
            self._set_message(str(exc))
            return

        # 用“身份签名”把原来的勾选映射到新下标（重排不改变步骤内容）
        signatures = [ep.step_signature(before[i]) for i in selected]
        new_steps = self._build_steps(events)
        restored: list[int] = []
        available = set(range(len(new_steps)))
        for signature in signatures:
            for i in sorted(available):
                if ep.step_signature(new_steps[i]) == signature:
                    restored.append(i)
                    available.discard(i)
                    break

        self._set_steps(events, new_steps, restored)
        direction = "上移" if delta < 0 else "下移"
        self._set_message(f"已把 {len(selected)} 个步骤{direction}一格，时间戳已自动重排。")

    def _clear_idle_gaps(self, selected: list[int]) -> None:
        """「清除空时间」：把勾选步骤前的超阈值空档压到保留间隔。

        与「缩短时间」的全局按比例缩放不同：这里只压超过阈值的死等，
        短空档、步骤内部节奏、未勾选区域一律原样保留（2026-12-29）。
        """
        threshold_ms = self.config.idle_gap_threshold_ms
        keep_ms = self.config.idle_gap_keep_ms
        before_ms = ep.events_duration_ms(self._script_events)
        try:
            events, trimmed = ep.trim_idle_gaps(
                self._script_steps, selected, threshold_ms, keep_ms)
        except ep.StepEditError as exc:
            self._set_message(str(exc))
            return
        saved_ms = sum(gap - keep_ms for _i, gap in trimmed)
        after_ms = ep.events_duration_ms(events)
        self._set_steps(events, ep.build_steps(events, self.config.merge_options()),
                        selected)
        self._set_state(self.state)
        self._set_message(
            f"已清除 {len(trimmed)} 段空时间，压缩 {saved_ms / 1000:g} 秒；"
            f"总时长 {before_ms / 1000:g} 秒 → {after_ms / 1000:g} 秒"
            f"（未保存，重新载入脚本可还原）。")

    def _apply_step_edit(self, editor, success_message: str) -> None:
        """执行一次步骤编辑：改数据 → 重排时间戳 → 同步界面。"""
        before = list(self._script_steps)
        try:
            events = editor(before)
        except ep.StepEditError as exc:
            self._set_message(str(exc))
            return
        self._set_steps(events, self._build_steps(events), [])
        self._set_message(f"{success_message}，时间戳已自动重排。")
        # 编辑后内容可能从无到有（或反之），按钮状态需要同步
        self._set_state(self.state)
















    def _set_steps(self, events: list[dict[str, Any]], steps: list[ep.Step],
                   keep_checked: Optional[list[int]] = None) -> None:
        """把新的步骤序列落到所有相关位置（列表 / 回放器 / 脏标记）。

        这是「步骤数据变更」的唯一入口：编辑、载入、录制收尾都走这里，
        保证列表、回放器、状态栏三处的步骤数据始终一致。
        """
        self._script_events = list(events)
        self._script_steps = list(steps)
        self.player.load(self._script_events, self.script_name())
        self.event_list.set_steps(self._script_steps)
        if keep_checked:
            self.event_list.set_checked(keep_checked)
        self.event_list.highlight(-1)
        self.is_dirty = True
        self._set_state(self.state)

    def apply_steps(self, events: list[dict[str, Any]],
                    mark_unsaved: bool = True) -> None:
        """外部载入步骤序列的公开入口（会同步列表 / 回放器 / 状态栏）。

        ``mark_unsaved=False`` 用于「载入磁盘脚本」这类不产生修改的场景。
        """
        steps = self._build_steps(events)
        self._script_events = list(events)
        self._script_steps = list(steps)
        self.player.load(self._script_events, self.script_name())
        self.event_list.set_steps(self._script_steps)
        self.event_list.highlight(-1)
        self.is_dirty = mark_unsaved
        self._set_state(self.state)

    # ------------------------------------------------------------------
    # 插入新步骤（方案三：右侧编辑区点一下类型即插入，然后在同一区域改参数）
    # ------------------------------------------------------------------
    def show_insert_panel(self) -> None:
        """右侧编辑区切到「插入新步骤」面板（全部类型一列平铺）。"""
        if self.state in (State.RECORDING, State.RECORD_PAUSED):
            self._set_message("正在录制中，无法插入步骤。")
            return
        if self.state in (State.REPLAYING, State.PAUSED):
            self._set_message("回放中无法插入步骤，请先停止回放。")
            return
        position = self.event_list.insert_position()
        if position <= 0:
            where = "插入位置：第 1 步之前（开头）"
        elif position >= len(self._script_steps):
            where = "插入位置：末尾"
        else:
            where = f"插入位置：第 {position} 步之后"
        self.step_inspector.show_pick(where)

    def insert_step_tile(self, tile_id: str) -> None:
        """点了一下某个类型：按默认参数直接插入，右侧切到新步骤的表单。"""
        from ui.step_inspector import TILE_BY_ID

        tile = TILE_BY_ID.get(tile_id)
        if tile is None:
            return
        if self.state in (State.RECORDING, State.RECORD_PAUSED, State.REPLAYING,
                          State.PAUSED):
            self._set_message("录制 / 回放中无法插入步骤。")
            return
        x, y = cursor_position()
        try:
            new_events, _desc = ep.make_step_events(
                tile.kind, x=x, y=y, button=tile.button,
                repeat=max(1, tile.clicks), dx=tile.dx, dy=tile.dy or -1,
                modifiers=["Ctrl"] if tile.kind == "combo" else None)
            events, index = ep.insert_step(self._script_steps,
                                            self.event_list.insert_position(),
                                            new_events)
        except ep.StepEditError as exc:
            self._set_message(str(exc))
            return
        self._inspector_inserted_row = index
        self._set_steps(events, self._build_steps(events), [index])
        self.event_list.set_focus_row(index)
        self.step_inspector.show_step(self._script_steps[index], index, inserted=True)
        self._set_message(
            f"已插入第 {index + 1} 步「{self._script_steps[index].description}」"
            f"（共 {len(self._script_steps)} 步），右侧可直接修改参数。")

    def undo_insert_step(self, row: int) -> None:
        """「撤销这次插入」：删掉刚插入的那一步，右侧回到插入面板。"""
        if not (0 <= row < len(self._script_steps)):
            return
        desc = self._script_steps[row].description
        self._inspector_inserted_row = -1
        self._apply_step_edit(lambda steps: ep.delete_steps(steps, [row]),
                              f"已撤销插入「{desc}」")
        self.show_insert_panel()

    def delete_step(self, row: int) -> None:
        """右侧表单「删除」：删掉当前这一步。"""
        if not (0 <= row < len(self._script_steps)):
            return
        if len(self._script_steps) <= 1:
            self._set_message("脚本至少保留一步；要清空请用「···」里的「清空」。")
            return
        desc = self._script_steps[row].description
        if self._inspector_inserted_row == row:
            self._inspector_inserted_row = -1
        self._apply_step_edit(lambda steps: ep.delete_steps(steps, [row]),
                              f"已删除「{desc}」")
        self.step_inspector.show_empty()

    def duplicate_step(self, row: int) -> None:
        """右侧表单「复制」：在这一步后面插入一份同样的步骤。"""
        if not (0 <= row < len(self._script_steps)):
            return
        source = self._script_steps[row]
        try:
            events, index = ep.insert_step(self._script_steps, row + 1,
                                           [dict(e) for e in source.events])
        except ep.StepEditError as exc:
            self._set_message(str(exc))
            return
        self._inspector_inserted_row = -1
        self._set_steps(events, self._build_steps(events), [index])
        self.event_list.set_focus_row(index)
        self._set_message(f"已复制第 {row + 1} 步，副本在第 {index + 1} 步。")

    def split_step(self, row: int) -> None:
        """右侧表单「拆成单击」：把这一步的 N 连击拆成 N 个独立的单击步骤。

        拆出来的每一步都带边界标记，之后开关「合并连击」也不会再粘回去。
        """
        if not (0 <= row < len(self._script_steps)):
            return
        groups = ep.split_click_step(self._script_steps[row])
        if len(groups) <= 1:
            self._set_message("这一步本来就是单击，无需拆分。")
            return
        self._inspector_inserted_row = -1
        count = len(groups)
        self._apply_step_edit(
            lambda steps: ep.replace_step_with_many(steps, row, groups),
            f"已拆分为 {count} 个独立单击步骤")
        self.step_inspector.show_empty()

    def insert_step_of_kind(self, kind: str) -> None:
        """兼容旧入口：按 core 类型名插入（映射到插入面板里对应的类型）。"""
        from ui.step_inspector import STEP_TILES

        for tile in STEP_TILES:
            if tile.kind == kind and tile.clicks <= 1:
                self.show_insert_panel()
                self.insert_step_tile(tile.id)
                return

    # edit_step_time 已合并到 edit_step_params（编辑这一步弹窗内含时间区），
    # 时间列双击与右键「编辑这一步」统一走 edit_step_params。

    def reset_total_duration(self) -> None:
        """弹窗输入目标总时长 / 平均间隔 / 随机浮动，重新分配整段脚本的时间轴。"""
        if self.state in (State.RECORDING, State.RECORD_PAUSED):
            self._set_message("正在录制中，无法重设总时长。")
            return
        if not self._script_steps:
            self._set_message("没有可调整的步骤，请先录制或载入脚本。")
            return
        if self.state in (State.REPLAYING, State.PAUSED):
            self._set_message("回放中无法重设总时长，请先停止回放。")
            return

        current = ep.events_duration_ms(self._script_events)
        result = ask_total_duration(current, len(self._script_steps), self)
        if result is None:
            return
        # 兼容只返回目标时长的旧调用形态（测试里有 monkeypatch 直接返回 int）
        if isinstance(result, int):
            target, avg_gap, jitter = result, 0, 0
        else:
            target, avg_gap, jitter = result
        # 任务 4：全局重设会覆盖之前手动改过的间隔（按新算法暴力重排）
        events = ep.redistribute_duration(
            self._script_events, target, avg_gap_ms=avg_gap, jitter_ms=jitter)
        self._set_steps(events, self._build_steps(events), [])
        extra = ""
        if avg_gap > 0:
            extra = f"，固定间隔 {avg_gap / 1000:.3f} 秒"
        if jitter > 0:
            extra += f"（随机浮动 ±{jitter / 1000:.3f} 秒）"
        self._set_message(
            f"已把 {len(self._script_steps)} 个步骤均匀铺开到 "
            f"{ep.format_duration(ep.events_duration_ms(events))}"
            f"（原 {ep.format_duration(current)}{extra}），可点「保存」写回脚本。"
        )

    def save_edited_steps(self) -> Optional[Path]:
        """把编辑后的步骤序列写回脚本文件。

        若目标是**已存在的脚本文件**且当前脚本名与它不一致（例如在录制页
        改了名字后点保存），先弹覆盖确认，避免把别的脚本覆盖掉。
        """
        if not self._script_steps:
            self._set_message("没有可保存的步骤。")
            return None
        if self._current_script is not None:
            if not self._confirm_overwrite(self._current_script):
                return None
            path = self._save_to_path(self._current_script)
            if path is not None:
                self._set_message(f"已保存修改：{path.name}（{len(self._script_steps)} 步）")
            return path
        # 还没有对应文件（刚录制完）：走常规保存流程
        return self.save_script()

    def _confirm_overwrite(self, target: Path) -> bool:
        """覆盖已存在脚本前征求确认。

        只有「目标就是当前正在编辑的那个脚本」才算正常保存，不再多问；
        其余情况（例如在录制页把名字改成另一个已存在的脚本名再保存）
        都要确认，避免误覆盖别人的脚本。
        """
        target = Path(target)
        if not target.exists():
            return True
        if self._current_script is not None and Path(self._current_script) == target:
            return True
        answer = ask_question(
            self, "覆盖确认",
            f"脚本目录里已经存在「{target.name}」。\n确定要覆盖它吗？",
            QMessageBox.Yes | QMessageBox.No, QMessageBox.No,
        )
        if answer != QMessageBox.Yes:
            self._set_message("已取消保存（未覆盖已有脚本）。")
            return False
        return True

    def _save_to_path(self, path: Path, silent: bool = False,
                      ask_overwrite: bool = False) -> Optional[Path]:
        """把当前步骤写回指定文件。"""
        events = self._current_events()
        if not events:
            return None
        if ask_overwrite and not self._confirm_overwrite(Path(path)):
            return None
        name = self.script_name() or path.stem
        try:
            saved = ep.save_script(path, name, events,
                                   target_window=self._current_target_binding())
        except ep.ScriptError as exc:
            self._on_error(str(exc))
            return None
        self._current_script = saved
        # 回放侧以"脚本自带绑定"为准：录完直接保存的这条路径也要同步过去
        self._script_target = self._current_target_binding()
        self.is_dirty = False
        # 保存后文件名可能被清洗过（非法字符），以磁盘上的名字为准
        self.set_script_name(saved.stem, mark_dirty=False)
        self.config.set("last_script", str(saved))
        self.config.save()
        self.refresh_script_library()
        if not silent:
            self._set_message(f"已保存脚本：{saved.name}")
        return saved

    # ==================================================================
    # 脚本
    # ==================================================================
    def save_script(self, silent: bool = False) -> Optional[Path]:
        """把当前步骤保存到脚本目录（文件名取脚本名称）。"""
        events = self._current_events()
        if not events:
            if not silent:
                self._set_message("没有可保存的内容，请先录制。")
            return None
        name = self.script_name() or self._default_script_name()
        # 这里只是把补全后的名字回填到下拉框，不能因此把脚本标记成「已修改」
        self.set_script_name(name, mark_dirty=False)
        target = ensure_dir(self.config.scripts_path()) / (_safe_filename(name) + ".json")
        # 自动生成的默认名（如「录制-20261101-114254」）或刚录制未命名时，
        # 直接静默覆盖保存，不弹覆盖确认；只有用户改了名字、目标与当前文件
        # 不同才需要确认（避免误覆盖别人的脚本）。
        ask = not self._is_default_script_name(name)
        return self._save_to_path(target, silent=silent, ask_overwrite=ask)

    def save_script_as(self) -> None:
        """另存为指定路径。"""
        events = self._current_events()
        if not events:
            self._set_message("没有可保存的内容，请先录制。")
            return
        start_dir = str(self.config.scripts_path())
        default_name = _safe_filename(self.script_name()
                                      or self._default_script_name()) + ".json"
        path_str, _filter = QFileDialog.getSaveFileName(
            self, "另存为脚本", str(Path(start_dir) / default_name), "MacroSmith 脚本 (*.json)"
        )
        if not path_str:
            return
        self._save_to_path(Path(path_str), ask_overwrite=True)

    def open_script_folder(self) -> None:
        """在资源管理器中打开脚本存放文件夹。

        打包后是 ``%APPDATA%\\MacroSmith\\scripts``，开发环境是
        ``data/scripts``，由 :meth:`Config.scripts_path` 统一决定；
        目录不存在时先建出来，避免资源管理器弹「找不到」。
        """
        folder = ensure_dir(self.config.scripts_path()).resolve()
        try:
            os.startfile(str(folder))
        except OSError as exc:
            log.warning("打开脚本文件夹失败：%s", exc)
            QMessageBox.warning(
                self, "打开失败",
                "无法打开脚本文件夹：\n"
                f"{folder}\n\n{exc}\n\n"
                "可以复制上面这段路径，粘贴到资源管理器的地址栏打开。",
            )
            return
        self._set_message(f"已打开脚本文件夹：{folder}")

    def load_script_file(self, path: Path) -> Optional[Path]:
        """载入指定脚本文件并刷新界面。成功返回路径，失败返回 None。"""
        try:
            payload = ep.load_script(path)
        except ep.ScriptError as exc:
            self._on_error(str(exc))
            return None
        events = payload.get("events", [])
        name = str(payload.get("name") or Path(path).stem)
        self._script_events = list(events)
        self._script_steps = self._build_steps(self._script_events)
        self.player.load(self._script_events, name)
        self.event_list.set_steps(self._script_steps)
        self.set_script_name(name, mark_dirty=False)
        # 窗口绑定跟随脚本：脚本带绑定就切到「指定窗口」并显示目标，
        # 老脚本没有这个字段则回到「全屏」——这样原样保存也不会凭空多出字段。
        # 例外：刚新建的空脚本（0 条事件）不动界面，否则用户选好的窗口
        # 会被「新建脚本」这一步重置回全屏。
        target = ws.WindowRef.from_dict(payload.get("target_window"))
        self._script_target = target
        self._coord_space = (target.coord_space if target is not None
                             else ws.COORD_SPACE_SCREEN)
        has_events = bool(payload.get("events"))
        if target is not None or has_events:
            self._scope_target = target
            self._scope_loading = True
            try:
                self.radio_scope_window.setChecked(target is not None)
                self.radio_scope_full.setChecked(target is None)
            finally:
                self._scope_loading = False
            self._update_scope_row()
        self._current_script = Path(path)
        self.is_dirty = False
        self.config.set("last_script", str(path))
        self.config.save()
        duration = ep.events_duration_ms(self._script_events) / 1000.0
        self._set_message(
            f"已载入 {Path(path).name}：{len(self._script_events)} 条事件 / "
            f"{len(self._script_steps)} 步，时长 {ep.format_clock(duration * 1000)}。"
        )
        # 载入后内容从无到有，按钮可用状态要跟着刷新
        self._set_state(self.state)
        return Path(path)

    def clear_events(self) -> None:
        """清空当前事件与步骤指针。"""
        if self.state in (State.RECORDING, State.RECORD_PAUSED):
            self._set_message("正在录制中，无法清空。")
            return
        if self._current_events() and self.is_dirty:
            answer = ask_question(
                self, "清空步骤",
                "当前内容尚未保存，确定要清空吗？",
                QMessageBox.Yes | QMessageBox.No, QMessageBox.No,
            )
            if answer != QMessageBox.Yes:
                return
        self.player.clear()
        self.event_list.clear()
        self._script_events = []
        self._script_steps = []
        self._current_script = None
        self.is_dirty = False
        self._set_message("已清空步骤列表。")
        # 内容清空后“开始回放”等按钮要变成禁用
        self._set_state(self.state)

    def release_script(self) -> None:
        """「释放脚本」：卸载当前脚本，回到“未加载脚本”状态。

        与「清空步骤」的区别：释放不涉及未保存提示，且会把脚本名一起清掉，
        回放/单步热键在释放后不再响应（见 :meth:`_on_hotkey_action`）。
        """
        if self.state in (State.RECORDING, State.RECORD_PAUSED):
            self._set_message("正在录制中，无法释放脚本。")
            return
        if self.state in (State.REPLAYING, State.PAUSED):
            self.stop_replay()
        if not (self._current_events() or self._current_script):
            self._set_message("当前没有已加载的脚本，无需释放。")
            return

        self._pending_highlight = -1
        self.player.clear()
        self.event_list.clear()
        self._script_events = []
        self._script_steps = []
        self._current_script = None
        self.is_dirty = False
        self.set_script_name("", mark_dirty=False)
        self._set_state(State.IDLE)
        self._set_message("已释放脚本：当前未加载脚本，回放与单步热键已禁用。")

    # ==================================================================
    # 脚本库
    # ==================================================================
    def refresh_script_library(self) -> None:
        """重新扫描脚本目录并刷新脚本库界面 + 顶部历史脚本下拉框。"""
        directory = self.config.scripts_path()
        self.page_library.set_directory_hint(directory)
        paths = ep.list_scripts(directory)
        self.page_library.set_scripts(paths)
        self._refresh_script_combo(paths)

    # ==================================================================
    # 顶部历史脚本下拉框
    # ==================================================================
    def _refresh_script_combo(self, paths: Optional[list[Path]] = None) -> None:
        """把脚本目录下的 JSON 列进顶部下拉框（保留用户正在输入的名称）。"""
        combo = getattr(self, "script_name_edit", None)
        if combo is None:
            return
        if paths is None:
            paths = ep.list_scripts(self.config.scripts_path())

        combo.clear()
        for path in paths:
            combo.addItem(path.stem, str(path))
        # 选中当前脚本；名称不在列表里（如新录制尚未保存）则回到占位状态
        self._sync_script_combo_text()

    def _on_script_combo_activated(self, index: int) -> None:
        """用户从下拉框里选了一个历史脚本：立即载入到主界面。"""
        if index < 0:
            return
        combo = self.script_name_edit
        path_str = combo.itemData(index)
        if not path_str:
            return
        if self.state in (State.RECORDING, State.RECORD_PAUSED):
            self._set_message("正在录制中，无法加载脚本。")
            self._sync_script_combo_text()
            return
        if self.state in (State.REPLAYING, State.PAUSED):
            self.stop_replay()
        path = Path(str(path_str))
        if self.load_script_file(path) is not None:
            self._set_message(
                f"已从下拉框载入：{path.name}，可直接回放或继续编辑。"
            )

    def _sync_script_combo_text(self) -> None:
        """把下拉框的选中项同步成「当前脚本名」。

        纯下拉框没有「文本」，只能用选中下标表示：名称不在列表里时置 -1，
        由占位文字提示「未加载脚本」。
        """
        combo = getattr(self, "script_name_edit", None)
        if combo is None:
            return
        name = (self._current_script.stem if self._current_script is not None
                else self._script_name)
        index = combo.findText(name) if name else -1
        combo.setCurrentIndex(index)

    def script_name(self) -> str:
        """当前脚本名称（已去空白）。"""
        return self._script_name.strip()

    def set_script_name(self, name: str, mark_dirty: bool = True) -> None:
        """设置当前脚本名并同步下拉框选中项。

        ``mark_dirty=False`` 用于「载入脚本 / 保存后回填」这类不该产生
        未保存标记的场景。
        """
        self._script_name = str(name)
        self._sync_script_combo_text()
        if mark_dirty:
            self.is_dirty = True

    def load_selected_script(self) -> None:
        """「加载该脚本」：把选中的脚本载入并准备回放（停留在本页）。

        与旧行为（跳转到录制页）不同：现在直接留在「回放与脚本」页，
        右侧预览就是该脚本内容，点「开始回放」即可。有未保存修改时先确认。
        """
        path = self.page_library.selected_path()
        if path is None:
            self._set_message("请先在列表里选择一个脚本。")
            return
        if self.state in (State.RECORDING, State.RECORD_PAUSED):
            self._set_message("正在录制中，无法加载脚本。")
            return
        if self._current_script == path:
            self._set_message(f"「{path.name}」已经是当前脚本，可直接点「▶ 回放」。")
            return
        if not self._confirm_discard_unsaved("加载脚本"):
            return
        if self.load_script_file(path) is not None:
            # 停留在本页，方便直接回放（回放钮在传输条上，任何页面都能点）
            self._show_page(PAGE_SCRIPTS)
            self._set_message(
                f"已加载：{path.name}（{len(self._script_steps)} 步），"
                f"点传输条上的「▶ 回放」即可执行；步骤内容在「步骤」页查看。"
            )

    def duplicate_selected_script(self) -> None:
        """脚本库行内「另存一份」：把选中的脚本文件复制成一个新脚本。"""
        path = self.page_library.selected_path()
        if path is None:
            self._set_message("请先在脚本库中选择一个脚本。")
            return
        try:
            payload = ep.load_script(path)
        except ep.ScriptError as exc:
            self._set_message(f"「{path.name}」读取失败（{exc}），无法另存。")
            return
        name = ask_name(
            "另存一份", f"把「{path.stem}」复制为新脚本，名称：",
            initial=f"{path.stem}-副本",
            hint="原脚本保持不变；新脚本与它内容相同、各自独立。",
            existing=script_stems(path.parent), parent=self,
        )
        if not name:
            return
        target = path.with_name(_safe_filename(name) + ".json")
        if target.exists():
            QMessageBox.warning(self, "另存一份", f"目标文件已存在：{target.name}")
            return
        try:
            ep.save_script(target, name, payload.get("events", []),
                           int(payload.get("duration_ms") or 0))
        except (OSError, ep.ScriptError) as exc:
            self._on_error(f"另存失败：{exc}")
            return
        self.refresh_script_library()
        self.page_library.select_path(target)
        self._set_message(f"已另存为：{target.name}")

    def create_script(self) -> None:
        """新建一个空脚本（弹窗输入名称 → 建文件 → 加入下拉框并选中）。

        如果当前有未保存修改，先确认，避免误丢。
        """
        if self.state in (State.RECORDING, State.RECORD_PAUSED):
            self._set_message("正在录制中，无法新建脚本。")
            return
        if not self._confirm_discard_unsaved("新建脚本"):
            return

        directory = ensure_dir(self.config.scripts_path())
        default_name = self._default_script_name()
        name = ask_name(
            "新建脚本", "输入新脚本的名称：", initial=default_name,
            placeholder="例如：登录流程",
            hint="脚本会以该名称保存到脚本目录，创建后可以直接录制或插入步骤。",
            existing=script_stems(directory),
            parent=self,
        )
        if not name:
            return

        target = directory / (_safe_filename(name) + ".json")
        try:
            ep.save_script(target, name, [])
        except ep.ScriptError as exc:
            self._on_error(str(exc))
            return

        self.refresh_script_library()
        self.page_library.select_path(target)
        self.load_script_file(target)
        self._show_page(PAGE_RECORD)
        self._set_message(f"已新建空脚本：{target.name}，可直接录制或插入步骤。")
    def rename_selected_script(self) -> None:
        """重命名选中的脚本文件。"""
        path = self.page_library.selected_path()
        if path is None:
            self._set_message("请先在脚本库中选择一个脚本。")
            return
        directory = path.parent
        new_name = ask_name(
            "重命名脚本", f"把「{path.stem}」重命名为：", initial=path.stem,
            hint="脚本内的名称字段会一并同步。",
            existing=script_stems(directory),
            ignore={path.stem, (self._current_script.stem
                                if self._current_script else path.stem)},
            parent=self,
        )
        if not new_name or new_name == path.stem:
            return
        target = path.with_name(_safe_filename(new_name) + ".json")
        if target.exists():
            QMessageBox.warning(self, "重命名脚本", f"目标文件已存在：{target.name}")
            return
        try:
            path.rename(target)
        except OSError as exc:
            self._on_error(f"重命名失败：{exc}")
            return
        # 同步脚本内的 name 字段，避免与文件名不一致
        try:
            payload = ep.load_script(target)
            ep.save_script(target, new_name, payload.get("events", []),
                           int(payload.get("duration_ms") or 0))
        except ep.ScriptError as exc:
            log.warning("重命名后同步 name 字段失败：%s", exc)

        if self._current_script == path:
            self._current_script = target
            self.set_script_name(new_name, mark_dirty=False)
        self.refresh_script_library()
        self.page_library.select_path(target)
        self._set_message(f"已重命名为：{target.name}")

    def delete_selected_script(self) -> None:
        """删除选中的脚本文件（需要确认）。"""
        path = self.page_library.selected_path()
        if path is None:
            self._set_message("请先在脚本库中选择一个脚本。")
            return
        answer = ask_question(
            self, "删除脚本",
            f"确定要删除脚本「{path.stem}」吗？\n\n此操作不可撤销。",
            QMessageBox.Yes | QMessageBox.No, QMessageBox.No,
            icon=QMessageBox.Warning,
        )
        if answer != QMessageBox.Yes:
            return
        try:
            path.unlink()
        except OSError as exc:
            self._on_error(f"删除失败：{exc}")
            return
        if self._current_script == path:
            self._current_script = None
        self.refresh_script_library()
        self._set_message(f"已删除脚本：{path.name}")

    # ==================================================================
    # 设置页联动
    # ==================================================================
    def _save_hotkeys(self, hotkeys: dict[str, str],
                      register: bool = True) -> bool:
        """保存热键：先整体校验（可解析 + 不重复），通过后再落盘。

        校验不通过时**不做任何修改**，避免出现“一半新一半旧”的绑定状态；
        返回 ``False`` 让调用方也能中止后续写入（快捷输入页就是这么用的）。

        ``register=False`` 只落盘、不重挂钩子：调用方还要改别的会影响
        「该注册哪些热键」的字段（密码、总开关）时用，末尾自己调一次
        :meth:`_register_hotkeys`——一次保存重挂两遍会留下两个钩子，
        同一个键就会触发两次。
        """
        # ★ 空串 = 「这个功能不设热键」，是合法状态（出厂全都是空），
        #   必须先从校验里剔除；以前每个动作都有默认键，从来没出现过空值。
        active = {a: t for a, t in hotkeys.items() if (t or "").strip()}
        parsed = {action: parse_key(token) for action, token in active.items()}
        bad = [action for action, key in parsed.items() if key is None]
        if bad:
            names = "、".join(self._hotkey_name(a) for a in bad)
            QMessageBox.warning(self, "热键无法识别",
                                f"以下热键无法识别：\n{names}\n\n"
                                "请使用功能键（F1–F24）、PageUp/PageDown、Home 或单个字母数字键。")
            return False

        seen: dict[Any, list[str]] = {}
        for action, key in parsed.items():
            seen.setdefault(key, []).append(action)
        duplicates = {key: actions for key, actions in seen.items() if len(actions) > 1}
        if duplicates:
            detail = "\n".join(
                "、".join(self._hotkey_name(a) for a in actions)
                + f"  →  {display_name(hotkeys[actions[0]])}"
                for actions in duplicates.values()
            )
            self._refresh_hotkey_conflicts(notify=False)   # 让冲突的框一直红着
            QMessageBox.warning(self, "热键重复",
                                f"以下动作使用了相同的按键：\n{detail}\n\n请改成不同的按键。")
            return False

        for action, token in hotkeys.items():
            self.config.set_hotkey(action, token)
        # ★ 第一次改键 → 自动落成一个新的方案文件（内置方案永不改写）。
        #   已经是用户方案时，这里等于把改动写回那个方案。
        created = self.config.ensure_custom_profile()
        self.config.save()
        if created is not None:
            log.info("已自动新建快捷键方案「%s」（%d 个键）", created.name, created.count)
        # 两页各有一部分热键框，都要同步（只更新存在的那些）
        self.page_settings.load_hotkeys(hotkeys)
        self.page_quick.load_hotkeys(hotkeys)
        self._refresh_profile_combo()
        self._refresh_hotkey_conflicts(notify=False)
        if register:
            self._register_hotkeys()
            if created is not None:
                self._set_message(
                    f"热键已保存，并自动新建方案「{created.name}」"
                    f"（{created.count} 个键）。")
            else:
                self._set_message("热键已更新并重新注册。")
            self._refresh_status()
        return True

    # ==================================================================
    # 快捷键方案（一组绑定的切换 / 另存 / 删除）
    # ==================================================================
    def _refresh_profile_combo(self) -> None:
        """把磁盘上的方案列表与当前选择同步到设置页下拉框。"""
        self.page_settings.load_profiles(self.config.hotkey_sets(),
                                         self.config.hotkey_profile)

    def _sync_hotkey_pages(self, bindings: dict[str, str]) -> None:
        """把一份绑定整体灌进两个页面的热键框（换方案/撤销时用）。"""
        self.page_settings.apply_hotkeys(bindings)
        self.page_quick.apply_hotkeys(bindings)
        self._refresh_hotkey_conflicts(notify=False)

    def _refresh_hotkey_conflicts(self, notify: bool = True) -> bool:
        """即时查重：同一个键被两个功能占用时整框标红 + 提示。

        保存时还有一道硬拦截（``_save_hotkeys`` 里那道 ``QMessageBox``），
        但那只在点了保存之后才知道。用户在框里**按下键的那一刻**就该看到
        「F6 已经被『开始回放』用了」，否则他要改两次才发现。

        查的是**两个页面当前显示的**值（含未保存的改动），不是配置里的值。
        """
        bindings: dict[str, str] = {}
        bindings.update(self.page_settings.active_hotkeys())
        bindings.update(self.page_quick.active_hotkeys())

        groups: dict[str, list[str]] = {}
        for action, token in bindings.items():
            groups.setdefault(token, []).append(action)
        dupes = {token: actions for token, actions in groups.items()
                 if len(actions) > 1}

        conflicts: dict[str, str] = {}
        for token, actions in dupes.items():
            shown = display_name(token)
            for action in actions:
                others = "、".join(
                    f"「{self._hotkey_name(a)}」" for a in actions if a != action)
                conflicts[action] = (
                    f"{shown} 同时绑给了 {others}，改掉其中一个或清空一个")
        self.page_settings.mark_conflicts(conflicts)
        self.page_quick.mark_conflicts(conflicts)

        if dupes and notify:
            token, actions = next(iter(dupes.items()))
            names = "、".join(f"「{self._hotkey_name(a)}」" for a in actions)
            self._set_message(
                f"热键冲突：{display_name(token)} 同时绑给了 {names}，"
                "请改掉其中一个，或点输入框右侧的 × 清空。")
        return bool(dupes)

    def _on_hotkey_edited(self, action: str) -> None:
        """某个热键框被改：先只提示，等「保存」时再落盘并另存为方案。

        这里**不能**立刻存盘：用户可能连改好几个键才保存，逐个存盘会造出
        一堆半成品方案文件。
        """
        log.info("热键被修改：%s（等保存）", action)
        if self._refresh_hotkey_conflicts(notify=True):
            return          # 状态栏已经在说冲突了，别用「记得保存」把它盖掉
        self._set_message(
            "热键已修改，点「保存设置」后生效——"
            "第一次改键会自动另存成一个新方案，内置方案不会被改动。")

    def _reload_hotkeys_from_config(self) -> None:
        """「撤销热键改动」：把两页的热键框恢复成配置里的样子（不写盘）。"""
        self._sync_hotkey_pages(self.config.hotkeys)
        self._refresh_profile_combo()
        self._set_message("已撤销未保存的热键改动。")

    def _apply_hotkey_profile(self, key: str) -> None:
        """换一个方案：整体替换绑定 → 落盘 → 重挂 → 同步两个页面。"""
        if key == self.config.hotkey_profile:
            return
        if not key:
            self.config.clear_hotkeys()
            name = ""
        else:
            item = find_set(self.config.path, key)
            if item is None:
                log.warning("方案 %s 已不存在，忽略本次切换", key)
                self._refresh_profile_combo()
                return
            self.config.apply_hotkey_set(item)
            name = item.name
        self.config.save()
        bindings = self.config.hotkeys
        self._sync_hotkey_pages(bindings)
        self._register_hotkeys()
        self._refresh_profile_combo()
        if bindings:
            self._set_message(f"已启用方案「{name}」：{len(bindings)} 个键已生效。")
        else:
            self._set_message("已停用全部热键：各功能仍可点按钮操作。")

    def _save_profile_as(self) -> None:
        """把当前这些按键另存为一个新的用户方案。"""
        existing = {item.name for item in self.config.hotkey_sets()
                    if not item.builtin}
        name = ask_name(
            "另存为方案",
            "给这个方案起个名字，以后可以在「快捷键方案」下拉里一键切回来。",
            initial=suggest_name(self.config.path),
            hint="文件写在配置目录旁边的 hotkey_sets 文件夹里，可以拷给别人用。",
            existing=existing, parent=self)
        if not name:
            return
        item = self.config.save_hotkeys_as_set(name)
        if item is None:
            self._set_message("方案保存失败，请检查配置目录是否可写。")
            return
        self.config.save()
        self._sync_hotkey_pages(self.config.hotkeys)
        self._register_hotkeys()
        self._refresh_profile_combo()
        self._set_message(f"已另存为方案「{item.name}」（{item.count} 个键）。")

    def _delete_profile(self) -> None:
        """删除当前的用户方案（内置方案不可删）。删完顺便清空绑定。"""
        key = self.config.hotkey_profile
        if not key.startswith(USER_PREFIX):
            self._set_message("内置的「标准方案」不能删除，只能改用它或另存一个方案。")
            return
        item = find_set(self.config.path, key)
        if item is None:
            self._refresh_profile_combo()
            return
        if ask_question(
                self, "删除方案",
                f"确定删除方案「{item.name}」吗？\n\n"
                "只删这一个方案文件；当前生效的热键会一并清空"
                "（之后可以选别的方案，或自己重新设键）。",
                QMessageBox.Yes | QMessageBox.No, QMessageBox.No) != QMessageBox.Yes:
            return
        delete_set(self.config.path, key)
        self.config.clear_hotkeys()
        self.config.save()
        self._sync_hotkey_pages({})
        self._register_hotkeys()
        self._refresh_profile_combo()
        self._set_message(f"已删除方案「{item.name}」，热键已清空。")

    def _save_options(self, options: dict[str, Any]) -> None:
        """保存录制/回放选项（设置页入口）。"""
        for key, value in options.items():
            if "." in key:
                # 已是完整路径的键（如 sound.enabled）直接写，其余归 player 段
                self.config.set(key, value)
            else:
                self.config.set(f"player.{key}", value)
        self.config.save()
        self._apply_options_from_config(reload_quick=False)
        self._set_message("设置已保存。")
    def _on_exclusive_toggled(self, exclusive: bool) -> None:
        """切换「热键独占模式」：写配置 → 重挂热键 → 反馈结果。"""
        self.config.set_hotkey_exclusive(exclusive)
        self.config.save()
        self._register_hotkeys()
        if not self.config.hotkey_exclusive:
            self._set_message(
                "已关闭热键独占模式：热键仍然可用，但 F6/F9 等按键也会同时触发前台软件的功能。"
            )
            return
        if self.hotkeys.is_running:
            self._set_message(
                "已开启热键独占模式：命中热键时系统不再把按键传给其它程序。"
            )
            QTimer.singleShot(800, self._check_exclusive_health)
        else:
            err = getattr(self.hotkeys, "_last_error", "") or "未知原因"
            self._set_message(
                f"热键独占模式启动失败（{err}）。已保留普通监听，热键仍可用但不会独占。"
            )

    def _on_merge_changed(self, combo: bool, multi_click: bool) -> None:
        """切换「自动合并组合键 / 双击三击」：写配置并立即重算步骤列表。"""
        self.config.set_merge(combo=combo, multi_click=multi_click)
        self.config.save()
        self.reapply_merge()

    def _on_merge_thresholds_changed(self, gap_ms: int, tolerance_px: int) -> None:
        """改「双击判定窗口 / 连击坐标容差」：写配置、夹到合法范围，再重算步骤列表。

        这两项以前写死在 ``core/event_parser.py``（500ms / 5px），手慢的人
        双击总被拆成两下；现在有界面入口，改完立即对当前列表生效（6.10）。
        """
        self.config.set_merge(multi_click_gap_ms=gap_ms,
                              click_tolerance_px=tolerance_px)
        self.config.save()
        if self.state in (State.REPLAYING, State.PAUSED):
            # reapply_merge 会给「回放中无法改变合并方式」的提示，不要用成功文案盖掉它
            self.reapply_merge()
            return
        self.reapply_merge()
        self._set_message(
            f"合并阈值已更新：双击判定窗口 {self.config.merge_gap_ms} 毫秒、"
            f"坐标容差 {self.config.merge_tolerance_px} 像素。")

    def _on_idle_gap_changed(self, threshold_ms: int, keep_ms: int) -> None:
        """改「空时间判定阈值 / 清除后保留间隔」：写盘并同步批量条按钮。"""
        self.config.set_idle_gap(threshold_ms=threshold_ms, keep_ms=keep_ms)
        self.config.save()
        self.event_list.set_idle_gap_params(self.config.idle_gap_threshold_ms,
                                            self.config.idle_gap_keep_ms)

    def _on_theme_changed(self, mode: str) -> None:
        """切换界面主题（设置页入口）：写配置 → 整表换肤一次（§11 R5）。

        换肤路径：``styles.set_theme`` 刷新模块 token（自绘控件下次 paint
        自动跟随）→ ``QApplication.setStyleSheet`` 与窗口级样式表各替换一次，
        切换瞬间完成，之后没有任何主题相关的常驻开销。
        """
        self.config.set_ui_theme(str(mode))
        self.config.save()
        from PySide6.QtWidgets import QApplication

        styles.set_theme(styles.resolve_theme(self.config.ui_theme))
        qss = styles.build_stylesheet()
        QApplication.instance().setStyleSheet(qss)
        self.setStyleSheet(qss)
        # 自绘控件（顶栏图标钮 / 传输条状态灯 / 步骤行）下次 paint 自动取新 token；
        # 这里补一次重绘与顶栏主题钮图标方向
        self.top_bar.refresh_theme_icon()
        for widget in (self.top_bar, self.tab_bar, self.transport, self.event_list):
            widget.update()
        names = dict(system="跟随系统", light="浅色", dark="深色")
        self._set_message(f"界面主题已切换为「{names.get(mode, mode)}」。")

    def _on_theme_button_clicked(self) -> None:
        """顶栏主题钮（日/月）：浅色 ⇄ 深色 直接切换并写回配置。"""
        target = "dark" if styles.current_theme() == "light" else "light"
        self.page_settings.set_theme_combo(target)
        self._on_theme_changed(target)

    def _on_more_clicked(self) -> None:
        """顶栏「···」：在按钮下方弹出更多操作面板（续录 / 另存为 / 清空…）。"""
        btn = self.top_bar.btn_more
        self.more_panel.popup_at(btn.mapToGlobal(QPoint(0, btn.height())))

    def reapply_merge(self) -> None:
        """按当前合并开关重算步骤列表（保留原始事件与时间戳）。"""
        if not self._script_events:
            state = "开启" if self.config.merge_combo else "关闭"
            state2 = "开启" if self.config.merge_multi_click else "关闭"
            self._set_message(
                f"已更新合并设置（组合键 {state} / 双击三击 {state2}）。"
            )
            return
        if self.state in (State.REPLAYING, State.PAUSED):
            self._set_message("回放中无法改变合并方式，请先停止回放。")
            return

        before = len(self._script_steps)
        events = self.strip_boundaries(self._script_events)
        # 用户手工拆分过的步骤带边界标记，重新合并时不能被跨越
        boundary_map = [bool(e.get(ep.BOUNDARY_KEY)) for e in self._script_events]
        for i, flag in enumerate(boundary_map):
            if flag and i < len(events):
                events[i][ep.BOUNDARY_KEY] = True

        steps = self._build_steps(events)
        self._script_events = events
        self._script_steps = steps
        self.player.load(self._script_events, self.script_name())
        self.event_list.set_steps(self._script_steps)
        self.event_list.highlight(-1)
        self._set_state(self.state)

        combo_state = "开启" if self.config.merge_combo else "关闭"
        multi_state = "开启" if self.config.merge_multi_click else "关闭"
        self._set_message(
            f"已更新合并设置（组合键 {combo_state} / 双击三击 {multi_state}）："
            f"步骤 {before} → {len(self._script_steps)} 步。"
        )

    @staticmethod
    def strip_boundaries(events: list[dict[str, Any]]) -> list[dict[str, Any]]:
        """复制一份事件序列并去掉内部边界标记（保留其它字段）。"""
        return [
            {k: v for k, v in e.items() if k != ep.BOUNDARY_KEY}
            for e in events if isinstance(e, dict)
        ]

    def _apply_options_from_config(self, *, reload_quick: bool = True) -> None:
        """把配置应用到运行时对象与界面。

        ``reload_quick=False``：只刷新录制/回放相关的东西，**不碰快捷输入页**。
        设置页的「保存设置」走这条路——它一刷新就会把用户正在快捷输入页里
        敲了一半的密码清空（那种「我刚填完就没了」的体验相当劝退）。
        """
        self.player.speed = float(self.config.get("player.speed", 1.0) or 1.0)
        self.page_settings.load_from_config(self.config)
        # 清除空时间：把判定阈值 / 保留间隔同步给批量条按钮
        self.event_list.set_idle_gap_params(self.config.idle_gap_threshold_ms,
                                            self.config.idle_gap_keep_ms)
        if reload_quick:
            self.page_quick.load_from_config(self.config)
        # 循环回放设置
        self.player.set_loop(self.config.loop_mode, self.config.loop_count)
        self.page_library.set_loop(self.config.loop_mode, self.config.loop_count)
        mode = self.config.get("player.default_mode", MODE_TIMED)
        self.set_play_mode(mode, persist=False)

    @property
    def play_mode(self) -> str:
        """当前回放模式（``MODE_TIMED`` / ``MODE_STEP``）。界面已无模式下拉。"""
        return self._play_mode

    def set_play_mode(self, mode: str, *, persist: bool = True) -> None:
        """切换回放模式：热键与启动配置是唯一入口。

        2026-12-28 用户要求删除 GUI 上的回放模式下拉 —— 模式一只由 F6/F7 驱动、
        模式二只由 PageDown/PageUp 驱动，当前模式由状态栏文字体现。
        ``persist=True`` 时写回配置；热键自动切模式走 ``persist=False``，
        不改用户下次启动的默认值（与第九阶段策略一致）。
        """
        mode = MODE_STEP if mode == MODE_STEP else MODE_TIMED
        changed = mode != self._play_mode
        self._play_mode = mode
        if persist:
            self.config.set("player.default_mode", mode)
            self.config.save()
        # 模式二下循环控件置灰（6.8）；切回模式一原样恢复
        self.page_library.set_step_mode(mode == MODE_STEP)
        if changed and persist and not getattr(self, "_initializing", False):
            # 两个执行通道互斥：真在放的时候切模式，先停回放（指针归零）
            if self.state in (State.REPLAYING, State.PAUSED):
                self.stop_replay()
            if mode == MODE_STEP:
                self._set_message("已切换到模式二（单步热键执行）：PageDown 下一步，PageUp 上一步。")
            else:
                self._set_message("已切换到模式一（原速回放）：F6 开始，F7 暂停/继续，F8 停止。")
        self._refresh_status()

    def _ensure_mode(self, mode: str, action: str) -> bool:
        """确保处于指定模式后再执行动作；模式二的动作不允许在此入口触发。"""
        if self._play_mode == mode:
            return True
        if mode == MODE_TIMED:
            self._set_message(f"{action}会自动切回模式一（原速回放）。")
            self.set_play_mode(MODE_TIMED, persist=False)
            self.config.set("player.default_mode", MODE_TIMED)
            self._refresh_status()
            return True
        return False

    # ==================================================================
    # 状态与刷新
    # ==================================================================
    def _set_state(self, state: State, *, silent: bool = False) -> None:
        """状态机切换：统一刷新按钮可用性、侧边栏动画与任务栏图标徽标。

        ``silent=True`` 时不放状态提示音：用于「回放暂停 → 切单步」这类
        **模式切换**（并非用户要结束回放），紧跟着的单步音已经足够反馈，
        再补一声「回放结束」反而误导。
        """
        previous = getattr(self, "state", State.IDLE)
        self.state = state
        # 任务栏图标叠状态徽标：最小化时也能一眼看出是录着、停着还是放着。
        # 只换图标、**不动标题**（窗口标题恒为「宏匠」）。
        self._apply_state_icon()
        # 状态提示音：按钮与热键都走这一个入口，所以挂在这里最省心
        if not silent:
            self._play_state_cue(previous, state)
        recording = state is State.RECORDING
        record_session = state in (State.RECORDING, State.RECORD_PAUSED)
        replaying = state in (State.REPLAYING, State.PAUSED)
        has_content = bool(self._current_events())
        editing = not record_session and not replaying

        self.btn_start_record.setEnabled(editing)
        self.btn_stop_record.setEnabled(record_session)
        self.btn_pause_record.setEnabled(record_session)
        self.btn_pause_record.setText("继续录制" if state is State.RECORD_PAUSED else "暂停录制")
        self.btn_start_play.setEnabled(editing and has_content)
        self.btn_pause_play.setEnabled(replaying)
        self.btn_stop_play.setEnabled(replaying)
        self.btn_reset_step.setEnabled(editing)
        self.btn_clear.setEnabled(editing)
        self.script_name_edit.setEnabled(editing)
        self.btn_save_as.setEnabled(editing)
        # 「打开脚本文件」只是打开文件夹，录制/回放中都保持可用
        self.btn_new_script.setEnabled(editing)
        # 回放/录制过程中禁用步骤编辑，避免改到正在执行的数据
        self.event_list.set_editing_enabled(editing)
        self.step_inspector.set_editing_enabled(editing)
        # 脚本库：录制 / 回放期间关闭「点行即加载」与行内操作
        self.page_library.set_editable(editing)
        # 「释放脚本」只在确实有已加载内容时可用
        self.page_library.btn_release.setEnabled(editing and has_content)

        # 传输条随五态换脸（唯一常驻动画 = 录制态呼吸点，暂停时停掉）
        self.transport.set_state(state.value)
        self.btn_pause_play.setText("继续回放" if state is State.PAUSED else "暂停回放")

        # 传输条上的回放钮恒定 92px 宽：暂停后改写成「▶ 继续」，其余时候「▶ 回放」
        self.btn_start_play.setText("▶ 继续" if state is State.PAUSED else "▶ 回放")
        # 按键映射只在空闲时生效：录制/回放期间停用并松开按着的鼠标键
        self._apply_key_map_enabled()
        if hasattr(self, "page_keymap"):
            self.page_keymap.set_editable(editing)
            self._refresh_key_map_ui()
        self._refresh_status()

    #: (上一个状态, 新状态) -> 提示音键（见 core/sound.py）。停止录制不发声音。
    _STATE_CUE = {
        (State.IDLE, State.RECORDING): "record_start",
        (State.RECORDING, State.RECORD_PAUSED): "record_pause",
        (State.RECORD_PAUSED, State.RECORDING): "record_resume",
        (State.IDLE, State.REPLAYING): "replay_start",
        (State.REPLAYING, State.PAUSED): "replay_pause",
        (State.PAUSED, State.REPLAYING): "replay_resume",
        # 手动停止与自然播完共用：「放完了」这件事用户常常没在看屏幕
        (State.REPLAYING, State.IDLE): "replay_stop",
        (State.PAUSED, State.IDLE): "replay_stop",
    }

    def _play_state_cue(self, previous: State, state: State) -> None:
        """按状态迁移放一声提示音（录制低音区、回放高音区，闭着眼也分得清）。

        只有真正"开始 / 暂停 / 继续 / 结束"才响：状态原地不动不响，
        免得空按热键也一直滴滴叫。停止录制不响（用户主动的确定动作）。
        """
        cue = self._STATE_CUE.get((previous, state))
        if cue:
            self._play_cue(cue)

    def _play_cue(self, cue: str, *, step: bool = False) -> None:
        """放一个提示音，并过两道开关。

        ``sound.enabled`` 是总开关；``sound.step_enabled`` 只管单步上下步
        （模式二调脚本时会连按几十次，很多人希望这里安静）。提示音失败
        一律静默吞掉，绝不影响录制回放。
        """
        config = getattr(self, "config", None)
        if config is not None:
            if not config.get("sound.enabled", True):
                return
            if step and not config.get("sound.step_enabled", True):
                return
        try:
            get_backend().audio.play(cue)
        except Exception:  # pragma: no cover - 提示音不该影响主流程
            log.debug("播放提示音失败", exc_info=True)

    #: 状态 -> 任务栏徽标键（见 ui/state_icon.py）；IDLE 不在表里 = 原图标
    _STATE_BADGE = {
        State.RECORDING: "recording",
        State.RECORD_PAUSED: "record_paused",
        State.REPLAYING: "replaying",
        State.PAUSED: "paused",
    }

    def _apply_state_icon(self) -> None:
        """按当前状态给窗口图标叠一个角标（录制红点 / 琥珀暂停 / 蓝色播放）。

        只改图标，**不改窗口标题**：标题恒为「宏匠」，状态靠任务栏按钮右下角
        的小徽标表达，最小化时也能一眼分辨是在录、暂停还是在放。
        """
        base = getattr(self, "_base_icon", None)
        if base is None:
            return
        try:
            from ui.state_icon import state_icon

            icon = state_icon(base, self._STATE_BADGE.get(self.state, ""))
            if icon is not None and not icon.isNull():
                self.setWindowIcon(icon)
        except Exception:  # pragma: no cover - 图标绘制失败不应影响状态切换
            log.debug("刷新状态图标失败", exc_info=True)

    def _refresh_status(self) -> None:
        """刷新状态栏的模式、步骤进度、事件数、循环轮数与热键提示。"""
        mode = self._play_mode
        mode_text = {
            State.RECORDING: "录制中",
            State.RECORD_PAUSED: "录制已暂停",
            State.REPLAYING: "回放中",
            State.PAUSED: "已暂停",
        }.get(self.state, "就绪")
        mode_short = "模式二" if mode == MODE_STEP else "模式一"
        mode_name = "模式二 · 单步" if mode == MODE_STEP else "模式一 · 原速"
        self.mode_label.setText(f"{mode_short} · {mode_text}")

        total = len(self._script_steps)
        index = self.player.step_index
        self.step_label.setText(f"步骤 {index} / {total}")

        # 「续录脚本」的可用性在这里统一刷新：载入脚本、删空步骤、释放脚本
        # 都只走 _refresh_status，不一定经过 _set_state
        editing = self.state not in (State.RECORDING, State.RECORD_PAUSED,
                                     State.REPLAYING, State.PAUSED)
        append_btn = getattr(self, "btn_append_record", None)
        if append_btn is not None:
            append_btn.setEnabled(editing and total > 0)
            append_btn.setToolTip(
                "在已有步骤后面接着录：新步骤追加到末尾，原有步骤一条不动。"
                if total > 0 else "当前没有步骤可续录，请先录制或载入一个脚本。")

        # 循环轮数：回放中显示实时轮次，空闲时显示即将使用的循环设置
        round_text = ""
        if self.state in (State.REPLAYING, State.PAUSED):
            round_text = self.player.loop_progress_text()
        elif self.player.loop_mode != "none":
            if self.player.loop_mode == "fixed":
                round_text = f"循环 {self.player.loop_count} 轮"
            else:
                round_text = "无限循环"
        self.loop_label.setText(round_text)
        self.loop_label.setVisible(bool(round_text))

        events = self._current_events()
        duration = ep.events_duration_ms(events) / 1000.0
        self.event_count_label.setText(f"{len(events)} 条事件 · {total} 步")
        # 初始化早期状态栏可能还没建完，取不到就跳过
        # 「未保存」徽标在顶栏（初始化早期顶栏可能还没建完，取不到就跳过）
        top_bar = getattr(self, "top_bar", None)
        if top_bar is not None:
            top_bar.set_unsaved(self.is_dirty)
        # 「回放与脚本」页的镜像状态
        self.page_library.set_playing(self.state in (State.REPLAYING, State.PAUSED),
                                      self.state is State.PAUSED)
        # set_playing 会无条件启用开始按钮，这里按“是否还有内容”再收一次
        self.page_library.set_play_enabled(bool(events))
        self.page_library.set_round(round_text)
        self.page_library.set_current_script(
            self._current_script.name if self._current_script else "",
            len(self._current_events()), total, ep.events_duration_ms(events),
        )
        # —— 传输条摘要：``空闲 · 7 步 · 00:01.48`` / ``回放中 · 步骤 3/7 · 第 1/5 轮`` ——
        if events:
            self.transport.set_summary(
                f"{total} 步 · {ep.format_clock(ep.events_duration_ms(events))}")
        else:
            self.transport.set_summary("未加载脚本")
        loop_mode = self.player.loop_mode
        loop_sub = {"fixed": f"循环 {self.player.loop_count} 轮",
                    "infinite": "无限循环", "none": ""}.get(loop_mode, "")
        replay_text = f"步骤 {index}/{total} · {mode_name}"
        if self.state in (State.REPLAYING, State.PAUSED):
            replay_text += f" · {self.player.loop_progress_text() or loop_sub}"
        elif loop_sub:
            replay_text += f" · {loop_sub}"
        self.transport.set_replay((index / total) if total else 0.0, replay_text, replay_text)
        self._refresh_hotkey_hint()

    def _refresh_hotkey_hint(self) -> None:
        """按当前状态拼出底部灰色热键提示。

        ★ 出厂一个键都不绑，所以每一项都得容忍「空」：没绑的动作直接不显示，
        全都为空时改口提示去设置页挑一个方案——不能再像以前那样把动作名当成
        按键名印上去（``record_start 开始录制`` 这种）。
        """
        def key(action: str) -> str:
            return (self.hotkeys.binding_display(action)
                    or display_name(self.config.hotkey(action)))

        def part(action: str, label: str) -> str:
            token = key(action)
            return f"{token} {label}" if token else ""

        # 状态行只有 36px 高、一条线排到底：标签一律用短词（2026-12-18 简化，
        # 避免长文案被截断）
        parts: list[str] = []
        if self.state is State.RECORDING:
            parts.append(part("record_pause", "暂停"))
            parts.append(part("record_stop", "停止"))
        elif self.state is State.RECORD_PAUSED:
            parts.append(part("record_pause", "继续"))
            parts.append(part("record_stop", "停止"))
        elif self.state in (State.REPLAYING, State.PAUSED):
            parts.append(part("play_toggle", "暂停"))
            parts.append(part("play_stop", "停止"))
        elif self._play_mode == MODE_STEP:
            parts.append(part("step_next", "下一步"))
            parts.append(part("step_prev", "上一步"))
            parts.append(part("step_reset", "重置"))
        else:
            # 空闲态：只列「现在按了就有效」的键。停止录制在这里按了没有意义，
            # 所以挪到录制态那两支里显示。
            parts.append(part("record_start", "录制"))
            parts.append(part("play_toggle", "回放"))
            parts.append(part("pause_toggle", "暂停"))
            parts.append(part("play_stop", "停止"))
            # 单步键（PageDown/PageUp/Home）只在模式二里列，空闲态文案太长会被截断
            quick = self.config.quick_hotkey_bindings()
            if quick:
                names = "/".join(key(action) for action in QUICK_HOTKEY_ACTIONS
                                 if action in quick)
                parts.append(f"{names} 快捷")
        parts = [item for item in parts if item]
        text = " · ".join(parts) if parts else "尚未设置（设置 → 快捷键方案）"
        if self._hotkey_failures:
            text += "　⚠ 部分热键注册失败，请到设置页修改"
        self.hotkey_label.setText(f"热键：{text}")
        # 传输条录制 / 回放钮的提示跟随当前绑定
        self.transport.set_hotkey_labels(key("record_start"), key("play_toggle"))

    def _refresh_sidebar_hints(self) -> None:
        """Tab 提示语跟随**当前绑定**，功能说明在前、热键在后（原侧边栏提示）。

        一个键都没绑时明确写「未设置」；提示挂在 Tab 按钮上（新外壳没有侧栏）。
        """
        def label(action: str) -> str:
            token = self.config.hotkey(action)
            return display_name(token) if token else ""

        def tip(title: str, hint: str, entries: list[str]) -> str:
            body = " · ".join(entries) if entries else "未设置（功能仍可点按钮使用）"
            return f"{title}\n{hint}\n\n热键：{body}"

        playback = [f"{label(a)} {t}" for a, t in
                    (("play_toggle", "开始回放"), ("play_stop", "停止回放"))
                    if label(a)]
        record = [f"{label(a)} {t}" for a, t in
                  (("record_pause", "暂停/继续"), ("record_stop", "停止录制"))
                  if label(a)]
        quick = [f"{label(a)} {t}" for a, t in
                 (("quick_paste", "敲剪贴板"), ("quick_pwd_1", "密码 1"),
                  ("quick_pwd_2", "密码 2"), ("quick_pwd_3", "密码 3"))
                 if label(a)]

        self.tab_bar.btn_library.setToolTip(tip(
            "脚本库", "浏览、加载、重命名、删除脚本文件", []))
        self.tab_bar.btn_record.setToolTip(tip(
            "录制与步骤编辑", "录制 · 步骤列表 · 插入/编辑/批量操作",
            record + playback))
        self.tab_bar.btn_quick.setToolTip(tip(
            "快捷输入", "把一段文本逐字符敲进当前输入框", quick))

    def _set_message(self, text: str) -> None:
        """更新状态栏消息（同时挂完整 tooltip，放不下时悬停可看全）。"""
        self.message_label.setText(text)
        self.message_label.setToolTip(text)
        log.debug("status: %s", text)

    def _current_events(self) -> list[dict[str, Any]]:
        """当前界面上的事件序列。

        以列表组件持有的数据为准（录制增量与载入都会同步过去），
        这样界面显示与回放内容永远一致。
        """
        events = self.event_list.events
        if events:
            return list(events)
        return list(self._script_events)

    def _mark_unsaved(self, unsaved: bool) -> None:
        """旧入口，统一转给 :attr:`is_dirty`（会顺带刷新状态栏）。"""
        self.is_dirty = unsaved

    @property
    def is_dirty(self) -> bool:
        """当前脚本是否有尚未写回磁盘的修改（录制/编辑/增删移/改时间都会置真）。"""
        return self._unsaved

    @is_dirty.setter
    def is_dirty(self, value: bool) -> None:
        value = bool(value)
        if value == self._unsaved:
            return
        self._unsaved = value
        # 只改一处状态变量，状态栏的「未保存」提示随之刷新
        self._refresh_status()

    def _confirm_replace_for_record(self) -> bool:
        """「开始录制」前的覆盖确认。

        旧的流程是等录制结束点「保存」时才提示覆盖，录了半天才发现要重来；
        现在一旦已有内容就先问清楚，确认后才清空并开始。
        """
        box = QMessageBox(self)
        box.setWindowTitle("开始新录制")
        box.setIcon(QMessageBox.Warning)
        box.setText("当前已有脚本内容，开始新录制将覆盖现有步骤，是否继续？")
        confirm = box.addButton("继续录制", QMessageBox.AcceptRole)
        box.addButton("取消", QMessageBox.RejectRole)
        box.setDefaultButton(confirm)
        box.exec()
        if box.clickedButton() is not confirm:
            self._set_message("已取消录制，当前步骤保持不变。")
            return False
        return True

    def _confirm_discard_unsaved(self, action: str) -> bool:
        """有未保存修改时先征求用户同意（切脚本 / 新建 / 清空前调用）。

        返回 ``True`` 表示可以继续该操作。选「保存」时会先落盘；
        保存失败或用户取消都返回 ``False``。
        """
        if not self._unsaved or not self._current_events():
            return True
        answer = ask_question(
            self, action,
            f"当前脚本「{self.script_name() or '未命名'}」有未保存的修改。\n"
            f"要先保存再{action}吗？",
            QMessageBox.Save | QMessageBox.Discard | QMessageBox.Cancel,
            QMessageBox.Save,
        )
        if answer == QMessageBox.Cancel:
            self._set_message(f"已取消{action}。")
            return False
        if answer == QMessageBox.Save:
            saved = (self._save_to_path(self._current_script, silent=True)
                     if self._current_script is not None
                     else self.save_script(silent=True))
            if saved is None:
                self._set_message("保存失败，已取消操作。")
                return False
        return True

    def _default_script_name(self) -> str:
        import time
        return time.strftime("录制-%Y%m%d-%H%M%S")

    def _is_default_script_name(self, name: str) -> bool:
        """判断脚本名是否为软件自动生成的默认名（``录制-YYYYMMDD-HHMMSS``）。

        这类名字说明用户还没主动起名，保存时静默覆盖即可，不必弹确认框。
        """
        if not name:
            return True
        return bool(re.match(r"^录制-\d{8}-\d{6}$", name))

    def open_step_editor(self) -> None:
        """切到「步骤」页（步骤编辑就在这一页里，不再有二级窗口）。

        保留这个方法名给外部入口 / 旧测试：现在它只是把用户带到步骤页，
        并把焦点交给步骤列表。
        """
        self._show_page(PAGE_RECORD)
        self.event_list.table.setFocus()

    def _show_page(self, index: int) -> None:
        """切换主内容区页面并同步 Tab 高亮（关于不占 Tab，全不选中）。"""
        self.pages.setCurrentIndex(index)
        self.tab_bar.set_active({
            PAGE_SCRIPTS: "library", PAGE_RECORD: "record",
            PAGE_QUICK: "quick", PAGE_KEYMAP: "keymap",
            PAGE_SETTINGS: "settings",
        }.get(index, ""))
        if index == PAGE_SETTINGS:
            self.page_settings.load_from_config(self.config)
        elif index == PAGE_KEYMAP:
            # 进页面时按最新热键绑定重算冲突并刷新状态文本与窗口列表
            self._refresh_map_list()
            self._refresh_key_map_ui()
        elif index == PAGE_QUICK:
            # 刻意**不**在这里 load_from_config：快捷输入页是这几个字段唯一的
            # 写入方，重载只会把用户没保存的密码/热键改动静默清空。
            # 需要从配置刷新时由 _apply_options_from_config 或保存流程负责。
            pass
        elif index == PAGE_SCRIPTS:
            self.refresh_script_library()
            self.page_library.set_playing(self.state in (State.REPLAYING,
                                                         State.PAUSED))
            self.page_library.set_current_script(
                self._current_script.name if self._current_script else "",
                len(self._script_events), len(self._script_steps),
                ep.events_duration_ms(self._script_events))

    # ==================================================================
    # 定时批量刷新（把监听线程的数据搬到界面）
    # ==================================================================
    def _flush_ui_buffers(self) -> None:
        """把缓冲的录制事件与回放高亮一次性刷进界面。

        录制时鼠标移动事件频率很高，逐条刷新会导致界面明显卡顿，
        因此统一由 120ms 的定时器批量处理。
        """
        if self._pending_records:
            batch = self._pending_records
            self._pending_records = []
            self._script_events.extend(batch)
            self._script_steps = self._build_steps(self._script_events)
            self.event_list.set_steps(self._script_steps)
            self.event_list.highlight(-1)
            self.is_dirty = True
            self.event_count_label.setText(
                f"正在录制：{len(self._script_events)} 条事件 / {len(self._script_steps)} 步"
            )

        if self._pending_highlight >= 0:
            # BUG 修复：模式一的进度必须和高亮一起刷新。
            # 回放线程不会触发状态机切换，之前只有 highlight 在变、
            # 状态栏一直停在「步骤 0 / N」，看起来像没在回放。
            # 这里不再按 state 过滤：回放刚结束的那一批也需要落到界面上。
            row = self._step_row_for_raw(self._pending_highlight)
            self.event_list.highlight(row)
            self._update_step_progress(row)
            self._pending_highlight = -1

        # 循环轮次实时刷新：_loop_round 在回放线程里递增，不会触发
        # 状态机切换，_refresh_status() 不会跟着调用，轮次文本会停在
        # 初始值。这里每 120ms 比对一次，文本变了才写界面。
        if self.state in (State.REPLAYING, State.PAUSED):
            round_text = self.player.loop_progress_text()
            if round_text != self.loop_label.text():
                self.loop_label.setText(round_text)
                self.loop_label.setVisible(bool(round_text))
                self.page_library.set_round(round_text)

    def _step_row_for_raw(self, raw_index: int) -> int:
        """把模式一的“原始事件下标”换算成步骤列表行号。"""
        for row, step in enumerate(self._script_steps):
            if step.raw_start <= raw_index < step.raw_end:
                return row
        return -1

    def _update_step_progress(self, row: Optional[int] = None) -> None:
        """刷新底部状态栏的「步骤 x / N」。

        ``row`` 为模式一当前高亮的行号（0 基）；为 None 时取模式二指针。
        """
        total = len(self._script_steps)
        if row is not None and row >= 0:
            current = row + 1
        else:
            current = self.player.step_index
        self.step_label.setText(f"步骤 {current} / {total}")

    # ==================================================================
    # 窗口几何与关闭
    # ==================================================================
    def _restore_window_geometry(self) -> None:
        """从配置恢复窗口尺寸与位置（校验是否仍在可见屏幕内）。

        窗口构造阶段先调用一次并设置位置；尺寸在布局首次计算完成后
        再补一次 ``resize``，否则会被布局的最小尺寸顶到更大。
        用户从未调整过窗口时使用 :attr:`WindowShell.DEFAULT_WIDTH/HEIGHT`
        （1000x700）；调整过则 ``window.width`` / ``window.height``
        已在 :meth:`_save_window_geometry` 里写进 config.json，这里直接沿用。
        """
        default_w = self.DEFAULT_WIDTH
        default_h = self.DEFAULT_HEIGHT
        width = int(self.config.get("window.width", default_w) or default_w)
        height = int(self.config.get("window.height", default_h) or default_h)
        width = max(self.MIN_WIDTH, width)
        height = max(self.MIN_HEIGHT, height)
        self.resize(width, height)

        x = self.config.get("window.x")
        y = self.config.get("window.y")
        screen_w, screen_h = get_backend().screen.primary_size()
        if isinstance(x, int) and isinstance(y, int):
            # 位置越界（例如换过显示器）时回退到居中
            if -50 <= x <= screen_w - 100 and -20 <= y <= screen_h - 100:
                self.move(x, y)
            else:
                self._center_on_screen()
        else:
            self._center_on_screen()

        # 等布局算完再设一次，保证默认就是 1000x700
        self._target_size = (width, height)
        QTimer.singleShot(0, self._apply_target_size)

    def _apply_target_size(self) -> None:
        """应用目标尺寸（只在用户没有手动改变过窗口大小时生效一次）。"""
        if getattr(self, "_target_size", None) is None:
            return
        width, height = self._target_size
        self._target_size = None
        if not self.isMaximized():
            self.resize(width, height)

    def _center_on_screen(self) -> None:
        screen_w, screen_h = get_backend().screen.primary_size()
        self.move(max(0, (screen_w - self.width()) // 2), max(0, (screen_h - self.height()) // 2))

    def _save_window_geometry(self) -> None:
        """把窗口位置尺寸写回配置。

        原生窗口注意点：``move()`` 移动的是**含边框**的整体
        （frameGeometry），而 ``geometry()`` 是客户区，两者在
        Windows 上差一个边框宽度。位置必须存 frameGeometry，
        否则每次保存/恢复都会把窗口向右下"漂移"几像素。
        尺寸仍存客户区（geometry），与恢复时的 resize() 语义一致。
        """
        if self.isMinimized():
            return
        frame = self.frameGeometry()
        geo = self.geometry()
        self.config.set("window.x", int(frame.x()))
        self.config.set("window.y", int(frame.y()))
        self.config.set("window.width", int(geo.width()))
        self.config.set("window.height", int(geo.height()))
        self.config.save()

    def closeEvent(self, event) -> None:  # noqa: N802
        """关闭前：停止录制/回放、保存窗口位置、提示未落盘的修改。"""
        if self.state in (State.RECORDING, State.RECORD_PAUSED):
            self.stop_recording()
        if self.state in (State.REPLAYING, State.PAUSED):
            self.stop_replay()
        if self.is_dirty and self._current_events():
            box = QMessageBox(self)
            box.setWindowTitle("退出 宏匠")
            box.setIcon(QMessageBox.Question)
            box.setText("当前有未保存的修改，是否保存后退出？")
            save_btn = box.addButton("保存并退出", QMessageBox.AcceptRole)
            discard_btn = box.addButton("直接退出", QMessageBox.DestructiveRole)
            box.addButton("取消", QMessageBox.RejectRole)
            box.setDefaultButton(save_btn)
            box.exec()
            clicked = box.clickedButton()
            if clicked is save_btn:
                saved = (self._save_to_path(self._current_script, silent=True)
                         if self._current_script is not None
                         else self.save_script(silent=True))
                if saved is None:
                    # 保存失败或用户在命名弹窗里取消：留在程序里，不丢数据
                    event.ignore()
                    return
            elif clicked is not discard_btn:
                event.ignore()
                return
        # 按键映射收尾：先摘掉钩子里的映射回调，再停执行线程——把还按着的
        # 鼠标键松开，别让用户"鼠标卡住"。
        try:
            self.hotkeys.set_key_map(None, None)
            self._keymap_timer.stop()
            self.key_mapper.clear()
            self.key_mapper.runner.stop(timeout=1.0)
        except Exception:  # pragma: no cover - 收尾失败不该阻止退出
            log.debug("关闭按键映射失败", exc_info=True)
        try:
            self.hotkeys.stop()
        except Exception:  # pragma: no cover
            pass
        self._save_window_geometry()
        super().closeEvent(event)

    # ==================================================================
    # 错误提示
    # ==================================================================
    def _on_error(self, message: str) -> None:
        """统一错误出口：写日志 + 状态栏 + 弹窗。"""
        log.error(message)
        self._set_message(f"错误：{message}")
        QMessageBox.warning(self, "MacroSmith 提示", message)


def _safe_filename(name: str) -> str:
    """把脚本名转成安全的文件名（去掉 Windows 非法字符）。"""
    invalid = '<>:"/\\|?*'
    cleaned = "".join("_" if ch in invalid else ch for ch in name).strip(" .")
    return cleaned or "未命名脚本"
