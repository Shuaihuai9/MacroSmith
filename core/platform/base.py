"""跨平台能力接口（只定义契约，不含任何平台实现）。

为什么需要这一层
----------------
``core/`` 对 Qt 的依赖是零，但对 Win32 的依赖不少——输入注入（win_input）、
低级键盘钩子（hotkey_hook）、消息式输入（direct_input）、DPAPI 密码
（quick_input）、winsound（sound）、互斥体与 DPI（utils.win_utils）。
这些实现本身是对的，问题只在「散落在模块里、被 player 与界面直接 import」，
换平台时没有替换点。

本模块把它们收成六件东西：

* :class:`Capabilities` —— 后端能做什么，供界面灰显与提示（不做功能猜测，
  一律读这里的值）；
* :class:`Injector` / :class:`Screen` / :class:`Audio` / :class:`Secret` /
  :class:`Shell` —— 五个协议；
* :class:`Backend` —— 把五件套 + 热键工厂打包给调用方。

约定
----
* **所有方法都不抛异常**：失败返回 ``False`` / ``None`` / 原值。录制与回放
  的失败必须由调用方按返回值处理，不能让后端异常打断脚本——这与现有
  ``win_input.send_key`` 等函数的语义完全一致。
* 坐标单位由 :attr:`Capabilities.coord_unit` 说明（Windows 是像素，
  macOS 是 point）。**脚本坐标不跨平台通用**，见
  :attr:`Capabilities.script_coords_portable`。
* 这一层不缓存设备状态，也不做节流；节流属于 player。

2026-12-12 新增（Phase 0 骨架），此时尚未有任何调用点切换过来。
"""

from __future__ import annotations

from dataclasses import dataclass
from pathlib import Path
from typing import Any, Callable, Iterable, Optional, Protocol, Sequence


# ---------------------------------------------------------------------------
# 能力表
# ---------------------------------------------------------------------------
@dataclass(frozen=True)
class Capabilities:
    """当前平台的「能做什么」。

    界面上凡是需要灰显、加提示、换文案的地方，都应该读这里的字段，而不是
    在 ui 里写 ``if os.name == "nt"``——后者会让 mac 分支永远漏一处。
    """

    #: 后端名："windows" / "macos"
    name: str
    #: 屏幕坐标单位："px"（Windows）或 "pt"（macOS，Cocoa point）
    coord_unit: str
    #: 密码存储方式："dpapi" / "keychain" / "plain"（plain 表示只能存明文）
    secret_store: str
    #: 能否播提示音
    audio: bool
    #: 热键能否独占（吃掉按键，不再传给前台程序）
    exclusive_hotkey: bool
    #: 能否注入任意 Unicode 字符（中文、emoji）
    unicode_text: bool
    #: 能否检测「安全输入」状态（Windows 无对应物，macOS 有 Secure Input）
    secure_input_detect: bool
    #: 能否判断自身权限并在界面上给出「以管理员运行」一类提示
    elevation_check: bool
    #: 能否读取目标进程的完整性级别（UIPI 相关诊断）
    process_integrity: bool
    #: 是否有「消息式输入」通道（direct_input，直接往控件发 WM_CHAR）
    message_input: bool
    #: 快捷输入是否需要先补一次点击来抢焦点（CEF/Electron 登录框需要）
    click_first_for_focus: bool
    #: 是否支持多显示器（虚拟桌面为所有屏幕并集，原点可为负）
    multi_monitor: bool
    #: 是否有「窗口轮询录制」通道（腾讯系兼容，Windows 专有）
    poll_recording: bool
    #: 能否枚举窗口、查窗口信息、还原窗口几何（窗口限定录制/回放/按键映射的前提）
    window_scope: bool
    #: 能否判断指针是否落在某个窗口内（点击前的前置检查）
    cursor_in_window: bool
    #: 能否读写系统剪贴板
    clipboard: bool
    #: 脚本坐标能否跨平台复用。当前为 False：Windows 录的像素坐标拿到
    #: macOS 上会错位，回放时只能按目标屏幕钳制，这一点必须如实告诉用户。
    script_coords_portable: bool = False


# ---------------------------------------------------------------------------
# 协议
# ---------------------------------------------------------------------------
class Injector(Protocol):
    """输入注入：鼠标移动、点击、键盘、字符。

    ★ **键码契约**：这里所有 ``vk`` 参数都是 **Windows 虚拟键码**（脚本格式里
    的规范键码），不是本机原生键码。macOS 后端自己把它翻成 ``CGKeyCode``。
    这样脚本与快捷输入的字符表天然跨平台，录制端则由
    :class:`Keys` 把原生键码反向归一化。
    """

    def move(self, x: int, y: int) -> bool:
        """把指针移到屏幕坐标 (x, y)。"""

    def click(self, hold_ms: int = 10) -> bool:
        """在**当前指针位置**补一次左键单击（不移动指针）。"""

    def key(self, vk: int, up: bool = False) -> bool:
        """按下/抬起一个虚拟键，交给系统按当前布局翻译（会出字符消息）。"""

    def key_scancode(self, vk: int, up: bool = False) -> bool:
        """按物理扫描码下发，绕开布局翻译。"""

    def key_physical(self, vk: int, up: bool = False) -> bool:
        """只给扫描码、不带布局信息的「硬件式」按键。"""

    def char(self, ch: str, up: bool = False) -> bool:
        """注入单个 Unicode 字符（不经过键码映射）。"""

    def delivered(self, *, scancode: bool = False) -> bool:
        """探活：刚注入的键是否真的进了系统（被安全软件吞掉时为 False）。"""

    def mouse_controller(self) -> Any:
        """pynput 风格的鼠标控制器，``.position = (x, y)`` 可用。"""


class Screen(Protocol):
    """屏幕几何：虚拟桌面矩形、光标、窗口矩形。"""

    def virtual_rect(self) -> tuple[int, int, int, int]:
        """虚拟桌面 ``(left, top, width, height)``，多屏时为并集。"""

    def primary_size(self) -> tuple[int, int]:
        """主屏尺寸。"""

    def clamp(self, x: int, y: int) -> tuple[int, int, bool]:
        """把坐标钳制进虚拟桌面，返回 ``(x, y, changed)``。"""

    def cursor_pos(self) -> Optional[tuple[int, int]]:
        """当前光标坐标，取不到返回 ``None``。"""

    def window_rect(self, handle: int) -> Optional[tuple[int, int, int, int]]:
        """窗口矩形，取不到返回 ``None``。"""

    def cursor_in_window(self, handle: int) -> bool:
        """指针是否落在某个窗口内。"""


class Windows(Protocol):
    """窗口查询与几何还原（窗口限定录制 / 回放 / 按键映射的底座）。

    返回的窗口字典字段固定为：``handle``（句柄）、``pid``、``exe``（映像路径）、
    ``class_name``、``title``、``rect``（外框，屏幕物理像素）、``client_rect``
    （客户区，屏幕物理像素）、``maximized``、``dpi``。
    解析逻辑在 :mod:`core.window_scope`，这一层只负责"问系统要数据"。
    """

    def list_windows(self, exclude_pid: int = 0) -> Sequence[dict]:
        """枚举可见的顶层窗口。"""

    def info(self, handle: int) -> Optional[dict]:
        """单个窗口的快照；句柄失效返回 ``None``。"""

    def foreground(self) -> int:
        """当前前台窗口句柄；取不到返回 0。"""

    def window_at(self, x: int, y: int) -> int:
        """屏幕坐标处最上层窗口的根窗口；没有返回 0。"""

    def root(self, handle: int) -> int:
        """取顶层根窗口（弹出菜单、子控件都归到所属顶层窗口）。"""

    def pid(self, handle: int) -> int:
        """窗口所属进程号；取不到返回 0。"""

    def client_origin(self, handle: int) -> Sequence[int] | None:
        """客户区左上角的屏幕坐标，用于相对坐标换算；取不到返回 None。"""

    def set_rect(self, handle: int, rect: Sequence[int],
                 activate: bool = True) -> bool:
        """把窗口摆到指定外框矩形（会先取消最小化/最大化）。"""

    def activate(self, handle: int) -> bool:
        """把窗口切到前台；被前台锁挡住时返回 ``False``。"""

    def monitors(self) -> Sequence[dict]:
        """物理显示器列表，用于屏幕物理坐标与界面逻辑坐标之间的换算。"""


class Audio(Protocol):
    """状态提示音。"""

    def available(self) -> bool:
        """当前环境能不能发声。"""

    def play(self, cue: str) -> bool:
        """播放一个提示音，返回是否真的播了。"""

    def set_enabled(self, enabled: bool) -> None:
        """总开关（测试里统一关掉，免得跑测试满屋子响）。"""


class Secret(Protocol):
    """本地密码存储。"""

    def protect(self, text: object) -> str:
        """加密一段文本；后端不可用时返回明文（宁可少一层保护也不丢密码）。"""

    def unprotect(self, value: object) -> str:
        """解密；本来就是明文则原样返回，解不开返回空串。"""

    def is_protected(self, value: object) -> bool:
        """该配置值是否已是密文。"""

    def needs_upgrade(self, value: object) -> bool:
        """是否是需要重新加密的旧格式密文。"""


class Keys(Protocol):
    """键码规范化：脚本用 Windows VK 当规范键码，各平台自行换算。

    为什么要有它：pynput 在 macOS 上报的 ``key.vk`` 是 ``CGKeyCode``，
    与 Windows VK 完全不是一套数字。若录制端原样存进去，同一份脚本换平台
    回放就会敲出乱七八糟的键。所以录制时在边界上做一次归一化
    （原生 → 规范），回放时再做一次逆变换（规范 → 原生）。
    """

    def to_canonical(self, native_vk: int) -> Optional[int]:
        """本机原生键码 -> 规范 VK；映射不出来返回 ``None``（保持原样）。"""

    def to_native(self, canonical_vk: int) -> Optional[int]:
        """规范 VK -> 本机原生键码；未映射返回 ``None``。"""


class Clipboard(Protocol):
    """系统剪贴板（只读文本，供「{clipboard}」占位符使用）。"""

    def read_text(self) -> str:
        """读取剪贴板文本，没有文本或失败返回空串。"""


class Shell(Protocol):
    """进程外壳：单实例、数据目录、DPI、权限、前台窗口。"""

    def data_dir(self) -> Path:
        """用户数据目录（配置、日志、脚本的默认根）。"""

    def missing_permissions(self) -> Sequence[str]:
        """缺少哪些系统权限（Windows 恒为空：没有「需要授权」这一层）。"""

    def request_permissions(self) -> None:
        """请求权限（macOS 会弹系统自带提示；Windows 空实现）。"""

    def open_permission_settings(self) -> None:
        """打开系统设置里对应的授权页面（Windows 空实现）。"""

    def acquire_single_instance(self) -> bool:
        """拿到单实例锁返回 True；已有实例在跑返回 False。"""

    def release_single_instance(self) -> None:
        """释放单实例锁（退出时调用）。"""

    def enable_dpi_awareness(self) -> None:
        """开启进程 DPI 感知（无该概念的平台上为空实现）。"""

    def is_admin(self) -> bool:
        """当前进程是否有管理员/root 权限。"""

    def foreground_window_title(self) -> str:
        """前台窗口标题，取不到返回空串。"""


class Hotkey(Protocol):
    """全局热键监听（独占与否由后端能力决定）。"""

    def start(self, timeout: float = 2.0) -> bool:
        """开始监听，返回是否装好。"""

    def stop(self, timeout: float = 1.0) -> None:
        """停止监听。"""

    def is_running(self) -> bool:
        """当前是否在监听。"""

    def blocked_count(self) -> int:
        """已被吞掉的按键次数（用于自检与界面反馈）。"""

    def hook_alive(self) -> bool:
        """钩子是否仍然有效（系统可能因权限把它摘掉）。"""


# ---------------------------------------------------------------------------
# 打包
# ---------------------------------------------------------------------------
HotkeyFactory = Callable[..., Hotkey]


@dataclass(frozen=True)
class Backend:
    """一个平台的完整后端。"""

    caps: Capabilities
    injector: Injector
    screen: Screen
    windows: Windows
    audio: Audio
    secret: Secret
    shell: Shell
    keys: Keys
    clipboard: Clipboard
    #: 构造热键监听器：``factory(on_hotkey=fn, should_block=fn)``
    hotkey_factory: HotkeyFactory
    #: 当前平台是否支持全局热键（macOS 缺辅助功能授权时为 False）
    hotkey_supported: Callable[[], bool]
    #: 不允许被独占拦截的系统必留键（VK 集合；macOS 用不到时返回空集）
    protected_vks: Callable[[], Iterable[int]]
