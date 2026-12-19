"""Initial-work baseline checks use detached values and preserve their source."""

from copy import deepcopy

import pytest

from avrora_automation.baseline import verify_empty_algorithms, verify_empty_method


@pytest.fixture
def empty_method():
    return {"main": {"objects": [], "functions": [], "custom": []}, "classes": []}


EMPTY_ROWS = {
    "objects": {"name": "", "type": "", "desc": ""},
    "functions": {"name": "", "semantics": ""},
    "custom": {"name": ""},
}


def test_initial_empty_arrays_are_accepted_without_modifying_source(empty_method):
    source = deepcopy(empty_method)
    assert verify_empty_method(empty_method) == ()
    assert verify_empty_algorithms([]) == ()
    assert empty_method == source


@pytest.mark.parametrize("category", EMPTY_ROWS)
@pytest.mark.parametrize("identifier", [None, 1, 34])
def test_one_native_empty_row_with_optional_technical_id(empty_method, category, identifier):
    row = dict(EMPTY_ROWS[category])
    if identifier is not None:
        row["id"] = identifier
    empty_method["main"][category] = [row]
    original = deepcopy(empty_method)
    assert verify_empty_method(empty_method) == ()
    assert empty_method == original


def test_all_three_native_placeholders_can_coexist(empty_method):
    for category, row in EMPTY_ROWS.items():
        empty_method["main"][category] = [{"id": 1, **row}]
    assert verify_empty_method(empty_method) == ()


@pytest.mark.parametrize("root", [None, [], (), True, 0, "", {"classes": []}, {}])
def test_malformed_or_missing_method_root_is_diagnostic(root):
    issues = verify_empty_method(root)
    assert isinstance(issues, tuple) and issues
    assert all(issue.startswith("$.method2") for issue in issues)


@pytest.mark.parametrize("category", EMPTY_ROWS)
@pytest.mark.parametrize("invalid", [None, {}, (), False, "", 0])
def test_table_types_are_not_coerced(empty_method, category, invalid):
    empty_method["main"][category] = invalid
    issues = verify_empty_method(empty_method)
    assert any(f"$.method2.main.{category}" in issue for issue in issues)


@pytest.mark.parametrize("section", ["main", "classes"])
def test_required_method_sections_cannot_be_omitted(empty_method, section):
    del empty_method[section]
    assert any(f"$.method2.{section}" in issue for issue in verify_empty_method(empty_method))


@pytest.mark.parametrize("category", EMPTY_ROWS)
def test_each_main_table_must_be_observed_explicitly(empty_method, category):
    del empty_method["main"][category]
    assert any(f"$.method2.main.{category}" in issue for issue in verify_empty_method(empty_method))


@pytest.mark.parametrize("invalid", [None, [], "", False, 0])
def test_main_types_are_diagnostic(empty_method, invalid):
    empty_method["main"] = invalid
    assert verify_empty_method(empty_method)


@pytest.mark.parametrize("category", EMPTY_ROWS)
def test_multiple_empty_rows_are_not_a_known_baseline(empty_method, category):
    empty_method["main"][category] = [dict(EMPTY_ROWS[category]), dict(EMPTY_ROWS[category])]
    assert verify_empty_method(empty_method)


@pytest.mark.parametrize("category", EMPTY_ROWS)
@pytest.mark.parametrize("invalid", [None, [], "", 1, False])
def test_malformed_row_does_not_mean_placeholder(empty_method, category, invalid):
    empty_method["main"][category] = [invalid]
    assert verify_empty_method(empty_method)


@pytest.mark.parametrize("category,field", [
    (category, field) for category, fields in EMPTY_ROWS.items() for field in fields
])
def test_every_text_field_is_required_without_defaults(empty_method, category, field):
    row = dict(EMPTY_ROWS[category])
    del row[field]
    empty_method["main"][category] = [row]
    assert any(f"$.method2.main.{category}[0].{field}" in issue for issue in verify_empty_method(empty_method))


@pytest.mark.parametrize("invalid", [None, False, 0, [], {}])
@pytest.mark.parametrize("category", EMPTY_ROWS)
def test_null_and_nonstring_text_do_not_mean_empty(empty_method, category, invalid):
    row = dict(EMPTY_ROWS[category], name=invalid)
    empty_method["main"][category] = [row]
    assert verify_empty_method(empty_method)


@pytest.mark.parametrize("content", [" ", "\n", "\t", "0", "&nbsp;", "<br/>", "объект"])
@pytest.mark.parametrize("category", EMPTY_ROWS)
def test_nonempty_text_is_never_trimmed_or_decoded(empty_method, category, content):
    empty_method["main"][category] = [{**EMPTY_ROWS[category], "name": content}]
    assert verify_empty_method(empty_method)


@pytest.mark.parametrize("identifier", [None, False, True, 0, -1, 1.0, "1", [], {}])
def test_invalid_observed_id_is_rejected(empty_method, identifier):
    empty_method["main"]["objects"] = [{**EMPTY_ROWS["objects"], "id": identifier}]
    assert any(".id:" in issue for issue in verify_empty_method(empty_method))


@pytest.mark.parametrize("location", ["method", "main", "objects", "functions", "custom"])
@pytest.mark.parametrize("value", [None, "", [], False])
def test_unknown_keys_fail_closed_even_if_their_values_look_empty(empty_method, location, value):
    if location == "method":
        target = empty_method
    elif location == "main":
        target = empty_method["main"]
    else:
        target = dict(EMPTY_ROWS[location])
        empty_method["main"][location] = [target]
    target["unexpected"] = value
    assert any("unexpected" in issue for issue in verify_empty_method(empty_method))


@pytest.mark.parametrize("location", ["method", "main", "row"])
def test_nonstring_keys_do_not_crash_or_pass(empty_method, location):
    if location == "method":
        target = empty_method
    elif location == "main":
        target = empty_method["main"]
    else:
        target = dict(EMPTY_ROWS["objects"])
        empty_method["main"]["objects"] = [target]
    target[None] = ""
    assert verify_empty_method(empty_method)


@pytest.mark.parametrize("classes", [None, {}, (), False, "", [{}], [{"name": "", "desc": "", "bases": [], "fields": [], "methods": []}]])
def test_classes_require_exactly_empty_array_including_empty_looking_card(empty_method, classes):
    empty_method["classes"] = classes
    assert any("$.method2.classes" in issue for issue in verify_empty_method(empty_method))


@pytest.mark.parametrize("algorithms", [
    None, {}, (), False, 0, "", [None], [{}], [{"unknown": ""}],
    [{"kind": "0", "class": "", "access": "", "name": "", "params": "", "ret": "", "func": "", "algo": []}],
])
def test_algorithm_baseline_never_accepts_existing_cards_or_unknown_shapes(algorithms):
    original = deepcopy(algorithms)
    issues = verify_empty_algorithms(algorithms)
    assert issues and all(issue.startswith("$.algo2") for issue in issues)
    assert algorithms == original


def test_collects_multiple_problems_with_stable_paths(empty_method):
    empty_method["main"]["objects"] = [{"id": True, "name": "", "type": None, "desc": " ", "surprise": ""}]
    empty_method["classes"] = [{}]
    issues = verify_empty_method(empty_method)
    assert len(issues) == 5
    for suffix in (".id:", ".type:", ".desc:", ".surprise:", ".classes:"):
        assert any(suffix in issue for issue in issues)


def test_missing_row_fields_are_not_permissive_placeholders(empty_method):
    empty_method["main"]["objects"] = [{"id": 1}]
    issues = verify_empty_method(empty_method)
    assert len(issues) == 3
