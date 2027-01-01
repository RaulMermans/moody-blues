# Sprint 31 — Initial UX Audit & Information Architecture

- **Date:** 2027-01-01
- **Baseline branch:** `main` at `fc285a4` (Merge PR #43 — Sprint 30)
- **Live public deployment audited:** `https://45-63-119-197.sslip.io`
  - **Deployed revision:** `91e5adc4a265a1b8d1e37bc586d011e5e88ffc9c` (`Merge pull request #31 from RaulMermans/fix/license-detection`) — **49 commits behind `main`**.
  - **Before screenshots:** [docs/sprints/sprint-31-screenshots/before/](sprint-31-screenshots/before/) (desktop `1440×900` and mobile `390×844` across `/`, `/investigations/inv_d0bc87de6010`, `/investigations/inv_d0bc87de6010?view=reality`, `/operator`, `/containment`).

## 1. Baseline Verification Findings

1. **Hosted CI (`PR #43`):** 5/6 checks passed (`Deployment`, `Python`, `Frontend`, `Docker sandbox`, `Playwright`); 1 check failed (`Secret scan · full history`) due to a false positive on literal PEM header denylist strings in `backend/moody_blues/evidence/delivery.py` (commit `8f98659`, rule `private-key`, line 71). Resolved in Sprint 31 without weakening secret scanning (dynamic marker construction + historical commit fingerprint in `.gitleaksignore`; verified `no leaks found` across 194 commits with `zricethezav/gitleaks:v8.30.0`).
2. **Next.js Security Advisory (`TD-35`):** `next@16.4.4` affected by `GHSA-vvgp-ww4w-46vf` (patched in `>=16.4.5`). Upgraded `next` and `eslint-config-next` to `16.4.6`; `pnpm audit --prod` now reports zero known vulnerabilities.
3. **Public deployment drift:** The hosted instance does not yet run Sprints 25–30 (MCP proxy, composable scenarios, adaptive campaigns, evidence integrity, or Campaign Viewer).

## 2. Page-by-Page UX Audit

| Route | Existing state | Core usability & comprehension gaps |
|---|---|---|
| `/` (Overview) | Hero + 2 entry cards (`Try a sample test` gated by Operator Token; `Explore a real AI investigation`) + `How it works` + Investigation list + `StudyNote` + `StatusPanel` | First-time visitors hit an operator-token gate on the primary left card. Headline does not immediately say "AI agents" or "when things go wrong". No self-contained interactive failure walkthrough explaining the 3 core concepts (task, injected fault, independent outcome). |
| Top Navigation | `Investigations`, `Run a test`, `Containment`, `Certificate`, `GitHub` | `/campaigns` (built in Sprints 29–30) is **completely unlinked**. No `Connections`, `Findings`, `Evidence`, or `Settings` destinations. |
| `/campaigns` & `/campaigns/[id]` | Bare monospace list + raw `dt/dd` summary | No visual charts or proportion breakdowns; no filtering; no guided Campaign Configurator / CLI command generator; no progressive disclosure (Summary → Investigation → Technical Evidence); `evidence/recorded/campaigns/` is empty by default so public visitors see an empty list. |
| `/investigations/[id]` | 4 tabs (`Result`, `What happened`, `Investigation`, `Evidence`) with strong Reality Fracture visual comparison | 8-step failure sequence is split across tabs and collapsed folds; no copyable reproduction CLI command; technical jargon ("wrong status, not concealment", "registered contrast") leads before plain-language summary. |
| `/operator` | Mission cards + Operator Token sign-in | Conflates operator authentication/settings with test execution; no guided onboarding for developers bringing their own agent. |
| `/containment` & `/certificate` | Read-only sandbox containment record & hackathon certificate | Containment is isolated from the broader Evidence Integrity & Verification story. |

## 3. Updated Information Architecture (Sprint 31)

Every primary navigation destination maps directly to real, verified backend capabilities — zero fake registries or simulated execution:

| Nav Section | Route | Purpose | Real Backend / CLI Backing |
|---|---|---|---|
| **Overview** | `/` | 30-second product understanding, interactive recorded failure walkthrough, live activity snapshot, quick paths | `GET /investigations`, `GET /campaigns`, `GET /api/status` |
| **Connections** | `/connections` | Guided 6-step developer onboarding for Python SDK, MCP Proxy, Synthetic Worlds, External Agents, and Offline Replay | Real CLI commands (`discover`, `proxy-init`, `external-preflight`, `campaign-init`), SDK contracts |
| **Campaigns** | `/campaigns`, `/campaigns/[id]` | Campaign dashboard with charts & filters, guided Campaign Configurator (CLI generator), and 3-level campaign inspection | `GET /campaigns`, `GET /campaigns/{id}`, `GET /campaigns/{id}/verify` |
| **Findings** | `/findings`, `/investigations/[id]` | Cross-evidence failure index + flagship Visual Failure Investigation workspace (8-step sequence, side-by-side divergence, reproduction) | `GET /investigations`, `GET /investigations/{id}/runs/{run_id}`, `GET /campaigns` |
| **Evidence** | `/evidence`, `/containment` | Cryptographic integrity, verification status across bundles, sandbox containment proof, offline verification CLI | `GET /investigations`, `GET /campaigns`, `GET /containment` |
| **Settings** | `/settings`, `/operator` | Real backend readiness, operator session sign-in/out (`HttpOnly` cookie), access role visibility, operator rehearsal console | `GET /api/status`, `POST/DELETE /api/operator/session`, `/operator` |

Legacy routes (`/investigations/[id]`, `/campaigns`, `/campaigns/[id]`, `/operator`, `/containment`, `/certificate`) and all `?view=` query contracts remain 100% preserved.
