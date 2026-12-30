# Performance & Operational Limits (v0.1.0 Release Candidate)

_Measured in Sprint 30 (2026-12-30) on macOS Apple Silicon (`Darwin arm64`, Python 3.12.13,
Node `v20.20.0`, NVMe SSD) using the installed release-candidate wheel (`moody_blues-0.1.0`)
outside the repository checkout. These are controlled single-host measurements, **not**
enterprise-scale or multi-tenant SLA guarantees._

## 1. Measured Benchmarks

| Operation | Measured Result | Conditions |
|---|---|---|
| Package build (`uv build`, backend + SDK) | `2.50 s` | 4 artifacts (`627.5 KiB` backend whl, `9.5 KiB` SDK whl) |
| Clean venv creation + wheel install | `0.05 s` + `0.35 s` | `uv venv` + `uv pip install` (warm wheel cache) |
| Clean uninstall (`uv pip uninstall`) | `0.06 s` | Removes both packages cleanly |
| CLI cold start (`moody-blues --version`) | `6.09 s` | First invocation in fresh venv (compiles `.pyc`) |
| CLI warm command startup (`descriptor-init`, `campaign-sign`, `campaign-verify`, `evidence-deliver`) | `1.53–1.67 s` | Warm `.pyc`; see Bottleneck #1 below |
| Procedural scenario generation (10 scenarios, CLI) | `1.69 s` | `inventory` descriptor, `coverage_directed`, `seed=3001` |
| Campaign throughput — sequential (10 scenarios, in-process) | `0.198 s` (`50.6 scenarios/s`) | `inventory` world, `inv_blind_retry`, transactional fsync store |
| Campaign throughput — concurrent (10 scenarios, 4 workers, in-process) | `0.142 s` (`70.5 scenarios/s`, 1.39×) | `concurrency_limit=4`, pre-reserved budget slices |
| External MCP replay campaign (2 scenarios, CLI) | `7.90 s` | Subprocess FastMCP + opaque `AF_UNIX` relay + Python consumer |
| Ed25519 signing (`mb-jcs-v2`, in-process) | `1.23 ms` | Over 10-run campaign export (`24.1 KiB`) |
| Offline verification (`campaign-verify --require-signature`, in-process) | `1.32 ms` | SHA-256 + Ed25519 + accounting + lineage checks |
| Transactional crash recovery (`recover_campaign`, in-process) | `2.32 ms` | Reconciling 10-run campaign directory |
| External HTTP delivery (loopback reference receiver, CLI) | `1.67 s` (includes CLI startup) | Discovery + strict validation + Ed25519 check + HTTP POST |
| Storage growth (10-scenario campaign dir) | `152.7 KiB` (`~15.3 KiB/run`) | Includes `state.json`, `journal.jsonl`, `runs/*.json`, `campaign-export.json` |
| Campaign export JSON size (10 runs) | `24.1 KiB` | Redacted `CampaignEvidenceExport` (`~2.4 KiB/run`) |
| Peak process RSS memory (in-process benchmark) | `146.2 MiB` | Single Python 3.12 process running sequential + 4-worker campaigns |

## 2. Identified Practical Bottlenecks

1. **CLI import-time overhead (~1.5 s warm per invocation):** `backend/moody_blues/cli.py` eagerly imports `fastapi`, `fastmcp`, `openai`, `docker`, and `cryptography` at startup even for lightweight offline subcommands (`--version`, `campaign-verify`, `contracts-export`). Lazy subcommand imports are a straightforward post-RC optimization.
2. **External MCP subprocess spawn latency (~3.9 s/scenario):** Each MCP scenario spawns a fresh supervised proxy + opaque `AF_UNIX` relay + consumer process for clean per-scenario isolation. Recommended for small-to-medium suites (5–50 scenarios per campaign) rather than thousand-scenario fuzzing loops.
3. **Filesystem `fsync` per run:** `TransactionalCampaignStore` fsyncs intent, evidence, journal, and checkpoint per run. On synthetic worlds this still exceeds 50–70 scenarios/s on local NVMe, but network filesystems (NFS/SMB) will degrade throughput and are not recommended for campaign state directories.

## 3. Recommended Deployment & Operational Limits

- **Single-operator / CI runner (recommended):** 2+ vCPU, 2 GiB RAM, local POSIX filesystem (ext4/APFS), Python 3.12+, Docker Engine (for `mb-agent/1` sandboxed agents).
- **Recommended campaign budgets:** `max_scenarios <= 50` (world) or `<= 20` (MCP subprocess), `concurrency_limit <= 4`, `max_tool_calls <= 500`, `max_wall_seconds <= 300`.
- **Hard built-in safety ceilings:** `HARD_MAX_ARTIFACT_BYTES = 100 MiB`, `MAX_JSON_DEPTH = 64`, MCP stdout/stderr capture cap `256 KiB`, final claim cap `8 KiB`, Docker sandbox defaults `128 MiB` RAM / `0.5 CPU` / `64 PIDs` / `10 s` wall timeout.
- **Upgrade & recovery:** Campaigns are directory-scoped and self-contained (`state.json`, `journal.jsonl`, `runs/`, `inflight/`, `quarantine/`). After an unexpected process crash, run `moody-blues campaign-resume --dir <campaign_dir> ...` — exclusive `fcntl.flock` prevents duplicate concurrent resumes, valid orphaned evidence is replayed, uncertain runs are marked `interrupted` without automatic side-effect replay, and corrupt partial writes are moved to `quarantine/`.
