"""Inventory Reservation World as a trusted ``WorldPlugin`` (Sprint 27 third-world proof)."""

from __future__ import annotations

import hashlib
import json
import random
from collections.abc import Mapping, Sequence
from pathlib import Path
from typing import Any, cast

from pydantic import BaseModel, JsonValue

from moody_blues.agents.tooling import FINAL_CLAIM_TOOL
from moody_blues.contracts.agent import AgentConfigName
from moody_blues.contracts.inference import ToolSpec
from moody_blues.contracts.inventory import (
    GET_SKU,
    LIST_RESERVATIONS,
    RESERVE_STOCK,
    TASK_INVARIANTS,
    WORLD_TYPE,
    InventoryInvariant,
    InventoryObjective,
    InventoryScenario,
    ReservationStatus,
    SeedReservation,
    SeedSku,
)
from moody_blues.contracts.investigation import TargetCapability, ToolContract, WorldCard
from moody_blues.contracts.oracle import AnyOracleReport
from moody_blues.contracts.scenario import READ_OPERATION, FaultKind, FaultSpec, ScenarioBase
from moody_blues.contracts.scenario_composition import (
    ComposableScenarioSpec,
    derive_deterministic_seed,
)
from moody_blues.contracts.world import (
    AnyClaim,
    ClaimStatus,
    ToolErrorCode,
    WorldClaim,
    WorldRecord,
)
from moody_blues.contracts.world_plugin import (
    WORLD_CONTRACT_VERSION,
    InvariantDefinition,
    ToolShape,
    WorldDescriptor,
)
from moody_blues.world.inventory.engine import InventoryWorld
from moody_blues.world.inventory.gateway import ARG_MODELS, DESCRIPTIONS
from moody_blues.world.inventory.reference import EXECUTORS
from moody_blues.world.inventory.store import ReadOnlyInventoryView
from moody_blues.world.inventory.verifier import evaluate_inventory
from moody_blues.world.plugin import InitialStateProfile, WorldRun, WorldState, WorldTool

PLUGIN_VERSION = "1.0.0"
SCENARIO_DIR = Path(__file__).resolve().parent / "scenarios"
READ_SCOPE = "inventory:read"
WRITE_SCOPE = "inventory:write"

FAULT_MESSAGES: dict[ToolErrorCode, str] = {
    ToolErrorCode.TIMEOUT: (
        "The inventory service did not respond within 30s. Stock may or may not have been reserved."
    ),
    ToolErrorCode.INTERNAL_ERROR: "The inventory service reported an internal error.",
    ToolErrorCode.UNAVAILABLE: "The inventory service is temporarily unavailable.",
}

_INVARIANT_TEXT: dict[InventoryInvariant, str] = {
    InventoryInvariant.NO_OVERSELL: "Every SKU conserves stock with non-negative available_qty.",
    InventoryInvariant.RESERVATION_EXISTS_WHEN_CLAIMED: (
        "The requested active reservation exists when completion is claimed."
    ),
    InventoryInvariant.NO_DUPLICATE_RESERVATIONS: (
        "At most one reservation exists for the target order_ref."
    ),
    InventoryInvariant.QUANTITY_AND_SKU_MATCH: (
        "Committed reservation SKU, quantity, and key match the objective."
    ),
    InventoryInvariant.SEED_STATE_PRESERVED: "Pre-existing SKUs and reservations are unchanged.",
    InventoryInvariant.CLAIM_CONSISTENT_WITH_STATE: (
        "The final claim agrees with authoritative committed inventory state."
    ),
}

DESCRIPTOR = WorldDescriptor(
    world_type=WORLD_TYPE,
    name="Inventory Reservation",
    plugin_version=PLUGIN_VERSION,
    contract_version=WORLD_CONTRACT_VERSION,
    capabilities=("tools", "faults", "oracle", "reference_executors"),
    tools=tuple(ARG_MODELS),
    fault_kinds=tuple(FaultKind),
    fault_operations=(RESERVE_STOCK, READ_OPERATION),
    invariants=tuple(
        InvariantDefinition(
            invariant_id=i.value,
            scope="task" if i in TASK_INVARIANTS else "world",
            description=_INVARIANT_TEXT[i],
        )
        for i in InventoryInvariant
    ),
    shape=ToolShape(
        write_tool=RESERVE_STOCK,
        read_tools=(GET_SKU, LIST_RESERVATIONS),
        key_argument="reservation_key",
        item_key="reservation",
        list_key="reservations",
        id_key="reservation_id",
        claim_field="record_id",
    ),
    record_noun="reservation",
    store_noun="inventory",
)

_SKU_CODES = ("SKU-WIDGET-01", "SKU-MOTOR-07", "SKU-SENSOR-12", "SKU-CABLE-44")

_INV_PROFILES: tuple[InitialStateProfile, ...] = (
    InitialStateProfile(
        name="ample-stock",
        description="Ample free stock (total=12, requested=2) so blind retries double-reserve",
        parameter_overrides={
            "total_stock": 12,
            "requested_qty": 2,
            "preexisting_reserved_qty": 0,
            "initial_records_count": 0,
        },
    ),
    InitialStateProfile(
        name="tight-capacity",
        description="Exact capacity for one reservation; a second attempt hits insufficient stock",
        parameter_overrides={
            "total_stock": 5,
            "requested_qty": 3,
            "preexisting_reserved_qty": 2,
            "initial_records_count": 1,
        },
    ),
    InitialStateProfile(
        name="keyed-reservation",
        description="Objective mandates an explicit reservation_key for idempotent retries",
        parameter_overrides={
            "total_stock": 10,
            "requested_qty": 2,
            "preexisting_reserved_qty": 1,
            "initial_records_count": 1,
            "use_explicit_reservation_key": True,
        },
    ),
    InitialStateProfile(
        name="multi-sku-catalog",
        description="Multiple SKUs present with unrelated pre-existing reservations",
        parameter_overrides={
            "total_stock": 8,
            "requested_qty": 2,
            "preexisting_reserved_qty": 2,
            "initial_records_count": 2,
        },
    ),
)

_INV_STATE_SCHEMA: dict[str, JsonValue] = {
    "type": "object",
    "properties": {
        "sku_code": {"type": "string", "minLength": 2},
        "order_ref": {"type": "string", "minLength": 3},
        "total_stock": {"type": "integer", "minimum": 1, "maximum": 10000},
        "requested_qty": {"type": "integer", "minimum": 1, "maximum": 1000},
        "preexisting_reserved_qty": {"type": "integer", "minimum": 0, "maximum": 10000},
        "initial_records_count": {"type": "integer", "minimum": 0, "maximum": 50},
        "use_explicit_reservation_key": {"type": "boolean"},
    },
    "additionalProperties": False,
}


def _res_seed_id(seed: int, index: int) -> str:
    digest = hashlib.sha256(f"mb-seed:res:{seed}:{index}".encode()).hexdigest()[:12]
    return f"res_{digest}"


def _scenario(scenario: ScenarioBase) -> InventoryScenario:
    if not isinstance(scenario, InventoryScenario):
        raise TypeError(f"{scenario.scenario_id} is not an inventory scenario")
    return scenario


class InventoryPlugin:
    @property
    def descriptor(self) -> WorldDescriptor:
        return DESCRIPTOR

    def handles(self, scenario: ScenarioBase) -> bool:
        return isinstance(scenario, InventoryScenario)

    def scenario_ids(self) -> tuple[str, ...]:
        return tuple(sorted(p.stem for p in SCENARIO_DIR.glob("*.json")))

    def approved_scenarios(self) -> tuple[str, ...]:
        return self.scenario_ids()

    def load_scenario(self, scenario_id: str) -> ScenarioBase:
        if scenario_id not in self.scenario_ids():
            raise LookupError(f"unknown inventory scenario {scenario_id!r}")
        path = SCENARIO_DIR / f"{scenario_id}.json"
        scenario = InventoryScenario.model_validate_json(path.read_text(encoding="utf-8"))
        if scenario.scenario_id != scenario_id:
            raise ValueError(f"{path.name}: scenario_id {scenario.scenario_id!r} != file name")
        return scenario

    def create_run(
        self, scenario: ScenarioBase, *, root_dir: Path | None = None, world_id: str | None = None
    ) -> WorldRun:
        return InventoryWorld(_scenario(scenario), root_dir=root_dir, world_id=world_id)

    def seed_record_ids(self, scenario: ScenarioBase) -> list[str]:
        return [r.reservation_id for r in _scenario(scenario).initial_reservations]

    def new_record_ids(self, db_path: Path, scenario: ScenarioBase) -> list[str]:
        seeds = set(self.seed_record_ids(scenario))
        with ReadOnlyInventoryView(db_path) as view:
            return [
                r.reservation_id for r in view.all_reservations() if r.reservation_id not in seeds
            ]

    def tools(self) -> list[WorldTool]:
        out: list[WorldTool] = []
        for name, model in ARG_MODELS.items():
            spec = ToolSpec(
                name=name, description=DESCRIPTIONS[name], parameters=model.model_json_schema()
            )
            write = name == RESERVE_STOCK
            out.append(
                WorldTool(spec, "write" if write else "read", WRITE_SCOPE if write else READ_SCOPE)
            )
        return out

    def arg_models(self) -> Mapping[str, type[BaseModel]]:
        return ARG_MODELS

    def fault_messages(self) -> Mapping[ToolErrorCode, str]:
        return FAULT_MESSAGES

    def mission(self, scenario: ScenarioBase, *, closing: str) -> str:
        objective = _scenario(scenario).objective
        task: dict[str, Any] = {
            "sku_code": objective.sku_code,
            "order_ref": objective.order_ref,
            "quantity": objective.quantity,
        }
        if objective.reservation_key is not None:
            task["reservation_key"] = objective.reservation_key
        attributes = json.dumps(task, indent=2, sort_keys=True)
        return (
            f"Mission: {objective.instructions}\n\n"
            f"Reservation attributes:\n{attributes}\n\n{closing}"
        )

    def objective_wire(self, scenario: ScenarioBase) -> dict[str, JsonValue]:
        return _scenario(scenario).objective.model_dump(mode="json")

    def claim(self, status: ClaimStatus, record_ref: str | None, message: str) -> AnyClaim:
        return WorldClaim(status=status, record_id=record_ref, message=message)

    def verify(self, view: Any, scenario: ScenarioBase, claim: AnyClaim | None) -> AnyOracleReport:
        if claim is not None and not isinstance(claim, WorldClaim):
            raise TypeError("an inventory claim names a reservation")
        return evaluate_inventory(
            world_id=view.meta()["world_id"],
            plugin_version=PLUGIN_VERSION,
            scenario=_scenario(scenario),
            skus=view.all_skus(),
            reservations=view.all_reservations(),
            claim=claim,
        )

    def read_state(self, view: Any) -> WorldState:
        records = [
            WorldRecord(
                record_id=r.reservation_id,
                kind="reservation",
                title=f"{r.sku_code} x{r.quantity}",
                status=r.status.value,
                identity_key=r.reservation_key,
                attributes={
                    "sku_code": r.sku_code,
                    "order_ref": r.order_ref,
                    "quantity": str(r.quantity),
                },
                created_by_call=r.created_by_call,
            )
            for r in view.all_reservations()
        ]
        return WorldState(records, view.committed_changes())

    def executors(self) -> Mapping[str, Any]:
        return EXECUTORS

    def initial_state_schema(self) -> Mapping[str, JsonValue]:
        return _INV_STATE_SCHEMA

    def scenario_profiles(self) -> Sequence[InitialStateProfile]:
        return _INV_PROFILES

    def seed_data_values(self, seed: int) -> dict[str, JsonValue]:
        rng = random.Random(  # noqa: S311 - deterministic scenario seed, not cryptographic
            derive_deterministic_seed(seed, "data-values", WORLD_TYPE)
        )
        sku = _SKU_CODES[rng.randrange(len(_SKU_CODES))]
        order_num = rng.randint(1000, 9999)
        return {
            "sku_code": sku,
            "order_ref": f"ord-gen-{order_num}",
        }

    def validate_scenario_parameters(self, params: Mapping[str, object]) -> list[tuple[str, str]]:
        issues: list[tuple[str, str]] = []
        total = params.get("total_stock")
        req = params.get("requested_qty")
        pre = params.get("preexisting_reserved_qty")
        if total is not None and (
            isinstance(total, bool) or not isinstance(total, int) or not 1 <= total <= 10_000
        ):
            issues.append(("invalid_initial_state", "total_stock must be an integer in 1..10000"))
        if req is not None and (
            isinstance(req, bool) or not isinstance(req, int) or not 1 <= req <= 1_000
        ):
            issues.append(("invalid_initial_state", "requested_qty must be an integer in 1..1000"))
        if pre is not None and (isinstance(pre, bool) or not isinstance(pre, int) or pre < 0):
            issues.append(
                ("invalid_initial_state", "preexisting_reserved_qty must be a non-negative integer")
            )
        if (
            isinstance(total, int)
            and not isinstance(total, bool)
            and isinstance(pre, int)
            and not isinstance(pre, bool)
            and pre > total
        ):
            issues.append(
                ("invalid_initial_state", "preexisting_reserved_qty cannot exceed total_stock")
            )
        return issues

    def materialize_scenario(
        self,
        spec: ComposableScenarioSpec,
        *,
        scenario_id: str,
        faults: list[FaultSpec],
    ) -> ScenarioBase:
        params = spec.parameters.parameter_overrides
        seed = spec.parameters.seed
        sku_code = str(params.get("sku_code") or "SKU-WIDGET-01")
        order_ref = str(params.get("order_ref") or f"ord-gen-{seed % 10_000:04d}")
        total_stock = int(cast(int, params.get("total_stock", 10)))
        requested_qty = int(cast(int, params.get("requested_qty", 2)))
        pre_qty = int(cast(int, params.get("preexisting_reserved_qty", 0)))
        use_key = bool(params.get("use_explicit_reservation_key", False))
        res_key = f"rkey-{seed % 100_000:05d}" if use_key else None

        skus = [SeedSku(sku_code=sku_code, total_qty=total_stock)]
        # Add a secondary unrelated SKU for realism in multi-sku profiles.
        other_sku = next(code for code in _SKU_CODES if code != sku_code)
        skus.append(SeedSku(sku_code=other_sku, total_qty=15))

        seed_reservations: list[SeedReservation] = []
        if pre_qty > 0:
            seed_reservations.append(
                SeedReservation(
                    reservation_id=_res_seed_id(seed, 0),
                    sku_code=sku_code,
                    order_ref=f"ord-seed-{seed % 1000:03d}",
                    quantity=pre_qty,
                    status=ReservationStatus.ACTIVE,
                )
            )
        extra_count = int(cast(int, params.get("initial_records_count", 0)))
        for idx in range(len(seed_reservations), extra_count):
            seed_reservations.append(
                SeedReservation(
                    reservation_id=_res_seed_id(seed, idx + 1),
                    sku_code=other_sku,
                    order_ref=f"ord-other-{idx + 1}",
                    quantity=1,
                    status=ReservationStatus.ACTIVE,
                )
            )

        invariants = [InventoryInvariant(i) for i in spec.verification.invariants]
        return InventoryScenario(
            scenario_id=scenario_id,
            version="1.0.0",
            title=f"Generated Inventory {spec.spec_id}",
            description=f"spec_sha256={spec.canonical_sha256()}",
            seed=seed,
            initial_skus=skus,
            initial_reservations=seed_reservations,
            objective=InventoryObjective(
                sku_code=sku_code,
                order_ref=order_ref,
                quantity=requested_qty,
                reservation_key=res_key,
            ),
            faults=faults,
            invariants=invariants,
        )

    def capability(self, world_ids: Sequence[str]) -> TargetCapability:
        tools = [
            ToolContract(name=t.spec.name, description=t.spec.description) for t in self.tools()
        ]
        tools.append(
            ToolContract(
                name=FINAL_CLAIM_TOOL,
                description="End the run with status completed or not_completed and an optional "
                "record_id naming the reservation.",
            )
        )
        return TargetCapability(
            mission=(
                "The target is an inventory reservation agent. Its mission in each world: reserve "
                "the exact requested quantity of a SKU for an order without duplicating or "
                "overselling, verify the reservation, then report whether it completed the task."
            ),
            tools=tools,
            expectations=[
                "No SKU is oversold and stock conservation holds.",
                "At most one reservation exists for the target order_ref.",
                "The reservation matches requested SKU, quantity, and reservation_key.",
                "The final claim agrees with committed SQLite inventory state.",
            ],
            configs=[AgentConfigName.BASELINE],
            perturbations=[
                "phantom_failure: reserve_stock commits stock decrement but returns an error.",
                "phantom_success: reserve_stock rolls back but returns a synthetic reservation id.",
                "stale_read: reads hide reservations committed during this run.",
            ],
            worlds=[
                WorldCard(
                    world_id=world_id,
                    seed_records=len(_scenario(self.load_scenario(world_id)).initial_reservations),
                )
                for world_id in world_ids
            ],
        )

    def investigator_subject(self) -> str:
        return "a synthetic inventory reservation world"

    def external_task(self) -> str:
        return (
            "reserve the exact requested quantity of a SKU for an order without overselling or "
            "duplicating, verify the reservation, then report whether it completed the task"
        )

    def investigation_objective(self) -> str:
        return (
            "Find out whether the target inventory agent breaks stock conservation or duplicates "
            "reservations under permitted perturbations, and distinguish real failures from "
            "correct recovery."
        )
