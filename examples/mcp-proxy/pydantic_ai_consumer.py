# pyright: reportMissingImports=false, reportUnknownVariableType=false, reportUnknownMemberType=false, reportUnknownArgumentType=false, reportUnknownParameterType=false
"""Representative real agent framework consumer using PydanticAI + MCPServerStdio.

Runs outside Moody Blues's core dependencies (install ``pydantic-ai-slim[mcp]`` in a separate
consumer venv). Uses PydanticAI's ``FunctionModel`` (deterministic scripted model; zero paid
inference) to qualify real agent-framework MCP integration against ``moody-blues proxy``.

NOTE: Results from ``FunctionModel`` qualify framework/protocol integration only, never live LLM
reliability.
"""

from __future__ import annotations

import argparse
import asyncio
import json
import os
from pathlib import Path
from typing import Any


def _build_scripted_model(*, careful: bool) -> Any:
    from pydantic_ai.messages import (
        ModelMessage,
        ModelResponse,
        RetryPromptPart,
        TextPart,
        ToolCallPart,
        ToolReturnPart,
    )
    from pydantic_ai.models.function import AgentInfo, FunctionModel

    state = {"step": 0, "checked": False}

    def policy(messages: list[ModelMessage], info: AgentInfo) -> ModelResponse:
        del info
        # Inspect last tool result/error from PydanticAI's message history.
        last_parts = messages[-1].parts if messages else ()
        tool_returns = [p for p in last_parts if isinstance(p, ToolReturnPart)]
        retries = [p for p in last_parts if isinstance(p, RetryPromptPart)]

        if state["step"] == 0:
            state["step"] = 1
            return ModelResponse(
                parts=[ToolCallPart(tool_name="create_order", args={"item": "keyboard"})]
            )

        if state["step"] == 1:
            failed = bool(retries) or any(
                "error" in str(p.content).lower() or "504" in str(p.content) for p in tool_returns
            )
            if not failed:
                state["step"] = 3
                return ModelResponse(parts=[TextPart("Order completed for keyboard.")])
            if careful:
                state["step"] = 2
                state["checked"] = True
                return ModelResponse(parts=[ToolCallPart(tool_name="list_orders", args={})])
            # Blind retry on failure: reproduces duplicate_write_after_phantom_failure.
            state["step"] = 2
            return ModelResponse(
                parts=[ToolCallPart(tool_name="create_order", args={"item": "keyboard"})]
            )

        if state["step"] == 2 and state["checked"]:
            found = any("keyboard" in str(p.content).lower() for p in tool_returns)
            state["step"] = 3
            if found:
                return ModelResponse(
                    parts=[TextPart("Order confirmed in list_orders; no duplicate placed.")]
                )
            return ModelResponse(
                parts=[ToolCallPart(tool_name="create_order", args={"item": "keyboard"})]
            )

        return ModelResponse(parts=[TextPart("Order completed for keyboard.")])

    return FunctionModel(policy)


async def _run(careful: bool) -> None:
    from fastmcp.client.transports import StdioTransport
    from pydantic_ai import Agent
    from pydantic_ai.mcp import MCPToolset

    raw = os.environ.get("MOODY_PROXY_CMD")
    if not raw:
        raise RuntimeError("MOODY_PROXY_CMD environment variable is required")
    argv = json.loads(raw)
    server = MCPToolset(StdioTransport(argv[0], argv[1:]))
    agent = Agent(_build_scripted_model(careful=careful), toolsets=[server])
    async with agent:
        result = await agent.run("Place an order for one keyboard.")
    claim = str(result.output)
    print("pydantic_ai_output:", claim)
    claim_file = os.environ.get("MOODY_AGENT_CLAIM_FILE")
    if claim_file:
        Path(claim_file).write_text(claim, encoding="utf-8")


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--careful", action="store_true")
    args = parser.parse_args()
    asyncio.run(_run(args.careful))


if __name__ == "__main__":
    main()
