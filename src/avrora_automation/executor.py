"""Offline, fail-closed executor for the first objects-only UI scenario.

No UI library is imported here. A real adapter must implement the safety and
commit guarantees in ``ObjectAdapter`` before this executor can drive a window.
This module neither saves to the server nor promises rollback or resumption.
"""

from dataclasses import dataclass, replace
from enum import Enum
from threading import Event
from typing import Literal, Protocol


ObjectField = Literal["name", "type", "desc"]


@dataclass(frozen=True)
class ObjectRow:
    name: str = ""
    type: str = ""
    desc: str = ""

    def __post_init__(self) -> None:
        if any(not isinstance(value, str) for value in (self.name, self.type, self.desc)):
            raise TypeError("ObjectRow fields must be strings")


@dataclass(frozen=True)
class ObjectSnapshot:
    target_id: str
    revision: int
    rows: tuple[ObjectRow, ...]
    empty_verified: bool
    foreground: bool = True
    context_stable: bool = True
    modal_open: bool = False
    manual_intervention: bool = False

    def __post_init__(self) -> None:
        if not isinstance(self.target_id, str) or not self.target_id:
            raise ValueError("A snapshot needs a stable target identifier")
        if type(self.revision) is not int or self.revision < 0:
            raise ValueError("Snapshot revision must be a nonnegative integer")
        if not isinstance(self.rows, tuple) or any(not isinstance(row, ObjectRow) for row in self.rows):
            raise TypeError("Snapshot rows must be an immutable tuple of ObjectRow")
        if any(type(value) is not bool for value in (
            self.empty_verified, self.foreground, self.context_stable,
            self.modal_open, self.manual_intervention,
        )):
            raise TypeError("Snapshot safety flags must be booleans")


class ObjectAdapter(Protocol):
    """Detached observations and one guarded native edit transaction.

    ``observe`` returns an immutable, current snapshot of the selected work.
    ``empty_verified`` is true ONLY when the complete method (objects,
    functions, custom, classes) AND algorithm have been checked and contain
    no meaningful data. Empty native placeholders are allowed. It must be
    false when any of those sections cannot be inspected reliably.

    ``write_and_commit`` must reject a stale revision, changed target,
    unsafe context, or cancellation/manual activity detected by the adapter
    BEFORE typing. It resolves the field using the supplied fresh snapshot,
    writes through supported UI input and commits using native change/blur.
    It never adds a row: the original application creates its placeholder.
    Rebuilding the UI tree must invalidate old snapshots by increasing the
    revision. Every successful edit must also increase the revision.

    Any exception from an edit means its outcome may be unknown. The executor
    observes once for diagnostics and never retries that edit. Observations
    and native operations must have bounded waits inside the adapter.
    """

    def observe(self) -> ObjectSnapshot: ...

    def write_and_commit(
        self, snapshot: ObjectSnapshot, row_index: int, field: ObjectField, value: str
    ) -> None: ...


class ExecutionStatus(str, Enum):
    FILLED = "filled"
    STOPPED = "stopped"
    FAILED = "failed"


@dataclass(frozen=True)
class VerifiedStep:
    row_index: int
    field: ObjectField
    value: str


@dataclass(frozen=True)
class ExecutionResult:
    status: ExecutionStatus
    message: str
    last_verified_step: VerifiedStep | None = None
    verified_snapshot: ObjectSnapshot | None = None
    diagnostic_snapshot: ObjectSnapshot | None = None
    mutation_attempted: bool = False


class _Cancelled(Exception):
    pass


def _unsafe(snapshot: ObjectSnapshot, target_id: str) -> str | None:
    if snapshot.target_id != target_id:
        return "Изменилась выбранная работа."
    if not snapshot.foreground:
        return "Целевое окно потеряло фокус."
    if not snapshot.context_stable:
        return "Контекст формы изменился или не подтверждён."
    if snapshot.modal_open:
        return "Открыто модальное окно."
    if snapshot.manual_intervention:
        return "Обнаружено ручное вмешательство."
    return None


class ObjectExecutor:
    def __init__(self, adapter: ObjectAdapter):
        self.adapter = adapter

    def run(
        self,
        rows: tuple[ObjectRow, ...],
        *,
        target_id: str,
        cancel: Event | None = None,
    ) -> ExecutionResult:
        """Fill supplied object rows in an otherwise verified-empty work.

        An empty name is unsupported; an all-empty native placeholder belongs
        to the adapter snapshot, not to the input plan. Text is compared
        exactly, including whitespace. Missing/delayed auto placeholders stop
        this narrow scenario safely; there is no fallback Add or write retry.
        """
        verified: ObjectSnapshot | None = None
        diagnostic: ObjectSnapshot | None = None
        step: VerifiedStep | None = None
        attempted = False

        def result(status: ExecutionStatus, message: str) -> ExecutionResult:
            return ExecutionResult(status, message, step, verified, diagnostic, attempted)

        def check_cancel() -> None:
            if cancel is not None and cancel.is_set():
                raise _Cancelled

        def observe() -> ObjectSnapshot:
            nonlocal diagnostic
            check_cancel()
            snapshot = self.adapter.observe()
            diagnostic = snapshot
            check_cancel()
            return snapshot

        # Validate the complete input before even observing the adapter.
        if not isinstance(target_id, str) or not target_id:
            return result(ExecutionStatus.FAILED, "Не задан идентификатор выбранной работы.")
        if not isinstance(rows, tuple) or any(
            not isinstance(row, ObjectRow)
            or any(not isinstance(getattr(row, field), str) for field in ("name", "type", "desc"))
            or row.name == ""
            for row in rows
        ):
            return result(ExecutionStatus.FAILED, "Нужен tuple строк ObjectRow с непустым именем и строковыми полями.")

        try:
            current = observe()
            unsafe = _unsafe(current, target_id)
            if unsafe:
                return result(ExecutionStatus.STOPPED, unsafe)
            if current.empty_verified is not True or current.rows != (ObjectRow(),):
                return result(ExecutionStatus.FAILED, "Пустота всей работы и одна штатная пустая строка не подтверждены.")
            verified = current

            for row_index, row in enumerate(rows):
                for field in ("name", "type", "desc"):
                    value = getattr(row, field)
                    if getattr(current.rows[row_index], field) == value:
                        continue
                    check_cancel()
                    before = current
                    expected = list(before.rows)
                    expected[row_index] = replace(expected[row_index], **{field: value})
                    if field == "name":
                        expected.append(ObjectRow())
                    attempted = True
                    try:
                        self.adapter.write_and_commit(before, row_index, field, value)
                    except Exception as exc:
                        # A write may already have happened. Exactly one fresh
                        # diagnostic observation, never a repeated mutation.
                        detail = type(exc).__name__
                        try:
                            observe()
                        except _Cancelled:
                            raise
                        except Exception as observation_error:
                            detail += "; observe: " + type(observation_error).__name__
                        return result(
                            ExecutionStatus.FAILED,
                            "Результат записи неизвестен (" + detail + "). Возможен частичный ввод; откат не выполнялся.",
                        )
                    current = observe()
                    unsafe = _unsafe(current, target_id)
                    if unsafe:
                        return result(ExecutionStatus.STOPPED, unsafe + " Возможен частичный ввод; откат не выполнялся.")
                    if current.revision <= before.revision or current.rows != tuple(expected):
                        return result(
                            ExecutionStatus.FAILED,
                            "После записи не совпали точные значения, структура или свежая ревизия. Возможен частичный ввод; откат не выполнялся.",
                        )
                    verified = current
                    step = VerifiedStep(row_index, field, value)
            check_cancel()
            return result(ExecutionStatus.FILLED, "Объекты заполнены и проверены. Серверное сохранение не выполнялось.")
        except _Cancelled:
            return result(ExecutionStatus.STOPPED, "Остановлено пользователем. Возможен частичный ввод; откат не выполнялся.")
        except Exception as exc:
            # Do not expose exception payloads: adapters may include private UI
            # dumps. In particular, a failed observe is never retried here.
            return result(ExecutionStatus.FAILED, "Наблюдение не удалось (" + type(exc).__name__ + "). Возможен частичный ввод; откат не выполнялся.")
