"""Contract tests only: no real window, network or persistence."""

from dataclasses import FrozenInstanceError, replace
from threading import Event

import pytest

from avrora_automation.executor import (
    ExecutionStatus,
    ObjectExecutor,
    ObjectRow,
    ObjectSnapshot,
    VerifiedStep,
)


class FakeAdapter:
    """Rebuilds snapshots after every observation and native edit."""

    def __init__(self):
        self.current = ObjectSnapshot("chosen-work", 0, (ObjectRow(),), True)
        self.observations = 0
        self.writes = []
        self.auto_append = True
        self.after_write = None
        self.on_observe = None
        self.before_write = None

    def observe(self):
        self.observations += 1
        self.current = replace(self.current, revision=self.current.revision + 1)
        if self.on_observe:
            self.on_observe(self)
        return self.current

    def write_and_commit(self, snapshot, row_index, field, value):
        if self.before_write:
            self.before_write(self)
        if snapshot is not self.current:
            raise RuntimeError("stale snapshot: the original tree was rebuilt")
        self.writes.append((snapshot.revision, row_index, field, value))
        rows = list(snapshot.rows)
        rows[row_index] = replace(rows[row_index], **{field: value})
        if field == "name" and self.auto_append:
            rows.append(ObjectRow())
        self.current = replace(snapshot, rows=tuple(rows), revision=snapshot.revision + 1, empty_verified=False)
        if self.after_write:
            self.after_write(self)


def run(adapter, rows=(ObjectRow("cin", "istream", "Ввод"),), cancel=None):
    return ObjectExecutor(adapter).run(rows, target_id="chosen-work", cancel=cancel)


def test_one_row_commits_each_field_then_observes_without_add():
    adapter = FakeAdapter()
    outcome = run(adapter)
    assert outcome.status is ExecutionStatus.FILLED
    assert adapter.current.rows == (ObjectRow("cin", "istream", "Ввод"), ObjectRow())
    assert [(index, field, value) for _, index, field, value in adapter.writes] == [
        (0, "name", "cin"), (0, "type", "istream"), (0, "desc", "Ввод")
    ]
    assert adapter.observations == 4
    assert outcome.last_verified_step == VerifiedStep(0, "desc", "Ввод")
    assert outcome.verified_snapshot == adapter.current


def test_multiple_rows_reuse_only_automatically_created_placeholders():
    adapter = FakeAdapter()
    requested = (ObjectRow("cin", "istream", "Ввод"), ObjectRow("cout", "ostream", "Вывод"))
    outcome = run(adapter, requested)
    assert outcome.status is ExecutionStatus.FILLED
    assert adapter.current.rows == requested + (ObjectRow(),)
    # A fake retaining handles instead of fresh observations would reject the
    # second call. Each edit uses the revision produced by its preceding read.
    assert [revision for revision, *_ in adapter.writes] == [1, 3, 5, 7, 9, 11]
    assert adapter.observations == 7


@pytest.mark.parametrize("section", ["objects", "functions", "custom", "classes", "algorithm", "unknown"])
def test_nonempty_or_uninspected_whole_work_is_rejected_before_write(section):
    adapter = FakeAdapter()
    # The adapter's aggregate flag includes every section, even if objects
    # themselves look empty. False also represents incomplete inspection.
    adapter.current = replace(adapter.current, empty_verified=False)
    outcome = run(adapter)
    assert outcome.status is ExecutionStatus.FAILED
    assert not adapter.writes
    assert not outcome.mutation_attempted


@pytest.mark.parametrize("existing", [(), (ObjectRow(), ObjectRow()), (ObjectRow("mine"),), (ObjectRow(type="int"),)])
def test_exactly_one_empty_native_row_required(existing):
    adapter = FakeAdapter()
    adapter.current = replace(adapter.current, rows=existing)
    outcome = run(adapter)
    assert outcome.status is ExecutionStatus.FAILED
    assert not adapter.writes


@pytest.mark.parametrize("change", [
    {"target_id": "other-work"}, {"foreground": False}, {"context_stable": False},
    {"modal_open": True}, {"manual_intervention": True},
])
@pytest.mark.parametrize("after_edit", [False, True])
def test_context_changes_stop_immediately(change, after_edit):
    adapter = FakeAdapter()
    def alter(fake):
        fake.current = replace(fake.current, **change)
    if after_edit:
        adapter.after_write = alter
    else:
        alter(adapter)
    outcome = run(adapter)
    assert outcome.status is ExecutionStatus.STOPPED
    assert len(adapter.writes) == int(after_edit)
    assert outcome.last_verified_step is None
    assert outcome.mutation_attempted is after_edit


@pytest.mark.parametrize("placeholder_count", [0, 2])
def test_missing_or_duplicate_auto_placeholder_never_triggers_add_or_more_writes(placeholder_count):
    adapter = FakeAdapter()
    adapter.auto_append = False
    def alter(fake):
        fake.current = replace(fake.current, rows=fake.current.rows + (ObjectRow(),) * placeholder_count)
    adapter.after_write = alter
    outcome = run(adapter)
    assert outcome.status is ExecutionStatus.FAILED
    assert len(adapter.writes) == 1
    assert adapter.observations == 2
    assert outcome.last_verified_step is None


def test_delayed_auto_row_stops_without_guessing_or_polling_into_next_write():
    adapter = FakeAdapter()
    adapter.auto_append = False
    def eventually_appears(fake):
        if fake.observations >= 3:
            fake.current = replace(fake.current, rows=fake.current.rows + (ObjectRow(),))
    adapter.on_observe = eventually_appears
    outcome = run(adapter)
    assert outcome.status is ExecutionStatus.FAILED
    assert adapter.observations == 2
    assert len(adapter.writes) == 1


def test_unrelated_previous_row_change_is_detected_with_last_verified_boundary():
    adapter = FakeAdapter()
    def alter(fake):
        if len(fake.writes) == 4:
            fake.current = replace(fake.current, rows=(ObjectRow("manual"),) + fake.current.rows[1:])
    adapter.after_write = alter
    outcome = run(adapter, (ObjectRow("a", "int", "first"), ObjectRow("b", "int", "second")))
    assert outcome.status is ExecutionStatus.FAILED
    assert len(adapter.writes) == 4
    assert outcome.last_verified_step == VerifiedStep(0, "desc", "first")
    assert outcome.verified_snapshot.rows[0] == ObjectRow("a", "int", "first")
    assert outcome.diagnostic_snapshot.rows[0] == ObjectRow("manual")


def test_placeholder_corruption_is_detected_before_next_field():
    adapter = FakeAdapter()
    def alter(fake):
        fake.current = replace(fake.current, rows=(fake.current.rows[0], ObjectRow(desc="manual")))
    adapter.after_write = alter
    outcome = run(adapter)
    assert outcome.status is ExecutionStatus.FAILED
    assert len(adapter.writes) == 1


@pytest.mark.parametrize("exception", [TimeoutError, RuntimeError])
def test_unknown_outcome_after_native_mutation_observes_once_and_never_retries(exception):
    adapter = FakeAdapter()
    def lose_acknowledgement(fake):
        if len(fake.writes) == 2:
            raise exception("private UI dump must not enter the report")
    adapter.after_write = lose_acknowledgement
    outcome = run(adapter)
    assert outcome.status is ExecutionStatus.FAILED
    assert len(adapter.writes) == 2
    assert adapter.observations == 3
    assert outcome.last_verified_step == VerifiedStep(0, "name", "cin")
    assert outcome.verified_snapshot.rows[0].type == ""
    assert outcome.diagnostic_snapshot.rows[0].type == "istream"
    assert "private UI dump" not in outcome.message
    assert "откат" in outcome.message


def test_stale_snapshot_rejected_by_adapter_is_not_reused():
    adapter = FakeAdapter()
    def rebuild_before_commit(fake):
        fake.current = replace(fake.current, revision=fake.current.revision + 1)
    adapter.before_write = rebuild_before_commit
    outcome = run(adapter)
    assert outcome.status is ExecutionStatus.FAILED
    assert not adapter.writes
    assert adapter.observations == 2
    assert outcome.mutation_attempted


def test_post_edit_observation_failure_is_not_retried():
    adapter = FakeAdapter()
    def fail_second_observation(fake):
        if fake.observations == 2:
            raise TimeoutError("UI tree unavailable")
    adapter.on_observe = fail_second_observation
    outcome = run(adapter)
    assert outcome.status is ExecutionStatus.FAILED
    assert adapter.observations == 2
    assert len(adapter.writes) == 1
    assert outcome.last_verified_step is None


def test_initial_observation_failure_is_not_retried():
    adapter = FakeAdapter()
    adapter.on_observe = lambda _: (_ for _ in ()).throw(TimeoutError())
    outcome = run(adapter)
    assert outcome.status is ExecutionStatus.FAILED
    assert adapter.observations == 1
    assert not adapter.writes
    assert not outcome.mutation_attempted


def test_failed_diagnostic_observation_is_not_retried():
    adapter = FakeAdapter()
    adapter.after_write = lambda _: (_ for _ in ()).throw(TimeoutError())
    adapter.on_observe = lambda fake: (_ for _ in ()).throw(TimeoutError()) if fake.observations == 2 else None
    outcome = run(adapter)
    assert outcome.status is ExecutionStatus.FAILED
    assert adapter.observations == 2
    assert len(adapter.writes) == 1


def test_exact_whitespace_and_special_characters_round_trip():
    adapter = FakeAdapter()
    requested = (ObjectRow("  имя &<>\"  ", " тип ", " строка\n\t&amp; <br/> "),)
    outcome = run(adapter, requested)
    assert outcome.status is ExecutionStatus.FILLED
    assert outcome.verified_snapshot.rows == requested + (ObjectRow(),)


def test_trim_by_native_form_is_detected_instead_of_normalized():
    adapter = FakeAdapter()
    def trim(fake):
        rows = list(fake.current.rows)
        rows[0] = replace(rows[0], name=rows[0].name.strip())
        fake.current = replace(fake.current, rows=tuple(rows))
    adapter.after_write = trim
    outcome = run(adapter, (ObjectRow(" cin "),))
    assert outcome.status is ExecutionStatus.FAILED
    assert len(adapter.writes) == 1


def test_cancel_before_first_observation_does_nothing():
    adapter = FakeAdapter()
    cancel = Event()
    cancel.set()
    outcome = run(adapter, cancel=cancel)
    assert outcome.status is ExecutionStatus.STOPPED
    assert adapter.observations == 0
    assert not adapter.writes


@pytest.mark.parametrize("observation_number", [1, 2, 3, 4])
def test_cancel_after_each_observation_checks_event_before_accepting_result(observation_number):
    adapter = FakeAdapter()
    cancel = Event()
    def cancel_after_read(fake):
        if fake.observations == observation_number:
            cancel.set()
    adapter.on_observe = cancel_after_read
    outcome = run(adapter, cancel=cancel)
    assert outcome.status is ExecutionStatus.STOPPED
    assert adapter.observations == observation_number
    assert len(adapter.writes) == observation_number - 1
    if observation_number <= 2:
        assert outcome.last_verified_step is None
    else:
        assert outcome.last_verified_step.field == ("name" if observation_number == 3 else "type")


def test_cancel_during_write_prevents_following_observation_and_more_writes():
    adapter = FakeAdapter()
    cancel = Event()
    adapter.after_write = lambda _: cancel.set()
    outcome = run(adapter, cancel=cancel)
    assert outcome.status is ExecutionStatus.STOPPED
    assert len(adapter.writes) == 1
    assert adapter.observations == 1
    assert outcome.last_verified_step is None


def test_empty_plan_performs_preflight_but_no_mutation():
    adapter = FakeAdapter()
    outcome = run(adapter, ())
    assert outcome.status is ExecutionStatus.FILLED
    assert adapter.observations == 1
    assert not adapter.writes


@pytest.mark.parametrize("invalid", [[ObjectRow("a")], (ObjectRow(),), ("not a row",)])
def test_invalid_plan_fails_before_adapter_access(invalid):
    adapter = FakeAdapter()
    outcome = run(adapter, invalid)
    assert outcome.status is ExecutionStatus.FAILED
    assert adapter.observations == 0
    assert not adapter.writes


def test_unchanged_revision_is_not_a_verified_commit():
    adapter = FakeAdapter()
    def reset_revision(fake):
        fake.current = replace(fake.current, revision=-0)
    adapter.after_write = reset_revision
    outcome = run(adapter)
    assert outcome.status is ExecutionStatus.FAILED
    assert outcome.last_verified_step is None


def test_snapshot_and_nested_rows_are_immutable():
    snapshot = FakeAdapter().current
    with pytest.raises(FrozenInstanceError):
        snapshot.target_id = "other"
    with pytest.raises(FrozenInstanceError):
        snapshot.rows[0].name = "other"
    with pytest.raises(TypeError):
        replace(snapshot, rows=[ObjectRow()])
    with pytest.raises(TypeError):
        replace(snapshot, empty_verified=None)
