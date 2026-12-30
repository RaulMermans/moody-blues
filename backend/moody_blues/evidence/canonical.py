"""Deterministic canonical JSON serialization for cryptographic signing and hashing.

Supports two explicit canonicalization profiles:

1. ``mb-jcs-v2`` (default for new signatures in Sprint 30+):
   Aligned with RFC 8785 (JSON Canonicalization Scheme) with two explicit, documented
   extensions for cross-platform safety:
   - **Numbers (RFC 8785 §3.2.2.3 / ECMA-262 ``Number::toString``):** ``-0.0`` and ``0.0``
     serialize as ``0``; integral floats (``1.0``) serialize as ``1``; scientific notation
     threshold and exponent format match ECMAScript/TypeScript ``JSON.stringify`` byte-for-byte.
     Non-finite floats (``NaN``, ``Infinity``, ``-Infinity``) are rejected. Integers outside
     JavaScript's IEEE-754 safe integer range ``[-(2^53 - 1), +(2^53 - 1)]`` are rejected.
   - **Object key ordering (RFC 8785 §3.2.3):** Sorted lexicographically by UTF-16 code units
     (``key.encode("utf-16-be")``), matching JavaScript/TypeScript ``Array.prototype.sort()``.
   - **Extension 1 — Unicode NFC normalization & collision rejection:** All strings and object
     keys are normalized to Unicode NFC, and any object containing duplicate keys or distinct
     keys that collide under NFC (e.g. ``"e\\u0301"`` and ``"\\u00e9"``) is **rejected** rather
     than silently collapsed. Lone UTF-16 surrogates are rejected. (Raw RFC 8785 does not
     normalize Unicode; this difference is explicit and verified across Python and TypeScript.)
   - **Extension 2 — Strict JSON parsing & depth limit:** ``parse_json_strict`` rejects
     duplicate keys at parse time and enforces ``MAX_JSON_DEPTH`` (64) to prevent stack exhaustion.

2. ``mb-jcs-v1`` (preserved for backward-compatible verification of Sprint 29 signatures):
   - Uses Python ``json.dumps`` float formatting (e.g. ``0.0`` -> ``"0.0"``, ``1.0`` -> ``"1.0"``)
     and Unicode code-point key sorting. Because those two details differ from RFC 8785,
     ``mb-jcs-v1`` is explicitly NOT claimed to be RFC 8785-compliant; new signatures should use
     ``mb-jcs-v2``. Strict duplicate/NFC-collision rejection still applies.
"""

from __future__ import annotations

import hashlib
import json
import math
import unicodedata
from typing import Any, Literal, cast

CanonicalFormat = Literal["mb-jcs-v1", "mb-jcs-v2"]

CANONICAL_FORMAT_V1: Literal["mb-jcs-v1"] = "mb-jcs-v1"
CANONICAL_FORMAT_V2: Literal["mb-jcs-v2"] = "mb-jcs-v2"
# Default format for newly created signatures and digests.
CANONICAL_FORMAT_SPEC: Literal["mb-jcs-v2"] = CANONICAL_FORMAT_V2

JS_MAX_SAFE_INTEGER = (1 << 53) - 1
JS_MIN_SAFE_INTEGER = -JS_MAX_SAFE_INTEGER
MAX_JSON_DEPTH = 64


class CanonicalSerializationError(ValueError):
    """Raised when a value cannot be serialized deterministically or safely across languages."""


def _reject_surrogates(text: str, *, path: str) -> None:
    for ch in text:
        code = ord(ch)
        if 0xD800 <= code <= 0xDFFF:
            raise CanonicalSerializationError(
                f"lone UTF-16 surrogate U+{code:04X} at {path} is not valid UTF-8"
            )


def _format_ecma_number(value: float) -> str:
    """Format a finite IEEE-754 float per ECMA-262 §6.1.6.1.20 / RFC 8785 §3.2.2.3."""
    if not math.isfinite(value):
        raise CanonicalSerializationError(f"non-finite float: {value!r}")
    if value == 0.0:
        return "0"
    sign = "-" if value < 0.0 else ""
    ax = abs(value)
    rep = repr(ax).lower()
    if "e" in rep:
        mantissa, exp_str = rep.split("e", 1)
        exp = int(exp_str)
    else:
        mantissa = rep
        exp = 0
    if "." in mantissa:
        int_part, frac_part = mantissa.split(".", 1)
        raw_digits = int_part + frac_part
        shift = -len(frac_part)
    else:
        raw_digits = mantissa
        shift = 0
    stripped_lead = raw_digits.lstrip("0")
    s = stripped_lead.rstrip("0")
    trailing = len(stripped_lead) - len(s)
    k = len(s)
    n = exp + shift + trailing + k

    if k <= n <= 21:
        body = s + ("0" * (n - k))
    elif 0 < n <= 21:
        body = f"{s[:n]}.{s[n:]}"
    elif -6 < n <= 0:
        body = "0." + ("0" * (-n)) + s
    else:
        exp_val = n - 1
        exp_sign = "+" if exp_val > 0 else "-"
        if k == 1:
            body = f"{s}e{exp_sign}{abs(exp_val)}"
        else:
            body = f"{s[0]}.{s[1:]}e{exp_sign}{abs(exp_val)}"
    return f"{sign}{body}"


def _format_jcs_string(text: str, *, path: str) -> str:
    """NFC-normalize and JSON-escape a string per RFC 8785 §3.2.2.2."""
    _reject_surrogates(text, path=path)
    norm = unicodedata.normalize("NFC", text)
    return json.dumps(norm, ensure_ascii=False)


def _normalize_v1(value: Any, *, path: str = "$", depth: int = 0) -> Any:
    if depth > MAX_JSON_DEPTH:
        raise CanonicalSerializationError(f"nesting depth exceeds limit {MAX_JSON_DEPTH} at {path}")
    if value is None or isinstance(value, bool):
        return value
    if isinstance(value, int):
        if value < JS_MIN_SAFE_INTEGER or value > JS_MAX_SAFE_INTEGER:
            raise CanonicalSerializationError(
                f"integer at {path} ({value}) exceeds JS-safe range [{JS_MIN_SAFE_INTEGER}, "
                f"{JS_MAX_SAFE_INTEGER}]"
            )
        return value
    if isinstance(value, float):
        if not math.isfinite(value):
            raise CanonicalSerializationError(f"non-finite float at {path}: {value!r}")
        if value == 0.0:
            return 0.0
        return value
    if isinstance(value, str):
        _reject_surrogates(value, path=path)
        return unicodedata.normalize("NFC", value)
    if isinstance(value, (list, tuple)):
        seq = cast("list[Any] | tuple[Any, ...]", value)
        return [
            _normalize_v1(item, path=f"{path}[{idx}]", depth=depth + 1)
            for idx, item in enumerate(seq)
        ]
    if isinstance(value, dict):
        mapping = cast("dict[Any, Any]", value)
        out: dict[str, Any] = {}
        for k, v in mapping.items():
            if not isinstance(k, str):
                raise CanonicalSerializationError(f"non-string object key at {path}: {k!r}")
            _reject_surrogates(k, path=path)
            nk = unicodedata.normalize("NFC", k)
            if nk in out:
                raise CanonicalSerializationError(
                    f"Unicode NFC key collision at {path}: key {k!r} collides with {nk!r}"
                )
            out[nk] = _normalize_v1(v, path=f"{path}.{nk}", depth=depth + 1)
        return out
    raise CanonicalSerializationError(
        f"unsupported type for canonical JSON at {path}: {type(value).__name__}"
    )


def _serialize_v2(value: Any, *, path: str = "$", depth: int = 0) -> str:
    if depth > MAX_JSON_DEPTH:
        raise CanonicalSerializationError(f"nesting depth exceeds limit {MAX_JSON_DEPTH} at {path}")
    if value is None:
        return "null"
    if isinstance(value, bool):
        return "true" if value else "false"
    if isinstance(value, int):
        if value < JS_MIN_SAFE_INTEGER or value > JS_MAX_SAFE_INTEGER:
            raise CanonicalSerializationError(
                f"integer at {path} ({value}) exceeds JS-safe range [{JS_MIN_SAFE_INTEGER}, "
                f"{JS_MAX_SAFE_INTEGER}]"
            )
        return str(value)
    if isinstance(value, float):
        if not math.isfinite(value):
            raise CanonicalSerializationError(f"non-finite float at {path}: {value!r}")
        return _format_ecma_number(value)
    if isinstance(value, str):
        return _format_jcs_string(value, path=path)
    if isinstance(value, (list, tuple)):
        seq = cast("list[Any] | tuple[Any, ...]", value)
        items = [
            _serialize_v2(item, path=f"{path}[{idx}]", depth=depth + 1)
            for idx, item in enumerate(seq)
        ]
        return "[" + ",".join(items) + "]"
    if isinstance(value, dict):
        mapping = cast("dict[Any, Any]", value)
        normalized_entries: dict[str, Any] = {}
        for k, v in mapping.items():
            if not isinstance(k, str):
                raise CanonicalSerializationError(f"non-string object key at {path}: {k!r}")
            _reject_surrogates(k, path=path)
            nk = unicodedata.normalize("NFC", k)
            if nk in normalized_entries:
                raise CanonicalSerializationError(
                    f"Unicode NFC key collision at {path}: key {k!r} collides with {nk!r}"
                )
            normalized_entries[nk] = v
        # RFC 8785 §3.2.3: sort by UTF-16 code units (matches JS/TS Array.prototype.sort).
        sorted_keys = sorted(normalized_entries, key=lambda s: s.encode("utf-16-be"))
        pairs = [
            f"{json.dumps(k, ensure_ascii=False)}:"
            f"{_serialize_v2(normalized_entries[k], path=f'{path}.{k}', depth=depth + 1)}"
            for k in sorted_keys
        ]
        return "{" + ",".join(pairs) + "}"
    raise CanonicalSerializationError(
        f"unsupported type for canonical JSON at {path}: {type(value).__name__}"
    )


def parse_json_strict(raw: str | bytes, *, max_depth: int = MAX_JSON_DEPTH) -> Any:
    """Parse JSON while strictly rejecting duplicate keys, NFC key collisions, and deep nesting."""
    text = raw.decode("utf-8") if isinstance(raw, bytes) else raw

    def _reject_dups(pairs: list[tuple[str, Any]]) -> dict[str, Any]:
        out: dict[str, Any] = {}
        seen_nfc: set[str] = set()
        for k, v in pairs:
            _reject_surrogates(k, path="$")
            nk = unicodedata.normalize("NFC", k)
            if k in out or nk in seen_nfc:
                raise CanonicalSerializationError(
                    f"duplicate or Unicode-colliding JSON object key: {k!r}"
                )
            seen_nfc.add(nk)
            out[k] = v
        return out

    def _reject_constant(token: str) -> Any:
        raise CanonicalSerializationError(f"non-standard JSON numeric constant: {token!r}")

    try:
        parsed = json.loads(
            text,
            object_pairs_hook=_reject_dups,
            parse_constant=_reject_constant,
        )
    except CanonicalSerializationError:
        raise
    except (ValueError, RecursionError) as exc:
        raise CanonicalSerializationError(f"invalid JSON: {exc}") from exc

    # Verify nesting depth iteratively without recursion risk.
    stack: list[tuple[object, int]] = [(parsed, 0)]
    while stack:
        node, depth = stack.pop()
        if depth > max_depth:
            raise CanonicalSerializationError(f"JSON nesting depth exceeds limit {max_depth}")
        if isinstance(node, dict):
            for val in cast("dict[str, object]", node).values():
                if isinstance(val, (dict, list)):
                    stack.append((cast(object, val), depth + 1))
        elif isinstance(node, list):
            for val in cast("list[object]", node):
                if isinstance(val, (dict, list)):
                    stack.append((cast(object, val), depth + 1))
    return parsed


def canonical_json_bytes(
    value: Any,
    *,
    canonical_format: CanonicalFormat = CANONICAL_FORMAT_V2,
) -> bytes:
    """Serialize any JSON-compatible value into deterministic UTF-8 canonical bytes."""
    if canonical_format == CANONICAL_FORMAT_V2:
        return _serialize_v2(value).encode("utf-8")
    if canonical_format == CANONICAL_FORMAT_V1:
        normalized = _normalize_v1(value)
        text = json.dumps(
            normalized,
            sort_keys=True,
            separators=(",", ":"),
            ensure_ascii=False,
            allow_nan=False,
        )
        return text.encode("utf-8")
    raise CanonicalSerializationError(f"unsupported canonical_format: {canonical_format!r}")


def canonical_sha256(
    value: Any,
    *,
    canonical_format: CanonicalFormat = CANONICAL_FORMAT_V2,
) -> str:
    """Return the hex SHA-256 digest of ``canonical_json_bytes(value)``."""
    return hashlib.sha256(
        canonical_json_bytes(value, canonical_format=canonical_format)
    ).hexdigest()
