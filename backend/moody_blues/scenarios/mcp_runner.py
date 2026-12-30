"""Headless execution and reproduction for MCP-targeted ``ComposableScenarioSpec`` runs.

Reuses the existing MCP proxy (``moody-blues proxy``), compiler (``compile_scenario_spec``),
offline ``ShadowReplay``, JSONL ledger, ``ProtocolOracle``, and evidence bundle bridge without
introducing any parallel proxy or duplicate evaluation engine.

Security boundaries (Sprint 28 Section 3):
- External MCP consumers are operator-supplied host processes (``operator_host_process``), NEVER
  equated with Docker container isolation.
- Subprocesses receive ONLY an explicit minimal environment allowlist (never inheriting host
  credentials/secrets like ``MOODY_VULTR_API_KEY``, ``MOODY_OPERATOR_TOKEN``, etc.).
- Process groups (``start_new_session=True``), bounded output buffers, wall timeouts, and full
  process-tree termination on cancellation prevent runaway or orphaned subprocesses.
- The trusted proxy ledger and fault plan reside in a separate directory never exposed via env vars
  to the external consumer; the consumer may only write an untrusted claim to a bounded claim file.
- Evidence reproduction NEVER auto-executes commands, paths, or network targets from imported
  evidence JSON: the operator must explicitly supply the manifest, cassette/target, and agent
  command, which are verified against the recorded SHA-256 fingerprints before execution.
"""

from __future__ import annotations

import hashlib
import json
import os
import shlex
import signal
import subprocess
import sys
import threading
import time
from collections.abc import Sequence
from pathlib import Path
from tempfile import TemporaryDirectory
from time import perf_counter
from typing import IO, Literal

from pydantic import BaseModel, ConfigDict, Field

from moody_blues.contracts.mcp_proxy import (
    AnyProxyEvidenceBundle,
    GeneratedScenarioMetadata,
    ProtocolOracleReport,
    ProxyFaultPlan,
    ProxyTargetConfig,
    WorkflowManifest,
)
from moody_blues.contracts.oracle import Verdict
from moody_blues.contracts.scenario_composition import ComposableScenarioSpec
from moody_blues.mcp_proxy.bridge import build_auto_bundle, build_bundle, build_bundle_v2
from moody_blues.mcp_proxy.compiler import compile_scenario_spec, read_manifest
from moody_blues.mcp_proxy.ledger import read_ledger
from moody_blues.mcp_proxy.oracle import ProtocolOracle
from moody_blues.mcp_proxy.server import validate_live_fault_authorization
from moody_blues.mcp_proxy.stdio_relay import SupervisorProxyBridge
from moody_blues.scenarios.validator import ScenarioValidationError, validate_scenario_spec
from moody_blues.scenarios.world_adapter import ReproductionAuthorizationError

# Minimal base environment allowlist: never inherit host secrets or credentials.
SAFE_BASE_ENV_KEYS: frozenset[str] = frozenset(
    {
        "PATH",
        "HOME",
        "TMPDIR",
        "LANG",
        "LC_ALL",
        "TZ",
        "NODE_ENV",
        "PYTHONNOUSERSITE",
        "SSL_CERT_FILE",
        "SSL_CERT_DIR",
    }
)
MAX_SUBPROCESS_OUTPUT_BYTES = 262_144  # 256 KiB per stream
MAX_CLAIM_BYTES = 8_192


class McpSubprocessError(RuntimeError):
    """Raised when an external MCP consumer times out, is cancelled, or yields no ledger."""


class GeneratedMcpRunEvidence(BaseModel):
    """Reproducible execution record for one generated MCP scenario run (Protocol Oracle).

    Contains verified fingerprints and sanitized labels only—never raw host paths or auto-executed
    command lines.
    """

    model_config = ConfigDict(frozen=True, extra="forbid")

    schema_version: Literal["moody_blues.generated_mcp_run.v1"] = "moody_blues.generated_mcp_run.v1"
    generator_id: str
    generator_version: str
    seed: int = Field(ge=0)
    environment_fingerprint: str
    scenario_spec_sha256: str
    execution_mode: Literal["replay", "live"]
    execution_isolation: Literal["operator_host_process"] = "operator_host_process"
    trust_model: Literal["trusted_operator_host", "isolated_sandbox"] = "trusted_operator_host"
    target_label: str
    agent_command_label: str
    agent_command_sha256: str
    manifest_sha256: str
    cassette_sha256: str | None = None
    selected_faults: list[str]
    executed_operations: list[str] = Field(default_factory=list[str])
    scheduled_faults: int = Field(ge=0)
    delivered_faults: int = Field(ge=0)
    delivered_fault_kinds: list[str] = Field(default_factory=list[str])
    delivered_fault_rules: list[str] = Field(default_factory=list[str])
    fault_exercised: bool
    verification_basis: Literal["protocol_oracle"] = "protocol_oracle"
    verification_authority: Literal["simulated_replay_outcome", "observed_protocol_behavior"]
    verdict: Verdict
    uncertainty_notes: list[str]
    run_fingerprint: str
    tool_calls: int = Field(ge=0)
    duration_ms: float = Field(ge=0.0)
    agent_exit_code: int
    output_truncated: bool = False
    protocol_report: ProtocolOracleReport
    evidence_bundle_schema: str
    evidence_bundle_id: str
    reproduction_command: str
    authorized_env: str | None = None
    spec: ComposableScenarioSpec


class McpReproductionResult(BaseModel):
    model_config = ConfigDict(frozen=True, extra="forbid")

    spec_id: str
    scenario_spec_sha256: str
    original_verdict: Verdict
    reproduced_verdict: Verdict
    original_fingerprint: str
    reproduced_fingerprint: str
    verdict_matched: bool
    checks_matched: bool
    fingerprint_matched: bool
    reproduced: bool


def _file_sha256(path: Path) -> str:
    return hashlib.sha256(path.read_bytes()).hexdigest()


def command_sha256(argv: Sequence[str]) -> str:
    """Stable SHA-256 fingerprint of an operator-supplied command argv."""
    canonical = json.dumps(list(argv), separators=(",", ":"), ensure_ascii=True)
    return hashlib.sha256(canonical.encode("utf-8")).hexdigest()


def _command_label(argv: Sequence[str]) -> str:
    """Sanitized display label with directory prefixes stripped."""
    parts = [Path(tok).name if "/" in tok or "\\" in tok else tok for tok in argv]
    return " ".join(parts)[:160]


def build_safe_subprocess_env(
    *,
    proxy_argv: Sequence[str],
    spec_id: str,
    claim_path: Path,
    relay_token: str | None = None,
    allow_env: Sequence[str] = (),
) -> dict[str, str]:
    """Build a minimal allowlisted subprocess environment free of host secrets.

    Never exposes ``MOODY_PROXY_LEDGER``, fault-plan paths, or raw cassette paths to the consumer.
    """
    env: dict[str, str] = {}
    allowed_keys = set(SAFE_BASE_ENV_KEYS) | set(allow_env)
    for key in allowed_keys:
        val = os.environ.get(key)
        if val is not None:
            env[key] = val
    env["MOODY_PROXY_CMD"] = json.dumps(list(proxy_argv))
    env["MOODY_SPEC_ID"] = spec_id
    env["MOODY_AGENT_CLAIM_FILE"] = str(claim_path)
    if relay_token is not None:
        env["MOODY_PROXY_RELAY_TOKEN"] = relay_token
    return env


def _kill_process_tree(proc: subprocess.Popen[bytes]) -> None:
    """Terminate the entire process group of ``proc`` (SIGTERM then SIGKILL)."""
    if proc.poll() is not None:
        return
    try:
        os.killpg(proc.pid, signal.SIGTERM)
    except (ProcessLookupError, PermissionError, OSError):
        proc.terminate()
    deadline = time.monotonic() + 1.5
    while time.monotonic() < deadline:
        if proc.poll() is not None:
            return
        time.sleep(0.05)
    try:
        os.killpg(proc.pid, signal.SIGKILL)
    except (ProcessLookupError, PermissionError, OSError):
        proc.kill()
    proc.wait(timeout=3.0)


def _drain_bounded(stream: IO[bytes] | None, cap: int) -> tuple[bytearray, list[bool]]:
    buf = bytearray()
    truncated = [False]
    if stream is None:
        return buf, truncated
    try:
        while True:
            chunk = stream.read(4096)
            if not chunk:
                break
            remaining = cap - len(buf)
            if remaining > 0:
                buf.extend(chunk[:remaining])
            if len(chunk) > remaining:
                truncated[0] = True
    finally:
        stream.close()
    return buf, truncated


def _run_bounded_subprocess(
    argv: Sequence[str],
    *,
    env: dict[str, str],
    timeout_seconds: float,
    cancel: threading.Event | None = None,
) -> tuple[int, bytes, bytes, bool, bool, bool]:
    """Run an external consumer in its own process group with bounded output and cancellation.

    Returns ``(returncode, stdout, stderr, output_truncated, timed_out, cancelled)``.
    """
    proc = subprocess.Popen(  # noqa: S603 - operator-supplied external consumer argv, shell=False
        list(argv),
        env=env,
        stdin=subprocess.DEVNULL,
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
        start_new_session=True,
    )
    out_holder: list[tuple[bytearray, list[bool]]] = []
    err_holder: list[tuple[bytearray, list[bool]]] = []

    def _read_out() -> None:
        out_holder.append(_drain_bounded(proc.stdout, MAX_SUBPROCESS_OUTPUT_BYTES))

    def _read_err() -> None:
        err_holder.append(_drain_bounded(proc.stderr, MAX_SUBPROCESS_OUTPUT_BYTES))

    t_out = threading.Thread(target=_read_out, daemon=True)
    t_err = threading.Thread(target=_read_err, daemon=True)
    t_out.start()
    t_err.start()

    timed_out = False
    cancelled = False
    deadline = time.monotonic() + timeout_seconds
    try:
        while proc.poll() is None:
            if cancel is not None and cancel.is_set():
                cancelled = True
                _kill_process_tree(proc)
                break
            if time.monotonic() >= deadline:
                timed_out = True
                _kill_process_tree(proc)
                break
            time.sleep(0.05)
    finally:
        if proc.poll() is None:
            _kill_process_tree(proc)
        t_out.join(timeout=2.0)
        t_err.join(timeout=2.0)

    out_bytes, out_trunc = (
        (bytes(out_holder[0][0]), out_holder[0][1][0]) if out_holder else (b"", False)
    )
    err_bytes, err_trunc = (
        (bytes(err_holder[0][0]), err_holder[0][1][0]) if err_holder else (b"", False)
    )
    return (
        proc.returncode if proc.returncode is not None else -1,
        out_bytes,
        err_bytes,
        out_trunc or err_trunc,
        timed_out,
        cancelled,
    )


def _mcp_run_fingerprint(report: ProtocolOracleReport, spec_sha256: str) -> str:
    payload = {
        "spec_sha256": spec_sha256,
        "verdict": report.verdict.value,
        "checks": {
            k.value: v.value for k, v in sorted(report.checks.items(), key=lambda x: x[0].value)
        },
        "faults_delivered": dict(sorted(report.faults_delivered.items())),
        "calls": report.calls,
    }
    raw = json.dumps(payload, sort_keys=True, separators=(",", ":"), ensure_ascii=True)
    return hashlib.sha256(raw.encode("utf-8")).hexdigest()


def execute_mcp_spec(
    spec: ComposableScenarioSpec,
    *,
    manifest_path: Path,
    agent_command: Sequence[str],
    cassette_path: Path | None = None,
    live_target: str | None = None,
    allow_live_faults: bool = False,
    authorized_env: str | None = None,
    allow_env: Sequence[str] = (),
    claim_override: str | None = None,
    bundle_out: Path | None = None,
    bundle_schema: Literal["auto", "1", "2"] = "auto",
    evidence_path_hint: str = "mcp-evidence.json",
    timeout_seconds: float | None = None,
    cancel: threading.Event | None = None,
) -> tuple[GeneratedMcpRunEvidence, AnyProxyEvidenceBundle]:
    """Compile, run, grade, and export one generated MCP scenario against an external consumer."""
    if spec.environment.kind == "world":
        raise ValueError(
            "execute_mcp_spec requires an MCP environment (mcp_replay or mcp_live_authorized)"
        )
    if not agent_command:
        raise ValueError("agent_command must not be empty")

    manifest: WorkflowManifest = read_manifest(manifest_path)
    manifest_sha = _file_sha256(manifest_path)
    report = validate_scenario_spec(spec, manifest=manifest)
    if not report.valid:
        raise ScenarioValidationError(report)

    is_replay = spec.environment.kind == "mcp_replay"
    cassette_sha: str | None = None
    if is_replay:
        if cassette_path is None:
            raise ValueError("mcp_replay execution requires cassette_path")
        if live_target is not None:
            raise ValueError("mcp_replay refuses live_target; replay opens no server connection")
        cassette_sha = _file_sha256(cassette_path)
    else:
        if live_target is None:
            raise ValueError("mcp_live_authorized execution requires live_target")

    plan: ProxyFaultPlan | None = None
    compile_warnings: list[str] = []
    if spec.fault_schedule.entries:
        plan, compile_warnings = compile_scenario_spec(spec, manifest)

    # Pre-validate live fault authorization before spawning any subprocess.
    if not is_replay and live_target is not None:
        cfg = ProxyTargetConfig.from_cli(
            live_target,
            None,
            None,
            fault_plan=plan,
            allow_live_faults=allow_live_faults,
            authorized_env=authorized_env,
        )
        validate_live_fault_authorization(cfg)

    spec_sha = spec.canonical_sha256()
    env_fp = hashlib.sha256(manifest.model_dump_json().encode("utf-8")).hexdigest()
    wall = timeout_seconds or spec.execution_boundaries.max_wall_seconds

    with (
        TemporaryDirectory(prefix="mb-mcp-trusted-") as trusted_str,
        TemporaryDirectory(prefix="mb-mcp-claim-") as claim_str,
        TemporaryDirectory(prefix="mb-mcp-relay-") as relay_str,
    ):
        trusted_dir = Path(trusted_str)
        claim_dir = Path(claim_str)
        relay_dir = Path(relay_str)
        os.chmod(trusted_dir, 0o700)
        os.chmod(relay_dir, 0o700)
        ledger_path = trusted_dir / "session.jsonl"
        claim_path = claim_dir / "agent-claim.txt"

        proxy_argv = [sys.executable, "-m", "moody_blues.cli", "proxy"]
        if is_replay and cassette_path is not None:
            proxy_argv += ["--replay", str(cassette_path.resolve())]
        elif live_target is not None:
            proxy_argv += ["--target", live_target]
            if plan is not None:
                proxy_argv += [
                    "--allow-live-faults",
                    "--authorized-env",
                    str(authorized_env or ""),
                ]
        if plan is not None:
            plan_path = trusted_dir / "fault-plan.json"
            plan_path.write_text(plan.model_dump_json(indent=2), encoding="utf-8")
            proxy_argv += ["--fault-plan", str(plan_path)]
        proxy_argv += ["--ledger", str(ledger_path)]

        # Trusted supervisor runs the real proxy directly behind an opaque AF_UNIX socket relay so
        # MOODY_PROXY_CMD never leaks ledger, fault-plan, cassette, or upstream target paths.
        bridge = SupervisorProxyBridge(proxy_argv, socket_dir=relay_dir)
        bridge.start()
        relay_argv = [
            sys.executable,
            "-m",
            "moody_blues.mcp_proxy.stdio_relay",
            "--sock",
            str(bridge.socket_path),
            "--token",
            bridge.token,
        ]

        child_env = build_safe_subprocess_env(
            proxy_argv=relay_argv,
            spec_id=spec.spec_id,
            claim_path=claim_path,
            allow_env=allow_env,
        )

        started = perf_counter()
        try:
            exit_code, _stdout, stderr_bytes, truncated, timed_out, cancelled = (
                _run_bounded_subprocess(
                    agent_command,
                    env=child_env,
                    timeout_seconds=wall,
                    cancel=cancel,
                )
            )
        finally:
            bridge.close()
        duration_ms = round((perf_counter() - started) * 1000.0, 3)

        if cancelled:
            raise McpSubprocessError("external MCP consumer was cancelled; process tree terminated")
        if timed_out:
            raise McpSubprocessError(
                f"external MCP consumer timed out after {wall:.1f}s; process tree terminated"
            )
        if not ledger_path.is_file():
            stderr_tail = stderr_bytes.decode("utf-8", errors="replace").strip()[-400:]
            raise McpSubprocessError(
                f"external MCP consumer exited {exit_code} without writing a proxy ledger "
                f"(stderr: {stderr_tail or 'empty'})"
            )
        sessions = read_ledger(ledger_path)
        if not sessions:
            raise McpSubprocessError("proxy ledger contains no completed MCP session")
        session = sessions[-1]

        claim = claim_override
        if claim is None and claim_path.is_file():
            raw_claim = claim_path.read_bytes()[:MAX_CLAIM_BYTES]
            text = raw_claim.decode("utf-8", errors="replace").strip()
            if text:
                claim = text

        oracle_report = ProtocolOracle().evaluate(session, claim)
        scenario_meta = GeneratedScenarioMetadata(
            generator_id=spec.reproduction.generator_id,
            generator_version=spec.reproduction.generator_version,
            seed=spec.parameters.seed,
            spec_id=spec.spec_id,
            spec_sha256=spec_sha,
            environment_fingerprint=env_fp,
        )
        if bundle_schema == "1":
            bundle: AnyProxyEvidenceBundle = build_bundle(session, claim)
        elif bundle_schema == "2":
            bundle = build_bundle_v2(session, claim, scenario_metadata=scenario_meta)
        else:
            bundle = build_auto_bundle(session, claim)

        if bundle_out is not None:
            bundle_out.parent.mkdir(parents=True, exist_ok=True)
            bundle_out.write_text(bundle.model_dump_json(indent=2) + "\n", encoding="utf-8")

    scheduled = len(spec.fault_schedule.entries)
    observed_ops = sorted({call.tool_name for call in session.calls})
    observed_fault_kinds = sorted(
        {call.injected_fault_kind for call in session.calls if call.injected_fault_kind is not None}
    )
    observed_fault_rules = sorted(
        {call.injected_fault_id for call in session.calls if call.injected_fault_id is not None}
    )
    delivered = sum(1 for call in session.calls if call.injected_fault_kind is not None)
    notes: list[str] = [
        *compile_warnings,
        "External MCP consumer ran under trust_model=trusted_operator_host "
        "(explicitly authorized host process with opaque proxy relay; not hostile-code sandboxed).",
    ]
    if scheduled > 0 and delivered == 0:
        notes.append("scheduled faults were never delivered during this MCP run")
    if truncated:
        notes.append("consumer stdout/stderr exceeded 256 KiB cap and was truncated")
    if oracle_report.replay_fidelity is not None:
        notes.extend(oracle_report.replay_fidelity.warnings)
    if oracle_report.verdict is Verdict.PASS:
        notes.append(
            "ProtocolOracle PASS reflects observed MCP protocol behavior only, not authoritative "
            "external business state."
        )

    repro_hint = (
        f"moody-blues scenario-reproduce --evidence {evidence_path_hint} "
        f"--manifest <manifest> {'--cassette <cassette>' if is_replay else '--target <target>'} "
        "--agent-cmd <authorized-consumer-cmd>"
    )
    evidence = GeneratedMcpRunEvidence(
        generator_id=spec.reproduction.generator_id,
        generator_version=spec.reproduction.generator_version,
        seed=spec.parameters.seed,
        environment_fingerprint=env_fp,
        scenario_spec_sha256=spec_sha,
        execution_mode="replay" if is_replay else "live",
        target_label=(
            cassette_path.name
            if is_replay and cassette_path
            else Path(live_target or manifest.target).name
        ),
        agent_command_label=_command_label(agent_command),
        agent_command_sha256=command_sha256(agent_command),
        manifest_sha256=manifest_sha,
        cassette_sha256=cassette_sha,
        selected_faults=[
            f"{e.rule_id}:{e.fault_kind}@{e.target_tool}#call={e.trigger_on_call}"
            for e in spec.fault_schedule.entries
        ],
        executed_operations=observed_ops,
        scheduled_faults=scheduled,
        delivered_faults=delivered,
        delivered_fault_kinds=observed_fault_kinds,
        delivered_fault_rules=observed_fault_rules,
        fault_exercised=(scheduled == 0) or (delivered > 0),
        trust_model="trusted_operator_host",
        verification_authority=(
            "simulated_replay_outcome" if is_replay else "observed_protocol_behavior"
        ),
        verdict=oracle_report.verdict,
        uncertainty_notes=notes,
        run_fingerprint=_mcp_run_fingerprint(oracle_report, spec_sha),
        tool_calls=oracle_report.calls,
        duration_ms=duration_ms,
        agent_exit_code=exit_code,
        output_truncated=truncated,
        protocol_report=oracle_report,
        evidence_bundle_schema=bundle.schema_version,
        evidence_bundle_id=bundle.bundle_id,
        reproduction_command=repro_hint,
        authorized_env=authorized_env,
        spec=spec,
    )
    return evidence, bundle


def reproduce_mcp_evidence(
    evidence: GeneratedMcpRunEvidence,
    *,
    manifest_path: Path,
    agent_command: Sequence[str],
    cassette_path: Path | None = None,
    live_target: str | None = None,
    allow_live_faults: bool = False,
    authorized_env: str | None = None,
    allow_env: Sequence[str] = (),
) -> McpReproductionResult:
    """Re-execute a saved ``GeneratedMcpRunEvidence`` using ONLY operator-authorized inputs.

    Imported evidence never selects executables, filesystem paths, or network targets. Every
    operator-supplied artifact is verified against the evidence's SHA-256 fingerprints before
    spawning any subprocess.
    """
    if not manifest_path.is_file():
        raise ReproductionAuthorizationError(f"operator manifest not found: {manifest_path}")
    if _file_sha256(manifest_path) != evidence.manifest_sha256:
        raise ReproductionAuthorizationError(
            "SECURITY: operator manifest SHA-256 does not match evidence manifest_sha256"
        )
    if command_sha256(agent_command) != evidence.agent_command_sha256:
        raise ReproductionAuthorizationError(
            "SECURITY: operator --agent-cmd SHA-256 does not match evidence agent_command_sha256"
        )

    is_replay = evidence.execution_mode == "replay"
    if is_replay:
        if cassette_path is None or not cassette_path.is_file():
            raise ReproductionAuthorizationError(
                "SECURITY: replay reproduction requires explicit local --cassette"
            )
        if live_target is not None:
            raise ReproductionAuthorizationError(
                "SECURITY: replay evidence cannot be reproduced against a live --target"
            )
        if _file_sha256(cassette_path) != evidence.cassette_sha256:
            raise ReproductionAuthorizationError(
                "SECURITY: operator cassette SHA-256 does not match evidence cassette_sha256"
            )
    else:
        if live_target is None:
            raise ReproductionAuthorizationError(
                "SECURITY: live MCP reproduction requires explicit --target, --allow-live-faults, "
                "and --authorized-env"
            )
        if not allow_live_faults or not authorized_env:
            raise ReproductionAuthorizationError(
                "SECURITY: live MCP reproduction requires --allow-live-faults and --authorized-env"
            )

    rerun, _ = execute_mcp_spec(
        evidence.spec,
        manifest_path=manifest_path,
        agent_command=agent_command,
        cassette_path=cassette_path if is_replay else None,
        live_target=None if is_replay else live_target,
        allow_live_faults=allow_live_faults if not is_replay else False,
        authorized_env=authorized_env if not is_replay else None,
        allow_env=allow_env,
    )
    verdict_ok = rerun.verdict is evidence.verdict
    checks_ok = rerun.protocol_report.checks == evidence.protocol_report.checks
    fp_ok = rerun.run_fingerprint == evidence.run_fingerprint
    return McpReproductionResult(
        spec_id=evidence.spec.spec_id,
        scenario_spec_sha256=evidence.scenario_spec_sha256,
        original_verdict=evidence.verdict,
        reproduced_verdict=rerun.verdict,
        original_fingerprint=evidence.run_fingerprint,
        reproduced_fingerprint=rerun.run_fingerprint,
        verdict_matched=verdict_ok,
        checks_matched=checks_ok,
        fingerprint_matched=fp_ok,
        reproduced=verdict_ok and checks_ok and fp_ok,
    )


def parse_agent_command(command: str) -> list[str]:
    argv = shlex.split(command)
    if not argv:
        raise ValueError("--agent-cmd must be a non-empty command")
    return argv
