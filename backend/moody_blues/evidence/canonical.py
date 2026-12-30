"""Deterministic canonical JSON serialization for cryptographic signing and hashing (Section 7).

Canonicalization rules (``mb-jcs-v1``, aligned with RFC 8785 JCS):
- UTF-8 without BOM (``ensure_ascii=False``) after Unicode NFC normalization of all strings.
- Object keys sorted lexicographically by Unicode code point.
- Compact separators ``","`` and ``":"`` with no insignificant whitespace.
- Rejects ``NaN``, ``Infinity``, and ``-Infinity`` (``allow_nan=False``).
- Enforces JavaScript-safe integer range ``[-(2^53 - 1), +(2^53 - 1)]`` for cross-language
  JSON interoperability.
- Negative zero floats (``-0.0``) normalized to ``0``; integral floats remain deterministic JSON.
"""

from __future__ import annotations

import hashlib
import json
import math
import unicodedata
from typing import Any, cast

CANONICAL_FORMAT_SPEC = "mb-jcs-v1"
JS_MAX_SAFE_INTEGER = (1 << 53) - 1
JS_MIN_SAFE_INTEGER = -JS_MAX_SAFE_INTEGER


class CanonicalSerializationError(ValueError):
    """Raised when a value cannot be serialized deterministically or safely across languages."""


def _normalize(value: Any, *, path: str = "$") -> Any:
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
        return unicodedata.normalize("NFC", value)
    if isinstance(value, (list, tuple)):
        seq = cast("list[Any] | tuple[Any, ...]", value)
        return [_normalize(item, path=f"{path}[{idx}]") for idx, item in enumerate(seq)]
    if isinstance(value, dict):
        mapping = cast("dict[Any, Any]", value)
        out: dict[str, Any] = {}
        for k, v in mapping.items():
            if not isinstance(k, str):
                raise CanonicalSerializationError(f"non-string object key at {path}: {k!r}")
            nk = unicodedata.normalize("NFC", k)
            out[nk] = _normalize(v, path=f"{path}.{nk}")
        return out
    raise CanonicalSerializationError(
        f"unsupported type for canonical JSON at {path}: {type(value).__name__}"
    )


def canonical_json_bytes(value: Any) -> bytes:
    """Serialize any JSON-compatible value into deterministic UTF-8 ``mb-jcs-v1`` bytes."""
    normalized = _normalize(value)
    text = json.dumps(
        normalized,
        sort_keys=True,
        separators=(",", ":"),
        ensure_ascii=False,
        allow_nan=False,
    )
    return text.encode("utf-8")


def canonical_sha256(value: Any) -> str:
    """Return the hex SHA-256 digest of ``canonical_json_bytes(value)``."""
    return hashlib.sha256(canonical_json_bytes(value)).hexdigest()
