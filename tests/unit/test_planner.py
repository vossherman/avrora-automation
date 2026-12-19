import copy
from pathlib import Path

from avrora_automation.model import load_document, parse_document
from avrora_automation.planner import build_plan


FIXTURES = Path(__file__).resolve().parents[2] / "fixtures"


def test_invalid_function_input_has_no_mutating_plan():
    result = load_document(FIXTURES / "invalid-hidden-fields.json")
    plan = build_plan(result)
    assert not plan.ready
    assert not plan.operations
    assert plan.blocked_by


def test_coverage_orders_method_before_auto_cards_and_transitions_after_structure():
    result = load_document(FIXTURES / "coverage.method-algo.json")
    assert result.ok, result.diagnostics
    plan = build_plan(result)
    assert plan.ready and not plan.live_ready
    actions = [op.action for op in plan.operations]
    assert actions.index("verify_method") < actions.index("open_and_observe_auto_cards")
    for i in range(4):
        operations = [op for op in plan.operations if op.path.startswith(f"$.algo2[{i}]")]
        assert operations[-1].action == "set_final_transitions"
        assert list(operations[1].expected)[0] == "kind"
    assert not any(op.action in ("save", "submit", "generate_code") for op in plan.operations)


def test_method_algorithm_plan_does_not_embed_other_section_payloads():
    raw = copy.deepcopy(load_document(FIXTURES / "coverage.method-algo.json").document.raw)
    raw.update(code={"version": 1, "folders": [], "files": [
        {"name": "main.cpp", "folder": 1, "folder_name": "Source Files", "content": "SECRET_CODE_SENTINEL"}
    ]}, task_text="TASK_SENTINEL", mxGraphScheme="SCHEME_SENTINEL")
    result = parse_document(raw)
    assert result.ok, result.diagnostics
    plan = build_plan(result)
    serialized = repr(plan.to_dict())
    for text in ("SECRET_CODE_SENTINEL", "TASK_SENTINEL", "SCHEME_SENTINEL"):
        assert text not in serialized
    assert len([d for d in result.diagnostics if d.severity != "error"]) >= 3


def test_missing_algorithm_for_declared_method_blocks_before_any_write():
    raw = copy.deepcopy(load_document(FIXTURES / "coverage.method-algo.json").document.raw)
    raw["algo2"] = [raw["algo2"][0]]
    result = parse_document(raw)
    assert result.ok
    plan = build_plan(result)
    assert not plan.ready and not plan.operations
    assert len(plan.blocked_by) == 3


def test_card_fields_follow_original_form_order_with_hidden_fields_excluded():
    result = load_document(FIXTURES / "coverage.method-algo.json")
    fields = [list(op.expected) for op in build_plan(result).operations
              if op.action == "fill_card_fields_in_order"]
    # Original algo2.js:525–597: type, class, access, name, params, ret, func.
    assert fields == [
        ["kind", "name", "params", "ret", "func"],
        ["kind", "class", "access", "params", "func"],
        ["kind", "class", "access", "params", "func"],
        ["kind", "class", "access", "name", "params", "ret", "func"],
    ]
