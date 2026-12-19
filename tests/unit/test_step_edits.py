"""Stateful simulation of the Avrora table. Count actual clicks and writes."""

from dataclasses import replace
import pytest

from avrora_automation import windows_backend as wb
from avrora_automation.runtime import AutomationError
from test_windows_backend import fake_backend, node


def document(actions):
    rows = []
    for no, action in enumerate(actions, 1):
        branches = action if isinstance(action, tuple) else (action,)
        for i, text in enumerate(branches):
            rows.append(dict(no=no, predicate="flag" if not i and len(branches) > 1 else "",
                             actions=text, comment="", next="1" if i else str(no + 1 if no < len(actions) else 0)))
    return rows


class Grid:
    def __init__(self, monkeypatch, steps):
        self.backend, *_ = fake_backend()
        self.backend.fixing = True
        self.rows = []
        self.writes = []
        self.clicks = []
        self.stuck = False
        for r in document(steps):
            row = self.row(bool(self.rows and self.rows[-1][0].name == str(r["no"])))
            if len(row) == 6:
                row[0].name = str(r["no"])
            for key, cell in wb.algorithm_cells(row).items():
                cell.name = r[key]
            self.rows.append(row)
        if not self.rows:
            self.rows.append(self.row())
        monkeypatch.setattr(wb, "algorithm_rows", self.table)
        self.backend._click = self.click
        self.backend._write = self.write

    @staticmethod
    def row(child=False):
        buttons = node()
        buttons.add(node("＋", "Button"))
        buttons.add(node("❌", "Button"))
        return [node() for _ in range(4 if child else 5)] + [buttons]

    def table(self, _):
        no = 0
        for row in self.rows:
            if len(row) == 6:
                no += 1
                row[0].name = str(no)
        return list(self.rows)

    def click(self, resolve):
        button = resolve(None, None)
        i = next(i for i, row in enumerate(self.rows) if button.parent is row[-1])
        self.clicks.append((button.name, i))
        if not self.stuck:
            if button.name == "＋":
                self.rows.insert(i + 1, self.row())
            else:
                self.rows.pop(i)

    def write(self, resolve, value, **kw):
        cell = resolve(None, None)
        i, key = next((i, key) for i, row in enumerate(self.rows)
                      for key, c in wb.algorithm_cells(row).items() if c is cell)
        self.writes.append((key, value))
        cell.name = value
        if key == "predicate" and value and (i == len(self.rows)-1 or len(self.rows[i+1]) == 6):
            self.rows.insert(i+1, self.row(True))
        if key == "actions" and value and i == len(self.rows)-1:
            self.rows.append(self.row())

    def sync(self, steps):
        self.writes.clear()
        self.clicks.clear()
        self.backend._fill_steps(lambda: None, document(steps))
        if steps:
            assert [tuple(c.name for c in r[-5:-1]) for r in self.rows] == [
                tuple(r[k] for k in ("predicate", "actions", "next", "comment")) for r in document(steps)]
        return [value for key, value in self.writes if key == "actions"]


def test_insert_delete_and_repeat_in_long_algorithm(monkeypatch):
    steps = ["repeat" if i % 4 == 0 else str(i) for i in range(65)]
    steps[31] = ("yes", "loop")
    grid = Grid(monkeypatch, steps)
    inserted = steps[:32] + ["new"] + steps[32:]
    assert grid.sync(inserted) == ["new"]
    assert grid.clicks == [("＋", 32)]
    assert grid.sync(inserted) == []
    assert not grid.writes and not grid.clicks
    assert grid.sync(steps) == []
    assert grid.clicks == [("❌", 33)]
    assert grid.sync(steps) == []
    assert not grid.writes and not grid.clicks


@pytest.mark.parametrize("old,new,typed", [
    ([], ["a", ("yes", "no"), "b"], ["a", "yes", "no", "b"]),
    (["a", "b", "c"], ["a", ("yes", "no"), "b", "c"], ["yes", "no"]),
    (["a", ("yes", "no"), "b"], ["a", "b"], []),
    (["a", "b", "c"], ["a", "changed", "c"], ["changed"]),
    (["a", "a", "a"], ["a", "b", "a", "a"], ["b"]),
    ([("a", "b"), "c"], ["a", "c"], []),
    (["a", "c"], [("a", "b"), "c"], ["b"]),
    (["a", "c"], ["b", "a", "c"], ["b", "a"]),
])
def test_local_changes(monkeypatch, old, new, typed):
    grid = Grid(monkeypatch, old)
    assert grid.sync(new) == typed
    grid.sync(new)
    assert not grid.writes and not grid.clicks


def test_unknown_click_only_rechecks(monkeypatch):
    grid = Grid(monkeypatch, ["a", "b"])
    grid.stuck = True
    b = grid.backend
    b.request = replace(b.request, interactive=True)
    waits = []
    b._wait = waits.append
    with pytest.raises(AutomationError, match="Результат неизвестен"):
        grid.sync(["a", "new", "b"])
    assert len(grid.clicks) == 1 and not grid.writes
    assert waits[-3:] == [0.35, 0.7, 1.4]
