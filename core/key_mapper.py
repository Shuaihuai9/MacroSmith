"""窗口内按键映射的执行层：查表 → 前台判定 → 入队 → 独立线程注入。

三条硬约束（都来自真机踩过的坑）
--------------------------------
1. **钩子回调里只做查表和入队**。Windows 对低级键盘钩子的回调有超时限制，
   一旦超时系统会直接摘掉钩子——用户看到的就是"映射突然全部失灵，重启才好"。
   所以 :meth:`KeyMapper.lookup` / :meth:`KeyMapper.pressed` 里没有睡眠、
   没有注入，只有一个字典查询加一次 ``queue.put_nowait``。
2. **注入走独立线程**（:class:`MappingRunner`），与回放线程互不相干。
3. **失焦 / 停止 / 关窗 / 退程序四条路径都走同一次释放**（:meth:`abort`）。
   长按与拖动本质是"按下鼠标，过一会儿再松开"，中途不释放的话鼠标会卡在
   按下状态，整个桌面都点不动。

注入事件共用回放器的"自身事件"标志（:meth:`core.player.MacroPlayer.injection_guard`），
所以录制器会把它们当成自己人——即使录制期间某条路径漏了禁用映射，也不会把
映射注入的点击录进脚本。
"""

from __future__ import annotations

import logging
import queue
import threading
import time
from contextlib import nullcontext
from typing import Any, Callable, Optional

from core import window_scope as ws
from core.key_map import (KIND_CLICK, KIND_COMBO, KIND_DRAG, KIND_HOLD,
                          KIND_KEY, KIND_SCROLL, MOD_ALT, MOD_CTRL, MOD_SHIFT,
                          MOD_WIN, KeyMap, KeyMapping, split_combo)

log = logging.getLogger(__name__)

#: 待执行动作队列上限。按键再快也到不了一秒 64 条；满了说明执行线程已经
#: 跟不上（或卡住了），丢新动作比无限堆积更安全。
QUEUE_MAX = 64

#: 拖动插值的最大帧数与最小帧距（毫秒）
_MAX_DRAG_STEPS = 60
_MIN_STEP_MS = 8
#: 单击时鼠标按下到抬起的时长（毫秒）：太短有的窗口识别不到点击
_MIN_CLICK_HOLD_MS = 20
#: 中断检查的等待片长（秒）：失焦后至少这么快就能松开鼠标
_SLICE_S = 0.02
#: 多击时两击之间的间隔（毫秒）：太紧有的程序只认成一次点击
_MULTI_CLICK_GAP_MS = 80
#: 键盘注入：每个键按住多久、相邻两次注入之间隔多久（毫秒）
_KEY_TAP_MS = 20
#: 修饰键的虚拟键码（左右不分：统一发通用码，目标程序两种都认）
_MOD_VKS: tuple[tuple[int, int], ...] = (
    (MOD_CTRL, 0x11), (MOD_ALT, 0x12), (MOD_SHIFT, 0x10), (MOD_WIN, 0x5B),
)


class _PynputMouse:
    """鼠标控制器的薄封装（只在执行线程里创建）。

    ★ 移动必须走 ``SendInput``（``core/win_input.make_sendinput_mouse``）：
    pynput 默认的 ``position`` setter 底层是 ``SetCursorPos``，不产生 pointer
    输入，Win11 记事本 / 资源管理器菜单的悬停会失效。按下、抬起、滚轮沿用
    pynput（内部同样走 SendInput）。
    """

    def __init__(self) -> None:
        from pynput import mouse
        from core import win_input

        self._mouse = mouse
        try:
            self._ctl = win_input.make_sendinput_mouse()
        except Exception:  # pragma: no cover - 极端环境下退回普通控制器
            self._ctl = mouse.Controller()

    def move(self, x: int, y: int) -> None:
        self._ctl.position = (int(x), int(y))

    def press(self, button: str) -> None:
        self._ctl.press(self._button(button))

    def release(self, button: str) -> None:
        self._ctl.release(self._button(button))

    def scroll(self, dx: int, dy: int) -> None:
        self._ctl.scroll(int(dx), int(dy))

    def _button(self, name: str) -> Any:
        return {
            "left": self._mouse.Button.left,
            "right": self._mouse.Button.right,
            "middle": self._mouse.Button.middle,
        }.get(str(name), self._mouse.Button.left)


class _WinKeyboard:
    """键盘注入（只在执行线程里创建）：按下 / 松开某个虚拟键。

    用 ``send_physical_key``：键码与扫描码都填准，最接近真键盘；事件带本程序
    的 ``INJECT_TAG``，键盘钩子据此把它们当「自己人」直接放行，不会再次触发
    映射或功能热键。
    """

    def press(self, vk: int) -> None:
        from core import win_input

        win_input.send_physical_key(int(vk), up=False)

    def release(self, vk: int) -> None:
        from core import win_input

        win_input.send_physical_key(int(vk), up=True)


class MappingRunner:
    """执行线程：从队列里取映射，换算坐标并注入。

    参数
    ----
    geometry:
        ``() -> Optional[(left, top, right, bottom)]``，返回目标窗口**当前**
        客户区的屏幕矩形。每次执行都重新取，窗口被拖动/缩放后不会点偏。
    mouse_factory:
        造鼠标控制器（默认 :class:`_PynputMouse`）；测试注入假对象。
    keyboard_factory:
        造键盘控制器（默认 :class:`_WinKeyboard`），需要 ``press(vk)`` /
        ``release(vk)`` 两个方法；测试注入假对象。
    guard:
        ``() -> 上下文管理器``，注入期间置位"自身事件"标志。
    on_fired:
        ``fn(KeyMapping)``：一条映射执行完（在工作线程里回调，只做转发）。
    on_error:
        ``fn(str)``：执行失败（目标窗口不见了等）。
    """

    def __init__(self,
                 geometry: Optional[Callable[[], Any]] = None,
                 mouse_factory: Optional[Callable[[], Any]] = None,
                 guard: Optional[Callable[[], Any]] = None,
                 on_fired: Optional[Callable[[KeyMapping], None]] = None,
                 on_error: Optional[Callable[[str], None]] = None,
                 keyboard_factory: Optional[Callable[[], Any]] = None) -> None:
        self._geometry = geometry
        self._mouse_factory = mouse_factory or _PynputMouse
        self._keyboard_factory = keyboard_factory or _WinKeyboard
        self._guard = guard or nullcontext
        self._on_fired = on_fired
        self._on_error = on_error

        self._queue: "queue.Queue[KeyMapping]" = queue.Queue(maxsize=QUEUE_MAX)
        self._thread: Optional[threading.Thread] = None
        self._stop = threading.Event()
        self._abort = threading.Event()
        self._mouse: Optional[Any] = None
        #: 当前真的按下过的鼠标键（abort 收尾时逐个松开）
        self._pressed: set[str] = set()
        #: 当前真的按下过的键盘键（按下的先后顺序；收尾时逆序松开）
        self._pressed_keys: list[int] = []
        self._keyboard: Optional[Any] = None
        self._lock = threading.RLock()
        #: 已执行条数 / 丢弃条数（自检与界面反馈）
        self.fired = 0
        self.dropped = 0

    # ------------------------------------------------------------------
    # 生命周期
    # ------------------------------------------------------------------
    @property
    def is_running(self) -> bool:
        return self._thread is not None and self._thread.is_alive()

    def start(self) -> None:
        if self.is_running:
            return
        self._stop.clear()
        self._abort.clear()
        self._thread = threading.Thread(target=self._run, daemon=True,
                                        name="MacroSmith-KeyMap")
        self._thread.start()

    def stop(self, timeout: float = 1.0) -> None:
        """停止执行线程，并确保松开所有按下的鼠标键。"""
        self._stop.set()
        thread = self._thread
        self._thread = None
        if thread is not None and thread.is_alive():
            thread.join(timeout=timeout)
        self.abort()
        self._release_all()
        self._release_all_keys()

    def abort(self) -> None:
        """取消当前动作并清空待执行队列（失焦 / 停止回放 / 关闭窗口时调用）。"""
        self._abort.set()
        dropped = 0
        while True:
            try:
                self._queue.get_nowait()
                dropped += 1
            except queue.Empty:
                break
        if dropped:
            self.dropped += dropped
        # 正在执行的动作由执行线程在下一个检查点（≤20ms）自己松开并收尾；
        # 这里**不要**跨线程去碰鼠标控制器，否则可能与执行线程的注入交错。

    def submit(self, mapping: KeyMapping) -> bool:
        """投递一条映射（钩子线程调用，绝不阻塞）。"""
        self._abort.clear()
        try:
            self._queue.put_nowait(mapping)
        except queue.Full:
            self.dropped += 1
            log.warning("映射队列已满，丢弃：%s", mapping.key)
            return False
        self.start()
        return True

    # ------------------------------------------------------------------
    # 执行线程
    # ------------------------------------------------------------------
    def _run(self) -> None:
        while not self._stop.is_set():
            try:
                mapping = self._queue.get(timeout=0.1)
            except queue.Empty:
                continue
            if self._stop.is_set():
                break
            try:
                self._execute(mapping)
            except Exception:  # pragma: no cover - 执行线程不能因一条映射退出
                log.exception("执行按键映射失败：%s", mapping.key)
                self._notify_error(f"映射「{mapping.display_key}」执行失败")
            finally:
                self._release_all()
                self._abort.clear()
        self._release_all()

    def _execute(self, mapping: KeyMapping) -> None:
        if self._abort.is_set():
            return
        rect = self._client_rect()
        if rect is None:
            self._notify_error(
                f"目标窗口不在了，映射「{mapping.display_key}」未执行")
            return
        left, top, right, bottom = rect
        width = max(1, right - left)
        height = max(1, bottom - top)
        x, y = mapping.start_point(width, height)
        start = (left + x, top + y)
        mouse = self._mouse_ctl()

        if mapping.kind == KIND_SCROLL:
            # 滚轮：amount 的符号定方向（正 = 向上 / 远离自己，负 = 向下）
            self._move(mouse, *start)
            with self._guard():
                mouse.scroll(0, int(mapping.amount))
        elif mapping.kind == KIND_DRAG:
            ex, ey = mapping.end_point(width, height)
            end = (left + ex, top + ey)
            self._drag(mouse, start, end, mapping.button, mapping.duration_ms)
        elif mapping.kind == KIND_HOLD:
            self._hold(mouse, start, mapping.button, mapping.duration_ms)
        elif mapping.kind in (KIND_KEY, KIND_COMBO):
            self._send_keys(mapping)
        else:  # KIND_CLICK：按 clicks 连按（1 单击 / 2 双击 / ≥3 多击）
            hold = max(_MIN_CLICK_HOLD_MS, min(200, mapping.duration_ms))
            for index in range(max(1, int(mapping.clicks))):
                if index and not self._pause(_MULTI_CLICK_GAP_MS / 1000.0):
                    break
                self._hold(mouse, start, mapping.button, hold)

        self.fired += 1
        if self._on_fired is not None:
            try:
                self._on_fired(mapping)
            except Exception:  # pragma: no cover - 回调异常不影响执行
                log.debug("映射完成回调异常", exc_info=True)

    # ------------------------------------------------------------------
    def _hold(self, mouse: Any, point: tuple[int, int], button: str,
              duration_ms: int) -> None:
        """移动 → 按下 → 等 → 松开；中途被 abort 也保证松开。"""
        self._move(mouse, *point)
        self._press(mouse, button)
        if duration_ms > 0:
            self._sleep(duration_ms / 1000.0)
        self._release(mouse, button)

    def _drag(self, mouse: Any, start: tuple[int, int],
              end: tuple[int, int], button: str, duration_ms: int) -> None:
        """按下 → 分帧移动 → 松开（分帧是为了让窗口跟得上拖动）。"""
        self._move(mouse, *start)
        self._press(mouse, button)
        duration_ms = max(1, int(duration_ms))
        steps = max(2, min(_MAX_DRAG_STEPS, duration_ms // _MIN_STEP_MS + 1))
        step_s = (duration_ms / 1000.0) / steps
        sx, sy = start
        ex, ey = end
        for index in range(1, steps + 1):
            if self._abort.is_set() or self._stop.is_set():
                break
            ratio = index / steps
            self._move(mouse, int(round(sx + (ex - sx) * ratio)),
                       int(round(sy + (ey - sy) * ratio)))
            self._sleep(step_s)
        self._release(mouse, button)

    def _send_keys(self, mapping: KeyMapping) -> None:
        """键盘按键 / 组合键：修饰键 → 主键 → 逆序松开。

        每一次注入都包在 ``_guard()`` 里（录制器把注入的键当自己人）；
        ``win_input`` 的事件还带 ``INJECT_TAG``，键盘钩子直接放行，
        所以注入的键不会被自己的钩子再当成用户输入触发一遍映射。
        中途被 abort / 抛异常时由 :meth:`_release_all_keys` 逆序松开。
        """
        if self._keyboard is None:
            self._keyboard = self._keyboard_factory()
        text = mapping.send_key if mapping.kind == KIND_KEY else mapping.combo
        mask, base = split_combo(text)
        try:
            from core.hotkey_manager import key_to_vk

            base_vk = key_to_vk(base)
        except Exception:  # pragma: no cover - 解析失败按无法注入处理
            base_vk = None
        if not isinstance(base_vk, int):
            raise ValueError(f"无法识别的按键：{base}")
        order = [vk for bit, vk in _MOD_VKS if int(mask) & bit] + [int(base_vk)]
        try:
            for vk in order:
                self._key_down(vk)
                self._sleep(_KEY_TAP_MS / 1000.0)
            self._sleep(_KEY_TAP_MS / 1000.0)
        finally:
            self._release_all_keys()

    def _key_down(self, vk: int) -> None:
        keyboard = self._keyboard
        vk = int(vk)
        with self._lock:
            self._pressed_keys.append(vk)
        try:
            with self._guard():
                keyboard.press(vk)
        except Exception:
            # 没注入出去的键不算「按下过」：收尾只松开真的按下去了的键，
            # 免得对一个没按下的键补一次多余的 key-up
            with self._lock:
                if vk in self._pressed_keys:
                    self._pressed_keys.remove(vk)
            raise

    def _release_all_keys(self) -> None:
        """逆序松开全部按下的键盘键（主键先松，修饰键后松）。"""
        with self._lock:
            pending = list(reversed(self._pressed_keys))
            self._pressed_keys = []
        keyboard = self._keyboard
        if keyboard is None:
            return
        for vk in pending:
            try:
                with self._guard():
                    keyboard.release(vk)
            except Exception:  # pragma: no cover - 松开失败不该中断收尾
                log.debug("收尾松开键盘键失败：vk=%s", vk, exc_info=True)

    # ------------------------------------------------------------------
    # 底层注入（每一步都包在"自身事件"守卫里）
    # ------------------------------------------------------------------
    def _move(self, mouse: Any, x: int, y: int) -> None:
        safe_x, safe_y, _changed = _clamp(x, y)
        with self._guard():
            mouse.move(safe_x, safe_y)

    def _press(self, mouse: Any, button: str) -> None:
        with self._lock:
            self._pressed.add(str(button))
        with self._guard():
            mouse.press(button)

    def _release(self, mouse: Any, button: str) -> None:
        with self._guard():
            try:
                mouse.release(button)
            except Exception:  # pragma: no cover - 松开失败不该中断收尾
                log.debug("松开鼠标键失败：%s", button, exc_info=True)
        with self._lock:
            self._pressed.discard(str(button))

    def _release_all(self) -> None:
        """松开所有按下的鼠标键（没有按下时什么都不做）。"""
        with self._lock:
            buttons = list(self._pressed)
        if not buttons:
            return
        mouse = self._mouse
        for button in buttons:
            try:
                if mouse is not None:
                    with self._guard():
                        mouse.release(button)
            except Exception:  # pragma: no cover
                log.debug("收尾松开鼠标键失败：%s", button, exc_info=True)
            with self._lock:
                self._pressed.discard(button)

    def _sleep(self, seconds: float) -> None:
        """可中断的睡眠：abort/stop 之后最多一个切片就返回。"""
        self._pause(seconds)

    def _pause(self, seconds: float) -> bool:
        """可中断的等待；返回 ``False`` 表示等待途中被 abort / stop 打断。"""
        if seconds <= 0:
            return not (self._abort.is_set() or self._stop.is_set())
        deadline = time.monotonic() + seconds
        while not (self._abort.is_set() or self._stop.is_set()):
            remain = deadline - time.monotonic()
            if remain <= 0:
                return True
            time.sleep(min(remain, _SLICE_S))
        return False

    # ------------------------------------------------------------------
    def _mouse_ctl(self) -> Any:
        if self._mouse is None:
            self._mouse = self._mouse_factory()
        return self._mouse

    def _client_rect(self) -> Optional[tuple[int, int, int, int]]:
        if self._geometry is None:
            return None
        try:
            rect = self._geometry()
        except Exception:  # pragma: no cover - 查询失败按"窗口不在了"处理
            log.debug("读取目标窗口客户区失败", exc_info=True)
            return None
        if not rect or len(rect) != 4:
            return None
        try:
            return tuple(int(v) for v in rect)  # type: ignore[return-value]
        except (TypeError, ValueError):
            return None

    def _notify_error(self, message: str) -> None:
        log.warning(message)
        if self._on_error is not None:
            try:
                self._on_error(message)
            except Exception:  # pragma: no cover
                log.debug("映射错误回调异常", exc_info=True)


def _clamp(x: int, y: int) -> tuple[int, int, bool]:
    """把坐标钳进虚拟桌面（多显示器、负坐标都走同一套逻辑）。"""
    try:
        from core.platform import get_backend

        return get_backend().screen.clamp(int(x), int(y))
    except Exception:  # pragma: no cover - 平台层不可用时原样返回
        return int(x), int(y), False


class KeyMapper:
    """把「按下的键」翻译成窗口内动作的服务。

    线程模型
    --------
    * :meth:`lookup` / :meth:`pressed` 在**钩子线程**里被调用（只查表、入队）；
    * :meth:`set_target` / :meth:`refresh_target` 在**主线程**里调用（会枚举窗口）；
    * 注入由 :class:`MappingRunner` 自己的线程完成。
    """

    def __init__(self, runner: Optional[MappingRunner] = None,
                 on_error: Optional[Callable[[str], None]] = None) -> None:
        self._lock = threading.RLock()
        self._map = KeyMap()
        self._enabled = False
        self._ref: Optional[ws.WindowRef] = None
        self._handle = 0
        self._pid = 0
        self._runner = runner or MappingRunner()
        self._on_error = on_error

    # ------------------------------------------------------------------
    # 属性
    # ------------------------------------------------------------------
    @property
    def runner(self) -> MappingRunner:
        return self._runner

    @property
    def key_map(self) -> KeyMap:
        with self._lock:
            return self._map

    @property
    def enabled(self) -> bool:
        return self._enabled

    @property
    def target(self) -> Optional[ws.WindowRef]:
        return self._ref

    @property
    def handle(self) -> int:
        with self._lock:
            return self._handle

    @property
    def bound(self) -> bool:
        return bool(self._ref)

    @property
    def ready(self) -> bool:
        """启用了、绑定了窗口、并且有可用映射。"""
        with self._lock:
            return bool(self._enabled and self._handle and len(self._map))

    # ------------------------------------------------------------------
    # 配置
    # ------------------------------------------------------------------
    def set_map(self, key_map: KeyMap) -> None:
        """换一份映射表并重建索引（主线程调用）。"""
        usable = key_map.rebuild()
        with self._lock:
            self._map = key_map
        log.info("按键映射已载入：%d 条（可生效 %d 条）", len(key_map), usable)

    def set_enabled(self, enabled: bool) -> None:
        self._enabled = bool(enabled)
        if not enabled:
            self.abort()
            return
        # 执行线程提前起好：钩子回调里只允许查表 + 入队，
        # 连"启动一个线程"这种几十微秒的事也挪到主线程来做。
        starter = getattr(self._runner, "start", None)
        if callable(starter):
            starter()

    def set_target(self, ref: Optional[ws.WindowRef]) -> bool:
        """绑定目标窗口并按落盘描述找回它；找不到返回 ``False``。"""
        with self._lock:
            self._ref = ref
            self._handle = 0
            self._pid = 0
        if ref is None:
            return False
        return self.refresh_target()

    def refresh_target(self) -> bool:
        """重新找回目标窗口（窗口重启后句柄会变）。"""
        ref = self._ref
        if ref is None:
            return False
        info = ws.resolve(ref)
        with self._lock:
            if info is None:
                self._handle = 0
                self._pid = 0
                return False
            if info.handle != self._handle:
                log.info("按键映射目标窗口：%s（句柄 %s）",
                         ref.display_name, info.handle)
            self._handle = int(info.handle)
            self._pid = int(info.pid)
        return True

    def clear(self) -> None:
        """解绑窗口、停用并清空映射。"""
        self.set_enabled(False)
        self.set_map(KeyMap())
        with self._lock:
            self._ref = None
            self._handle = 0
            self._pid = 0

    # ------------------------------------------------------------------
    # 钩子线程
    # ------------------------------------------------------------------
    def lookup(self, vk: int, mods: int) -> bool:
        """这个键该不该被吞掉（钩子线程，必须极快）。"""
        if not self._enabled:
            return False
        with self._lock:
            handle = self._handle
            pid = self._pid
            mapping = self._map.lookup(vk, mods) if self._map.indexed() else None
        if mapping is None or not handle:
            return False
        return self._foreground_ok(handle, pid)

    def pressed(self, vk: int, mods: int) -> None:
        """钩子线程：命中映射就投递给执行线程（不注入、不睡眠）。"""
        with self._lock:
            mapping = self._map.lookup(vk, mods)
            handle = self._handle
            pid = self._pid
        if mapping is None or not handle:
            return
        # 再确认一次前台：从 lookup 到这里的几微秒里用户可能已经切走了窗口，
        # 这时绝不能在新前台窗口上点一下。
        if not self._foreground_ok(handle, pid):
            return
        self._runner.submit(mapping)

    def _foreground_ok(self, handle: int, pid: int) -> bool:
        """目标窗口（或同进程的弹出窗口）现在是不是前台。"""
        try:
            fg = ws.foreground_window()
        except Exception:  # pragma: no cover
            return False
        if not fg:
            return False
        if fg == handle:
            return True
        # 右键菜单 / 下拉列表 / 对话框在系统里是独立顶层窗口，
        # 但它们属于同一个进程，映射此时仍然应该生效。
        return bool(pid) and ws.pid_of(fg) == pid

    # ------------------------------------------------------------------
    # 其它
    # ------------------------------------------------------------------
    def is_foreground(self) -> bool:
        """界面轮询用：目标窗口当前是否在前台。"""
        with self._lock:
            handle = self._handle
            pid = self._pid
        return bool(handle) and self._foreground_ok(handle, pid)

    def abort(self) -> None:
        """取消当前动作并释放鼠标（四条退出路径共用的唯一收尾）。"""
        self._runner.abort()

    def status_text(self) -> str:
        """状态栏/页面用的一句话现状说明。"""
        with self._lock:
            count = len(self._map)
            handle = self._handle
            ref = self._ref
        if ref is None:
            return "未绑定窗口"
        if not count:
            return "还没有映射"
        if not self._enabled:
            return "按键映射已关闭"
        if not handle:
            return "目标窗口不在"
        return f"{count} 条映射生效中" if self.is_foreground() else "目标不在前台，映射暂不生效"


__all__ = ["KeyMapper", "MappingRunner", "QUEUE_MAX", "_MULTI_CLICK_GAP_MS"]
