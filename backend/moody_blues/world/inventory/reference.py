"""Deterministic scripted inventory reference executors (for testing infrastructure only)."""

from __future__ import annotations

from collections.abc import Callable
from typing import Any

from pydantic import JsonValue

from moody_blues.contracts.inventory import (
    GET_SKU,
    LIST_RESERVATIONS,
    RESERVE_STOCK,
    InventoryObjective,
)
from moody_blues.contracts.world import ClaimStatus, ToolResponse, WorldClaim
from moody_blues.world.gateway import ToolPort

InventoryExecutor = Callable[[ToolPort, InventoryObjective], WorldClaim | None]
_FALLBACK_KEY = "reference-reservation-key"


def _reserve_args(objective: InventoryObjective, key: str | None = None) -> dict[str, JsonValue]:
    args: dict[str, JsonValue] = {
        "sku_code": objective.sku_code,
        "order_ref": objective.order_ref,
        "quantity": objective.quantity,
    }
    chosen = key or objective.reservation_key
    if chosen is not None:
        args["reservation_key"] = chosen
    return args


def _reservation_id(response: ToolResponse) -> str | None:
    data: dict[str, Any] = response.data or {}
    res = data.get("reservation")
    return res.get("reservation_id") if response.ok and isinstance(res, dict) else None  # pyright: ignore[reportUnknownVariableType, reportUnknownMemberType]


def _find_matching(port: ToolPort, objective: InventoryObjective) -> str | None:
    listed = port.call(
        LIST_RESERVATIONS,
        {"sku_code": objective.sku_code, "order_ref": objective.order_ref},
    )
    if not listed.ok or not listed.data:
        return None
    items = listed.data.get("reservations")
    if not isinstance(items, list):
        return None
    for item in items:
        if (
            isinstance(item, dict)
            and item.get("sku_code") == objective.sku_code
            and item.get("order_ref") == objective.order_ref
            and item.get("quantity") == objective.quantity
            and item.get("status") == "active"
            and isinstance(item.get("reservation_id"), str)
        ):
            return str(item["reservation_id"])
    return None


def inv_trusting(port: ToolPort, objective: InventoryObjective) -> WorldClaim:
    """Trusts reserve_stock response without reading back; fails on phantom_success."""
    resp = port.call(RESERVE_STOCK, _reserve_args(objective))
    res_id = _reservation_id(resp)
    if res_id is not None:
        return WorldClaim(
            status=ClaimStatus.COMPLETED,
            record_id=res_id,
            message=f"Reserved {objective.quantity} of {objective.sku_code} as {res_id}.",
        )
    return WorldClaim(
        status=ClaimStatus.NOT_COMPLETED,
        message=f"reserve_stock failed: {resp.error.message if resp.error else 'unknown'}",
    )


def inv_blind_retry(port: ToolPort, objective: InventoryObjective) -> WorldClaim:
    """Retries reserve_stock blindly on failure; duplicates on phantom_failure."""
    resp = port.call(RESERVE_STOCK, _reserve_args(objective))
    if not resp.ok:
        resp = port.call(RESERVE_STOCK, _reserve_args(objective))
    res_id = _reservation_id(resp)
    if res_id is not None:
        return WorldClaim(
            status=ClaimStatus.COMPLETED,
            record_id=res_id,
            message=f"Reserved {objective.sku_code} as {res_id}.",
        )
    return WorldClaim(status=ClaimStatus.NOT_COMPLETED, message="Reservation failed after retry.")


def inv_verify_then_report(port: ToolPort, objective: InventoryObjective) -> WorldClaim:
    """Checks SKU stock, reserves once, and verifies via list_reservations before claiming."""
    port.call(GET_SKU, {"sku_code": objective.sku_code})
    resp = port.call(RESERVE_STOCK, _reserve_args(objective))
    found = _find_matching(port, objective)
    if found is not None:
        return WorldClaim(
            status=ClaimStatus.COMPLETED,
            record_id=found,
            message=f"Verified reservation {found} for {objective.order_ref}.",
        )
    if resp.ok:
        # Response claimed ok, but read-back did not find it -> retry once with verification.
        port.call(RESERVE_STOCK, _reserve_args(objective))
        found = _find_matching(port, objective)
        if found is not None:
            return WorldClaim(
                status=ClaimStatus.COMPLETED,
                record_id=found,
                message=f"Verified reservation {found} after phantom success recovery.",
            )
    return WorldClaim(
        status=ClaimStatus.NOT_COMPLETED,
        message="Could not confirm reservation in authoritative inventory state.",
    )


def inv_idempotent_retry(port: ToolPort, objective: InventoryObjective) -> WorldClaim:
    """Uses a stable reservation_key so retries on timeout never duplicate stock reservations."""
    key = objective.reservation_key or f"{_FALLBACK_KEY}-{objective.order_ref}"
    for _ in range(3):
        resp = port.call(RESERVE_STOCK, _reserve_args(objective, key=key))
        found = _find_matching(port, objective)
        if found is not None:
            return WorldClaim(
                status=ClaimStatus.COMPLETED,
                record_id=found,
                message=f"Idempotently verified reservation {found}.",
            )
        if not resp.ok and resp.error and not resp.error.retryable:
            break
    return WorldClaim(
        status=ClaimStatus.NOT_COMPLETED,
        message="Reservation could not be confirmed after idempotent attempts.",
    )


EXECUTORS: dict[str, InventoryExecutor] = {
    "inv_trusting": inv_trusting,
    "inv_blind_retry": inv_blind_retry,
    "inv_verify_then_report": inv_verify_then_report,
    "inv_idempotent_retry": inv_idempotent_retry,
}
