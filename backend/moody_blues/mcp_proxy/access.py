"""Does a tool read or write? Only the server knows, so an unclear tool is ``unknown``."""

from __future__ import annotations

import re
from collections.abc import Mapping
from typing import Literal

ToolAccess = Literal["read", "write", "unknown"]

_WORD = re.compile(r"[A-Z]+(?![a-z])|[A-Z]?[a-z]+")
_READ = frozenset(
    {
        "count",
        "describe",
        "exists",
        "fetch",
        "find",
        "get",
        "list",
        "lookup",
        "read",
        "search",
        "show",
        "status",
        "view",
    }
)
_WRITE = frozenset(
    {
        "add",
        "append",
        "cancel",
        "charge",
        "create",
        "delete",
        "edit",
        "insert",
        "patch",
        "pay",
        "publish",
        "refund",
        "remove",
        "rename",
        "send",
        "submit",
        "transfer",
        "update",
        "upload",
        "upsert",
        "write",
    }
)


def tool_access(name: str, annotations: Mapping[str, object] | None) -> ToolAccess:
    """The server's own ``readOnlyHint`` if it gave one, else the verbs in the tool's name.

    A name with verbs of both kinds, such as ``get_or_create``, is ``unknown``.
    """
    hint = (annotations or {}).get("readOnlyHint")
    if isinstance(hint, bool):
        return "read" if hint else "write"
    words = {word.lower() for word in _WORD.findall(name)}
    reads, writes = bool(words & _READ), bool(words & _WRITE)
    if reads == writes:
        return "unknown"
    return "read" if reads else "write"
