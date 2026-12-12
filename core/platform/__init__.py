"""平台适配层（Phase 0：只有骨架，调用点尚未切换）。

用法
----
::

    from core.platform import get_backend

    backend = get_backend()
    if backend.caps.exclusive_hotkey:
        ...                      # 界面才允许勾选「独占热键」

约定
----
* 后端是**进程级单例**，第一次访问时才创建；测试可用
  :func:`set_backend` 换成假后端。
* 不支持的平台不装作能用：:func:`get_backend` 直接抛
  :class:`PlatformNotSupported`，消息里写明缺哪一端，避免回放到一半才失败。
* 本包**不允许**被 ``core/`` 以外的模块反向依赖——后端实现 import 的是
  ``core.win_input`` 等现有模块，不能出现「实现 import 平台层」的环路。

2026-12-12 新增。
"""

from __future__ import annotations

import os
import sys
from typing import Optional

from core.platform.base import (
    Audio,
    Backend,
    Capabilities,
    Clipboard,
    Hotkey,
    Injector,
    Keys,
    Screen,
    Secret,
    Shell,
)

__all__ = [
    "Audio",
    "Backend",
    "Capabilities",
    "Clipboard",
    "Hotkey",
    "Injector",
    "Keys",
    "PlatformNotSupported",
    "Screen",
    "Secret",
    "Shell",
    "get_backend",
    "get_caps",
    "set_backend",
]


class PlatformNotSupported(RuntimeError):
    """当前平台还没有可用后端（例如未实现的 macOS 分支）。"""


_BACKEND: Optional[Backend] = None


def _create_default() -> Backend:
    """按 ``os.name`` / ``sys.platform`` 选后端。"""
    if os.name == "nt":
        from core.platform.windows import create

        return create()
    if sys.platform == "darwin":
        from core.platform.macos import create

        return create()
    raise PlatformNotSupported(
        f"平台 {sys.platform!r} 暂无后端实现：Windows 与 macOS 后端已就位，"
        "Linux 尚未编写。"
    )


def get_backend() -> Backend:
    """取当前平台后端（进程级单例）。"""
    global _BACKEND
    if _BACKEND is None:
        _BACKEND = _create_default()
    return _BACKEND


def set_backend(backend: Optional[Backend]) -> None:
    """替换/清空后端（测试与未来的运行时切换用）。"""
    global _BACKEND
    _BACKEND = backend


def get_caps() -> Capabilities:
    """取当前平台能力表的快捷方式。"""
    return get_backend().caps
