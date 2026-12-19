"""Timing hints must never replace a read or a confirmed save in Avrora."""

from copy import deepcopy
from dataclasses import replace
from pathlib import Path
from types import SimpleNamespace

import pytest

from avrora_automation.estimates import WorkHistory, plan, totals
from avrora_automation.model import load_document, parse_document
from avrora_automation.runtime import AutomationError, RunState, SECTION_ORDER
from avrora_automation.text_progress import TextProgress, estimate_minutes
from test_interactive_session import Client


@pytest.fixture
def doc():
    source = Path(__file__).parents[2] / "fixtures" / "regression-changes.json"
    result = load_document(source)
    assert result.ok
    return result.document


def changed(doc):
    raw = deepcopy(doc.raw)
    raw["algo2"][0]["algo"][0]["actions"] = "новое действие"
    raw["algo2"].reverse()
    raw["method2"]["classes"][0]["desc"] = "пример"
    raw["tests"][0]["comment"] = "тест"
    raw["code"]["files"][0]["content"] += "// example"
    result = parse_document(raw)
    assert result.ok
    return result.document


def test_cost_of_small_changes(doc):
    full, _ = totals(plan(doc, SECTION_ORDER, None))
    same, seconds = totals(plan(doc, SECTION_ORDER, doc))
    assert same == 0 and seconds > 0
    assert estimate_minutes(same, seconds) and estimate_minutes(full) != estimate_minutes(same, seconds)
    updated = changed(doc)
    for section, chars in (("method", len("пример")), ("tests", len("тест")),
                           ("algorithm", len("новое действие")),
                           ("source", len(updated.files[0].content.replace("\r\n", "\n")))):
        assert totals(plan(updated, (section,), doc))[0] == chars
    assert totals(plan(updated, SECTION_ORDER, doc))[0] < full
    missing = parse_document({"version": 1, "algo2": []}).document
    assert totals(plan(missing, SECTION_ORDER, doc))[0] == 0


def test_history_merges_only_saved_sections(tmp_path, doc):
    path = tmp_path / "history.json"
    h = WorkHistory(path)
    h.remember("ПВ_2 Работа", "файл", doc, ("algorithm", "method"))
    assert totals(plan(doc, ("tests",), h.lookup("файл")))[0] > 0
    h.remember("Задание ПВ.2 Работа", "файл", changed(doc), ("algorithm",))
    h = WorkHistory(path)
    prior = h.lookup("ПВ_2")
    assert set(prior.raw) == {"version", "algo2", "method2"}
    assert prior.algorithms == changed(doc).algorithms and prior.method == doc.method
    assert h.lookup("файл") is prior and not h.lookup("файл", confirmed=True)
    assert h.lookup("ПВ_2 Работа", confirmed=True) is prior
    assert h.lookup("ПВ_2 Другая", confirmed=True) is None
    h.remember("ПВ_2 Другая", "файл", doc, ("tests",))
    assert h.lookup("ПВ_2") is None and h.lookup("файл") is None
    path.write_text("{", encoding="utf-8")
    broken = WorkHistory(path)
    assert broken.warning and broken.lookup("ПВ_2 Работа") is None


def test_history_needs_a_confirmed_save(tmp_path, doc):
    path = tmp_path / "history.json"
    h = WorkHistory(path)
    c = Client()
    c.controller.history = h
    req = replace(c.request_for("3.1"), document=doc, sections=("algorithm",))
    c.failure = ("save", AutomationError("offline"))
    c.controller.start(req)
    assert c.wait("question").choices == ("retry",)
    assert not path.exists()
    c.controller.resume()
    assert c.result().status == RunState.COMPLETED
    assert WorkHistory(path).lookup(c.entries[0], confirmed=True).algorithms == doc.algorithms
    c.controller.start(req)
    assert c.result().status == RunState.COMPLETED
    assert c.history.count(("algorithm", c.entries[0])) == 2
    assert any(e.kind == "fraction" and e.estimate for e in c.events)


def test_failed_history_write_does_not_repeat_save(tmp_path, doc):
    c = Client()
    c.controller.history = WorkHistory(tmp_path)
    c.controller.start(replace(c.request_for("3.1"), document=doc, sections=("algorithm",)))
    result = c.result()
    assert result.status == RunState.COMPLETED
    assert any("историю" in msg for msg in result.warnings)
    assert c.history.count(("save", c.entries[0])) == 1


def test_actual_typing_adjusts_rate_and_overrules_history(doc, monkeypatch):
    clock = [0.]
    monkeypatch.setattr("avrora_automation.text_progress.monotonic", lambda: clock[0])
    request = SimpleNamespace(document=doc, sections=("source",))
    meter = TextProgress(request, lambda n: None)
    meter.costs = plan(doc, request.sections, doc)
    assert meter.remaining()[0] == 0
    meter.begin(doc.files[0])
    for i in range(18):
        clock[0] += 10 if i == 5 else .2
        meter.character()
    assert meter.rate == pytest.approx(8.75)
    assert meter.remaining()[0] == meter.pending - 18
    meter.finish()
    assert meter.remaining()[0] == 0
