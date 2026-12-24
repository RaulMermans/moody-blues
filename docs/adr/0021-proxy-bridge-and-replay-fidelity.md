# ADR 0021: Replay fidelity in the record, and a bundle that can leave the machine

**Status:** accepted, 2026-12-24. Extends [ADR 0020](0020-workflow-manifest-and-shadow-replay.md).

## Context

A replay sometimes guesses. That was said only on stderr, so a verdict could blame an agent for what the recording lacked. A replay also gave recorded
successes to calls that the real server would refuse. And an external control plane (Reeprov) needs the ledger and the verdict, but must never get a cassette.

## Decision

- **Each replayed call records how its answer was found**, and the oracle's report sums it up. The note travels inside the process as result metadata, which the
  middleware removes, so there is still one code path and the client sees nothing.
- **A violation never rests on a guess that the agent was told.** Then the check is `undetermined`. A guess that the agent never saw, because a phantom
  failure hid it, changes nothing but adds a warning: a blind repeat is still blind.
- **Arguments are validated before matching**, by the recorded input schema. A refused call uses up no answer and performs no simulated write. The refusal
  has its own field, `replay_invalid_arguments`, because it is none of the four ways to match. Its text repeats no argument value, since the
  ledger hides a password by its name and could not find it again in a sentence.
- **The bundle is a separate contract**, `moody_blues.proxy_evidence.v1`. `contains_unredacted_payloads` can only be `false` in it, and in a cassette only `true`.
- **The gate reads the content, not the file name.** It refuses a cassette, also when wrapped or relabeled, and a ledger recorded without redaction. The
  ledger is then redacted again, because its own claim is only a claim. Local folders are cut to file names.
- **The verdict in a bundle is of the ledger in that bundle**, so its holder can grade it again.
- **The API is stateless and needs the operator token.** It takes a manifest or a redacted ledger. No route takes a cassette, and no path in a request is opened.
- **A push is sent once.** No retry and no redirect. The receiver's answer is reported by status only, because its body could repeat the token.

## Consequences

- More replays are `INCONCLUSIVE`. The warnings say what to record.
- Some servers accept more than their schema says; FastMCP turns `"5"` into `5`. A replay refuses such a call even if it was recorded. The report warns of this.
- Redaction stays pattern matching. A bundle can still hold a secret with no known shape, so it is written owner-only.
- The backend listens on loopback, and the hosted proxy routes only to Next.js. A control plane on another machine cannot reach the API until someone decides how.
- An older version cannot read a ledger or verdict with the new fields. Older files still load.
