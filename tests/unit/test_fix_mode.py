"""Fix mode (2026-11-19): bring a filled work to the JSON. Offline only."""
from dataclasses import replace

import pytest

from avrora_automation.model import SourceFile
from avrora_automation.runtime import AutomationError
from avrora_automation.windows_backend import card_delete_button, grid_row_button
from test_windows_backend import fake_backend, node


def test_differing_field_stops_without_fix_and_is_overwritten_with_fix():
    backend, *_ = fake_backend()
    field = node("", "Edit", "f", "ob_cl_application")
    resolve = lambda root, panel: field
    written = []
    backend._write = lambda resolve, text, **kw: written.append(text)
    with pytest.raises(AutomationError, match="режим исправления|перезаписываются"):
        backend._fill_text(resolve, "cin", where=" name")
    backend.fixing = True
    assert backend._fill_text(resolve, "cin", where=" name") is True
    assert written == ["cin"]


def test_empty_json_value_clears_field_only_in_fix_mode():
    backend, *_ = fake_backend()
    backend.fixing = True
    written = []
    backend._write = lambda resolve, text, **kw: written.append(text)
    backend._fill_text(lambda root, panel: node("", "Edit", "f", "old"), "")
    backend._fill_text(lambda root, panel: node("", "Edit", "f", ""), "")
    assert written == [""]


def test_fix_reads_exact_text_before_skipping_normalized_match():
    backend, *_ = fake_backend()
    backend.fixing = True
    backend._current_text = lambda resolve: "a b"
    backend._read_selected = lambda resolve, **kw: "a b"
    backend.native.key = lambda *keys: None
    written = []
    backend._write = lambda resolve, text, **kw: written.append(text)
    assert backend._fill_text(lambda *args: None, "a  b")
    assert written == ["a  b"]


def test_card_delete_button_is_the_one_after_copy_not_a_row_button():
    card = node("card")
    card.add(node("📄📄", "Button", "copy"))
    own = card.add(node("❌", "Button", "own"))
    grid = card.add(node("grid"))
    grid.add(node("❌", "Button", "row"))
    assert card_delete_button(card) is own


def test_grid_row_button_belongs_to_that_row():
    grid = node("grid")
    rows = []
    for r in range(3):
        row = grid.add(node(f"row{r}"))
        row.add(node("", "Edit", f"x.DS5_edit_{r}_name"))
        cell = row.add(node("", "DataItem"))
        rows.append(cell.add(node("❌", "Button", f"del{r}")))
    assert grid_row_button(grid, 1, "❌") is rows[1]


def test_deleting_a_card_requires_fix_mode():
    backend, *_ = fake_backend()
    with pytest.raises(AutomationError, match="режиме исправления"):
        backend._delete_card(lambda: node("card"), "класса A", "Имя класса")


def test_folded_class_titles_exclude_algorithm_field_label():
    from avrora_automation.windows_backend import collapsed_cards
    panel = node("panel")
    panel.add(node("Класс cl_base", "Text", "a.element-DS448.QObject"))
    panel.add(node("Класс cl_derived_2: public cl_base", "Text", "a.element-DS647.QObject"))
    panel.add(node("Класс объекта", "Text", "b.element-DS9.QObject"))
    opened = panel.add(node("Класс cl_app", "Text", "c.element-DS1614.QObject.DS1614-row-0"))
    panel.add(node("Имя класса", "Text", "c.DS1614-row-2.QObject.element-DS1617.element-DS1618"))
    assert [n.name for n in collapsed_cards(panel, "method")] == ["Класс cl_base", "Класс cl_derived_2: public cl_base"]
    assert opened not in collapsed_cards(panel, "method")


@pytest.mark.parametrize("outcome,diagnostic", [
    ("confirmed", None),
    ("server error", "Аврора не подтвердила удаление файла «main.cpp»"),
    ("no server response", "Не подтверждено: удаление только файла «main.cpp»"),
    ("collateral", "Не подтверждено: удаление только файла «main.cpp»"),
])
def test_fix_source_requires_exact_tree_change_and_named_success(outcome, diagnostic):
    backend, root, panel, _ = fake_backend()
    backend.fixing = True
    backend.preflight_done = True
    files = (SourceFile("Keep.cpp", "same", 1, "Source Files"),)
    backend.request = replace(backend.request, document=replace(backend.request.document, files=files))
    backend._navigate = lambda section: None
    backend._read_selected = lambda *args, **kwargs: "same"
    left = panel.add(node("Source tree", aid="element-editor_area_left"))
    keep = left.add(node("Keep.cpp", "Text", "files.DS22-title.QObject"))
    extra = left.add(node("main.cpp", "Text", "files.DS23-title.QObject"))
    panel.add(node("main.cpp", "Text", "other.DS24-title.QObject"))

    menu = root.add(node("File menu"))
    action = menu.add(node("Удалить", "MenuItem"))
    menu.add(node("Переименовать", "MenuItem"))
    menu.add(node("Копировать", "MenuItem"))
    for entry in menu.children:
        entry.visible = False
    message = root.add(node("Вы действительно хотите удалить этот файл? Это действие нельзя отменить.", "Text"))
    yes = root.add(node("Да", "Button", "dialog.DSitems.yes"))
    message.visible = yes.visible = False

    actions = []
    backend._open_file = lambda name: actions.append(("open", name))

    def click(resolve, *, button="left", hold_seconds=None):
        backend._cached = None
        clicked = resolve(*backend._snapshot())
        assert hold_seconds is None
        actions.append((button, clicked.name))
        if clicked is extra and button == "right":
            for entry in menu.children:
                entry.visible = True
        elif clicked is action and button == "left":
            for entry in menu.children:
                entry.visible = False
            message.visible = yes.visible = True
        elif clicked is yes and button == "left":
            message.visible = yes.visible = False
            left.children.remove(extra)
            if outcome == "collateral":
                left.children.remove(keep)
            if outcome != "no server response":
                result = "Не удалось удалить файл main.cpp" if outcome == "server error" else "Файл main.cpp успешно удален"
                root.add(node(result, "Text"))
        else:
            pytest.fail("Selected a control outside the exact file context")
        backend._cached = None

    backend._click = click
    assert backend.planned_source_deletions(files) == ["main.cpp"]
    backend._resume_preflight("source", backend.request)
    assert actions == []
    if diagnostic:
        with pytest.raises(AutomationError, match=diagnostic):
            backend.fill_source(files)
        assert backend.notes == []
    else:
        backend.fill_source(files)
        assert list(backend._file_nodes()) == ["Keep.cpp"]
        assert backend.notes == ["Удалён файл «main.cpp»."]
    assert actions == [("open", "Keep.cpp"), ("right", "main.cpp"), ("left", "Удалить"), ("left", "Да")]


def test_fix_source_rechecks_deletion_plan_before_typing():
    backend, *_ = fake_backend()
    backend.fixing = True
    backend.preflight_done = True
    files = (SourceFile("Keep.cpp", "same", 1, "Source Files"),)
    backend.request = replace(backend.request, document=replace(backend.request.document, files=files))
    tree = {"Keep.cpp": None, "Old.cpp": None}
    backend._file_nodes = lambda: tree
    backend._navigate = lambda section: None
    backend._open_file = lambda name: pytest.fail("Opened a file with an obsolete deletion plan")
    backend._click = lambda *args, **kwargs: pytest.fail("Clicked with an obsolete deletion plan")

    backend._resume_preflight("source", backend.request)
    tree["Added.cpp"] = None
    with pytest.raises(AutomationError, match="Список лишних файлов изменился"):
        backend.fill_source(files)
