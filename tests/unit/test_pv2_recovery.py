"""Regression cases for the second manual PV2 pass. No desktop interaction."""
from dataclasses import replace
from pathlib import Path
from types import SimpleNamespace
import sys

import pytest

from avrora_automation.busy_border import BusyBorder
from avrora_automation.glow import DEPTH
from avrora_automation.model import load_document
from avrora_automation.text_progress import estimate_minutes, record_sizes
from avrora_automation.windows_backend import FieldMismatch, UIANotReady
from test_windows_backend import fake_backend, node


def test_synthetic_fixture_preserves_structure_and_contains_six_known_faults():
    data = load_document(Path(__file__).parents[2] / "fixtures" / "regression-changes.json")
    assert data.ok
    doc = data.document
    assert len(doc.algorithms) == 16
    assert "ТЕСТ 1" in doc.method["classes"][2]["methods"][1]["semantics"]
    cards = {c["name"]: c for c in doc.algorithms}
    assert "ТЕСТ 2" in cards["main"]["ret"]
    row = cards["dispatch"]["algo"][21]
    assert row["no"] == 15 and row["predicate"] == "value == 15" and "16 вместо 15" in row["actions"]
    assert "ТЕСТ 4" in cards["apply"]["algo"][10]["comment"]
    assert "return 1;" in next(f.content for f in doc.files if f.name == "main.cpp")
    assert "square 10" in doc.tests[1].output
    count = sum(size for _, size in record_sizes(doc, ("source",)))
    assert count == sum(len(f.content) for f in doc.files)
    assert estimate_minutes(18105) == "≈ 45–60 мин"
    assert estimate_minutes(0) == ""


@pytest.mark.parametrize("actual,reads,writes", [
    ("complete", 1, 1),
    ("partial", 1, 2),
    ("unknown", 3, 1),
    ("unchanged", 0, 4),
])
def test_cell_retry_after_tab(actual, reads, writes):
    b, *_ = fake_backend()
    b.request = replace(b.request, interactive=True)
    b._wait = lambda seconds: b._invalidate()
    b._focus = lambda *a, **k: None
    b.native.key = lambda *keys: None
    field = node("old", "DataItem")
    target = "создать динамический объект класса cl_4"
    typed, selected = [], []

    def type_text(value):
        typed.append(value)
        if actual == "unchanged":
            return
        if actual == "unknown":
            field.name = "другое значение"
        else:
            field.name = target[:9] if len(typed) == 1 else target

    def read(*a, **kw):
        selected.append(field.name)
        return target if actual == "complete" else field.name

    b.native.text = type_text
    b._read_selected = read
    if actual in ("unknown", "unchanged"):
        with pytest.raises(FieldMismatch, match="трёх повторных проверок"):
            b._write(lambda *a: field, target, double=True)
    else:
        b._write(lambda *a: field, target, double=True)
    assert len(typed) == writes and len(selected) == reads


def test_changed_step_number_blocks_automatic_retry(monkeypatch):
    from avrora_automation import windows_backend as wb
    b, *_ = fake_backend()
    b.request = replace(b.request, interactive=True)
    row = [node("16"), node(), node(), node(), node(), node()]
    monkeypatch.setattr(wb, "algorithm_rows", lambda card: [row] * 22)
    with pytest.raises(UIANotReady, match="шаг 15"):
        b._step_cell(lambda: None, 21, "actions", 15, False)


def test_border_tracks_selected_monitor_without_activation(monkeypatch):
    pos, removed, styles = [], [], []
    rect = [(-1920, -50, 0, 1030)]
    con = SimpleNamespace(WS_EX_NOACTIVATE=1, WS_EX_TOOLWINDOW=2, WS_EX_TRANSPARENT=4,
                          WS_EX_TOPMOST=8, WS_EX_LAYERED=16, WS_POPUP=32, LWA_ALPHA=2,
                          SWP_NOACTIVATE=1, SWP_SHOWWINDOW=2, MONITOR_DEFAULTTONEAREST=2,
                          HWND_TOPMOST=-1)
    api = SimpleNamespace(MonitorFromWindow=lambda h, flags: h,
                          GetMonitorInfo=lambda m: {"Monitor": rect[0]},
                          GetModuleHandle=lambda n: 1, RGB=lambda *args: 0)
    gui = SimpleNamespace(IsWindow=lambda h: True, IsIconic=lambda h: False,
                          CreateWindowEx=lambda flags, *a: styles.append(flags) or len(styles),
                          SetWindowPos=lambda h, top, *args: pos.append(args),
                          DestroyWindow=removed.append)
    for name, value in (("win32api", api), ("win32gui", gui), ("win32con", con)):
        monkeypatch.setitem(sys.modules, name, value)
    drawn, closed = [], []

    class Bitmap:
        def __init__(self, w, h):
            self.size = w * h * 4

        def draw(self, hwnd, bounds, data, alpha):
            assert len(data) == self.size
            drawn.append((hwnd, alpha))

        def close(self):
            closed.append(self)

    monkeypatch.setattr("avrora_automation.busy_border._Bitmap", Bitmap)
    border = BusyBorder()
    border.show(123)
    border.show(123)
    assert styles == [31] * 4
    assert len(pos) == 4 and pos[0] == (-1920, -50, 1920, DEPTH, 3)
    rect[0] = (0, 0, 1920, 1080)
    border.show(123)
    assert styles == [31] * 8 and pos[4] == (0, 0, 1920, DEPTH, 3)
    gui.IsWindow = lambda h: h != 123
    border.show(123, "attention")
    assert border.ribbon.mode == "attention" and len(styles) == 8
    gui.IsWindow = lambda h: True
    border.show(123, "success", 75)
    assert len(pos) == 8 and drawn[-4:] == [(h, 75) for h in range(5, 9)]
    gui.IsIconic = lambda h: True
    border.show(123)
    assert not border.windows and len(closed) == 8
    border.hide()
    border.close()
    assert removed == list(range(1, 9))
