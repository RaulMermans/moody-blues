"""The MCP proxy's compiler and protocol oracle for a control plane. Stateless: nothing is stored,
no file named in a request is opened, and no server is contacted. Both need the operator token.

A cassette is refused. There is no route that takes one.
"""

from __future__ import annotations

import json
from typing import Annotated, Any

from fastapi import APIRouter, Depends, Response
from pydantic import BaseModel, BeforeValidator, ConfigDict, Field, ValidationError

from moody_blues.api.deps import require_operator
from moody_blues.contracts.common import ErrorCategory, MoodyBluesError
from moody_blues.contracts.mcp_proxy import (
    CompiledFaultKind,
    ProxyEvidenceBundle,
    ProxyFaultPlan,
    ProxySessionLedger,
    WorkflowManifest,
)
from moody_blues.mcp_proxy.bridge import BridgeError, build_bundle, refuse_raw
from moody_blues.mcp_proxy.compiler import COMPILED, ManifestError, compile_fault_plan

router = APIRouter(
    prefix="/api/mcp-proxy", tags=["mcp-proxy"], dependencies=[Depends(require_operator)]
)


def _ledger(value: object) -> object:
    """FastAPI hands over parsed JSON, where a time is text. The strict contract accepts that only
    from JSON itself."""
    if isinstance(value, ProxySessionLedger):
        return value
    refuse_raw(value)
    try:
        return ProxySessionLedger.model_validate_json(json.dumps(value))
    except ValidationError as exc:  # its own text would repeat the input
        problems = [f"{'.'.join(map(str, e['loc']))}: {e['msg']}" for e in exc.errors()[:10]]
        raise ValueError("not a proxy ledger: " + "; ".join(problems)) from None


class _Request(BaseModel):
    model_config = ConfigDict(frozen=True, extra="forbid")


class CompileRequest(_Request):
    manifest: WorkflowManifest
    only: list[CompiledFaultKind] | None = Field(default=None, min_length=1)


class VerifyRequest(_Request):
    # The published schema stays the contract's own.
    ledger: Annotated[ProxySessionLedger, BeforeValidator(_ledger, json_schema_input_type=Any)]
    agent_claim: str | None = None


@router.post("/compile", response_model=ProxyFaultPlan)
def compile_plan(body: CompileRequest, response: Response) -> ProxyFaultPlan:
    try:
        plan, warnings = compile_fault_plan(body.manifest, body.only or COMPILED)
    except ManifestError as exc:
        raise MoodyBluesError(ErrorCategory.VALIDATION, str(exc)) from exc
    # The body is the plan and nothing else. ``proxy-compile`` prints what the warnings say.
    response.headers["x-moody-compile-warnings"] = str(len(warnings))
    return plan


@router.post("/verify", response_model=ProxyEvidenceBundle)
def verify_ledger(body: VerifyRequest) -> ProxyEvidenceBundle:
    try:
        return build_bundle(body.ledger, body.agent_claim)
    except BridgeError as exc:
        raise MoodyBluesError(ErrorCategory.VALIDATION, str(exc)) from exc
