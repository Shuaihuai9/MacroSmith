"""macOS 密码存储：Keychain（通用密码项）。

与 Windows 的 DPAPI 对比
------------------------
DPAPI 加密后**密文自己就在配置里**（``enc2:`` + base64）。Keychain 不是这样：
密钥由系统保管，配置里只能存一个**引用**。因此 macOS 上
:meth:`MacSecret.protect` 的返回不是密文，而是 ``kc1:<account>``，真正的
密码躺在用户的登录钥匙串里。

已知取舍
--------
* 每次保存都会新建一条 Keychain 项，旧项不会自动删除（配置里只留最新的
  引用）。单项只有几十字节，实际影响可以忽略；真要清理可以在
  「钥匙串访问」里按服务名 ``MacroSmith`` 搜。
* 拿不到 Keychain 时**退回明文**（与 Windows 上 DPAPI 不可用时的行为一致）：
  宁可少一层保护，也不能让用户存的密码变成乱码。
* 从 Windows 迁移过来的 ``enc1:`` / ``enc2:`` 密文在 macOS 上解不开，
  :meth:`unprotect` 返回空串并记日志——DPAPI 本来就是「同一台机器同一用户」
  才解得开的。
"""

from __future__ import annotations

import ctypes
import logging
import uuid
from typing import Optional

from core.platform.macos import quartz

log = logging.getLogger(__name__)

#: Keychain 服务名（在「钥匙串访问」里按它搜索）
SERVICE = "MacroSmith"
#: 配置里的引用前缀
REF_PREFIX = "kc1:"

#: 探测用的固定账号名（每次启动只更新这一条，不会越积越多）
_PROBE_ACCOUNT = "__probe__"


class MacSecret:
    """Keychain 实现。"""

    def __init__(self) -> None:
        self._available: Optional[bool] = None

    # ------------------------------------------------------------------
    # 可用性
    # ------------------------------------------------------------------
    def available(self) -> bool:
        """Keychain 是否真的能用（启动时用一次往返探测确认）。"""
        if self._available is None:
            self._available = True          # 先假设可用，避免 protect 递归探测
            try:
                self._available = self._probe()
            except Exception:  # pragma: no cover - 依赖系统框架
                log.warning("Keychain 不可用，密码将以明文保存", exc_info=True)
                self._available = False
        return self._available

    def _probe(self) -> bool:
        quartz.libs()                       # 框架加载失败会在这里抛
        ref = self.protect("probe")
        if not ref.startswith(REF_PREFIX):
            return False
        try:
            return self.unprotect(ref) == "probe"
        finally:
            self._delete(ref[len(REF_PREFIX):])

    # ------------------------------------------------------------------
    # 协议实现
    # ------------------------------------------------------------------
    def protect(self, text: object) -> str:
        raw = str(text or "")
        if not raw:
            return ""
        if not self.available():
            return raw
        account = uuid.uuid4().hex
        c = self._consts()
        service_ref = account_ref = data_ref = None
        query = None
        try:
            service_ref = quartz.cf_string(SERVICE)
            account_ref = quartz.cf_string(account)
            data_ref = quartz.cf_data(raw.encode("utf-8"))
            query = quartz.cf_dict([
                (c["class"], c["generic"]),
                (c["service"], service_ref),
                (c["account"], account_ref),
                (c["data"], data_ref),
                (c["accessible"], c["after_first"]),
            ])
            err = int(quartz.libs().sec.SecItemAdd(query, None))
            if err != 0:
                log.warning("SecItemAdd 失败（错误码 %s），改为明文保存", err)
                return raw
            return REF_PREFIX + account
        except Exception:  # pragma: no cover - 依赖系统框架
            log.warning("密码写入 Keychain 异常，改为明文保存", exc_info=True)
            return raw
        finally:
            quartz.cf_release(query)
            quartz.cf_release(service_ref)
            quartz.cf_release(account_ref)
            quartz.cf_release(data_ref)

    def unprotect(self, value: object) -> str:
        text = str(value or "")
        if not text:
            return ""
        if not text.startswith(REF_PREFIX):
            # 其它平台的密文（DPAPI）在 macOS 上解不开；明文原样返回
            if text.startswith(("enc1:", "enc2:")):
                log.warning("配置里是 Windows DPAPI 密文，macOS 上无法解密")
                return ""
            return text
        if not self.available():
            return ""
        account = text[len(REF_PREFIX):]
        c = self._consts()
        service_ref = account_ref = None
        query = None
        result = quartz.CFTypeRef()
        try:
            service_ref = quartz.cf_string(SERVICE)
            account_ref = quartz.cf_string(account)
            query = quartz.cf_dict([
                (c["class"], c["generic"]),
                (c["service"], service_ref),
                (c["account"], account_ref),
                (c["return_data"], quartz.cf_boolean(True)),
                (c["match_limit"], c["match_one"]),
            ])
            err = int(quartz.libs().sec.SecItemCopyMatching(
                query, ctypes.byref(result)))
            if err != 0 or not result.value:
                if err != quartz.ERR_SEC_ITEM_NOT_FOUND:
                    log.warning("读取 Keychain 失败（错误码 %s）", err)
                return ""
            cf = quartz.libs().cf
            length = int(cf.CFDataGetLength(result.value))
            pointer = cf.CFDataGetBytePtr(result.value)
            if length <= 0 or not pointer:
                return ""
            return ctypes.string_at(pointer, length).decode("utf-8", "replace")
        except Exception:  # pragma: no cover - 依赖系统框架
            log.warning("读取 Keychain 异常", exc_info=True)
            return ""
        finally:
            quartz.cf_release(query)
            quartz.cf_release(service_ref)
            quartz.cf_release(account_ref)
            quartz.cf_release(result)

    def is_protected(self, value: object) -> bool:
        return isinstance(value, str) and value.startswith(REF_PREFIX)

    def needs_upgrade(self, value: object) -> bool:
        """macOS 没有旧格式需要升级。"""
        return False

    # ------------------------------------------------------------------
    # 内部
    # ------------------------------------------------------------------
    def _consts(self) -> dict[str, int]:
        """Keychain 用到的 CFString 常量（每次读框架符号，开销可忽略）。"""
        return {
            "class": quartz.cf_const("sec", "kSecClass"),
            "generic": quartz.cf_const("sec", "kSecClassGenericPassword"),
            "service": quartz.cf_const("sec", "kSecAttrService"),
            "account": quartz.cf_const("sec", "kSecAttrAccount"),
            "data": quartz.cf_const("sec", "kSecValueData"),
            "return_data": quartz.cf_const("sec", "kSecReturnData"),
            "match_limit": quartz.cf_const("sec", "kSecMatchLimit"),
            "match_one": quartz.cf_const("sec", "kSecMatchLimitOne"),
            "accessible": quartz.cf_const("sec", "kSecAttrAccessible"),
            "after_first": quartz.cf_const(
                "sec", "kSecAttrAccessibleAfterFirstUnlock"),
        }

    def _delete(self, account: str) -> None:
        """删除一条 Keychain 项（探测项与失败回滚用）。"""
        c = self._consts()
        service_ref = account_ref = None
        query = None
        try:
            service_ref = quartz.cf_string(SERVICE)
            account_ref = quartz.cf_string(account)
            query = quartz.cf_dict([
                (c["class"], c["generic"]),
                (c["service"], service_ref),
                (c["account"], account_ref),
            ])
            quartz.libs().sec.SecItemDelete(query)
        except Exception:  # pragma: no cover - 依赖系统框架
            log.debug("删除 Keychain 项失败", exc_info=True)
        finally:
            quartz.cf_release(query)
            quartz.cf_release(service_ref)
            quartz.cf_release(account_ref)
