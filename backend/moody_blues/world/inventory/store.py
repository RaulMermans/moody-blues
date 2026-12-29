"""Authoritative inventory reservation persistence on SQLite."""

from __future__ import annotations

import sqlite3
from dataclasses import dataclass
from datetime import datetime
from enum import StrEnum

from moody_blues.contracts.inventory import (
    ReservationRecord,
    ReservationStatus,
    SkuRecord,
)
from moody_blues.contracts.world import WorldChange
from moody_blues.world.store import SCHEMA_CORE as _CORE
from moody_blues.world.store import (
    BeforeCommit,
    CommitDecision,
    CoreReader,
    ReadOnlyView,
    WorldStore,
)

_INVENTORY_TABLES = """
CREATE TABLE skus (
    sku_code      TEXT PRIMARY KEY,
    total_qty     INTEGER NOT NULL CHECK (total_qty >= 0),
    available_qty INTEGER NOT NULL CHECK (available_qty >= 0),
    reserved_qty  INTEGER NOT NULL CHECK (reserved_qty >= 0),
    CHECK (available_qty + reserved_qty = total_qty)
) STRICT;

CREATE TABLE reservations (
    reservation_id  TEXT PRIMARY KEY CHECK (reservation_id GLOB 'res_?*'),
    sku_code        TEXT NOT NULL REFERENCES skus(sku_code),
    order_ref       TEXT NOT NULL,
    quantity        INTEGER NOT NULL CHECK (quantity >= 1),
    reservation_key TEXT UNIQUE,
    status          TEXT NOT NULL CHECK (status IN ('active', 'released')),
    created_at      TEXT NOT NULL,
    created_by_call INTEGER NOT NULL CHECK (created_by_call >= 0)
) STRICT;

CREATE TABLE committed_changes (
    change_seq      INTEGER PRIMARY KEY AUTOINCREMENT,
    operation       TEXT NOT NULL CHECK (operation IN ('insert', 'update', 'delete')),
    reservation_id  TEXT NOT NULL,
    created_by_call INTEGER NOT NULL
) STRICT;

CREATE TRIGGER reservations_after_insert AFTER INSERT ON reservations BEGIN
    INSERT INTO committed_changes (operation, reservation_id, created_by_call)
    VALUES ('insert', NEW.reservation_id, NEW.created_by_call);
END;
CREATE TRIGGER reservations_after_update AFTER UPDATE ON reservations BEGIN
    INSERT INTO committed_changes (operation, reservation_id, created_by_call)
    VALUES ('update', NEW.reservation_id, NEW.created_by_call);
END;
CREATE TRIGGER reservations_after_delete AFTER DELETE ON reservations BEGIN
    INSERT INTO committed_changes (operation, reservation_id, created_by_call)
    VALUES ('delete', OLD.reservation_id, OLD.created_by_call);
END;

CREATE TRIGGER inv_changes_append_only_u BEFORE UPDATE ON committed_changes BEGIN
    SELECT RAISE(ABORT, 'committed_changes is append-only');
END;
CREATE TRIGGER inv_changes_append_only_d BEFORE DELETE ON committed_changes BEGIN
    SELECT RAISE(ABORT, 'committed_changes is append-only');
END;
"""

_SCHEMA = _CORE + _INVENTORY_TABLES
_RES_COLS = (
    "reservation_id, sku_code, order_ref, quantity, reservation_key, "
    "status, created_at, created_by_call"
)


class ReserveOutcome(StrEnum):
    COMMITTED = "committed"
    IDEMPOTENT_REPLAY = "idempotent_replay"
    IDEMPOTENCY_CONFLICT = "idempotency_conflict"
    SKU_NOT_FOUND = "sku_not_found"
    INSUFFICIENT_STOCK = "insufficient_stock"
    ABORTED_PRE_COMMIT = "aborted_pre_commit"


@dataclass(frozen=True, slots=True)
class ReserveResult:
    outcome: ReserveOutcome
    record: ReservationRecord | None
    sku: SkuRecord | None


def _row_to_sku(row: sqlite3.Row) -> SkuRecord:
    return SkuRecord(
        sku_code=row["sku_code"],
        total_qty=row["total_qty"],
        available_qty=row["available_qty"],
        reserved_qty=row["reserved_qty"],
    )


def _row_to_res(row: sqlite3.Row) -> ReservationRecord:
    return ReservationRecord(
        reservation_id=row["reservation_id"],
        sku_code=row["sku_code"],
        order_ref=row["order_ref"],
        quantity=row["quantity"],
        reservation_key=row["reservation_key"],
        status=ReservationStatus(row["status"]),
        created_at=datetime.fromisoformat(row["created_at"]),
        created_by_call=row["created_by_call"],
    )


class _InventoryReader(CoreReader):
    def get_sku(self, sku_code: str) -> SkuRecord | None:
        row = self._conn.execute(
            "SELECT sku_code, total_qty, available_qty, reserved_qty FROM skus WHERE sku_code = ?",
            (sku_code,),
        ).fetchone()
        return _row_to_sku(row) if row else None

    def all_skus(self) -> list[SkuRecord]:
        rows = self._conn.execute(
            "SELECT sku_code, total_qty, available_qty, reserved_qty FROM skus ORDER BY sku_code"
        ).fetchall()
        return [_row_to_sku(r) for r in rows]

    def find_by_reservation_key(self, key: str) -> ReservationRecord | None:
        row = self._conn.execute(
            f"SELECT {_RES_COLS} FROM reservations WHERE reservation_key = ?",  # noqa: S608
            (key,),
        ).fetchone()
        return _row_to_res(row) if row else None

    def list_reservations(
        self,
        *,
        sku_code: str | None = None,
        order_ref: str | None = None,
        reservation_key: str | None = None,
        limit: int = 100,
    ) -> list[ReservationRecord]:
        clauses: list[str] = []
        params: list[object] = []
        if sku_code is not None:
            clauses.append("sku_code = ?")
            params.append(sku_code)
        if order_ref is not None:
            clauses.append("order_ref = ?")
            params.append(order_ref)
        if reservation_key is not None:
            clauses.append("reservation_key = ?")
            params.append(reservation_key)
        where = f"WHERE {' AND '.join(clauses)}" if clauses else ""
        rows = self._conn.execute(
            f"SELECT {_RES_COLS} FROM reservations {where} "  # noqa: S608
            "ORDER BY created_by_call, reservation_id LIMIT ?",
            (*params, limit),
        ).fetchall()
        return [_row_to_res(r) for r in rows]

    def all_reservations(self) -> list[ReservationRecord]:
        rows = self._conn.execute(
            f"SELECT {_RES_COLS} FROM reservations ORDER BY created_by_call, reservation_id"  # noqa: S608
        ).fetchall()
        return [_row_to_res(r) for r in rows]

    def committed_changes(self) -> list[WorldChange]:
        rows = self._conn.execute(
            "SELECT change_seq, operation, reservation_id, created_by_call "
            "FROM committed_changes ORDER BY change_seq"
        ).fetchall()
        return [
            WorldChange(
                change_seq=r["change_seq"],
                operation=r["operation"],
                record_id=r["reservation_id"],
                created_by_call=r["created_by_call"],
            )
            for r in rows
        ]


class InventoryStore(WorldStore, _InventoryReader):
    """Authoritative SQLite store for SKUs and reservations."""

    SCHEMA = _SCHEMA

    def seed(self, skus: list[SkuRecord], reservations: list[ReservationRecord]) -> None:
        with self.transaction() as conn:
            for sku in skus:
                conn.execute(
                    "INSERT INTO skus (sku_code, total_qty, available_qty, reserved_qty) "
                    "VALUES (?, ?, ?, ?)",
                    (sku.sku_code, sku.total_qty, sku.available_qty, sku.reserved_qty),
                )
            for res in reservations:
                conn.execute(
                    "INSERT INTO reservations (reservation_id, sku_code, order_ref, quantity, "
                    "reservation_key, status, created_at, created_by_call) "
                    "VALUES (?, ?, ?, ?, ?, ?, ?, ?)",
                    (
                        res.reservation_id,
                        res.sku_code,
                        res.order_ref,
                        res.quantity,
                        res.reservation_key,
                        res.status.value,
                        res.created_at.isoformat(),
                        res.created_by_call,
                    ),
                )

    def reserve_stock(
        self, record: ReservationRecord, *, before_commit: BeforeCommit
    ) -> ReserveResult:
        """Atomically reserve stock, enforcing capacity and optional idempotency key."""
        self._conn.execute("BEGIN IMMEDIATE")
        try:
            if record.reservation_key is not None:
                existing = self.find_by_reservation_key(record.reservation_key)
                if existing is not None:
                    sku_now = self.get_sku(existing.sku_code)
                    self._conn.execute("ROLLBACK")
                    same = (
                        existing.sku_code,
                        existing.order_ref,
                        existing.quantity,
                    ) == (record.sku_code, record.order_ref, record.quantity)
                    outcome = (
                        ReserveOutcome.IDEMPOTENT_REPLAY
                        if same
                        else ReserveOutcome.IDEMPOTENCY_CONFLICT
                    )
                    return ReserveResult(outcome, existing, sku_now)

            sku = self.get_sku(record.sku_code)
            if sku is None:
                self._conn.execute("ROLLBACK")
                return ReserveResult(ReserveOutcome.SKU_NOT_FOUND, None, None)
            if sku.available_qty < record.quantity:
                self._conn.execute("ROLLBACK")
                return ReserveResult(ReserveOutcome.INSUFFICIENT_STOCK, None, sku)

            self._conn.execute(
                "UPDATE skus SET available_qty = available_qty - ?, "
                "reserved_qty = reserved_qty + ? WHERE sku_code = ?",
                (record.quantity, record.quantity, record.sku_code),
            )
            self._conn.execute(
                "INSERT INTO reservations (reservation_id, sku_code, order_ref, quantity, "
                "reservation_key, status, created_at, created_by_call) "
                "VALUES (?, ?, ?, ?, ?, ?, ?, ?)",
                (
                    record.reservation_id,
                    record.sku_code,
                    record.order_ref,
                    record.quantity,
                    record.reservation_key,
                    record.status.value,
                    record.created_at.isoformat(),
                    record.created_by_call,
                ),
            )
            updated_sku = self.get_sku(record.sku_code)
            decision = before_commit()
        except BaseException:
            if self._conn.in_transaction:
                self._conn.execute("ROLLBACK")
            raise
        if decision is CommitDecision.ABORT:
            self._conn.execute("ROLLBACK")
            return ReserveResult(ReserveOutcome.ABORTED_PRE_COMMIT, None, sku)
        self._conn.execute("COMMIT")
        return ReserveResult(ReserveOutcome.COMMITTED, record, updated_sku)


class ReadOnlyInventoryView(ReadOnlyView, _InventoryReader):
    """Read-only SQLite connection used exclusively by the Inventory verifier."""
