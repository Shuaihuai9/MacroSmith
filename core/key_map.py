"""窗口内按键映射的数据模型（纯逻辑，不依赖 Qt，也不直接碰 Win32）。

一条映射回答的是「在这个窗口里按这个键，等于做什么」：

* 触发键：一个普通键，可以带 Ctrl / Alt / Shift / Win 修饰键；
* 动作类型：单击（含双击 / 多击）、长按、拖动、滚轮、键盘按键、组合键
  （方案三扩展：``clicks`` / ``send_key`` / ``combo`` 三个新字段，老映射文件
  缺这些字段时按默认值读，行为不变）；
* 位置：**窗口客户区内的相对比例**（0~1）+ 像素微调。窗口挪了、拉大拉小了
  都还点在该点的地方——这与回放用的"屏幕绝对坐标"是两种口径，别混用；
* 鼠标键、时长、备注。

为什么映射不写进脚本
--------------------
映射是"这个窗口的按键习惯"，与某一份录制脚本无关：换脚本不用换映射，
换窗口才换映射。所以单独存成 ``<配置目录>/maps/<进程名>-<类名>.json``，
一个窗口一份（见 :func:`map_path`）。

本模块只做数据、校验、冲突检测与文件读写；真正的钩子分发与注入在
:mod:`core.hotkey_hook` 与 :mod:`core.key_mapper`。
"""

from __future__ import annotations

import json
import logging
import re
from dataclasses import dataclass, replace
from pathlib import Path
from typing import Any, Iterable, Mapping, Optional, Sequence

log = logging.getLogger(__name__)

# ---------------------------------------------------------------------------
# 修饰键
# ---------------------------------------------------------------------------
MOD_CTRL = 0x01
MOD_ALT = 0x02
MOD_SHIFT = 0x04
MOD_WIN = 0x08
#: 全部修饰键（钩子回调里传进来的一定在这个掩码内）
MOD_ALL = MOD_CTRL | MOD_ALT | MOD_SHIFT | MOD_WIN

#: 修饰键的规范顺序与显示名（组合键字符串固定按这个顺序写，避免
#: "shift+ctrl+j" 与 "ctrl+shift+j" 变成两条不同的映射）
MOD_ORDER: tuple[tuple[int, str, str], ...] = (
    (MOD_CTRL, "ctrl", "Ctrl"),
    (MOD_ALT, "alt", "Alt"),
    (MOD_SHIFT, "shift", "Shift"),
    (MOD_WIN, "win", "Win"),
)

#: 用户可能写的别名 -> 规范名
MOD_ALIASES: dict[str, str] = {
    "ctrl": "ctrl", "control": "ctrl", "ctl": "ctrl",
    "alt": "alt", "option": "alt",
    "shift": "shift",
    "win": "win", "cmd": "win", "command": "win", "super": "win", "meta": "win",
}

#: 规范名 -> 位
_MOD_BITS = {name: bit for bit, name, _label in MOD_ORDER}

# ---------------------------------------------------------------------------
# 动作
# ---------------------------------------------------------------------------
KIND_CLICK = "click"
KIND_HOLD = "hold"
KIND_DRAG = "drag"
KIND_SCROLL = "scroll"
#: 发送一个按键（``send_key``），如 ``"b"``
KIND_KEY = "key"
#: 发送一组组合键（``combo``），如 ``"ctrl+alt+v"``
KIND_COMBO = "combo"

KINDS: tuple[str, ...] = (KIND_CLICK, KIND_HOLD, KIND_DRAG, KIND_SCROLL,
                          KIND_KEY, KIND_COMBO)

KIND_LABELS: dict[str, str] = {
    KIND_CLICK: "单击",
    KIND_HOLD: "长按",
    KIND_DRAG: "拖动",
    KIND_SCROLL: "滚轮",
    KIND_KEY: "键盘按键",
    KIND_COMBO: "组合键",
}

#: 需要鼠标键 / 落点的动作（键盘类动作不看位置）
MOUSE_KINDS: tuple[str, ...] = (KIND_CLICK, KIND_HOLD, KIND_DRAG)
KEYBOARD_KINDS: tuple[str, ...] = (KIND_KEY, KIND_COMBO)

BUTTONS: tuple[str, ...] = ("left", "right", "middle")
BUTTON_LABELS: dict[str, str] = {"left": "左键", "right": "右键", "middle": "中键"}

#: 时长范围（毫秒）。长按 10 秒已经足够长；再长就该用"按住不放"的语义了。
MIN_DURATION_MS = 10
MAX_DURATION_MS = 10000
#: 位置微调范围（像素），防止手工把坐标改到屏幕外
MAX_NUDGE_PX = 2000
#: 连击次数范围：1 = 单击、2 = 双击、≥3 = 多击（界面上的「多击」默认 3）
MIN_CLICKS = 1
MAX_CLICKS = 20
#: 滚轮格数范围（一格 = 系统的 WHEEL_DELTA）
MIN_SCROLL = -10
MAX_SCROLL = 10
#: 备注最大长度（表格里也就一行的位置）
MAX_NOTE_LEN = 40

#: 不允许作为触发键的基键（系统保留，钩子本来也不能吞）
#:
#: * ``cmd`` —— pynput 眼里就是 Win 键，吞掉会让整个系统快捷键失灵。
#:
#: ★ ``escape`` 不在此列：2026-12-17 用户要求把 Esc 当映射键用。钩子层只
#:   放行给**映射**吞（功能热键仍永远碰不到 Esc），所以不会出现"按 Esc
#:   什么反应都没有、连关窗口都做不到"——目标窗口不在前台时照样放行。
PROTECTED_BASES = frozenset({"cmd"})

#: 修饰键本身的键名（归一化之后）。修饰键只能出现在组合里，不能单独当触发键：
#: 单按一下 Ctrl 就点一下鼠标，没有任何场景是想要的。
MODIFIER_BASES = frozenset({
    "ctrl_l", "ctrl_r", "shift", "shift_l", "shift_r",
    "alt_l", "alt_r", "alt_gr", "cmd", "cmd_l", "cmd_r",
})

#: 映射文件格式版本（与脚本的 version 无关，各自演进）
MAP_VERSION = 1
#: 映射文件所在子目录（相对配置目录）
MAPS_DIR_NAME = "maps"


# ---------------------------------------------------------------------------
# 组合键
# ---------------------------------------------------------------------------
def _normalize_base(token: str) -> str:
    """基键名归一化（``"PgDn"`` -> ``"page_down"``）。

    懒导入 :mod:`core.hotkey_manager`：那里有一张权威的别名表（``pgdn``、
    ``esc``、``return`` …），复制一份到这儿迟早会两边不一致。hotkey_manager
    不反过来依赖本模块，所以不存在循环导入。
    """
    text = str(token or "").strip()
    if not text:
        return ""
    try:
        from core.hotkey_manager import normalize_token

        return normalize_token(text)
    except Exception:  # pragma: no cover - 热键模块不可用时退化为小写
        return text.lower()


def split_combo(text: str) -> tuple[int, str]:
    """把 ``"Ctrl + Shift + J"`` 拆成 ``(修饰键位掩码, "j")``。

    无法识别的片段一律当作基键；多个基键时取最后一个（``"a+b"`` 不是合法
    用法，但也没必要为它抛异常——校验层会把它当成单键 ``b``）。
    """
    raw = str(text or "").strip().lower()
    if not raw:
        return 0, ""
    pieces = [p.strip() for p in raw.replace("＋", "+").split("+") if p.strip()]
    mask = 0
    base = ""
    for piece in pieces:
        mod = MOD_ALIASES.get(piece)
        if mod is not None:
            mask |= _MOD_BITS[mod]
        else:
            base = piece
    return mask, _normalize_base(base)


def combo_from_parts(mask: int, base: str) -> str:
    """按固定顺序拼回组合键字符串（``"ctrl+alt+j"``）。"""
    parts = [name for bit, name, _label in MOD_ORDER if int(mask) & bit]
    token = _normalize_base(base)
    if token:
        parts.append(token)
    return "+".join(parts)


def normalize_combo(text: str) -> str:
    """归一化组合键写法：顺序固定、全小写、去掉空格。"""
    mask, base = split_combo(text)
    return combo_from_parts(mask, base)


def combo_display(text: str) -> str:
    """给人看的写法：``"Ctrl + Alt + J"``。"""
    mask, base = split_combo(text)
    parts = [label for bit, _name, label in MOD_ORDER if mask & bit]
    if base:
        try:
            from core.hotkey_manager import display_name

            parts.append(display_name(base))
        except Exception:  # pragma: no cover
            parts.append(base.upper() if len(base) == 1 else base.title())
    return " + ".join(parts)


# ---------------------------------------------------------------------------
# 单条映射
# ---------------------------------------------------------------------------
def _clamp_ratio(value: Any) -> float:
    try:
        number = float(value)
    except (TypeError, ValueError):
        return 0.5
    if number != number:          # NaN
        return 0.5
    return max(0.0, min(1.0, number))


def _clamp_int(value: Any, low: int, high: int, default: int = 0) -> int:
    try:
        number = int(value)
    except (TypeError, ValueError):
        return default
    return max(low, min(high, number))


@dataclass
class KeyMapping:
    """一条「按键 → 动作」映射。

    位置全部用 ``0~1`` 的比例表示（相对目标窗口**客户区**），换算成像素时
    再乘上当前客户区宽高；``dx`` / ``dy`` 是像素级微调（小窗口里对齐用）。
    """

    #: 触发键：``"j"`` / ``"ctrl+j"`` / ``"f9"``（写法一律经 :func:`normalize_combo`）
    key: str = ""
    kind: str = KIND_CLICK
    #: 起点比例（拖动时是起点，其它动作是落点）
    x: float = 0.5
    y: float = 0.5
    #: 起点像素微调
    dx: int = 0
    dy: int = 0
    #: 拖动终点比例（其它动作忽略）
    x2: float = 0.5
    y2: float = 0.5
    button: str = "left"
    #: 长按时长 / 拖动时长 / 单击保持时长（毫秒）
    duration_ms: int = 60
    #: 滚轮格数：正数向上（远离自己），负数向下
    amount: int = 1
    note: str = ""
    #: 连击次数（只对 :data:`KIND_CLICK` 有意义）：1 单击 / 2 双击 / ≥3 多击
    clicks: int = 1
    #: 要发送的按键（只对 :data:`KIND_KEY` 有意义），如 ``"b"``
    send_key: str = ""
    #: 要发送的组合键（只对 :data:`KIND_COMBO` 有意义），如 ``"ctrl+alt+v"``
    combo: str = ""

    # ------------------------------------------------------------------
    @property
    def mask(self) -> int:
        return split_combo(self.key)[0]

    @property
    def base(self) -> str:
        return split_combo(self.key)[1]

    @property
    def display_key(self) -> str:
        return combo_display(self.key)

    @property
    def display_kind(self) -> str:
        """动作名；单击类带出 ``双击`` / ``多击 ×3`` 这样的参数（列表与气泡都用它）。"""
        if self.kind == KIND_CLICK:
            clicks = int(self.clicks)
            if clicks == 2:
                return "双击"
            if clicks >= 3:
                return f"多击 ×{clicks}"
        return KIND_LABELS.get(self.kind, self.kind)

    @property
    def needs_mouse(self) -> bool:
        """这个动作要不要鼠标（键盘类动作不需要落点与鼠标键）。"""
        return self.kind in MOUSE_KINDS or self.kind == KIND_SCROLL

    def validate(self) -> str:
        """校验一条映射；返回错误说明，空串表示合法。"""
        mask, base = split_combo(self.key)
        if not base:
            return ("修饰键不能单独作为映射键，请配上另一个键（如 Ctrl+J）"
                    if mask else "触发键不能为空")
        if base in PROTECTED_BASES:
            return "Win 键不能被映射（系统保留）"
        if base in MODIFIER_BASES:
            return "修饰键不能单独作为映射键，请配上另一个键（如 Ctrl+J）"
        try:
            from core.hotkey_manager import probe_hotkey

            if not probe_hotkey(base):
                return f"无法识别的按键：{base}"
        except Exception:  # pragma: no cover - 热键模块异常时不做硬性拦截
            pass
        if self.kind not in KINDS:
            return f"未知的动作类型：{self.kind}"
        for name, value in (("起点 X", self.x), ("起点 Y", self.y),
                            ("终点 X", self.x2), ("终点 Y", self.y2)):
            if not isinstance(value, (int, float)) or not (0.0 <= float(value) <= 1.0):
                return f"{name} 超出 0~100% 范围"
        if self.kind in MOUSE_KINDS:
            if self.button not in BUTTONS:
                return f"未知的鼠标键：{self.button}"
            if not (MIN_DURATION_MS <= int(self.duration_ms) <= MAX_DURATION_MS):
                return f"时长需在 {MIN_DURATION_MS}~{MAX_DURATION_MS} 毫秒之间"
        if self.kind == KIND_CLICK:
            try:
                clicks = int(self.clicks)
            except (TypeError, ValueError):
                return "连击次数需是一个整数"
            if not (MIN_CLICKS <= clicks <= MAX_CLICKS):
                return f"连击次数需在 {MIN_CLICKS}~{MAX_CLICKS} 之间"
        if self.kind == KIND_SCROLL:
            if not (MIN_SCROLL <= int(self.amount) <= MAX_SCROLL) or int(self.amount) == 0:
                return f"滚轮格数需在 {MIN_SCROLL}~{MAX_SCROLL} 之间且不为 0"
        if self.kind == KIND_KEY:
            return self._validate_send(self.send_key, "要发送的按键")
        if self.kind == KIND_COMBO:
            return self._validate_send(self.combo, "要发送的组合键")
        return ""

    def _validate_send(self, text: str, label: str) -> str:
        """键盘类动作要发送的键：必填、不能只按修饰键、必须是能注入的键。"""
        mask, base = split_combo(text)
        if not base:
            return (f"{label}不能只有修饰键（如 Ctrl+V）" if mask
                    else f"{label}不能为空")
        if base in MODIFIER_BASES:
            return f"{label}不能只有修饰键"
        try:
            from core.hotkey_manager import probe_hotkey

            if not probe_hotkey(base):
                return f"{label}无法识别：{base}"
        except Exception:  # pragma: no cover - 热键模块异常时不做硬性拦截
            pass
        return ""

    # ------------------------------------------------------------------
    def start_point(self, width: int, height: int) -> tuple[int, int]:
        """起点在当前客户区里的像素坐标（已钳进客户区内）。"""
        return _ratio_to_px(self.x, self.y, self.dx, self.dy, width, height)

    def end_point(self, width: int, height: int) -> tuple[int, int]:
        """拖动终点在当前客户区里的像素坐标。"""
        return _ratio_to_px(self.x2, self.y2, 0, 0, width, height)

    # ------------------------------------------------------------------
    def to_dict(self) -> dict[str, Any]:
        return {
            "key": normalize_combo(self.key),
            "kind": self.kind,
            "x": round(float(self.x), 6),
            "y": round(float(self.y), 6),
            "dx": int(self.dx),
            "dy": int(self.dy),
            "x2": round(float(self.x2), 6),
            "y2": round(float(self.y2), 6),
            "button": self.button,
            "duration_ms": int(self.duration_ms),
            "amount": int(self.amount),
            "note": str(self.note)[:MAX_NOTE_LEN],
            "clicks": int(self.clicks),
            "send_key": normalize_combo(self.send_key),
            "combo": normalize_combo(self.combo),
        }

    @classmethod
    def from_dict(cls, data: Any) -> Optional["KeyMapping"]:
        """容错解析；一条坏映射只丢它自己，不影响整份映射表。"""
        if not isinstance(data, dict):
            return None
        key = normalize_combo(str(data.get("key") or ""))
        if not key:
            return None
        kind = str(data.get("kind") or KIND_CLICK).strip().lower()
        if kind not in KINDS:
            kind = KIND_CLICK
        button = str(data.get("button") or "left").strip().lower()
        if button not in BUTTONS:
            button = "left"
        item = cls(
            key=key,
            kind=kind,
            x=_clamp_ratio(data.get("x", 0.5)),
            y=_clamp_ratio(data.get("y", 0.5)),
            dx=_clamp_int(data.get("dx"), -MAX_NUDGE_PX, MAX_NUDGE_PX, 0),
            dy=_clamp_int(data.get("dy"), -MAX_NUDGE_PX, MAX_NUDGE_PX, 0),
            x2=_clamp_ratio(data.get("x2", data.get("x", 0.5))),
            y2=_clamp_ratio(data.get("y2", data.get("y", 0.5))),
            button=button,
            duration_ms=_clamp_int(data.get("duration_ms"), MIN_DURATION_MS,
                                   MAX_DURATION_MS, 60),
            amount=_clamp_int(data.get("amount"), MIN_SCROLL, MAX_SCROLL, 1) or 1,
            note=str(data.get("note") or "")[:MAX_NOTE_LEN],
            # 方案三新增字段：老文件没有这些键 → 单击 / 不发键（行为与旧版一致）
            clicks=_clamp_int(data.get("clicks", 1), MIN_CLICKS, MAX_CLICKS, 1),
            send_key=normalize_combo(str(data.get("send_key") or "")),
            combo=normalize_combo(str(data.get("combo") or "")),
        )
        return item

    def describe(self) -> str:
        """一行说明，状态栏与表格都用它。"""
        text = self.display_kind
        if self.kind == KIND_SCROLL:
            direction = "上滚" if self.amount > 0 else "下滚"
            return f"{text} {abs(self.amount)} 格（{direction}）"
        if self.kind == KIND_KEY:
            return f"{text} · {combo_display(self.send_key)}"
        if self.kind == KIND_COMBO:
            return f"{text} · {combo_display(self.combo)}"
        pos = f"{self.x * 100:.0f}%,{self.y * 100:.0f}%"
        if self.kind == KIND_DRAG:
            pos += f" → {self.x2 * 100:.0f}%,{self.y2 * 100:.0f}%"
        return f"{text} · {BUTTON_LABELS.get(self.button, self.button)} · {pos}"


def _ratio_to_px(rx: float, ry: float, dx: int, dy: int,
                 width: int, height: int) -> tuple[int, int]:
    """比例 + 微调 -> 像素，并钳进客户区。"""
    w = max(1, int(width))
    h = max(1, int(height))
    x = int(round(float(rx) * w)) + int(dx)
    y = int(round(float(ry) * h)) + int(dy)
    return max(0, min(w - 1, x)), max(0, min(h - 1, y))


def ratio_from_screen(point: Sequence[int],
                      client_rect: Sequence[int]) -> Optional[dict[str, Any]]:
    """屏幕坐标 -> 窗口内比例（取点按钮用）。

    ``client_rect`` 是客户区的屏幕矩形 ``(left, top, right, bottom)``。
    点落在客户区外时返回 ``None``（让界面提示"请点在目标窗口内"），
    而不是硬钳到边缘——钳进去的那一点基本不可能是用户想要的。
    """
    try:
        px, py = int(point[0]), int(point[1])
        left, top, right, bottom = (int(v) for v in client_rect)
    except (TypeError, ValueError, IndexError):
        return None
    width = right - left
    height = bottom - top
    if width <= 0 or height <= 0:
        return None
    if not (left <= px <= right and top <= py <= bottom):
        return None
    return {"x": round((px - left) / width, 6),
            "y": round((py - top) / height, 6)}


# ---------------------------------------------------------------------------
# 映射表
# ---------------------------------------------------------------------------
#: 用户给映射起的名字的最大长度（字符数）
MAX_NAME_LEN = 40


def clean_map_name(text: Any) -> str:
    """规整映射名称：折叠空白、限长；空串表示"没命名"（界面回落到窗口标题）。"""
    return " ".join(str(text or "").split())[:MAX_NAME_LEN]


class KeyMap:
    """一个窗口的全部映射。

    ``lookup(vk, mods)`` 是钩子回调里唯一会调用的方法，必须是纯字典查询：
    低级钩子的回调超时会被 Windows 直接摘掉钩子（表现为"映射突然全部失灵"）。

    ``name`` 是用户给这份映射起的名字（可留空）。它只用于展示，**不参与
    文件定位**——文件仍按 ``进程名-类名`` 命名，那是窗口的稳定身份。
    """

    def __init__(self, items: Optional[Iterable[KeyMapping]] = None,
                 name: str = "") -> None:
        self._items: dict[str, KeyMapping] = {}
        #: (vk, 修饰键掩码) -> 映射；由 :meth:`rebuild` 重建
        self._index: dict[tuple[int, int], KeyMapping] = {}
        #: 用户自定义名称（展示用，可留空）
        self.name = clean_map_name(name)
        for item in items or ():
            self.put(item)

    # ------------------------------------------------------------------
    def __len__(self) -> int:
        return len(self._items)

    def __iter__(self):
        return iter(self._items.values())

    @property
    def items(self) -> list[KeyMapping]:
        """全部映射（按触发键排序，界面表格用得着）。"""
        return sorted(self._items.values(), key=lambda m: normalize_combo(m.key))

    def empty(self) -> bool:
        return not self._items

    def get(self, combo: str) -> Optional[KeyMapping]:
        return self._items.get(normalize_combo(combo))

    def put(self, mapping: KeyMapping) -> None:
        """加入或替换一条映射（同一个组合键只保留一条）。"""
        key = normalize_combo(mapping.key)
        if not key:
            return
        self._items[key] = replace(mapping, key=key)
        if self._index:
            # 索引已建好时同步维护，省掉调用方重新 rebuild
            self._index = {k: v for k, v in self._index.items()
                           if normalize_combo(v.key) != key}

    def remove(self, combo: str) -> bool:
        key = normalize_combo(combo)
        removed = self._items.pop(key, None) is not None
        if removed and self._index:
            self._index = {k: v for k, v in self._index.items()
                           if normalize_combo(v.key) != key}
        return removed

    def clear(self) -> None:
        self._items.clear()
        self._index = {}

    # ------------------------------------------------------------------
    def to_list(self) -> list[dict[str, Any]]:
        return [item.to_dict() for item in self.items]

    @classmethod
    def from_list(cls, data: Any, name: str = "") -> "KeyMap":
        result = cls(name=name)
        if not isinstance(data, (list, tuple)):
            return result
        for raw in data:
            item = KeyMapping.from_dict(raw)
            if item is not None and not item.validate():
                result.put(item)
        return result

    # ------------------------------------------------------------------
    def rebuild(self, resolve: Optional[Any] = None) -> int:
        """重建 ``(vk, 修饰键)`` 索引；返回成功建索引的条数。

        ``resolve`` 是 ``token -> vk`` 的解析函数，默认用
        :func:`core.hotkey_manager.key_to_vk`。无法解析、或者落在系统保留键
        上的映射会被跳过（它们本来也吞不掉）。
        """
        if resolve is None:
            from core.hotkey_manager import key_to_vk as resolve  # type: ignore[assignment]
        index: dict[tuple[int, int], KeyMapping] = {}
        for item in self._items.values():
            if item.validate():
                continue
            vk = None
            try:
                vk = resolve(item.base)
            except Exception:  # pragma: no cover - 解析器异常按未解析处理
                vk = None
            if not isinstance(vk, int):
                continue
            index[(int(vk), int(item.mask) & MOD_ALL)] = item
        self._index = index
        return len(index)

    def lookup(self, vk: int, mods: int = 0) -> Optional[KeyMapping]:
        """钩子回调用：命中返回映射，否则 ``None``（纯字典查询）。"""
        return self._index.get((int(vk), int(mods) & MOD_ALL))

    def indexed(self) -> bool:
        return bool(self._index)

    # ------------------------------------------------------------------
    def conflicts(self, hotkeys: Mapping[str, str]) -> list[tuple[str, str]]:
        """与全局热键的冲突：返回 ``[(映射组合键, 被占用的动作名), ...]``。

        判定规则：热键是按**物理键**匹配的（``hook`` 里只看 vk，不区分修饰
        键），所以只要映射的基键和某个热键相同就算冲突——``Ctrl+J`` 映射与
        ``j`` 热键确实会打架：先按功能热键处理，映射永远轮不到。
        """
        owners: dict[str, list[str]] = {}
        for action, token in (hotkeys or {}).items():
            base = _normalize_base(str(token or ""))
            if base:
                owners.setdefault(base, []).append(str(action))
        result: list[tuple[str, str]] = []
        for item in self.items:
            for action in owners.get(item.base, ()):
                result.append((item.key, action))
        return result


# ---------------------------------------------------------------------------
# 文件读写
# ---------------------------------------------------------------------------
_INVALID_FILENAME = re.compile(r'[<>:"/\\|?*\x00-\x1f]')


def _safe_name(text: str, fallback: str) -> str:
    cleaned = _INVALID_FILENAME.sub("_", str(text or "")).strip(" .")
    return cleaned or fallback


def map_stem(ref: Any) -> str:
    """一个窗口的映射文件名主干：``进程名-类名``（不含扩展名）。

    不用标题：窗口标题会随打开的文件变（记事本会变成"xxx.txt - 记事本"），
    拿它当文件名等于每次都在换映射。进程名 + 窗口类名才是稳定的身份。
    """
    exe = getattr(ref, "exe_basename", "") or ""
    if exe.lower().endswith(".exe"):
        exe = exe[:-4]
    class_name = getattr(ref, "class_name", "") or ""
    return f"{_safe_name(exe, 'window')}-{_safe_name(class_name, 'class')}"


def map_path(base_dir: Path | str, ref: Any) -> Path:
    """某个窗口的映射文件路径（不保证存在）。"""
    return Path(base_dir) / MAPS_DIR_NAME / f"{map_stem(ref)}.json"


def maps_dir(base_dir: Path | str) -> Path:
    """映射目录（不自动创建）。"""
    return Path(base_dir) / MAPS_DIR_NAME


def load_map(base_dir: Path | str, ref: Any) -> KeyMap:
    """读取某个窗口的映射；文件缺失或损坏时返回空表（绝不抛异常）。"""
    path = map_path(base_dir, ref)
    if not path.exists():
        return KeyMap()
    try:
        with path.open("r", encoding="utf-8") as fp:
            payload = json.load(fp)
    except (OSError, json.JSONDecodeError) as exc:
        log.warning("映射文件读取失败（%s）：%s", path, exc)
        return KeyMap()
    if not isinstance(payload, dict):
        return KeyMap()
    return KeyMap.from_list(payload.get("mappings"),
                            name=clean_map_name(payload.get("name")))


@dataclass(frozen=True)
class MapEntry:
    """maps 目录里的一个映射文件（一个窗口一份）。

    列表页用它展示"这个窗口有几条映射"，不必先把这个窗口找出来——
    窗口没开着也得能选、能删、能切过去改。
    """

    stem: str
    path: Path
    exe: str = ""
    class_name: str = ""
    title: str = ""
    count: int = 0
    #: 用户起的名字（可留空，留空时列表回落到窗口标题）
    name: str = ""

    def ref(self) -> Optional[Any]:
        """还原成 :class:`core.window_scope.WindowRef`（匹配用的窗口描述）。"""
        from core.window_scope import WindowRef

        return WindowRef(exe=self.exe, class_name=self.class_name,
                         title=self.title)

    @property
    def display_name(self) -> str:
        if self.name.strip():
            return self.name.strip()
        if self.title.strip():
            return self.title.strip()
        return self.exe_basename or self.class_name or self.stem

    @property
    def exe_basename(self) -> str:
        return str(self.exe or "").replace("/", "\\").rsplit("\\", 1)[-1]

    def describe(self) -> str:
        exe = self.exe_basename
        if self.name.strip():
            # 起过名字：名字在前，窗口在后（同名窗口才分得清）
            window = self.title.strip() or self.class_name or exe or "未命名窗口"
            if exe and exe.lower() not in window.lower():
                window = f"{window}（{exe}）"
            return f"{self.name.strip()} · {window} · {self.count} 条"
        name = self.display_name
        detail = f"{name}（{exe}）" if exe and exe.lower() not in name.lower() else name
        return f"{detail} · {self.count} 条"


def list_maps(base_dir: Path | str) -> list[MapEntry]:
    """列出 maps 目录下所有可用的映射（坏文件跳过，不阻断其余）。"""
    directory = maps_dir(base_dir)
    if not directory.is_dir():
        return []
    entries: list[MapEntry] = []
    for path in sorted(directory.glob("*.json")):
        try:
            with path.open("r", encoding="utf-8") as fp:
                payload = json.load(fp)
        except (OSError, json.JSONDecodeError) as exc:
            log.warning("映射文件无法解析，已跳过（%s）：%s", path, exc)
            continue
        if not isinstance(payload, dict):
            continue
        window = payload.get("window") if isinstance(payload.get("window"), dict) else {}
        exe = str(window.get("exe") or "").strip()
        class_name = str(window.get("class_name") or "").strip()
        title = str(window.get("title") or "").strip()
        if not exe and not class_name:
            continue
        raw = payload.get("mappings")
        count = len([m for m in raw if isinstance(m, dict)]) \
            if isinstance(raw, list) else 0
        entries.append(MapEntry(stem=path.stem, path=path, exe=exe,
                                class_name=class_name, title=title, count=count,
                                name=clean_map_name(payload.get("name"))))
    entries.sort(key=lambda e: e.display_name.lower())
    return entries


def delete_map(base_dir: Path | str, stem: str) -> bool:
    """删除某个窗口的映射文件；成功返回 True。"""
    path = maps_dir(base_dir) / f"{stem}.json"
    try:
        path.unlink()
        return True
    except FileNotFoundError:
        return False
    except OSError as exc:
        log.error("映射文件删除失败（%s）：%s", path, exc)
        return False


def save_map(base_dir: Path | str, ref: Any, key_map: KeyMap) -> Optional[Path]:
    """保存某个窗口的映射；成功返回路径，失败返回 ``None`` 并记日志。"""
    path = map_path(base_dir, ref)
    payload = {
        "version": MAP_VERSION,
        "name": clean_map_name(getattr(key_map, "name", "")),
        "window": {
            "exe": getattr(ref, "exe", "") or "",
            "class_name": getattr(ref, "class_name", "") or "",
            "title": getattr(ref, "title", "") or "",
        },
        "mappings": key_map.to_list(),
    }
    try:
        path.parent.mkdir(parents=True, exist_ok=True)
        tmp = path.with_suffix(path.suffix + ".tmp")
        with tmp.open("w", encoding="utf-8") as fp:
            json.dump(payload, fp, ensure_ascii=False, indent=2)
        tmp.replace(path)
        return path
    except OSError as exc:
        log.error("映射文件保存失败：%s", exc)
        return None


__all__ = [
    "BUTTONS", "BUTTON_LABELS", "KINDS", "KIND_LABELS", "KIND_CLICK", "KIND_HOLD",
    "KIND_DRAG", "KIND_SCROLL", "KIND_KEY", "KIND_COMBO", "KEYBOARD_KINDS",
    "MOUSE_KINDS", "MAX_CLICKS", "MIN_CLICKS",
    "KeyMap", "KeyMapping", "MAPS_DIR_NAME",
    "MapEntry", "MAX_DURATION_MS", "MAX_NAME_LEN", "MAX_NOTE_LEN", "MAX_SCROLL",
    "MIN_DURATION_MS", "MIN_SCROLL", "MODIFIER_BASES", "MOD_ALL", "MOD_ALT",
    "MOD_CTRL", "MOD_SHIFT", "MOD_WIN",
    "PROTECTED_BASES", "clean_map_name", "combo_display", "combo_from_parts",
    "delete_map", "list_maps", "load_map", "map_path", "map_stem", "maps_dir",
    "normalize_combo", "ratio_from_screen", "save_map", "split_combo",
]
