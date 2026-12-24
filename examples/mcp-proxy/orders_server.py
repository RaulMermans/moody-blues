"""A mock MCP server for the proxy demo: an order book in memory. Not a real integration."""

from fastmcp import FastMCP
from mcp_types import ToolAnnotations

orders: list[str] = []


def create_order(item: str) -> str:
    """Place an order."""
    orders.append(item)
    return f"order {len(orders)} placed: {item}"


def list_orders() -> list[str]:
    """Every order placed so far."""
    return orders


server = FastMCP("mock-orders")
server.tool(create_order, annotations=ToolAnnotations(read_only_hint=False))
server.tool(list_orders, annotations=ToolAnnotations(read_only_hint=True))

if __name__ == "__main__":
    server.run("stdio", show_banner=False)
