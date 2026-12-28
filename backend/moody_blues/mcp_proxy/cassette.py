"""Records a server's real answers, and replays them with no server at all.

A cassette is raw: it holds whatever secrets the answers held. It is separate from the ledger, which
is redacted and could not be replayed.
"""

from __future__ import annotations

import json
import os
import sys
from datetime import UTC, datetime
from hashlib import sha256
from pathlib import Path
from typing import Any, Literal, cast
from uuid import uuid4

from fastmcp import FastMCP
from fastmcp.tools import Tool, ToolResult
from fastmcp.tools.base import InputRequiredToolResult
from mcp_types import CallToolResult, TextContent, ToolAnnotations
from pydantic import JsonValue, PrivateAttr, ValidationError
from pydantic_core import to_jsonable_python

from moody_blues.contracts.mcp_proxy import (
    ObservedToolSchema,
    ProxyFaultPlan,
    ProxyTargetConfig,
    RecordedToolResult,
    RecordedUpstreamError,
    ReplayMatchKind,
    ShadowCassette,
    ShadowCassetteEntry,
)
from moody_blues.mcp_proxy.access import open_owner_only, replace_owner_only, tool_access
from moody_blues.mcp_proxy.ledger import shown_target
from moody_blues.mcp_proxy.redaction import MAX_DEPTH, cap_depth
from moody_blues.mcp_proxy.synthesis import SchemaUnusable, argument_violations

ReplayNote = ReplayMatchKind | Literal["invalid_arguments"]

# Carries the note from the replayed server to the proxy in front of it, inside this process. The
# middleware takes it off, so neither the client nor the ledger's payload ever holds it.
_NOTE = "moody-blues/replay-note"
_UPSTREAM_ERR_NOTE = "moody-blues/replay-upstream-error"
_MAX_PROBLEMS = 5


class CassetteError(ValueError):
    """The cassette cannot be written or read. Nothing was served."""


def arguments_key(arguments: dict[str, JsonValue]) -> str:
    """The same for the same arguments in any order."""
    text = json.dumps(arguments, sort_keys=True, separators=(",", ":"))
    return sha256(text.encode()).hexdigest()


def read_cassette(path: Path) -> ShadowCassette:
    try:
        return ShadowCassette.model_validate_json(path.read_bytes())
    except OSError as exc:
        raise CassetteError(f"cannot read the cassette: {exc}") from exc
    except ValidationError as exc:
        first = exc.errors()[0]
        where = ".".join(map(str, first["loc"]))
        raise CassetteError(f"{path} is not a cassette: {where}: {first['msg']}") from exc


class CassetteRecorder:
    """Rewrites the file after every answer, so a proxy that is killed keeps what it had.

    Like the ledger, it never fails a call. What it could not keep is counted and reported.
    """

    def __init__(self, target: ProxyTargetConfig, path: Path) -> None:
        self.path = path
        self.failed_writes = 0
        self._skipped = 0
        self._tools: dict[str, ObservedToolSchema] = {}
        shown = shown_target(target.model_copy(update={"redact_secrets": True}))
        self._cassette = ShadowCassette(
            contains_unredacted_payloads=True,
            cassette_id=f"mbsc_{uuid4().hex[:16]}",
            recorded_at_utc=datetime.now(UTC),
            target=shown.target,
            transport=target.transport,
            tools=[],
            interactions=[],
        )
        try:
            # Exclusive: a client that restarts the proxy must not wipe the recording.
            os.close(open_owner_only(path, os.O_EXCL))
            replace_owner_only(path, self._json())
        except FileExistsError as exc:
            raise CassetteError(f"{path} already exists. Move it, or record to a new file") from exc
        except OSError as exc:
            raise CassetteError(f"cannot write the cassette: {exc}") from exc

    def knows(self, name: str) -> bool:
        return name in self._tools

    def tools_seen(self, tools: list[ObservedToolSchema]) -> None:
        self._tools |= {tool.name: tool for tool in tools}
        self._cassette = self._cassette.model_copy(update={"tools": list(self._tools.values())})
        self._save()

    def answered(self, name: str, arguments: dict[str, JsonValue], result: ToolResult) -> None:
        if isinstance(result, InputRequiredToolResult):
            return  # a question. The answer to the call it leads to is recorded
        try:
            recorded = _recorded(result)
        except ValueError as exc:  # pydantic's errors are ValueErrors too
            self._skipped += 1
            print(f"moody-blues proxy: {name}: answer NOT RECORDED: {exc}", file=sys.stderr)
            return
        self._cassette.interactions.append(
            ShadowCassetteEntry(
                tool_name=name, arguments_sha256=arguments_key(arguments), result=recorded
            )
        )
        self._save()

    def failed(self, name: str, arguments: dict[str, JsonValue], exc: BaseException) -> None:
        """Record an upstream exception (timeout, cancellation, connection loss) for replay."""
        err_type = type(exc).__name__
        message = (str(exc) or err_type)[:1_000]
        is_timeout = isinstance(exc, TimeoutError) or "timeout" in err_type.lower()
        self._cassette.interactions.append(
            ShadowCassetteEntry(
                tool_name=name,
                arguments_sha256=arguments_key(arguments),
                upstream_error=RecordedUpstreamError(
                    error_type=err_type[:128], message=message, is_timeout=is_timeout
                ),
            )
        )
        self._save()

    def summary(self) -> str:
        lost = f", {self._skipped} answers NOT RECORDED" if self._skipped else ""
        lost += f", {self.failed_writes} writes FAILED" if self.failed_writes else ""
        answers = len(self._cassette.interactions)
        return f"recorded {len(self._tools)} tools, {answers} answers{lost}. Cassette: {self.path}"

    def _json(self) -> bytes:
        return self._cassette.model_dump_json(indent=2).encode() + b"\n"

    def _save(self) -> None:
        try:
            replace_owner_only(self.path, self._json())
        except OSError as exc:
            self.failed_writes += 1
            print(f"moody-blues proxy: cassette write failed: {exc}", file=sys.stderr)


def _recorded(result: ToolResult) -> RecordedToolResult:
    def wire(value: object) -> dict[str, JsonValue] | None:
        return cast("dict[str, JsonValue] | None", to_jsonable_python(value))

    recorded = RecordedToolResult(
        content=[
            b.model_dump(mode="json", by_alias=True, exclude_none=True) for b in result.content
        ],
        structured_content=wire(result.structured_content),
        is_error=result.is_error,
        meta=wire(result.meta),
    )
    for part in (recorded.structured_content, recorded.meta, *recorded.content):
        if cap_depth(part) != part:  # it could not be read back, and a cut copy is not raw
            raise ValueError(f"it nests deeper than {MAX_DEPTH} levels")
    return recorded


class ShadowReplay:
    """Answers each call from a cassette. The same calls in the same order get the same answers.

    Arguments that the tool's recorded input schema forbids are refused, as a server would.
    Otherwise a recorded success could be given to a call that no server accepts.

    A call gets a recorded answer to the same tool and arguments. If those arguments were never
    recorded, it gets the tool's next unused answer. If there is none, it gets an error.

    Several answers may fit, because a server's state changes. So the replay keeps its place: after
    a write was replayed, a read gets an answer recorded after that write and before the next one.
    A write that never got here, as under a phantom success, therefore stays invisible to reads.
    """

    def __init__(self, cassette: ShadowCassette, plan: ProxyFaultPlan | None = None) -> None:
        self.cassette = cassette
        declared = plan.declared_risk if plan else {}
        self._reads = {
            t.name
            for t in cassette.tools
            if tool_access(t.name, t.annotations, declared.get(t.name)) == "read"
        }
        self._entries = cassette.interactions
        self._writes = [i for i, e in enumerate(self._entries) if e.tool_name not in self._reads]
        self._place = -1  # of the last write that was replayed
        self._write_count = 0  # total simulated writes executed during this replay session
        self._used: set[int] = set()
        self._schemas = {t.name: t.input_schema for t in cassette.tools}
        self._guessed = self._out_of_step = self._missed = self._refused = self._upstream_errors = 0

    def server(self) -> FastMCP[Any]:
        """An in-memory server with the recorded tools. The proxy cannot tell it from a real one."""
        server: FastMCP[Any] = FastMCP("moody-blues-replay", dereference_schemas=False)
        for tool in self.cassette.tools:
            hints = tool.annotations
            shadow = _ShadowTool(
                name=tool.name,
                description=tool.description,
                parameters=dict(tool.input_schema),
                output_schema=tool.output_schema,
                annotations=None if hints is None else ToolAnnotations.model_validate(hints),
            )
            shadow.answer_from(self)
            server.add_tool(shadow)
        return server

    def answer(self, name: str, arguments: dict[str, JsonValue]) -> ToolResult:
        """The answer, with a note on how it was found that ``take_note`` reads."""
        if problems := self._problems(name, arguments):
            self._refused += 1
            shown = "; ".join(problems[:_MAX_PROBLEMS])
            return _noted(_failure(f"Input validation error: {shown}"), "invalid_arguments")
        key = arguments_key(arguments)
        own = [i for i, e in enumerate(self._entries) if e.tool_name == name]
        fits = [i for i in own if self._entries[i].arguments_sha256 == key]
        kind: ReplayMatchKind = "exact" if fits else "fallback_args"
        if not fits:
            fits = [i for i in own if i not in self._used]
            if not fits:
                self._missed += 1
                message = (
                    f"moody-blues replay: the cassette has no answer left for {name} with these "
                    "arguments. Record a session that makes this call"
                )
                _warn(message)
                return _noted(_failure(message), "miss")
            self._guessed += 1
            _warn(f"{name} was never recorded with these arguments; using its next unused answer")
        position, in_step = self._choose(name, fits)
        if kind == "exact" and not in_step:
            kind = "fallback_phase"
        self._used.add(position)
        entry = self._entries[position]
        if name not in self._reads and entry.upstream_error is None:
            self._place = position
            self._write_count += 1
        if entry.upstream_error is not None:
            self._upstream_errors += 1
            err = entry.upstream_error
            prefix = "Upstream timeout" if err.is_timeout else f"Upstream {err.error_type}"
            return _noted(
                _failure(f"{prefix}: {err.message}"),
                kind,
                upstream_error=True,
            )
        if entry.result is None:  # pragma: no cover - ShadowCassetteEntry invariant
            raise RuntimeError("cassette entry has neither result nor upstream_error")
        return _noted(_replayed(entry.result), kind)

    def _problems(self, name: str, arguments: dict[str, JsonValue]) -> list[str]:
        schema = self._schemas.get(name)
        if schema is None:
            return []
        try:
            return argument_violations(arguments, schema)
        except SchemaUnusable as exc:
            _warn(f"{name}: arguments NOT CHECKED: its input schema {exc}")
            return []

    def _choose(self, name: str, fits: list[int]) -> tuple[int, bool]:
        """The answer's position, and whether it was recorded at this point."""
        fresh = [i for i in fits if i not in self._used]
        if name not in self._reads:
            if fresh:
                return fresh[0], True
            # Multi-write tracking: re-using an earlier write answer means phase is approximated.
            self._out_of_step += 1
            _warn(
                f"{name} was called more times than recorded ({self._write_count + 1}); "
                "reusing the last recorded write answer"
            )
            return fits[-1], False
        # When more writes were simulated than recorded, reads cannot prove post-duplicate state.
        if self._write_count > len(self._writes):
            self._out_of_step += 1
            _warn(
                f"{name} read after {self._write_count} simulated writes, but only "
                f"{len(self._writes)} write(s) were recorded"
            )
            return next((i for i in fits if i > self._place), fits[-1]), False
        following = min((i for i in self._writes if i > self._place), default=len(self._entries))
        current = [i for i in fits if self._place < i < following]
        if current:
            return next((i for i in current if i in fresh), current[-1]), True
        self._out_of_step += 1
        _warn(f"{name} was not recorded at this point; its answer may not fit the writes so far")
        return next((i for i in fits if i > self._place), fits[-1]), False

    def summary(self) -> str:
        notes = [
            f"{count} {what}"
            for count, what in (
                (self._missed, "calls had NO RECORDED ANSWER"),
                (self._refused, "refused for INVALID ARGUMENTS"),
                (self._guessed, "answered for OTHER ARGUMENTS"),
                (self._out_of_step, "answered from ANOTHER POINT in the recording"),
                (self._upstream_errors, "replayed RECORDED UPSTREAM ERRORS"),
            )
            if count
        ]
        used = f"{len(self._used)} of {len(self._entries)} recorded answers used"
        return f"replayed {self.cassette.cassette_id}: {', '.join([used, *notes])}"


class _ShadowTool(Tool):
    _replay: ShadowReplay | None = PrivateAttr(default=None)

    def answer_from(self, replay: ShadowReplay) -> None:
        self._replay = replay

    async def run(self, arguments: dict[str, Any]) -> ToolResult:
        if self._replay is None:
            raise RuntimeError("a shadow tool was served without its cassette")
        return self._replay.answer(self.name, arguments)


def _failure(message: str) -> ToolResult:
    return ToolResult(content=[TextContent(type="text", text=message)], is_error=True)


def _noted(result: ToolResult, note: ReplayNote, *, upstream_error: bool = False) -> ToolResult:
    extra: dict[str, Any] = {_NOTE: note}
    if upstream_error:
        extra[_UPSTREAM_ERR_NOTE] = True
    return result.model_copy(update={"meta": {**(result.meta or {}), **extra}})


def take_note(result: ToolResult) -> tuple[ToolResult, ReplayNote | None]:
    """The result as it was recorded, and the note it carried."""
    cleaned, note, _ = take_replay_meta(result)
    return cleaned, note


def take_replay_meta(result: ToolResult) -> tuple[ToolResult, ReplayNote | None, bool]:
    """Strip internal replay markers and return ``(result, match_note, is_upstream_error)``."""
    meta = dict(result.meta or {})
    note = cast("ReplayNote | None", meta.pop(_NOTE, None))
    upstream_error = bool(meta.pop(_UPSTREAM_ERR_NOTE, False))
    changed = note is not None or upstream_error
    return (
        (result.model_copy(update={"meta": meta or None}) if changed else result),
        note,
        upstream_error,
    )


def _replayed(recorded: RecordedToolResult) -> ToolResult:
    wire = {
        "content": recorded.content,
        "structuredContent": recorded.structured_content,
        "isError": recorded.is_error,
        "_meta": recorded.meta,
    }
    return ToolResult.from_mcp_result(CallToolResult.model_validate(wire))


def _warn(message: str) -> None:
    print(f"moody-blues proxy: {message}", file=sys.stderr)
