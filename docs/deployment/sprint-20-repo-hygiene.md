# Repository hygiene: tracked screenshots

Audit of 2026-12-24, at `4b252bb`. **Done the same day, with the owner's approval:** the 120 unlinked PNGs were removed in an ordinary commit.
The 43 linked ones stay, and no history was rewritten. The rest of this page is the audit as it was before the removal.
Sizes are decimal MB.

## Result

| Directory under `docs/design/screenshots/` | PNGs | MB | Linked from a document | Not linked |
|---|---|---|---|---|
| `sprint-11/` | 36 | 6.6 | 15 (2.9 MB) | 21 (3.7 MB) |
| `sprint-12/` | 62 | 13.4 | 18 (4.4 MB) | 44 (9.1 MB) |
| `sprint-13/` | 51 | 21.6 | 10 (3.2 MB) | 41 (18.4 MB) |
| `sprint-15/` | 4 | 0.9 | 0 (0.0 MB) | 4 (0.9 MB) |
| `sprint-19/` | 10 | 2.9 | 0 (0.0 MB) | 10 (2.9 MB) |
| **Total** | 163 | 45.5 | 43 (10.4 MB) | 120 (35.0 MB) |

- Removing the **120 unlinked** PNGs saves **35.0 MB** of checkout and breaks no link. Removing all 163 saves **45.5 MB**.
- **Neither makes a clone smaller.** The files stay in history: PNGs are about 49 MB of the 60 MB of packed objects. Only a history rewrite would
  recover that, and AGENTS.md forbids it. It would also change every commit id that evidence and release records cite.

## What breaks

- **Tests: nothing.** With all 163 files removed from a scratch clone, `make test`'s suites gave 1337 passed and 2 skipped, the same as before.
  Three Playwright files name a screenshot directory, but only write to it, and only when `MOODY_DESIGN_SHOTS` or `MOODY_E2E_SHOTS` is set.
  `MOODY_DESIGN_SHOTS=1 make test-design` would recreate `sprint-12/`.
- **Documents:** removing the 43 linked files breaks images or links in `docs/design/direction.md` and the Sprint 11, 12 and 13 records.
  Sprint records are history and are not rewritten, so those files should stay.

## Other large files

| File or directory | MB | Recommendation |
|---|---|---|
| `evidence/benchmark/sprint-19/raw.tar.gz` | 8.6 | **Keep.** Frozen evidence, checked by its `SHA256SUMS` |
| `docs/design/screenshots/sprint-12/before/investigator-desktop-full.png` | 1.3 | Keep. Linked from the Sprint 12 record |
| `docs/sprints/sprint-*-screenshots/` | 14.1 | Not in this cleanup. Four of the five directories are linked as a whole |

The first two are the only tracked files over 1 MB.

## Commands used

On a new branch, from the repository root. List the unlinked files first, and read the list:

```bash
git ls-files 'docs/design/screenshots/sprint-1[1-9]/*.png' | while read -r f; do git grep -qF "${f#docs/design/}" -- '*.md' || echo "$f"; done > /tmp/unlinked-screenshots.txt
```

```bash
wc -l /tmp/unlinked-screenshots.txt
```

Expect 120. Then remove them in an ordinary commit, which `git revert` undoes:

```bash
xargs git rm --quiet < /tmp/unlinked-screenshots.txt
```

`docs/sprints/sprint-13.md` calls its `before/` and `after/` directories "all screens". They now hold only the linked ones, and the rest are
in history at `4b252bb`.

To stop the growth, new screenshots could go to pull requests or release assets instead of the tree.
