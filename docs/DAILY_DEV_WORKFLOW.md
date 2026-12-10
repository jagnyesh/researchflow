# Daily Agentic Development Workflow — Risk-Tiered Edition

**Status:** current workflow doc — supersedes the prior *Throughput Edition* (pre-2026-10 version lives in git history). One workflow doc only, by design (two is drift).
**Recast for:** everyday coding on ResearchFlow, optimized for *verified* merges per week.
**What changed from the prior (Throughput) edition:** planning weight is now **conditional on risk**, not uniform; the social rules (fresh-context review, test integrity) get **mechanical enforcement**; the uncorroborated external "68%" stat is **replaced by a metric you measure here**; parallelism was marked **never-yet-exercised in this repo** (the claim when this edition landed in #164; §0 records the runs since); sourcing leans on the primary Anthropic *AI-Native SDLC* course rather than an unverifiable secondary synthesis.

---

## 0. Measure before you theorize

This doc's claims are only as good as the repo's own numbers. Before adding a lane, a gate, or a rule, pull the real data:

- `scripts/dials.sh` — open→green (pipeline health) and green→merge, per merge day, plus the review-metrics summary from `scripts/review_metrics.py`. green→merge restarts on every push, so under strict protection it no longer measures how long a PR waited on you; §3 has that measure.
- Review-minutes per PR and the **catch-rate log** (§6) — the real optimization target. `scripts/review_metrics.py` (#520) computes the catch, escape and follow-up rates.
- Honest baseline as of 2026-11-07 (dates in US Central), recorded here so nobody mistakes aspiration for practice: **parallel lanes have run on two days, and neither is a steady state.** Sprint 6.7's 11 slices shipped *serially*, before `scripts/lane.sh` existed. On 2026-10-30 two worktree lanes ran at once (#212 → PR #215, #213 → PR #216), when the limit was 2. On 2026-11-07 four ran at once (#289, #310 slice 1, #344, #306 → PRs #357–#360), past that limit by explicit choice. Later that day #362, #363 and #365 (PRs #366, #369, #370) ran alongside #361 (PR #371). `main`'s Tests workflow stayed green after each of those eight merges, although four of them (#358, #360, #370, #371) merged on bases behind `main` while "require branches to be up to date" was still off. Two days are not a steady state, so the multi-lane parts of §4 are design intent tried twice. The lane cap was removed on 2026-11-16 (§3).
- On the evening of 2026-11-06, `main` went red twice. Both times, PRs opened on 2026-11-04, from a batch authored concurrently over 2026-11-03/04, merged in a batch on stale bases: #332 vs `tests/test_portal_urls.py` (fixed by #347), and #339 vs #319 (fixed by #351). More PRs in flight put more of them on older bases. "Require branches to be up to date" went back on after #371 merged on 2026-11-07, together with validate-and-ship Step 7.4, which carries a review attestation across a clean merge from `main` (#361, #371).

---

## 1. The spine: one risk classifier drives everything

The single structural idea in this edition. A change's **risk tier** — decided by the paths it touches — sets its planning weight, its protected files, whether it hits the eval gate, and who merges it. This extends the merge-by-class path rule you already run; it does not invent a parallel system, but the high-risk path set below is genuinely new and domain-specific, so it earns real judgment, not a copy-paste.

| Tier | What's in it (ResearchFlow paths) | Planning weight | Merge actor | Eval gate | Golden files | Model, effort |
|---|---|---|---|---|---|---|
| **High** | PHI boundary — `app/services/sql_validator.py` (`SQLValidator`, aggregate-only gate); cohort & phenotype semantics — `app/utils/sql_generator.py` (owner's call, 2026-11-14), `app/services/sql_synthesis.py`, `app/agents/phenotype_agent.py`, `app/services/feasibility_service.py`, `app/agents/extraction_agent.py`; auth / RBAC / audit — `app/security/**`; encryption; IRB-scope logic; the golden fixtures themselves | Full `grill-with-docs` → design doc → ADR | **Human**, always | **Required if LLM-touching** (§5); otherwise rigor comes from the grill→design→ADR chain + always-human merge + locked goldens | Locked (by rule today; the CI diff check in §7 is not built) | Opus 5.5, high |
| **Medium** | Behavior changes *outside* high-risk paths — portal UI (non-SQL), non-PHI API endpoints, runner plumbing (`app/sql_on_fhir/runner/**`), orchestration wiring, dev scripts | 5–10 line **intent block in the PR body** (what / why / constraints / non-goals) | Human | If LLM-touching (§5), else no | n/a | Sonnet 5.5, medium; high when the change spans layers |
| **Low** | docs-only; test-only (non-golden); pure refactors with no behavior change outside high-risk paths; harness-internal (`.claude/**`, `scripts/lane.sh`, `scripts/dials.sh`, `docs/DAILY_DEV_WORKFLOW.md`, `CLAUDE.md`) | The issue body **is** the intent — no extra artifact | **Self-merge only for docs-only** (`docs:` title prefix AND only `docs/**` or root-level `*.md`) **and harness-internal** paths — `Merged-By` trailer, SHA-bound attestation. **Human** for test-only and refactors (any `app/**` or `tests/**` path is behavior-touching) and for any PR that changes the merge policy itself (self-amendment carve-out) | no | n/a | Sonnet 5.5, low for a one-file docs change, otherwise medium |

Three rules apply to the Model, effort column:

- Fable runs a lane only when the owner names it for that lane. The one standing exception (owner, 2026-11-13): on High-tier lanes, validate-and-ship Step 2's second, independent reviewer runs on Fable. The lane itself and the first reviewer stay on the lane's model.
- The coordinator (the session that runs `/plan-lanes`) runs on Opus at medium, in a fresh session for each planning round.
- A Sonnet lane (Medium and Low) launches with an Opus advisor, set for that lane only (`claude --advisor opus`), never with `/advisor` or `advisorModel` in user settings, which would reach every project. The lane's model decides when to consult it, and nothing caps or forces a call. It is a second opinion inside the authoring session, not a review: it reads that session's own transcript, so validate-and-ship Step 2's fresh-context reviewer stays the gate. High-tier lanes run without one: an advisor must rank at or above the lane's Opus, so it would be a second Opus or Fable, the owner hasn't asked for either there, and Fable runs only where the owner names it. If `advisorModel` is ever set in user settings, launch every lane that should have none with `CLAUDE_CODE_DISABLE_ADVISOR_TOOL=1`, or it inherits that setting. Subagents inherit the advisor and check the pairing against their own model. The advisor is experimental, works only against Anthropic's API (not Bedrock, Google Cloud or Microsoft Foundry), and stays off when a variable such as `DISABLE_TELEMETRY` is set (Claude Code docs, advisor page, read 2026-11-20). Not yet tried in this repo: under the sandbox-first rule (§9), try it in a throwaway repo before the first lane.

A lane without a model and an effort level inherits the coordinator's, so `/plan-lanes` passes both at every launch.

Planning weight and merge actor are separate axes: a test-only change plans like Low but merges like Medium. The canonical merge rule is CLAUDE.md's *Merge actor* section and `/validate-and-ship` Step 8; this table must not diverge from them.

Three consequences this settles:

- **The plan-mode debate dissolves.** "How much to write down" was never one answer. High-risk work earns the full grill→design→ADR chain because a wrong cohort definition or PHI-boundary assumption is expensive and auditable — the 2026 plan-mode discourse's "let the model make reasonable assumptions" posture (Nadeem) is exactly what you refuse *here*, while the course itself prescribes the opposite for risky work ("Interrogate the plan by asking what the change could break, which step is most risky, and what other options Claude chose not to do."). Low-risk work gets nothing but the issue body, because a persisted artifact there only drifts. Medium risk gets the course's `intent.md` content *inlined in the PR* so there's no new file to go stale.
- **Blast radius, not autonomy duration, is the justification.** The Throughput Edition argued plan depth from "autonomy duration" (contested, and refuted by the 2026 plan-mode discourse). This edition argues it from blast radius and auditability — which actually holds in a clinical/regulatory codebase and is the defense that edition never made.
- **Golden files are the real test-integrity surface** — not all of `tests/**`. See §7.

**Where the playbook's artifact chain actually lives.** This doc commits no `intent.md`/`spec.md`/`plan.md` — a deliberate substrate choice, not an omission. The chain runs, routed through the issue tracker and the ADR log, which drift less than committed spec files in a solo repo:

| Playbook artifact | Role | Here | Lives in |
|---|---|---|---|
| `intent.md` | capture problem / why / constraints | `/to-prd` | GitHub issue (`needs-triage`) — the skill forbids file paths to avoid staleness |
| `spec.md` | requirements + design | `/spec` | GitHub issue — closed on merge |
| `plan.md` | files / order / risks / proof | `/tdd` + plan mode | in-session; high-risk persists as a design doc → ADR |
| — *(ongoing)* | the durable "why" | ADRs via `/grill-with-docs` | `docs/decisions/` — committed, point-in-time stamped |
| — *(state)* | current truth | `CONTEXT.md` | committed |

The one playbook practice this substrate would otherwise drop — checking the eventual diff against the committed plan — is restored as a review step, not a file (§5).

---

## 2. The evergreen core (proven; unchanged)

These two moves are the win, and Sprint 6.7 proved them — serially, no parallelism required:

1. **Validation is one autonomous pipeline** (`/validate-and-ship`, §5), not a hand-run `/qa` + `/review` + `/ship` chain.
2. **Merging is continuous** — one branch per issue, one PR per issue, merged the moment it's green by the tier's merge actor. The sprint is a planning + retro cadence, not a merge gate.

The binding constraint on everything else is **how many review streams one person can sustain**, and it is **model-independent**: faster models produce more to review, not more attention to review it with. (Anthropic *AI-Native SDLC* course: *"The practical ceiling is how many streams one person can review properly, so add sessions only while review is keeping up."*)

---

## 3. Launching lanes

**Stage 1 is done** (pipeline + continuous merge, proven across 6.7). **Stage 0 is partial:** the risk classifier is new in this edition, and the golden-file lock (§7) and eval gate (§5) are not built yet.

**Stage 0 — Foundations.** Voice input (§8), the risk classifier (§1), memory write-back (§5.1), evidence-PR template (§6), skill vetting (§9). CI runs real tests on every PR.

**Stage 1 — The pipeline.** `/validate-and-ship` end to end; per-issue branches; continuous merge. *Exit:* three consecutive issues where your only post-handoff involvement was escalated decisions.

**Decision, 2026-11-16: there is no lane cap.** The cap (2, then 4 under an override recorded on 2026-11-07) limited how many lanes were in flight, not what feeds them. Between 2026-11-01 and 2026-11-16, 152 issues were opened, and by a regex count 87 of them cite another issue or PR together with review or follow-up wording. The queue stayed level at every lane count. The override's 24-hour revert trigger also fired three times (#396, #460 and #463), and the cap stayed at 4 each time, so the rule no longer described practice. The owner removed it. `scripts/lane.sh` reports the active-lane count and never refuses on it. This accepts a larger pile of green PRs waiting on a human merge than the cap allowed; §10's dials show that pile at the launch gate, and the owner decides there. The record of the override is `docs/audits/lane-cap-override.md`.

Three rules still stop a launch. They prevent breakage, and nothing else in this doc or the skills repeats them:
- **`main` is red or flaky:** only the lane that fixes it opens. Under strict protection a red required check on `main` keeps every PR from merging, so green PRs can't drain until `main` is fixed.
- **"Require branches to be up to date" is off:** no new lane opens until it is back on. Stale bases caused both 2026-11-06 red-`main` incidents (§0).
- **Two lanes share a planned file:** they run in series. So do two lanes that both touch `tests/conftest.py`, `app/main.py`, `config/**`, `CLAUDE.md`, `CONTEXT.md`, `BACKLOG.md` or `docs/decisions/INDEX.md`, and two lanes that change the same behavior from different files, such as a code change and a test asserting the old behavior.

Everything that depends on load is a dial (§10), not a gate.

*Waiting on you* runs from a PR's first attestation comment, posted by the repo owner, with a `SHIP` or `SHIP-WITH-FIXES` verdict until it merges, or until now if it's still open. An edited comment still counts, since an edit keeps its creation time; `.claude/skills/plan-lanes/preflight.sh` explains why in the comment above `wait_jq`. dials.sh's green→merge can't measure it: its clock restarts whenever a branch is updated from `main`, which strict protection makes routine. For example, #294 shows open→green 608m and green→merge 0m.

---

## 4. The daily workflow

### 4.1 Single-lane issue loop (the current, complete mode)

```
branch per issue           → fix/<issue> or feat/<issue>  (branch BEFORE editing)
classify (§1)              → tier sets planning weight + merge actor + gate
plan to tier               → low: none · medium: PR intent block · high: grill→design→ADR
/tdd                       → tests committed BEFORE implementation, then LOCKED (§7)
                             (validate-and-ship Step 1 runs the red-first check)
/diagnose                  → if stuck >20 min; wire-level empirical confirmation first
/validate-and-ship (§5)    → qa → fresh-context review → commit → rebase → PR w/
                             evidence → SHA-bound attestation → CI (+ eval gate when built,
                             if LLM-touching) → merge by tier
                             (review-filed follow-ups: validate-and-ship Step 3)
merge                      → human, except docs-only / harness-internal low (§1)
write-back                 → any correction this change needed → one dated line in
                             CLAUDE.md or .claude/architecture.rules before the next issue
```

### 4.2 Multi-lane day shape — not yet a steady state

> Multi-lane days ran between 2026-10-30 and 2026-11-15, the largest with nine lanes (§0 has the first two, and `docs/audits/lane-cap-override.md` has the rest). The lane cap of that period was removed on 2026-11-16 (§3). Launches follow §3's three rules and the owner's reading of §10's dials.

PLAN (fill the queue, §4.3) → LAUNCH (one agent per lane) → MANAGE (review evidence, answer escalations, merge greens) → WRITE-BACK.

### 4.3 Sprint start = queue-fill cadence

`/grill-with-docs` → design doc (**for high-risk deliverables**) → `/to-issues` → 5–10 vertical slices labeled `ready-for-agent`, **each pre-classified by tier**. Plan quality still buys autonomy — but spend it where blast radius warrants, not uniformly.

### 4.4 Sprint end = quality + learning event

`/improve-codebase-architecture` (entropy pass) → `/qa` (integration-level) → `/retro` (15 min, append ADR). Merging already happened continuously; sprint end verifies the *whole*, not slices.

---

## 5. The composite pipeline — `/validate-and-ship`

One invocation, "code done" → "merged or escalated":

1. `/qa` on the change.
2. **Fresh-context review** — a clean reviewer subagent spawned by `/validate-and-ship`, never the authoring session, posting **one consolidated verdict** (never a comment stream; that spends the §10 bandwidth it's meant to save). Running it as a non-interactive CI check is target state (§7); no workflow in `.github/workflows/` runs it yet. For **high-tier** changes the reviewer also asserts the diff matches the approved design doc / ADR, and that any departure is recorded in this PR — the playbook's plan-vs-reality discipline (check the diff against the committed plan; when it departs, update the plan in the same commit), applied to the ADR instead of a `plan.md`.
3. Apply mechanical fixes; **escalate behavior-changing findings** to the human.
4. Conventional commit on the issue branch; rebase onto latest `main`.
5. Push; open PR with the Testing-Evidence section filled from step 1's real output.
6. Post the **SHA-bound review attestation** (step 2's consolidated verdict + reviewed commit SHA == `headRefOid`).
7. CI runs real tests, including the docker-compose `service-dependent-tests` job and `tests/eval/test_eval_replay.py` on every PR. The **eval gate** (target state, not built: #137 and #142 are open; #136's extraction harness landed in #526, ADR 0040) would add a run iff the change is LLM-touching (trigger list below).
8. On green, **merge by tier** (§1). Green means every workflow run for the head SHA has completed and passed, not just the checks visible so far: a `needs:` job has no check until its dependencies finish, which is how #203 merged early. Then: human reads the consolidated verdict and signs for high/medium; docs-only / harness-internal low self-merges under the standing rule with `--match-head-commit`; everything else, and any change to the merge policy itself, is human-merge.

These steps are the workflow-level shape; `.claude/skills/validate-and-ship/SKILL.md` is authoritative for execution and numbers its steps differently. In the skill's own numbering, its Step 1 holds the red-first check and its Step 3 holds the follow-up rule for issues a review files.

**LLM-touching trigger for the eval gate** — the surfaces that actually call a model, named correctly (not the retired `query_interpreter.py`):

- `app/services/sql_synthesis.py` (exploratory NL→SQL synthesis — #76 territory),
- `app/agents/requirements_agent.py` (concept extraction),
- `app/utils/llm_client.py` and every caller — today, besides the two files above, `app/services/conversation_manager.py` (`LLMClient` fallback); re-derive with `git grep -ln 'LLMClient\|import anthropic' app/` rather than trusting this list,
- any prompt or model-config file.

When built, the gate uses `#136`/`#137`/`#142`'s harnesses, sets **per-domain thresholds**, runs on those paths + nightly, and **asserts it executed N cases** — an eval that passes on zero cases is worse than none (this repo has already had one integration job that was silently a no-op).

**Attestation reconciliation:** the fresh-context reviewer *produces* the verdict; it does not *become* the merge actor. For high/medium a human still reads the consolidated verdict and merges — the attestation records a human sign-off. For docs-only / harness-internal low, the verdict + SHA-bound comment is itself sufficient to self-merge. This keeps the merge-governance the Throughput Edition got right intact.

### 5.1 Delegation + memory (unchanged principles)

Delegate outcomes with the *why*. Never review in the authoring session (enforced by §5 step 2). Escalation split: behavior → human, mechanical → the agent. Don't take back control — teach via a dated line in CLAUDE.md or `.claude/architecture.rules`. **Lane-close check:** "Did this change need a correction? If yes, one dated rule-line in CLAUDE.md or `.claude/architecture.rules` before the next issue."

---

## 6. The metric is yours, measured — not a borrowed stat

The Throughput Edition leaned on an external, uncorroborated "68% of agent changes carried bugs." This edition deletes it and measures the equivalent **here**:

- **Catch rate:** what the fresh-context review catches before merge.
- **Escape rate:** reverts, reopened issues, and bugs filed against recently-merged PRs.
- **Follow-up rate:** issues a review files per merged PR. A follow-up is an issue that a PR's attestation names as filed (owner's rule, 2026-11-18); `scripts/review_metrics.py` applies that rule (#529).
- **Review-minutes per PR.**

`scripts/review_metrics.py` (#520) computes the first three into `logs/review_metrics.csv`, and `scripts/dials.sh` summarises them.

Together these are the **reviewer-hour** picture your own principles call the real target, and the honest evidence for how many review streams you can sustain — not a blog post. **Verified merge = evidence section + green CI (+ eval gate if LLM-touching) + consolidated fresh-context verdict.** Unverified merges are inventory of future rework; the faster the models, the faster that inventory accrues, so this matters *more* as capability rises.

**Evidence-bearing PR template:**

```markdown
## Testing evidence
- Risk tier: <low|medium|high> — paths: <...>
- Red-first: <per validate-and-ship Step 1>
- Commands run: `pytest ... -x` → N passed / 0 failed
- E2E exercised: <what was driven; expected vs observed>
- Eval gate (if LLM-touching): <N cases asserted; per-domain scores>
- Artifacts: <AppTest output | LangSmith trace URL | verbatim output; text only>
- Follow-ups: <per validate-and-ship Step 3>
- Not covered: <gaps and why acceptable>
```

---

## 7. Mechanical enforcement (and its price)

The sharpest rules were social; mechanize them — but **every new mechanism is itself §9 surface + maintenance + a drift/no-op risk, so prefer the lightest enforcement that works and make each gate prove it ran.** "Simpler wins" applies to your own rig, not just the agent's.

- **Test integrity — protect golden files, not all `tests/**`.** The high-value targets are `tests/fixtures/transpiler_expected_outputs.py` and the eval case sets (`tests/eval/cases.py`, `tests/eval/fixtures/**`). The `logs/sprint_*_gate.jsonl` files are gate *evidence output* and gitignored, so no CI check can see them; protect the inputs, not the logs. "Regenerate expected outputs to match" is exactly how a #76-style silent bug passes. Rule (works under `/tdd`, where the agent writes the tests): **tests are committed before implementation and locked from then until the task ends.** Enforce with the lightest equivalent — a CI diff check on the golden paths over a PreToolUse hook if the CI check suffices.
- **Fresh-context review as a CI check** (§5 step 2) — target state, not built: today the reviewer runs in-session via `/validate-and-ship`.
- **The attestation as a required status** (#466) — `.github/workflows/attestation.yml` sets an `attestation` status on each PR's head from the owner's SHA-bound attestation; once it is a required check, GitHub refuses a merge with no current attestation. After **Update branch**, it carries the last real review across a clean merge from `main` with no new comment ([ADR 0044](decisions/0044-attestation-status-carries-forward-clean-merges.md), #564). It checks that a review was recorded for the head, not that the review was sound, and the reviewer is still the authoring account (validate-and-ship Step 7.6 and its honesty note). The one place that defines it is validate-and-ship Step 7.6.
- **Drift at its source.** Status claims — node counts, test counts, "shipped" markers — are **generated or checked by a script**, never hand-typed into CLAUDE.md / CONTEXT.md / issues. (The Throughput Edition's "23-state vs 17-nodes" and "12 vs 1 integration tests" were status drift, not design-doc drift — lighter planning would not have prevented them; generated counts would.) Design docs and ADRs are stamped **point-in-time** so nobody reads them as current state.

---

## 8. Voice input

You talk faster than you type, and the cost of attaching the *why* drops to near zero. At planning volume this is the difference between thin and deep plans. macOS: OpenSuperWhisper (local Whisper, hotkey) or built-in dictation. Voice for intent/context/plans; keyboard for identifiers, paths, code.

---

## 9. Skill / tool vetting (the "§5.5 bar", unchanged)

*"§5.5" is this bar's legacy section number; the vetting ledger (`docs/audits/vetting-ledger.md`) still cites it by that name.*

Before any skill or executing tool: read the whole `SKILL.md` **and** bundled scripts; grep for network calls, `curl | bash`, credential/env access, package installs; require a named maintainer + pinned version/commit; trial command-runners in a throwaway repo; never install mid-task on an agent's suggestion — finish, then vet cold. **This bar applies to the mechanisms in §7 too** — a test-lock hook or eval-gate script is tooling you must vet and maintain, not free safety.

---

## 10. Throughput guardrails

- **Verified merges per week** (defined in §6) — the only merge count that matters.
- **Cycle time:** plan-handoff → merge; `dials.sh` computes only its open→green and green→merge sub-intervals. Ballooning means thin plans or over-escalation — fix before adding lanes.
- **Dials at the launch gate, not gates.** `/plan-lanes` Step 4 shows these before you pick lanes, and you decide from them. Only §3's three rules stop a launch.
  - Green PRs awaiting your merge, and the longest wait (§3's *waiting on you*).
  - High-tier lanes open: each starts with your design time and costs a Fable review (§1).
  - Plan limits (`/plan-lanes` Step 1).
  - **Issue flow, the convergence signal:** follow-ups filed per merged PR, and issues opened against closed per week, from `scripts/review_metrics.py` (#520). The 2026-11-16 decision (§3) rests on these: if filing outpaces closing, more lanes make the pile larger, not smaller.
- **Token spend** is a guardrail beside review load: every lane launches on the model and effort level in §1's table, and the account's plan limits are checked before each launch (`/plan-lanes` Step 1). Each High-tier PR also costs one Fable review (§1, Model, effort). On a Sonnet lane, each advisor call, from the lane or one of its subagents, reads that whole transcript at Opus rates and counts toward the plan limits (§1).
- **Never scale past validation:** §3's first rule (red or flaky `main`) applies.
- **Queue intake:** an issue filed from a review arrives labeled `needs-triage`, and only you move it to `ready-for-agent`. Starvation means the plan block was thin.
- **The memory loop is the ceiling-raiser:** write-backs, ADRs, retros, generated status — the compounding practices are what make month three faster than month one.

---

## 11. Not adopted — and the honest cons

- **Editor/terminal migration (Neovim/WezTerm):** downstream of muscle memory, not the source of speed. Skip.
- **Production Maintain loop (playbook Stage 6: Maintenance):** there is **no production deployment yet**, so the prod-anomaly→replan loop doesn't apply literally. The version that *does*: post-merge signals you already have — CI failures on `main`, eval regressions, cost/drift telemetry (#151), LangSmith traces — **auto-file issues into the queue**. Build that, not the prod loop.
- **The planning stance is a position, not a law.** The 2026 plan-mode discourse (Nadeem's "plan mode is dead"; instil's "spec-driven dead, long live plan mode") is ~a handful of posts over a month, mostly about general work where output is cheap to check — not a consensus, and not obviously transferable to PHI/cohort work. This edition's risk tiering is the hedge: it refuses heavy artifacts where they'd only drift (low/medium) and keeps them where blast radius is real (high). If your measured catch-rate (§6) ever shows high-tier grilling isn't catching more than medium-tier intent blocks, revisit this.

---

## 12. Cheat sheet

| Moment | Chain | Rule |
|---|---|---|
| New issue | classify (§1) → plan to tier | low: none · medium: PR intent block · high: grill→design→ADR |
| Build | `/tdd` → **/validate-and-ship** | tests committed + locked before impl (§7); red-first check in the skill's Step 1 |
| Stuck > 20 min | `/diagnose` | wire-level empirical confirmation first |
| PR | evidence template (§6) + SHA-bound attestation | tier sets merge actor |
| Merge | by tier | human, except docs-only / harness-internal self-merge (`--match-head-commit`) |
| LLM-touching change | eval gate (§5) | per-domain thresholds; assert N cases ran |
| Lane close | memory write-back if corrected | one dated line in CLAUDE.md or `.claude/architecture.rules` |
| Sprint end | `/improve-codebase-architecture` → `/qa` → `/retro` | ADR appended, point-in-time stamped |
| New skill/mechanism | §9 vetting | read everything; pin; never mid-task |
| Launch check | §3, §10 | §3's three rules hold; read §10's dials at the gate |
| Review follow-ups | validate-and-ship Step 3 | arrive `needs-triage`; you promote |

---

*Sourcing note:* practices corroborated primarily by Anthropic's *AI-Native SDLC Playbook* (claude.com/resources/articles/the-ai-native-sdlc-playbook; quotes checked verbatim 2026-10-20) and triangulated against the 2026 plan-mode discourse. No load-bearing claim rests on an unverifiable secondary source; the one quantitative claim (§6) is measured in this repo, not imported.
