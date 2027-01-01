// Builds the evidence directories the E2E backend serves, then exits. Run before uvicorn starts.
// The recorded bundles are the real committed ones. One extra entry is a copy of a real bundle
// whose content no longer matches its manifest hash: that is how a tampered record looks.
// The ledger is a labeled fixture past its limit, so a chargeable mission is refused for real.
import { execFileSync } from "node:child_process";
import { cpSync, mkdirSync, readFileSync, rmSync, writeFileSync } from "node:fs";
import { dirname, join } from "node:path";
import { fileURLToPath } from "node:url";

const here = dirname(fileURLToPath(import.meta.url));
const repoRoot = join(here, "..", "..");
const root = join(here, "..", ".e2e");
const recorded = join(root, "recorded");
const artifacts = join(root, "artifacts");
export const TAMPERED_ID = "inv_0bad0bad0bad";

rmSync(root, { recursive: true, force: true });
mkdirSync(join(artifacts, "live-spend"), { recursive: true });
cpSync(join(repoRoot, "evidence", "recorded"), recorded, { recursive: true });
// Keep E2E campaign fixtures isolated from committed public demo campaigns so tests assert exact counts/keyrings.
rmSync(join(recorded, "campaigns"), { recursive: true, force: true });

const manifestPath = join(recorded, "manifest.json");
const manifest = JSON.parse(readFileSync(manifestPath, "utf-8"));
const source = manifest.cases[0];
const file = `${TAMPERED_ID}.json`;
const body = JSON.parse(readFileSync(join(recorded, source.file), "utf-8"));
body.summary.investigation_id = TAMPERED_ID;
body.summary.outcome = "no_violation_found";
writeFileSync(join(recorded, file), JSON.stringify(body));
manifest.cases.push({ ...source, investigation_id: TAMPERED_ID, file });
writeFileSync(manifestPath, JSON.stringify(manifest));

// A real report, as committed. The page must read its label from the record.
mkdirSync(join(root, "containment"), { recursive: true });
cpSync(
  join(repoRoot, "evidence", "containment", "report.json"),
  join(root, "containment", "report.json"),
);

const at = "2026-11-05T00:00:00Z";
const entry = "spend_e2efixture00";
const line = (kind, extra) =>
  JSON.stringify({ kind, entry_id: entry, at, label: "e2e-fixture", amount_usd: 5.5, ...extra });
writeFileSync(
  join(artifacts, "live-spend", "ledger.jsonl"),
  `${line("reserve", {})}\n${line("settle", { prompt_tokens: 0, completion_tokens: 0, usage_complete: true })}\n`,
);

// Seed real Campaign Viewer E2E fixtures (signed public demo, unsigned public demo, invalid-sig,
// tampered/corrupted export, and a private operator-only campaign).
const seedScript = `
import json, shutil
from pathlib import Path
from moody_blues.campaigns.runner import (
    OperatorExecutionBindings,
    create_campaign,
    export_campaign_evidence,
    load_campaign_state,
    minimize_campaign_failure,
    run_campaign,
)
from moody_blues.connectivity.discovery import descriptor_from_world
from moody_blues.contracts.campaigns import CampaignBudget, CampaignSpec, ReproductionPolicy
from moody_blues.evidence.signing import (
    TrustedKeyRing,
    build_campaign_manifest,
    generate_signing_keypair,
    sign_manifest,
)
from moody_blues.world.registry import world_plugin

root = Path(${JSON.stringify(root)})
pub_root = root / "recorded" / "campaigns"
priv_root = root / "artifacts" / "campaigns"
work = root / "_campaign_seed_work"
pub_root.mkdir(parents=True, exist_ok=True)
priv_root.mkdir(parents=True, exist_ok=True)

priv_key, _pub_key, rec = generate_signing_keypair(work / "keys", producer_id="e2e-release-qa")
ring = TrustedKeyRing(keys=[rec])
(pub_root / "trusted-keyring.json").write_text(ring.model_dump_json(indent=2), encoding="utf-8")
(priv_root / "trusted-keyring.json").write_text(ring.model_dump_json(indent=2), encoding="utf-8")

plugin = world_plugin("inventory")
desc = descriptor_from_world(plugin)

def make_campaign(name, seed, dest_root, *, signed=True, bad_sig=False, corrupt_export=False):
    spec = CampaignSpec(
        campaign_name=name,
        target_id="inv_blind_retry",
        target_kind="world_reference",
        descriptor=desc,
        allowed_faults=["phantom_failure"],
        strategy="trace_aware",
        seed=seed,
        verification_oracle="truth_oracle",
        budget=CampaignBudget(max_scenarios=4, max_tool_calls=60),
        reproduction=ReproductionPolicy(
            reproduce_failures=True,
            investigate_causality=False,
            minimize_failures=True,
            max_minimization_attempts=4,
        ),
    )
    w = work / name
    bindings = OperatorExecutionBindings(executor_name="inv_blind_retry")
    done = run_campaign(
        create_campaign(spec, w),
        bindings,
        campaign_dir=w,
    )
    if done.knowledge.verified_failure_signatures and not done.minimizations:
        sig_id = next(iter(done.knowledge.verified_failure_signatures))
        minimize_campaign_failure(w, signature_id=sig_id, bindings=bindings, max_attempts=4)
        done = load_campaign_state(w)
    cid = done.campaign_id
    out = dest_root / cid
    out.mkdir(parents=True, exist_ok=True)
    exp_path = out / "campaign-export.json"
    exp = export_campaign_evidence(done, out_path=exp_path)
    if signed:
        m = sign_manifest(
            build_campaign_manifest(
                export_bundle=exp,
                export_path=exp_path,
                producer_id="e2e-release-qa",
                base_dir=out,
            ),
            private_key_path=priv_key,
        )
        m_data = json.loads(m.model_dump_json())
        if bad_sig:
            m_data["signature"]["signature_b64"] = "A" * 86 + "=="
        (out / "manifest.json").write_text(json.dumps(m_data, indent=2), encoding="utf-8")
    if corrupt_export:
        raw = json.loads(exp_path.read_text(encoding="utf-8"))
        raw["report"]["campaign_name"] = "TAMPERED-EXPORT-PAYLOAD"
        exp_path.write_text(json.dumps(raw, indent=2), encoding="utf-8")
    return cid

fixtures = {
    "signed_id": make_campaign("e2e-demo-signed", 3081, pub_root, signed=True),
    "unsigned_id": make_campaign("e2e-demo-unsigned", 3082, pub_root, signed=False),
    "bad_sig_id": make_campaign("e2e-demo-bad-sig", 3083, pub_root, signed=True, bad_sig=True),
    "corrupt_id": make_campaign("e2e-demo-corrupt", 3084, pub_root, signed=True, corrupt_export=True),
    "private_id": make_campaign("e2e-private-ops", 3085, priv_root, signed=True),
    "signer_key_id": rec.key_id,
}
shutil.rmtree(work, ignore_errors=True)
(root / "campaigns-fixtures.json").write_text(json.dumps(fixtures, indent=2), encoding="utf-8")
`;
execFileSync("uv", ["run", "python", "-c", seedScript], { cwd: repoRoot, stdio: "inherit" });
