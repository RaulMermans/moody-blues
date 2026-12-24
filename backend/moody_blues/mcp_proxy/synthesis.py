"""Makes the simplest plausible value for a tool's output schema, says where it falls short, and
checks arguments against an input schema.

A strict MCP client refuses a success that does not match the declared schema, and then the agent
never sees it. The schema comes from the server, so it is untrusted and nothing
it refers to is fetched.
"""

from __future__ import annotations

import json
import math
import re
from dataclasses import dataclass, field
from typing import Any, cast

from pydantic import JsonValue

_MAX_DEPTH = 12
_FORMATS = {
    "date": "2026-01-01",
    "date-time": "2026-01-01T00:00:00Z",
    "time": "00:00:00Z",
    "duration": "PT1S",
    "email": "user@example.com",
    "hostname": "example.com",
    "ipv4": "192.0.2.1",
    "ipv6": "2001:db8::1",
    "uri": "https://example.com/",
    "url": "https://example.com/",
    "uuid": "00000000-0000-4000-8000-000000000001",
}
# One step of a simple pattern, and how often it repeats. Groups and alternatives are not handled.
_STEP = re.compile(
    r"(?P<atom>\\[dws]|\\[^\w\s]|\[(?!\^)(?:[^\]\\]|\\.)+\]|[^\\\[\](){}|*+?^$])"
    r"(?:\{(?P<count>\d{1,3})(?:,\d*)?\}|(?P<mark>[*+?]))?"
)
_ESCAPES = {r"\d": "0", r"\w": "a", r"\s": " ", ".": "a"}


@dataclass(frozen=True)
class Synthesis:
    value: JsonValue
    warnings: list[str] = field(default_factory=list[str])


def synthesize(schema: dict[str, Any]) -> Synthesis:
    warnings: list[str] = []
    return Synthesis(_example(schema, schema, warnings, "$", 0), warnings)


def violations(value: JsonValue, schema: dict[str, Any]) -> list[str]:
    """Why a client would refuse the value. The same check, by the same library, as the MCP SDK's
    client."""
    try:
        errors = _errors(value, schema, formats=True)
    except SchemaUnusable as exc:
        return [f"the output schema {exc}"]
    return [f"{error.json_path}: {error.message}" for error in errors]


def argument_violations(arguments: JsonValue, schema: dict[str, Any]) -> list[str]:
    """Why a server that enforces its input schema would refuse the arguments. Raises
    ``SchemaUnusable`` if that cannot be told.

    Formats are not checked, as in the MCP SDK's own server. No argument's value is repeated:
    the ledger hides a password by its name, and could not find it again inside a sentence.
    """
    found: list[str] = []
    for error in _errors(arguments, schema, formats=False):
        if error.validator in ("required", "additionalProperties"):  # these name properties only
            why = error.message
        elif error.validator == "type":
            why = f"is not of type {json.dumps(error.validator_value)}"
        else:
            why = f"does not satisfy {json.dumps(error.validator)}"
        found.append(f"{error.json_path}: {why}")
    return found


class SchemaUnusable(ValueError):
    """The schema is broken, or refers to something that is not in it."""


def _errors(value: JsonValue, schema: dict[str, Any], *, formats: bool) -> list[Any]:
    """``jsonschema`` and ``referencing`` are always installed: the MCP SDK depends on them."""
    from jsonschema.exceptions import SchemaError
    from jsonschema.validators import validator_for
    from referencing import Registry
    from referencing.exceptions import Unresolvable

    try:
        kind: Any = validator_for(schema)
        kind.check_schema(schema)
        empty = cast(Any, Registry)()  # by default a remote ``$ref`` would be downloaded
        checker = kind(
            schema, registry=empty, format_checker=kind.FORMAT_CHECKER if formats else None
        )
        return list(checker.iter_errors(value))
    except SchemaError as exc:
        raise SchemaUnusable(f"is not valid: {exc.message}") from exc
    except (Unresolvable, re.error, RecursionError) as exc:
        raise SchemaUnusable(f"cannot be checked: {type(exc).__name__}: {exc}") from exc


def resolve(node: dict[str, Any], root: dict[str, Any]) -> object:
    """What a local ``$ref`` points at, or the node itself. A remote one leads nowhere."""
    reference = node.get("$ref")
    if not isinstance(reference, str):
        return node
    if not reference.startswith("#"):
        return None
    target: object = root
    for part in reference[1:].split("/")[1:]:
        if not isinstance(target, dict):
            return None
        name = part.replace("~1", "/").replace("~0", "~")
        target = cast("dict[str, object]", target).get(name)
    return target


def _example(
    schema: object, root: dict[str, Any], warnings: list[str], path: str, depth: int
) -> JsonValue:
    if not isinstance(schema, dict):
        return "ok"
    if depth > _MAX_DEPTH:
        warnings.append(f"{path}: the schema nests too deep")
        return "ok"
    node = cast("dict[str, Any]", schema)

    def inner(part: object, where: str = path) -> JsonValue:
        return _example(part, root, warnings, where, depth + 1)

    for key in ("const", "default"):
        if key in node:
            return cast(JsonValue, node[key])
    for key in ("examples", "enum"):
        if node.get(key):
            return cast(JsonValue, node[key][0])
    if "$ref" in node:
        return inner(resolve(node, root))
    for key in ("anyOf", "oneOf"):
        if node.get(key):
            return inner(node[key][0])
    if node.get("allOf"):
        parts = [inner(part) for part in node["allOf"]]
        if not all(isinstance(part, dict) for part in parts):
            return parts[0]
        own = inner({k: v for k, v in node.items() if k != "allOf"}) if "properties" in node else {}
        merged: dict[str, JsonValue] = {}
        for part in (*parts, own):
            merged |= cast("dict[str, JsonValue]", part)
        return merged

    declared = node.get("type")
    kind = cast(object, declared[0] if isinstance(declared, list) else declared)
    if kind == "object" or "properties" in node:
        properties = cast("dict[str, Any]", node.get("properties", {}))
        wanted = cast("list[str]", node.get("required", list(properties)))
        return {name: inner(properties.get(name), f"{path}.{name}") for name in wanted}
    if kind == "array":
        return [inner(node.get("items"), f"{path}[*]")] * min(node.get("minItems", 0), 100)
    if kind in ("integer", "number"):
        return _number(node)
    if kind == "string":
        return _string(node, warnings, path)
    return {"boolean": True, "null": None}.get(cast(str, kind), "ok")


def _number(node: dict[str, Any]) -> int | float:
    value = node.get("minimum", 1)
    above, below = node.get("exclusiveMinimum"), node.get("exclusiveMaximum")
    if above is not None and value <= above:
        value = above + 1
    if (most := node.get("maximum")) is not None and value > most:
        value = most
    if below is not None and value >= below:
        value = below - 1
    if step := node.get("multipleOf"):
        value = math.ceil(value / step) * step
    return value


def _string(node: dict[str, Any], warnings: list[str], path: str) -> str:
    if (kind := node.get("format")) is not None:
        if kind in _FORMATS:
            return _FORMATS[kind]
        warnings.append(f"{path}: no example is known for format {kind!r}")
    if (pattern := node.get("pattern")) is not None:
        made = _matching(pattern)
        if made is None:
            warnings.append(f"{path}: no example could be made for pattern {pattern!r}")
        else:
            return made
    return "ok".ljust(min(node.get("minLength", 0), 10_000), "x")[: node.get("maxLength")]


def _matching(pattern: str) -> str | None:
    """A text for a simple pattern such as ``^ORD-[0-9]{6}$``, checked against it, or None."""
    rest = pattern.removeprefix("^").removesuffix("$")
    made = ""
    while rest:
        step = _STEP.match(rest)
        if step is None:
            return None
        rest = rest[step.end() :]
        atom = step["atom"]
        if atom.startswith("["):
            atom = atom[1:3] if atom[1] == "\\" else atom[1]
        char = _ESCAPES.get(atom, atom[-1])
        made += char * (int(step["count"]) if step["count"] else step["mark"] not in ("*", "?"))
    try:
        return made if re.search(pattern, made) else None
    except re.error:
        return None
