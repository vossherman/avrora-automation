"""Offline schema and codec regression tests; no window or network dependency."""

from copy import deepcopy
from dataclasses import FrozenInstanceError
import json
from pathlib import Path

import pytest

from avrora_automation.model import decode_text, encode_text, is_placeholder, load_document, parse_document


FIXTURES = Path(__file__).resolve().parents[2] / "fixtures"


@pytest.fixture
def coverage():
    return json.loads((FIXTURES / "coverage.method-algo.json").read_text(encoding="utf-8"))


def codes(result):
    return {(item.path, item.code) for item in result.diagnostics}


def test_invalid_function_counts_and_preservation():
    source = json.loads((FIXTURES / "invalid-hidden-fields.json").read_text(encoding="utf-8"))
    result = load_document(FIXTURES / "invalid-hidden-fields.json")
    assert not result.ok
    assert result.document.raw == source
    assert result.document.method == source["method2"]
    assert result.document.algorithms == tuple(source["algo2"])
    assert {key: result.document.counts[key] for key in ("objects", "functions", "custom", "classes", "algorithms", "rows", "placeholders")} == {
        "objects": 2, "functions": 2, "custom": 0, "classes": 0, "algorithms": 5, "rows": 19, "placeholders": 1}
    for index in range(1, 5):
        assert (f"$.algo2[{index}].class", "hidden_field") in codes(result)
        assert source["algo2"][index]["kind"] == "0"


def test_coverage_valid(coverage):
    result = parse_document(coverage)
    assert result.ok, result.diagnostics
    assert result.document.counts["classes"] == 2
    assert result.document.counts["rows"] == 7
    assert result.document.counts["steps"] == 6
    assert decode_text(result.document.algorithms[3]["algo"][0]["predicate"]) == "value < 0"


def test_model_detached_and_record_frozen(coverage):
    result = parse_document(coverage)
    coverage["method2"]["classes"][0]["name"] = "MUTATED"
    assert result.document.method["classes"][0]["name"] == "Base"
    result.document.method["classes"][0]["name"] = "LOCAL"
    assert result.document.raw["method2"]["classes"][0]["name"] == "Base"
    with pytest.raises(FrozenInstanceError):
        result.document.raw = {}


@pytest.mark.parametrize("data", ["{", "{} trailing", "{\"a\":NaN}", "{\"a\":Infinity}", b"\xff", "/*comment*/{}"])
def test_strict_json_rejections(data):
    result = parse_document(data)
    assert not result.ok and result.document is None
    assert not result.without_reference_checks().ok
    assert result.diagnostics[0].code == "json_parse"


def test_duplicate_keys_full_path(coverage):
    raw = json.dumps(coverage).replace('"name": "demo"', '"name": "demo", "name": "other"', 1)
    result = parse_document(raw)
    assert not result.ok and result.document is not None
    assert ("$.method2.main.objects[0].name", "duplicate_key") in codes(result)


@pytest.mark.parametrize("data", [None, [], True, 4, "null"])
def test_root_must_be_object(data):
    result = parse_document(data)
    assert not result.ok and result.document is None


def test_empty_arrays_are_valid():
    result = parse_document({"version": 1, "method2": {"main": {"objects": [], "functions": [], "custom": []}, "classes": []}, "algo2": []})
    assert result.ok
    assert all(count == 0 for count in result.document.counts.values())


def test_empty_and_partial_method_records(coverage):
    coverage["method2"]["main"]["custom"] = [{"id": 1, "name": ""}]
    coverage["method2"]["main"]["objects"].append({"id": 2, "name": "", "type": "int", "desc": ""})
    result = parse_document(coverage)
    assert not result.ok
    assert result.document.counts["custom"] == 0
    assert result.document.counts["placeholders"] == 1
    assert result.document.counts["objects"] == 2
    assert ("$.method2.main.objects[1].name", "empty") in codes(result)
    assert is_placeholder({"id": 1, "name": ""}, "custom")
    assert not is_placeholder({"id": 1, "name": "", "type": "int"}, "objects")


@pytest.mark.parametrize("key,value", [("kind", True), ("kind", False), ("kind", 1.0), ("kind", "01"), ("kind", None), ("name", 4), ("algo", {}), ("access", []), ("class", {})])
def test_invalid_card_types_do_not_coerce_or_crash(coverage, key, value):
    coverage["algo2"][1][key] = value
    result = parse_document(coverage)
    assert not result.ok
    assert any(item.path.startswith("$.algo2[1]." + key) for item in result.diagnostics)
    assert result.document.raw == coverage


@pytest.mark.parametrize("key,value", [("id", True), ("no", "1"), ("next", 0), ("next", "01"), ("next", " 1"), ("next", "-1"), ("actions", None)])
def test_invalid_row_types_and_target_format(coverage, key, value):
    coverage["algo2"][0]["algo"][0][key] = value
    assert not parse_document(coverage).ok


def test_kind_numeric_supported_without_changing_raw(coverage):
    for card in coverage["algo2"]:
        card["kind"] = int(card["kind"])
    result = parse_document(coverage)
    assert result.ok
    assert type(result.document.algorithms[0]["kind"]) is int


def test_missing_and_unknown_fields_have_paths(coverage):
    del coverage["algo2"][0]["params"]
    coverage["method2"]["main"]["objects"][0]["unexpected"] = "kept"
    result = parse_document(coverage)
    assert ("$.algo2[0].params", "required") in codes(result)
    assert ("$.method2.main.objects[0].unexpected", "unknown_field") in codes(result)
    assert result.document.raw == coverage


@pytest.mark.parametrize("field", ["task_text", "mxGraphScheme"])
def test_ignored_fields_reported_and_not_copied_to_editable_model(coverage, field):
    coverage[field] = {"secret": "opaque content"}
    result = parse_document(coverage)
    assert result.ok
    assert ("$." + field, "ignored_field") in codes(result)
    assert next(item for item in result.diagnostics if item.path == "$." + field).severity == "info"
    assert field in result.document.raw and field not in result.document.method
    assert all(field not in card for card in result.document.algorithms)


@pytest.mark.parametrize("visible", ["Русский / latin", "\"one\" 'two' & < >", "literal &lt;", "a\nb\n", "a\r\nb", "literal <br/>", "&amp;lt;"])
def test_codec_roundtrip_once(visible):
    assert decode_text(encode_text(visible)) == visible


def test_codec_order_and_original_apostrophe():
    assert decode_text("&amp;lt;<br/>&lt;br/&gt;") == "&lt;\n<br/>"
    assert encode_text("'\"&<>\n") == "'&quot;&amp;&lt;&gt;<br/>"
    assert encode_text("&lt;") == "&amp;lt;"


@pytest.mark.parametrize("markup", ["<b>text</b>", "<script>alert(1)</script>", "<br>", "<br />", "<BR/>", "<!-- comment -->"])
def test_unknown_raw_tags_block_import(coverage, markup):
    coverage["algo2"][0]["algo"][0]["actions"] = markup
    result = parse_document(coverage)
    assert ("$.algo2[0].algo[0].actions", "unsupported_markup") in codes(result)
    with pytest.raises(ValueError):
        decode_text(markup)


def test_escaped_tags_are_literal_text(coverage):
    coverage["algo2"][0]["algo"][0]["actions"] = "&lt;b&gt;literal&lt;/b&gt;"
    assert parse_document(coverage).ok
    assert decode_text("&lt;b&gt;literal&lt;/b&gt;") == "<b>literal</b>"


@pytest.mark.parametrize("edit,expected", [
    (lambda card: card.update(kind="0"), "hidden_field"),
    (lambda card: card.update(kind="1", name="Demo"), "kind_name"),
    (lambda card: card.update(kind="2", name="wrong"), "kind_name"),
    (lambda card: card.update(kind="3", name="~Demo", ret="int"), "hidden_field"),
    (lambda card: card.update(access=""), "access"),
    (lambda card: card.update(**{"class": "Missing"}), "unknown_class"),
])
def test_kind_class_access_contradictions(coverage, edit, expected):
    edit(coverage["algo2"][1])
    result = parse_document(coverage)
    assert not result.ok and expected in {item.code for item in result.diagnostics}
    relaxed = result.without_reference_checks()
    assert not relaxed.ok
    expected_severity = "warning" if expected == "unknown_class" else "error"
    assert next(d.severity for d in relaxed.diagnostics if d.code == expected) == expected_severity


def test_relaxed_references_warn_about_external_base_and_undeclared_method(coverage):
    coverage["method2"]["classes"][1]["bases"][0]["name"] = "ExternalBase"
    coverage["algo2"][3]["name"] = "externalMethod"
    strict = parse_document(coverage)
    relaxed = strict.without_reference_checks()
    assert not strict.ok and relaxed.ok
    assert relaxed.document is strict.document and relaxed.document.raw == coverage
    for code in ("unknown_class", "undeclared_method"):
        assert next(d.severity for d in strict.diagnostics if d.code == code) == "error"
        assert next(d.severity for d in relaxed.diagnostics if d.code == code) == "warning"


def test_cycles_backward_and_end_zero_are_valid(coverage):
    coverage["algo2"][0]["algo"][1]["next"] = "1"
    assert parse_document(coverage).ok
    coverage["algo2"][0]["algo"][0]["next"] = "1"
    assert parse_document(coverage).ok


@pytest.mark.parametrize("change,expected", [
    (lambda rows: rows[0].update(next="999"), "next_target"),
    (lambda rows: rows[0].update(__rowspan={"no": 3}), "rowspan"),
    (lambda rows: rows[0].update(__rowspan={"no": True}), "rowspan"),
    (lambda rows: rows[0].update(__rowspan=None), "rowspan"),
    (lambda rows: rows[1].update(__rowspan={"no": 2}), "rowspan"),
    (lambda rows: rows[0].pop("__rowspan"), "rowspan"),
    (lambda rows: rows[1].update(no=3), "step_order"),
    (lambda rows: rows[2].update(no=1), "rowspan"),
    (lambda rows: rows[0].update(predicate=""), "branch_predicate"),
    (lambda rows: rows[1].update(predicate="other condition"), "branch_terminal_predicate"),
])
def test_step_group_and_rowspan_failures(coverage, change, expected):
    change(coverage["algo2"][3]["algo"])
    result = parse_document(coverage)
    assert not result.ok and expected in {item.code for item in result.diagnostics}


def test_noncontiguous_groups_and_three_branches_block(coverage):
    rows = coverage["algo2"][3]["algo"]
    rows.append({"id": 3, "no": 1, "predicate": "", "actions": "branch three", "next": "0", "comment": ""})
    assert "step_group" in {item.code for item in parse_document(coverage).diagnostics}
    rows[0]["__rowspan"]["no"] = 3
    rows[2]["no"] = 1
    rows.pop()
    assert "unsupported_branch_count" in {item.code for item in parse_document(coverage).diagnostics}


def test_duplicates_and_overloads_fail_closed(coverage):
    card = deepcopy(coverage["algo2"][3])
    card["params"] = "int other"
    coverage["algo2"].append(card)
    coverage["method2"]["classes"][1]["methods"].append({"id": 4, "name": "update", "semantics": "overloaded"})
    result = parse_document(coverage)
    assert ("$.algo2[4]", "duplicate_algorithm") in codes(result)
    assert ("$.method2.classes[1].methods[3].name", "duplicate_name") in codes(result)


def test_trailing_placeholder_allowed_but_not_interior(coverage):
    rows = coverage["algo2"][0]["algo"]
    rows.append({"id": 2, "no": 3, "predicate": "", "actions": "", "next": "", "comment": ""})
    result = parse_document(coverage)
    assert result.ok and result.document.counts["rows"] == 7
    rows[1]["actions"] = rows[1]["next"] = ""
    assert "placeholder_position" in {item.code for item in parse_document(coverage).diagnostics}


@pytest.mark.parametrize("value", [float("nan"), float("inf"), object(), (1, 2)])
def test_python_non_json_values_rejected(coverage, value):
    coverage["code"] = value
    result = parse_document(coverage)
    assert not result.ok and result.document is None


def test_cyclic_python_object_rejected(coverage):
    coverage["code"] = coverage
    assert not parse_document(coverage).ok


def test_read_error_is_diagnostic(tmp_path):
    result = load_document(tmp_path / "missing.json")
    assert result.document is None and result.diagnostics[0].code == "file_read"


def test_utf8_bom_is_accepted(coverage):
    assert parse_document(b"\xef\xbb\xbf" + json.dumps(coverage).encode()).ok


def test_old_input_missing_tests_and_files_is_distinct_from_empty(coverage):
    old = parse_document(coverage)
    assert old.ok
    assert old.document.tests is None and old.document.files is None
    assert ("$.tests", "tests_missing") in codes(old)
    assert "tests" not in old.document.raw and "code" not in old.document.raw
    coverage.update(tests=[], code={"version": 1, "folders": [], "files": []})
    empty = parse_document(coverage)
    assert empty.ok
    assert empty.document.tests == () and empty.document.files == ()
    assert empty.document.counts["tests"] == empty.document.counts["files"] == 0
    assert not any(d.path == "$.tests" for d in empty.diagnostics)


def test_code_without_files_keeps_missing_and_native_metadata(coverage):
    coverage["code"] = {"version": 7, "folders": [{"id": 12, "name": "Исходники"}]}
    result = parse_document(coverage)
    assert result.ok and result.document.files is None
    assert result.document.raw["code"] == coverage["code"]


def test_three_tests_keep_exact_text_empty_input_and_no_html_codec(coverage):
    tests = [
        {"input": "", "output": "  Русский &lt; <br/>\n\n", "comment": "без ввода"},
        {"input": "  -2\n3\n", "output": "<b>literal</b>\\n\n"},
        {"input": "4\r\n\r\n ", "output": "&amp;lt;\r\n", "comment": ""},
    ]
    coverage["tests"] = deepcopy(tests)
    result = parse_document(json.dumps(coverage, ensure_ascii=False).encode("utf-8"))
    assert result.ok, result.diagnostics
    assert result.document.counts["tests"] == 3
    assert "insufficient_tests" not in {d.code for d in result.diagnostics}
    for actual, expected in zip(result.document.tests, tests):
        assert actual.input == expected["input"]
        assert actual.output == expected["output"]
        assert actual.comment == expected.get("comment")
    coverage["tests"][0]["output"] = "mutated"
    assert result.document.raw["tests"] == tests
    assert result.document.tests[0].input == ""
    with pytest.raises(FrozenInstanceError):
        result.document.tests[0].output = "mutated"


@pytest.mark.parametrize("value", [None, {}, "", 3, True])
def test_tests_container_type_is_not_coerced(coverage, value):
    coverage["tests"] = value
    result = parse_document(coverage)
    assert not result.ok
    assert ("$.tests", "type") in codes(result)
    assert result.document.raw["tests"] == value
    assert result.document.tests is not None


@pytest.mark.parametrize("row,path,code", [
    ({"output": "ok"}, "input", "required"),
    ({"input": ""}, "output", "required"),
    ({"input": 0, "output": "ok"}, "input", "type"),
    ({"input": "", "output": None}, "output", "type"),
    ({"input": "", "output": "ok", "comment": None}, "comment", "type"),
    ({"input": "", "output": "ok", "unexpected": "keep"}, "unexpected", "unknown_field"),
    ({"input": "x\ty", "output": "ok"}, "input", "unsupported_tab"),
    ({"input": "", "output": "x\ty"}, "output", "unsupported_tab"),
])
def test_test_record_diagnostics_keep_original(coverage, row, path, code):
    coverage["tests"] = [row]
    result = parse_document(coverage)
    assert not result.ok
    assert ("$.tests[0]." + path, code) in codes(result)
    assert result.document.raw["tests"] == [row]
    assert result.document.tests == ()


def test_files_preserve_source_order_text_and_metadata(coverage):
    code = {"version": 1, "folders": [{"id": 1, "name": "Source Files"}], "files": [
        {"name": "main.cpp", "folder": 1, "folder_name": "Source Files", "content": '#include "a.h"\n\t// &lt; <br/> Русский\n'},
        {"name": "a.h", "folder": 0, "folder_name": "Header Files", "content": " \r\n"},
    ]}
    coverage["code"] = deepcopy(code)
    result = parse_document(coverage)
    assert result.ok, result.diagnostics
    assert result.document.counts["files"] == 2
    assert [f.name for f in result.document.files] == ["main.cpp", "a.h"]
    first = result.document.files[0]
    assert (first.folder, first.folder_name, first.content) == (1, "Source Files", code["files"][0]["content"])
    coverage["code"]["files"][0]["content"] = "mutated"
    assert result.document.raw["code"] == code
    result.document.raw["code"]["files"][0]["content"] = "raw mutation"
    assert first.content == code["files"][0]["content"]
    with pytest.raises(FrozenInstanceError):
        first.name = "other.cpp"


@pytest.mark.parametrize("name", ["", ".", "..", "../main.cpp", "dir\\main.cpp", "C:\\a.cpp", "/a.cpp", "bad:name", "NUL", "con.cpp", "LPT1.h", "bad. ", "bad.", "bad\x00.cpp", "bad\n.cpp"])
def test_unsafe_filenames_are_rejected_without_rewriting(coverage, name):
    coverage["code"] = {"files": [{"name": name, "folder": 1, "folder_name": "Source Files", "content": ""}]}
    result = parse_document(coverage)
    assert not result.ok
    assert ("$.code.files[0].name", "unsafe_filename") in codes(result)
    assert result.document.raw == coverage


def test_duplicate_filenames_are_case_insensitive_even_across_folders(coverage):
    coverage["code"] = {"files": [
        {"name": "a.cpp", "folder": 1, "folder_name": "Source Files", "content": "a"},
        {"name": "A.CPP", "folder": 0, "folder_name": "Header Files", "content": "b"},
    ]}
    result = parse_document(coverage)
    assert not result.ok
    assert ("$.code.files[1].name", "duplicate_filename") in codes(result)
    assert result.document.raw == coverage


@pytest.mark.parametrize("field,value", [("name", 3), ("content", None), ("folder", "1"), ("folder", True), ("folder_name", 1)])
def test_source_file_types_are_not_coerced(coverage, field, value):
    row = {"name": "main.cpp", "folder": 1, "folder_name": "Source Files", "content": ""}
    row[field] = value
    coverage["code"] = {"files": [row]}
    result = parse_document(coverage)
    assert not result.ok
    assert ("$.code.files[0]." + field, "type") in codes(result)
    assert result.document.files == ()
    assert result.document.raw == coverage


def test_unknown_root_fields_and_version_survive(coverage):
    coverage.update(version=9, extension={"opaque": [1, 2, 3]})
    result = parse_document(coverage)
    assert not result.ok
    assert ("$.version", "version") in codes(result)
    assert ("$.extension", "unknown_field") in codes(result)
    assert result.document.raw == coverage


def test_full_coverage_fixture_exercises_every_supported_structure():
    from pathlib import Path
    from avrora_automation.model import load_document
    result = load_document(Path(__file__).resolve().parents[2] / "fixtures" / "full-coverage.json")
    assert result.ok
    doc = result.document
    assert {a["kind"] for a in doc.algorithms} == {"0", "1", "2", "3"}
    bases = [b for c in doc.method["classes"] for b in c["bases"]]
    assert {b["is_virtual"] for b in bases} == {True, False}
    assert {f["mod"] for c in doc.method["classes"] for f in c["fields"]} == {"private", "protected", "public"}
    rows = [r for a in doc.algorithms for r in a["algo"]]
    assert any("__rowspan" in r for r in rows)                      # branching
    assert any(int(r["next"]) and int(r["next"]) < r["no"] for r in rows)  # loop back
    assert any("<br/>" in r["actions"] for r in rows)                # multiline action
    assert any(f.name.endswith(".h") for f in doc.files) and len(doc.tests) >= 3
