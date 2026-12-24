"""The proxy's ledger: in memory, and appended to a JSONL file as each event happens."""

from __future__ import annotations

import os
import sys
from datetime import UTC, datetime
from pathlib import Path
from typing import cast
from uuid import uuid4

from pydantic import JsonValue, TypeAdapter, ValidationError

from moody_blues.contracts.mcp_proxy import (
    LedgerEvent,
    ObservedToolCall,
    ObservedToolSchema,
    ProxySessionLedger,
    ProxyTargetConfig,
    SessionStarted,
    ToolCalled,
    ToolsListed,
)
from moody_blues.mcp_proxy.access import open_owner_only
from moody_blues.mcp_proxy.redaction import (
    cap_depth,
    cap_object,
    redact_command,
    redact_object,
    redact_schema,
    redact_text,
)

_EVENT: TypeAdapter[LedgerEvent] = TypeAdapter(LedgerEvent)


class LedgerError(ValueError):
    """The file is not a complete ledger. It is refused, never read in part."""


def read_ledger(path: Path) -> list[ProxySessionLedger]:
    """Every session in a file, in the order they started."""
    sessions: dict[str, ProxySessionLedger] = {}
    for number, line in enumerate(path.read_bytes().splitlines(), start=1):
        try:
            event = _EVENT.validate_json(line)
        except ValidationError as exc:
            detail = exc.errors()[0]["msg"]
            raise LedgerError(f"line {number} is not a ledger event: {detail}") from exc
        if isinstance(event, SessionStarted):
            if event.session_id in sessions:
                raise LedgerError(f"line {number} starts session {event.session_id} again")
            sessions[event.session_id] = ProxySessionLedger(
                session_id=event.session_id, target=event.target, started_at=event.started_at
            )
            continue
        session = sessions.get(event.session_id)
        if session is None:
            raise LedgerError(f"line {number} belongs to a session that never started")
        if isinstance(event, ToolCalled):
            session.calls.append(event.call)
        else:
            sessions[event.session_id] = session.model_copy(update={"observed_tools": event.tools})
    return list(sessions.values())


class LedgerWriter:
    """Records one proxy session.

    Opening the file may raise, before anything is proxied. A write that fails later must not: the
    upstream call already happened, and failing it here would tell the client something false. It is
    reported on stderr, and ``failed_writes`` keeps the count.

    Secrets are scrubbed here, in memory and on disk alike, unless the target config says not to.
    What nests deeper than ``MAX_DEPTH`` is cut either way, or the file could not be read back.
    What the client and the server exchange is never touched.
    """

    def __init__(self, target: ProxyTargetConfig, path: Path) -> None:
        self.config = target  # as given; ``session.target`` is what may be shown
        self.path = path
        self.failed_writes = 0
        # Redaction is only pattern matching, so only the owner may read a new file.
        self._fd = open_owner_only(path, os.O_APPEND)
        self._session = ProxySessionLedger(
            session_id=f"mcps_{uuid4().hex[:16]}",
            target=shown_target(target),
            started_at=datetime.now(UTC),
        )
        self._append(
            SessionStarted(
                session_id=self._session.session_id,
                started_at=self._session.started_at,
                target=self._session.target,
            )
        )

    @property
    def session(self) -> ProxySessionLedger:
        return self._session

    def tools_listed(self, tools: list[ObservedToolSchema]) -> None:
        tools = [_capped_tool(tool) for tool in tools]
        if self.config.redact_secrets:
            tools = [_redacted_tool(tool) for tool in tools]
        self._session = self._session.model_copy(update={"observed_tools": tools})
        self._append(
            ToolsListed(
                session_id=self._session.session_id, timestamp_utc=datetime.now(UTC), tools=tools
            )
        )

    def tool_called(self, call: ObservedToolCall) -> None:
        call = _capped_call(call)
        if self.config.redact_secrets:
            call = _redacted_call(call)
        self._session.calls.append(call)
        self._append(ToolCalled(session_id=self._session.session_id, call=call))

    def close(self) -> None:
        os.close(self._fd)

    def summary(self) -> str:
        calls = self._session.calls
        errors = sum(c.status == "error" for c in calls)
        faults = ""
        if plan := self.config.fault_plan:
            fired = {c.injected_fault_id for c in calls}
            idle = [rule.rule_id for rule in plan.rules if rule.rule_id not in fired]
            faults = f", {sum(c.injected_fault_id is not None for c in calls)} faults delivered"
            faults += f" (NEVER DELIVERED: {', '.join(idle)})" if idle else ""
        lost = f", {self.failed_writes} events NOT WRITTEN" if self.failed_writes else ""
        return (
            f"{self._session.session_id}: {len(self._session.observed_tools)} tools, "
            f"{len(calls)} calls, {errors} errors{faults}{lost}. Ledger: {self.path}"
        )

    def _append(self, event: LedgerEvent) -> None:
        line = event.model_dump_json().encode() + b"\n"
        try:
            while line:
                line = line[os.write(self._fd, line) :]
        except OSError as exc:
            self.failed_writes += 1
            print(f"moody-blues proxy: ledger write failed: {exc}", file=sys.stderr)


def scrubbed(session: ProxySessionLedger) -> ProxySessionLedger:
    """Redacted again, whoever wrote it. Nothing changes in what ``LedgerWriter`` redacted."""
    safe = session.target.model_copy(update={"redact_secrets": True})
    return session.model_copy(
        update={
            "target": shown_target(safe),
            "observed_tools": [_redacted_tool(_capped_tool(t)) for t in session.observed_tools],
            "calls": [_redacted_call(_capped_call(c)) for c in session.calls],
        }
    )


def shown_target(target: ProxyTargetConfig) -> ProxyTargetConfig:
    """The target as it may be written to a file."""
    shown = target.redacted()
    if plan := target.fault_plan:
        capped = [
            rule.model_copy(update={"payload_override": cap_depth(rule.payload_override)})
            for rule in plan.rules
        ]
        shown = shown.model_copy(update={"fault_plan": plan.model_copy(update={"rules": capped})})
    if not target.redact_secrets:
        return shown
    changes: dict[str, object] = {}
    if target.transport == "stdio":
        changes["target"] = redact_command(shown.target)
    if plan := shown.fault_plan:
        rules = [
            rule.model_copy(update={"payload_override": redact_schema(rule.payload_override)})
            for rule in plan.rules
        ]
        changes["fault_plan"] = plan.model_copy(update={"rules": rules})
    return shown.model_copy(update=changes)


def _capped_tool(tool: ObservedToolSchema) -> ObservedToolSchema:
    return tool.model_copy(
        update={
            "input_schema": cap_object(tool.input_schema),
            "output_schema": tool.output_schema and cap_object(tool.output_schema),
            "annotations": tool.annotations and cap_object(tool.annotations),
        }
    )


def _capped_call(call: ObservedToolCall) -> ObservedToolCall:
    shown, real = call.result_payload, call.upstream_result_payload
    return call.model_copy(
        update={
            "arguments": cap_object(call.arguments),
            "result_payload": shown and cap_object(shown),
            "upstream_result_payload": real and cap_object(real),
        }
    )


def _redacted_tool(tool: ObservedToolSchema) -> ObservedToolSchema:
    return tool.model_copy(
        update={
            "description": tool.description and redact_text(tool.description),
            "input_schema": cast("dict[str, JsonValue]", redact_schema(tool.input_schema)),
            "output_schema": redact_schema(tool.output_schema),
            "annotations": redact_schema(tool.annotations),
        }
    )


def _redacted_call(call: ObservedToolCall) -> ObservedToolCall:
    def text(value: str | None) -> str | None:
        return value and redact_text(value)

    def payload(value: dict[str, JsonValue] | None) -> dict[str, JsonValue] | None:
        return None if value is None else redact_object(value)

    return call.model_copy(
        update={
            "arguments": redact_object(call.arguments),
            "result_payload": payload(call.result_payload),
            "error_message": text(call.error_message),
            "upstream_result_payload": payload(call.upstream_result_payload),
            "upstream_error_message": text(call.upstream_error_message),
        }
    )
