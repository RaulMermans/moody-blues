# Release Candidate Manifest & Publication Gate — v0.1.0 (Developer-Alpha)

_Prepared in Sprint 30 (2026-12-30). **NOT PUBLISHED.** Publication to PyPI, container registries,
or GitHub Releases requires explicit owner approval and closure of the external blockers below._

## 1. Exact Release-Candidate Artifacts

Built from `pyproject.toml` and `sdk/python/pyproject.toml` via `uv build` and verified in a clean
external virtual environment outside the repository checkout:

| Artifact | Package & Version | Size (bytes) | SHA-256 (pre-doc-commit verification build) |
|---|---|---|---|
| `moody_blues-0.1.0-py3-none-any.whl` | `moody-blues==0.1.0` | `642,586` | `18a6c3b70ecc3d88c416d3a44be2f651c613ede7b188dacf3aed89b14fa37dee` |
| `moody_blues-0.1.0.tar.gz` | `moody-blues==0.1.0` | `507,924` | `406124baf2ba42daf255ea8b6d46e78defbab87458f9a361dc86fe4d61e38e4c` |
| `moody_blues_sdk-0.1.1-py3-none-any.whl` | `moody-blues-sdk==0.1.1` | `9,736` | `d4d2f1181078920fa8e2e261eccc3f0a693447d49e8d66a6c2d7d0207ed9a048` |
| `moody_blues_sdk-0.1.1.tar.gz` | `moody-blues-sdk==0.1.1` | `7,571` | `cde014ff8bd25f34eebacf6bcde1bb3e21c47a59c5404948f5e7d56e5087c6a4` |
| `infra/docker/Dockerfile.backend` | Self-hosted backend image | — | Build with `docker build -f infra/docker/Dockerfile.backend -t moody-blues:0.1.0-rc.1 .` |
| `frontend/` (`moody-blues-frontend`) | `0.1.0` (Next.js 16.4.4) | — | Self-hosted production build via `pnpm --dir frontend build` |

> [!NOTE]
> Rebuild artifacts cleanly from the final tagged commit (`git checkout v0.1.0-rc.1 && uv build` and
> `cd sdk/python && uv build`) and record the tag's final `sha256sum dist/*` immediately prior to
> publication.

## 2. Clean Outside-Repo Installation & Verification Commands (Tested Verbatim)

```bash
# 1. Create clean environment outside the repository and install built wheels
uv venv --python 3.12 /tmp/mb-clean-venv
uv pip install --python /tmp/mb-clean-venv/bin/python \
  dist/moody_blues-0.1.0-py3-none-any.whl \
  sdk/python/dist/moody_blues_sdk-0.1.1-py3-none-any.whl

# 2. Verify CLI version & environment diagnostics
/tmp/mb-clean-venv/bin/moody-blues --version
/tmp/mb-clean-venv/bin/moody-blues doctor

# 3. Generate descriptor, run bounded campaign, export, sign & verify offline
/tmp/mb-clean-venv/bin/moody-blues descriptor-init --world inventory --out /tmp/inv.json
/tmp/mb-clean-venv/bin/moody-blues campaign-init \
  --descriptor /tmp/inv.json --dir /tmp/cmp --name quick-check \
  --target-id inv_blind_retry --target-kind world_reference \
  --strategy trace_aware --seed 3001 --max-scenarios 4 --max-tool-calls 60
/tmp/mb-clean-venv/bin/moody-blues campaign-run --dir /tmp/cmp --executor inv_blind_retry
/tmp/mb-clean-venv/bin/moody-blues campaign-report --dir /tmp/cmp --export-out /tmp/cmp/campaign-export.json
/tmp/mb-clean-venv/bin/moody-blues evidence-keygen --out-dir /tmp/keys --producer-id local-dev --keyring-out /tmp/keyring.json
/tmp/mb-clean-venv/bin/moody-blues campaign-sign \
  --export /tmp/cmp/campaign-export.json \
  --private-key /tmp/keys/mbk_*.private.pem \
  --producer-id local-dev --out /tmp/cmp/manifest.json
/tmp/mb-clean-venv/bin/moody-blues campaign-verify \
  --target /tmp/cmp/manifest.json --keyring /tmp/keyring.json --require-signature --json

# 4. Clean uninstall
uv pip uninstall --python /tmp/mb-clean-venv/bin/python moody-blues moody-blues-sdk
```

## 3. Release Qualification Gate

### Engineering Gate (Complete upon Green Hosted CI)
- [x] Sprint 29 mandatory security corrections fixed and regression-tested (§3.1–§3.4)
- [x] Real OS `SIGKILL` process-crash & recovery suite (10 boundaries + flock race + quarantine) passes
- [x] Execution boundary & cancellation suite passes
- [x] 17 public JSON Schemas frozen and drift-tested (`docs/contracts/`)
- [x] Clean outside-repo wheel install & 20-step lifecycle passes (caught & fixed `httpx`->`httpx2` and macOS `AF_UNIX` `sun_path`)
- [x] Campaign Viewer Playwright + axe qualification passes against real backend + production frontend
- [x] Reeprov `0.2.0-beta.1` V1 contract preserved byte-for-byte; generic HTTP delivery qualified
- [ ] Hosted GitHub Actions CI passes 6/6 on the exact final Sprint 30 commit

### External / Owner Publication Gate (Still Pending)
- [ ] **TD-01 (Owner):** Confirm rotation of historical Vultr credentials (`VULTR_API_KEY`, `MOODY_VULTR_API_KEY`) in [key-rotation.md](../security/key-rotation.md).
- [ ] **TD-02 (Human):** Execute [independent-acceptance.md](../testing/independent-acceptance.md) with independent human developer(s) (target: 3, minimum 1 mandatory). **Status: `PENDING` (zero fabricated participants).**
- [ ] **Independent Security Review:** External third-party review of [security-dossier.md](../security/security-dossier.md). **Status: `NOT_RUN`.**
- [ ] **Frontend Advisory:** Upgrade `next` from `16.4.4` to patched `16.4.x` before any public hosted deployment.
- [ ] **Owner Publication Approval:** Explicit owner sign-off to tag `v0.1.0-alpha.1` / `v0.1.0-rc.1`, publish to PyPI (`uv publish`), and publish GitHub Release.
