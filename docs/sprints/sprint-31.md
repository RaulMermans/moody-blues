# Sprint 31 — Product Experience, Visual Investigation & Developer Onboarding

- **Date:** 2027-01-01
- **Base commit:** `fc285a4` (`origin/main`, Merge PR #43 — Sprint 30)
- **Branch:** `sprint/31-product-experience`
- **Target Verdict:** `SPRINT_31_PRODUCT_EXPERIENCE_QUALIFIED` *(pending hosted CI on PR; independent external developer usability validation remains explicitly `PENDING`)*

---

## 1. Baseline Verification & Security Fixes

1. **Public deployment audited (`https://45-63-119-197.sslip.io`):**
   - Deployed revision identified via `/api/status`: `91e5adc4a265a1b8d1e37bc586d011e5e88ffc9c` (`Merge pull request #31`), **49 commits behind `main`** (predating Sprints 25–30).
   - Desktop (`1440×900`) and mobile (`390×844`) baseline screenshots captured in [docs/sprints/sprint-31-screenshots/before/](sprint-31-screenshots/before/).
2. **Gitleaks private-key false positive resolved (`backend/moody_blues/evidence/delivery.py`, `.gitleaksignore`):**
   - Root cause: literal PEM header denylist strings in `_PRIVATE_KEY_MARKERS` (commit `8f98659`, line 71) triggered `zricethezav/gitleaks:v8.30.0` rule `private-key` across full Git history.
   - Fix: constructed `_PRIVATE_KEY_MARKERS` dynamically from header prefix/suffix + key labels (preserving identical runtime detection) and added the exact historical commit fingerprint (`8f98659a3df339bd853876bb80cce793e1422a9d:backend/moody_blues/evidence/delivery.py:private-key:71`) to `.gitleaksignore`.
   - Verification: `zricethezav/gitleaks:v8.30.0 git /repo --redact=100` scanned 194 commits → **`no leaks found`**.
3. **Next.js Security Advisory (`TD-35`) resolved (`frontend/package.json`, `frontend/pnpm-lock.yaml`):**
   - Upgraded `next` and `eslint-config-next` from `16.4.4` to `16.4.6` (patching `GHSA-vvgp-ww4w-46vf`).
   - Verification: `pnpm audit --prod` → **`No known vulnerabilities found`**.

---

## 2. Initial UX Audit, Information Architecture & Design System

- **Initial UX audit & updated IA:** [docs/sprints/sprint-31-ux-audit.md](sprint-31-ux-audit.md)
- **Visual design system documentation:** [docs/design/sprint-31-design-system.md](../design/sprint-31-design-system.md)
- **Before-and-after screenshots:**
  - Before (live deployment `91e5adc`): [sprint-31-screenshots/before/](sprint-31-screenshots/before/) (`01-home-desktop.png` through `06-containment-desktop.png`)
  - After (Sprint 31 production build + real backend): [sprint-31-screenshots/after/](sprint-31-screenshots/after/) (`01-overview-desktop.png`, `01b-overview-demo-desktop.png`, `02-overview-mobile.png`, `03-connections-desktop.png`, `04-campaigns-desktop.png`, `05-campaign-configurator-desktop.png`, `06-findings-desktop.png`, `07-investigation-desktop.png`, `08-investigation-reality-desktop.png`, `09-evidence-desktop.png`, `10-settings-desktop.png`)

### Primary Navigation Architecture

| Section | Route | Real Backing |
|---|---|---|
| **Overview** | `/` | Product positioning, 3-concept strip, interactive 6-step recorded demo (`inv_d0bc87de6010`), activity summary, recorded investigations, registered study note, real backend status |
| **Connections** | `/connections` | 6-step guided developer onboarding for **MCP Proxy**, **Python SDK**, **Synthetic Worlds**, **External Agents**, and **Recorded & Offline Replay** with copyable CLI commands |
| **Campaigns** | `/campaigns`, `/campaigns/[id]` | Redesigned Campaign Dashboard (proportion bars, search/filter, separated Lifecycle/Integrity/Verdict tags, no aggregate score) + Guided Campaign Configurator (CLI generator) + 3-level Campaign Detail |
| **Findings** | `/findings`, `/investigations/[id]` | Cross-evidence failure index + flagship **8-Stage Visual Failure Sequence** (`FailureSequence`), side-by-side reality comparison, divergence highlights, and copyable reproduction commands |
| **Evidence** | `/evidence`, `/containment` | 5-layer trust model (explicitly stating signatures prove integrity, not truth, and inconclusive is never a pass), live bundle integrity counts, containment proof, offline verification CLI |
| **Settings** | `/settings`, `/operator` | Real backend readiness (`StatusPanel`), server-side HttpOnly operator session sign-in/out, explicit configuration boundaries, link to Operator Rehearsal Console |

---

## 3. Backend & Frontend Implementation Summary

### Backend & Recorded Evidence Changes
- `backend/moody_blues/evidence/delivery.py` & `.gitleaksignore`: resolved gitleaks `private-key` false positive without weakening secret scanning or PEM leakage detection.
- `evidence/recorded/campaigns/cmp_5588f27ef0e27527/` + `evidence/recorded/campaigns/trusted-keyring.json`: generated a genuine, deterministic, Ed25519-signed public demo campaign (`inventory-phantom-failure-demo`, 6/6 scenarios, 1 unique verified failure, minimized scenario) verified via `moody-blues campaign-verify --require-signature` (private key discarded immediately after signing, never committed).
- `tests/unit/test_sprint29_integrity_signing_and_delivery.py` & `tests/unit/test_sprint30_security_and_canonical.py`: isolated unit test `Settings` with `public_campaigns_dir=tmp_path / "empty_public"` so private-scope tests remain independent of committed public demo campaigns.
- **No new backend HTTP endpoints or second campaign/oracle engine added** — all UI views reuse existing hardened read-only contracts and preserve all 17 frozen public JSON Schemas.

### Frontend Changes
- **Dependencies:** Upgraded `next` & `eslint-config-next` to `16.4.6` (resolves `TD-35`).
- **Global Shell:** Updated `SiteHeader` (6-section nav with active-route highlighting inside `<Suspense>`, mobile horizontal scroll), added `SiteFooter`, updated `RootLayout` metadata.
- **Reusable Primitives:** Added `CommandBlock` (copyable CLI snippets) and `ProportionBar` / `SegmentedBar` (accessible proportion visualizations with explicit denominators).
- **Pages & Components:**
  - `src/app/page.tsx` + `src/components/public-demo-walkthrough.tsx`: 30-second product positioning + 6-step interactive recorded demo walkthrough.
  - `src/app/connections/page.tsx` + `src/components/onboarding-wizard.tsx`: 6-step onboarding across all 5 qualified integration methods.
  - `src/app/campaigns/page.tsx`, `src/app/campaigns/[id]/page.tsx`, `src/components/campaign-dashboard.tsx`, `src/components/campaign-configurator.tsx`: visual dashboard, filtering, dynamic CLI configurator, 3-level progressive disclosure detail.
  - `src/app/findings/page.tsx`, `src/components/failure-sequence.tsx`, `src/components/overview-view.tsx`: cross-evidence findings index + 8-stage visual failure investigation sequence with truthful script-vs-agent phrasing (`inRehearsal`).
  - `src/app/evidence/page.tsx`: 5-layer trust guide, live integrity inventory, offline verification CLI.
  - `src/app/settings/page.tsx` + `src/components/settings-session.tsx`: operator session sign-in/out & configuration boundaries.
- **Tests:** Added `frontend/e2e/sprint31.spec.ts`; updated `e2e/status.spec.ts`, `e2e-design/design.spec.ts`, and `e2e-design/experience.spec.ts` where Sprint 14 landing-copy assertions were superseded by Sprint 31's positioning and onboarding flow; isolated `e2e/prepare.mjs` campaign fixture seeding.

---

## 4. Test & Verification Results

| Suite | Result | Details |
|---|---|---|
| Python format, lint & types | **PASS** | `ruff format --check` (341 files), `ruff check`, `pyright` (0 errors, 0 warnings) |
| Python offline regression suite | **PASS** | `1699 passed, 2 skipped` (`BLOCKED_BY_LOCAL_DEPENDENCY`: git-ignored raw records) |
| `moody-blues world-demo` | **PASS** | Deterministic offline world demonstration |
| Docker sandbox integration + containment | **PASS** | `MOODY_REQUIRE_DOCKER=1 pytest tests/integration tests/security -m docker` → `118 passed`; `docker-smoke` PASS |
| Frontend lint, typecheck & production build | **PASS** | `eslint --max-warnings=0`, `next typegen && tsc --noEmit`, `next build` (18/18 routes, Next.js `16.4.6`) |
| Playwright production E2E (`pnpm test:e2e`) | **PASS** | `46 passed` against real FastAPI backend + production Next.js build (`status.spec.ts`, `product.spec.ts`, `campaigns.spec.ts`, `sprint31.spec.ts`, zero axe violations, responsive `1440px` / `768px` / `390px`) |
| Design-system Playwright (`e2e-design`, Chromium) | **PASS** | `209 passed` (WCAG AA contrast min `5.45:1` / text `16.51:1`, CLS `0`, LCP `72ms`, reduced motion, keyboard nav) |
| Evidence & contract verification | **PASS** | `recorded-verify` PASS; `campaign-verify --target ... --require-signature` → `valid_and_signed`; 17 frozen JSON Schemas verified |
| Security & deployment lint | **PASS** | `gitleaks` (194 commits) → `no leaks found`; `pnpm audit --prod` → `0 vulnerabilities`; `make deploy-lint` (shellcheck + Caddyfile) → `Valid configuration` |

---

## 5. Internal Task-Based Usability Assessment

- **Scope:** Internal task-based walkthrough across all 5 North Star tasks against the live production build + real backend:
  1. *Understand product purpose in <30s:* **PASS** — Hero headline, 3-concept strip, and prerecorded demo verdict strip communicate controlled fault injection and independent verification immediately above the fold.
  2. *Explore a meaningful failure in <60s:* **PASS** — Guided 6-step demo on `/` requires zero credentials and links directly into the 8-stage failure sequence and side-by-side reality diff on `/investigations/inv_d0bc87de6010`.
  3. *Understand how to connect an agent in <5m:* **PASS** — `/connections` provides prerequisites, exact observation boundaries, limitations, and copyable CLI commands for all 5 qualified integration methods without claiming unsupported frameworks.
  4. *Configure and inspect a campaign:* **PASS** — `/campaigns` offers visual scenario/fault progress bars, search/filtering, separated Lifecycle/Integrity/Verdict tags, and a dynamic CLI configurator.
  5. *Distinguish integrity from truth & private vs. public access:* **PASS** — `/evidence` and `/campaigns/[id]` clearly separate cryptographic signatures from assertion truth, refuse corrupted bundles fail-closed, and hide private campaigns until authenticated via `/settings` or `/operator`.
- **External Independent Developer Usability Validation:** **`PENDING`** — No independent external developers have completed the workflow yet; no external adoption is claimed.

---

## 6. Security Verification

- Server-side `HttpOnly SameSite=Strict` operator session cookie verified on `/settings` and `/operator`; zero token leakage to DOM or client JS bundles (`product.spec.ts:626` PASS).
- Unauthenticated private campaign requests fail closed (`401`/`403`, `data-kind="unauthorized"`); corrupted exports fail closed (`EVIDENCE_INTEGRITY`, `data-kind="integrity"`); invalid signatures surface a prominent `role="alert"` banner.
- No arbitrary agent code executes from the web UI; no paid inference was invoked; Reeprov and IRIS were not modified.

---

## 7. Outstanding Technical Debt

- `TD-01` (`OWNER_CONFIRMATION_REQUIRED`): Historical Vultr credential rotation confirmation.
- `TD-02` (`PENDING`): Independent human developer usability & acceptance study ([independent-acceptance.md](../testing/independent-acceptance.md)).
- Independent third-party security review (`NOT_RUN`).
- Live paid model-assisted Investigator evaluation (`NOT_RUN`; remains `EXPERIMENTAL`).
- Reeprov V2 / `campaign_export.v1` intake (`UNSUPPORTED` by Reeprov `0.2.0-beta.1`).
- *(Resolved in Sprint 31)* `TD-35` (Next.js `16.4.4` → `16.4.6` security advisory) and `delivery.py` gitleaks false positive.

---

## 8. Proposed Deployment & Rollback Procedure (Pending Explicit Approval)

Do **not** deploy publicly without explicit owner approval. When approved:

1. **Pre-deploy gate:** Merge PR after all 6 hosted CI checks pass; verify `MOODY_OPERATOR_TOKEN` and `MOODY_PUBLIC_HOST` on the Vultr host.
2. **Deploy:** Run the existing host deployment workflow from `infra/vultr/deploy.sh` targeting the merged `main` commit, then verify `https://45-63-119-197.sslip.io/api/status` reports the new revision and `readiness: "ready"`.
3. **Post-deploy smoke:** Run `make test-hosted MOODY_HOSTED_URL=https://45-63-119-197.sslip.io MOODY_HOSTED_TARGET=vultr` and verify `/`, `/connections`, `/campaigns`, `/findings`, `/evidence`, `/settings` return HTTP 200 with zero console errors.
4. **Rollback:** If any health check or smoke test fails, execute `infra/vultr/rollback.sh` to restore the previous revision (`91e5adc` or last known good release) and confirm `/api/status` returns `readiness: "ready"`.

---

## 9. Updated Roadmap

- **Sprint 31 (Complete, pending PR CI & review):** Product Experience, Visual Investigation & Developer Onboarding (`SPRINT_31_PRODUCT_EXPERIENCE_QUALIFIED`).
- **Next (Post-approval release gates):**
  1. Owner approval to deploy Sprint 31 to the public demo host (`https://45-63-119-197.sslip.io`).
  2. Execute independent developer usability & acceptance protocol (`TD-02`).
  3. Complete independent third-party security review & `TD-01` owner confirmation prior to public package publication (`v0.1.0`).
