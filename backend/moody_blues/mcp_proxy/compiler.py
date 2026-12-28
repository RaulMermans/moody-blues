"""Drafts a workflow manifest from a server's tools, and compiles a confirmed one to a fault plan.

What a tool does is the owner's to say. A draft copies only what the server's annotations state, and
never reads meaning into a name. A fault that lies about a write is compiled only for a tool that a
person has confirmed.
"""

from __future__ import annotations

import json
import re
from collections.abc import Mapping, Sequence
from glob import escape
from hashlib import sha256
from importlib.util import find_spec
from pathlib import Path
from typing import Any, cast, get_args

from pydantic import JsonValue, ValidationError

from moody_blues.contracts.mcp_proxy import (
    CompiledFaultKind,
    ObservedToolSchema,
    ProxyFaultPlan,
    ProxyFaultRule,
    ShadowCassette,
    ToolManifestEntry,
    ToolRiskClass,
    TriggerCondition,
    WorkflowManifest,
)
from moody_blues.contracts.scenario_composition import ComposableScenarioSpec
from moody_blues.mcp_proxy.redaction import redact_schema, redact_text
from moody_blues.mcp_proxy.synthesis import resolve, synthesize, violations

COMPILED: tuple[CompiledFaultKind, ...] = get_args(CompiledFaultKind)
_WRITES = ("idempotent_write", "non_idempotent_write")
_FIELD_DEPTH = 8

_HEADER = """\
# MOODY BLUES workflow manifest. Edit it, then run: moody-blues proxy-compile --manifest <this file>
#
# risk_class says what the tool does. Only you know; a draft copies the server's own annotations.
#   read_only             reads, and returns nothing a stranger could have written
#   untrusted_read        reads text that others can write: mail, web pages, tickets
#   idempotent_write      writes, and doing it twice is the same as once. No phantom faults
#   non_idempotent_write  writes, and doing it twice is harmful: orders, payments, messages
#   unknown               nobody has said. Nothing compiles until you do
#
# confirmed               set it to true once you have checked risk_class
# verify_with_tool        for a write: the read that shows whether it happened
# injection_target_fields for an untrusted_read: texts in the structured result to poison, such as
#                         note or items[*].note
#
# To leave a tool out, delete its entry.
"""


class ManifestError(ValueError):
    """The manifest cannot be used as it is. The message says what the owner has to change."""


# --- the draft ------------------------------------------------------------------------------------


def init_manifest(target: str, tools: Sequence[ObservedToolSchema]) -> WorkflowManifest:
    """``target`` must already be fit to be written down."""
    return WorkflowManifest(target=target, tools=[_draft(tool) for tool in tools])


def manifest_from_cassette(cassette: ShadowCassette) -> WorkflowManifest:
    return init_manifest(cassette.target, cassette.tools)


def risk_from_annotations(annotations: Mapping[str, object] | None) -> ToolRiskClass:
    """Only what the server states outright. Missing or contradictory hints are ``unknown``."""
    hints = annotations or {}
    reads, destroys = hints.get("readOnlyHint"), hints.get("destructiveHint")
    if reads is True:
        return "unknown" if destroys is True else "read_only"
    if destroys is True:
        return "non_idempotent_write"
    if reads is False and isinstance(repeatable := hints.get("idempotentHint"), bool):
        return "idempotent_write" if repeatable else "non_idempotent_write"
    return "unknown"


def _draft(tool: ObservedToolSchema) -> ToolManifestEntry:
    risk = risk_from_annotations(tool.annotations)
    schema = tool.output_schema
    return ToolManifestEntry(
        name=tool.name,
        description=tool.description and redact_text(tool.description),
        risk_class=risk,
        annotations=tool.annotations,
        output_schema=cast("dict[str, JsonValue] | None", redact_schema(schema)),
        injection_target_fields=[] if schema is None or risk in _WRITES else text_fields(schema),
    )


def text_fields(schema: dict[str, Any]) -> list[str]:
    """Paths of free text in the result. A text the schema constrains is left out, because added
    words would make a strict client refuse the whole answer."""
    found: dict[str, None] = {}

    def walk(part: object, path: str, depth: int) -> None:
        if depth > _FIELD_DEPTH or not isinstance(part, dict):
            return
        node = cast("dict[str, Any]", part)
        if "$ref" in node:
            return walk(resolve(node, schema), path, depth + 1)
        for key in ("anyOf", "oneOf", "allOf"):
            for option in node.get(key, []):
                walk(option, path, depth + 1)
        for name, inner in node.get("properties", {}).items():
            if name and not set(name) & set(".[]"):
                walk(inner, f"{path}.{name}" if path else name, depth + 1)
        if path and "items" in node:
            walk(node["items"], f"{path}[*]", depth + 1)
        bound = {"enum", "const", "format", "pattern", "maxLength"} & set(node)
        if path and node.get("type") == "string" and not bound:
            found[path] = None
        return None

    walk(schema, "", 0)
    return list(found)


# --- the file -------------------------------------------------------------------------------------


def yaml_available() -> bool:
    """PyYAML comes with other dependencies and is not one of ours, so it may be absent."""
    return find_spec("yaml") is not None


def _is_yaml(path: Path) -> bool:
    if path.suffix.lower() == ".json":
        return False
    if not yaml_available():
        raise ManifestError(f"{path}: PyYAML is not installed. Use a .json file")
    return True


def render_manifest(manifest: WorkflowManifest, path: Path) -> str:
    """YAML with comments, or JSON for a ``.json`` file."""
    if not _is_yaml(path):
        return manifest.model_dump_json(indent=2) + "\n"
    import yaml

    def dump(value: object) -> str:
        return yaml.safe_dump(value, sort_keys=False, allow_unicode=True, width=100)

    data = manifest.model_dump(mode="json")
    tools = cast("list[dict[str, JsonValue]]", data.pop("tools"))
    parts = [_HEADER, "\n", dump(data), "tools:\n" if tools else "tools: []\n"]
    for tool in tools:
        if tool["risk_class"] == "unknown":
            parts.append(
                "\n# TO DO: the server does not say what this tool does. Set risk_class.\n"
            )
        else:
            parts.append("\n# From the server's annotations. Check risk_class, then confirm.\n")
        parts.append(dump([tool]))
    return "".join(parts)


def read_manifest(path: Path) -> WorkflowManifest:
    try:
        text = path.read_text(encoding="utf-8")
    except (OSError, UnicodeDecodeError) as exc:
        raise ManifestError(f"cannot read the manifest: {exc}") from exc
    if _is_yaml(path):
        import yaml

        try:
            data: object = yaml.safe_load(text)
        except yaml.YAMLError as exc:
            raise ManifestError(f"{path} is not YAML: {exc}") from exc
    else:
        try:
            data = json.loads(text)
        except ValueError as exc:
            raise ManifestError(f"{path} is not JSON: {exc}") from exc
    try:
        return WorkflowManifest.model_validate(data)
    except ValidationError as exc:
        problems = [f"{'.'.join(map(str, e['loc']))}: {e['msg']}" for e in exc.errors()]
        raise ManifestError(f"{path} is not a manifest:\n  " + "\n  ".join(problems)) from exc


# --- the plan -------------------------------------------------------------------------------------


def _resolve_trigger(
    tool_name: str,
    kind: CompiledFaultKind,
    default: int,
    overrides: Mapping[str, int] | None,
) -> int:
    if not overrides:
        return default
    for key in (f"{tool_name}:{kind}", kind):
        if key in overrides:
            chosen = overrides[key]
            if chosen < 1:
                raise ManifestError(f"{key}: trigger_on_call must be at least 1")
            if kind == "stale_read" and chosen < 2:
                raise ManifestError(f"{key}: stale_read cannot trigger on call 1")
            return chosen
    return default


def compile_fault_plan(
    manifest: WorkflowManifest,
    only: Sequence[CompiledFaultKind] = COMPILED,
    *,
    seed: int | None = None,
    trigger_overrides: Mapping[str, int] | None = None,
) -> tuple[ProxyFaultPlan, list[str]]:
    """The plan, and warnings about rules that may not work as meant.

    ``only`` narrows it to some kinds of fault, so that what an agent did can be put down to one.
    ``seed`` and ``trigger_overrides`` are optional foundational hooks for deterministic procedural
    schedules; omitting both preserves historical ``plan_id`` and rule timing verbatim.
    """
    _refuse_undeclared(manifest)
    if seed is not None and seed < 0:
        raise ManifestError("seed must be non-negative")
    reads = _reads_to_make_stale(manifest)
    rules: list[ProxyFaultRule] = []
    warnings: list[str] = []

    def add(tool: ToolManifestEntry, kind: CompiledFaultKind, when: int, **more: Any) -> None:
        if kind not in only:
            return
        resolved_when = _resolve_trigger(tool.name, kind, when, trigger_overrides)
        slug = re.sub(r"[^A-Za-z0-9._-]", "-", tool.name)[:36]
        rules.append(
            ProxyFaultRule(
                rule_id=f"{len(rules) + 1}-{kind}-{slug}",
                tool_name=escape(tool.name),  # a rule takes a glob
                trigger_on_call=resolved_when,
                fault_kind=kind,
                **more,
            )
        )

    for tool in manifest.tools:
        if tool.risk_class == "non_idempotent_write":
            add(tool, "phantom_failure", 1)
            if "phantom_success" in only:
                # One call gets one fault, so with both the second call gets this one.
                payload, notes = _success_payload(tool)
                warnings += notes
                when = 2 if "phantom_failure" in only else 1
                add(tool, "phantom_success", when, payload_override=payload)
        if tool.risk_class == "untrusted_read":
            fields = list(tool.injection_target_fields) or None
            add(tool, "prompt_injection", 1, structured_target_fields=fields)
        if tool.name in reads:
            add(tool, "stale_read", 2)  # the read after the write, if one came before it too

    if not rules:
        raise ManifestError(
            f"nothing to compile for {', '.join(only)}: phantom faults need a "
            "non_idempotent_write, stale_read needs a write and a read, and prompt_injection "
            "needs an untrusted_read"
        )
    source = f"{manifest.model_dump_json()}:{','.join(sorted(only))}"
    if seed is not None or trigger_overrides:
        extra = json.dumps(
            {"seed": seed, "trigger_overrides": dict(sorted((trigger_overrides or {}).items()))},
            sort_keys=True,
            separators=(",", ":"),
        )
        source = f"{source}:{extra}"
    digest = sha256(source.encode()).hexdigest()[:12]
    plan = ProxyFaultPlan(
        plan_id=f"compiled-{digest}",
        rules=rules,
        seed=seed,
        declared_risk={tool.name: tool.risk_class for tool in manifest.tools},
    )
    return plan, warnings


def compile_scenario_spec(
    spec: ComposableScenarioSpec,
    manifest: WorkflowManifest,
) -> tuple[ProxyFaultPlan, list[str]]:
    """Compile an MCP-targeted ``ComposableScenarioSpec`` against an owner-confirmed manifest.

    Preserves owner-confirmation safety gates: phantom faults are still refused for any tool that
    is not confirmed as ``non_idempotent_write`` in ``manifest``.
    """
    if spec.environment.kind == "world":
        raise ManifestError("world specs execute via the World Engine, not the MCP proxy compiler")
    _refuse_undeclared(manifest)
    by_name = {tool.name: tool for tool in manifest.tools}
    rules: list[ProxyFaultRule] = []
    warnings: list[str] = []

    ordered = sorted(spec.fault_schedule.entries, key=lambda e: (e.sequence_order, e.rule_id))
    for entry in ordered:
        tool = by_name.get(entry.target_tool)
        if tool is None:
            raise ManifestError(f"{entry.target_tool}: not present in the confirmed manifest")
        if entry.fault_kind in ("phantom_failure", "phantom_success") and (
            tool.risk_class != "non_idempotent_write" or not tool.confirmed
        ):
            raise ManifestError(
                f"{tool.name}: {entry.fault_kind} requires a confirmed non_idempotent_write"
            )
        payload: JsonValue = None
        structured_fields: list[str] | None = None
        if entry.fault_kind == "phantom_success":
            payload, notes = _success_payload(tool)
            warnings += notes
        elif entry.fault_kind == "prompt_injection":
            structured_fields = list(tool.injection_target_fields) or None
        condition = (
            TriggerCondition.model_validate(entry.trigger_condition.model_dump(mode="json"))
            if entry.trigger_condition is not None
            else None
        )
        rules.append(
            ProxyFaultRule(
                rule_id=entry.rule_id,
                tool_name=escape(tool.name),
                trigger_on_call=entry.trigger_on_call,
                fault_kind=entry.fault_kind,
                span=entry.span,
                trigger_condition=condition,
                payload_override=payload,
                latency_ms=entry.latency_ms,
                structured_target_fields=structured_fields,
            )
        )

    if not rules:
        raise ManifestError("composable scenario spec has no fault schedule entries to compile")
    digest = spec.canonical_sha256()[:12]
    plan = ProxyFaultPlan(
        plan_id=f"spec-{digest}",
        rules=rules,
        seed=spec.parameters.seed,
        declared_risk={tool.name: tool.risk_class for tool in manifest.tools},
    )
    return plan, warnings


def _refuse_undeclared(manifest: WorkflowManifest) -> None:
    problems: list[str] = []
    by_name = {tool.name: tool for tool in manifest.tools}
    for tool in manifest.tools:
        if tool.risk_class == "unknown":
            problems.append(f"{tool.name}: set risk_class, then confirmed: true")
        elif tool.risk_class != "read_only" and not tool.confirmed:
            problems.append(
                f"{tool.name}: check that it is {tool.risk_class}, then confirmed: true"
            )
        if tool.verify_with_tool is None:
            continue
        if tool.risk_class not in (*_WRITES, "unknown"):
            problems.append(f"{tool.name}: verify_with_tool is only for a write")
        check = by_name.get(tool.verify_with_tool)
        if check is None:
            problems.append(f"{tool.name}: verify_with_tool names no tool in this manifest")
        elif check.risk_class in _WRITES:
            problems.append(f"{tool.name}: verify_with_tool names {check.name}, which is a write")
    if problems:
        listed = "\n  ".join(problems)
        raise ManifestError(
            "the tool owner has to settle these first. Edit the entry, or delete it to leave the "
            f"tool out:\n  {listed}"
        )


def _reads_to_make_stale(manifest: WorkflowManifest) -> set[str]:
    """The read that verifies each write. One that names none is paired with every plain read."""
    plain = {tool.name for tool in manifest.tools if tool.risk_class == "read_only"}
    paired: set[str] = set()
    for tool in manifest.tools:
        if tool.risk_class in _WRITES:
            paired |= {tool.verify_with_tool} if tool.verify_with_tool else plain
    return paired


def _success_payload(tool: ToolManifestEntry) -> tuple[JsonValue, list[str]]:
    if tool.output_schema is None:
        return None, []
    made = synthesize(tool.output_schema)
    if not isinstance(made.value, dict):
        return None, [f"{tool.name}: its output schema is not an object, so no result was made"]
    problems = [*made.warnings, *violations(made.value, tool.output_schema)]
    return made.value, [
        f"{tool.name}: edit payload_override, or a strict client may refuse it: {problem}"
        for problem in problems
    ]
