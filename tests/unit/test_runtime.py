from dataclasses import replace
from pathlib import Path
from threading import Event

import pytest

from avrora_automation.model import SourceFile, TestCase as ProgramTest, load_document
from avrora_automation.runtime import (
    AutomationError, ImportController, ImportRequest, Progress, RunControl,
    QueueTarget, RunState, RunStopped, TargetWindow, Timings, validate_request,
)


@pytest.fixture
def request_data():
    document = load_document(Path(__file__).resolve().parents[2] / "fixtures/coverage.method-algo.json").document
    document = replace(document, files=(SourceFile("main.cpp", "int main() {}\n", 1, "Source Files"),),
                       tests=tuple(ProgramTest(str(i), str(i)) for i in range(3)))
    return ImportRequest(document, TargetWindow(123, "Аврора", 10), "3.2",
                         ("method", "algorithm", "source", "tests"))


class FakeBackend:
    def __init__(self, request, control, emit):
        self.calls = []
        self.control = control
        self.emit = emit

    def preflight(self, request):
        self.calls.append("preflight")

    def inspect_navigation(self, request):
        self.calls.append(("navigation", request.sections))

    def fill_method(self, data):
        self.calls.append("method")

    def fill_algorithms(self, data):
        self.calls.append("algorithm")

    def fill_source(self, data):
        self.calls.append("source")

    def fill_tests(self, data):
        self.calls.append("tests")

    def save(self):
        self.calls.append("save")

    def close(self):
        self.calls.append("close")


def run(request, backend_type=FakeBackend):
    created = []

    def factory(*args):
        backend = backend_type(*args)
        created.append(backend)
        return backend

    controller = ImportController(factory)
    controller.start(request)
    controller.join(2)
    assert not controller.alive
    result = next(event.result for event in controller.drain_events() if event.kind == "result")
    return controller, created[0], result


def test_all_sections_use_fixed_dependency_order_and_save_last(request_data):
    request = replace(request_data, sections=("tests", "source", "algorithm", "method"))
    controller, backend, result = run(request)
    assert backend.calls == ["preflight", "method", "algorithm", "source", "tests", "save", "close"]
    assert controller.state == result.status == RunState.COMPLETED
    assert result.last_verified.section == "save"
    assert not result.partial


def test_navigation_only_skips_preflight_fill_and_save(request_data):
    created = []
    def factory(*args):
        backend = FakeBackend(*args)
        created.append(backend)
        return backend
    controller = ImportController(factory)
    controller.start(request_data, navigation_only=True)
    controller.join(2)
    events = controller.drain_events()
    result = next(event.result for event in events if event.kind == "result")
    assert controller.state == result.status == RunState.COMPLETED
    assert result.message == "Проверка переходов завершена. Данные не вводились."
    assert not result.partial
    assert result.last_verified is None
    assert created[0].calls == [("navigation", request_data.sections), "close"]


def test_navigation_error_finishes_failed_without_partial_input(request_data):
    class NavigationError(FakeBackend):
        def inspect_navigation(self, request):
            self.calls.append("navigation")
            raise AutomationError("Раздел не найден.")
    controller = ImportController(NavigationError)
    controller.start(request_data, navigation_only=True)
    controller.join(2)
    result = next(event.result for event in controller.drain_events() if event.kind == "result")
    assert controller.state == result.status == RunState.FAILED
    assert result.message == "Раздел не найден."
    assert not result.partial


def test_old_document_can_import_only_method_without_tests_or_source(request_data):
    document = replace(request_data.document, files=None, tests=None)
    _, backend, result = run(replace(request_data, document=document, sections=("method",)))
    assert backend.calls == ["preflight", "method", "save", "close"]
    assert result.status == RunState.COMPLETED


def test_nonempty_preflight_prevents_all_writes_and_save(request_data):
    class Dirty(FakeBackend):
        def preflight(self, request):
            super().preflight(request)
            raise AutomationError("Выбранная работа уже содержит данные.")

    _, backend, result = run(request_data, Dirty)
    assert backend.calls == ["preflight", "close"]
    assert result.status == RunState.FAILED
    assert result.last_verified is None
    assert not result.partial


def test_unknown_outcome_is_not_retried_and_keeps_last_verified_field(request_data):
    class Unknown(FakeBackend):
        def fill_method(self, data):
            super().fill_method(data)
            self.emit(Progress("method", "Объект 1: имя проверено", True))
            raise AutomationError("Результат следующей записи неизвестен.")

    _, backend, result = run(request_data, Unknown)
    assert backend.calls == ["preflight", "method", "close"]
    assert result.partial
    assert result.last_verified.action == "Объект 1: имя проверено"


def test_unexpected_error_does_not_expose_private_exception_payload(request_data):
    class Broken(FakeBackend):
        def fill_method(self, data):
            raise RuntimeError("PRIVATE_UI_PAYLOAD")

    _, _, result = run(request_data, Broken)
    assert result.status == RunState.FAILED
    assert "RuntimeError" in result.message
    assert "PRIVATE_UI_PAYLOAD" not in result.message


def test_stop_interrupts_long_pacing_wait_and_prevents_later_sections(request_data):
    waiting = Event()
    created = []

    class Waiting(FakeBackend):
        def fill_method(self, data):
            super().fill_method(data)
            waiting.set()
            self.control.wait(30)

    def factory(*args):
        backend = Waiting(*args)
        created.append(backend)
        return backend

    controller = ImportController(factory)
    controller.start(request_data)
    assert waiting.wait(2)
    controller.stop()
    controller.join(2)
    assert not controller.alive
    assert controller.state == RunState.STOPPED
    assert created[0].calls == ["preflight", "method", "close"]


@pytest.mark.parametrize("resume", [True, False])
def test_pause_gates_next_native_action_and_stop_wakes_paused_worker(request_data, resume):
    reached = Event()
    proceed = Event()
    mutated = Event()

    class Pausable(FakeBackend):
        def fill_method(self, data):
            reached.set()
            assert proceed.wait(2)
            self.control.checkpoint()
            mutated.set()

    controller = ImportController(Pausable)
    controller.start(replace(request_data, sections=("method",)))
    assert reached.wait(2)
    controller.pause()
    assert controller.state == RunState.PAUSED
    proceed.set()
    assert not mutated.wait(0.05)
    if resume:
        controller.resume()
    else:
        controller.stop()
    controller.join(2)
    assert not controller.alive
    assert mutated.is_set() is resume
    assert controller.state == (RunState.COMPLETED if resume else RunState.STOPPED)


def test_invalid_request_never_constructs_backend(request_data):
    def forbidden(*args):
        pytest.fail("Backend called for invalid input")

    controller = ImportController(forbidden)
    with pytest.raises(AutomationError, match="нет tests"):
        controller.start(replace(request_data, document=replace(request_data.document, tests=None)))
    assert controller.state == RunState.IDLE


@pytest.mark.parametrize("count", [0, 1, 2])
def test_explicit_test_list_has_no_minimum(request_data, count):
    document = replace(request_data.document, tests=request_data.document.tests[:count])
    _, backend, result = run(replace(request_data, task_label="", document=document, sections=("tests",)))
    assert backend.calls == ["preflight", "tests", "save", "close"]
    assert result.status == RunState.COMPLETED


@pytest.mark.parametrize("second", ["3.3", "опечатка"])
def test_queue_resolves_every_target_before_writing_and_saves_in_order(request_data, second):
    calls = []

    class QueueBackend(FakeBackend):
        def __init__(self, request, control, emit):
            super().__init__(request, control, emit)
            self.calls = calls

        def resolve_queue(self, labels):
            calls.append(("resolve", labels))
            if second == "опечатка":
                raise AutomationError("Строка 2. Работа не найдена.")
            return tuple(QueueTarget(label) for label in labels)

        def open_queue_work(self, target):
            calls.append(("open", target.heading))

        def return_to_catalog(self):
            calls.append("catalog")

    controller = ImportController(QueueBackend)
    first = replace(request_data, sections=("method",))
    controller.start_queue((first, replace(first, task_label=second)))
    controller.join(2)
    result = next(event.result for event in controller.drain_events() if event.kind == "result")
    prefix = [("resolve", ("3.2", second)), "close"]
    if second == "опечатка":
        assert calls == prefix
        assert result.status == RunState.FAILED
        assert "Строка 2" in result.message
    else:
        assert calls == prefix + [("open", "3.2"), "preflight", "method", "save", "catalog", "close",
                                  ("open", "3.3"), "preflight", "method", "save", "catalog", "close"]
        assert result.status == RunState.COMPLETED
        assert [item.label for item in result.items] == ["3.2", "3.3"]


@pytest.mark.parametrize("count,fail_save", [(1, False), (2, False), (2, True)])
def test_queue_catalog_round_trip_with_independent_works(request_data, count, fail_save):
    # Keep one simulated window across the controller's per-work backend instances.
    opened = []
    saved = {}
    current = None
    requests = tuple(
        replace(request_data, task_label=label, sections=("tests",),
                document=replace(request_data.document, tests=(ProgramTest(label, "ok"),)))
        for label in ("3.2", "3.3")[:count]
    )

    class CatalogBackend(FakeBackend):
        def resolve_queue(self, labels):
            return tuple(QueueTarget(label) for label in labels)

        def open_queue_work(self, target):
            nonlocal current
            assert current is None
            current = target.heading
            opened.append(current)

        def preflight(self, request):
            assert current == request.task_label

        def fill_tests(self, tests):
            self.pending = tests

        def save(self):
            if fail_save:
                raise AutomationError("Сохранение не подтверждено.")
            saved[current] = self.pending

        def return_to_catalog(self):
            nonlocal current
            assert current in saved
            current = None

    controller = ImportController(CatalogBackend)
    controller.start_queue(requests)
    controller.join(2)
    assert not controller.alive
    result = next(event.result for event in controller.drain_events() if event.kind == "result")
    if fail_save:
        assert result.status == RunState.FAILED
        assert result.items[0].message == "Сохранение не подтверждено."
        assert opened == ["3.2"] and current == "3.2" and not saved
        assert result.items[1].status == RunState.IDLE
    else:
        assert result.status == RunState.COMPLETED
        assert current is None
        assert opened == [request.task_label for request in requests]
        assert saved == {request.task_label: request.document.tests for request in requests}


@pytest.mark.parametrize("timings", [
    Timings(character_pause=float("nan")), Timings(timeout=0), Timings(action_pause=-1),
    Timings(character_pause=True), Timings(poll_interval=float("inf")),
])
def test_invalid_timings_are_rejected_before_ui(request_data, timings):
    assert validate_request(replace(request_data, timings=timings))


def test_stop_is_sticky_for_control():
    control = RunControl()
    control.pause()
    control.stop()
    control.resume()
    with pytest.raises(RunStopped):
        control.checkpoint()
    with pytest.raises(RunStopped):
        control.wait(0)


def test_active_clock_excludes_pause_time(monkeypatch):
    now = [1.0]
    monkeypatch.setattr("avrora_automation.runtime.monotonic", lambda: now[0])
    control = RunControl()
    control.pause()
    now[0] = 101.0
    assert control.active_time() == 1.0
    control.resume()
    now[0] = 102.0
    assert control.active_time() == 2.0
