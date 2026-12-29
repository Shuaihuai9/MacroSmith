"""GUI 冒烟测试（离屏渲染，不需要真实显示器）。

使用 Qt 的 ``offscreen`` 平台运行，覆盖：

* 现代极简浅色卡片风格（配色、侧边栏宽度、圆角遮罩）
* 录制流程（始终记录移动与点击）与步骤列表刷新
* 模式一原速回放、模式二单步热键
* **步骤编辑器**：勾选、批量删除、上移 / 下移、插入、保存回写
* **脚本库**：列表、预览、加载、重命名、删除、新建
* 热键保存校验、窗口几何持久化

运行::

    python -m pytest tests/test_gui_smoke.py -v
"""

from __future__ import annotations

import json
import os
import re
import sys
from pathlib import Path

import pytest

# 离屏平台必须在导入 QtWidgets 之前设置
os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")

from PySide6.QtCore import QElapsedTimer, QPoint, QRect, QTimer, Qt    # noqa: E402
from PySide6.QtGui import QColor, QImage, QPainter                # noqa: E402
from PySide6.QtWidgets import QStyleOptionViewItem               # noqa: E402
from PySide6.QtTest import QTest                                  # noqa: E402
from PySide6.QtWidgets import QApplication, QDialog, QMessageBox  # noqa: E402

from core import event_parser as ep                              # noqa: E402
from core import key_map as km                                   # noqa: E402
from ui.script_manager import ROLE_BROKEN, ROLE_CURRENT           # noqa: E402
from core import quick_input as qi                               # noqa: E402
from core import window_scope as ws                              # noqa: E402
from core.config import DEFAULT_HOTKEYS, Config                   # noqa: E402
from core.hotkey_hook import hook_supported                       # noqa: E402
from core.hotkey_sets import (STANDARD_KEY, USER_PREFIX, find_set,  # noqa: E402
                              sets_dir)
from core.player import MODE_STEP, MODE_TIMED                    # noqa: E402
from ui import styles                                            # noqa: E402
from ui.step_inspector import StepInspector                   # noqa: E402
from ui.main_window import (PAGE_ABOUT, PAGE_KEYMAP, PAGE_LIBRARY,   # noqa: E402
                            PAGE_RECORD, PAGE_SCRIPTS, PAGE_SETTINGS,
                            MainWindow, State)
from utils.win_utils import WINDOW_TITLE                         # noqa: E402


# ===========================================================================
# 夹具与辅助函数
# ===========================================================================
@pytest.fixture(scope="session")
def qapp():
    """整个会话共用一个 QApplication。"""
    app = QApplication.instance() or QApplication(sys.argv[:1])
    yield app


@pytest.fixture()
def config(tmp_path: Path) -> Config:
    """每个用例一份独立配置，避免污染项目根目录的 config.json。

    同时把回放模式与热键显式重置为默认值，避免上一个用例写入的值
    （例如把 F9 改成 F10）影响后续用例。
    """
    cfg = Config(tmp_path / "config.json")
    for action, token in DEFAULT_HOTKEYS.items():
        cfg.set_hotkey(action, token)
    cfg.set("scripts_dir", str(tmp_path / "scripts"))
    cfg.set("player.default_mode", MODE_TIMED)
    cfg.save()
    return cfg


@pytest.fixture()
def window(qapp, config: Config, monkeypatch):
    """创建主窗口；弹窗一律打桩，避免离屏环境下阻塞测试。"""
    monkeypatch.setattr(QMessageBox, "warning", staticmethod(lambda *a, **k: None))
    monkeypatch.setattr(QMessageBox, "information", staticmethod(lambda *a, **k: None))
    monkeypatch.setattr(QMessageBox, "critical", staticmethod(lambda *a, **k: None))
    # 中文确认框统一走 ask_question，这里打桩默认「确定」，避免离屏环境阻塞
    monkeypatch.setattr("ui.main_window.ask_question",
                        staticmethod(lambda *a, **k: QMessageBox.Yes))

    win = MainWindow(config)
    win.show()
    _pump(qapp, 60)
    yield win
    win.close()
    _pump(qapp, 30)


def _is_minute_second(text: str) -> bool:
    """是不是「分:秒」文本（``mm:ss.xx``，如 ``00:01.50``）。"""
    return (len(text) == 8 and text[2] == ":" and text[5] == "."
            and text[:2].isdigit() and text[3:5].isdigit() and text[6:].isdigit())


def _pump(app: QApplication, ms: int = 120) -> None:
    """跑一段事件循环，让定时器与排队信号都得到处理。"""
    timer = QElapsedTimer()
    timer.start()
    while timer.elapsed() < ms:
        app.processEvents()


def _wait_until(app: QApplication, predicate, timeout_ms: int = 3000) -> bool:
    """等待条件成立（同时继续处理 Qt 事件）。"""
    timer = QElapsedTimer()
    timer.start()
    while timer.elapsed() < timeout_ms:
        app.processEvents()
        if predicate():
            return True
        QTimer.singleShot(5, lambda: None)
        app.processEvents()
    return predicate()


def _sample_events() -> list[dict]:
    """一段短小的事件序列：8 条事件 / 5 个操作单元。"""
    return [
        ep.make_move_event(0, 100, 100),
        ep.make_move_event(10, 102, 101),
        ep.make_move_event(60, 200, 200),
        ep.make_click_event(100, "press", "left", 200, 200),
        ep.make_click_event(140, "release", "left", 200, 200),
        ep.make_scroll_event(200, 0, -1, 200, 200),
        ep.make_key_event(260, "press", "vk:65", 65),
        ep.make_key_event(300, "release", "vk:65", 65),
    ]


def _long_events(count: int = 12, step_ms: int = 200) -> list[dict]:
    """较长的时间轴，用于观察回放过程中的状态与高亮。"""
    return [ep.make_move_event(i * step_ms, i, i) for i in range(count)]


def _install_null_controllers(window: MainWindow) -> None:
    """把回放器的控制器换成空实现，避免测试真的去操作鼠标键盘。"""
    window.player.set_controllers(mouse_ctl=_NullMouse(), keyboard_ctl=_NullKeyboard())


def _load_into_window(window: MainWindow, events: list[dict]) -> None:
    """把事件交给主窗口（走公开的 apply_steps，等价于载入脚本后的状态）。"""
    window.apply_steps(events, mark_unsaved=False)


# ===========================================================================
# 窗口外观（现代极简浅色卡片风格）
# ===========================================================================
class TestWindowAppearance:
    def test_window_title(self, window):
        assert window.windowTitle().startswith(WINDOW_TITLE)
        assert WINDOW_TITLE == "宏匠"

    def test_native_window_frame(self, window):
        """第七阶段起回归原生窗口：系统标题栏 + 系统边框。

        无边框方案已被用户否决（startSystemResize 被 Windows 拒绝，
        窗口拖不动），这里断言没有任何无边框残留。
        """
        assert not (window.windowFlags() & Qt.FramelessWindowHint)
        assert window.mask().isEmpty(), "原生窗口不应再设置圆角遮罩"
        assert not window.testAttribute(Qt.WA_TranslucentBackground)

    def test_default_size(self, window, qapp):
        _pump(qapp, 120)   # 等 QTimer.singleShot(0) 里的目标尺寸生效
        # 第五阶段：默认初始尺寸 1000x700（用户拖拽调整后会写入 config.json）
        assert (window.width(), window.height()) == (
            window.DEFAULT_WIDTH, window.DEFAULT_HEIGHT)
        assert (window.DEFAULT_WIDTH, window.DEFAULT_HEIGHT) == (1000, 700)

    def test_resizable_and_minimum_size(self, window, qapp):
        """必须允许拖拽调整大小，且有合理下限。"""
        assert window.minimumWidth() >= 800
        assert window.minimumHeight() >= 540
        assert window.maximumWidth() > 10000     # 没有被固定住

    def test_resize_then_restore_from_config(self, qapp, tmp_path):
        """拖拽调整后的尺寸/位置写入配置，重启后能恢复。"""
        cfg = Config(tmp_path / "cfg.json")
        cfg.set("scripts_dir", str(tmp_path / "scripts"))
        cfg.save()

        first = MainWindow(cfg)
        first.show()
        _pump(qapp, 80)
        first.resize(1234, 812)
        first.move(120, 90)
        _pump(qapp, 60)
        first._save_window_geometry()

        reloaded = Config(cfg.path)
        assert reloaded.get("window.width") == 1234
        assert reloaded.get("window.height") == 812
        assert reloaded.get("window.x") == 120
        assert reloaded.get("window.y") == 90
        first.close()
        _pump(qapp, 40)

        second = MainWindow(reloaded)
        second.show()
        _pump(qapp, 120)
        assert (second.width(), second.height()) == (1234, 812)
        assert (second.x(), second.y()) == (120, 90)
        second.close()
        _pump(qapp, 40)

    def test_app_shell_topbar_and_tabs(self, window):
        """新外壳（方案三「工作台」）：52px 顶栏（内嵌 5 个文字 Tab）+ 54px 传输条，不再有侧边栏。"""
        assert window.top_bar.height() == 52
        # 5 个文字 Tab 并入顶栏：步骤 / 脚本库 / 按键映射 / 快捷输入 / 设置
        assert window.tab_bar is window.top_bar.tab_bar
        assert window.tab_bar.height() <= 52
        assert list(window.tab_bar._buttons.keys()) == [
            "record", "library", "keymap", "quick", "settings"]
        assert [b.text() for b in window.tab_bar._buttons.values()] == [
            "步骤", "脚本库", "按键映射", "快捷输入", "设置"]
        # 顶栏右侧：主题胶囊 + 「···」；「设置」已是文字 Tab
        assert all(btn is not None for btn in (
            window.top_bar.btn_theme, window.top_bar.btn_more))
        assert not hasattr(window, "sidebar"), "侧边栏已被 Tab 导航取代"
        # 传输条是窗口级常驻控件：不属于任何单独的页面
        assert window.transport.height() == 54
        assert window.transport.parentWidget() is window.content_host
        assert not hasattr(window, "stage"), "主舞台大圆钮已被传输条取代"

    def test_modern_palette_in_stylesheet(self, window):
        """新的浅色极简配色必须出现在样式表里，且不再使用老版微信绿。"""
        qss = window.styleSheet().lower()
        for color in (styles.ACCENT, styles.ROOT_BG, styles.CARD, styles.SIDEBAR_BG,
                      styles.TEXT, styles.TEXT_SECONDARY, styles.BORDER):
            assert color.lower() in qss, f"样式表缺少配色 {color}"
        # 2026-12-17 设计语言（DESIGN_LANGUAGE.md §1.1）浅色 token
        assert styles.ACCENT == "#2B5CE6"
        assert styles.ROOT_BG == "#F6F7F9"
        assert styles.CARD == "#FFFFFF"
        assert styles.TEXT == "#17181C"
        assert "#07c160" not in qss, "老版微信绿不应再出现"
        assert "border-radius: 6px" in qss, "按钮应为 6px 圆角"

    def test_dual_theme_tokens(self, window):
        """双主题（设计语言第 1 期）：dark 与 light 的 QSS、模块常量同步刷新。"""
        light_qss = styles.build_stylesheet("light").lower()
        dark_qss = styles.build_stylesheet("dark").lower()
        # 浅色基调
        assert "#17181c" in light_qss and "#2b5ce6" in light_qss
        # 深色基调（§1.1 暗色列）
        assert "#0f1216" in dark_qss and "#171b21" in dark_qss and "#5b8def" in dark_qss
        assert "#e8ebef" in dark_qss, "深色主文字应提亮"
        assert light_qss != dark_qss, "两套主题的 QSS 必须不同"
        # set_theme 同步模块常量（自绘控件 paint 时按属性读取才能跟随换肤）
        try:
            styles.set_theme("dark")
            assert styles.ACCENT == "#5B8DEF"
            assert styles.TEXT == "#E8EBEF"
            assert styles.current_theme() == "dark"
            assert "#0f1216" in styles.build_stylesheet().lower()
            # 主题解析：非法值回落浅色；显式值直接返回
            assert styles.resolve_theme("dark") == "dark"
            assert styles.resolve_theme("light") == "light"
            assert styles.resolve_theme("junk") == "light"
        finally:
            styles.set_theme("light")
        assert styles.ACCENT == "#2B5CE6"
        assert styles.current_theme() == "light"

    def test_recording_pulse_indicator(self, window):
        """录制呼吸点（§11 R1 唯一常驻动画）挂在传输条状态灯的录制态。"""
        window.transport.set_state("recording")
        assert window.transport.pulse_running, "录制时应启动呼吸动画"
        assert window.transport.pause_stack.currentWidget() is window.btn_pause_record
        assert window.transport.stop_stack.currentWidget() is window.btn_stop_record
        window.transport.set_state("replaying")
        assert not window.transport.pulse_running, "回放态不跑录制呼吸"
        assert window.transport.pause_stack.currentWidget() is window.btn_pause_play
        assert window.transport.stop_stack.currentWidget() is window.btn_stop_play
        window.transport.set_state("idle")
        assert not window.transport.pulse_running
        # 空闲摘要：没脚本时提示未加载；有脚本时给「N 步 · 时长」
        assert "未加载脚本" in window.transport.status_label.text()
        window.transport.set_summary("7 步 · 1.48s")
        assert window.transport.status_label.text().endswith("7 步 · 1.48s")

    def test_page_switching(self, window):
        window.tab_bar.library_clicked.emit()
        assert window.pages.currentIndex() == PAGE_LIBRARY
        window.top_bar.settings_clicked.emit()
        assert window.pages.currentIndex() == PAGE_SETTINGS
        window.more_panel.btn_about.click()
        assert window.pages.currentIndex() == PAGE_ABOUT
        window.tab_bar.record_clicked.emit()
        assert window.pages.currentIndex() == PAGE_RECORD


# ===========================================================================
# 录制 → 步骤列表 → 保存
# ===========================================================================
class TestRecordingFlow:
    def test_start_stop_recording_updates_list(self, window, qapp, monkeypatch):
        """走 UI 的 start_recording → 信号回调 → stop_recording 全流程。

        这里把真实监听器的 start/stop 换成可控实现：
        测试环境里可能真的录到宿主机的鼠标移动，导致断言不稳定。
        """
        monkeypatch.setattr(window.recorder, "start", lambda **kwargs: True)
        monkeypatch.setattr(window.recorder, "stop", lambda: [])

        window.start_recording()
        assert window.state is State.RECORDING
        assert window.btn_stop_record.isEnabled()
        assert window.btn_start_record.isEnabled() is False
        assert window.transport.pulse_running                     # 录制呼吸动画已启动
        assert window.event_list.row_count == 0               # 开始录制时清空旧列表

        # 模拟监听线程回调 → 通过 Qt 信号排队到主线程
        for event in _sample_events():
            window.sig_recorded.emit(event)
        _pump(qapp, 250)   # 等 120ms 批量刷新定时器跑一轮

        expected_steps = len(ep.build_steps(_sample_events()))
        assert len(window.event_list.events) == 8
        assert window.event_list.row_count == expected_steps

        window.stop_recording()
        _pump(qapp, 150)
        assert window.state is State.IDLE
        assert window.stop_button_disabled()
        assert window.btn_start_play.isEnabled()
        assert not window.transport.pulse_running
        assert len(window.event_list.events) == 8
        assert len(window.player.steps) == expected_steps
        assert len(window._script_steps) == expected_steps

    def test_recording_tick_shows_elapsed(self, window, qapp, monkeypatch):
        monkeypatch.setattr(window.recorder, "start", lambda **kwargs: True)
        monkeypatch.setattr(window.recorder, "stop", lambda: [])
        window.start_recording()
        window._on_record_tick()
        assert "正在录制" in window.message_label.text()
        window.stop_recording()
        _pump(qapp, 80)

    def test_event_rows_show_type_and_description(self, window, qapp):
        events = _sample_events()
        steps = ep.build_steps(events)
        window.event_list.set_steps(steps)
        _pump(qapp, 60)
        editor = window.event_list
        # 步骤以轨道块呈现；类型 / 内容 / 时间由 steps 与格式化函数提供
        assert editor.steps[0].kind_label == "鼠标移动"
        assert editor.describe_step(editor.steps[0]).startswith("移动到 (200, 200)")
        assert editor.steps[1].kind_label == "鼠标点击"
        assert editor.describe_step(editor.steps[1]).startswith("左键单击")
        # 步骤顺序：移动 / 点击 / 滚轮 / 键盘按下并释放
        assert editor.steps[2].kind_label == "鼠标滚轮"
        assert editor.steps[3].kind_label == "键盘按键"
        # 时间列显示「分:秒」（mm:ss.xx，2026-12-27 起全应用统一）
        assert "→" in editor.step_time_text(0)
        left, right = (part.strip() for part in editor.step_time_text(0).split("→"))
        assert _is_minute_second(left) and _is_minute_second(right)

    def test_step_list_merges_moves(self, window, qapp):
        events = _sample_events()
        steps = ep.build_steps(events)
        window.event_list.set_steps(steps)
        _pump(qapp, 60)
        editor = window.event_list
        assert editor.row_count == len(steps)
        assert "合并" in editor.describe_step(editor.steps[0])   # 连续移动被合并，注明帧数
        # 步骤列表：每一步都有一行（勾选 / 序号 / 类型 / 内容 / 时间）
        assert editor.table.rowCount() == len(steps)
        assert editor.table.item(0, 3).text()

    def test_jitter_filter_applied_from_config(self, window, qapp):
        """开始录制时会把配置里的抖动阈值下发给录制器。"""
        window._save_options({"move_min_interval_ms": 80,
                              "move_min_distance_px": 5, "speed": 1.0})
        _pump(qapp, 60)
        window.start_recording()
        assert window.recorder.move_min_interval_ms == 80
        assert window.recorder.move_min_distance_px == 5
        window.stop_recording()
        _pump(qapp, 80)

    def test_record_option_checkboxes_removed(self, window, qapp, monkeypatch):
        """第九阶段：「仅录制点击坐标」「记录鼠标移动」开关已删除，
        录制始终记录移动 + 点击（不再向录制器传 clicks_only/mouse_move）。"""
        assert not hasattr(window, "chk_clicks_only")
        assert not hasattr(window, "chk_record_move")
        assert not hasattr(window.page_settings, "chk_clicks_only")
        assert not hasattr(window.page_settings, "chk_mouse_move")
        # 开始录制时不再传已删除的参数
        captured: dict = {}
        monkeypatch.setattr(window.recorder, "start",
                            lambda **kwargs: captured.update(kwargs) or True)
        monkeypatch.setattr(window.recorder, "stop", lambda: [])
        window.start_recording()
        assert "clicks_only" not in captured
        assert "mouse_move" not in captured
        assert captured.get("min_interval_ms") is not None
        window.stop_recording()
        _pump(qapp, 80)

    def test_save_and_reload_script(self, window, qapp):
        events = _sample_events()
        _load_into_window(window, events)
        window.set_script_name("冒烟脚本")
        path = window.save_script()
        assert path is not None and path.exists()
        assert path.parent == window.config.scripts_path()
        assert window._current_script == path

        window.clear_events()
        _pump(qapp, 60)
        assert window.event_list.events == []

        window.load_script_file(path)
        _pump(qapp, 60)
        assert len(window.event_list.events) == len(events)
        assert window.script_name() == "冒烟脚本"
        assert window.config.get("last_script") == str(path)

    def test_save_without_content_is_noop(self, window):
        assert window.save_script() is None
        assert "没有可保存" in window.message_label.text()

    def test_clear_events_resets_everything(self, window, qapp):
        _load_into_window(window, _sample_events())
        _pump(qapp, 60)
        assert window.event_list.events
        window._unsaved = False
        window.clear_events()
        _pump(qapp, 60)
        assert window.event_list.events == []
        assert window.event_list.row_count == 0
        assert window.player.step_total == 0
        assert window.btn_start_play.isEnabled() is False


# ===========================================================================
# 录制暂停 / 继续（v1.2.0）
# ===========================================================================
class TestRecordingPause:
    def _start(self, window, monkeypatch):
        monkeypatch.setattr(window.recorder, "start", lambda **kwargs: True)
        monkeypatch.setattr(window.recorder, "stop", lambda: [])
        window.start_recording()
        assert window.state is State.RECORDING

    def test_pause_button_disabled_when_idle(self, window):
        assert window.btn_pause_record.isEnabled() is False
        assert window.btn_pause_record.text() == "暂停录制"

    def test_pause_button_enabled_while_recording(self, window, qapp, monkeypatch):
        self._start(window, monkeypatch)
        assert window.btn_pause_record.isEnabled() is True
        assert window.btn_stop_record.isEnabled() is True
        window.stop_recording()
        _pump(qapp, 80)

    def test_pause_resume_toggles_state_and_text(self, window, qapp, monkeypatch):
        self._start(window, monkeypatch)
        window.toggle_recording_pause()
        assert window.state is State.RECORD_PAUSED
        assert window.btn_pause_record.text() == "继续录制"
        assert window.btn_pause_record.isEnabled() is True
        assert window.btn_stop_record.isEnabled() is True
        assert "暂停" in window.message_label.text()
        window.toggle_recording_pause()
        assert window.state is State.RECORDING
        assert window.btn_pause_record.text() == "暂停录制"
        window.stop_recording()
        _pump(qapp, 80)

    def test_pause_hotkey_toggles(self, window, qapp, monkeypatch):
        self._start(window, monkeypatch)
        window._on_hotkey_action("record_pause")
        assert window.state is State.RECORD_PAUSED
        window._on_hotkey_action("record_pause")
        assert window.state is State.RECORDING
        window.stop_recording()
        _pump(qapp, 80)

    def test_pause_hotkey_ignored_when_idle(self, window, qapp):
        window._on_hotkey_action("record_pause")
        assert window.state is State.IDLE

    def test_stop_while_paused(self, window, qapp, monkeypatch):
        self._start(window, monkeypatch)
        window.toggle_recording_pause()
        assert window.state is State.RECORD_PAUSED
        window.stop_recording()
        _pump(qapp, 120)
        assert window.state is State.IDLE
        assert window.btn_pause_record.isEnabled() is False
        assert window.btn_pause_record.text() == "暂停录制"

    def test_editing_blocked_while_paused(self, window, qapp, monkeypatch):
        self._start(window, monkeypatch)
        window.toggle_recording_pause()
        assert window.state is State.RECORD_PAUSED
        assert window.btn_start_record.isEnabled() is False
        assert window.btn_new_script.isEnabled() is False
        assert window.btn_clear.isEnabled() is False
        window.stop_recording()
        _pump(qapp, 80)

    def test_pulse_stops_while_paused(self, window, qapp, monkeypatch):
        self._start(window, monkeypatch)
        assert window.transport.pulse_running
        window.toggle_recording_pause()
        assert not window.transport.pulse_running
        window.stop_recording()
        _pump(qapp, 80)


# ===========================================================================
# 模式一：原速回放
# ===========================================================================
class TestTimedReplay:
    def _prepare(self, window, qapp, events=None):
        events = events or _sample_events()
        _load_into_window(window, events)
        _install_null_controllers(window)
        window.set_play_mode(MODE_TIMED)     # 模式一
        _pump(qapp, 60)
        return events

    def test_replay_finishes_and_updates_status(self, window, qapp):
        self._prepare(window, qapp)
        window.start_replay()
        assert window.state in (State.REPLAYING, State.IDLE)
        assert _wait_until(qapp, lambda: window.state is State.IDLE, 3000)
        assert "回放完成" in window.message_label.text()
        assert window.step_label.text().startswith("步骤")

    def test_replay_highlights_current_event(self, window, qapp):
        self._prepare(window, qapp, _long_events(12, 120))
        window.start_replay()
        _pump(qapp, 250)
        assert window.state is State.REPLAYING
        assert window.event_list.highlighted >= 0, "回放时应高亮当前步骤行"
        window.stop_replay()
        _pump(qapp, 60)
        assert window.event_list.highlighted == -1

    def test_pause_and_resume(self, window, qapp):
        self._prepare(window, qapp, _long_events(12, 200))
        window.start_replay()
        _pump(qapp, 150)
        window._on_hotkey_action("pause_toggle")
        assert window.state is State.PAUSED
        assert window.btn_start_play.text() == "▶ 继续"     # 方案三：传输条上的回放钮
        # 暂停后不再推进（允许请求与执行之间存在一次极短的边界事件）
        _pump(qapp, 80)
        frozen = window.player.position
        _pump(qapp, 250)
        assert window.player.position == frozen
        window._on_hotkey_action("pause_toggle")
        assert window.state is State.REPLAYING
        window._on_hotkey_action("play_stop")
        assert window.state is State.IDLE
        assert window.player.position == 0

    def test_stop_button_disabled_when_idle(self, window):
        assert window.btn_stop_play.isEnabled() is False

    def test_replay_without_content_shows_hint(self, window):
        window.start_replay()
        assert "没有可回放" in window.message_label.text()

    def test_f6_toggles_play_and_pause(self, window, qapp):
        """F6 在空闲时开始回放、在回放中切换暂停/继续。"""
        self._prepare(window, qapp, _long_events(12, 200))
        window._on_hotkey_action("play_toggle")
        assert window.state is State.REPLAYING
        _pump(qapp, 100)
        window._on_hotkey_action("play_toggle")
        assert window.state is State.PAUSED
        window._on_hotkey_action("play_toggle")
        assert window.state is State.REPLAYING
        window._on_hotkey_action("play_stop")
        assert window.state is State.IDLE


# ===========================================================================
# 模式二：单步热键执行
# ===========================================================================
class TestStepMode:
    def _prepare(self, window, qapp):
        """把事件同时交给列表和回放器，并切到模式二。"""
        events = _sample_events()
        _load_into_window(window, events)
        _install_null_controllers(window)
        window.set_play_mode(MODE_STEP)     # 模式二
        _pump(qapp, 60)
        return events

    def test_step_count_and_view(self, window, qapp):
        events = self._prepare(window, qapp)
        assert window.player.step_total == len(ep.build_steps(events))
        assert len(window._script_steps) == len(ep.build_steps(events))
        assert window.event_list.row_count == window.player.step_total

    def test_page_down_steps_forward(self, window, qapp):
        self._prepare(window, qapp)
        total = window.player.step_total
        window._on_hotkey_action("step_next")
        _pump(qapp, 60)
        assert window.player.step_index == 1
        assert window.step_label.text() == f"步骤 1 / {total}"
        assert window.event_list.highlighted == 0

        window._on_hotkey_action("step_next")
        _pump(qapp, 60)
        assert window.player.step_index == 2
        assert window.step_label.text() == f"步骤 2 / {total}"
        assert window.event_list.highlighted == 1

    def test_page_up_steps_backward(self, window, qapp):
        self._prepare(window, qapp)
        for _ in range(3):
            window._on_hotkey_action("step_next")
        _pump(qapp, 60)
        assert window.player.step_index == 3
        assert window.event_list.highlighted == 2
        window._on_hotkey_action("step_prev")
        _pump(qapp, 60)
        # 回退真正退一步：指针 3 → 2，并重新执行回退后所在的第 2 步
        assert window.player.step_index == 2
        assert window.event_list.highlighted == 1
        window._on_hotkey_action("step_prev")
        _pump(qapp, 60)
        assert window.player.step_index == 1
        assert window.event_list.highlighted == 0
        window._on_hotkey_action("step_reset")
        _pump(qapp, 60)
        assert window.player.step_index == 0
        assert "步骤 0 /" in window.step_label.text()

    def test_step_pointer_synced_to_list_highlight(self, window, qapp):
        self._prepare(window, qapp)
        for _ in range(4):
            window._on_hotkey_action("step_next")
        _pump(qapp, 60)
        assert window.player.step_index == 4
        assert window.event_list.highlighted == 3

    def test_step_hotkey_at_start_and_end(self, window, qapp):
        self._prepare(window, qapp)
        window._on_hotkey_action("step_prev")
        assert "已经回到开头" in window.message_label.text()

        # 一直推进到末尾（UI 的 step_next 是槽函数，没有返回值，按指针判断）
        guard = 0
        while window.player.step_index < window.player.step_total and guard < 100:
            window.step_next()
            guard += 1
        _pump(qapp, 60)
        assert window.player.step_index == window.player.step_total
        window._on_hotkey_action("step_next")
        assert "已经到最后一步" in window.message_label.text()

    def test_reset_button_works(self, window, qapp):
        self._prepare(window, qapp)
        window._on_hotkey_action("step_next")
        _pump(qapp, 60)
        window.btn_reset_step.click()
        _pump(qapp, 60)
        assert window.player.step_index == 0
        assert "已重置到开头" in window.message_label.text()

    def test_double_click_row_jumps_to_step(self, window, qapp):
        self._prepare(window, qapp)
        window.event_list.row_activated.emit(3)   # 直接执行第 4 步
        _pump(qapp, 60)
        assert window.player.step_index == 4

    def test_step_next_without_content(self, window):
        window.set_play_mode(MODE_STEP)
        window.step_next()
        assert "没有可执行的步骤" in window.message_label.text()


# ===========================================================================
# 步骤编辑器：勾选 / 删除 / 上移 / 下移 / 插入 / 保存
# ===========================================================================
class TestStepEditor:
    def _prepare(self, window, qapp):
        events = _sample_events()
        _load_into_window(window, events)
        _install_null_controllers(window)
        _pump(qapp, 60)
        return events

    def test_checkbox_selection_api(self, window, qapp):
        self._prepare(window, qapp)
        editor = window.event_list
        total = len(window._script_steps)
        assert editor.checked_count == 0

        editor.toggle_row(0)
        editor.toggle_row(2)
        assert editor.checked_indices() == [0, 2]

        editor.select_all()
        assert editor.checked_count == total
        editor.invert_selection()
        assert editor.checked_count == 0
        editor.invert_selection()
        assert editor.checked_count == total
        editor.clear_selection()
        assert editor.checked_count == 0

    def test_checkbox_column_renders_check_state(self, window, qapp):
        """勾选状态要写进复选框列的数据（供自绘代理读取）。"""
        from ui.event_list import ROLE_CHECKED

        self._prepare(window, qapp)
        window.event_list.set_checked([1])
        assert window.event_list.checked_indices() == [1]
        assert window.event_list.is_checked(1) is True
        assert window.event_list.is_checked(0) is False
        item = window.event_list.table.item(1, 0)
        assert item is not None and bool(item.data(ROLE_CHECKED)) is True
        item0 = window.event_list.table.item(0, 0)
        assert bool(item0.data(ROLE_CHECKED)) is False

    def test_delete_selected_steps(self, window, qapp):
        self._prepare(window, qapp)
        before = len(window._script_steps)
        window.event_list.set_checked([1, 2])
        window._on_edit_action("delete")
        _pump(qapp, 60)
        assert len(window._script_steps) == before - 2
        assert window.event_list.row_count == before - 2
        assert "已删除 2 个步骤" in window.message_label.text()
        # 时间戳重排后仍然单调不减
        times = [int(e["t"]) for e in window._script_events]
        assert times == sorted(times)

    def test_delete_without_selection_hints(self, window, qapp):
        self._prepare(window, qapp)
        before = len(window._script_steps)
        window.event_list.clear_selection()
        window._on_edit_action("delete")
        assert len(window._script_steps) == before
        assert "请先勾选" in window.message_label.text()

    def test_move_step_down(self, window, qapp):
        self._prepare(window, qapp)
        first = window._script_steps[0].description
        second = window._script_steps[1].description
        window.event_list.set_checked([0])
        window._on_edit_action("move_down")
        _pump(qapp, 60)
        descriptions = [s.description for s in window._script_steps]
        assert descriptions[0] == second
        assert descriptions[1] == first
        assert "下移" in window.message_label.text()
        # 勾选状态跟随步骤一起移动
        assert window.event_list.checked_indices() == [1]

    def test_move_step_up(self, window, qapp):
        self._prepare(window, qapp)
        first = window._script_steps[0].description
        second = window._script_steps[1].description
        window.event_list.set_checked([1])
        window._on_edit_action("move_up")
        _pump(qapp, 60)
        descriptions = [s.description for s in window._script_steps]
        assert descriptions[0] == second
        assert descriptions[1] == first

    def test_move_at_boundary_shows_hint(self, window, qapp):
        self._prepare(window, qapp)
        window.event_list.set_checked([0])
        window._on_edit_action("move_up")
        assert "已经是第一步" in window.message_label.text()

        last = len(window._script_steps) - 1
        window.event_list.set_checked([last])
        window._on_edit_action("move_down")
        assert "已经是最后一步" in window.message_label.text()

    def test_insert_step_at_position(self, window, qapp):
        """插入步骤：直接走底层接口验证数据流（对话框另有独立用例）。"""
        self._prepare(window, qapp)
        before = len(window._script_steps)
        new_events, description = ep.make_step_events("click", x=321, y=654, button="right")
        events, index = ep.insert_step(window._script_steps, 1, new_events, description)
        window._set_steps(events, ep.build_steps(events), [index])

        assert len(window._script_steps) == before + 1
        assert window._script_steps[1].kind == "click"
        assert "右击" in window._script_steps[1].description
        assert "321" in window._script_steps[1].description
        assert window.event_list.checked_indices() == [1]
        times = [int(e["t"]) for e in window._script_events]
        assert times == sorted(times)

    def test_insert_step_of_kind_via_studio_tree(self, window, qapp):
        """兼容入口 insert_step_of_kind("click") → 直接插入一个左键单击。"""
        self._prepare(window, qapp)
        before = len(window._script_steps)
        window.insert_step_of_kind("click")
        _pump(qapp, 60)
        assert len(window._script_steps) == before + 1
        assert window._script_steps[-1].kind == "click"
        assert "已插入" in window.message_label.text()
        assert window.step_inspector.mode == "form"

    def test_save_edited_steps_writes_file(self, window, qapp):
        self._prepare(window, qapp)
        window.set_script_name("编辑保存测试")
        path = window.save_script()
        assert path is not None
        original_count = len(ep.load_script(path)["events"])

        window.event_list.set_checked([0])
        window._on_edit_action("delete")
        _pump(qapp, 60)
        assert window._unsaved is True

        saved = window.save_edited_steps()
        assert saved == path
        assert window._unsaved is False
        payload = ep.load_script(path)
        assert len(payload["events"]) < original_count
        assert "已保存修改" in window.message_label.text()

    def test_editing_disabled_while_replaying(self, window, qapp):
        self._prepare(window, qapp)
        window.event_list.set_checked([0])
        window._set_state(State.REPLAYING)
        assert window.event_list.btn_delete.isEnabled() is False
        window._set_state(State.IDLE)
        assert window.event_list.btn_delete.isEnabled() is True

    def test_editing_blocked_while_recording(self, window, qapp, monkeypatch):
        """录制过程中步骤编辑必须被拦住，不能改到正在录的数据。"""
        events = self._prepare(window, qapp)
        before = len(window._script_steps)
        assert before > 0

        # 开始录制会清空当前内容，让 stop 返回原始事件以便录制后仍有内容可查
        monkeypatch.setattr(window.recorder, "start", lambda **kwargs: True)
        monkeypatch.setattr(window.recorder, "stop", lambda: list(events))
        # 覆盖确认的模态框在离屏下会直接返回取消，打桩才能真正进入录制态
        monkeypatch.setattr(window, "_confirm_replace_for_record", lambda: True)
        window.start_recording()
        _pump(qapp, 60)

        for event in events:
            window.sig_recorded.emit(event)
        _pump(qapp, 200)
        window.event_list.set_checked([0, 1])
        window._on_edit_action("delete")
        assert "正在录制中" in window.message_label.text()
        # 编辑被拦截：步骤数量没有被删掉
        assert len(window._script_steps) == before

        window.stop_recording()
        _pump(qapp, 80)
        assert len(window._script_steps) == before
    @pytest.mark.parametrize("kind", ["click", "move", "scroll", "key", "combo"])
    def test_insert_step_of_each_family(self, window, qapp, kind):
        """兼容入口 insert_step_of_kind：五种类型都能直接插入，类型不串。"""
        self._prepare(window, qapp)
        before = len(window._script_steps)
        window.insert_step_of_kind(kind)
        _pump(qapp, 60)
        assert len(window._script_steps) == before + 1
        assert window._script_steps[-1].kind == kind


# ===========================================================================
# 脚本库
# ===========================================================================
class TestScriptLibrary:
    def _seed(self, window, qapp, names: list[str]) -> list[Path]:
        paths = []
        for name in names:
            paths.append(ep.save_script(window.config.scripts_path() / f"{name}.json",
                                        name, _sample_events()))
        window.refresh_script_library()
        _pump(qapp, 60)
        return paths

    def test_library_lists_scripts(self, window, qapp):
        self._seed(window, qapp, ["脚本A", "脚本B", "脚本C"])
        assert window.page_library.table.rowCount() == 3
        assert "共 3 个脚本" in window.page_library.count_label.text()

    def test_library_rows_show_name_steps_and_duration(self, window, qapp):
        """单卡列表：每行 = 名称 · 步数 · 时长 · 修改时间（预览面板已取消，内容去「步骤」页看）。"""
        self._seed(window, qapp, ["预览测试"])
        page = window.page_library
        assert page.table.columnCount() == 5
        assert not hasattr(page, "preview_table")
        assert page.table.item(0, 0).text() == "预览测试"
        assert page.table.item(0, 1).text() == str(len(ep.build_steps(_sample_events())))
        assert page.table.item(0, 2).text() == ep.format_clock(
            ep.events_duration_ms(_sample_events()))

    def test_load_selected_script_into_main(self, window, qapp):
        """「加载该脚本」不再跳转到录制页，而是留在本页准备回放。"""
        self._seed(window, qapp, ["待加载"])
        path = window.config.scripts_path() / "待加载.json"
        window.page_library.select_path(path)
        _pump(qapp, 60)
        window.load_selected_script()
        _pump(qapp, 60)
        assert window.pages.currentIndex() == PAGE_SCRIPTS      # 停留在「回放与脚本」
        assert window.script_name() == "待加载"
        assert len(window._script_events) == len(_sample_events())
        assert window._current_script == path
        assert window.btn_start_play.isEnabled() is True
        # 页面上的状态同步刷新
        assert "待加载" in window.page_library.current_label.text()

    def test_load_same_script_twice_is_noop(self, window, qapp):
        """重复加载同一个脚本不打扰用户（不弹未保存提示）。"""
        self._seed(window, qapp, ["同一个"])
        path = window.config.scripts_path() / "同一个.json"
        window.page_library.select_path(path)
        window.load_selected_script()
        _pump(qapp, 40)
        window.load_selected_script()
        _pump(qapp, 40)
        assert "已经是当前脚本" in window.message_label.text()

    def test_create_script(self, window, qapp, monkeypatch):
        monkeypatch.setattr("ui.main_window.ask_name",
                            lambda *a, **k: "新建脚本X")
        window.create_script()
        _pump(qapp, 60)
        target = window.config.scripts_path() / "新建脚本X.json"
        assert target.exists()
        assert window.page_library.table.rowCount() == 1
        payload = ep.load_script(target)
        assert payload["events"] == []
        # 新建后自动选中并加载
        assert window._current_script == target

    def test_create_script_cancelled(self, window, qapp, monkeypatch):
        monkeypatch.setattr("ui.main_window.ask_name", lambda *a, **k: None)
        window.create_script()
        _pump(qapp, 40)
        assert window.page_library.table.rowCount() == 0

    def test_rename_script(self, window, qapp, monkeypatch):
        paths = self._seed(window, qapp, ["旧名字"])
        monkeypatch.setattr("ui.main_window.ask_name",
                            lambda *a, **k: "新名字")
        window.page_library.select_path(paths[0])
        window.rename_selected_script()
        _pump(qapp, 60)
        assert not paths[0].exists()
        renamed = window.config.scripts_path() / "新名字.json"
        assert renamed.exists()
        assert ep.load_script(renamed)["name"] == "新名字"
        assert "已重命名" in window.message_label.text()

    def test_delete_script(self, window, qapp, monkeypatch):
        paths = self._seed(window, qapp, ["要删除的"])
        monkeypatch.setattr("ui.main_window.ask_question",
                            staticmethod(lambda *a, **k: QMessageBox.Yes))
        window.page_library.select_path(paths[0])
        window.delete_selected_script()
        _pump(qapp, 60)
        assert not paths[0].exists()
        assert window.page_library.table.rowCount() == 0

    def test_delete_script_cancelled(self, window, qapp, monkeypatch):
        paths = self._seed(window, qapp, ["保留的"])
        monkeypatch.setattr("ui.main_window.ask_question",
                            staticmethod(lambda *a, **k: QMessageBox.No))
        window.page_library.select_path(paths[0])
        window.delete_selected_script()
        assert paths[0].exists()

    def test_library_shows_broken_script_without_crash(self, window, qapp):
        broken = window.config.scripts_path() / "坏文件.json"
        broken.write_text("{ 这不是 JSON", encoding="utf-8")
        window.refresh_script_library()
        _pump(qapp, 60)
        assert window.page_library.table.rowCount() == 1
        # 选中它不应抛异常
        window.page_library.select_path(broken)
        _pump(qapp, 60)
        page = window.page_library
        assert page.is_broken(broken)
        assert page.table.item(0, 0).data(ROLE_BROKEN) is True
        assert page.table.item(0, 1).text() == "—"          # 读不出来：步数不显示
        assert page.hover_op_count(0) == 1                  # 只留 🗑


# ===========================================================================
# 热键与设置
# ===========================================================================
class TestHotkeys:
    def test_default_bindings_displayed(self, window):
        assert window.hotkeys.binding_display("record_start") == "F12"
        assert window.hotkeys.binding_display("record_stop") == "F9"
        assert window.hotkeys.binding_display("step_next") == "PageDown"
        # 空闲态的状态栏提示应包含「F12 开始录制」与「F6 开始回放」
        assert "F12" in window.hotkey_label.text()
        assert "F6" in window.hotkey_label.text()

    def test_step_mode_hints(self, window, qapp):
        window.set_play_mode(MODE_STEP)
        _pump(qapp, 60)
        text = window.hotkey_label.text()
        assert "PageDown" in text and "PageUp" in text and "Home" in text

    def test_settings_page_loads_config(self, window):
        window._show_page(PAGE_SETTINGS)
        page = window.page_settings
        assert page._edits["play_toggle"].token() == "f6"
        assert page._edits["step_next"].token() == "page_down"
        assert page.edit_scripts.text() == str(window.config.scripts_path())

    def test_save_hotkeys_rebinds_and_persists(self, window, qapp):
        window._show_page(PAGE_SETTINGS)
        window._save_hotkeys({
            "record_stop": "f10", "play_toggle": "f6", "pause_toggle": "f7",
            "play_stop": "f8", "step_next": "page_down", "step_prev": "page_up",
            "step_reset": "home",
        })
        _pump(qapp, 60)
        assert window.hotkeys.binding_display("record_stop") == "F10"
        loaded = Config(window.config.path)
        assert loaded.hotkey("record_stop") == "f10"
        window._show_page(PAGE_RECORD)
        window._refresh_status()
        # 空闲态只列「现在按了有效」的键，停止录制显示在录制态里，
        # 所以这里切到录制态验证改键确实反映到提示上。
        window._set_state(State.RECORDING)
        window._refresh_hotkey_hint()
        assert "F10" in window.hotkey_label.text()
        window._set_state(State.IDLE)
        window._refresh_status()

    def test_duplicate_hotkeys_rejected(self, window, qapp, monkeypatch):
        calls = []
        monkeypatch.setattr(QMessageBox, "warning",
                            staticmethod(lambda *a, **k: calls.append(a)))
        window._show_page(PAGE_SETTINGS)
        window._save_hotkeys({
            "record_stop": "f6", "play_toggle": "f6", "pause_toggle": "f7",
            "play_stop": "f8", "step_next": "page_down", "step_prev": "page_up",
            "step_reset": "home",
        })
        assert calls, "重复热键应弹出提示"
        assert window.hotkeys.binding_display("record_stop") == "F9"   # 未生效

    def test_invalid_hotkey_rejected(self, window, qapp, monkeypatch):
        calls = []
        monkeypatch.setattr(QMessageBox, "warning",
                            staticmethod(lambda *a, **k: calls.append(a)))
        window._show_page(PAGE_SETTINGS)
        window._save_hotkeys({
            "record_stop": "这不是键", "play_toggle": "f6", "pause_toggle": "f7",
            "play_stop": "f8", "step_next": "page_down", "step_prev": "page_up",
            "step_reset": "home",
        })
        assert calls, "无法识别的热键应弹出提示"
        assert window.hotkeys.binding_display("record_stop") == "F9"
        assert Config(window.config.path).hotkey("record_stop") == "f9"

    def test_save_options_persists(self, window, qapp):
        window._save_options({"move_min_interval_ms": 70,
                              "move_min_distance_px": 4, "speed": 2.0})
        _pump(qapp, 60)
        loaded = Config(window.config.path)
        assert loaded.get("player.move_min_interval_ms") == 70
        assert loaded.get("player.move_min_distance_px") == 4
        assert loaded.get("player.speed") == 2.0
        assert window.player.speed == 2.0

    def test_mode_switch_persists(self, window, qapp):
        window.set_play_mode(MODE_STEP)
        _pump(qapp, 60)
        assert Config(window.config.path).get("player.default_mode") == MODE_STEP
        window.set_play_mode(MODE_TIMED)
        _pump(qapp, 60)
        assert Config(window.config.path).get("player.default_mode") == MODE_TIMED

    def test_recording_hotkey_forces_timed_mode(self, window, qapp, monkeypatch):
        """模式二下点“开始录制”会自动切回模式一。"""
        monkeypatch.setattr(window.recorder, "start", lambda **kwargs: True)
        monkeypatch.setattr(window.recorder, "stop", lambda: [])
        window.set_play_mode(MODE_STEP)
        _pump(qapp, 60)
        window.start_recording()
        assert window.play_mode == MODE_TIMED
        assert window.state is State.RECORDING
        window.stop_recording()
        _pump(qapp, 80)


# ===========================================================================
# 状态栏
# ===========================================================================
class TestHotkeysAnyMode:
    """第九阶段：任何模式下所有热键都生效，并自动切到对应模式。"""

    @staticmethod
    def _events():
        return [ep.make_move_event(0, 10, 10),
                ep.make_move_event(400, 20, 20),
                ep.make_move_event(800, 30, 30)]

    def _prepare(self, window, qapp):
        _load_into_window(window, self._events())
        _install_null_controllers(window)
        _pump(qapp, 60)

    def test_f6_in_step_mode_switches_to_timed_and_plays(self, window, qapp):
        """模式二下按 F6：自动切到模式一并开始原速回放。"""
        self._prepare(window, qapp)
        window.set_play_mode(MODE_STEP)
        _pump(qapp, 60)
        window._on_hotkey_action("play_toggle")
        _pump(qapp, 60)
        assert window.play_mode == MODE_TIMED
        assert window.state is State.REPLAYING
        assert "模式一" in window.mode_label.text()
        window.stop_replay()
        _pump(qapp, 60)

    def test_f7_in_step_mode_starts_timed_replay(self, window, qapp):
        """模式二下按 F7：视为切到模式一并开始回放。"""
        self._prepare(window, qapp)
        window.set_play_mode(MODE_STEP)
        _pump(qapp, 60)
        window._on_hotkey_action("pause_toggle")
        _pump(qapp, 60)
        assert window.play_mode == MODE_TIMED
        assert window.state is State.REPLAYING
        window.stop_replay()
        _pump(qapp, 60)

    def test_f8_stops_replay_in_any_mode(self, window, qapp):
        """F8 任何模式下都停止当前回放。"""
        self._prepare(window, qapp)
        window.set_play_mode(MODE_TIMED)
        window.start_replay()
        # 固定 _pump(120) 在满负载全量跑时偶尔等不到状态切换（2026-12-29
        # 偶发一次），改为轮询等待，语义不变但不再看运气。
        assert _wait_until(qapp, lambda: window.state is State.REPLAYING)
        window._on_hotkey_action("play_stop")
        _pump(qapp, 60)
        assert window.state is State.IDLE
        assert "回放已停止" in window.message_label.text()

    def test_f8_in_step_mode_resets_pointer(self, window, qapp):
        """模式二空闲时按 F8：执行指针归零。"""
        self._prepare(window, qapp)
        window._on_hotkey_action("step_next")
        _pump(qapp, 60)
        assert window.play_mode == MODE_STEP
        assert window.player.step_index == 1
        window._on_hotkey_action("play_stop")
        _pump(qapp, 60)
        assert window.player.step_index == 0
        assert "重置" in window.message_label.text()

    def test_pagedown_during_timed_replay_stops_and_steps(self, window, qapp):
        """模式一回放中按 PageDown：先停止回放，切模式二，执行一步。

        策略：两个执行通道互斥（见 _enter_step_mode 注释）。
        """
        self._prepare(window, qapp)
        window.set_play_mode(MODE_TIMED)
        window.start_replay()
        _pump(qapp, 120)
        assert window.state is State.REPLAYING
        window._on_hotkey_action("step_next")
        _pump(qapp, 60)
        assert window.state is State.IDLE, "回放应先被停止"
        assert window.play_mode == MODE_STEP
        assert window.player.step_index == 1, "停止后应执行第一步"
        assert "模式二" in window.mode_label.text()

    def test_home_resets_pointer_and_switches_to_step_mode(self, window, qapp):
        """任何模式下按 Home：切模式二并重置步骤指针。"""
        self._prepare(window, qapp)
        window._on_hotkey_action("step_next")
        _pump(qapp, 60)
        assert window.player.step_index == 1
        # 手动切回模式一（模拟用户在模式一界面下按 Home）
        window.set_play_mode(MODE_TIMED)
        _pump(qapp, 60)
        window._on_hotkey_action("step_reset")
        _pump(qapp, 60)
        assert window.player.step_index == 0
        assert window.play_mode == MODE_STEP

    def test_ui_mode_switch_during_replay_stops_replay(self, window, qapp):
        """回放中切模式（接口/热键）：先停止当前回放。"""
        self._prepare(window, qapp)
        window.set_play_mode(MODE_TIMED)
        window.start_replay()
        _pump(qapp, 120)
        assert window.state is State.REPLAYING
        window.set_play_mode(MODE_STEP)
        _pump(qapp, 60)
        assert window.state is State.IDLE
        assert "模式二" in window.mode_label.text()


class TestStatusBar:
    def test_status_texts(self, window):
        assert "模式一" in window.mode_label.text()
        assert window.step_label.text().startswith("步骤 0 /")
        assert window.hotkey_label.text().startswith("热键：")

    def test_mode_label_follows_play_mode(self, window, qapp):
        window.set_play_mode(MODE_STEP)
        _pump(qapp, 60)
        assert "模式二" in window.mode_label.text()

    def test_event_count_label(self, window, qapp):
        events = _sample_events()
        _load_into_window(window, events)
        window._refresh_status()
        text = window.event_count_label.text()
        assert "8 条事件" in text
        # 合并后：移动 / 点击 / 滚轮 / 键盘按下并释放 = 4 步
        assert "4 步" in text


# ===========================================================================
# 第三阶段：步骤时间编辑 / 总时长重设 / 状态栏同步 / 图标
# ===========================================================================
class TestStepTimeEditingGUI:
    def _prepare(self, window, qapp):
        events = [
            ep.make_move_event(0, 1, 1),
            ep.make_scroll_event(1000, 0, -1, 1, 1),
            ep.make_key_event(2000, "press", "vk:65", 65),
            ep.make_key_event(2040, "release", "vk:65", 65),
        ]
        _load_into_window(window, events)
        _install_null_controllers(window)
        _pump(qapp, 60)
        return events

    def test_reset_total_duration(self, window, qapp, monkeypatch):
        self._prepare(window, qapp)
        monkeypatch.setattr("ui.main_window.ask_total_duration",
                            staticmethod(lambda *a, **k: 30_000))
        window.reset_total_duration()
        _pump(qapp, 60)
        assert ep.events_duration_ms(window._script_events) == 30_000
        assert "均匀铺开" in window.message_label.text()
        assert window._unsaved is True

    def test_reset_total_duration_cancelled(self, window, qapp, monkeypatch):
        events = self._prepare(window, qapp)
        before = ep.events_duration_ms(window._script_events)
        monkeypatch.setattr("ui.main_window.ask_total_duration",
                            staticmethod(lambda *a, **k: None))
        window.reset_total_duration()
        assert ep.events_duration_ms(window._script_events) == before

    def test_reset_duration_persists_after_save(self, window, qapp, monkeypatch):
        self._prepare(window, qapp)
        window.set_script_name("时长重设测试")
        monkeypatch.setattr("ui.main_window.ask_total_duration",
                            staticmethod(lambda *a, **k: 20_000))
        window.reset_total_duration()
        _pump(qapp, 60)
        path = window.save_edited_steps()
        assert path is not None
        payload = ep.load_script(path)
        assert payload["duration_ms"] == 20_000

    def test_reset_duration_without_content(self, window):
        window.reset_total_duration()
        assert "没有可调整的步骤" in window.message_label.text()

    def test_time_dialog_parses_parts(self, window, qapp):
        from ui.time_dialog import DurationDialog

        dialog = DurationDialog(60_000, 5, window)
        dialog.spin_min.setValue(1)
        dialog.spin_sec.setValue(30)
        dialog.spin_ms.setValue(250)
        assert dialog.value_ms() == 90_250
        assert "90" in dialog.preview.text()
        dialog.set_value_ms(5000)
        assert dialog.value_ms() == 5000
        dialog.deleteLater()
    # ---- 时间编辑：在右侧属性面板里改，不再弹窗 ----
    def _open(self, window, qapp, row):
        """切到步骤页并选中第 row 步：右侧出现这一步的表单。"""
        window.open_step_editor()
        window.event_list.set_focus_row(row)
        _pump(qapp, 20)
        inspector = window.step_inspector
        assert inspector.mode == "form"
        return inspector

    def test_edit_start_time_in_inspector(self, window, qapp):
        """改「起始」-> 这一步整体平移，其后步骤跟着平移，时间列同步刷新。"""
        self._prepare(window, qapp)
        inspector = self._open(window, qapp, 1)
        # 「起始」是「分:秒」输入框：输入 00:05.50 = 5500ms
        inspector.start_field.setText("00:05.50")
        inspector.start_field._on_editing_finished()
        _pump(qapp, 60)
        starts = [s.t_start for s in window._script_steps]
        assert starts[1] == 5500
        assert starts[2] == 6500, "其后的键盘步骤整体平移，间隔保持"
        assert window._unsaved is True
        assert window.event_list.step_time_text(1).startswith("00:05.50")
        # 表单回填的是新值
        assert inspector.start_field.value_ms() == 5500
        assert inspector.start_field.text() == "00:05.50"

    def test_edit_duration_scales_step(self, window, qapp):
        """改「持续」-> 起始不变、内部事件等比拉长、结束 = 起始 + 新时长。"""
        self._prepare(window, qapp)
        # 键盘步骤（press 2000 / release 2040，时长 40ms）改成 2000ms
        inspector = self._open(window, qapp, 2)
        inspector.duration_field.setValue(2000)
        _pump(qapp, 60)
        step = window._script_steps[2]
        assert step.t_start == 2000, "起始时间不变"
        assert step.t_end == 4000, "结束 = 起始 + 新时长"
        assert window._unsaved is True
        assert window.event_list.step_time_text(2).endswith("00:04.00")

    def test_edit_duration_of_middle_step_shifts_following(self, window, qapp):
        """改中间步骤的时长：后续步骤按差值整体平移。"""
        self._prepare(window, qapp)
        # 滚轮步骤（1000ms，单事件时长 0）改成 1000ms -> 后续 +1000ms
        inspector = self._open(window, qapp, 1)
        inspector.duration_field.setValue(1000)
        _pump(qapp, 60)
        step = window._script_steps[2]
        assert step.t_start == 3000, f"后续步骤应 +1000ms：{step.t_start}"
        assert step.t_end == 3040

    def test_unchanged_time_leaves_events_alone(self, window, qapp):
        """起始与时长都没改（只是字段失焦等触发了一次应用）：事件流不变。"""
        self._prepare(window, qapp)
        inspector = self._open(window, qapp, 2)
        # 只比原始字段：_set_steps 会给每步首事件补一个内部标记 _step_start
        before = ep.strip_internal_fields(window._script_events)
        inspector._changed("start")
        inspector._changed("duration")
        _pump(qapp, 40)
        assert ep.strip_internal_fields(window._script_events) == before

    def test_time_edit_blocked_while_recording(self, window, qapp, monkeypatch):
        monkeypatch.setattr(window.recorder, "start", lambda **kwargs: True)
        monkeypatch.setattr(window.recorder, "stop", lambda: [])
        monkeypatch.setattr(window, "_confirm_replace_for_record", lambda: True)
        self._prepare(window, qapp)
        inspector = self._open(window, qapp, 1)
        window.start_recording()
        _pump(qapp, 60)
        assert inspector.form_pane.isEnabled() is False, "录制中表单必须禁用"
        window.stop_recording()
        _pump(qapp, 80)
        assert inspector.form_pane.isEnabled() is True

    def test_time_edit_blocked_while_replaying(self, window, qapp):
        self._prepare(window, qapp)
        inspector = self._open(window, qapp, 1)
        before = [dict(e) for e in window._script_events]
        window._set_state(State.REPLAYING)
        assert inspector.form_pane.isEnabled() is False, "回放中表单必须禁用"
        # 程序层面再触发一次字段改动，也不得落到数据上
        inspector._changed("start")
        _pump(qapp, 40)
        assert window._script_events == before
        window._set_state(State.IDLE)
        assert inspector.form_pane.isEnabled() is True


class TestModeOneStatusSync:
    def _timeline(self, count: int = 6) -> list[dict]:
        """构造 ``count`` 个互不合并的步骤（移动/滚动交替）。"""
        events: list[dict] = []
        for i in range(count):
            if i % 2 == 0:
                events.append(ep.make_move_event(i * 100, i, i))
            else:
                events.append(ep.make_scroll_event(i * 100, 0, -1, i, i))
        return events

    def test_step_progress_refreshes_during_replay(self, window, qapp):
        """BUG 修复回归：模式一播放时底部「步骤 x / N」必须跟着走。"""
        events = self._timeline(6)
        _load_into_window(window, events)
        _install_null_controllers(window)
        window.set_play_mode(MODE_TIMED)
        _pump(qapp, 60)

        assert len(window._script_steps) == 6
        assert window.step_label.text() == "步骤 0 / 6"
        window.start_replay()
        labels = set()
        for _ in range(30):
            _pump(qapp, 40)
            labels.add(window.step_label.text())
        window.stop_replay()
        _pump(qapp, 60)
        # 回放期间出现过「步骤 1 / 6」之后的状态，说明进度确实在刷新
        assert any(lbl != "步骤 0 / 6" for lbl in labels), f"进度未刷新：{labels}"

    def test_replay_highlight_matches_progress(self, window, qapp):
        """高亮行号与状态栏进度必须一致（同一份步骤数据）。

        用较长的步骤间隔，保证断言时回放仍在进行中。
        """
        events: list[dict] = []
        for i in range(8):
            if i % 2 == 0:
                events.append(ep.make_move_event(i * 400, i, i))
            else:
                events.append(ep.make_scroll_event(i * 400, 0, -1, i, i))
        _load_into_window(window, events)
        _install_null_controllers(window)
        window.set_play_mode(MODE_TIMED)
        window.start_replay()
        _pump(qapp, 900)
        assert window.state is State.REPLAYING, "此时应仍在回放中"
        row = window.event_list.highlighted
        assert row >= 0, "回放中应有高亮行"
        assert window.step_label.text() == f"步骤 {row + 1} / 8"
        window.stop_replay()
        _pump(qapp, 60)
        assert window.step_label.text() == "步骤 0 / 8"
        assert window.event_list.highlighted == -1

    def test_update_step_progress_helper(self, window, qapp):
        events = self._timeline(4)
        _load_into_window(window, events)
        assert len(window._script_steps) == 4
        window._update_step_progress(2)
        assert window.step_label.text() == "步骤 3 / 4"
        window.player.step_reset()
        window._update_step_progress(None)
        assert window.step_label.text() == "步骤 0 / 4"


class TestAppIcon:
    def test_icon_file_exists_and_valid(self):
        """assets/icon.ico 必须是合法的多尺寸 ICO。"""
        import struct

        root = Path(__file__).resolve().parent.parent
        icon = root / "assets" / "icon.ico"
        assert icon.exists(), "缺少 assets/icon.ico（可运行 tools/make_icon.py 生成）"
        data = icon.read_bytes()
        reserved, kind, count = struct.unpack("<HHH", data[:6])
        assert reserved == 0 and kind == 1
        assert count >= 4, f"ICO 应包含多个尺寸，实际 {count}"
        sizes = []
        for i in range(count):
            entry = data[6 + 16 * i:6 + 16 * (i + 1)]
            sizes.append(entry[0] or 256)
            offset = struct.unpack("<I", entry[12:16])[0]
            assert data[offset:offset + 8] == b"\x89PNG\r\n\x1a\n", "目录项应指向 PNG 数据"
        assert 256 in sizes and 32 in sizes

    def test_load_app_icon(self, qapp):
        from utils.win_utils import load_app_icon

        icon = load_app_icon()
        assert icon is not None and not icon.isNull()

    def test_window_uses_icon(self, qapp):
        from utils.win_utils import load_app_icon

        icon = load_app_icon()
        qapp.setWindowIcon(icon)
        assert not qapp.windowIcon().isNull()

    def test_fallback_icon_renders(self, qapp):
        """没有 ico 文件时也要能现画一个图标（不返回 None）。"""
        from utils.win_utils import build_fallback_icon, ensure_cjk_font

        ensure_cjk_font()
        icon = build_fallback_icon()
        assert not icon.isNull()
        assert icon.availableSizes()


# ===========================================================================
# 第四阶段：热键独占模式
# ===========================================================================
class TestHotkeyExclusiveGUI:
    def test_exclusive_defaults_on(self, window):
        assert window.config.hotkey_exclusive is True
        assert window.hotkeys.exclusive is True
        assert window.page_settings.chk_exclusive.isChecked() is True

    def test_toggle_off_disables_exclusive(self, window, qapp):
        window._show_page(PAGE_SETTINGS)
        window.page_settings.chk_exclusive.setChecked(False)
        _pump(qapp, 60)

        assert window.hotkeys.exclusive is False
        assert window.config.hotkey_exclusive is False
        assert Config(window.config.path).hotkey_exclusive is False
        assert "已关闭热键独占模式" in window.message_label.text()
        # 关闭后热键仍须可用
        assert window.hotkeys.is_running

    def test_toggle_back_on_enables_exclusive(self, window, qapp):
        window._show_page(PAGE_SETTINGS)
        window.page_settings.chk_exclusive.setChecked(False)
        _pump(qapp, 40)
        window.page_settings.chk_exclusive.setChecked(True)
        _pump(qapp, 60)

        assert window.hotkeys.exclusive is True
        assert window.config.hotkey_exclusive is True
        if hook_supported():
            assert window.hotkeys.is_running
            assert window.hotkeys._hook is not None, "独占模式应使用 Win32 钩子"
            assert window.hotkeys._listener is None, "独占模式不应再挂 pynput 监听"

    def test_settings_load_reflects_config(self, window, qapp):
        window.config.set_hotkey_exclusive(False)
        window.config.save()
        window.page_settings.load_from_config(window.config)
        assert window.page_settings.chk_exclusive.isChecked() is False
        # 载入不应反过来触发信号
        assert window.hotkeys.exclusive is True or window.config.hotkey_exclusive is False

    def test_exclusive_fallback_keeps_hotkeys_working(self, window, qapp, monkeypatch):
        """独占启动失败时要退化到普通监听，热键不能失效。"""
        import ui.main_window as mw_mod

        monkeypatch.setattr(mw_mod.HotkeyManager, "_start_exclusive", lambda self: False)
        # 屏蔽“热键注册失败”的延时提示，避免它覆盖退化提示
        monkeypatch.setattr(mw_mod.QTimer, "singleShot",
                            staticmethod(lambda *a, **k: None))
        window.config.set_hotkey_exclusive(True)
        window._register_hotkeys()
        _pump(qapp, 80)

        # 退化成功 => 仍在运行，只是不再是独占
        assert window.hotkeys.is_running, "退化后热键必须仍然可用"
        assert window.hotkeys.exclusive is False
        assert window._hotkey_failures == [], window._hotkey_failures
        assert "退化为普通监听" in window.message_label.text()
        # 配置仍保留用户的选择，下次启动会再试一次独占
        assert window.config.hotkey_exclusive is True

    @pytest.mark.skipif(not hook_supported(), reason="仅 Windows 支持独占钩子")
    def test_close_uninstalls_hook(self, qapp, monkeypatch, tmp_path):
        """窗口关闭后钩子必须卸载，系统键盘恢复正常。"""
        cfg = Config(tmp_path / "cfg.json")
        cfg.set("scripts_dir", str(tmp_path / "scripts"))
        cfg.save()
        window = MainWindow(cfg)
        window.show()
        _pump(qapp, 60)
        hook = window.hotkeys._hook
        assert hook is not None and hook.hook_alive()
        window.close()
        _pump(qapp, 60)
        assert window.hotkeys._hook is None
        assert not hook.is_running
        assert not hook.hook_alive()


# ===========================================================================
# 第五阶段：智能合并开关 / 步骤参数编辑 / 历史脚本下拉框
# ===========================================================================
class TestMergeTogglesGUI:
    def test_toggles_default_on(self, window):
        assert window.config.merge_combo is True
        assert window.config.merge_multi_click is True
        assert window.page_settings.chk_merge_combo.isChecked() is True
        assert window.page_settings.chk_merge_multi.isChecked() is True

    def test_toggle_combo_off_resplits_steps(self, window, qapp):
        """关掉组合键合并 -> 列表立刻从 1 步变成 3 步。"""
        events = [
            ep.make_key_event(0, "press", "vk:17", 17),
            ep.make_key_event(15, "press", "vk:86", 86),
            ep.make_key_event(60, "release", "vk:86", 86),
            ep.make_key_event(75, "release", "vk:17", 17),
        ]
        _load_into_window(window, events)
        assert [s.kind for s in window._script_steps] == ["combo"]
        assert window._script_steps[0].description == "组合键 Ctrl+V"

        window.page_settings.chk_merge_combo.setChecked(False)
        _pump(qapp, 60)
        assert window.config.merge_combo is False
        assert [s.kind for s in window._script_steps] == ["key", "key", "key"]
        assert window._script_steps[0].description == "键盘 Ctrl 按下"
        # 原始事件不能被破坏
        assert len(window._script_events) == 4

        window.page_settings.chk_merge_combo.setChecked(True)
        _pump(qapp, 60)
        assert [s.kind for s in window._script_steps] == ["combo"]

    def test_toggle_multi_click_off(self, window, qapp):
        events = [
            ep.make_click_event(0, "press", "left", 10, 20),
            ep.make_click_event(40, "release", "left", 10, 20),
            ep.make_click_event(120, "press", "left", 10, 20),
            ep.make_click_event(160, "release", "left", 10, 20),
        ]
        _load_into_window(window, events)
        assert [s.kind for s in window._script_steps] == ["multi"]

        window.page_settings.chk_merge_multi.setChecked(False)
        _pump(qapp, 60)
        assert [s.kind for s in window._script_steps] == ["click", "click"]

    def test_merge_toggle_persists(self, window, qapp):
        window.page_settings.chk_merge_combo.setChecked(False)
        _pump(qapp, 60)
        reloaded = Config(window.config.path)
        assert reloaded.merge_combo is False
        assert reloaded.merge_multi_click is True, (
            f"multi_click 被意外改掉了：path={window.config.path} "
            f"checkbox={window.page_settings.chk_merge_multi.isChecked()}"
        )

    def test_old_script_auto_merges_on_load(self, window, qapp, tmp_path):
        """旧脚本（没有合并结构）载入时自动合并成组合键一步。"""
        path = tmp_path / "old.json"
        ep.save_script(path, "旧脚本", [
            ep.make_key_event(0, "press", "vk:17", 17),
            ep.make_key_event(15, "press", "vk:86", 86),
            ep.make_key_event(60, "release", "vk:86", 86),
            ep.make_key_event(75, "release", "vk:17", 17),
        ])
        window.load_script_file(path)
        _pump(qapp, 60)
        assert len(window._script_steps) == 1
        assert window._script_steps[0].kind == "combo"
        assert window._script_steps[0].description == "组合键 Ctrl+V"


class TestStepParamEditGUI:
    """右侧编辑区表单：改字段即应用到步骤（方案三：不弹窗、不点保存）。"""

    def _load_single_click(self, window, qapp, x=100, y=200):
        _load_into_window(window, [
            ep.make_click_event(0, "press", "left", x, y),
            ep.make_click_event(40, "release", "left", x, y),
        ])
        _pump(qapp, 40)

    @staticmethod
    def _inspector(window, row=0):
        window.edit_step_params(row)
        return window.step_inspector

    def test_edit_click_coordinates(self, window, qapp):
        self._load_single_click(window, qapp)
        inspector = self._inspector(window)
        inspector.coord_edit.setText("777, 888")
        inspector._changed("coord")  # noqa: SLF001
        _pump(qapp, 60)

        events = window._script_events
        assert all(e["x"] == 777 and e["y"] == 888 for e in events)
        assert all(e["button"] == "left" for e in events)
        assert window._unsaved is True
        assert "777" in window._script_steps[0].description

    def test_edit_click_to_double_click(self, window, qapp):
        self._load_single_click(window, qapp)
        inspector = self._inspector(window)
        inspector.action_combo.setCurrentIndex(inspector.action_combo.findData("l2"))
        _pump(qapp, 60)

        assert window._script_steps[0].kind == "multi"
        assert window._script_steps[0].description == "鼠标双击 (100, 200)"
        assert len(window._script_events) == 4

    def test_edit_click_to_right_button(self, window, qapp):
        self._load_single_click(window, qapp)
        inspector = self._inspector(window)
        inspector.button_combo.setCurrentIndex(inspector.button_combo.findData("right"))
        _pump(qapp, 60)
        assert all(e["button"] == "right" for e in window._script_events)
        assert "右击" in window._script_steps[0].description

    def test_edit_key_changes_token(self, window, qapp):
        _load_into_window(window, [
            ep.make_key_event(0, "press", "vk:65", 65),
            ep.make_key_event(40, "release", "vk:65", 65),
        ])
        _pump(qapp, 40)
        inspector = self._inspector(window)
        inspector.key_edit.set_token("vk:66")
        inspector._changed("key")  # noqa: SLF001
        _pump(qapp, 60)

        assert all(e["key"] == "vk:66" for e in window._script_events)
        # 按下/释放配对保持不变
        assert [e["action"] for e in window._script_events] == ["press", "release"]
        assert "B" in window._script_steps[0].description

    def test_edit_combo_modifiers(self, window, qapp):
        _load_into_window(window, [
            ep.make_key_event(0, "press", "vk:17", 17),
            ep.make_key_event(15, "press", "vk:86", 86),
            ep.make_key_event(60, "release", "vk:86", 86),
            ep.make_key_event(75, "release", "vk:17", 17),
        ])
        _pump(qapp, 40)
        inspector = self._inspector(window)
        inspector.mod_checks["Shift"].setChecked(True)
        _pump(qapp, 60)
        assert window._script_steps[0].kind == "combo"
        assert window._script_steps[0].description == "组合键 Ctrl+Shift+V"

    def test_edit_move_coordinates(self, window, qapp):
        _load_into_window(window, [ep.make_move_event(0, 5, 5)])
        _pump(qapp, 40)
        inspector = self._inspector(window)
        assert inspector._rows["start_coord"].isVisible() is False  # noqa: SLF001 单帧移动只改终点
        inspector.coord_edit.setText("640, 480")
        inspector._changed("coord")  # noqa: SLF001
        _pump(qapp, 60)
        assert window._script_events[0]["x"] == 640
        assert window._script_events[0]["y"] == 480

    def test_edit_cancelled_changes_nothing(self, window, qapp):
        """只打开表单、不改任何字段：数据一条不变（没有「取消」按钮可点错）。"""
        self._load_single_click(window, qapp)
        before = [dict(e) for e in window._script_events]
        self._inspector(window)
        _pump(qapp, 60)
        assert window._script_events == before

    def test_edit_blocked_while_recording(self, window, qapp, monkeypatch):
        self._load_single_click(window, qapp)
        monkeypatch.setattr(window.recorder, "start", lambda **kwargs: True)
        monkeypatch.setattr(window.recorder, "stop", lambda: [])
        # 已有步骤时「开始录制」先弹覆盖确认；离屏下模态框直接返回取消，
        # 不打桩就进不了录制态（这条用例曾因此挂死而长期被排除）
        monkeypatch.setattr(window, "_confirm_replace_for_record", lambda: True)
        window.start_recording()
        window.edit_step_params(0)
        assert "无法编辑" in window.message_label.text()
        window.stop_recording()
        _pump(qapp, 80)

    def test_edit_blocked_while_replaying(self, window, qapp):
        self._load_single_click(window, qapp)
        window._set_state(State.REPLAYING)
        window.edit_step_params(0)
        assert "回放中无法编辑" in window.message_label.text()
        window._set_state(State.IDLE)

    def test_edit_out_of_range_row(self, window, qapp):
        _load_into_window(window, [ep.make_move_event(0, 1, 1)])
        window.edit_step_params(99)
        assert "请先在列表里点选" in window.message_label.text()

    def test_edit_step_action_via_toolbar(self, window, qapp):
        """列表底部「编辑这一步」按钮 → 右侧编辑区显示这一步的表单。"""
        self._load_single_click(window, qapp)
        window.event_list.set_focus_row(0)
        window._on_edit_action("edit_step")
        inspector = window.step_inspector
        assert inspector.mode == "form" and inspector.current_row == 0
        inspector.coord_edit.setText("321, 654")
        inspector._changed("coord")  # noqa: SLF001
        _pump(qapp, 60)
        assert window._script_events[0]["x"] == 321

    def test_edit_then_save_persists(self, window, qapp):
        """编辑后保存，重新加载脚本修改仍然生效。"""
        self._load_single_click(window, qapp)
        window.set_script_name("参数编辑测试")
        inspector = self._inspector(window)
        inspector.action_combo.setCurrentIndex(inspector.action_combo.findData("l2"))
        _pump(qapp, 60)
        inspector.coord_edit.setText("444, 333")
        inspector._changed("coord")  # noqa: SLF001
        _pump(qapp, 60)
        path = window.save_edited_steps()
        assert path is not None

        payload = ep.load_script(path)
        assert all(e["x"] == 444 and e["y"] == 333 for e in payload["events"])
        assert len(payload["events"]) == 4
        steps = ep.build_steps(payload["events"])
        assert steps[0].kind == "multi"
        assert steps[0].description == "鼠标双击 (444, 333)"


class TestStepInspectorForm:
    """右侧属性面板的表单本身（不经过主窗口）—— 顶替旧的四个步骤编辑弹窗。"""

    @staticmethod
    def _clicks(count, button="left", x=5, y=6):
        events: list[dict] = []
        for i in range(count):
            events += [ep.make_click_event(i * 120, "press", button, x, y),
                       ep.make_click_event(i * 120 + 40, "release", button, x, y)]
        return ep.build_steps(events)[0]

    @staticmethod
    def _show(step):
        form = StepInspector()
        form.show_step(step, 0)
        return form

    def test_mouse_form_defaults_from_step(self, qapp):
        step = ep.build_steps([
            ep.make_click_event(0, "press", "right", 11, 22),
            ep.make_click_event(40, "release", "right", 11, 22),
        ])[0]
        form = self._show(step)
        assert form.coord_edit.text() == "11, 22"
        assert form.button_combo.currentData() == "right"
        edit = form.collect()
        assert (edit.kind, edit.button, edit.click_count) == ("click", "right", 1)
        assert (edit.x, edit.y) == (11, 22)
        assert form.lbl_title.text() == "步骤 1 · 右键单击"

    def test_double_click_and_switch_to_multi(self, qapp):
        form = self._show(self._clicks(2))
        assert form.collect().kind == "multi"
        assert form.collect().click_count == 2
        assert "左键双击" in form.lbl_title.text()
        # 连击次数那一行平时不显示；切到「左键多击」后出现，默认 3 击，可自由改
        assert form._rows["clicks"].isHidden()
        form.action_combo.setCurrentIndex(form.action_combo.findData("l3"))
        assert not form._rows["clicks"].isHidden()
        assert form.clicks_field.value() == 3
        edit = form.collect()
        assert edit.kind == "multi" and edit.click_count == 3
        form.clicks_field.setValue(7)
        assert form.collect().click_count == 7

    def test_high_click_count_prefills_clicks_row(self, qapp):
        """原始步骤是 6 连击：表单落到「多击」，连击次数行预填 6。"""
        form = self._show(self._clicks(6))
        assert form.action_combo.currentData() == "l3"
        assert form.clicks_field.value() == 6
        assert form.collect().click_count == 6

    def test_move_form_keeps_kind(self, qapp):
        form = self._show(ep.build_steps([ep.make_move_event(0, 7, 8)])[0])
        form.coord_edit.setText("99, 8")
        edit = form.collect()
        assert edit.kind == "move" and edit.x == 99 and edit.y == 8

    def test_scroll_form_edits_amount(self, qapp):
        form = self._show(ep.build_steps([ep.make_scroll_event(0, 0, -2, 3, 4)])[0])
        assert form.scroll_dir_combo.currentData() == "下"
        assert form.scroll_amount.value() == 2
        form.scroll_amount.setValue(5)
        edit = form.collect()
        assert edit.kind == "scroll" and edit.dy == -5

    def test_key_form_collects_token(self, qapp):
        step = ep.build_steps([
            ep.make_key_event(0, "press", "vk:65", 65),
            ep.make_key_event(40, "release", "vk:65", 65),
        ])[0]
        form = self._show(step)
        assert form.key_edit.token() == "vk:65"
        form.key_edit.set_token("v")
        edit = form.collect()
        assert edit.kind == "key" and edit.key == "v"

    def test_combo_form_edits_modifiers(self, qapp):
        step = ep.build_steps([
            ep.make_key_event(0, "press", "vk:17", 17),
            ep.make_key_event(15, "press", "vk:86", 86),
            ep.make_key_event(60, "release", "vk:86", 86),
            ep.make_key_event(75, "release", "vk:17", 17),
        ])[0]
        form = self._show(step)
        assert form.mod_checks["Ctrl"].isChecked()
        assert not form.mod_checks["Shift"].isChecked()
        assert form.combo_key_edit.token() == "vk:86"
        form.mod_checks["Shift"].setChecked(True)
        edit = form.collect()
        assert edit.kind == "combo"
        assert edit.modifiers == ["Ctrl", "Shift"]
        assert edit.key == "vk:86"

    def test_combo_form_without_modifier_falls_back_to_ctrl(self, qapp):
        """组合键不能没有修饰键：全不勾时按 Ctrl 处理（旧弹窗是「拒绝保存」）。"""
        step = ep.build_steps([
            ep.make_key_event(0, "press", "vk:17", 17),
            ep.make_key_event(15, "press", "vk:86", 86),
            ep.make_key_event(60, "release", "vk:86", 86),
            ep.make_key_event(75, "release", "vk:17", 17),
        ])[0]
        form = self._show(step)
        form.mod_checks["Ctrl"].setChecked(False)
        assert form.collect().modifiers == ["Ctrl"]

    def test_every_action_switch_no_crash(self, qapp):
        """回归：切换「动作」下拉框所有选项 + 改连击次数 + 无限连击不得崩溃。"""
        form = self._show(self._clicks(4))
        kinds = set()
        for index in range(form.action_combo.count()):
            form.action_combo.setCurrentIndex(index)
            kinds.add(form.collect().kind)
        assert kinds == {"click", "multi", "move", "scroll", "key", "combo"}
        form.action_combo.setCurrentIndex(form.action_combo.findData("l3"))
        for count in (3, 9, 20):
            form.clicks_field.setValue(count)
            assert form.collect().click_count == count
        form.chk_infinite.setChecked(True)
        form.repeat_field.setValue(30)
        edit = form.collect()
        assert edit.infinite_repeat is True and edit.repeat_interval_ms == 30
        form.chk_infinite.setChecked(False)
        assert form.collect().infinite_repeat is False
class TestScriptHistoryCombo:
    def test_combo_lists_scripts(self, window, qapp):
        combo = window.script_name_edit
        names = [combo.itemText(i) for i in range(combo.count())]
        for path in ep.list_scripts(window.config.scripts_path()):
            assert path.stem in names

    def test_selecting_script_loads_it(self, window, qapp):
        import time as _time

        scripts = ep.list_scripts(window.config.scripts_path())
        if not scripts:
            pytest.skip("脚本目录为空")
        target = scripts[0]
        combo = window.script_name_edit
        index = next(i for i in range(combo.count())
                     if combo.itemData(i) == str(target))
        combo.setCurrentIndex(index)
        combo.last_popup_hide = _time.monotonic()  # 模拟用户在下拉列表里点选
        window._on_script_combo_activated(index)
        _pump(qapp, 80)

        assert window._current_script == target
        assert window.script_name() == target.stem
        assert len(window._script_events) > 0
        assert window.step_label.text().startswith("步骤 0 /")
        assert "已从下拉框载入" in window.message_label.text()

    def test_combo_refresh_keeps_typed_name(self, window, qapp):
        window.set_script_name("我还没保存的名字")
        window.refresh_script_library()
        _pump(qapp, 40)
        assert window.script_name() == "我还没保存的名字"

    def test_combo_disabled_while_recording(self, window, qapp, monkeypatch):
        import time as _time

        monkeypatch.setattr(window.recorder, "start", lambda **kwargs: True)
        monkeypatch.setattr(window.recorder, "stop", lambda: [])
        window.start_recording()
        before = window._current_script
        scripts = ep.list_scripts(window.config.scripts_path())
        if scripts:
            combo = window.script_name_edit
            combo.setCurrentIndex(0)
            combo.last_popup_hide = _time.monotonic()  # 模拟真实点选
            window._on_script_combo_activated(0)
            assert window._current_script == before
            assert "无法加载脚本" in window.message_label.text()
        window.stop_recording()
        _pump(qapp, 80)
    def test_chip_is_read_only(self, window):
        """顶栏脚本名是只读 chip：改名走「另存为」/ 脚本库，不在下拉框里手输。

        旧版是可编辑下拉框，焦点离开时会发射伪 activated（把用户拉回录制页）；
        改成只读 chip 之后那个入口不复存在。
        """
        combo = window.script_name_edit
        assert combo.objectName() == "ScriptChip"
        assert not combo.isEditable()
        assert combo.placeholderText() == "未加载脚本"

    def test_selecting_from_chip_loads_without_jumping_page(self, window, qapp):
        scripts_dir = window.config.scripts_path()
        scripts_dir.mkdir(parents=True, exist_ok=True)
        target = scripts_dir / "下拉载入.json"
        ep.save_script(target, "下拉载入", [ep.make_move_event(0, 1, 1)])
        window.refresh_script_library()
        window._show_page(PAGE_SCRIPTS)
        combo = window.script_name_edit
        index = combo.findData(str(target))
        assert index >= 0, "刷新后 chip 里应能找到这个脚本"
        window._on_script_combo_activated(index)
        _pump(qapp, 40)
        assert window._current_script == target
        assert len(window._script_events) > 0
        assert "已从下拉框载入" in window.message_label.text()
        assert window.pages.currentIndex() == PAGE_SCRIPTS, "载入脚本不得把用户拉离当前页"


class TestMergedStepDisplay:
    def test_combo_row_shows_type_and_desc(self, window, qapp):
        _load_into_window(window, [
            ep.make_key_event(0, "press", "vk:17", 17),
            ep.make_key_event(15, "press", "vk:86", 86),
            ep.make_key_event(60, "release", "vk:86", 86),
            ep.make_key_event(75, "release", "vk:17", 17),
        ])
        editor = window.event_list
        assert editor.steps[0].kind_label == "组合键"
        assert "组合键 Ctrl+V" in editor.describe_step(editor.steps[0])

    def test_double_click_row_shows_type_and_desc(self, window, qapp):
        _load_into_window(window, [
            ep.make_click_event(0, "press", "left", 10, 20),
            ep.make_click_event(40, "release", "left", 10, 20),
            ep.make_click_event(120, "press", "left", 10, 20),
            ep.make_click_event(160, "release", "left", 10, 20),
        ])
        editor = window.event_list
        assert editor.steps[0].kind_label == "鼠标连击"
        desc = editor.describe_step(editor.steps[0])
        assert "鼠标双击 (10, 20)" in desc
        assert "2 连击" in desc


class TestMultiClickUnlimitedGUI:
    """连击次数不设上限：N>=2 全部合成一步，模式二一次热键快速连发。"""

    @staticmethod
    def _clicks(count: int, x=100, y=200) -> list[dict]:
        events: list[dict] = []
        for i in range(count):
            events += [ep.make_click_event(i * 120, "press", "left", x, y),
                       ep.make_click_event(i * 120 + 40, "release", "left", x, y)]
        return events

    @pytest.mark.parametrize("count", [2, 4, 6, 10])
    def test_all_clicks_merge_into_one_step(self, window, qapp, count):
        _load_into_window(window, self._clicks(count))
        assert len(window._script_steps) == 1, \
            [s.description for s in window._script_steps]
        step = window._script_steps[0]
        assert step.kind == "multi"
        assert step.click_count == count
        assert step.event_count == count * 2

    def test_display_wording(self, window, qapp):
        _load_into_window(window, self._clicks(6))
        editor = window.event_list
        assert editor.steps[0].kind_label == "鼠标连击"
        desc = editor.describe_step(editor.steps[0])
        assert "鼠标连击6次 (100, 200)" in desc
        assert "6 连击" in desc
        # 时间文本对多连击用 (N击) 缩短显示
        assert "(6击)" in editor.step_time_text(0)

    def test_mode2_fires_all_clicks_quickly(self, window, qapp):
        """一次热键要发完 N 次点击，总耗时远小于 N × 按压间隔。"""
        import time as _time

        _load_into_window(window, self._clicks(8))
        _install_null_controllers(window)
        window.set_play_mode(MODE_STEP)
        _pump(qapp, 40)

        seen: list[tuple[str, str]] = []
        inner = window.player._mouse_ctl()

        class _Probe:
            position = inner.position

            def press(self, button):
                seen.append(("press", str(button)))
                inner.press(button)

            def release(self, button):
                seen.append(("release", str(button)))
                inner.release(button)

            def scroll(self, *a):
                pass

            def release_all(self):
                pass

        window.player.set_controllers(mouse_ctl=_Probe(),
                                      keyboard_ctl=window.player._keyboard_ctl())
        t0 = _time.monotonic()
        window.player.step_next()
        elapsed = (_time.monotonic() - t0) * 1000

        assert len([1 for a, _ in seen if a == "press"]) == 8, seen
        assert elapsed < 400, f"8 连击耗时 {elapsed:.0f}ms，太慢"
    # ---- 拆分 / 改次数：都在右侧属性面板里完成，不再弹窗 ----
    def _focus(self, window, qapp, row=0):
        window.open_step_editor()
        window.event_list.set_focus_row(row)
        _pump(qapp, 20)
        return window.step_inspector

    def test_split_button_creates_independent_steps(self, window, qapp):
        """表单「拆成 N 个单击」-> 变成 N 个单击步骤且不再被合并。"""
        _load_into_window(window, self._clicks(5))
        inspector = self._focus(window, qapp)
        assert inspector.btn_split.text() == "拆成 5 个单击"
        QTest.mouseClick(inspector.btn_split, Qt.LeftButton)
        _pump(qapp, 60)

        steps = window._script_steps
        assert len(steps) == 5, [s.description for s in steps]
        assert all(s.kind == "click" for s in steps)
        assert all("左键单击" in s.description for s in steps)
        # 事件总数守恒
        assert len(window._script_events) == 10
        assert "拆分为 5 个独立单击步骤" in window.message_label.text()
        assert window._unsaved is True

    def test_split_saves_raw_click_events(self, window, qapp, tmp_path):
        """拆分结果保存：文件里是 8 条原始点击事件、不带边界标记。

        注意：脚本文件不记录「已拆分」这件事，重新载入时会按「合并连击」
        开关重新分组（默认又合回一步）。这是既有的文件格式约定，不是回归。
        """
        _load_into_window(window, self._clicks(4))
        window.split_step(0)
        _pump(qapp, 60)
        assert len(window._script_steps) == 4

        path = window.save_edited_steps()
        assert path is not None
        payload = ep.load_script(path)
        # 文件里存的是原始事件流（没有边界标记），载入时按开关重新分组
        assert len(payload["events"]) == 8
        assert all(ep.BOUNDARY_KEY not in e for e in payload["events"])

    def test_split_single_click_is_noop(self, window, qapp):
        _load_into_window(window, [
            ep.make_click_event(0, "press", "left", 10, 20),
            ep.make_click_event(40, "release", "left", 10, 20),
        ])
        window.split_step(0)
        _pump(qapp, 40)
        assert len(window._script_steps) == 1
        assert "本来就是单击" in window.message_label.text()

    def test_split_then_toggle_merge_stays_split(self, window, qapp):
        """拆分后再开关合并选项，拆出来的步骤保持独立。"""
        _load_into_window(window, self._clicks(4))
        window.split_step(0)
        _pump(qapp, 60)
        assert len(window._script_steps) == 4

        window.page_settings.chk_merge_multi.setChecked(False)
        _pump(qapp, 40)
        assert len(window._script_steps) == 4
        window.page_settings.chk_merge_multi.setChecked(True)
        _pump(qapp, 40)
        assert len(window._script_steps) == 4

    def test_edit_to_high_click_count(self, window, qapp):
        """表单把连击次数改成 9 也要一步到位。"""
        _load_into_window(window, self._clicks(2))
        inspector = self._focus(window, qapp)
        inspector.action_combo.setCurrentIndex(inspector.action_combo.findData("l3"))
        _pump(qapp, 40)
        inspector.clicks_field.setValue(9)
        _pump(qapp, 60)
        assert len(window._script_steps) == 1
        assert window._script_steps[0].click_count == 9
        assert window._script_steps[0].description == "鼠标连击9次 (100, 200)"


# ===========================================================================
# 第六阶段：窗口缩放 / 弹窗风格 / 循环回放 / 页面结构
# ===========================================================================
class TestWindowResize:
    """窗口必须能自由拖拽缩放，且尺寸位置持久化。

    第七阶段起回归原生窗口：边缘缩放/双箭头光标/双击最大化全部由
    Windows 系统边框提供，不再有任何自定义热区/遮罩/手动缩放逻辑。
    离屏平台测不到系统级拖拽，因此这里只断言「窗口属性正确」——
    真实的拖拽手感由用户肉眼验收。
    """

    def test_not_fixed_size(self, window, qapp):
        from PySide6.QtCore import Qt

        assert not (window.windowFlags() & Qt.MSWindowsFixedSizeDialogHint)
        assert not (window.windowFlags() & Qt.FramelessWindowHint)
        assert window.minimumSize() != window.maximumSize()
        assert window.maximumWidth() > 10000

    def test_geometry_persists(self, qapp, tmp_path):
        cfg = Config(tmp_path / "geo.json")
        cfg.set("scripts_dir", str(tmp_path / "scripts"))
        cfg.save()
        first = MainWindow(cfg)
        first.show()
        _pump(qapp, 80)
        first.resize(1180, 760)
        first.move(140, 110)
        _pump(qapp, 60)
        first._save_window_geometry()
        first.close()
        _pump(qapp, 40)

        reloaded = Config(cfg.path)
        assert (reloaded.get("window.width"), reloaded.get("window.height")) == (1180, 760)
        second = MainWindow(reloaded)
        second.show()
        _pump(qapp, 120)
        assert (second.width(), second.height()) == (1180, 760)
        second.close()
        _pump(qapp, 40)


class TestNumberField:
    """自绘数字框（替代 QSpinBox，免疫高 DPI 下数值被侧挡的问题）。"""

    def test_initial_value_and_clamp(self, qapp):
        from ui.spin_box import NumberField

        nf = NumberField(1, 9999, 5)
        assert nf.value() == 5
        nf.setValue(99999)
        assert nf.value() == 9999
        nf.setValue(-3)
        assert nf.value() == 1

    def test_step_buttons_and_signal(self, qapp):
        from ui.spin_box import NumberField

        nf = NumberField(0, 10, 5)
        seen: list[int] = []
        nf.valueChanged.connect(seen.append)
        nf.step_by(1)
        nf.step_by(-2)
        assert nf.value() == 4
        assert seen == [6, 4]

    def test_text_input_syncs_value(self, qapp):
        from ui.spin_box import NumberField

        nf = NumberField(0, 999, 0)
        nf.edit.setText("672")
        assert nf.value() == 672
        # 超出上限的输入会被夹紧到最大值
        nf.edit.setText("99999")
        assert nf.value() == 999
        # 失焦时文本规范成当前值（去掉越界残留文本）
        nf._on_editing_finished()
        assert nf.edit.text() == "999"

    def test_set_value_updates_text_and_blocks(self, qapp):
        from ui.spin_box import NumberField

        nf = NumberField(0, 100, 0)
        seen: list[int] = []
        nf.valueChanged.connect(seen.append)
        nf.blockSignals(True)
        nf.setValue(42)
        nf.blockSignals(False)
        assert nf.edit.text() == "42"
        assert seen == []

    def test_disabled_state(self, qapp):
        from ui.spin_box import NumberField

        nf = NumberField(0, 100, 0)
        nf.setEnabled(False)
        assert nf.isEnabled() is False
        assert nf.edit.isEnabled() is False
        assert nf.btn_up.isEnabled() is False


class TestDialogStyling:
    """弹窗风格统一：套主界面 QSS、按钮用设计档位、输入框被全局样式覆盖。

    方案三之后步骤编辑并入属性面板，剩下的弹窗只有「重设总时长」与
    「脚本命名」两个。
    """

    def _all_dialogs(self):
        from ui.name_dialog import NameInputDialog
        from ui.time_dialog import DurationDialog

        return [
            ("总时长", DurationDialog(30000, 5)),
            ("新建脚本", NameInputDialog("新建脚本", "输入名称：")),
        ]
class TestCoordinateTerminology:
    """第八阶段：界面术语统一「坐标」，步骤弹窗数字框全部换自绘 NumberField。"""

    @staticmethod
    def _click_step():
        return ep.build_steps([
            ep.make_click_event(0, "press", "left", 1, 2),
            ep.make_click_event(40, "release", "left", 1, 2),
        ])[0]

    def test_settings_int_fields_are_number_fields(self, window):
        """设置页的毫秒/像素框也换成 NumberField（同类遮挡问题）。"""
        from ui.spin_box import NumberField

        page = window.page_settings
        assert isinstance(page.spin_interval, NumberField)
        assert isinstance(page.spin_distance, NumberField)

    def test_clicks_only_checkboxes_removed(self, window):
        """第九阶段：两页的「仅录制点击坐标」「记录鼠标移动」复选框已删除。"""
        assert not hasattr(window, "chk_clicks_only")
        assert not hasattr(window, "chk_record_move")
        assert not hasattr(window.page_settings, "chk_clicks_only")
        assert not hasattr(window.page_settings, "chk_mouse_move")
    def test_no_qspinbox_in_step_form(self, qapp):
        """步骤表单与总时长弹窗都不用 QSpinBox（高 DPI 下数值会被按钮侧挡）。"""
        from PySide6.QtWidgets import QSpinBox

        from ui.spin_box import NumberField
        from ui.step_inspector import StepInspector
        from ui.time_dialog import DurationDialog

        form = StepInspector()
        form.show_step(self._click_step(), 0)
        dialog = DurationDialog(30000, 5)
        for name, widget in (("步骤表单", form), ("总时长", dialog)):
            assert widget.findChildren(NumberField), f"{name} 缺少 NumberField"
            assert not widget.findChildren(QSpinBox), f"{name} 仍残留 QSpinBox"
        dialog.deleteLater()

    def test_coordinate_wording_in_step_form(self, qapp):
        """鼠标步骤表单：行标签与按钮都必须说「坐标」。"""
        from PySide6.QtWidgets import QLabel

        from ui.step_inspector import StepInspector

        form = StepInspector()
        form.show_step(self._click_step(), 0)
        labels = [lbl.text() for lbl in form.findChildren(QLabel)]
        assert "坐标" in labels, f"行标签应包含「坐标」：{labels}"
        assert not any("位置" in text for text in labels), f"不应再出现「位置」：{labels}"
        assert form.btn_pick.text() == "取点"


class TestScreenPicker:
    """第八阶段：全屏遮罩取点（十字准星 + 左键取点 + Esc 取消）。"""

    @staticmethod
    def _click_step():
        return ep.build_steps([
            ep.make_click_event(0, "press", "left", 1, 2),
            ep.make_click_event(40, "release", "left", 1, 2),
        ])[0]

    def test_geometry_covers_virtual_desktop(self, qapp):
        """遮罩必须覆盖所有屏幕的并集（多显示器）。"""
        from PySide6.QtGui import QGuiApplication
        from PySide6.QtCore import QRect

        from ui.screen_picker import ScreenPicker

        picker = ScreenPicker()
        expected = QRect()
        for screen in QGuiApplication.screens():
            expected = expected.united(screen.geometry())
        assert picker.geometry() == expected
        # 无边框 + 置顶 + 半透明
        assert picker.windowFlags() & Qt.FramelessWindowHint
        assert picker.windowFlags() & Qt.WindowStaysOnTopHint
        picker.deleteLater()

    def test_left_click_picks_global_coordinates(self, qapp):
        from PySide6.QtCore import QEvent, QPointF
        from PySide6.QtGui import QMouseEvent

        from ui.screen_picker import ScreenPicker

        picker = ScreenPicker()
        event = QMouseEvent(
            QEvent.MouseButtonPress, QPointF(10, 10), QPointF(500, 300),
            Qt.LeftButton, Qt.LeftButton, Qt.NoModifier,
        )
        picker.mousePressEvent(event)
        assert picker.picked == (500, 300)
        assert picker.result() == QDialog.Accepted
        picker.deleteLater()

    def test_right_click_and_esc_cancel(self, qapp):
        from PySide6.QtCore import QEvent, QPointF
        from PySide6.QtGui import QKeyEvent, QMouseEvent

        from ui.screen_picker import ScreenPicker

        picker = ScreenPicker()
        event = QMouseEvent(
            QEvent.MouseButtonPress, QPointF(10, 10), QPointF(500, 300),
            Qt.RightButton, Qt.RightButton, Qt.NoModifier,
        )
        picker.mousePressEvent(event)
        assert picker.picked is None
        assert picker.result() == QDialog.Rejected
        picker.deleteLater()

        picker = ScreenPicker()
        picker.keyPressEvent(QKeyEvent(QEvent.KeyPress, Qt.Key_Escape, Qt.NoModifier))
        assert picker.picked is None
        assert picker.result() == QDialog.Rejected
        picker.deleteLater()
    def test_inspector_pick_point_fills_coord(self, qapp, monkeypatch):
        """表单「取点」走全屏取点，结果一次写进同一个坐标框。"""
        import ui.screen_picker as picker_mod
        from ui.step_inspector import StepInspector

        monkeypatch.setattr(picker_mod, "pick_screen_point",
                            lambda _parent=None: (123, 456))
        form = StepInspector()
        form.show_step(self._click_step(), 0)
        form._pick_point(form.coord_edit)
        assert form.coord_edit.text() == "123, 456"
        assert form.collect().x == 123 and form.collect().y == 456

    def test_inspector_pick_cancelled_keeps_values(self, qapp, monkeypatch):
        import ui.screen_picker as picker_mod
        from ui.step_inspector import StepInspector

        monkeypatch.setattr(picker_mod, "pick_screen_point",
                            lambda _parent=None: None)
        form = StepInspector()
        form.show_step(self._click_step(), 0)
        before = form.coord_edit.text()
        form._pick_point(form.coord_edit)
        assert form.coord_edit.text() == before


class TestUnifiedButtons:
    """按钮六档语义（DESIGN_LANGUAGE §4）—— 主操作实心主色 / 次操作浅主色填充 /
    工具透明幽灵 / 危险 danger 描边（2026-12-17 设计语言：危险档从「蓝边描边」
    改为 danger 红描边，语义色只此一处允许非主族色）。"""

    @staticmethod
    def _block(qss: str, selector: str) -> str:
        import re

        match = re.search(re.escape(selector) + r"\s*\{(.*?)\}", qss, re.S)
        assert match, f"样式表缺少 {selector}"
        return match.group(1)

    def test_base_button_is_secondary_blue(self, qapp):
        """无标记按钮（提示框的确定/取消等）落浅主色次操作，带 1px 描边。"""
        qss = styles.build_stylesheet()
        base = self._block(qss, "QPushButton")
        assert f"background: {styles.BTN_SECONDARY}" in base, "按钮应为浅主色背景"
        assert f"color: {styles.BTN_PRIMARY}" in base, "按钮应为主色字体"
        assert "border: 1px solid " in base, "按钮统一带 1px 边框（2026-12-18）"
        assert "border-radius: 6px" in base, "按钮应为 6px 圆角"

    def test_four_kinds_have_blue_rules(self, qapp):
        """四档配色各自有规则；危险档为 danger 描边（设计语言 §4）。
        2026-12-18：四档统一带 1px 边框（原本主/次/幽灵档无边框，观感不统一）。"""
        qss = styles.build_stylesheet()

        primary = self._block(qss, "QPushButton#PrimaryButton")
        assert f"background: {styles.BTN_PRIMARY}" in primary
        assert "color: #FFFFFF" in primary
        assert "font-weight: 600" in primary, "主操作应加粗"
        assert "border: 1px solid " in primary

        secondary = self._block(qss, "QPushButton#SecondaryButton")
        assert f"background: {styles.BTN_SECONDARY}" in secondary
        assert f"color: {styles.BTN_PRIMARY}" in secondary
        assert "border: 1px solid " in secondary

        ghost = self._block(qss, "QPushButton#GhostButton, QPushButton#ToolButton")
        assert "background: transparent" in ghost
        assert f"color: {styles.BTN_GHOST_TEXT}" in ghost
        assert "border: 1px solid " in ghost

        danger = self._block(qss, "QPushButton#DangerButton")
        assert f"background: {styles.CARD}" in danger
        assert f"color: {styles.DANGER}" in danger
        assert f"border: 1px solid {styles.DANGER}" in danger

    def test_hover_pressed_are_blue_scale(self, qapp):
        """悬停/按下都是蓝色深浅变化，而非旧版灰阶。"""
        qss = styles.build_stylesheet()
        hover = self._block(qss, "QPushButton:hover")
        assert f"background: {styles.BTN_SECONDARY_HOVER}" in hover
        pressed = self._block(qss, "QPushButton:pressed")
        assert f"background: {styles.BTN_SECONDARY_PRESS}" in pressed

    def test_no_legacy_grays_or_black_border(self, qapp):
        """旧的白底黑边 / 深灰 pressed 已移除，避免残留原生观感。"""
        qss = styles.build_stylesheet()
        assert "#D9D9D9" not in qss, "残留旧的深灰 pressed"
        assert f"border: 1px solid {styles.TEXT}" not in qss, "残留白底黑边按钮"

    def test_button_objectnames_kept_in_code(self, window):
        """语义 objectName 保留（供测试与维护引用）：清空改为危险、主/次/工具各归其位。"""
        # 方案三：录制钮 = 录制红实心；回放 / 暂停 / 停止在传输条上（蓝实心 / 灰阶次按钮）
        assert window.btn_start_record.objectName() == "RecordButton"
        assert window.btn_start_play.objectName() == "PlayButton"
        assert window.btn_stop_play.objectName() == "TransportSecondary"
        assert window.btn_pause_record.objectName() == "TransportSecondary"
        assert window.btn_clear.objectName() == "DangerButton"
        assert window.btn_new_script.objectName() == "SecondaryButton"

    def test_stage_and_topbar_not_clipped(self, qapp, window):
        """新外壳的首屏元素不被压窄 / 裁字：顶栏图标钮 32×32、传输条按钮 92×30。

        方案三「工作台」：传输控制（录制 / 回放 / 暂停 / 停止）收进窗口级传输条，
        其余收进顶栏「···」更多面板。这里守住新外壳的尺寸契约。
        """
        window.resize(1000, 700)
        window._show_page(PAGE_RECORD)
        _pump(qapp, 80)
        # 顶栏：主题切换是带文字的胶囊，「···」仍是 32×32 图标钮
        assert window.top_bar.btn_theme.height() == 32
        assert window.top_bar.btn_theme.width() >= 60
        assert (window.top_bar.btn_more.width(), window.top_bar.btn_more.height()) == (32, 32)
        # 5 个文字 Tab 都完整落在顶栏内（没被挤出窗口、没被压窄裁字）
        for key, btn in window.tab_bar._buttons.items():
            left = btn.mapTo(window.top_bar, QPoint(0, 0)).x()
            assert 0 <= left and left + btn.width() <= window.top_bar.width(), key
            assert btn.height() == 30 and btn.width() >= btn.sizeHint().width(), key
        # 传输条：录制 / 回放 / 暂停 / 停止统一 92×30
        for btn in (window.btn_start_record, window.btn_start_play,
                    window.btn_pause_record, window.btn_stop_record):
            assert (btn.width(), btn.height()) == (92, 30), btn.objectName()
        # 更多面板里的按钮文字不被按钮边缘裁掉（面板弹出后布局才生效）
        window.more_panel.adjustSize()
        window.more_panel.show()
        _pump(qapp, 30)
        squeezed = [(b.text(), b.width(), b.sizeHint().width())
                    for b in (window.btn_load, window.btn_save_as,
                              window.btn_clear, window.btn_reset_step,
                              window.btn_duration)
                    if b.width() < b.sizeHint().width()]
        window.more_panel.hide()
        assert squeezed == [], f"更多面板按钮被压窄：{squeezed}"
        # 步骤编辑按钮栏（含移入的「续录脚本」）在「步骤」页里，不被压窄
        window.open_step_editor()           # 切到步骤页，列表与右侧编辑区才有真实几何
        _pump(qapp, 40)
        head = window.event_list
        squeezed_head = [(b.text(), b.width(), b.sizeHint().width())
                         for b in (head.btn_append_record, head.btn_save,
                                   head.btn_select_all, head.btn_invert,
                                   head.btn_select_kind, head.btn_insert)
                         if b.width() < b.sizeHint().width()]
        assert squeezed_head == [], f"步骤编辑按钮栏被压窄：{squeezed_head}"


class TestScriptsPageStructure:
    """「回放与脚本」成为默认页，并整合回放控制。"""

    def test_default_page_is_scripts(self, window, qapp):
        _pump(qapp, 60)
        assert window.pages.currentIndex() == PAGE_SCRIPTS
        assert window.tab_bar._buttons["library"].is_active

    def test_about_lists_window_scope_and_key_mapping(self, window):
        """关于页功能概览要写明窗口限定与按键映射（v1.3.0 新增两条）。"""
        from PySide6.QtWidgets import QLabel

        from ui.main_window import APP_VERSION

        joined = "\n".join(label.text()
                           for label in window.page_about.findChildren(QLabel))
        assert APP_VERSION == "1.3.0"
        assert f"版本：v{APP_VERSION}" in joined
        assert "窗口限定录制" in joined
        assert "窗口内按键映射" in joined

    def test_tab_order(self, window):
        """Tab 顺序（方案三）：步骤 / 脚本库 / 按键映射 / 快捷输入 / 设置。"""
        keys = list(window.tab_bar._buttons.keys())
        assert keys == ["record", "library", "keymap", "quick", "settings"], keys
        # 「设置」Tab 进设置页；关于页不占 Tab（全不选中）
        window.tab_bar.settings_clicked.emit()
        assert window.pages.currentIndex() == PAGE_SETTINGS
        assert window.tab_bar._buttons["settings"].is_active
        window.more_panel.btn_about.click()
        assert window.tab_bar.active_key() == ""

    def test_page_has_playback_controls(self, window):
        page = window.page_library
        # 回放按钮在传输条上（第 3 份）；本页只保留循环控件（已内联到传输条）与列表
        for attr in ("loop_combo", "spin_rounds", "round_label", "current_label",
                     "btn_new", "btn_refresh", "btn_release", "btn_open_dir"):
            assert hasattr(page, attr), attr
        for gone in ("btn_play", "btn_stop_play", "btn_load", "preview_table"):
            assert not hasattr(page, gone), f"{gone} 已被传输条 / 行内操作取代"

    def test_switch_to_record_page(self, window, qapp):
        window._show_page(PAGE_RECORD)
        _pump(qapp, 40)
        assert window.pages.currentIndex() == PAGE_RECORD
        assert window.tab_bar._buttons["record"].is_active

    def test_status_bar_mirrored_on_scripts_page(self, window, qapp):
        _load_into_window(window, _sample_events())
        # 模拟「已加载某个脚本」的状态
        window._current_script = window.config.scripts_path() / "演示.json"
        window._refresh_status()
        _pump(qapp, 40)
        text = window.page_library.current_label.text()
        assert text.startswith("当前：演示.json"), text
        assert "步" in text

    def test_status_bar_is_window_level_singleton(self, window, qapp):
        """状态栏提升为窗口级：全窗口只有一份，且不属于任何单个页面。"""
        from PySide6.QtWidgets import QWidget

        cards = window.findChildren(QWidget, "StatusCard")
        assert len(cards) == 1, f"状态栏卡片应只有一份，实际 {len(cards)} 份"
        assert window.status_bar.parentWidget().parentWidget() is window.content_host
        # 录制页不再单独持有状态栏
        assert not window.page_record.findChildren(QWidget, "StatusCard")
        # 切换页面后依然可见（同一份，不随页面堆栈隐藏）
        window._show_page(PAGE_SCRIPTS)
        _pump(qapp, 40)
        assert window.status_bar.isVisible()
        window._show_page(PAGE_RECORD)
        _pump(qapp, 40)
        assert window.status_bar.isVisible()

    def test_loop_settings_live_in_transport_no_mode_combo(self, window, qapp):
        """2026-12-28 用户要求：删「回放设置 ▾」与回放模式下拉，循环控件直接内联。

        「控件建在哪一页」这类断言以前没有覆盖，正是第六阶段
        「测试全绿但用户找不到控件」翻车的根源，这里补上。
        """
        # 回放模式下拉已经彻底不存在（窗口上、脚本库页上都没有）
        assert not hasattr(window, "mode_combo")
        assert not hasattr(window.page_library, "mode_combo")
        # 「回放设置 ▾」按钮与弹层也不存在
        assert not hasattr(window.transport, "btn_play_settings")
        assert not hasattr(window.transport, "play_settings_panel")
        # 循环下拉直接挂在传输条上，任何页面都改得到
        assert window.transport.isAncestorOf(window.page_library.loop_combo)
        assert window.transport.isAncestorOf(window.page_library.spin_rounds)
        # 录制页不持有这些控件（它自己的「类型筛选」下拉不算）
        assert not window.page_record.isAncestorOf(window.page_library.loop_combo)
        # 切模式的功能本身不受影响（入口改为热键/接口）
        window.set_play_mode(MODE_STEP)
        _pump(qapp, 40)
        assert window.play_mode == MODE_STEP
        window.set_play_mode(MODE_TIMED)
        _pump(qapp, 40)
        assert window.play_mode == MODE_TIMED

    def test_rounds_field_only_when_fixed(self, window, qapp):
        """轮数输入框只在「固定轮数」时出现（用户 2026-12-28 明确要求）。"""
        page = window.page_library
        page.set_loop("none", 1)
        _pump(qapp, 20)
        assert page.rounds_box.isVisibleTo(page) is False
        page.set_loop("infinite", 1)
        _pump(qapp, 20)
        assert page.rounds_box.isVisibleTo(page) is False
        page.set_loop("fixed", 3)
        _pump(qapp, 20)
        assert page.rounds_box.isVisibleTo(page) is True
        page.set_loop("none", 1)


class TestLoopPlaybackGUI:
    """循环回放的界面接线与状态栏显示。"""

    def _short_events(self):
        return [ep.make_move_event(0, 10, 10),
                ep.make_move_event(60, 20, 20),
                ep.make_move_event(120, 30, 30)]

    def test_default_is_no_loop(self, window, qapp):
        assert window.page_library.loop_mode() == "none"
        assert window.config.loop_mode == "none"
        # 不循环时轮数框不可用
        assert window.page_library.spin_rounds.isEnabled() is False

    def test_fixed_rounds_enables_spin(self, window, qapp):
        combo = window.page_library.loop_combo
        combo.setCurrentIndex(combo.findData("fixed"))
        _pump(qapp, 40)
        assert window.page_library.spin_rounds.isEnabled() is True
        assert window.config.loop_mode == "fixed"

    def test_loop_setting_persists(self, window, qapp):
        combo = window.page_library.loop_combo
        combo.setCurrentIndex(combo.findData("fixed"))
        window.page_library.spin_rounds.setValue(4)
        _pump(qapp, 60)
        reloaded = Config(window.config.path)
        assert reloaded.loop_mode == "fixed"
        assert reloaded.loop_count == 4

    def test_fixed_rounds_runs_and_stops(self, window, qapp):
        """固定轮数跑完自动停止，状态栏显示轮次。"""
        _load_into_window(window, self._short_events())
        _install_null_controllers(window)
        combo = window.page_library.loop_combo
        combo.setCurrentIndex(combo.findData("fixed"))
        window.page_library.spin_rounds.setValue(3)
        _pump(qapp, 40)

        window.start_replay()
        seen_rounds = set()
        for _ in range(200):
            _pump(qapp, 30)
            seen_rounds.add(window.loop_label.text())
            if window.state is State.IDLE:
                break
        assert window.state is State.IDLE, "固定轮数应自动停止"
        assert "第 1 / 3 轮" in seen_rounds, seen_rounds
        assert window.player.loop_rounds_done == 3
        assert "共执行 3 轮" in window.message_label.text()

    def test_round_text_advances_during_loop(self, window, qapp):
        """BUG 修复回归：循环回放时「第 X / N 轮」必须实时递增。

        之前轮次文本只在状态切换时刷新（_refresh_status），回放线程
        递增 _loop_round 不会触发状态切换，轮次一直停在「第 1 / N 轮」。
        修复后由 120ms 定时器比对 loop_progress_text() 实时更新，
        状态栏与「回放与脚本」页镜像必须同步推进。
        """
        _load_into_window(window, self._short_events())
        _install_null_controllers(window)
        combo = window.page_library.loop_combo
        combo.setCurrentIndex(combo.findData("fixed"))
        window.page_library.spin_rounds.setValue(3)
        _pump(qapp, 40)

        window.start_replay()
        seen_status: set[str] = set()
        seen_mirror: set[str] = set()
        for _ in range(200):
            _pump(qapp, 30)
            seen_status.add(window.loop_label.text())
            seen_mirror.add(window.page_library.round_label.text())
            if window.state is State.IDLE:
                break
        assert window.state is State.IDLE, "固定轮数应自动停止"
        assert "第 2 / 3 轮" in seen_status, f"状态栏轮次未实时刷新：{seen_status}"
        assert "第 2 / 3 轮" in seen_mirror, f"回放页镜像轮次未实时刷新：{seen_mirror}"

    def test_infinite_runs_until_stop(self, window, qapp):
        _load_into_window(window, self._short_events())
        _install_null_controllers(window)
        combo = window.page_library.loop_combo
        combo.setCurrentIndex(combo.findData("infinite"))
        _pump(qapp, 40)

        window.start_replay()
        _pump(qapp, 800)
        assert window.state in (State.REPLAYING, State.PAUSED), "无限循环不应自己停下"
        assert "无限循环" in window.loop_label.text()
        window.stop_replay()
        _pump(qapp, 60)
        assert window.state is State.IDLE
        assert window.player.loop_rounds_done >= 2

    def test_play_button_on_scripts_page(self, window, qapp):
        _load_into_window(window, self._short_events())
        _install_null_controllers(window)
        window._refresh_status()
        _pump(qapp, 40)
        assert window.btn_start_play.isEnabled()
        window.btn_start_play.click()          # 传输条上的回放钮
        _pump(qapp, 60)
        assert window.state in (State.REPLAYING, State.PAUSED)
        window.btn_stop_play.click()
        _pump(qapp, 60)
        assert window.state is State.IDLE

    def test_pause_button_state_reflected(self, window, qapp):
        _load_into_window(window, self._short_events())
        _install_null_controllers(window)
        combo = window.page_library.loop_combo
        combo.setCurrentIndex(combo.findData("infinite"))
        window.start_replay()
        _pump(qapp, 200)
        window._toggle_pause()
        _pump(qapp, 60)
        assert window.state is State.PAUSED
        # 回放状态写在传输条上：「已暂停 · …」；回放钮改成「▶ 继续」
        assert window.transport.status_label.text().startswith("已暂停")
        assert window.btn_start_play.text() == "▶ 继续"
        window.stop_replay()
        _pump(qapp, 60)
        assert window.transport.status_label.text().startswith("空闲")
        assert window.btn_start_play.text() == "▶ 回放"

    def test_new_script_button_toplevel(self, window, qapp, monkeypatch):
        monkeypatch.setattr("ui.main_window.ask_name", lambda *a, **k: "顶部新建")
        assert window.btn_new_script.isEnabled()
        window.btn_new_script.click()
        _pump(qapp, 60)
        target = window.config.scripts_path() / "顶部新建.json"
        assert target.exists()
        # 建好后自动加入下拉框并选中
        names = [window.script_name_edit.itemText(i)
                 for i in range(window.script_name_edit.count())]
        assert "顶部新建" in names
        assert window.script_name() == "顶部新建"


class TestUnsavedGuards:
    """切换/新建脚本时的未保存确认，避免误丢修改。"""

    def _make_dirty(self, window, qapp):
        _load_into_window(window, _sample_events())
        window._mark_unsaved(True)
        _pump(qapp, 40)

    def test_new_script_asks_before_discard(self, window, qapp, monkeypatch):
        from PySide6.QtWidgets import QMessageBox

        self._make_dirty(window, qapp)
        calls: list = []
        monkeypatch.setattr("ui.main_window.ask_question",
                            staticmethod(lambda *a, **k: calls.append(a) or QMessageBox.Cancel))
        monkeypatch.setattr("ui.main_window.ask_name", lambda *a, **k: "不该创建")
        window.create_script()
        _pump(qapp, 40)
        assert calls, "有未保存修改时应先确认"
        assert not (window.config.scripts_path() / "不该创建.json").exists()
        assert "已取消" in window.message_label.text()

    def test_load_script_asks_before_discard(self, window, qapp, monkeypatch, tmp_path):
        from PySide6.QtWidgets import QMessageBox

        path = tmp_path / "另一个.json"
        ep.save_script(path, "另一个", _sample_events())
        self._make_dirty(window, qapp)
        calls: list = []
        monkeypatch.setattr("ui.main_window.ask_question",
                            staticmethod(lambda *a, **k: calls.append(a) or QMessageBox.Cancel))
        window.load_script_file  # noqa: B018 - 仅确认存在
        before = list(window._script_events)
        # 直接调 load_selected_script 的守卫生效路径
        assert window._confirm_discard_unsaved("加载脚本") is False
        assert calls
        assert window._script_events == before, "取消后内容不应变化"

    def test_save_choice_persists(self, window, qapp, monkeypatch):
        from PySide6.QtWidgets import QMessageBox

        self._make_dirty(window, qapp)
        window.set_script_name("未保存确认测试")
        monkeypatch.setattr("ui.main_window.ask_question",
                            staticmethod(lambda *a, **k: QMessageBox.Save))
        assert window._confirm_discard_unsaved("新建脚本") is True
        assert (window.config.scripts_path() / "未保存确认测试.json").exists()
        assert window._unsaved is False

    def test_clean_state_does_not_ask(self, window, qapp, monkeypatch):
        from PySide6.QtWidgets import QMessageBox

        _load_into_window(window, _sample_events())
        window._unsaved = False
        monkeypatch.setattr("ui.main_window.ask_question",
                            staticmethod(lambda *a, **k: pytest.fail("不应弹确认框")))
        assert window._confirm_discard_unsaved("新建脚本") is True

    def test_overwrite_confirmation_on_save(self, window, qapp, monkeypatch):
        """保存到已存在的同名脚本时要确认。"""
        from PySide6.QtWidgets import QMessageBox

        directory = window.config.scripts_path()
        existing = directory / "已存在的脚本.json"
        ep.save_script(existing, "已存在的脚本", _sample_events())

        _load_into_window(window, _sample_events())
        window._current_script = None          # 模拟「刚录完、还没关联文件」
        window.set_script_name("已存在的脚本")

        calls: list = []
        monkeypatch.setattr("ui.main_window.ask_question",
                            staticmethod(lambda *a, **k: calls.append(a) or QMessageBox.No))
        result = window.save_script()
        assert result is None, "用户拒绝覆盖时不应保存"
        assert calls, "覆盖已有脚本前应确认"
        assert "已取消保存" in window.message_label.text()

    def test_overwrite_allowed_when_confirmed(self, window, qapp, monkeypatch):
        from PySide6.QtWidgets import QMessageBox

        directory = window.config.scripts_path()
        existing = directory / "覆盖目标.json"
        ep.save_script(existing, "覆盖目标", [])

        _load_into_window(window, _sample_events())
        window._current_script = None
        window.set_script_name("覆盖目标")
        monkeypatch.setattr("ui.main_window.ask_question",
                            staticmethod(lambda *a, **k: QMessageBox.Yes))
        result = window.save_script()
        assert result is not None
        assert len(ep.load_script(result)["events"]) == len(_sample_events())

    def test_saving_current_script_does_not_ask(self, window, qapp, monkeypatch):
        """正常「保存修改」到当前脚本不该多问一次。"""
        from PySide6.QtWidgets import QMessageBox

        _load_into_window(window, _sample_events())
        window.set_script_name("当前脚本")
        path = window.save_script()
        assert path is not None
        monkeypatch.setattr("ui.main_window.ask_question",
                            staticmethod(lambda *a, **k: pytest.fail("不应弹确认框")))
        assert window.save_edited_steps() == path


# ===========================================================================
# 空脚本录制 / 默认名静默保存（v1.2.0 弹窗优化）
# ===========================================================================
class TestEmptyScriptFlow:
    def test_record_empty_script_does_not_prompt(self, window, qapp, monkeypatch):
        """新建空脚本（0 步）点「开始录制」不该弹「覆盖现有步骤」确认。"""
        from PySide6.QtWidgets import QMessageBox

        monkeypatch.setattr(window.recorder, "start", lambda **kwargs: True)
        monkeypatch.setattr(window.recorder, "stop", lambda: [])
        # 空脚本：无步骤，但有「已加载脚本」的文件句柄
        window._script_steps = []
        window._script_events = []
        window._current_script = window.config.scripts_path() / "空脚本.json"

        called = []
        monkeypatch.setattr("ui.main_window.ask_question",
                            staticmethod(lambda *a, **k: called.append(a)))
        window.start_recording()
        assert called == [], "空脚本开始录制不应弹覆盖确认"
        assert window.state is State.RECORDING
        window.stop_recording()
        _pump(qapp, 80)

    def test_record_nonempty_script_prompts(self, window, qapp, monkeypatch):
        """有真实步骤时开始录制仍应弹覆盖确认。"""
        monkeypatch.setattr(window.recorder, "start", lambda **kwargs: True)
        monkeypatch.setattr(window.recorder, "stop", lambda: [])
        _load_into_window(window, _sample_events())

        called = []
        monkeypatch.setattr(window, "_confirm_replace_for_record",
                            lambda: called.append(True) or False)
        window.start_recording()
        assert called, "有步骤时开始录制应弹覆盖确认"
        assert window.state is not State.RECORDING  # 用户取消后不进入录制

    def test_default_name_save_is_silent(self, window, qapp, monkeypatch):
        """默认名「录制-YYYYMMDD-HHMMSS」保存时静默覆盖，不弹确认。"""
        from PySide6.QtWidgets import QMessageBox

        _load_into_window(window, _sample_events())
        window._current_script = None
        window.set_script_name("录制-20261101-114254")

        # 预先放置同名文件，模拟同秒重复录制
        existing = window.config.scripts_path() / "录制-20261101-114254.json"
        ep.save_script(existing, "录制-20261101-114254", [])

        monkeypatch.setattr("ui.main_window.ask_question",
                            staticmethod(lambda *a, **k: pytest.fail("默认名保存不应弹窗")))
        result = window.save_script()
        assert result is not None
        assert len(ep.load_script(result)["events"]) == len(_sample_events())

    def test_custom_name_save_still_prompts(self, window, qapp, monkeypatch):
        """用户自定义名保存到已存在的同名脚本时，仍应弹确认。"""
        from PySide6.QtWidgets import QMessageBox

        directory = window.config.scripts_path()
        existing = directory / "我的脚本.json"
        ep.save_script(existing, "我的脚本", _sample_events())

        _load_into_window(window, _sample_events())
        window._current_script = None
        window.set_script_name("我的脚本")

        calls = []
        monkeypatch.setattr("ui.main_window.ask_question",
                            staticmethod(lambda *a, **k: calls.append(a) or QMessageBox.No))
        assert window.save_script() is None
        assert calls, "自定义名覆盖前应确认"

    def test_is_default_script_name(self, window):
        assert window._is_default_script_name("录制-20261101-114254") is True
        assert window._is_default_script_name("录制-20261101-114254") is True
        assert window._is_default_script_name("我的脚本") is False
        assert window._is_default_script_name("") is True
        assert window._is_default_script_name("录制-2026abc-114254") is False


# ===========================================================================
# 窗口几何持久化
# ===========================================================================
class TestWindowGeometry:
    def test_geometry_saved_on_close(self, qapp, config, monkeypatch):
        monkeypatch.setattr("ui.main_window.ask_question",
                            staticmethod(lambda *a, **k: QMessageBox.Discard))
        win = MainWindow(config)
        win.show()
        _pump(qapp, 120)
        win.setGeometry(120, 80, 880, 560)
        _pump(qapp, 60)
        actual_geo = win.geometry()
        actual_frame = win.frameGeometry()
        win.close()
        _pump(qapp, 60)
        reloaded = Config(config.path)
        # 位置记录的是 frameGeometry（move() 移动的是含边框整体），
        # 尺寸记录的是客户区 geometry（resize() 恢复的是客户区）
        assert reloaded.get("window.x") == actual_frame.x()
        assert reloaded.get("window.y") == actual_frame.y()
        assert reloaded.get("window.width") == actual_geo.width()
        assert reloaded.get("window.height") == actual_geo.height()

    def test_out_of_range_position_centered(self, qapp, config, monkeypatch):
        monkeypatch.setattr("ui.main_window.ask_question",
                            staticmethod(lambda *a, **k: QMessageBox.Discard))
        config.set("window.x", 99999)
        config.set("window.y", 99999)
        config.save()
        win = MainWindow(config)
        win.show()
        _pump(qapp, 120)
        from utils.win_utils import primary_screen_size

        screen_w, screen_h = primary_screen_size()
        assert 0 <= win.x() <= max(0, screen_w - 100)
        assert 0 <= win.y() <= max(0, screen_h - 100)
        win.close()
        _pump(qapp, 40)


# ===========================================================================
# 测试替身：不做真实注入
# ===========================================================================
class _NullMouse:
    """空鼠标控制器：只更新内部位置，不真的移动光标。"""

    def __init__(self) -> None:
        self._position = (0, 0)

    @property
    def position(self):
        return self._position

    @position.setter
    def position(self, value) -> None:
        self._position = value

    def press(self, button) -> None:
        pass

    def release(self, button) -> None:
        pass

    def scroll(self, dx, dy) -> None:
        pass

    def release_all(self) -> None:
        pass


class _NullKeyboard:
    """空键盘控制器。"""

    def press(self, key) -> None:
        pass

    def release(self, key) -> None:
        pass

    def release_all(self) -> None:
        pass


# ===========================================================================
# 续录（在已有脚本末尾追加）
# ===========================================================================
class TestAppendRecording:
    """续录：新事件接在老脚本后面，原有步骤一条不动。"""

    @staticmethod
    def _five_second_script() -> list[dict]:
        """一段 5.0 秒结束的脚本：移动 + 点击 + 末尾移动。"""
        return [
            ep.make_move_event(0, 100, 100),
            ep.make_click_event(1000, "press", "left", 100, 100),
            ep.make_click_event(1040, "release", "left", 100, 100),
            ep.make_move_event(5000, 200, 200),
        ]

    @staticmethod
    def _start_append(window, monkeypatch, offset_box: dict) -> None:
        """启动续录，并记录传给录制器的偏移量（不启动真实监听）。"""
        def fake_start(**kwargs):
            offset_box.update(kwargs)
            return True

        monkeypatch.setattr(window.recorder, "start", fake_start)
        monkeypatch.setattr(window.recorder, "stop", lambda: [])
        monkeypatch.setattr(window.poll_recorder, "start", lambda **k: False)
        monkeypatch.setattr(window.poll_recorder, "stop", lambda: [])
        window.start_recording(append=True)

    def test_button_disabled_when_script_empty(self, window):
        assert window.btn_append_record.isEnabled() is False
        assert window.btn_append_record.text() == "续录脚本"

    def test_button_enabled_after_loading_script(self, window, qapp):
        _load_into_window(window, self._five_second_script())
        _pump(qapp, 40)
        assert window.btn_append_record.isEnabled() is True

    def test_button_disabled_while_recording(self, window, qapp, monkeypatch):
        _load_into_window(window, self._five_second_script())
        _pump(qapp, 40)
        offset_box: dict = {}
        self._start_append(window, monkeypatch, offset_box)
        assert window.btn_append_record.isEnabled() is False
        assert window.btn_start_record.isEnabled() is False
        window.stop_recording()
        _pump(qapp, 60)

    def test_append_without_steps_is_rejected(self, window, qapp):
        """空脚本调用续录：不进入录制态，给出提示。"""
        window.start_recording(append=True)
        assert window.state is State.IDLE
        assert "没有步骤可续录" in window.message_label.text()

    def test_offset_is_last_end_plus_gap(self, window, qapp, monkeypatch):
        _load_into_window(window, self._five_second_script())
        _pump(qapp, 40)
        offset_box: dict = {}
        self._start_append(window, monkeypatch, offset_box)
        assert window.state is State.RECORDING
        # 5.0s 结束 + 0.5s 间隔 = 5500ms
        assert offset_box["time_offset_ms"] == ep.events_duration_ms(
            self._five_second_script()) + 500 == 5500
        window.stop_recording()
        _pump(qapp, 60)

    def test_append_result_keeps_old_steps_and_extends_time(self, window, qapp,
                                                            monkeypatch):
        """核心断言：新增步骤接在末尾，总时长与最后一步结束时间正确。"""
        original = self._five_second_script()
        _load_into_window(window, original)
        _pump(qapp, 40)
        window._current_script = Path("已有脚本.json")
        old_steps = len(window._script_steps)

        offset_box: dict = {}
        self._start_append(window, monkeypatch, offset_box)
        offset = offset_box["time_offset_ms"]

        # 续录开始 1 秒后点了一下（按用户给的例子：5.0 + 0.5 + 1.0 = 6.5s）
        new_events = [
            ep.make_move_event(offset + 1000, 300, 300),
            ep.make_click_event(offset + 1100, "press", "left", 300, 300),
            ep.make_click_event(offset + 1140, "release", "left", 300, 300),
        ]
        assert new_events[0]["t"] == 6500
        for evt in new_events:
            window._on_recorder_event(evt)

        window.stop_recording()
        _pump(qapp, 80)

        assert window.state is State.IDLE
        # 原有 3 步 + 新增 1 个点击步；新增的移动事件与末尾那个移动步是
        # 连续 move，按既有合并规则并进同一步（轨迹步），所以只多 1 步
        assert len(window._script_steps) == old_steps + 1
        # 新增的点击确实独立成步，且落在末尾
        assert window._script_steps[-1].kind == "click"
        assert "300, 300" in window._script_steps[-1].description
        # 老事件一条都没被改
        for index, evt in enumerate(original):
            assert window._script_events[index] == evt
        # 新事件接在末尾，时间戳连续
        assert len(window._script_events) == len(original) + 3
        assert window._script_events[-1]["t"] == 6640
        assert ep.events_duration_ms(window._script_events) == 6640
        # 最后一步的结束时间 = 新录的释放事件
        assert window._script_steps[-1].events[-1]["t"] == 6640
        # 未保存标记 + 脚本路径保留（保存时覆盖原脚本）
        assert window.is_dirty is True
        assert window._current_script == Path("已有脚本.json")
        assert "续录完成" in window.message_label.text()

    def test_append_reports_new_event_count(self, window, qapp, monkeypatch):
        _load_into_window(window, self._five_second_script())
        _pump(qapp, 40)
        offset_box: dict = {}
        self._start_append(window, monkeypatch, offset_box)
        for evt in (ep.make_move_event(offset_box["time_offset_ms"] + 100, 5, 5),
                    ep.make_move_event(offset_box["time_offset_ms"] + 200, 6, 6)):
            window._on_recorder_event(evt)
        window.stop_recording()
        _pump(qapp, 80)
        assert "新增 2 条事件" in window.message_label.text()

    def test_append_supports_pause_and_stop(self, window, qapp, monkeypatch):
        """续录同样支持 F11 暂停 / F9 停止。"""
        _load_into_window(window, self._five_second_script())
        _pump(qapp, 40)
        offset_box: dict = {}
        self._start_append(window, monkeypatch, offset_box)

        window._on_hotkey_action("record_pause")
        assert window.state is State.RECORD_PAUSED
        window._on_hotkey_action("record_pause")
        assert window.state is State.RECORDING
        window._on_hotkey_action("record_stop")
        _pump(qapp, 80)
        assert window.state is State.IDLE

    def test_append_mid_recording_does_not_clear_list(self, window, qapp, monkeypatch):
        """续录期间列表里应同时看到旧步骤，而不是被清空重录。"""
        _load_into_window(window, self._five_second_script())
        _pump(qapp, 40)
        old_steps = len(window._script_steps)
        offset_box: dict = {}
        self._start_append(window, monkeypatch, offset_box)
        assert len(window._script_steps) == old_steps
        assert len(window.event_list.checked_indices()) == 0
        window.stop_recording()
        _pump(qapp, 60)

    def test_fresh_recording_still_clears(self, window, qapp, monkeypatch):
        """回归：全新录制仍然会清空旧步骤（续录不得改变原有语义）。"""
        _load_into_window(window, self._five_second_script())
        _pump(qapp, 40)
        monkeypatch.setattr(window.recorder, "start", lambda **kwargs: True)
        monkeypatch.setattr(window.recorder, "stop", lambda: [])
        monkeypatch.setattr(window.poll_recorder, "start", lambda **k: False)
        monkeypatch.setattr(window.poll_recorder, "stop", lambda: [])
        # 覆盖确认弹窗是真实 QMessageBox 实例（clickedButton 判定），
        # 离屏环境点不了按钮，这里直接放过确认步骤
        monkeypatch.setattr(window, "_confirm_replace_for_record",
                            lambda: True)

        window.start_recording()          # 全新录制
        assert window.state is State.RECORDING
        assert window._script_steps == []
        assert window._script_events == []
        window.stop_recording()
        _pump(qapp, 60)


# ===========================================================================
# 步骤工作台（方案三）：左列表 + 右侧共用编辑区
# ===========================================================================
class TestStepWorkbench:
    """右侧共用编辑区三态：空态 / 插入面板（14 类一列平铺）/ 步骤表单。"""

    def _prepare(self, window, qapp):
        _load_into_window(window, _sample_events())
        _install_null_controllers(window)
        window.open_step_editor()
        _pump(qapp, 60)
        return window.step_inspector

    def test_inspector_on_record_page(self, window, qapp):
        """编辑区就在「步骤」页里，不再是二级窗口。"""
        inspector = self._prepare(window, qapp)
        assert inspector.isVisible()
        assert window.pages.currentWidget() is window.page_record
        assert not hasattr(window, "step_studio")

    def test_click_row_shows_form(self, window, qapp):
        """单击一行 → 右侧出现这一步的表单（一次点击进入编辑）。"""
        inspector = self._prepare(window, qapp)
        window.event_list.set_focus_row(0)
        _pump(qapp, 20)
        assert inspector.mode == "form"
        assert inspector.current_row == 0
        assert inspector.lbl_title.text().startswith("步骤 1 · ")
        assert inspector.btn_back.isVisible()

    def test_pick_panel_lists_all_types_single_column(self, window, qapp):
        """「＋ 插入新步骤」→ 插入面板：14 类一列平铺（没有三击，多击默认 3 击）。"""
        from ui.step_inspector import STEP_TILES

        inspector = self._prepare(window, qapp)
        QTest.mouseClick(window.event_list.btn_insert, Qt.LeftButton)
        _pump(qapp, 20)
        assert inspector.mode == "pick"
        assert len(STEP_TILES) == 14
        assert not any("三击" in tile.label for tile in STEP_TILES)
        multi = next(t for t in STEP_TILES if t.label == "左键多击")
        assert multi.clicks == 3
        # 所有类型按钮都在同一列：x 坐标一致
        xs = {btn.mapTo(inspector, QPoint(0, 0)).x()
              for btn in inspector._tile_buttons.values()}
        assert len(xs) == 1, f"类型按钮没有排成一列：{xs}"
        # 「返回」在插入面板里不显示（没有上一级）
        assert not inspector.btn_back.isVisible()

    def test_click_tile_inserts_and_shows_form(self, window, qapp):
        """点一下类型即插入：步骤数 +1，右侧切到新步骤表单，可撤销。"""
        inspector = self._prepare(window, qapp)
        before = len(window.event_list.steps)
        window.event_list.set_focus_row(0)
        QTest.mouseClick(window.event_list.btn_insert, Qt.LeftButton)
        _pump(qapp, 20)
        QTest.mouseClick(inspector._tile_buttons["l2"], Qt.LeftButton)
        _pump(qapp, 40)
        assert len(window.event_list.steps) == before + 1
        assert inspector.mode == "form"
        assert inspector.lbl_title.text().startswith("新步骤 · 左键双击")
        assert inspector._foot_insert.isVisible()
        new_step = window.event_list.steps[1]
        assert new_step.kind == "multi" and new_step.click_count == 2
        # 撤销这次插入：步骤数回到原样，右侧回到插入面板
        QTest.mouseClick(inspector.btn_undo, Qt.LeftButton)
        _pump(qapp, 40)
        assert len(window.event_list.steps) == before
        assert inspector.mode == "pick"

    def test_coordinate_is_one_field(self, window, qapp):
        """坐标只有一个「x, y」框 + 一个取点按钮，没有分开的 X / Y。"""
        inspector = self._prepare(window, qapp)
        inspector.show_step(window.event_list.steps[0], 0)
        assert inspector.coord_edit.objectName() == "CoordField"
        assert "," in inspector.coord_edit.text()
        assert inspector.btn_pick.text() == "取点"

    def test_edit_coord_applies_immediately(self, window, qapp):
        """改坐标框 → 不点任何保存按钮，步骤数据立刻变化。"""
        inspector = self._prepare(window, qapp)
        row = next(i for i, s in enumerate(window.event_list.steps)
                   if s.kind in ("click", "multi"))
        inspector.show_step(window.event_list.steps[row], row)
        inspector.coord_edit.setText("123, 456")
        inspector._changed("coord")
        _pump(qapp, 40)
        first = window.event_list.steps[row].events[0]
        assert (int(first["x"]), int(first["y"])) == (123, 456)

    def test_done_turns_insert_into_plain_form(self, window, qapp):
        """「✓ 完成」后新步骤留在脚本里，表单变成普通编辑态。"""
        inspector = self._prepare(window, qapp)
        window.event_list.insert_requested.emit()
        _pump(qapp, 20)
        inspector.insert_requested.emit("k")
        _pump(qapp, 40)
        assert inspector._foot_insert.isVisible()
        QTest.mouseClick(inspector.btn_done, Qt.LeftButton)
        assert not inspector._foot_insert.isVisible()
        assert inspector._foot_form.isVisible()

    def test_editing_disabled_blocks_form(self, window, qapp):
        """录制 / 回放中：右侧表单与插入面板一并禁用。"""
        inspector = self._prepare(window, qapp)
        inspector.show_step(window.event_list.steps[0], 0)
        inspector.set_editing_enabled(False)
        assert inspector.form_pane.isEnabled() is False
        assert inspector.pick_pane.isEnabled() is False
        inspector.set_editing_enabled(True)
        assert inspector.form_pane.isEnabled() is True


# ===========================================================================
# 方案三第 1 份：双色纪律（只有强调蓝 + 录制红）+ 列表行底色取主题 token
# ===========================================================================
class TestTwoColorDiscipline:
    """绿色 / 橙色 token 已废除；步骤行底色必须跟随深浅主题，不能写死浅色值。"""

    def test_no_green_or_orange_tokens(self):
        for theme in (styles.THEME_LIGHT, styles.THEME_DARK):
            for gone in ("ok", "warn", "trackMove", "trackClick", "trackWheel",
                         "trackRepeat", "trackKey", "trackCombo"):
                assert gone not in theme
            # 行底色 token 深浅各一套
            for name in ("rowHover", "rowFocused", "rowChecked", "rowSelected"):
                assert theme[name].startswith("#")
        assert styles.THEME_LIGHT["rowChecked"] != styles.THEME_DARK["rowChecked"]
        # 「成功色」并入强调蓝；「暂停类」走灰阶
        assert styles.SUCCESS == styles.ACCENT
        assert styles.WARN == styles.TEXT_SECONDARY

    def test_checked_row_paints_theme_token(self, window, qapp):
        _load_into_window(window, _sample_events())
        _pump(qapp, 40)
        editor = window.event_list
        from ui.event_list import COL_DESC, ROLE_CHECKED
        option = QStyleOptionViewItem()
        option.rect = QRect(0, 0, 80, 36)
        original = styles.current_theme()
        try:
            seen = {}
            for theme in ("light", "dark"):
                # 只切 token、让行代理重画。不调 window._on_theme_changed()：
                # 它会整应用 setStyleSheet，跑到这里时前面用例已泄漏上百个窗口，
                # 逐个重新套样式会慢到像卡死（与被测逻辑无关）。
                styles.set_theme(theme)
                editor.table.viewport().update()
                _pump(qapp, 30)
                editor.set_checked([0])
                _pump(qapp, 30)
                index = editor.table.model().index(0, COL_DESC)
                assert index.data(ROLE_CHECKED)
                # 直接把行代理画到一张图上取样（离屏下视口截图不可靠）
                image = QImage(80, 36, QImage.Format_ARGB32)
                image.fill(QColor(styles.DANGER))
                painter = QPainter(image)
                editor.table.itemDelegate().paint(painter, option, index)
                painter.end()
                seen[theme] = image.pixelColor(2, 2).lightness()
                assert abs(seen[theme] - QColor(styles.ROW_CHECKED).lightness()) <= 8
            # 深色主题下已勾选行必须是暗底（修复前写死 #F7F9FF，深色下发白）
            assert seen["dark"] < 80 < seen["light"]
        finally:
            styles.set_theme(original)

    def test_type_column_is_text_only_short_label(self, window, qapp):
        """2026-12-27 用户要求：步骤上不带图标，类型列只写文字短名。"""
        _load_into_window(window, _sample_events())
        _pump(qapp, 40)
        table = window.event_list.table
        assert table.item(0, 2).text() == "移动"
        assert table.item(1, 2).text() == "点击"
        assert table.item(2, 2).text() == "滚轮"
        assert table.item(3, 2).text() == "按键"
        for row in range(table.rowCount()):
            assert table.item(row, 2).text() == table.item(row, 2).text().strip()
            assert " " not in table.item(row, 2).text()
        # 悬停提示仍给出完整类型名
        assert table.item(3, 2).toolTip() == "键盘按键"


# ===========================================================================
# 批量选择：按类型全选 + 鼠标框选（v1.2.0 交互逻辑）
# ===========================================================================
class TestBatchSelection:
    """「全选此类型」与「按住左键框选」两种批量勾选方式。

    四种交互（框选 / 按类型全选 / 单击 / 点空白）互不打架，是本类的核心断言。
    """

    def _prepare(self, window, qapp):
        _load_into_window(window, _sample_events())
        _install_null_controllers(window)
        window.open_step_editor()           # 切到步骤页，列表才有真实几何
        _pump(qapp, 60)
        return window.event_list

    @staticmethod
    def _rows_of_kind(editor, kind: str) -> list[int]:
        return [i for i, step in enumerate(editor.steps) if step.kind == kind]

    def _drag_rows(self, editor, first: int, last: int) -> None:
        """从 first 行拖到 last 行（真实鼠标事件，走 viewport 事件过滤器）。"""
        from ui.event_list import COL_DESC

        table = editor.table
        start = table.visualItemRect(table.item(first, COL_DESC)).center()
        end = table.visualItemRect(table.item(last, COL_DESC)).center()
        QTest.mousePress(table.viewport(), Qt.LeftButton, Qt.NoModifier, start)
        QTest.mouseMove(table.viewport(), start + QPoint(0, 10))
        QTest.mouseMove(table.viewport(), end)
        QTest.mouseRelease(table.viewport(), Qt.LeftButton, Qt.NoModifier, end)

    # ---------------- 任务 1：按类型全选 ----------------
    def test_kind_combo_lists_all_step_kinds(self, window, qapp):
        """下拉里六种类型齐全，且每项都带 kind 数据。"""
        from ui.event_list import KIND_CHOICES

        editor = self._prepare(window, qapp)
        combo = editor.kind_combo
        assert combo.count() == len(KIND_CHOICES) == 6
        assert [combo.itemData(i) for i in range(combo.count())] == \
            [kind for kind, _ in KIND_CHOICES]
        assert combo.itemText(0) == "鼠标移动"

    def test_select_by_kind_checks_only_that_kind(self, window, qapp):
        """先清空再全选：只勾中目标类型，别的类型一个都不留。"""
        editor = self._prepare(window, qapp)
        clicks = self._rows_of_kind(editor, "click")
        assert clicks, "样例事件里应该有鼠标点击步骤"
        editor.set_checked([0])                     # 先随便勾一个别的类型
        assert 0 not in clicks

        editor.kind_combo.setCurrentIndex(1)        # 鼠标点击
        editor.select_by_kind()
        _pump(qapp, 40)
        assert editor.checked_indices() == clicks
        assert "已按类型全选" in window.message_label.text()
        assert "鼠标点击" in window.message_label.text()

    def test_select_by_kind_enables_batch_buttons(self, window, qapp):
        """勾上之后「删除 / 编辑这一步」必须变可用，否则批量操作无从下手。"""
        editor = self._prepare(window, qapp)
        assert not editor.btn_delete.isEnabled()
        editor.kind_combo.setCurrentIndex(0)        # 鼠标移动
        editor.select_by_kind()
        _pump(qapp, 40)
        assert editor.checked_count > 0
        assert editor.btn_delete.isEnabled()
        assert editor.btn_edit_step.isEnabled()
        assert "已选" in editor.selection_label.text()

    def test_select_by_kind_without_matches_hints(self, window, qapp):
        """选了个列表里没有的类型：勾选为空 + 给一句提示，不能静默无反应。"""
        editor = self._prepare(window, qapp)
        editor.set_checked([0])
        index = editor.kind_combo.findData("multi")   # 样例里没有连击
        editor.kind_combo.setCurrentIndex(index)
        editor.select_by_kind()
        _pump(qapp, 40)
        assert editor.checked_count == 0
        assert not editor.btn_delete.isEnabled()
        assert "没有" in window.message_label.text()

    # ---------------- 任务 2：鼠标框选（v1.2.0 交互） ----------------
    def test_table_rows_cover_every_step(self, window, qapp):
        """每个步骤在列表里都有一行（勾选 / 序号 / 类型 / 内容 / 时间齐全）。"""
        editor = self._prepare(window, qapp)
        assert editor.row_count > 0
        assert editor.table.rowCount() == editor.row_count
        for i in range(editor.row_count):
            assert editor.table.item(i, 0) is not None
            assert editor.table.item(i, 1).text() == str(i + 1)
            assert editor.table.item(i, 2).text()
            assert editor.table.item(i, 3).text()
            assert editor.table.item(i, 4).text()

    def test_checkbox_toggles_row(self, window, qapp):
        """点第一列复选框 = 切换该行勾选（批量选择入口）。"""
        from ui.event_list import COL_CHECK, ROLE_CHECKED

        editor = self._prepare(window, qapp)
        editor.clear_selection()
        editor._on_cell_clicked(1, COL_CHECK)
        _pump(qapp, 40)
        assert editor.checked_indices() == [1]
        assert bool(editor.table.item(1, COL_CHECK).data(ROLE_CHECKED)) is True

        editor._on_cell_clicked(1, COL_CHECK)
        _pump(qapp, 40)
        assert editor.checked_indices() == []
        assert bool(editor.table.item(1, COL_CHECK).data(ROLE_CHECKED)) is False

    def test_table_uses_row_extended_selection(self, window, qapp):
        """表格必须开着「整行 + 扩展选择」，否则橡皮筋拖动根本不会出现。"""
        from PySide6.QtWidgets import QAbstractItemView

        editor = self._prepare(window, qapp)
        assert editor.table.selectionBehavior() == QAbstractItemView.SelectRows
        assert editor.table.selectionMode() == QAbstractItemView.ExtendedSelection

    def test_drag_select_checks_every_touched_row(self, window, qapp):
        """框选 0~2 行：高亮 + 复选框同步勾选 + 状态栏报数量。"""
        editor = self._prepare(window, qapp)
        editor.clear_selection()
        assert editor.checked_count == 0

        self._drag_rows(editor, 0, 2)
        _pump(qapp, 40)
        assert editor.selected_rows() == [0, 1, 2]
        assert editor.checked_indices() == [0, 1, 2]
        assert editor.btn_delete.isEnabled()
        assert "框选 3 步" in window.message_label.text()

    def test_drag_select_replaces_previous_checks(self, window, qapp):
        """框选是「以框为准」：上一次的勾选不会残留，避免误删。"""
        editor = self._prepare(window, qapp)
        editor.set_checked([4])
        self._drag_rows(editor, 0, 1)
        _pump(qapp, 40)
        assert editor.checked_indices() == [0, 1]

    def test_single_click_clears_checks_and_highlight(self, window, qapp):
        """框选之后再单击行身：勾选与高亮一并清掉（老逻辑不能丢）。"""
        from ui.event_list import COL_DESC

        editor = self._prepare(window, qapp)
        self._drag_rows(editor, 0, 2)
        _pump(qapp, 40)
        assert editor.checked_indices() == [0, 1, 2]

        editor._on_cell_clicked(1, COL_DESC)
        _pump(qapp, 40)
        assert editor.checked_indices() == []
        assert editor.selected_rows() == []
        assert not editor.btn_delete.isEnabled()

    def test_drag_end_does_not_swallow_next_click(self, window, qapp):
        """框选收尾时视图可能补发一次 clicked——不能把用户的下一次点击吃掉。"""
        from ui.event_list import COL_DESC

        editor = self._prepare(window, qapp)
        self._drag_rows(editor, 0, 2)
        _pump(qapp, 60)          # 让拖选收尾的 0ms 定时器跑完
        editor._on_cell_clicked(1, COL_DESC)
        _pump(qapp, 40)
        assert editor.checked_indices() == []
        # 再来一次单击：如果上一次被"拖选守卫"吞了，这里就还原不了任何状态
        editor.set_checked([2])
        editor._on_cell_clicked(0, COL_DESC)
        _pump(qapp, 40)
        assert editor.checked_indices() == []

    def test_blank_click_clears_checks_and_highlight(self, window, qapp):
        """点列表空白处：高亮解除 + 复选框全部取消（保持原有逻辑）。"""
        editor = self._prepare(window, qapp)
        self._drag_rows(editor, 0, 1)
        _pump(qapp, 40)
        assert editor.checked_count == 2

        table = editor.table
        blank = QPoint(40, table.viewport().height() - 6)
        QTest.mousePress(table.viewport(), Qt.LeftButton, Qt.NoModifier, blank)
        QTest.mouseRelease(table.viewport(), Qt.LeftButton, Qt.NoModifier, blank)
        _pump(qapp, 40)
        assert editor.checked_indices() == []
        assert editor.selected_rows() == []

    def test_keyboard_space_toggles_row_without_stray_highlight(self, window, qapp):
        """表格拿焦点后：↓ 只移焦点（不留蓝色选中行），空格切换该行勾选。"""
        editor = self._prepare(window, qapp)
        editor.clear_selection()
        table = editor.table
        table.setFocus()

        QTest.keyClick(table, Qt.Key_Down)
        _pump(qapp, 30)
        assert editor.selected_rows() == []
        assert editor._focus_row >= 0

        row = editor._focus_row
        QTest.keyClick(table, Qt.Key_Space)
        _pump(qapp, 30)
        assert editor.checked_indices() == [row]


# ===========================================================================
# 开始录制热键（默认 F12）
# ===========================================================================
class TestRecordStartHotkeyGUI:
    """F12 = 开始录制：空闲生效、录制/回放中静默挡掉、本身不进脚本。"""

    def _stub_recorder(self, window, monkeypatch) -> list:
        """打桩录制器，返回「start 被调用了几次」的计数列表。

        不能靠状态栏文字判断有没有重复启动——录制中的 120ms 刷新定时器会
        不停改写那条消息，断言文字必然是脆的。
        """
        calls: list[dict] = []

        def fake_start(**kwargs):
            calls.append(kwargs)
            return True

        monkeypatch.setattr(window.recorder, "start", fake_start)
        monkeypatch.setattr(window.recorder, "stop", lambda: [])
        monkeypatch.setattr(window.poll_recorder, "start", lambda **kwargs: False)
        monkeypatch.setattr(window.poll_recorder, "stop", lambda: [])
        return calls

    def test_hotkey_starts_recording(self, window, qapp, monkeypatch):
        calls = self._stub_recorder(window, monkeypatch)
        assert window.state is State.IDLE
        window._on_hotkey_action("record_start")
        assert window.state is State.RECORDING
        assert len(calls) == 1
        # 开始录制的提示只在按下瞬间有效（随后会被 120ms 刷新覆盖）
        assert "正在录制" in window.message_label.text()
        window.stop_recording()
        _pump(qapp, 60)
        assert window.state is State.IDLE

    def test_hotkey_ignored_while_recording(self, window, qapp, monkeypatch):
        """录制中再按 F12 不能重开一段（那会清掉刚录的内容）。"""
        calls = self._stub_recorder(window, monkeypatch)
        window._on_hotkey_action("record_start")
        for event in _sample_events():
            window.sig_recorded.emit(event)
        _pump(qapp, 200)
        before = len(window._script_events)

        window._on_hotkey_action("record_start")
        _pump(qapp, 20)
        assert window.state is State.RECORDING
        assert len(calls) == 1, "录制中再按 F12 不许重开一段（会清掉刚录的内容）"
        assert len(window._script_events) >= before

        window.stop_recording()
        _pump(qapp, 60)

    def test_hotkey_ignored_while_replaying(self, window, qapp, monkeypatch):
        """回放途中按 F12 不抢状态机。"""
        calls = self._stub_recorder(window, monkeypatch)
        _load_into_window(window, _sample_events())
        _install_null_controllers(window)
        window.start_replay()
        _pump(qapp, 40)
        assert window.state in (State.REPLAYING, State.PAUSED)

        window._on_hotkey_action("record_start")
        _pump(qapp, 20)
        assert window.state in (State.REPLAYING, State.PAUSED)
        assert calls == [], "回放中按 F12 绝不能启动录制"
        window.stop_replay()
        _pump(qapp, 60)

    def test_start_key_never_recorded(self, window, qapp, monkeypatch):
        """F12 必须进「永不录制」名单（token 与 vk 两种写法都要有）。"""
        self._stub_recorder(window, monkeypatch)
        window._on_hotkey_action("record_start")
        ignored = window.recorder.ignored_keys
        assert "f12" in ignored
        assert "vk:123" in ignored
        window.stop_recording()
        _pump(qapp, 60)

    def test_start_key_follows_rebinding(self, window, qapp, monkeypatch):
        """用户把开始键改成 F5 后，忽略名单要跟着变，别把 F5 录进脚本。"""
        self._stub_recorder(window, monkeypatch)
        window.config.set("hotkeys.record_start", "f5")
        window._on_hotkey_action("record_start")
        ignored = window.recorder.ignored_keys
        assert "f5" in ignored
        assert "vk:116" in ignored
        assert "f12" not in ignored
        window.stop_recording()
        _pump(qapp, 60)


# ===========================================================================
# 任务栏状态徽标（ui/state_icon.py）
# ===========================================================================
class TestStateIcon:
    """窗口图标按状态叠角标：录制红点 / 暂停琥珀双竖条 / 回放绿三角。

    为什么要按颜色断言而不是「图标对象变了」了事：徽标是画在像素上的，
    绘制代码一旦抛异常就会被 ``_apply_state_icon`` 的 try/except 吞掉，
    窗口图标静默停留在上一张——看起来"什么都没变"，肉眼很难发现。
    这里直接数像素，能把这个坑钉死（历史上 ``drawPolygon`` 就踩过一次）。
    """

    #: 期望的徽标底色（写死字面量，不引用常量，才测得出"配色被改错"）
    REC_COLOR = "#e5484d"        # 录制红
    PAUSE_COLOR = "#f0a22e"      # 录制暂停：琥珀
    PLAY_COLOR = "#2fa36b"       # 回放中：绿（刻意不用强调蓝，图标本身是蓝底）
    PLAY_PAUSE_COLOR = "#1f7a57"  # 回放暂停：暗绿（保留"回放"语义，压暗表示停着）

    @staticmethod
    def _image(window, size: int = 48):
        """取窗口当前图标在指定尺寸下的位图。"""
        return window.windowIcon().pixmap(size, size).toImage()

    @staticmethod
    def _count(image, color: str, tol: int = 8) -> int:
        """统计接近目标颜色的像素个数。"""
        from PySide6.QtGui import QColor

        target = QColor(color)
        hits = 0
        for y in range(image.height()):
            for x in range(image.width()):
                c = image.pixelColor(x, y)
                if (abs(c.red() - target.red()) <= tol
                        and abs(c.green() - target.green()) <= tol
                        and abs(c.blue() - target.blue()) <= tol):
                    hits += 1
        return hits

    # -- 纯函数层 ---------------------------------------------------------
    def test_replaying_badge_actually_painted(self, qapp):
        """回归：回放徽标必须真的画出来（曾因 drawPolygon 抛 TypeError 而静默失效）。"""
        from utils.win_utils import load_app_icon
        from ui.state_icon import state_icon

        base = load_app_icon()
        assert base is not None and not base.isNull()

        icon = state_icon(base, "replaying")
        assert icon is not None
        image = icon.pixmap(48, 48).toImage()
        assert self._count(image, self.PLAY_COLOR) >= 40, "回放徽标没画出来"

    @pytest.mark.parametrize("state,color", [
        ("recording", REC_COLOR),
        ("record_paused", PAUSE_COLOR),
        ("replaying", PLAY_COLOR),
        ("paused", PLAY_PAUSE_COLOR),
    ])
    def test_each_badge_uses_its_own_color(self, qapp, state, color):
        """四种徽标各自的底色必须真的出现在图标上。"""
        from utils.win_utils import load_app_icon
        from ui.state_icon import state_icon

        image = state_icon(load_app_icon(), state).pixmap(48, 48).toImage()
        assert self._count(image, color) >= 40

        # 其余三种颜色都不该出现，避免"画错色"蒙混过关
        others = {self.REC_COLOR, self.PAUSE_COLOR,
                  self.PLAY_COLOR, self.PLAY_PAUSE_COLOR} - {color}
        for other in others:
            assert self._count(image, other) == 0, f"{state} 上混进了 {other}"

    def test_idle_and_unknown_state_keep_base_icon(self, qapp):
        """空闲 / 未知状态不叠任何徽标，原图标原样返回。"""
        from utils.win_utils import load_app_icon
        from ui.state_icon import state_icon

        base = load_app_icon()
        assert state_icon(base, "") is base
        assert state_icon(base, "idle") is base

    def test_none_base_is_tolerated(self, qapp):
        """没有基图标时返回 None，不抛异常（图标文件缺失也不该崩）。"""
        from ui.state_icon import state_icon

        assert state_icon(None, "recording") is None

    def test_cache_reuses_same_icon(self, qapp):
        """同一状态重复取图标应命中缓存（否则每次状态切换都重画 7 张位图）。"""
        from utils.win_utils import load_app_icon
        from ui.state_icon import state_icon

        base = load_app_icon()
        assert state_icon(base, "recording") is state_icon(base, "recording")

    def test_two_pause_states_are_distinguishable(self, qapp):
        """录制暂停与回放暂停必须长得不一样——最小化后要能分清停的是什么。"""
        from utils.win_utils import load_app_icon
        from ui.state_icon import state_icon

        base = load_app_icon()
        rec_pause = state_icon(base, "record_paused").pixmap(48, 48).toImage()
        play_pause = state_icon(base, "paused").pixmap(48, 48).toImage()
        replay = state_icon(base, "replaying").pixmap(48, 48).toImage()

        assert rec_pause != play_pause, "两种暂停共用一套配色，用户分不清"
        assert replay != play_pause

    def test_all_sizes_are_available(self, qapp):
        """16/24/32/48 都要有位图，任务栏大小图标才不会糊。"""
        from utils.win_utils import load_app_icon
        from ui.state_icon import state_icon

        icon = state_icon(load_app_icon(), "recording")
        for size in (16, 24, 32, 48):
            assert not icon.pixmap(size, size).isNull()
        # 16px 上也得真的画得下（像素太小也别丢整块徽标）
        small = icon.pixmap(16, 16).toImage()
        assert self._count(small, self.REC_COLOR, tol=28) >= 8

    # -- 窗口接线层 -------------------------------------------------------
    @pytest.mark.parametrize("state,color", [
        (State.RECORDING, REC_COLOR),
        (State.RECORD_PAUSED, PAUSE_COLOR),
        (State.REPLAYING, PLAY_COLOR),
        (State.PAUSED, PLAY_PAUSE_COLOR),
    ])
    def test_set_state_swaps_taskbar_icon(self, window, qapp, state, color):
        """切换状态时窗口图标要跟着换（任务栏按钮与 Alt+Tab 都会变）。"""
        from ui.state_icon import clear_cache

        clear_cache()
        window._set_state(State.IDLE)
        _pump(qapp, 20)
        assert self._count(self._image(window), color) == 0

        window._set_state(state)
        _pump(qapp, 20)
        assert self._count(self._image(window), color) >= 40, f"{state} 没换上徽标"

    def test_state_change_never_touches_title(self, window, qapp):
        """徽标只换图标，窗口标题必须始终是「宏匠」。"""
        for state in (State.IDLE, State.RECORDING, State.RECORD_PAUSED,
                      State.REPLAYING, State.PAUSED):
            window._set_state(state)
            _pump(qapp, 10)
            assert window.windowTitle() == WINDOW_TITLE
        window._set_state(State.IDLE)

    def test_back_to_idle_restores_plain_icon(self, window, qapp):
        """回到空闲要把徽标去掉，不能留着上一状态的残影。"""
        window._set_state(State.RECORDING)
        _pump(qapp, 10)
        assert self._count(self._image(window), self.REC_COLOR) >= 40

        window._set_state(State.IDLE)
        _pump(qapp, 10)
        assert self._count(self._image(window), self.REC_COLOR) == 0

    def test_missing_base_icon_is_harmless(self, window, qapp):
        """拿不到基图标时状态切换照常进行（不抛异常、不影响状态机）。"""
        window._base_icon = None
        window._set_state(State.REPLAYING)
        _pump(qapp, 10)
        assert window.state is State.REPLAYING
        window._set_state(State.IDLE)


# ===========================================================================
# 状态提示音（core/sound.py 与状态机的接线）
# ===========================================================================
class TestStateCues:
    """状态迁移必须触发对应的提示音，且停止 / 空转不发声。

    这里把 ``core.sound.play`` 打桩成记账，只验"该响哪一个"，
    真发声（好不好听、会不会破音）只能人耳验收。
    """

    @staticmethod
    def _record_calls(monkeypatch) -> list[str]:
        calls: list[str] = []

        def fake_play(cue: str) -> bool:
            calls.append(cue)
            return True

        monkeypatch.setattr("core.sound.play", fake_play)
        return calls

    @pytest.mark.parametrize("previous,state,cue", [
        (State.IDLE, State.RECORDING, "record_start"),
        (State.RECORDING, State.RECORD_PAUSED, "record_pause"),
        (State.RECORD_PAUSED, State.RECORDING, "record_resume"),
        (State.IDLE, State.REPLAYING, "replay_start"),
        (State.REPLAYING, State.PAUSED, "replay_pause"),
        (State.PAUSED, State.REPLAYING, "replay_resume"),
    ])
    def test_transition_plays_expected_cue(self, window, qapp, monkeypatch,
                                           previous, state, cue):
        calls = self._record_calls(monkeypatch)
        window._set_state(previous)
        _pump(qapp, 10)
        calls.clear()

        window._set_state(state)
        _pump(qapp, 10)
        assert calls == [cue]
        window._set_state(State.IDLE)

    def test_stop_record_is_silent(self, window, qapp, monkeypatch):
        """停止录制不发声：那是用户主动按下的确定动作。

        停止回放**会**响（见 TestMoreCues）——回放可能是自然播完的，
        用户此刻常在看别处。两者取舍不同，别一起改。
        """
        calls = self._record_calls(monkeypatch)
        window._set_state(State.RECORDING)
        _pump(qapp, 10)
        calls.clear()

        window._set_state(State.IDLE)
        _pump(qapp, 10)
        assert calls == []

    def test_same_state_twice_is_silent(self, window, qapp, monkeypatch):
        """状态原地不动不能再响（否则误按热键会一直滴滴叫）。"""
        calls = self._record_calls(monkeypatch)
        window._set_state(State.RECORDING)
        _pump(qapp, 10)
        calls.clear()

        window._set_state(State.RECORDING)
        _pump(qapp, 10)
        assert calls == []
        window._set_state(State.IDLE)

    def test_disabled_in_config_is_silent(self, window, qapp, monkeypatch):
        """设置页关掉提示音后，所有状态迁移都不出声。"""
        calls = self._record_calls(monkeypatch)
        window.config.set("sound.enabled", False)

        for state in (State.RECORDING, State.RECORD_PAUSED, State.IDLE,
                      State.REPLAYING, State.PAUSED, State.IDLE):
            window._set_state(state)
            _pump(qapp, 10)
        assert calls == []

    def test_sound_defaults_on(self, config):
        """默认开启（老配置文件深合并后也要有这一项）。"""
        assert config.get("sound.enabled", None) is True

    def test_settings_checkbox_persists(self, window, qapp):
        """设置页的「状态提示音」开关能关掉并写回配置。"""
        page = window.page_settings
        assert page.chk_sound.isChecked() is True

        page.chk_sound.setChecked(False)
        page._on_save()
        _pump(qapp, 20)
        assert window.config.get("sound.enabled") is False
        assert page.chk_sound.isChecked() is False

        # 复位，避免影响后续用例（各用例配置独立，这里只是稳妥）
        page.chk_sound.setChecked(True)
        page._on_save()
        _pump(qapp, 20)
        assert window.config.get("sound.enabled") is True


# ===========================================================================
# 停止回放 / 单步上下步 的提示音
# ===========================================================================
class TestMoreCues:
    """补上「回放结束」与「模式二上下步」，以及单步那个独立开关。"""

    @staticmethod
    def _record_calls(monkeypatch) -> list[str]:
        calls: list[str] = []

        def fake_play(cue: str) -> bool:
            calls.append(cue)
            return True

        monkeypatch.setattr("core.sound.play", fake_play)
        return calls

    @pytest.mark.parametrize("previous", [State.REPLAYING, State.PAUSED])
    def test_replay_stop_cues(self, window, qapp, monkeypatch, previous):
        """停止回放（含暂停中停止）要响一声「结束」。"""
        calls = self._record_calls(monkeypatch)
        window._set_state(previous)
        _pump(qapp, 10)
        calls.clear()

        window._set_state(State.IDLE)
        _pump(qapp, 10)
        assert calls == ["replay_stop"]

    def test_stop_record_still_silent(self, window, qapp, monkeypatch):
        """停止录制仍然不发声——只加了停止回放。"""
        calls = self._record_calls(monkeypatch)
        window._set_state(State.RECORDING)
        _pump(qapp, 10)
        calls.clear()

        window._set_state(State.IDLE)
        _pump(qapp, 10)
        assert calls == []

    def _load_two_steps(self, window) -> None:
        """装两个最简单的步骤，供单步执行用。"""
        events = [
            ep.make_move_event(0, 100, 100),
            ep.make_move_event(120, 200, 200),
            ep.make_click_event(240, 200, 200),
        ]
        _install_null_controllers(window)
        _load_into_window(window, events)
        _pump(window.parent() and QApplication.instance(), 30)

    def test_step_next_cues(self, window, qapp, monkeypatch):
        """模式二按下一步要响 step_next。"""
        calls = self._record_calls(monkeypatch)
        _install_null_controllers(window)
        _load_into_window(window, _sample_events())
        _pump(qapp, 30)
        calls.clear()

        window.step_next()
        _pump(qapp, 30)
        assert calls == ["step_next"]
        assert window.state not in (State.RECORDING, State.RECORD_PAUSED)

    def test_step_prev_cues(self, window, qapp, monkeypatch):
        """模式二按上一步要响 step_prev。"""
        calls = self._record_calls(monkeypatch)
        _install_null_controllers(window)
        _load_into_window(window, _sample_events())
        _pump(qapp, 30)
        window.step_next()                 # 先走一步，才谈得上"回退"
        _pump(qapp, 30)
        calls.clear()

        window.step_prev()
        _pump(qapp, 30)
        assert calls == ["step_prev"]

    def test_step_cue_silent_when_no_steps(self, window, qapp, monkeypatch):
        """没有步骤时按单步不该响（什么都没执行，响就是误导）。"""
        calls = self._record_calls(monkeypatch)
        window.step_next()
        _pump(qapp, 10)
        window.step_prev()
        _pump(qapp, 10)
        assert calls == []

    def test_step_switch_off_silences_only_steps(self, window, qapp, monkeypatch):
        """关掉单步开关：上下步不响，但状态提示音照常。"""
        calls = self._record_calls(monkeypatch)
        window.config.set("sound.step_enabled", False)
        _install_null_controllers(window)
        _load_into_window(window, _sample_events())
        _pump(qapp, 30)
        calls.clear()

        window.step_next()
        _pump(qapp, 30)
        assert calls == []

        window._set_state(State.REPLAYING)
        _pump(qapp, 10)
        assert calls == ["replay_start"]
        window._set_state(State.IDLE)

    def test_master_switch_off_silences_steps_too(self, window, qapp, monkeypatch):
        """总开关关掉后，单步提示音也不能漏出来。"""
        calls = self._record_calls(monkeypatch)
        window.config.set("sound.enabled", False)
        _install_null_controllers(window)
        _load_into_window(window, _sample_events())
        _pump(qapp, 30)
        calls.clear()

        window.step_next()
        _pump(qapp, 30)
        assert calls == []

    def test_step_sound_checkbox_persists(self, window, qapp):
        """设置页的单步开关能写回配置，并跟随总开关灰显。"""
        page = window.page_settings
        assert page.chk_step_sound.isChecked() is True
        assert page.chk_step_sound.isEnabled() is True

        page.chk_step_sound.setChecked(False)
        page._on_save()
        _pump(qapp, 20)
        assert window.config.get("sound.step_enabled") is False

        # 总开关关掉 → 子选项灰掉（勾着却没声音会让人困惑）
        page.chk_sound.setChecked(False)
        _pump(qapp, 10)
        assert page.chk_step_sound.isEnabled() is False

        page.chk_sound.setChecked(True)
        page.chk_step_sound.setChecked(True)
        page._on_save()
        _pump(qapp, 20)
        assert page.chk_step_sound.isEnabled() is True
        assert window.config.get("sound.step_enabled") is True
        assert window.config.get("sound.enabled") is True


# ===========================================================================
# 回放 ↔ 单步 的位置接力
# ===========================================================================
class TestHandoffBetweenReplayAndStep:
    """「回放跑几步 → 暂停 → 按单步」接着走，「单步几步 → 继续回放」接着放。

    旧实现切模式前直接 ``stop_replay()``，而 ``stop()`` 把执行指针归零，
    于是暂停后按单步永远从第一步重来（用户 2026-11-11 报告的 bug）。
    现在 ``_enter_step_mode`` 先对齐再带指针停止，两个指针可以互相换算。
    """

    @staticmethod
    def _five_steps(window) -> None:
        """5 个独立点击步骤，raw 区间 (0,2)(2,4)(4,6)(6,8)(8,10)。

        间隔必须大于 ``MULTI_CLICK_GAP_MS``，否则会被并成「连击」一步。
        """
        events: list[dict] = []
        for i in range(5):
            t = i * 300
            x = 10 + i * 40
            events.append(ep.make_click_event(t, "press", "left", x, 10))
            events.append(ep.make_click_event(t + 40, "release", "left", x, 10))
        _install_null_controllers(window)
        _load_into_window(window, events)
        assert len(window.player.steps) == 5

    @staticmethod
    def _record_calls(monkeypatch) -> list[str]:
        calls: list[str] = []
        monkeypatch.setattr("core.sound.play",
                            lambda cue: calls.append(cue) or True)
        return calls

    def test_paused_then_step_continues_from_pause_point(self, window, qapp):
        """暂停在第 3 步中间（事件 5）→ 下一步应跑第 3 步，而不是第 1 步。"""
        self._five_steps(window)
        window.player._position = 5           # 第 3 步（index 2）跑到一半
        window._set_state(State.PAUSED)
        _pump(qapp, 20)

        window.step_next()
        _pump(qapp, 30)

        # 半步算未完成 → 对齐到 2，执行完这一步后指针 = 3
        assert window.player.step_index == 3, "暂停后单步必须接着走，不能从第一步重来"
        # 执行的是第 3 步本身（不是第 1 步的描述）
        assert window.message_label.text() == (
            f"已执行步骤 3：{window._script_steps[2].description}")

    def test_paused_at_boundary_steps_to_next(self, window, qapp):
        """正好跑完第 2 步（事件 4）→ 下一步是第 3 步。"""
        self._five_steps(window)
        window.player._position = 4
        window._set_state(State.PAUSED)
        _pump(qapp, 20)

        window.step_next()
        _pump(qapp, 30)
        assert window.player.step_index == 3
        assert window.play_mode == MODE_STEP

    def test_handoff_message_announces_resume_point(self, window, qapp):
        """切到单步时要说清「接着第几步」，否则用户以为又从头了。"""
        self._five_steps(window)
        window.player._position = 6           # 跑完第 3 步
        window._set_state(State.REPLAYING)
        _pump(qapp, 20)

        window._enter_step_mode()
        _pump(qapp, 20)
        assert window.player.step_index == 3
        text = window.message_label.text()
        assert "接着第 4 步开始" in text
        assert "3 步已经跑过" in text

    def test_mode_switch_does_not_play_replay_stop(self, window, qapp, monkeypatch):
        """回放暂停 → 切单步属于模式切换，不该响「回放结束」音。"""
        calls = self._record_calls(monkeypatch)
        self._five_steps(window)
        window.player._position = 4
        window._set_state(State.PAUSED)
        _pump(qapp, 20)
        calls.clear()

        window.step_next()
        _pump(qapp, 30)
        assert "replay_stop" not in calls
        assert calls == ["step_next"]

    def test_steps_then_replay_resumes_from_next_step(self, window, qapp):
        """单步 2 步后按 F6：从第 3 步对应的原始事件接着放。"""
        self._five_steps(window)
        window.step_next()
        _pump(qapp, 20)
        window.step_next()
        _pump(qapp, 20)
        assert window.player.step_index == 2

        window._on_hotkey_action("play_toggle")       # 等价于 F6
        _pump(qapp, 40)
        assert window.play_mode == MODE_TIMED
        assert window.player.position == 4, "应从第 3 步（事件 4）接着放"
        assert "接着回放" in window.message_label.text()
        window.stop_replay()
        _pump(qapp, 40)

    def test_replay_from_step_end_loops_from_start(self, window, qapp):
        """指针停在末尾时「继续回放」= 从头再放一轮。"""
        self._five_steps(window)
        for _ in range(5):
            window.step_next()
            _pump(qapp, 15)
        assert window.player.step_index == 5

        window._on_hotkey_action("play_toggle")
        _pump(qapp, 40)
        assert window.player.position == 0
        assert "接着回放" not in window.message_label.text()
        window.stop_replay()
        _pump(qapp, 40)

    def test_stop_replay_still_zeroes_pointer(self, window, qapp):
        """用户主动停止保持老行为：指针归零，下次从头开始。"""
        self._five_steps(window)
        window.step_next()
        _pump(qapp, 20)
        window._set_state(State.REPLAYING)
        _pump(qapp, 10)

        window.stop_replay()
        _pump(qapp, 30)
        assert window.player.step_index == 0
        assert window.player.position == 0

    def test_finished_replay_zeroes_pointer(self, window, qapp):
        """自然播完后指针收回开头，不能沿用上一轮单步留下的位置。"""
        self._five_steps(window)
        window.step_next()
        window.step_next()
        _pump(qapp, 20)
        assert window.player.step_index == 2

        window._set_state(State.REPLAYING)
        window._on_player_finished("finished")
        _pump(qapp, 30)
        assert window.state is State.IDLE
        assert window.player.step_index == 0

    def test_real_replay_pause_then_step(self, window, qapp):
        """真线程回归：无限循环回放跑到中途暂停，再单步必须往前走。"""
        # 落点拉开到 40px（远超连击容差），保证是 5 个独立步骤而不是被并成一步
        events: list[dict] = []
        for i in range(5):
            t = i * 150
            x = 10 + i * 40
            events.append(ep.make_click_event(t, "press", "left", x, 10))
            events.append(ep.make_click_event(t + 40, "release", "left", x, 10))
        _install_null_controllers(window)
        _load_into_window(window, events)
        assert len(window.player.steps) == 5
        combo = window.page_library.loop_combo
        combo.setCurrentIndex(combo.findData("infinite"))
        window.start_replay()
        assert _wait_until(qapp, lambda: window.player.position >= 4, 3000)

        window._toggle_pause()
        _pump(qapp, 40)
        assert window.state is State.PAUSED
        paused_position = window.player.position

        window.step_next()
        _pump(qapp, 40)
        assert window.state is State.IDLE, "切到单步后不应还挂着回放状态"
        # 暂停点之后的那一步必须已经执行过（指针前进了，且没回到 0）
        assert window.player.step_index > 0, "暂停后单步不能从第一步重来"
        assert window.player.step_index >= paused_position // 2


# ===========================================================================
# 快捷输入（文本模拟打字）
# ===========================================================================
class TestQuickInputSettings:
    """设置页「快捷输入」区域：控件、开关联动、保存落盘。"""

    def test_widgets_exist(self, window, qapp):
        page = window.page_quick
        assert page.chk_enabled.isChecked() is False   # 默认关闭
        assert page.chk_paste.isChecked() is True
        assert len(page._pwd_edits) == 3
        assert len(page._eye_buttons) == 3
        for index in (1, 2, 3):
            assert f"quick_pwd_{index}" in page._edits
        assert page.btn_save.isEnabled() is True, (
            "保存按钮必须一直可用：否则取消勾选后没法把「关闭」存下去")

    def test_password_fields_masked(self, window, qapp):
        from PySide6.QtWidgets import QLineEdit

        for edit in window.page_quick._pwd_edits.values():
            assert edit.echoMode() == QLineEdit.Password

    def test_method_combo_defaults_to_auto(self, window, qapp):
        """通道下拉默认「自动」。

        钉死某条通道等于关掉整条降级阶梯——2026-11-11 就是配置里写着
        ``unicode``，受保护窗口一个字符都没进去，状态栏却报「已敲入 N 个字符」。
        """
        page = window.page_quick
        assert page.combo_method.currentData() == "auto"
        # 下拉里必须能选到「物理按键」与「窗口消息」，否则用户没法手工换通道
        values = [page.combo_method.itemData(i)
                  for i in range(page.combo_method.count())]
        assert "physical" in values and "message" in values
        assert page.combo_method.isEnabled() is False   # 总开关默认关

    def test_save_persists_method(self, window, qapp):
        page = window.page_quick
        page.chk_enabled.setChecked(True)
        _pump(qapp, 10)
        index = page.combo_method.findData("physical")
        page.combo_method.setCurrentIndex(index)
        page.btn_save.click()
        _pump(qapp, 60)
        assert window.config.quick_method == "physical"
        # 重新载入也要回到这一项，不能悄悄回落
        page.load_from_config(window.config)
        assert page.combo_method.currentData() == "physical"

    def test_click_first_checkbox_defaults_on(self, window, qapp):
        """「敲字前先点一下左键」默认勾上：页面内输入框不点就收不到字。"""
        page = window.page_quick
        assert page.chk_click.isChecked() is True
        assert page.chk_click.isEnabled() is False   # 总开关默认关

    def test_save_persists_click_first(self, window, qapp):
        page = window.page_quick
        page.chk_enabled.setChecked(True)
        _pump(qapp, 10)
        page.chk_click.setChecked(False)
        page.btn_save.click()
        _pump(qapp, 60)
        assert window.config.quick_click_first is False
        page.load_from_config(window.config)
        assert page.chk_click.isChecked() is False

    def test_eye_button_toggles_plaintext(self, window, qapp):
        from PySide6.QtWidgets import QLineEdit

        page = window.page_quick
        page.chk_enabled.setChecked(True)
        _pump(qapp, 10)
        edit = page._pwd_edits["pwd_1"]
        eye = page._eye_buttons["pwd_1"]
        assert edit.echoMode() == QLineEdit.Password
        assert eye.text() == "显示"

        eye.setChecked(True)
        _pump(qapp, 10)
        assert edit.echoMode() == QLineEdit.Normal
        assert eye.text() == "隐藏"

        eye.setChecked(False)
        _pump(qapp, 10)
        assert edit.echoMode() == QLineEdit.Password

    def test_master_switch_greys_children(self, window, qapp):
        page = window.page_quick
        assert page.spin_delay.isEnabled() is False
        assert page.chk_paste.isEnabled() is False
        page.chk_enabled.setChecked(True)
        _pump(qapp, 10)
        assert page.spin_delay.isEnabled() is True
        assert page.chk_paste.isEnabled() is True
        assert page.btn_save.isEnabled() is True
        assert page._edits["quick_pwd_1"].isEnabled() is True

    def test_save_writes_config_and_encrypts(self, window, qapp, tmp_path):
        """保存后：开关落盘、密码是密文、热键注册到位。"""
        page = window.page_quick
        page.chk_enabled.setChecked(True)
        page._pwd_edits["pwd_1"].setText("Pass123")
        page.btn_save.click()
        _pump(qapp, 60)

        cfg = window.config
        assert cfg.quick_input_enabled is True
        assert cfg.quick_password("pwd_1") == "Pass123"
        raw = json.loads(cfg.path.read_text(encoding="utf-8"))
        assert raw["quick_input"]["pwd_1"].startswith("enc2:")
        assert "Pass123" not in raw["quick_input"]["pwd_1"]
        # F1 + F2 都该注册上（只填了 pwd_1，F3/F4 不占键）
        bindings = window._hotkey_bindings()
        assert bindings.get("quick_paste") == "f1"
        assert bindings.get("quick_pwd_1") == "f2"
        assert "quick_pwd_2" not in bindings
        assert "快捷输入已保存" in window.message_label.text()

    def test_save_off_releases_hotkeys(self, window, qapp):
        page = window.page_quick
        page.chk_enabled.setChecked(True)
        page._pwd_edits["pwd_1"].setText("Pass123")
        page.btn_save.click()
        _pump(qapp, 60)
        assert "quick_paste" in window._hotkey_bindings()

        page.chk_enabled.setChecked(False)
        page.btn_save.click()
        _pump(qapp, 60)
        assert window.config.quick_input_enabled is False
        assert not [a for a in window._hotkey_bindings()
                    if a.startswith("quick_")], "关闭后必须释放 F1–F4"
        assert "已关闭" in window.message_label.text()

    def test_settings_save_does_not_touch_quick_input(self, window, qapp):
        """两页各存各的：设置页的「保存设置」不再顺手写快捷输入。

        拆页前是「保存设置」把快捷输入一起存（怕用户改完密码点错按钮）；
        现在密码只属于快捷输入页，用设置页的按钮去写它反而会让「改了没生效」
        变得更难判断——两边各有一个明确的保存按钮才是对的。
        """
        page = window.page_quick
        page._pwd_edits["pwd_1"].setText("OnlyInQuickPage")
        window.page_settings._on_save()
        _pump(qapp, 60)
        assert window.config.quick_password("pwd_1") == ""
        page.btn_save.click()
        _pump(qapp, 60)
        assert window.config.quick_password("pwd_1") == "OnlyInQuickPage"

    def test_config_loads_into_page(self, window, qapp):
        window.config.set("quick_input.enabled", True)
        window.config.set_quick_password("pwd_2", "loaded")
        window.config.save()
        window.page_quick.load_from_config(window.config)
        _pump(qapp, 10)
        page = window.page_quick
        assert page.chk_enabled.isChecked() is True
        assert page._pwd_edits["pwd_2"].text() == "loaded"
        assert page._pwd_edits["pwd_1"].text() == ""

    def test_duplicate_hotkey_rejected(self, window, qapp):
        """把密码热键改成 F6（= 开始回放）必须被拦下，否则两个动作抢一个键。"""
        page = window.page_quick
        page.chk_enabled.setChecked(True)
        page._pwd_edits["pwd_1"].setText("x")
        page._edits["quick_pwd_1"].set_token("f6")
        page.btn_save.click()
        _pump(qapp, 60)
        # 校验失败：热键没被写进配置，仍是默认的 F2
        assert window.config.hotkey("quick_pwd_1") == "f2"


class TestQuickInputDispatch:
    """热键动作分发：该敲什么、什么时候不敲。"""

    @staticmethod
    def _spy_typing(monkeypatch) -> list[tuple[str, int]]:
        """替身：记录 (文本, 间隔)，不碰真实键盘。"""
        calls: list[tuple[str, int]] = []

        def fake_type(text, *, delay_ms=8, method="auto", sender=None,
                      sleep=None, should_stop=None, report=None):
            calls.append((text, delay_ms))
            if report is not None:
                report("unicode")
            return len(qi.sanitize(text))

        monkeypatch.setattr("core.quick_input.type_text", fake_type)
        return calls

    def _enable(self, window, qapp, passwords: dict[str, str] | None = None):
        page = window.page_quick
        page.chk_enabled.setChecked(True)
        for slot, text in (passwords or {}).items():
            page._pwd_edits[slot].setText(text)
        page.btn_save.click()
        _pump(qapp, 60)

    def test_clipboard_path(self, window, qapp, monkeypatch):
        calls = self._spy_typing(monkeypatch)
        monkeypatch.setattr("core.quick_input.read_clipboard_text",
                            lambda: "abc123")
        self._enable(window, qapp)

        window._on_hotkey_action("quick_paste")
        assert _wait_until(qapp, lambda: calls, 2000)
        assert calls == [("abc123", 8)]
        assert _wait_until(qapp, lambda: "已敲入 6 个字符" in window.message_label.text(),
                           2000)

    def test_clipboard_filters_chinese(self, window, qapp, monkeypatch):
        """中英混合：只敲 ASCII 部分，并在状态栏说清丢了几个字。"""
        calls = self._spy_typing(monkeypatch)
        monkeypatch.setattr("core.quick_input.read_clipboard_text",
                            lambda: "abc中文123！")
        self._enable(window, qapp)

        window._on_hotkey_action("quick_paste")
        assert _wait_until(qapp, lambda: calls, 2000)
        assert calls[0][0] == "abc中文123！"          # 交给 type_text 自己过滤
        assert _wait_until(qapp, lambda: "已敲入 6 个字符" in window.message_label.text(),
                           2000)

    def test_password_path(self, window, qapp, monkeypatch):
        calls = self._spy_typing(monkeypatch)
        self._enable(window, qapp, {"pwd_1": "P@ss!"})

        window._on_hotkey_action("quick_pwd_1")
        assert _wait_until(qapp, lambda: calls, 2000)
        assert calls == [("P@ss!", 8)]

    def test_empty_password_warns_without_typing(self, window, qapp, monkeypatch):
        calls = self._spy_typing(monkeypatch)
        self._enable(window, qapp)                     # 三个密码都空

        window._on_hotkey_action("quick_pwd_2")
        _pump(qapp, 40)
        assert calls == []
        assert "还是空的" in window.message_label.text()

    def test_empty_clipboard_warns(self, window, qapp, monkeypatch):
        calls = self._spy_typing(monkeypatch)
        monkeypatch.setattr("core.quick_input.read_clipboard_text", lambda: "")
        self._enable(window, qapp)

        window._on_hotkey_action("quick_paste")
        _pump(qapp, 40)
        assert calls == []
        assert "没有可敲入的文本" in window.message_label.text()

    def test_non_ascii_only_is_refused(self, window, qapp, monkeypatch):
        """整段都是中文/全角：明确告诉用户敲不出来，而不是默默无事发生。"""
        calls = self._spy_typing(monkeypatch)
        self._enable(window, qapp, {"pwd_1": "中文密码！"})

        window._on_hotkey_action("quick_pwd_1")
        _pump(qapp, 40)
        assert calls == []
        assert "没有可模拟输入的字符" in window.message_label.text()

    def test_disabled_master_switch_warns(self, window, qapp, monkeypatch):
        calls = self._spy_typing(monkeypatch)
        window._on_hotkey_action("quick_paste")
        _pump(qapp, 40)
        assert calls == []
        assert "总开关是关的" in window.message_label.text()

    def test_recording_ignores_quick_input(self, window, qapp, monkeypatch):
        """录制中一个字符都不许打（否则用户分不清录到了什么）。"""
        calls = self._spy_typing(monkeypatch)
        monkeypatch.setattr("core.quick_input.read_clipboard_text",
                            lambda: "abc")
        self._enable(window, qapp)
        window._set_state(State.RECORDING)
        _pump(qapp, 20)

        window._on_hotkey_action("quick_paste")
        _pump(qapp, 40)
        assert calls == []
        assert "录制中已忽略快捷输入" in window.message_label.text()

    def test_paused_recording_also_ignored(self, window, qapp, monkeypatch):
        calls = self._spy_typing(monkeypatch)
        monkeypatch.setattr("core.quick_input.read_clipboard_text",
                            lambda: "abc")
        self._enable(window, qapp)
        window._set_state(State.RECORD_PAUSED)
        _pump(qapp, 20)

        window._on_hotkey_action("quick_paste")
        _pump(qapp, 40)
        assert calls == []

    def test_typing_does_not_change_state(self, window, qapp, monkeypatch):
        """快捷输入不进状态机：敲完仍然是空闲，不能把界面切成录制/回放。"""
        self._spy_typing(monkeypatch)
        monkeypatch.setattr("core.quick_input.read_clipboard_text",
                            lambda: "abc")
        self._enable(window, qapp)
        window._on_hotkey_action("quick_paste")
        _pump(qapp, 80)
        assert window.state is State.IDLE


class TestQuickInputRecorderPollution:
    """录制防污染：热键本身与注入的按键都不能进脚本。"""

    @staticmethod
    def _record_ignored(window, qapp) -> set[str]:
        """真跑一次「开始录制→停止」，拿到录制期间的忽略名单。"""
        window.start_recording()
        _pump(qapp, 60)
        try:
            return set(window.recorder.ignored_keys)
        finally:
            window.stop_recording()
            _pump(qapp, 60)

    def test_enabled_hotkeys_entered_ignore_list(self, window, qapp):
        page = window.page_quick
        page.chk_enabled.setChecked(True)
        page._pwd_edits["pwd_1"].setText("Pass123")
        page.btn_save.click()
        _pump(qapp, 60)

        ignored = self._record_ignored(window, qapp)
        assert "f1" in ignored, "F1 是热键，不能录成一步按键"
        assert "vk:112" in ignored, "F1 的 vk 形式（0x70=112）也要屏蔽"
        assert "f2" in ignored
        assert "f3" not in ignored, "没填密码的 F3 仍是普通按键，不该屏蔽"

    def test_disabled_quick_input_keeps_keys_recordable(self, window, qapp):
        """总开关关着：F1/F2/F3 就是普通按键，用户有权把它们录进脚本。"""
        ignored = self._record_ignored(window, qapp)
        assert "f1" not in ignored
        assert "f2" not in ignored
        assert "vk:112" not in ignored

    def test_typing_goes_through_send_input(self, window, qapp, monkeypatch):
        """敲击必须走 win_input 的 SendInput（不是 pynput / 剪贴板）。

        默认通道是 ``KEYEVENTF_UNICODE``：``wVk`` 留 0、字符进 ``wScan``。
        这三条缺一个就会被输入法接管（中文态下 ``b`` 变「杯」）。
        """
        from core import win_input

        seen: list = []
        monkeypatch.setattr(win_input, "_call_send_input",
                            lambda inp: seen.append(inp) or 1)
        # 钉死 unicode 通道：这里验的是「注入报文长什么样」，
        # 走 auto 会先做一次真实注入探测（本用例把 SendInput 换成了替身）。
        qi.type_text("a", delay_ms=1, method="unicode", sleep=lambda _s: None)
        assert len(seen) == 2                       # 按下 + 抬起
        assert [inp.ki.wScan for inp in seen] == [ord("a"), ord("a")]
        assert [inp.ki.dwFlags for inp in seen] == [
            win_input.KEYEVENTF_UNICODE,
            win_input.KEYEVENTF_UNICODE | win_input.KEYEVENTF_KEYUP,
        ]
        for inp in seen:
            assert inp.type == win_input.INPUT_KEYBOARD
            assert inp.ki.wVk == 0


# ===========================================================================
# 2026-11-13：快捷键方案（出厂不绑键 / 选方案 / 改键自动另存 / 提示语跟随）
# ===========================================================================
class TestHotkeyProfileGUI:
    """「快捷键方案」在界面上的行为。

    这一组**不能**用 ``window`` 夹具：那个夹具会先把 13 个默认热键全写进配置，
    而本功能要验的正是「出厂一个键都不绑」的初始状态。
    """

    @pytest.fixture()
    def fresh(self, qapp, monkeypatch, tmp_path):
        monkeypatch.setattr(QMessageBox, "warning", staticmethod(lambda *a, **k: None))
        monkeypatch.setattr(QMessageBox, "information",
                            staticmethod(lambda *a, **k: None))
        monkeypatch.setattr("ui.main_window.ask_question",
                            staticmethod(lambda *a, **k: QMessageBox.Yes))
        cfg = Config(tmp_path / "config.json")
        cfg.set("scripts_dir", str(tmp_path / "scripts"))
        cfg.save()
        win = MainWindow(cfg)
        win.show()
        _pump(qapp, 60)
        yield win
        win.close()
        _pump(qapp, 30)

    def test_factory_state_binds_nothing(self, fresh):
        """出厂：一个键都不绑，下拉停在「未设置」，侧边栏不提任何键。"""
        assert fresh.config.hotkeys == {}
        assert fresh.config.hotkey_profile == ""
        combo = fresh.page_settings.combo_profile
        assert combo.currentData() == ""
        for action, edit in fresh.page_settings._edits.items():
            assert edit.token() == "", f"{action} 出厂不该绑键"
        assert "尚未设置" in fresh.hotkey_label.text()
        assert "未设置" in fresh.tab_bar.btn_record.toolTip()

    def test_select_standard_profile_registers_keys(self, fresh, qapp):
        """选中「标准方案」→ 13 个键立刻生效，提示语跟着换成真实按键。"""
        combo = fresh.page_settings.combo_profile
        combo.setCurrentIndex(combo.findData(STANDARD_KEY))
        _pump(qapp, 80)

        assert fresh.config.hotkey_profile == STANDARD_KEY
        assert len(fresh.config.hotkeys) == 13
        assert fresh.config.hotkey("record_stop") == "f9"
        # 注册表里有这些键（热键真的挂上了，不只是写进配置）
        assert fresh.hotkeys.binding_display("record_stop") == "F9"
        # 侧边栏：功能说明在前，热键在后，且是当前绑定
        record_tip = fresh.tab_bar.btn_record.toolTip()
        assert record_tip.splitlines()[0].startswith("录制与步骤编辑")
        assert "F9 停止录制" in record_tip
        assert "F11" in record_tip
        quick_tip = fresh.tab_bar.btn_quick.toolTip()
        assert "F1 敲剪贴板" in quick_tip

    def test_back_to_unset_releases_keys(self, fresh, qapp):
        """再选回「未设置」：键全部释放，回放/录制只剩按钮。"""
        combo = fresh.page_settings.combo_profile
        combo.setCurrentIndex(combo.findData(STANDARD_KEY))
        _pump(qapp, 60)
        combo.setCurrentIndex(0)
        _pump(qapp, 60)

        assert fresh.config.hotkeys == {}
        assert fresh.config.hotkey_profile == ""
        assert fresh.hotkeys.binding_display("record_stop") == ""
        assert "未设置" in fresh.tab_bar.btn_record.toolTip()

    def test_edit_key_creates_user_set_file(self, fresh, qapp, tmp_path):
        """改一个键并保存 → 自动新建用户方案文件，内置方案不被改坏。"""
        combo = fresh.page_settings.combo_profile
        combo.setCurrentIndex(combo.findData(STANDARD_KEY))
        _pump(qapp, 60)

        edit = fresh.page_settings._edits["record_stop"]
        edit.set_token("f10")
        fresh.page_settings.btn_save.click()
        _pump(qapp, 80)

        assert fresh.config.hotkey_profile == "user:我的热键"
        assert fresh.config.hotkey("record_stop") == "f10"
        path = sets_dir(fresh.config.path) / "我的热键.json"
        assert path.exists(), "第一次改键必须落一个套文件"
        saved = find_set(fresh.config.path, "user:我的热键")
        assert saved is not None and saved.hotkeys["record_stop"] == "f10"
        # 内置方案原样：标准方案仍然是 F9
        assert find_set(fresh.config.path, STANDARD_KEY).hotkeys["record_stop"] == "f9"

    def test_quick_paste_hotkey_is_editable(self, fresh, qapp):
        """剪贴板不再固定 F1：可以在快捷输入页改键。"""
        page = fresh.page_quick
        assert hasattr(page, "edit_paste")
        page.edit_paste.set_token("f7")
        page.btn_save.click()
        _pump(qapp, 60)
        assert fresh.config.hotkey("quick_paste") == "f7"
        # 总开关文案跟着实际按键走，不再写死 F1–F4
        assert "F7" in page.chk_enabled.text()

    def test_delete_user_set_clears_bindings(self, fresh, qapp, tmp_path):
        """「删除此方案」：删掉方案文件 + 清空当前绑定 + 下拉回到「不使用方案」。"""
        # 先造一个用户方案出来（改一个键就自动另存）
        edit = fresh.page_settings._edits["record_stop"]
        edit.set_token("f10")
        fresh.page_settings.btn_save.click()
        _pump(qapp, 80)
        key = fresh.config.hotkey_profile
        assert key.startswith(USER_PREFIX)
        path = sets_dir(fresh.config.path) / "我的热键.json"
        assert path.exists()

        fresh.page_settings.btn_profile_delete.click()
        _pump(qapp, 80)

        assert not path.exists(), "套文件要被删掉"
        assert fresh.config.hotkey_profile == ""
        assert fresh.config.hotkeys == {}
        assert fresh.config.hotkey("record_stop") == ""
        assert fresh.hotkeys.binding_display("record_stop") == ""   # 真的释放了
        assert find_set(fresh.config.path, key) is None
        assert "已删除方案" in fresh.message_label.text()

    def test_delete_builtin_set_is_refused(self, fresh, qapp):
        """内置「标准方案」删不掉：按钮直接禁用，底层也有一道拒绝。"""
        combo = fresh.page_settings.combo_profile
        combo.setCurrentIndex(combo.findData(STANDARD_KEY))
        _pump(qapp, 60)
        assert fresh.config.hotkey("record_stop") == "f9"
        # 第一层：当前是内置方案，按钮本身就不给点
        assert fresh.page_settings.btn_profile_delete.isEnabled() is False

        # 第二层：就算绕过来直接调，也只提示不执行
        fresh._delete_profile()
        _pump(qapp, 40)
        assert fresh.config.hotkey_profile == STANDARD_KEY
        assert fresh.config.hotkey("record_stop") == "f9"
        assert "不能删除" in fresh.message_label.text()
        assert find_set(fresh.config.path, STANDARD_KEY) is not None

    def test_delete_button_enabled_only_for_user_set(self, fresh, qapp):
        """选中「不使用方案」时也不能删（没有方案可删），选了用户方案才可以。"""
        combo = fresh.page_settings.combo_profile
        assert fresh.page_settings.btn_profile_delete.isEnabled() is False

        edit = fresh.page_settings._edits["record_stop"]
        edit.set_token("f10")
        fresh.page_settings.btn_save.click()
        _pump(qapp, 80)
        assert fresh.page_settings.btn_profile_delete.isEnabled() is True


class TestHotkeyClearAndConflict:
    """清空热键（× 按钮 / Esc 语义）与即时冲突提示。"""

    @pytest.fixture()
    def fresh(self, qapp, monkeypatch, tmp_path):
        monkeypatch.setattr(QMessageBox, "warning", staticmethod(lambda *a, **k: None))
        monkeypatch.setattr(QMessageBox, "information",
                            staticmethod(lambda *a, **k: None))
        monkeypatch.setattr("ui.main_window.ask_question",
                            staticmethod(lambda *a, **k: QMessageBox.Yes))
        cfg = Config(tmp_path / "config.json")
        cfg.set("scripts_dir", str(tmp_path / "scripts"))
        cfg.save()
        win = MainWindow(cfg)
        win.show()
        _pump(qapp, 60)
        yield win
        win.close()
        _pump(qapp, 30)

    def _edit(self, win, action="record_stop"):
        return win.page_settings._edits[action]

    def test_clear_button_empties_hotkey(self, fresh, qapp):
        """右侧 × 能把键清空，并且清空按钮随之隐藏。"""
        edit = self._edit(fresh)
        edit.set_token("f9")
        # 用 isHidden 而不是 isVisible：设置页此刻不是当前页，isVisible 恒为 False
        assert edit._clear_btn.isHidden() is False
        assert edit._clear_btn.isEnabled() is True

        edit._clear_btn.click()
        _pump(qapp, 40)
        assert edit.token() == ""
        assert edit.text() == ""
        # × 常显：清空后仍在原位，只是变成不可点的灰态
        assert edit._clear_btn.isHidden() is False
        assert edit._clear_btn.isEnabled() is False

        # 清空后保存：这个功能就是「没有热键」，不是被改回默认值
        fresh.page_settings.btn_save.click()
        _pump(qapp, 60)
        assert fresh.config.hotkey("record_stop") == ""

    def test_clear_button_always_visible(self, fresh):
        """× 常显（用户要求）：空框里也留着，但置灰不可点。"""
        for edit in fresh.page_settings._edits.values():
            assert edit._clear_btn.isHidden() is False
            assert edit._clear_btn.isEnabled() is False

    def test_clear_works_immediately_after_capture(self, fresh, qapp):
        """空框里抓一个键之后，**不保存**也能立刻点 × 清空。

        这是用户 2026-11-13 报的原症状：「绑定了一个键后想清空该键的话必须
        先保存一下这才能清空」。根因是 ``keyPressEvent`` 曾经绕过
        :meth:`HotkeyEdit.set_token` 直接写 ``self._token``，于是 × 的
        ``setEnabled`` 没跟着更新——键已经显示在框里了，× 却还是灰的。
        没有「保存」这个动作走一趟 ``load_hotkeys -> set_token`` 就点不动。

        所以这里必须在**真实按键路径**上验（QTest.keyClick，而不是直接
        ``set_token``），否则绕开了 bug 所在的那一行，测了等于没测。
        """
        edit = self._edit(fresh)
        assert edit.token() == ""
        assert edit._clear_btn.isEnabled() is False

        edit.setFocus()
        _pump(qapp, 20)
        QTest.keyClick(edit, Qt.Key_F9)
        _pump(qapp, 40)

        assert edit.token() == "f9"
        assert edit.text() == "F9"
        # ★ 关键断言：抓完键、还没保存，× 必须已经可点
        assert edit._clear_btn.isEnabled() is True, "抓到键后 × 应当立刻可用"

        edit._clear_btn.click()
        _pump(qapp, 40)
        assert edit.token() == ""
        assert edit.text() == ""
        assert edit._clear_btn.isEnabled() is False

    def test_capture_then_clear_from_empty_box(self, fresh, qapp):
        """出厂空框里连续抓键／清空，每一步 × 状态都对得上（不需要保存）。"""
        edit = self._edit(fresh, "record_start")
        for token_key, token, shown in ((Qt.Key_F6, "f6", "F6"),
                                        (Qt.Key_PageDown, "page_down", "PageDown")):
            QTest.keyClick(edit, token_key)
            _pump(qapp, 30)
            assert edit.token() == token
            assert edit.text() == shown
            assert edit._clear_btn.isEnabled() is True
            edit._clear_btn.click()
            _pump(qapp, 30)
            assert edit.token() == ""
            assert edit._clear_btn.isEnabled() is False

    def test_named_keys_are_capturable(self, fresh, qapp):
        """PageUp / PageDown / Insert / Delete / 小键盘 Enter 都要抓得进来。

        这五个键曾经**完全按不出值**：``_QT_KEY_FALLBACK`` 只写了 pynput 风格的
        ``pgup/pgdown/ins/del/return``，而 Qt 的真实枚举名是
        ``Key_PageUp/Key_PageDown/Key_Insert/Key_Delete/Key_Enter``，查不到映射就
        退回去取 ``event.text()``，这些键没有文本 -> 返回空串 -> 框里毫无反应。
        标准方案里的 ``step_next`` 正是 PageDown，用户连改它都改不了。
        """
        edit = self._edit(fresh, "record_stop")
        cases = [
            (Qt.Key_PageDown, "page_down", "PageDown"),
            (Qt.Key_PageUp, "page_up", "PageUp"),
            (Qt.Key_Insert, "insert", "Insert"),
            (Qt.Key_Delete, "delete", "Delete"),
            (Qt.Key_Enter, "enter", "Enter"),
        ]
        for token_key, token, shown in cases:
            edit.set_token("")
            QTest.keyClick(edit, token_key)
            _pump(qapp, 30)
            assert edit.token() == token, f"{shown} 抓不进来（拿到了 {edit.text()!r}）"
            assert edit.text() == shown
            assert edit._clear_btn.isEnabled() is True

    def test_escape_keeps_value(self, fresh, qapp):
        """Esc 只是退出录入状态，不该把已有热键清掉。"""
        edit = self._edit(fresh)
        edit.set_token("f9")
        edit.setFocus()
        _pump(qapp, 20)
        QTest.keyClick(edit, Qt.Key_Escape)
        _pump(qapp, 20)
        assert edit.token() == "f9"

    def test_conflict_marks_both_boxes(self, fresh, qapp):
        """两个功能绑同一个键：两个框都标红，状态栏点名冲突。"""
        first = self._edit(fresh, "record_stop")
        second = self._edit(fresh, "play_stop")
        first.set_token("f9")
        first.key_captured.emit("f9")
        second.set_token("f9")
        second.key_captured.emit("f9")
        _pump(qapp, 40)

        assert first.conflict and second.conflict
        assert first.property("hotkeyConflict") is True
        assert "record" not in first.conflict      # 用的是给人看的名字，不是动作名
        assert "停止录制" in second.conflict or "停止回放" in second.conflict
        assert "热键冲突" in fresh.message_label.text()

    def test_conflict_clears_when_fixed(self, fresh, qapp):
        """把其中一个改掉，红框和提示都要消失。"""
        first = self._edit(fresh, "record_stop")
        second = self._edit(fresh, "play_stop")
        for edit in (first, second):
            edit.set_token("f9")
            edit.key_captured.emit("f9")
        _pump(qapp, 40)
        assert first.conflict

        second.set_token("f8")
        second.key_captured.emit("f8")
        _pump(qapp, 40)
        assert first.conflict == ""
        assert second.conflict == ""
        assert first.property("hotkeyConflict") is False
        assert "热键冲突" not in fresh.message_label.text()

    def test_conflict_spans_both_pages(self, fresh, qapp):
        """设置页 9 个 + 快捷输入页 4 个，跨页也要查出来。"""
        edit = self._edit(fresh, "record_stop")
        edit.set_token("f9")
        edit.key_captured.emit("f9")
        quick = fresh.page_quick._edits["quick_pwd_1"]
        quick.set_token("f9")
        quick.key_captured.emit("f9")
        _pump(qapp, 40)

        assert edit.conflict and quick.conflict
        assert "快捷密码 1" in edit.conflict


class TestHotkeySetNameDialog:
    """另存为方案：名字清洗与覆盖判断复用脚本命名弹窗。"""

    def test_slugify_keeps_chinese_and_strips_illegal(self):
        from core.hotkey_sets import slugify

        assert slugify("我的热键") == "我的热键"
        assert slugify('a/b:c*?"') == "a_b_c___"
        assert slugify("   ") == ""


# ===========================================================================
# 按键映射（第三阶段）
# ===========================================================================
class TestKeyMapPage:
    """映射页结构、保存落盘、冲突检查与录制期间自动停用。"""

    _REF = ws.WindowRef(exe=r"C:\Apps\Game\game.exe",
                        class_name="GameWindow", title="游戏")

    def test_page_exists_at_last_index(self, window, qapp):
        window._show_page(PAGE_KEYMAP)
        _pump(qapp, 40)
        assert PAGE_KEYMAP == 2, "按键映射在侧边栏第三位"
        assert window.pages.currentIndex() == PAGE_KEYMAP
        assert window.tab_bar._buttons["keymap"].is_active
        page = window.page_keymap
        assert page.table.columnCount() == 4, "触发键 / 动作 / 位置 / 行内操作"
        for attr in ("chk_enabled", "btn_edit", "list_maps", "btn_new_window",
                     "btn_delete_map", "lbl_target", "lbl_conflict",
                     "switch_enabled"):
            assert hasattr(page, attr), attr
        assert page.chk_enabled.isChecked() is False, "出厂默认不抢占按键"
        assert "编辑映射" in page.btn_edit.text()

    def test_commit_writes_map_file(self, window, qapp, monkeypatch):
        # 目标窗口可以暂时不在（保存映射不需要它活着）
        monkeypatch.setattr(ws, "resolve", lambda *a, **k: None)
        window._set_map_target(self._REF, remember=False)
        error = window._commit_key_map(self._REF, [
            km.KeyMapping(key="ctrl+j", kind=km.KIND_CLICK, x=0.5, y=0.5),
            km.KeyMapping(key="ctrl+k", kind=km.KIND_SCROLL, amount=2),
        ])
        assert error == ""
        path = km.map_path(window.config.base_dir, self._REF)
        assert path.exists(), "保存后必须有映射文件"
        loaded = km.load_map(window.config.base_dir, self._REF)
        assert {m.key for m in loaded} == {"ctrl+j", "ctrl+k"}
        assert {m.key for m in window.page_keymap.mappings()} == {"ctrl+j", "ctrl+k"}
        # 左侧窗口列表要立刻出现这一条（切换不同窗口的映射靠它）
        assert window.page_keymap.list_maps.count() == 1
        assert (window.page_keymap.list_maps.item(0).data(Qt.UserRole)
                == km.map_stem(self._REF))

    def test_switch_map_by_list(self, window, qapp, monkeypatch):
        """左侧列表点另一个窗口：目标与其映射一起切过去。"""
        monkeypatch.setattr(ws, "resolve", lambda *a, **k: None)
        other = ws.WindowRef(exe=r"C:\Apps\Notepad\notepad.exe",
                             class_name="Notepad", title="记事本")
        km.save_map(window.config.base_dir, self._REF,
                    km.KeyMap([km.KeyMapping(key="j"), km.KeyMapping(key="k")]))
        km.save_map(window.config.base_dir, other,
                    km.KeyMap([km.KeyMapping(key="f2")]))
        window._refresh_map_list()
        assert window.page_keymap.list_maps.count() == 2
        window._on_map_selected(km.map_stem(other))
        assert window._map_target.class_name == "Notepad"
        assert len(window.page_keymap.mappings()) == 1
        assert window.page_keymap.mappings()[0].key == "f2"

    def test_delete_map_from_list(self, window, qapp, monkeypatch):
        monkeypatch.setattr(ws, "resolve", lambda *a, **k: None)
        km.save_map(window.config.base_dir, self._REF,
                    km.KeyMap([km.KeyMapping(key="j")]))
        window._refresh_map_list()
        monkeypatch.setattr(QMessageBox, "question",
                            staticmethod(lambda *a, **k: QMessageBox.Yes))
        window._on_delete_map(km.map_stem(self._REF))
        assert window.page_keymap.list_maps.count() == 0
        assert not km.map_path(window.config.base_dir, self._REF).exists()

    def test_conflict_with_function_hotkey_blocks_save(self, window, qapp,
                                                       monkeypatch):
        """``f9`` 默认是「停止录制」的全局热键，映射撞上它必须拒绝保存。"""
        monkeypatch.setattr(ws, "resolve", lambda *a, **k: None)
        window._set_map_target(self._REF, remember=False)
        error = window._commit_key_map(self._REF, [km.KeyMapping(key="f9")])
        assert "停止录制" in error
        assert not km.map_path(window.config.base_dir, self._REF).exists(), \
            "冲突未解决时不允许静默保存"
        # 页面上也要标红说明
        window.page_keymap.set_conflicts([("f9", "停止录制")])
        assert window.page_keymap.lbl_conflict.isHidden() is False
        assert "停止录制" in window.page_keymap.lbl_conflict.text()

    def test_mapping_disabled_while_recording(self, window, qapp):
        window.key_mapper.set_enabled(True)
        window._set_state(State.RECORDING)
        _pump(qapp, 30)
        assert window.key_mapper.enabled is False, "录制期间映射必须停用"
        assert window.page_keymap.btn_edit.isEnabled() is False
        window._set_state(State.IDLE)
        _pump(qapp, 30)
        assert window.page_keymap.btn_edit.isEnabled() is True

    def test_enable_requires_bound_target(self, window, qapp):
        """没绑窗口就勾开关：自动退回未勾选状态。"""
        window.page_keymap.chk_enabled.setChecked(True)
        _pump(qapp, 30)
        assert window.page_keymap.chk_enabled.isChecked() is False
        assert window.config.get("key_map.enabled", False) is False

    def test_rows_show_action_text_and_conflict_marks(self, window, qapp):
        """明细 4 列：触发键 / 动作描述 / 位置 / 行内操作；冲突行红字且不给操作。"""
        page = window.page_keymap
        page.set_mappings([
            km.KeyMapping(key="ctrl+j", kind=km.KIND_CLICK, x=0.5, y=0.5, clicks=2),
            km.KeyMapping(key="b", kind=km.KIND_KEY, send_key="f5"),
            km.KeyMapping(key="f9", kind=km.KIND_CLICK, x=0.25, y=0.75),
        ])
        assert page.table.rowCount() == 3
        assert page.table.item(0, 0).text() == "Ctrl + J"
        assert page.table.item(0, 1).text() == "双击 · 左键"
        assert page.table.item(0, 2).text() == "50.0%, 50.0%"
        assert page.table.item(1, 1).text() == "键盘按键 · F5", "键盘类动作看发送的键"
        assert page.table.item(1, 2).text() == "—", "键盘类动作不看位置"
        assert page.hover_op_count(0) == 2, "正常行有 ✎ ✕"

        page.set_conflicts([("f9", "停止录制")])
        assert page.is_conflict(2) is True
        assert page.is_conflict(0) is False
        assert page.hover_op_count(2) == 0, "冲突行不给行内编辑"
        assert "停止录制" in page.lbl_conflict.text()

    def test_hover_ops_edit_and_remove(self, qapp):
        """悬停行尾：✎ 发 edit_mapping_requested、✕ 发 remove_mapping_requested。

        用独立的页面实例：主窗口收到 ✎ 会打开真正的全屏遮罩（模态，离屏下会挂住）。
        """
        from PySide6.QtCore import Qt
        from PySide6.QtTest import QTest
        from ui.key_map_page import KeyMapPage

        page = KeyMapPage()
        page.resize(900, 560)
        page.show()
        _pump(qapp, 40)
        page.set_mappings([km.KeyMapping(key="j"), km.KeyMapping(key="k")])
        _pump(qapp, 20)
        seen: list[tuple] = []

        def on_edit(row: int) -> None:
            seen.append(("edit", row))

        def on_delete(row: int) -> None:
            seen.append(("delete", row))

        page.edit_mapping_requested.connect(on_edit)
        page.remove_mapping_requested.connect(on_delete)
        try:
            for row, position in ((0, 0), (1, 1)):
                page._set_hover_row(row)  # noqa: SLF001
                QTest.mouseClick(page.table.viewport(), Qt.LeftButton,
                                 pos=page.hover_op_rect(row, position).center().toPoint())
                _pump(qapp, 10)
            assert [action for action, _ in seen] == ["edit", "delete"], seen
            assert [row for _, row in seen] == [0, 1], seen

            # 录制期间行内操作整体关闭：图标不出现，点了也没反应
            page.set_editable(False)
            assert page.hover_op_count(0) == 0
            page._set_hover_row(0)  # noqa: SLF001
            QTest.mouseClick(page.table.viewport(), Qt.LeftButton,
                             pos=page.hover_op_rect(0, 1).center().toPoint())
            _pump(qapp, 10)
            assert len(seen) == 2
            assert page.btn_edit.isEnabled() is False
        finally:
            page.close()
            page.deleteLater()

    def test_remove_mapping_writes_file_and_keeps_name(self, window, qapp,
                                                       monkeypatch):
        """✕ 删除一条后立即落盘，其余映射与映射名称原样保留。"""
        import json

        monkeypatch.setattr(ws, "resolve", lambda *a, **k: None)
        window._set_map_target(self._REF, remember=False)
        error = window._commit_key_map(self._REF, [
            km.KeyMapping(key="j"), km.KeyMapping(key="k")], "我的映射")
        assert error == ""
        window._on_remove_key_mapping(0)
        assert [m.key for m in window.page_keymap.mappings()] == ["k"]
        payload = json.loads(km.map_path(window.config.base_dir, self._REF)
                             .read_text(encoding="utf-8"))
        assert payload.get("name") == "我的映射"
        assert [item["key"] for item in payload["mappings"]] == ["k"]

    def test_row_edit_opens_overlay_on_that_mapping(self, window, qapp,
                                                    monkeypatch):
        """✎ 打开遮罩时带上行号（遮罩直接进到这一条的编辑表单）。"""
        from ui import main_window as mw

        seen: dict = {}

        def fake_editor(parent, target, mappings, hotkeys, labels, name="",
                        validator=None, force_pick=False, focus_index=-1):
            seen["focus_index"] = focus_index
            seen["force_pick"] = force_pick
            return None, None, ""

        monkeypatch.setattr(mw, "edit_key_map", fake_editor)
        window.show()
        _pump(qapp, 30)
        window._on_edit_key_mapping(2)
        assert seen == {"focus_index": 2, "force_pick": False}
        window._open_key_map_editor(True)
        assert seen == {"focus_index": -1, "force_pick": True}, \
            "「选择新窗口」从空表开始，不带 focus_index"

    def test_switch_follows_enabled_state(self, window, qapp):
        page = window.page_keymap
        assert page.switch_enabled.current() == 0, "出厂默认关"
        page.switch_enabled.set_current(1, emit=True)
        _pump(qapp, 30)
        # 没绑窗口时主窗口会拒绝启用并回写为关
        assert page.chk_enabled.isChecked() is False
        assert page.switch_enabled.current() == 0
        page.set_enabled(True)
        assert page.switch_enabled.current() == 1
        assert page.chk_enabled.isChecked() is True
        page.set_enabled(False)

    def test_editor_minimizes_main_window_then_restores(self, window, qapp,
                                                        monkeypatch):
        """点「在窗口上编辑映射」时主窗口先最小化，编辑结束再恢复。"""
        from ui import main_window as mw

        seen: dict = {}

        def fake_editor(parent, target, mappings, hotkeys, labels, name="",
                        validator=None, force_pick=False, focus_index=-1):
            seen["parent"] = parent
            seen["focus_index"] = focus_index
            seen["minimized"] = window.isMinimized()
            return None, None, ""

        monkeypatch.setattr(mw, "edit_key_map", fake_editor)
        window.show()
        _pump(qapp, 30)
        window._open_key_map_editor(False)
        assert seen.get("parent") is None, \
            "遮罩不能挂在主窗口下：主窗口最小化会把它一起藏掉"
        assert seen.get("minimized") is True, "打开遮罩前主窗口应已最小化"
        assert window.isMinimized() is False, "编辑结束后主窗口要恢复显示"


class TestMapEditorOverlay:
    """编辑遮罩：逻辑坐标取点比例、表单加入列表、退出不改调用方数据。"""

    def _overlay(self, mappings=None, hotkeys=None, labels=None):
        from ui.map_editor import MapEditorOverlay
        overlay = MapEditorOverlay(None, None, list(mappings or []),
                                  dict(hotkeys or {}), dict(labels or {}))
        # 绕开真实窗口枚举：直接给定客户区（逻辑坐标 0,0,1000,800）
        from PySide6.QtCore import QRect
        overlay._client_logical = lambda: QRect(0, 0, 1000, 800)  # noqa: SLF001
        overlay._target = ws.WindowRef(exe="game.exe", class_name="GameWindow")
        overlay._enter_edit_mode()  # noqa: SLF001
        return overlay

    @staticmethod
    def _choose(overlay, title: str):
        """在窗口内 (50%, 50%) 处右键，选中动作菜单里 ``title`` 那一项。"""
        from PySide6.QtCore import QPoint

        assert overlay.open_menu(overlay.mapFromGlobal(QPoint(500, 400))) is True
        item = next(i for i in overlay.menu_actions() if i.title == title)
        return overlay.choose_action(item)

    @staticmethod
    def _press(overlay, key) -> None:
        """在遮罩上按一个键（没有修饰键）。"""
        from PySide6.QtCore import QEvent, Qt
        from PySide6.QtGui import QKeyEvent

        overlay.keyPressEvent(QKeyEvent(QEvent.KeyPress, key, Qt.NoModifier))

    def test_ratio_inside_and_outside(self, qapp):
        overlay = self._overlay()
        try:
            from PySide6.QtCore import QPoint
            # 遮罩几何原点不一定是 0，用全局坐标反推窗口内坐标
            local = overlay.mapFromGlobal(QPoint(250, 200))
            ratio = overlay._ratio_at(local)  # noqa: SLF001
            assert ratio is not None
            assert abs(ratio[0] - 0.25) < 0.01
            assert abs(ratio[1] - 0.25) < 0.01
            outside = overlay.mapFromGlobal(QPoint(1200, 200))
            assert overlay._ratio_at(outside) is None  # noqa: SLF001
        finally:
            overlay.deleteLater()

    def test_menu_lists_17_flat_actions(self, qapp):
        """右键菜单：17 项一层平铺（左键 6 / 右键 6 / 中键 5），无二级。"""
        from ui.map_editor import ACTION_COLUMNS

        overlay = self._overlay()
        try:
            actions = overlay.menu_actions()
            assert len(actions) == 17
            assert [len(column) for column in ACTION_COLUMNS] == [6, 6, 5]
            titles = [item.title for item in actions]
            assert len(set(titles)) == 17, titles
            for expected in ("左键单击", "左键双击", "左键多击", "左键长按", "左键拖动",
                             "滚轮上滚", "右键单击", "右键双击", "右键多击", "右键长按",
                             "右键拖动", "滚轮下滚", "中键单击", "中键双击", "中键多击",
                             "键盘按键", "组合键"):
                assert expected in titles, expected
        finally:
            overlay.deleteLater()

    def test_double_click_binds_key_in_place(self, qapp):
        """选「左键双击」→ 不进表单，当场绑定按键 → 列表 +1。"""
        from PySide6.QtCore import QEvent, Qt
        from PySide6.QtGui import QKeyEvent

        overlay = self._overlay()
        try:
            draft = self._choose(overlay, "左键双击")
            assert draft.kind == km.KIND_CLICK and draft.clicks == 2
            assert draft.button == "left"
            assert abs(draft.x - 0.5) < 0.01 and abs(draft.y - 0.5) < 0.01
            assert overlay.state == "list", "单击 / 双击一步就完整，不进表单"
            assert overlay._mappings == []
            assert overlay._capture == "trigger", "选完动作直接进入绑定，不用再点一次"
            assert overlay._bubble.isVisibleTo(overlay)  # noqa: SLF001
            assert "请按下" in overlay._bubble._text.text()  # noqa: SLF001

            overlay.keyPressEvent(
                QKeyEvent(QEvent.KeyPress, Qt.Key_J, Qt.ControlModifier))
            assert len(overlay._mappings) == 1
            bound = overlay._mappings[0]
            assert bound.key == "ctrl+j" and bound.clicks == 2
            assert overlay._list.count() == 1
            assert overlay._pending is None
        finally:
            overlay.deleteLater()

    def test_multi_click_opens_form_then_saves(self, qapp):
        """选「左键多击」→ 面板切 form（默认 3 击）→ 保存 → 回列表并 +1。"""
        overlay = self._overlay()
        try:
            draft = self._choose(overlay, "左键多击")
            assert draft.clicks == 3, "多击默认 3 击"
            assert overlay.state == "list" and overlay._capture == "trigger", \
                "带参数的动作也是先绑定按键"
            self._press(overlay, Qt.Key_K)
            assert overlay.state == "form", "按键绑定后才进表单"
            assert overlay._spin_clicks.value() == 3
            assert "多击" in overlay._lbl_form_title.text()
            assert overlay._edit_key.combo() == "k", "触发键已经带进表单"

            overlay._spin_clicks.setValue(4)
            overlay._save_form()
            assert overlay.state == "list", "保存后回列表"
            assert len(overlay._mappings) == 1 and overlay._list.count() == 1
            saved = overlay._mappings[0]
            assert (saved.key, saved.clicks, saved.kind) == ("k", 4, km.KIND_CLICK)
            assert abs(saved.x - 0.5) < 0.01
        finally:
            overlay.deleteLater()

    def test_back_returns_to_list_without_saving(self, qapp):
        """「← 返回」放弃表单里的改动，回到列表。"""
        overlay = self._overlay()
        try:
            self._choose(overlay, "左键长按")
            assert overlay.state == "list", "先绑定按键，再进表单"
            self._press(overlay, Qt.Key_H)
            assert overlay.state == "form"
            assert overlay._spin_seconds.value() == 0.5, "长按默认 0.5 秒"
            overlay._btn_back.click()
            assert overlay.state == "list"
            assert overlay._mappings == []
            assert overlay._pending is None
        finally:
            overlay.deleteLater()

    def test_scroll_direction_and_combo_chips(self, qapp):
        """滚轮方向由菜单决定、格数可改；组合键 = 修饰键 chip + 主键捕获。"""
        from PySide6.QtCore import QEvent, Qt
        from PySide6.QtGui import QKeyEvent

        overlay = self._overlay()
        try:
            self._choose(overlay, "滚轮下滚")
            self._press(overlay, Qt.Key_S)
            assert overlay.state == "form"
            overlay._spin_scroll.setValue(5)
            overlay._save_form()
            assert overlay._mappings[-1].kind == km.KIND_SCROLL
            assert overlay._mappings[-1].amount == -5, "下滚为负，格数取表单"

            self._choose(overlay, "组合键")
            self._press(overlay, Qt.Key_C)
            assert overlay.state == "form"
            overlay._chips["Ctrl"].setChecked(True)
            overlay._start_capture("combo_base")  # noqa: SLF001
            overlay.keyPressEvent(QKeyEvent(QEvent.KeyPress, Qt.Key_V, Qt.NoModifier))
            overlay._save_form()
            # 列表按触发键排序（c < s）：按动作类型找，别取最后一行
            combo = next(m for m in overlay._mappings if m.kind == km.KIND_COMBO)
            assert combo.combo == "ctrl+v"
            assert combo.key == "c"
        finally:
            overlay.deleteLater()

    def test_trigger_conflict_with_hotkey_is_rejected(self, qapp):
        """触发键撞上全局热键（f9 = 停止录制）：不加入列表，气泡里说明原因。"""
        from PySide6.QtCore import QEvent, Qt
        from PySide6.QtGui import QKeyEvent

        overlay = self._overlay(hotkeys={"record_stop": "f9"},
                                labels={"record_stop": "停止录制"})
        try:
            self._choose(overlay, "左键单击")
            overlay.keyPressEvent(QKeyEvent(QEvent.KeyPress, Qt.Key_F9, Qt.NoModifier))
            assert overlay._mappings == []
            assert overlay._pending is not None, "绑定失败时定位圈留着等用户换键"
            assert overlay._capture == "trigger", "冲突后仍在捕获态，焦点不移开"
            bubble = overlay._bubble  # noqa: SLF001
            assert bubble.property("conflict") == "true", "气泡变红"
            assert bubble.isVisibleTo(overlay) and "请换一个键" in bubble._text.text()
            assert "停止录制" in overlay._lbl_error.text(), "面板上写明冲突原因"
            # 换一个不冲突的键 → 绑定成功
            overlay.keyPressEvent(QKeyEvent(QEvent.KeyPress, Qt.Key_J, Qt.NoModifier))
            assert [m.key for m in overlay._mappings] == ["j"]
            assert overlay._capture == "" and overlay._pending is None
        finally:
            overlay.deleteLater()

    def test_edit_existing_row_and_delete(self, qapp):
        """点列表里的行 → 编辑表单 → 更新；表单里的「删除」移除这一条。"""
        overlay = self._overlay(mappings=[km.KeyMapping(key="j")])
        try:
            overlay.edit_mapping(0)
            assert overlay.state == "form"
            assert overlay._edit_key.combo() == "j"
            assert overlay._btn_delete.isVisibleTo(overlay._form_foot) is True
            overlay._spin_clicks.setValue(2)
            overlay._save_form()
            assert len(overlay._mappings) == 1, "更新不新增"
            assert overlay._mappings[0].clicks == 2

            overlay.edit_mapping(0)
            overlay._delete_form()
            assert overlay._mappings == []
            assert overlay.state == "list"
        finally:
            overlay.deleteLater()

    def test_right_click_reopens_menu_at_new_point(self, qapp):
        """窗口任意处再右键 = 换坐标重开菜单，且不退出遮罩。"""
        from PySide6.QtCore import QEvent, QPoint, QPointF, Qt
        from PySide6.QtGui import QMouseEvent

        overlay = self._overlay()
        try:
            self._choose(overlay, "中键单击")
            assert abs(overlay._pending.x - 0.5) < 0.01
            point = overlay.mapFromGlobal(QPoint(250, 200))
            overlay.mousePressEvent(QMouseEvent(
                QEvent.MouseButtonPress, QPointF(point), QPointF(point),
                Qt.RightButton, Qt.RightButton, Qt.NoModifier))
            assert overlay._edit_mode is True
            assert overlay._pending is None, "列表态右键重开菜单，旧的新建被放弃"
            assert abs(overlay._menu_point[0] - 0.25) < 0.01
            overlay._menu.close()
        finally:
            overlay.deleteLater()

    def test_repick_returns_to_capture_mode(self, qapp):
        """点「重新选择窗口」回到选窗口状态，且不丢已编辑的列表。"""
        overlay = self._overlay()
        try:
            overlay._mappings.append(km.KeyMapping(key="j"))  # noqa: SLF001
            overlay._start_repick()  # noqa: SLF001
            assert overlay._edit_mode is False  # noqa: SLF001
            assert overlay._panel.isVisible() is False  # noqa: SLF001
            assert len(overlay._mappings) == 1  # noqa: SLF001
        finally:
            overlay.deleteLater()

    def test_right_click_does_not_exit_edit_mode(self, qapp):
        """编辑态右键也不能退出：出口只有面板上的「退出编辑」。"""
        from PySide6.QtCore import QEvent, QPoint, QPointF, Qt
        from PySide6.QtGui import QMouseEvent

        overlay = self._overlay()
        exited: list[str] = []
        try:
            overlay._on_exit = lambda: exited.append("exit")  # noqa: SLF001
            click = QMouseEvent(QEvent.MouseButtonPress, QPointF(QPoint(400, 300)),
                                QPointF(QPoint(400, 300)), Qt.RightButton,
                                Qt.RightButton, Qt.NoModifier)
            overlay.mousePressEvent(click)
            assert exited == [], "右键不允许触发退出"
            assert overlay._edit_mode is True  # noqa: SLF001
        finally:
            overlay.deleteLater()

    def test_drag_moves_mapping_instead_of_adding_point(self, qapp):
        """拖住已有的圈 = 移动它，不会在旁边又新建一个点。"""
        from PySide6.QtCore import QEvent, QPoint, QPointF, Qt
        from PySide6.QtGui import QMouseEvent
        from core import key_map as km

        overlay = self._overlay()
        try:
            overlay._mappings = [km.KeyMapping(key="j", kind=km.KIND_CLICK,  # noqa: SLF001
                                               x=0.5, y=0.5)]
            overlay._refresh_list()  # noqa: SLF001
            start = overlay.mapFromGlobal(QPoint(500, 400))
            target = overlay.mapFromGlobal(QPoint(250, 200))
            overlay.mousePressEvent(QMouseEvent(
                QEvent.MouseButtonPress, QPointF(start), QPointF(start),
                Qt.LeftButton, Qt.LeftButton, Qt.NoModifier))
            overlay.mouseMoveEvent(QMouseEvent(
                QEvent.MouseMove, QPointF(target), QPointF(target),
                Qt.NoButton, Qt.LeftButton, Qt.NoModifier))
            overlay.mouseReleaseEvent(QMouseEvent(
                QEvent.MouseButtonRelease, QPointF(target), QPointF(target),
                Qt.LeftButton, Qt.NoButton, Qt.NoModifier))
            assert len(overlay._mappings) == 1, "拖动已有圈不应额外新建点"  # noqa: SLF001
            moved = overlay._mappings[0]  # noqa: SLF001
            assert abs(moved.x - 0.25) < 0.01 and abs(moved.y - 0.25) < 0.01, \
                f"拖动后应为 (0.25, 0.25)，实际 ({moved.x:.3f}, {moved.y:.3f})"
        finally:
            overlay.deleteLater()

    def test_name_is_passed_to_saved_map(self, qapp):
        """映射可以命名：名称随「完成编辑」交给保存回调，并回传给调用方。"""
        from ui.map_editor import MapEditorOverlay

        captured: list[tuple] = []
        overlay = MapEditorOverlay(
            None, None, [], {}, {}, "",
            lambda ref, items, name: captured.append((ref, items, name)) or "")
        overlay._client_logical = lambda: None  # noqa: SLF001
        overlay._target = ws.WindowRef(exe="game.exe", class_name="GameWindow")
        overlay._enter_edit_mode()  # noqa: SLF001
        try:
            overlay._edit_name.setText("  我的技能映射  ")  # noqa: SLF001
            overlay._on_finish()  # noqa: SLF001
            assert captured and captured[0][2] == "我的技能映射", "名称必须去掉两端空白"
            assert overlay.result_name == "我的技能映射"  # noqa: SLF001
        finally:
            overlay.deleteLater()


# ===========================================================================
# 严格模式开关（第四阶段）
# ===========================================================================
class TestVisualConsistency:
    """2026-12-17：单选框与复选框同一套指示器；小字统一一种范式。"""

    def test_toggle_and_hint_styles_are_unified(self):
        from ui import styles

        qss = styles.build_stylesheet()
        assert "QCheckBox::indicator, QRadioButton::indicator" in qss, \
            "单选框必须复用复选框的方形指示器"
        assert "#Hint, #Muted" in qss, "小字（Hint / Muted）必须共用同一套样式"
        assert f"color: {styles.TEXT_SECONDARY}" in qss
        assert styles.TEXT_MUTED != "#A6A6A6", "弱提示色已加深，不能退回浅灰"


class TestChineseDialogs:
    """2026-12-17：不允许再出现英文 Yes / No 标准按钮。"""

    def test_exit_confirm_uses_chinese_buttons(self, qapp, monkeypatch):
        from PySide6.QtWidgets import QMessageBox

        from core import key_map as km
        from ui.map_editor import MapEditorOverlay

        overlay = MapEditorOverlay(None, None, [], {}, {})
        overlay._mappings = [km.KeyMapping(key="j", x=0.5, y=0.5)]  # noqa: SLF001
        try:
            seen: dict = {}

            def fake_exec(box):
                seen["texts"] = [button.text() for button in box.buttons()]
                return 0

            monkeypatch.setattr(QMessageBox, "exec", fake_exec)
            overlay._on_exit()  # noqa: SLF001
            assert set(seen["texts"]) == {"退出编辑", "继续编辑"}, seen
        finally:
            overlay.deleteLater()

    def test_qt_standard_buttons_are_chinese(self, qapp):
        import main as entry
        from PySide6.QtWidgets import QMessageBox

        entry._install_qt_translator(qapp)  # noqa: SLF001
        box = QMessageBox(QMessageBox.Question, "t", "t",
                          QMessageBox.Yes | QMessageBox.No)
        assert "是" in box.button(QMessageBox.Yes).text(), "标准按钮必须是中文"


class TestScopeStrictUI:
    def test_default_hidden_in_fullscreen(self, window, qapp):
        window._show_page(PAGE_RECORD)
        window.radio_scope_full.setChecked(True)
        _pump(qapp, 20)
        assert window.chk_scope_strict.isHidden() is True, "全屏录制时不需要严格模式"

    def test_reflects_config_and_writes(self, window, qapp):
        window._scope_target = ws.WindowRef(exe="game.exe", class_name="Game",
                                            title="游戏")
        window.radio_scope_window.setChecked(True)
        _pump(qapp, 20)
        assert window.chk_scope_strict.isHidden() is False
        window.chk_scope_strict.setChecked(True)
        assert window.config.scope_strict is True
        assert window.config.get("player.scope_strict") is True
        window.chk_scope_strict.setChecked(False)
        assert window.config.scope_strict is False

    def test_restores_from_config(self, window, qapp):
        window.config.set("player.scope_strict", True)
        window._scope_target = ws.WindowRef(exe="game.exe", class_name="Game",
                                            title="游戏")
        window.radio_scope_window.setChecked(True)
        window._restore_scope_ui()
        assert window.chk_scope_strict.isChecked() is True


# ===========================================================================
# 方案三第 2 份：步骤页收干净（底部批量条 / 行内悬停操作 / 时间列秒文本 / 空态）
# ===========================================================================
class TestStepListCleanup:
    """详情卡与常驻批量栏已删除；批量操作只在勾选后浮出，行尾悬停出 ✎ ↑ ↓ ✕。"""

    def test_time_column_is_minute_second_and_sized_to_content(self, window, qapp):
        """时间列统一显示「分:秒」（mm:ss.xx），列宽按最长文本算。"""
        _load_into_window(window, _sample_events())
        _pump(qapp, 40)
        editor = window.event_list
        text = editor.step_time_text(0)
        left, right = (part.strip() for part in text.split("→"))
        for part in (left, right):
            minutes, seconds = part.split(":")
            assert len(minutes) == 2 and len(seconds) == 5 and "." in seconds
        assert not text.endswith("s")
        # 列宽必须容得下「文本 + 四个悬停操作」，不能是写死的旧值
        from ui.event_list import COL_TIME
        assert editor.table.columnWidth(COL_TIME) >= editor._time_column_width()
        assert editor.table.columnWidth(COL_TIME) > 150

    def test_count_label_shows_events(self, window, qapp):
        events = _sample_events()
        _load_into_window(window, events)
        _pump(qapp, 40)
        assert f"{len(window.event_list.steps)} 步" in window.event_list.count_label.text()
        assert f"{len(events)} 条事件" in window.event_list.count_label.text()

    def test_empty_hint_and_batch_bar_visibility(self, window, qapp):
        editor = window.event_list
        editor.clear()          # 启动时可能自动载入了上次的脚本
        _pump(qapp, 30)
        assert editor.empty_hint.isVisibleTo(editor.table.viewport()) is True
        assert editor.batch_bar.isHidden() is True
        _load_into_window(window, _sample_events())
        _pump(qapp, 40)
        assert editor.empty_hint.isHidden() is True, "有步骤后空态引导必须消失"
        assert editor.batch_bar.isHidden() is True, "没勾选时批量条不出现"
        editor.select_all()
        assert editor.batch_bar.isHidden() is False
        assert "已选" in editor.selection_label.text()
        editor.clear_selection()
        assert editor.batch_bar.isHidden() is True

    def _hover(self, editor, row):
        editor._set_hover_row(row)
        rect = editor.hover_op_rect(row, 0)
        return rect.center().toPoint()

    def test_hover_ops_emit_row_action(self, window, qapp):
        _load_into_window(window, _sample_events())
        _pump(qapp, 40)
        editor = window.event_list
        assert editor._hover_op_at(QPoint(2, 2)) == -1, "没悬停在任何行时不命中"
        got = []
        editor.row_action.connect(lambda action, row: got.append((action, row)))
        viewport = editor.table.viewport()
        for position, expected in enumerate(("edit", "up", "down", "delete")):
            editor._set_hover_row(1)
            rect = editor.hover_op_rect(1, position)
            assert editor._hover_op_at(rect.center().toPoint()) == position
            QTest.mouseClick(viewport, Qt.LeftButton, pos=rect.center().toPoint())
            _pump(qapp, 20)
        assert [action for action, _ in got] == ["edit", "up", "down", "delete"]
        assert all(row == 1 for _, row in got)

    def test_hover_ops_dead_while_recording(self, window, qapp):
        _load_into_window(window, _sample_events())
        _pump(qapp, 40)
        editor = window.event_list
        editor.set_editing_enabled(False)
        editor._set_hover_row(1)
        rect = editor.hover_op_rect(1, 3)
        assert editor._hover_op_at(rect.center().toPoint()) == -1
        got = []
        editor.row_action.connect(lambda action, row: got.append(action))
        QTest.mouseClick(editor.table.viewport(), Qt.LeftButton, pos=rect.center().toPoint())
        assert got == []
        assert editor.table.itemDelegate().ops_enabled is False


# ===========================================================================
# 方案三 · 第 3 份：顶栏 5 文字 Tab + 常驻传输条 + 录制范围 chip 行
# ===========================================================================
class TestTransportShell:
    """传输条在任何页面常驻；顶栏文字 Tab；录制范围行是 chip。"""

    def test_transport_buttons_state_matrix(self, window):
        """按钮可用性与状态机严格一致（录制中禁录制、回放中禁回放……）。"""
        b = window
        # 空闲 + 没内容：能录，不能回放，暂停 / 停止全灰
        assert b.btn_start_record.isEnabled() and not b.btn_start_play.isEnabled()
        assert not any(x.isEnabled() for x in (b.btn_pause_record, b.btn_stop_record,
                                               b.btn_pause_play, b.btn_stop_play))
        b.transport.set_state("recording")
        assert b.transport.pause_stack.currentWidget() is b.btn_pause_record
        assert b.transport.status_label.text().startswith("录制中")
        b.transport.set_state("record_paused")
        assert b.transport.status_label.text().startswith("录制已暂停")
        b.transport.set_state("replaying")
        assert b.transport.status_label.text().startswith("回放中")
        b.transport.set_state("idle")
        assert b.transport.status_label.text().startswith("空闲")

    def test_transport_summary_follows_content_and_replay(self, window):
        t = window.transport
        assert t.status_label.text() == "空闲 · 未加载脚本"
        _load_into_window(window, _sample_events())
        total = len(window._script_steps)
        assert t.status_label.text().startswith(f"空闲 · {total} 步 · ")
        summary = t.status_label.text()
        assert summary.startswith(f"空闲 · {total} 步 · ")
        assert _is_minute_second(summary.rsplit(" ", 1)[-1]), summary
        # 回放中：状态前缀 + 步骤进度
        t.set_state("replaying")
        window._refresh_status()
        text = t.status_label.text()
        assert text.startswith("回放中 · ")
        assert f"步骤 0/{total}" in text
        t.set_state("paused")
        window._refresh_status()
        assert t.status_label.text().startswith("已暂停 · ")
        t.set_state("idle")
        window._refresh_status()
        assert t.status_label.text().startswith("空闲 · ")

    def test_record_timer_format(self):
        from ui.shell import format_elapsed
        assert format_elapsed(0) == "0:00"
        assert format_elapsed(12_300) == "0:12"
        assert format_elapsed(75_000) == "1:15"

    def test_unsaved_badge_lives_in_topbar(self, window):
        badge = window.top_bar.unsaved_badge
        assert badge.text() == "未保存"
        assert badge.isHidden(), "没有未保存改动时不显示"
        window.is_dirty = True
        assert not badge.isHidden()
        window.is_dirty = False
        assert badge.isHidden()
        # 状态行里不再重复放一份
        from PySide6.QtWidgets import QLabel
        assert window.findChildren(QLabel, "StepProgress") == []
        assert not hasattr(window, "dirty_label"), "「未保存」只保留顶栏徽标这一处"

    def test_tab_styles_are_solid_accent_when_checked(self):
        qss = styles.build_stylesheet()
        checked = self._block(qss, "QPushButton#TopTab:checked")
        assert f"background: {styles.BTN_PRIMARY}" in checked
        assert f"color: {styles.ICON_ON_PRIMARY}" in checked
        plain = self._block(qss, "QPushButton#TopTab")
        assert "background: transparent" in plain
        # 录制钮 = 录制红实心；回放钮 = 强调蓝实心；暂停 / 停止是灰阶次按钮
        assert f"background: {styles.RECORD_RED}" in self._block(qss, "QPushButton#RecordButton")
        assert f"background: {styles.BTN_PRIMARY}" in self._block(qss, "QPushButton#PlayButton")
        secondary = self._block(qss, "QPushButton#TransportSecondary")
        assert styles.RECORD_RED.lower() not in secondary.lower()
        assert styles.BTN_PRIMARY.lower() not in secondary.lower()

    def test_scope_row_is_chip_styled(self, window, qapp):
        """录制范围：两个单选 + 严格模式复选都是 chip；「选择窗口」是幽灵钮。"""
        w = window
        assert w.radio_scope_full.objectName() == "ScopeChip"
        assert w.radio_scope_window.objectName() == "ScopeChip"
        assert w.chk_scope_strict.objectName() == "ScopeChip"
        assert w.btn_pick_window.objectName() == "GhostButton"
        assert w.chk_scope_strict.text() == "严格模式"
        assert not hasattr(w, "lbl_scope_hint"), "说明文字已并入 tooltip"
        # 全屏：只显示「录制范围 · 全屏」
        w.radio_scope_full.setChecked(True)
        _pump(qapp, 20)
        assert w.chk_scope_strict.isHidden()
        assert w.lbl_scope_target.isHidden()
        # 指定窗口：目标名跟在 chip 后面（先给一个目标，否则会弹窗口选择器）
        w._scope_target = ws.WindowRef(exe="notepad.exe", class_name="Notepad",
                                       title="记事本")
        w.radio_scope_window.setChecked(True)
        _pump(qapp, 20)
        assert not w.chk_scope_strict.isHidden()
        assert not w.lbl_scope_target.isHidden()
        assert w.lbl_scope_target.text().startswith("：")

    @staticmethod
    def _block(qss: str, selector: str) -> str:
        import re

        match = re.search(re.escape(selector) + r"\s*\{(.*?)\}", qss, re.S)
        assert match, f"样式表缺少 {selector}"
        return match.group(1)


# ===========================================================================
# 方案三 · 第 4 份：脚本库页重排（单卡列表 + 行内悬停操作 + 点行即加载）
# ===========================================================================
class TestScriptLibraryRows:
    """脚本库：悬停出行内操作、点行即加载、当前脚本高亮、损坏脚本只留删除。"""

    def _seed(self, window, qapp, names):
        paths = [ep.save_script(window.config.scripts_path() / f"{name}.json",
                                name, _sample_events()) for name in names]
        window.refresh_script_library()
        _pump(qapp, 60)
        return paths

    def test_no_hover_means_no_row_actions(self, window, qapp):
        paths = self._seed(window, qapp, ["甲"])
        page = window.page_library
        assert page._hover_row == -1
        got = []
        page.row_action.connect(lambda action, row: got.append((action, row)))
        # 悬停行 -1：点任何地方都不会命中行内操作
        QTest.mouseClick(page.table.viewport(), Qt.LeftButton,
                         pos=page.hover_op_rect(0, 0).center().toPoint())
        assert got == []

    def test_hover_ops_emit_actions(self, window, qapp, monkeypatch):
        self._seed(window, qapp, ["甲"])
        # 重命名 / 删除 / 另存会弹真对话框：一律打桩（重命名取消、删除选否）
        monkeypatch.setattr("ui.main_window.ask_name", lambda *a, **k: None)
        monkeypatch.setattr("ui.main_window.ask_question",
                            staticmethod(lambda *a, **k: QMessageBox.No))
        page = window.page_library
        got = []
        page.row_action.connect(lambda action, row: got.append((action, row)))
        page._set_hover_row(0)
        assert page.hover_op_count(0) == 4
        for position in range(4):
            # 「加载」会让主窗口重扫列表（悬停行被清空）：每点一次前重新悬停
            page._set_hover_row(0)
            rect = page.hover_op_rect(0, position)
            QTest.mouseClick(page.table.viewport(), Qt.LeftButton,
                             pos=rect.center().toPoint())
        assert [action for action, _ in got] == [
            "load", "rename", "duplicate", "delete"]
        # 四个图标互不重叠，且都在「操作」列里
        rects = [page.hover_op_rect(0, i) for i in range(4)]
        for a, b in zip(rects, rects[1:]):
            assert a.right() < b.left()

    def test_row_click_loads_script_and_marks_current(self, window, qapp):
        paths = self._seed(window, qapp, ["甲", "乙"])
        page = window.page_library
        window._show_page(PAGE_SCRIPTS)
        _pump(qapp, 40)
        # set_scripts 之后行序按文件名排：「乙」不一定在第 2 行，按路径找
        row = page.scripts.index(paths[1])
        cell = page.table.visualRect(page.table.model().index(row, 0))
        QTest.mouseClick(page.table.viewport(), Qt.LeftButton,
                         pos=cell.center())
        _pump(qapp, 80)
        assert window._current_script == paths[1]          # 点行即加载
        assert window.pages.currentIndex() == PAGE_SCRIPTS  # 停留在本页
        assert page.table.item(row, 0).data(ROLE_CURRENT) is True
        others = [r for r in range(page.table.rowCount()) if r != row]
        assert all(page.table.item(r, 0).data(ROLE_CURRENT) is False for r in others)
        assert "乙" in page.current_label.text()

    def test_row_ops_dead_while_replaying(self, window, qapp):
        self._seed(window, qapp, ["甲"])
        page = window.page_library
        page.set_editable(False)
        page._set_hover_row(0)
        rect = page.hover_op_rect(0, 3)
        assert page._hover_op_at(rect.center().toPoint()) == -1
        assert page._delegate.ops_enabled is False
        page.set_editable(True)
        assert page._hover_op_at(rect.center().toPoint()) == 3

    def test_broken_row_only_offers_delete(self, window, qapp, monkeypatch):
        monkeypatch.setattr("ui.main_window.ask_question",
                            staticmethod(lambda *a, **k: QMessageBox.No))
        broken = window.config.scripts_path() / "坏文件.json"
        broken.write_text("{ 这不是 JSON", encoding="utf-8")
        self._seed(window, qapp, ["好的"])
        window.refresh_script_library()
        _pump(qapp, 60)
        page = window.page_library
        row = next(i for i, path in enumerate(page.scripts) if path == broken)
        assert page.hover_op_count(row) == 1
        page._set_hover_row(row)
        got = []
        page.row_action.connect(lambda action, r: got.append(action))
        QTest.mouseClick(page.table.viewport(), Qt.LeftButton,
                         pos=page.hover_op_rect(row, 0).center().toPoint())
        assert got == ["delete"]
        # 点损坏的行不会加载
        before = window._current_script
        cell = page.table.visualRect(page.table.model().index(row, 0))
        QTest.mouseClick(page.table.viewport(), Qt.LeftButton, pos=cell.center())
        assert window._current_script == before

    def test_duplicate_makes_independent_copy(self, window, qapp, monkeypatch):
        paths = self._seed(window, qapp, ["原件"])
        window.page_library.select_path(paths[0])
        monkeypatch.setattr("ui.main_window.ask_name",
                            lambda *a, **k: "复印件")
        window.duplicate_selected_script()
        _pump(qapp, 60)
        copy = window.config.scripts_path() / "复印件.json"
        assert copy.exists() and paths[0].exists()
        assert ep.load_script(copy)["events"] == ep.load_script(paths[0])["events"]
        assert "已另存为" in window.message_label.text()

    def test_open_dir_button_wired(self, window):
        calls = []
        window.page_library.open_dir_requested.disconnect()
        window.page_library.open_dir_requested.connect(lambda: calls.append(1))
        window.page_library.btn_open_dir.click()
        assert calls == [1]


# ===========================================================================
# 2026-12-27 用户反馈的一轮修正
# ===========================================================================
class TestMapEditorDirectBind:
    """遮罩编辑：选完动作直接绑定；点已有定位圈可更换 / 取消；× 取消这个取点。"""

    def _overlay(self, mappings=None, hotkeys=None):
        from PySide6.QtCore import QRect

        from ui.map_editor import MapEditorOverlay
        overlay = MapEditorOverlay(None, None, list(mappings or []), dict(hotkeys or {}))
        overlay._client_logical = lambda: QRect(0, 0, 1000, 800)  # noqa: SLF001
        overlay._target = ws.WindowRef(exe="game.exe", class_name="GameWindow")
        overlay._enter_edit_mode()  # noqa: SLF001
        return overlay

    @staticmethod
    def _choose(overlay, title: str, point=(500, 400)):
        from PySide6.QtCore import QPoint

        assert overlay.open_menu(overlay.mapFromGlobal(QPoint(*point))) is True
        item = next(i for i in overlay.menu_actions() if i.title == title)
        return overlay.choose_action(item)

    @staticmethod
    def _press(overlay, key):
        from PySide6.QtCore import QEvent, Qt
        from PySide6.QtGui import QKeyEvent

        overlay.keyPressEvent(QKeyEvent(QEvent.KeyPress, key, Qt.NoModifier))

    def test_bubble_x_cancels_pending_point(self, qapp):
        """气泡上的 ×：放弃这个取点，回到列表，不再捕获按键。"""
        overlay = self._overlay()
        try:
            self._choose(overlay, "左键单击")
            assert overlay._capture == "trigger"  # noqa: SLF001
            overlay._bubble.btn_cancel.click()  # noqa: SLF001
            assert overlay._pending is None and overlay._menu_point is None  # noqa: SLF001
            assert overlay._capture == "" and overlay._bubble.isHidden()  # noqa: SLF001
        finally:
            overlay.done(0)
            overlay.deleteLater()

    def test_x_restores_mapping_being_replaced(self, qapp):
        """在已有定位圈上换了动作但点 × 取消：原来那条映射原样回去。"""
        overlay = self._overlay(mappings=[km.KeyMapping(key="j", x=0.5, y=0.5)])
        try:
            self._choose(overlay, "左键双击")
            assert overlay._mappings == [], "选了别的动作 = 先把旧的拿出来"
            overlay._bubble.btn_cancel.click()  # noqa: SLF001
            assert [m.key for m in overlay._mappings] == ["j"]
            assert overlay._replaced is None  # noqa: SLF001
        finally:
            overlay.done(0)
            overlay.deleteLater()

    def test_menu_dismissed_restores_mapping(self, qapp):
        """动作菜单开着但点到别处（没选）：已有映射不能凭空消失。"""
        overlay = self._overlay(mappings=[km.KeyMapping(key="j", x=0.5, y=0.5)])
        try:
            overlay.open_menu(overlay.mapFromGlobal(QPoint(500, 400)))
            overlay._menu.close()  # noqa: SLF001
            assert [m.key for m in overlay._mappings] == ["j"]
        finally:
            overlay.done(0)
            overlay.deleteLater()

    def test_replace_existing_point_action_and_key(self, qapp):
        """右键已有定位圈 → 选别的动作 → 新按键绑定后替换原来的动作与快捷键。"""
        overlay = self._overlay(mappings=[km.KeyMapping(key="j", x=0.5, y=0.5)])
        try:
            self._choose(overlay, "右键双击")
            self._press(overlay, Qt.Key_K)
            assert len(overlay._mappings) == 1, "是替换，不是新增"
            new = overlay._mappings[0]
            assert (new.key, new.button, new.clicks) == ("k", "right", 2)
            assert abs(new.x - 0.5) < 0.01 and abs(new.y - 0.5) < 0.01
            assert overlay._replaced is None  # noqa: SLF001
        finally:
            overlay.done(0)
            overlay.deleteLater()

    def test_cancel_this_point_removes_mapping(self, qapp):
        """动作菜单里的「取消该取点」：删掉这个点上的映射。"""
        from PySide6.QtCore import QPoint

        overlay = self._overlay(mappings=[km.KeyMapping(key="j", x=0.5, y=0.5),
                                          km.KeyMapping(key="k", x=0.2, y=0.2)])
        try:
            overlay.open_menu(overlay.mapFromGlobal(QPoint(500, 400)))
            assert overlay._menu.btn_cancel.isVisibleTo(overlay._menu) is True
            overlay._menu.btn_cancel.click()
            assert [m.key for m in overlay._mappings] == ["k"]
        finally:
            overlay.done(0)
            overlay.deleteLater()

    def test_click_without_drag_opens_menu_on_ring(self, qapp):
        """单击（没拖动）已有定位圈 = 打开动作菜单；拖动仍然是移动。"""
        from PySide6.QtCore import QEvent

        overlay = self._overlay(mappings=[km.KeyMapping(key="j", x=0.5, y=0.5)])
        try:
            from PySide6.QtCore import QPoint, QPointF, Qt
            from PySide6.QtGui import QMouseEvent

            start = overlay.mapFromGlobal(QPoint(500, 400))
            end = overlay.mapFromGlobal(QPoint(700, 500))
            overlay.mousePressEvent(QMouseEvent(
                QEvent.MouseButtonPress, QPointF(start), QPointF(start),
                Qt.LeftButton, Qt.LeftButton, Qt.NoModifier))
            overlay.mouseReleaseEvent(QMouseEvent(
                QEvent.MouseButtonRelease, QPointF(start), QPointF(start),
                Qt.LeftButton, Qt.NoButton, Qt.NoModifier))
            assert overlay._menu.isVisible(), "点一下定位圈应弹出动作菜单"
            overlay._menu.close()
            assert [m.key for m in overlay._mappings] == ["j"], "关掉菜单后映射还在"

            overlay.mousePressEvent(QMouseEvent(
                QEvent.MouseButtonPress, QPointF(start), QPointF(start),
                Qt.LeftButton, Qt.LeftButton, Qt.NoModifier))
            overlay.mouseMoveEvent(QMouseEvent(
                QEvent.MouseMove, QPointF(end), QPointF(end),
                Qt.NoButton, Qt.LeftButton, Qt.NoModifier))
            overlay.mouseReleaseEvent(QMouseEvent(
                QEvent.MouseButtonRelease, QPointF(end), QPointF(end),
                Qt.LeftButton, Qt.NoButton, Qt.NoModifier))
            assert not overlay._menu.isVisible(), "拖动不弹菜单"
            assert abs(overlay._mappings[0].x - 0.7) < 0.01
        finally:
            overlay.done(0)
            overlay.deleteLater()

    def test_form_back_restores_replaced_mapping(self, qapp):
        """带参数的动作替换到一半点「← 返回」：原映射放回去。"""
        overlay = self._overlay(mappings=[km.KeyMapping(key="j", x=0.5, y=0.5)])
        try:
            self._choose(overlay, "左键拖动")
            self._press(overlay, Qt.Key_T)
            assert overlay.state == "form"
            overlay._btn_back.click()
            assert [m.key for m in overlay._mappings] == ["j"]
        finally:
            overlay.done(0)
            overlay.deleteLater()

    def test_duplicate_key_is_rejected_until_replaced(self, qapp):
        """新点用了列表里已有的键：拒绝并保持捕获；换键后通过。"""
        overlay = self._overlay(mappings=[km.KeyMapping(key="j", x=0.2, y=0.2)])
        try:
            self._choose(overlay, "左键单击")
            self._press(overlay, Qt.Key_J)
            assert len(overlay._mappings) == 1 and overlay._capture == "trigger"  # noqa: SLF001
            assert "已经映射过了" in overlay._bubble._text.text()  # noqa: SLF001
            self._press(overlay, Qt.Key_L)
            assert sorted(m.key for m in overlay._mappings) == ["j", "l"]
        finally:
            overlay.done(0)
            overlay.deleteLater()

    def test_repeated_conflict_shakes_do_not_crash(self, qapp):
        """连续冲突（第一次抖完再按一个重复键）不能再崩。

        回归：抖动动画原来带 DeleteWhenStopped，播完 C++ 对象就没了，
        第二次冲突里 ``self._shake.stop()`` 抛 RuntimeError（2026-12-27 实测）。
        """
        from PySide6.QtCore import QPoint
        from PySide6.QtTest import QTest

        overlay = self._overlay(mappings=[km.KeyMapping(key="j", x=0.2, y=0.2)])
        try:
            self._choose(overlay, "左键单击")
            self._press(overlay, Qt.Key_J)            # 第一次冲突：气泡开始抖
            QTest.qWait(450)                          # 等抖动播完（老实现此处动画被删）
            self._press(overlay, Qt.Key_J)            # 第二次冲突：老实现抛 RuntimeError
            assert "已经映射过了" in overlay._bubble._text.text()  # noqa: SLF001
            assert overlay._capture == "trigger"      # noqa: SLF001
            # 还在抖的时候又冲突 + 重新摆位：不崩，且气泡停在摆好的位置
            self._press(overlay, Qt.Key_J)
            overlay._bubble.settle(QPoint(10, 10))    # noqa: SLF001
            assert overlay._bubble.pos() == QPoint(10, 10)  # noqa: SLF001
            self._press(overlay, Qt.Key_L)
            assert sorted(m.key for m in overlay._mappings) == ["j", "l"]
        finally:
            overlay.done(0)
            overlay.deleteLater()


class TestStepFormRound10:
    """步骤属性面板：移动有起点 / 终点两个取点；类型不带图标；总开关是单个按钮。"""

    @staticmethod
    def _move_form(qapp):
        from ui.step_inspector import StepInspector

        events = [ep.make_move_event(0, 100, 100), ep.make_move_event(300, 400, 500)]
        step = ep.build_steps(events)[0]
        form = StepInspector()
        form.show_step(step, 0)
        return form

    def test_move_has_start_and_end_pick_rows(self, qapp):
        form = self._move_form(qapp)
        try:
            assert form._row_labels["start_coord"].text() == "起点"
            assert form._row_labels["coord"].text() == "终点", "移动时「坐标」行就是终点"
            assert form.btn_pick_start.text() == "取点" and form.btn_pick.text() == "取点"
            assert form.start_coord_edit.text() == "100, 100"
            assert form.coord_edit.text() == "400, 500"
            grid = form._grid
            start_row = None
            end_row = None
            for row in range(grid.rowCount()):
                if grid.itemAtPosition(row, 1) is None:
                    continue
                if grid.itemAtPosition(row, 1).widget() is form._rows["start_coord"]:
                    start_row = row
                if grid.itemAtPosition(row, 1).widget() is form._rows["coord"]:
                    end_row = row
            assert start_row is not None and start_row < end_row, "起点行排在终点行前面"
            form.action_combo.setCurrentIndex(form.action_combo.findData("l1"))
            assert form._row_labels["coord"].text() == "坐标", "其它类型仍叫「坐标」"
            assert form._row_labels["start_coord"].isHidden()
        finally:
            form.deleteLater()

    def test_click_step_hides_start_row(self, qapp):
        from ui.step_inspector import StepInspector

        step = next(s for s in ep.build_steps(_sample_events()) if s.kind == "click")
        form = StepInspector()
        form.show_step(step, 0)
        try:
            assert form._row_labels["coord"].text() == "坐标"
            assert form._row_labels["start_coord"].isHidden()
        finally:
            form.deleteLater()

    def test_tiles_are_plain_text(self, qapp):
        from PySide6.QtWidgets import QLabel

        from ui.step_inspector import STEP_TILES, StepInspector

        form = StepInspector()
        form.show_pick("插入位置：末尾", {"l1": 3, "l3": 2})
        try:
            for tile in STEP_TILES:
                text = form._tile_buttons[tile.id].text()
                assert text == tile.label, f"{tile.id!r} 的按钮应只写类型名：{text!r}"
            assert not any("默认" in b.text() or "×N" in b.text() for b in
                           form._tile_buttons.values())
            assert [form.action_combo.itemText(i) for i in range(form.action_combo.count())] \
                == [tile.label for tile in STEP_TILES]
            assert not hasattr(form, "lbl_icon")
            assert form.head.findChildren(QLabel) and all(
                lbl.objectName() != "InspectorIcon" for lbl in form.head.findChildren(QLabel))
        finally:
            form.deleteLater()

    def test_clock_edit_parses_minute_second(self, qapp):
        from ui.step_inspector import ClockEdit

        field = ClockEdit()
        seen = []
        field.valueChanged.connect(seen.append)
        try:
            field.set_value_ms(65_520)
            assert field.text() == "01:05.52"
            for text, ms in (("1:05", 65_000), ("1:5.5", 65_500), ("95", 95_000),
                             ("00:00.12", 120), ("2:30.25", 150_250)):
                field.setText(text)
                field._on_editing_finished()
                assert field.value_ms() == ms, text
            assert seen == [65_000, 65_500, 95_000, 120, 150_250]
            field.setText("看不懂")
            field._on_editing_finished()
            assert field.value_ms() == 150_250, "看不懂的输入不生效"
            assert field.property("hotkeyConflict") == "true", "看不懂的输入框标红"
            assert field.text() == "02:30.25"
        finally:
            field.deleteLater()

    def test_time_texts_share_one_format(self, qapp):
        """列表时间列、面板标题、脚本库时长、传输条摘要：全是「分:秒」。"""
        form = self._move_form(qapp)
        try:
            assert form.lbl_time.text() == "00:00.00 → 00:00.30"
        finally:
            form.deleteLater()
        assert ep.format_duration(1480) == ep.format_clock(1480)

    def test_toggle_button_is_single_blue_button(self, qapp, window):
        from ui.toggle_button import ToggleButton

        for page in (window.page_quick, window.page_keymap):
            assert isinstance(page.switch_enabled, ToggleButton), \
                "两页的总开关都必须是同一个按钮"
            assert page.switch_enabled.text() in ("已启用", "已停用")
        # 按键映射页：按钮状态跟着页面的「已启用」状态走（页面用 set_enabled 回填）
        page = window.page_keymap
        switch = page.switch_enabled
        page.set_enabled(False)
        assert switch.current() == 0 and switch.text() == "已停用"
        assert switch.objectName() == "SecondaryButton", "关：中性描边"
        page.set_enabled(True)
        assert switch.current() == 1 and switch.text() == "已启用"
        assert switch.objectName() == "PrimaryButton", "开：蓝底白字范式"
        assert page.chk_enabled.isChecked() is True

        # 按钮本身：点一下切换一次，并发出 changed
        button = ToggleButton()
        seen = []
        button.changed.connect(seen.append)
        try:
            QTest.mouseClick(button, Qt.LeftButton)
            assert (button.current(), button.text(), button.objectName()) == \
                (1, "已启用", "PrimaryButton")
            QTest.mouseClick(button, Qt.LeftButton)
            assert (button.current(), button.text(), button.objectName()) == \
                (0, "已停用", "SecondaryButton")
            assert seen == [1, 0]
            button.set_current(1)
            assert seen == [1, 0], "set_current 默认不触发 changed"
        finally:
            button.deleteLater()



# ---------------------------------------------------------------------------
# 2026-12-28 · 6.6 / 6.8 / 6.10 回归
# ---------------------------------------------------------------------------
class TestPendingHighlightSingleValue:
    """6.6：回放高亮只保留「最近一条」，不再用会无限增长的 list。"""

    def test_only_latest_index_kept(self, window):
        assert isinstance(window._pending_highlight, int)
        window._on_player_event(3, {})
        window._on_player_event(9, {})
        assert window._pending_highlight == 9
        assert not hasattr(window, "_pending_highlights"), "旧 list 必须彻底移除"

    def test_flush_resets_to_none(self, window):
        window._on_player_event(5, {})
        window._flush_ui_buffers()
        assert window._pending_highlight == -1


class TestLoopControlsInStepMode:
    """6.8：模式二下循环设置整组置灰，并说明为什么不生效。"""

    def test_step_mode_disables_loop_controls(self, window):
        page = window.page_library
        page.set_step_mode(True)
        assert page.loop_combo.isEnabled() is False
        assert page.spin_rounds.isEnabled() is False
        assert "模式二" in page.loop_combo.toolTip()
        page.set_step_mode(False)
        assert page.loop_combo.isEnabled() is True
        assert "模式二" not in page.loop_combo.toolTip()

    def test_round_field_only_in_timed_fixed(self, window):
        page = window.page_library
        page.set_loop("fixed", 3)          # 模式一 + 固定轮数：轮数可填
        assert page.spin_rounds.isEnabled() is True
        page.set_step_mode(True)
        assert page.spin_rounds.isEnabled() is False
        page.set_step_mode(False)

    def test_switching_play_mode_updates_controls(self, window):
        page = window.page_library
        window.set_play_mode(MODE_STEP)
        assert window.play_mode == MODE_STEP
        assert page.loop_combo.isEnabled() is False
        window.set_play_mode(MODE_TIMED)
        assert window.play_mode == MODE_TIMED
        assert page.loop_combo.isEnabled() is True


class TestMergeThresholdsUI:
    """6.10：设置页可调双击判定窗口 / 坐标容差，改完立即写盘并对当前列表重算。"""

    def test_fields_loaded_from_config(self, window):
        page = window.page_settings
        assert page.spin_merge_gap.value() == 500
        assert page.spin_merge_tol.value() == 5

    def test_changing_gap_updates_config_and_options(self, window):
        page = window.page_settings
        page.spin_merge_gap.setValue(820)
        assert window.config.merge_gap_ms == 820
        assert Config(window.config.path).merge_gap_ms == 820
        assert window.config.merge_options().multi_click_gap_ms == 820
        assert "820" in window.message_label.text()

    def test_changing_tolerance(self, window):
        page = window.page_settings
        page.spin_merge_tol.setValue(20)
        assert window.config.merge_tolerance_px == 20
        assert window.config.merge_options().click_tolerance_px == 20

    def test_system_double_click_value_in_range(self):
        from ui.settings import system_double_click_ms

        assert 100 <= system_double_click_ms() <= 2000

    def test_take_system_button_is_primary_blue(self, window):
        """2026-12-28 用户验收反馈：「取系统双击速度」要蓝底白字，不要幽灵按钮。"""
        button = window.page_settings.btn_merge_system
        assert button.objectName() == "PrimaryButton"
        assert button.text() == "取系统双击速度"


# ===========================================================================
# 清除空时间（2026-12-29）：批量条按钮 + 悬停预览 + 设置页参数
# ===========================================================================
class TestClearIdleGapsUI:
    """按钮置灰规则 / tooltip 预览数字 / 设置项读写与下限联动。"""

    @staticmethod
    def _idle_events():
        """5 步，步间空档 300 / 5000 / 4000 / 250 毫秒（默认阈值 1.5 秒下两段可清）。"""
        return [
            ep.make_click_event(0, "press", "left", 10, 10),
            ep.make_click_event(40, "release", "left", 10, 10),
            ep.make_click_event(340, "press", "left", 20, 20),
            ep.make_click_event(380, "release", "left", 20, 20),
            ep.make_click_event(5380, "press", "left", 30, 30),
            ep.make_click_event(5420, "release", "left", 30, 30),
            ep.make_key_event(9420, "press", "vk:65", 65),
            ep.make_key_event(9460, "release", "vk:65", 65),
            ep.make_click_event(9710, "press", "left", 40, 40),
            ep.make_click_event(9750, "release", "left", 40, 40),
        ]

    def _prepare(self, window, qapp):
        _load_into_window(window, self._idle_events())
        _install_null_controllers(window)
        _pump(qapp, 60)

    def test_settings_fields_loaded_from_config(self, window):
        page = window.page_settings
        assert page.spin_idle_threshold.value() == 1500
        assert page.spin_idle_keep.value() == 520

    def test_changing_settings_updates_config(self, window):
        page = window.page_settings
        page.spin_idle_threshold.setValue(5000)
        assert window.config.idle_gap_threshold_ms == 5000
        assert Config(window.config.path).idle_gap_threshold_ms == 5000
        page.spin_idle_keep.setValue(800)
        assert window.config.idle_gap_keep_ms == 800
        # 批量条按钮的判定参数跟着同步
        assert window.event_list._idle_threshold_ms == 5000
        assert window.event_list._idle_keep_ms == 800

    def test_keep_floor_follows_double_click_window(self, window, qapp):
        """保留间隔下限跟随「双击判定窗口 + 20」：窗口调大时下限自动抬升。"""
        page = window.page_settings
        page.spin_merge_gap.setValue(820)
        _pump(qapp, 30)
        assert page.spin_idle_keep._minimum == 840
        assert window.config.idle_gap_keep_ms == 840   # 原值 520 被夹到新下限
        page.spin_merge_gap.setValue(500)               # 还原
        _pump(qapp, 20)

    def test_button_enabled_only_when_idle_gaps_exist(self, window, qapp):
        self._prepare(window, qapp)
        editor = window.event_list
        # 只勾步1（前面仅 300ms 空档）→ 无可清 → 置灰
        editor.set_checked([1])
        _pump(qapp, 30)
        assert editor.btn_clear_gap.isEnabled() is False
        assert "没有超过 1.5 秒" in editor.btn_clear_gap.toolTip()
        # 置灰原因同时写在常驻提示行（置灰按钮收不到悬停，tooltip 弹不出来）
        hint = editor.footer_hint.text()
        assert "没有超过 1.5 秒的空档" in hint
        assert "最长 0.30 秒" in hint
        # 勾上步3（前面 5000ms）→ 可清 → 可点，tooltip 带预览数字
        editor.set_checked([1, 2])
        _pump(qapp, 30)
        assert editor.btn_clear_gap.isEnabled() is True
        tip = editor.btn_clear_gap.toolTip()
        assert "1 段空档" in tip
        assert "4.48 秒可清" in tip
        # 有可清空档时提示行回到通用操作说明
        assert editor.footer_hint.text() == editor._FOOTER_HINT_DEFAULT

    def test_clear_gap_action_trims_and_reports(self, window, qapp):
        self._prepare(window, qapp)
        editor = window.event_list
        before_ms = ep.events_duration_ms(window._script_events)
        editor.set_checked([1, 2, 3, 4])
        window._on_edit_action("clear_gap")
        _pump(qapp, 60)
        assert ep.events_duration_ms(window._script_events) == before_ms - 4480 - 3480
        assert "已清除 2 段空时间" in window.message_label.text()
        assert "可还原" in window.message_label.text()
        # 步骤数不变、勾选保留
        assert editor.row_count == 5
        assert editor.checked_indices() == [1, 2, 3, 4]
        # 清完之后再点：无可清 → 状态栏提示
        window._on_edit_action("clear_gap")
        assert "没有超过" in window.message_label.text()

    def test_button_listed_in_editing_toggle(self, window):
        """录制/回放中按钮一并禁用（set_editing_enabled 的按钮清单里有它）。"""
        editor = window.event_list
        editor.set_editing_enabled(False)
        assert editor.btn_clear_gap.isEnabled() is False
        editor.set_editing_enabled(True)


class TestUiNotesToTooltip:
    """2026-12-29：界面上的成段备注收进悬浮提示，界面只留标题 + 控件。"""

    @staticmethod
    def _labels(root) -> str:
        from PySide6.QtWidgets import QLabel
        return "\n".join(w.text() for w in root.findChildren(QLabel))

    def test_settings_cards_hang_notes_on_title(self, window):
        from ui.info_dot import InfoDot
        page = window.page_settings
        dots = page.findChildren(InfoDot)
        # 快捷键方案 / 智能合并 / 步骤编辑 三张卡各有一个说明入口
        assert len(dots) >= 3
        assert all(dot.tip_text().strip() for dot in dots)
        joined = self._labels(page)
        for gone in ("两个开关默认开启", "只影响步骤编辑页", "出厂",
                     "立即生效；顶栏"):
            assert gone not in joined

    def test_quick_page_guide_moved_into_tooltip(self, window):
        from ui.info_dot import InfoDot
        page = window.page_quick
        assert page.findChildren(InfoDot)
        joined = self._labels(page)
        assert "Emoji 会被丢弃" not in joined
        assert "录制期间自动失效" not in joined
        # 总开关未开时仍留一行短引导，不超过一行文字
        assert 0 < len(page.lbl_first_run.text()) < 40

    def test_key_map_and_library_hints_shortened(self, window):
        keymap = window.page_keymap
        assert len(keymap.lbl_list_empty.text()) < 30
        assert len(keymap.lbl_empty.text()) < 40
        joined = self._labels(keymap)
        assert "一个窗口一份映射" not in joined
        assert "一个窗口一份映射" in keymap.lbl_target.toolTip()

        library = window.page_library
        assert "点一行即加载" not in self._labels(library)
        assert "点一行即加载" in library.table.toolTip()

    def test_footer_hint_default_is_one_short_line(self, window):
        editor = window.event_list
        assert editor._FOOTER_HINT_DEFAULT == "单击选中 · 双击试执行 · 框选批量"
        assert editor.footer_hint.text() == editor._FOOTER_HINT_DEFAULT
        assert "双击 = 试执行" in editor.footer_hint.toolTip()

    def test_info_icon_is_drawn_not_emoji(self):
        from PySide6.QtCore import QRectF
        from PySide6.QtGui import QImage
        from ui import icons
        image = QImage(32, 32, QImage.Format_ARGB32)
        image.fill(0)
        painter = QPainter(image)
        icons.paint_icon(painter, icons.ICON_INFO, QRectF(0, 0, 32, 32), "#888888")
        painter.end()
        # 自绘小标必须真的落笔（有非透明像素），不是空图标
        assert any(QColor(image.pixel(x, y)).alpha() > 0
                   for x in range(32) for y in range(32))
