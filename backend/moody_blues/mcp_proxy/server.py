"""Builds the proxy and serves it over stdio, where stdout belongs to the MCP protocol."""

from __future__ import annotations

import re
import sys
from collections.abc import AsyncGenerator
from contextlib import asynccontextmanager
from pathlib import Path
from typing import Any, Self, cast
from urllib.parse import urlsplit

from fastmcp import FastMCP
from fastmcp.client.transports import ClientTransport, StdioTransport, StreamableHttpTransport
from fastmcp.server import create_proxy
from fastmcp.server.dependencies import fastmcp_request_ctx
from fastmcp.server.providers.proxy import FastMCPProxy, ProxyClient, StatefulProxyClient
from mcp.shared.exceptions import NoBackChannelError
from mcp_types import ErrorData
from mcp_types.version import MODERN_PROTOCOL_VERSIONS

from moody_blues.contracts.mcp_proxy import ProxyTargetConfig
from moody_blues.mcp_proxy.cassette import CassetteRecorder, ShadowReplay, read_cassette
from moody_blues.mcp_proxy.chaos import FaultInjector
from moody_blues.mcp_proxy.ledger import LedgerWriter
from moody_blues.mcp_proxy.middleware import ObservationMiddleware


def open_transport(config: ProxyTargetConfig) -> ClientTransport:
    if config.transport == "http":
        return StreamableHttpTransport(config.target)
    # The MCP SDK gives the child a short list of safe variables, not this process's environment.
    command, *args = config.command()
    return StdioTransport(command, args)


_UNDELIVERED = NoBackChannelError("elicitation/create").error.message


class _ExplainedQuestions(ProxyClient[Any]):
    """Says that the proxy is why a server's question to the user could not be asked.

    Without this the server is told only that there is "no back-channel", and its tool reports that
    as its own failure. Any other answer, an error from the client included, goes back unchanged.
    """

    def _bind_restoring_handlers(self) -> None:
        super()._bind_restoring_handlers()
        relay = self._session_kwargs.get("elicitation_callback")
        if relay is None:
            return

        async def explained(*args: Any, **kwargs: Any) -> Any:
            answer = await relay(*args, **kwargs)
            if isinstance(answer, ErrorData) and answer.message == _UNDELIVERED:
                return answer.model_copy(
                    update={
                        "message": "moody-blues proxy: interactive prompts (elicitation/create) "
                        "are not supported on this connection, so the user was never asked. They "
                        "need --session-mode stateful and a client on protocol 2025-11-25 or older."
                    }
                )
            return answer

        self._session_kwargs["elicitation_callback"] = explained


class _UpstreamClient(_ExplainedQuestions):
    """Agrees a protocol version with upstream, as a direct client would.

    ``create_proxy`` calls ``new`` for every request. Left alone it forces the client's version on
    upstream, and an older server refuses a current one. An older client still gets the older
    protocol: its server may ask it questions, which only that protocol can carry back.
    """

    def new(self) -> Self:
        fresh = cast(Self, super().new())
        front = fastmcp_request_ctx.get()
        older = front is not None and front.protocol_version not in MODERN_PROTOCOL_VERSIONS
        fresh.mode = "legacy" if older else "auto"
        return fresh


class _SessionClient(_ExplainedQuestions, StatefulProxyClient[Any]):
    """One upstream session for the whole proxy process, which serves exactly one client.

    ``StatefulProxyClient`` keeps the session open between requests. Its own factory keys sessions
    by front connection, but a current client has a new one for every request, so it would keep
    nothing. The older protocol is used upstream because the current one has no sessions at all.
    """

    def __init__(self, upstream: ClientTransport | FastMCP[Any]) -> None:
        super().__init__(upstream, mode="legacy")


def build_proxy(
    upstream: ClientTransport | FastMCP[Any],
    ledger: LedgerWriter,
    recorder: CassetteRecorder | None = None,
) -> FastMCP[Any]:
    """A proxy that observes, and injects faults only if ``ledger.config`` has a plan.

    The settings turn off what FastMCP would otherwise change. By default an unreachable upstream
    looks like a server with no tools, and ``$ref``s in tool schemas are rewritten.
    """
    settings: dict[str, Any] = {
        "name": "moody-blues-proxy",
        "identity": "upstream",
        "provider_error_strategy": "raise",
        "dereference_schemas": False,
    }
    if ledger.config.session_mode == "stateful":
        client = _SessionClient(upstream)

        @asynccontextmanager
        async def close_with_the_proxy(_: FastMCP[Any]) -> AsyncGenerator[None]:
            try:
                yield
            finally:
                await client.close()

        proxy = FastMCPProxy(
            client_factory=lambda: client, lifespan=close_with_the_proxy, **settings
        )
    else:
        proxy = create_proxy(_UpstreamClient(upstream), **settings)
    plan = ledger.config.fault_plan
    chaos = FaultInjector(plan) if plan else None
    proxy.add_middleware(ObservationMiddleware(ledger, chaos, recorder))
    return proxy


_PROD_TOKEN = re.compile(r"(?:^|[._-])(?:prod|production|prd|live)(?:$|[._-])", re.IGNORECASE)


class LiveFaultAuthorizationError(ValueError):
    """Live fault injection was requested without explicit test-environment authorization."""


def validate_live_fault_authorization(config: ProxyTargetConfig) -> None:
    """Enforce explicit authorization for live MCP fault injection (TD-09).

    Observation-only mode (no fault plan) and offline shadow replay (``--replay``) remain
    available without extra flags. Live fault injection against a real target requires both
    ``--allow-live-faults`` and a non-production ``--authorized-env`` label, and always refuses
    endpoints whose hostname looks like a production environment.
    """
    if config.fault_plan is None or config.replay_path is not None:
        return
    if not config.allow_live_faults or not config.authorized_env:
        raise LiveFaultAuthorizationError(
            "SECURITY: live fault injection against --target requires explicit authorization. "
            "Prefer offline --replay; for an approved test environment, pass "
            "--allow-live-faults --authorized-env <test-env-name>."
        )
    if _PROD_TOKEN.search(config.authorized_env):
        raise LiveFaultAuthorizationError(
            f"SECURITY: --authorized-env {config.authorized_env!r} looks like a production "
            "environment. Live fault injection is permitted only in approved test environments."
        )
    if config.transport == "http":
        host = urlsplit(config.target).hostname or ""
        if _PROD_TOKEN.search(host):
            raise LiveFaultAuthorizationError(
                f"SECURITY: refusing live fault injection against production-like host {host!r}."
            )


def serve(config: ProxyTargetConfig, ledger_path: Path) -> int:
    """Serve until the client disconnects. Returns 1 if any event could not be written.

    Raises ``CassetteError`` or ``LiveFaultAuthorizationError`` before anything is served.
    """
    validate_live_fault_authorization(config)
    plan = config.fault_plan
    replay = recorder = None
    if config.replay_path:
        replay = ShadowReplay(read_cassette(config.replay_path), plan)
    elif config.record_path:
        recorder = CassetteRecorder(config, config.record_path)
    ledger = LedgerWriter(config, ledger_path)

    def say(message: str) -> None:
        print(f"moody-blues proxy: {message}", file=sys.stderr)

    shown = ledger.session.target.target
    if replay:
        say(f"REPLAYING {config.replay_path}, recorded from {shown}. No server is contacted")
    else:
        say(f"observing {shown}")
    if recorder:
        say(f"RECORDING UNREDACTED answers to {recorder.path}. Keep that file private")
    if plan:
        rules = ", ".join(f"{r.rule_id} ({r.fault_kind} on {r.tool_name})" for r in plan.rules)
        say(f"INJECTING FAULTS from plan {plan.plan_id}: {rules}")
    try:
        upstream = replay.server() if replay else open_transport(config)
        build_proxy(upstream, ledger, recorder).run("stdio", show_banner=False)
    except KeyboardInterrupt:
        pass  # Ctrl-C is how a person stops it
    finally:
        say(ledger.summary())
        if source := replay or recorder:
            say(source.summary())
        ledger.close()
    return 1 if ledger.failed_writes or (recorder and recorder.failed_writes) else 0
