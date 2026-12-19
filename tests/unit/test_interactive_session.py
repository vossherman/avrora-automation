"""Queue and recovery tests against an isolated, stateful desktop."""

from dataclasses import replace
from time import monotonic, sleep

import pytest

from avrora_automation.checkpoint import Checkpoint
from avrora_automation.model import Document, parse_document
from avrora_automation.runtime import (AutomationError, ImportController, ImportRequest,
    Position, QueueTarget, RunState, TargetWindow, WorkProblem)
from avrora_automation.session import work_number
from test_windows_backend import fake_backend, node
from avrora_automation.windows_backend import UNSAVED_NOTICE


class Client:
    def __init__(self):
        self.target = TargetWindow(10, "ARM", 11)
        self.active = ""
        self.entries = ["3.1 Первая", "3.10 Вторая", "ПВ.1 Третья"]
        self.history = []
        self.failure = None
        self.controller = ImportController(self.factory, discover=lambda: (self.target,))
        self.events = []

    def factory(self, request, control, emit):
        assert request.target == self.target
        self.request = request
        self.control = control
        self.mutated = False
        return self

    def request_for(self, label, pause=True, **kw):
        doc = Document({"label": label}, (), {}, {})
        return ImportRequest(doc, self.target, label, ("method", "algorithm"), interactive=True,
                             label=label, pause_on_error=pause, **kw)

    def start(self, *labels, pause=True, **kw):
        requests = tuple(self.request_for(s, pause, **kw) for s in labels)
        if len(labels) == 1:
            self.controller.start(requests[0])
        else:
            self.controller.start_queue(requests)

    def wait(self, kind):
        end = monotonic() + 2
        while monotonic() < end:
            self.events.extend(self.controller.drain_events())
            for i, event in enumerate(self.events):
                if event.kind == kind:
                    return self.events.pop(i)
            sleep(.002)
        pytest.fail(f"{kind} missing. State {self.controller.state}, history {self.history}")

    def result(self):
        result = self.wait("result").result
        self.controller.join(1)
        return result

    def fail(self, stage):
        if self.failure and self.failure[0] == stage:
            _, error = self.failure
            self.failure = None
            if error == "pause":
                self.controller.pause()
                self.control.checkpoint()
            raise error

    def location(self):
        self.fail("read")
        return self.active

    def catalog_targets(self):
        assert not self.active
        return [QueueTarget(h) for h in self.entries]

    def open_queue_work(self, target):
        assert not self.active
        self.active = target.heading
        self.history.append(("open", self.active))

    def preflight(self, request):
        assert request.fix and request.task_label == self.active

    def fill_method(self, data):
        self.history.append(("method", self.active, data["label"]))
        self.mutated = True

    def fill_algorithms(self, data):
        self.fail("algorithm")
        self.history.append(("algorithm", self.active))

    def fill_source(self, data):
        raise AssertionError()

    fill_tests = fill_source

    def save_open_work(self):
        self.history.append(("save", self.active))
        self.fail("save")

    def return_to_catalog(self):
        self.history.append(("close", self.active))
        self.active = ""


def test_catalog_with_foreign_work_and_two_distinct_jobs():
    c = Client()
    c.active = "Иная"
    c.start("3_1", "пв_1")
    assert c.result().status == RunState.COMPLETED
    a, _, b = c.entries
    assert c.history == [("save", "Иная"), ("close", "Иная"),
                         ("open", a), ("method", a, "3_1"), ("algorithm", a), ("save", a), ("close", a),
                         ("open", b), ("method", b, "пв_1"), ("algorithm", b), ("save", b), ("close", b)]
    assert not c.active


def test_precheck_before_first_write_then_edit_name():
    c = Client()
    c.start("3.1", "missing")
    assert c.wait("question").index == 1 and not c.history
    c.controller.resume("edit", "3.10")
    assert len(c.result().items) == 2
    assert [a[1] for a in c.history if a[0] == "open"] == c.entries[:2]


def test_skip_without_pausing_and_save_partial():
    c = Client()
    c.failure = ("algorithm", WorkProblem("bad data"))
    c.start("нет", "3.1", "3.10", pause=False)
    result = c.result()
    assert [r.status for r in result.items] == [RunState.FAILED, RunState.FAILED, RunState.COMPLETED]
    assert [r.partial for r in result.items] == [False, True, False]
    assert c.history[2:4] == [("save", c.entries[0]), ("close", c.entries[0])]


@pytest.mark.parametrize("pause", [True, False])
def test_save_failure_never_closes(pause):
    c = Client()
    c.failure = ("save", AutomationError("offline"))
    c.start("3.1", "3.10", pause=pause)
    assert c.wait("question").choices == ("retry",)
    assert c.active == c.entries[0] and c.history[-1][0] == "save"
    c.controller.resume()
    assert c.result().status == RunState.COMPLETED
    assert sum(a[0] == "method" for a in c.history) == 2


def test_wrong_number_requires_explicit_confirmation():
    c = Client()
    c.active = c.entries[1]
    c.start("3_1")
    assert c.wait("question").choices == ("confirm",)
    c.controller.resume()
    assert c.controller.state == RunState.PAUSED and not c.history
    c.controller.resume("confirm")
    assert c.result().status == RunState.COMPLETED
    assert c.active == c.entries[1] and c.history[-1][0] == "save"
    assert work_number("ПВ_1") == work_number("Задание пв.1 Тест")


def test_relaunch_with_arbitrary_filename_does_full_reconciliation():
    c = Client()
    c.active = c.entries[0]
    c.failure = ("algorithm", AutomationError("потеря окна"))
    c.start("решение", pause=False)
    c.wait("question")
    assert c.controller.position.heading == c.active
    c.target = TargetWindow(500, "ARM", 700)
    c.active = c.entries[1]
    c.controller.resume()
    assert "3.1 " in c.wait("question").message
    assert len(c.history) == 1
    c.active = ""
    c.controller.resume()
    assert c.result().status == RunState.COMPLETED
    assert c.history[1:3] == [("open", c.entries[0]), ("method", c.entries[0], "решение")]


def test_lost_before_first_read_requires_manual_confirmation():
    c = Client()
    c.failure = ("read", AutomationError("окно закрыто"))
    c.start("решение")
    c.wait("question")
    c.active = c.entries[1]
    c.controller.resume()
    assert c.wait("question").choices == ("confirm",)
    assert not c.history
    c.controller.stop()
    assert c.result().status == RunState.STOPPED


def test_manual_pause_preserves_already_verified_section():
    c = Client()
    c.failure = ("algorithm", "pause")
    c.start("3.1")
    while c.wait("state").state != RunState.PAUSED:
        pass
    c.controller.resume()
    assert c.result().status == RunState.COMPLETED
    assert [r[0] for r in c.history] == ["open", "method", "algorithm", "save", "close"]


def test_checkpoint_and_resume_last_queued_item(tmp_path):
    path = tmp_path / "session.json"
    saved = Checkpoint(tuple(str(tmp_path / name) for name in ("a.json", "b.json")),
                       ("3.10", "решение"), ("method",), Position(1, "3.1 Первая", True, "проверено"))
    saved.save(path)
    assert Checkpoint.load(path) == saved
    c = Client()
    c.start("решение", restoring=True, bound_heading=saved.point.heading, from_catalog=True)
    assert c.result().status == RunState.COMPLETED
    assert c.history[0] == ("open", c.entries[0]) and not c.active


def test_save_ctrl_s_requires_dirty_marker_to_disappear():
    b, root, panel, _ = fake_backend()
    notice = root.add(node(UNSAVED_NOTICE, "Text"))
    keys = []
    b.native.key = lambda *k: keys.append(k)
    b._wait = lambda seconds: b._invalidate()
    with pytest.raises(AutomationError):
        b.save_open_work()
    assert keys == [("CTRL", "S")]

    def save(*keys):
        notice.visible = False
    b.native.key = save
    b.save_open_work()
    assert not notice.visible


def test_json_only_tests_is_valid_and_does_not_select_absent_sections():
    from avrora_automation.headless import default_sections
    result = parse_document({"version": 1, "tests": []})
    assert result.ok
    assert default_sections(result.document) == ("tests",)


def test_temporary_read_error_retries_without_repeating_input():
    from avrora_automation.windows_backend import ReadUnavailable
    b, root, *_ = fake_backend()
    b.request = replace(b.request, interactive=True)
    b._invalidate()
    waits = []
    b._wait = waits.append

    def snapshot(handle):
        if len(waits) < 2:
            raise ReadUnavailable()
        return root

    b.desktop.snapshot = snapshot
    assert b._snapshot()[0] is root
    assert waits == [.35, .7] and b.stats["recoveries"] == 1


@pytest.mark.parametrize("old,expected", [("old", 2), ("unexpected", 1)])
def test_retry_field_only_on_verified_unchanged_value(old, expected):
    b, *_ = fake_backend()
    b.request = replace(b.request, interactive=True)
    field = node("", "Edit", "text", "old")
    writes = []
    b._wait = lambda seconds: b._invalidate()
    b._focus = lambda *a, **k: None
    b.native.key = lambda *keys: None

    def write(value):
        writes.append(value)
        field.value = old if len(writes) == 1 else value

    b.native.text = write
    if old == "old":
        b._write(lambda *a: field, "new")
        assert field.value == "new"
    else:
        with pytest.raises(AutomationError):
            b._write(lambda *a: field, "new")
    assert len(writes) == expected


def test_reorder_fields_keeps_names_and_only_updates_description():
    from test_resume import _grid, FIELD
    b, *_ = fake_backend()
    b.fixing = True
    second = dict(FIELD, name="index", semantics="new")
    grid = _grid([dict(second, mod="Открытое", semantics="old"), dict(FIELD, mod="Открытое"),
                  {"semantics": "", "type": "", "mod": "Закрытое", "name": ""}])
    writes = []

    def write(resolve, value, **kw):
        cell = resolve(None, None)
        writes.append((cell.value, value))
        cell.value = value

    b._write = write
    b._fill_grid(lambda: grid, "fields", [FIELD, second])
    b._fill_grid(lambda: grid, "fields", [FIELD, second])
    assert writes == [("old", "new")]


def test_empty_target_clears_only_the_algorithm_steps(monkeypatch):
    from test_step_edits import Grid
    grid = Grid(monkeypatch, ["one", ("a", "b"), "two"])
    grid.sync([])
    assert len(grid.rows) == 1 and not any(c.name for c in grid.rows[0][-5:-1])
    grid.sync([])
    assert not grid.clicks and not grid.writes


def test_manual_skip_preserves_partial_work_and_continues():
    c = Client()
    c.failure = ("algorithm", WorkProblem("bad data"))
    c.start("3.1", "3.10")
    assert "skip" in c.wait("question").choices
    c.controller.resume("skip")
    result = c.result()
    assert result.items[0].partial and result.items[1].status == RunState.COMPLETED
    assert c.history[2:4] == [("save", c.entries[0]), ("close", c.entries[0])]


def test_catalog_to_work_and_back_using_driver_locators():
    from avrora_automation.windows_backend import CLOSE_WORK
    b, work, _, heading = fake_backend()
    b.request = replace(b.request, task_label="", interactive=True)
    b.expected_heading, b.heading = None, None
    b._invalidate()
    catalog = node("window", "Window")
    pane = catalog.add(node())
    pane.add(node("Мои задания", "Text"))
    pane.add(node("Упражнения", "Text", "element-tasklist_tab_1"))
    pane.add(node("Лабораторные", "Text", "element-tasklist_tab_2"))
    tabs = []
    card = pane.add(node()).add(node())
    title = card.add(node(heading.name, "Text"))
    card.add(node("Теория", "Button"))
    details = card.add(node())
    details.add(node("Предмет", "Text"))
    details.add(node("26.11.2026 10:00", "Text"))
    close = work.add(node(CLOSE_WORK, "Button"))
    dirty = work.add(node(UNSAVED_NOTICE, "Text"))
    active = [catalog]
    b.desktop.snapshot = lambda handle: active[0]
    b._wait = lambda seconds: b._invalidate()
    b.native.key = lambda *keys: setattr(dirty, "visible", False) if keys == ("CTRL", "S") else None

    def click(resolve, **kwargs):
        button = resolve(*b._snapshot())
        if button is title:
            active[0] = work
        elif button is close:
            assert not dirty.visible
            active[0] = catalog
        else:
            tabs.append(button.name)
        b._invalidate()

    b._click = click
    assert b.location() is None
    target, = b.catalog_targets()
    b.open_queue_work(target)
    assert b.expected_heading == heading.name
    b.save_open_work()
    b.return_to_catalog()
    assert active[0] is catalog and b.expected_heading is None
    assert tabs == ["Упражнения"]


def test_failure_notification_overrides_disappearing_dirty_marker():
    b, root, *_ = fake_backend()
    marker = root.add(node(UNSAVED_NOTICE, "Text"))
    b._wait = lambda seconds: b._invalidate()

    def save(*keys):
        marker.visible = False
        root.add(node("Не удалось сохранить изменения", "Text"))

    b.native.key = save
    with pytest.raises(AutomationError, match="ошибке сохранения"):
        b.save_open_work()


def test_retry_matching_file_with_unacknowledged_save():
    from avrora_automation.model import SourceFile
    b, *_ = fake_backend()
    b.fixing = b.preflight_done = True
    b.pending_files.add("main.cpp")
    b._navigate = lambda name: None
    b._file_nodes = lambda: {"main.cpp": None}
    b._open_file = lambda name: None
    b._read_selected = lambda *args, **kw: "int main() {}"
    saved = []
    b._save_editor = saved.append
    b._type_source = lambda *args, **kw: pytest.fail("matching content was retyped")
    files = (SourceFile("main.cpp", "int main() {}", 1, "Source Files"),)
    b.fill_source(files)
    b.fill_source(files)
    assert saved == ["main.cpp"] and not b.pending_files


def test_interactive_preflight_does_not_visit_tabs_and_reuses_open_algorithm():
    b, root, panel, _ = fake_backend()
    b.request = replace(b.request, interactive=True, fix=True, resume=True)
    b._click = lambda *a, **k: pytest.fail("unnecessary navigation")
    panel.add(node("＋", "Button"))
    b.preflight(b.request)
    b._navigate("algorithm")
    assert b.section == "algorithm"


def test_exercises_if_confirmed_selected_needs_no_click():
    b, _, pane, _ = fake_backend()
    tab = pane.add(node("Упражнения 2", "Text", "element-tasklist_tab_1"))
    tab.wrapper.is_selected = lambda: True
    pane.add(node("Другое", "Text", "element-tasklist_tab_2"))
    b._click = lambda *a, **k: pytest.fail("tab was already selected")
    assert b._exercises() == tab.aid


def test_text_meter_counts_equal_rows_once_and_tracks_live_typing():
    from avrora_automation.model import SourceFile
    from avrora_automation.text_progress import TextProgress
    first = SourceFile("a.cpp", "a" * 10, 1, "Source Files")
    second = SourceFile("b.cpp", "b" * 90, 1, "Source Files")
    doc = Document({}, (), {}, {}, (first, second))
    req = ImportRequest(doc, TargetWindow(10, "test"), "", ("source",))
    amounts = []
    m = TextProgress(req, amounts.append)
    assert m.total == 100
    for _ in range(2):
        m.begin(first)
        m.finish()
    m.begin(second)
    m.character()
    assert amounts == [10, 11]
    m.begin(second)
    m.finish()
    assert amounts == [10, 11, 100]


def test_text_meter_ignores_markup_and_unselected_sections():
    from avrora_automation.text_progress import TextProgress
    card = dict(kind="0", name="main", params="", ret="int", func="a", access="",
                algo=[dict(predicate="", actions="&quot;x&quot;", comment="", next="0")])
    card["class"] = ""
    doc = Document({"main": {"objects": [{"name": "excluded"}]}}, (card,), {}, {})
    m = TextProgress(ImportRequest(doc, TargetWindow(10, "test"), "", ("algorithm",)), print)
    assert m.total == len('maininta"x"0')
