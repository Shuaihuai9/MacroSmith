"""窗口描述、匹配与坐标换算（纯逻辑，不依赖 Qt，也不直接依赖 Win32）。

三件事共用这一套判定
--------------------
1. **窗口内录制**：判断一条事件落在哪个窗口上（阶段二接入）；
2. **窗口内回放 / 按键映射**：判断目标现在是不是前台（阶段二、三接入）；
3. **几何还原**：把窗口摆回录制时的位置和大小（阶段二接入）。

本模块只做「描述、匹配、算术」，真正的系统查询交给
:mod:`core.win_window`（经 :mod:`core.platform` 转发）。
所有函数都能接受外部传入的窗口快照，因此可以完全脱离真实桌面做单元测试。
"""

from __future__ import annotations

import logging
import threading
import time
from dataclasses import dataclass, replace
from typing import Any, Iterable, Optional, Sequence

log = logging.getLogger(__name__)

#: 脚本坐标系：屏幕绝对坐标（老脚本默认）
COORD_SPACE_SCREEN = "screen"
#: 脚本坐标系：目标窗口客户区内的相对坐标
COORD_SPACE_CLIENT = "client"

#: 判定"同一个窗口"时，客户区尺寸允许的误差（像素）
DEFAULT_SIZE_TOLERANCE = 2

#: 标题完全一致 / 前缀一致 / 包含时给匹配加的权重
_TITLE_EXACT_BONUS = 1000
_TITLE_PREFIX_BONUS = 300
_TITLE_CONTAINS_BONUS = 100


def normalize_exe(exe: Any) -> str:
    """进程路径归一化：小写、反斜杠、去掉首尾空白。

    路径大小写在 Windows 上不敏感；用户把脚本拷到别的机器、或者盘符变了，
    至少还能靠文件名部分匹配上，所以这里保留完整路径，比较时另做兜底。
    """
    text = str(exe or "").strip()
    if not text:
        return ""
    return text.replace("/", "\\").lower()


def _exe_basename(exe: Any) -> str:
    text = normalize_exe(exe)
    if not text:
        return ""
    return text.rsplit("\\", 1)[-1]


def _rect_size(rect: Optional[Sequence[int]]) -> Optional[tuple[int, int]]:
    if not rect or len(rect) != 4:
        return None
    try:
        left, top, right, bottom = (int(v) for v in rect)
    except (TypeError, ValueError):
        return None
    return (max(0, right - left), max(0, bottom - top))


@dataclass(frozen=True)
class WindowInfo:
    """**实时**窗口快照（由 :mod:`core.win_window` 产出，不落盘）。"""

    handle: int
    pid: int
    exe: str
    class_name: str
    title: str
    rect: tuple[int, int, int, int]
    client_rect: Optional[tuple[int, int, int, int]] = None
    maximized: bool = False
    dpi: int = 96

    @classmethod
    def from_dict(cls, data: Any) -> Optional["WindowInfo"]:
        """从 :func:`core.win_window.window_info` 的字典构造；字段不全返回 ``None``。"""
        if not isinstance(data, dict):
            return None
        try:
            handle = int(data.get("handle") or 0)
            rect = data.get("rect")
            if not handle or not rect or len(rect) != 4:
                return None
            client = data.get("client_rect")
            return cls(
                handle=handle,
                pid=int(data.get("pid") or 0),
                exe=str(data.get("exe") or ""),
                class_name=str(data.get("class_name") or ""),
                title=str(data.get("title") or ""),
                rect=tuple(int(v) for v in rect),          # type: ignore[arg-type]
                client_rect=(tuple(int(v) for v in client)  # type: ignore[arg-type]
                             if client and len(client) == 4 else None),
                maximized=bool(data.get("maximized")),
                dpi=int(data.get("dpi") or 96),
            )
        except (TypeError, ValueError):
            return None

    @property
    def exe_basename(self) -> str:
        return _exe_basename(self.exe)

    @property
    def client_size(self) -> Optional[tuple[int, int]]:
        return _rect_size(self.client_rect)

    def as_ref(self) -> "WindowRef":
        return WindowRef.from_info(self)


@dataclass(frozen=True)
class WindowRef:
    """写进脚本的**窗口描述**（可持久化）。

    不含句柄：句柄只在本次登录会话内有效，存进文件第二天就是脏数据。

    ``coord_space`` 决定脚本里的鼠标坐标怎么解释：

    * ``"screen"`` —— 屏幕绝对坐标（老脚本、全屏录制）；
    * ``"client"`` —— **目标窗口客户区内的相对坐标**，窗口在桌面上
      挪到哪儿都不影响回放，只要求窗口大小一致。
    """

    exe: str = ""
    class_name: str = ""
    title: str = ""
    rect: tuple[int, int, int, int] = (0, 0, 0, 0)
    client_rect: Optional[tuple[int, int, int, int]] = None
    maximized: bool = False
    dpi: int = 96
    coord_space: str = COORD_SPACE_SCREEN

    # ------------------------------------------------------------------
    # 构造与序列化
    # ------------------------------------------------------------------
    @classmethod
    def from_info(cls, info: WindowInfo) -> "WindowRef":
        return cls(
            exe=info.exe,
            class_name=info.class_name,
            title=info.title,
            rect=info.rect,
            client_rect=info.client_rect,
            maximized=info.maximized,
            dpi=info.dpi,
        )

    @property
    def client_relative(self) -> bool:
        """脚本坐标是否为"相对目标窗口客户区"。"""
        return self.coord_space == COORD_SPACE_CLIENT

    def with_coord_space(self, space: str) -> "WindowRef":
        return replace(self, coord_space=str(space or COORD_SPACE_SCREEN))

    def as_dict(self) -> dict[str, Any]:
        out: dict[str, Any] = {
            "exe": self.exe,
            "class_name": self.class_name,
            "title": self.title,
        }
        if self.client_relative:
            # 相对坐标的脚本**不记窗口在屏幕上的位置**，只记客户区大小：
            # 位置在回放时无所谓，记下来反而会误导后来的人以为要靠它。
            out["coord_space"] = COORD_SPACE_CLIENT
            size = self.client_size
            if size:
                out["client_rect"] = [0, 0, size[0], size[1]]
        else:
            out["rect"] = list(self.rect)
            if self.client_rect:
                out["client_rect"] = list(self.client_rect)
        out["maximized"] = bool(self.maximized)
        out["dpi"] = int(self.dpi)
        return out

    @classmethod
    def from_dict(cls, data: Any) -> Optional["WindowRef"]:
        """容错解析。字段缺失或类型不对时尽量保留可用部分，全不可用返回 ``None``。"""
        if not isinstance(data, dict):
            return None
        exe = str(data.get("exe") or "").strip()
        class_name = str(data.get("class_name") or "").strip()
        title = str(data.get("title") or "").strip()
        if not exe and not class_name:
            return None
        rect = _coerce_rect(data.get("rect")) or (0, 0, 0, 0)
        try:
            dpi = int(data.get("dpi") or 96)
        except (TypeError, ValueError):
            dpi = 96
        space = str(data.get("coord_space") or COORD_SPACE_SCREEN).strip().lower()
        if space not in (COORD_SPACE_SCREEN, COORD_SPACE_CLIENT):
            space = COORD_SPACE_SCREEN
        return cls(
            exe=exe,
            class_name=class_name,
            title=title,
            rect=rect,
            client_rect=_coerce_rect(data.get("client_rect")),
            maximized=bool(data.get("maximized")),
            dpi=max(48, dpi),
            coord_space=space,
        )

    # ------------------------------------------------------------------
    # 展示
    # ------------------------------------------------------------------
    @property
    def exe_basename(self) -> str:
        return _exe_basename(self.exe)

    @property
    def display_name(self) -> str:
        """状态栏 / 按钮上用的短名：优先标题，退回进程名，再退回类名。"""
        return self.title or self.exe_basename or self.class_name or "未命名窗口"

    @property
    def client_size(self) -> Optional[tuple[int, int]]:
        return _rect_size(self.client_rect)

    def describe(self) -> str:
        """一行说明：标题（进程名），用于界面展示与日志。"""
        name = self.display_name
        exe = self.exe_basename
        return f"{name}（{exe}）" if exe and exe.lower() not in name.lower() else name


def _coerce_rect(value: Any) -> Optional[tuple[int, int, int, int]]:
    if not isinstance(value, (list, tuple)) or len(value) != 4:
        return None
    try:
        return tuple(int(v) for v in value)  # type: ignore[return-value]
    except (TypeError, ValueError):
        return None


# ---------------------------------------------------------------------------
# 匹配
# ---------------------------------------------------------------------------
def same_window(ref: WindowRef, info: WindowInfo) -> bool:
    """进程路径与窗口类名是否一致（"是不是同一类窗口"的判定）。"""
    ref_exe = normalize_exe(ref.exe)
    info_exe = normalize_exe(info.exe)
    if ref_exe and info_exe and ref_exe != info_exe:
        # 路径不同但文件名相同（换机器 / 换盘符）仍然认作同一个程序
        if _exe_basename(ref_exe) != _exe_basename(info_exe):
            return False
    ref_class = ref.class_name.strip().lower()
    info_class = info.class_name.strip().lower()
    if ref_class and info_class and ref_class != info_class:
        return False
    return bool(ref_exe or info_exe or ref_class or info_class)


def same_process(ref: WindowRef, info: WindowInfo) -> bool:
    """是否属于同一个进程（用于放行右键菜单、下拉列表这类同进程弹出窗口）。"""
    ref_exe = normalize_exe(ref.exe)
    info_exe = normalize_exe(info.exe)
    if ref_exe and info_exe:
        return ref_exe == info_exe or _exe_basename(ref_exe) == _exe_basename(info_exe)
    ref_class = ref.class_name.strip().lower()
    info_class = info.class_name.strip().lower()
    return bool(ref_class) and ref_class == info_class


def match_score(ref: WindowRef, info: WindowInfo) -> int:
    """候选窗口的排序分：标题越像、位置越近，分越高。"""
    score = 0
    ref_title = ref.title.strip()
    info_title = info.title.strip()
    if ref_title and info_title:
        if ref_title == info_title:
            score += _TITLE_EXACT_BONUS
        elif info_title.startswith(ref_title) or ref_title.startswith(info_title):
            score += _TITLE_PREFIX_BONUS
        elif ref_title in info_title or info_title in ref_title:
            score += _TITLE_CONTAINS_BONUS
    # 位置越接近越可能是同一个窗口（窗口被拖走后仍然能对得上）。
    # 相对坐标的脚本不记屏幕位置（rect 全 0），这时跳过位置加分。
    try:
        if any(int(v) for v in ref.rect):
            distance = abs(int(info.rect[0]) - int(ref.rect[0])) + \
                abs(int(info.rect[1]) - int(ref.rect[1]))
            score += max(0, 200 - distance // 10)
    except (TypeError, ValueError, IndexError):
        pass
    return score


def match_windows(ref: WindowRef, infos: Iterable[WindowInfo]) -> list[WindowInfo]:
    """在给定快照里找候选窗口，按可能性从高到低排序。"""
    candidates = [info for info in infos if same_window(ref, info)]
    return sorted(candidates, key=lambda info: match_score(ref, info), reverse=True)


def resolve(ref: Optional[WindowRef],
            infos: Optional[Iterable[WindowInfo]] = None) -> Optional[WindowInfo]:
    """找回落盘描述对应的窗口。

    ``infos`` 为空时向平台层要一份实时列表（Windows 上就是枚举桌面窗口）。
    找不到返回 ``None``，由调用方决定是提示用户重新指定还是按全屏处理。
    """
    if ref is None:
        return None
    if infos is None:
        infos = list_windows()
    ranked = match_windows(ref, infos)
    return ranked[0] if ranked else None


# ---------------------------------------------------------------------------
# 坐标
# ---------------------------------------------------------------------------
def coord_offset(ref: WindowRef, info: WindowInfo) -> tuple[int, int]:
    """录制时 → 现在 的坐标平移量。

    优先用**客户区原点**的差值：外框一致但标题栏厚度不同时，客户区坐标
    才是鼠标真正落点所在。客户区拿不到时退回外框原点。
    """
    ref_origin = ref.client_rect if ref.client_rect else ref.rect
    info_origin = info.client_rect if info.client_rect else info.rect
    try:
        return (int(info_origin[0]) - int(ref_origin[0]),
                int(info_origin[1]) - int(ref_origin[1]))
    except (TypeError, ValueError, IndexError):
        return (0, 0)


def size_matches(ref: WindowRef, info: WindowInfo,
                 tolerance: int = DEFAULT_SIZE_TOLERANCE) -> bool:
    """客户区尺寸是否和录制时一致（几何还原是否成功的判据）。"""
    ref_size = ref.client_size
    info_size = info.client_size
    if ref_size is None or info_size is None:
        return False
    return (abs(ref_size[0] - info_size[0]) <= tolerance
            and abs(ref_size[1] - info_size[1]) <= tolerance)


def set_window_rect(handle: int, rect: tuple[int, int, int, int],
                    activate: bool = True) -> bool:
    """把窗口摆到指定外框矩形；不可用返回 ``False``。"""
    try:
        from core.platform import get_backend

        return bool(get_backend().windows.set_rect(int(handle), tuple(rect),
                                                   bool(activate)))
    except Exception:  # pragma: no cover
        log.debug("设置窗口矩形失败", exc_info=True)
        return False


@dataclass(frozen=True)
class GeometryPlan:
    """回放前的窗口摆位结论。

    ``restored`` 为真表示窗口已经按录制时的几何摆好，坐标可以原样注入；
    否则 ``degraded`` 为真，需要把 ``(offset_x, offset_y)`` 叠加到每个坐标上。
    ``original_rect`` 只在真的动过窗口时才有值，用于回放结束后放回原位。
    """

    handle: int = 0
    offset_x: int = 0
    offset_y: int = 0
    restored: bool = False
    degraded: bool = False
    original_rect: Optional[tuple[int, int, int, int]] = None
    message: str = ""


def _plan_client_geometry(info: WindowInfo, ref: WindowRef,
                          tolerance: int = DEFAULT_SIZE_TOLERANCE) -> GeometryPlan:
    """相对坐标脚本的回放准备：**只还原大小**，位置任其自然。

    坐标在录制时就存成了"相对客户区原点"，所以窗口在桌面哪个角落都无所谓；
    唯一要对齐的是客户区尺寸——窗口大小会改变内部布局（列宽、工具栏折行），
    尺寸不对的话同一个相对坐标会点到别的东西上。
    """
    original = tuple(int(v) for v in info.rect) if info.rect else None
    changed = False
    restored = False
    size = ref.client_size
    if size is None:
        restored = True                 # 老数据没有尺寸，只能按现状放
    elif info.client_size is None:
        restored = False
    elif size_matches(ref, info, tolerance):
        restored = True
    else:
        # 只调整宽高，左上角保持用户当前摆放的位置
        dw = size[0] - info.client_size[0]
        dh = size[1] - info.client_size[1]
        want = (original[0], original[1],
                original[2] + dw, original[3] + dh) if original else None
        if want is not None and set_window_rect(info.handle, want, activate=True):
            changed = True
            fresh = snapshot(info.handle)
            if fresh is not None:
                info = fresh
                restored = size_matches(ref, fresh, tolerance)

    origin = (info.client_rect[:2] if info.client_rect else info.rect[:2])
    message = ("窗口大小与录制时一致，坐标按窗口内位置换算。"
               if restored else
               "窗口大小没能调到录制时的大小，仍按窗口内坐标回放，"
               "但窗口内部布局可能和录制时不同。")
    return GeometryPlan(handle=int(info.handle),
                        offset_x=int(origin[0]), offset_y=int(origin[1]),
                        restored=restored, degraded=not restored,
                        original_rect=original if changed else None,
                        message=message)


def _origin_close(ref: WindowRef, info: WindowInfo,
                  tolerance: int = DEFAULT_SIZE_TOLERANCE) -> bool:
    """客户区原点是否也对上了：尺寸对、位置不对，坐标照样会整体偏。"""
    ref_origin = ref.client_rect if ref.client_rect else ref.rect
    info_origin = info.client_rect if info.client_rect else info.rect
    if not ref_origin or not info_origin:
        return False
    try:
        return (abs(int(info_origin[0]) - int(ref_origin[0])) <= tolerance
                and abs(int(info_origin[1]) - int(ref_origin[1])) <= tolerance)
    except (TypeError, ValueError, IndexError):
        return False


def plan_geometry(info: Optional[WindowInfo], ref: Optional[WindowRef],
                  tolerance: int = DEFAULT_SIZE_TOLERANCE) -> GeometryPlan:
    """回放前把窗口几何摆回录制时的状态，并算出坐标平移量。

    流程与方案一致：恢复最小化/取消最大化 → 按录制时的外框摆位 →
    **复读客户区**比对尺寸（±``tolerance``）→ 对不上就降级为平移。
    比对外框不够：标题栏与边框厚度会随主题、缩放变化，客户区才是鼠标
    坐标真正的基准。
    """
    if info is None or ref is None:
        return GeometryPlan()
    if ref.client_relative:
        return _plan_client_geometry(info, ref, tolerance)

    original = tuple(int(v) for v in info.rect) if info.rect else None
    changed = False
    restored = False
    want = tuple(int(v) for v in ref.rect) if ref.rect else None
    current = original

    if want is not None and current is not None:
        if info.maximized or current != want:
            if set_window_rect(info.handle, want, activate=True):
                changed = True
                fresh = snapshot(info.handle)
                if fresh is not None:
                    info = fresh
                    if ref.client_size and fresh.client_size:
                        restored = (size_matches(ref, fresh, tolerance)
                                    and _origin_close(ref, fresh, tolerance))
                    else:
                        restored = all(abs(a - b) <= tolerance
                                       for a, b in zip(fresh.rect, want))
        else:
            restored = True

    offset_x = offset_y = 0
    if not restored:
        offset_x, offset_y = coord_offset(ref, info)

    if restored:
        message = "窗口已按录制时的位置和大小摆好。"
    elif changed:
        message = ("窗口不接受录制时的尺寸，已按位置平移对齐回放"
                   f"（偏移 {offset_x:+d}, {offset_y:+d} 像素）。")
    else:
        message = ("窗口当前大小与录制时不同，已按位置平移对齐回放"
                   f"（偏移 {offset_x:+d}, {offset_y:+d} 像素）。")
    return GeometryPlan(handle=int(info.handle), offset_x=offset_x,
                        offset_y=offset_y, restored=restored,
                        degraded=not restored,
                        original_rect=original if changed else None,
                        message=message)


# ---------------------------------------------------------------------------
# 与平台层对接
# ---------------------------------------------------------------------------
def list_windows(exclude_pid: int = 0) -> list[WindowInfo]:
    """当前桌面的顶层窗口快照（非 Windows 或不可用时返回空列表）。"""
    try:
        from core.platform import get_backend

        backend = get_backend()
        if not backend.caps.window_scope:
            return []
        raw = backend.windows.list_windows(exclude_pid=exclude_pid)
    except Exception:  # pragma: no cover - 平台层不可用时退化为空
        log.debug("读取窗口列表失败", exc_info=True)
        return []
    result: list[WindowInfo] = []
    for item in raw or []:
        info = WindowInfo.from_dict(item)
        if info is not None:
            result.append(info)
    return result


def snapshot(handle: int) -> Optional[WindowInfo]:
    """指定句柄的实时快照；不可用返回 ``None``。"""
    try:
        from core.platform import get_backend

        backend = get_backend()
        if not backend.caps.window_scope:
            return None
        raw = backend.windows.info(int(handle))
    except Exception:  # pragma: no cover
        log.debug("读取窗口快照失败", exc_info=True)
        return None
    return WindowInfo.from_dict(raw)


def foreground_window() -> int:
    """当前前台窗口句柄；不可用返回 0。"""
    try:
        from core.platform import get_backend

        return int(get_backend().windows.foreground() or 0)
    except Exception:  # pragma: no cover
        return 0


def current_ref(handle: Optional[int] = None) -> Optional[WindowRef]:
    """把某个窗口（默认前台窗口）抓成可保存的描述。

    录制开始时用这个函数，把"这一次录的是哪个窗口"固化进脚本。
    """
    handle = int(handle or 0) or foreground_window()
    info = snapshot(handle)
    if info is None:
        return None
    return WindowRef.from_info(info)


def monitors() -> list[dict[str, Any]]:
    """物理显示器列表（``device`` + ``rect``）；不可用时返回空列表。"""
    try:
        from core.platform import get_backend

        raw = get_backend().windows.monitors()
    except Exception:  # pragma: no cover - 平台层不可用
        log.debug("读取显示器列表失败", exc_info=True)
        return []
    result: list[dict[str, Any]] = []
    for item in raw or []:
        if not isinstance(item, dict) or not item.get("rect"):
            continue
        try:
            rect = tuple(int(v) for v in item["rect"])
        except (TypeError, ValueError):
            continue
        if len(rect) != 4:
            continue
        result.append({"device": str(item.get("device") or ""), "rect": rect})
    return result


def _screen_for_device(device: Any, screens: Sequence[dict[str, Any]],
                       index: int) -> Optional[dict[str, Any]]:
    """把 Win32 的显示器设备名对上 Qt 的屏幕对象。

    Windows 上 ``QScreen.name()`` 通常就是 ``\\\\.\\DISPLAY1`` 这类 GDI 设备名；
    对不上时退化为"按枚举顺序配对"，再不行返回 ``None``，由调用方按 1:1 处理。
    """
    key = str(device or "").strip().casefold()
    if key:
        for screen in screens:
            name = str(screen.get("name") or "").strip().casefold()
            if name and (name == key or name.rsplit("\\", 1)[-1] == key.rsplit("\\", 1)[-1]):
                return screen
    if 0 <= index < len(screens):
        return screens[index]
    return None


def physical_to_logical(x: int, y: int, monitor_list: Iterable[dict[str, Any]],
                        screens: Iterable[dict[str, Any]]) -> Optional[tuple[int, int]]:
    """屏幕物理像素 → Qt 逻辑坐标（纯算术，可脱机测试）。

    Qt 的虚拟桌面坐标是按每块屏幕各自的缩放比排布的，只知道缩放比不够，
    还要知道这块屏幕在系统里的物理原点（``monitor_list`` 提供），
    否则高 DPI 屏上画出来的高亮框会整体偏移。

    ``screens`` 每项形如 ``{"name", "x", "y", "ratio"}``。找不到对应屏幕返回 ``None``。
    """
    mons = [m for m in (monitor_list or []) if isinstance(m, dict) and m.get("rect")]
    scr_list = [s for s in (screens or []) if isinstance(s, dict)]
    for index, mon in enumerate(mons):
        try:
            left, top, right, bottom = (int(v) for v in mon["rect"])
        except (TypeError, ValueError):
            continue
        if not (left <= x < right and top <= y < bottom):
            continue
        screen = _screen_for_device(mon.get("device"), scr_list, index)
        if screen is None:
            return None
        try:
            ratio = float(screen.get("ratio") or 1.0) or 1.0
            origin_x = float(screen.get("x") or 0)
            origin_y = float(screen.get("y") or 0)
        except (TypeError, ValueError):
            return None
        return (int(round(origin_x + (x - left) / ratio)),
                int(round(origin_y + (y - top) / ratio)))
    return None


def root_window(handle: int) -> int:
    """取顶层根窗口；不可用返回 0。"""
    try:
        from core.platform import get_backend

        return int(get_backend().windows.root(int(handle)) or 0)
    except Exception:  # pragma: no cover
        return 0


def pid_of(handle: int) -> int:
    """窗口所属进程号；不可用返回 0。"""
    try:
        from core.platform import get_backend

        return int(get_backend().windows.pid(int(handle)) or 0)
    except Exception:  # pragma: no cover
        return 0


def client_origin(handle: int) -> Optional[tuple[int, int]]:
    """窗口客户区左上角在屏幕上的位置；不可用返回 ``None``。

    相对坐标 ↔ 屏幕坐标的换算全靠它：录制时减、回放时加。
    """
    try:
        from core.platform import get_backend

        point = get_backend().windows.client_origin(int(handle))
    except Exception:  # pragma: no cover
        return None
    if not point or len(point) != 2:
        return None
    try:
        return (int(point[0]), int(point[1]))
    except (TypeError, ValueError):
        return None


def window_at(x: int, y: int) -> int:
    """屏幕坐标处最上层窗口的根窗口；不可用返回 0。"""
    try:
        from core.platform import get_backend

        return int(get_backend().windows.window_at(int(x), int(y)) or 0)
    except Exception:  # pragma: no cover
        return 0


class WindowScope:
    """**录制侧**的窗口归属判定器。

    两条规则，对应方案第三节：

    1. 事件落在目标窗口（或其子控件）上 → 记录；
    2. 落在**同进程**的其它顶层窗口上 → 也记录（右键菜单、下拉列表、
       工具提示在系统里都是独立顶层窗口，不放过就会把菜单操作整段丢掉）。

    鼠标事件按**事件坐标**判、键盘事件按**前台窗口**判：焦点会滞后于指针，
    只看前台会把"点另一个窗口去切换"的那一下录进脚本。

    ``strict=True`` 时只认目标窗口本身（代价是同进程弹出窗口不再收录）。

    判定器自带 ``hwnd → pid`` 缓存：``GetWindowThreadProcessId`` 很便宜，
    但同一条移动事件流会反复问到同一批窗口，缓存能省掉重复查询。
    """

    def __init__(self, ref: WindowRef, strict: bool = False,
                 rebind_interval: float = 1.0) -> None:
        self._ref = ref
        self.strict = bool(strict)
        self._lock = threading.RLock()
        self._handle = 0
        self._pid = 0
        self._pid_cache: dict[int, int] = {}
        self._last_bind = 0.0
        self._rebind_interval = max(0.1, float(rebind_interval))
        #: 被拒绝（不属于目标窗口）的事件数，界面拿去显示"已跳过 N 条"
        self.skipped = 0
        #: 被接受的事件数
        self.accepted = 0
        #: 客户区原点缓存（录制时把屏幕坐标换成窗口内坐标）
        self._origin: Optional[tuple[int, int]] = None
        self._origin_at = 0.0
        self._origin_interval = 0.12
        self.bind()

    # ------------------------------------------------------------------
    @property
    def ref(self) -> WindowRef:
        return self._ref

    @property
    def handle(self) -> int:
        return self._handle

    @property
    def pid(self) -> int:
        return self._pid

    @property
    def ready(self) -> bool:
        """是否已经绑定到一个真实存在的窗口。"""
        return bool(self._handle)

    @property
    def summary(self) -> str:
        if self.skipped <= 0:
            return ""
        return f"已跳过 {self.skipped} 条不在目标窗口的操作"

    def reset_counters(self) -> None:
        with self._lock:
            self.skipped = 0
            self.accepted = 0

    # ------------------------------------------------------------------
    def bind(self) -> bool:
        """按落盘描述重新找回窗口；找不到返回 ``False``。"""
        info = resolve(self._ref)
        with self._lock:
            self._last_bind = time.monotonic()
            if info is None:
                self._handle = 0
                self._pid = 0
                return False
            self._handle = info.handle
            self._pid = info.pid
            self._pid_cache[int(info.handle)] = int(info.pid)
            return True

    def accept_mouse(self, x: int, y: int) -> bool:
        """鼠标类事件是否属于目标窗口（按事件坐标判）。"""
        try:
            return self._accept(window_at(int(x), int(y)))
        except Exception:  # pragma: no cover - 判定失败按放行，别吞掉录制
            log.debug("窗口判定异常，按放行处理", exc_info=True)
            return True

    def accept_key(self) -> bool:
        """键盘事件是否属于目标窗口（按前台窗口判）。"""
        try:
            handle = foreground_window()
            return self._accept(root_window(handle) if handle else 0)
        except Exception:  # pragma: no cover
            log.debug("窗口判定异常，按放行处理", exc_info=True)
            return True

    def origin(self) -> Optional[tuple[int, int]]:
        """目标窗口客户区原点的当前值（带 120ms 缓存）。

        用缓存而不是每条事件都问系统：录制时移动事件只有十几毫秒一条，
        每一条都调一次 Win32 没必要；120ms 的滞后对"拖动窗口的同时录制"
        这种极端情况也还能接受。
        """
        with self._lock:
            now = time.monotonic()
            if self._origin is None or now - self._origin_at >= self._origin_interval:
                if self._handle:
                    point = client_origin(self._handle)
                    if point is not None:
                        self._origin = point
                        self._origin_at = now
            return self._origin

    def to_local(self, x: int, y: int) -> tuple[int, int]:
        """屏幕坐标 → 目标窗口客户区内的相对坐标。

        原点还拿不到时原样返回（宁可按屏幕坐标存，也不要凭空偏一段）。
        """
        point = self.origin()
        if point is None:
            return (int(x), int(y))
        return (int(x) - point[0], int(y) - point[1])

    # ------------------------------------------------------------------
    def _accept(self, handle: int) -> bool:
        with self._lock:
            if not handle:
                return self._reject()
            if self._handle and handle == self._handle:
                return self._ok()
            # 目标窗口可能被重建（句柄变了），按间隔重绑一次
            if (not self._handle
                    or time.monotonic() - self._last_bind >= self._rebind_interval):
                self.bind()
                if self._handle and handle == self._handle:
                    return self._ok()
            if self.strict:
                return self._reject()
            pid = self._pid_of(handle)
            if pid and self._pid and pid == self._pid:
                return self._ok()
            return self._reject()

    def _pid_of(self, handle: int) -> int:
        cached = self._pid_cache.get(handle)
        if cached is not None:
            return cached
        pid = pid_of(handle)
        if len(self._pid_cache) >= 64:
            self._pid_cache.clear()
        self._pid_cache[handle] = pid
        return pid

    def _ok(self) -> bool:
        self.accepted += 1
        return True

    def _reject(self) -> bool:
        self.skipped += 1
        return False


__all__ = [
    "COORD_SPACE_CLIENT",
    "COORD_SPACE_SCREEN",
    "DEFAULT_SIZE_TOLERANCE",
    "GeometryPlan",
    "WindowInfo",
    "WindowRef",
    "WindowScope",
    "client_origin",
    "coord_offset",
    "current_ref",
    "foreground_window",
    "list_windows",
    "match_score",
    "match_windows",
    "monitors",
    "normalize_exe",
    "physical_to_logical",
    "pid_of",
    "plan_geometry",
    "resolve",
    "root_window",
    "same_process",
    "same_window",
    "set_window_rect",
    "size_matches",
    "snapshot",
    "window_at",
]
