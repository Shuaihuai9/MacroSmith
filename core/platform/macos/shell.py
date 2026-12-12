"""macOS 进程外壳：单实例、数据目录、权限与前台窗口。

三处与 Windows 的差异
---------------------
* **单实例**：没有命名互斥体，用 ``flock`` 锁一个锁文件实现（进程退出或崩溃
  时内核自动释放，不需要清理残留文件）。
* **数据目录**：``~/Library/Application Support/MacroSmith``，
  而不是 ``%APPDATA%``。
* **提权**：macOS 没有 UIPI 那一套，本程序也不需要 root；``is_admin`` 只用于
  日志与「辅助功能授权」提示，能力表里 ``elevation_check`` 已置 False，
  界面不会再显示「以管理员身份运行」这类只对 Windows 有意义的文案。
"""

from __future__ import annotations

import logging
import os
from pathlib import Path

log = logging.getLogger(__name__)

APP_NAME = "MacroSmith"
_LOCK_NAME = ".instance.lock"
_LOCK_HANDLE = None


class MacShell:
    """单实例 / 数据目录 / 权限。"""

    def acquire_single_instance(self) -> bool:
        """锁住数据目录里的锁文件；已被别的实例锁住时返回 False。"""
        global _LOCK_HANDLE
        try:
            import fcntl
        except ImportError:  # pragma: no cover - macOS 一定有 fcntl
            return True
        try:
            folder = self.data_dir()
            folder.mkdir(parents=True, exist_ok=True)
            handle = open(folder / _LOCK_NAME, "a+")
            try:
                fcntl.flock(handle.fileno(), fcntl.LOCK_EX | fcntl.LOCK_NB)
            except OSError:
                handle.close()
                return False
            _LOCK_HANDLE = handle
            return True
        except Exception:  # pragma: no cover - 极端环境（只读目录等）
            log.debug("单实例锁获取失败，按普通启动继续", exc_info=True)
            return True

    def release_single_instance(self) -> None:
        global _LOCK_HANDLE
        handle = _LOCK_HANDLE
        _LOCK_HANDLE = None
        if handle is None:
            return
        try:
            import fcntl

            fcntl.flock(handle.fileno(), fcntl.LOCK_UN)
        except Exception:  # pragma: no cover
            pass
        try:
            handle.close()
        except Exception:  # pragma: no cover
            pass

    def data_dir(self) -> Path:
        """``~/Library/Application Support/MacroSmith``。"""
        return Path.home() / "Library" / "Application Support" / APP_NAME

    def enable_dpi_awareness(self) -> None:
        """macOS 是逻辑分辨率体系，没有「DPI 感知」开关，空实现。"""
        return None

    def missing_permissions(self) -> tuple[str, ...]:
        """缺少哪些系统权限（没有「辅助功能」授权时返回 ``("辅助功能",)``）。"""
        from core.platform.macos import permissions

        return permissions.missing()

    def request_permissions(self) -> None:
        """弹系统自带的授权提示（用户点过拒绝后就不再弹了）。"""
        from core.platform.macos import permissions

        permissions.request_prompt()

    def open_permission_settings(self) -> None:
        """打开「系统设置 → 隐私与安全性 → 辅助功能」。"""
        from core.platform.macos import permissions

        permissions.open_settings()

    def is_admin(self) -> bool:
        """当前进程是否以 root 运行（本程序不需要，仅用于日志）。"""
        try:
            return os.geteuid() == 0
        except AttributeError:  # pragma: no cover - 非 POSIX
            return False

    def foreground_window_title(self) -> str:
        """前台窗口标题：需要脚本调用 System Events，成本高且无关键用途。

        录制时不用它（录制器自己拿事件），只有诊断日志会问一句，返回空串
        比为了一个日志字段去拉 osascript 更划算。
        """
        return ""
