"""macOS 虚拟键码（``CGKeyCode``）与 Windows 虚拟键码（VK）互转。

为什么需要一张表
----------------
脚本格式（``FORMAT_VERSION = 1``）里的按键记成 ``vk:65`` 这种**Windows VK**，
快捷输入的字符表（:func:`core.quick_input.char_to_stroke`）也是按 Windows VK
写的。而 macOS 的 ``CGKeyCode`` 是另一套完全不同的数字（A 是 0，S 是 1……），
且与键盘布局有关。

所以约定：**Windows VK 是「规范键码」**，录制时把原生键码归一化成 VK 存盘
（:meth:`core.platform.macos.keys.MacKeys.to_canonical`），回放与注入时再
翻回原生键码。这样同一份脚本在两台机器上敲的是同一个键。

表只覆盖标准 ANSI 布局。非美式布局（如法式 AZERTY）上「同一个物理键」
对应不同字符，这一点无法在键码层解决，属于已知限制。
"""

from __future__ import annotations

from typing import Optional

#: ``CGKeyCode`` -> Windows VK
KEYCODE_TO_VK: dict[int, int] = {
    # 字母区
    0: 0x41, 1: 0x53, 2: 0x44, 3: 0x46, 4: 0x48, 5: 0x47, 6: 0x5A,
    7: 0x58, 8: 0x43, 9: 0x56, 11: 0x42, 12: 0x51, 13: 0x57, 14: 0x45,
    15: 0x52, 16: 0x59, 17: 0x54, 31: 0x4F, 32: 0x55, 34: 0x49,
    35: 0x50, 37: 0x4C, 38: 0x4A, 40: 0x4B, 45: 0x4E, 46: 0x4D,
    # 数字与符号行
    18: 0x31, 19: 0x32, 20: 0x33, 21: 0x34, 22: 0x36, 23: 0x35,
    24: 0xBB, 25: 0x39, 26: 0x37, 27: 0xBD, 28: 0x38, 29: 0x30,
    30: 0xDD, 33: 0xDB, 39: 0xDE, 41: 0xBA, 42: 0xDC, 43: 0xBC,
    44: 0xBF, 47: 0xBE, 50: 0xC0,
    # 控制键
    36: 0x0D, 48: 0x09, 49: 0x20, 51: 0x08, 53: 0x1B, 57: 0x14,
    # 修饰键（左右各一，Windows 也区分左右）
    54: 0x5C, 55: 0x5B, 56: 0xA0, 58: 0xA4, 59: 0xA2,
    60: 0xA1, 61: 0xA5, 62: 0xA3,
    # 小键盘
    65: 0x6E, 67: 0x6A, 69: 0x6B, 71: 0x0C, 75: 0x6F, 76: 0x0D,
    78: 0x6D, 82: 0x60, 83: 0x61, 84: 0x62, 85: 0x63, 86: 0x64,
    87: 0x65, 88: 0x66, 89: 0x67, 91: 0x68, 92: 0x69,
    # 功能键（F16..F19 落在 VK 0x7F..0x82）
    122: 0x70, 120: 0x71, 99: 0x72, 118: 0x73, 96: 0x74, 97: 0x75,
    98: 0x76, 100: 0x77, 101: 0x78, 109: 0x79, 103: 0x7A, 111: 0x7B,
    105: 0x7C, 107: 0x7D, 113: 0x7E, 106: 0x7F,
    64: 0x80, 79: 0x81, 80: 0x82,
    # 编辑区
    114: 0x2D, 115: 0x24, 116: 0x21, 117: 0x2E, 119: 0x23,
    121: 0x22, 123: 0x25, 124: 0x27, 125: 0x28, 126: 0x26,
}

#: Windows VK -> ``CGKeyCode``（由上面反推，冲突时按下列优先级取一个）
_VK_PRIORITY: tuple[int, ...] = (
    36,          # 主 Enter 优先于小键盘 Enter
    49, 48, 51, 53, 57,
)


def _build_reverse() -> dict[int, int]:
    reverse: dict[int, int] = {}
    for keycode in _VK_PRIORITY:
        vk = KEYCODE_TO_VK.get(keycode)
        if vk is not None:
            reverse.setdefault(vk, keycode)
    for keycode, vk in KEYCODE_TO_VK.items():
        reverse.setdefault(vk, keycode)
    return reverse


VK_TO_KEYCODE: dict[int, int] = _build_reverse()

#: 修饰键的规范 VK（注入组合键时用来判断要不要补修饰位）
MODIFIER_VKS = frozenset({
    0x10, 0x11, 0x12,                   # Shift / Ctrl / Alt（通用）
    0xA0, 0xA1, 0xA2, 0xA3, 0xA4, 0xA5,  # 左右分体
    0x5B, 0x5C,                          # Win/Command
})


def to_canonical(native_vk: Optional[int]) -> Optional[int]:
    """``CGKeyCode`` -> Windows VK；不在表里返回 ``None``。"""
    if not isinstance(native_vk, int):
        return None
    return KEYCODE_TO_VK.get(int(native_vk))


def to_native(canonical_vk: Optional[int]) -> Optional[int]:
    """Windows VK -> ``CGKeyCode``；不在表里返回 ``None``。"""
    if not isinstance(canonical_vk, int):
        return None
    vk = int(canonical_vk)
    keycode = VK_TO_KEYCODE.get(vk)
    if keycode is not None:
        return keycode
    # 通用修饰键（0x10..0x12）退化成左侧分体键
    generic = {0x10: 0xA0, 0x11: 0xA2, 0x12: 0xA4}.get(vk)
    if generic is not None:
        return VK_TO_KEYCODE.get(generic)
    return None


def is_modifier(canonical_vk: Optional[int]) -> bool:
    """该规范 VK 是否是修饰键。"""
    return isinstance(canonical_vk, int) and int(canonical_vk) in MODIFIER_VKS
