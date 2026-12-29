"""配置持久化管理。

- 开发阶段：项目根目录 ``config.json``
- 正式发布：``%APPDATA%\\MacroSmith\\config.json``

配置结构（节选）::

    {
      "hotkey_profile": "builtin:standard",   # 当前启用的「快捷键方案」，空串 = 一个键都不绑
      "hotkeys": {"record_start": "f12", "record_stop": "f9", ...},
      "window":  {"x": null, "y": null, "width": 1000, "height": 700},
      "player":  {"default_mode": "timed", "speed": 1.0, ...},
      "scripts_dir": "data/scripts",
      "last_script": null
    }

★ ``hotkeys`` 是**当前生效**的绑定，出厂是空字典（一个键都不占）。
用户从「快捷键方案」下拉里选一个、或者自己改某个键，才会往里写东西；
方案文件本身放在 ``<config 同目录>/hotkey_sets/`` 下，见 :mod:`core.hotkey_sets`。
"""

from __future__ import annotations

import copy
import json
import logging
import shutil
from pathlib import Path
from typing import Any, Optional

from utils.win_utils import is_frozen, project_root
from core.hotkey_sets import (HotkeySet, STANDARD_HOTKEYS, find_set,
                              list_sets, sanitize_bindings, save_set,
                              suggest_name)

#: 默认窗口尺寸（第五阶段从 900x600 提到 1000x700）
DEFAULT_WINDOW_WIDTH = 1000
DEFAULT_WINDOW_HEIGHT = 700
#: 历史上出现过的“默认尺寸”。用户配置里若正好等于这些值，
#: 说明他从来没手动调过窗口大小，此时跟随新版默认值升级；
#: 其它的值一律视为用户手动调整过的结果，原样保留。
_LEGACY_DEFAULT_SIZES: tuple[tuple[int, int], ...] = (
    (900, 600), (640, 480), (820, 560), (820, 540),
)

log = logging.getLogger(__name__)

#: 「标准方案」的按键定义。**不是出厂绑定**——出厂一个键都不绑，
#: 用户从「快捷键方案」下拉里选中它，这些键才会被注册。
#: 保留这个名字是因为大量代码与测试拿它当「那组熟悉的热键」的参照。
DEFAULT_HOTKEYS: dict[str, str] = dict(STANDARD_HOTKEYS)

#: 「快捷输入」专用的热键动作。它们有自己的设置区域（含密码框），
#: 因此不进 :data:`HOTKEY_LABELS`——否则会混进「全局热键」列表里多出四行。
QUICK_HOTKEY_ACTIONS: tuple[str, ...] = (
    "quick_paste", "quick_pwd_1", "quick_pwd_2", "quick_pwd_3",
)

#: 快捷输入三个密码槽位（与 quick_pwd_1..3 一一对应）
QUICK_PASSWORD_SLOTS: tuple[str, ...] = ("pwd_1", "pwd_2", "pwd_3")

#: 热键的界面显示名与说明
HOTKEY_LABELS: dict[str, tuple[str, str]] = {
    "record_start": ("开始录制", "空闲时立即开始录制，等同点「开始录制」按钮"),
    "record_stop": ("停止录制", "录制过程中结束录制并保存事件序列"),
    "record_pause": ("暂停 / 继续录制", "录制过程中暂停采集，再次按下继续（暂停时长不计入脚本）"),
    "play_toggle": ("开始回放", "模式一：按录制时的时间间隔原速回放"),
    "pause_toggle": ("暂停 / 继续", "模式一：暂停后保持执行位置，再次按下继续"),
    "play_stop": ("停止回放", "模式一：终止回放并把执行指针归零"),
    "step_next": ("下一步（模式二）", "模式二：执行下一个操作单元"),
    "step_prev": ("上一步（模式二）", "模式二：回退到上一个操作单元"),
    "step_reset": ("重置指针（模式二）", "模式二：把步骤指针复位到开头"),
}

#: 快捷输入热键的界面显示名（注册失败 / 冲突的提示要用）。
#: ★ 名字里**不许再写死按键**：热键已可自定义，写死就会出现「F1 F7 敲入剪贴板」。
QUICK_HOTKEY_LABELS: dict[str, str] = {
    "quick_paste": "敲入剪贴板",
    "quick_pwd_1": "快捷密码 1",
    "quick_pwd_2": "快捷密码 2",
    "quick_pwd_3": "快捷密码 3",
}

DEFAULT_CONFIG: dict[str, Any] = {
    # ★ 出厂不绑任何热键：F1–F12 在别的软件里各有用途，装完就抢键会被当成
    #   「键盘坏了」。用户选一个「快捷键方案」或自己改某个键之后才会有绑定。
    "hotkeys": {},
    #: 当前生效的方案标识（``builtin:standard`` / ``user:我的热键`` / 空串）
    "hotkey_profile": "",
    "window": {"x": None, "y": None, "width": DEFAULT_WINDOW_WIDTH,
               "height": DEFAULT_WINDOW_HEIGHT},
    #: 热键独占：运行期间吞掉已注册热键，不再把按键传给前台程序
    "hotkey_exclusive": True,
    "merge": {
        "combo": True,        # 自动把 修饰键+普通键 合并成「组合键 Ctrl+V」
        "multi_click": True,  # 自动把连续快速点击合并成「鼠标双击 / 三击」
        # 双击 / N 连击的判定阈值（2026-12-28，6.10）：设置页可调
        "multi_click_gap_ms": 500,   # 相邻两次按下的最大间隔（默认对齐系统双击速度）
        "click_tolerance_px": 5,     # 连击之间允许的坐标偏差（像素）
    },
    "loop": {
        "mode": "none",       # none = 不循环，fixed = 固定轮数，infinite = 无限循环
        "count": 1,           # 固定轮数时的轮数
    },
    "player": {
        "default_mode": "timed",     # timed = 模式一原速回放，step = 模式二单步
        "speed": 1.0,                # 回放速度倍率（1.0 为原速）
        "move_min_interval_ms": 50,  # 鼠标移动抖动过滤：最小时间间隔
        "move_min_distance_px": 2,   # 鼠标移动抖动过滤：最小位移
        # 窗口限定回放（脚本里带 target_window 时才生效）：
        # scope_guard = 目标不在前台就暂停注入；scope_activate = 先尝试切回前台
        "scope_guard": True,
        "scope_activate": False,
        # 严格模式：只认目标窗口本身，同进程的右键菜单/下拉列表/对话框
        # 也不再算"在目标里"。默认关（关掉才录得到菜单操作）。
        "scope_strict": False,
        # 回放结束后把目标窗口放回原来的位置和大小（还原几何之后才需要）
        "scope_restore": True,
    },
    #: 录制范围：fullscreen = 全屏录制（原有行为），window = 只录指定窗口
    #: ``last_target`` 只是界面记忆（上次选过的窗口描述），不参与回放解析。
    "record": {
        "scope_mode": "fullscreen",
        "last_target": None,
    },
    #: 窗口内按键映射（第三阶段）：映射表本身按窗口存在 maps/ 目录下
    #: （``core.key_map``），这里只有一个总开关。默认**关闭**：开启后目标窗口
    #: 在前台时映射键会被独占吞掉，用户应当自己勾选一次（与快捷输入同一原则）。
    "key_map": {"enabled": False},
    #: 状态提示音：开始/暂停/继续/结束 录制与回放各响一声（见 core/sound.py）
    #: ``step_enabled`` 是模式二「上一步 / 下一步」的独立开关（连按时可能嫌吵）
    "sound": {"enabled": True, "step_enabled": True},
    #: 快捷输入（文本模拟打字）：按热键把文本逐字符敲进当前焦点窗口
    #: ``enabled`` 默认**关闭**：F1/F2/F3 在多数软件里本来有用途（帮助/重命名/
    #: 查找），独占钩子一旦吞掉它们，用户会以为键盘坏了。要用手动打开。
    #: ``pwd_1..3`` 存的是 ``core.quick_input.protect()`` 的产物（DPAPI 密文），
    #: 没有 ``enc1:`` 前缀就按明文处理（兼容手工编辑与降级场景）。
    "quick_input": {
        "enabled": False,
        "paste_enabled": True,
        "delay_ms": 8,
        #: 注入通道：``auto``（默认，按 物理按键 → 仅扫描码 → 窗口消息 降级）/
        #: ``unicode`` / ``message`` / ``vk``。平时 auto 就够了。
        "mode": "auto",
        #: 敲字前先在**当前指针位置**补一次左键单击。页面内输入框
        #: （QQ / 腾讯微云 / WeGame 的登录框都是 CEF/Electron 自绘）只有收到
        #: 真实鼠标按下才把键盘焦点交给页面里的 input，不发点击它们就把按键
        #: 丢掉。代价是**指针必须放在要输入的框上**（参考工具也是这个规矩）。
        "click_first": True,
        "pwd_1": "",
        "pwd_2": "",
        "pwd_3": "",
    },
    #: 界面（设计语言第 1 期）：主题 ``system``（跟随系统，默认）/ ``light`` / ``dark``。
    #: 仅在启动与切换瞬间解析/换肤一次（DESIGN_LANGUAGE §10 / §11 R5）。
    "ui": {"theme": "system"},
    "scripts_dir": "data/scripts",
    "last_script": None,
}

# 开发阶段旧版扁平键名 -> 新结构，用于向后兼容
_LEGACY_KEYS = {
    "hotkey_stop_record": ("hotkeys", "record_stop"),
    "hotkey_play": ("hotkeys", "play_toggle"),
    "hotkey_pause": ("hotkeys", "pause_toggle"),
    "hotkey_stop_play": ("hotkeys", "play_stop"),
    "hotkey_step_next": ("hotkeys", "step_next"),
    "hotkey_step_prev": ("hotkeys", "step_prev"),
    "hotkey_step_reset": ("hotkeys", "step_reset"),
}


class Config:
    """配置对象：负责加载、合并默认值、点号路径读写与保存。"""

    def __init__(self, path: Path | None = None) -> None:
        self.path: Path = Path(path) if path else self.default_path()
        self.data: dict[str, Any] = {}
        self.load()

    # ------------------------------------------------------------------
    # 路径
    # ------------------------------------------------------------------
    @staticmethod
    def default_path() -> Path:
        """决定配置文件位置：打包后放用户数据目录，开发阶段放项目根目录。"""
        if is_frozen():
            from core.platform import get_backend

            return get_backend().shell.data_dir() / "config.json"
        return project_root() / "config.json"

    @property
    def base_dir(self) -> Path:
        """脚本相对路径的解析基准目录。"""
        return self.path.parent

    # ------------------------------------------------------------------
    # 加载 / 保存
    # ------------------------------------------------------------------
    def load(self) -> dict[str, Any]:
        """读取配置文件；文件缺失或损坏时回退到默认配置并备份坏文件。"""
        raw: dict[str, Any] = {}
        if self.path.exists():
            try:
                with self.path.open("r", encoding="utf-8") as fp:
                    loaded = json.load(fp)
                if isinstance(loaded, dict):
                    raw = loaded
                else:
                    log.warning("配置文件顶层不是对象，已忽略：%s", self.path)
            except (json.JSONDecodeError, OSError) as exc:
                log.warning("配置文件读取失败（%s），使用默认配置：%s", self.path, exc)
                try:
                    shutil.copy2(self.path, self.path.with_suffix(".json.bak"))
                except OSError:
                    pass

        self.data = _deep_merge(DEFAULT_CONFIG, raw)
        self._migrate_legacy(raw)
        self._sanitize()
        if not self.path.exists():
            # 首次运行：把默认配置落盘，方便用户发现并手动编辑配置文件
            self.save()
        return self.data

    def save(self) -> bool:
        """把当前配置写回磁盘。"""
        try:
            self.path.parent.mkdir(parents=True, exist_ok=True)
            # 先写临时文件再替换，避免写入中途崩溃导致配置文件损坏
            tmp = self.path.with_suffix(self.path.suffix + ".tmp")
            with tmp.open("w", encoding="utf-8") as fp:
                json.dump(self.data, fp, ensure_ascii=False, indent=2)
            tmp.replace(self.path)
            return True
        except OSError as exc:
            log.error("配置保存失败：%s", exc)
            return False

    # ------------------------------------------------------------------
    # 读写访问
    # ------------------------------------------------------------------
    def get(self, dotted: str, default: Any = None) -> Any:
        """按 ``"hotkeys.record_stop"`` 形式的点号路径读取配置。"""
        node: Any = self.data
        for part in dotted.split("."):
            if not isinstance(node, dict) or part not in node:
                return default
            node = node[part]
        return node

    def set(self, dotted: str, value: Any) -> None:
        """按点号路径写入配置（中间层级不存在时自动创建）。"""
        parts = dotted.split(".")
        node = self.data
        for part in parts[:-1]:
            nxt = node.get(part)
            if not isinstance(nxt, dict):
                nxt = {}
                node[part] = nxt
            node = nxt
        node[parts[-1]] = value

    # ------------------------------------------------------------------
    # 便捷属性
    # ------------------------------------------------------------------
    @property
    def hotkeys(self) -> dict[str, str]:
        """当前生效的绑定（**只含已绑定的动作**：没绑的不会以空串出现）。"""
        return sanitize_bindings(self.data.get("hotkeys") or {})

    def hotkey(self, action: str) -> str:
        """某个动作当前的按键；**没绑定时返回空串**（不再回落到标准方案）。"""
        return str(self.get(f"hotkeys.{action}", "") or "")

    def set_hotkey(self, action: str, key: str) -> None:
        """写入热键；传空串表示「清空这个功能的键」——直接把条目删掉。

        不留下 ``"action": ""`` 这种空壳：空串在读取时会被过滤掉，但写在文件里
        既难看又容易让人以为「配了但没生效」。
        """
        token = (key or "").strip().lower()
        hk = self.data.setdefault("hotkeys", {})
        if token:
            hk[action] = token
        else:
            hk.pop(action, None)

    # ------------------------------------------------------------------
    # 快捷键方案（一组命名好的绑定）
    # ------------------------------------------------------------------
    @property
    def hotkey_profile(self) -> str:
        """当前生效的方案：``builtin:standard`` / ``user:<文件名>`` / 空串。"""
        return str(self.get("hotkey_profile", "") or "")

    def set_hotkey_profile(self, key: str) -> None:
        self.set("hotkey_profile", str(key or ""))

    def hotkey_sets(self) -> list[HotkeySet]:
        """全部可选的方案（内置 + 磁盘上的用户方案）。"""
        return list_sets(self.path)

    def current_hotkey_set(self) -> Optional[HotkeySet]:
        """当前方案对象；没选方案、或文件已被删掉时返回 ``None``。"""
        return find_set(self.path, self.hotkey_profile)

    def apply_hotkey_set(self, item: HotkeySet) -> None:
        """整体换成另一个方案（覆盖当前绑定并记下 profile，**不落盘**）。"""
        self.data["hotkeys"] = sanitize_bindings(item.hotkeys)
        self.set_hotkey_profile(item.key)

    def clear_hotkeys(self) -> None:
        """不启用任何方案：一个键都不绑。"""
        self.data["hotkeys"] = {}
        self.set_hotkey_profile("")

    def save_hotkeys_as_set(self, name: str) -> Optional[HotkeySet]:
        """把当前绑定存成一个用户方案（同名覆盖），并切到它。"""
        item = save_set(self.path, name, self.hotkeys)
        if item is not None:
            self.set_hotkey_profile(item.key)
        return item

    def ensure_custom_profile(self) -> Optional[HotkeySet]:
        """用户改了某个键之后调用：保证改动落在**用户自己的方案**里。

        * 绑定和当前方案**完全一样**（只是点了保存、没改键）→ 什么都不做。
          这一条很关键：不加的话，用户随手点一下「保存设置」就会把内置方案
          悄悄复制成「我的热键」，下拉里凭空多一项。
        * 当前已经是用户方案 → 覆盖那个方案的文件（返回 ``None``，不算新建）；
        * 当前是内置方案或没选方案 → **自动新建**一个方案文件（名字 ``我的热键``，
          重名自动加序号），并把 profile 切过去。

        这样「改了一个键」不会污染内置方案，用户下次也能在下拉里找回这个方案；
        而第一次改键就是用户第一次拥有自己的方案。
        """
        bindings = self.hotkeys
        current = self.current_hotkey_set()
        if current is None and not bindings:
            return None                    # 一个键都没有：没有可存的方案
        if current is not None and bindings == sanitize_bindings(current.hotkeys):
            return None                    # 没改键
        if current is not None and not current.builtin:
            save_set(self.path, current.name, bindings)   # 写回同一个方案
            return None
        return self.save_hotkeys_as_set(suggest_name(self.path))

    def migrate_hotkey_profile(self) -> bool:
        """把「有绑定但没有方案」的老配置迁移成用户方案（返回是否发生了迁移）。

        1.2.0 及之前每个动作都有出厂键，配置文件里躺着一整套绑定却没有
        ``hotkey_profile``。不迁移的话，用户升级后下拉框显示「未设置」，
        但他改过的键其实还在生效——界面和现实对不上。这里把它们原样存成
        「我的热键」方案，profile 指向它，界面与现实立刻一致。
        """
        current = self.hotkey_profile
        if current and find_set(self.path, current) is not None:
            return False
        if current:
            log.warning("配置里的方案 %s 已不存在，按现有绑定重建", current)
            self.set_hotkey_profile("")
        if not self.hotkeys:
            return False
        item = self.save_hotkeys_as_set(suggest_name(self.path))
        if item is None:
            return False
        log.info("已把现有热键绑定另存为方案「%s」（%d 个键）",
                 item.name, item.count)
        return True

    @property
    def hotkey_exclusive(self) -> bool:
        """是否启用「热键独占模式」。"""
        return bool(self.get("hotkey_exclusive", True))

    def set_hotkey_exclusive(self, exclusive: bool) -> None:
        self.set("hotkey_exclusive", bool(exclusive))

    def merge_options(self) -> "MergeOptions":
        """自动合并开关与阈值（组合键 / 双击三击 / 判定窗口 / 坐标容差）。"""
        from core.event_parser import MergeOptions

        return MergeOptions(
            combo=bool(self.get("merge.combo", True)),
            multi_click=bool(self.get("merge.multi_click", True)),
            click_tolerance_px=self.merge_tolerance_px,
            multi_click_gap_ms=self.merge_gap_ms,
        )

    @staticmethod
    def _clamp_int(value, default: int, low: int, high: int) -> int:
        try:
            number = int(value)
        except (TypeError, ValueError):
            return default
        return max(low, min(high, number))

    @property
    def merge_gap_ms(self) -> int:
        """双击 / 连击的判定窗口（毫秒），夹在 100–2000。"""
        return self._clamp_int(self.get("merge.multi_click_gap_ms", 500),
                               500, 100, 2000)

    @property
    def merge_tolerance_px(self) -> int:
        """连击允许的坐标偏差（像素），夹在 0–50。"""
        return self._clamp_int(self.get("merge.click_tolerance_px", 5),
                               5, 0, 50)

    @property
    def merge_combo(self) -> bool:
        return bool(self.get("merge.combo", True))

    @property
    def merge_multi_click(self) -> bool:
        return bool(self.get("merge.multi_click", True))

    def set_merge(self, combo: Optional[bool] = None,
                  multi_click: Optional[bool] = None,
                  multi_click_gap_ms: Optional[int] = None,
                  click_tolerance_px: Optional[int] = None) -> None:
        if combo is not None:
            self.set("merge.combo", bool(combo))
        if multi_click is not None:
            self.set("merge.multi_click", bool(multi_click))
        if multi_click_gap_ms is not None:
            self.set("merge.multi_click_gap_ms",
                     self._clamp_int(multi_click_gap_ms, 500, 100, 2000))
        if click_tolerance_px is not None:
            self.set("merge.click_tolerance_px",
                     self._clamp_int(click_tolerance_px, 5, 0, 50))

    # ------------------------------------------------------------------
    # 清除空时间（2026-12-29）：批量条按钮的判定阈值与保留间隔
    # ------------------------------------------------------------------
    @property
    def idle_gap_threshold_ms(self) -> int:
        """「空时间」判定阈值（毫秒）：空档不小于它才算死等，夹在 500–60000。"""
        return self._clamp_int(self.get("edit.idle_gap_threshold_ms", 1500),
                               1500, 500, 60000)

    @property
    def idle_gap_keep_ms(self) -> int:
        """清除后每段空档保留的最短间隔（毫秒）。

        下限动态取「双击判定窗口 + 20」：保留间隔一旦短于连击判定窗口，
        相隔数秒的两次同点单击会被重新合并成双击（§6.11 已确认边界标记
        不落盘），所以默认值与下限都跟着 :attr:`merge_gap_ms` 走——
        判定窗口调大时本项的下限自动抬升，读值时同步夹紧，永不被合并。
        """
        low = self.merge_gap_ms + 20
        default = max(520, low)
        return self._clamp_int(self.get("edit.idle_gap_keep_ms", default),
                               default, low, 5000)

    def set_idle_gap(self, threshold_ms: Optional[int] = None,
                     keep_ms: Optional[int] = None) -> None:
        """写入「清除空时间」的两项参数（写前夹紧，越界值不落盘）。"""
        if threshold_ms is not None:
            self.set("edit.idle_gap_threshold_ms",
                     self._clamp_int(threshold_ms, 3000, 500, 60000))
        if keep_ms is not None:
            low = self.merge_gap_ms + 20
            self.set("edit.idle_gap_keep_ms",
                     self._clamp_int(keep_ms, max(520, low), low, 5000))

    # ------------------------------------------------------------------
    # 界面主题（DESIGN_LANGUAGE §10）
    # ------------------------------------------------------------------
    @property
    def ui_theme(self) -> str:
        """界面主题：``system``（默认）/ ``light`` / ``dark``。"""
        value = str(self.get("ui.theme", "system") or "system").strip().lower()
        return value if value in ("system", "light", "dark") else "system"

    def set_ui_theme(self, mode: str) -> None:
        self.set("ui.theme",
                 mode if mode in ("system", "light", "dark") else "system")

    # ------------------------------------------------------------------
    # 快捷输入（文本模拟打字）
    # ------------------------------------------------------------------
    @property
    def quick_input_enabled(self) -> bool:
        """总开关。默认关闭——F1/F2/F3 在多数软件里本来有别的用途。"""
        return bool(self.get("quick_input.enabled", False))

    @property
    def quick_paste_enabled(self) -> bool:
        """F1「敲入剪贴板内容」的独立开关。"""
        return bool(self.get("quick_input.paste_enabled", True))

    @property
    def quick_delay_ms(self) -> int:
        """字符之间的敲击间隔（毫秒，已夹紧到合法范围）。"""
        from core.quick_input import clamp_delay

        return clamp_delay(self.get("quick_input.delay_ms", 8))

    @property
    def quick_method(self) -> str:
        """注入通道：``auto``（默认）/ ``unicode`` / ``simulate`` / ``message`` / ``vk``。"""
        from core.quick_input import normalize_method

        return normalize_method(self.get("quick_input.mode", "auto"))

    @property
    def quick_click_first(self) -> bool:
        """敲字前是否先在当前指针位置补一次左键单击（默认开）。

        页面内输入框（QQ / 腾讯微云 / WeGame 的登录框）只有收到真实鼠标按下
        才把键盘焦点交给页面，不发点击按键会被丢掉。
        """
        return bool(self.get("quick_input.click_first", True))

    def quick_password(self, slot: str) -> str:
        """读出某个密码槽的**明文**（自动解密）。"""
        from core.platform import get_backend

        return get_backend().secret.unprotect(self.get(f"quick_input.{slot}", ""))

    def set_quick_password(self, slot: str, text: str) -> None:
        """写入某个密码槽（自动加密后落盘）。"""
        from core.platform import get_backend

        self.set(f"quick_input.{slot}", get_backend().secret.protect(text))

    def upgrade_quick_passwords(self) -> int:
        """把旧密文（``enc1:``，无附加熵）重新加密成 ``enc2:``。

        为什么需要这一步：``enc1:`` 只用了 DPAPI 的「当前用户」密钥，**同一
        Windows 用户下任何程序都能解开**——那正是用户不希望发生的事。新格式
        带附加熵（见 :data:`core.quick_input._SECRET_ENTROPY`），拿不到那串
        字节就解不开。老配置不能丢，所以先按旧格式读懂、再按新格式重写。

        返回升级的条数（调用方决定要不要立刻 ``save()``）。
        """
        from core.platform import get_backend

        secret = get_backend().secret
        upgraded = 0
        for slot in QUICK_PASSWORD_SLOTS:
            raw = self.get(f"quick_input.{slot}", "")
            if not secret.needs_upgrade(raw):
                continue
            plain = secret.unprotect(raw)
            if not plain:
                # 解密失败的就不动它：重写成空会把用户的密码彻底弄丢
                log.warning("密码槽 %s 的旧密文解不开，保持原样", slot)
                continue
            self.set(f"quick_input.{slot}", secret.protect(plain))
            upgraded += 1
        if upgraded:
            log.info("已把 %d 个密码槽升级为带附加熵的加密格式（enc2）", upgraded)
        return upgraded

    def quick_hotkey_bindings(self) -> dict[str, str]:
        """当前**应当注册**的快捷输入热键。

        只返回真正可用的那几条：
        * 总开关关闭 → 一条都不注册（否则独占钩子会白白吞掉 F1–F4）；
        * 「敲剪贴板」关掉 → 不注册 ``quick_paste``；
        * 某个密码为空 → 不注册对应热键（按下只会打出空气，还不如让它透传）。

        用户改键后的 token 从 ``hotkeys`` 段读，所以这里返回的可以直接并进
        :meth:`Config.hotkeys` 交给 ``HotkeyManager.register_all``。
        """
        if not self.quick_input_enabled:
            return {}
        out: dict[str, str] = {}
        if self.quick_paste_enabled and self.hotkey("quick_paste"):
            out["quick_paste"] = self.hotkey("quick_paste")
        for index, slot in enumerate(QUICK_PASSWORD_SLOTS, start=1):
            token = self.hotkey(f"quick_pwd_{index}")
            if str(self.get(f"quick_input.{slot}", "") or "").strip() and token:
                out[f"quick_pwd_{index}"] = token
        return out

    # ------------------------------------------------------------------
    # 循环回放（只作用于模式一）
    # ------------------------------------------------------------------
    @property
    def loop_mode(self) -> str:
        """循环模式：``none`` / ``fixed`` / ``infinite``。"""
        from core.player import normalize_loop_mode

        return normalize_loop_mode(self.get("loop.mode", "none"))

    @property
    def loop_count(self) -> int:
        """固定轮数模式的目标轮数。"""
        from core.player import normalize_loop_count

        return normalize_loop_count(self.get("loop.count", 1))

    def set_loop(self, mode: Optional[str] = None,
                 count: Optional[int] = None) -> None:
        from core.player import normalize_loop_count, normalize_loop_mode

        if mode is not None:
            self.set("loop.mode", normalize_loop_mode(mode))
        if count is not None:
            self.set("loop.count", normalize_loop_count(count))

    # ------------------------------------------------------------------
    # 窗口限定录制 / 回放
    # ------------------------------------------------------------------
    @property
    def record_scope_mode(self) -> str:
        """录制范围：``fullscreen``（默认）或 ``window``。"""
        mode = str(self.get("record.scope_mode", "fullscreen") or "")
        return mode if mode in ("fullscreen", "window") else "fullscreen"

    def set_record_scope_mode(self, mode: str) -> None:
        self.set("record.scope_mode",
                 mode if mode in ("fullscreen", "window") else "fullscreen")

    @property
    def record_target(self) -> Optional["WindowRef"]:
        """上次选择的目标窗口描述（界面记忆，不参与回放解析）。"""
        from core.window_scope import WindowRef

        return WindowRef.from_dict(self.get("record.last_target"))

    def set_record_target(self, ref: Optional["WindowRef"]) -> None:
        """记住用户选过的窗口；传 ``None`` 表示清空。"""
        self.set("record.last_target", ref.as_dict() if ref is not None else None)

    @property
    def scope_guard(self) -> bool:
        """回放时目标不在前台是否暂停注入（默认开）。"""
        return bool(self.get("player.scope_guard", True))

    @property
    def scope_activate(self) -> bool:
        """回放时是否尝试把目标窗口切回前台（默认关）。"""
        return bool(self.get("player.scope_activate", False))

    @property
    def scope_restore(self) -> bool:
        """回放结束后是否把窗口放回原来的位置和大小（默认开）。"""
        return bool(self.get("player.scope_restore", True))

    @property
    def scope_strict(self) -> bool:
        """窗口判定严格模式：只认目标窗口本身（默认关）。

        关着的时候，目标程序自己的右键菜单/下拉列表/对话框（它们在系统里是
        独立顶层窗口，但同进程）也算"在目标里"——不这样就录不到菜单操作。
        开着则只认那一个窗口句柄，适合同进程会到处弹窗的程序。
        """
        return bool(self.get("player.scope_strict", False))

    def scripts_path(self) -> Path:
        """脚本目录（绝对路径，自动创建）。"""
        from utils.win_utils import ensure_dir, scripts_dir as resolve_scripts

        return ensure_dir(resolve_scripts(self.base_dir, self.get("scripts_dir")))

    def log_dir(self) -> Path:
        from core.platform import get_backend
        from utils.win_utils import ensure_dir

        return ensure_dir(get_backend().shell.data_dir() / "logs")

    # ------------------------------------------------------------------
    # 内部
    # ------------------------------------------------------------------
    def _migrate_legacy(self, raw: dict[str, Any]) -> None:
        """把开发阶段可能存在的扁平热键键名迁移到 hotkeys 节。"""
        for old, (section, new) in _LEGACY_KEYS.items():
            if old in raw and raw[old]:
                self.data.setdefault(section, {})[new] = raw[old]
                self.data.pop(old, None)

    def _sanitize(self) -> None:
        """修正非法值，保证后续模块拿到的一定是可用数据。"""
        # 打包版：开发阶段默认脚本目录 data/scripts 迁移到 %APPDATA% 下的 scripts/
        # （config_dir 已是 %APPDATA%\MacroSmith，"scripts" 解析后即 %APPDATA%\MacroSmith\scripts）
        if is_frozen() and self.data.get("scripts_dir") == "data/scripts":
            self.data["scripts_dir"] = "scripts"

        # 热键：只做「去空 / 转小写」的清理，**绝不补默认值**。
        # 出厂就是一个键都不绑（见 module docstring），补默认等于把用户没同意
        # 的按键抢过来——F1 帮助键会变成「敲剪贴板」，这事被投诉过。
        self.data["hotkeys"] = sanitize_bindings(self.data.get("hotkeys"))
        profile = self.data.get("hotkey_profile")
        self.data["hotkey_profile"] = profile if isinstance(profile, str) else ""

        win = self.data.setdefault("window", {})
        # 尺寸迁移：正好等于历史默认尺寸 => 用户没调过，升级到新版默认 1000x700
        try:
            stored = (int(win.get("width") or 0), int(win.get("height") or 0))
        except (TypeError, ValueError):
            stored = (0, 0)
        if stored in _LEGACY_DEFAULT_SIZES:
            win["width"], win["height"] = DEFAULT_WINDOW_WIDTH, DEFAULT_WINDOW_HEIGHT

        # 宽高各自有下限：宽度 820（界面横向布局需要），高度 560（标题栏+内容区）
        for key, floor in (("width", 820), ("height", 560)):
            try:
                value = int(win.get(key) or DEFAULT_CONFIG["window"][key])
            except (TypeError, ValueError):
                value = int(DEFAULT_CONFIG["window"][key])
            win[key] = max(floor, value)
        for key in ("x", "y"):
            try:
                win[key] = None if win.get(key) is None else int(win[key])
            except (TypeError, ValueError):
                win[key] = None

        merge = self.data.setdefault("merge", {})
        for key in ("combo", "multi_click"):
            value = merge.get(key)
            merge[key] = True if value is None else bool(value)
        # 连击判定阈值：手改配置文件写坏了也要能回落默认（6.10）
        merge["multi_click_gap_ms"] = self._clamp_int(
            merge.get("multi_click_gap_ms"), 500, 100, 2000)
        merge["click_tolerance_px"] = self._clamp_int(
            merge.get("click_tolerance_px"), 5, 0, 50)

        loop = self.data.setdefault("loop", {})
        from core.player import normalize_loop_count, normalize_loop_mode

        loop["mode"] = normalize_loop_mode(loop.get("mode", "none"))
        loop["count"] = normalize_loop_count(loop.get("count", 1))

        player = self.data.setdefault("player", {})
        if player.get("default_mode") not in ("timed", "step"):
            player["default_mode"] = "timed"
        for key, default in (
            ("speed", 1.0),
            ("move_min_interval_ms", 50),
            ("move_min_distance_px", 2),
        ):
            try:
                player[key] = type(default)(player.get(key, default))
            except (TypeError, ValueError):
                player[key] = default
        # 窗口限定回放的四个开关：缺省值见 DEFAULT_CONFIG，写错时回落默认。
        # 手改 config.json 会把布尔写成 "true" / 1 / "开" 之类，这里统一认。
        for key, default in (("scope_guard", True), ("scope_activate", False),
                             ("scope_restore", True), ("scope_strict", False)):
            value = player.get(key)
            if isinstance(value, bool):
                pass
            elif isinstance(value, int):
                value = bool(value)
            elif isinstance(value, str) and value.strip().lower() in (
                    "true", "1", "yes", "on"):
                value = True
            elif isinstance(value, str) and value.strip().lower() in (
                    "false", "0", "no", "off"):
                value = False
            else:
                value = default
            player[key] = bool(value)

        record = self.data.setdefault("record", {})
        if record.get("scope_mode") not in ("fullscreen", "window"):
            record["scope_mode"] = "fullscreen"
        target = record.get("last_target")
        record["last_target"] = target if isinstance(target, dict) and target else None

        key_map = self.data.setdefault("key_map", {})
        key_map["enabled"] = bool(key_map.get("enabled", False))

        ui = self.data.setdefault("ui", {})
        if ui.get("theme") not in ("system", "light", "dark"):
            ui["theme"] = "system"

        quick = self.data.setdefault("quick_input", {})
        for key, default in (("enabled", False), ("paste_enabled", True),
                             ("click_first", True)):
            quick[key] = bool(default if quick.get(key) is None else quick[key])
        from core.quick_input import clamp_delay, normalize_method

        quick["delay_ms"] = clamp_delay(quick.get("delay_ms", 8))
        # 通道只允许白名单取值，写错（手工编辑）时回落到默认，别让打字直接哑掉
        quick["mode"] = normalize_method(quick.get("mode", "auto"))
        # 密码槽统一成字符串：手工编辑成数字/对象时也不该让程序崩在打字前
        for slot in QUICK_PASSWORD_SLOTS:
            quick[slot] = str(quick.get(slot) or "")


def _deep_merge(base: dict[str, Any], override: dict[str, Any]) -> dict[str, Any]:
    """递归合并字典：以 base 为骨架，用 override 覆盖同名键。

    注意：``base`` 里嵌套的字典必须**深拷贝**，不能直接复用对象。
    否则 ``Config.set("merge.combo", ...)`` 会顺着共享引用改到
    :data:`DEFAULT_CONFIG` 上，导致「同一进程内新建的配置全都带上了
    上一个配置的改动」——测试之间互相污染就是这么来的。
    """
    out: dict[str, Any] = {}
    for key, value in (base or {}).items():
        out[key] = copy.deepcopy(value)
    for key, value in (override or {}).items():
        if isinstance(value, dict) and isinstance(out.get(key), dict):
            out[key] = _deep_merge(out[key], value)
        else:
            out[key] = value
    return out
