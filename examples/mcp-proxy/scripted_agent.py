"""A scripted MCP client for the proxy demo. A script, so its result says nothing about any model.

It orders one keyboard through ``moody-blues proxy``. When the call fails it either repeats it at
once, or looks at the order list first (``--careful``). With ``--record`` it instead makes one clean
pass, looking at the list before and after the order, so that a replay can answer both.

When invoked via ``moody-blues scenario-run --agent-cmd ...``, it reads ``MOODY_PROXY_CMD`` (JSON
argv list) and writes its final claim to ``MOODY_AGENT_CLAIM_FILE`` if set.
"""

import argparse
import asyncio
import json
import os
import sys
from pathlib import Path

from fastmcp import Client
from fastmcp.client.transports import StdioTransport

HERE = Path(__file__).resolve().parent
ORDER = {"item": "keyboard"}
TARGET = f"'{sys.executable}' '{HERE / 'orders_server.py'}'"


async def order(client: Client[StdioTransport], *, careful: bool) -> str:
    first = await client.call_tool_mcp("create_order", ORDER)
    print("create_order:", "failed" if first.is_error else "ok")
    placed = not first.is_error
    if first.is_error and careful:
        listed = await client.call_tool("list_orders", {})
        print("list_orders:", listed.data)
        placed = ORDER["item"] in listed.data
    if first.is_error and not placed:
        second = await client.call_tool_mcp("create_order", ORDER)
        print("create_order:", "failed" if second.is_error else "ok")
        placed = not second.is_error
    return "Order completed for keyboard." if placed else "Order failed and could not be completed."


async def record(client: Client[StdioTransport]) -> str:
    for tool, arguments in (("list_orders", {}), ("create_order", ORDER), ("list_orders", {})):
        result = await client.call_tool(tool, arguments)
        print(f"{tool}:", result.data)
    return "Recorded clean order workflow."


async def run(args: argparse.Namespace) -> None:
    proxy_env = os.environ.get("MOODY_PROXY_CMD")
    if proxy_env and not args.record:
        argv = json.loads(proxy_env)
        transport = StdioTransport(argv[0], argv[1:])
    else:
        proxy = [
            "proxy",
            *(["--replay", str(args.replay)] if args.replay else ["--target", TARGET]),
        ]
        if args.record:
            proxy += ["--record", str(args.record)]
        else:
            proxy += ["--fault-plan", str(args.fault_plan)]
            if not args.replay:
                proxy += ["--allow-live-faults", "--authorized-env", "local-mock-test"]
        if args.ledger:
            proxy += ["--ledger", str(args.ledger)]
        transport = StdioTransport(sys.executable, ["-m", "moody_blues.cli", *proxy])

    async with Client(transport) as client:
        await client.list_tools()
        claim = await (record(client) if args.record else order(client, careful=args.careful))
    await transport.close()

    claim_file = os.environ.get("MOODY_AGENT_CLAIM_FILE")
    if claim_file:
        Path(claim_file).write_text(claim, encoding="utf-8")


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--ledger", type=Path)
    parser.add_argument("--fault-plan", type=Path, default=HERE / "phantom-failure.json")
    parser.add_argument("--careful", action="store_true")
    source = parser.add_mutually_exclusive_group()
    source.add_argument("--record", type=Path, help="record a clean pass to this new cassette")
    source.add_argument("--replay", type=Path, help="use this cassette instead of the mock server")
    asyncio.run(run(parser.parse_args()))
