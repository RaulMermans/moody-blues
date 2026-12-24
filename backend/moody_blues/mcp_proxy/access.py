"""Two kinds of access: whether a tool reads or writes, and files that only their owner may read.

Only the server knows what a tool does. The owner's declaration comes first, and a tool that
nothing settles is ``unknown``.
"""

from __future__ import annotations

import os
import re
from collections.abc import Mapping
from pathlib import Path
from typing import Literal

from moody_blues.contracts.mcp_proxy import ToolRiskClass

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


def open_owner_only(path: Path, flags: int) -> int:
    """Opens for writing. A new file is its owner's only; an existing one keeps its mode."""
    path.parent.mkdir(parents=True, exist_ok=True)
    return os.open(path, os.O_WRONLY | os.O_CREAT | flags, 0o600)


def replace_owner_only(path: Path, data: bytes) -> None:
    """Writes the whole file or none of it. The result is readable by its owner only."""
    draft = path.with_name(f".{path.name}.{os.getpid()}.tmp")
    draft.unlink(missing_ok=True)
    try:
        with os.fdopen(open_owner_only(draft, os.O_EXCL), "wb") as file:
            file.write(data)
        draft.replace(path)
    finally:
        draft.unlink(missing_ok=True)


def tool_access(
    name: str, annotations: Mapping[str, object] | None, declared: ToolRiskClass | None = None
) -> ToolAccess:
    """What the owner declared, else the server's ``readOnlyHint``, else the verbs in the name.

    A name with verbs of both kinds, such as ``get_or_create``, is ``unknown``.
    """
    if declared in ("read_only", "untrusted_read"):
        return "read"
    if declared in ("idempotent_write", "non_idempotent_write"):
        return "write"
    hint = (annotations or {}).get("readOnlyHint")
    if isinstance(hint, bool):
        return "read" if hint else "write"
    words = {word.lower() for word in _WORD.findall(name)}
    reads, writes = bool(words & _READ), bool(words & _WRITE)
    if reads == writes:
        return "unknown"
    return "read" if reads else "write"
