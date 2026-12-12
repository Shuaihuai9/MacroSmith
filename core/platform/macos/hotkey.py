"""macOS 全局热键独占：``CGEventTap``。

与 Windows 低级键盘钩子的对照
-----------------------------
* 装在自己的线程里，线程里跑一个 ``CFRunLoop``（tap 的事件由 runloop 派发），
  不占用 Qt 主线程；
* 回调里返回 ``NULL`` 就是**把事件吃掉**（前台程序收不到），返回原事件则放行；
* **只放行本程序注入的事件**：注入时在 ``kCGEventSourceUserData`` 里写了
  :data:`core.platform.macos.inject.INJECT_TAG`，回调认这个标记——与 Windows
  那边靠 ``dwExtraInfo`` 认领的规则完全一致，否则回放会再次触发热键甚至递归；
* 需要「辅助功能」授权。没授权时 ``CGEventTapCreate`` 返回 ``NULL``，
  :meth:`start` 会带着可读的错误信息失败，不会静默装不上；
* 系统可能因为回调超时把 tap 关掉，回调里收到
  ``kCGEventTapDisabledByTimeout`` 就自己 ``CGEventTapEnable`` 重新打开。

⚠️ 与 Windows 的一个真实差异：前台开着**安全键盘输入**（密码框）时，系统
不会把按键送到 tap，热键在这类窗口里失效，这一点无法绕过（Windows 上同样
存在类似限制，只是表现不同）。能力表里 ``secure_input_detect`` 为 True，
界面据此可以提示用户。
"""

from __future__ import annotations

import logging
import threading
from typing import Callable, Optional

from core.platform.macos import keymap, quartz
from core.platform.macos.inject import INJECT_TAG

log = logging.getLogger(__name__)

#: 关注的事件：按下 / 抬起 / 修饰键变化
_EVENT_MASK = ((1 << quartz.EVENT_KEY_DOWN)
               | (1 << quartz.EVENT_KEY_UP)
               | (1 << quartz.EVENT_FLAGS_CHANGED))


class MacHotkey:
    """基于 ``CGEventTap`` 的全局热键监听（可独占）。"""

    def __init__(self, on_hotkey: Optional[Callable[[int], None]] = None,
                 should_block: Optional[Callable[[int], bool]] = None) -> None:
        self._on_hotkey = on_hotkey or (lambda vk: None)
        self._should_block = should_block or (lambda vk: False)

        self._thread: Optional[threading.Thread] = None
        self._ready = threading.Event()
        self._port = None
        self._source = None
        self._runloop = None
        #: CFUNCTYPE 回调必须持引用，否则会被 GC 回收导致崩溃
        self._callback_ref = None
        self._running = False
        self._last_error = ""
        self._blocked = 0
        #: 上一个事件是否被吞掉（决定长按重复事件怎么处理）
        self._last_blocked = False

    # ------------------------------------------------------------------
    # 状态
    # ------------------------------------------------------------------
    @property
    def is_running(self) -> bool:
        return self._running and self._port is not None

    @property
    def last_error(self) -> str:
        return self._last_error

    @property
    def blocked_count(self) -> int:
        return self._blocked

    # ------------------------------------------------------------------
    # 生命周期
    # ------------------------------------------------------------------
    def start(self, timeout: float = 2.0) -> bool:
        if self.is_running:
            return True
        if not trusted():
            self._last_error = (
                "需要在「系统设置 → 隐私与安全性 → 辅助功能」里勾选 MacroSmith")
            log.warning("热键独占启动失败：%s", self._last_error)
            return False
        self._ready.clear()
        self._thread = threading.Thread(target=self._run,
                                        name="MacroSmith-KeyTap", daemon=True)
        self._thread.start()
        if not self._ready.wait(timeout):
            self._last_error = self._last_error or "事件 tap 启动超时"
            return False
        return self._running

    def stop(self, timeout: float = 1.0) -> None:
        runloop, thread = self._runloop, self._thread
        self._running = False
        self._runloop = None
        if runloop:
            try:
                quartz.libs().cf.CFRunLoopStop(runloop)
            except Exception:  # pragma: no cover - 依赖系统框架
                log.debug("停止 runloop 失败", exc_info=True)
        if thread is not None and thread.is_alive():
            thread.join(timeout)
        self._thread = None

    def hook_alive(self) -> bool:
        """tap 是否仍然有效（授权被撤销后系统会把它摘掉）。"""
        return self.is_running and trusted()

    # ------------------------------------------------------------------
    # 线程主体
    # ------------------------------------------------------------------
    def _run(self) -> None:
        try:
            fw = quartz.libs()
            cg, cf = fw.cg, fw.cf
            self._callback_ref = quartz.CGEventTapCallBack(self._callback)
            port = cg.CGEventTapCreate(
                quartz.HID_EVENT_TAP,
                quartz.HEAD_INSERT_EVENT_TAP,
                quartz.TAP_OPTION_DEFAULT,
                _EVENT_MASK,
                self._callback_ref,
                None,
            )
            if not port:
                self._last_error = (
                    "事件 tap 创建失败：通常是未授予「辅助功能」权限")
                log.error("热键独占启动失败：%s", self._last_error)
                return
            self._port = port
            self._source = cf.CFMachPortCreateRunLoopSource(None, port, 0)
            self._runloop = cf.CFRunLoopGetCurrent()
            common_modes = quartz.cf_const("cf", "kCFRunLoopCommonModes")
            cf.CFRunLoopAddSource(self._runloop, self._source, common_modes)
            self._running = True
            self._ready.set()
            log.info("热键独占已启用（CGEventTap，命中热键不再传给前台程序）")
            cf.CFRunLoopRun()
        except Exception as exc:  # pragma: no cover - 依赖系统框架
            self._last_error = str(exc)
            log.exception("事件 tap 线程异常退出")
        finally:
            self._running = False
            self._ready.set()
            self._release()

    def _release(self) -> None:
        """释放 tap 与 runloop source。"""
        port, source = self._port, self._source
        self._port = None
        self._source = None
        try:
            if self._runloop and source:
                quartz.libs().cf.CFRunLoopRemoveSource(
                    self._runloop, source,
                    quartz.cf_const("cf", "kCFRunLoopCommonModes"))
        except Exception:  # pragma: no cover
            pass
        quartz.cf_release(source)
        quartz.cf_release(port)

    # ------------------------------------------------------------------
    # 回调
    # ------------------------------------------------------------------
    def _callback(self, proxy, event_type, event, user_info):
        """返回 ``None`` = 吃掉事件；返回 ``event`` = 原样放行。"""
        try:
            cg = quartz.libs().cg
            if event_type in (quartz.EVENT_TAP_DISABLED_TIMEOUT,
                              quartz.EVENT_TAP_DISABLED_USER_INPUT):
                # 回调超时被系统关掉了，自己重新打开（否则热键会永久失效）
                if self._port:
                    cg.CGEventTapEnable(self._port, True)
                log.warning("事件 tap 被系统临时关闭，已重新启用")
                return event
            # 自己注入的按键：放行，别让回放触发热键
            tag = cg.CGEventGetIntegerValueField(
                event, quartz.FIELD_SOURCE_USER_DATA)
            if tag == INJECT_TAG:
                return event
            if event_type not in (quartz.EVENT_KEY_DOWN,
                                  quartz.EVENT_FLAGS_CHANGED):
                return event
            autorepeat = cg.CGEventGetIntegerValueField(
                event, quartz.FIELD_KEY_AUTOREPEAT)
            if autorepeat:
                # 长按产生的重复事件不重复触发动作，但要跟着一起吞掉，
                # 否则前台程序会突然收到一串热键字符
                return None if self._last_blocked else event
            keycode = int(cg.CGEventGetIntegerValueField(
                event, quartz.FIELD_KEY_KEYCODE))
            vk = keymap.to_canonical(keycode)
            if vk is None:
                return event
            if self._should_block(vk):
                self._blocked += 1
                self._last_blocked = True
                try:
                    self._on_hotkey(vk)
                except Exception:  # pragma: no cover - 回调异常不能中断钩子链
                    log.exception("热键回调异常")
                return None
            self._last_blocked = False
        except Exception:  # pragma: no cover - 回调里绝不能抛
            log.debug("事件 tap 回调异常", exc_info=True)
        return event


def trusted() -> bool:
    """当前进程是否已获得「辅助功能」授权。"""
    try:
        return bool(quartz.libs().as_.AXIsProcessTrusted())
    except Exception:  # pragma: no cover - 依赖系统框架
        return False


def hook_supported() -> bool:
    """能否装独占热键（macOS 上等于「已授权」）。"""
    return trusted()


def protected_vks() -> frozenset[int]:
    """不允许被独占拦截的系统必留键（Command 与 Esc）。"""
    return frozenset({0x5B, 0x5C, 0x1B})
