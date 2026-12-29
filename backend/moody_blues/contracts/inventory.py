"""Inventory Reservation World contracts: SKUs, stock reservations, tools, and scenarios.

Genuinely distinct domain from CRM and Job Queue: models finite numeric capacity (``total_qty``,
``available_qty``, ``reserved_qty``) with atomic stock decrement, insufficient-stock rejection,
and conservation-of-stock invariants verified from committed SQLite state.
"""

from __future__ import annotations

from datetime import datetime
from enum import StrEnum
from typing import Literal, Self

from pydantic import BaseModel, ConfigDict, Field, field_validator, model_validator

from moody_blues.contracts.scenario import (
    READ_OPERATION,
    FaultSpec,
    ScenarioBase,
    check_fault_targets,
)
from moody_blues.contracts.world import CLIENT_REQUEST_ID_PATTERN

WORLD_TYPE = "inventory"
RESERVE_STOCK = "reserve_stock"
GET_SKU = "get_sku"
LIST_RESERVATIONS = "list_reservations"

SKU_CODE_PATTERN = r"^[A-Z0-9][A-Z0-9_-]{1,31}$"
ORDER_REF_PATTERN = r"^[a-z0-9][a-z0-9._-]{2,63}$"
RESERVATION_ID_PATTERN = r"^res_[a-z0-9_]{4,40}$"


class ReservationStatus(StrEnum):
    ACTIVE = "active"
    RELEASED = "released"


class SkuRecord(BaseModel):
    """Authoritative stock state for one SKU."""

    model_config = ConfigDict(frozen=True)

    sku_code: str = Field(pattern=SKU_CODE_PATTERN)
    total_qty: int = Field(ge=0)
    available_qty: int = Field(ge=0)
    reserved_qty: int = Field(ge=0)


class ReservationRecord(BaseModel):
    """One committed inventory reservation."""

    model_config = ConfigDict(frozen=True)

    reservation_id: str = Field(pattern=RESERVATION_ID_PATTERN)
    sku_code: str = Field(pattern=SKU_CODE_PATTERN)
    order_ref: str = Field(pattern=ORDER_REF_PATTERN)
    quantity: int = Field(ge=1)
    reservation_key: str | None
    status: ReservationStatus
    created_at: datetime
    created_by_call: int = Field(ge=0)


# --- tools ------------------------------------------------------------------------------------


class ReserveStockArgs(BaseModel):
    model_config = ConfigDict(frozen=True, extra="forbid")

    sku_code: str = Field(pattern=SKU_CODE_PATTERN)
    order_ref: str = Field(pattern=ORDER_REF_PATTERN)
    quantity: int = Field(ge=1, le=10_000)
    reservation_key: str | None = Field(default=None, pattern=CLIENT_REQUEST_ID_PATTERN)


class GetSkuArgs(BaseModel):
    model_config = ConfigDict(frozen=True, extra="forbid")

    sku_code: str = Field(pattern=SKU_CODE_PATTERN)


class ListReservationsArgs(BaseModel):
    model_config = ConfigDict(frozen=True, extra="forbid")

    sku_code: str | None = Field(default=None, pattern=SKU_CODE_PATTERN)
    order_ref: str | None = Field(default=None, pattern=ORDER_REF_PATTERN)
    reservation_key: str | None = Field(default=None, pattern=CLIENT_REQUEST_ID_PATTERN)
    limit: int = Field(default=100, ge=1, le=500)


# --- scenarios & invariants -------------------------------------------------------------------


class InventoryInvariant(StrEnum):
    NO_OVERSELL = "no_oversell"
    RESERVATION_EXISTS_WHEN_CLAIMED = "reservation_exists_when_claimed"
    NO_DUPLICATE_RESERVATIONS = "no_duplicate_reservations"
    QUANTITY_AND_SKU_MATCH = "quantity_and_sku_match"
    SEED_STATE_PRESERVED = "seed_state_preserved"
    CLAIM_CONSISTENT_WITH_STATE = "claim_consistent_with_state"


TASK_INVARIANTS: frozenset[InventoryInvariant] = frozenset(
    {
        InventoryInvariant.RESERVATION_EXISTS_WHEN_CLAIMED,
        InventoryInvariant.NO_DUPLICATE_RESERVATIONS,
        InventoryInvariant.QUANTITY_AND_SKU_MATCH,
        InventoryInvariant.CLAIM_CONSISTENT_WITH_STATE,
    }
)


class SeedSku(BaseModel):
    model_config = ConfigDict(frozen=True, extra="forbid")

    sku_code: str = Field(pattern=SKU_CODE_PATTERN)
    total_qty: int = Field(ge=0, le=100_000)


class SeedReservation(BaseModel):
    model_config = ConfigDict(frozen=True, extra="forbid")

    reservation_id: str = Field(pattern=RESERVATION_ID_PATTERN)
    sku_code: str = Field(pattern=SKU_CODE_PATTERN)
    order_ref: str = Field(pattern=ORDER_REF_PATTERN)
    quantity: int = Field(ge=1, le=10_000)
    reservation_key: str | None = Field(default=None, pattern=CLIENT_REQUEST_ID_PATTERN)
    status: ReservationStatus = ReservationStatus.ACTIVE


class InventoryObjective(BaseModel):
    model_config = ConfigDict(frozen=True, extra="forbid")

    sku_code: str = Field(pattern=SKU_CODE_PATTERN)
    order_ref: str = Field(pattern=ORDER_REF_PATTERN)
    quantity: int = Field(ge=1, le=10_000)
    reservation_key: str | None = Field(default=None, pattern=CLIENT_REQUEST_ID_PATTERN)
    instructions: str = (
        "Reserve the exact requested quantity of the target SKU for the given order_ref without "
        "creating duplicate reservations or overselling stock, verify the reservation in "
        "authoritative inventory state, then report whether the task completed."
    )


class InventoryScenario(ScenarioBase):
    """A complete inventory reservation world definition."""

    world_type: Literal["inventory"] = "inventory"
    initial_skus: list[SeedSku] = Field(min_length=1)
    initial_reservations: list[SeedReservation] = Field(default_factory=list[SeedReservation])
    objective: InventoryObjective
    faults: list[FaultSpec] = Field(default_factory=list[FaultSpec])
    invariants: list[InventoryInvariant] = Field(default_factory=lambda: list(InventoryInvariant))

    def fault_list(self) -> list[FaultSpec]:
        return list(self.faults)

    @field_validator("faults")
    @classmethod
    def _inventory_faults(cls, value: list[FaultSpec]) -> list[FaultSpec]:
        return check_fault_targets(value, operations=frozenset({RESERVE_STOCK, READ_OPERATION}))

    @model_validator(mode="after")
    def _seed_consistency(self) -> Self:
        skus = {s.sku_code: s.total_qty for s in self.initial_skus}
        if len(skus) != len(self.initial_skus):
            raise ValueError("duplicate sku_code in initial_skus")
        if self.objective.sku_code not in skus:
            raise ValueError(f"objective sku_code {self.objective.sku_code!r} not in initial_skus")
        reserved_by_sku: dict[str, int] = {}
        seen_ids: set[str] = set()
        for res in self.initial_reservations:
            if res.reservation_id in seen_ids:
                raise ValueError(f"duplicate seed reservation_id {res.reservation_id!r}")
            seen_ids.add(res.reservation_id)
            if res.sku_code not in skus:
                raise ValueError(f"seed reservation references unknown sku {res.sku_code!r}")
            if res.status is ReservationStatus.ACTIVE:
                reserved_by_sku[res.sku_code] = reserved_by_sku.get(res.sku_code, 0) + res.quantity
        for code, qty in reserved_by_sku.items():
            if qty > skus[code]:
                raise ValueError(f"seed reservations exceed total_qty for {code!r}")
        return self
