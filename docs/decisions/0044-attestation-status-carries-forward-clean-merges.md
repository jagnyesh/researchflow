---
sprint: null
date: 2026-12-04
status: accepted
supersedes: []
superseded_by: null
related: [0000-meta-recurring-workflow-pattern.md]
---

# The attestation status carries a review forward across a clean merge from main (#564)

**Problem.** `main` requires branches to be up to date, and its required `attestation` status passes only when the repo owner's newest unedited review attestation names the PR's head. Every merge puts the other open PRs `BEHIND`. Pressing **Update branch** adds a merge commit, so the attestation no longer names the head, and the status fails with "Newest attestation covers X, the PR head is Y". A lane then ran validate-and-ship Step 7.4: `scripts/attestation.sh carry <n> <root>` checks the merge and, when it passes, the lane posts a carry-forward comment. The root is the newest owner attestation that is not itself a carry-forward, which means the last real review. Issue #564 counted 39 of 91 failing `attestation` statuses that read "head moved after attestation". Each one needed a lane session, and auto-merge on several PRs stalled after the first merge.

The three Step 7.4 checks are mechanical, and `status_decision` already re-runs them on every manual carry-forward comment:

- **main-ok:** the head is a merge whose second parent is on `origin/main`.
- **lineage-ok:** the root's commit is an ancestor of the head. This change adds a second condition, below.
- **tree-ok:** no file changed on both sides since the root and that main commit diverged, and the head's tree equals `git merge-tree` of the two.

**Decision.**

- **The status applies the carry itself.** When the newest attestation doesn't name the head, `scripts/attestation.sh status` runs the three checks against the root. If all three pass and the root passes the #542 format rules, the status is `success`, and its description names the root commit. Any failure keeps the status failing, as it fails today. The workflow's steps don't change, only its header comment: the logic lives in the script, which the workflow already runs from `main`.
- **lineage-ok also requires every commit since the root that isn't on `main` to be a merge.** The #564 review built a head that passed the old checks: an unreviewed commit after the root, then a merge from main amended to drop that commit's file again. An octopus merge with an unreviewed parent passed too. The head's tree matched, so a squash merge would have been safe. The repo also allows rebase merges, and a rebase merge replays non-merge commits, so the unreviewed commit would land on `main`. The manual carry had the same gap since #361. The check is `git rev-list --no-merges <head> ^<root> ^<main>`, which must print nothing.
- **A stale attestation whose own verdict would fail at the head still fails.** The stale path takes the same allowlist as the head path: `SHIP` or `SHIP-WITH-FIXES` for a review, `SHIP (carried forward)` or `SHIP` for a carry-forward. A `BLOCK`, a `BLOCK (carried forward)` or a typo never falls through to a carry from an older root. The #564 second review found that an exact-match `BLOCK` check let the others through.
- **A carry that can't run is an error, not a failed check.** When gh or the fetch fails inside the carry, `status` exits 3 and the workflow posts `error`. A failed check says "Needs a fresh review", which would send a lane to review again for a network failure.
- **A `SHIP-WITH-FIXES` root carries, and so does `SHIP`. `BLOCK` never does.** The owner decided this on 2026-12-04. A `SHIP-WITH-FIXES` attestation names the commit that holds the fixes, because any fix after the review needs a fresh attestation (Step 7.3). The status already accepts that commit as a head, and tree-ok proves that the carried head is that commit plus `main`'s changes to files the PR never touched. Carrying it adds no risk that merging it directly doesn't. The rule applies to the automatic carry and to a manual carry-forward comment alike. #550 and #557 were blocked by the old `SHIP`-only rule.
- **The workflow posts no comment.** `scripts/review_metrics.py` counts findings from the root and skips carry-forwards, so it needs none. Step 8 decides with `scripts/attestation.sh status`, which applies the carry, so nothing reads a carry comment to decide. A comment would need the token's `pull-requests: write` permission. It would come from `github-actions[bot]`, which the Step 7.5 reader never counts. The record is the `attestation` status on each head: its description names the root, and its link opens the run log. A manual carry-forward comment stays valid but is optional. `scripts/attestation.sh read` still prints `NEWEST ... STALE` on a carried PR, so a check that needs the merge decision reads `status`, not `read`.
- **The Merge actor rule in `CLAUDE.md` changes.** Its carry-forward clause now names `SHIP` or `SHIP-WITH-FIXES` roots and says that the workflow carries the attestation with no new comment. The owner's unedited comment is still the only record of a review. The workflow only extends it across a clean merge from main. Under the self-amendment carve-out, a human merges this change.
- **The merge queue is a follow-up (#565).** The pipeline squash-merges (the repo also allows merge commits and rebase merges), so a merge queue commit has one parent, or sits on another queued PR. It is not a merge from main. A `merge_group` trigger needs its own check, its own fixtures and a protection change, and each of those can block every merge. Without the queue, someone still presses Update branch once per PR after each merge, but no lane has to act.

**Constraints kept.**

- **The workflow never runs PR code.** It checks out `main`'s scripts and runs git plumbing on fetched objects. Its permissions stay `contents: read`, `pull-requests: read` and `statuses: write`.
- **A bug can't block a PR that passes today.** `enforce_admins` applies the required status to the owner too, so a status that fails everywhere would block every merge, the fix included. The new code adds a `success` path only where the status always failed before. It is stricter in two places that also reach a manual carry-forward naming the head: the new lineage-ok rule fails a head with a non-merge commit after the root that isn't on `main` (even one whose change a later commit reverts), and a gh or fetch failure inside the carry posts `error` where it posted `failure`. No open PR, and none of #545, #550, #551 or #555, changes result. A crash posts `error`, which blocks no more than `failure`. If `main`'s script breaks, `gh workflow run attestation.yml --ref <fix-branch> -f pr=<n>` sets the status from the fix branch's script.

**Considered and rejected.**

- **A separate carry job in `attestation.yml`.** It would be a second place that decides the status. Step 8 runs `scripts/attestation.sh status` locally, and that command has to give the decision the workflow gives.
- **Accept any merge from main whose tree merges cleanly.** A clean `git merge` can still combine changes to one file, and merge drivers or `.gitattributes` can shape the result. The #361 review got real conflicts past that check. tree-ok's rule that no file changed on both sides stays.
