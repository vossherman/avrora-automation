"""Interactive imports. Never resume a suspended sequence of native input."""

from collections import Counter
from dataclasses import replace
from time import monotonic

from .runtime import (AutomationError, Position, Progress, RecheckRequired, RunResult,
                      RunState, RunStopped, RuntimeEvent, WorkProblem, WorkResult)
from .windows_backend import FieldMismatch, catalog_matches
from .text_progress import TextProgress, estimate_minutes
from .estimates import plan, work_number


class Decision(AutomationError):
    def __init__(self, message, choices, index, candidate=""):
        super().__init__(message)
        self.choices, self.index, self.candidate = choices, index, candidate


class Session:
    def __init__(self, controller, requests):
        self.owner = controller
        self.history = controller.history
        self.control = controller._control
        self.requests = requests
        self.window = requests[0].target
        self.labels = [r.label or r.task_label for r in requests]
        self.queue = len(requests) > 1 or requests[0].from_catalog
        self.catalog = self.queue
        self.index = 0
        self.results = []
        self.targets = {}
        self.omitted = {}
        self.heading = requests[0].bound_heading
        self.manual = requests[0].restoring and not self.heading and not self.queue
        self.last = None
        self.stats = Counter()
        self.notes = []
        self.started = monotonic()
        self.reset_work()

    def reset_work(self):
        self.completed = set()
        self.cards = set()
        self.pending_files = set()
        self.changed = False
        self.skip = ""
        self.saved = False
        self.reconnecting = False
        self.recovering = False
        self.stage = "подготовка"
        self.last = None
        self.context = ""
        self.estimated_heading = None
        self.backend = None
        self.pin()

    def pin(self):
        action = self.context
        self.owner.position = Position(self.index, self.heading, self.catalog, action)

    def emit(self, progress):
        if progress.verified:
            self.last = progress
            self.context = " · ".join(filter(None, (self.stage, getattr(self.backend, "current_card", ""),
                getattr(self.backend, "current_step", ""), progress.action)))
            self.pin()
        self.owner._events.put(RuntimeEvent("progress", progress=progress))

    def plan(self, backend):
        entries = backend.catalog_targets()
        targets = {}
        for i in range(self.index, len(self.requests)):
            if i in self.omitted:
                continue
            label = self.labels[i]
            matches = [t for t in entries if catalog_matches(t.heading, label)]
            if len(matches) == 1 and matches[0] not in targets.values():
                targets[i] = matches[0]
                continue
            reason = ("работа не найдена" if not matches else
                      "несколько совпадений" if len(matches) > 1 else "эта работа уже есть в очереди")
            message = f"Строка {i + 1} «{label}» — {reason} в «Моих заданиях»."
            if self.requests[i].pause_on_error:
                raise Decision(message, ("edit", "skip") if self.queue else ("edit",), i)
            self.omitted[i] = message
        self.targets = targets

    def locate(self, backend, request):
        self.stage = "проверка цели"
        actual = backend.location()
        if self.heading:
            if actual and actual != self.heading:
                if work_number(actual) and work_number(actual) == work_number(self.heading):
                    raise Decision(f"Заголовок изменился с «{self.heading}» на «{actual}». Подтвердите работу.",
                                   ("confirm",), self.index, actual)
                raise AutomationError(f"Открыта «{actual}». Откройте «{self.heading}» или список заданий.")
            if not actual:
                if self.saved and self.catalog:
                    return False
                entries = backend.catalog_targets()
                matches = [t for t in entries if t.heading == self.heading]
                if not matches and work_number(self.heading):
                    matches = [t for t in entries if work_number(t.heading) == work_number(self.heading)]
                if len(matches) != 1:
                    raise AutomationError(f"Откройте вручную «{self.heading}». Совпадений в списке — {len(matches)}.")
                target = matches[0]
                backend.open_queue_work(target)
                if target.heading != self.heading:
                    raise Decision(f"Ожидалась «{self.heading}», найдена «{target.heading}». Подтвердите работу.",
                                   ("confirm",), self.index, target.heading)
                self.completed.clear()
                self.cards.clear()
                self.saved = False
            return True

        label = self.labels[self.index]
        if self.manual:
            if not actual:
                raise AutomationError(f"Заголовок не был прочитан. Откройте работу для «{label}» вручную.")
            raise Decision(f"Заполнить открытую работу «{actual}» из «{label}»?",
                           ("confirm",), self.index, actual)
        if actual and not self.catalog:
            if work_number(actual) and work_number(label) and work_number(actual) != work_number(label):
                raise Decision(f"В таблице «{label}», открыта «{actual}». Заполнить открытую работу?",
                               ("confirm",), self.index, actual)
            self.heading = actual
            self.pin()
            return True
        self.catalog = True
        self.pin()
        if actual:
            if self.targets or self.index or request.restoring:
                raise AutomationError("Перед следующим заданием откройте «Мои задания».")
            self.stage = "сохранение ранее открытой работы"
            backend.save_open_work()
            backend.return_to_catalog()
        if self.index not in self.targets:
            self.plan(backend)
        if self.index in self.omitted:
            self.skip = self.omitted[self.index]
            return False
        target = self.targets[self.index]
        self.heading = target.heading
        self.pin()
        self.stage = "открытие работы"
        backend.open_queue_work(target)
        return True

    def report_text(self, amount):
        # Reserve the final percent for confirmed saving and returning to the list.
        fraction = .99 * (self.finished_text + amount) / self.total_text
        remaining = [meter.remaining() for meter in self.meters[self.index:]]
        chars = sum(c for c, _ in remaining)
        checks = sum(s for _, s in remaining)
        estimate = estimate_minutes(chars, checks, self.meters[self.index].rate)
        self.owner._events.put(RuntimeEvent("fraction", fraction=fraction, estimate=estimate))

    def estimate_work(self, index, label, *, confirmed=False):
        if not self.history:
            return
        request = self.requests[index]
        prior = self.history.lookup(label, confirmed=confirmed)
        meter = self.meters[index]
        meter.costs = plan(request.document, request.sections, prior)
        if confirmed:
            self.estimated_heading = label
            self.report_text(meter.last)
            chars, checks = meter.remaining()
            source = "по истории разделов" if prior else "для полного ввода"
            self.emit(Progress("preflight", f"Оценка {source} — {chars} симв., "
                               f"{estimate_minutes(chars, checks) or 'только сверка'}"))

    def remember(self, request):
        if not self.history or self.skip or not set(request.sections) <= self.completed:
            return
        try:
            self.history.remember(self.heading, self.labels[self.index], request.document, request.sections)
        except (OSError, ValueError, RecursionError):
            self.notes.append(f"Не удалось сохранить историю для «{self.heading}».")

    def fill(self, backend, request):
        backend.text_progress = self.meters[self.index]
        doc = request.document
        stages = (("method", "Метод", backend.fill_method, doc.method),
                  ("algorithm", "Алгоритм", backend.fill_algorithms, doc.algorithms),
                  ("source", "Исходники", backend.fill_source, doc.files),
                  ("tests", "Тесты", backend.fill_tests, doc.tests))
        remaining = tuple(s for s in request.sections if s not in self.completed)
        if not remaining:
            return
        self.stage = "проверка разделов"
        backend.completed_cards = self.cards
        backend.pending_files = self.pending_files
        backend.preflight(replace(request, sections=remaining, task_label=self.heading))
        for key, title, action, data in stages:
            if key not in remaining:
                continue
            self.control.checkpoint()
            self.stage = title
            self.emit(Progress(key, f"«{self.heading}» · {title}"))
            action(data)
            self.completed.add(key)
            self.emit(Progress(key, f"{title} — раздел сверён", True))

    def attempt(self):
        request = self.requests[self.index]
        self.control.checkpoint()
        if self.index in self.omitted:
            self.skip = self.omitted[self.index]
            return
        if self.reconnecting:
            discover = self.owner.discover
            if discover:
                windows = discover()
                same = [w for w in windows if (w.handle, w.process_id) ==
                        (self.window.handle, self.window.process_id)]
                if not same:
                    if len(windows) != 1:
                        raise AutomationError("Откройте одно окно Авроры, войдите и нажмите «Продолжить».")
                    self.window = windows[0]
                    self.owner.target = self.window
                    self.completed.clear()
                    self.cards.clear()
                    self.saved = False
            self.emit(Progress("preflight", "Повторная сверка открытой работы"))
        request = replace(request, target=self.window, task_label=self.heading, fix=True, resume=True)
        backend = self.owner._factory(request, self.control, self.emit)
        self.backend = backend
        try:
            if not self.locate(backend, request):
                return
            if not self.skip:
                if self.estimated_heading != self.heading:
                    self.estimate_work(self.index, self.heading, confirmed=True)
                self.fill(backend, request)
            self.control.checkpoint()
            self.stage = "сохранение работы"
            self.emit(Progress("save", f"Проверяю сохранение «{self.heading}»"))
            backend.save_open_work()
            self.saved = True
            self.remember(request)
            if self.recovering and not self.skip:
                self.stats["recoveries"] += 1
                self.recovering = False
            if self.catalog:
                self.stage = "возврат в список работ"
                backend.return_to_catalog()
        except Exception:
            details = [getattr(backend, field, "") for field in ("current_card", "current_step")]
            self.stage = " · ".join(filter(None, [self.stage, *details]))
            raise
        finally:
            counts = getattr(backend, "stats", {})
            self.stats.update(counts)
            self.changed |= getattr(backend, "mutated", False) or any(
                n for key, n in counts.items() if key not in ("recoveries", "matches"))
            self.notes.extend(getattr(backend, "notes", ()))
            self.notes.extend(self.owner._close_backend(backend))
            self.backend = None

    def recover(self, error):
        self.reconnecting = True
        if self.control.stopped:
            raise RunStopped("Остановлено пользователем.")
        if isinstance(error, RecheckRequired) or self.control.paused:
            if not self.heading and not self.catalog:
                self.manual = True
            self.control.await_resume()
            return
        if isinstance(error, Decision):
            answer, label = self.owner.ask(str(error), error.choices, error.index)
            if answer == "confirm":
                self.heading = error.candidate
                self.completed.clear()
                self.cards.clear()
                self.manual = False
                self.pin()
            elif answer == "skip":
                self.omitted[error.index] = str(error)
            elif label:
                self.labels[error.index] = label
            return
        if not self.heading and not self.catalog:
            self.manual = True
        detail = str(error) if isinstance(error, AutomationError) else type(error).__name__
        message = f"«{self.heading or self.labels[self.index]}» · {self.stage}\n{detail}"
        if not isinstance(error, (WorkProblem, FieldMismatch)):
            message += "\nПроверьте окно Авроры и открытую работу. После входа нажмите «Повторить»."
        safe = isinstance(error, WorkProblem) and self.heading and not self.skip
        if safe and not self.requests[self.index].pause_on_error:
            self.skip = message
            return
        choices = ("retry", "skip") if safe and self.queue else ("retry",)
        answer, _ = self.owner.ask(message, choices, self.index)
        if answer == "skip":
            self.skip = message
        else:
            self.recovering = True

    def finish(self, status, reason=""):
        done = sum(w.status == RunState.COMPLETED for w in self.results)
        partial = sum(w.partial for w in self.results)
        skipped = len(self.results) - done - partial
        count = len(self.requests)
        stats = self.stats
        message = (f"{reason} За {monotonic() - self.started:.1f} с обработано {len(self.results)}/{count}. "
                   f"Успешно {done}, частично {partial}, пропущено {skipped}. "
                   f"Карточек создано {stats['cards']}, совпало {stats['matches']}. "
                   f"Изменено полей {stats['fields']}, строк {stats['rows']}, файлов {stats['files']}. "
                   f"Восстановлений {stats['recoveries']}.").strip()
        items = self.results[:]
        if len(items) < count:
            items.append(WorkResult(self.heading or self.labels[self.index], status, reason, partial=self.changed))
        items.extend(WorkResult(label, RunState.IDLE, "Не начато") for label in self.labels[len(items):])
        return RunResult(status, message, self.last, bool(partial or (self.index < count and self.changed)),
                         tuple(dict.fromkeys(self.notes)), tuple(items))

    def run(self):
        try:
            self.meters = [TextProgress(r, self.report_text) for r in self.requests]
            self.total_text = sum(m.total for m in self.meters)
            self.finished_text = 0
            for i, label in enumerate(self.labels):
                self.estimate_work(i, label)
            while self.index < len(self.requests):
                self.emit(Progress("preflight", f"Проверяю «{self.labels[self.index]}»",
                                   current=self.index + 1, total=len(self.requests)))
                while True:
                    try:
                        self.attempt()
                        break
                    except RunStopped:
                        raise
                    except Exception as error:
                        self.recover(error)
                status = RunState.FAILED if self.skip else RunState.COMPLETED
                self.results.append(WorkResult(self.heading or self.labels[self.index], status,
                                               self.skip or "Сохранение проверено.", partial=bool(self.skip and self.changed)))
                self.owner._events.put(RuntimeEvent("work", state=status, index=self.index,
                    message=("Частично выполнена" if self.changed else "Пропущена") if self.skip else "Сохранено"))
                self.meters[self.index].costs.clear()
                self.finished_text += self.meters[self.index].total
                self.report_text(0)
                self.index += 1
                if self.index < len(self.requests):
                    self.heading = ""
                    self.reset_work()
            return self.finish(RunState.COMPLETED)
        except RunStopped as exc:
            return self.finish(RunState.STOPPED, str(exc))
        except Exception as exc:
            return self.finish(RunState.FAILED, f"Сбой сеанса — {type(exc).__name__}.")
