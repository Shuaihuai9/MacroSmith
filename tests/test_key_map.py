"""按键映射（第三阶段）：数据模型、文件读写、前台判定、执行线程与钩子分发。

这里全部是可脱离真实桌面的单元测试：
* 映射表与坐标换算是纯函数；
* 执行线程用假鼠标对象；
* 前台判定打桩 :mod:`core.window_scope` 的两个查询函数；
* 钩子分发直接构造 ``KBDLLHOOKSTRUCT`` 调 ``_hook_proc``（与 test_core 同一手法）。

真机上"窗口在前台时按映射键，窗口收不到那个键"属于肉眼验收项，不在本文件。
"""

from __future__ import annotations

import ctypes
import threading
import time
from pathlib import Path

import pytest

from core import key_map as km
from core.hotkey_manager import HotkeyManager
from core.key_mapper import KeyMapper, MappingRunner
from core import window_scope as ws


def _ref(coord_space: str = ws.COORD_SPACE_CLIENT) -> ws.WindowRef:
    return ws.WindowRef(exe=r"C:\Apps\Game\game.exe", class_name="GameWindow",
                        title="游戏", coord_space=coord_space)


# ---------------------------------------------------------------------------
# 组合键
# ---------------------------------------------------------------------------
class TestCombo:
    def test_normalize_fixes_order_and_spaces(self):
        assert km.normalize_combo("Shift + Ctrl + J") == "ctrl+shift+j"
        assert km.normalize_combo("Ctrl+Shift+J") == km.normalize_combo("shift+ctrl+j")
        assert km.normalize_combo("  j ") == "j"

    def test_aliases(self):
        assert km.normalize_combo("Control+A") == "ctrl+a"
        assert km.normalize_combo("Cmd+A") == "win+a"
        assert km.normalize_combo("Win+A") == "win+a"

    def test_split_returns_mask_and_base(self):
        mask, base = km.split_combo("ctrl+alt+f9")
        assert base == "f9"
        assert mask == km.MOD_CTRL | km.MOD_ALT

    def test_base_token_normalized(self):
        # PageDown 的几种写法都归一化成同一个 token（复用热键别名表）
        assert km.split_combo("PgDn")[1] == "page_down"
        assert km.split_combo("pagedown")[1] == "page_down"

    def test_display(self):
        assert km.combo_display("ctrl+shift+j") == "Ctrl + Shift + J"

    def test_empty(self):
        assert km.normalize_combo("") == ""
        assert km.split_combo(None) == (0, "")


# ---------------------------------------------------------------------------
# 单条映射
# ---------------------------------------------------------------------------
class TestKeyMapping:
    def test_valid_click(self):
        item = km.KeyMapping(key="ctrl+j", kind=km.KIND_CLICK)
        assert item.validate() == ""
        assert item.mask == km.MOD_CTRL
        assert item.base == "j"

    def test_empty_key_rejected(self):
        assert "触发键" in km.KeyMapping(key="").validate()

    def test_modifier_only_rejected(self):
        error = km.KeyMapping(key="ctrl").validate()
        assert "修饰键" in error

    def test_win_key_rejected(self):
        for key in ("win", "cmd"):
            assert km.KeyMapping(key=key).validate(), key

    def test_escape_is_allowed(self):
        """2026-12-17：Esc 可以作为映射键（钩子只放给映射吞，热键仍碰不到）。"""
        assert km.KeyMapping(key="escape").validate() == ""
        assert km.KeyMapping(key="esc").base == "escape"

    def test_unknown_kind_rejected(self):
        assert km.KeyMapping(key="j", kind="teleport").validate()

    def test_ratio_out_of_range(self):
        assert km.KeyMapping(key="j", x=1.5).validate()
        assert km.KeyMapping(key="j", y=-0.1).validate()

    def test_duration_range(self):
        assert km.KeyMapping(key="j", duration_ms=1).validate()
        assert km.KeyMapping(key="j", duration_ms=99999).validate()

    def test_scroll_amount_zero_rejected(self):
        assert km.KeyMapping(key="j", kind=km.KIND_SCROLL, amount=0).validate()
        assert km.KeyMapping(key="j", kind=km.KIND_SCROLL, amount=3).validate() == ""

    # -- 坐标换算 -------------------------------------------------------
    def test_start_point_is_ratio_of_client(self):
        item = km.KeyMapping(key="j", x=0.5, y=0.25)
        assert item.start_point(1000, 800) == (500, 200)

    def test_nudge_applied_and_clamped(self):
        item = km.KeyMapping(key="j", x=0.5, y=0.5, dx=30, dy=-40)
        assert item.start_point(1000, 800) == (530, 360)
        far = km.KeyMapping(key="j", x=0.0, y=1.0, dx=-500, dy=500)
        assert far.start_point(1000, 800) == (0, 799)

    def test_end_point(self):
        item = km.KeyMapping(key="j", kind=km.KIND_DRAG, x2=1.0, y2=0.0)
        assert item.end_point(100, 50) == (99, 0)

    def test_ratio_from_screen(self):
        rect = (100, 50, 300, 250)
        assert km.ratio_from_screen((150, 100), rect) == {"x": 0.25, "y": 0.25}
        assert km.ratio_from_screen((50, 100), rect) is None   # 窗口外
        assert km.ratio_from_screen((150, 100), (0, 0, 0, 0)) is None

    # -- 序列化 ---------------------------------------------------------
    def test_round_trip(self):
        item = km.KeyMapping(key="Shift+K", kind=km.KIND_DRAG, x=0.1, y=0.2,
                             x2=0.8, y2=0.9, button="right", duration_ms=420,
                             note="拖技能")
        data = item.to_dict()
        assert data["key"] == "shift+k"
        again = km.KeyMapping.from_dict(data)
        assert again is not None
        assert again.to_dict() == data

    def test_from_dict_tolerates_garbage(self):
        item = km.KeyMapping.from_dict({
            "key": "ctrl+J", "kind": "nope", "x": "abc", "duration_ms": -5,
            "button": "wheel", "amount": 0,
        })
        assert item is not None
        assert item.kind == km.KIND_CLICK
        assert item.x == 0.5
        assert item.button == "left"
        assert item.amount == 1
        assert km.KeyMapping.from_dict({"kind": "click"}) is None

    def test_describe_mentions_kind_and_position(self):
        text = km.KeyMapping(key="j", kind=km.KIND_CLICK, x=0.5, y=0.5).describe()
        assert "单击" in text and "50%" in text


# ---------------------------------------------------------------------------
# 映射表
# ---------------------------------------------------------------------------
class TestKeyMap:
    def test_put_replaces_same_combo(self):
        table = km.KeyMap()
        table.put(km.KeyMapping(key="Ctrl+J", kind=km.KIND_CLICK))
        table.put(km.KeyMapping(key="ctrl+j", kind=km.KIND_HOLD))
        assert len(table) == 1
        assert table.get("ctrl+j").kind == km.KIND_HOLD

    def test_remove(self):
        table = km.KeyMap([km.KeyMapping(key="j")])
        assert table.remove("J") is True
        assert table.remove("j") is False
        assert len(table) == 0

    def test_lookup_needs_matching_modifiers(self):
        table = km.KeyMap([km.KeyMapping(key="ctrl+j"),
                           km.KeyMapping(key="j", kind=km.KIND_HOLD)])
        assert table.rebuild() == 2
        assert table.lookup(0x4A, km.MOD_CTRL).kind == km.KIND_CLICK
        assert table.lookup(0x4A, 0).kind == km.KIND_HOLD
        assert table.lookup(0x4A, km.MOD_ALT) is None

    def test_lookup_without_rebuild_is_none(self):
        table = km.KeyMap([km.KeyMapping(key="j")])
        assert table.lookup(0x4A, 0) is None

    def test_rebuild_skips_invalid_and_protected(self):
        table = km.KeyMap([km.KeyMapping(key="j"),
                           km.KeyMapping(key="win"),
                           km.KeyMapping(key="ctrl")])
        assert table.rebuild() == 1

    def test_from_list_drops_invalid(self):
        table = km.KeyMap.from_list([
            {"key": "j", "kind": "click"},
            {"key": "win", "kind": "click"},
            {"key": "", "kind": "click"},
            "not a dict",
        ])
        assert len(table) == 1

    def test_conflicts_with_plain_hotkey_even_if_mapping_has_modifier(self):
        """热键按物理键匹配：``Ctrl+J`` 映射与 ``j`` 热键确实会打架。"""
        table = km.KeyMap([km.KeyMapping(key="ctrl+j"), km.KeyMapping(key="k")])
        found = table.conflicts({"record_start": "j", "play_toggle": "F6"})
        assert found == [("ctrl+j", "record_start")]

    def test_no_conflict(self):
        table = km.KeyMap([km.KeyMapping(key="ctrl+j")])
        assert table.conflicts({"record_start": "f12"}) == []


# ---------------------------------------------------------------------------
# 文件读写
# ---------------------------------------------------------------------------
class TestStorage:
    def test_filename_uses_exe_and_class(self):
        assert km.map_stem(_ref()) == "game-GameWindow"

    def test_filename_strips_invalid_characters(self):
        ref = ws.WindowRef(exe=r"C:\a\my:game.exe", class_name="Cls|X")
        stem = km.map_stem(ref)
        assert ":" not in stem and "|" not in stem

    def test_save_and_load_round_trip(self, tmp_path: Path):
        table = km.KeyMap([km.KeyMapping(key="ctrl+j", kind=km.KIND_DRAG,
                                         x=0.2, y=0.3, x2=0.6, y2=0.7,
                                         button="right", duration_ms=300,
                                         note="技能")])
        path = km.save_map(tmp_path, _ref(), table)
        assert path is not None and path.exists()
        assert path.parent.name == km.MAPS_DIR_NAME
        loaded = km.load_map(tmp_path, _ref())
        assert len(loaded) == 1
        item = loaded.get("ctrl+j")
        assert item is not None and item.kind == km.KIND_DRAG
        assert item.button == "right" and item.note == "技能"

    def test_load_missing_returns_empty(self, tmp_path: Path):
        assert len(km.load_map(tmp_path, _ref())) == 0

    def test_load_corrupt_returns_empty(self, tmp_path: Path):
        path = km.map_path(tmp_path, _ref())
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text("{ 这不是 json", encoding="utf-8")
        assert len(km.load_map(tmp_path, _ref())) == 0


# ---------------------------------------------------------------------------
# 窗口映射列表（切换不同窗口的映射）
# ---------------------------------------------------------------------------
class TestMapList:
    def test_lists_saved_windows_with_counts(self, tmp_path: Path):
        game = _ref()
        other = ws.WindowRef(exe=r"C:\Apps\Notepad\notepad.exe",
                             class_name="Notepad", title="记事本")
        km.save_map(tmp_path, game, km.KeyMap([km.KeyMapping(key="j"),
                                               km.KeyMapping(key="k")]))
        km.save_map(tmp_path, other, km.KeyMap([km.KeyMapping(key="f2")]))
        entries = km.list_maps(tmp_path)
        assert len(entries) == 2
        by_stem = {e.stem: e for e in entries}
        assert by_stem["game-GameWindow"].count == 2
        assert by_stem["notepad-Notepad"].count == 1
        # 能还原成窗口描述，用于切换目标
        ref = by_stem["game-GameWindow"].ref()
        assert ref is not None and ref.exe_basename == "game.exe"

    def test_empty_or_missing_dir(self, tmp_path: Path):
        assert km.list_maps(tmp_path) == []
        assert km.list_maps(tmp_path / "nope") == []

    def test_broken_file_is_skipped(self, tmp_path: Path):
        km.save_map(tmp_path, _ref(), km.KeyMap([km.KeyMapping(key="j")]))
        (km.maps_dir(tmp_path) / "broken.json").write_text("{", encoding="utf-8")
        entries = km.list_maps(tmp_path)
        assert len(entries) == 1

    def test_delete_map(self, tmp_path: Path):
        km.save_map(tmp_path, _ref(), km.KeyMap([km.KeyMapping(key="j")]))
        assert km.delete_map(tmp_path, km.map_stem(_ref())) is True
        assert km.list_maps(tmp_path) == []
        assert km.delete_map(tmp_path, km.map_stem(_ref())) is False

    def test_custom_name_round_trip(self, tmp_path: Path):
        """映射可以命名：名称存进文件、读回来，并在列表里顶替窗口标题。"""
        table = km.KeyMap([km.KeyMapping(key="j")], name="  我的技能映射 ")
        assert table.name == "我的技能映射"
        km.save_map(tmp_path, _ref(), table)
        loaded = km.load_map(tmp_path, _ref())
        assert loaded.name == "我的技能映射"
        entry = km.list_maps(tmp_path)[0]
        assert entry.name == "我的技能映射"
        assert entry.display_name == "我的技能映射"
        assert "我的技能映射" in entry.describe()
        assert "2 条" not in entry.describe()

    def test_unnamed_map_falls_back_to_title(self, tmp_path: Path):
        km.save_map(tmp_path, _ref(), km.KeyMap([km.KeyMapping(key="j")]))
        entry = km.list_maps(tmp_path)[0]
        assert entry.name == ""
        assert entry.display_name == _ref().title
        assert "· 1 条" in entry.describe()

    def test_name_is_cleaned_and_limited(self):
        assert km.clean_map_name("  a\n b  ") == "a b"
        assert km.clean_map_name(None) == ""
        assert len(km.clean_map_name("x" * 100)) == km.MAX_NAME_LEN


# ---------------------------------------------------------------------------
# 执行线程
# ---------------------------------------------------------------------------
class _FakeMouse:
    def __init__(self) -> None:
        self.events: list[tuple] = []

    def move(self, x: int, y: int) -> None:
        self.events.append(("move", x, y))

    def press(self, button: str) -> None:
        self.events.append(("press", button))

    def release(self, button: str) -> None:
        self.events.append(("release", button))

    def scroll(self, dx: int, dy: int) -> None:
        self.events.append(("scroll", dx, dy))


def _wait_until(predicate, timeout: float = 2.0) -> bool:
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        if predicate():
            return True
        time.sleep(0.01)
    return False


class TestMappingRunner:
    def _runner(self, mouse, rect=(100, 50, 1100, 850), errors=None):
        return MappingRunner(
            geometry=lambda: rect,
            mouse_factory=lambda: mouse,
            on_error=(errors.append if errors is not None else None),
        )

    def test_click_moves_presses_releases(self):
        mouse = _FakeMouse()
        runner = self._runner(mouse)
        fired: list = []
        runner._on_fired = fired.append
        try:
            runner.submit(km.KeyMapping(key="j", kind=km.KIND_CLICK,
                                        x=0.5, y=0.5, duration_ms=10))
            assert _wait_until(lambda: fired)
        finally:
            runner.stop()
        kinds = [e[0] for e in mouse.events]
        assert kinds[0] == "move"
        assert kinds[1] == "press"
        assert kinds[-1] == "release"
        assert mouse.events[0][1:] == (600, 450)

    def test_scroll_uses_amount(self):
        mouse = _FakeMouse()
        runner = self._runner(mouse)
        fired: list = []
        runner._on_fired = fired.append
        try:
            runner.submit(km.KeyMapping(key="j", kind=km.KIND_SCROLL, amount=-3))
            assert _wait_until(lambda: fired)
        finally:
            runner.stop()
        assert ("scroll", 0, -3) in mouse.events

    def test_drag_interpolates_and_releases(self):
        mouse = _FakeMouse()
        runner = self._runner(mouse)
        fired: list = []
        runner._on_fired = fired.append
        try:
            runner.submit(km.KeyMapping(key="j", kind=km.KIND_DRAG,
                                        x=0.0, y=0.0, x2=1.0, y2=1.0,
                                        duration_ms=40))
            assert _wait_until(lambda: fired)
        finally:
            runner.stop()
        moves = [e for e in mouse.events if e[0] == "move"]
        assert len(moves) >= 3, "拖动必须分帧移动"
        assert mouse.events[-1] == ("release", "left")

    def test_abort_releases_held_button(self):
        """长按做到一半中止（失焦）必须松开鼠标，否则整个桌面点不动。"""
        mouse = _FakeMouse()
        runner = self._runner(mouse)
        runner.start()
        try:
            runner.submit(km.KeyMapping(key="j", kind=km.KIND_HOLD,
                                        x=0.5, y=0.5, duration_ms=5000))
            assert _wait_until(lambda: any(e[0] == "press" for e in mouse.events))
            runner.abort()
            assert _wait_until(
                lambda: any(e[0] == "release" for e in mouse.events), timeout=1.0)
        finally:
            runner.stop()

    def test_missing_target_reports_error(self):
        mouse = _FakeMouse()
        errors: list[str] = []
        runner = self._runner(mouse, rect=None, errors=errors)
        try:
            runner.submit(km.KeyMapping(key="j", kind=km.KIND_CLICK))
            assert _wait_until(lambda: errors)
        finally:
            runner.stop()
        assert mouse.events == []
        assert "未执行" in errors[0]

    def test_guard_used_for_every_injection(self):
        mouse = _FakeMouse()
        guard_calls: list[int] = []

        class _Guard:
            def __enter__(self):
                guard_calls.append(1)

            def __exit__(self, *exc):
                return False

        runner = MappingRunner(geometry=lambda: (0, 0, 100, 100),
                               mouse_factory=lambda: mouse,
                               guard=lambda: _Guard())
        fired: list = []
        runner._on_fired = fired.append
        try:
            runner.submit(km.KeyMapping(key="j", kind=km.KIND_CLICK, duration_ms=10))
            assert _wait_until(lambda: fired)
        finally:
            runner.stop()
        assert guard_calls, "注入必须包在回放器共用的自身事件守卫里"


# ---------------------------------------------------------------------------
# 前台判定与钩子线程入口
# ---------------------------------------------------------------------------
class _FakeRunner:
    def __init__(self) -> None:
        self.submitted: list[km.KeyMapping] = []
        self.aborted = 0

    def submit(self, mapping: km.KeyMapping) -> bool:
        self.submitted.append(mapping)
        return True

    def abort(self) -> None:
        self.aborted += 1


_INFO = ws.WindowInfo(handle=0x1234, pid=4321, exe=r"C:\Apps\Game\game.exe",
                      class_name="GameWindow", title="游戏",
                      rect=(0, 0, 800, 600), client_rect=(8, 32, 808, 632))


class TestKeyMapper:
    def _mapper(self, monkeypatch, foreground=(0x1234,), target_pid=4321):
        """foreground 是依次返回的前台句柄（用完后重复最后一个）。"""
        seq = list(foreground)
        monkeypatch.setattr(ws, "resolve", lambda ref, infos=None: _INFO)
        monkeypatch.setattr(ws, "foreground_window",
                            lambda: seq[0] if len(seq) == 1 else seq.pop(0))
        monkeypatch.setattr(ws, "pid_of", lambda handle: target_pid)
        runner = _FakeRunner()
        mapper = KeyMapper(runner=runner)  # type: ignore[arg-type]
        mapper.set_target(_ref())
        mapper.set_map(km.KeyMap([km.KeyMapping(key="ctrl+j")]))
        return mapper, runner

    def test_disabled_never_swallows(self, monkeypatch):
        mapper, _runner = self._mapper(monkeypatch)
        assert mapper.lookup(0x4A, km.MOD_CTRL) is False
        mapper.set_enabled(True)
        assert mapper.lookup(0x4A, km.MOD_CTRL) is True

    def test_unmapped_key_passes(self, monkeypatch):
        mapper, _runner = self._mapper(monkeypatch)
        mapper.set_enabled(True)
        assert mapper.lookup(0x4B, 0) is False

    def test_wrong_modifiers_pass(self, monkeypatch):
        mapper, _runner = self._mapper(monkeypatch)
        mapper.set_enabled(True)
        assert mapper.lookup(0x4A, 0) is False

    def test_target_not_foreground_passes(self, monkeypatch):
        mapper, _runner = self._mapper(monkeypatch, foreground=(0x9999,),
                                       target_pid=1111)
        mapper.set_enabled(True)
        assert mapper.lookup(0x4A, km.MOD_CTRL) is False

    def test_same_process_popup_is_accepted(self, monkeypatch):
        """右键菜单/对话框是同进程的其它顶层窗口，映射仍然生效。"""
        mapper, _runner = self._mapper(monkeypatch, foreground=(0x7777,),
                                       target_pid=4321)
        mapper.set_enabled(True)
        assert mapper.lookup(0x4A, km.MOD_CTRL) is True

    def test_pressed_submits_mapping(self, monkeypatch):
        mapper, runner = self._mapper(monkeypatch)
        mapper.set_enabled(True)
        mapper.pressed(0x4A, km.MOD_CTRL)
        assert len(runner.submitted) == 1
        assert runner.submitted[0].key == "ctrl+j"

    def test_missing_target_disables_ready(self, monkeypatch):
        monkeypatch.setattr(ws, "resolve", lambda ref, infos=None: None)
        mapper = KeyMapper(runner=_FakeRunner())  # type: ignore[arg-type]
        assert mapper.set_target(_ref()) is False
        mapper.set_map(km.KeyMap([km.KeyMapping(key="j")]))
        mapper.set_enabled(True)
        assert mapper.ready is False
        assert mapper.lookup(0x4A, 0) is False

    def test_status_text(self, monkeypatch):
        mapper, _runner = self._mapper(monkeypatch)
        assert "未绑定" in KeyMapper(runner=_FakeRunner()).status_text()  # type: ignore[arg-type]
        assert "关闭" in mapper.status_text()
        mapper.set_enabled(True)
        assert "生效" in mapper.status_text()


# ---------------------------------------------------------------------------
# 热键挂起（映射编辑遮罩打开期间）
# ---------------------------------------------------------------------------
class TestHotkeySuspension:
    def test_suspend_lets_hotkeys_through(self):
        """编辑遮罩里要把 F9 这类键录进映射：热键必须让路，且映射也不吞。"""
        manager = HotkeyManager()
        manager.register_all({"record_stop": "f9"})
        assert manager._should_block_vk(0x78) is True  # noqa: SLF001
        manager.set_suspended(True)
        assert manager.suspended is True
        assert manager._should_block_vk(0x78) is False  # noqa: SLF001
        assert manager._hook_map_key(0x78, 0) is False  # noqa: SLF001
        manager.set_suspended(False)
        assert manager._should_block_vk(0x78) is True  # noqa: SLF001


# ---------------------------------------------------------------------------
# 钩子三级分发（真装钩子，构造按键结构直接调回调）
# ---------------------------------------------------------------------------
from core.hotkey_hook import (HC_ACTION, KBDLLHOOKSTRUCT, WM_KEYDOWN,  # noqa: E402
                              WM_KEYUP, KeyboardHook, hook_supported)
from core.win_input import INJECT_TAG  # noqa: E402

VK_LCONTROL = 0xA2
VK_J = 0x4A
VK_F9 = 0x78


@pytest.mark.skipif(not hook_supported(), reason="仅 Windows 支持低级键盘钩子")
class TestHookDispatchOrder:
    @staticmethod
    def _call(hook, vk: int, msg: int = WM_KEYDOWN, flags: int = 0,
              extra: int = 0) -> int:
        struct = KBDLLHOOKSTRUCT(vkCode=vk, scanCode=0, flags=flags,
                                 time=0, dwExtraInfo=extra)
        lp = ctypes.cast(ctypes.pointer(struct), ctypes.c_void_p).value
        return hook._hook_proc(HC_ACTION, msg, lp)

    def _hook(self, *, hotkey_vk=(), map_hits=(), hits=None, mapped=None):
        hotkey_vk = set(hotkey_vk)
        map_hits = set(map_hits)
        hits = hits if hits is not None else []
        mapped = mapped if mapped is not None else []
        hook = KeyboardHook(
            on_hotkey=hits.append,
            should_block=lambda vk: vk in hotkey_vk,
            map_key=lambda vk, mods: vk in map_hits,
            on_mapped=lambda vk, mods: mapped.append((vk, mods)),
        )
        assert hook.start(), hook.last_error
        return hook, hits, mapped

    def test_hotkey_wins_over_mapping(self):
        """同一个键既是热键又是映射键：按热键处理（否则停不了录制）。"""
        hits: list[int] = []
        mapped: list = []
        hook, hits, mapped = self._hook(hotkey_vk={VK_F9}, map_hits={VK_F9},
                                        hits=hits, mapped=mapped)
        try:
            assert self._call(hook, VK_F9) == 1
            assert hits == [VK_F9]
            assert mapped == [], "热键命中时不应再投递映射"
        finally:
            hook.stop()

    def test_mapped_key_swallowed_down_and_up(self):
        hook, hits, mapped = self._hook(map_hits={VK_J})
        try:
            assert self._call(hook, VK_J) == 1
            assert mapped == [(VK_J, 0)]
            assert self._call(hook, VK_J, msg=WM_KEYUP) == 1
            assert len(mapped) == 1, "抬起只吞，不再投递"
        finally:
            hook.stop()

    def test_auto_repeat_swallowed_without_refiring(self):
        hook, _hits, mapped = self._hook(map_hits={VK_J})
        try:
            for _ in range(3):
                assert self._call(hook, VK_J) == 1
            assert len(mapped) == 1, "自动重复只吞键，不重复执行动作"
        finally:
            hook.stop()

    def test_unmapped_key_passes_through(self):
        hook, _hits, _mapped = self._hook(map_hits={VK_J})
        try:
            assert self._call(hook, 0x4B) == 0
        finally:
            hook.stop()

    def test_modifiers_reach_map_lookup(self):
        """Ctrl 先按下、再按 J：映射查询收到 ctrl 掩码。"""
        seen: list[tuple[int, int]] = []
        hook = KeyboardHook(
            on_hotkey=lambda vk: None,
            should_block=lambda vk: False,
            map_key=lambda vk, mods: (seen.append((vk, mods)) or vk == VK_J),
            on_mapped=lambda vk, mods: None,
        )
        assert hook.start(), hook.last_error
        try:
            assert self._call(hook, VK_LCONTROL) == 0
            assert self._call(hook, VK_J) == 1
            assert seen[-1][1] == km.MOD_CTRL
            # 松开 Ctrl 与 J 之后再按 J：不再带修饰键
            self._call(hook, VK_J, msg=WM_KEYUP)
            self._call(hook, VK_LCONTROL, msg=WM_KEYUP)
            seen.clear()
            self._call(hook, VK_J)
            assert seen and seen[-1][1] == 0
        finally:
            hook.stop()

    def test_protected_keys_never_mapped(self):
        """Win 键永远放行；Esc 自 2026-12-17 起可以被映射吞掉。"""
        hook, _hits, mapped = self._hook(map_hits={0x1B, 0x5B})
        try:
            assert self._call(hook, 0x5B) == 0, "Win 键不允许被映射吞"
            assert self._call(hook, 0x1B) == 1, "Esc 允许被映射吞"
            assert [vk for vk, _mods in mapped] == [0x1B]
        finally:
            hook.stop()

    def test_escape_never_acts_as_hotkey(self):
        """Esc 只可能被映射吞：功能热键那一级永远跳过它。"""
        hits: list[int] = []
        mapped: list = []
        hook, hits, mapped = self._hook(hotkey_vk={0x1B}, hits=hits, mapped=mapped)
        try:
            assert self._call(hook, 0x1B) == 0, "没有映射时 Esc 必须放行"
            assert hits == [] and mapped == []
        finally:
            hook.stop()

    def test_own_injected_key_bypasses_mapping(self):
        hook, _hits, mapped = self._hook(map_hits={VK_J})
        try:
            assert self._call(hook, VK_J, flags=0x10, extra=INJECT_TAG) == 0
            assert mapped == []
        finally:
            hook.stop()
