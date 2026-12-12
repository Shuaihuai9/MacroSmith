"""macOS 系统框架绑定（纯 ctypes，不依赖 pyobjc）。

为什么不用 pyobjc
-----------------
本项目新平台的后端只用到很少几个 C 函数（CGEvent 系列、Keychain、辅助功能
授权状态）。pyobjc 会带来一长串包依赖与打包体积，而 ctypes 直接 dlopen 系统
框架就能拿到同样的能力。代价是结构体与签名必须手写准确——本文件就是这些
声明的唯一来源，改之前请对着 Apple 头文件核对。

⚠️ 本模块的代码无法在 Windows 上运行验证（Windows 没有这些框架），
所有加载都放在 :func:`libs` 里延迟执行，因此**导入本模块**在任何平台都
安全；只有真正调用某个能力时才会碰框架。

内存约定：``CF*Create`` 出来的对象由调用方 :func:`cf_release`；本模块所有
函数返回的 ``CGEventRef`` 同样需要释放，调用方负责。
"""

from __future__ import annotations

import ctypes
import ctypes.util
from typing import Any, Optional

# ---------------------------------------------------------------------------
# 类型别名
# ---------------------------------------------------------------------------
CFTypeRef = ctypes.c_void_p
CFStringRef = ctypes.c_void_p
CFDataRef = ctypes.c_void_p
CFDictionaryRef = ctypes.c_void_p
CFArrayRef = ctypes.c_void_p
CFMachPortRef = ctypes.c_void_p
CFRunLoopRef = ctypes.c_void_p
CFRunLoopSourceRef = ctypes.c_void_p
CGEventRef = ctypes.c_void_p
CGEventSourceRef = ctypes.c_void_p
CGKeyCode = ctypes.c_uint16
CGEventTypeT = ctypes.c_uint32
CGEventFieldT = ctypes.c_uint32
CGEventMask = ctypes.c_uint64
CGEventTapLocationT = ctypes.c_uint32
CGEventTapPlacementT = ctypes.c_uint32
CGEventTapOptionsT = ctypes.c_uint32
CGEventTapProxy = ctypes.c_void_p
CGDirectDisplayID = ctypes.c_uint32
CGError = ctypes.c_int32
OSStatus = ctypes.c_int32
CFIndex = ctypes.c_long
CFTypeID = ctypes.c_ulong

#: ``kCFStringEncodingUTF8``
CF_STRING_ENCODING_UTF8 = 0x08000100


class CGPoint(ctypes.Structure):
    """``CGPoint``：屏幕坐标，原点在主屏左上角，单位是 point。"""

    _fields_ = [("x", ctypes.c_double), ("y", ctypes.c_double)]


class CGSize(ctypes.Structure):
    _fields_ = [("width", ctypes.c_double), ("height", ctypes.c_double)]


class CGRect(ctypes.Structure):
    _fields_ = [("origin", CGPoint), ("size", CGSize)]


# ---------------------------------------------------------------------------
# 常量（与 CGEventTypes.h / SecItem.h 一致）
# ---------------------------------------------------------------------------
#: 事件类型
EVENT_LEFT_MOUSE_DOWN = 1
EVENT_LEFT_MOUSE_UP = 2
EVENT_RIGHT_MOUSE_DOWN = 3
EVENT_RIGHT_MOUSE_UP = 4
EVENT_MOUSE_MOVED = 5
EVENT_LEFT_MOUSE_DRAGGED = 6
EVENT_RIGHT_MOUSE_DRAGGED = 7
EVENT_KEY_DOWN = 10
EVENT_KEY_UP = 11
EVENT_FLAGS_CHANGED = 12
EVENT_SCROLL_WHEEL = 22
EVENT_OTHER_MOUSE_DOWN = 25
EVENT_OTHER_MOUSE_UP = 26

#: 回调里可能收到的特殊类型：事件 tap 被系统临时关掉，必须自己重新打开
EVENT_TAP_DISABLED_TIMEOUT = 0xFFFFFFFE
EVENT_TAP_DISABLED_USER_INPUT = 0xFFFFFFFF

#: 事件字段
FIELD_MOUSE_CLICK_STATE = 1
FIELD_MOUSE_DELTA_X = 4
FIELD_MOUSE_DELTA_Y = 5
FIELD_KEY_AUTOREPEAT = 8
FIELD_KEY_KEYCODE = 9
FIELD_SCROLL_DELTA_AXIS1 = 11
FIELD_SCROLL_DELTA_AXIS2 = 12
FIELD_SOURCE_USER_DATA = 42

#: 修饰键标志位（CGEventFlags）
FLAG_SHIFT = 0x00020000
FLAG_CONTROL = 0x00040000
FLAG_ALTERNATE = 0x00080000
FLAG_COMMAND = 0x00100000

#: 鼠标按钮编号
BUTTON_LEFT = 0
BUTTON_RIGHT = 1
BUTTON_CENTER = 2

#: tap 位置 / 放置方式 / 选项
HID_EVENT_TAP = 0
HEAD_INSERT_EVENT_TAP = 0
TAP_OPTION_DEFAULT = 0          # 可修改、可吞掉事件
TAP_OPTION_LISTEN_ONLY = 1

#: KVCG 辅助功能授权
AX_TRUSTED_CHECK_PROMPT = 1

#: Keychain 返回码
ERR_SEC_SUCCESS = 0
ERR_SEC_ITEM_NOT_FOUND = -25300
ERR_SEC_DUPLICATE_ITEM = -25299

_FRAMEWORKS = {
    "cg": "/System/Library/Frameworks/CoreGraphics.framework/CoreGraphics",
    "cf": "/System/Library/Frameworks/CoreFoundation.framework/CoreFoundation",
    "as": "/System/Library/Frameworks/ApplicationServices.framework/ApplicationServices",
    "sec": "/System/Library/Frameworks/Security.framework/Security",
    "carbon": "/System/Library/Frameworks/Carbon.framework/Carbon",
}

#: tap 回调原型：``CGEventRef (*)(CGEventTapProxy, CGEventType, CGEventRef, void*)``
CGEventTapCallBack = ctypes.CFUNCTYPE(
    ctypes.c_void_p, ctypes.c_void_p, ctypes.c_uint32, ctypes.c_void_p,
    ctypes.c_void_p)

_libs: Optional[dict[str, Any]] = None


class _Libs(dict):
    """带属性访问的框架句柄包（``libs.cg`` 比 ``libs["cg"]`` 好读）。"""

    def __getattr__(self, name: str) -> Any:
        # ``as`` 是 Python 关键字，框架别名写成 ``as_``
        key = "as" if name == "as_" else name
        try:
            return self[key]
        except KeyError:  # pragma: no cover - 拼错名字时给个明确错误
            raise AttributeError(name) from None


def libs() -> _Libs:
    """加载并声明所有用到的框架（只做一次）。加载失败抛 ``OSError``。"""
    global _libs
    if _libs is not None:
        return _Libs(_libs)
    out: dict[str, Any] = {}
    for name, path in _FRAMEWORKS.items():
        out[name] = ctypes.CDLL(path)
    _declare(out)
    _libs = out
    return _Libs(out)


def _declare(fw: dict[str, Any]) -> None:
    """显式声明签名。

    ctypes 默认把指针当 ``c_int``，在 64 位下会截断——事件 tap 的回调参数、
    CF 对象指针都会因此崩掉，所以这里的每一条都不能省。
    """
    cg, cf, ap, sec = fw["cg"], fw["cf"], fw["as"], fw["sec"]
    carbon = fw["carbon"]

    # ---- CoreGraphics：事件 ----
    cg.CGEventCreateMouseEvent.argtypes = [
        ctypes.c_void_p, CGEventTypeT, CGPoint, ctypes.c_uint32]
    cg.CGEventCreateMouseEvent.restype = CGEventRef
    cg.CGEventCreateKeyboardEvent.argtypes = [
        ctypes.c_void_p, CGKeyCode, ctypes.c_bool]
    cg.CGEventCreateKeyboardEvent.restype = CGEventRef
    cg.CGEventCreate.argtypes = [ctypes.c_void_p]
    cg.CGEventCreate.restype = CGEventRef
    cg.CGEventGetLocation.argtypes = [CGEventRef]
    cg.CGEventGetLocation.restype = CGPoint
    cg.CGEventSetLocation.argtypes = [CGEventRef, CGPoint]
    cg.CGEventPost.argtypes = [CGEventTapLocationT, CGEventRef]
    cg.CGEventGetIntegerValueField.argtypes = [CGEventRef, CGEventFieldT]
    cg.CGEventGetIntegerValueField.restype = ctypes.c_int64
    cg.CGEventSetIntegerValueField.argtypes = [
        CGEventRef, CGEventFieldT, ctypes.c_int64]
    cg.CGEventGetFlags.argtypes = [CGEventRef]
    cg.CGEventGetFlags.restype = ctypes.c_uint64
    cg.CGEventSetFlags.argtypes = [CGEventRef, ctypes.c_uint64]
    cg.CGEventKeyboardSetUnicodeString.argtypes = [
        CGEventRef, ctypes.c_ulong, ctypes.POINTER(ctypes.c_uint16)]
    cg.CGWarpMouseCursorPosition.argtypes = [CGPoint]
    cg.CGWarpMouseCursorPosition.restype = CGError

    # ---- CoreGraphics：显示器 ----
    cg.CGGetActiveDisplayList.argtypes = [
        ctypes.c_uint32, ctypes.POINTER(CGDirectDisplayID),
        ctypes.POINTER(ctypes.c_uint32)]
    cg.CGGetActiveDisplayList.restype = CGError
    cg.CGDisplayBounds.argtypes = [CGDirectDisplayID]
    cg.CGDisplayBounds.restype = CGRect
    cg.CGMainDisplayID.argtypes = []
    cg.CGMainDisplayID.restype = CGDirectDisplayID

    # ---- CoreGraphics：事件 tap ----
    cg.CGEventTapCreate.argtypes = [
        CGEventTapLocationT, CGEventTapPlacementT, CGEventTapOptionsT,
        CGEventMask, CGEventTapCallBack, ctypes.c_void_p]
    cg.CGEventTapCreate.restype = CFMachPortRef
    cg.CGEventTapEnable.argtypes = [CFMachPortRef, ctypes.c_bool]

    # ---- CoreFoundation ----
    cf.CFRelease.argtypes = [ctypes.c_void_p]
    cf.CFStringCreateWithCString.argtypes = [
        ctypes.c_void_p, ctypes.c_char_p, ctypes.c_uint32]
    cf.CFStringCreateWithCString.restype = CFStringRef
    cf.CFDataCreate.argtypes = [ctypes.c_void_p, ctypes.c_char_p, CFIndex]
    cf.CFDataCreate.restype = CFDataRef
    cf.CFDataGetLength.argtypes = [CFDataRef]
    cf.CFDataGetLength.restype = CFIndex
    cf.CFDataGetBytePtr.argtypes = [CFDataRef]
    cf.CFDataGetBytePtr.restype = ctypes.POINTER(ctypes.c_ubyte)
    cf.CFDictionaryCreate.argtypes = [
        ctypes.c_void_p, ctypes.POINTER(ctypes.c_void_p),
        ctypes.POINTER(ctypes.c_void_p), CFIndex,
        ctypes.c_void_p, ctypes.c_void_p]
    cf.CFDictionaryCreate.restype = CFDictionaryRef
    cf.CFMachPortCreateRunLoopSource.argtypes = [
        ctypes.c_void_p, CFMachPortRef, CFIndex]
    cf.CFMachPortCreateRunLoopSource.restype = CFRunLoopSourceRef
    cf.CFRunLoopGetCurrent.argtypes = []
    cf.CFRunLoopGetCurrent.restype = CFRunLoopRef
    cf.CFRunLoopAddSource.argtypes = [
        CFRunLoopRef, CFRunLoopSourceRef, ctypes.c_void_p]
    cf.CFRunLoopRemoveSource.argtypes = [
        CFRunLoopRef, CFRunLoopSourceRef, ctypes.c_void_p]
    cf.CFRunLoopStop.argtypes = [CFRunLoopRef]
    cf.CFRunLoopRun.argtypes = []

    # ---- 权限 / 安全输入 ----
    ap.AXIsProcessTrusted.argtypes = []
    ap.AXIsProcessTrusted.restype = ctypes.c_bool
    ap.AXIsProcessTrustedWithOptions.argtypes = [CFDictionaryRef]
    ap.AXIsProcessTrustedWithOptions.restype = ctypes.c_bool
    try:                        # 10.15 起才有；老系统直接当作「未知 → 允许」
        cg.CGPreflightPostEventAccess.argtypes = []
        cg.CGPreflightPostEventAccess.restype = ctypes.c_bool
    except AttributeError:      # pragma: no cover - 老系统
        pass
    carbon.IsSecureEventInputEnabled.argtypes = []
    carbon.IsSecureEventInputEnabled.restype = ctypes.c_bool

    # ---- Security：Keychain ----
    sec.SecItemAdd.argtypes = [CFDictionaryRef, ctypes.POINTER(CFTypeRef)]
    sec.SecItemAdd.restype = OSStatus
    sec.SecItemCopyMatching.argtypes = [
        CFDictionaryRef, ctypes.POINTER(CFTypeRef)]
    sec.SecItemCopyMatching.restype = OSStatus
    sec.SecItemDelete.argtypes = [CFDictionaryRef]
    sec.SecItemDelete.restype = OSStatus
    sec.SecItemUpdate.argtypes = [CFDictionaryRef, CFDictionaryRef]
    sec.SecItemUpdate.restype = OSStatus


# ---------------------------------------------------------------------------
# 小工具
# ---------------------------------------------------------------------------
def cf_release(ref: Optional[int]) -> None:
    """释放一个 CF 对象（``None``/0 时什么也不做）。"""
    if ref:
        try:
            libs().cf.CFRelease(ref)
        except Exception:  # pragma: no cover - 释放失败不影响业务
            pass


def cf_string(text: str) -> CFStringRef:
    """``str`` -> ``CFStringRef``（调用方负责 :func:`cf_release`）。"""
    return libs().cf.CFStringCreateWithCString(
        None, text.encode("utf-8"), CF_STRING_ENCODING_UTF8)


def cf_data(raw: bytes) -> CFDataRef:
    """``bytes`` -> ``CFDataRef``（调用方负责释放）。"""
    return libs().cf.CFDataCreate(None, raw, len(raw))


def cf_dict(pairs: list[tuple[int, int]]) -> CFDictionaryRef:
    """按 ``[(key_ref, value_ref), ...]`` 造一个 ``CFDictionary``。

    Keychain 的入参是一堆 ``CFStringRef`` 常量组成的字典，用 ctypes 直接拼
    比引 pyobjc 简单得多。key/value 的所有权不转移，仍由调用方释放。
    """
    count = len(pairs)
    keys = (ctypes.c_void_p * count)(*[int(k) for k, _ in pairs])
    values = (ctypes.c_void_p * count)(*[int(v) for _, v in pairs])
    cf = libs().cf
    # 这两个是全局结构体（不是指针），要传它们的**地址**
    key_cb = ctypes.addressof(
        ctypes.c_char.in_dll(cf, "kCFTypeDictionaryKeyCallBacks"))
    value_cb = ctypes.addressof(
        ctypes.c_char.in_dll(cf, "kCFTypeDictionaryValueCallBacks"))
    return cf.CFDictionaryCreate(None, keys, values, count, key_cb, value_cb)


def cf_const(framework: str, name: str) -> int:
    """取框架导出的常量指针（``kSecClass`` 之类）。"""
    lib = getattr(libs(), framework)
    return ctypes.cast(ctypes.c_void_p.in_dll(lib, name),
                       ctypes.c_void_p).value


def cf_boolean(value: bool) -> int:
    """``bool`` -> ``kCFBooleanTrue/False``（常量，不需要释放）。"""
    name = "kCFBooleanTrue" if value else "kCFBooleanFalse"
    return cf_const("cf", name)
