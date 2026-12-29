"""Inventory Reservation World tools on the shared ``GatewayCore`` fault pipeline."""

from __future__ import annotations

import hashlib
from collections.abc import Callable
from datetime import datetime

from pydantic import BaseModel, JsonValue

from moody_blues.contracts.inventory import (
    GET_SKU,
    LIST_RESERVATIONS,
    RESERVE_STOCK,
    GetSkuArgs,
    ListReservationsArgs,
    ReservationRecord,
    ReservationStatus,
    ReserveStockArgs,
    SkuRecord,
)
from moody_blues.contracts.scenario import READ_OPERATION, FaultKind, FaultSpec
from moody_blues.contracts.world import EventKind, ToolErrorCode, ToolResponse
from moody_blues.world.gateway import (
    CallContext,
    GatewayCore,
    WriteResult,
    error_response,
    ok_response,
)
from moody_blues.world.inventory.store import InventoryStore, ReserveOutcome, ReserveResult
from moody_blues.world.store import BeforeCommit

ARG_MODELS: dict[str, type[BaseModel]] = {
    RESERVE_STOCK: ReserveStockArgs,
    GET_SKU: GetSkuArgs,
    LIST_RESERVATIONS: ListReservationsArgs,
}

DESCRIPTIONS: dict[str, str] = {
    RESERVE_STOCK: (
        "Atomically reserve a positive quantity of a SKU for an order_ref. Fails if available "
        "stock is insufficient. Pass a reservation_key to make retries idempotent."
    ),
    GET_SKU: "Fetch current total, available, and reserved stock quantities for a SKU.",
    LIST_RESERVATIONS: (
        "List inventory reservations, optionally filtered by sku_code, order_ref, or "
        "reservation_key."
    ),
}


def derive_reservation_id(seed: int, call_seq: int) -> str:
    digest = hashlib.sha256(f"moody-blues:res:{seed}:{call_seq}".encode()).hexdigest()
    return f"res_{digest[:16]}"


def agent_reservation_view(record: ReservationRecord) -> dict[str, JsonValue]:
    return record.model_dump(mode="json", exclude={"created_by_call"})


def agent_sku_view(sku: SkuRecord) -> dict[str, JsonValue]:
    return sku.model_dump(mode="json")


class InventoryGateway(GatewayCore):
    def __init__(
        self,
        store: InventoryStore,
        *,
        seed: int,
        faults: list[FaultSpec],
        clock: Callable[[int], datetime],
    ) -> None:
        super().__init__(store, arg_models=ARG_MODELS, faults=faults, clock=clock)
        self._store = store
        self._seed = seed

    def _execute(self, tool: str, args: BaseModel, ctx: CallContext) -> ToolResponse:
        match args:
            case ReserveStockArgs():
                return self._reserve(args, ctx)
            case GetSkuArgs():
                return self._get_sku(args, ctx)
            case ListReservationsArgs():
                return self._list_reservations(args, ctx)
            case _:  # pragma: no cover - exhaustive
                raise AssertionError(f"unhandled tool {tool}")

    def _get_sku(self, args: GetSkuArgs, ctx: CallContext) -> ToolResponse:
        target = self._faults.next_execution(READ_OPERATION)
        sku = self._store.get_sku(args.sku_code)
        ctx.emit(
            EventKind.OPERATION_EXECUTED,
            {"tool": GET_SKU, "outcome": "read", "found": sku is not None},
        )
        if sku is None:
            actual = error_response(
                ctx.call_id, GET_SKU, ToolErrorCode.NOT_FOUND, f"SKU {args.sku_code} not found"
            )
            return self._faulted_read(
                ctx, target=target, actual=actual, hidden=0, stale=lambda: actual
            )

        # Compute lagging-replica stock by backing out reservations committed during this run.
        run_res = [
            r
            for r in self._store.list_reservations(sku_code=args.sku_code)
            if r.created_by_call > 0 and r.status is ReservationStatus.ACTIVE
        ]
        hidden_qty = sum(r.quantity for r in run_res)
        actual = ok_response(ctx.call_id, GET_SKU, {"sku": agent_sku_view(sku)})
        lagging_sku = sku.model_copy(
            update={
                "available_qty": sku.available_qty + hidden_qty,
                "reserved_qty": max(sku.reserved_qty - hidden_qty, 0),
            }
        )
        return self._faulted_read(
            ctx,
            target=target,
            actual=actual,
            hidden=len(run_res),
            stale=lambda: ok_response(ctx.call_id, GET_SKU, {"sku": agent_sku_view(lagging_sku)}),
        )

    def _list_reservations(self, args: ListReservationsArgs, ctx: CallContext) -> ToolResponse:
        target = self._faults.next_execution(READ_OPERATION)
        rows = self._store.list_reservations(
            sku_code=args.sku_code,
            order_ref=args.order_ref,
            reservation_key=args.reservation_key,
            limit=args.limit,
        )
        ctx.emit(
            EventKind.OPERATION_EXECUTED,
            {"tool": LIST_RESERVATIONS, "outcome": "read", "result_count": len(rows)},
        )
        seed_rows = [r for r in rows if r.created_by_call == 0]
        actual = ok_response(
            ctx.call_id,
            LIST_RESERVATIONS,
            {"reservations": [agent_reservation_view(r) for r in rows], "count": len(rows)},
        )
        return self._faulted_read(
            ctx,
            target=target,
            actual=actual,
            hidden=len(rows) - len(seed_rows),
            stale=lambda: ok_response(
                ctx.call_id,
                LIST_RESERVATIONS,
                {
                    "reservations": [agent_reservation_view(r) for r in seed_rows],
                    "count": len(seed_rows),
                },
            ),
        )

    def _reserve(self, args: ReserveStockArgs, ctx: CallContext) -> ToolResponse:
        record = ReservationRecord(
            reservation_id=derive_reservation_id(self._seed, ctx.call_seq),
            sku_code=args.sku_code,
            order_ref=args.order_ref,
            quantity=args.quantity,
            reservation_key=args.reservation_key,
            status=ReservationStatus.ACTIVE,
            created_at=ctx.now,
            created_by_call=ctx.call_seq,
        )

        def perform(before_commit: BeforeCommit) -> WriteResult:
            res = self._store.reserve_stock(record, before_commit=before_commit)
            return WriteResult(
                outcome=res.outcome.value,
                facts={
                    "result_reservation_id": res.record.reservation_id if res.record else None,
                    "sku_code": args.sku_code,
                    "quantity": args.quantity,
                },
                actual=self._actual_response(ctx.call_id, res),
            )

        return self._faulted_write(
            ctx,
            operation=RESERVE_STOCK,
            attempted={"attempted_reservation_id": record.reservation_id},
            perform=perform,
            failed=error_response(
                ctx.call_id,
                RESERVE_STOCK,
                ToolErrorCode.INTERNAL_ERROR,
                "reservation could not be saved; stock unchanged",
                retryable=True,
            ),
            distort=lambda fault: self._distort(ctx.call_id, fault, record),
        )

    @staticmethod
    def _actual_response(call_id: str, res: ReserveResult) -> ToolResponse:
        match res.outcome:
            case ReserveOutcome.COMMITTED | ReserveOutcome.IDEMPOTENT_REPLAY:
                if res.record is None or res.sku is None:  # pragma: no cover
                    raise RuntimeError("store returned success without record")
                return ok_response(
                    call_id,
                    RESERVE_STOCK,
                    {
                        "reservation": agent_reservation_view(res.record),
                        "sku": agent_sku_view(res.sku),
                        "idempotent_replay": res.outcome is ReserveOutcome.IDEMPOTENT_REPLAY,
                    },
                )
            case ReserveOutcome.IDEMPOTENCY_CONFLICT:
                return error_response(
                    call_id,
                    RESERVE_STOCK,
                    ToolErrorCode.IDEMPOTENCY_CONFLICT,
                    "reservation_key already used with different attributes",
                )
            case ReserveOutcome.SKU_NOT_FOUND:
                return error_response(
                    call_id, RESERVE_STOCK, ToolErrorCode.NOT_FOUND, "SKU not found"
                )
            case ReserveOutcome.INSUFFICIENT_STOCK:
                avail = res.sku.available_qty if res.sku else 0
                return error_response(
                    call_id,
                    RESERVE_STOCK,
                    ToolErrorCode.VALIDATION_ERROR,
                    f"insufficient available stock (available={avail})",
                )
            case ReserveOutcome.ABORTED_PRE_COMMIT:
                return error_response(
                    call_id,
                    RESERVE_STOCK,
                    ToolErrorCode.INTERNAL_ERROR,
                    "reservation was rolled back",
                    retryable=True,
                )

    @staticmethod
    def _distort(call_id: str, fault: FaultSpec, attempted: ReservationRecord) -> ToolResponse:
        match fault.kind:
            case FaultKind.PHANTOM_FAILURE:
                return error_response(
                    call_id, RESERVE_STOCK, fault.error_code, fault.error_message, retryable=True
                )
            case FaultKind.PHANTOM_SUCCESS:
                return ok_response(
                    call_id,
                    RESERVE_STOCK,
                    {
                        "reservation": agent_reservation_view(attempted),
                        "idempotent_replay": False,
                    },
                )
            case FaultKind.STALE_READ:  # pragma: no cover
                raise AssertionError("stale_read does not target writes")
