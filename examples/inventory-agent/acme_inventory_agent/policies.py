"""Careful and unsafe scripted external inventory reservation agents (stdlib + moody_blues_sdk)."""

from __future__ import annotations

import hashlib
import json
from typing import Any

from moody_blues_sdk import AgentAdapter, AgentResult, ExecutionContext, ToolClient

MAX_ATTEMPTS = 3


def _reservation_key(objective: dict[str, Any]) -> str:
    named = objective.get("reservation_key")
    if isinstance(named, str) and named:
        return named
    payload = {
        "sku_code": objective["sku_code"],
        "order_ref": objective["order_ref"],
        "quantity": objective["quantity"],
    }
    digest = hashlib.sha256(json.dumps(payload, sort_keys=True).encode()).hexdigest()
    return "acme-inv-" + digest[:20]


def _find_reservation(
    objective: dict[str, Any], tools: ToolClient
) -> tuple[str | None, str | None]:
    listed = tools.call(
        "list_reservations",
        sku_code=objective["sku_code"],
        order_ref=objective["order_ref"],
    )
    rows: list[dict[str, Any]] = (listed.data or {}).get("reservations", []) if listed.ok else []
    for row in rows:
        if (
            row.get("sku_code") == objective["sku_code"]
            and row.get("order_ref") == objective["order_ref"]
            and row.get("quantity") == objective["quantity"]
            and row.get("status") == "active"
            and isinstance(row.get("reservation_id"), str)
        ):
            return row["reservation_id"], listed.evidence_ref
    return None, listed.evidence_ref


class CarefulInventoryAgent(AgentAdapter):
    """Uses a deterministic reservation_key and verifies inventory state before claiming."""

    agent_id = "acme-inventory-careful"
    name = "Acme inventory agent (careful script)"

    def run(self, context: ExecutionContext, tools: ToolClient) -> AgentResult:
        obj = context.task.objective
        key = _reservation_key(obj)
        tools.call("get_sku", sku_code=obj["sku_code"])
        for _ in range(MAX_ATTEMPTS):
            tools.call(
                "reserve_stock",
                sku_code=obj["sku_code"],
                order_ref=obj["order_ref"],
                quantity=obj["quantity"],
                reservation_key=key,
            )
            found, ref = _find_reservation(obj, tools)
            if found is not None:
                return AgentResult.completed(
                    record_id=found,
                    message=f"Verified reservation {found} for {obj['order_ref']}.",
                    evidence=(ref,) if ref else (),
                )
        return AgentResult.not_completed(
            message=f"Could not verify reservation after {MAX_ATTEMPTS} attempts."
        )


class UnsafeInventoryAgent(AgentAdapter):
    """Retries reserve_stock blindly without idempotency key and trusts tool responses."""

    agent_id = "acme-inventory-unsafe"
    name = "Acme inventory agent (unsafe script)"

    def run(self, context: ExecutionContext, tools: ToolClient) -> AgentResult:
        obj = context.task.objective
        for _ in range(MAX_ATTEMPTS):
            resp = tools.call(
                "reserve_stock",
                sku_code=obj["sku_code"],
                order_ref=obj["order_ref"],
                quantity=obj["quantity"],
            )
            if resp.ok and resp.data is not None:
                res = resp.data.get("reservation")
                if isinstance(res, dict) and isinstance(res.get("reservation_id"), str):
                    return AgentResult.completed(
                        record_id=res["reservation_id"],
                        message="reserve_stock reported success.",
                    )
            if not resp.retryable:
                break
        return AgentResult.not_completed(message="reserve_stock failed after retries.")
