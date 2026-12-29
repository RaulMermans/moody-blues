"""One Inventory Reservation World instance on the shared ``WorldBase`` lifecycle."""

from __future__ import annotations

from moody_blues.contracts.inventory import (
    InventoryScenario,
    ReservationRecord,
    ReservationStatus,
    SkuRecord,
)
from moody_blues.contracts.world import EventKind
from moody_blues.world.engine import WorldBase
from moody_blues.world.inventory.gateway import InventoryGateway
from moody_blues.world.inventory.store import InventoryStore, ReadOnlyInventoryView


class InventoryWorld(
    WorldBase[InventoryScenario, InventoryStore, ReadOnlyInventoryView, InventoryGateway]
):
    def _initialize(self) -> None:
        s = self.scenario
        store = InventoryStore.initialize(self.db_path, meta=self._meta())
        reserved_by_sku: dict[str, int] = {}
        seed_res: list[ReservationRecord] = []
        for r in s.initial_reservations:
            if r.status is ReservationStatus.ACTIVE:
                reserved_by_sku[r.sku_code] = reserved_by_sku.get(r.sku_code, 0) + r.quantity
            seed_res.append(
                ReservationRecord(
                    reservation_id=r.reservation_id,
                    sku_code=r.sku_code,
                    order_ref=r.order_ref,
                    quantity=r.quantity,
                    reservation_key=r.reservation_key,
                    status=r.status,
                    created_at=s.clock.start,
                    created_by_call=0,
                )
            )
        seed_skus = [
            SkuRecord(
                sku_code=sku.sku_code,
                total_qty=sku.total_qty,
                available_qty=sku.total_qty - reserved_by_sku.get(sku.sku_code, 0),
                reserved_qty=reserved_by_sku.get(sku.sku_code, 0),
            )
            for sku in s.initial_skus
        ]
        store.seed(seed_skus, seed_res)
        store.append_event(
            EventKind.WORLD_INITIALIZED,
            call_seq=None,
            logical_time=s.clock.start,
            payload={
                "scenario_ref": s.ref,
                "seed_sku_codes": [k.sku_code for k in seed_skus],
                "seed_reservation_ids": [r.reservation_id for r in seed_res],
                "faults": [f.model_dump(mode="json") for f in s.faults],
            },
        )
        self._store = store
        self._gateway = InventoryGateway(
            store, seed=s.seed, faults=list(s.faults), clock=self.clock
        )

    def view(self) -> ReadOnlyInventoryView:
        self._require_open()
        return ReadOnlyInventoryView(self.db_path)
