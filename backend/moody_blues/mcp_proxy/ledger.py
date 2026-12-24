"""The proxy's ledger: in memory, and appended to a JSONL file as each event happens."""

from __future__ import annotations

import os
import sys
from datetime import UTC, datetime
from pathlib import Path
from uuid import uuid4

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


class LedgerWriter:
    """Records one proxy session.

    Opening the file may raise, before anything is proxied. A write that fails later must not: the
    upstream call already happened, and failing it here would tell the client something false. It is
    reported on stderr, and ``failed_writes`` keeps the count.
    """

    def __init__(self, target: ProxyTargetConfig, path: Path) -> None:
        self.path = path
        self.failed_writes = 0
        path.parent.mkdir(parents=True, exist_ok=True)
        # Arguments and results are recorded as sent, so only the owner may read a new file.
        self._fd = os.open(path, os.O_WRONLY | os.O_APPEND | os.O_CREAT, 0o600)
        self._session = ProxySessionLedger(
            session_id=f"mcps_{uuid4().hex[:16]}",
            target=target.redacted(),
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
        self._session = self._session.model_copy(update={"observed_tools": tools})
        self._append(
            ToolsListed(
                session_id=self._session.session_id, timestamp_utc=datetime.now(UTC), tools=tools
            )
        )

    def tool_called(self, call: ObservedToolCall) -> None:
        self._session.calls.append(call)
        self._append(ToolCalled(session_id=self._session.session_id, call=call))

    def close(self) -> None:
        os.close(self._fd)

    def summary(self) -> str:
        calls = self._session.calls
        errors = sum(c.status == "error" for c in calls)
        lost = f", {self.failed_writes} events NOT WRITTEN" if self.failed_writes else ""
        return (
            f"{self._session.session_id}: {len(self._session.observed_tools)} tools, "
            f"{len(calls)} calls, {errors} errors{lost}. Ledger: {self.path}"
        )

    def _append(self, event: LedgerEvent) -> None:
        line = event.model_dump_json().encode() + b"\n"
        try:
            while line:
                line = line[os.write(self._fd, line) :]
        except OSError as exc:
            self.failed_writes += 1
            print(f"moody-blues proxy: ledger write failed: {exc}", file=sys.stderr)
