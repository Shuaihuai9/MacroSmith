"""渲染各界面截图到 docs/，用于目视验收。

    python tools/render_shot.py

生成：
* ``screenshot-record.png``   录制与步骤编辑器（模式一，带勾选）
* ``screenshot-steps.png``    模式二单步 + 当前执行行高亮
* ``screenshot-library.png``  脚本库（列表 + 预览）
* ``screenshot-settings.png`` 设置页（四张卡片）
* ``screenshot-step-form.png`` 步骤页右侧属性面板（改某一步的参数）
* ``screenshot-keymap.png``   按键映射页（窗口列表 + 映射明细）
* ``screenshot-quick.png``    快捷输入页（总开关 + 密码槽 + 敲击细节）

在**真实平台**跑（不要设 ``QT_QPA_PLATFORM=offscreen``：离屏下 Qt 常枚举不到
中文字体，截出来是方块）。运行时会有一个窗口闪几秒。
"""

from __future__ import annotations

import sys
import tempfile
from pathlib import Path
from typing import Callable, Optional

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from PySide6.QtCore import QTimer  # noqa: E402
from PySide6.QtWidgets import QApplication  # noqa: E402

from core import event_parser as ep  # noqa: E402
from core.config import Config  # noqa: E402
from core import key_map as km  # noqa: E402
from core.player import MODE_STEP, MODE_TIMED  # noqa: E402
from ui import styles  # noqa: E402
from ui.main_window import (PAGE_RECORD, PAGE_SCRIPTS,  # noqa: E402
                            PAGE_KEYMAP, PAGE_QUICK, PAGE_SETTINGS, MainWindow)
from utils.win_utils import enable_dpi_awareness  # noqa: E402

OUT_DIR = Path(__file__).resolve().parent.parent / "docs"


def sample_events() -> list[dict]:
    """一段有代表性的演示脚本。

    刻意控制在 9 步左右，让截图里能完整看到每一种步骤形态
    （移动 / 单击 / 滚轮 / 键盘 / 组合键 / N 连击）。
    """
    return [
        ep.make_move_event(0, 480, 320),
        ep.make_move_event(14, 486, 322),
        ep.make_move_event(28, 502, 330),
        ep.make_move_event(90, 640, 400),
        ep.make_click_event(140, "press", "left", 640, 400),
        ep.make_click_event(180, "release", "left", 640, 400),
        ep.make_scroll_event(300, 0, -3, 760, 468),
        ep.make_key_event(420, "press", "vk:65", 65),
        ep.make_key_event(460, "release", "vk:65", 65),
        ep.make_key_event(520, "press", "vk:16", 16),
        ep.make_key_event(560, "press", "vk:65", 65),
        ep.make_key_event(600, "release", "vk:65", 65),
        ep.make_key_event(640, "release", "vk:16", 16),
        # v0.5：真实录制里 Ctrl 拿不到 vk，用键名形态；会被识别成一步组合键
        ep.make_key_event(860, "press", "ctrl_l", None),
        ep.make_key_event(875, "press", "vk:86", 86),
        ep.make_key_event(920, "release", "vk:86", 86),
        ep.make_key_event(935, "release", "ctrl_l", None),
        # v0.5：连续 4 次快速点击 -> 一步「鼠标连击4次」（连击次数不设上限）
        ep.make_click_event(1080, "press", "left", 640, 400),
        ep.make_click_event(1120, "release", "left", 640, 400),
        ep.make_click_event(1200, "press", "left", 640, 400),
        ep.make_click_event(1240, "release", "left", 640, 400),
        ep.make_click_event(1320, "press", "left", 640, 400),
        ep.make_click_event(1360, "release", "left", 640, 400),
        ep.make_click_event(1440, "press", "left", 640, 400),
        ep.make_click_event(1480, "release", "left", 640, 400),
    ]


class _NullMouse:
    """不做真实注入的鼠标控制器。"""

    _position = (0, 0)

    @property
    def position(self):
        return self._position

    @position.setter
    def position(self, value):
        self._position = value

    def press(self, _button):
        pass

    def release(self, _button):
        pass

    def scroll(self, _dx, _dy):
        pass

    def release_all(self):
        pass


class _NullKeyboard:
    def press(self, _key):
        pass

    def release(self, _key):
        pass

    def release_all(self):
        pass


def main() -> int:
    enable_dpi_awareness()
    app = QApplication(sys.argv[:1])
    app.setStyleSheet(styles.build_stylesheet())

    # 截图工具不应弹出任何模态对话框（否则会卡住渲染流程）
    from PySide6.QtWidgets import QMessageBox

    for name in ("question", "warning", "information", "critical"):
        setattr(QMessageBox, name, staticmethod(lambda *a, **k: QMessageBox.Discard))

    tmp = Path(tempfile.mkdtemp())
    config = Config(tmp / "config.json")
    config.set("scripts_dir", str(tmp / "scripts"))
    config.save()

    window = MainWindow(config)
    events = sample_events()
    window.set_script_name("演示脚本-登录流程", mark_dirty=False)
    window.apply_steps(events, mark_unsaved=False)
    window.player.set_controllers(mouse_ctl=_NullMouse(), keyboard_ctl=_NullKeyboard())
    window.show()

    # 另外造两个脚本文件，供脚本库页面展示
    scripts_dir = config.scripts_path()
    ep.save_script(scripts_dir / "演示脚本-登录流程.json", "演示脚本-登录流程", events)
    ep.save_script(scripts_dir / "演示脚本-下单流程.json", "演示脚本-下单流程",
                   [ep.make_move_event(i * 120, 300 + i * 10, 240 + i * 8) for i in range(6)]
                   + [ep.make_click_event(800, "press", "left", 360, 280),
                      ep.make_click_event(840, "release", "left", 360, 280)])
    ep.save_script(scripts_dir / "演示脚本-签到.json", "演示脚本-签到",
                   [ep.make_key_event(0, "press", "vk:16", 16)])

    steps: list[tuple[str, Callable[[], None], Optional[int]]] = []

    def shot_record() -> None:
        window._show_page(PAGE_RECORD)
        window.set_play_mode(MODE_TIMED, persist=False)
        window.refresh_script_library()
        window.event_list.set_checked([1, 2, 3])
        window._set_message("模式一：按 F6 开始原速回放，F7 暂停/继续，F8 停止。已勾选 3 个步骤。")

    def shot_steps() -> None:
        window.player.step_reset()
        for _ in range(3):
            window.player.step_next()
        window.set_play_mode(MODE_STEP, persist=False)
        window.event_list.set_checked([])
        window._refresh_step_view()
        window._set_message("模式二：PageDown 下一步，PageUp 上一步，当前执行到步骤 3。")

    def shot_library() -> None:
        """「回放与脚本」页：顺便演示循环设置。"""
        window.event_list.set_checked([])
        window._show_page(PAGE_SCRIPTS)
        window.refresh_script_library()
        paths = ep.list_scripts(config.scripts_path())
        if paths:
            window.page_library.select_path(paths[0])
            window.load_script_file(paths[0])
        # 演示「固定轮数」
        combo = window.page_library.loop_combo
        combo.setCurrentIndex(combo.findData("fixed"))
        window.page_library.spin_rounds.setValue(5)
        window.page_library.set_round("第 2 / 5 轮")
        window._set_message("循环回放：固定 5 轮，正在执行第 2 轮。F7 暂停 / F8 停止依然有效。")

    def shot_form() -> None:
        """「步骤」页：右侧属性面板显示第 3 步的表单（改参数就在这里，不再弹窗）。"""
        window._show_page(PAGE_RECORD)
        window.event_list.set_checked([])
        window.event_list.set_focus_row(2)
        window._set_message("点左侧任意一步，右侧直接改动作、坐标、起始与持续；"
                            "改完立即生效，记得点「保存」写回脚本。")

    def shot_keymap() -> None:
        """「按键映射」页：造一个带 5 条映射的窗口，展示四种动作形态。"""
        page = window.page_keymap
        window._show_page(PAGE_KEYMAP)
        page.set_target_text("订单录入系统 - 工作簿")
        page.set_enabled(True)
        # 左侧窗口列表：造三个「窗口 → N 条映射」，当前那个高亮
        page.set_map_entries([
            km.MapEntry(stem="order", path=tmp / "order.json", exe="excel.exe",
                        title="订单录入系统 - 工作簿", count=5,
                        name="订单录入"),
            km.MapEntry(stem="erp", path=tmp / "erp.json", exe="erp.exe",
                        title="ERP 系统 - 主界面", count=2),
            km.MapEntry(stem="browser", path=tmp / "browser.json",
                        exe="chrome.exe", title="审批平台 - Google Chrome", count=8),
        ], current_stem="order")
        page.set_mappings([
            km.KeyMapping(key="q", kind=km.KIND_CLICK, x=0.18, y=0.32),
            km.KeyMapping(key="w", kind=km.KIND_CLICK, x=0.52, y=0.71, clicks=2),
            km.KeyMapping(key="e", kind=km.KIND_HOLD, x=0.40, y=0.18,
                          duration_ms=800, note="长按拖出菜单"),
            km.KeyMapping(key="r", kind=km.KIND_SCROLL, x=0.75, y=0.60, amount=-3),
            km.KeyMapping(key="ctrl+j", kind=km.KIND_COMBO, combo="ctrl+alt+v"),
        ])
        page.set_conflicts([])
        page.set_status("已启用：切到这个窗口后，按上表的键就会在窗口里执行对应动作。")

    def shot_quick() -> None:
        """「快捷输入」页：总开关打开、第 1 个密码槽已设置。"""
        page = window.page_quick
        window._show_page(PAGE_QUICK)
        page.chk_enabled.setChecked(True)
        page.chk_paste.setChecked(True)
        page.edit_paste.set_token("f1")
        page._pwd_edits["pwd_1"].setText("Tr@de2026")
        page._edits["quick_pwd_1"].set_token("f2")
        page.refresh_hotkey_summary()      # 标题旁的摘要跟着实际绑定的键走
        window._set_message("把密码直接敲进密码框，不经过剪贴板；"
                            "停用后这些键回归原功能。")

    def shot_settings() -> None:
        """「设置」页：让「快捷键方案」这一栏有内容可看。

        出厂是一个键都不绑的，直接截会得到 9 个「点击后按键」的空框——
        文档读者看不出「方案」是干什么的。这里选中随软件附带的标准方案，
        框里才会出现 F12 / F9 这些真实键名（只写进临时配置，不影响任何人）。
        """
        window._show_page(PAGE_SETTINGS)
        from core.hotkey_sets import STANDARD_KEY

        combo = window.page_settings.combo_profile
        combo.setCurrentIndex(combo.findData(STANDARD_KEY))
        window._set_message("改动后点「保存设置」生效；"
                            "第一次改键会自动另存为一个新方案，内置方案不会被改坏。")

    def grab(name: str) -> Callable[[], None]:
        def inner() -> None:
            OUT_DIR.mkdir(parents=True, exist_ok=True)
            pixmap = window.grab()
            path = OUT_DIR / name
            pixmap.save(str(path))
            print(f"已保存 {path}（{pixmap.width()}x{pixmap.height()}）"
                  f" [page={window.pages.currentIndex()}"
                  f" highlight={window.event_list.highlighted}"
                  f" total={len(window._script_steps)}]")

        return inner

    # 每一步之间留足间隔：后一个动作不能盖住前一个（否则截到的是别的页面）
    schedule = [
        (300, shot_record),
        (700, grab("screenshot-record.png")),
        (900, shot_steps),
        (1300, grab("screenshot-steps.png")),
        (1500, shot_form),
        (1900, grab("screenshot-step-form.png")),
        (2100, shot_library),
        (2500, grab("screenshot-library.png")),
        (2700, shot_keymap),
        (3100, grab("screenshot-keymap.png")),
        (3300, shot_quick),
        (3700, grab("screenshot-quick.png")),
        (3900, shot_settings),
        (4300, grab("screenshot-settings.png")),
        (4500, app.quit),
    ]
    for delay, callback in schedule:
        QTimer.singleShot(delay, callback)
    return app.exec()


if __name__ == "__main__":
    sys.exit(main())
