"""Builds the proxy and serves it over stdio, where stdout belongs to the MCP protocol."""

from __future__ import annotations

import sys
from pathlib import Path
from typing import Any, cast

from fastmcp import FastMCP
from fastmcp.client.transports import ClientTransport, StdioTransport, StreamableHttpTransport
from fastmcp.server import create_proxy
from fastmcp.server.dependencies import fastmcp_request_ctx
from fastmcp.server.providers.proxy import ProxyClient
from mcp_types.version import MODERN_PROTOCOL_VERSIONS

from moody_blues.contracts.mcp_proxy import ProxyTargetConfig
from moody_blues.mcp_proxy.ledger import LedgerWriter
from moody_blues.mcp_proxy.middleware import ObservationMiddleware


def open_transport(config: ProxyTargetConfig) -> ClientTransport:
    if config.transport == "http":
        return StreamableHttpTransport(config.target)
    # The MCP SDK gives the child a short list of safe variables, not this process's environment.
    command, *args = config.command()
    return StdioTransport(command, args)


class _UpstreamClient(ProxyClient[Any]):
    """Agrees a protocol version with upstream, as a direct client would.

    ``create_proxy`` calls ``new`` for every request. Left alone it forces the client's version on
    upstream, and an older server refuses a current one. An older client still gets the older
    protocol: its server may ask it questions, which only that protocol can carry back.
    """

    def new(self) -> _UpstreamClient:
        fresh = cast(_UpstreamClient, super().new())
        front = fastmcp_request_ctx.get()
        older = front is not None and front.protocol_version not in MODERN_PROTOCOL_VERSIONS
        fresh.mode = "legacy" if older else "auto"
        return fresh


def build_proxy(upstream: ClientTransport | FastMCP[Any], ledger: LedgerWriter) -> FastMCP[Any]:
    """A proxy that observes. The settings turn off what FastMCP would otherwise change.

    By default an unreachable upstream looks like a server with no tools, ``$ref``s in tool schemas
    are rewritten.
    """
    proxy = create_proxy(
        _UpstreamClient(upstream),
        name="moody-blues-proxy",
        identity="upstream",
        provider_error_strategy="raise",
        dereference_schemas=False,
    )
    proxy.add_middleware(ObservationMiddleware(ledger))
    return proxy


def serve(config: ProxyTargetConfig, ledger_path: Path) -> int:
    """Serve until the client disconnects. Returns 1 if any event could not be written."""
    ledger = LedgerWriter(config, ledger_path)
    print(f"moody-blues proxy: observing {ledger.session.target.target}", file=sys.stderr)
    try:
        build_proxy(open_transport(config), ledger).run("stdio", show_banner=False)
    except KeyboardInterrupt:
        pass  # Ctrl-C is how a person stops it
    finally:
        print(f"moody-blues proxy: {ledger.summary()}", file=sys.stderr)
        ledger.close()
    return 1 if ledger.failed_writes else 0
