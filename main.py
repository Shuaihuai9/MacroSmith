"""MacroSmith 宏匠 —— 程序入口。

开发阶段直接用批处理启动::

    start.bat          # 等价于 python main.py

打包后（PyInstaller）同样以本文件为入口。
"""

from __future__ import annotations

import ctypes
import logging
import os
import subprocess
import sys
import traceback
from pathlib import Path

# 保证以任何工作目录启动时都能 import 到 core/ui/utils
PROJECT_ROOT = Path(__file__).resolve().parent
if str(PROJECT_ROOT) not in sys.path:
    sys.path.insert(0, str(PROJECT_ROOT))

LOG_FORMAT = "%(asctime)s [%(levelname)s] %(name)s: %(message)s"


def setup_logging() -> Path:
    """配置日志：控制台 + 用户数据目录下的 logs/macrosmith.log。

    ``--debug`` 时把级别降到 ``DEBUG``：低级键盘钩子会**逐键**记一条
    （``core.hotkey_hook`` 的 ``log.debug``），这是排查「按了热键没反应」
    时唯一能区分「钩子没收到」和「钩子收到但没匹配」的证据。平时不开，
    否则正常打字一分钟就能刷几百行。
    """
    from core.platform import get_backend
    from utils.win_utils import ensure_dir

    log_dir = ensure_dir(get_backend().shell.data_dir() / "logs")
    log_file = log_dir / "macrosmith.log"
    level = logging.DEBUG if "--debug" in sys.argv[1:] else logging.INFO

    handlers: list[logging.Handler] = []
    try:
        handlers.append(logging.FileHandler(log_file, encoding="utf-8"))
    except OSError:
        pass
    # 打包成 exe（windowed）后没有控制台，stdout 可能为 None，需要判断
    if sys.stdout is not None:
        handlers.append(logging.StreamHandler(sys.stdout))

    logging.basicConfig(
        level=level,
        format=LOG_FORMAT,
        handlers=handlers or [logging.NullHandler()],
    )
    return log_file


def install_excepthook() -> None:
    """把未捕获异常写日志并弹窗提示，避免程序静默退出。"""

    def hook(exc_type, exc_value, exc_tb) -> None:
        if issubclass(exc_type, KeyboardInterrupt):
            sys.__excepthook__(exc_type, exc_value, exc_tb)
            return
        text = "".join(traceback.format_exception(exc_type, exc_value, exc_tb))
        logging.getLogger("macrosmith").error("未捕获异常:\n%s", text)
        try:
            from PySide6.QtCore import Qt
            from PySide6.QtWidgets import QMessageBox

            # ★ 必须置顶：全屏遮罩（窗口捕获 / 映射编辑）带 WindowStaysOnTopHint，
            # 普通弹窗会被它压在下面，鼠标点不到「确定」= 看起来卡死（2026-12-27 实测）。
            box = QMessageBox(QMessageBox.Critical, "MacroSmith 发生错误",
                              f"程序遇到未处理的错误：\n\n{exc_value}\n\n"
                              "详细信息已写入日志：%APPDATA%\\MacroSmith\\logs\\macrosmith.log",
                              QMessageBox.Ok)
            box.setWindowFlag(Qt.WindowStaysOnTopHint, True)
            box.setWindowModality(Qt.ApplicationModal)
            box.exec()
        except Exception:
            pass

    sys.excepthook = hook


def relaunch_as_admin() -> bool:
    """非管理员时用 runas 重新拉起自身，返回是否已发起重启。

    腾讯系平台（QQ游戏大厅 / WeGame）的部分进程以更高完整性级别运行，
    UIPI 会阻止普通权限进程读取前台按键状态，导致录制不到点击与键盘。
    打包版由 ``--windows-uac-admin`` 清单保证提权，这里兜底开发版以及
    清单失效的环境。``--check`` 模式不重启，避免自检直接返回空结果。
    """
    from utils.win_utils import is_frozen

    from core.platform import get_backend

    if not get_backend().caps.elevation_check:
        return False
    if get_backend().shell.is_admin() or "--check" in sys.argv[1:]:
        return False
    # 哨兵：避免极端环境下子进程仍未提权导致的反复重启死循环
    if os.environ.get("MACROSMITH_ELEVATED") == "1":
        return False
    if is_frozen():
        exe, params = sys.executable, sys.argv[1:]
    else:
        exe, params = sys.executable, [str(PROJECT_ROOT / "main.py"), *sys.argv[1:]]
    try:
        os.environ["MACROSMITH_ELEVATED"] = "1"
        result = ctypes.windll.shell32.ShellExecuteW(
            None, "runas", exe,
            subprocess.list2cmdline(params) if params else None,
            str(PROJECT_ROOT), 1,
        )
    except Exception:  # pragma: no cover - 提权失败时按普通权限继续
        return False
    # ShellExecuteW 返回值 > 32 表示成功；用户点“否”时为 5（拒绝访问）
    return int(result) > 32


def _install_qt_translator(app) -> bool:
    """装上 Qt 自带的中文翻译，让**标准按钮**与原生控件也说中文。

    不装的话 ``QMessageBox.Yes/No``、``QDialogButtonBox.Ok/Cancel`` 会显示
    英文（用户截图里的 Yes / No 就是这么来的）。各处的 ``ask_question``
    与手写按钮是第二道保险：打包后 translations 目录缺失时仍能显示中文。

    返回是否真的装上了；装不上只影响个别原生控件，不影响功能。
    """
    try:
        from PySide6.QtCore import QLibraryInfo, QLocale, QTranslator

        translator = QTranslator(app)   # 挂 parent，避免被 GC 掉
        path = QLibraryInfo.path(QLibraryInfo.TranslationsPath)
        if translator.load(QLocale("zh_CN"), "qtbase", "_", path):
            app.installTranslator(translator)
            return True
        logging.getLogger("macrosmith").warning(
            "Qt 中文翻译未找到（%s），标准按钮可能显示英文", path)
    except Exception:  # pragma: no cover - 翻译缺失不能拖垮启动
        logging.getLogger("macrosmith").debug("安装 Qt 翻译失败", exc_info=True)
    return False


def main() -> int:
    """程序主入口。"""
    # 没有管理员权限时先提权重启：腾讯系界面需要更高完整性才能读到按键
    if relaunch_as_admin():
        return 0
    # DPI 感知必须在 Qt 初始化之前设置
    from core.platform import get_backend

    backend = get_backend()
    backend.shell.enable_dpi_awareness()
    log_file = setup_logging()
    log = logging.getLogger("macrosmith")
    log.info("MacroSmith 启动，Python %s，日志：%s", sys.version.split()[0], log_file)
    if "--debug" in sys.argv[1:]:
        log.info("★ 调试日志已开启：钩子会逐键记录（排查热键用，平时别开）")
    # 权限写进日志：受保护窗口投不进输入时，第一件要确认的事就是本进程
    # 有没有管理员权限（目标完整性级别更高时，注入与窗口消息都会被静默丢掉）。
    try:
        from core.win_input import is_elevated

        log.info("进程权限：%s", "管理员" if is_elevated() else "普通用户")
    except Exception:  # pragma: no cover - 诊断信息不该影响启动
        log.debug("读取进程权限失败", exc_info=True)

    if not backend.shell.acquire_single_instance():
        from PySide6.QtWidgets import QApplication, QMessageBox

        app = QApplication(sys.argv)
        QMessageBox.information(None, "宏匠", "宏匠 已经在运行了。")
        return 0

    try:
        from PySide6.QtCore import Qt
        from PySide6.QtGui import QIcon
        from PySide6.QtWidgets import QApplication
    except ImportError as exc:  # pragma: no cover
        print("缺少依赖 PySide6，请先执行：pip install -r requirements.txt")
        print(f"具体错误：{exc}")
        return 2

    # 高分屏缩放策略（Qt6 默认已启用缩放，这里只统一取整策略）
    QApplication.setHighDpiScaleFactorRoundingPolicy(
        Qt.HighDpiScaleFactorRoundingPolicy.PassThrough
    )

    app = QApplication(sys.argv)
    # 标准按钮中文化（必须在任何弹窗之前）
    _install_qt_translator(app)
    app.setApplicationName("MacroSmith")
    # 面向用户的名称只显示中文（窗口标题 / 任务栏 / Alt+Tab）
    app.setApplicationDisplayName("宏匠")
    app.setOrganizationName("MacroSmith")
    app.setQuitOnLastWindowClosed(True)
    install_excepthook()

    from core.config import Config
    from ui import styles
    from ui.main_window import MainWindow
    from utils.win_utils import (ensure_cjk_font, is_frozen,
                                 load_app_icon, project_root)

    # 某些环境（offscreen / 精简系统 / 打包后）Qt 枚举不到系统字体，
    # 中文会显示成方框；这里显式注册一次中文字体。
    ensure_cjk_font()

    config = Config()

    # 设计语言第 1 期：按配置解析主题（system→跟随系统深浅色），一次性换肤。
    # 切换只在启动/设置页发生，无常驻双样式（DESIGN_LANGUAGE §11 R5）。
    styles.set_theme(styles.resolve_theme(config.ui_theme))
    app.setStyleSheet(styles.build_stylesheet())

    # 应用图标：窗口左上角 / 任务栏按钮 / Alt+Tab 都会使用它
    icon = load_app_icon()
    if icon is not None and not icon.isNull():
        app.setWindowIcon(icon)
        log.info("已加载应用图标")
    else:
        log.warning("未找到 assets/icon.ico，使用系统默认图标")

    # 把当前生效的配置路径写进日志，便于排查“开发版/发布版配置不一致”的问题
    log.info("配置文件：%s", config.path)
    log.info("脚本目录：%s", config.scripts_path())
    # 旧的 ``enc1:`` 密文只是「按用户」加密的，同一用户下别的程序也能解开；
    # 一旦读到就立刻换成带附加熵的 ``enc2:``（见 core.quick_input._SECRET_ENTROPY）。
    try:
        if config.upgrade_quick_passwords():
            config.save()
            log.info("快捷密码已升级为「只有宏匠能解」的加密格式")
    except Exception:  # pragma: no cover - 升级失败不该拦住启动
        log.warning("升级快捷密码加密格式失败", exc_info=True)

    # 1.2.0 及以前每个动作都有出厂热键，配置里躺着一整套绑定却没有「快捷键方案」。
    # 不迁移的话，用户升级后下拉显示「未设置」而按键其实还在生效——界面和
    # 现实对不上。这里把它们原样存成「我的热键」方案（见 core.hotkey_sets）。
    try:
        if config.migrate_hotkey_profile():
            config.save()
    except Exception:  # pragma: no cover - 迁移失败也要能启动
        log.warning("迁移旧热键绑定失败", exc_info=True)

    window = MainWindow(config)

    # 支持 `python main.py --script xxx.json` 直接载入脚本（开发调试用）
    args = list(sys.argv[1:])
    if "--check" in args:
        return run_startup_check(app, window, log)

    idx = 0
    while idx < len(args):
        if args[idx] == "--script" and idx + 1 < len(args):
            window.load_script_file(Path(args[idx + 1]))
            idx += 2
            continue
        idx += 1

    window.show()
    window.raise_()
    window.activateWindow()
    log.info("窗口标题：%s", window.windowTitle())
    return app.exec()


def run_startup_check(app, window, log) -> int:
    """``--check`` 模式：只验证启动链路，不进入界面事件循环。

    用于批处理/CI 里确认“程序能被正常拉起、窗口属性与热键就绪”。
    """
    window.show()
    for _ in range(10):
        app.processEvents()

    hotkeys = window.hotkeys.display_map()
    # 快捷键方案：出厂一个键都不绑，所以这里只能校验「有绑定的那些是否有效」，
    # 不能再像以前那样要求 9 个动作全都在。
    from core.hotkey_manager import parse_key as _parse_key
    profile_key = window.config.hotkey_profile
    profile_item = window.config.current_hotkey_set()
    profile_ok = bool(profile_key) == (profile_item is not None)
    bound_tokens = list(window.config.hotkeys.values())
    bindings_ok = (all(_parse_key(t) is not None for t in bound_tokens)
                   and len(set(bound_tokens)) == len(bound_tokens))
    from PySide6.QtCore import Qt
    from PySide6.QtWidgets import QAbstractItemView, QComboBox, QWidget
    from core.platform import get_backend
    from ui.main_window import (PAGE_KEYMAP, PAGE_QUICK, PAGE_SCRIPTS,
                                PAGE_SETTINGS)
    from ui.styles import build_stylesheet
    from utils.win_utils import load_app_icon

    def _remaining_dialogs_styled() -> bool:
        """方案三之后步骤编辑并入属性面板，剩下的弹窗只有这两个。"""
        from ui.name_dialog import NameInputDialog
        from ui.time_dialog import DurationDialog

        dialogs = (DurationDialog(1000, 1), NameInputDialog("自检", "输入名称："))
        try:
            return all(bool(dialog.styleSheet()) for dialog in dialogs)
        finally:
            for dialog in dialogs:
                dialog.deleteLater()

    icon = load_app_icon()
    combo = window.script_name_edit
    combo_scripts = sum(1 for i in range(combo.count()) if combo.itemData(i))
    page = window.page_library
    # 任务栏状态徽标：四种徽标都要画得出来（画不出来会被 _apply_state_icon 静默吞掉）
    from ui.state_icon import BADGES, state_icon
    badge_icons = {k: state_icon(icon, k) for k in BADGES} if icon is not None else {}
    badge_ok = (len(badge_icons) == 4
                and all(i is not None and not i.isNull() for i in badge_icons.values()))
    # 状态提示音：六个音型都要能合成出合法 WAV（合不出来就成了哑巴）
    from core import sound as sound_mod
    sound_ok = (len(sound_mod.CUES) == 9
                and all(len(sound_mod.wav_bytes(c)) > 44 for c in sound_mod.CUES))
    # 位置接力：回放指针与单步指针必须能互相换算（回放暂停 → 单步接着走）
    from core import event_parser as _ep
    from core.player import MacroPlayer as _ProbePlayer
    probe_events: list[dict] = []
    for _i in range(3):
        _t = _i * 300
        _x = 10 + _i * 40
        probe_events.append(_ep.make_click_event(_t, "press", "left", _x, 10))
        probe_events.append(_ep.make_click_event(_t + 40, "release", "left", _x, 10))
    probe = _ProbePlayer()
    probe.load(probe_events)
    probe._position = 3                      # 探针：假装回放跑到第 2 步中间
    handoff_ok = (len(probe.steps) == 3
                  and probe.align_step_index_to_position() == 1   # 半步算未完成
                  and probe.position_from_step_index() == 2)      # 第 2 步的事件下标
    # 快捷输入：过滤 + 两种注入通道的分组 + 窗口消息通道 + 密码加解密
    from core import direct_input as di
    from core import quick_input as qi
    from core import win_input
    quick_ok = (qi.sanitize("ab中文1") == "ab1"
                and qi._unicode_groups("A!") == [[("A", False), ("A", True)],
                                                 [("!", False), ("!", True)]]
                and qi._vk_groups("A") == [[(qi.VK_SHIFT, False), (0x41, False),
                                            (0x41, True), (qi.VK_SHIFT, True)]]
                and qi.normalize_method("乱写") == qi.DEFAULT_METHOD
                and qi.normalize_method("simulate") == "simulate"
                # 模拟按键通道：扫描码可解析（0 表示该键没有物理键）
                and win_input._vk_to_scan(0x41) > 0
                # 窗口消息通道（受保护窗口）：lParam 得有真扫描码
                and (di.key_lparam(0x41) & 0xFFFF) == 1
                and ((di.key_lparam(0x41) >> 16) & 0xFF) > 0
                and qi.unprotect(qi.protect("probe-1")) == "probe-1")
    # 快捷输入已是独立一级页面（2026-11-13），控件都在 page_quick 上
    quick_ui_ok = all(hasattr(window.page_quick, name) for name in (
        "chk_enabled", "chk_paste", "btn_save", "spin_delay",
        "combo_method", "_pwd_edits", "_eye_buttons"))
    quick_page_ok = (window.pages.count() >= 5
                     and window.pages.widget(PAGE_QUICK) is window.page_quick
                     and window.pages.widget(PAGE_SETTINGS) is window.page_settings)

    # 「快捷输入」这一项的说明文字里不要写死 F1–F4：2026-11-13 起剪贴板与三个
    # 密码键都能在页面上改键、改成别的键、或被清空（清空 = 这个功能没有热键，
    # 仍可点按钮触发）。写死的键名会跟用户实际配置对不上，自检输出就成了误导。
    from core.hotkey_manager import display_name as _hotkey_name

    _quick_keys = [_hotkey_name(token) for token in (
        window.config.hotkey("quick_paste"),
        window.config.hotkey("quick_pwd_1"),
        window.config.hotkey("quick_pwd_2"),
        window.config.hotkey("quick_pwd_3"),
    ) if token]
    quick_key_text = ("热键 " + " / ".join(_quick_keys) + "（可在页面上改键或清空）"
                      if _quick_keys
                      else "尚未设置热键（可在页面上设置，或直接点页面按钮触发）")

    from ui.map_editor import ACTION_COLUMNS, ALL_ACTIONS

    map_editor_ok = (len(ALL_ACTIONS) == 17
                     and [len(column) for column in ACTION_COLUMNS] == [6, 6, 5]
                     and {name for name in dir(window.page_keymap)}
                     >= {"edit_mapping_requested", "remove_mapping_requested"})

    checks = [
        ("窗口标题", window.windowTitle().startswith("宏匠"), window.windowTitle()),
        ("原生窗口边框", (not (window.windowFlags() & Qt.FramelessWindowHint))
         and window.mask().isEmpty(),
         "系统标题栏+系统边框，边缘缩放/双击最大化/Win+方向键由 Windows 提供"),
        ("默认窗口尺寸", (window.DEFAULT_WIDTH, window.DEFAULT_HEIGHT) == (1000, 700),
         f"{window.DEFAULT_WIDTH}x{window.DEFAULT_HEIGHT}"),
        ("窗口可缩放", window.maximumWidth() > 10000 and window.minimumWidth() >= 800,
         f"最小 {window.minimumWidth()}x{window.minimumHeight()}，无固定尺寸限制"),
        ("默认页为「回放与脚本」", window.pages.currentIndex() == PAGE_SCRIPTS,
         "回放与脚本 / 录制与步骤编辑 / 按键映射 / 快捷输入 / 设置 / 关于"),
        ("快捷输入是独立一级页面", quick_page_ok,
         f"第 {PAGE_QUICK + 1} 页；设置顺延到第 {PAGE_SETTINGS + 1} 页"),
        ("按键映射页就绪", (window.pages.widget(PAGE_KEYMAP) is window.page_keymap
                      and window.page_keymap.table.columnCount() == 4
                      and hasattr(window.page_keymap, "chk_enabled")
                      and window.page_keymap.hover_op_count(0) == 2),
         f"第 {PAGE_KEYMAP + 1} 页：左窗口映射列表 + 右当前绑定/总开关两段 + "
         "触发键/动作/位置/行内操作（✎ ✕）4 列"),
        ("映射编辑遮罩两态 + 17 项动作菜单",
         map_editor_ok,
         "右侧面板 list ↔ form；窗口内右键一层平铺 17 项动作；单击/双击当场绑定按键"),
        ("按键映射已接入热键钩子", window.hotkeys.map_wired
         or not get_backend().caps.window_scope,
         "复用同一个低级键盘钩子，分发顺序：功能热键 → 映射键 → 放行"),
        ("顶栏与 Tab 导航", (window.top_bar.height() == 52
                        and window.tab_bar is window.top_bar.tab_bar
                        and len(window.tab_bar._buttons) == 5
                        and not hasattr(window, "stage")),
         "52px 顶栏（wordmark + 脚本 chip + 未保存徽标 + 主题/···）内嵌 5 个文字 Tab"
         "（步骤 / 脚本库 / 按键映射 / 快捷输入 / 设置）"),
        ("顶栏主题钮与「···」", all(hasattr(window.top_bar, n) for n in
                         ("btn_theme", "btn_more"))
         and not hasattr(window.top_bar, "btn_settings"),
         "主题切换（日/月）· 「···」更多（设置已是文字 Tab；关于不占 Tab）"),
        ("应用图标", icon is not None and not icon.isNull(),
         "assets/icon.ico" if icon is not None else "未加载"),
        ("传输条与回放控制就绪", (window.transport.height() == 54
                              and window.transport.parentWidget() is window.content_host
                              and window.btn_start_record is window.transport.btn_start_record
                              and window.btn_start_play is window.transport.btn_start_play
                              and all(hasattr(page, n) for n in
                                      ("loop_combo", "spin_rounds", "set_playing",
                                       "hover_op_count"))
                              and not hasattr(page, "btn_play")),
         "传输条 54px 常驻：录制 / 回放 / 暂停 / 停止在任何页面 1 击可达"
         "（主舞台大圆钮已退场）"),
        ("循环设置在传输条", (window.transport.isAncestorOf(page.loop_combo)
                          and not hasattr(window, "mode_combo")
                          and not hasattr(page, "mode_combo")
                          and not hasattr(window.transport, "play_settings_panel")),
         "传输条右侧直接放循环下拉：没有「回放设置 ▾」弹层，也没有回放模式下拉"
         "（模式只用热键切换）；轮数框只在「固定轮数」时出现"),
        ("循环回放设置", window.config.loop_mode in ("none", "fixed", "infinite"),
         f"模式={window.config.loop_mode} 轮数={window.config.loop_count}"),
        ("脚本库行内操作", page.HOVER_OP_ACTIONS == ("load", "rename", "duplicate", "delete"),
         "悬停出行内操作：加载 / 重命名 / 另存一份 / 删除；损坏脚本只留删除"),
        ("全局状态栏", (len(window.findChildren(QWidget, "StatusCard")) == 1
         and window.status_bar.parentWidget().parentWidget() is window.content_host),
         "只创建一次，挂在窗口底部，两个页面共享"),
        ("步骤编辑器就绪（列表）", (hasattr(window.event_list, "table")
                            and window.event_list.table.columnCount() == 5),
         "步骤列表（勾选 / 序号 / 类型 / 内容 / 时间），按步骤序号排序"),
        ("步骤参数编辑入口", (hasattr(window, "step_inspector")
                       and all(hasattr(window.step_inspector, name) for name in (
                           "coord_edit", "btn_pick", "start_field", "duration_field",
                           "btn_split", "btn_done"))
                       and callable(window.split_step)
                       and not hasattr(window, "edit_step_dialog")),
         "步骤页右侧属性面板：点一行即出表单（坐标 / 取点 / 起始 / 持续 / 拆成单击），"
         "改字段立即生效；不再有「编辑这一步」弹窗"),
        ("脚本库就绪", (page.table.columnCount() == 5
                     and hasattr(page, "hover_op_rect")
                     and not hasattr(page, "preview_table")),
         f"{page.table.columnCount()} 列（名称 / 步数 / 时长 / 修改时间 / 行内操作），点行即加载"),
        ("历史脚本下拉框", (not combo.isEditable()) and window.btn_new_script.isEnabled(),
         f"纯下拉选择（不可输入），已列出 {combo_scripts} 个脚本，旁边有「新建脚本」按钮"),
        ("弹窗样式统一", ("QSpinBox::up-button" in build_stylesheet()
                       and "QSpinBox::down-arrow" in build_stylesheet()
                       and _remaining_dialogs_styled()),
         "剩下的弹窗只有「重设总时长」「脚本命名」，均套主界面 QSS，"
         "SpinBox 调节按钮已覆盖原生样式"),
        ("自动合并开关", (window.page_settings.chk_merge_combo.isChecked()
                     and window.page_settings.chk_merge_multi.isChecked()),
         f"组合键={window.config.merge_combo} / 双击三击={window.config.merge_multi_click}"),
        ("配置文件", window.config.path.exists(), str(window.config.path)),
        ("脚本目录", window.config.scripts_path().exists(), str(window.config.scripts_path())),
        ("全局热键监听", window.hotkeys.is_running, "已启动" if window.hotkeys.is_running else "未启动"),
        ("热键独占模式", window.hotkeys.exclusive,
         "已开启（命中热键不再传给前台程序）" if window.hotkeys.exclusive
         else "已关闭（按键会同时触发前台程序）"),
        ("快捷键方案", profile_ok,
         (f"当前：{profile_item.name}（{profile_item.count} 个键）" if profile_item
          else "未设置：出厂不占用任何按键，由用户选择或自定义")),
        ("热键绑定有效", bindings_ok,
         "、".join(f"{k}={v}" for k, v in window.config.hotkeys.items())
         or "（当前没有绑定任何热键）"),
        ("停止录制键不入脚本", "f9" in window.recorder.ignored_keys
         and "f11" in window.recorder.ignored_keys,
         "、" .join(sorted(window.recorder.ignored_keys))),
        ("始终记录移动与点击", not hasattr(window, "chk_clicks_only"),
         "「仅录制点击坐标」「记录鼠标移动」开关已删除（第九阶段）"),
        ("「续录脚本」按钮", (window.btn_append_record.text() == "续录脚本"
                        and window.btn_append_record.isEnabled()
                        == bool(window._script_steps)),
         "有步骤时可用、空脚本禁用；新步骤接在末尾，原有步骤不动"),
        ("步骤批量选择", (window.event_list.kind_combo.count() == 6
                    and hasattr(window.event_list, "btn_select_kind")
                    and hasattr(window.event_list, "btn_invert")),
         "类型下拉 6 种 + 「全选此类型」/「全选」/「反选」；列表第一列复选框可逐行勾选"),
        ("任务栏状态徽标", badge_ok and window._base_icon is not None,
         "录制红点 / 暂停琥珀双竖条 / 回放绿三角，空闲不叠徽标；只换图标不改标题"),
        ("状态提示音", sound_ok and window.config.get("sound.enabled", True),
         "开始/暂停/继续/结束 录制与回放 + 单步上下步 各有音型（录制低音区、回放高音区）；"
         "单步有独立开关，停止录制不响"),
        ("回放↔单步接力", handoff_ok,
         "回放暂停后按单步接着往下走（半步算未完成，从这一步开头重跑）；"
         "单步几步后按回放从下一步接着放"),
        ("快捷输入（文本模拟打字）", quick_ok and quick_ui_ok,
         f"{quick_key_text}：ASCII 过滤 + SendInput 物理按键"
         "（键码与扫描码都填准，最接近真键盘）；敲字前先在指针位置补一次左键"
         "（页面内输入框只认真实鼠标按下）；探针发现注入进不去时依次降级为"
         "仅扫描码与窗口消息（WM_CHAR）；默认关闭、需手动开启一次；"
         "密码用 DPAPI + 附加熵加密（只有本程序解得开）；录制期间自动失效"),
        ("录制器待命", not window.recorder.is_recording, "未录制"),
        ("回放器待命", not window.player.is_replaying, "未回放"),
    ]
    failed = 0
    print("=" * 60)
    print("MacroSmith 宏匠 —— 启动自检（--check）")
    print("=" * 60)
    for name, ok, detail in checks:
        print(f"  [{'通过' if ok else '失败'}] {name} —— {detail}")
        if not ok:
            # 打包版（windowed）没有控制台，print 看不到；失败项必须进日志
            log.warning("自检失败：%s —— %s", name, detail)
        failed += 0 if ok else 1
    print("=" * 60)
    print(f"结论：{len(checks) - failed}/{len(checks)} 项通过")
    log.info("启动自检完成，失败 %d 项", failed)
    window.close()
    app.processEvents()
    return 1 if failed else 0


if __name__ == "__main__":
    # 冻结后 multiprocessing 需要（PyInstaller 打包阶段使用）
    if getattr(sys, "frozen", False):
        import multiprocessing

        multiprocessing.freeze_support()
    sys.exit(main())
