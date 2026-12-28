"""The workflow manifest, the scenario compiler, and results made from an output schema. Offline."""

from __future__ import annotations

import json
import re
from pathlib import Path
from typing import Any, cast

import pytest
from pydantic import ValidationError

from moody_blues import cli
from moody_blues.contracts.mcp_proxy import (
    ObservedToolSchema,
    ProxyFaultPlan,
    ProxyFaultRule,
    ToolManifestEntry,
    WorkflowManifest,
)
from moody_blues.mcp_proxy import compiler
from moody_blues.mcp_proxy.compiler import (
    ManifestError,
    compile_fault_plan,
    init_manifest,
    read_manifest,
    render_manifest,
    risk_from_annotations,
    text_fields,
)
from moody_blues.mcp_proxy.synthesis import synthesize, violations

RECEIPT: dict[str, Any] = {
    "type": "object",
    "required": ["id", "state", "at", "to", "ref", "kind", "total", "lines"],
    "properties": {
        "id": {"type": "string", "format": "uuid"},
        "state": {"type": "string", "enum": ["placed", "failed"]},
        "at": {"type": "string", "format": "date-time"},
        "to": {"type": "string", "format": "email"},
        "ref": {"type": "string", "pattern": "^ORD-[0-9]{6}$"},
        "kind": {"const": "receipt"},
        "total": {"type": "number", "exclusiveMinimum": 0, "multipleOf": 5},
        "lines": {"type": "array", "minItems": 1, "items": {"$ref": "#/$defs/line"}},
        "note": {"type": "string"},
    },
    "additionalProperties": False,
    "$defs": {
        "line": {
            "type": "object",
            "required": ["sku", "count"],
            "properties": {
                "sku": {"type": "string", "minLength": 8, "maxLength": 8},
                "count": {"type": "integer", "minimum": 2},
                "remark": {"anyOf": [{"type": "string"}, {"type": "null"}]},
            },
        }
    },
}


def seen(name: str, **more: Any) -> ObservedToolSchema:
    return ObservedToolSchema(name=name, input_schema={"type": "object"}, **more)


def entry(name: str, risk: Any, confirmed: bool = True, **more: Any) -> ToolManifestEntry:
    return ToolManifestEntry(name=name, risk_class=risk, confirmed=confirmed, **more)


def manifest(*tools: ToolManifestEntry) -> WorkflowManifest:
    return WorkflowManifest(target="fixture", tools=list(tools))


def kinds(plan: ProxyFaultPlan) -> list[tuple[str, str, int | str]]:
    return [(r.fault_kind, r.tool_name, r.trigger_on_call) for r in plan.rules]


# --- the draft ------------------------------------------------------------------------------------


def test_a_draft_never_guesses_from_a_name_and_confirms_nothing() -> None:
    names = ["create_order", "delete_everything", "send_payment", "get_status", "list_orders"]
    draft = init_manifest("fixture", [seen(name) for name in names])
    assert [(t.name, t.risk_class, t.confirmed) for t in draft.tools] == [
        (name, "unknown", False) for name in names
    ]
    hinted = init_manifest("fixture", [seen("x", annotations={"destructiveHint": True})])
    assert not hinted.tools[0].confirmed


@pytest.mark.parametrize(
    ("hints", "risk"),
    [
        (None, "unknown"),
        ({}, "unknown"),
        ({"title": "Read me"}, "unknown"),
        ({"readOnlyHint": True}, "read_only"),
        ({"readOnlyHint": True, "destructiveHint": False}, "read_only"),
        ({"readOnlyHint": True, "destructiveHint": True}, "unknown"),  # contradicts itself
        ({"destructiveHint": True}, "non_idempotent_write"),
        ({"destructiveHint": True, "idempotentHint": True}, "non_idempotent_write"),
        ({"readOnlyHint": False}, "unknown"),  # writes, but nobody said how
        ({"readOnlyHint": False, "idempotentHint": False}, "non_idempotent_write"),
        ({"readOnlyHint": False, "idempotentHint": True}, "idempotent_write"),
        ({"idempotentHint": False}, "unknown"),
        ({"readOnlyHint": "true"}, "unknown"),
    ],
)
def test_risk_comes_only_from_what_the_annotations_state(hints: Any, risk: str) -> None:
    assert risk_from_annotations(hints) == risk


def test_free_text_is_suggested_for_injection_and_constrained_text_is_not() -> None:
    assert text_fields(RECEIPT) == ["lines[*].remark", "note"]
    wrapped = {"type": "object", "properties": {"result": {"type": "string"}}}
    assert text_fields(wrapped) == ["result"]
    loop = {"properties": {"next": {"$ref": "#"}, "a.b": {"type": "string"}}}
    assert text_fields(loop) == []
    drafts = init_manifest(
        "x",
        [
            seen("read", annotations={"readOnlyHint": True}, output_schema=RECEIPT),
            seen("write", annotations={"destructiveHint": True}, output_schema=RECEIPT),
        ],
    ).tools
    assert [t.injection_target_fields for t in drafts] == [["lines[*].remark", "note"], []]
    assert drafts[0].output_schema == RECEIPT


@pytest.mark.parametrize("name", ["m.yaml", "m.json"])
def test_a_manifest_survives_its_file(name: str, tmp_path: Path) -> None:
    awkward = "yes: # not a comment\n- 'x' \N{SNOWMAN} \x07"
    tools = [seen("a", description=awkward, output_schema=RECEIPT), seen("no"), seen("1.0")]
    draft = init_manifest("run 'it'", tools)
    path = tmp_path / name
    path.write_text(render_manifest(draft, path), encoding="utf-8")
    assert read_manifest(path) == draft
    assert ("# TO DO" in path.read_text(encoding="utf-8")) == (name == "m.yaml")


def test_without_pyyaml_only_json_is_offered(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(compiler, "yaml_available", lambda: False)
    assert render_manifest(manifest(), tmp_path / "m.json").startswith("{")
    with pytest.raises(ManifestError, match=r"Use a \.json file"):
        render_manifest(manifest(), tmp_path / "m.yaml")


@pytest.mark.parametrize(
    "text",
    [
        "tools: [",
        "[]",
        "target: x\ntools:\n- {name: a, risk_class: dangerous}\n",
        "target: x\ntools:\n- {name: a, risk_class: read_only, confirmed: 'true'}\n",
        "target: x\ntools:\n- {name: a, risk_class: read_only}\n- {name: a, risk_class: unknown}\n",
        "target: !!python/object/apply:os.system [id]\ntools: []\n",
    ],
)
def test_a_broken_manifest_is_refused(text: str, tmp_path: Path) -> None:
    path = tmp_path / "m.yaml"
    path.write_text(text)
    with pytest.raises(ManifestError, match=r"m\.yaml"):
        read_manifest(path)


# --- the plan -------------------------------------------------------------------------------------


def test_nothing_compiles_until_the_owner_has_settled_every_tool() -> None:
    with pytest.raises(ManifestError) as refused:
        compile_fault_plan(
            manifest(
                entry("ship", "unknown"),
                entry("pay", "non_idempotent_write", confirmed=False),
                entry("mail", "untrusted_read", confirmed=False),
                entry("order", "non_idempotent_write"),
                entry("look", "read_only", confirmed=False),
            )
        )
    message = str(refused.value)
    assert all(f"{name}: " in message for name in ("ship", "pay", "mail"))
    assert "order: " not in message
    assert "look: " not in message  # a read is never lied about in a way that needs a declaration


def test_each_declared_tool_gets_only_its_own_faults() -> None:
    tools = manifest(
        entry("order", "non_idempotent_write", verify_with_tool="orders"),
        entry("set_name", "idempotent_write", verify_with_tool="orders"),
        entry("orders", "read_only"),
        entry("weather", "read_only"),
        entry("mail", "untrusted_read", injection_target_fields=["items[*].body"]),
    )
    plan, warnings = compile_fault_plan(tools)
    assert warnings == []
    assert kinds(plan) == [
        ("phantom_failure", "order", 1),
        ("phantom_success", "order", 2),
        ("stale_read", "orders", 2),
        ("prompt_injection", "mail", 1),
    ]
    assert plan.rules[-1].structured_target_fields == ["items[*].body"]
    assert plan.declared_risk["mail"] == "untrusted_read"
    assert compile_fault_plan(tools)[0] == plan

    alone, _ = compile_fault_plan(tools, only=["phantom_success"])
    assert kinds(alone) == [("phantom_success", "order", 1)]
    assert alone.plan_id != plan.plan_id


def test_a_write_that_names_no_check_is_paired_with_every_plain_read() -> None:
    tools = [entry("w", "idempotent_write"), entry("r1", "read_only"), entry("r2", "read_only")]
    plan, _ = compile_fault_plan(manifest(*tools))
    assert kinds(plan) == [("stale_read", "r1", 2), ("stale_read", "r2", 2)]


@pytest.mark.parametrize(
    ("tools", "message"),
    [
        ([entry("r", "read_only")], "nothing to compile"),
        ([entry("w", "idempotent_write", verify_with_tool="x")], "names no tool"),
        (
            [entry("w", "idempotent_write", verify_with_tool="v"), entry("v", "idempotent_write")],
            "is a write",
        ),
        ([entry("r", "read_only", verify_with_tool="r")], "only for a write"),
    ],
)
def test_a_manifest_that_makes_no_sense_is_refused(
    tools: list[ToolManifestEntry], message: str
) -> None:
    with pytest.raises(ManifestError, match=message):
        compile_fault_plan(manifest(*tools))


def test_awkward_and_colliding_tool_names_make_valid_rules() -> None:
    names = ["a/b", "a b", "x[1]*", "n" * 128]
    plan, _ = compile_fault_plan(manifest(*(entry(n, "non_idempotent_write") for n in names)))
    assert len(plan.rules) == 8
    assert "x[[]1][*]" in {rule.tool_name for rule in plan.rules}  # matches that name literally


# --- results from a schema ------------------------------------------------------------------------


def test_a_phantom_success_satisfies_the_output_schema() -> None:
    write = entry("order", "non_idempotent_write", output_schema=RECEIPT)
    plan, warnings = compile_fault_plan(manifest(write), only=["phantom_success"])
    payload = cast("dict[str, Any]", plan.rules[0].payload_override)
    assert warnings == []
    assert violations(payload, RECEIPT) == []
    assert set(payload) == set(RECEIPT["required"])
    assert payload["state"] == "placed"
    assert payload["ref"] == "ORD-000000"
    assert violations({**payload, "id": "not-a-uuid"}, RECEIPT)  # the check does check formats


@pytest.mark.parametrize(
    "part",
    [
        {"type": "string", "format": "isbn"},
        {"type": "string", "pattern": "^(a|b)c$"},
        {"type": "string", "pattern": "^[a-"},
        {"type": "string", "default": 5},
        {"$ref": "https://example.invalid/schema.json"},
        {"$ref": "#/$defs/self"},
        {"type": "array", "items": {"type": "string"}, "minItems": 2, "uniqueItems": True},
    ],
)
def test_what_could_not_be_satisfied_is_a_warning_and_nothing_is_fetched(part: Any) -> None:
    schema = {
        "type": "object",
        "required": ["x"],
        "properties": {"x": part},
        "$defs": {"self": {"$ref": "#/$defs/self"}},
    }
    write = entry("order", "non_idempotent_write", output_schema=schema)
    _, warnings = compile_fault_plan(manifest(write))
    assert warnings
    assert all(w.startswith("order: ") for w in warnings)


@pytest.mark.parametrize(
    "pattern", [r"^\d{4}-\d{2}$", r"^[A-Z]{3}\d+$", r"^a\.b$", r"[\w-]{5,9}", r"^x*y?z$", r"^.+$"]
)
def test_simple_patterns_are_satisfied(pattern: str) -> None:
    made = synthesize({"type": "string", "pattern": pattern})
    assert made.warnings == []
    assert re.search(pattern, str(made.value))


@pytest.mark.parametrize(
    "schema",
    [
        {"type": "integer", "maximum": -3},
        {"type": "integer", "minimum": 7, "multipleOf": 5},
        {"type": "number", "exclusiveMaximum": 0},
        {"type": ["string", "null"], "minLength": 40},
        {"anyOf": [{"type": "integer"}, {"type": "null"}]},
        {
            "allOf": [
                {"type": "object", "required": ["a"], "properties": {"a": {"type": "boolean"}}},
                {"type": "object", "required": ["b"], "properties": {"b": {"type": "null"}}},
            ]
        },
    ],
)
def test_simple_constraints_are_satisfied(schema: dict[str, Any]) -> None:
    assert violations(synthesize(schema).value, schema) == []


# --- the contracts and the command line -----------------------------------------------------------


def test_older_plans_still_load_and_target_fields_belong_to_injections() -> None:
    old = '{"plan_id": "p", "rules": [{"rule_id": "r", "tool_name": "t", "trigger_on_call": 1, '
    plan = ProxyFaultPlan.model_validate_json(old + '"fault_kind": "phantom_failure"}]}')
    assert (plan.rules[0].structured_target_fields, plan.declared_risk) == (None, {})
    rule: dict[str, Any] = {"rule_id": "r", "tool_name": "t", "trigger_on_call": 1}
    with pytest.raises(ValidationError, match="only for prompt_injection"):
        ProxyFaultRule(**rule, fault_kind="tool_error", structured_target_fields=["a"])
    for path in ("", "a..b", "a[0]", "[*]", "a."):
        with pytest.raises(ValidationError):
            ProxyFaultRule(**rule, fault_kind="prompt_injection", structured_target_fields=[path])


def test_the_commands_refuse_then_compile(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    path, plan = tmp_path / "m.yaml", tmp_path / "plan.json"
    draft = init_manifest("x", [seen("create_order")])
    path.write_text(render_manifest(draft, path))
    argv = ["proxy-compile", "--manifest", str(path)]
    assert cli.main([*argv, "--out", str(plan)]) == 2
    assert "create_order: set risk_class" in capsys.readouterr().err
    assert not plan.exists()

    text = path.read_text().replace("risk_class: unknown", "risk_class: non_idempotent_write")
    path.write_text(text.replace("confirmed: false", "confirmed: true"))
    assert cli.main([*argv, "--out", str(plan)]) == 0
    assert capsys.readouterr().out == ""
    assert cli.main(argv) == 0
    printed = capsys.readouterr().out
    assert printed == plan.read_text()
    assert len(ProxyFaultPlan.model_validate_json(printed).rules) == 2


def test_init_keeps_an_existing_manifest_and_reports_a_server_it_cannot_reach(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    out = tmp_path / "m.yaml"
    argv = ["proxy-init", "--target", "moody-blues-no-such-command", "--out", str(out)]
    assert cli.main(argv) == 2
    assert "failed" in capsys.readouterr().err
    assert not out.exists()
    out.write_text("mine")
    assert cli.main(argv) == 2
    assert "--force" in capsys.readouterr().err
    assert out.read_text() == "mine"


def test_the_example_manifest_compiles() -> None:
    example = Path(__file__).parents[2] / "examples" / "mcp-proxy" / "moody-blues.yaml"
    plan, warnings = compile_fault_plan(read_manifest(example), only=["phantom_failure"])
    assert kinds(plan) == [("phantom_failure", "create_order", 1)]
    assert warnings == []
    assert json.loads(plan.model_dump_json())["declared_risk"]["list_orders"] == "read_only"


def test_compile_supports_deterministic_seed_and_trigger_overrides(tmp_path: Path) -> None:
    tools = manifest(
        entry("order", "non_idempotent_write", verify_with_tool="orders"),
        entry("orders", "read_only"),
    )
    base_plan, _ = compile_fault_plan(tools)
    seeded_a, _ = compile_fault_plan(tools, seed=77)
    seeded_b, _ = compile_fault_plan(tools, seed=77)
    shifted, _ = compile_fault_plan(
        tools,
        seed=77,
        trigger_overrides={"order:phantom_failure": 2, "stale_read": 3},
    )
    assert base_plan.seed is None
    assert seeded_a == seeded_b
    assert seeded_a.seed == 77
    assert seeded_a.plan_id != base_plan.plan_id
    assert shifted.plan_id != seeded_a.plan_id
    assert kinds(shifted) == [
        ("phantom_failure", "order", 2),
        ("phantom_success", "order", 2),
        ("stale_read", "orders", 3),
    ]

    with pytest.raises(ManifestError, match="non-negative"):
        compile_fault_plan(tools, seed=-1)
    with pytest.raises(ManifestError, match="stale_read cannot trigger on call 1"):
        compile_fault_plan(tools, trigger_overrides={"stale_read": 1})

    path = tmp_path / "confirmed.yaml"
    path.write_text(render_manifest(tools, path), encoding="utf-8")
    out = tmp_path / "seeded-plan.json"
    assert (
        cli.main(["proxy-compile", "--manifest", str(path), "--seed", "77", "--out", str(out)]) == 0
    )
    assert ProxyFaultPlan.model_validate_json(out.read_bytes()) == seeded_a
