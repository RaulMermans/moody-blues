# Platform Compatibility Matrix (v0.1.0 Release Candidate)

_Updated in Sprint 30 (2026-12-30). Support claims reflect only environments actually exercised,
never extrapolated from unit tests alone._

## 1. Operating Systems & Architectures

| Platform | Classification | What Was Verified | Known Boundaries / Notes |
|---|---|---|---|
| **Linux AMD64 (Ubuntu, GitHub Actions CI)** | **Qualified** | Full Python test suite (`1,700+` tests), Ruff, strict Pyright, real Docker sandbox integration & containment (`-m docker`), Playwright + axe against real backend + production Next.js build, shellcheck, Caddyfile, secret scan | Primary reference target for CI and self-hosted deployment |
| **macOS Apple Silicon (`Darwin arm64`)** | **Partially qualified** | Clean outside-repo wheel install & 20-step lifecycle, all offline Python suites, 10 real OS `SIGKILL` crash boundaries, `fcntl.flock` race, `AF_UNIX` opaque relay (with short `0700` fallback for macOS 104-byte `sun_path`), Node.js cross-language `mb-jcs-v2` vectors, Playwright + axe Campaign Viewer, PydanticAI `2.85.0` MCP consumer | Docker sandbox containment was `BLOCKED_BY_LOCAL_DEPENDENCY` on the local Sprint 30 test host (Docker daemon not running); Docker Desktop/OrbStack not independently benchmarked in Sprint 30 |
| **Linux ARM64** | **Not verified** | Not exercised in local or hosted CI | Expected to match Linux AMD64 behavior; requires verification before claiming qualification |
| **macOS Intel (`Darwin x86_64`)** | **Not verified** | Not exercised in local or hosted CI | — |
| **Windows (native)** | **Unsupported** | Not supported | Campaign locking (`fcntl.flock`), opaque MCP proxy relay (`socket.AF_UNIX`), and process-group termination (`os.killpg` / `start_new_session`) are POSIX-specific |
| **Windows via WSL2 (Ubuntu)** | **Not verified** | Not exercised | POSIX APIs exist inside WSL2 Linux, but installation, Docker socket forwarding, and `fsync` behavior have not been verified |

## 2. Runtimes & Tooling

| Component | Supported Version | Verified Version | Status |
|---|---|---|---|
| **Python (backend, CLI, SDK)** | `>= 3.12` | `3.12.13` (local macOS & Linux CI) | **Qualified** (`3.13` not verified) |
| **Node.js (frontend & TS MCP consumer)** | `>= 20.9` | `v20.20.0` (local), `20.x` (CI) | **Qualified** |
| **Package manager (Python)** | `uv` / `pip` (PEP 517 wheels) | `uv 0.11.14` | **Qualified** |
| **Package manager (Frontend)** | `pnpm` | `pnpm 10.26.0` | **Qualified** |
| **Docker Engine (for `mb-agent/1` sandboxes)** | Docker API v1.41+ (Linux cgroups v2) | GitHub Actions Ubuntu Docker runner | **Qualified** on Linux AMD64; optional for offline world/MCP-replay CLI usage |
| **External MCP consumers** | Python, TypeScript/Node.js, PydanticAI v2 | Python `3.12`, Node `20.20`, `pydantic-ai 2.85.0` | **Qualified** over stdio + opaque `AF_UNIX` relay (`trusted_operator_host`) |
| **MCP upstream transports** | `stdio`, Streamable HTTP | `fastmcp 4.2.11` | **Qualified** (client-facing Streamable HTTP intentionally not added) |
| **Reeprov interoperability** | `moody_blues.proxy_evidence.v1` | `Reeprov 0.2.0-beta.1` (`afeccdf`) | **V1 Qualified**; V2/campaign intake unsupported by Reeprov `0.2.0-beta.1` (`HTTP 422`) |
