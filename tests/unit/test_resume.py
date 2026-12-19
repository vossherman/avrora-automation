"""Resume (continue a partially filled work): keep equal, fill empty, stop on conflict."""
from dataclasses import replace
from types import SimpleNamespace

import pytest

from avrora_automation import windows_backend as wb
from avrora_automation.model import SourceFile, TestCase as WorkTest
from avrora_automation.runtime import AutomationError, ImportRequest
from avrora_automation.windows_backend import resume_source_state, source_templates

from test_windows_backend import fake_backend, node


def _field(value):
    return node(kind="Edit", value=value)


@pytest.mark.parametrize("current,expected_write", [("", True), ("int", False), ("  int ", False)])
def test_fill_text_keeps_equal_and_fills_empty(current, expected_write):
    backend, *_ = fake_backend()
    field = _field(current)
    writes = []
    backend._write = lambda resolve, text, **kw: writes.append(text)
    assert backend._fill_text(lambda root, panel: field, "int") is expected_write
    assert writes == (["int"] if expected_write else [])


def test_fill_text_never_overwrites_different_text():
    backend, *_ = fake_backend()
    backend._write = lambda *a, **k: pytest.fail("must not overwrite")
    with pytest.raises(AutomationError, match="уже содержит «long», а в JSON «int»"):
        backend._fill_text(lambda root, panel: _field("long"), "int", where=" тип")


def test_fill_text_unreadable_field_stops():
    backend, *_ = fake_backend()
    with pytest.raises(AutomationError, match="не прочитал"):
        backend._fill_text(lambda root, panel: _field(None), "int")


def _grid(rows):
    container = node(aid="x.element-DS900")
    for index, row in enumerate(rows):
        for key in wb.TABLE_FIELDS["fields"]:
            if key == "mod":
                combo = container.add(node(aid=f"x.DS900_row_{index}.QObject.element-DS900_edit_{index}_mod"))
                combo.add(node(row[key], "Text", f"x.DS900_edit_{index}_mod_self.DS900_edit_{index}_mod_text.QObject"))
            else:
                container.add(node(kind="Edit", aid=f"x.DS900_row_{index}.QObject.DS900_edit_{index}_{key}", value=row[key]))
    return container


FIELD = {"id": 1, "semantics": "порядковый номер", "name": "number", "type": "int", "mod": "public"}


def test_half_filled_row_continues_with_missing_fields_only():
    # The stop seen live: description and type typed, access and name not yet.
    backend, *_ = fake_backend()
    grid = _grid([{"semantics": "порядковый номер", "type": "int", "mod": "Закрытое", "name": ""},
                  {"semantics": "", "type": "", "mod": "Закрытое", "name": ""}])
    writes, chosen = [], []
    backend._write = lambda resolve, text, **kw: writes.append(text)
    backend._choose = lambda resolve, label: chosen.append(label)
    backend._fill_grid(lambda: grid, "fields", [FIELD])
    assert writes == ["number"] and chosen == ["Открытое"]


def test_data_beyond_json_rows_stops():
    backend, *_ = fake_backend()
    grid = _grid([{"semantics": "порядковый номер", "type": "int", "mod": "Открытое", "name": "number"},
                  {"semantics": "лишнее", "type": "", "mod": "Закрытое", "name": ""}])
    backend._write = lambda *a, **k: pytest.fail("nothing to write")
    backend._choose = lambda *a: None
    with pytest.raises(AutomationError, match="строка 2 содержит данные, которых нет в JSON"):
        backend._fill_grid(lambda: grid, "fields", [FIELD])


def _method_backend(monkeypatch, names):
    backend, *_ = fake_backend()
    backend.preflight_done = True
    backend._navigate = lambda section: None
    backend._fill_grid = lambda *a, **k: None
    backend._fill_text = lambda *a, **k: None
    cards = [SimpleNamespace(name=n) for n in names]
    backend._cards = lambda label: list(cards)
    monkeypatch.setattr(wb, "field_node", lambda card, label: SimpleNamespace(value=card.name if label == "Имя класса" else ""))
    return backend, cards


METHOD = {"main": {"objects": [], "functions": [], "custom": []},
          "classes": [{"name": "Shape", "desc": "d", "bases": [], "fields": [], "methods": []}]}


def test_existing_class_card_is_reused_without_creating_or_renaming(monkeypatch):
    backend, cards = _method_backend(monkeypatch, ["Shape"])
    backend._click = lambda *a, **k: pytest.fail("no new class card")
    backend._write = lambda *a, **k: pytest.fail("name already set")
    backend.fill_method(METHOD)


def test_foreign_class_stops_before_any_write(monkeypatch):
    backend, cards = _method_backend(monkeypatch, ["Shape", "Squ"])
    backend._write = lambda *a, **k: pytest.fail("must stop before writing")
    with pytest.raises(AutomationError, match="класс «Squ», которого нет в JSON"):
        backend.fill_method(METHOD)


def test_foreign_algorithm_card_is_reported_before_any_write(monkeypatch):
    backend, *_ = fake_backend()
    backend.preflight_done = True
    backend._navigate = lambda section: None
    backend._cards = lambda label: ["card"]
    monkeypatch.setattr(wb, "algorithm_identity", lambda card: (1, "", "main"))
    backend._write = backend._fill_text = lambda *a, **k: pytest.fail("must stop first")
    main = {"kind": "0", "class": "", "access": "", "name": "main", "params": "", "ret": "int",
            "func": "точка входа", "algo": []}
    with pytest.raises(AutomationError, match="карточка Метод main, которой нет в JSON"):
        backend.fill_algorithms((main,))


CODE = '#include "A.h"\nint main() {\n\treturn 0;\n}\n'


@pytest.mark.parametrize("name,current,state", [
    ("main.cpp", "", "fresh"),
    ("main.cpp", CODE, "done"),
    ("main.cpp", CODE.rstrip("\n"), "done"),
    ("main.cpp", '#include "A.h"\nint ma', "fresh"),          # our interrupted typing: retype
    ("main.cpp", "#include <iostream>\nint main() {}", "partial"),   # scaffold left in place
    ("A.h", source_templates("A.h")[0], "fresh"),
    ("A.h", source_templates("A.h")[0] + "\n" + CODE, "fresh"),  # scaffold tails: clear and retype
    # live 2026-11-17: auto-created cpp scaffold and a cleared main.cpp
    ("A.cpp", '#include "A.h"\n\n', "fresh"),
    ("A.cpp", '#include "A.h"\n\n\n' + CODE, "fresh"),
    ("main.cpp", "\n\n" + CODE, "done"),
    ("A.cpp", '#include "B.h"\n' + CODE, "partial"),
])
def test_resume_source_state(name, current, state):
    assert resume_source_state(name, current, CODE) == state


def test_resume_preflight_rejects_foreign_source_file():
    backend, *_ = fake_backend()
    backend.request = replace(backend.request, document=replace(
        backend.request.document, files=(SourceFile("main.cpp", "x", 1, "Source Files"),)))
    backend._file_nodes = lambda: {"main.cpp": None, "Old.h": None}
    with pytest.raises(AutomationError, match="файл Old.h, которого нет в JSON"):
        backend._resume_preflight("source", backend.request)


@pytest.mark.parametrize("desired_count,existing_count,fixing", [
    (0, 0, False),
    (0, 2, True),
    (1, 3, True),
    (3, 1, True),
    (3, 1, False),
])
def test_reconcile_tests_by_position_and_report_extra_rows(desired_count, existing_count, fixing):
    backend, *_ = fake_backend()
    backend.preflight_done = True
    backend.fixing = fixing
    backend._navigate = lambda section: None
    row_count = [existing_count]
    backend._test_rows = lambda: list(range(row_count[0]))
    backend._click = lambda *a, **k: None
    backend._poll = lambda read, description: read() if "числа тестов" in description or "существующих тестов" in description else None
    edits, additions, approvals = [], [], []
    backend._edit_test = lambda index, test, count: edits.append((index, test, count))
    backend._write_test_fields = lambda test, fields: additions.append((test, fields))
    def finish(action, count):
        approvals.append((action, count))
        row_count[0] = count
    backend._finish_test_dialog = finish
    backend._open_test_edit = lambda index: pytest.fail('must not reopen a newly created test')
    desired = tuple(WorkTest(str(index + 1), "output") for index in range(desired_count))
    backend.fill_tests(desired)
    neutral = WorkTest("0", "0", "0")
    assert edits == [(i, desired[i] if i < desired_count else neutral, existing_count)
                     for i in range(existing_count)]
    assert additions == [(test, (True, True, True)) for test in desired[existing_count:]]
    assert approvals == [("Добавить", i + 1) for i in range(existing_count, desired_count)]
    assert backend.notes == [f"Тест №{i + 1} отсутствует в JSON. Вход, выход и комментарий установлены в «0». Тест остаётся в работе и может повлиять на результат."
                             for i in range(desired_count, existing_count)]


def test_resume_tests_stops_before_opening_excess_rows():
    backend, *_ = fake_backend()
    backend.preflight_done = True
    backend._navigate = lambda section: None
    backend._test_rows = lambda: [1, 2]
    backend._edit_test = lambda *a: pytest.fail("should not edit outside fix mode")
    with pytest.raises(AutomationError, match="В работе 2 тестов, в JSON 1"):
        backend.fill_tests((WorkTest("1", "2"),))


@pytest.mark.parametrize("suffix", ["", ".QObject"])
def test_saved_tests_inside_row_group_are_reused_without_adding(suffix):
    backend, _, panel, _ = fake_backend()
    backend.preflight_done = True
    backend.fixing = True
    backend._navigate = lambda section: None
    table = panel.add(node(kind="Table"))
    table.add(node("СТАТУС", "HeaderItem"))
    group = table.add(node(kind="Custom"))
    first = group.add(node(aid="saved.DS11_row_0" + suffix))
    group.add(node(aid="saved.DS11_row_1" + suffix))
    detail = group.add(node(kind="HeaderItem"))
    nested = detail.add(node(kind="Table"))
    nested.add(node(aid="detail.DS12_row_0"))
    backend._click = lambda *a, **kw: pytest.fail("Existing tests must be edited in place")
    edits = []
    backend._edit_test = lambda index, test, count: edits.append((index, count)) or False
    backend.fill_tests((WorkTest("1", "1"), WorkTest("2", "2")))
    assert edits == [(0, 2), (1, 2)]
    assert backend._test_row(0) is first


def test_unrecognized_test_table_does_not_allow_new_tests():
    backend, _, panel, _ = fake_backend()
    backend.preflight_done = True
    backend._navigate = lambda section: None
    table = panel.add(node(kind="Table"))
    table.add(node("СТАТУС", "HeaderItem"))
    table.add(node("Нераспознанные данные", "DataItem"))
    backend._click = lambda *a, **kw: pytest.fail("Unrecognized rows must not trigger Add")
    with pytest.raises(AutomationError, match="Пустота не подтверждена"):
        backend.fill_tests((WorkTest("1", "1"),))


@pytest.mark.parametrize("layout", ["rows", "aggregate", "cells"])
def test_tests_without_ds_ids_are_found_by_native_columns(layout):
    backend, _, panel, _ = fake_backend()
    table = panel.add(node(kind="Table"))
    for header in ("#", "СТАТУС", "КОММЕНТАРИЙ"):
        table.add(node(header, "HeaderItem"))
    body = table.add(node())
    expected = []
    for number in (1, 2):
        if layout == "aggregate":
            expected.append(body.add(node(f"{number} н/д Сохранённый тест", "DataItem")))
        else:
            owner = body.add(node()) if layout == "rows" else body
            cells = [owner.add(node(text, "DataItem")) for text in (str(number), "н/д", "Комментарий")]
            expected.append(owner if layout == "rows" else cells[0])
    assert backend._test_rows() == expected
    assert backend._test_row(1) is expected[1]


@pytest.mark.parametrize("fixing,io_changes,old_comment,expected_writes,expected_action", [
    (True, (False, False), "", [], "Закрыть"),
    (True, (False, True), "old", [(False, True, True)], "Сохранить"),
    (False, (True, False), "", [], "Закрыть"),
])
def test_existing_test_updates_only_changed_fields_and_clears_omitted_comment(
        fixing, io_changes, old_comment, expected_writes, expected_action):
    backend, *_ = fake_backend()
    backend.fixing = fixing
    desired = WorkTest(" a  b\n", "0\n")
    opened, wrote, finished = [], [], []
    backend._test_io_changes = lambda index, test: io_changes
    backend._open_test_edit = opened.append
    backend._read_test_comment = lambda: old_comment
    backend._write_test_fields = lambda test, changes: wrote.append((test, changes))
    backend._finish_test_dialog = lambda action, count: finished.append((action, count))
    if fixing:
        assert backend._edit_test(1, desired, 2) is bool(expected_writes)
    else:
        with pytest.raises(AutomationError, match="Тест №2 отличается от JSON"):
            backend._edit_test(1, desired, 2)
    assert opened == [1]
    assert wrote == [(desired, mask) for mask in expected_writes]
    assert finished == [(expected_action, 2)]


def test_test_details_belong_to_the_selected_row_and_preserve_whitespace_markers():
    backend, _, panel, _ = fake_backend()
    table = panel.add(node(kind="Table"))
    table.add(node("СТАТУС", "HeaderItem"))
    first = table.add(node(aid="DS1_row_0"))
    second = table.add(node(aid="DS1_row_1"))

    def add_detail():
        detail = table.add(node(kind="HeaderItem"))
        nested = detail.add(node(kind="Table"))
        nested.add(node(kind="HeaderItem"))
        contents = nested.add(node(kind="Custom"))
        contents.add(node("1˽˽2↵ 3↵ ", "DataItem"))
        contents.add(node("0↵", "DataItem"))
        return detail

    add_detail()  # the second test is already expanded

    def expand_first(resolve):
        assert resolve(*backend._snapshot()) is first
        detail = add_detail()
        table.children.remove(detail)
        table.children.insert(table.children.index(second), detail)

    backend._click = expand_first
    assert backend._test_io_changes(0, WorkTest("1  2\n3\n", "0")) == (False, True)
    assert backend._test_io_changes(0, WorkTest("1  2\n3\n", "0\n")) == (False, False)


@pytest.mark.parametrize("close_name", ["", "close.png", "Закрыть"])
def test_test_form_closes_through_its_own_header_image(close_name):
    backend, root, panel, _ = fake_backend()
    backend.allowed_modal = "Редактировать тест"
    dialog = root.add(node())
    header = dialog.add(node())
    title = header.add(node("Редактировать тест", "Text"))
    close = header.add(node(close_name, "Image"))
    body = dialog.add(node())
    for _ in range(3):
        body.add(node(kind="Edit"))
    body.add(node("Сохранить", "Button"))
    root.add(node("Закрыть", "Button"))
    backend._test_rows = lambda: [1, 2, 3]
    clicked = []

    def click(resolve):
        target = resolve(*backend._snapshot())
        clicked.append(target)
        assert target is close
        for item in dialog.walk():
            item.visible = False
        backend._invalidate()

    backend._click = click
    backend._finish_test_dialog("Закрыть", 3)
    assert clicked == [close]
    assert backend.allowed_modal is None


def test_request_defaults_to_fresh_import():
    assert ImportRequest.__dataclass_fields__["resume"].default is False


def test_cli_run_uses_current_open_work_without_task(monkeypatch):
    from avrora_automation.__main__ import main
    calls = []
    monkeypatch.setattr("avrora_automation.headless.run", lambda path, task, **kw: calls.append((path, task)) or 0)
    assert main(["run", "fixtures/full-coverage.json"]) == 0
    assert calls == [("fixtures/full-coverage.json", "")]


def test_headless_default_sections_follow_document():
    from avrora_automation.headless import default_sections
    full = SimpleNamespace(files=(1,), tests=(1,))
    assert default_sections(full) == ("method", "algorithm", "source", "tests")
    assert default_sections(SimpleNamespace(files=None, tests=None)) == ("method", "algorithm")


def test_transition_auto_filled_by_the_original_is_overwritten_from_json(monkeypatch):
    # Live 2026-11-17: actions in the last row made the original set next = "2".
    backend, *_ = fake_backend()
    cells = {"predicate": node(""), "actions": node("Запомнить title"), "next": node("2"), "comment": node("")}
    monkeypatch.setattr(wb, "algorithm_rows", lambda card: [["row"], ["empty"]])
    monkeypatch.setattr(wb, "algorithm_cells", lambda row: cells if row == ["row"] else
                        {k: node("") for k in ("predicate", "actions", "next", "comment")})
    writes = []
    def write(resolve, text, **kw):
        writes.append(text)
        cells["next"].name = text
    backend._write = write
    backend._fill_text = lambda *a, **k: None
    row = {"id": 0, "no": 1, "predicate": "", "actions": "Запомнить title", "next": "0", "comment": ""}
    try:
        backend._fill_steps(lambda: "card", [row])
    except AutomationError:
        pass  # later structural checks need a real card
    assert writes == ["0"]


def test_auto_copied_method_description_is_replaced_but_user_text_is_not():
    backend, *_ = fake_backend()
    writes = []
    backend._write = lambda resolve, text, **kw: writes.append(text)
    field = _field("создание квадрата")
    assert backend._fill_text(lambda r, p: field, "создание квадрата с номером",
                              replaceable=("создание квадрата",)) is True
    assert writes == ["создание квадрата с номером"]
    with pytest.raises(AutomationError, match="уже содержит"):
        backend._fill_text(lambda r, p: _field("чужой текст"), "создание квадрата с номером",
                           replaceable=("создание квадрата",))


def test_auto_texts_follow_constructor_destructor_and_function_names():
    backend, *_ = fake_backend()
    method = {"main": {"functions": [{"name": "readSide", "semantics": "чтение"}]},
              "classes": [{"name": "Square", "methods": [{"name": "Square", "semantics": "создание квадрата"},
                                                         {"name": "~Square", "semantics": "удаление"}]}]}
    backend.request = replace(backend.request, document=replace(backend.request.document, method=method))
    assert backend._auto_texts({"kind": "2", "class": "Square", "name": "Square"}) == ("создание квадрата",)
    assert backend._auto_texts({"kind": "3", "class": "Square", "name": "~Square"}) == ("удаление",)
    assert backend._auto_texts({"kind": "0", "class": "", "name": "readSide"}) == ("чтение",)



def _save_backend(notice_visible):
    backend, root, panel, _ = fake_backend()
    backend.preflight_done = True
    backend._navigate = lambda section: None
    notice = root.add(node("Имеются несохраненные изменения.", "Text"))
    notice.visible = notice_visible
    log = []
    def click(resolve, **kw):
        log.append(("click", resolve(root, panel).name))
        notice.visible = False
    backend._click = click
    backend.native.key = lambda *keys: log.append(("key", keys))
    return backend, log


def test_save_clicks_the_unsaved_notice_when_shown():
    backend, log = _save_backend(True)
    backend.save()
    assert log == [("click", "Имеются несохраненные изменения.")]


def test_save_uses_ctrl_s_and_accepts_absence_of_the_notice():
    # Live 2026-11-17: Ctrl+S saves silently; there is no «Сохранено» message.
    backend, log = _save_backend(False)
    backend.save()
    assert log == [("key", ("CTRL", "S"))]


def test_fix_does_not_resave_a_clean_work():
    backend, log = _save_backend(False)
    backend.fixing = True
    backend.save()
    assert not log


def test_plus_adds_the_next_step_only_after_a_row_without_actions(monkeypatch):
    # Live 2026-11-17 (3.3 main): a loop check is «predicate, empty actions»
    # plus an empty false branch; the original then creates no next row.
    backend, *_ = fake_backend()
    keys = ("predicate", "actions", "next", "comment")

    def new_row():
        buttons = node("▲ ▼ ❌ ＋", "DataItem")
        buttons.add(node("＋", "Button"))
        return [node(""), node(""), node(""), node(""), buttons]

    rows = [new_row()]
    monkeypatch.setattr(wb, "algorithm_rows", lambda card: list(rows))
    monkeypatch.setattr(wb, "algorithm_cells", lambda row: dict(zip(keys, row[:4])))

    def fill(resolve, value, **kw):
        cell = resolve(None, None)
        index = next(i for i, r in enumerate(rows) if cell in r)
        key = keys[rows[index].index(cell)]
        cell.name = value
        if key == "actions" and index == len(rows) - 1:
            rows.append(new_row())                    # original: new step
        if key == "predicate":
            rows.insert(index + 1, new_row())         # original: second branch
    backend._fill_text = fill
    clicks = []
    def click(resolve, **kw):
        clicks.append(resolve(None, None).name)
        rows.append(new_row())                        # original «＋» on last row
    backend._click = click
    backend._write = lambda resolve, text, **kw: setattr(resolve(None, None), "name", text)
    algo = [
        {"id": 0, "no": 1, "predicate": "", "actions": "i = 0", "next": "2", "comment": ""},
        {"id": 1, "no": 2, "predicate": "i &lt; n", "actions": "", "next": "3", "comment": "", "__rowspan": {"no": 2}},
        {"id": 2, "no": 2, "predicate": "", "actions": "", "next": "4", "comment": ""},
        {"id": 3, "no": 3, "predicate": "", "actions": "i++", "next": "2", "comment": ""},
        {"id": 4, "no": 4, "predicate": "", "actions": "return 0", "next": "0", "comment": ""},
    ]
    try:
        backend._fill_steps(lambda: "card", algo)
    except AutomationError:
        pass  # final numbering check needs the real number cells
    assert clicks == ["＋"]
    assert [r[1].name for r in rows[:5]] == ["i = 0", "", "", "i++", "return 0"]



def test_trailing_empty_algorithm_row_is_deleted(monkeypatch):
    backend, *_ = fake_backend()
    keys = ("predicate", "actions", "next", "comment")

    def make(no, actions, next_):
        buttons = node("▲ ▼ ❌ ＋", "DataItem")
        buttons.add(node("❌", "Button"))
        buttons.add(node("＋", "Button"))
        return [node(no), node(""), node(actions), node(next_), node(""), buttons]

    rows = [make("1", "return 0", "0"), make("2", "", "")]
    monkeypatch.setattr(wb, "algorithm_rows", lambda card: list(rows))
    monkeypatch.setattr(wb, "algorithm_cells", lambda row: dict(zip(keys, row[-5:-1])))
    backend._fill_text = lambda *a, **k: None
    clicked = []
    def click(resolve, **kw):
        clicked.append(resolve(None, None).name)
        rows.pop()
    backend._click = click
    backend._fill_steps(lambda: "card", [{"id": 0, "no": 1, "predicate": "", "actions": "return 0",
                                          "next": "0", "comment": ""}])
    assert clicked == ["❌"] and len(rows) == 1


def test_source_scaffold_is_cleared_before_typing():
    backend, *_ = fake_backend()
    backend.preflight_done = True
    backend._navigate = lambda section: None
    editor = SimpleNamespace(text='#ifndef __A__H\n#define __A__H\n\n#endif')
    backend._file_nodes = lambda: {"A.h": 1, "A.cpp": 1}
    backend.created_files = {"A.h", "A.cpp"}
    backend._open_file = lambda name: None
    backend._focus = lambda resolve, **kw: None
    backend._read_selected = lambda resolve, **kw: editor.text
    keys = []
    def key(*k):
        keys.append(k)
        if k == ("DELETE",):
            editor.text = ""
    backend.native.key = key
    typed = []
    def type_source(content, separate=True):
        typed.append(separate)
        editor.text = content
    backend._type_source = type_source
    backend._poll = lambda fn, description: True
    files = (SourceFile("A.h", "#pragma once\nint f();\n", 0, "Header Files"),
             SourceFile("A.cpp", '#include "A.h"\nint f() { return 1; }\n', 1, "Source Files"))
    backend.fill_source(files)
    assert ("CTRL", "A") in keys and ("DELETE",) in keys
    assert typed == [False, False]
