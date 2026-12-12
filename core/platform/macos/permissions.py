"""macOS 权限检测与引导（辅助功能 / 安全键盘输入）。

为什么需要专门的引导
--------------------
macOS 不会因为「程序想注入事件」就自动授权：没有「辅助功能」权限时，
``CGEventPost`` 与 ``CGEventTapCreate`` 会**静默失效或直接返回空**，用户看到
的现象就是「回放没反应、热键不响应」，日志里也只有一条失败。所以启动时
必须主动检测，把用户领到系统设置里那一个开关上。

三个入口
--------
* :func:`trusted` —— 是否已授权（热键与注入的前提）；
* :func:`request_prompt` —— 弹系统自带的授权提示（只会弹一次，之后要用户
  自己去系统设置里点）；
* :func:`open_settings` —— 直接打开「隐私与安全性 → 辅助功能」页面。

另外 :func:`secure_input` 不是权限，而是「当前前台是否开着安全键盘输入」
（密码框）。它开着的时候任何模拟输入都进不去，界面可以据此给出更准确的
失败原因，而不是让用户以为是授权没给。
"""

from __future__ import annotations

import logging
import subprocess

from core.platform.macos import quartz

log = logging.getLogger(__name__)

#: 「隐私与安全性 → 辅助功能」的 deep link（macOS 13+ 与 12 都认这个）
_SETTINGS_URL = (
    "x-apple.systempreferences:com.apple.preference.security"
    "?Privacy_Accessibility")
#: macOS 13 起的新面板标识（旧系统会忽略，不影响）
_SETTINGS_URL_VENTURA = (
    "x-apple.systempreferences:com.apple.settings.PrivacySecurity.extension"
    "?Privacy_Accessibility")


def trusted() -> bool:
    """是否已获得「辅助功能」授权。"""
    try:
        return bool(quartz.libs().as_.AXIsProcessTrusted())
    except Exception:  # pragma: no cover - 依赖系统框架
        log.debug("读取辅助功能授权状态失败", exc_info=True)
        return False


def post_event_access() -> bool:
    """能否向系统投递事件（10.15 起有独立的预检接口）。"""
    try:
        cg = quartz.libs().cg
        preflight = getattr(cg, "CGPreflightPostEventAccess", None)
        if preflight is None:  # pragma: no cover - 老系统没有这个导出
            return trusted()
        return bool(preflight())
    except Exception:  # pragma: no cover - 依赖系统框架
        return False


def secure_input() -> bool:
    """前台是否开着「安全键盘输入」（密码框）。"""
    try:
        return bool(quartz.libs().carbon.IsSecureEventInputEnabled())
    except Exception:  # pragma: no cover - 依赖系统框架
        return False


def request_prompt() -> None:
    """弹系统自带的授权提示（带「打开系统设置」按钮）。

    系统对同一个程序只会弹一次；用户点过「拒绝」之后就只能由
    :func:`open_settings` 把他领过去手动勾选。
    """
    try:
        fw = quartz.libs()
        key = quartz.cf_const("as", "kAXTrustedCheckOptionPrompt")
        query = quartz.cf_dict([(key, quartz.cf_boolean(True))])
        try:
            fw.as_.AXIsProcessTrustedWithOptions(query)
        finally:
            quartz.cf_release(query)
        log.info("已请求辅助功能授权（系统提示）")
    except Exception:  # pragma: no cover - 依赖系统框架
        log.debug("请求辅助功能授权失败", exc_info=True)


def open_settings() -> None:
    """打开「系统设置 → 隐私与安全性 → 辅助功能」。"""
    for url in (_SETTINGS_URL, _SETTINGS_URL_VENTURA):
        try:
            subprocess.Popen(
                ["/usr/bin/open", url],
                stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
                start_new_session=True,
            )
            log.info("已打开系统设置的辅助功能页面")
            return
        except Exception:  # pragma: no cover - 极端环境
            log.debug("打开系统设置失败：%s", url, exc_info=True)
    log.warning("无法自动打开系统设置，请手动前往「隐私与安全性 → 辅助功能」")


def missing() -> tuple[str, ...]:
    """缺少哪些权限（给界面直接显示的短名）。"""
    return () if trusted() else ("辅助功能",)
