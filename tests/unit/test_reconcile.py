from copy import deepcopy
from dataclasses import FrozenInstanceError

import pytest

from avrora_automation.reconcile import predict_auto_cards, reconcile_algorithm_cards


def card(name, kind=1, cls="Counter", **fields):
    return dict(kind=kind, **{"class": cls}, name=name, **fields)


def method(*names, cls="Counter"):
    return {"classes": [{"name": cls, "methods": [{"name": name} for name in names]}]}


def test_auto_cards_reused_and_repeat_show_creates_nothing():
    data = method("Counter", "~Counter", "update", "")
    identities = predict_auto_cards(data)
    assert identities == ((2, "Counter", "Counter"), (3, "Counter", "~Counter"), (1, "Counter", "update"))
    observed = [card(name, kind, cls) for kind, cls, name in identities]
    result = reconcile_algorithm_cards(observed, observed)
    assert result.ready and result.matches == ((0, 0), (1, 1), (2, 2))
    assert predict_auto_cards(data, observed) == ()
    assert predict_auto_cards(data, observed[:1]) == identities[1:]


def test_class_and_method_order_is_preserved_without_mutating_input():
    data = {"classes": [method(" update ")["classes"][0], method("Other", cls="Other")["classes"][0]]}
    before = deepcopy(data)
    assert predict_auto_cards(data) == ((1, "Counter", "update"), (2, "Other", "Other"))
    assert data == before


def test_main_first_source_does_not_claim_auto_order_is_ready():
    desired = [card("main", 0, ""), card("Counter", 2), card("~Counter", 3), card("update")]
    observed = desired[1:] + desired[:1]
    result = reconcile_algorithm_cards(desired, observed)
    assert result.matches == ((0, 3), (1, 0), (2, 1), (3, 2))
    assert not result.order_matches and not result.ready
    assert not result.missing and not result.unexpected and not result.errors


def test_duplicate_observed_is_ambiguous_without_parameter_guessing():
    desired = [card("update", params="int a")]
    observed = [card("update", params="int a"), card("update", params="double a")]
    result = reconcile_algorithm_cards(desired, observed)
    assert result.ambiguous == ((1, "Counter", "update"),)
    assert result.matches == () and not result.ready
    with pytest.raises(ValueError, match="Duplicate/overload"):
        predict_auto_cards(method("update"), observed)


def test_duplicate_desired_fails_closed():
    result = reconcile_algorithm_cards([card("update"), card("update")], [card("update")])
    assert result.ambiguous and not result.matches and not result.order_matches
    with pytest.raises(ValueError, match="duplicate/overloaded"):
        predict_auto_cards(method("update", " update "))


def test_missing_and_unexpected_are_explicit():
    result = reconcile_algorithm_cards([card("update")], [card("other")])
    assert result.missing == ((1, "Counter", "update"),)
    assert result.unexpected == (0,) and not result.ready
    assert predict_auto_cards(method("update"), [card("other")]) == result.missing


def test_placeholders_are_excluded_but_source_indices_preserved():
    placeholder = {"kind": "0", "class": "", "name": "", "algo": []}
    result = reconcile_algorithm_cards([placeholder, card("update")], [card("update"), placeholder])
    assert result.ready and result.matches == ((1, 0),)
    assert reconcile_algorithm_cards([placeholder], []).ready


@pytest.mark.parametrize("invalid", [card("Counter"), card("wrong", 2), card("wrong", 3),
                                      card("update", True), card(" update"), card("main", 0),
                                      {"kind": 1, "class": "", "name": ""}, None])
def test_invalid_identity_is_diagnosed_without_repair(invalid):
    before = deepcopy(invalid)
    result = reconcile_algorithm_cards([invalid], [])
    assert result.errors and not result.ready and not result.matches
    assert invalid == before


def test_constructor_and_destructor_name_must_agree_and_string_kinds_work():
    result = reconcile_algorithm_cards([card("Counter", "2"), card("~Counter", "3")],
                                       [card("Counter", 2), card("~Counter", 3)])
    assert result.ready


def test_prediction_rejects_uncommitted_class_names_and_duplicate_classes():
    with pytest.raises(ValueError, match="already committed"):
        predict_auto_cards(method("Counter", cls=" Counter "))
    with pytest.raises(ValueError, match="duplicate class"):
        predict_auto_cards({"classes": method("update")["classes"] * 2})


def test_prediction_ignores_empty_rows_and_does_not_generate_main_functions():
    data = {"classes": [{"name": "", "desc": "", "methods": []}],
            "main": {"functions": [{"name": "main", "semantics": "entry"}]}}
    assert predict_auto_cards(data) == ()


def test_result_is_immutable():
    result = reconcile_algorithm_cards([card("update")], [card("update")])
    with pytest.raises(FrozenInstanceError):
        result.order_matches = False
