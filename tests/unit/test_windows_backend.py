"""Offline UIA recognition/input tests. Never attach to a real desktop."""
from dataclasses import replace
import ctypes
from types import SimpleNamespace

import pytest

from avrora_automation.model import Document, SourceFile
from avrora_automation.native_input import NativeInput
from avrora_automation.runtime import AutomationError, ImportRequest, RunControl, RunStopped, TargetWindow, Timings
from avrora_automation.windows_backend import (
    Node, UIANotReady, UIADesktop, WindowsBackend, _DpiContext, algorithm_cells, algorithm_identity,
    algorithm_rows, card_nodes, catalog_entries, catalog_matches, catalog_scope, field_node, grid_edit, grid_rows, only,
    selected_panel, source_creation_order, source_templates, table_container,
    task_matches, validate_transport, source_append_matches, dropdown_option, section_ready, empty_algorithm,
    checkbox_from_pixels, CHECK_GLYPH, selected_labels,
)


def test_dpi_context_falls_back_and_restores_previous_context():
    class SetContext:
        def __init__(self):
            self.calls = []
        def __call__(self, value):
            value = getattr(value, "value", value)
            self.calls.append(value)
            return 0 if len(self.calls) == 1 else 123
    setter = SetContext()
    context = _DpiContext(SimpleNamespace(SetThreadDpiAwarenessContext=setter))
    context.close()
    context.close()
    assert setter.calls == [ctypes.c_void_p(-4).value, ctypes.c_void_p(-3).value, 123]


def test_dpi_context_fails_closed_when_unavailable():
    with pytest.raises(AutomationError, match="DPI-aware"):
        _DpiContext(SimpleNamespace())


class Wrapper:
    def __init__(self, text="", focused=False):
        self.text = text
        self.focused = focused
        self.clicks = 0

    def window_text(self):
        return self.text

    def has_keyboard_focus(self):
        return self.focused

    def set_focus(self):
        self.focused = True

    def restore(self):
        pass

    def click_input(self, **kwargs):
        self.clicks += 1
        self.focused = True


def node(name="", kind="Custom", aid="", value=None):
    return Node(name, kind, aid, value, (10, 10, 200, 100), wrapper=Wrapper(name))


def task_tree(number="3_3"):
    root = node("window", "Window")
    root.rect = (0, 0, 1200, 900)
    panel = root.add(node())
    panel.rect = (100, 0, 1000, 900)
    heading = panel.add(node(f"Задание {number} Пример", "Text"))
    nav = panel.add(node())
    for title in ("Метод решения", "Алгоритм", "Исходный код", "Тестирование"):
        nav.add(node(title, "Text"))
    return root, panel, heading


def add_field(scope, label, value="", ds=500):
    container = scope.add(node(aid=f"prefix.element-DS{ds}"))
    container.add(node(label, "Text"))
    return container.add(node(kind="Edit", aid=f"prefix.element-DS{ds}.DS{ds}", value=value))


def add_card(scope, kind=0, cls="", name="", ds=500):
    card = scope.add(node(aid=f"prefix.DS{ds}-row-2.QObject"))
    combo = card.add(node(aid=f"prefix.element-DS{ds+1}"))
    combo.add(node("Метод/функция", "Text"))
    combo.add(node(("Функция", "Метод", "Конструктор", "Деструктор")[kind], aid=f"prefix.DS{ds+1}_self"))
    if kind:
        add_field(card, "Класс объекта", cls, ds + 2)
        add_field(card, "Модификатор доступа", "public", ds + 3)
    if kind <= 1:
        add_field(card, "Имя", name, ds + 4)
        add_field(card, "Возвращаемое значение", "", ds + 5)
    add_field(card, "Параметры", "", ds + 6)
    add_field(card, "Функционал", "", ds + 7)
    return card


@pytest.mark.parametrize("requested,expected", [("3.3", True), ("3_3", True), ("3.2", False),
    ("3.30", False), ("33", False), ("Пример", False), ("Задание 3_3 Пример", True)])
def test_work_number_matches_only_heading_number(requested, expected):
    assert task_matches("Задание 3_3 Пример", requested) is expected


@pytest.mark.parametrize("heading", ["ПВ_1 Дерево иерархии объектов",
                                     "Задание ПВ_1 Дерево иерархии объектов"])
@pytest.mark.parametrize("requested,expected", [
    ("ПВ_1", True), ("пв_1", True), ("ПВ.1", True), ("ПВ_1 Дерево иерархии объектов", True),
    ("ПВ_1  Дерево  иерархии объектов ", True), ("ПВ_10", False), ("ПВ_2", False),
    ("ПВ", False), ("Дерево иерархии объектов", False), ("", False)])
def test_lettered_work_code_matches_heading(heading, requested, expected):
    assert task_matches(heading, requested) is expected


def test_selected_work_is_scoped_to_open_panel_not_sidebar_or_body_mentions():
    root, panel, heading = task_tree()
    root.add(node("Задание 3_2 Пример", "Text"))
    root.add(node("В условии упомянуто Задание 3_2", "Text"))
    assert selected_panel(root, "3.3") == (panel, heading)
    assert selected_panel(root, "") == (panel, heading)
    with pytest.raises(UIANotReady):
        selected_panel(root, "3.2")


def test_two_open_matching_work_panels_fail_closed():
    root, panel, _ = task_tree()
    other, _, _ = task_tree()
    root.add(other)
    with pytest.raises(AutomationError):
        selected_panel(root, "3.3")
    with pytest.raises(AutomationError):
        selected_panel(root, "")


def test_queue_uses_task_cards_in_the_catalog_scope():
    root = node("window", "Window")
    pane = root.add(node())
    pane.add(node("Мои задания", "Text"))
    pane.add(node("Лабораторные", "Text", "element-tasklist_tab_1"))
    body = pane.add(node())
    card = body.add(node())
    heading = card.add(node("Задание 3_3 Пример", "Text"))
    card.add(node("Теория", "Button"))
    details = card.add(node())
    details.add(node("Программирование", "Text"))
    details.add(node("26.11.2026 10:00", "Text"))
    body.add(node("Задание 3_4", "Text"))
    root.add(node("Задание 3_5", "Text"))
    assert catalog_scope(root) is pane
    assert catalog_entries(pane) == [heading]
    assert catalog_matches(heading.name, "3.3 Пример")
    assert catalog_matches(heading.name, "Пример")
    assert catalog_matches(heading.name, "3.3")
    assert not catalog_matches(heading.name, "3.30 Пример")


def test_renumbered_ds_grid_fields_have_fresh_semantic_keys():
    scope = node()
    table = scope.add(node(aid="prefix.element-DS921"))
    table.add(node("Используемые функции", "Text"))
    edits = []
    for row in (0, 1):
        for key in ("name", "semantics"):
            edits.append(table.add(node(kind="Edit", aid=f"prefix.DS921_edit_{row}_{key}{'1' if row == 0 else ''}", value="")))
    assert table_container(scope, "Используемые функции") is table
    assert grid_rows(table) == [0, 1]
    assert grid_edit(table, 0, "semantics") is edits[1]
    # A rebuild changes DS IDs and wrappers; recognition does not retain either.
    for edit in edits:
        edit.aid = edit.aid.replace("921", "1199")
    assert grid_edit(table, 1, "name") is edits[2]


def test_partially_populated_default_row_is_not_empty():
    scope = node()
    scope.add(node(kind="Edit", aid="x.DS99_edit_0_name", value=""))
    scope.add(node(kind="Edit", aid="x.DS99_edit_0_semantics", value="already here"))
    backend = object.__new__(WindowsBackend)
    with pytest.raises(AutomationError, match="содержит данные"):
        backend._assert_empty_grid(scope, "functions")


def test_unknown_uia_value_is_never_empty():
    scope = node()
    scope.add(node(kind="Edit", aid="x.DS99_edit_0_name", value=None))
    backend = object.__new__(WindowsBackend)
    with pytest.raises(AutomationError, match="пустота не подтверждена"):
        backend._assert_empty_grid(scope, "custom")


@pytest.mark.parametrize("kind,cls,name,expected", [(0,"","g",(0,"","g")),
    (1,"A","f",(1,"A","f")), (2,"A","",(2,"A","A")), (3,"A","",(3,"A","~A"))])
def test_algorithm_auto_card_identity_obeys_visible_kind_fields(kind, cls, name, expected):
    scope = node()
    card = add_card(scope, kind, cls, name, ds=881)
    assert card_nodes(scope, "Метод/функция") == [card]
    assert algorithm_identity(card) == expected


def test_algorithm_branch_omitted_number_cell_preserves_column_mapping():
    card = node()
    table = card.add(node(kind="Table"))
    header = table.add(node(kind="HeaderItem"))
    header.add(node("ПРЕДИКАТ", "DataItem"))
    for values in (("1", "x>0", "x=2", "0", "first"), ("", "", "0", "fallback")):
        row = table.add(node(kind="HeaderItem"))
        for value in values:
            row.add(node(value, "DataItem"))
        row.add(node("▲ ▼ ❌ ＋", "DataItem")).add(node("＋", "Button"))
    rows = algorithm_rows(card)
    assert algorithm_cells(rows[0])["actions"].name == "x=2"
    assert algorithm_cells(rows[1])["next"].name == "0"
    assert algorithm_cells(rows[1])["comment"].name == "fallback"


def test_source_header_first_and_expected_automatic_pair_template():
    files = [SourceFile("A.cpp", "", 1, "Source Files"), SourceFile("A.h", "", 0, "Header Files")]
    assert [f.name for f in source_creation_order(files)] == ["A.h", "A.cpp"]
    assert source_templates("UiProbe.h") == ("#ifndef __UIPROBE__H\n#define __UIPROBE__H\n\n\n\n#endif",)


@pytest.mark.parametrize("extension", [".h", ".hpp", ".cpp"])
def test_new_file_waits_for_automatic_counterpart_and_dialog_close(extension):
    backend, root, panel, _ = fake_backend()
    folder = panel.add(node("Header Files", "Text", "element-editor_area_left.folder"))
    menu = root.add(node("Добавить новый файл", "Text"))
    dialog = root.add(node())
    title = dialog.add(node("Новый файл", "Text"))
    field = dialog.add(node(kind="Edit"))
    add = dialog.add(node("Добавить", "Button"))
    for item in dialog.walk():
        item.visible = False
    files = {}
    backend._file_nodes = lambda: dict(files)
    file = SourceFile("Sensor" + extension, "", 0, "Header Files")
    clicks = []
    waits = []

    def click(resolve, **options):
        target = resolve(*backend._snapshot())
        clicks.append(target)
        if target is menu:
            for item in dialog.walk():
                item.visible = True
        elif target is add:
            files[file.name] = object()
        backend._invalidate()

    def wait(seconds):
        assert backend.allowed_modal == "Новый файл"
        waits.append(seconds)
        if len(waits) == 1:
            files["Sensor.cpp"] = object()
        else:
            for item in dialog.walk():
                item.visible = False
        backend._invalidate()

    def write(resolve, value):
        assert resolve(*backend._snapshot()) is field
        assert value == file.name

    backend._click = click
    backend._write = write
    backend._wait = wait
    backend._new_file(file)
    assert clicks == [folder, menu, add]
    assert len(waits) == 2
    assert backend.created_files == {file.name, "Sensor.cpp"}
    assert backend.allowed_modal is None
    backend._snapshot()


def fake_backend():
    root, panel, heading = task_tree()
    control = RunControl()
    request = ImportRequest(Document({}, (), {}, {}), TargetWindow(123, "Original", 7), "3.3",
                            timings=Timings(character_pause=.01, action_pause=0, timeout=.03, poll_interval=.01))
    desktop = SimpleNamespace(snapshot=lambda handle: root, window=lambda handle: root.wrapper,
                              close=lambda: None, selected_text=lambda node: node.value or "")
    native = SimpleNamespace(foreground=lambda: 123, process=lambda h: (7, r"C:\ARM_Student.exe"),
                             guard_click_point=lambda *args: None)
    native.click = lambda target, x, y, **kwargs: native.guard_click_point(target, x, y)
    native.wheel = lambda *args: None
    backend = WindowsBackend(request, control, lambda p: None, desktop=desktop, native=native)
    backend._snapshot()
    return backend, root, panel, heading


def test_read_only_poll_can_recover_missing_control_without_mutation():
    backend, *_ = fake_backend()
    calls = []
    def read():
        calls.append(1)
        if len(calls) < 3:
            return only([], "перестраиваемое поле")
        return "settled"
    assert backend._poll(read, "перестройка") == "settled"
    assert len(calls) == 3


def test_poll_budget_includes_slow_provider_reads(monkeypatch):
    backend, *_ = fake_backend()
    now = [0.0]
    monkeypatch.setattr(backend.control, "active_time", lambda: now[0])
    calls = []
    def read():
        calls.append(1)
        now[0] += 1.0
        raise UIANotReady("provider still pending")
    with pytest.raises(AutomationError, match="Не подтверждено"):
        backend._poll(read, "проверка")
    assert calls == [1]


def cached_desktop(control=None):
    class Array:
        def __init__(self, values):
            self.values = values
            self.Length = len(values)
        def GetElement(self, index):
            return self.values[index]
    class Element:
        CachedControlType = 1
        CachedName = "Window"
        CachedAutomationId = ""
        CachedBoundingRectangle = SimpleNamespace(left=0, top=0, right=100, bottom=100)
        CachedIsOffscreen = False
        CachedIsEnabled = True
        def GetCachedPropertyValue(self, prop):
            return "value"
        def GetCachedChildren(self):
            return Array(self.children)
    root, edit = Element(), Element()
    edit.CachedControlType = 2
    root.children, edit.children = [edit], []
    calls = []
    def capture(handle, cache):
        calls.append(handle)
        return root
    desktop = object.__new__(UIADesktop)
    desktop.control = control
    desktop.timeout = 1.0
    desktop.client = SimpleNamespace(
        known_control_type_ids={1: "Window", 2: "Edit"}, tree_scope={"subtree": 7}, true_condition=object(),
        UIA_dll=SimpleNamespace(**{f"UIA_{name}PropertyId": index for index, name in enumerate(
            ("ControlType", "Name", "AutomationId", "BoundingRectangle", "IsOffscreen", "IsEnabled", "ValueValue"))}),
    )
    desktop.automation = SimpleNamespace(CreateCacheRequest=lambda: SimpleNamespace(AddProperty=lambda p: None),
                                         ElementFromHandleBuildCache=capture)
    desktop._wrap_cached = lambda element, kind: Wrapper(element.CachedName)
    return desktop, root, calls


def test_snapshot_uses_one_cached_subtree_read():
    desktop, _, calls = cached_desktop()
    snapshot = desktop.snapshot(123)
    assert calls == [123]
    assert snapshot.children[0].kind == "Edit"
    assert snapshot.children[0].value == "value"


def test_snapshot_can_be_stopped_during_tree_walk():
    control = RunControl()
    desktop, root, _ = cached_desktop(control)
    original = root.GetCachedChildren
    def children():
        control.stop()
        return original()
    root.GetCachedChildren = children
    with pytest.raises(RunStopped):
        desktop.snapshot(123)


def test_snapshot_has_a_wall_clock_deadline(monkeypatch):
    desktop, _, _ = cached_desktop()
    times = iter((0.0, 0.0, 2.0))
    monkeypatch.setattr("avrora_automation.windows_backend.monotonic", lambda: next(times))
    with pytest.raises(AutomationError, match="Превышено время чтения"):
        desktop.snapshot(123)


def test_source_editor_is_scoped_by_ancestor_not_its_own_automation_id():
    root, panel, _ = task_tree()
    panel.add(node(kind="Edit", aid="chat-input"))
    area = panel.add(node(aid="root.element-editor_area_right"))
    editor = area.add(node(kind="Edit", aid="", value="int main() {}"))
    assert WindowsBackend._editor(root, panel) is editor


def test_open_file_waits_for_visible_tab_body_without_repeating_file_click():
    backend, root, panel, _ = fake_backend()
    area = panel.add(node(aid="root.element-editor_area_right"))
    editor = area.add(node(kind="Edit", aid="root.element-editor_area_right.textarea"))
    area.visible = False
    observations = []
    clicks = []

    def snapshot():
        observations.append(1)
        if len(observations) >= 3:
            area.visible = True
        return root, panel

    backend._snapshot = snapshot
    backend._click = lambda resolve: clicks.append(1)
    backend._open_file("main.cpp")
    assert len(observations) == 3
    assert clicks == [1]


def test_source_focus_activates_tab_body_not_hidden_codemirror_input():
    backend, root, panel, _ = fake_backend()
    area = panel.add(node(aid="root.element-editor_area_right"))
    surface = area.add(node(aid="root.element-tabs_code"))
    editor = surface.add(node(kind="Edit", aid=""))
    editor.visible = False
    clicked = []

    def click(resolve, **kwargs):
        clicked.append(resolve(root, panel))
        editor.wrapper.focused = True

    backend._click = click
    assert backend._focus(backend._editor) is editor
    assert clicked == [surface]


def test_hidden_source_editor_cannot_be_replaced_by_visible_chat_field():
    root, panel, _ = task_tree()
    area = panel.add(node(aid="root.element-editor_area_right"))
    hidden = area.add(node(kind="Edit"))
    hidden.visible = False
    panel.add(node(kind="Edit", aid="chat-input"))
    with pytest.raises(UIANotReady):
        WindowsBackend._editor(root, panel)


def test_ambiguous_read_is_not_retried_as_transient_missing():
    backend, *_ = fake_backend()
    calls = []
    def read():
        calls.append(1)
        return only([node(), node()], "duplicate")
    with pytest.raises(AutomationError, match="найдено 2"):
        backend._poll(read, "duplicate")
    assert len(calls) == 1


def test_reveal_waits_for_rebuilt_card_without_repeating_input():
    backend, _, panel, _ = fake_backend()
    target = panel.add(node(kind="Edit", value="main"))
    target.rect = (110, 10, 200, 100)
    reads = []
    def resolve(root, panel):
        reads.append(1)
        if len(reads) < 3:
            raise UIANotReady("карточка переименовывается")
        return target
    assert backend._reveal(resolve) is target
    assert len(reads) == 3
    assert target.wrapper.clicks == 0


def test_dropdown_selects_open_popup_not_same_label_in_another_card():
    root = node()
    root.add(node("Конструктор", "Text", "other-card.kind"))
    option = root.add(node("Конструктор", "Text", "window.DSitems.element-DS123.option"))
    assert dropdown_option(root, "Конструктор") is option


def test_already_selected_access_does_not_open_or_reclick_dropdown():
    backend, root, panel, _ = fake_backend()
    selector = panel.add(node())
    selector.add(node("Закрытое", "Text"))
    backend._click = lambda *args, **kwargs: pytest.fail("unchanged access must not open popup")
    backend._choose(lambda root, panel: selector, "Закрытое")


def test_unknown_click_outcome_is_never_blindly_repeated():
    backend, _, panel, _ = fake_backend()
    button = panel.add(node("Добавить", "Button"))
    calls = []
    def fail(*args, **kwargs):
        calls.append((args, kwargs))
        raise OSError("unknown")
    backend.native.click = fail
    backend._reveal = lambda resolve, **kw: button
    with pytest.raises(AutomationError, match="повтор запрещён"):
        backend._click(lambda root, panel: button)
    assert len(calls) == 1


@pytest.mark.parametrize("hold_seconds", [None, 1.5])
def test_click_uses_exact_rect_from_fresh_observation(hold_seconds):
    backend, _, panel, _ = fake_backend()
    target = panel.add(node("Метод решения", "Text"))
    target.rect = (110, 20, 230, 60)
    clicks = []
    target.wrapper.click_input = lambda **kwargs: pytest.fail("pywinauto must not move the pointer again")
    backend.native.click = lambda *args, **kwargs: clicks.append((args, kwargs))
    backend._click(lambda root, panel: target, hold_seconds=hold_seconds)
    expected_options = {"button": "left", "double": False}
    if hold_seconds is not None:
        expected_options["hold_seconds"] = hold_seconds
    assert clicks == [((123, 170, 40), expected_options)]


@pytest.mark.parametrize("hit,roots,allowed", [
    (10, {10: (123, 123), 123: (123, 123)}, True),
    (20, {20: (20, 123), 123: (123, 123)}, True),
    (30, {30: (30, 30), 123: (123, 123)}, False),
    (0, {123: (123, 123)}, False),
])
def test_physical_click_guard_handles_monitors_and_window_ownership(hit, roots, allowed):
    points = []
    native = NativeInput.__new__(NativeInput)
    native.user32 = SimpleNamespace(
        WindowFromPhysicalPoint=lambda p: points.append((p.x, p.y)) or hit,
        GetAncestor=lambda h, mode: roots[h][mode - 2],
    )
    if allowed:
        native.guard_click_point(123, -2400, -100)
    else:
        with pytest.raises(AutomationError, match=r"\(-2400, -100\)"):
            native.guard_click_point(123, -2400, -100)
    assert points == [(-2400, -100)]


def test_click_stops_before_input_when_physical_point_is_blocked():
    backend, _, panel, _ = fake_backend()
    target = panel.add(node("Метод решения", "Text"))
    target.rect = (110, 20, 230, 60)
    def reject(*args):
        raise AutomationError("Точка вне окна")
    backend.native.guard_click_point = reject
    with pytest.raises(AutomationError, match="Точка вне окна"):
        backend._click(lambda root, panel: target)
    assert target.wrapper.clicks == 0


def test_navigation_inspection_only_activates_and_navigates_selected_sections():
    backend, *_ = fake_backend()
    calls = []
    backend._activate_target = lambda request: calls.append("activate")
    backend._navigate = calls.append
    backend.preflight = lambda request: pytest.fail("inspection must not validate emptiness or edit source")
    backend.save = lambda: pytest.fail("inspection must not save")
    backend.inspect_navigation(backend.request)
    assert calls == ["activate", *backend.request.sections]


def test_initial_work_detection_waits_for_provider_refresh_without_clicking():
    backend, *_ = fake_backend()
    snapshot = backend._snapshot
    calls = []
    def rebuilding():
        calls.append(1)
        if len(calls) == 1:
            raise UIANotReady("Не найдена открытая выбранная работа.")
        return snapshot()
    backend._snapshot = rebuilding
    backend.native.click = lambda *args, **kwargs: pytest.fail("observation must not click")
    backend._activate_target(backend.request)
    assert len(calls) == 2


def test_hidden_section_markers_cannot_verify_navigation_from_statement():
    panel = node()
    method = panel.add(node("Используемые объекты", "Text"))
    method.visible = False
    panel.add(node("Постановка задачи", "Text"))
    assert not section_ready(panel, "method")
    method.visible = True
    assert section_ready(panel, "method")


def test_source_navigation_uses_real_file_tree_instead_of_project_caption():
    panel = node()
    panel.add(node("Header Files", "Text"))
    panel.add(node("Source Files", "Text"))
    assert section_ready(panel, "source")


@pytest.mark.parametrize("has_rows", [False, True])
def test_testing_navigation_uses_its_table_when_add_test_is_outside_task_panel(has_rows):
    root = node()
    root.add(node("Добавить тест", "Text"))  # top menu, outside the task
    panel = root.add(node())
    table = panel.add(node(kind="Table"))
    table.add(node("#", "HeaderItem"))
    table.add(node("СТАТУС", "HeaderItem"))
    table.add(node("КОММЕНТАРИЙ", "HeaderItem"))
    table.add(node("1 н/д Test" if has_rows else "Нет данных для вывода", "DataItem"))
    assert section_ready(panel, "tests")
    table.visible = False
    for child in table.children:
        child.visible = False
    assert not section_ready(panel, "tests")


def test_testing_navigation_is_not_proved_by_unrelated_empty_table_or_add_menu():
    panel = node()
    panel.add(node("Добавить тест", "Text"))
    unrelated = panel.add(node(kind="Table"))
    unrelated.add(node("Нет данных для вывода", "DataItem"))
    assert not section_ready(panel, "tests")


def test_guard_stops_on_manual_work_or_focus_change():
    backend, _, panel, heading = fake_backend()
    heading.wrapper.text = "Задание 3_2 Другая"
    with pytest.raises(AutomationError, match="работа изменилась"):
        backend._guard()
    heading.wrapper.text = backend.expected_heading
    backend.focus = node(kind="Edit")
    with pytest.raises(AutomationError, match="потерял фокус"):
        backend._guard()


def test_resume_revalidates_work_and_restores_editor_focus():
    backend, root, _, _ = fake_backend()
    editor = node(kind="Edit")
    backend.focus = editor
    backend.control.pause()
    backend.control.resume()
    backend._guard()
    assert editor.wrapper.focused
    assert root.wrapper.focused
    assert backend.resume_revision == backend.control.resume_revision


def test_empty_write_deletes_selected_old_value_before_blur():
    backend, *_ = fake_backend()
    editor = node(kind="Edit", value="old")
    actions = []
    backend._focus = lambda resolve, **kw: setattr(backend, "focus", editor)
    def key(*keys):
        actions.append(keys)
        if keys == ("DELETE",):
            editor.value = ""
    backend.native.key = key
    backend.native.text = lambda text: actions.append(("text", text))
    backend._write(lambda root, panel: editor, "")
    assert actions == [("CTRL", "A"), ("DELETE",), ("text", ""), ("TAB",)]


def test_preflight_is_required_before_any_fill():
    backend, *_ = fake_backend()
    for action, value in ((backend.fill_method, {}), (backend.fill_algorithms, ()),
                          (backend.fill_source, ()), (backend.fill_tests, ())):
        with pytest.raises(AutomationError, match="до полной проверки"):
            action(value)


def test_generic_legacy_state_and_checkmark_glyph_do_not_prove_checkbox_off():
    backend, *_ = fake_backend()
    checkbox = node("")
    checkbox.wrapper.iface_legacy_iaccessible = SimpleNamespace(CurrentRole=0xA, CurrentState=0)
    with pytest.raises(AutomationError, match="достоверное состояние"):
        backend._toggle_state(checkbox)


@pytest.mark.parametrize("state,expected", [(0, 0), (0x10, 1)])
def test_real_legacy_checkbutton_state_can_be_read_without_toggling(state, expected):
    backend, *_ = fake_backend()
    checkbox = node("")
    checkbox.wrapper.iface_legacy_iaccessible = SimpleNamespace(CurrentRole=0x2C, CurrentState=state)
    assert backend._toggle_state(checkbox) == expected
    assert checkbox.wrapper.clicks == 0


def test_mixed_legacy_checkbox_is_not_interpreted_as_off():
    backend, *_ = fake_backend()
    checkbox = node()
    checkbox.wrapper.iface_legacy_iaccessible = SimpleNamespace(CurrentRole=0x2C, CurrentState=0x20)
    with pytest.raises(AutomationError):
        backend._toggle_state(checkbox)


def test_source_preflight_does_not_depend_on_unreadable_custom_preference():
    backend, *_ = fake_backend()
    backend.request = replace(backend.request, sections=("source",))
    visited = []
    backend._navigate = lambda section: visited.append(section)
    backend._file_nodes = lambda: {}
    backend._autoclose = lambda: pytest.fail("source input must not read/change preference")
    backend.preflight(backend.request)
    assert visited == ["source"]
    assert backend.preflight_done


def test_header_without_requested_auto_cpp_is_rejected_during_preflight():
    backend, *_ = fake_backend()
    backend.request = replace(backend.request, sections=("source",), document=Document({}, (), {}, {},
                              files=(SourceFile("A.h", "", 0, "Header Files"),)))
    backend._navigate = lambda section: None
    backend._file_nodes = lambda: pytest.fail("unsafe prerequisite not checked early")
    with pytest.raises(AutomationError, match="cpp, отсутствующий"):
        backend.preflight(backend.request)
    assert not backend.preflight_done


def test_algorithm_final_check_rejects_collapsed_spaces_in_string_literal():
    backend, *_ = fake_backend()
    card = node()
    table = card.add(node(kind="Table"))
    header = table.add(node(kind="HeaderItem"))
    header.add(node("ПРЕДИКАТ", "DataItem"))
    row = table.add(node(kind="HeaderItem"))
    for value in ("1", "", 's="a b";', "0", ""):
        row.add(node(value, "DataItem"))
    row.add(node("buttons", "DataItem")).add(node("＋", "Button"))
    backend._write = lambda *args, **kwargs: None
    backend._read_selected = lambda *args, **kwargs: 's="a b";'
    backend.native.key = lambda *keys: None
    expected = {"id": 0, "no": 1, "predicate": "", "actions": 's="a  b";', "next": "0", "comment": ""}
    with pytest.raises(AutomationError, match="точная сверка"):
        backend._fill_steps(lambda: card, [expected])


def test_reveal_accepts_global_menu_outside_central_task_panel():
    backend, root, panel, _ = fake_backend()
    menu = root.add(node("Опции", "Text"))
    menu.rect = (5, 5, 60, 30)
    assert backend._reveal(lambda root, panel: menu) is menu


def test_unexpected_confirmation_dialog_blocks_input_even_if_work_unchanged():
    backend, root, *_ = fake_backend()
    root.add(node("Да", "Button", "window.DSitems.element-DS890.DS890.QObject"))
    # A click always rereads the window, even when a cached view exists.
    with pytest.raises(AutomationError, match="запрос подтверждения"):
        backend._click(lambda root, panel: panel)


def test_snapshot_is_reused_until_input_or_wait():
    backend, *_ = fake_backend()
    calls = []
    real = backend.desktop.snapshot
    backend.desktop.snapshot = lambda handle: calls.append(handle) or real(handle)
    backend._invalidate()
    first = backend._snapshot()
    assert backend._snapshot() is not None and len(calls) == 1
    backend._wait(0)
    backend._snapshot()
    assert len(calls) == 2
    backend.native.wheel(123, 1, 1, -1)
    backend._snapshot()
    assert len(calls) == 3 and first


def test_wheel_retries_from_other_points_of_the_pane():
    from avrora_automation.windows_backend import wheel_point
    clip = (100, 200, 900, 800)
    points = [wheel_point(clip, n) for n in range(5)]
    assert points[0] == (500, 500) and len(set(points)) == 5
    assert all(100 < x < 900 and 200 < y < 800 for x, y in points)


def test_transport_rejects_method_multiline_before_touching_window():
    backend, *_ = fake_backend()
    backend.request = replace(backend.request, sections=("method",),
                              document=Document({"description": "first\nsecond"}, (), {}, {}))
    backend.native.process = lambda handle: pytest.fail("must validate before desktop access")
    with pytest.raises(AutomationError, match="однострочном"):
        backend.preflight(backend.request)


def test_source_crlf_and_tabs_are_supported_without_mutating_input_document():
    backend, *_ = fake_backend()
    source = SourceFile("main.cpp", "int main() {\r\n\treturn 0;\r\n}\r\n", 1, "Source Files")
    request = replace(backend.request, sections=("source",), document=Document({}, (), {}, {}, files=(source,)))
    validate_transport(request)
    assert request.document.files[0].content == source.content


def test_optional_test_comment_with_tab_fails_before_any_partial_test():
    from avrora_automation.model import TestCase
    backend, *_ = fake_backend()
    request = replace(backend.request, sections=("tests",), document=Document({}, (), {}, {},
                          tests=(TestCase("", "0\n", "comment\ttab"),)))
    with pytest.raises(AutomationError, match="управляющий символ"):
        validate_transport(request)


class FakeCodeMirror:
    """Editor-side effects from the researched addon, independent of driver.

    Models autoindent and the following-character condition which caused the
    live source probes to add extra brackets/newlines. This does not claim to
    simulate C++ electric indentation; production TextPattern checks remain.
    """
    def __init__(self, autoclose):
        self.value = "old template"
        self.cursor = len(self.value)
        self.selection = None
        self.autoclose = autoclose
        self.pair_count = 0
        self.enter_count = 0

    def replace(self, text):
        if self.selection is not None:
            start, end = self.selection
            self.value = self.value[:start] + self.value[end:]
            self.cursor = start
            self.selection = None
        self.value = self.value[:self.cursor] + text + self.value[self.cursor:]
        self.cursor += len(text)

    def key(self, *keys):
        if keys == ("CTRL", "A"):
            self.selection = (0, len(self.value))
        elif keys == ("CTRL", "END"):
            self.cursor = len(self.value)
            self.selection = None
        elif keys == ("DELETE",):
            if self.selection is not None:
                self.replace("")
            else:
                self.value = self.value[:self.cursor] + self.value[self.cursor + 1:]
        elif keys == ("HOME",):
            self.cursor = self.value.rfind("\n", 0, self.cursor) + 1
            self.selection = None
        elif keys == ("LEFT",):
            self.cursor = max(0, self.cursor - 1)
            self.selection = None
        elif keys == ("SHIFT", "END"):
            end = self.value.find("\n", self.cursor)
            self.selection = (self.cursor, len(self.value) if end == -1 else end)
        elif keys == ("ENTER",):
            self.enter_count += 1
            before, after = self.value[:self.cursor], self.value[self.cursor:]
            if self.autoclose and before.endswith("{") and after.startswith("}"):
                self.replace("\n\t\n")
                self.cursor -= 1
            else:
                self.replace("\n\t" if before.endswith("{") else "\n")
        elif keys == ("TAB",):
            self.replace("\t")
        else:
            pytest.fail(f"Unexpected keyboard shortcut: {keys}")

    def source_text(self, value):
        from avrora_automation._helper.avrora_helper import plan_keys
        for kind, data in plan_keys(value):
            if kind == "key":
                self.key(*(part.upper() for part in data))
            else:
                self.text(data, tabs=True)

    def text(self, value, *, tabs=False):
        for ch in value:
            if ch == "\t":
                assert tabs
                self.key("TAB")
                continue
            next_char = self.value[self.cursor:self.cursor + 1]
            pair = {"(": ")", "[": "]", "{": "}", '"': '"', "'": "'"}.get(ch)
            if self.autoclose and ch in ")]}'\"" and next_char == ch:
                self.cursor += 1
            elif self.autoclose and pair and (not next_char or
                    (not (next_char.isalnum() or next_char == "_") if ch in "'\"" else next_char.isspace() or next_char in ")]}'\"")):
                self.replace(ch + pair)
                self.cursor -= 1
                self.pair_count += 1
            else:
                self.replace(ch)


@pytest.mark.parametrize("autoclose", [False, True])
def test_source_sentinel_keeps_pairs_tabs_blank_lines_and_quotes_exact(autoclose):
    backend, *_ = fake_backend()
    editor = FakeCodeMirror(autoclose)
    backend.native = editor
    expected = '#include "A.h"\nclass A {\npublic:\n\tA() {}\n    int a[2] = {1, 2};\n\n\tchar q = \'"\';\n};\n'
    backend._type_source(expected)
    assert editor.value == "old template\n" + expected
    assert editor.pair_count == 0
    assert editor.enter_count == expected.count("\n") + 1


def test_source_append_to_empty_file_does_not_add_a_leading_line():
    backend, *_ = fake_backend()
    editor = FakeCodeMirror(True)
    editor.value, editor.cursor = "", 0
    backend.native = editor
    backend._type_source("int main() {}\n", separate=False)
    assert editor.value == "int main() {}\n"


@pytest.mark.parametrize("before,content,actual,expected", [
    ("scaffold", "code\n", "scaffold\ncode\n", True),
    ("scaffold", "code\n", "scaffold\n\ncode\n", True),
    ("scaffold", "code", "code", False),
    ("scaffold", 'print("a  b")', 'scaffold\nprint("a b")', False),
    ("scaffold", "code", "scaffoldcode", False),
    ("", "code", "code", True),
])
def test_source_append_verifies_old_text_and_exact_new_code(before, content, actual, expected):
    assert source_append_matches(before, content, actual) is expected


def test_fake_editor_reproduces_pairing_and_enter_explosion_without_sentinel():
    editor = FakeCodeMirror(True)
    editor.value, editor.cursor = "", 0
    editor.text("{")
    assert editor.value == "{}"
    editor.key("ENTER")
    assert editor.value == "{\n\t\n}"


class _AlgoCard:
    def __init__(self, kind=1, cls="", name=""):
        self.kind, self.cls, self.name = kind, cls, name
        self.aid = f"algorithm-{id(self)}"


def _algorithm_backend(monkeypatch, cards):
    import avrora_automation.windows_backend as wb
    backend, *_ = fake_backend()
    backend.preflight_done = True
    monkeypatch.setattr(wb, "algorithm_identity",
                        lambda c: (c.kind, c.cls if c.kind else "", c.name if c.kind <= 1 else ("~" if c.kind == 3 else "") + c.cls))
    labels = {v: k for k, v in wb.KIND_LABELS.items()}
    log = SimpleNamespace(chosen=[], clicks=0, writes=[])
    backend._navigate = lambda section: None
    backend._cards = lambda label: list(cards)
    backend._poll = lambda fn, description: fn()
    backend._reveal = lambda resolve, **kwargs: None
    def click(resolve, **kwargs):
        log.clicks += 1
        cards.append(_AlgoCard())          # the original adds a «Метод» card
    backend._click = click
    def choose(resolve, label):
        log.chosen.append(label)
        cards[-1].kind = labels[label]
    backend._choose = choose
    def write(resolve, text, **kwargs):
        log.writes.append(text)
        if text == "main":
            cards[-1].name = text
    backend._write = write
    backend._fill_text = lambda resolve, text, **kwargs: write(resolve, text)
    backend._fill_steps = lambda card, rows: None
    return backend, log


MAIN = {"kind": "0", "class": "", "access": "", "name": "main", "params": "", "ret": "int",
        "func": "Точка входа программы", "algo": []}


def test_new_function_card_switches_the_default_method_kind(monkeypatch):
    cards = []
    backend, log = _algorithm_backend(monkeypatch, cards)
    backend.fill_algorithms((MAIN,))
    assert log.clicks == 1
    assert log.chosen == ["Функция"]
    assert (cards[0].kind, cards[0].name) == (0, "main")


def test_existing_empty_method_card_is_reused_not_duplicated(monkeypatch):
    cards = [_AlgoCard(kind=1)]
    backend, log = _algorithm_backend(monkeypatch, cards)
    backend.fill_algorithms((MAIN,))
    assert log.clicks == 0 and len(cards) == 1
    assert log.chosen == ["Функция"]


@pytest.mark.parametrize("draft_needs_scroll", [False, True])
def test_new_draft_is_confirmed_when_the_visible_card_count_stays_the_same(monkeypatch, draft_needs_scroll):
    old = _AlgoCard(0, "", "existing")
    cards = [old]
    backend, log = _algorithm_backend(monkeypatch, cards)
    new = _AlgoCard()
    reveals = []

    def reveal(resolve, **kwargs):
        reveals.append(resolve)
        if log.clicks:
            cards[:] = [new]

    def click(resolve, **kwargs):
        log.clicks += 1
        if not draft_needs_scroll:
            cards[:] = [new]

    backend._reveal = reveal
    backend._click = click
    assert backend._add_algorithm_card() is new
    assert log.clicks == 1
    assert len(reveals) == (2 if draft_needs_scroll else 1)


@pytest.mark.parametrize("identity,expected", [
    ((0, "", ""), True), ((1, "", ""), True), ((3, "", "~"), True),
    ((0, "", "main"), False), ((2, "A", "A"), False), ((1, "", "main"), False),
])
def test_empty_algorithm_card_does_not_depend_on_default_kind(identity, expected):
    assert empty_algorithm(identity) is expected


WHITE, GREY, BORDER, BLUE = (255, 255, 255), (171, 171, 171), (186, 186, 186), (28, 127, 232)


@pytest.mark.parametrize("pixels,expected", [
    ([WHITE] * 122 + [BORDER] * 60, 0),            # unchecked (measured)
    ([GREY] * 122 + [BORDER] * 60, 0),             # unchecked, hover
    ([BLUE] * 150 + [WHITE] * 32, 1),              # checked with white mark
    ([(25, 25, 25)] * 182, None),                  # another window on top
    ([BLUE] * 60 + [WHITE] * 122, None),           # mid-repaint: never guessed
    ([], None),
])
def test_checkbox_state_from_glyph_pixels(pixels, expected):
    assert checkbox_from_pixels(pixels) == expected


def _glyph_checkbox(glyph_visible=True, glyph_rect=(643, 829, 657, 842)):
    box = node("")
    box.rect = (522, 827, 797, 850)
    box.wrapper.iface_legacy_iaccessible = SimpleNamespace(CurrentRole=0xA, CurrentState=0)
    glyph = box.add(node(CHECK_GLYPH, "Text"))
    glyph.rect, glyph.visible = glyph_rect, glyph_visible
    return box


@pytest.mark.parametrize("pixels,expected", [([BLUE] * 182, 1), ([WHITE] * 182, 0)])
def test_dsui_checkbox_is_read_by_glyph_colour(pixels, expected):
    backend, *_ = fake_backend()
    reads = []
    backend.native.pixels = lambda rect: reads.append(rect) or pixels
    assert backend._toggle_state(_glyph_checkbox()) == expected
    assert reads == [(643, 829, 657, 842)]


def test_glyph_colour_is_not_trusted_when_aurora_is_not_in_front():
    backend, *_ = fake_backend()
    backend.native.pixels = lambda rect: [WHITE] * 182
    backend.native.foreground = lambda: 999
    with pytest.raises(AutomationError, match="не распознано"):
        backend._toggle_state(_glyph_checkbox())


def test_unreadable_glyph_colour_stops_instead_of_guessing():
    backend, *_ = fake_backend()
    backend.native.pixels = lambda rect: [(25, 25, 25)] * 182
    with pytest.raises(AutomationError, match="не распознано"):
        backend._toggle_state(_glyph_checkbox())


# Real ids from the live tree (2026-11-16): a base row showing «Открытое» and
# the opened access list of the field row in the same class card.
BASE_SELECTED = "x.DS472_row_0.QObject.element-DS472_edit_0_mod.QObject.DS472_edit_0_mod_self.DS472_edit_0_mod_text.QObject"
FIELD_COMBO = "x.DS484_row_0.QObject.element-DS484_edit_0_mod1"
FIELD_ITEM = FIELD_COMBO + ".QObject.DS484_edit_0_mod1.element-DS{n}.DS{n}_item.QObject"


def _field_combo(root, selected="Закрытое"):
    combo = root.add(node(aid=FIELD_COMBO))
    combo.rect = (110, 300, 400, 323)
    combo.add(node(selected, "Text", FIELD_COMBO + ".QObject.DS484_edit_0_mod1_self.DS484_edit_0_mod1_text.QObject"))
    items = {label: combo.add(node(label, "Text", FIELD_ITEM.format(n=527 + i)))
             for i, label in enumerate(("Закрытое", "Защищенное", "Открытое"))}
    return combo, items


def test_open_list_item_wins_over_same_selected_value_elsewhere():
    root = node()
    root.add(node("Открытое", "Text", BASE_SELECTED))
    combo, items = _field_combo(root)
    assert dropdown_option(root, "Открытое", combo) is items["Открытое"]


def test_only_this_combos_items_when_two_lists_are_open():
    root = node()
    other = root.add(node(aid="x.DS700_row_0.QObject.element-DS700_edit_0_mod"))
    other.add(node("Открытое", "Text", "x.element-DS700_edit_0_mod.QObject.DS700_edit_0_mod.element-DS701.DS701_item.QObject"))
    combo, items = _field_combo(root)
    assert dropdown_option(root, "Открытое", combo) is items["Открытое"]


def test_selected_value_text_is_never_clicked_as_an_option():
    root = node()
    root.add(node("Открытое", "Text", BASE_SELECTED))
    with pytest.raises(UIANotReady, match="ещё не появился"):
        dropdown_option(root, "Открытое")


def test_selected_value_ignores_entries_of_the_open_list():
    root = node()
    combo, _ = _field_combo(root, selected="Закрытое")
    labels = {"Закрытое", "Защищенное", "Открытое"}
    assert selected_labels(combo, labels) == {"Закрытое"}


def test_choose_verifies_selected_value_not_open_list_text():
    backend, root, panel, _ = fake_backend()
    combo, items = _field_combo(panel, selected="Закрытое")
    clicks = []
    backend._click = lambda resolve, **kw: clicks.append(resolve(root, panel))
    backend.request = replace(backend.request, timings=Timings(character_pause=.01, action_pause=0, timeout=.03, poll_interval=.01))
    with pytest.raises(AutomationError, match="выбранный вариант"):
        backend._choose(lambda root, panel: combo, "Открытое")  # value never changes
    assert clicks == [combo, items["Открытое"]]


def test_glyph_reported_invisible_by_uia_is_still_read_inside_a_visible_cell():
    # Live 2026-11-16: the glyph Text had visible=False while on screen.
    backend, *_ = fake_backend()
    backend.native.pixels = lambda rect: [WHITE] * 182
    assert backend._toggle_state(_glyph_checkbox(glyph_visible=False)) == 0


def test_glyph_outside_its_cell_is_not_trusted():
    backend, *_ = fake_backend()
    backend.native.pixels = lambda rect: pytest.fail("stale geometry must not be sampled")
    with pytest.raises(AutomationError, match="галочек в ячейке 0"):
        backend._toggle_state(_glyph_checkbox(glyph_rect=(643, 229, 657, 242)))


def test_unrecognised_colours_are_reported_in_the_error():
    backend, *_ = fake_backend()
    backend.native.pixels = lambda rect: [(0, 0, 0)] * 182
    with pytest.raises(AutomationError, match=r"цвета \[\(\(0, 0, 0\), 182\)\]"):
        backend._toggle_state(_glyph_checkbox())


def test_on_screen_row_flagged_offscreen_is_not_scrolled_at_page_end():
    # Live 2026-11-16: new base row in the last card, briefly offscreen=True.
    backend, _, panel, _ = fake_backend()
    target = panel.add(node(kind="Custom"))
    target.rect, target.visible = (110, 10, 200, 40), False
    backend.native.wheel = lambda *args: pytest.fail("an on-screen element must not trigger scrolling")
    assert backend._reveal(lambda root, panel: target) is target


def test_stale_offscreen_flag_is_reobserved_before_trusting_geometry():
    backend, _, panel, _ = fake_backend()
    target = panel.add(node(kind="Custom"))
    target.rect, target.visible = (110, 10, 200, 40), False
    reads = []
    def resolve(root, panel):
        reads.append(1)
        if len(reads) == 2:
            target.visible = True
        return target
    assert backend._reveal(resolve) is target
    assert len(reads) == 2


def test_element_outside_view_is_still_scrolled_to():
    backend, _, panel, _ = fake_backend()
    target = panel.add(node(kind="Custom"))
    target.rect = (110, 5000, 200, 5030)
    wheels = []
    def wheel(handle, x, y, distance):
        wheels.append(distance)
        target.rect = (110, 10, 200, 40)
    backend.native.wheel = wheel
    assert backend._reveal(lambda root, panel: target) is target
    assert wheels == [-8]  # far target: more notches per observation



def test_combo_near_window_bottom_is_scrolled_up_for_its_list_before_opening():
    # Live 2026-11-17: list entries below the window edge were offscreen.
    backend, root, panel, _ = fake_backend()
    combo, items = _field_combo(panel)
    combo.rect = (110, 850, 400, 873)          # panel bottom is 900
    actions = []
    def wheel(handle, x, y, distance):
        actions.append(("wheel", distance))
        combo.rect = (110, 650, 400, 673)
    backend.native.wheel = wheel
    backend._click = lambda resolve, **kw: actions.append(("click", resolve(root, panel)))
    with pytest.raises(AutomationError, match="выбранный вариант"):
        backend._choose(lambda root, panel: combo, "Открытое")
    assert actions[0] == ("wheel", -2) and actions[1] == ("click", combo)


def test_page_end_without_room_still_opens_a_visible_combo():
    backend, root, panel, _ = fake_backend()
    combo, items = _field_combo(panel)
    combo.rect = (110, 850, 400, 873)
    wheels = []
    backend.native.wheel = lambda *a: wheels.append(a)   # page cannot move
    assert backend._reveal(lambda root, panel: combo, room_below=130) is combo
    assert len(wheels) == 1


def test_own_entry_below_the_edge_is_still_found():
    root = node()
    combo, items = _field_combo(root)
    for item in items.values():
        item.visible = False
    assert dropdown_option(root, "Защищенное", combo) is items["Защищенное"]


def test_checkbox_under_pinned_pane_top_is_scrolled_down_before_reading():
    # Live 2026-11-17: box at y=181 (pane top 178) was covered by the header.
    backend, root, panel, _ = fake_backend()
    box = panel.add(node(kind="Custom"))
    box.rect = (110, 3, 400, 26)
    wheels = []
    def wheel(handle, x, y, distance):
        wheels.append(distance)
        box.rect = (110, 203, 400, 226)
    backend.native.wheel = wheel
    assert backend._reveal(lambda root, panel: box, room_above=60, room_below=60) is box
    assert wheels == [2]


def test_source_uses_the_complete_helper_plan_in_one_call():
    backend, *_ = fake_backend()
    sent = []
    backend.native.key = lambda *k: sent.append(k)
    backend.native.source_text = lambda text: sent.append(text)
    backend._type_source("int a;\nf(a);", separate=False)
    assert sent == [("CTRL", "END"), "int a;\nf(a);"]


def test_algorithm_section_recognised_mid_long_card():
    panel = node("panel", "Custom")
    buttons = panel.add(node("▲ ▼ ❌ ＋", "DataItem"))
    buttons.add(node("❌", "Button"))
    buttons.add(node("＋", "Button"))
    assert section_ready(panel, "algorithm")
    assert not section_ready(panel, "method")


def test_folded_algorithm_cards_are_detected_and_stop_navigation():
    from avrora_automation.windows_backend import collapsed_algorithm_cards
    panel = node("panel", "Custom")
    panel.add(node("Метод решения", "Text"))
    panel.add(node("Метод cl_base::set_object_name()", "Text"))
    panel.add(node("Конструктор cl_application::cl_application(cl_base* p)", "Text"))
    panel.add(node("Новый алгоритм", "Text"))
    assert [n.name for n in collapsed_algorithm_cards(panel)] == [
        "Метод cl_base::set_object_name()", "Конструктор cl_application::cl_application(cl_base* p)", "Новый алгоритм"]
    assert section_ready(panel, "algorithm")


def test_expanded_card_title_is_not_counted_as_folded():
    from avrora_automation.windows_backend import collapsed_algorithm_cards
    panel = node("panel", "Custom")
    panel.add(node("Метод cl_base::f()", "Text", "x.element-DS839.DS839.element-DS840.QObject"))
    panel.add(node("Конструктор cl_base::cl_base()", "Text", "y.element-DS1558.DS1558.element-DS1559.QObject"))
    panel.add(node("Метод/функция", "Text", "y.DS1559.QObject.element-DS1562.element-DS1563.QObject"))
    panel.add(node("Метод/функция", "Text", "z.DS8400.QObject.element-DS9.QObject"))  # DS8400 is not DS840
    assert [n.name for n in collapsed_algorithm_cards(panel)] == ["Метод cl_base::f()"]


def test_expand_clicks_only_folded_titles_one_by_one():
    backend, root, panel, _ = fake_backend()
    titles = [panel.add(node(f"Метод A::f{i}()", "Text", f"t{i}")) for i in range(3)]
    for i, title in enumerate(titles):
        title.rect = (110, 20 + 40 * i, 300, 50 + 40 * i)
    clicked = []
    def click(target, x, y, **kwargs):
        hit = next(t for t in titles if t.rect[1] <= y <= t.rect[3])
        clicked.append(hit.name)
        hit.aid = f"z.element-DS{len(clicked)}.QObject"
        panel.add(node("Метод/функция", "Text", f"z.DS{len(clicked)}.QObject.element-DS99.QObject"))
        return (x, y)
    backend.native.click = click
    backend._expand_algorithm_cards()
    assert clicked == ["Метод A::f0()", "Метод A::f1()", "Метод A::f2()"]


def test_main_found_after_scroll_does_not_create_new_card(monkeypatch):
    cards = []
    b, log = _algorithm_backend(monkeypatch, cards)
    b.fixing = True
    b._reveal = lambda *a, **k: cards.append(_AlgoCard(0, "", "main"))
    b.fill_algorithms((MAIN,))
    assert len(cards) == 1 and not log.clicks and "main" not in log.writes


def test_main_appears_after_naming_only_empty_draft_is_removed(monkeypatch):
    import avrora_automation.windows_backend as wb
    b, _, panel, _ = fake_backend()
    b.fixing = b.preflight_done = True
    b._navigate = lambda *a: None
    b._fill_steps = lambda *a: None
    draft = add_card(panel, 0, name="", ds=410)
    original = add_card(node(), 0, name="main", ds=500)
    wb.field_node(original, "Возвращаемое значение").value = "int"
    wb.field_node(original, "Функционал").value = MAIN["func"]
    monkeypatch.setattr(wb, "algorithm_rows", lambda card: [[node("1"), node(), node(), node(), node(), node()]])
    deleted = []

    def write(resolve, value, **kw):
        assert value == "main"
        resolve(None, None).value = value
        panel.add(original)

    def remove(resolve, description, label):
        assert resolve() is draft
        deleted.append(draft.aid)
        panel.children.remove(draft)

    b._write = write
    b._delete_card = remove
    b.fill_algorithms((MAIN,))
    assert deleted == [draft.aid]
    assert b._algorithm((0, "", "main")) is original


def test_ambiguous_populated_main_cards_never_deleted_by_order():
    import avrora_automation.windows_backend as wb
    b, _, panel, _ = fake_backend()
    b.fixing = True
    for ds in (410, 500):
        card = add_card(panel, 0, name="main", ds=ds)
        wb.field_node(card, "Функционал").value = "important"
    b._delete_card = lambda *a: pytest.fail("must not delete a populated duplicate")
    with pytest.raises(AutomationError, match="несколько заполненных"):
        b._unique_algorithm((0, "", "main"))


def test_main_title_without_readable_body_never_creates_duplicate():
    b, _, panel, _ = fake_backend()
    b.fixing = b.preflight_done = True
    b._navigate = lambda *a: None
    b._expand_cards = lambda *a: None
    panel.add(node("Функция main()", "Text"))
    b._reveal = lambda resolve: resolve(None, panel)
    b._add_algorithm_card = lambda *a: pytest.fail("the existing title must be investigated")
    with pytest.raises(AutomationError, match="не прочитаны её поля"):
        b.fill_algorithms((MAIN,))
