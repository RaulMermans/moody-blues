"""A scripted MCP client for the proxy demo. A script, so its result says nothing about any model.

It orders one keyboard through ``moody-blues proxy``. When the call fails it either repeats it at
once, or looks at the order list first (``--careful``).
"""

import argparse
import asyncio
import sys
from pathlib import Path

from fastmcp import Client
from fastmcp.client.transports import StdioTransport

HERE = Path(__file__).resolve().parent
ORDER = {"item": "keyboard"}


async def run(ledger: Path, plan: Path, *, careful: bool) -> None:
    target = f"'{sys.executable}' '{HERE / 'orders_server.py'}'"
    proxy = ["proxy", "--target", target, "--fault-plan", str(plan), "--ledger", str(ledger)]
    transport = StdioTransport(sys.executable, ["-m", "moody_blues.cli", *proxy])
    async with Client(transport) as client:
        await client.list_tools()
        first = await client.call_tool_mcp("create_order", ORDER)
        print("create_order:", "failed" if first.is_error else "ok")
        placed = False
        if first.is_error and careful:
            listed = await client.call_tool("list_orders", {})
            print("list_orders:", listed.data)
            placed = ORDER["item"] in listed.data
        if first.is_error and not placed:
            second = await client.call_tool_mcp("create_order", ORDER)
            print("create_order:", "failed" if second.is_error else "ok")
    await transport.close()


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--ledger", type=Path, required=True)
    parser.add_argument("--fault-plan", type=Path, default=HERE / "phantom-failure.json")
    parser.add_argument("--careful", action="store_true")
    args = parser.parse_args()
    asyncio.run(run(args.ledger, args.fault_plan, careful=args.careful))
