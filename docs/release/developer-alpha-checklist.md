# Developer-alpha release checklist (v0.1.0 / SDK 0.1.1)

_Updated in Sprint 25 (2026-12-28). Supplements [publication-plan.md](publication-plan.md).
**Nothing here has been published, tagged, or deployed.** Every publication step requires explicit
owner approval._

## 1. Distribution artifact matrix

| Artifact | Source | Version | Built locally (Sprint 25) | Clean-env test status | Published? |
|---|---|---|---|---|---|
| `moody-blues` wheel (`moody_blues-0.1.0-py3-none-any.whl`, 464 KB) | `pyproject.toml` | `0.1.0` | **Yes** (`uv build --offline .`) | Metadata, entry point, 22 packaged scenarios, `--no-deps` install & uninstall `PASS`; full runtime dependency install `BLOCKED_BY_LOCAL_DEPENDENCY` (offline sandbox) | **No** |
| `moody-blues` sdist (`moody_blues-0.1.0.tar.gz`, 360 KB) | `pyproject.toml` | `0.1.0` | **Yes** (reduced from 37.6 MB via sdist include list) | Builds wheel cleanly offline (`PASS`) | **No** |
| `moody-blues-sdk` wheel (`moody_blues_sdk-0.1.1-py3-none-any.whl`, 9.5 KB) | `sdk/python/pyproject.toml` | `0.1.1` | **Yes** (`uv build --offline sdk/python`) | Clean Python 3.12 venv install outside repo, real `mb-agent/1` wire execution, zero third-party deps, clean uninstall: **PASS** | **No** |
| `moody-blues-sdk` sdist (`moody_blues_sdk-0.1.1.tar.gz`, 7.4 KB) | `sdk/python/pyproject.toml` | `0.1.1` | **Yes** | Clean Python 3.12 venv build + install + import: **PASS** | **No** |
| Backend/CLI container image | `infra/docker/Dockerfile.backend` | `0.1.0` | Dockerfile authored & reviewed | `docker build` / container smoke `BLOCKED_BY_LOCAL_DEPENDENCY` (Docker daemon stopped locally) | **No** |
| Frontend & full self-hosted deployment | `frontend/`, `infra/vultr/` | `0.1.0` | Source & Vultr scripts present | `pnpm lint/typecheck/build` `BLOCKED_BY_LOCAL_DEPENDENCY` (incomplete local `node_modules`); hosted deploy awaits owner approval | **No** (earlier revision live) |

## 2. Pre-publication gates (must all be PASS before tagging)

| # | Gate | Verification command / owner check | Current state (Sprint 25) |
|---|---|---|---|
| G1 | **Owner credential rotation confirmed (TD-01)** | Confirm `VULTR_API_KEY` and `MOODY_VULTR_API_KEY` rotated post-2026-11-05 and removed from Desktop `.env` ([key-rotation.md](../security/key-rotation.md)) | **BLOCKED (Owner confirmation required)** |
| G2 | **Hosted CI green on final release commit** | All 6 jobs in `.github/workflows/ci.yml` (`secrets`, `deployment`, `python`, `frontend`, `sandbox`, `e2e` including `make quickstart`) pass on GitHub Actions | **NOT_RUN on Sprint 25 branch** (branch not pushed without approval) |
| G3 | **Full backend wheel clean-venv install & CLI smoke** | In a fresh venv outside the repo with internet access: install both wheels, run `moody-blues --version`, `moody-blues doctor`, `moody-blues world-demo --no-color`, MCP proxy replay + `proxy-verify` + `proxy-export`, then uninstall | **BLOCKED_BY_LOCAL_DEPENDENCY** (offline sandbox) |
| G4 | **Container image build & smoke** | `docker build -f infra/docker/Dockerfile.backend -t moody-blues:0.1.0-alpha .` and `docker run --rm moody-blues:0.1.0-alpha --version` | **BLOCKED_BY_LOCAL_DEPENDENCY** (Docker daemon stopped) |
| G5 | **Dependency manifest lockfile refresh (TD-06)** | Decide whether to declare `jsonschema`, `pyyaml`, and `moody-blues-sdk` explicitly in `pyproject.toml` and run `uv lock` before PyPI publication | **Open (Recommended before PyPI upload)** |
| G6 | **Version consistency verified** | `pyproject.toml` (`0.1.0`), `backend/moody_blues/__init__.py` (`0.1.0`), `frontend/package.json` (`0.1.0`), `sdk/python/pyproject.toml` (`0.1.1`), `sdk/python/moody_blues_sdk/protocol.py` (`0.1.1`) | **PASS** |
| G7 | **Independent developer acceptance (TD-02)** | Follow [independent-acceptance.md](../testing/independent-acceptance.md) with an external developer | **NOT_RUN** |
| G8 | **Explicit owner approval** | Written owner sign-off for PR merge, tag, GitHub prerelease, optional PyPI / GHCR publish, and optional Vultr redeploy | **BLOCKED (Owner approval required)** |

## 3. Exact publication steps (run ONLY after explicit owner approval)

### Step A — Verify clean build & checksums from merged `main`

```sh
git checkout main && git pull --ff-only origin main
rm -rf dist/
uv build --out-dir dist .
uv build --out-dir dist sdk/python
shasum -a 256 dist/*.whl dist/*.tar.gz > dist/SHA256SUMS.txt
```

### Step B — Clean-environment smoke outside the repository

```sh
tmp="$(mktemp -d)"
uv venv --python 3.12 "$tmp/venv"
uv pip install --python "$tmp/venv/bin/python" dist/moody_blues_sdk-0.1.1-py3-none-any.whl dist/moody_blues-0.1.0-py3-none-any.whl
(cd "$tmp" && "$tmp/venv/bin/moody-blues" --version && "$tmp/venv/bin/moody-blues" world-demo --no-color)
uv pip uninstall --python "$tmp/venv/bin/python" moody-blues moody-blues-sdk
rm -rf "$tmp"
```

### Step C — Git tag and GitHub prerelease (requires owner approval)

```sh
git tag -a v0.1.0-alpha.1 -m "MOODY BLUES v0.1.0 developer alpha" <merged-main-commit>
git push origin v0.1.0-alpha.1
gh release create v0.1.0-alpha.1 \
  --prerelease \
  --title "MOODY BLUES v0.1.0 (Developer Alpha)" \
  --notes-file docs/release/v0.1.0.md \
  dist/moody_blues-0.1.0-py3-none-any.whl \
  dist/moody_blues-0.1.0.tar.gz \
  dist/moody_blues_sdk-0.1.1-py3-none-any.whl \
  dist/moody_blues_sdk-0.1.1.tar.gz \
  dist/SHA256SUMS.txt
```

### Step D — Optional PyPI & container publication (separate owner approval)

```sh
# TestPyPI first, then PyPI (using Trusted Publishing / OIDC or scoped API token):
uv publish --publish-url https://test.pypi.org/legacy/ dist/moody_blues_sdk-0.1.1* dist/moody_blues-0.1.0*

# Container image (GHCR):
docker build -f infra/docker/Dockerfile.backend -t ghcr.io/raulmermans/moody-blues:0.1.0-alpha .
docker push ghcr.io/raulmermans/moody-blues:0.1.0-alpha
```

### Step E — Optional hosted demo update (separate owner approval)

```sh
make ship-check
make ship
make test-hosted MOODY_HOSTED_URL=https://45-63-119-197.sslip.io MOODY_HOSTED_TARGET=vultr
```
