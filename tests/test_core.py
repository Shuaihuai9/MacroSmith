"""core 层单元测试：事件解析、脚本读写、回放两种模式、热键管理。

运行::

    python -m pytest tests/test_core.py -v
"""

from __future__ import annotations

import ctypes
import json
import struct
import tempfile
import time
from pathlib import Path

import pytest

from core import direct_input as di
from core import event_parser as ep
from core import player as pl
from core import quick_input as qi
from core import sound as snd
from core import win_input
from core.config import (DEFAULT_HOTKEYS, HOTKEY_LABELS, QUICK_HOTKEY_ACTIONS,
                         QUICK_PASSWORD_SLOTS, Config)
from core.hotkey_hook import (HC_ACTION, KBDLLHOOKSTRUCT, LLKHF_INJECTED,
                              LLKHF_LOWER_IL_INJECTED, WM_KEYDOWN, WM_KEYUP,
                              KeyboardHook, hook_supported, should_passthrough)
from core.win_input import INJECT_TAG
from core.hotkey_manager import HotkeyManager, display_name, normalize_token, parse_key
from core.hotkey_sets import (STANDARD_HOTKEYS, STANDARD_KEY, delete_set,
                              find_set, list_sets, sanitize_bindings,
                              save_set, sets_dir, suggest_name)
from core.player import MODE_STEP, MODE_TIMED, MacroPlayer
from core.recorder import Recorder, key_to_token, token_to_key
from core.poll_recorder import PollRecorder, _is_blacklisted_process


# ---------------------------------------------------------------------------
# 测试替身
# ---------------------------------------------------------------------------
def _wait_tail() -> None:
    """等到「注入尾巴」窗口过去（见 ``player._INJECT_TAIL_S``）。

    注入刚结束时 :attr:`MacroPlayer.is_executing` 仍为 True，这段时间是给
    异步抵达的钩子事件用的；断言「标志已归零」必须先跨过它。
    """
    time.sleep(pl._INJECT_TAIL_S + 0.02)


class SpyController:
    """记录注入动作的假控制器。

    ``log`` 记录全部调用（含停止时的兜底 ``release_all``）；
    ``mouse_actions`` 只记录鼠标按钮的按下/释放，便于精确断言点击步骤。
    """

    def __init__(self, kind: str = "mouse") -> None:
        self.kind = kind
        self._position = (0, 0)
        self.log: list[tuple] = []
        self.mouse_actions: list[tuple[str, str]] = []

    @property
    def position(self):
        return self._position

    @position.setter
    def position(self, value) -> None:
        self._position = value
        self.log.append(("move", tuple(value)))

    def press(self, key) -> None:
        self.log.append(("press", _token(key)))
        if self.kind == "mouse":
            self.mouse_actions.append(("press", _mouse_button(key)))

    def release(self, key) -> None:
        self.log.append(("release", _token(key)))
        if self.kind == "mouse":
            self.mouse_actions.append(("release", _mouse_button(key)))

    def scroll(self, dx, dy) -> None:
        self.log.append(("scroll", dx, dy))

    def release_all(self) -> None:
        self.log.append(("release_all",))

    def actions(self) -> list[tuple]:
        return [entry for entry in self.log if entry[0] != "release_all"]

    def moves(self) -> list[tuple[int, int]]:
        return [entry[1] for entry in self.log if entry[0] == "move"]


def _mouse_button(key) -> str:
    """把 pynput 的 Button 枚举转成 left/right/middle。"""
    from pynput import mouse as ms

    for button, name in ((ms.Button.left, "left"), (ms.Button.right, "right"),
                         (ms.Button.middle, "middle")):
        if key == button:
            return name
    return "unknown"


def _token(key) -> str:
    vk = getattr(key, "vk", None)
    if isinstance(vk, int):
        return f"vk:{vk}"
    char = getattr(key, "char", None)
    return f"char:{char}" if char else str(key)


@pytest.fixture()
def sample_events() -> list[dict]:
    """含各种事件类型、时间戳已知的样例序列。"""
    return [
        ep.make_move_event(0, 100, 100),
        ep.make_move_event(10, 105, 104),
        ep.make_move_event(200, 300, 400),
        ep.make_click_event(260, "press", "left", 300, 400),
        ep.make_click_event(300, "release", "left", 300, 400),
        ep.make_move_event(400, 320, 420),
        ep.make_scroll_event(600, 0, -2, 320, 420),
        ep.make_key_event(700, "press", "vk:65", 65),
        ep.make_key_event(740, "release", "vk:65", 65),
        ep.make_key_event(900, "press", "vk:16", 16),
        ep.make_key_event(950, "press", "vk:65", 65),
        ep.make_key_event(980, "release", "vk:65", 65),
        ep.make_key_event(1050, "release", "vk:16", 16),
    ]


# ---------------------------------------------------------------------------
# 事件解析
# ---------------------------------------------------------------------------
class TestEventParser:
    def test_describe_each_type(self):
        assert ep.describe(ep.make_move_event(0, 1, 2)) == "移动到 (1, 2)"
        assert "左键按下" in ep.describe(ep.make_click_event(0, "press", "left", 1, 2))
        assert "下滚" in ep.describe(ep.make_scroll_event(0, 0, -2, 1, 2))
        assert "键盘 A 按下" in ep.describe(ep.make_key_event(0, "press", "vk:65", 65))

    def test_key_display_special_keys(self):
        assert ep.key_display(ep.make_key_event(0, "press", "vk:112", 112)) == "F1"
        assert ep.key_display(ep.make_key_event(0, "press", "vk:34", 34)) == "PageDown"

    def test_grouping_merges_consecutive_moves(self, sample_events):
        steps = ep.build_steps(sample_events)
        assert steps[0].kind == "move"
        assert steps[0].event_count == 3
        assert steps[0].description == "移动到 (300, 400)"

    def test_grouping_merges_click_press_release(self, sample_events):
        steps = ep.build_steps(sample_events)
        click = [s for s in steps if s.kind == "click"][0]
        assert click.event_count == 2
        assert click.description.startswith("左键单击")

    def test_grouping_scroll_and_keys(self, sample_events):
        """键盘按下+释放合并；Shift+A 这类组合键合并成一步「组合键」。"""
        steps = ep.build_steps(sample_events)
        kinds = [s.kind for s in steps]
        # move, click, move, scroll 之后：
        #   键盘 A 按下并释放 / 组合键 Shift+A（Shift 按下 + A 按下/释放 + Shift 释放）
        assert kinds == ["move", "click", "move", "scroll", "key", "combo"]
        assert len(steps) == 6
        assert steps[4].description == "键盘 A 按下并释放"
        assert steps[4].event_count == 2
        assert steps[5].kind == "combo"
        assert steps[5].description == "组合键 Shift+A"
        assert steps[5].modifiers == ["Shift"]
        assert steps[5].target_key == "A"
        assert steps[5].event_count == 4

    def test_combo_disabled_keeps_separate_steps(self, sample_events):
        """关闭自动合并组合键后，回到「按下/普通键/释放」三步的拆分记录方式。"""
        steps = ep.build_steps(sample_events, ep.MergeOptions(combo=False))
        kinds = [s.kind for s in steps]
        assert kinds == ["move", "click", "move", "scroll", "key", "key", "key", "key"]
        assert steps[5].description == "键盘 Shift 按下"
        assert steps[6].description == "键盘 A 按下并释放"
        assert steps[7].description == "键盘 Shift 释放"

    def test_key_pair_merged_into_one_step(self):
        """同一按键的按下 + 释放必须合并为一步，且保留两个时间戳。"""
        events = [ep.make_key_event(100, "press", "vk:65", 65),
                  ep.make_key_event(180, "release", "vk:65", 65)]
        steps = ep.build_steps(events)
        assert len(steps) == 1
        step = steps[0]
        assert step.kind == "key"
        assert step.event_count == 2
        assert step.t_start == 100 and step.t_end == 180
        assert step.hold_ms == 80
        assert [e["action"] for e in step.events] == ["press", "release"]

    def test_step_ranges_cover_all_events(self, sample_events):
        steps = ep.build_steps(sample_events)
        assert steps[0].raw_start == 0
        assert steps[-1].raw_end == len(sample_events)
        # 区间必须首尾相接，回退时才能精确定位
        for prev, nxt in zip(steps, steps[1:]):
            assert prev.raw_end == nxt.raw_start

    def test_lone_press_without_release_is_own_step(self):
        events = [ep.make_click_event(0, "press", "right", 5, 6)]
        steps = ep.build_steps(events)
        assert len(steps) == 1
        assert "右键按下" in steps[0].description

    def test_right_click_wording(self):
        events = [
            ep.make_click_event(0, "press", "right", 5, 6),
            ep.make_click_event(10, "release", "right", 5, 6),
        ]
        assert "右击" in ep.build_steps(events)[0].description

    def test_sanitize_fills_missing_release(self):
        events = [ep.make_key_event(0, "press", "vk:65", 65)]
        cleaned = ep.sanitize_events(events)
        assert len(cleaned) == 2
        assert cleaned[-1]["action"] == "release"
        assert cleaned[-1]["key"] == "vk:65"

    def test_sanitize_fills_missing_mouse_release(self):
        cleaned = ep.sanitize_events([ep.make_click_event(0, "press", "left", 7, 8)])
        assert cleaned[-1]["type"] == "mouse_click"
        assert cleaned[-1]["action"] == "release"
        assert (cleaned[-1]["x"], cleaned[-1]["y"]) == (7, 8)

    def test_sanitize_enforces_monotonic_time(self):
        events = [ep.make_move_event(100, 0, 0), ep.make_move_event(50, 1, 1)]
        cleaned = ep.sanitize_events(events)
        assert [e["t"] for e in cleaned] == [100, 100]

    def test_sanitize_drops_junk(self):
        cleaned = ep.sanitize_events([None, {}, {"type": ""}, ep.make_move_event(0, 1, 1)])
        assert len(cleaned) == 1


# ---------------------------------------------------------------------------
# 步骤编辑：增 / 删 / 移 + 时间戳重排
# ---------------------------------------------------------------------------
class TestStepEditing:
    def test_normalize_is_idempotent(self, sample_events):
        once = ep.normalize_timestamps(sample_events)
        twice = ep.normalize_timestamps(once)
        assert twice == once

    def test_normalize_preserves_intra_step_offsets_with_negative_base(self):
        """时间戳为负（异常数据）时以最小值为基准，段内相对偏移不变。"""
        events = [ep.make_move_event(-50, 1, 1), ep.make_move_event(-20, 2, 2)]
        normalized = ep.normalize_timestamps(events)
        # 连续移动属于同一步骤，段内偏移 30ms 保持不变
        assert [e["t"] for e in normalized] == [-50, -20]

        # 换成两个独立步骤：基准取 -50，第二步按固定步间隔排在其后
        mixed = [ep.make_scroll_event(-50, 0, -1, 1, 1),
                 ep.make_key_event(-49, "press", "vk:65", 65)]
        times = [e["t"] for e in ep.normalize_timestamps(mixed)]
        assert times[0] == -50
        assert times[1] - times[0] == ep.MIN_STEP_GAP_MS

    def test_normalize_keeps_intra_step_offsets(self):
        events = [ep.make_click_event(0, "press", "left", 1, 1),
                  ep.make_click_event(40, "release", "left", 1, 1)]
        assert [e["t"] for e in ep.normalize_timestamps(events)] == [0, 40]

    def test_normalize_uses_fixed_step_gap(self):
        """段间间隔统一为 MIN_STEP_GAP_MS，段落自身的时长保留。"""
        events = [ep.make_scroll_event(0, 0, -1, 1, 1),
                  ep.make_key_event(0, "press", "vk:65", 65)]
        times = [e["t"] for e in ep.normalize_timestamps(events)]
        assert times == [0, ep.MIN_STEP_GAP_MS]

    def test_normalize_noop_on_already_normalized(self):
        """对已规整的数据调用不会产生漂移（幂等）。"""
        events = [ep.make_move_event(0, 1, 1),
                  ep.make_scroll_event(20, 0, -1, 1, 1),
                  ep.make_key_event(40, "press", "vk:65", 65)]
        assert ep.normalize_timestamps(events) == events

    def test_delete_steps_compresses_timeline(self):
        """删掉步骤后时间轴会收缩（段间间隔固定为 MIN_STEP_GAP_MS）。"""
        events = [
            ep.make_move_event(0, 1, 1),
            ep.make_click_event(400, "press", "left", 1, 1),
            ep.make_click_event(440, "release", "left", 1, 1),
            ep.make_scroll_event(800, 0, -1, 1, 1),
            ep.make_key_event(1500, "press", "vk:65", 65),
            ep.make_key_event(1540, "release", "vk:65", 65),
        ]
        steps = ep.build_steps(events)
        # 4 步：移动 / 左键单击 / 滚轮 / 键盘 A 按下并释放
        assert len(steps) == 4
        before = ep.events_duration_ms(events)

        deleted = ep.strip_internal_fields(ep.delete_steps(steps, [1]))
        assert [s.kind for s in ep.build_steps(deleted)] == ["move", "scroll", "key"]
        after = ep.events_duration_ms(deleted)
        assert after < before, "删除步骤应压缩总时长"
        # 删掉点击后只剩 3 步：2 个固定步间隔 + 按键自身的 40ms
        assert after == ep.MIN_STEP_GAP_MS * 2 + 40
        # 时间戳仍然单调不减
        times = [int(e["t"]) for e in deleted]
        assert times == sorted(times)

    def test_normalize_preserves_click_hold_duration(self):
        """段间被规整，但点击自身的“按住时长”必须保留。"""
        events = [ep.make_move_event(0, 1, 1),
                  ep.make_click_event(900, "press", "left", 1, 1),
                  ep.make_click_event(980, "release", "left", 1, 1),
                  ep.make_scroll_event(2000, 0, -1, 1, 1)]
        normalized = ep.normalize_timestamps(events)
        times = [e["t"] for e in normalized]
        assert times[1] - times[0] == ep.MIN_STEP_GAP_MS   # 步间隔被规整
        assert times[2] - times[1] == 80                   # 按住时长保留
        assert times[3] - times[2] == ep.MIN_STEP_GAP_MS
    def test_delete_then_insert_restores_duration(self):
        """删除 + 插回同样数量的步骤，时长回到同一量级（行为可预期）。"""
        events = [
            ep.make_move_event(0, 1, 1),
            ep.make_click_event(400, "press", "left", 1, 1),
            ep.make_click_event(440, "release", "left", 1, 1),
            ep.make_scroll_event(800, 0, -1, 1, 1),
        ]
        steps = ep.build_steps(events)
        deleted = ep.strip_internal_fields(ep.delete_steps(steps, [1]))
        short = ep.events_duration_ms(deleted)

        new_events, desc = ep.make_step_events("click", x=5, y=5)
        restored, index = ep.insert_step(ep.build_steps(deleted), 1, new_events, desc)
        long = ep.events_duration_ms(ep.strip_internal_fields(restored))
        assert long > short
        assert index == 1

    def test_delete_multiple_steps(self, sample_events):
        steps = ep.build_steps(sample_events)
        events = ep.delete_steps(steps, [0, 2, 4])
        assert len(ep.build_steps(events)) == len(steps) - 3

    def test_delete_ignores_out_of_range(self, sample_events):
        """越界下标被忽略，合法下标正常删除。"""
        steps = ep.build_steps(sample_events)
        events = ep.delete_steps(steps, [1, 999])
        assert len(ep.build_steps(events)) == len(steps) - 1

    def test_delete_all_returns_empty(self, sample_events):
        steps = ep.build_steps(sample_events)
        assert ep.delete_steps(steps, list(range(len(steps)))) == []

    def test_delete_without_valid_index_raises(self, sample_events):
        with pytest.raises(ep.StepEditError):
            ep.delete_steps(ep.build_steps(sample_events), [])

    def test_move_step_down_swaps(self, sample_events):
        steps = ep.build_steps(sample_events)
        original = [s.description for s in steps]
        events, mapping = ep.move_steps(steps, [0], 1)
        after = [s.description for s in ep.build_steps(events)]
        assert after[0] == original[1]
        assert after[1] == original[0]
        assert after[2:] == original[2:]
        assert mapping == {0: 1}

    def test_move_step_up_swaps(self, sample_events):
        steps = ep.build_steps(sample_events)
        original = [s.description for s in steps]
        events, mapping = ep.move_steps(steps, [1], -1)
        after = [s.description for s in ep.build_steps(events)]
        assert after[0] == original[1]
        assert after[1] == original[0]
        assert after[2:] == original[2:]
        assert mapping == {1: 0}

    def test_move_multiple_as_block(self, sample_events):
        """多选上移时整体挪一格，步骤之间相对顺序不变。"""
        steps = ep.build_steps(sample_events)
        original = [s.description for s in steps]
        events, mapping = ep.move_steps(steps, [1, 2], 1)
        after = [s.description for s in ep.build_steps(events)]
        assert after[0] == original[0]
        assert after[1] == original[3]
        assert after[2] == original[1]
        assert after[3] == original[2]
        assert mapping == {1: 2, 2: 3}

    def test_move_at_boundary_raises(self, sample_events):
        steps = ep.build_steps(sample_events)
        with pytest.raises(ep.StepEditError):
            ep.move_steps(steps, [0], -1)
        with pytest.raises(ep.StepEditError):
            ep.move_steps(steps, [len(steps) - 1], 1)

    def test_move_without_selection_raises(self, sample_events):
        with pytest.raises(ep.StepEditError):
            ep.move_steps(ep.build_steps(sample_events), [], 1)

    def test_move_preserves_total_duration(self, sample_events):
        """重排步骤不会把时间轴拉长（统一成固定步间隔后只会更短或持平）。"""
        steps = ep.build_steps(sample_events)
        before = ep.events_duration_ms(sample_events)
        events, _ = ep.move_steps(steps, [1], -1)
        assert ep.events_duration_ms(events) <= before + ep.MIN_STEP_GAP_MS

    def test_make_step_events_click(self):
        events, description = ep.make_step_events("click", x=10, y=20, button="right")
        assert len(events) == 2
        assert events[0]["action"] == "press" and events[0]["button"] == "right"
        assert events[1]["t"] > events[0]["t"]
        assert "右击" in description

    def test_make_step_events_click_repeat(self):
        """repeat>=2 现在直接产出「双击/三击」描述（第五阶段智能合并）。"""
        events, description = ep.make_step_events("click", x=1, y=2, repeat=3)
        assert len(events) == 6
        assert description == "鼠标三击 (1, 2)"
        # 三次点击之间的间隔必须小于连击阈值，才会被识别成三击
        presses = [e["t"] for e in events if e["action"] == "press"]
        gaps = [b - a for a, b in zip(presses, presses[1:])]
        assert all(g < ep.MULTI_CLICK_MAX_GAP_MS for g in gaps), gaps
        assert [e["t"] for e in events] == sorted(e["t"] for e in events)
        # 三击步骤应被 build_steps 识别为 multi
        built = ep.build_steps(events)
        assert len(built) == 1 and built[0].kind == "multi"
        assert built[0].click_count == 3

    def test_make_step_events_key(self):
        events, description = ep.make_step_events("key", key="vk:65", vk=65)
        assert len(events) == 2
        assert events[0]["key"] == "vk:65" and events[0]["vk"] == 65
        assert "键盘" in description

    def test_make_step_events_move_and_scroll(self):
        move_events, move_desc = ep.make_step_events("move", x=5, y=6)
        assert move_events[0]["type"] == "mouse_move"
        assert "移动到 (5, 6)" == move_desc

        scroll_events, scroll_desc = ep.make_step_events("scroll", dy=-3)
        assert scroll_events[0]["dy"] == -3
        assert "下滚" in scroll_desc

    def test_make_step_events_rejects_unknown_kind(self):
        with pytest.raises(ep.StepEditError):
            ep.make_step_events("unknown")

    def test_insert_step_at_beginning(self, sample_events):
        steps = ep.build_steps(sample_events)
        new_events, desc = ep.make_step_events("click", x=7, y=8)
        events, index = ep.insert_step(steps, 0, new_events, desc)
        after = ep.build_steps(events)
        assert index == 0
        assert len(after) == len(steps) + 1
        assert after[0].kind == "click"
        assert "7" in after[0].description

    def test_insert_step_in_middle(self, sample_events):
        steps = ep.build_steps(sample_events)
        new_events, desc = ep.make_step_events("key", key="vk:66", vk=66)
        events, index = ep.insert_step(steps, 2, new_events, desc)
        after = ep.build_steps(events)
        assert index == 2
        assert after[2].kind == "key"
        times = [int(e["t"]) for e in events]
        assert times == sorted(times)

    def test_insert_step_at_end(self, sample_events):
        steps = ep.build_steps(sample_events)
        new_events, desc = ep.make_step_events("move", x=1, y=1)
        events, index = ep.insert_step(steps, len(steps), new_events, desc)
        after = ep.build_steps(events)
        assert index == len(steps)
        assert len(after) == len(steps) + 1
        assert after[-1].kind == "move"

    def test_insert_empty_events_raises(self, sample_events):
        with pytest.raises(ep.StepEditError):
            ep.insert_step(ep.build_steps(sample_events), 0, [])

    def test_insert_into_empty_list(self):
        new_events, desc = ep.make_step_events("click", x=1, y=1)
        events, index = ep.insert_step([], 0, new_events, desc)
        assert index == 0
        assert len(ep.build_steps(events)) == 1

    def test_step_signature_identifies_content(self, sample_events):
        steps = ep.build_steps(sample_events)
        assert ep.step_signature(steps[0]) == ep.step_signature(steps[0])
        assert ep.step_signature(steps[0]) != ep.step_signature(steps[1])

    def test_steps_to_events_roundtrip(self, sample_events):
        steps = ep.build_steps(sample_events)
        flat = ep.steps_to_events(steps)
        # 摊平时会打上步骤边界标记，去掉内部字段后应与原始事件一致
        assert ep.strip_internal_fields(flat) == sample_events
        # 再分组得到的步骤与原来一致（边界标记保证粒度不变）
        rebuilt = ep.build_steps(flat)
        assert [s.description for s in rebuilt] == [s.description for s in steps]
        assert [s.kind for s in rebuilt] == [s.kind for s in steps]

    def test_step_boundary_marker_keeps_steps_apart(self):
        """两步移动被挪到一起后不应合并（这正是边界标记要解决的问题）。

        录制时连续的移动本来就该合并为一步；但编辑器把两个原本分开的移动步骤
        挪到相邻位置后，它们是两个独立步骤，不能再次被合并。
        """
        original = [
            ep.make_move_event(0, 10, 10),
            ep.make_click_event(200, "press", "left", 10, 10),
            ep.make_click_event(240, "release", "left", 10, 10),
            ep.make_move_event(400, 90, 90),
        ]
        steps = ep.build_steps(original)
        assert [s.kind for s in steps] == ["move", "click", "move"]

        # 把第 1 步下移一格 -> [click, move, move]
        events, _ = ep.move_steps(steps, [0], 1)
        after = ep.build_steps(events)
        assert [s.kind for s in after] == ["click", "move", "move"]
        assert len(after) == 3

        # 抹掉边界标记后，相邻的两个移动会被合并成一步（证明标记是关键）
        merged = ep.strip_internal_fields(events)
        assert len(ep.build_steps(merged)) == 2

    def test_boundary_marker_not_written_to_file(self, tmp_path: Path):
        steps = ep.build_steps([ep.make_move_event(0, 10, 10),
                                ep.make_move_event(500, 20, 20)])
        path = ep.save_script(tmp_path / "b.json", "b", ep.steps_to_events(steps))
        payload = ep.load_script(path)
        assert all(ep.BOUNDARY_KEY not in e for e in payload["events"])

    def test_events_duration(self):
        assert ep.events_duration_ms([]) == 0
        assert ep.events_duration_ms([ep.make_move_event(0, 1, 1),
                                      ep.make_key_event(500, "press", "vk:65", 65)]) == 500


# ---------------------------------------------------------------------------
# 录制器：始终记录移动与点击（第九阶段删除「仅录制点击坐标」）
# ---------------------------------------------------------------------------
class TestAlwaysRecordMoves:
    def _recorder(self):
        rec = Recorder(is_executing=lambda: False)
        rec.start()
        rec._recording = True          # 不依赖真实钩子
        rec._t0 = time.monotonic()
        return rec

    def test_start_has_no_clicks_only_param(self):
        import inspect

        params = inspect.signature(Recorder.start).parameters
        assert "clicks_only" not in params
        assert "mouse_move" not in params

    def test_no_clicks_only_attributes(self):
        rec = Recorder(is_executing=lambda: False)
        assert not hasattr(rec, "record_clicks_only")
        assert not hasattr(rec, "record_mouse_move")

    def test_moves_and_clicks_recorded(self):
        from pynput import mouse as ms

        rec = self._recorder()
        rec._handle_move(100, 100)
        rec._handle_move(400, 400)
        rec._handle_click(321, 654, ms.Button.left, True)
        rec._handle_click(321, 654, ms.Button.left, False)
        events = rec.get_events()
        assert [e["type"] for e in events] == [
            "mouse_move", "mouse_move", "mouse_click", "mouse_click"]
        assert (events[2]["x"], events[2]["y"]) == (321, 654)


# ---------------------------------------------------------------------------
# 第三阶段：坐标钳制 / 步骤时间编辑 / 总时长重设
# ---------------------------------------------------------------------------
class TestCoordinateClamping:
    def test_clamp_inside_bounds_is_unchanged(self):
        from utils.win_utils import clamp_to_virtual_screen, virtual_screen_rect

        left, top, width, height = virtual_screen_rect()
        x, y, changed = clamp_to_virtual_screen(left + 10, top + 10)
        assert (x, y) == (left + 10, top + 10)
        assert changed is False

    def test_clamp_out_of_bounds(self):
        """越界坐标（例如脚本在别的显示器配置下录制）会被压回范围内。"""
        from utils.win_utils import clamp_to_virtual_screen, virtual_screen_rect

        left, top, width, height = virtual_screen_rect()
        x, y, changed = clamp_to_virtual_screen(left + width + 5000, top + height + 5000)
        assert changed is True
        assert left <= x < left + width
        assert top <= y < top + height

    def test_clamp_handles_bad_values(self):
        from utils.win_utils import clamp_to_virtual_screen

        _x, _y, changed = clamp_to_virtual_screen("abc", None)
        assert changed is True

    def test_player_clamps_move_and_warns_once(self, caplog):
        """回放时越界坐标必须被钳制，且只告警一次。"""
        from utils.win_utils import virtual_screen_rect

        left, top, width, height = virtual_screen_rect()
        player = MacroPlayer()
        mouse = SpyController()
        player.set_controllers(mouse_ctl=mouse, keyboard_ctl=SpyController("kbd"))
        far_x, far_y = left + width + 999, top + height + 999
        # 用滚动事件把两次移动隔开，避免它们被合并成同一个移动步骤
        player.load([ep.make_move_event(0, far_x, far_y),
                     ep.make_scroll_event(10, 0, -1, far_x, far_y),
                     ep.make_move_event(20, far_x + 10, far_y + 10)], "x")
        assert len(player.steps) == 3

        with caplog.at_level("WARNING"):
            for _ in range(len(player.steps)):
                player.step_next()

        moves = mouse.moves()
        # 两次鼠标移动 + 滚轮前的一次落点（回放点击/滚轮前会确保指针到位）
        assert len(moves) == 3, moves
        for mx, my in moves:
            assert left <= mx < left + width and top <= my < top + height
        warnings = [r for r in caplog.records if "钳制" in r.message]
        assert len(warnings) == 1, f"越界告警应只提示一次：{len(warnings)}"


class TestNoSpuriousClicks:
    """第四阶段 BUG 1：回放首尾不得凭空多出左键/右键。"""

    def test_no_right_or_middle_release_when_never_pressed(self):
        """脚本里只有左键，收尾时绝不能发出右/中键的 release。

        旧实现在 ``_release_all()`` 里无条件 release 左/右/中三个键；
        Windows 会把“本来没按下的右键抬起”当成一次右键操作，
        于是用户看到回放开始/结束、停止录制时凭空多出右键点击。
        """
        events = [
            ep.make_move_event(0, 200, 200),
            ep.make_click_event(50, "press", "left", 200, 200),
            ep.make_click_event(90, "release", "left", 200, 200),
        ]
        player, mouse, _ = self._play_fully(events)

        released = [name for action, name in mouse.mouse_actions if action == "release"]
        assert released == ["left"], f"只应释放左键，实际 {released}"
        assert not any("right" in name or "middle" in name for name in released)

    def test_script_with_no_clicks_releases_nothing(self):
        """纯移动脚本执行完后，不应有任何鼠标按钮动作。"""
        events = [ep.make_move_event(0, 10, 10), ep.make_scroll_event(40, 0, -1, 10, 10)]
        player, mouse, _ = self._play_fully(events)
        assert mouse.mouse_actions == [], mouse.mouse_actions

    def test_right_click_released_once_when_script_has_it(self):
        """脚本自己录了右键时，仍要正常按下+释放各一次。"""
        events = [
            ep.make_click_event(0, "press", "right", 300, 300),
            ep.make_click_event(60, "release", "right", 300, 300),
        ]
        player, mouse, _ = self._play_fully(events)
        press_actions = [n for a, n in mouse.mouse_actions if a == "press"]
        release_actions = [n for a, n in mouse.mouse_actions if a == "release"]
        assert press_actions == ["right"]
        assert release_actions == ["right"]

    def test_held_button_state_is_tracked(self):
        """按下后未释放的按钮要被记录下来（收尾时才能正确释放）。"""
        player = MacroPlayer()
        mouse = SpyController()
        player.set_controllers(mouse_ctl=mouse, keyboard_ctl=SpyController("kbd"))
        player.load([ep.make_click_event(0, "press", "left", 1, 1)], "held")
        player.step_next()
        assert player._held_buttons == {"left"}
        player.reset_held_state()
        assert player._held_buttons == set()

    def test_held_key_state_is_tracked(self):
        """按下/释放被合并成一步时，执行完就该是干净的（不残留按下状态）。"""
        player = MacroPlayer()
        player.set_controllers(mouse_ctl=SpyController(),
                               keyboard_ctl=SpyController("kbd"))
        player.load([ep.make_key_event(0, "press", "vk:65", 65),
                     ep.make_key_event(50, "release", "vk:65", 65)], "held")
        assert len(player.steps) == 1, "按下+释放应合并为一步"
        player.step_next()
        assert player._held_keys == set(), "合并步骤执行完不应残留按下状态"

    def test_lone_press_records_held_key(self):
        """只有按下（无释放）的步骤，执行后必须记录为「仍按住」。"""
        player = MacroPlayer()
        keyboard = SpyController("kbd")
        player.set_controllers(mouse_ctl=SpyController(), keyboard_ctl=keyboard)
        player.load([ep.make_key_event(0, "press", "vk:16", 16)], "lone")
        player.step_next()
        assert player._held_keys == {"vk:16"}, player._held_keys
        player._release_all()
        assert player._held_keys == set()

    def _play_fully(self, events):
        player = MacroPlayer()
        mouse = SpyController()
        keyboard = SpyController("kbd")
        player.set_controllers(mouse_ctl=mouse, keyboard_ctl=keyboard)
        player.load(events, "t")
        for _ in range(player.step_total + 1):
            player.step_next()
        return player, mouse, keyboard


class TestClickOnlyCursorPlacement:
    """第四阶段 BUG 2/3：只录点击的脚本必须先把指针移到坐标再点。"""

    @staticmethod
    def _click_only() -> list[dict]:
        # 只录点击模式下不会有 mouse_move 事件
        return [
            ep.make_click_event(0, "press", "left", 138, 525),
            ep.make_click_event(40, "release", "left", 138, 525),
            ep.make_click_event(200, "press", "left", 900, 700),
            ep.make_click_event(240, "release", "left", 900, 700),
        ]

    def test_no_move_events_in_fixture(self):
        assert all(e["type"] == "mouse_click" for e in self._click_only())

    def test_step_mode_moves_before_click(self):
        """模式二：每个点击步骤都要先把指针移到该步骤坐标。"""
        player = MacroPlayer()
        mouse = SpyController()
        player.set_controllers(mouse_ctl=mouse, keyboard_ctl=SpyController("kbd"))
        player.load(self._click_only(), "clickonly")

        for _ in range(player.step_total):
            player.step_next()

        assert mouse.moves() == [(138, 525), (900, 700)], mouse.moves()
        # 每次移动都紧跟在对应点击之前
        assert mouse.mouse_actions == [
            ("press", "left"), ("release", "left"),
            ("press", "left"), ("release", "left"),
        ]

    def test_timed_mode_moves_before_click(self):
        """模式一：时间轴回放同样不能跳过落点。"""
        player = MacroPlayer()
        mouse = SpyController()
        player.set_controllers(mouse_ctl=mouse, keyboard_ctl=SpyController("kbd"))
        player.load(self._click_only(), "clickonly")
        player.speed = 20.0
        player.start_timed()
        while player.is_replaying:
            time.sleep(0.005)

        assert mouse.moves() == [(138, 525), (900, 700)], mouse.moves()
        # 每一步「按下/释放」都必须发生在指针到位之后
        order = [entry[0] for entry in mouse.log]
        assert order.count("move") == 2, order

    def test_no_duplicate_move_before_consecutive_clicks(self):
        """同一坐标的按下+释放不应重复移动指针。"""
        events = [
            ep.make_move_event(0, 500, 500),
            ep.make_click_event(50, "press", "left", 500, 500),
            ep.make_click_event(90, "release", "left", 500, 500),
        ]
        player = MacroPlayer()
        mouse = SpyController()
        player.set_controllers(mouse_ctl=mouse, keyboard_ctl=SpyController("kbd"))
        player.load(events, "dedupe")
        for _ in range(player.step_total):
            player.step_next()
        assert mouse.moves() == [(500, 500)], mouse.moves()

    def test_scroll_step_moves_before_scrolling(self):
        events = [ep.make_scroll_event(0, 0, -3, 700, 640)]
        player = MacroPlayer()
        mouse = SpyController()
        player.set_controllers(mouse_ctl=mouse, keyboard_ctl=SpyController("kbd"))
        player.load(events, "scroll")
        player.step_next()
        assert mouse.moves() == [(700, 640)], mouse.moves()
        assert ("scroll", 0, -3) in mouse.log, mouse.log

    def test_click_without_coordinates_is_safe(self):
        """老脚本可能没有 x/y 字段，此时不应崩、也不强制移动。"""
        events = [{"t": 0, "type": "mouse_click", "action": "press", "button": "left"},
                  {"t": 40, "type": "mouse_click", "action": "release", "button": "left"}]
        player = MacroPlayer()
        mouse = SpyController()
        player.set_controllers(mouse_ctl=mouse, keyboard_ctl=SpyController("kbd"))
        player.load(events, "nocoord")
        player.step_next()
        assert mouse.moves() == []


class TestStepTimeEditing:
    def test_set_step_time_shifts_step_and_following(self):
        events = [ep.make_move_event(0, 1, 1),
                  ep.make_scroll_event(1000, 0, -1, 1, 1),
                  ep.make_key_event(2000, "press", "vk:65", 65),
                  ep.make_key_event(2040, "release", "vk:65", 2040 - 2000 + 2000)]
        events[3]["t"] = 2040
        steps = ep.build_steps(events)
        assert len(steps) == 3

        moved = ep.set_step_time(events, 1, 5000)
        after = ep.build_steps(moved)
        assert after[1].t_start == 5000
        # 其后的键盘步骤整体平移，间隔保持 1000ms
        assert after[2].t_start == 6000
        # 按键自身的按住时长不变
        assert after[2].hold_ms == 40

    def test_set_step_time_clamps_to_previous_end(self):
        """时间不能早于上一步结束，否则会被夹回（保证时间戳单调）。"""
        events = [ep.make_scroll_event(0, 0, -1, 1, 1),
                  ep.make_key_event(5000, "press", "vk:65", 65),
                  ep.make_key_event(5040, "release", "vk:65", 65)]
        moved = ep.set_step_time(events, 1, 0)
        after = ep.build_steps(moved)
        assert after[1].t_start >= after[0].t_end + ep.MIN_STEP_GAP_MS
        times = [int(e["t"]) for e in moved]
        assert times == sorted(times)

    def test_set_step_time_first_step(self):
        events = [ep.make_scroll_event(100, 0, -1, 1, 1),
                  ep.make_scroll_event(900, 0, -1, 1, 1)]
        moved = ep.set_step_time(events, 0, 0)
        after = ep.build_steps(moved)
        assert after[0].t_start == 0
        assert after[1].t_start == 800      # 相对间隔保持

    def test_set_step_time_out_of_range(self):
        events = [ep.make_scroll_event(0, 0, -1, 1, 1)]
        with pytest.raises(ep.StepEditError):
            ep.set_step_time(events, 5, 100)


class TestStepDurationEditing:
    """第九阶段：set_step_duration —— 内部等比缩放，后续整体平移。"""

    @staticmethod
    def _events():
        return [ep.make_move_event(0, 1, 1),
                ep.make_scroll_event(1000, 0, -1, 1, 1),
                ep.make_key_event(2000, "press", "vk:65", 65),
                ep.make_key_event(2040, "release", "vk:65", 65)]

    def test_scales_inner_events(self):
        """键盘步骤时长 40ms → 2000ms：press 不动，release 等比放大。"""
        events = self._events()
        moved = ep.set_step_duration(events, 2, 2000)
        after = ep.build_steps(moved)
        assert after[2].t_start == 2000, "起始不变"
        assert after[2].t_end == 4000, "结束 = 起始 + 新时长"
        assert after[2].hold_ms == 2000

    def test_shrink_scales_down(self):
        """缩短时长同样等比缩放（40 → 10ms）。"""
        events = self._events()
        moved = ep.set_step_duration(events, 2, 10)
        after = ep.build_steps(moved)
        assert after[2].t_start == 2000
        assert after[2].t_end == 2010

    def test_following_steps_shift(self):
        """中间步骤时长变化后，后续步骤按差值整体平移，间隔保持。"""
        events = self._events()
        moved = ep.set_step_duration(events, 1, 1000)   # 滚轮步骤 0 → 1000ms
        after = ep.build_steps(moved)
        assert after[2].t_start == 3000, f"后续 +1000ms：{after[2].t_start}"
        assert after[2].hold_ms == 40, "后续步骤内部节奏不变"
        times = [int(e["t"]) for e in moved]
        assert times == sorted(times), "时间戳必须单调不减"

    def test_zero_old_duration_keeps_inner(self):
        """旧时长为 0 的步骤没有可缩放空间：内部不动，后续照差值平移。"""
        events = self._events()
        moved = ep.set_step_duration(events, 1, 500)
        scroll = [e for e in moved if e["type"] == "mouse_scroll"]
        assert int(scroll[0]["t"]) == 1000, "单事件步骤内部不变"

    def test_multi_click_scales_rhythm(self):
        """连击步骤的内部击键节奏按比例缩放。"""
        events = []
        for i in range(4):
            events.append(ep.make_click_event(i * 100, "press", "left", 1, 1))
            events.append(ep.make_click_event(i * 100 + 50, "release", "left", 1, 1))
        events.append(ep.make_move_event(1000, 5, 5))
        steps = ep.build_steps(events)
        assert steps[0].kind == "multi" and steps[0].click_count == 4
        moved = ep.set_step_duration(events, 0, 700)   # 350 → 700，factor=2
        after = ep.build_steps(moved)
        assert after[0].t_end - after[0].t_start == 700
        # 后续步骤整体平移 delta=350
        assert after[1].t_start == 1350

    def test_no_change_returns_equal(self):
        events = self._events()
        moved = ep.set_step_duration(events, 2, 40)
        assert [int(e["t"]) for e in moved] == [0, 1000, 2000, 2040]

    def test_out_of_range(self):
        with pytest.raises(ep.StepEditError):
            ep.set_step_duration(self._events(), 9, 100)

    def test_redistribute_duration_hits_target(self):
        events = [ep.make_move_event(0, 1, 1),
                  ep.make_click_event(1000, "press", "left", 1, 1),
                  ep.make_click_event(1100, "release", "left", 1, 1),
                  ep.make_key_event(5000, "press", "vk:65", 65),
                  ep.make_key_event(5100, "release", "vk:65", 65)]
        spread = ep.redistribute_duration(events, 30_000)
        assert ep.events_duration_ms(spread) == 30_000
        after = ep.build_steps(spread)
        assert len(after) == 3
        # 步骤内的按住时长保留
        assert after[1].hold_ms == 100
        assert after[2].hold_ms == 100
        # 步骤均匀铺开
        starts = [s.t_start for s in after]
        assert starts == sorted(starts)
        assert starts[0] == 0

    def test_redistribute_shorter_than_spans(self):
        """目标时长比各步骤自身跨度之和还小时不会崩，间隔压到 0。"""
        events = [ep.make_click_event(0, "press", "left", 1, 1),
                  ep.make_click_event(500, "release", "left", 1, 1),
                  ep.make_click_event(1000, "press", "left", 1, 1),
                  ep.make_click_event(1500, "release", "left", 1, 1)]
        spread = ep.redistribute_duration(events, 100)
        times = [int(e["t"]) for e in spread]
        assert times == sorted(times)

    def test_redistribute_empty(self):
        assert ep.redistribute_duration([], 1000) == []

    def test_redistribute_single_step(self):
        events = [ep.make_scroll_event(0, 0, -1, 1, 1)]
        spread = ep.redistribute_duration(events, 5000)
        assert ep.build_steps(spread)[0].t_start == 0

    def test_format_and_parse_duration(self):
        # 2026-12-27：全应用时间统一显示「分:秒」（mm:ss.xx）
        assert ep.format_duration(0) == "00:00.00"
        assert ep.format_duration(1500) == "00:01.50"
        assert ep.format_duration(90_000) == "01:30.00"
        assert ep.format_clock(0) == "00:00.00"
        assert ep.format_clock(123_456) == "02:03.46"
        assert ep.format_clock(-5) == "00:00.00"
        assert ep.parse_duration("30") == 30_000
        assert ep.parse_duration("30s") == 30_000
        assert ep.parse_duration("1500ms") == 1500
        assert ep.parse_duration("2:30") == 150_000
        assert ep.parse_duration("1.5") == 1500
        assert ep.parse_duration("0:05.5") == 5500

    def test_parse_duration_rejects_bad_input(self):
        for bad in ("", "abc", "1:2:3", "::"):
            with pytest.raises(ep.StepEditError):
                ep.parse_duration(bad)


class TestStepHoldInfo:
    def test_hold_ms_for_paired_events(self):
        steps = ep.build_steps([ep.make_key_event(100, "press", "vk:65", 65),
                                ep.make_key_event(180, "release", "vk:65", 65)])
        assert steps[0].hold_ms == 80
        assert steps[0].duration_ms == 80

    def test_hold_ms_zero_for_instant_events(self):
        steps = ep.build_steps([ep.make_scroll_event(500, 0, -1, 1, 1)])
        assert steps[0].hold_ms == 0

    def test_kind_label(self):
        steps = ep.build_steps([ep.make_key_event(0, "press", "vk:65", 65)])
        assert steps[0].kind_label == "键盘按键"

    def test_as_dict_includes_hold(self):
        steps = ep.build_steps([ep.make_key_event(0, "press", "vk:65", 65),
                                ep.make_key_event(50, "release", "vk:65", 65)])
        payload = steps[0].as_dict()
        assert payload["hold_ms"] == 50
        assert payload["event_count"] == 2


# ---------------------------------------------------------------------------
# 脚本读写
# ---------------------------------------------------------------------------
class TestScriptIO:
    def test_roundtrip(self, tmp_path: Path, sample_events):
        path = ep.save_script(tmp_path / "a.json", "测试脚本", sample_events)
        payload = ep.load_script(path)
        assert payload["events"] == sample_events
        assert payload["name"] == "测试脚本"
        assert payload["app"] == "MacroSmith"
        assert payload["duration_ms"] == 1050
        assert payload["event_count"] == len(sample_events)

    def test_extension_appended(self, tmp_path: Path):
        path = ep.save_script(tmp_path / "noext", "n", [ep.make_move_event(0, 1, 1)])
        assert path.suffix == ".json"
        assert path.exists()

    def test_unicode_name_preserved(self, tmp_path: Path):
        path = ep.save_script(tmp_path / "中文脚本.json", "中文脚本",
                              [ep.make_move_event(0, 1, 1)])
        raw = json.loads(path.read_text(encoding="utf-8"))
        assert raw["name"] == "中文脚本"

    def test_load_missing_file_raises(self, tmp_path: Path):
        with pytest.raises(ep.ScriptError):
            ep.load_script(tmp_path / "nope.json")

    def test_load_broken_json_raises(self, tmp_path: Path):
        bad = tmp_path / "bad.json"
        bad.write_text("{ not json", encoding="utf-8")
        with pytest.raises(ep.ScriptError):
            ep.load_script(bad)

    def test_load_without_events_raises(self, tmp_path: Path):
        bad = tmp_path / "bad2.json"
        bad.write_text('{"name": "x"}', encoding="utf-8")
        with pytest.raises(ep.ScriptError):
            ep.load_script(bad)

    def test_list_scripts_sorted_by_mtime(self, tmp_path: Path):
        first = ep.save_script(tmp_path / "1.json", "1", [ep.make_move_event(0, 1, 1)])
        time.sleep(0.02)
        second = ep.save_script(tmp_path / "2.json", "2", [ep.make_move_event(0, 1, 1)])
        assert ep.list_scripts(tmp_path)[0] == second
        assert first in ep.list_scripts(tmp_path)

    def test_list_scripts_missing_dir(self, tmp_path: Path):
        assert ep.list_scripts(tmp_path / "nope") == []


# ---------------------------------------------------------------------------
# 模式一：原速回放
# ---------------------------------------------------------------------------
class TestTimedPlayback:
    def _make(self, events):
        mouse, keyboard = SpyController(), SpyController("kbd")
        player = MacroPlayer()
        player.set_controllers(mouse_ctl=mouse, keyboard_ctl=keyboard)
        player.load(events, "t")
        return player, mouse, keyboard

    def test_timeline_accuracy(self):
        events = [ep.make_move_event(i * 100, i, i) for i in range(4)]
        player, mouse, _ = self._make(events)
        t0 = time.monotonic()
        assert player.start_timed()
        while player.is_replaying:
            time.sleep(0.005)
        elapsed = time.monotonic() - t0
        assert abs(elapsed - 0.3) < 0.08, f"实测 {elapsed:.3f}s"
        assert mouse.moves() == [(0, 0), (1, 1), (2, 2), (3, 3)]

    def test_speed_scales_timeline(self):
        events = [ep.make_move_event(i * 200, i, i) for i in range(3)]
        player, _, _ = self._make(events)
        t0 = time.monotonic()
        player.start_timed(speed=4.0)
        while player.is_replaying:
            time.sleep(0.005)
        elapsed = time.monotonic() - t0
        assert elapsed < 0.25, f"4 倍速下应明显更快，实测 {elapsed:.3f}s"

    def test_pause_holds_position(self):
        events = [ep.make_move_event(i * 100, i, i) for i in range(8)]
        player, mouse, _ = self._make(events)
        player.start_timed()
        time.sleep(0.15)
        assert player.toggle_pause() is True
        time.sleep(0.08)
        frozen = len(mouse.moves())
        time.sleep(0.25)
        assert len(mouse.moves()) == frozen
        assert player.toggle_pause() is False
        while player.is_replaying:
            time.sleep(0.005)
        assert len(mouse.moves()) == 8

    def test_stop_resets_pointer(self):
        events = [ep.make_move_event(i * 100, i, i) for i in range(20)]
        player, _, _ = self._make(events)
        player.start_timed()
        time.sleep(0.1)
        player.stop()
        assert player.position == 0
        assert not player.is_replaying

    def test_start_from_middle_restores_held_keys(self, sample_events):
        """从中间开始时，之前按下的修饰键要恢复为按住状态。"""
        player, _, keyboard = self._make(sample_events)
        # sample_events 下标 9 是 Shift 按下，其后是 A 按下/释放
        player.start_timed(from_index=10)
        deadline = time.monotonic() + 1.0
        while player.is_replaying and time.monotonic() < deadline:
            time.sleep(0.005)
        actions = keyboard.actions()
        assert ("press", "vk:16") in actions, f"未恢复 Shift：{actions}"

    def test_empty_events_cannot_start(self):
        player = MacroPlayer()
        assert player.start_timed() is False

    def test_finished_callback_reason(self):
        reasons: list[str] = []
        player = MacroPlayer(on_finished=reasons.append)
        player.set_controllers(mouse_ctl=SpyController(), keyboard_ctl=SpyController("kbd"))
        player.load([ep.make_move_event(0, 1, 1)], "t")
        player.start_timed()
        while player.is_replaying:
            time.sleep(0.005)
        time.sleep(0.05)
        assert reasons == ["finished"]

    def test_stop_callback_reason(self):
        reasons: list[str] = []
        player = MacroPlayer(on_finished=reasons.append)
        player.set_controllers(mouse_ctl=SpyController(), keyboard_ctl=SpyController("kbd"))
        player.load([ep.make_move_event(i * 500, i, i) for i in range(10)], "t")
        player.start_timed()
        time.sleep(0.1)
        player.stop()
        time.sleep(0.05)
        assert reasons and reasons[-1] == "stopped"


# ---------------------------------------------------------------------------
# 模式二：单步执行
# ---------------------------------------------------------------------------
class TestStepPlayback:
    def _make(self, events):
        mouse, keyboard = SpyController(), SpyController("kbd")
        player = MacroPlayer()
        player.set_controllers(mouse_ctl=mouse, keyboard_ctl=keyboard)
        player.load(events, "s")
        return player, mouse, keyboard

    def test_step_count_matches_parser(self, sample_events):
        player, _, _ = self._make(sample_events)
        assert player.step_total == len(ep.build_steps(sample_events))

    def test_step_next_advances_pointer(self, sample_events):
        player, _, _ = self._make(sample_events)
        assert player.step_index == 0
        assert player.step_next() == 1
        assert player.step_next() == 2
        assert player.step_index == 2

    def test_move_step_only_injects_final_point(self, sample_events):
        player, mouse, _ = self._make(sample_events)
        player.step_next()
        assert mouse.moves() == [(300, 400)]

    def test_click_step_injects_press_then_release(self, sample_events):
        player, mouse, _ = self._make(sample_events)
        player.step_next()
        mouse.mouse_actions.clear()
        player.step_next()
        assert mouse.mouse_actions == [("press", "left"), ("release", "left")]

    def test_key_step_injects_press_and_release(self, sample_events):
        """合并后的键盘步骤必须把「按下 + 释放」都发出去，否则会卡键。"""
        player, _, keyboard = self._make(sample_events)
        # 新分组下第 5 步是「键盘 A 按下并释放」（下标 4）
        assert player.steps[4].kind == "key"
        assert player.steps[4].event_count == 2
        player.run_step_at(4)
        assert keyboard.actions() == [("press", "vk:65"), ("release", "vk:65")]

    def test_step_prev_moves_back_and_reexecutes(self, sample_events):
        """回退 = 指针**真正后退一格**，并重新执行回退后所在的那一步。

        旧实现会把指针加回原值（净位移 0），于是「上一步」原地重放同一步、
        连按毫无变化、看起来像热键失效；本用例守住修复后的语义。
        """
        player, _, keyboard = self._make(sample_events)
        player.run_step_at(3)   # 步骤 4：滚轮
        player.run_step_at(4)   # 步骤 5：键盘 A 按下并释放
        assert player.step_index == 5
        keyboard.log.clear()
        assert player.step_prev() == 4      # 指针真正退回 4（不再原地不动）
        assert player.step_index == 4
        # 重新执行的是回退后所在的「步骤 4：滚轮」，不再重放键盘 A
        assert keyboard.actions() == []

    def test_step_prev_walks_back_to_start(self, sample_events):
        """连按回退可一路退到 0；到 0 后继续调用返回 None。"""
        player, _, _ = self._make(sample_events)
        for _ in range(3):
            player.step_next()
        assert player.step_index == 3
        assert player.step_prev() == 2
        assert player.step_prev() == 1
        assert player.step_prev() == 0
        assert player.step_prev() is None
        assert player.step_index == 0

    def test_step_prev_at_start_returns_none(self, sample_events):
        player, _, _ = self._make(sample_events)
        assert player.step_prev() is None

    def test_step_reset(self, sample_events):
        player, _, _ = self._make(sample_events)
        player.step_next()
        player.step_next()
        assert player.step_reset() == 0
        assert player.step_index == 0

    def test_end_of_sequence(self, sample_events):
        player, _, _ = self._make(sample_events)
        while player.step_next() is not None:
            pass
        assert player.step_index == player.step_total
        assert player.step_next() is None

    def test_run_step_at_out_of_range(self, sample_events):
        player, _, _ = self._make(sample_events)
        assert player.run_step_at(999) is None
        assert player.run_step_at(-1) is None

    def test_composite_key_order(self, sample_events):
        """组合键合并后：#6 一次触发 Shift+A，顺序必须是 按下修饰 → 按下目标 → 释放目标 → 释放修饰。"""
        player, _, keyboard = self._make(sample_events)
        player.step_reset()
        player.run_step_at(5)   # 步骤 6：组合键 Shift+A
        assert keyboard.actions() == [
            ("press", "vk:16"),                            # Shift 按下
            ("press", "vk:65"), ("release", "vk:65"),      # A 按下 + 释放
            ("release", "vk:16"),                          # Shift 释放
        ], keyboard.actions()

    def test_key_sequence_step_indices(self, sample_events):
        """键盘步骤序列：合并后仍严格保持 按下 -> 释放 的配对顺序。"""
        player, _, keyboard = self._make(sample_events)
        expected = [
            ("press", "vk:65"), ("release", "vk:65"),    # A 按下并释放（合并）
            ("press", "vk:16"),                           # 组合键 Shift+A：Shift 按下
            ("press", "vk:65"), ("release", "vk:65"),    # A 按下 + 释放
            ("release", "vk:16"),                         # Shift 释放
        ]
        player.step_reset()
        keyboard.log.clear()
        while player.step_next() is not None:
            pass
        assert [entry for entry in keyboard.actions()] == expected, keyboard.actions()

    def test_merged_step_has_no_stuck_key(self, sample_events):
        """合并步骤执行完毕后，每个按下都必须有对应的释放（不卡键）。"""
        player, _, keyboard = self._make(sample_events)
        player.step_reset()
        while player.step_next() is not None:
            pass
        held: set[str] = set()
        for action, token in keyboard.actions():
            if action == "press":
                held.add(token)
            else:
                held.discard(token)
        assert held == set(), f"以下按键没有释放：{held}"

    def test_empty_steps_error_callback(self):
        errors: list[str] = []
        player = MacroPlayer(on_error=errors.append)
        player.set_controllers(mouse_ctl=SpyController(), keyboard_ctl=SpyController("kbd"))
        assert player.step_next() is None
        assert errors


# ---------------------------------------------------------------------------
# 忽略自身事件
# ---------------------------------------------------------------------------
class TestExecutionFlag:
    def test_flag_true_during_injection(self):
        player = MacroPlayer()
        mouse = SpyController()
        samples: list[bool] = []
        original = mouse.press

        def probe(key):
            samples.append(player.is_executing)
            original(key)

        mouse.press = probe
        player.set_controllers(mouse_ctl=mouse, keyboard_ctl=SpyController("kbd"))
        player.load([ep.make_click_event(0, "press", "left", 1, 1)], "f")
        player.step_next()
        assert samples == [True]

    def test_flag_false_after_injection(self):
        player = MacroPlayer()
        player.set_controllers(mouse_ctl=SpyController(), keyboard_ctl=SpyController("kbd"))
        player.load([ep.make_move_event(0, 1, 1)], "f")
        player.step_next()
        # 注入刚结束的一小段仍算「自身事件」：事件抵达钩子是异步的，
        # 这段尾巴防止迟到事件被录成新步骤（见 _INJECT_TAIL_S）
        _wait_tail()
        assert player.is_executing is False

    def test_tail_covers_late_events(self):
        """注入刚结束仍在尾巴窗口内：迟到的事件必须仍被认作自身事件。"""
        player = MacroPlayer()
        player.set_controllers(mouse_ctl=SpyController(), keyboard_ctl=SpyController("kbd"))
        player.load([ep.make_click_event(0, "press", "left", 1, 1)], "f")
        player.step_next()
        assert player.is_executing is True          # 尾巴内
        _wait_tail()
        assert player.is_executing is False         # 尾巴外

    def test_recorder_skips_while_executing(self):
        recorded: list[dict] = []
        recorder = Recorder(is_executing=lambda: True, on_event=recorded.append)
        recorder._recording = True
        recorder._t0 = time.monotonic()
        recorder._handle_press(type("K", (), {"vk": 65, "char": None})())
        recorder._handle_move(10, 10)
        recorder._handle_click(1, 1, None, True)
        recorder._handle_scroll(0, 0, 0, -1)
        assert recorded == []

    def test_nested_guard_returns_to_false(self):
        player = MacroPlayer()
        mouse = SpyController()
        depth: list[bool] = []
        original = mouse.press

        def probe(key):
            depth.append(player.is_executing)
            original(key)

        mouse.press = probe
        player.set_controllers(mouse_ctl=mouse, keyboard_ctl=SpyController("kbd"))
        player.load([ep.make_click_event(0, "press", "left", 1, 1)], "f")
        player.step_next()
        player.step_next()
        _wait_tail()
        assert player.is_executing is False


# ---------------------------------------------------------------------------
# 录制器内部逻辑（不依赖真实钩子）
# ---------------------------------------------------------------------------
class TestRecorderInternals:
    def _recorder(self, **kwargs):
        rec = Recorder(is_executing=kwargs.pop("is_executing", lambda: False), **kwargs)
        rec._recording = True
        rec._t0 = time.monotonic()
        rec.move_min_interval_ms = 50
        rec.move_min_distance_px = 2
        return rec

    def test_jitter_filtered(self):
        rec = self._recorder()
        rec._handle_move(100, 100)
        rec._handle_move(101, 100)   # 间隔极小、位移 1px -> 丢弃
        events = rec.get_events()
        assert len(events) == 1
        assert (events[0]["x"], events[0]["y"]) == (100, 100)

    def test_large_move_kept(self):
        rec = self._recorder()
        rec._handle_move(100, 100)
        rec._handle_move(140, 160)   # 位移足够大 -> 保留
        assert len(rec.get_events()) == 2

    def test_slow_small_move_kept(self):
        rec = self._recorder()
        rec._handle_move(100, 100)
        rec._last_move = (time.monotonic() - 0.5, 100, 100)   # 模拟 500ms 前的移动
        rec._handle_move(101, 100)
        assert len(rec.get_events()) == 2

    def test_same_coord_move_dropped(self):
        """同坐标的重复 move 事件（pynput 在按钮状态变化时发出）必须丢弃，
        否则会在点击的按下与释放之间插入一条独立的 move 步骤。"""
        from pynput import mouse as ms

        rec = self._recorder()
        rec._handle_move(57, 159)
        rec._last_move = (time.monotonic() - 0.4, 57, 159)   # 400ms 前到达 (57,159)
        rec._handle_click(57, 159, ms.Button.left, True)     # 按下
        rec._handle_move(57, 159)                             # 按钮状态变化触发的同坐标 move
        rec._handle_click(57, 159, ms.Button.left, False)    # 释放
        events = rec.get_events()
        moves = [e for e in events if e["type"] == "mouse_move"]
        assert len(moves) == 1, f"同坐标 move 应被过滤，实际 {len(moves)} 条"

    def test_click_recorded_as_press_release(self):
        from pynput import mouse as ms

        rec = self._recorder()
        rec._handle_click(10, 20, ms.Button.left, True)
        rec._handle_click(10, 20, ms.Button.left, False)
        events = rec.get_events()
        assert [e["action"] for e in events] == ["press", "release"]
        assert events[0]["button"] == "left"

    def test_all_buttons_mapped(self):
        from pynput import mouse as ms

        rec = self._recorder()
        for button, name in ((ms.Button.left, "left"), (ms.Button.right, "right"),
                             (ms.Button.middle, "middle")):
            rec._handle_click(0, 0, button, True)
        assert [e["button"] for e in rec.get_events()] == ["left", "right", "middle"]

    def test_scroll_recorded(self):
        rec = self._recorder()
        rec._handle_scroll(5, 6, 0, -3)
        event = rec.get_events()[0]
        assert event["type"] == "mouse_scroll"
        assert event["dy"] == -3

    def test_timestamps_are_relative_and_increasing(self):
        rec = self._recorder()
        rec._handle_move(1, 1)
        time.sleep(0.05)
        rec._handle_move(100, 100)
        times = [e["t"] for e in rec.get_events()]
        assert times[0] >= 0
        assert times[1] > times[0]

    def test_key_token_roundtrip(self):
        from pynput import keyboard as kb

        key = parse_key("f9")
        assert key is not None, "F9 应能被解析成 pynput 按键对象"
        token, vk = key_to_token(key)
        restored = token_to_key(token, vk)
        assert restored == key

    def test_special_key_token_roundtrip(self):
        from pynput import keyboard as kb

        # pynput 的 Key 枚举在 Windows 上没有 vk，使用枚举名作为标识
        token, vk = key_to_token(kb.Key.page_down)
        assert token == "page_down"
        assert vk is None
        assert token_to_key(token, vk) == kb.Key.page_down

    def test_special_key_token_with_vk(self):
        from pynput import keyboard as kb

        token, vk = key_to_token(kb.KeyCode.from_vk(34))
        assert token == "vk:34"
        assert token_to_key(token, vk) == kb.KeyCode.from_vk(34)

    def test_char_key_token(self):
        from pynput import keyboard as kb

        token, vk = key_to_token(kb.KeyCode.from_char("a"))
        restored = token_to_key(token, vk)
        assert getattr(restored, "char", None) == "a" or getattr(restored, "vk", None) is not None

    def test_executing_flag_error_is_treated_as_not_executing(self):
        """标志位读取失败必须按“未执行”处理，避免把用户操作整段吞掉。"""
        recorded: list[dict] = []
        rec = self._recorder(on_event=recorded.append)
        rec._is_executing = lambda: (_ for _ in ()).throw(RuntimeError("boom"))
        rec._handle_move(1, 1)
        assert len(recorded) == 1


class TestRecorderPause:
    """录制暂停/继续：丢弃暂停期间的输入，并从后续时间戳扣除暂停时长。"""

    def _rec(self):
        rec = Recorder(is_executing=lambda: False)
        rec._recording = True
        rec._t0 = time.monotonic()
        return rec

    def test_pause_drops_events(self):
        from pynput import mouse as ms

        rec = self._rec()
        rec._handle_move(10, 10)
        assert rec.pause() is True
        rec._handle_move(500, 500)                      # 暂停期间 -> 丢弃
        rec._handle_click(500, 500, ms.Button.left, True)
        from pynput import keyboard as kb
        rec._handle_press(kb.KeyCode.from_vk(65))
        events = rec.get_events()
        assert len(events) == 1
        assert (events[0]["x"], events[0]["y"]) == (10, 10)

    def test_pause_idempotent(self):
        rec = self._rec()
        assert rec.pause() is True
        assert rec.pause() is False          # 重复暂停无副作用

    def test_resume_without_pause_is_noop(self):
        rec = self._rec()
        assert rec.resume() is False

    def test_resume_keeps_recording_and_appends(self):
        rec = self._rec()
        rec._handle_move(10, 10)
        rec.pause()
        rec.resume()
        assert rec.is_paused is False
        assert rec._recording is True
        rec._handle_move(20, 20)
        assert len(rec.get_events()) == 2

    def test_pause_time_excluded_from_timestamps(self):
        """恢复后的事件时间戳必须无缝衔接，暂停时长像凭空消失一样。"""
        rec = self._rec()
        rec._handle_move(10, 10)
        # 模拟 2 秒暂停
        rec.pause()
        fake_now = rec.pause_start_time + 2.0
        rec.resume()
        rec.total_paused_time = 2.0  # 手动固定暂停时长，避免依赖真实计时
        rec._handle_move(20, 20)
        events = rec.get_events()
        # 恢复后的时间戳应只比第一条略大，而不含那 2 秒暂停
        assert events[1]["t"] - events[0]["t"] < 1000
        assert rec.elapsed_ms() < 1000

    def test_stop_while_paused_clears_pause_state(self):
        rec = self._rec()
        rec._handle_move(10, 10)
        rec.pause()
        rec.stop()
        assert rec.is_paused is False
        assert rec.is_recording is False

    def test_f11_is_ignored_by_default(self):
        from pynput import keyboard as kb

        rec = self._rec()
        rec._handle_press(kb.Key.f11)
        rec._handle_release(kb.Key.f11)
        assert rec.get_events() == []



# ---------------------------------------------------------------------------
# 热键管理
# ---------------------------------------------------------------------------
class TestHotkeyManager:
    def test_parse_named_keys(self):
        assert parse_key("f9") is not None
        assert parse_key("page_down") is not None
        assert parse_key("home") is not None
        assert parse_key("a") is not None
        assert parse_key("这不是键") is None
        assert parse_key("") is None

    def test_normalize_and_display(self):
        assert normalize_token("PgDn") == "page_down"
        assert normalize_token("F9") == "f9"
        assert display_name("page_up") == "PageUp"
        assert display_name("f9") == "F9"
        assert display_name("a") == "A"

    def test_register_all_reports_failures(self):
        mgr = HotkeyManager()
        failed = mgr.register_all({"play_toggle": "f6", "bad": "这不是键"})
        assert failed == ["bad"]
        assert mgr.binding_display("play_toggle") == "F6"

    def test_duplicate_detection(self):
        mgr = HotkeyManager()
        mgr.register_all({"play_toggle": "f6", "pause_toggle": "f7"})
        assert mgr.duplicate_actions("play_toggle", "f6") == []
        assert mgr.duplicate_actions("play_toggle", "f7") == ["pause_toggle"]

    def test_callback_dispatch_and_guard(self):
        fired: list[str] = []
        executing = {"value": False}
        mgr = HotkeyManager(is_executing=lambda: executing["value"])
        mgr.register_all({"play_toggle": "f6"})
        mgr.set_callback("play_toggle", lambda: fired.append("play"))

        key = parse_key("f6")
        mgr._on_press(key)
        assert fired == ["play"]

        executing["value"] = True     # 程序自己注入的按键必须被忽略
        mgr._on_press(key)
        assert fired == ["play"]

    def test_injected_key_does_not_fire_hotkey(self):
        """注入的按键不能碰巧命中单键热键（快捷输入敲 'a' 时 Hotkey=a 会误触）。"""
        fired: list[str] = []
        mgr = HotkeyManager(is_executing=lambda: False)
        mgr.register_all({"play_toggle": "a"})
        mgr.set_callback("play_toggle", lambda: fired.append("play"))

        key = parse_key("a")
        mgr._on_press(key, True)          # injected=True -> 忽略
        assert fired == []

        mgr._on_press(key, False)         # 真实按键 -> 触发
        assert fired == ["play"]

    def test_callback_exception_does_not_crash_listener(self):
        mgr = HotkeyManager()
        mgr.register_all({"play_toggle": "f6"})

        def boom():
            raise RuntimeError("boom")

        mgr.set_callback("play_toggle", boom)
        mgr._on_press(parse_key("f6"))   # 不应抛出

    def test_unknown_key_ignored(self):
        mgr = HotkeyManager()
        mgr.register_all({"play_toggle": "f6"})
        mgr._on_press(parse_key("a"))    # 未绑定，不应出错

    def test_set_binding_bad_token(self):
        mgr = HotkeyManager()
        assert mgr.set_binding("play_toggle", "这不是键") is False
        assert mgr.set_binding("play_toggle", "f6") is True


# ---------------------------------------------------------------------------
# 第四阶段：热键独占
# ---------------------------------------------------------------------------
class TestKeyToVk:
    def test_function_keys(self):
        from core.hotkey_manager import key_to_vk

        assert key_to_vk("f6") == 0x75      # VK_F6
        assert key_to_vk("f8") == 0x77      # VK_F8
        assert key_to_vk("f9") == 0x78      # VK_F9
        assert key_to_vk("f11") == 0x7A     # VK_F11

    def test_navigation_keys(self):
        from core.hotkey_manager import key_to_vk

        assert key_to_vk("page_down") == 0x22
        assert key_to_vk("page_up") == 0x21
        assert key_to_vk("home") == 0x24
        assert key_to_vk("down") == 0x28

    def test_char_keys(self):
        from core.hotkey_manager import key_to_vk

        assert key_to_vk("a") == 0x41
        assert key_to_vk("A") == 0x41
        assert key_to_vk("1") == 0x31
        assert key_to_vk("space") == 0x20

    def test_explicit_vk_token(self):
        from core.hotkey_manager import key_to_vk

        assert key_to_vk("vk:114") == 114

    def test_unknown_token(self):
        from core.hotkey_manager import key_to_vk

        assert key_to_vk("这不是键") is None
        assert key_to_vk("") is None


class TestRecordStartHotkey:
    """开始录制热键（默认 F12）：默认绑定与旧配置兼容。"""

    def test_default_binding_is_f12(self):
        assert DEFAULT_HOTKEYS["record_start"] == "f12"
        label, describe = HOTKEY_LABELS["record_start"]
        assert label == "开始录制"
        assert "开始录制" in describe
        assert parse_key("f12") is not None

    def test_start_key_is_not_a_stop_or_pause_duplicate(self):
        """三个录制控制键不能撞车，否则按一下会触发两个动作。"""
        trio = [DEFAULT_HOTKEYS[k] for k in
                ("record_start", "record_stop", "record_pause")]
        assert len(set(trio)) == 3

    def test_old_config_without_record_start_stays_unbound(self, tmp_path: Path):
        """老配置里没有的键**不会被补默认值**（2026-11-13 起出厂一个键都不绑）。

        以前这里断言「缺的键补成 F12」。改成「快捷键方案」之后这条规则反过来了：
        配置里没有就是没绑，凭空补一个等于替用户占键。
        """
        path = tmp_path / "config.json"
        path.write_text(json.dumps(
            {"hotkeys": {"record_stop": "f10", "play_toggle": "f6"}},
            ensure_ascii=False), encoding="utf-8")
        cfg = Config(path)
        assert cfg.hotkey("record_start") == ""        # 没配过 = 没绑
        assert cfg.hotkey("record_stop") == "f10"      # 用户改过的键原样保留
        assert cfg.hotkey_profile == ""                # 还没有套

    def test_migrate_old_bindings_into_profile(self, tmp_path: Path):
        """老配置（有绑定、没套）启动时被存成「我的热键」套。"""
        path = tmp_path / "config.json"
        path.write_text(json.dumps(
            {"hotkeys": {"record_stop": "f10", "play_toggle": "f6"}}),
            encoding="utf-8")
        cfg = Config(path)
        assert cfg.migrate_hotkey_profile() is True
        item = cfg.current_hotkey_set()
        assert item is not None and item.name == "我的热键"
        assert item.hotkeys == {"record_stop": "f10", "play_toggle": "f6"}
        # 幂等：再跑一次什么都不做
        assert cfg.migrate_hotkey_profile() is False

    def test_migrate_noop_for_factory_default(self, tmp_path: Path):
        """出厂配置（一个键都没绑）不该凭空造出套文件。"""
        cfg = Config(tmp_path / "config.json")
        assert cfg.migrate_hotkey_profile() is False
        assert cfg.hotkey_profile == ""
        assert not (tmp_path / "hotkey_sets").exists()

    def test_poll_recorder_accepts_start_vk(self):
        """兼容通道要能接收开始键的 VK，录制中把它跳过而不是录成一步。"""
        rec = PollRecorder()
        assert rec.start_vk == 0x7B                     # 默认 F12
        assert rec.start(t0=time.monotonic(), start_vk=0x74) is True
        try:
            assert rec.start_vk == 0x74
        finally:
            rec.stop()


class TestHotkeyExclusiveMode:
    """独占模式：命中热键要吞掉事件，且放行其它键与自身注入。"""

    def test_vkmap_built_from_bindings(self):
        mgr = HotkeyManager(exclusive=True)
        mgr.register_all({"play_toggle": "f6", "play_stop": "f8",
                          "step_next": "page_down"})
        assert mgr._vkmap == {0x75: "play_toggle", 0x77: "play_stop",
                              0x22: "step_next"}

    def test_should_block_registered_hotkey(self):
        mgr = HotkeyManager(exclusive=True)
        mgr.register_all({"play_toggle": "f6"})
        assert mgr._should_block_vk(0x75) is True
        assert mgr._should_block_vk(0x41) is False      # A 没绑定

    def test_should_not_block_while_executing(self):
        """程序自己注入的按键不能被吞，否则键盘会失效。"""
        executing = {"value": True}
        mgr = HotkeyManager(is_executing=lambda: executing["value"], exclusive=True)
        mgr.register_all({"play_toggle": "f6"})
        assert mgr._should_block_vk(0x75) is False
        executing["value"] = False
        assert mgr._should_block_vk(0x75) is True

    def test_exclusive_flag_reflects_config(self):
        assert HotkeyManager().exclusive is False
        assert HotkeyManager(exclusive=True).exclusive is True

    def test_set_exclusive_switches_mode(self):
        mgr = HotkeyManager()
        assert mgr.set_exclusive(True) is True
        assert mgr.exclusive is True
        assert mgr.set_exclusive(False) is False
        assert mgr.exclusive is False

    def test_on_hook_hotkey_dispatches_callback(self):
        fired: list[str] = []
        mgr = HotkeyManager(exclusive=True)
        mgr.register_all({"play_toggle": "f6"})
        mgr.set_callback("play_toggle", lambda: fired.append("play"))
        mgr._on_hook_hotkey(0x75)
        assert fired == ["play"]
        mgr._on_hook_hotkey(0x41)      # 未绑定
        assert fired == ["play"]

    def test_on_hook_hotkey_exception_is_contained(self):
        mgr = HotkeyManager(exclusive=True)
        mgr.register_all({"play_toggle": "f6"})
        mgr.set_callback("play_toggle", lambda: (_ for _ in ()).throw(RuntimeError()))
        mgr._on_hook_hotkey(0x75)      # 不应抛出，否则会中断钩子链


@pytest.mark.skipif(not hook_supported(), reason="仅 Windows 支持低级键盘钩子")
class TestKeyboardHook:
    """真实安装钩子，验证返回值语义（1 = 吞掉，0 = 放行）。"""

    @staticmethod
    def _call(hook, vk: int, flags: int = 0, msg: int = WM_KEYDOWN,
              extra: int = 0) -> int:
        """用构造的 KBDLLHOOKSTRUCT 直接调用钩子过程。"""
        struct = KBDLLHOOKSTRUCT(vkCode=vk, scanCode=0, flags=flags,
                                 time=0, dwExtraInfo=extra)
        lp = ctypes.cast(ctypes.pointer(struct), ctypes.c_void_p).value
        return hook._hook_proc(HC_ACTION, msg, lp)

    def test_blocks_registered_key(self):
        hits: list[int] = []
        hook = KeyboardHook(on_hotkey=hits.append, should_block=lambda vk: vk == 0x75)
        assert hook.start(), hook.last_error
        try:
            assert self._call(hook, 0x75) == 1, "命中的热键必须被吞掉"
            assert hits == [0x75]
            assert self._call(hook, 0x75, msg=WM_KEYUP) == 1
            assert hits == [0x75], "抬起不应重复触发动作"
        finally:
            hook.stop()

    def test_passes_unregistered_key(self):
        hook = KeyboardHook(on_hotkey=lambda vk: None, should_block=lambda vk: vk == 0x75)
        assert hook.start(), hook.last_error
        try:
            assert self._call(hook, 0x41) == 0, "未绑定的键必须放行"
        finally:
            hook.stop()

    def test_passes_own_injected_key(self):
        """本程序自己注入的按键必须放行，否则回放/快捷输入会再次触发热键。"""
        hook = KeyboardHook(on_hotkey=lambda vk: None, should_block=lambda vk: vk == 0x75)
        assert hook.start(), hook.last_error
        try:
            assert self._call(hook, 0x75, flags=LLKHF_INJECTED,
                              extra=INJECT_TAG) == 0
        finally:
            hook.stop()

    def test_blocks_foreign_injected_key(self):
        """★ 别人注入的按键要当作真人按键处理（2026-11-12 实测）。

        QQ 游戏大厅登录框在前台时，物理按下的 F2 到达钩子时带着
        ``LLKHF_INJECTED`` 和 ``dwExtraInfo=0x21``——有一层安全输入组件把真人
        按键重新注入了。若按 ``LLKHF_INJECTED`` 一刀切放行，热键永远等不到，
        现象就是「按了没反应、日志一行没有」。
        """
        hits: list[int] = []
        hook = KeyboardHook(on_hotkey=hits.append, should_block=lambda vk: vk == 0x71)
        assert hook.start(), hook.last_error
        try:
            assert self._call(hook, 0x71, flags=LLKHF_INJECTED, extra=0x21) == 1
            assert hits == [0x71]
        finally:
            hook.stop()

    def test_lower_il_injected_key_participates(self):
        """★ 更低权限进程注入的事件要**当成真人按键**（2026-11-12 19:24 实测）。

        宏匠以管理员运行、QQ 以普通权限运行时，QQ 的安全输入组件把真人按下的
        F2 重发出来会带 ``LLKHF_LOWER_IL_INJECTED``（``flags=0x12``）。
        旧规则「LOWER_IL 一律放行」于是把真人按键放走了——热键时灵时不灵，
        日志一片空白。现在只看 ``dwExtraInfo`` 里的自己的标记。
        """
        hits: list[int] = []
        hook = KeyboardHook(on_hotkey=hits.append, should_block=lambda vk: vk == 0x75)
        assert hook.start(), hook.last_error
        try:
            flags = LLKHF_INJECTED | LLKHF_LOWER_IL_INJECTED
            assert self._call(hook, 0x75, flags=flags, extra=0x21) == 1
            assert hits == [0x75]
            # 带自己标记的仍然放行
            assert self._call(hook, 0x75, flags=flags, extra=INJECT_TAG) == 0
            assert hits == [0x75]
        finally:
            hook.stop()

    def test_protected_keys_never_blocked(self):
        """Win / Esc 永远放行，避免把系统锁死。"""
        hook = KeyboardHook(on_hotkey=lambda vk: None, should_block=lambda vk: True)
        assert hook.start(), hook.last_error
        try:
            for vk in (0x5B, 0x5C, 0x1B):
                assert self._call(hook, vk) == 0, f"vk={vk} 不应被独占"
        finally:
            hook.stop()

    def test_stop_uninstalls_hook(self):
        hook = KeyboardHook()
        assert hook.start(), hook.last_error
        assert hook.hook_alive()
        hook.stop()
        assert not hook.is_running
        assert not hook.hook_alive(), "卸载后钩子必须失效，系统键盘恢复正常"

    def test_blocked_count_tracks_hits(self):
        hook = KeyboardHook(on_hotkey=lambda vk: None, should_block=lambda vk: vk == 0x75)
        assert hook.start(), hook.last_error
        try:
            for _ in range(3):
                self._call(hook, 0x75)
            self._call(hook, 0x41)
            assert hook.blocked_count == 3
        finally:
            hook.stop()

    def test_start_reports_failure_without_leaking(self):
        """重复 start 不应重复安装；stop 之后可以再 start。"""
        hook = KeyboardHook()
        assert hook.start()
        assert hook.start() is True       # 幂等
        hook.stop()
        assert hook.start()               # 可以重新装
        hook.stop()


class TestHotkeyPassthroughRule:
    """放行判定（纯函数，不起钩子）：**只按 dwExtraInfo 认领自己注入的**。"""

    def test_own_injection_passes(self):
        assert should_passthrough(LLKHF_INJECTED, INJECT_TAG) is True

    def test_foreign_injection_is_treated_as_real_key(self):
        assert should_passthrough(LLKHF_INJECTED, 0x21) is False

    def test_hardware_key_is_treated_as_real_key(self):
        assert should_passthrough(0, 0) is False

    def test_lower_il_injection_is_treated_as_real_key(self):
        """★ 2026-11-12 19:24 实测（用户真机日志）：

        QQ 登录框把真人按下的 F2 重发成
        ``flags=0x12``（``INJECTED|LOWER_IL_INJECTED``）``extra=0x21``。
        宏匠是管理员、QQ 是普通权限，所以「更低权限注入」这个标志位反而
        标在了**真人按键的重发件**上。旧规则「LOWER_IL 一律放行」把它放走，
        热键永远不触发，日志里连一行快捷输入都没有。
        """
        assert should_passthrough(LLKHF_LOWER_IL_INJECTED, 0) is False
        assert should_passthrough(
            LLKHF_INJECTED | LLKHF_LOWER_IL_INJECTED, 0x21) is False

    def test_lower_il_still_respects_own_tag(self):
        """带自己标记的仍然放行（高位脏数据不影响）。"""
        assert should_passthrough(
            LLKHF_INJECTED | LLKHF_LOWER_IL_INJECTED, INJECT_TAG) is True

    def test_tag_survives_high_bits(self):
        """dwExtraInfo 是 64 位指针宽度：高位垃圾不能把标记弄丢。"""
        assert should_passthrough(LLKHF_INJECTED, INJECT_TAG | (0xDEAD << 32)) is True


class TestExclusiveFallback:
    """独占启动失败时必须退化到普通监听，而不是让热键彻底失效。"""

    def test_manager_falls_back_when_hook_unavailable(self, monkeypatch):
        import core.hotkey_manager as hm

        monkeypatch.setattr(hm, "hook_supported", lambda: False)
        mgr = HotkeyManager(exclusive=True)
        mgr.register_all({"play_toggle": "f6"})
        assert mgr.start() is False
        assert "不支持" in mgr._last_error

        # 退化到普通模式后必须能正常启动
        mgr.set_exclusive(False)
        assert mgr.start() is True
        assert mgr.is_running
        mgr.stop()


# ---------------------------------------------------------------------------
# 第五阶段：组合键与双击/三击智能合并
# ---------------------------------------------------------------------------
def _key(t: int, action: str, vk: int) -> dict:
    return ep.make_key_event(t, action, f"vk:{vk}", vk)


def _click(t: int, action: str, button: str = "left",
           x: int = 100, y: int = 200) -> dict:
    return ep.make_click_event(t, action, button, x, y)


class TestComboMerging:
    def test_single_modifier_combo(self):
        events = [_key(0, "press", 17), _key(15, "press", 86),
                  _key(60, "release", 86), _key(75, "release", 17)]
        steps = ep.build_steps(events)
        assert len(steps) == 1
        step = steps[0]
        assert step.kind == "combo"
        assert step.description == "组合键 Ctrl+V"
        assert step.modifiers == ["Ctrl"]
        assert step.target_key == "V"
        assert step.event_count == 4
        assert [e["action"] for e in step.events] == ["press", "press", "release", "release"]

    def test_multi_modifier_combo(self):
        events = [_key(0, "press", 17), _key(10, "press", 16),
                  _key(25, "press", 83), _key(70, "release", 83),
                  _key(85, "release", 16), _key(95, "release", 17)]
        steps = ep.build_steps(events)
        assert len(steps) == 1
        assert steps[0].description == "组合键 Ctrl+Shift+S"
        assert steps[0].modifiers == ["Ctrl", "Shift"]
        assert steps[0].target_key == "S"

    def test_alt_combo(self):
        events = [_key(0, "press", 18), _key(10, "press", 115),
                  _key(50, "release", 115), _key(60, "release", 18)]
        steps = ep.build_steps(events)
        assert steps[0].description == "组合键 Alt+F4"

    def test_win_combo(self):
        events = [_key(0, "press", 0x5B), _key(10, "press", 69),
                  _key(50, "release", 69), _key(60, "release", 0x5B)]
        steps = ep.build_steps(events)
        assert steps[0].description == "组合键 Win+E"

    def test_combo_disabled(self):
        events = [_key(0, "press", 17), _key(15, "press", 86),
                  _key(60, "release", 86), _key(75, "release", 17)]
        steps = ep.build_steps(events, ep.MergeOptions(combo=False))
        assert [s.kind for s in steps] == ["key", "key", "key"]
        assert steps[0].description == "键盘 Ctrl 按下"

    def test_incomplete_combo_not_merged(self):
        """修饰键没有释放（或按下顺序不对）时不合并，保持真实时序。"""
        events = [_key(0, "press", 17), _key(15, "press", 86),
                  _key(60, "release", 86)]
        steps = ep.build_steps(events)
        assert all(s.kind != "combo" for s in steps), [s.description for s in steps]

    def test_interleaved_event_blocks_combo(self):
        """修饰键与目标键之间夹了鼠标事件 -> 不合并（避免打乱时序）。"""
        events = [_key(0, "press", 17), _click(8, "press"),
                  _click(20, "release"), _key(30, "press", 86),
                  _key(60, "release", 86), _key(75, "release", 17)]
        steps = ep.build_steps(events)
        assert all(s.kind != "combo" for s in steps)
        # 点击本身仍然正常合并
        assert any(s.kind == "click" for s in steps)

    def test_combo_timestamps_preserved(self):
        """组合键内部时间戳必须原样保留（模式一按原速回放）。"""
        events = [_key(100, "press", 17), _key(115, "press", 86),
                  _key(160, "release", 86), _key(175, "release", 17)]
        step = ep.build_steps(events)[0]
        assert [e["t"] for e in step.events] == [100, 115, 160, 175]


class TestMultiClickMerging:
    def test_double_click(self):
        events = [_click(0, "press"), _click(40, "release"),
                  _click(120, "press"), _click(160, "release")]
        steps = ep.build_steps(events)
        assert len(steps) == 1
        assert steps[0].kind == "multi"
        assert steps[0].description == "鼠标双击 (100, 200)"
        assert steps[0].click_count == 2
        assert steps[0].event_count == 4

    def test_triple_click(self):
        events = [_click(0, "press"), _click(40, "release"),
                  _click(120, "press"), _click(160, "release"),
                  _click(240, "press"), _click(280, "release")]
        steps = ep.build_steps(events)
        assert len(steps) == 1
        assert steps[0].description == "鼠标三击 (100, 200)"
        assert steps[0].click_count == 3

    @pytest.mark.parametrize("count", [4, 5, 6, 8, 12, 20])
    def test_unlimited_click_count_merges_into_one_step(self, count):
        """N >= 2 必须整体合并为一步（不设上限）。

        上限 3 会拆出「三击 + 单击」，模式二两次热键之间的延迟必然超过
        系统连击窗口，第 4 次点击永远不会被识别成连击 —— 正是要避免的情况。
        """
        events: list[dict] = []
        for i in range(count):
            events += [_click(i * 120, "press"), _click(i * 120 + 40, "release")]
        steps = ep.build_steps(events)
        assert len(steps) == 1, f"{count} 连击被拆成了 {len(steps)} 步"
        assert steps[0].kind == "multi"
        assert steps[0].click_count == count
        assert steps[0].event_count == count * 2
        assert sum(s.event_count for s in steps) == len(events)
        expected = ("鼠标双击" if count == 2 else
                    "鼠标三击" if count == 3 else f"鼠标连击{count}次")
        assert steps[0].description == f"{expected} (100, 200)"

    def test_many_clicks_no_event_loss(self):
        """大量连击也不能丢事件。"""
        events: list[dict] = []
        for i in range(40):
            events += [_click(i * 60, "press"), _click(i * 60 + 30, "release")]
        steps = ep.build_steps(events)
        assert len(steps) == 1
        assert steps[0].click_count == 40
        assert sum(s.event_count for s in steps) == 80

    def test_click_verb_wording(self):
        assert ep.click_verb(1) == "单击"
        assert ep.click_verb(2) == "双击"
        assert ep.click_verb(3) == "三击"
        assert ep.click_verb(4) == "连击4次"
        assert ep.click_verb(10) == "连击10次"

    def test_click_count_from_events(self):
        events = [_click(0, "press"), _click(40, "release"),
                  _click(120, "press"), _click(160, "release")]
        assert ep.click_count_from_events(events) == 2

    def test_gap_too_large_not_merged(self):
        events = [_click(0, "press"), _click(40, "release"),
                  _click(900, "press"), _click(940, "release")]
        steps = ep.build_steps(events)
        assert [s.kind for s in steps] == ["click", "click"]

    def test_long_click_chain_breaks_at_slow_gap(self):
        """6 次点击中第 3 次间隔过大 -> 断链成 2 连击 + 4 连击（不设上限）。"""
        events: list[dict] = []
        times = [0, 120, 1200, 1320, 1440, 1560]
        for t in times:
            events += [_click(t, "press"), _click(t + 40, "release")]
        steps = ep.build_steps(events)
        assert [s.kind for s in steps] == ["multi", "multi"]
        assert [s.click_count for s in steps] == [2, 4], \
            [s.description for s in steps]
        assert sum(s.event_count for s in steps) == len(events)

    def test_click_chain_never_split_by_count_limit(self):
        """慢速间隔之前的所有连续点击必须落在同一步里。"""
        events: list[dict] = []
        for t in [0, 100, 200, 300, 400, 500, 600]:
            events += [_click(t, "press"), _click(t + 40, "release")]
        steps = ep.build_steps(events)
        assert len(steps) == 1
        assert steps[0].click_count == 7

    def test_long_click_chain_with_one_break(self):
        """5 次快速点击 + 1 次慢速间隔 -> 前 5 次整体一步，最后 1 次单独成步。"""
        events: list[dict] = []
        times = [0, 100, 200, 300, 400, 2000]
        for t in times:
            events += [_click(t, "press"), _click(t + 40, "release")]
        steps = ep.build_steps(events)
        assert [s.kind for s in steps] == ["multi", "click"]
        assert steps[0].click_count == 5
        assert sum(s.event_count for s in steps) == len(events)

    def test_different_position_not_merged(self):
        events = [_click(0, "press", x=100, y=100), _click(40, "release", x=100, y=100),
                  _click(120, "press", x=200, y=100), _click(160, "release", x=200, y=100)]
        steps = ep.build_steps(events)
        assert [s.kind for s in steps] == ["click", "click"]

    def test_position_within_tolerance_merged(self):
        """容差 5 像素以内视为同一点击。"""
        events = [_click(0, "press", x=100, y=100), _click(40, "release", x=100, y=100),
                  _click(120, "press", x=103, y=102), _click(160, "release", x=103, y=102)]
        steps = ep.build_steps(events)
        assert len(steps) == 1 and steps[0].kind == "multi"

    def test_different_button_not_merged(self):
        events = [_click(0, "press", "left"), _click(40, "release", "left"),
                  _click(120, "press", "right"), _click(160, "release", "right")]
        steps = ep.build_steps(events)
        assert [s.kind for s in steps] == ["click", "click"]

    def test_right_double_click_wording(self):
        events = [_click(0, "press", "right"), _click(40, "release", "right"),
                  _click(120, "press", "right"), _click(160, "release", "right")]
        steps = ep.build_steps(events)
        assert steps[0].description == "鼠标右键双击 (100, 200)"

    def test_right_quadruple_click_wording(self):
        events: list[dict] = []
        for i in range(4):
            events += [_click(i * 120, "press", "right"),
                       _click(i * 120 + 40, "release", "right")]
        steps = ep.build_steps(events)
        assert steps[0].description == "鼠标右键连击4次 (100, 200)"

    def test_multi_click_disabled(self):
        events = [_click(0, "press"), _click(40, "release"),
                  _click(120, "press"), _click(160, "release")]
        steps = ep.build_steps(events, ep.MergeOptions(multi_click=False))
        assert [s.kind for s in steps] == ["click", "click"]

    def test_multi_click_timestamps_preserved(self):
        events = [_click(10, "press"), _click(50, "release"),
                  _click(130, "press"), _click(170, "release")]
        step = ep.build_steps(events)[0]
        assert [e["t"] for e in step.events] == [10, 50, 130, 170]

    def test_make_step_events_high_repeat(self):
        """插入步骤时 repeat 可以填大于 3，也要能识别成一步连击。"""
        events, description = ep.make_step_events("click", x=5, y=6, repeat=6)
        assert len(events) == 12
        assert description == "鼠标连击6次 (5, 6)"
        built = ep.build_steps(events)
        assert len(built) == 1 and built[0].click_count == 6


class TestSplitClickStep:
    """「拆分为独立单击」：连击步骤按需还原成 N 个单击步骤。"""

    @staticmethod
    def _multi(count: int) -> ep.Step:
        events: list[dict] = []
        for i in range(count):
            events += [_click(i * 120, "press"), _click(i * 120 + 40, "release")]
        steps = ep.build_steps(events)
        assert steps[0].kind == "multi"
        return steps[0]

    @pytest.mark.parametrize("count", [2, 3, 5, 9])
    def test_split_returns_n_groups(self, count):
        groups = ep.split_click_step(self._multi(count))
        assert len(groups) == count
        for group in groups:
            assert len(group) == 2
            assert [e["action"] for e in group] == ["press", "release"]

    def test_split_preserves_button_and_position(self):
        groups = ep.split_click_step(self._multi(4))
        for group in groups:
            assert all(e["button"] == "left" for e in group)
            assert all(e["x"] == 100 and e["y"] == 200 for e in group)

    def test_split_preserves_hold_duration(self):
        """每个子单击都要保留原来的按住时长。"""
        step = self._multi(3)
        groups = ep.split_click_step(step)
        for group in groups:
            hold = group[1]["t"] - group[0]["t"]
            assert hold == 40, hold

    def test_split_single_click_is_unchanged(self):
        step = ep.build_steps([_click(0, "press"), _click(40, "release")])[0]
        groups = ep.split_click_step(step)
        assert len(groups) == 1

    def test_replace_with_many_produces_independent_steps(self):
        step = self._multi(5)
        groups = ep.split_click_step(step)
        flat = ep.replace_step_with_many([step], 0, groups)
        after = ep.build_steps(flat)
        assert len(after) == 5
        assert all(s.kind == "click" for s in after)
        assert sum(s.event_count for s in after) == 10

    def test_split_survives_remerge_attempt(self):
        """拆分后的步骤不会因为「自动合并开着」被粘回去。"""
        step = self._multi(4)
        groups = ep.split_click_step(step)
        flat = ep.replace_step_with_many([step], 0, groups)
        # 默认选项（合并全开）下仍是 4 步
        assert len(ep.build_steps(flat)) == 4
        # 反复摊平/重建也保持 4 步
        again = ep.steps_to_events(ep.build_steps(flat))
        assert len(ep.build_steps(again)) == 4

    def test_split_keeps_surrounding_steps(self):
        """拆分中间某一步不应影响前后步骤。"""
        before = ep.build_steps([ep.make_move_event(0, 1, 1),
                                 ep.make_scroll_event(50, 0, -1, 1, 1)])
        multi = self._multi(3)
        steps = before + [multi]
        groups = ep.split_click_step(multi)
        flat = ep.replace_step_with_many(steps, 2, groups)
        after = ep.build_steps(flat)
        assert [s.kind for s in after] == ["move", "scroll", "click", "click", "click"]

    def test_replace_with_many_out_of_range(self):
        with pytest.raises(ep.StepEditError):
            ep.replace_step_with_many([], 0, [[_click(0, "press")]])

    def test_replace_with_many_empty_groups(self):
        step = self._multi(2)
        with pytest.raises(ep.StepEditError):
            ep.replace_step_with_many([step], 0, [])

    def test_rebuild_high_click_count(self):
        """编辑器把连击次数改成大于 3 也要能正确重建。"""
        step = ep.build_steps([_click(0, "press"), _click(40, "release")])[0]
        out = ep.rebuild_step_events(step, click_count=7)
        assert len(out) == 14
        built = ep.build_steps(out)
        assert len(built) == 1
        assert built[0].click_count == 7
        assert built[0].description == "鼠标连击7次 (100, 200)"

    def test_rebuild_click_count_clamped_to_max(self):
        step = ep.build_steps([_click(0, "press"), _click(40, "release")])[0]
        out = ep.rebuild_step_events(step, click_count=10_000)
        assert len(out) == ep.MAX_CLICK_COUNT * 2


class TestMergeBoundaries:
    """手工拆分过的步骤必须被尊重，不能被自动合并回去。"""

    def test_manual_split_double_click_stays_split(self):
        events = [_click(0, "press"), _click(40, "release"),
                  _click(120, "press"), _click(160, "release")]
        # 用户把它们拆成两个单击步骤
        manual = [
            ep.Step(index=1, kind="click", description="左键单击 (100, 200)",
                    events=events[:2]),
            ep.Step(index=2, kind="click", description="左键单击 (100, 200)",
                    events=events[2:]),
        ]
        flat = ep.steps_to_events(manual)
        steps = ep.build_steps(flat)
        assert [s.kind for s in steps] == ["click", "click"], \
            [s.description for s in steps]

    def test_manual_split_combo_stays_split(self):
        events = [_key(0, "press", 17), _key(15, "press", 86),
                  _key(60, "release", 86), _key(75, "release", 17)]
        manual = [
            ep.Step(index=1, kind="key", description="键盘 Ctrl 按下", events=events[:1]),
            ep.Step(index=2, kind="key", description="键盘 V 按下并释放", events=events[1:3]),
            ep.Step(index=3, kind="key", description="键盘 Ctrl 释放", events=events[3:]),
        ]
        flat = ep.steps_to_events(manual)
        steps = ep.build_steps(flat)
        assert all(s.kind == "key" for s in steps), [s.description for s in steps]
        assert len(steps) == 3

    def test_auto_merged_step_rebuilds_identically(self):
        """自动合并出来的步骤，摊平再分组必须得到同样的步骤（开关可逆）。"""
        cases = [
            [_key(0, "press", 17), _key(15, "press", 86),
             _key(60, "release", 86), _key(75, "release", 17)],
            [_click(0, "press"), _click(40, "release"),
             _click(120, "press"), _click(160, "release")],
            [_key(0, "press", 65), _key(40, "release", 65)],
            [ep.make_move_event(0, 1, 1), ep.make_move_event(10, 2, 2)],
        ]
        for events in cases:
            steps = ep.build_steps(events)
            flat = ep.steps_to_events(steps)
            rebuilt = ep.build_steps(flat)
            assert [s.description for s in rebuilt] == [s.description for s in steps], \
                f"{[s.description for s in steps]} != {[s.description for s in rebuilt]}"
            assert [s.kind for s in rebuilt] == [s.kind for s in steps]

    def test_auto_merged_step_can_be_unmerged_by_options(self):
        """摊平出来的事件在关闭开关后能还原成拆分形态（边界没有被锁死）。"""
        events = [_key(0, "press", 17), _key(15, "press", 86),
                  _key(60, "release", 86), _key(75, "release", 17)]
        flat = ep.steps_to_events(ep.build_steps(events))
        split = ep.build_steps(flat, ep.MergeOptions(combo=False))
        assert [s.kind for s in split] == ["key", "key", "key"]


class TestComboAndMultiPlayback:
    """模式二：复合步骤必须快速连续执行完内部所有事件。"""

    def test_combo_step_executes_all_four_events(self):
        events = [_key(0, "press", 17), _key(15, "press", 86),
                  _key(60, "release", 86), _key(75, "release", 17)]
        player = MacroPlayer()
        keyboard = SpyController("kbd")
        player.set_controllers(mouse_ctl=SpyController(), keyboard_ctl=keyboard)
        player.load(events, "combo")
        assert player.step_total == 1
        player.step_next()
        assert keyboard.actions() == [
            ("press", "vk:17"), ("press", "vk:86"),
            ("release", "vk:86"), ("release", "vk:17"),
        ]

    def test_combo_step_is_fast(self):
        """一次热键触发整个组合键，耗时必须远小于真实录制间隔。"""
        events = [_key(0, "press", 17), _key(15, "press", 86),
                  _key(1600, "release", 86), _key(1615, "release", 17)]
        player = MacroPlayer()
        player.set_controllers(mouse_ctl=SpyController(),
                               keyboard_ctl=SpyController("kbd"))
        player.load(events, "combo")
        t0 = time.monotonic()
        player.step_next()
        elapsed = time.monotonic() - t0
        # 真实间隔 1.6 秒，快速执行后应远小于它
        assert elapsed < 0.2, f"组合键执行耗时 {elapsed:.3f}s，太慢"

    def test_double_click_step_fires_two_clicks_quickly(self):
        events = [_click(0, "press"), _click(40, "release"),
                  _click(120, "press"), _click(160, "release")]
        player = MacroPlayer()
        mouse = SpyController()
        player.set_controllers(mouse_ctl=mouse, keyboard_ctl=SpyController("kbd"))
        player.load(events, "multi")
        assert player.step_total == 1
        t0 = time.monotonic()
        player.step_next()
        elapsed = time.monotonic() - t0
        assert mouse.mouse_actions == [
            ("press", "left"), ("release", "left"),
            ("press", "left"), ("release", "left"),
        ]
        # 两次按下之间必须远小于系统双击判定窗口（500ms）
        assert elapsed < 0.3, f"双击执行耗时 {elapsed:.3f}s，系统可能识别不出"

    def test_double_click_interval_under_threshold(self):
        """实测两次按下之间的间隔必须在双击阈值内。"""
        events = [_click(0, "press"), _click(40, "release"),
                  _click(400, "press"), _click(440, "release")]
        player = MacroPlayer()
        mouse = SpyController()
        player.set_controllers(mouse_ctl=mouse, keyboard_ctl=SpyController("kbd"))
        player.load(events, "multi")

        stamps: list[float] = []
        original = mouse.press

        def timed_press(key):
            stamps.append(time.monotonic())
            original(key)

        mouse.press = timed_press
        player.step_next()
        assert len(stamps) == 2
        gap_ms = (stamps[1] - stamps[0]) * 1000
        assert gap_ms < ep.MULTI_CLICK_MAX_GAP_MS, f"两次按下间隔 {gap_ms:.0f}ms"

    def test_combo_no_stuck_modifier(self):
        """组合键执行完，修饰键必须已经释放，不能卡住 Ctrl。"""
        events = [_key(0, "press", 17), _key(15, "press", 86),
                  _key(60, "release", 86), _key(75, "release", 17)]
        player = MacroPlayer()
        keyboard = SpyController("kbd")
        player.set_controllers(mouse_ctl=SpyController(), keyboard_ctl=keyboard)
        player.load(events, "combo")
        player.step_next()
        held: set[str] = set()
        for action, token in keyboard.actions():
            held.add(token) if action == "press" else held.discard(token)
        assert held == set(), f"未释放：{held}"

    def test_is_compound_flag(self):
        combo = ep.build_steps([_key(0, "press", 17), _key(15, "press", 86),
                                _key(60, "release", 86), _key(75, "release", 17)])[0]
        multi = ep.build_steps([_click(0, "press"), _click(40, "release"),
                                _click(120, "press"), _click(160, "release")])[0]
        single = ep.build_steps([_click(0, "press"), _click(40, "release")])[0]
        assert combo.is_compound and multi.is_compound
        assert not single.is_compound


class TestStepParamEditing:
    """第五阶段：鼠标「动作 / 位置」分离编辑、键盘改键、组合键编辑。"""

    def test_change_click_coordinates_only(self):
        step = ep.build_steps([_click(0, "press"), _click(40, "release")])[0]
        out = ep.rebuild_step_events(step, x=555, y=666)
        assert all(e["x"] == 555 and e["y"] == 666 for e in out)
        assert all(e["button"] == "left" for e in out)
        assert [e["t"] for e in out] == [0, 40]      # 节奏不变

    def test_change_click_action_only(self):
        step = ep.build_steps([_click(0, "press"), _click(40, "release")])[0]
        out = ep.rebuild_step_events(step, button="right")
        assert all(e["button"] == "right" for e in out)
        assert all(e["x"] == 100 and e["y"] == 200 for e in out)

    def test_single_to_double_click(self):
        step = ep.build_steps([_click(0, "press"), _click(40, "release")])[0]
        out = ep.rebuild_step_events(step, click_count=2)
        assert len(out) == 4
        built = ep.build_steps(out)
        assert len(built) == 1 and built[0].kind == "multi"
        assert built[0].click_count == 2

    def test_triple_to_single_click(self):
        events = [_click(0, "press"), _click(40, "release"),
                  _click(120, "press"), _click(160, "release"),
                  _click(240, "press"), _click(280, "release")]
        step = ep.build_steps(events)[0]
        out = ep.rebuild_step_events(step, click_count=1)
        assert len(out) == 2
        built = ep.build_steps(out)
        assert built[0].kind == "click"

    def test_change_key_keeps_pairing(self):
        step = ep.build_steps([_key(0, "press", 65), _key(40, "release", 65)])[0]
        out = ep.rebuild_step_events(step, key="vk:66", vk=66)
        assert [e["key"] for e in out] == ["vk:66", "vk:66"]
        assert [e["action"] for e in out] == ["press", "release"]
        assert [e["t"] for e in out] == [0, 40]

    def test_change_combo_modifiers(self):
        events = [_key(0, "press", 17), _key(15, "press", 86),
                  _key(60, "release", 86), _key(75, "release", 17)]
        step = ep.build_steps(events)[0]
        out = ep.rebuild_step_events(step, modifiers=["Ctrl", "Alt"])
        desc, mods, target = ep.describe_combo(out)
        assert desc == "组合键 Ctrl+Alt+V"
        assert mods == ["Ctrl", "Alt"] and target == "V"
        # 重新分组后仍应被识别为一个 combo 步骤
        rebuilt = ep.build_steps(ep.steps_to_events([ep.Step(
            index=1, kind="combo", description=desc, events=out)]))
        assert rebuilt[0].kind == "combo"

    def test_change_combo_target_key(self):
        events = [_key(0, "press", 17), _key(15, "press", 86),
                  _key(60, "release", 86), _key(75, "release", 17)]
        step = ep.build_steps(events)[0]
        out = ep.rebuild_step_events(step, key="vk:67", vk=67)
        desc, _mods, target = ep.describe_combo(out)
        assert desc == "组合键 Ctrl+C"
        assert target == "C"

    def test_change_move_coordinates(self):
        step = ep.build_steps([ep.make_move_event(0, 1, 1)])[0]
        out = ep.rebuild_step_events(step, x=800, y=600)
        assert out[0]["x"] == 800 and out[0]["y"] == 600

    def test_change_scroll_amount(self):
        step = ep.build_steps([ep.make_scroll_event(0, 0, -2, 10, 10)])[0]
        out = ep.rebuild_step_events(step, dx=0, dy=-5, x=20, y=30)
        assert out[0]["dy"] == -5 and out[0]["dx"] == 0
        assert out[0]["x"] == 20 and out[0]["y"] == 30

    def test_replace_step_type_change(self):
        """replace_step 支持把单击步替换成双击步（类型也跟着变）。"""
        events = [_click(0, "press"), _click(40, "release")]
        steps = ep.build_steps(events)
        new_events = ep.rebuild_step_events(steps[0], click_count=2)
        out = ep.replace_step(steps, 0, new_events, kind="multi")
        rebuilt = ep.build_steps(out)
        assert len(rebuilt) == 1
        assert rebuilt[0].kind == "multi"
        assert rebuilt[0].description == "鼠标双击 (100, 200)"

    def test_rebuild_unknown_kind_raises(self):
        step = ep.Step(index=1, kind="weird", description="?",
                       events=[{"t": 0, "type": "mystery"}])
        with pytest.raises(ep.StepEditError):
            ep.rebuild_step_events(step, x=1)

    def test_rebuild_empty_step_raises(self):
        step = ep.Step(index=1, kind="click", description="?", events=[])
        with pytest.raises(ep.StepEditError):
            ep.rebuild_step_events(step, x=1)

    def test_make_step_events_combo(self):
        events, description = ep.make_step_events("combo", modifiers=["Ctrl"],
                                                  key="vk:86", vk=86)
        assert description == "组合键 Ctrl+V"
        assert len(events) == 4
        assert [e["action"] for e in events] == ["press", "press", "release", "release"]
        built = ep.build_steps(events)
        assert built[0].kind == "combo"

    def test_all_modifier_names(self):
        assert set(ep.all_modifier_names()) == {"Shift", "Ctrl", "Alt", "Win"}


class TestRecorderIgnoreKeys:
    """第五阶段：停止录制热键 F9 不能录进脚本。"""

    def _recorder(self, events: list[dict]):
        rec = Recorder(is_executing=lambda: False, on_event=events.append)
        rec._recording = True
        rec._t0 = time.monotonic()
        return rec

    def test_f9_press_is_ignored(self):
        from pynput import keyboard as kb

        recorded: list[dict] = []
        rec = self._recorder(recorded)
        rec._handle_press(kb.Key.f9)
        rec._handle_release(kb.Key.f9)
        assert recorded == [], recorded

    def test_other_keys_still_recorded(self):
        from pynput import keyboard as kb

        recorded: list[dict] = []
        rec = self._recorder(recorded)
        rec._handle_press(kb.KeyCode.from_char("a"))
        rec._handle_release(kb.KeyCode.from_char("a"))
        assert len(recorded) == 2
        assert all(e["type"] == "key" for e in recorded)

    def test_sanitize_events_drops_f9(self):
        events = [_key(0, "press", 65), _key(10, "release", 65),
                  _key(20, "press", 120), _key(30, "release", 120)]
        cleaned = ep.sanitize_events(events, ignore_keys={"vk:120"})
        assert all(e["vk"] != 120 for e in cleaned)
        assert len(cleaned) == 2

    def test_recorder_stop_filters_f9(self):
        from pynput import keyboard as kb

        recorded: list[dict] = []
        rec = self._recorder(recorded)
        # 绕过回调过滤，直接塞进 F9 事件，验证 stop() 仍会清掉
        rec._events = [_key(0, "press", 65), _key(10, "release", 65),
                       _key(20, "press", 120), _key(30, "release", 120)]
        out = rec.stop()
        assert all(e.get("vk") != 120 for e in out), out
        assert len(out) == 2


class TestRecorderInjectedEvents:
    """注入事件**要照常录制**（这是刻意的取舍，别改成"注入即丢弃"）。

    屏幕键盘、远程桌面、键盘改键工具发出的都是注入事件，用户同样希望它们
    出现在脚本里；``tools/selftest.py`` 也是靠注入模拟真实按键来自检的。
    "注入即丢弃"会让这些输入全部录不到（第一版实现踩过，selftest 立刻红）。

    防污染靠的是另一条路：快捷输入在录制期间不启动，打字途中一旦开始录制
    就在下一个字符前收手（见 :func:`core.quick_input.type_text` 的
    ``should_stop``）。
    """

    def _recorder(self, events: list[dict]):
        rec = Recorder(is_executing=lambda: False, on_event=events.append)
        rec._recording = True
        rec._t0 = time.monotonic()
        return rec

    def test_injected_press_is_recorded(self):
        from pynput import keyboard as kb

        recorded: list[dict] = []
        rec = self._recorder(recorded)
        rec._handle_press(kb.KeyCode.from_char("a"), True)
        rec._handle_release(kb.KeyCode.from_char("a"), True)
        assert len(recorded) == 2, "注入事件（屏幕键盘/远程桌面）必须能录"

    def test_injected_param_kept_in_signature(self):
        """回归：形参少于 2 个时 pynput 会裁掉 injected，将来想用还得改签名。"""
        import inspect

        for name in ("_handle_press", "_handle_release"):
            params = inspect.signature(getattr(Recorder, name)).parameters
            assert len(params) >= 2, f"{name} 必须保留 injected 形参"

    def test_ignore_keys_configurable(self):
        from pynput import keyboard as kb

        recorded: list[dict] = []
        rec = self._recorder(recorded)
        rec.ignored_keys = set()          # 清空忽略名单 -> F9 会被录下
        rec._handle_press(kb.Key.f9)
        assert len(recorded) == 1


# ---------------------------------------------------------------------------
# 第六阶段：循环回放
# ---------------------------------------------------------------------------
class TestLoopSettings:
    def test_defaults(self):
        from core.player import LOOP_NONE

        player = MacroPlayer()
        assert player.loop_mode == LOOP_NONE
        assert player.loop_count == 1
        assert player.loop_rounds_total == 1
        assert player.loop_progress_text() == ""

    def test_set_loop_fixed(self):
        from core.player import LOOP_FIXED

        player = MacroPlayer()
        player.set_loop("fixed", 5)
        assert player.loop_mode == LOOP_FIXED
        assert player.loop_count == 5
        assert player.loop_rounds_total == 5
        assert player.loop_progress_text() == "第 1 / 5 轮"

    def test_set_loop_infinite(self):
        from core.player import LOOP_INFINITE

        player = MacroPlayer()
        player.set_loop("infinite")
        assert player.loop_mode == LOOP_INFINITE
        assert player.loop_rounds_total == 0
        assert "无限循环" in player.loop_progress_text()

    def test_normalize_invalid_mode(self):
        from core.player import LOOP_NONE, normalize_loop_mode

        assert normalize_loop_mode("bogus") == LOOP_NONE
        assert normalize_loop_mode(None) == LOOP_NONE
        assert normalize_loop_mode("FIXED") == "fixed"

    def test_normalize_count_clamped(self):
        from core.player import (MAX_LOOP_COUNT, MIN_LOOP_COUNT,
                                 normalize_loop_count)

        assert normalize_loop_count(0) == MIN_LOOP_COUNT
        assert normalize_loop_count(-5) == MIN_LOOP_COUNT
        assert normalize_loop_count(10 ** 9) == MAX_LOOP_COUNT
        assert normalize_loop_count("abc") == 1

    def test_reset_keeps_loop_settings(self):
        """重置指针不能把用户的循环设置清掉（它是偏好而非运行状态）。"""
        player = MacroPlayer()
        player.set_loop("fixed", 4)
        player.reset()
        assert player.loop_mode == "fixed"
        assert player.loop_count == 4
        assert player.loop_round == 0


class TestLoopPlayback:
    """模式一循环执行。"""

    @staticmethod
    def _events():
        return [ep.make_move_event(0, 10, 10),
                ep.make_move_event(60, 20, 20),
                ep.make_move_event(120, 30, 30)]

    def _run(self, mode, count, timeout=8.0):
        player = MacroPlayer()
        mouse = SpyController()
        player.set_controllers(mouse_ctl=mouse, keyboard_ctl=SpyController("kbd"))
        player.load(self._events(), "loop")
        player.set_loop(mode, count)
        assert player.start_timed()
        deadline = time.monotonic() + timeout
        while player.is_replaying and time.monotonic() < deadline:
            time.sleep(0.005)
        assert not player.is_replaying, "循环回放未在超时前结束"
        return player, mouse

    def test_no_loop_runs_once(self):
        player, mouse = self._run("none", 1)
        assert mouse.moves() == [(10, 10), (20, 20), (30, 30)]
        assert player.loop_rounds_done == 1

    def test_fixed_rounds_repeats(self):
        player, mouse = self._run("fixed", 3)
        assert mouse.moves() == [(10, 10), (20, 20), (30, 30)] * 3
        assert player.loop_rounds_done == 3

    def test_fixed_one_round_is_same_as_no_loop(self):
        player, mouse = self._run("fixed", 1)
        assert mouse.moves() == [(10, 10), (20, 20), (30, 30)]
        assert player.loop_rounds_done == 1

    def test_infinite_loops_until_stopped(self):
        player = MacroPlayer()
        mouse = SpyController()
        player.set_controllers(mouse_ctl=mouse, keyboard_ctl=SpyController("kbd"))
        player.load(self._events(), "loop")
        player.set_loop("infinite")
        assert player.start_timed()
        time.sleep(0.75)
        player.stop()
        deadline = time.monotonic() + 3
        while player.is_replaying and time.monotonic() < deadline:
            time.sleep(0.005)
        assert not player.is_replaying
        # 单轮约 120ms + 轮间隔 120ms，0.75s 内至少 2 轮
        assert player.loop_rounds_done >= 2, player.loop_rounds_done
        assert len(mouse.moves()) >= 6

    def test_loop_round_increments(self):
        player = MacroPlayer()
        seen: list[int] = []
        player.set_controllers(mouse_ctl=SpyController(),
                               keyboard_ctl=SpyController("kbd"))
        player.load(self._events(), "loop")
        player.set_loop("fixed", 3)
        original = player._execute_event

        def probe(evt, raw_index):
            if player.loop_round not in seen:
                seen.append(player.loop_round)
            return original(evt, raw_index)

        player._execute_event = probe
        player.start_timed()
        deadline = time.monotonic() + 5
        while player.is_replaying and time.monotonic() < deadline:
            time.sleep(0.005)
        assert seen == [1, 2, 3], seen

    def test_pause_resume_during_loop(self):
        """循环过程中 F7 暂停/继续必须有效。"""
        player = MacroPlayer()
        mouse = SpyController()
        player.set_controllers(mouse_ctl=mouse, keyboard_ctl=SpyController("kbd"))
        player.load(self._events(), "loop")
        player.set_loop("infinite")
        assert player.start_timed()
        time.sleep(0.2)
        assert player.pause() is True
        assert player.is_paused is True
        settled = len(mouse.moves())
        time.sleep(0.3)
        # 暂停期间不应再有动作
        assert len(mouse.moves()) == settled, "暂停期间仍在注入事件"
        assert player.resume() is True
        time.sleep(0.3)
        assert len(mouse.moves()) > settled, "继续后应恢复注入"
        player.stop()
        deadline = time.monotonic() + 3
        while player.is_replaying and time.monotonic() < deadline:
            time.sleep(0.005)

    def test_single_event_loop_does_not_spin(self):
        """只有一个事件的脚本也能循环，且不会因为跨度 0 而失控。"""
        player = MacroPlayer()
        player.set_controllers(mouse_ctl=SpyController(),
                               keyboard_ctl=SpyController("kbd"))
        player.load([ep.make_move_event(0, 1, 1)], "single")
        player.set_loop("fixed", 2)
        assert player.start_timed()
        deadline = time.monotonic() + 5
        while player.is_replaying and time.monotonic() < deadline:
            time.sleep(0.005)
        assert not player.is_replaying
        assert player.loop_rounds_done == 2

    def test_from_middle_disables_loop_for_this_run_only(self):
        """从中间开始回放时这一次不循环；用户的循环设置必须保留（6.7，2026-12-28）。"""
        player = MacroPlayer()
        player.set_controllers(mouse_ctl=SpyController(),
                               keyboard_ctl=SpyController("kbd"))
        player.load(self._events(), "loop")
        player.set_loop("fixed", 3)
        assert player.start_timed(from_index=1)
        assert player.active_loop_mode == "none"
        assert player.loop_mode == "fixed"
        deadline = time.monotonic() + 5
        while player.is_replaying and time.monotonic() < deadline:
            time.sleep(0.005)
        assert player.loop_rounds_done == 1

    def test_loop_setting_change_takes_effect_next_round(self):
        """回放中改循环模式：下一轮生效（不崩、不丢事件）。"""
        player = MacroPlayer()
        mouse = SpyController()
        player.set_controllers(mouse_ctl=mouse, keyboard_ctl=SpyController("kbd"))
        player.load(self._events(), "loop")
        player.set_loop("infinite")
        player.start_timed()
        time.sleep(0.2)
        player.set_loop("fixed", 2)
        deadline = time.monotonic() + 5
        while player.is_replaying and time.monotonic() < deadline:
            time.sleep(0.005)
        assert not player.is_replaying
        assert player.loop_rounds_done >= 2


class TestLoopConfig:
    def test_defaults_are_no_loop(self, tmp_path: Path):
        cfg = Config(tmp_path / "c.json")
        assert cfg.loop_mode == "none"
        assert cfg.loop_count == 1

    def test_set_and_reload(self, tmp_path: Path):
        path = tmp_path / "c.json"
        cfg = Config(path)
        cfg.set_loop("fixed", 7)
        cfg.save()
        reloaded = Config(path)
        assert reloaded.loop_mode == "fixed"
        assert reloaded.loop_count == 7

    def test_invalid_values_sanitized(self, tmp_path: Path):
        path = tmp_path / "c.json"
        path.write_text(json.dumps({"loop": {"mode": "nonsense", "count": -3}}),
                        encoding="utf-8")
        cfg = Config(path)
        assert cfg.loop_mode == "none"
        assert cfg.loop_count == 1

    def test_config_drives_player(self, tmp_path: Path):
        cfg = Config(tmp_path / "c.json")
        cfg.set_loop("infinite")
        player = MacroPlayer()
        player.set_loop(cfg.loop_mode, cfg.loop_count)
        assert player.loop_mode == "infinite"


class TestMidStartLoopPreserved:
    """6.7（2026-12-28）：从中间位置起播只降级「本次生效」的循环模式。

    从中间起播时循环会错位，所以这一次不循环是对的；但以前直接把
    ``_loop_mode`` 改成 none，等于把用户的循环设置永久清掉 —— 下次从头
    回放也不循环了，得回界面重设一遍。现在用户设置一个字都不动。
    """

    @staticmethod
    def _events():
        return [ep.make_move_event(0, 10, 10),
                ep.make_move_event(60, 20, 20),
                ep.make_move_event(120, 30, 30)]

    @staticmethod
    def _wait(player, timeout: float = 5.0) -> None:
        deadline = time.monotonic() + timeout
        while player.is_replaying and time.monotonic() < deadline:
            time.sleep(0.005)
        assert not player.is_replaying, "回放未在超时前结束"

    def _player(self):
        player = MacroPlayer()
        mouse = SpyController()
        player.set_controllers(mouse_ctl=mouse, keyboard_ctl=SpyController("kbd"))
        player.load(self._events(), "mid-start")
        return player, mouse

    def test_mid_start_keeps_user_loop_setting(self):
        from core.player import LOOP_FIXED, LOOP_NONE

        player, mouse = self._player()
        player.set_loop("fixed", 3)
        assert player.start_timed(from_index=1)
        # 本次不循环：生效模式降级，轮次文案不显示
        assert player.active_loop_mode == LOOP_NONE
        assert player.loop_progress_text() == ""
        # 用户设置必须原样留着
        assert player.loop_mode == LOOP_FIXED
        assert player.loop_count == 3
        self._wait(player)
        assert mouse.moves() == [(20, 20), (30, 30)]      # 只跑了一遍

        # 下一次从头回放，仍然按用户的循环设置跑满 3 轮
        assert player.start_timed()
        assert player.active_loop_mode == LOOP_FIXED
        self._wait(player)
        assert len(mouse.moves()) == 2 + 9

    def test_mid_start_from_zero_still_loops(self):
        """从 0 起播不受影响（回归：别把「降级」写成了无条件降级）。"""
        from core.player import LOOP_FIXED

        player, mouse = self._player()
        player.set_loop("fixed", 2)
        assert player.start_timed(from_index=0)
        assert player.active_loop_mode == LOOP_FIXED
        self._wait(player)
        assert len(mouse.moves()) == 6

    def test_set_loop_during_replay_applies_immediately(self):
        """回放中改循环设置：当场生效（以前只改 _loop_mode，本次跑的还是旧值）。"""
        from core.player import LOOP_INFINITE, LOOP_NONE

        player, _mouse = self._player()
        player.set_loop("infinite")
        assert player.start_timed()
        assert player.active_loop_mode == LOOP_INFINITE
        player.set_loop("none")
        assert player.active_loop_mode == LOOP_NONE
        self._wait(player)
        assert player.loop_rounds_done == 1
        # 回放结束后两者一致，display 也回到用户设置
        assert player.loop_mode == LOOP_NONE
        assert player.loop_progress_text() == ""


class TestMergeThresholds:
    """6.10（2026-12-28）：双击判定窗口与连击坐标容差可配置，且真的影响合并结果。"""

    @staticmethod
    def _clicks(press_gap_ms: int, dx: int = 0) -> list[dict]:
        return [ep.make_click_event(0, "press", "left", 100, 100),
                ep.make_click_event(40, "release", "left", 100, 100),
                ep.make_click_event(press_gap_ms, "press", "left", 100 + dx, 100),
                ep.make_click_event(press_gap_ms + 40, "release",
                                    "left", 100 + dx, 100)]

    def test_default_window_splits_slow_double_click(self):
        steps = ep.build_steps(self._clicks(600), ep.MergeOptions())
        assert [s.kind for s in steps] == ["click", "click"]

    def test_custom_window_merges_slow_double_click(self):
        opts = ep.MergeOptions(multi_click_gap_ms=900)
        steps = ep.build_steps(self._clicks(600), opts)
        assert [s.kind for s in steps] == ["multi"]
        assert steps[0].click_count == 2

    def test_custom_tolerance_merges_shaky_click(self):
        loose = ep.build_steps(self._clicks(200, dx=20),
                               ep.MergeOptions(click_tolerance_px=30))
        assert [s.kind for s in loose] == ["multi"]
        strict = ep.build_steps(self._clicks(200, dx=20), ep.MergeOptions())
        assert [s.kind for s in strict] == ["click", "click"]

    def test_config_defaults_and_clamp(self, tmp_path: Path):
        cfg = Config(tmp_path / "c.json")
        assert cfg.merge_gap_ms == 500
        assert cfg.merge_tolerance_px == 5
        cfg.set_merge(multi_click_gap_ms=99999, click_tolerance_px=-3)
        assert cfg.merge_gap_ms == 2000
        assert cfg.merge_tolerance_px == 0

    def test_config_roundtrip_and_options(self, tmp_path: Path):
        path = tmp_path / "c.json"
        cfg = Config(path)
        cfg.set_merge(multi_click_gap_ms=800, click_tolerance_px=12)
        cfg.save()
        reloaded = Config(path)
        opts = reloaded.merge_options()
        assert opts.multi_click_gap_ms == 800
        assert opts.click_tolerance_px == 12

    def test_bad_config_values_sanitized(self, tmp_path: Path):
        path = tmp_path / "c.json"
        path.write_text(json.dumps(
            {"merge": {"multi_click_gap_ms": "abc", "click_tolerance_px": 999}}),
            encoding="utf-8")
        cfg = Config(path)
        assert cfg.merge_gap_ms == 500
        assert cfg.merge_tolerance_px == 50


# ---------------------------------------------------------------------------
# 配置
# ---------------------------------------------------------------------------
class TestConfig:
    def test_defaults(self, tmp_path: Path):
        from core.config import DEFAULT_WINDOW_HEIGHT, DEFAULT_WINDOW_WIDTH

        cfg = Config(tmp_path / "config.json")
        # ★ 出厂一个热键都不绑：装完就抢 F 区会被当成「键盘坏了」
        assert cfg.hotkeys == {}
        assert cfg.hotkey("record_stop") == ""
        assert cfg.hotkey_profile == ""
        # 第五阶段：默认窗口尺寸提升到 1000x700
        assert DEFAULT_WINDOW_WIDTH == 1000 and DEFAULT_WINDOW_HEIGHT == 700
        assert cfg.get("window.width") == DEFAULT_WINDOW_WIDTH
        assert cfg.get("window.height") == DEFAULT_WINDOW_HEIGHT
        assert cfg.get("player.speed") == 1.0
        # 设计语言第 1 期：主题默认跟随系统
        assert cfg.ui_theme == "system"

    def test_ui_theme_roundtrip_and_sanitize(self, tmp_path: Path):
        """主题三值（system/light/dark）：写盘回读、非法值回落 system。"""
        path = tmp_path / "config.json"
        cfg = Config(path)
        cfg.set_ui_theme("dark")
        cfg.save()
        reloaded = Config(path)
        assert reloaded.ui_theme == "dark"
        reloaded.set_ui_theme("light")
        assert reloaded.ui_theme == "light"
        # 手工编辑写进非法值：sanitize 后回落 system
        reloaded.set("ui.theme", "霓虹紫")
        assert reloaded.get("ui.theme") == "霓虹紫"  # set 不清洗，load 才清洗
        reloaded.save()
        again = Config(path)
        assert again.ui_theme == "system"

    def test_merge_defaults_on(self, tmp_path: Path):
        cfg = Config(tmp_path / "config.json")
        assert cfg.merge_combo is True
        assert cfg.merge_multi_click is True
        opts = cfg.merge_options()
        assert opts.combo is True and opts.multi_click is True

    def test_merge_toggle_roundtrip(self, tmp_path: Path):
        path = tmp_path / "config.json"
        cfg = Config(path)
        cfg.set_merge(combo=False, multi_click=True)
        cfg.save()
        reloaded = Config(path)
        assert reloaded.merge_combo is False
        assert reloaded.merge_multi_click is True

    def test_legacy_default_window_size_migrates(self, tmp_path: Path):
        """老配置里正好是历史默认 900x600 -> 视为没调过，升级到 1000x700。"""
        path = tmp_path / "config.json"
        path.write_text(json.dumps({"window": {"x": 12, "y": 34,
                                               "width": 900, "height": 600}}),
                        encoding="utf-8")
        cfg = Config(path)
        assert cfg.get("window.width") == 1000
        assert cfg.get("window.height") == 700
        # 位置必须保留
        assert cfg.get("window.x") == 12 and cfg.get("window.y") == 34

    def test_user_resized_window_is_kept(self, tmp_path: Path):
        """用户手动调过的尺寸不能被迁移覆盖。"""
        path = tmp_path / "config.json"
        path.write_text(json.dumps({"window": {"x": 5, "y": 6,
                                               "width": 1234, "height": 812}}),
                        encoding="utf-8")
        cfg = Config(path)
        assert cfg.get("window.width") == 1234
        assert cfg.get("window.height") == 812

    def test_window_floor_clamped(self, tmp_path: Path):
        """过小的尺寸会被夹到可用的下限。"""
        path = tmp_path / "config.json"
        path.write_text(json.dumps({"window": {"width": 100, "height": 100}}),
                        encoding="utf-8")
        cfg = Config(path)
        assert cfg.get("window.width") >= 820
        assert cfg.get("window.height") >= 560

    def test_save_and_reload(self, tmp_path: Path):
        path = tmp_path / "config.json"
        cfg = Config(path)
        cfg.set("window.x", 123)
        cfg.set_hotkey("play_toggle", "F8")
        assert cfg.save()
        again = Config(path)
        assert again.get("window.x") == 123
        assert again.hotkey("play_toggle") == "f8"    # 统一小写

    def test_corrupt_file_falls_back(self, tmp_path: Path):
        path = tmp_path / "config.json"
        path.write_text("{ broken", encoding="utf-8")
        cfg = Config(path)
        assert cfg.hotkey("record_stop") == ""      # 回落到出厂：不绑键
        assert path.with_suffix(".json.bak").exists()

    def test_blank_hotkey_stays_unbound(self, tmp_path: Path):
        """空白值 = 没绑，不该被填回 F9（那等于替用户占键）。"""
        path = tmp_path / "config.json"
        path.write_text('{"hotkeys": {"record_stop": "  "}}', encoding="utf-8")
        cfg = Config(path)
        assert cfg.hotkey("record_stop") == ""
        assert "record_stop" not in cfg.hotkeys    # 空值不进「已绑定」表

    def test_legacy_flat_keys_migrated(self, tmp_path: Path):
        path = tmp_path / "config.json"
        path.write_text('{"hotkey_play": "f5"}', encoding="utf-8")
        assert Config(path).hotkey("play_toggle") == "f5"

    def test_invalid_mode_sanitized(self, tmp_path: Path):
        path = tmp_path / "config.json"
        path.write_text('{"player": {"default_mode": "乱七八糟", "speed": "x"}}',
                        encoding="utf-8")
        cfg = Config(path)
        assert cfg.get("player.default_mode") == MODE_TIMED
        assert isinstance(cfg.get("player.speed"), float)

    def test_scripts_path_created(self, tmp_path: Path):
        cfg = Config(tmp_path / "config.json")
        cfg.set("scripts_dir", "data/scripts")
        path = cfg.scripts_path()
        assert path.exists()
        assert path.name == "scripts"


# ---------------------------------------------------------------------------
# 快捷键方案（core/hotkey_sets.py + Config 上的封装）
# ---------------------------------------------------------------------------
class TestHotkeySets:
    """一组命名好的绑定：内置方案写死、用户方案落盘、切换与自动另存。"""

    def test_builtin_standard_present(self, tmp_path: Path):
        items = list_sets(tmp_path / "config.json")
        assert len(items) == 1
        item = items[0]
        assert item.builtin and item.key == STANDARD_KEY
        assert item.hotkeys == STANDARD_HOTKEYS
        # 标准方案必须覆盖全部 13 个动作，否则换上去会丢功能
        assert len(item.hotkeys) == 13

    def test_save_set_writes_file(self, tmp_path: Path):
        cfg_path = tmp_path / "config.json"
        item = save_set(cfg_path, "游戏专用", {"record_stop": "f9"})
        assert item is not None and item.key == "user:游戏专用"
        path = sets_dir(cfg_path) / "游戏专用.json"
        assert path.exists()
        raw = json.loads(path.read_text(encoding="utf-8"))
        assert raw["name"] == "游戏专用"
        assert raw["hotkeys"] == {"record_stop": "f9"}
        # 再读回来能看见它，且排在内置方案后面
        names = [i.name for i in list_sets(cfg_path)]
        assert names[0].startswith("标准方案")
        assert "游戏专用" in names

    def test_save_same_name_overwrites(self, tmp_path: Path):
        cfg_path = tmp_path / "config.json"
        save_set(cfg_path, "我的", {"record_stop": "f9"})
        save_set(cfg_path, "我的", {"record_stop": "f10"})
        assert len([i for i in list_sets(cfg_path) if not i.builtin]) == 1
        assert find_set(cfg_path, "user:我的").hotkeys == {"record_stop": "f10"}

    def test_delete_only_user_sets(self, tmp_path: Path):
        cfg_path = tmp_path / "config.json"
        save_set(cfg_path, "临时", {"record_stop": "f9"})
        assert delete_set(cfg_path, STANDARD_KEY) is False   # 内置不可删
        assert find_set(cfg_path, STANDARD_KEY) is not None
        assert delete_set(cfg_path, "user:临时") is True
        assert find_set(cfg_path, "user:临时") is None

    def test_suggest_name_avoids_collision(self, tmp_path: Path):
        cfg_path = tmp_path / "config.json"
        assert suggest_name(cfg_path) == "我的热键"
        save_set(cfg_path, "我的热键", {})
        assert suggest_name(cfg_path) == "我的热键 2"
        save_set(cfg_path, "我的热键 2", {})
        assert suggest_name(cfg_path) == "我的热键 3"

    def test_broken_file_is_skipped(self, tmp_path: Path):
        """手改坏一个套文件，不该让整个下拉框消失。"""
        cfg_path = tmp_path / "config.json"
        save_set(cfg_path, "好套", {"record_stop": "f9"})
        (sets_dir(cfg_path) / "坏套.json").write_text("{ 乱写", encoding="utf-8")
        names = [i.name for i in list_sets(cfg_path)]
        assert "好套" in names
        assert all("坏套" not in n for n in names)

    def test_sanitize_drops_blanks_and_lowercases(self):
        cleaned = sanitize_bindings({
            "record_stop": " F9 ", "play_toggle": "", "step_next": None,
            "  ": "f1", 42: "f2",
        })
        assert cleaned == {"record_stop": "f9"}


class TestHotkeyProfile:
    """「快捷键方案」在配置对象上的行为。"""

    def test_apply_and_clear(self, tmp_path: Path):
        cfg = Config(tmp_path / "config.json")
        item = find_set(cfg.path, STANDARD_KEY)
        cfg.apply_hotkey_set(item)
        assert cfg.hotkey_profile == STANDARD_KEY
        assert cfg.hotkey("record_stop") == "f9"
        assert len(cfg.hotkeys) == 13

        cfg.clear_hotkeys()
        assert cfg.hotkey_profile == ""
        assert cfg.hotkeys == {}
        assert cfg.hotkey("record_stop") == ""

    def test_saving_without_edit_creates_nothing(self, tmp_path: Path):
        """只是点「保存设置」、没改任何键 → 不能凭空复制出一个套。"""
        cfg = Config(tmp_path / "config.json")
        cfg.apply_hotkey_set(find_set(cfg.path, STANDARD_KEY))
        assert cfg.ensure_custom_profile() is None
        assert cfg.hotkey_profile == STANDARD_KEY
        assert not (tmp_path / "hotkey_sets").exists()

    def test_edit_from_builtin_creates_new_set(self, tmp_path: Path):
        """第一次改键：内置方案不动，另存一个用户方案。"""
        cfg = Config(tmp_path / "config.json")
        cfg.apply_hotkey_set(find_set(cfg.path, STANDARD_KEY))
        cfg.set_hotkey("record_stop", "f10")          # 用户改了停止录制
        item = cfg.ensure_custom_profile()

        assert item is not None and item.name == "我的热键"
        assert cfg.hotkey_profile == "user:我的热键"
        assert item.hotkeys["record_stop"] == "f10"
        # 内置方案保持原样
        assert find_set(cfg.path, STANDARD_KEY).hotkeys["record_stop"] == "f9"
        # 再改一次：写回同一个套，不再新建
        cfg.set_hotkey("record_pause", "f12")
        assert cfg.ensure_custom_profile() is None
        assert len([i for i in cfg.hotkey_sets() if not i.builtin]) == 1
        assert find_set(cfg.path, "user:我的热键").hotkeys["record_pause"] == "f12"

    def test_profile_survives_reload(self, tmp_path: Path):
        path = tmp_path / "config.json"
        cfg = Config(path)
        cfg.apply_hotkey_set(find_set(path, STANDARD_KEY))
        cfg.set_hotkey("play_toggle", "f5")
        cfg.ensure_custom_profile()
        cfg.save()

        again = Config(path)
        assert again.hotkey_profile == "user:我的热键"
        assert again.hotkey("play_toggle") == "f5"
        assert again.hotkey("record_stop") == "f9"


# ---------------------------------------------------------------------------
# 兼容轮询录制器（PollRecorder）
# ---------------------------------------------------------------------------

class TestPollRecorderBlacklist:
    """前台进程黑名单匹配（纯函数）。"""

    def test_tencent_processes_match(self):
        for stem in ("wegame", "QQGame", "SGuard64", "wegame_helper",
                     "tgp_daemon", "AntiCheatExpert"):
            assert _is_blacklisted_process(stem), stem

    def test_normal_processes_no_match(self):
        for stem in ("", "explorer", "chrome", "notepad", "code"):
            assert not _is_blacklisted_process(stem), stem


class TestPollRecorderLifecycle:
    """轮询通道的启停与时间基（真实 WinAPI，周期短、无 UI 依赖）。"""

    def test_start_stop_empty_without_blacklist_foreground(self):
        rec = PollRecorder()
        assert rec.is_recording is False
        assert rec.start(t0=time.monotonic()) is True
        assert rec.is_recording is True
        assert rec.start(t0=time.monotonic()) is False  # 重复启动被拒
        assert rec.stop() == []
        assert rec.is_recording is False

    def test_stop_is_idempotent(self):
        rec = PollRecorder()
        assert rec.stop() == []
        rec.start(t0=time.monotonic())
        rec.stop()
        assert rec.stop() == []

    def test_elapsed_uses_shared_t0(self):
        rec = PollRecorder()
        t0 = time.monotonic() - 1.0
        rec.start(t0=t0)
        try:
            # 时基对齐：elapsed 应接近 1000ms（允许轮询周期误差）
            assert 900 <= rec.elapsed_ms() <= 1300
        finally:
            rec.stop()

    def test_recorder_t0_property_before_start(self):
        assert Recorder().t0 == 0.0

    def test_pause_resume_lifecycle(self):
        rec = PollRecorder()
        rec.start(t0=time.monotonic())
        try:
            assert rec.is_paused is False
            assert rec.pause() is True
            assert rec.is_paused is True
            assert rec.pause() is False           # 重复暂停无副作用
            assert rec.resume() is True
            assert rec.is_paused is False
            assert rec.resume() is False          # 未暂停时恢复无副作用
        finally:
            rec.stop()
        assert rec.is_paused is False

    def test_pause_vk_defaults_to_f11(self):
        assert PollRecorder().pause_vk == 0x7A



# ---------------------------------------------------------------------------
# 悬停回放：SendInput 注入 / 落定延时 / 补帧密度
# ---------------------------------------------------------------------------
class TestSendInputCoordinates:
    """SendInput 的 0..65535 归一化换算。"""

    def test_origin_maps_to_zero(self, monkeypatch):
        monkeypatch.setattr(win_input, "virtual_screen_rect", lambda: (0, 0, 1920, 1080))
        assert win_input.to_absolute_xy(0, 0) == (0, 0)

    def test_bottom_right_maps_back_to_itself(self, monkeypatch):
        """右下角像素不必等于 65535（65535 会落在同一个像素上），
        关键是反算能回到原像素。"""
        monkeypatch.setattr(win_input, "virtual_screen_rect", lambda: (0, 0, 1920, 1080))
        nx, ny = win_input.to_absolute_xy(1919, 1079)
        assert (nx * 1920 // 65536, ny * 1080 // 65536) == (1919, 1079)
        assert win_input.to_absolute_xy(5000, 5000) == (65535, 65535)

    def test_negative_virtual_origin(self, monkeypatch):
        """副屏在左侧/上方时虚拟桌面原点为负，边缘像素要能正确定位。"""
        monkeypatch.setattr(win_input, "virtual_screen_rect",
                            lambda: (-1920, -200, 3840, 1280))
        assert win_input.to_absolute_xy(-1920, -200) == (0, 0)
        nx, ny = win_input.to_absolute_xy(1919, 1079)
        assert (nx * 3840 // 65536, ny * 1280 // 65536) == (3839, 1279)

    def test_round_trip_is_pixel_exact(self, monkeypatch):
        """Windows 用 floor(norm*span/65536) 反算像素，正向必须向上取整。

        用 round 会在大约 4% 的坐标上偏 1px（实测 5120 宽屏 45 点错 2 点）。
        """
        monkeypatch.setattr(win_input, "virtual_screen_rect", lambda: (0, 0, 5120, 2160))
        for px in range(0, 5120, 137):
            nx, _ = win_input.to_absolute_xy(px, 0)
            assert nx * 5120 // 65536 == px, f"像素 {px} 反算不回原位"

    def test_out_of_range_is_clamped(self, monkeypatch):
        monkeypatch.setattr(win_input, "virtual_screen_rect", lambda: (0, 0, 1920, 1080))
        assert win_input.to_absolute_xy(-500, 5000) == (0, 65535)


class TestSendInputInjection:
    """移动必须走 SendInput（带 MOVE|ABSOLUTE|VIRTUALDESK），不能是瞬移。"""

    def test_flags_and_coordinates(self, monkeypatch):
        captured = []

        def fake_send(inp):
            captured.append(inp)
            return 1

        monkeypatch.setattr(win_input, "_call_send_input", fake_send)
        monkeypatch.setattr(win_input, "virtual_screen_rect", lambda: (0, 0, 1920, 1080))
        assert win_input.send_mouse_move(100, 200) is True

        inp = captured[0]
        assert inp.type == win_input.INPUT_MOUSE
        assert inp.mi.dwFlags & win_input.MOUSEEVENTF_MOVE
        assert inp.mi.dwFlags & win_input.MOUSEEVENTF_ABSOLUTE
        assert inp.mi.dwFlags & win_input.MOUSEEVENTF_VIRTUALDESK
        assert (inp.mi.dx, inp.mi.dy) == win_input.to_absolute_xy(100, 200)

    def test_send_failure_returns_false(self, monkeypatch):
        monkeypatch.setattr(win_input, "_call_send_input", lambda inp: 0)
        assert win_input.send_mouse_move(10, 10) is False

    def test_controller_position_goes_through_sendinput(self, monkeypatch):
        calls = []

        def fake_move(x, y):
            calls.append((int(x), int(y)))
            return True

        monkeypatch.setattr(win_input, "send_mouse_move", fake_move)
        ctl = win_input.make_sendinput_mouse()
        ctl.position = (321, 654)
        assert calls == [(321, 654)], "坐标应交给 SendInput，而不是 SetCursorPos"

    def test_player_default_controller_is_sendinput_backed(self):
        player = MacroPlayer()
        assert type(player._mouse_ctl()).__name__ == "SendInputMouse"


class TestHoverSettle:
    """移动落点与「按下」之间要留出悬停落定时间。"""

    @staticmethod
    def _player():
        player = MacroPlayer()
        mouse = SpyController()
        player.set_controllers(mouse_ctl=mouse, keyboard_ctl=SpyController("kbd"))
        return player, mouse

    def test_press_waits_after_move(self):
        player, mouse = self._player()
        start = time.monotonic()
        player._execute_event(ep.make_move_event(0, 300, 400), 0)
        player._execute_event(
            {"t": 0, "type": "mouse_click", "action": "press",
             "button": "left", "x": 300, "y": 400}, 1)
        elapsed = time.monotonic() - start
        assert elapsed >= 0.045, f"移动后立刻按下，只等了 {elapsed*1000:.0f}ms"
        assert mouse.mouse_actions == [("press", "left")]
        assert mouse.moves() == [(300, 400)]

    def test_click_only_script_also_settles(self):
        """只录点击的脚本：_ensure_cursor_at 刚移过去就按下，同样要等。"""
        player, _ = self._player()
        start = time.monotonic()
        player._execute_event(ep.make_click_event(0, "press", "left", 10, 20), 0)
        assert time.monotonic() - start >= 0.045

    def test_no_delay_when_move_is_old(self):
        player, _ = self._player()
        player._dispatch_move(50, 60)
        time.sleep(0.08)
        start = time.monotonic()
        player._execute_event(ep.make_click_event(0, "press", "left", 50, 60), 0)
        assert time.monotonic() - start < 0.03, "离上次移动很久的点击不应被拖延"

    def test_second_press_of_double_click_not_delayed(self):
        """双击的第二次按下不能因为落定延时被拉开（会丢双击）。"""
        player, _ = self._player()
        player._execute_event(ep.make_move_event(0, 100, 100), 0)
        player._execute_event(ep.make_click_event(0, "press", "left", 100, 100), 1)
        start = time.monotonic()
        player._execute_event(ep.make_click_event(0, "release", "left", 100, 100), 2)
        player._execute_event(ep.make_click_event(0, "press", "left", 100, 100), 3)
        assert time.monotonic() - start < 0.03

    def test_reset_clears_settle_marker(self):
        player, _ = self._player()
        player._dispatch_move(1, 2)
        assert player._last_move_ts > 0
        player.reset_held_state()
        assert player._last_move_ts == 0.0

    def test_settle_is_interruptible(self):
        player, _ = self._player()
        player._dispatch_move(1, 2)
        player._stop_requested = True
        start = time.monotonic()
        player._settle_before_press()
        assert time.monotonic() - start < 0.02, "收到停止请求时应立即返回"


class TestInterpolatedFrameDensity:
    """模式二补帧：帧间隔要落在 10~15ms，不能几十帧瞬间灌进输入队列。"""

    @staticmethod
    def _interp_events(frames: int, gap_ms: int = 0) -> list[dict]:
        events = []
        for index in range(frames):
            evt = ep.make_move_event(index * gap_ms, index * 10, index * 10)
            evt["interp"] = True
            events.append(evt)
        return events

    def test_same_timestamp_frames_are_spaced(self):
        player = MacroPlayer()
        mouse = SpyController()
        player.set_controllers(mouse_ctl=mouse, keyboard_ctl=SpyController("kbd"))
        player.load(self._interp_events(6), "interp")

        start = time.monotonic()
        player.step_next()
        elapsed = time.monotonic() - start
        assert len(mouse.moves()) == 6
        assert elapsed >= 0.05, f"6 帧只用了 {elapsed*1000:.0f}ms，帧被一起塞进去了"

    def test_frame_gap_matches_constant(self):
        """补帧间隔常量要落在 10~15ms（60~100fps）。"""
        assert "_INTERP_FRAME_GAP_MS" in dir(pl)
        assert 10 <= pl._INTERP_FRAME_GAP_MS <= 15

    def test_dense_recording_keeps_original_pacing(self):
        """记录本身就只有 8ms 的帧间间隔时，不要人为拉长。"""
        player = MacroPlayer()
        mouse = SpyController()
        player.set_controllers(mouse_ctl=mouse, keyboard_ctl=SpyController("kbd"))
        player.load(self._interp_events(4, gap_ms=8), "interp")
        start = time.monotonic()
        player.step_next()
        elapsed = time.monotonic() - start
        assert len(mouse.moves()) == 4
        assert elapsed < 0.06, f"应保留原始 8ms 节奏，实际 {elapsed*1000:.0f}ms"


# ---------------------------------------------------------------------------
# 续录：录制器的时间戳偏移
# ---------------------------------------------------------------------------
class TestRecordTimeOffset:
    """续录靠「录制器给时间戳加偏移」实现，事件天生接在老脚本后面。"""

    @staticmethod
    def _started(offset_ms: int) -> Recorder:
        rec = Recorder(is_executing=lambda: False)
        rec.start(time_offset_ms=offset_ms)
        rec._recording = True          # 不依赖真实钩子
        rec._t0 = time.monotonic()
        return rec

    def test_stamp_starts_at_offset(self):
        rec = self._started(5500)
        try:
            assert rec.time_offset_ms == 5500
            assert 5500 <= rec._stamp() < 6000, rec._stamp()
        finally:
            rec.stop()

    def test_fresh_recording_has_no_offset(self):
        rec = self._started(0)
        try:
            assert rec.time_offset_ms == 0
            assert rec._stamp() < 200
        finally:
            rec.stop()

    def test_negative_offset_clamped_to_zero(self):
        rec = self._started(-1000)
        try:
            assert rec.time_offset_ms == 0
        finally:
            rec.stop()

    def test_offset_survives_pause_resume(self):
        """暂停时长要从时间戳里扣掉，但偏移量必须保留。"""
        rec = self._started(2000)
        try:
            rec.pause()
            time.sleep(0.06)
            rec.resume()
            stamp = rec._stamp()
            assert stamp >= 2000, stamp
            # 暂停的 60ms 不应被计入时间戳
            assert stamp < 2100, stamp
        finally:
            rec.stop()

    def test_offset_applies_to_recorded_events(self):
        """真实追加一条事件：t 必须落在偏移之后。"""
        rec = self._started(3000)
        try:
            rec._append(ep.make_move_event(rec._stamp(), 7, 8))
            events = rec.get_events()
            assert len(events) == 1
            assert events[0]["t"] >= 3000
        finally:
            rec.stop()

    def test_poll_recorder_accepts_offset(self):
        rec = PollRecorder()
        assert rec.start(t0=time.monotonic(), time_offset_ms=4500) is True
        try:
            assert rec._stamp() >= 4500
        finally:
            rec.stop()


# ===========================================================================
# 状态提示音（core/sound.py）
# ===========================================================================
class TestSoundCues:
    """提示音的音型定义与 WAV 合成。

    这里不打桩后端：只验证"生成的 PCM 是不是一段合法、可区分的音频"，
    真发声属于验收范畴（人耳听），自动化测不了。
    """

    def test_cues_match_labels(self):
        """每个音型都要有中文说明（设置页/文档靠它对得上）。"""
        assert set(snd.CUES) == set(snd.CUE_LABELS)
        assert set(snd.CUES) == {
            "record_start", "record_pause", "record_resume",
            "replay_start", "replay_pause", "replay_resume", "replay_stop",
            "step_next", "step_prev",
        }

    def test_step_cues_are_separately_switchable(self):
        """单步两个音必须能单独关掉：它们必须真在 CUES 里，且被 STEP_CUES 标出。"""
        assert set(snd.STEP_CUES) == {"step_next", "step_prev"}
        assert set(snd.STEP_CUES) <= set(snd.CUES)

    def test_step_cues_are_short(self):
        """模式二会连按几十次，单步音必须极短（不超过 80ms）。"""
        for cue in snd.STEP_CUES:
            assert snd.duration_ms(cue) <= 80, cue

    def test_replay_stop_descends_three_notes(self):
        """结束音是三连降：要和"暂停"的两声下行拉开距离。"""
        stop = [f for f, _ in snd.CUES["replay_stop"]]
        assert len(stop) == 3
        assert stop == sorted(stop, reverse=True)
        assert len(snd.CUES["replay_pause"]) == 2

    def test_step_next_is_higher_than_prev(self):
        """下一步比上一步高，方向感对得上。"""
        assert snd.CUES["step_next"][0][0] > snd.CUES["step_prev"][0][0]

    def test_every_segment_is_audible(self):
        """频率落在人耳舒适区、时长够听见又不至于拖沓。"""
        for cue, segments in snd.CUES.items():
            assert segments, cue
            for freq, ms in segments:
                assert 300 <= freq <= 3000, f"{cue} 频率 {freq}Hz 不合适"
                assert 40 <= ms <= 300, f"{cue} 时长 {ms}ms 不合适"

    def test_wav_header_valid(self):
        """RIFF/WAVE 头必须自洽，否则 PlaySound 会静默不响。"""
        for cue in snd.CUES:
            data = snd.wav_bytes(cue)
            assert data[:4] == b"RIFF"
            assert data[8:12] == b"WAVE"
            assert struct.unpack("<I", data[40:44])[0] == len(data) - 44

    def test_duration_matches_definition(self):
        """实际采样数要和「各段时长 + 段间静默」对得上（误差 < 2ms）。"""
        for cue, segments in snd.CUES.items():
            expect = sum(ms for _f, ms in segments) + snd.GAP_MS * (len(segments) - 1)
            assert snd.duration_ms(cue) == expect
            frames = (len(snd.wav_bytes(cue)) - 44) // 2
            assert abs(frames / snd.SAMPLE_RATE * 1000 - expect) < 2

    def test_each_cue_is_distinct(self):
        """六个音型必须两两不同，否则听不出发生了什么。"""
        datas = [snd.wav_bytes(cue) for cue in snd.CUES]
        assert len(set(datas)) == len(datas)

    def test_record_and_replay_use_different_registers(self):
        """回放整体高一个音区：只靠音高也能分出"在录"还是"在放"。"""
        for action in ("start", "pause", "resume"):
            lo = max(f for f, _ in snd.CUES[f"record_{action}"])
            hi = min(f for f, _ in snd.CUES[f"replay_{action}"])
            assert lo < hi, f"{action}：回放音区应高于录制"

    def test_pause_is_reverse_of_start(self):
        """开始是上行、暂停是下行，方向相反才符合直觉。"""
        for action in ("record", "replay"):
            start = [f for f, _ in snd.CUES[f"{action}_start"]]
            pause = [f for f, _ in snd.CUES[f"{action}_pause"]]
            assert start == list(reversed(pause))

    def test_play_is_silent_when_disabled(self):
        assert snd.play("record_start") is False

    def test_unknown_cue_is_ignored(self):
        assert snd.play("no_such_cue") is False

    def test_play_calls_backend_async(self, monkeypatch):
        """开关打开时应当用异步方式交给系统，不能阻塞调用线程。

        注意必须是「文件 + 异步」：Windows 禁止 ``SND_MEMORY | SND_ASYNC``
        （实测抛 ``RuntimeError: Cannot play asynchronously from memory``）。
        """
        calls = []
        monkeypatch.setattr(snd, "_available", True)
        monkeypatch.setattr(snd.winsound, "PlaySound",
                            lambda data, flags: calls.append((data, flags)))
        snd.set_enabled(True)
        try:
            assert snd.play("record_pause") is True
        finally:
            snd.set_enabled(False)
        assert len(calls) == 1
        path, flags = calls[0]
        assert flags & snd.winsound.SND_ASYNC
        assert flags & snd.winsound.SND_FILENAME
        assert not (flags & snd.winsound.SND_MEMORY), "内存+异步组合会被系统拒绝"
        assert Path(path).exists()
        assert Path(path).read_bytes()[:4] == b"RIFF"

    def test_backend_failure_is_swallowed(self, monkeypatch):
        """无声卡/设备被独占时不能把异常抛给录制线程。"""
        def boom(*_a, **_k):
            raise RuntimeError("no audio device")

        monkeypatch.setattr(snd, "_available", True)
        monkeypatch.setattr(snd.winsound, "PlaySound", boom)
        snd.set_enabled(True)
        try:
            assert snd.play("replay_start") is False
        finally:
            snd.set_enabled(False)


# ===========================================================================
# 回放位置 ↔ 单步指针 的接力（2026-11-11）
# ===========================================================================
class TestPlaybackHandoff:
    """「回放跑了几步 → 暂停 → 单步」与「单步几步 → 继续回放」之间的位置接力。

    背景：``_enter_step_mode`` 旧实现在切模式前直接 ``stop_replay()``，
    而 ``stop()`` 把两个指针都归零，于是暂停后按单步永远从第一步重来。
    现在改成「先对齐 → 带指针停止」，两个指针可以互相换算。
    """

    @staticmethod
    def _player(**kwargs) -> MacroPlayer:
        """4 个独立点击步骤，raw 区间依次是 (0,2)(2,4)(4,6)(6,8)。

        ``CLICK_GAP`` 必须大于 :data:`ep.MULTI_CLICK_GAP_MS`：
        间隔过近的同点点击会被合并成「双击/连击」一步，步骤数就对不上了。
        """
        player = MacroPlayer(**kwargs)
        events: list[dict] = []
        for i in range(4):
            t = i * 300
            x = 10 + i * 40            # 落点也拉开，避免被判成连击
            events.append(ep.make_click_event(t, "press", "left", x, 10))
            events.append(ep.make_click_event(t + 40, "release", "left", x, 10))
        player.load(events)
        assert [(s.raw_start, s.raw_end) for s in player.steps] == [
            (0, 2), (2, 4), (4, 6), (6, 8)], "测试夹具的步骤分组被改动了，请同步断言"
        return player

    def test_align_counts_whole_steps_only(self):
        """暂停在某步中间时，那一步算未完成（从步首重跑）。"""
        player = self._player()
        player._position = 5                      # 第 3 步跑到一半
        assert player.align_step_index_to_position() == 2

    def test_align_at_exact_boundary(self):
        player = self._player()
        player._position = 4                      # 正好跑完第 2 步
        assert player.align_step_index_to_position() == 2

    def test_align_at_start_and_end(self):
        player = self._player()
        assert player.align_step_index_to_position() == 0
        player._position = len(player.events)
        assert player.align_step_index_to_position() == len(player.steps)

    def test_align_without_steps_is_zero(self):
        player = MacroPlayer()
        player._position = 5
        assert player.align_step_index_to_position() == 0

    def test_position_from_step_index(self):
        player = self._player()
        player.set_step_index(2)
        assert player.position_from_step_index() == player.steps[2].raw_start == 4
        player.set_step_index(0)
        assert player.position_from_step_index() == 0

    def test_position_at_end_wraps_to_zero(self):
        """指针在末尾时「继续回放」= 从头再放一轮。"""
        player = self._player()
        player.set_step_index(len(player.steps))
        assert player.position_from_step_index() == 0

    def test_set_step_index_syncs_position(self):
        player = self._player()
        assert player.set_step_index(3) == 3
        assert player.position == player.steps[3].raw_start == 6

    def test_set_step_index_clamps(self):
        player = self._player()
        assert player.set_step_index(99) == len(player.steps)
        assert player.position == 0               # 末尾 → 位置回到开头
        assert player.set_step_index(-3) == 0
        assert player.position == 0

    def test_stop_preserves_pointer_when_asked(self):
        player = self._player()
        player.set_step_index(2)
        player.stop(preserve_pointer=True)
        assert player.step_index == 2
        assert player.position == 4

    def test_stop_zeroes_pointer_by_default(self):
        """用户主动停止仍然归零：下次从头开始，不会半路接着跑。"""
        player = self._player()
        player.set_step_index(2)
        player.stop()
        assert player.step_index == 0
        assert player.position == 0

    def test_start_timed_honours_from_index(self):
        """回归：主循环曾无条件把 ``_position`` 重置成 0，from_index 形同虚设。"""
        seen: list[int] = []
        player = self._player(on_event=lambda idx, _evt: seen.append(idx))
        assert player.start_timed(from_index=6) is True
        try:
            deadline = time.monotonic() + 3.0
            while player.is_replaying and time.monotonic() < deadline:
                time.sleep(0.02)
        finally:
            player.stop()
        assert seen, "一条事件都没执行"
        assert seen[0] == 6, f"应从第 6 条事件起跑，实际从 {seen[0]} 起"
        assert max(seen) == 7

    def test_start_timed_from_zero_is_unchanged(self):
        """默认从 0 起跑的老行为不能被改坏。"""
        seen: list[int] = []
        player = self._player(on_event=lambda idx, _evt: seen.append(idx))
        assert player.start_timed() is True
        try:
            deadline = time.monotonic() + 3.0
            while player.is_replaying and time.monotonic() < deadline:
                time.sleep(0.02)
        finally:
            player.stop()
        assert seen[0] == 0


# ===========================================================================
# 快捷输入（文本模拟打字）
# ===========================================================================
class TestQuickInputFilter:
    """ASCII 过滤：中文、全角、Emoji 一律丢弃，半角符号一个不落。"""

    def test_mixed_chinese_dropped(self):
        assert qi.sanitize("abc中文123") == "abc123"

    def test_fullwidth_and_emoji_dropped(self):
        # 全角字母、全角标点、Emoji、制表符/换行都不在键盘按键表里
        assert qi.sanitize("ＡＢＣ１２３！？\t\n😀🎉") == ""

    def test_keeps_every_printable_ascii(self):
        """0x20–0x7E 必须原样保留——密码里的 `!@#$%^&*` 一个都不能少。"""
        printable = "".join(chr(c) for c in range(0x20, 0x7F))
        assert qi.sanitize(printable) == printable

    def test_control_chars_dropped(self):
        assert qi.sanitize("a\x00b\x07c\x1b") == "abc"

    def test_none_and_non_string(self):
        assert qi.sanitize(None) == ""
        assert qi.sanitize(123) == "123"

    def test_describe_strokes_counts_dropped(self):
        text = qi.describe_strokes("abc中文")
        assert "3 个字符" in text and "2 个非 ASCII" in text
        assert qi.describe_strokes("abc") == "共 3 个字符"


class TestQuickInputStrokes:
    """字符 -> 虚拟键码 的映射（``method="vk"`` 兜底通道用）。"""

    def test_lowercase_no_shift(self):
        assert qi.char_to_stroke("a") == (0x41, False)
        assert qi.char_to_stroke("z") == (0x5A, False)

    def test_uppercase_needs_shift(self):
        assert qi.char_to_stroke("A") == (0x41, True)

    def test_digits(self):
        assert qi.char_to_stroke("0") == (0x30, False)
        assert qi.char_to_stroke("9") == (0x39, False)

    def test_shifted_symbols(self):
        assert qi.char_to_stroke("!") == (0x31, True)
        assert qi.char_to_stroke("@") == (0x32, True)
        assert qi.char_to_stroke("?") == (0xBF, True)

    def test_plain_symbols(self):
        assert qi.char_to_stroke("-") == (0xBD, False)
        assert qi.char_to_stroke("/") == (0xBF, False)
        assert qi.char_to_stroke(" ") == (0x20, False)

    def test_oem_keys_are_not_ascii_codes(self):
        """符号键是 OEM 键，键码与字符编码不是一回事（`-` 不是 0x2D）。"""
        assert qi.char_to_stroke("-")[0] != ord("-")
        assert qi.char_to_stroke(";")[0] != ord(";")

    def test_untypable_returns_none(self):
        assert qi.char_to_stroke("中") is None
        assert qi.char_to_stroke("😀") is None
        assert qi.char_to_stroke("\n") is None
        assert qi.char_to_stroke("") is None
        assert qi.char_to_stroke("ab") is None

    def test_text_to_strokes_drops_untypable(self):
        strokes = qi.text_to_strokes("a中b😀c")
        assert len(strokes) == 3
        assert [vk for vk, _ in strokes] == [0x41, 0x42, 0x43]


class TestQuickInputTyping:
    """敲击：注入顺序、Shift 包裹、延时、异常中断。"""

    @staticmethod
    def _capture():
        calls: list[tuple[int, bool]] = []
        return calls, (lambda vk, up: calls.append((vk, up)) or True)

    def test_types_lowercase_as_down_up(self):
        calls, sender = self._capture()
        typed = qi.type_text("ab", delay_ms=1, method="vk", sender=sender,
                            sleep=lambda _s: None)
        assert typed == 2
        assert calls == [(0x41, False), (0x41, True), (0x42, False), (0x42, True)]

    def test_uppercase_wraps_with_shift(self):
        calls, sender = self._capture()
        qi.type_text("A", delay_ms=1, method="vk", sender=sender,
                       sleep=lambda _s: None)
        assert calls == [
            (qi.VK_SHIFT, False), (0x41, False), (0x41, True), (qi.VK_SHIFT, True),
        ]

    def test_filtered_text_is_shorter(self):
        """返回值 = 实际敲出的字符数，中英混合时小于原串长度。"""
        calls, sender = self._capture()
        typed = qi.type_text("a中b", delay_ms=1, method="vk", sender=sender,
                            sleep=lambda _s: None)
        assert typed == 2
        assert [vk for vk, up in calls if not up] == [0x41, 0x42]

    def test_shift_symbol_sequence(self):
        calls, sender = self._capture()
        qi.type_text("!", delay_ms=1, method="vk", sender=sender,
                       sleep=lambda _s: None)
        assert calls == [
            (qi.VK_SHIFT, False), (0x31, False), (0x31, True), (qi.VK_SHIFT, True),
        ]

    def test_delay_between_chars_only(self):
        """3 个字符之间只等 2 次；末尾不空等（否则每段输入都白拖一个间隔）。"""
        waits: list[float] = []
        _, sender = self._capture()
        qi.type_text("abc", delay_ms=10, sender=sender, sleep=waits.append)
        assert waits == [0.01, 0.01]

    def test_delay_clamped(self):
        waits: list[float] = []
        _, sender = self._capture()
        qi.type_text("ab", delay_ms=999, sender=sender, sleep=waits.append)
        assert waits == [qi.MAX_DELAY_MS / 1000]
        waits.clear()
        qi.type_text("ab", delay_ms=0, sender=sender, sleep=waits.append)
        assert waits == [qi.MIN_DELAY_MS / 1000]

    def test_nothing_to_type(self):
        calls, sender = self._capture()
        assert qi.type_text("中文", delay_ms=1, sender=sender,
                            sleep=lambda _s: None) == 0
        assert calls == []

    def test_sender_exception_stops_cleanly(self):
        """注入被安全软件拦掉时不能把线程炸掉，返回已经打出去的字数。"""
        sent: list[int] = []

        def boom(vk: int, up: bool) -> bool:
            if len(sent) >= 2:
                raise OSError("被拦截")
            sent.append(vk)
            return True

        typed = qi.type_text("abcd", delay_ms=1, method="vk", sender=boom,
                            sleep=lambda _s: None)
        assert typed == 1             # a 敲完，b 开始就抛了
        assert sent == [0x41, 0x41]

    def test_clamp_delay_bounds(self):
        assert qi.clamp_delay(5) == 5
        assert qi.clamp_delay(-3) == qi.MIN_DELAY_MS
        assert qi.clamp_delay(10_000) == qi.MAX_DELAY_MS
        assert qi.clamp_delay("bad") == qi.DEFAULT_DELAY_MS
        assert qi.clamp_delay(None) == qi.DEFAULT_DELAY_MS

    def test_should_stop_aborts_before_next_char(self):
        """录制/回放一开始，剩下的字符立刻不打了（否则会被录进脚本）。"""
        calls, sender = self._capture()
        typed = qi.type_text("abcdef", delay_ms=1, sender=sender,
                             sleep=lambda _s: None,
                             should_stop=lambda: len(calls) >= 4)
        # 每个字符 2 次调用（按下+抬起），敲完 2 个字符后停下
        assert typed == 2
        assert len(calls) == 4

    def test_should_stop_at_start_types_nothing(self):
        calls, sender = self._capture()
        assert qi.type_text("abc", delay_ms=1, sender=sender,
                            sleep=lambda _s: None,
                            should_stop=lambda: True) == 0
        assert calls == []


class TestQuickInputMethods:
    """两条注入通道：默认 ``physical``（像真键盘），``unicode`` 仍可显式指定。

    为什么还留着 unicode 通道：实测中文输入法开着时，按 vk 发的 `b` 会被拼成
    「杯」、`;` 变成「；」，密码整段报废；`CapsLock` 亮着时 Shift 大小写还会
    翻过来。`KEYEVENTF_UNICODE` 把字符直接塞进消息队列，三个坑全绕开——
    但受保护控件（QQ 密码框）不认它，所以它只能是可选项，不能是默认。
    """

    @staticmethod
    def _capture():
        calls: list[tuple[object, bool]] = []
        return calls, (lambda payload, up: calls.append((payload, up)) or True)

    def test_default_is_auto(self):
        assert qi.DEFAULT_METHOD == "auto"
        assert qi.TYPING_METHODS == ("auto", "unicode", "physical", "simulate",
                                     "message", "vk")

    def test_normalize_method(self):
        assert qi.normalize_method("unicode") == "unicode"
        assert qi.normalize_method("PHYSICAL") == "physical"
        assert qi.normalize_method("SIMULATE") == "simulate"
        assert qi.normalize_method("MESSAGE") == "message"
        assert qi.normalize_method("VK") == "vk"
        assert qi.normalize_method(" vk ") == "vk"
        # 写错/缺失一律回落默认，别让打字直接哑掉
        assert qi.normalize_method("乱写") == "auto"
        assert qi.normalize_method(None) == "auto"

    def test_unicode_sends_characters_not_keycodes(self):
        calls, sender = self._capture()
        typed = qi.type_text("Ab!", delay_ms=1, method="unicode",
                             sender=sender, sleep=lambda _s: None)
        assert typed == 3
        assert calls == [("A", False), ("A", True), ("b", False), ("b", True),
                         ("!", False), ("!", True)]

    def test_unicode_path_filters_non_ascii(self):
        calls, sender = self._capture()
        assert qi.type_text("a中b😀c", delay_ms=1, method="unicode",
                            sender=sender, sleep=lambda _s: None) == 3
        assert [ch for ch, up in calls if not up] == ["a", "b", "c"]

    def test_unicode_groups_have_down_and_up(self):
        assert qi._unicode_groups("ab") == [
            [("a", False), ("a", True)], [("b", False), ("b", True)],
        ]

    def test_vk_groups_wrap_uppercase_with_shift(self):
        assert qi._vk_groups("A") == [
            [(qi.VK_SHIFT, False), (0x41, False), (0x41, True), (qi.VK_SHIFT, True)],
        ]

    def test_vk_groups_plain_char_has_no_shift(self):
        assert qi._vk_groups("a") == [[(0x41, False), (0x41, True)]]

    def test_vk_method_still_works(self):
        calls, sender = self._capture()
        qi.type_text("a", delay_ms=1, method="vk", sender=sender,
                     sleep=lambda _s: None)
        assert calls == [(0x41, False), (0x41, True)]

    def test_delay_counted_per_character_not_per_event(self):
        """`!` 在 vk 通道是 4 条事件，但仍只占 1 个字符位——延时按字符算。"""
        waits: list[float] = []
        _, sender = self._capture()
        qi.type_text("!!", delay_ms=10, method="vk", sender=sender,
                     sleep=waits.append)
        assert waits == [0.01]


class TestQuickInputAutoFallback:
    """``auto`` 通道：注入被系统拒绝时自动改走窗口消息。

    两级判据（2026-11-12 对照实验后修正）：

    * 注入**整体**被封（``BlockInput`` / 反注入驱动）→ 探针读回 0 → 走窗口消息；
    * 注入能进系统，但目标只挑食某一种形态 → 探针测不出来，
      所以第一级直接选最像真键盘的 ``physical``；
    * 目标收下事件却仍然不显示字符（QQ 密码框收 ``physical`` 就正常）时，
      ``SendInput`` 没有任何返回码能告诉你，只能靠选对通道规避。
    """

    def test_auto_picks_physical_by_default(self):
        """``auto`` + 测试替身：通道是 ``physical``（vk+扫描码），不是字符注入。

        2026-11-12 对照实验：QQ 游戏大厅的密码框拒收 ``KEYEVENTF_UNICODE``，
        但收任何带真扫描码的按键（参考工具就是这么敲进去的）。所以 auto 的
        第一级必须改成 ``physical``。
        """
        calls: list[tuple[int, bool]] = []
        seen: list[str] = []
        typed = qi.type_text(
            "ab", delay_ms=1,
            sender=lambda ch, up: calls.append((ch, up)) or True,
            sleep=lambda _s: None, report=seen.append)
        assert typed == 2
        assert seen == ["physical"]
        assert calls == [(0x41, False), (0x41, True), (0x42, False), (0x42, True)]

    def test_falls_back_to_messages_when_blocked(self, monkeypatch):
        used: list[str] = []
        monkeypatch.setattr("core.direct_input.type_text",
                            lambda text, **kw: used.append(text) or len(qi.sanitize(text)))
        seen: list[str] = []
        calls: list[tuple[int, bool]] = []
        typed = qi.type_text(
            "ab", delay_ms=1,
            sender=lambda ch, up: calls.append((ch, up)) or False,
            sleep=lambda _s: None, report=seen.append)
        assert typed == 2
        assert seen == ["message"]
        assert used == ["ab"], "整段重送，不能只送剩下的"
        assert calls == [(0x41, False)], "只试一次就切通道，别逐个去撞"

    def test_reports_message_failed_when_nothing_arrives(self, monkeypatch):
        monkeypatch.setattr("core.direct_input.type_text", lambda text, **kw: 0)
        seen: list[str] = []
        assert qi.type_text("ab", delay_ms=1, sender=lambda ch, up: False,
                            sleep=lambda _s: None, report=seen.append) == 0
        assert seen == ["message-failed"]

    def test_explicit_unicode_never_falls_back(self, monkeypatch):
        """钉死 unicode 时不许偷偷换通道——排障要可复现。"""
        called: list[str] = []
        monkeypatch.setattr("core.direct_input.type_text",
                            lambda text, **kw: called.append(text) or 99)
        typed = qi.type_text("ab", delay_ms=1, method="unicode",
                             sender=lambda ch, up: False,
                             sleep=lambda _s: None)
        assert typed == 2
        assert called == []

    def test_message_method_skips_sendinput_entirely(self, monkeypatch):
        called: list[str] = []
        monkeypatch.setattr("core.direct_input.type_text",
                            lambda text, **kw: called.append(text) or len(qi.sanitize(text)))
        seen: list[str] = []
        assert qi.type_text("ab", delay_ms=1, method="message",
                            report=seen.append) == 2
        assert called == ["ab"]
        assert seen == ["message"]

    # ---- auto 的三级阶梯：物理按键 -> 仅扫描码 -> 窗口消息 ----
    def test_auto_probes_before_typing(self, monkeypatch):
        """整段下发之前必须先探针：探不到就别假装敲进去了。"""
        probes: list[bool] = []

        def fake_probe(*, scancode: bool = False) -> bool:
            probes.append(scancode)
            return True

        monkeypatch.setattr(qi, "injection_delivered", fake_probe)
        calls: list[tuple] = []
        monkeypatch.setitem(qi._SENDERS, "physical",
                            lambda payload, up: calls.append(payload) or True)
        assert qi.type_text("ab", delay_ms=1, sleep=lambda _s: None) == 2
        assert probes == [False], "第一条通道能用就别再去探扫描码"
        assert calls == [0x41, 0x41, 0x42, 0x42], "第一级走 physical，下发虚拟键码"

    def test_auto_uses_scancode_when_char_channel_blocked(self, monkeypatch):
        """字符注入被拦但扫描码能过：走「模拟按键」这一级。"""
        probes: list[bool] = []

        def fake_probe(*, scancode: bool = False) -> bool:
            probes.append(scancode)
            return scancode                    # 字符通道 False，扫描码 True

        monkeypatch.setattr(qi, "injection_delivered", fake_probe)
        messages: list[str] = []
        monkeypatch.setattr("core.direct_input.type_text",
                            lambda text, **kw: messages.append(text) or 0)
        calls: list[tuple] = []
        monkeypatch.setitem(qi._SENDERS, "simulate",
                            lambda payload, up: calls.append((payload, up)) or True)
        seen: list[str] = []
        assert qi.type_text("aB", delay_ms=1, sleep=lambda _s: None,
                            report=seen.append) == 2
        assert probes == [False, True]
        assert seen == ["simulate"]
        assert messages == [], "扫描码通道能用就不该再退到窗口消息"
        assert calls[0] == (0x41, False), "扫描码通道按虚拟键码下发"

    def test_auto_falls_back_to_messages_when_both_channels_blocked(self, monkeypatch):
        monkeypatch.setattr(qi, "injection_delivered", lambda **kw: False)
        used: list[str] = []
        monkeypatch.setattr("core.direct_input.type_text",
                            lambda text, **kw: used.append(text) or len(qi.sanitize(text)))
        seen: list[str] = []
        assert qi.type_text("ab", delay_ms=1, sleep=lambda _s: None,
                            report=seen.append) == 2
        assert used == ["ab"], "两条注入通道都不通时整段改走窗口消息"
        assert seen == ["message"]

    def test_explicit_physical_uses_full_key_sender(self, monkeypatch):
        """钉死 physical：走「键码+扫描码」那条，且不探针、不换通道。"""
        probes: list[bool] = []
        monkeypatch.setattr(qi, "injection_delivered",
                            lambda **kw: probes.append(True) or True)
        calls: list[tuple] = []
        monkeypatch.setitem(qi._SENDERS, "physical",
                            lambda payload, up: calls.append((payload, up)) or True)
        seen: list[str] = []
        assert qi.type_text("aB", delay_ms=1, method="physical",
                            sleep=lambda _s: None, report=seen.append) == 2
        assert probes == []
        assert seen == ["physical"]
        assert calls[0] == (0x41, False), "physical 通道按虚拟键码下发"

    def test_explicit_simulate_skips_probing_and_messages(self, monkeypatch):
        """钉死 simulate 时既不探针也不换通道——排障要可复现。"""
        probes: list[bool] = []
        monkeypatch.setattr(qi, "injection_delivered",
                            lambda **kw: probes.append(True) or True)
        messages: list[str] = []
        monkeypatch.setattr("core.direct_input.type_text",
                            lambda text, **kw: messages.append(text) or 0)
        calls: list[tuple] = []
        monkeypatch.setitem(qi._SENDERS, "simulate",
                            lambda payload, up: calls.append((payload, up)) or True)
        seen: list[str] = []
        assert qi.type_text("ab", delay_ms=1, method="simulate",
                            sleep=lambda _s: None, report=seen.append) == 2
        assert probes == []
        assert messages == []
        assert seen == ["simulate"]


class TestDirectInputMessages:
    """窗口消息通道：lParam 组装、逐字符消息、Edit 阶梯与读回验证。"""

    def test_key_lparam_has_scan_code(self):
        lp = di.key_lparam(0x41)                 # 'A'
        assert lp & 0xFFFF == 1                  # 重复次数
        assert 0 < (lp >> 16) & 0xFF             # 扫描码必须真填
        assert not lp & (1 << 31)                # 按下：转换位为 0

    def test_key_lparam_up_sets_transition_bits(self):
        lp = di.key_lparam(0x41, up=True)
        assert lp & (1 << 30) and lp & (1 << 31)

    def test_type_text_posts_only_char_messages(self, monkeypatch):
        """每个字符**只发一条** WM_CHAR。

        实测：再补 WM_KEYDOWN/WM_KEYUP 会被界面二次翻译成字符，
        上屏变成「Ab3!@-;:Q」+「ab312-;;q」两份。
        """
        monkeypatch.setattr(di, "is_edit_control", lambda hwnd: False)
        posted: list[tuple] = []
        typed = di.type_text("aB", hwnd=1234, delay_ms=1,
                             post=lambda *a: posted.append(a) or True,
                             sleep=lambda _s: None)
        assert typed == 2
        assert [m for (_h, m, _w, _l) in posted] == [di.WM_CHAR, di.WM_CHAR]
        assert [chr(w) for (_h, _m, w, _l) in posted] == ["a", "B"]
        # lParam 仍要带扫描码（部分框架靠它判断重复次数/键位）
        assert all((_l >> 16) & 0xFF for (_h, _m, _w, _l) in posted)

    def test_type_text_filters_non_ascii(self, monkeypatch):
        monkeypatch.setattr(di, "is_edit_control", lambda hwnd: False)
        posted: list[tuple] = []
        assert di.type_text("a中b😀", hwnd=1, delay_ms=1,
                            post=lambda *a: posted.append(a) or True,
                            sleep=lambda _s: None) == 2
        assert [chr(w) for (_h, m, w, _l) in posted if m == di.WM_CHAR] == ["a", "b"]

    def test_no_focus_window_returns_zero(self, monkeypatch):
        monkeypatch.setattr(di, "focus_window", lambda: 0)
        assert di.type_text("ab", delay_ms=1) == 0

    def test_refuses_when_target_rejects_messages(self, monkeypatch):
        """UIPI / 目标拒收消息：一个字都别往里发，返回 0 让上层报警。"""
        monkeypatch.setattr(di, "focus_window", lambda: 4321)
        monkeypatch.setattr(di, "can_post", lambda hwnd: (False, di.ERROR_ACCESS_DENIED))
        posted: list[tuple] = []
        assert di.type_text("ab", delay_ms=1,
                            post=None) == 0
        assert posted == []

    def test_edit_control_gets_whole_text_at_once(self, monkeypatch):
        """标准 Edit：WM_SETTEXT 一次写完（追加，不覆盖），不再逐字符。"""
        monkeypatch.setattr(di, "is_edit_control", lambda hwnd: True)
        store = {"text": "old"}
        monkeypatch.setattr(di, "read_text", lambda hwnd, **kw: store["text"])

        def fake_set(hwnd, text, **kw):
            store["text"] = text
            return True

        monkeypatch.setattr(di, "set_text", fake_set)
        posted: list[tuple] = []
        typed = di.type_text("abc", hwnd=7, delay_ms=1,
                             post=lambda *a: posted.append(a) or True,
                             sleep=lambda _s: None)
        assert typed == 3
        assert store["text"] == "oldabc", "必须是追加语义，不能清掉已有内容"
        assert posted == [], "写成功了就不该再逐字符发一遍"

    def test_edit_ladder_falls_back_when_content_unchanged(self, monkeypatch):
        """读回没变化 = 这个「Edit」其实不吃 WM_SETTEXT，要退到逐字符。"""
        monkeypatch.setattr(di, "is_edit_control", lambda hwnd: True)
        monkeypatch.setattr(di, "read_text", lambda hwnd, **kw: "old")
        monkeypatch.setattr(di, "set_text", lambda hwnd, text, **kw: True)
        posted: list[tuple] = []
        typed = di.type_text("ab", hwnd=7, delay_ms=1,
                             post=lambda *a: posted.append(a) or True,
                             sleep=lambda _s: None)
        assert typed == 2
        assert len([1 for (_h, m, _w, _l) in posted if m == di.WM_CHAR]) == 2

    def test_should_stop_halts_message_typing(self, monkeypatch):
        monkeypatch.setattr(di, "is_edit_control", lambda hwnd: False)
        posted: list[tuple] = []
        typed = di.type_text("abcdef", hwnd=1, delay_ms=1,
                             post=lambda *a: posted.append(a) or True,
                             sleep=lambda _s: None,
                             should_stop=lambda: len(posted) >= 2)
        assert typed == 2


def _legacy_dpapi_cipher(text: str) -> str:
    """造一份**旧格式**（``enc1:``，只用 DPAPI、不带附加熵）的密文。

    只为测兼容：老配置里的密文长这样，升级逻辑必须读得懂。
    """
    import base64
    import ctypes
    import ctypes.wintypes as wt

    class _BLOB(ctypes.Structure):
        _fields_ = [("cbData", wt.DWORD), ("pbData", ctypes.POINTER(ctypes.c_char))]

    raw = text.encode("utf-8")
    buf = ctypes.create_string_buffer(raw, len(raw))
    blob_in = _BLOB(len(raw), ctypes.cast(buf, ctypes.POINTER(ctypes.c_char)))
    blob_out = _BLOB()
    crypt32 = ctypes.WinDLL("crypt32", use_last_error=True)
    crypt32.CryptProtectData.argtypes = [
        ctypes.POINTER(_BLOB), wt.LPCWSTR, ctypes.POINTER(_BLOB),
        ctypes.c_void_p, ctypes.c_void_p, wt.DWORD, ctypes.POINTER(_BLOB)]
    crypt32.CryptProtectData.restype = wt.BOOL
    if not crypt32.CryptProtectData(
            ctypes.byref(blob_in), "MacroSmith", None, None, None, 0x1,
            ctypes.byref(blob_out)):
        raise RuntimeError("CryptProtectData 失败")
    data = ctypes.string_at(blob_out.pbData, blob_out.cbData)
    ctypes.windll.kernel32.LocalFree(blob_out.pbData)
    return "enc1:" + base64.b64encode(data).decode("ascii")


class TestQuickInputCrypto:
    """密码本地加密（DPAPI）与降级。"""

    def test_roundtrip_ascii(self):
        enc = qi.protect("P@ssw0rd!")
        assert qi.is_protected(enc)
        assert qi.unprotect(enc) == "P@ssw0rd!"

    def test_roundtrip_non_ascii(self):
        """存的是密码原文（可能含中文），加密层不能只认 ASCII。"""
        enc = qi.protect("密码abc123")
        assert qi.unprotect(enc) == "密码abc123"

    def test_empty_stays_empty(self):
        assert qi.protect("") == ""
        assert qi.unprotect("") == ""

    def test_ciphertext_hides_plaintext(self):
        """落盘内容里不能出现明文片段——这是整个加密的意义。"""
        enc = qi.protect("SuperSecret123")
        assert "SuperSecret123" not in enc
        assert enc.startswith(qi.PROTECT_PREFIX)

    def test_plaintext_passthrough(self):
        """没有前缀就当明文（兼容手工编辑与加密不可用的降级场景）。"""
        assert not qi.is_protected("plain")
        assert qi.unprotect("plain") == "plain"

    def test_broken_cipher_returns_empty(self):
        """解不开时返回空串：把密文当密码敲出去只会更糟。"""
        assert qi.unprotect(qi.PROTECT_PREFIX + "不是base64") == ""

    def test_same_plaintext_different_cipher(self):
        """DPAPI 每次加密带随机盐，两次结果不该相同（可看出没被固定密钥硬编码）。"""
        assert qi.protect("abc") != qi.protect("abc")

    def test_cipher_has_entropy_prefix(self):
        """当前格式是 ``enc2:``（带附加熵），不是旧的 ``enc1:``。

        这条测试锁的是**产品要求**：config.json 里的密文，只有宏匠能解开，
        别的程序（哪怕以同一个 Windows 用户运行）读到也解不出明文。
        ``enc1`` 只按用户加密，任何同用户进程都能解开，所以不能再产。
        """
        assert qi.PROTECT_PREFIX == "enc2:"
        assert qi.LEGACY_PROTECT_PREFIX == "enc1:"
        assert qi.protect("x").startswith("enc2:")

    def test_third_party_without_entropy_cannot_decrypt(self):
        """模拟「第三方工具」：拿到密文、也知道用户上下文，但没有附加熵。

        直接调 ``CryptUnprotectData``（不带 pOptionalEntropy）必须失败——
        这正是「只有宏匠读得出来」的技术含义。
        """
        import base64
        import ctypes
        import ctypes.wintypes as wt

        from core.quick_input import IS_WINDOWS

        if not IS_WINDOWS:  # pragma: no cover - 非 Windows 无 DPAPI
            pytest.skip("仅 Windows 有 DPAPI")

        enc = qi.protect("ThirdPartyCannotRead")
        data = base64.b64decode(enc.split(":", 1)[1])

        class _BLOB(ctypes.Structure):
            _fields_ = [("cbData", wt.DWORD), ("pbData", ctypes.POINTER(ctypes.c_char))]

        buf = ctypes.create_string_buffer(data, len(data))
        blob_in = _BLOB(len(data), ctypes.cast(buf, ctypes.POINTER(ctypes.c_char)))
        blob_out = _BLOB()
        crypt32 = ctypes.WinDLL("crypt32", use_last_error=True)
        crypt32.CryptUnprotectData.argtypes = [
            ctypes.POINTER(_BLOB), ctypes.POINTER(wt.LPWSTR), ctypes.POINTER(_BLOB),
            ctypes.c_void_p, ctypes.c_void_p, wt.DWORD, ctypes.POINTER(_BLOB)]
        crypt32.CryptUnprotectData.restype = wt.BOOL
        ok = crypt32.CryptUnprotectData(
            ctypes.byref(blob_in), None, None, None, None, 0x1,
            ctypes.byref(blob_out))
        assert not ok, "不带附加熵竟然解开了 —— 加密等于没做"

    def test_legacy_cipher_still_readable(self):
        """旧密文（``enc1:``，无附加熵）必须还能读：老用户升级后密码不能凭空消失。"""
        from core.quick_input import IS_WINDOWS

        if not IS_WINDOWS:  # pragma: no cover
            pytest.skip("仅 Windows 有 DPAPI")

        legacy = _legacy_dpapi_cipher("LegacyPass1")
        assert qi.is_protected(legacy)
        assert qi.needs_upgrade(legacy)
        assert qi.unprotect(legacy) == "LegacyPass1"


class TestQuickInputConfig:
    """配置项：默认关闭、热键按需注册、密码加密落盘。"""

    @pytest.fixture()
    def cfg(self, tmp_path):
        """用临时配置文件。

        不能读本机真实 ``config.json``：用户只要自己开一次「快捷输入」并存过
        密码，这里立刻变红——那测的是用户配置，不是默认值。
        """
        return Config(tmp_path / "config.json")

    def test_default_disabled(self, cfg):
        """默认关闭：F1/F2/F3 在多数软件里另有用途，不能开箱就抢。"""
        assert cfg.quick_input_enabled is False
        assert cfg.quick_paste_enabled is True
        assert cfg.quick_delay_ms == 8

    def test_hotkeys_unbound_by_default(self, cfg):
        """快捷输入的四条热键出厂也不绑（由快捷键方案决定）。"""
        assert cfg.hotkey("quick_paste") == ""
        assert [cfg.hotkey(f"quick_pwd_{i}") for i in (1, 2, 3)] == ["", "", ""]
        # 「标准方案」里仍然有这四个键，选它就能用
        for action in QUICK_HOTKEY_ACTIONS:
            assert action in STANDARD_HOTKEYS

    def test_method_defaults_to_auto(self, cfg):
        """默认必须是 auto：钉死某条通道等于关掉整条降级阶梯。

        2026-11-11 实测踩过：``mode`` 被写成 ``unicode`` 时，探针与降级全部
        跳过，状态栏报「已敲入 N 个字符」，受保护窗口里却一个字都没有。
        """
        assert cfg.quick_method == "auto"

    def test_method_persists_and_validates(self, cfg, tmp_path):
        cfg.set("quick_input.mode", "physical")
        cfg.save()
        assert Config(tmp_path / "config.json").quick_method == "physical"
        # 手工改坏的值在加载时被折回 auto，不让打字哑掉
        cfg.set("quick_input.mode", "乱写")
        cfg.save()
        assert Config(tmp_path / "config.json").quick_method == "auto"

    def test_click_first_defaults_on_and_persists(self, cfg, tmp_path):
        """「敲字前先点一下左键」默认开。

        QQ / 腾讯微云 / WeGame 的登录框是页面内输入框，只有收到真实鼠标按下
        才把键盘焦点交给那个框；不点就把按键丢掉（2026-11-12 用户实测，
        参考工具也是「先点一下再敲」）。
        """
        assert cfg.quick_click_first is True
        cfg.set("quick_input.click_first", False)
        cfg.save()
        assert Config(tmp_path / "config.json").quick_click_first is False

    def test_quick_actions_not_in_global_labels(self):
        """快捷输入有自己的设置区域，不能混进「全局热键」列表。"""
        for action in QUICK_HOTKEY_ACTIONS:
            assert action not in HOTKEY_LABELS

    def test_bindings_empty_when_disabled(self, cfg):
        """关着就一条都不注册，否则独占钩子会白白吞掉 F1–F4。"""
        cfg.set_quick_password("pwd_1", "abc")
        assert cfg.quick_hotkey_bindings() == {}

    def test_bindings_only_for_filled_slots(self, cfg):
        """只有「填了密码 + 设了键」的槽才注册。"""
        cfg.set("quick_input.enabled", True)
        # 出厂不绑键 → 一条都不注册（不是「默默按 F1」）
        assert cfg.quick_hotkey_bindings() == {}
        cfg.set_hotkey("quick_paste", "f1")
        cfg.set_hotkey("quick_pwd_2", "f3")
        assert cfg.quick_hotkey_bindings() == {"quick_paste": "f1"}
        cfg.set_quick_password("pwd_2", "xyz")
        assert cfg.quick_hotkey_bindings() == {
            "quick_paste": "f1", "quick_pwd_2": "f3"}

    def test_paste_switch_respected(self, cfg):
        cfg.set("quick_input.enabled", True)
        cfg.set("quick_input.paste_enabled", False)
        assert "quick_paste" not in cfg.quick_hotkey_bindings()

    def test_password_saved_encrypted(self, tmp_path):
        path = tmp_path / "c.json"
        cfg = Config(path)
        cfg.set("quick_input.enabled", True)
        cfg.set_quick_password("pwd_1", "MyPass123")
        cfg.save()
        raw = json.loads(path.read_text(encoding="utf-8"))
        stored = raw["quick_input"]["pwd_1"]
        assert stored.startswith(qi.PROTECT_PREFIX)
        assert "MyPass123" not in stored
        # 重新加载仍能解出原文
        assert Config(path).quick_password("pwd_1") == "MyPass123"

    def test_delay_is_clamped_in_sanitize(self, tmp_path):
        path = tmp_path / "c.json"
        path.write_text(json.dumps({"quick_input": {"delay_ms": 99999}}), encoding="utf-8")
        assert Config(path).quick_delay_ms == qi.MAX_DELAY_MS
        path.write_text(json.dumps({"quick_input": {"delay_ms": "x"}}), encoding="utf-8")
        assert Config(path).quick_delay_ms == qi.DEFAULT_DELAY_MS

    def test_legacy_config_gets_defaults(self, tmp_path):
        """老配置文件没有 quick_input 段，深合并要自动补齐。"""
        path = tmp_path / "c.json"
        path.write_text(json.dumps({"hotkeys": {"record_stop": "f9"}}), encoding="utf-8")
        cfg = Config(path)
        assert cfg.quick_input_enabled is False
        assert cfg.get("quick_input.delay_ms") == 8
        for slot in QUICK_PASSWORD_SLOTS:
            assert cfg.get(f"quick_input.{slot}") == ""

    def test_quick_hotkeys_are_parseable(self):
        """改键后的 token 必须能被 HotkeyManager 解析，否则注册会静默失败。"""
        from core.hotkey_manager import probe_hotkey

        for token in ("f1", "f2", "f3", "f4"):
            assert probe_hotkey(token)

    def test_upgrade_legacy_cipher(self, tmp_path):
        """旧的 ``enc1:`` 密文读到就升级成 ``enc2:``，且明文一字不差。

        「同一用户下任何程序都能解开」的旧格式必须淘汰，但用户存过的密码
        不能因此丢失——先按旧格式读出来，再按新格式写回去。
        """
        from core.quick_input import IS_WINDOWS, needs_upgrade

        if not IS_WINDOWS:  # pragma: no cover - 非 Windows 无 DPAPI
            pytest.skip("仅 Windows 有 DPAPI")

        path = tmp_path / "c.json"
        legacy = _legacy_dpapi_cipher("OldPass888")
        path.write_text(json.dumps(
            {"quick_input": {"pwd_2": legacy}}), encoding="utf-8")

        cfg = Config(path)
        assert qi.unprotect(cfg.get("quick_input.pwd_2")) == "OldPass888"
        assert cfg.upgrade_quick_passwords() == 1
        cfg.save()

        raw = json.loads(path.read_text(encoding="utf-8"))
        assert raw["quick_input"]["pwd_2"].startswith("enc2:")
        assert not needs_upgrade(raw["quick_input"]["pwd_2"])
        # 升级之后仍然读得出原文
        assert Config(path).quick_password("pwd_2") == "OldPass888"
        # 再跑一次是空操作（幂等）
        assert Config(path).upgrade_quick_passwords() == 0


class TestQuickInputSendKey:
    """win_input.send_key：键盘注入的底层调用。"""

    def test_click_left_sends_down_then_up(self, monkeypatch):
        """补点击：先 LEFTDOWN 再 LEFTUP，不移动指针，且带本程序标记。

        页面内输入框（QQ / 腾讯微云 / WeGame 登录框）只认真实鼠标按下，
        所以这两条事件的顺序和标记都不能错。
        """
        seen: list = []
        monkeypatch.setattr(win_input, "_call_send_input",
                            lambda inp: seen.append(inp) or 1)
        assert win_input.click_left(hold_ms=0) is True
        assert [i.mi.dwFlags for i in seen] == [win_input.MOUSEEVENTF_LEFTDOWN,
                                                win_input.MOUSEEVENTF_LEFTUP]
        assert all(i.type == win_input.INPUT_MOUSE for i in seen)
        assert all((i.mi.dx, i.mi.dy) == (0, 0) for i in seen), "不许挪指针"
        assert all(i.mi.dwExtraInfo == win_input.INJECT_TAG for i in seen)

    def test_click_left_failure_returns_false(self, monkeypatch):
        monkeypatch.setattr(win_input, "_call_send_input", lambda inp: 0)
        assert win_input.click_left(hold_ms=0) is False

    def test_send_key_calls_send_input(self, monkeypatch):
        seen: list = []
        monkeypatch.setattr(win_input, "_call_send_input",
                            lambda inp: seen.append(inp) or 1)
        assert win_input.send_key(0x41) is True
        assert seen[0].type == win_input.INPUT_KEYBOARD
        assert seen[0].ki.wVk == 0x41
        assert seen[0].ki.dwFlags == 0

    def test_send_key_up_sets_flag(self, monkeypatch):
        seen: list = []
        monkeypatch.setattr(win_input, "_call_send_input",
                            lambda inp: seen.append(inp) or 1)
        win_input.send_key(0x41, up=True)
        assert seen[0].ki.dwFlags & win_input.KEYEVENTF_KEYUP

    def test_send_key_failure_returns_false(self, monkeypatch):
        monkeypatch.setattr(win_input, "_call_send_input", lambda inp: 0)
        monkeypatch.setattr(win_input, "_warn_once", lambda *a, **k: None)
        assert win_input.send_key(0x41) is False

    def test_send_char_uses_unicode_flag(self, monkeypatch):
        """字符通道：wVk 留 0、字符进 wScan、带 KEYEVENTF_UNICODE。

        这三条正是它躲开输入法/键盘布局/CapsLock 的原因，缺一条就会被
        中文输入法拼成别的字。
        """
        seen: list = []
        monkeypatch.setattr(win_input, "_call_send_input",
                            lambda inp: seen.append(inp) or 1)
        assert win_input.send_char("A") is True
        assert seen[0].type == win_input.INPUT_KEYBOARD
        assert seen[0].ki.wVk == 0
        assert seen[0].ki.wScan == ord("A")
        assert seen[0].ki.dwFlags & win_input.KEYEVENTF_UNICODE
        assert not seen[0].ki.dwFlags & win_input.KEYEVENTF_KEYUP

    def test_send_char_up_sets_both_flags(self, monkeypatch):
        seen: list = []
        monkeypatch.setattr(win_input, "_call_send_input",
                            lambda inp: seen.append(inp) or 1)
        win_input.send_char("中", up=True)
        assert seen[0].ki.wScan == ord("中")
        assert seen[0].ki.dwFlags & win_input.KEYEVENTF_UNICODE
        assert seen[0].ki.dwFlags & win_input.KEYEVENTF_KEYUP

    def test_send_char_rejects_non_single_char(self, monkeypatch):
        """多字符/空串直接拒掉：一次 SendInput 只能表达一个字符。"""
        monkeypatch.setattr(win_input, "_call_send_input", lambda inp: 1)
        assert win_input.send_char("ab") is False
        assert win_input.send_char("") is False

    # ---- 物理按键通道（wVk + wScan 都填）----
    def test_send_physical_key_fills_both_fields(self, monkeypatch):
        """最像真键盘的一条：键码与扫描码必须同时填准，且不带标志位。

        目标程序若在应用层校验「键码与扫描码是否匹配」，``unicode``
        （wVk=0）和 ``simulate``（wScan=0 的 vk）都会被判成假按键，
        只有这条能过——所以两个字段一个都不能省。
        """
        seen: list = []
        monkeypatch.setattr(win_input, "_call_send_input",
                            lambda inp: seen.append(inp) or 1)
        assert win_input.send_physical_key(0x41) is True      # 'A'
        assert seen[0].ki.wVk == 0x41
        assert seen[0].ki.wScan == 0x1E, "扫描码必须按 MapVirtualKey 填"
        assert seen[0].ki.dwFlags == 0, "不能带 UNICODE / SCANCODE 标志"

    def test_send_physical_key_up_sets_keyup_only(self, monkeypatch):
        seen: list = []
        monkeypatch.setattr(win_input, "_call_send_input",
                            lambda inp: seen.append(inp) or 1)
        win_input.send_physical_key(0x41, up=True)
        assert seen[0].ki.dwFlags == win_input.KEYEVENTF_KEYUP

    # ---- 扫描码通道（KEYEVENTF_SCANCODE）----
    def test_send_key_scancode_uses_scan_not_vk(self, monkeypatch):
        """扫描码通道：wVk 必须留 0，键位只写在 wScan 里。

        写回 wVk 就成了字符通道的孪生兄弟，等于没换通道——两条通道的
        区别正是「只给扫描码 vs 只给字符」。
        """
        seen: list = []
        monkeypatch.setattr(win_input, "_call_send_input",
                            lambda inp: seen.append(inp) or 1)
        assert win_input.send_key_scancode(0x41) is True     # 'A' -> 0x1E
        assert seen[0].ki.wVk == 0
        assert seen[0].ki.wScan == 0x1E
        assert seen[0].ki.dwFlags & win_input.KEYEVENTF_SCANCODE
        assert not seen[0].ki.dwFlags & win_input.KEYEVENTF_KEYUP

    def test_send_key_scancode_up_sets_both_flags(self, monkeypatch):
        seen: list = []
        monkeypatch.setattr(win_input, "_call_send_input",
                            lambda inp: seen.append(inp) or 1)
        win_input.send_key_scancode(0x41, up=True)
        assert seen[0].ki.dwFlags & win_input.KEYEVENTF_SCANCODE
        assert seen[0].ki.dwFlags & win_input.KEYEVENTF_KEYUP

    def test_send_key_scancode_without_scan_code_returns_false(self, monkeypatch):
        """没有物理键的键码（如某些虚拟键）不去骗调用方：直接 False。"""
        seen: list = []
        monkeypatch.setattr(win_input, "_call_send_input",
                            lambda inp: seen.append(inp) or 1)
        monkeypatch.setattr(win_input, "_vk_to_scan", lambda vk: 0)
        assert win_input.send_key_scancode(0x41) is False
        assert seen == [], "取不到扫描码就不该发事件"

    def test_injection_probe_uses_requested_channel(self, monkeypatch):
        """``scancode=True`` 的探针必须走扫描码通道，否则两条路分不出真假。"""
        sent: list[tuple] = []
        monkeypatch.setattr(win_input, "send_key",
                            lambda vk, up=False: sent.append(("char", vk)) or True)
        monkeypatch.setattr(win_input, "send_key_scancode",
                            lambda vk, up=False: sent.append(("scan", vk)) or True)
        monkeypatch.setattr(win_input, "time", type("T", (), {"sleep": staticmethod(lambda _s: None)}))
        win_input.injection_delivered(scancode=True)
        assert sent and all(kind == "scan" for kind, _vk in sent)
        sent.clear()
        win_input.injection_delivered()
        assert sent and all(kind == "char" for kind, _vk in sent)

    def test_probe_accepts_tick_when_key_state_is_ignored(self, monkeypatch):
        """探针键被目标忽略、但输入时间戳在动 → 仍算「事件进了系统」。

        2026-11-12：QQ / 腾讯微云 / WeGame 上探针键（当时的 F24）被驱动专门
        过滤，两条通道都报「被丢弃」，自动模式于是直接跳窗口消息、一个字符都
        没走注入。加上时间戳判据后这种情况能被正确识别成「通」。
        """
        ticks = iter([100, 100, 110, 120])
        monkeypatch.setattr(win_input, "last_input_tick", lambda: next(ticks))
        monkeypatch.setattr(win_input, "send_key", lambda vk, up=False: True)
        monkeypatch.setattr(win_input.ctypes.windll.user32, "GetAsyncKeyState",
                            lambda vk: 0, raising=False)
        monkeypatch.setattr(win_input, "time",
                            type("T", (), {"sleep": staticmethod(lambda _s: None)}))
        assert win_input.injection_delivered() is True

    def test_probe_reports_blocked_when_neither_signal_moves(self, monkeypatch):
        monkeypatch.setattr(win_input, "last_input_tick", lambda: 100)
        monkeypatch.setattr(win_input, "send_key", lambda vk, up=False: True)
        monkeypatch.setattr(win_input.ctypes.windll.user32, "GetAsyncKeyState",
                            lambda vk: 0, raising=False)
        monkeypatch.setattr(win_input, "time",
                            type("T", (), {"sleep": staticmethod(lambda _s: None)}))
        assert win_input.injection_delivered() is False

    def test_probe_key_is_not_f24(self):
        """探针键不能再是 F24：它是自动化工具的招牌，会被驱动针对性过滤。"""
        assert win_input._PROBE_VK != 0x87


# ===========================================================================
# 剪辑台「档①/档②」核心编辑函数（2026-12-18）
# ===========================================================================
class TestTimelineEditingCore:
    """等间隔 / 压缩间隔 / 复制粘贴 / 按时间指针拆分。"""

    @staticmethod
    def _events():
        import core.event_parser as ep
        return [
            ep.make_move_event(0, 10, 10),
            ep.make_move_event(100, 20, 20),
            ep.make_click_event(300, "press", "left", 50, 50),
            ep.make_click_event(340, "release", "left", 50, 50),
            ep.make_key_event(500, "press", "vk:65", 65),
            ep.make_key_event(540, "release", "vk:65", 65),
            ep.make_click_event(800, "press", "left", 60, 60),
            ep.make_click_event(815, "release", "left", 60, 60),
            ep.make_click_event(840, "press", "left", 60, 60),
            ep.make_click_event(855, "release", "left", 60, 60),
        ]

    def test_even_step_gaps_keeps_durations(self):
        import core.event_parser as ep
        events = self._events()
        steps = ep.build_steps(events)
        durs = [s.hold_ms for s in steps]
        out = ep.even_step_gaps(events)
        new_steps = ep.build_steps(out)
        assert [s.hold_ms for s in new_steps] == durs
        gaps = ep.step_gaps(new_steps)[1:]
        assert len(set(gaps)) == 1, gaps          # 步间空白完全一致

    def test_compact_step_gaps_zeroes_all(self):
        import core.event_parser as ep
        out = ep.compact_step_gaps(self._events())
        steps = ep.build_steps(out)
        assert all(g == 0 for g in ep.step_gaps(steps))

    def test_extract_and_insert_copied_events(self):
        import core.event_parser as ep
        events = self._events()
        steps = ep.build_steps(events)
        copied = ep.extract_step_events(steps, [1])
        assert copied and min(e["t"] for e in copied) == 0
        out = ep.insert_copied_events(steps, copied, after_index=1, gap_ms=50)
        new_steps = ep.build_steps(out)
        assert len(new_steps) == len(steps) + 1
        # 原步骤 2 及其后被整体后移，原有间隔保持
        assert new_steps[2].kind == "click"
        assert new_steps[3].t_start >= new_steps[2].t_end

    def test_split_step_at_middle_of_multi_click(self):
        import core.event_parser as ep
        events = self._events()
        steps = ep.build_steps(events)
        multi_row = next(i for i, s in enumerate(steps) if s.kind == "multi")
        multi = steps[multi_row]
        mid = (multi.t_start + multi.t_end) // 2
        out = ep.split_step_at(steps, multi_row, mid)
        new_steps = ep.build_steps(out)
        assert len(new_steps) == len(steps) + 1
        kinds = [s.kind for s in new_steps]
        assert kinds.count("multi") == 0           # 多击被拆成独立单击步骤
        assert kinds.count("click") >= 2

    def test_split_rejects_single_click(self):
        import pytest
        import core.event_parser as ep
        steps = ep.build_steps(self._events())
        row = next(i for i, s in enumerate(steps) if s.kind == "click")
        with pytest.raises(ep.StepEditError):
            ep.split_step_at(steps, row, steps[row].t_start + 1)


# ===========================================================================
# 清除空时间（2026-12-29）：只压超阈值空档，其余一格不动
# ===========================================================================
class TestTrimIdleGaps:
    """阈值判定 / 保留间隔 / 未选区不动 / 步内节奏不动 / 报错文案。"""

    THRESHOLD = 3000
    KEEP = 520

    @staticmethod
    def _events():
        """五步：步间空档分别是 300 / 5000 / 4000 / 250 毫秒。"""
        import core.event_parser as ep
        return [
            ep.make_click_event(0, "press", "left", 10, 10),
            ep.make_click_event(40, "release", "left", 10, 10),
            ep.make_click_event(340, "press", "left", 20, 20),
            ep.make_click_event(380, "release", "left", 20, 20),
            ep.make_click_event(5380, "press", "left", 30, 30),
            ep.make_click_event(5420, "release", "left", 30, 30),
            ep.make_key_event(9420, "press", "vk:65", 65),
            ep.make_key_event(9460, "release", "vk:65", 65),
            ep.make_click_event(9710, "press", "left", 40, 40),
            ep.make_click_event(9750, "release", "left", 40, 40),
        ]

    def _steps(self):
        import core.event_parser as ep
        return ep.build_steps(self._events())

    def test_idle_gap_info_counts_only_over_threshold(self):
        import core.event_parser as ep
        steps = self._steps()
        info = ep.idle_gap_info(steps, [1, 2, 3, 4], self.THRESHOLD)
        assert info == [(2, 5000), (3, 4000)]

    def test_trim_only_touches_over_threshold_gaps(self):
        import core.event_parser as ep
        steps = self._steps()
        out, trimmed = ep.trim_idle_gaps(steps, [1, 2, 3, 4],
                                         self.THRESHOLD, self.KEEP)
        new_steps = ep.build_steps(out)
        gaps = ep.step_gaps(new_steps)
        assert trimmed == [(2, 5000), (3, 4000)]
        assert gaps[2] == self.KEEP
        assert gaps[3] == self.KEEP
        assert gaps[1] == 300
        assert gaps[4] == 250
        assert len(new_steps) == len(steps)

    def test_trim_keeps_internal_timing_and_durations(self):
        import core.event_parser as ep
        steps = self._steps()
        out, _trimmed = ep.trim_idle_gaps(steps, [1, 2, 3, 4],
                                          self.THRESHOLD, self.KEEP)
        new_steps = ep.build_steps(out)
        for old, new in zip(steps, new_steps):
            assert new.t_end - new.t_start == old.t_end - old.t_start
            assert [int(e["t"]) - new.t_start for e in new.events] == \
                   [int(e["t"]) - old.t_start for e in old.events]

    def test_unselected_region_untouched(self):
        import core.event_parser as ep
        steps = self._steps()
        out, trimmed = ep.trim_idle_gaps(steps, [2], self.THRESHOLD, self.KEEP)
        gaps = ep.step_gaps(ep.build_steps(out))
        assert trimmed == [(2, 5000)]
        assert gaps[3] == 4000
        assert gaps[2] == self.KEEP

    def test_trim_first_row_includes_leading_gap(self):
        import core.event_parser as ep
        events = [
            ep.make_click_event(6000, "press", "left", 10, 10),
            ep.make_click_event(6040, "release", "left", 10, 10),
        ]
        steps = ep.build_steps(events)
        assert ep.idle_gap_info(steps, [0], self.THRESHOLD) == [(0, 6000)]
        out, trimmed = ep.trim_idle_gaps(steps, [0], self.THRESHOLD, self.KEEP)
        assert trimmed == [(0, 6000)]
        assert ep.step_gaps(ep.build_steps(out))[0] == self.KEEP

    def test_boundary_exactly_at_threshold_is_trimmed(self):
        import core.event_parser as ep
        steps = self._steps()
        out, trimmed = ep.trim_idle_gaps(steps, [3], 4000, self.KEEP)
        assert trimmed == [(3, 4000)]
        assert ep.step_gaps(ep.build_steps(out))[3] == self.KEEP

    def test_no_idle_gap_raises_with_seconds_in_message(self):
        import pytest
        import core.event_parser as ep
        steps = self._steps()
        with pytest.raises(ep.StepEditError, match="3 秒"):
            ep.trim_idle_gaps(steps, [1], self.THRESHOLD, self.KEEP)
        with pytest.raises(ep.StepEditError, match="请先勾选"):
            ep.trim_idle_gaps(steps, [], self.THRESHOLD, self.KEEP)

    def test_trim_does_not_lengthen_short_gap(self):
        import pytest
        import core.event_parser as ep
        steps = self._steps()
        with pytest.raises(ep.StepEditError):
            ep.trim_idle_gaps(steps, [1], 100, self.KEEP)
        out, trimmed = ep.trim_idle_gaps(steps, [1], 100, 200)
        assert trimmed == [(1, 300)]
        assert ep.step_gaps(ep.build_steps(out))[1] == 200

    def test_trimmed_events_monotonic_and_replayable(self):
        """清除后时间戳单调不减；5000 段省 4480ms、4000 段省 3480ms。"""
        import core.event_parser as ep
        steps = self._steps()
        out, _trimmed = ep.trim_idle_gaps(steps, [1, 2, 3, 4],
                                           self.THRESHOLD, self.KEEP)
        times = [int(e["t"]) for e in out]
        assert times == sorted(times)
        assert ep.events_duration_ms(out) == 9750 - 4480 - 3480
