"""Builds the evidence bundle that leaves this machine, and sends it.

A cassette never does. The gate looks at what a file or a request says about itself, so it also
catches one that was renamed, wrapped or edited. The ledger is then redacted again, because its own
word that it was redacted is only a word.
"""

from __future__ import annotations

import json
import re
import shlex
from collections.abc import Mapping
from datetime import UTC, datetime
from pathlib import Path
from typing import cast
from urllib.parse import urlsplit, urlunsplit
from uuid import uuid4

import httpx2
from pydantic import ValidationError

from moody_blues.contracts.mcp_proxy import (
    V1_FAULT_KINDS,
    AnyProxyEvidenceBundle,
    FaultPlanSummary,
    GeneratedScenarioMetadata,
    ProxyEvidenceBundle,
    ProxyEvidenceBundleV2,
    ProxySessionLedger,
    ProxyTargetConfig,
)
from moody_blues.mcp_proxy.ledger import LedgerError, read_ledger, scrubbed
from moody_blues.mcp_proxy.oracle import ProtocolOracle
from moody_blues.mcp_proxy.redaction import redact_text

TIMEOUT_SECONDS = 30.0
_TOKEN = re.compile(r"[\x21-\x7e]+")


class BridgeError(ValueError):
    """The input cannot be used. Nothing was built and nothing was sent."""


class RawPayloadError(BridgeError):
    """The input is, or may be, unredacted."""


class PushError(RuntimeError):
    """The receiver did not accept the bundle. The message never holds the token."""


# --- the gate -------------------------------------------------------------------------------------


def refuse_raw(data: object) -> None:
    """Raises if anything in this JSON value is a cassette or says that it is unredacted."""
    queue = [data]
    while queue:  # no recursion: a request may nest deeper than the interpreter allows
        item = queue.pop()
        if isinstance(item, list):
            queue += cast("list[object]", item)
        elif isinstance(item, dict):
            node = cast("dict[str, object]", item)
            if node.get("contains_unredacted_payloads") is True:
                raise RawPayloadError(
                    "SECURITY: this says it holds unredacted payloads, as a cassette does. A "
                    "cassette never leaves this machine: send the ledger of a replay instead"
                )
            if "cassette_id" in node and "interactions" in node:
                raise RawPayloadError("SECURITY: this is a cassette, which is never exported")
            if node.get("redact_secrets") is False and "transport" in node:
                raise RawPayloadError(
                    "SECURITY: this ledger was recorded with --no-redact-secrets. Run the session "
                    "again without that option"
                )
            queue += node.values()


def _json(data: bytes) -> object:
    """``None`` if it is not one JSON value."""
    try:
        return cast(object, json.loads(data))
    except (ValueError, RecursionError):
        return None


def read_exportable(path: Path) -> list[ProxySessionLedger]:
    """The sessions in a ledger file. A cassette is named as one instead of as a bad ledger."""
    refuse_raw(_json(path.read_bytes()))
    try:
        return read_ledger(path)
    except LedgerError as exc:
        raise BridgeError(f"{path} is not a proxy ledger: {exc}") from exc


# --- the bundle -----------------------------------------------------------------------------------


def v1_incompatibilities(session: ProxySessionLedger) -> list[str]:
    """Reasons why ``session`` cannot serialize as strict ``moody_blues.proxy_evidence.v1``."""
    reasons: list[str] = []
    plan = session.target.fault_plan
    if plan is not None:
        for rule in plan.rules:
            if rule.fault_kind not in V1_FAULT_KINDS:
                reasons.append(
                    f"fault rule {rule.rule_id!r} uses v2 fault_kind {rule.fault_kind!r}"
                )
            if rule.span > 1:
                reasons.append(f"fault rule {rule.rule_id!r} uses v2 span={rule.span}")
            if rule.trigger_condition is not None:
                reasons.append(f"fault rule {rule.rule_id!r} uses v2 trigger_condition")
    if any(call.replay_upstream_error for call in session.calls):
        reasons.append("ledger contains replay_upstream_error entries (v2)")
    return reasons


def build_bundle(session: ProxySessionLedger, claim: str | None = None) -> ProxyEvidenceBundle:
    """Build a strict ``moody_blues.proxy_evidence.v1`` bundle for closed v1 receivers."""
    refuse_raw(session.model_dump(mode="json"))
    problems = v1_incompatibilities(session)
    if problems:
        raise BridgeError(
            "session uses v2 features incompatible with strict moody_blues.proxy_evidence.v1 "
            f"({'; '.join(problems)}); export with schema version 2 "
            "(build_bundle_v2 / --schema-version 2)"
        )
    ledger = _portable(session, strict_v1=True)
    target = ledger.target
    plan = target.fault_plan
    return ProxyEvidenceBundle(
        bundle_id=f"mbpe_{uuid4().hex[:16]}",
        created_at_utc=datetime.now(UTC),
        execution_mode="replay" if target.replay_path else "live",
        target_label=str(target.replay_path) if target.replay_path else target.target,
        fault_plan_summary=plan
        and FaultPlanSummary(
            plan_id=plan.plan_id,
            rule_ids=[rule.rule_id for rule in plan.rules],
            declared_risk=plan.declared_risk,
        ),
        ledger=ledger,
        # Of the ledger in the bundle, so that whoever holds the bundle can grade it again.
        verdict=ProtocolOracle().evaluate(ledger, claim),
    )


def build_bundle_v2(
    session: ProxySessionLedger,
    claim: str | None = None,
    *,
    scenario_metadata: GeneratedScenarioMetadata | None = None,
) -> ProxyEvidenceBundleV2:
    """Build a ``moody_blues.proxy_evidence.v2`` bundle with v2 fault/replay/scenario metadata."""
    refuse_raw(session.model_dump(mode="json"))
    ledger = _portable(session, strict_v1=False)
    target = ledger.target
    plan = target.fault_plan
    return ProxyEvidenceBundleV2(
        bundle_id=f"mbpe_{uuid4().hex[:16]}",
        created_at_utc=datetime.now(UTC),
        execution_mode="replay" if target.replay_path else "live",
        target_label=str(target.replay_path) if target.replay_path else target.target,
        fault_plan_summary=plan
        and FaultPlanSummary(
            plan_id=plan.plan_id,
            rule_ids=[rule.rule_id for rule in plan.rules],
            declared_risk=plan.declared_risk,
        ),
        scenario_metadata=scenario_metadata,
        ledger=ledger,
        verdict=ProtocolOracle().evaluate(ledger, claim),
    )


def build_auto_bundle(
    session: ProxySessionLedger,
    claim: str | None = None,
    *,
    scenario_metadata: GeneratedScenarioMetadata | None = None,
) -> AnyProxyEvidenceBundle:
    """Emit strict v1 when compatible and no v2 scenario_metadata is attached; otherwise v2."""
    if scenario_metadata is None and not v1_incompatibilities(session):
        return build_bundle(session, claim)
    return build_bundle_v2(session, claim, scenario_metadata=scenario_metadata)


def _portable(session: ProxySessionLedger, *, strict_v1: bool = True) -> ProxySessionLedger:
    """Redacted, and without the folders of the machine it was made on."""
    safe = scrubbed(session)
    target = safe.target
    changes: dict[str, object] = {
        name: Path(redact_text(path.name) or "unnamed")
        for name in ("ledger_path", "record_path", "replay_path")
        if (path := cast("Path | None", getattr(target, name))) is not None
    }
    if target.transport == "stdio":
        changes["target"] = _short_command(target)
    if strict_v1:
        # Strict v1 receivers reject allow_live_faults / authorized_env on target.
        changes["allow_live_faults"] = False
        changes["authorized_env"] = None
    return safe.model_copy(update={"target": target.model_copy(update=changes)})


def _short_command(target: ProxyTargetConfig) -> str:
    words = [
        (Path(word).name or word) if word.startswith(("/", "./", "../", "~/")) else word
        for word in target.command()
    ]
    return shlex.join(words)


def read_bundle(path: Path) -> AnyProxyEvidenceBundle:
    """A bundle (v1 or v2) that is fit to send. It may have been edited since it was exported."""
    data = path.read_bytes()
    parsed = _json(data)
    refuse_raw(parsed)
    version = (
        cast("dict[str, object]", parsed).get("schema_version")
        if isinstance(parsed, dict)
        else None
    )
    model_cls: type[ProxyEvidenceBundle] | type[ProxyEvidenceBundleV2] = (
        ProxyEvidenceBundleV2 if version == "moody_blues.proxy_evidence.v2" else ProxyEvidenceBundle
    )
    try:
        bundle: AnyProxyEvidenceBundle = model_cls.model_validate_json(data)
    except ValidationError as exc:
        first = exc.errors()[0]
        where = ".".join(map(str, first["loc"])) or "bundle"
        raise BridgeError(f"{path} is not an evidence bundle: {where}: {first['msg']}") from exc
    if scrubbed(bundle.ledger) != bundle.ledger:
        raise RawPayloadError(
            "SECURITY: the bundle holds what looks like a secret that was not redacted. Export it "
            "again with proxy-export"
        )
    return bundle


# --- sending --------------------------------------------------------------------------------------


def check_url(url: str) -> str:
    """The URL as it may be shown: without its query, where a key could be."""
    try:
        parts = urlsplit(url)
        usable = parts.scheme in {"http", "https"} and bool(parts.hostname)
        _ = parts.port  # raises if it is no port
    except ValueError:
        usable = False
        parts = urlsplit("")
    if not usable:
        raise BridgeError("--url must be an http:// or https:// URL")
    if "@" in parts.netloc:
        raise BridgeError("--url must hold no user name or password. Use --token-env")
    return urlunsplit((parts.scheme, parts.netloc, parts.path, "", ""))


def is_cleartext(url: str) -> bool:
    parts = urlsplit(url)
    return parts.scheme == "http" and parts.hostname not in {"localhost", "127.0.0.1", "::1"}


def read_token(name: str, environ: Mapping[str, str]) -> str:
    token = environ.get(name, "").strip()
    if not token:
        raise BridgeError(f"{name} is not set, so there is no token to send")
    if not _TOKEN.fullmatch(token):
        raise BridgeError(f"{name} holds characters that no HTTP header can carry")
    return token


def request_body(bundle: AnyProxyEvidenceBundle) -> bytes:
    return bundle.model_dump_json().encode()


def open_client() -> httpx2.Client:
    """Follows no redirect: that would hand the bundle to another address."""
    return httpx2.Client(timeout=TIMEOUT_SECONDS, follow_redirects=False)


def push(body: bytes, url: str, token: str | None) -> int:
    """Sends it once and returns the 2xx status. Never retries: a lost answer is not a refusal."""
    shown = check_url(url)
    headers = {"content-type": "application/json"}
    if token:
        headers["authorization"] = f"Bearer {token}"
    try:
        with (
            open_client() as client,
            client.stream("POST", url, content=body, headers=headers) as response,
        ):
            status = response.status_code
    except httpx2.TimeoutException as exc:
        raise PushError(f"{shown} did not answer in time. The bundle may have arrived") from exc
    except httpx2.HTTPError as exc:
        raise PushError(f"cannot reach {shown}: {type(exc).__name__}") from exc
    if not 200 <= status < 300:
        # The body is left out: a receiver may repeat the token in it.
        raise PushError(f"{shown} answered HTTP {status}, so the bundle was not accepted")
    return status
