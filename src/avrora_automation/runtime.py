"""Cooperative application runtime. Importing this module never touches Windows."""

from dataclasses import dataclass
from enum import Enum
from math import isfinite
from queue import Empty, Queue
from threading import Condition, Thread
from time import monotonic
from typing import Callable, Protocol

from .model import Document


class AutomationError(RuntimeError):
    """A bounded, user-readable failure without private UI dumps."""


class RecheckRequired(AutomationError):
    """Unwind native input before waiting for a manual resume."""


class WorkProblem(AutomationError):
    """A known work-specific failure, safe to skip after a verified save."""


class RunStopped(AutomationError):
    pass


class RunState(str, Enum):
    IDLE = "idle"
    RUNNING = "running"
    PAUSED = "paused"
    STOPPING = "stopping"
    COMPLETED = "completed"
    STOPPED = "stopped"
    FAILED = "failed"


@dataclass(frozen=True)
class TargetWindow:
    handle: int
    title: str
    process_id: int = 0


@dataclass(frozen=True)
class Timings:
    character_pause: float = 0.0325
    action_pause: float = 0.25
    timeout: float = 10.0
    poll_interval: float = 0.15


@dataclass(frozen=True)
class ImportRequest:
    document: Document
    target: TargetWindow
    task_label: str
    sections: tuple[str, ...] = ("method", "algorithm")
    timings: Timings = Timings()
    # Continue a partially filled work: matching data is kept, empty fields are
    # filled, anything different stops the run. Nothing is ever deleted.
    resume: bool = False
    # Fix: bring a filled work to the JSON (overwrite fields, delete extra
    # rows/cards, retype files). Tests are never deleted. Implies resume.
    fix: bool = False
    interactive: bool = False
    pause_on_error: bool = True
    label: str = ""
    bound_heading: str = ""
    from_catalog: bool = False
    restoring: bool = False


@dataclass(frozen=True)
class Progress:
    section: str
    action: str
    verified: bool = False
    current: int | None = None
    total: int | None = None


@dataclass(frozen=True)
class QueueTarget:
    heading: str
    category: str = ""


@dataclass(frozen=True)
class WorkResult:
    label: str
    status: RunState
    message: str
    warnings: tuple[str, ...] = ()
    partial: bool = False


@dataclass(frozen=True)
class RunResult:
    status: RunState
    message: str
    last_verified: Progress | None = None
    partial: bool = False
    warnings: tuple[str, ...] = ()
    items: tuple[WorkResult, ...] = ()


@dataclass(frozen=True)
class Position:
    index: int
    heading: str
    from_catalog: bool
    last_action: str = ""


@dataclass(frozen=True)
class RuntimeEvent:
    kind: str
    state: RunState | None = None
    progress: Progress | None = None
    result: RunResult | None = None
    message: str = ""
    choices: tuple[str, ...] = ()
    index: int = 0
    fraction: float = 0.0
    estimate: str | None = None


class RunControl:
    """Pause/stop points shared by the worker and native input operations.

    wait() measures active waiting time: pausing does not consume a timeout.
    Stop wakes both paused workers and long pacing waits immediately.
    """

    def __init__(self):
        self._condition = Condition()
        self._paused = False
        self._stopped = False
        self._resume_revision = 0
        self._paused_since: float | None = None
        self._paused_total = 0.0
        self.interruptible = False
        self._interrupt = False

    def active_time(self) -> float:
        """Monotonic clock excluding time the session spends paused."""
        with self._condition:
            now = monotonic()
            paused = self._paused_total
            if self._paused_since is not None:
                paused += now - self._paused_since
            return now - paused

    def _end_pause_locked(self) -> None:
        if self._paused_since is not None:
            self._paused_total += monotonic() - self._paused_since
            self._paused_since = None

    @property
    def stopped(self) -> bool:
        with self._condition:
            return self._stopped

    @property
    def paused(self) -> bool:
        with self._condition:
            return self._paused

    @property
    def resume_revision(self) -> int:
        """Lets the backend revalidate/reactivate the target after GUI Resume."""
        with self._condition:
            return self._resume_revision

    def pause(self) -> None:
        with self._condition:
            if not self._paused:
                self._paused_since = monotonic()
            self._paused = True
            if self.interruptible:
                self._interrupt = True
            self._condition.notify_all()

    def resume(self) -> None:
        with self._condition:
            self._end_pause_locked()
            if self._paused and not self._stopped:
                self._resume_revision += 1
            self._paused = False
            self._condition.notify_all()

    def stop(self) -> None:
        with self._condition:
            self._end_pause_locked()
            self._stopped = True
            self._paused = False
            self._condition.notify_all()

    def await_resume(self):
        with self._condition:
            while self._paused and not self._stopped:
                self._condition.wait()
            self._interrupt = False
            self._checkpoint_locked()

    def _checkpoint_locked(self) -> None:
        if self._interrupt and not self._stopped:
            raise RecheckRequired("Пауза. Перед продолжением нужна сверка.")
        while self._paused and not self._stopped:
            self._condition.wait()
        if self._stopped:
            raise RunStopped("Ввод остановлен пользователем.")

    def checkpoint(self) -> None:
        with self._condition:
            self._checkpoint_locked()

    def wait(self, seconds: float) -> None:
        if not isinstance(seconds, (int, float)) or not isfinite(seconds) or seconds < 0:
            raise ValueError("Некорректное время ожидания")
        remaining = float(seconds)
        with self._condition:
            self._checkpoint_locked()
            while remaining > 0:
                before = monotonic()
                self._condition.wait(timeout=remaining)
                remaining -= monotonic() - before
                self._checkpoint_locked()


class ImportBackend(Protocol):
    def inspect_navigation(self, request: ImportRequest) -> None: ...
    def resolve_queue(self, labels: tuple[str, ...]) -> tuple[QueueTarget, ...]: ...
    def open_queue_work(self, target: QueueTarget) -> None: ...
    def return_to_catalog(self) -> None: ...
    def preflight(self, request: ImportRequest) -> None: ...
    def fill_method(self, method: dict) -> None: ...
    def fill_algorithms(self, algorithms: tuple[dict, ...]) -> None: ...
    def fill_source(self, files: tuple) -> None: ...
    def fill_tests(self, tests: tuple) -> None: ...
    def save(self) -> None: ...


BackendFactory = Callable[[ImportRequest, RunControl, Callable[[Progress], None]], ImportBackend]
SECTION_ORDER = ("method", "algorithm", "source", "tests")
ACTIVE_STATES = frozenset((RunState.RUNNING, RunState.PAUSED, RunState.STOPPING))


def validate_request(request: ImportRequest) -> tuple[str, ...]:
    errors: list[str] = []
    if type(request.target.handle) is not int or request.target.handle <= 0:
        errors.append("Выберите окно оригинальной Авроры.")
    if not isinstance(request.task_label, str):
        errors.append("Название работы должно быть строкой.")
    if not request.sections:
        errors.append("Выберите хотя бы один раздел.")
    if len(set(request.sections)) != len(request.sections) or any(
        section not in SECTION_ORDER for section in request.sections
    ):
        errors.append("Некорректный набор разделов.")
    for name, minimum, maximum in (
        ("character_pause", 0.01, 10), ("action_pause", 0, 30),
        ("timeout", 0.1, 120), ("poll_interval", 0.01, 5),
    ):
        value = getattr(request.timings, name)
        if type(value) not in (int, float) or not isfinite(value) or not minimum <= value <= maximum:
            errors.append(f"Некорректная настройка {name}: допустимо {minimum}–{maximum} с.")
    if request.document.raw:
        for section, key in (("method", "method2"), ("algorithm", "algo2")):
            if section in request.sections and key not in request.document.raw:
                errors.append(f"В JSON нет раздела {key}.")
    if "source" in request.sections and request.document.files is None:
        errors.append("В JSON нет code.files; отключите раздел исходников.")
    if "tests" in request.sections and request.document.tests is None:
        errors.append("В JSON нет tests; отключите раздел тестирования или дополните файл.")
    constructors: dict[str, int] = {}
    if "algorithm" in request.sections:
        for algorithm in request.document.algorithms:
            if str(algorithm.get("kind")) == "2":
                cls = str(algorithm.get("class", ""))
                constructors[cls] = constructors.get(cls, 0) + 1
        if any(count > 1 for count in constructors.values()):
            errors.append("Первая версия поддерживает один конструктор на класс; файл не изменён.")
    return tuple(errors)


class ImportController:
    """One worker, immutable events, no Tk or Windows calls on the UI thread."""

    def __init__(self, backend_factory: BackendFactory, *, discover=None, history=None):
        self.history = history
        self.discover = discover
        self._factory = backend_factory
        self._events: Queue[RuntimeEvent] = Queue()
        self._lock = Condition()
        self._state = RunState.IDLE
        self._control = RunControl()
        self.target: TargetWindow | None = None
        self._thread: Thread | None = None
        self.position = None
        self.choices = ()
        self.answer = ""
        self.correction = ""

    @property
    def state(self) -> RunState:
        with self._lock:
            return self._state

    @property
    def alive(self) -> bool:
        return self._thread is not None and self._thread.is_alive()

    def _set_state(self, state: RunState) -> None:
        self._state = state
        self._events.put(RuntimeEvent("state", state=state))

    def start(self, request: ImportRequest, *, navigation_only: bool = False) -> None:
        errors = validate_request(request)
        if errors:
            raise AutomationError("\n".join(errors))
        self._start((request,), navigation_only, queued=False)

    def start_queue(self, requests: tuple[ImportRequest, ...], *, navigation_only: bool = False) -> None:
        requests = tuple(requests)
        if not requests:
            raise AutomationError("Добавьте JSON в очередь.")
        errors = []
        for index, request in enumerate(requests, 1):
            errors.extend(f"Строка {index}. {error}" for error in validate_request(request))
            if isinstance(request.task_label, str) and not request.task_label.strip():
                errors.append(f"Строка {index}. Укажите номер или название работы.")
            if request.target != requests[0].target:
                errors.append(f"Строка {index}. Все работы очереди должны находиться в одном окне Авроры.")
        if errors:
            raise AutomationError("\n".join(errors))
        self._start(requests, navigation_only, queued=True)

    def _start(self, requests, navigation_only, *, queued):
        with self._lock:
            if self._state in ACTIVE_STATES or self.alive:
                raise AutomationError("Предыдущий ввод ещё не завершён.")
            self.target = requests[0].target
            self._control = RunControl()
            self._control.interruptible = requests[0].interactive and not navigation_only
            self.position = None
            self.choices = ()
            self._set_state(RunState.RUNNING)
            self._thread = Thread(target=self._run, args=(requests, navigation_only, queued),
                                  name="avrora-import", daemon=True)
            self._thread.start()

    def pause(self) -> None:
        with self._lock:
            if self._state == RunState.RUNNING:
                self._control.pause()
                self._set_state(RunState.PAUSED)

    def ask(self, message, choices, index):
        with self._lock:
            if self._state == RunState.STOPPING:
                raise RunStopped("Остановлено пользователем.")
            self.choices = choices
            self.answer = self.correction = ""
            self.pause()
            self._events.put(RuntimeEvent("question", message=message, choices=choices, index=index))
        self._control.await_resume()
        return self.answer, self.correction

    def resume(self, answer="retry", correction="") -> None:
        with self._lock:
            if self._state == RunState.PAUSED:
                if self.choices and answer not in self.choices:
                    return
                self.answer, self.correction = answer, correction
                self.choices = ()
                self._control.resume()
                self._set_state(RunState.RUNNING)

    def stop(self) -> None:
        with self._lock:
            if self._state in (RunState.RUNNING, RunState.PAUSED):
                self._control.stop()
                self._set_state(RunState.STOPPING)

    def join(self, timeout: float | None = None) -> None:
        if self._thread is not None:
            self._thread.join(timeout)

    def drain_events(self) -> list[RuntimeEvent]:
        events = []
        while True:
            try:
                events.append(self._events.get_nowait())
            except Empty:
                return events

    def _run(self, requests, navigation_only, queued):
        if self._control.interruptible:
            from .session import Session
            result = Session(self, requests).run()
        elif queued:
            result = self._run_queue(requests, navigation_only)
        else:
            result = self._run_work(requests[0], navigation_only)
        with self._lock:
            if result.status in (RunState.STOPPED, RunState.COMPLETED):
                self.position = None
            self.choices = ()
            self._set_state(result.status)
            self._events.put(RuntimeEvent("result", result=result))

    def _close_backend(self, backend):
        close = getattr(backend, "close", None)
        if close is None:
            return ()
        try:
            close()
        except Exception:
            message = "Не удалось завершить работу драйвера или восстановить настройки редактора."
            self._events.put(RuntimeEvent("notice", message=message))
            return (message,)
        return ()

    def _run_queue(self, requests, navigation_only):
        backend = None
        try:
            self._control.checkpoint()
            self._events.put(RuntimeEvent("progress", progress=Progress("preflight", "Сверка всей очереди со списком работ")))
            backend = self._factory(requests[0], self._control, lambda progress: self._events.put(
                RuntimeEvent("progress", progress=progress)))
            targets = backend.resolve_queue(tuple(request.task_label for request in requests))
            if len(targets) != len(requests):
                raise AutomationError("Не удалось однозначно сверить все строки очереди.")
            rows_by_heading = {}
            for index, target in enumerate(targets, 1):
                first_row = rows_by_heading.setdefault(target.heading, index)
                if first_row != index:
                    raise AutomationError(f"Строки {first_row} и {index} указывают на одну работу «{target.heading}».")
            self._control.checkpoint()
        except RunStopped as exc:
            return RunResult(RunState.STOPPED, str(exc))
        except AutomationError as exc:
            return RunResult(RunState.FAILED, str(exc))
        except Exception as exc:
            return RunResult(RunState.FAILED, f"Не удалось проверить очередь ({type(exc).__name__}).")
        finally:
            self._close_backend(backend)

        if navigation_only:
            return RunResult(RunState.COMPLETED, "Работы в очереди сверены. Данные не вводились.", items=tuple(
                WorkResult(target.heading, RunState.COMPLETED, "Работа найдена.") for target in targets))

        items = []
        last_verified = None
        status = RunState.COMPLETED
        saved = 0
        for index, (request, target) in enumerate(zip(requests, targets), 1):
            if status != RunState.COMPLETED:
                items.append(WorkResult(target.heading, RunState.IDLE, "Заполнение не начиналось."))
                continue
            self._events.put(RuntimeEvent("progress", progress=Progress(
                "preflight", target.heading, current=index, total=len(requests))))
            result = self._run_work(request, queue_target=target)
            items.append(WorkResult(target.heading, result.status, result.message, result.warnings, result.partial))
            status = result.status
            last_verified = result.last_verified or last_verified
            if result.last_verified is not None and result.last_verified.section == "save":
                saved += 1
        return RunResult(status, f"Очередь. Сохранено работ: {saved} из {len(items)}.", last_verified,
                         any(item.partial for item in items), items=tuple(items))

    def _run_work(self, request, navigation_only=False, *, queue_target=None):
        last_verified: Progress | None = None
        attempted = False

        def emit(progress: Progress) -> None:
            nonlocal last_verified
            if progress.verified:
                last_verified = progress
            self._events.put(RuntimeEvent("progress", progress=progress))

        backend: ImportBackend | None = None
        try:
            self._control.checkpoint()
            emit(Progress("preflight", "Подключение к Windows UI Automation"))
            backend = self._factory(request, self._control, emit)
            if queue_target is not None:
                backend.open_queue_work(queue_target)
            if navigation_only:
                emit(Progress("navigation", "Проверка переходов по разделам"))
                backend.inspect_navigation(request)
                self._control.checkpoint()
                result = RunResult(RunState.COMPLETED, "Проверка переходов завершена. Данные не вводились.", last_verified)
            else:
                emit(Progress("preflight", "Проверка окна, работы и исходного состояния"))
                started = self._control.active_time()
                backend.preflight(request)
                self._control.checkpoint()
                seconds = self._control.active_time() - started
                emit(Progress("preflight", f"Исходное состояние подтверждено за {seconds:.1f} с", True))
                phases = (
                    ("method", "Метод решения", backend.fill_method, request.document.method),
                    ("algorithm", "Алгоритм", backend.fill_algorithms, request.document.algorithms),
                    ("source", "Исходный код", backend.fill_source, request.document.files),
                    ("tests", "Тестирование", backend.fill_tests, request.document.tests),
                )
                for section, title, operation, data in phases:
                    if section not in request.sections:
                        continue
                    self._control.checkpoint()
                    emit(Progress(section, title))
                    attempted = True
                    started = self._control.active_time()
                    operation(data)
                    self._control.checkpoint()
                    seconds = self._control.active_time() - started
                    emit(Progress(section, f"{title}: заполнение завершено за {seconds:.1f} с", True))
                self._control.checkpoint()
                attempted = True
                emit(Progress("save", "Сохранение работы"))
                started = self._control.active_time()
                backend.save()
                seconds = self._control.active_time() - started
                emit(Progress("save", f"Сохранение подтверждено за {seconds:.1f} с", True))
                attempted = False
                self._control.checkpoint()
                if queue_target is not None:
                    backend.return_to_catalog()
                result = RunResult(RunState.COMPLETED, "Выбранные разделы заполнены и сохранены.", last_verified)
        except RunStopped as exc:
            result = RunResult(RunState.STOPPED, str(exc), last_verified, attempted)
        except AutomationError as exc:
            result = RunResult(RunState.FAILED, str(exc), last_verified, attempted)
        except Exception as exc:
            result = RunResult(
                RunState.FAILED, f"Неожиданная ошибка: {type(exc).__name__}. Ввод не повторялся.",
                last_verified, attempted,
            )
        warnings = tuple(getattr(backend, "notes", ()) or ()) + self._close_backend(backend)
        return RunResult(result.status, result.message, result.last_verified, result.partial, warnings)
