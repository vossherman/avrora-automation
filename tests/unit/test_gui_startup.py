"""Build our Tk widgets without attaching to the original client."""

import gc
import json
from pathlib import Path
import tkinter as tk
import customtkinter as ctk
from types import SimpleNamespace

import pytest

from avrora_automation import gui
from avrora_automation.model import parse_document
from avrora_automation.runtime import RunResult, RunState, TargetWindow, WorkResult
from avrora_automation.settings import Settings


@pytest.fixture(scope="module")
def gui_app():
    # Production has one Tk interpreter per process. Reuse it for these cases
    # instead of repeatedly finalizing/reinitializing the Windows Tcl runtime.
    with pytest.MonkeyPatch.context() as patch:
        patch.setattr(gui.Application, "_refresh_windows", lambda self: None)
        patch.setattr(gui, "load_settings", lambda: (Settings(zoom_percent=130), ""))
        saved = []
        patch.setattr(gui, "save_settings", saved.append)
        patch.setattr(gui.Application, "_install_window_chrome", lambda self: None)
        patch.setattr(gui, "_pause_key", lambda *_: None)
        ctk.set_appearance_mode("dark")
        try:
            root = gui.AssistantWindow()
        except tk.TclError as exc:
            if "no display name" in str(exc) or "couldn't connect to display" in str(exc):
                pytest.skip("Tk display unavailable")
            raise
        root.withdraw()
        try:
            failures = []
            root.report_callback_exception = lambda kind, exc, tb: failures.append(exc)
            app = gui.Application(root)
            yield app, root, saved
            root.update_idletasks()
            assert not failures
        finally:
            root.destroy()


def test_startup_and_repeated_zoom_keep_custom_fonts_alive(gui_app, monkeypatch):
    app, root, saved = gui_app
    monkeypatch.setattr(root, "winfo_width", lambda: 2600)
    monkeypatch.setattr(root, "winfo_height", lambda: 1800)
    monkeypatch.setattr(root, "_get_window_scaling", lambda: 1.0)
    gc.collect()
    for percent in (200, 60, 100, 130):
        app._set_zoom(percent)
        app._fit_layout()
        root.update_idletasks()
        assert app.zoom_label.cget("text") == f"{percent}%"
        assert app.preview.cget("font")
        assert app.journal.cget("font")
        app._save_settings()
    assert [s.zoom_percent for s in saved] == [200, 60, 100, 130]
    app._set_zoom(100)
    app._fit_layout()


def test_helper_button_controls_only_its_child_process(gui_app, monkeypatch, tmp_path):
    app, root, _ = gui_app
    code = [None]
    calls = []
    process = SimpleNamespace(poll=lambda: code[0], terminate=lambda: calls.append("terminate"))
    monkeypatch.setattr(gui, "NAVIGATION_LOG_DIR", tmp_path)
    monkeypatch.setattr(gui.subprocess, "Popen", lambda command, **kwargs: calls.append(command) or process)
    app.helper_button.invoke()
    assert app.helper_process is process
    assert calls[0][2] == str(gui.HELPER_SCRIPT)
    assert app.helper_button.cget("text") == "Выключить вставку"
    app.helper_button.invoke()
    stop_file = app.helper_stop_file
    assert stop_file.exists()
    code[0] = 0
    app._poll_helper()
    assert app.helper_process is None
    assert not stop_file.exists()
    assert "terminate" not in calls


def test_copy_output_preserves_readonly_journal_and_russian_shortcuts(gui_app, monkeypatch):
    app, root, _ = gui_app
    copied = []
    monkeypatch.setattr(root, "clipboard_clear", lambda: None)
    monkeypatch.setattr(root, "clipboard_append", copied.append)
    app._log("Проверка\nСледующая строка")
    expected = app.journal.get("1.0", "end-1c")
    app._copy_output(app.journal)
    assert copied == [expected]
    assert str(app.journal.cget("state")) == "disabled"
    assert app._output_shortcut(SimpleNamespace(keycode=65, keysym="Cyrillic_ef"), app.journal) == "break"
    assert app._output_shortcut(SimpleNamespace(keycode=67, keysym="Cyrillic_es"), app.journal) == "break"
    assert copied == [expected, expected]


def test_error_summary_is_visible_outside_scrollable_content_and_closed_journal(gui_app):
    app, _, _ = gui_app
    app.state_text.set("Ошибка: выбранная работа не найдена\nГраница сверки: до ввода")
    assert app.footer_text.get() == "Ошибка: выбранная работа не найдена"
    assert app.footer_label.winfo_manager() == "grid"
    assert app.estimate_label.grid_info()["column"] > app.footer_label.grid_info()["column"]
    assert not app.logbox.winfo_manager()


def test_long_journal_scrolls_to_latest_content_after_idle(gui_app):
    app, root, _ = gui_app
    for index in range(320):
        app._log(f"Событие {index}: длинная строка для проверки переноса и прокрутки журнала")
    root.update_idletasks()

    first, last = app.journal.yview()
    assert last == pytest.approx(1.0)
    assert first > 0
    assert str(app.journal.cget("state")) == "disabled"
    assert "Событие 319" in app.journal.get("1.0", "end-1c")


def test_navigation_button_starts_navigation_only(gui_app, monkeypatch, tmp_path):
    app, _, _ = gui_app
    request = object()
    starts = []
    monkeypatch.setattr(app, "items", [sample_item("3.1")])
    monkeypatch.setattr(app, "current_item", app.items[0])
    monkeypatch.setattr(gui, "NAVIGATION_LOG_DIR", tmp_path)
    app.navigation_button.configure(state="normal")
    monkeypatch.setattr(app, "_request", lambda: request)
    monkeypatch.setattr(app.controller, "start", lambda req, **kwargs: starts.append((req, kwargs)))
    app.navigation_button.invoke()
    assert starts == [(request, {"navigation_only": True})]
    app._run_items = []
    app.items.clear()
    app._draw_queue(None)
    assert "данные не вводятся" in app.journal.get("1.0", "end-1c").lower()
    assert "данные не вводятся" in (tmp_path / "last-navigation-check.log").read_text(encoding="utf-8").lower()


def test_mousewheel_is_local_to_preview(gui_app, monkeypatch):
    app, root, _ = gui_app
    assert not hasattr(app, "canvas")
    # The withdrawn Tk window has no usable pixel viewport. Check the widget
    # receiving the actual wheel event, its direction and its scroll units.
    calls = []
    monkeypatch.setattr(app.preview, "yview_scroll", lambda *args: calls.append(args))
    for delta in (-60, -60, 120):
        app.preview.event_generate("<MouseWheel>", delta=delta)
    root.update()
    assert calls == [(1, "units"), (-1, "units")]


def test_shell_drop_loads_files_in_order_on_empty_and_populated_queue(gui_app, monkeypatch, tmp_path):
    app, root, _ = gui_app
    assert app.drop_zone.dnd_bind("<<Drop>>")
    assert app.queue_view.dnd_bind("<<Drop>>")
    def load_now(kind, read):
        assert kind == "documents"
        items = read()
        app.loading = False
        app._add_items(items)
    monkeypatch.setattr(app, "_background", load_now)
    files = [tmp_path / name for name in ("работа 1.json", "ещё 2.JSON", "3.1.json")]
    for path in files:
        path.write_text(json.dumps(sample_item(path.stem).validation.document.raw), encoding="utf-8")
    try:
        paths = " ".join("{" + path.as_posix() + "}" for path in files[:2])
        assert app._drop_files(SimpleNamespace(data=paths + " file.txt")) == "copy"
        assert [item.path for item in app.items] == files[:2]
        assert app._drop_files(SimpleNamespace(data="{" + files[2].as_posix() + "}")) == "copy"
        assert [item.path for item in app.items] == files
        assert all(item.validation.ok for item in app.items)
        assert app._drop_files(SimpleNamespace(data="file.txt")) == "refuse_drop"
    finally:
        app.items.clear()
        app._sync_sections()
        app._draw_queue(None)


def test_log_reflows_sections_and_zoom_keeps_hidden_widgets_hidden(gui_app, monkeypatch):
    app, root, _ = gui_app
    monkeypatch.setattr(root, "winfo_width", lambda: 1080)
    monkeypatch.setattr(root, "winfo_height", lambda: 746)
    monkeypatch.setattr(root, "_get_window_scaling", lambda: 1.0)
    def positions():
        return [(int(b.grid_info()["row"]), int(b.grid_info()["column"]))
                for b in app.section_buttons.values()]
    app._show_log(False)
    app._fit_layout()
    assert positions() == [(0, 0), (1, 0), (2, 0), (3, 0)]
    app._show_log(True)
    app._fit_layout()
    assert positions() == [(0, 0), (0, 1), (1, 0), (1, 1)]
    assert app._scale == 100
    app._show_log(False)
    app._set_zoom(90)
    app._fit_layout()
    assert not app.logbox.winfo_manager()
    assert not app.queue_scroll.winfo_manager()
    assert not app.helper_animation.winfo_manager()
    assert app.start_button.cget("text_color_disabled") == "#ffffff"
    app._set_zoom(100)
    app._fit_layout()


def test_queue_uses_per_file_names_and_single_run_uses_open_work(gui_app, monkeypatch):
    app, _, _ = gui_app
    validation = parse_document({
        "version": 1,
        "method2": {"main": {"objects": [], "functions": [], "custom": []}, "classes": []},
        "algo2": [],
        "tests": [{"input": "1", "output": "2"}],
    })
    assert validation.ok
    first = gui.QueueItem(Path("3.1.json"), validation, "3.1")
    second = gui.QueueItem(Path("3.2.json"), validation, "3.2")
    app.windows = (TargetWindow(5, "Аврора", 12),)
    app.window_combo.configure(values=[app._window_label(app.windows[0])])
    app.window_combo.set(app._window_label(app.windows[0]))
    try:
        app._add_items((first,))
        app.section_vars["method"].set(False)
        app.section_vars["algorithm"].set(False)
        assert app._request().task_label == ""
        assert app._request().sections == ("tests",)
        assert "тестов: 1" in app.preview.get("1.0", "end-1c")

        app._add_items((second,))
        assert app.current_item.expected_label == "3.2"
        app.current_item.expected_label = "3.2 Полное название"
        app.queue_view.selection_set("0")
        app._queue_selection_changed()
        assert app.current_item.expected_label == "3.1"
        assert app.queue_button.cget("text") == "Проверить очередь"

        starts = []
        monkeypatch.setattr(app.controller, "start_queue", lambda requests, **_: starts.extend(requests))
        app.start_button.invoke()
        assert [request.task_label for request in starts] == ["3.1", "3.2 Полное название"]

        app._show_result(RunResult(RunState.FAILED, "Сохранена одна работа.", items=(
            WorkResult("3.1 Первая работа", RunState.COMPLETED, "Сохранена.", ("Удалён файл extra.cpp.",)),
            WorkResult("3.2 Полное название", RunState.FAILED, "Окно закрыто."),
        )))
        assert app.queue_view.item("0", "values")[2] == "Сохранено"
        assert app.queue_view.item("1", "values")[2] == "Ошибка"
        assert "Окно закрыто" in app.footer_text.get()
        assert app.logbox.winfo_manager() == "grid"
        assert "Удалён файл extra.cpp." in app.journal.get("1.0", "end-1c")
    finally:
        for var in app.section_vars.values():
            var.set(True)
        app.items.clear()
        app._sync_sections()
        app._draw_queue(None)
        app.windows = ()
        app.window_combo.set("")
        app._show_log(False)
        app._target_changed()


def test_reference_check_toggle_revalidates_loaded_single_and_queue(gui_app, monkeypatch):
    app, _, _ = gui_app
    path = Path(__file__).resolve().parents[2] / "fixtures/coverage.method-algo.json"
    raw = json.loads(path.read_text(encoding="utf-8"))
    raw["algo2"][3]["class"] = "ExternalClass"
    strict = parse_document(raw)
    item = gui.QueueItem(Path("3.1.json"), strict, "3.1")
    app.windows = (TargetWindow(5, "Аврора", 12),)
    app.window_combo.configure(values=[app._window_label(app.windows[0])])
    app.window_combo.set(app._window_label(app.windows[0]))
    monkeypatch.setattr(gui, "load_document", lambda _: pytest.fail("The toggle reread a loaded JSON"))
    try:
        assert app.reference_checks.get()
        app._add_items((item,))
        app.section_vars["method"].set(False)
        assert "[error, unknown_class]" in app.preview.get("1.0", "end-1c")
        assert app.start_button.cget("state") == "disabled"

        app.reference_checks_button.toggle()
        assert "[warning, unknown_class]" in app.preview.get("1.0", "end-1c")
        assert app.start_button.cget("state") == "normal"
        assert app._request().sections == ("algorithm",)

        app._add_items((gui.QueueItem(Path("3.2.json"), strict, "3.2"),))
        app.current_item.expected_label = "3.2 Полное название"
        app.reference_checks_button.toggle()
        assert app.start_button.cget("state") == "disabled"
        assert [app.queue_view.set(iid, "status") for iid in ("0", "1")] == ["Ошибка JSON"] * 2
        assert app.queue_view.selection() == ("1",)

        app.reference_checks_button.toggle()
        assert app.start_button.cget("state") == "normal"
        assert app._request(queued=True).task_label == "3.2 Полное название"
        assert app._request(queued=True).sections == ("algorithm",)
        assert not item.validation.ok

        invalid = parse_document({**raw, "version": "1"})
        app._add_items((gui.QueueItem(Path("3.3.json"), invalid, "3.3"),))
        assert app.start_button.cget("state") == "disabled"
        assert "[error, version]" in app.preview.get("1.0", "end-1c")

        with monkeypatch.context() as patch:
            patch.setattr(app.controller, "_state", RunState.RUNNING)
            app._update_controls()
            assert app.reference_checks_button.cget("state") == "disabled"
    finally:
        for var in app.section_vars.values():
            var.set(True)
        app.items.clear()
        app.reference_checks.set(True)
        app._sync_sections()
        app._draw_queue(None)
        app.windows = ()
        app.window_combo.set("")
        app._target_changed()


def sample_item(name):
    validation = parse_document({
        "version": 1,
        "method2": {"main": {"objects": [], "functions": [], "custom": []}, "classes": []},
        "algo2": [],
    })
    return gui.QueueItem(Path(name + ".json"), validation, name)


def test_drag_rename_remove_and_clear_require_confirmation_only_for_full_list(gui_app, monkeypatch):
    app, root, _ = gui_app
    first, second = sample_item("3.1"), sample_item("3.2")
    app._add_items((first, second))
    root.update_idletasks()
    tree = app.queue_view
    assert app.drop_zone.winfo_manager() == "place"
    assert tree.master is app.drop_zone and tree.winfo_manager() == "grid"
    assert tree.item("0", "values")[0] == "3.1"
    monkeypatch.setattr(tree, "identify_row", lambda y: "0" if y == 40 else "1")
    monkeypatch.setattr(tree, "identify_column", lambda x: "#1" if x == 20 else "#4")
    monkeypatch.setattr(tree, "bbox", lambda *args: (0, 20, 90, 32))
    down = SimpleNamespace(x=20, y=40)
    up = SimpleNamespace(x=20, y=80)
    app._row_press(down)
    app._row_release(up)
    assert app.items == [second, first]
    assert app.current_item is first
    app._row_edit(down)
    entry, _, _ = app._editor
    entry.delete(0, "end")
    entry.insert(0, "ПВ.1")
    app._finish_edit()
    assert second.expected_label == tree.set("0", "task") == "ПВ.1"
    app._row_press(SimpleNamespace(x=380, y=80))
    assert app.items == [second]
    monkeypatch.setattr(gui.messagebox, "askyesno", lambda *args, **kw: False)
    app.clear_button.invoke()
    assert app.items == [second]
    monkeypatch.setattr(gui.messagebox, "askyesno", lambda *args, **kw: True)
    app.clear_button.invoke()
    assert not app.items and app.current_item is None
    assert app.drop_zone.winfo_manager() and not tree.winfo_manager()


def test_four_panels_and_status_do_not_expand_with_long_text(gui_app):
    app, root, _ = gui_app
    app._set_zoom(100)
    root.update_idletasks()
    assert {(int(box.grid_info()["row"]), int(box.grid_info()["column"]))
            for box in app.content.grid_slaves()} == {(0, 0), (0, 1), (1, 0), (1, 1)}
    assert int(app.copy_log.grid_info()["column"]) < int(app.log_toggle.grid_info()["column"])
    width = app.content.winfo_reqwidth()
    app.state_text.set("Ошибка при поиске карточки " * 80)
    root.update_idletasks()
    assert app.content.winfo_reqwidth() == width
    factor = app.content._get_widget_scaling()
    assert width <= 1050 * factor
    assert app.content.winfo_reqheight() <= 655 * factor


def test_manual_helper_stops_before_auto_run(gui_app, monkeypatch, tmp_path):
    app, _, _ = gui_app
    item = sample_item("3.2")
    app._add_items((item,))
    starts = []
    code = [None]
    monkeypatch.setattr(gui, "NAVIGATION_LOG_DIR", tmp_path)
    monkeypatch.setattr(gui.subprocess, "Popen", lambda *a, **k: SimpleNamespace(poll=lambda: code[0]))
    monkeypatch.setattr(app, "_request", lambda: "request")
    monkeypatch.setattr(app.controller, "start", lambda request, **kwargs: starts.append(request))
    try:
        app._toggle_helper()
        assert app.helper_animation.winfo_manager() == "grid"
        app._start()
        assert app.helper_stop_file.exists()
        assert not starts
        code[0] = 0
        app._poll_helper()
        assert not app.helper_animation.winfo_manager()
        assert starts == ["request"]
    finally:
        app._run_items = []
        app._remove_item()


def test_run_state_progress_colors_and_helper_pause(gui_app):
    from avrora_automation.runtime import RuntimeEvent
    app, _, _ = gui_app
    for state, expected in ((RunState.RUNNING, gui.TEXT), (RunState.PAUSED, gui.WARN),
                            (RunState.FAILED, gui.ERR), (RunState.COMPLETED, gui.OK)):
        app._runtime_event(RuntimeEvent("state", state=state))
        assert app.progress.cget("progress_color") == expected
    assert app.progress.get() == 1


def test_resume_gui_preserves_binding_and_starts_only_remaining_rows(gui_app, monkeypatch, tmp_path):
    app, _, _ = gui_app
    items = [sample_item("3.1"), sample_item("решение")]
    for item in items:
        item.path = tmp_path / item.path
    path = tmp_path / "session.json"
    monkeypatch.setattr(app, "checkpoint_path", path)
    monkeypatch.setattr(app.controller, "position", gui.Position(1, "3.2 Текст", True, "Шаг 4"))
    starts = []
    monkeypatch.setattr(app.controller, "start_queue", lambda requests, **kw: starts.extend(requests))
    app.windows = (TargetWindow(5, "Аврора", 12),)
    app.window_combo.configure(values=[app._window_label(app.windows[0])])
    app.window_combo.set(app._window_label(app.windows[0]))
    try:
        app._add_items(items)
        app.section_vars["algorithm"].set(True)
        app.running_navigation_only = False
        app._run_items = items
        app._save_point()
        app._run_items = []
        app.restored = gui.Checkpoint.load(path)
        app._update_controls()
        assert not starts and app.start_button.cget("state") == "disabled"
        app.resume_button.invoke()
        assert len(starts) == 1
        assert starts[0].bound_heading == "3.2 Текст" and starts[0].label == "решение"
        assert starts[0].interactive and starts[0].fix and starts[0].from_catalog
        app._command("stop")
        assert not path.exists()
    finally:
        app.restored = None
        app._run_items = []
        while app.items:
            app._remove_item()


def test_caption_and_bar_ignore_debug_details_and_card_counts(gui_app):
    from avrora_automation.runtime import RuntimeEvent, Progress
    app, _, _ = gui_app
    app._fraction = 0
    app._runtime_event(RuntimeEvent("state", state=RunState.RUNNING))
    try:
        app._add_items((sample_item("3.1"),))
        app._run_items = app.items[:]
        app._runtime_event(RuntimeEvent("progress", progress=Progress(
            "algorithm", "UIA служебные координаты 2060,288", True, 15, 16)))
        assert app.footer_text.get() == "Алгоритм"
        assert "2060,288" in app.journal.get("1.0", "end")
        assert app.progress.get() == 0 and not app._moving
        app._runtime_event(RuntimeEvent("fraction", fraction=.13))
        assert app.progress.get() == .13
        assert app.helper_button.cget("text_color_disabled") == "#ffffff"
    finally:
        app._run_items = []
        app._remove_item()


def test_label_shortcuts_support_russian_keyboard_without_changing_system_clipboard():
    calls = []
    editor = SimpleNamespace(event_generate=calls.append)
    for code in (67, 86, 88):
        event = SimpleNamespace(widget=editor, keycode=code)
        assert gui.Application._entry_shortcut(event) == "break"
    assert calls == ["<<Copy>>", "<<Paste>>", "<<Cut>>"]


def test_clear_button_restores_the_same_live_drop_target_every_time(gui_app, monkeypatch):
    app, root, _ = gui_app
    zone = app.drop_zone
    monkeypatch.setattr(gui.messagebox, "askyesno", lambda *a, **k: True)
    # The real top-level is withdrawn. Supply the layout dimensions explicitly.
    monkeypatch.setattr(zone, "winfo_width", lambda: 400)
    monkeypatch.setattr(zone, "winfo_height", lambda: 200)
    for i in range(3):
        app._add_items((sample_item("3.1"), sample_item("3.2")))
        root.update_idletasks()
        assert app.queue_view.master is zone
        app.clear_button.invoke()
        root.update_idletasks()
        assert not app.items and not zone.grid_slaves()
        assert zone.winfo_manager() == "place"
        assert zone.dnd_bind("<<Drop>>") and len(zone.find_all()) == 4
        assert zone.cget("cursor") == "hand2"


def test_border_stops_on_pause_and_respects_checkbox(gui_app, monkeypatch):
    app, _, _ = gui_app
    seen = []
    border = SimpleNamespace(show=lambda *x: seen.append(x), hide=lambda: seen.append(None))
    monkeypatch.setattr(app, "_border", border)
    monkeypatch.setattr(app.controller, "target", TargetWindow(55, "Аврора"))
    monkeypatch.setattr(app.controller, "_state", RunState.RUNNING)
    app.show_border.set(True)
    app._sync_border()
    app.show_border.set(False)
    app._sync_border()
    app.show_border.set(True)
    app._sync_border()
    app.controller._state = RunState.PAUSED
    app._sync_border()
    assert seen == [(55, "running", 255), None, (55, "running", 255), None]
    assert app._border_job is None
    monkeypatch.setattr(app.controller, "choices", ("retry",))
    app._sync_border()
    assert seen[-1] == (55, "attention", 255)
    clock = [100.]
    monkeypatch.setattr(gui, "monotonic", lambda: clock[0])
    app.controller._state = RunState.RUNNING
    monkeypatch.setattr(app, "_recover_until", 101.)
    app._sync_border()
    assert seen[-1] == (55, "recovering", 255)
    clock[0] += 1
    app._sync_border()
    assert seen[-1] == (55, "running", 255)
    app.controller._state = RunState.COMPLETED
    pointer = [10, 20]
    monkeypatch.setattr(app.root, "winfo_pointerxy", lambda: tuple(pointer))
    app._show_result(RunResult(RunState.COMPLETED, "Готово", partial=True))
    app._sync_border()
    assert seen[-1] is None
    app._show_result(RunResult(RunState.COMPLETED, "Готово"))
    app._sync_border()
    assert seen[-1] == (55, "success", 255)
    clock[0] += 600
    app._sync_border()
    assert seen[-1] == (55, "success", 255) and app._border_job is not None
    pointer[0] += 20
    app._sync_border()
    clock[0] += .4
    app._sync_border()
    assert seen[-1] is None and app._border_job is None
    assert app._success_glow is None


