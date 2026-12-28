# Autonomous Investigator assessment and future evaluation protocol

_Sprint 25 (2026-12-28). Grounded in [Sprint 6 registered evaluation](sprint-06/report.md),
[Sprint 19 benchmark](sprint-19/report.md), and [Evaluation and limitations](../evaluation-and-limitations.md)._

## 1. Honest status of the Autonomous Investigator

The Autonomous Investigator (`backend/moody_blues/investigator/`) remains **experimental**. Across
two preregistered evaluations, it has **not** demonstrated a consistent advantage over simpler
deterministic or randomized testing strategies:

| Study | Model & Target | Registered Verdict | Key Empirical Findings |
|---|---|---|---|
| **Sprint 6 Registered Evaluation** | `glm-5.3` Investigator vs. `glm-5.3` CRM Target Agent (`w-e1`–`w-e3`, `w-r1`–`w-r3`) | `NO_DEMONSTRATED_ADVANTAGE` | Fixed structured testing found verified failures in 2/3 investigations vs. 1/3 for adaptive and 0/3 for non-adaptive LLM generation. Adaptive did find one high-repeatability compound failure (`w-e1`, 4/4 reruns, 3/3 controlled), noticed post-hoc, which motivates future testing but does not overturn the registered result. Adaptation Level 3 (meaningful change beyond blind control) failed 0/3 cases. |
| **Sprint 19 Strategy Benchmark** | `qwen3:4b-instruct` (local Ollama) vs. 14 scripted targets (CRM + Job Queue, 98 main trials) | `INCONCLUSIVE` (eligible share 0.52 < 0.80 gate) | Investigator found **fewer** distinct verified failures per investigation (1.24 vs. 1.93 fixed, 1.69 seeded random; 0 wins across 14 units), at **18× wall time** (120.1 s vs. 7.0 s / 6.4 s), with 41% undelivered-fault rate, 11% invalid proposals, 58% near-duplicate hypotheses, and **25/40 conclusions contradicting Oracle-verified violations**. Its apparent primary rate (5.17) was an artifact of denominator shrinkage from undelivered faults. |

**Policy:** Do not promote the Investigator as a headline capability or soften these findings until
a future preregistered evaluation demonstrates a clear, reproducible advantage on realistic,
non-enumerable search spaces.

## 2. Why earlier benchmarks could not settle adaptation

1. **Tiny enumerable action space:** Twelve fixed candidates per world took ~14 seconds to sweep
   exhaustively; adaptive search cannot economically beat exhaustive testing when enumeration is
   trivial.
2. **Scripted targets in Sprint 19:** Deterministic scripts do not reflect stochastic multi-turn LLM
   behavior across varied tool graphs.
3. **Single small local model (4B) and single hosted model (`glm-5.3`):** Neither establishes how
   frontier reasoning models perform when paired with structured fault-delivery feedback.
4. **No procedural or context-aware middle baselines:** Earlier studies compared only fixed grids,
   uniform random selection, and LLM generation—omitting seeded procedural generation and
   capability-driven context-aware generation.

## 3. Future comparative evaluation protocol (for Sprint 28+)

Before any future sprint claims an advantage for adaptive model-assisted investigation, it must
freeze and preregister a benchmark manifest (following ADR 0006 & ADR 0016) comparing **five
matched strategies** under identical target budgets, wall-time ceilings, and oracle verification:

### 3.1 Strategies under comparison

1. **Fixed scenarios:** Static, hand-authored baseline catalog (control floor).
2. **Seeded procedural generation:** Deterministic `ComposableScenarioSpec` sweeps generated from
   a fixed base seed (`derive_deterministic_seed`), varying initial parameters, fault timing, and
   compound sequences without inspecting prior outcomes.
3. **Randomized testing:** Seeded uniform random sampling over the same composable parameter space
   (replicated across multiple independent seeds).
4. **Context-aware generation:** Deterministic rule/graph-based generator that uses the target's
   `AgentCapabilityProfile` and owner-confirmed `WorkflowManifest` (read/write verification pairs,
   output schemas, untrusted text fields) to prioritize high-signal scenarios without LLM calls.
5. **Adaptive model-assisted investigation:** Model-guided exploration that receives sanitized
   oracle/validity observations from prior runs and proposes follow-up `ComposableScenarioSpec`
   variants (linked via `parent_spec_sha256`).

### 3.2 Mandatory evaluation metrics

Every preregistered run must compute all six metrics strictly from raw evidence (never from model
prose) and report **both attempted and eligible denominators**:

| Metric | Definition | Why it prevents gaming |
|---|---|---|
| **1. Unique valid failures discovered** | Distinct `(target, invariant_or_check, failure_signature)` verified by the Oracle on eligible, fault-exercised runs. | Prevents counting duplicate discoveries or unexercised-fault accidents. |
| **2. Failure coverage** | Fraction of reachable failure classes discovered within fixed wall-time and run budgets (plus time/runs-to-first-failure). | Measures breadth across fault kinds, timings, and sequences. |
| **3. False-positive rate** | Share of claimed/reported failures that fail Oracle verification or fail paired clean-control attribution. | Directly measures the Sprint 19 conclusion-contradiction defect (must stay near 0). |
| **4. Reproduction rate** | Fraction of discovered failures reproduced in fresh worlds or clean replay sessions under the exact `spec_sha256` and seed. | Guarantees discovered weaknesses are real and actionable. |
| **5. Time and computational cost** | Wall-clock seconds, sandbox runs, total tokens, and estimated USD per unique valid failure discovered. | Prevents an 18× slower strategy from winning on tiny absolute deltas. |
| **6. Unseen-agent & unseen-environment generalization** | Holdout evaluation on agents and worlds/MCP servers **not** used during prompt or generator tuning, reported separately from development sets. | Eliminates author bias present in Sprint 6/19 fixed grids. |

### 3.3 Promotion gate for the Investigator

The Autonomous Investigator moves from **Experimental** to **Supported** only if, on a frozen
preregistered holdout benchmark over a non-enumerable scenario space:

- Eligible run share meets the preregistered validity floor (≥ 0.80),
- It discovers strictly more unique valid failures per budget than **every** non-adaptive baseline
  (Fixed, Seeded procedural, Randomized, and Context-aware) across multiple unseen agents and
  environments,
- Its conclusion contradiction / false-positive rate against the Oracle is bounded (≤ 0.05), and
- Cost and wall time per unique valid failure are explicitly reported alongside the win margin.
