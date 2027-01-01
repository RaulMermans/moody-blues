# Moody Blues — Sprint 31 Visual Design System

## 1. Aesthetic Direction & Qualitative References

Moody Blues preserves its distinctive **Reality Fracture** visual identity (warm paper typography on deep graphite planes, lavender for agent-reported reality, warm sand for authoritative state, coral exclusively for verified violations and divergence) while elevating layout clarity, information density, navigation ergonomics, and interactive polish using Linear, Vercel, Raycast, and Sentry as qualitative craft references:

- **Restrained dark canvas:** Deep graphite planes (`#0e0e10` → `#141417` → `#1b1b1f`) separated by crisp `1px` hairlines (`#2a2a2f`, `#38383f`). No decorative gradients, no glowing cards, no generic SaaS bloat.
- **Typography & hierarchy:** `Archivo` variable display/body font paired with crisp system monospace for IDs, hashes, commands, and metrics. Tabular numerals (`font-variant-numeric: tabular-nums`) on all counts, ratios, and percentages.
- **Meaningful colour only:**
  - **Pass / Valid & Signed:** Sage (`#9ccbb0`)
  - **Warning / Inconclusive / Unsigned:** Straw / Amber (`#d8cf8f`)
  - **Violation / Divergence / Integrity Failure:** Coral / Red (`#f0705a`)
  - **Agent-reported reality:** Lavender (`#b6b1dc`) — identity only, never pass/fail
  - **Authoritative reality:** Warm Sand (`#e2c9a0`) — identity only, never pass/fail
- **Geometry & spacing:** Consistent `4px` spacing grid, crisp `2px–6px` structural radii for interactive controls and panels, generous `44px` minimum touch/click targets (`--rf-hit`), equal left/right container edges (`max-w-6xl`).
- **Motion:** Minimal, purposeful transitions (`120ms ease` on hover, focus, active tabs, and disclosure toggles), fully respecting `prefers-reduced-motion: reduce`.

## 2. Progressive Disclosure Pattern (3 Levels)

Every investigation and campaign view follows a strict 3-tier hierarchy so users are never overwhelmed by raw JSON while preserving full forensic depth:

1. **Summary:** Plain-language statement of what the agent attempted, what failure was introduced, what actually happened, and the independent verdict.
2. **Investigation:** Step-by-step sequence (up to 8 stages), side-by-side expected vs. actual comparison, highlighted divergence point, failure signatures, minimized scenarios, and actionable reproduction commands.
3. **Technical Evidence:** Raw JSON records, SHA-256 digests, Ed25519 signatures, producer key IDs, seeds, schema contract versions, and trust-boundary disclosures.

## 3. Data Visualization Rules

- Use clean, accessible inline SVG / CSS proportion bars with explicit numeric labels and `aria-label` summaries.
- Always show **denominators** (e.g., `4 / 4 scenarios`, `3 / 4 fault rules delivered`) and keep **untested / interrupted / inconclusive** counts explicitly visible.
- **Never** invent or display an aggregate reliability score or percentage grade.

## 4. Accessibility & Responsive Standards

- WCAG AA contrast across all dark surfaces and the light Oracle verdict seal.
- Dual-ring `:focus-visible` outlines visible on both dark and light surfaces.
- Zero horizontal overflow at `1440px` (desktop), `768px` (tablet), and `390px` (mobile).
- Keyboard-navigable tabs, filters, disclosures, and copyable command blocks; verified with `@axe-core/playwright`.
