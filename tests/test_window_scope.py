"""窗口描述 / 匹配 / 坐标换算 / 脚本桥定的单元测试。

全部使用**构造出来的窗口快照**，不枚举真实桌面、不装钩子：
这一层是纯逻辑，测试应该随处在任何 Windows 会话里都能跑。

运行::

    python -m pytest tests/test_window_scope.py -v
"""

from __future__ import annotations

import json
from pathlib import Path

import pytest

from core import event_parser as ep
from core.config import Config
from core.window_scope import (WindowInfo, WindowRef, coord_offset,
                               match_windows, normalize_exe,
                               physical_to_logical, resolve, same_process,
                               same_window, size_matches)


# ---------------------------------------------------------------------------
# 构造辅助
# ---------------------------------------------------------------------------
def make_info(handle: int = 1, *, exe: str = r"C:\Windows\System32\notepad.exe",
              class_name: str = "Notepad", title: str = "无标题 - 记事本",
              rect: tuple[int, int, int, int] = (100, 100, 900, 700),
              client_rect: tuple[int, int, int, int] | None = (108, 131, 892, 692),
              maximized: bool = False, dpi: int = 96,
              pid: int | None = None) -> WindowInfo:
    return WindowInfo(handle=handle, pid=pid if pid is not None else 2000 + handle,
                      exe=exe, class_name=class_name, title=title, rect=rect,
                      client_rect=client_rect, maximized=maximized, dpi=dpi)


def make_ref(**kwargs) -> WindowRef:
    return WindowRef.from_info(make_info(**kwargs))


# ---------------------------------------------------------------------------
# 描述与序列化
# ---------------------------------------------------------------------------
def test_normalize_exe_统一大小写与分隔符():
    assert normalize_exe(r"C:/Windows/NOTEPAD.exe") == r"c:\windows\notepad.exe"
    assert normalize_exe("") == ""
    assert normalize_exe(None) == ""


def test_ref_往返序列化保持字段():
    ref = make_ref()
    data = ref.as_dict()
    assert data["exe"] == r"C:\Windows\System32\notepad.exe"
    assert data["class_name"] == "Notepad"
    assert data["rect"] == [100, 100, 900, 700]
    assert data["client_rect"] == [108, 131, 892, 692]
    assert data["maximized"] is False
    assert data["dpi"] == 96

    again = WindowRef.from_dict(json.loads(json.dumps(data)))
    assert again == ref


def test_ref_缺少主键时视为无效():
    assert WindowRef.from_dict(None) is None
    assert WindowRef.from_dict({}) is None
    assert WindowRef.from_dict({"exe": "", "class_name": "  "}) is None
    assert WindowRef.from_dict("not a dict") is None


def test_ref_容错_坏字段只丢自己不丢整条():
    ref = WindowRef.from_dict({
        "exe": r"C:\a\b.exe", "class_name": "Foo", "title": "标题",
        "rect": ["坏", 1, 2, 3], "client_rect": [1, 2], "dpi": "高",
        "maximized": "yes",
    })
    assert ref is not None
    assert ref.rect == (0, 0, 0, 0)      # 坏矩形退回零矩形
    assert ref.client_rect is None       # 长度不对直接丢弃
    assert ref.dpi == 96                 # DPI 解析失败回落 96
    assert ref.maximized is True         # 真值语义


def test_info_字典解析与非法输入():
    info = WindowInfo.from_dict({
        "handle": 9, "pid": 3, "exe": "x.exe", "class_name": "C",
        "title": "T", "rect": [0, 0, 10, 10], "client_rect": [1, 1, 9, 9],
        "maximized": True, "dpi": 120,
    })
    assert info is not None
    assert info.handle == 9 and info.dpi == 120 and info.maximized is True
    assert info.client_size == (8, 8)
    assert WindowInfo.from_dict({"handle": 0, "rect": [0, 0, 1, 1]}) is None
    assert WindowInfo.from_dict({"handle": 5}) is None


def test_display_name_优先级():
    assert make_ref(title="记事本").display_name == "记事本"
    assert make_ref(title="").display_name == "notepad.exe"
    assert WindowRef(class_name="Notepad").display_name == "Notepad"


# ---------------------------------------------------------------------------
# 匹配
# ---------------------------------------------------------------------------
def test_same_window_进程与类名都要对上():
    ref = make_ref()
    assert same_window(ref, make_info())
    assert not same_window(ref, make_info(class_name="Chrome_WidgetWin_1"))
    assert not same_window(ref, make_info(exe=r"C:\other\chat.exe"))


def test_same_window_换了盘符按文件名仍可匹配():
    ref = make_ref(exe=r"D:\Programs\Notepad.exe")
    assert same_window(ref, make_info(exe=r"C:\Windows\Notepad.EXE"))


def test_same_process_允许菜單窗口_类名不同():
    ref = make_ref()
    menu = make_info(handle=7, class_name="#32768", title="")
    assert same_process(ref, menu)
    assert not same_process(ref, make_info(exe=r"C:\other\app.exe",
                                           class_name="Other"))


def test_match_标题一致排在最前():
    ref = make_ref(title="无标题 - 记事本")
    other = make_info(handle=2, title="合同.txt - 记事本",
                      rect=(400, 300, 1200, 900))
    same = make_info(handle=3, title="无标题 - 记事本", rect=(105, 104, 905, 704))
    ranked = match_windows(ref, [other, same])
    assert [item.handle for item in ranked] == [3, 2]


def test_match_位置更近者优先_当标题相同时():
    ref = make_ref(title="记事本", rect=(0, 0, 800, 600))
    far = make_info(handle=4, title="记事本", rect=(900, 700, 1700, 1300))
    near = make_info(handle=5, title="记事本", rect=(10, 12, 810, 612))
    assert [i.handle for i in match_windows(ref, [far, near])] == [5, 4]


def test_resolve_找不到返回None_且不抛异常():
    ref = make_ref()
    assert resolve(ref, []) is None
    assert resolve(None, [make_info()]) is None


def test_resolve_注入快照时返回命中窗口():
    ref = make_ref()
    hit = make_info(handle=42)
    assert resolve(ref, [make_info(handle=1, exe=r"C:\x\y.exe",
                                   class_name="Y"), hit]).handle == 42


# ---------------------------------------------------------------------------
# 坐标
# ---------------------------------------------------------------------------
def test_offset_优先使用客户区原点():
    ref = make_ref(rect=(100, 100, 900, 700),
                   client_rect=(108, 131, 892, 692))
    moved = make_info(rect=(300, 250, 1100, 850),
                      client_rect=(308, 281, 1092, 842))
    assert coord_offset(ref, moved) == (200, 150)


def test_offset_没有客户区时退回外框():
    ref = make_ref(rect=(100, 100, 900, 700), client_rect=None)
    moved = make_info(rect=(160, 140, 960, 740), client_rect=None)
    assert coord_offset(ref, moved) == (60, 40)


def test_size_matches_两像素容差():
    ref = make_ref(client_rect=(0, 0, 800, 600))
    assert size_matches(ref, make_info(client_rect=(0, 0, 801, 600)))
    assert size_matches(ref, make_info(client_rect=(0, 0, 802, 601)))
    assert not size_matches(ref, make_info(client_rect=(0, 0, 803, 600)))
    assert not size_matches(ref, make_info(client_rect=None))


# ---------------------------------------------------------------------------
# 脚本字段（向后兼容）
# ---------------------------------------------------------------------------
def test_全屏脚本不写窗口字段():
    payload = ep.serialize("全屏", [{"t": 10, "type": "mouse_click", "x": 1, "y": 2}])
    assert "target_window" not in payload
    assert payload["events"][0]["x"] == 1


def test_绑定脚本写入归一化后的窗口描述():
    ref = make_ref()
    payload = ep.serialize("绑定", [], target_window=ref)
    assert payload["target_window"]["class_name"] == "Notepad"
    assert "handle" not in payload["target_window"]      # 句柄绝不落盘
    # 传字典同样接受
    payload2 = ep.serialize("绑定", [], target_window=ref.as_dict())
    assert payload2["target_window"] == payload["target_window"]


def test_垃圾窗口字段不会被写进脚本():
    payload = ep.serialize("x", [], target_window={"exe": "", "class_name": ""})
    assert "target_window" not in payload


def test_保存载入往返_事件与绑定都不变(tmp_path: Path):
    path = tmp_path / "s.json"
    events = [{"t": 0, "type": "key_down", "key": "a"},
              {"t": 120, "type": "mouse_click", "x": 10, "y": 20}]
    ep.save_script(path, "往返", events, target_window=make_ref())
    payload = ep.load_script(path)
    assert payload["target_window"]["exe"].endswith("notepad.exe")
    assert [e["type"] for e in payload["events"]] == ["key_down", "mouse_click"]


def test_老脚本载入后没有绑定字段(tmp_path: Path):
    path = tmp_path / "old.json"
    path.write_text(json.dumps({
        "app": "MacroSmith", "version": 1, "name": "旧脚本",
        "duration_ms": 500,
        "events": [{"t": 0, "type": "mouse_click", "x": 5, "y": 6}],
    }), encoding="utf-8")
    payload = ep.load_script(path)
    assert "target_window" not in payload
    assert payload["events"][0]["x"] == 5


def test_脚本里的坏窗口字段被静默丢弃(tmp_path: Path):
    path = tmp_path / "bad.json"
    path.write_text(json.dumps({
        "app": "MacroSmith", "version": 1, "name": "坏绑定",
        "target_window": {"whatever": 1},
        "events": [],
    }), encoding="utf-8")
    payload = ep.load_script(path)
    assert "target_window" not in payload


# ---------------------------------------------------------------------------
# 配置
# ---------------------------------------------------------------------------
def test_配置默认值_全屏且守门开启(tmp_path: Path):
    cfg = Config(tmp_path / "config.json")
    assert cfg.record_scope_mode == "fullscreen"
    assert cfg.record_target is None
    assert cfg.scope_guard is True
    assert cfg.scope_activate is False
    assert cfg.scope_restore is True


def test_配置记住目标窗口并可往返(tmp_path: Path):
    path = tmp_path / "config.json"
    cfg = Config(path)
    ref = make_ref()
    cfg.set_record_target(ref)
    cfg.set_record_scope_mode("window")
    cfg.save()

    again = Config(path)
    assert again.record_scope_mode == "window"
    assert again.record_target == ref


def test_配置里的非法范围值回落全屏(tmp_path: Path):
    path = tmp_path / "config.json"
    path.write_text(json.dumps({"record": {"scope_mode": "糊了"}}),
                    encoding="utf-8")
    cfg = Config(path)
    assert cfg.record_scope_mode == "fullscreen"


def test_配置里目标窗口写坏也不会崩(tmp_path: Path):
    path = tmp_path / "config.json"
    path.write_text(json.dumps({"record": {"last_target": {"exe": ""}}}),
                    encoding="utf-8")
    cfg = Config(path)
    assert cfg.record_target is None


@pytest.mark.parametrize("mode", ["fullscreen", "window"])
def test_配置范围模式可写回(tmp_path: Path, mode: str):
    cfg = Config(tmp_path / "config.json")
    cfg.set_record_scope_mode(mode)
    assert cfg.record_scope_mode == mode


# ---------------------------------------------------------------------------
# 物理像素 → 逻辑坐标（窗口捕获遮罩画高亮框用）
# ---------------------------------------------------------------------------
DISPLAY1 = {"device": r"\\.\DISPLAY1",
            "rect": (0, 0, 1920, 1080)}
SCREEN1 = {"name": r"\\.\DISPLAY1", "x": 0, "y": 0, "ratio": 1.0}


def test_物理转逻辑_百分百缩放原样返回():
    assert physical_to_logical(100, 200, [DISPLAY1], [SCREEN1]) == (100, 200)


def test_物理转逻辑_百分之二百缩放要除以比例():
    monitor = {"device": r"\\.\DISPLAY1", "rect": (0, 0, 3840, 2160)}
    screen = {"name": r"\\.\DISPLAY1", "x": 0, "y": 0, "ratio": 2.0}
    assert physical_to_logical(1000, 800, [monitor], [screen]) == (500, 400)


def test_物理转逻辑_第二块屏带逻辑原点():
    monitors = [
        {"device": r"\\.\DISPLAY1", "rect": (0, 0, 1920, 1080)},
        {"device": r"\\.\DISPLAY2", "rect": (1920, 0, 3840, 1080)},
    ]
    screens = [
        {"name": r"\\.\DISPLAY1", "x": 0, "y": 0, "ratio": 1.0},
        {"name": r"\\.\DISPLAY2", "x": 1920, "y": 0, "ratio": 1.0},
    ]
    assert physical_to_logical(2000, 100, monitors, screens) == (2000, 100)
    assert physical_to_logical(1920, 100, monitors, screens) == (1920, 100)


def test_物理转逻辑_第二块屏高DPI():
    monitors = [
        {"device": r"\\.\DISPLAY1", "rect": (0, 0, 1920, 1080)},
        {"device": r"\\.\DISPLAY2", "rect": (1920, 0, 5760, 2160)},
    ]
    screens = [
        {"name": r"\\.\DISPLAY1", "x": 0, "y": 0, "ratio": 1.0},
        {"name": r"\\.\DISPLAY2", "x": 1920, "y": 0, "ratio": 2.0},
    ]
    # 第二块屏物理 1920 起，逻辑也从 1920 起，屏内偏移要除 2
    assert physical_to_logical(2120, 200, monitors, screens) == (2020, 100)


def test_物理转逻辑_点不在任何屏上返回None():
    assert physical_to_logical(9999, 9999, [DISPLAY1], [SCREEN1]) is None
    assert physical_to_logical(10, 10, [], []) is None


def test_物理转逻辑_设备名对不上时按顺序配对():
    screen = {"name": "Screen-1", "x": 0, "y": 0, "ratio": 1.0}
    assert physical_to_logical(10, 20, [DISPLAY1], [screen]) == (10, 20)


# ---------------------------------------------------------------------------
# 录制侧的窗口归属判定（WindowScope）
# ---------------------------------------------------------------------------
def _scope(monkeypatch, *, target_pid=500, at=100, fg=100, pid=500):
    from core import window_scope as mod

    target = make_info(handle=100, pid=target_pid)
    monkeypatch.setattr(mod, "resolve", lambda ref: target)
    monkeypatch.setattr(mod, "window_at", lambda x, y: at)
    monkeypatch.setattr(mod, "foreground_window", lambda: fg)
    monkeypatch.setattr(mod, "root_window", lambda h: h)
    monkeypatch.setattr(mod, "pid_of", lambda h: pid)
    return mod.WindowScope(make_ref()), target


def test_scope_接受目标窗口本身(monkeypatch):
    scope, _target = _scope(monkeypatch)
    assert scope.ready and scope.handle == 100 and scope.pid == 500
    assert scope.accept_mouse(10, 10) is True
    assert scope.accept_key() is True
    assert scope.skipped == 0


def test_scope_同进程弹出窗口也放行(monkeypatch):
    scope, _target = _scope(monkeypatch, at=777, fg=777)
    assert scope.accept_mouse(10, 10) is True   # 右键菜单（同 pid）
    assert scope.accept_key() is True


def test_scope_别的进程一律拒绝并计数(monkeypatch):
    scope, _target = _scope(monkeypatch, at=777, fg=777, pid=999)
    assert scope.accept_mouse(10, 10) is False
    assert scope.accept_key() is False
    assert scope.skipped == 2
    assert "已跳过 2" in scope.summary


def test_scope_严格模式只认目标窗口(monkeypatch):
    from core import window_scope as mod

    target = make_info(handle=100, pid=500)
    monkeypatch.setattr(mod, "resolve", lambda ref: target)
    monkeypatch.setattr(mod, "window_at", lambda x, y: 777)
    monkeypatch.setattr(mod, "foreground_window", lambda: 777)
    monkeypatch.setattr(mod, "root_window", lambda h: h)
    monkeypatch.setattr(mod, "pid_of", lambda h: 500)
    scope = mod.WindowScope(make_ref(), strict=True)
    assert scope.accept_mouse(10, 10) is False


def test_scope_找不到目标窗口时不放行(monkeypatch):
    from core import window_scope as mod

    monkeypatch.setattr(mod, "resolve", lambda ref: None)
    monkeypatch.setattr(mod, "window_at", lambda x, y: 100)
    monkeypatch.setattr(mod, "foreground_window", lambda: 100)
    monkeypatch.setattr(mod, "root_window", lambda h: h)
    monkeypatch.setattr(mod, "pid_of", lambda h: 500)
    scope = mod.WindowScope(make_ref())
    assert scope.ready is False
    assert scope.accept_mouse(10, 10) is False


# ---------------------------------------------------------------------------
# 录制器接入：拒绝的事件不入队，且清空移动基线
# ---------------------------------------------------------------------------
class _StubScope:
    def __init__(self, accept: bool) -> None:
        self.flag = accept
        self.skipped = 0

    def accept_mouse(self, x, y):
        if not self.flag:
            self.skipped += 1
        return self.flag

    def accept_key(self):
        if not self.flag:
            self.skipped += 1
        return self.flag


def _armed_recorder():
    from core.recorder import Recorder

    rec = Recorder()
    rec.start = lambda *a, **k: True          # 不装真实监听器
    rec._recording = True
    rec._t0 = 0.0
    return rec


def test_录制器_没有范围时行为不变():
    from pynput import mouse

    rec = _armed_recorder()
    rec._handle_move(10, 20)
    rec._handle_click(10, 20, mouse.Button.left, True)
    assert len(rec.get_events()) == 2
    assert rec.skipped_events == 0


def test_录制器_拒绝的移动不入队且清空基线():
    import time as _time

    rec = _armed_recorder()
    rec.set_scope(_StubScope(accept=False))
    rec._last_move = (_time.monotonic(), 10, 20)
    rec._handle_move(10, 20)
    assert rec.get_events() == []
    assert rec._last_move is None          # 关键：清空基线，回到窗口内第一帧必记
    assert rec.skipped_events == 1


def test_录制器_接受范围内的事件正常入队():
    rec = _armed_recorder()
    rec.set_scope(_StubScope(accept=True))
    rec._handle_move(10, 20)
    rec._handle_move(40, 60)
    assert len(rec.get_events()) == 2
    assert rec.skipped_events == 0


# ---------------------------------------------------------------------------
# 回放侧：坐标偏移 + 守门
# ---------------------------------------------------------------------------
def test_回放坐标偏移_设置与清零():
    from core.player import MacroPlayer

    p = MacroPlayer()
    assert p.coord_offset == (0, 0)
    p.set_coord_offset(10, -5)
    assert p.coord_offset == (10, -5)
    p.set_coord_offset(0, 0)
    assert p.coord_offset == (0, 0)


def test_守门_没设置时恒为就绪():
    from core.player import MacroPlayer

    assert MacroPlayer().scope_ready is True


def test_守门_跟随回调结果():
    from core.player import MacroPlayer

    p = MacroPlayer()
    state = {"ok": False}
    p.set_scope_gate(lambda: state["ok"])
    assert p.scope_ready is False
    state["ok"] = True
    assert p.scope_ready is True
    p.set_scope_gate(None)
    assert p.scope_ready is True


def test_单步在守门拒绝时不执行且指针不动():
    from core.player import MacroPlayer

    p = MacroPlayer()
    p.load([
        {"t": 0, "type": "mouse_click", "action": "press", "button": "left", "x": 1, "y": 1},
        {"t": 10, "type": "mouse_click", "action": "release", "button": "left", "x": 1, "y": 1},
    ])
    p.set_scope_gate(lambda: False)
    assert p.step_next() is None
    assert p.step_index == 0


# ---------------------------------------------------------------------------
# 回放前的窗口摆位结论（plan_geometry）
# ---------------------------------------------------------------------------
def test_几何摆位_摆好后视为还原且不需要平移(monkeypatch):
    from core import window_scope as mod

    ref = make_ref()                       # 外框 (100,100)-(900,700)
    moved = make_info(handle=42, rect=(300, 300, 1100, 900),
                      client_rect=(308, 331, 1092, 892))
    fixed = make_info(handle=42)           # 与录制时一致
    monkeypatch.setattr(mod, "set_window_rect", lambda *a, **k: True)
    monkeypatch.setattr(mod, "snapshot", lambda h: fixed)
    plan = mod.plan_geometry(moved, ref)
    assert plan.restored is True
    assert plan.degraded is False
    assert (plan.offset_x, plan.offset_y) == (0, 0)
    assert plan.original_rect == (300, 300, 1100, 900)


def test_几何摆位_窗口尺寸对但位置没摆过去也算未还原(monkeypatch):
    from core import window_scope as mod

    ref = make_ref()
    moved = make_info(handle=42, rect=(300, 300, 1100, 900),
                      client_rect=(308, 331, 1092, 892))
    # 摆位后尺寸与录制时一致，但位置仍被系统挪到了别处
    stubborn = make_info(handle=42, rect=(400, 500, 1200, 1100),
                         client_rect=(408, 531, 1192, 1092))
    monkeypatch.setattr(mod, "set_window_rect", lambda *a, **k: True)
    monkeypatch.setattr(mod, "snapshot", lambda h: stubborn)
    plan = mod.plan_geometry(moved, ref)
    assert plan.restored is False
    assert plan.degraded is True
    # 偏移 = 当前客户区原点 - 录制时客户区原点
    assert (plan.offset_x, plan.offset_y) == (408 - 108, 531 - 131)


def test_几何摆位_窗口不接受录制尺寸时同样降级(monkeypatch):
    from core import window_scope as mod

    ref = make_ref()
    moved = make_info(handle=42, rect=(300, 300, 1100, 900),
                      client_rect=(308, 331, 1092, 892))
    # 固定尺寸对话框：尺寸完全没变
    stubborn = make_info(handle=42, rect=(100, 100, 1400, 900),
                         client_rect=(108, 131, 1392, 892))
    monkeypatch.setattr(mod, "set_window_rect", lambda *a, **k: True)
    monkeypatch.setattr(mod, "snapshot", lambda h: stubborn)
    plan = mod.plan_geometry(moved, ref)
    assert plan.restored is False and plan.degraded is True
    assert "平移" in plan.message


def test_几何摆位_窗口本来就在原位则不动它(monkeypatch):
    from core import window_scope as mod

    calls = []
    monkeypatch.setattr(mod, "set_window_rect",
                        lambda *a, **k: calls.append(1) or True)
    monkeypatch.setattr(mod, "snapshot", lambda h: make_info(handle=42))
    plan = mod.plan_geometry(make_info(handle=42), make_ref())
    assert plan.restored is True
    assert plan.original_rect is None       # 没动过，就不用还原
    assert calls == []


# ---------------------------------------------------------------------------
# 窗口内相对坐标（脚本不记屏幕位置，只记窗口内坐标）
# ---------------------------------------------------------------------------
def test_相对坐标_按客户区原点换算(monkeypatch):
    from core import window_scope as mod

    target = make_info(handle=100, pid=500,
                       client_rect=(308, 331, 1092, 892))
    monkeypatch.setattr(mod, "resolve", lambda ref: target)
    monkeypatch.setattr(mod, "client_origin", lambda h: (308, 331))
    monkeypatch.setattr(mod, "window_at", lambda x, y: 100)
    scope = mod.WindowScope(make_ref())
    # type: ignore  -- 屏幕 (400, 500) 落在客户区 (92, 169)
    assert scope.to_local(400, 500) == (92, 169)


def test_相对坐标_拿不到原点时原样返回(monkeypatch):
    from core import window_scope as mod

    target = make_info(handle=100, pid=500)
    monkeypatch.setattr(mod, "resolve", lambda ref: target)
    monkeypatch.setattr(mod, "client_origin", lambda h: None)
    scope = mod.WindowScope(make_ref())
    assert scope.to_local(400, 500) == (400, 500)


def test_录制器_窗口内录制直接存相对坐标():
    class _LocalScope(_StubScope):
        def to_local(self, x, y):
            return (x - 100, y - 50)

    rec = _armed_recorder()
    rec.set_scope(_LocalScope(accept=True))
    rec._handle_move(400, 300)
    evt = rec.get_events()[0]
    assert (evt["x"], evt["y"]) == (300, 250)


def test_窗口描述_相对坐标脚本不记屏幕位置():
    ref = make_ref().with_coord_space("client")
    data = ref.as_dict()
    assert data["coord_space"] == "client"
    assert "rect" not in data                 # 不记窗口在屏幕上的位置
    assert data["client_rect"][:2] == [0, 0]  # 只记客户区大小
    back = __import__("core.window_scope", fromlist=["x"]).WindowRef.from_dict(data)
    assert back.client_relative is True
    assert back.client_size == ref.client_size


def test_窗口描述_老脚本没有坐标系时按屏幕坐标():
    from core import window_scope as mod

    data = make_ref().as_dict()
    assert "coord_space" not in data
    assert mod.WindowRef.from_dict(data).coord_space == mod.COORD_SPACE_SCREEN


def test_几何摆位_相对坐标只调大小不挪位置(monkeypatch):
    from core import window_scope as mod

    ref = make_ref().with_coord_space("client")          # 客户区 784×561
    cur = make_info(handle=42, rect=(2000, 500, 2600, 900),
                    client_rect=(2008, 531, 2592, 892))  # 客户区 584×361
    fixed = make_info(handle=42, rect=(2000, 500, 2800, 1200),
                      client_rect=(2008, 531, 2792, 1092))
    seen = {}

    def fake_set(handle, rect, activate=True):
        seen["rect"] = tuple(rect)
        return True

    monkeypatch.setattr(mod, "set_window_rect", fake_set)
    monkeypatch.setattr(mod, "snapshot", lambda h: fixed)
    plan = mod.plan_geometry(cur, ref)
    # 左上角不动，只补宽高差（+200, +200）
    assert seen["rect"] == (2000, 500, 2800, 1100)
    assert plan.restored is True
    # 坐标注入时叠加客户区原点：相对坐标 + 原点 = 屏幕坐标
    assert (plan.offset_x, plan.offset_y) == (2008, 531)
    assert plan.original_rect == (2000, 500, 2600, 900)


def test_几何摆位_相对坐标大小一致时不动窗口(monkeypatch):
    from core import window_scope as mod

    calls = []
    monkeypatch.setattr(mod, "set_window_rect",
                        lambda *a, **k: calls.append(1))
    monkeypatch.setattr(mod, "snapshot", lambda h: make_info(handle=42))
    plan = mod.plan_geometry(make_info(handle=42),
                             make_ref().with_coord_space("client"))
    assert plan.restored is True
    assert calls == []
    assert (plan.offset_x, plan.offset_y) == (108, 131)


class TestScopeStrictConfig:
    """严格模式开关：默认关、可持久化、脏值回落 False。"""

    def test_default_off(self, tmp_path):
        from core.config import Config

        config = Config(tmp_path / "config.json")
        assert config.scope_strict is False
        assert config.get("player.scope_strict") is False

    def test_persists(self, tmp_path):
        from core.config import Config

        config = Config(tmp_path / "config.json")
        config.set("player.scope_strict", True)
        config.save()
        assert Config(tmp_path / "config.json").scope_strict is True

    def test_garbage_falls_back_to_false(self, tmp_path):
        from core.config import Config

        config = Config(tmp_path / "config.json")
        config.set("player.scope_strict", "not a bool")
        config.save()
        # 脏值在**载入时**归一：回落默认（关）
        assert Config(tmp_path / "config.json").scope_strict is False
