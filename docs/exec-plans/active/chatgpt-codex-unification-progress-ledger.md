# ChatGPT/Codex unification modernization: exec-plan progress report

Progress report for orchestrate-loop execution of [the modernization plan](2026-07-12-chatgpt-codex-unification-audit.md). The status table indexes every implementation unit and records whether the mandatory verification, review, refactor, commit, and ledger-update gates ran.

Branch:

- `feature/chatgpt-codex-maintenance-modernization`, created from `archive-malformed-local-tasks`
- Last updated: `2026-07-12T04:09:23Z`

## Autonomy boundaries

- Live Codex state stays read-only during implementation and verification. Mutating checks use temporary homes and fixture databases.
- The installed skill at `/Users/mp/.codex/skills/keep-codex-fast` is deployment output. Source changes land in MP's fork first.
- Existing uncommitted fork and deployed-only behavior must be reconciled before modernization; no file is replaced wholesale without a behavioral comparison.
- An evidence gate that remains inconclusive follows the plan's hard-cutover rule and removes the feature atomically.
- Every work unit must pass independent verification, iterative review, iterative refactor analysis, and a commit gate before the next unit starts.
- No destructive Git commands or history rewrites are allowed.

## Execution order

1. WI-01 establishes the canonical baseline.
2. WI-02 introduces the supported contract and unified runtime discovery.
3. WI-03 routes retained features through the contract and closes the remaining evidence gates.
4. WI-04 hardens recovery and proves the behavioral boundaries.
5. WI-05 aligns documentation, CI, deployment, and fork/installed parity.

## Status

| ID | Item | Status | Review gate | Refactor gate | Commits |
| --- | --- | --- | --- | --- | --- |
| WI-01 | Canonical baseline reconciliation | COMPLETE | PASSED (`t1-556908`) | PASSED (`t1-453907`) | `6a0e0db` |
| WI-02 | Contract and unified runtime discovery | PENDING (next) | PENDING | PENDING | |
| WI-03 | Feature migration and evidence gates | PENDING | PENDING | PENDING | |
| WI-04 | Recovery and verification harness | PENDING | PENDING | PENDING | |
| WI-05 | Documentation, CI, and deployment parity | PENDING | PENDING | PENDING | |

## WI-01: Canonical baseline reconciliation

- **Goal:** Merge intentional fork, working-tree, and deployed-only behavior into MP's fork without changing product behavior.
- **Done when:** Every difference has a disposition; version probing, preview selection, routing triage, malformed-task support, and metadata-repair-only live in the fork; baseline tests pass; the reconciled state is committed.
- **Key files:** `scripts/keep_codex_fast.py`, `tests/smoke_test.py`, `SKILL.md`, `README.md`, plan and ledger.
- **Dependencies:** None.
- **Implementation:** Pair session `71C341E7-5FB8-4D6E-81E7-689578D2A8D0` reconciled all 11 deployable files, preserving version reporting, current/legacy preview selection, routing triage, malformed-task support, and deployed-only metadata-repair-only isolation. Review-loop fixes made metadata restore fail closed on column drift, rejected contradictory mutation flags, corrected current-schema guidance, and added round-trip, legacy, rollback, and no-collateral-write coverage. Refactor session `855861DB-5790-40F2-A057-5D8076102EC6` centralized the two-marker active-state invariant and documented the isolated repair workflow.
- **Verification:** All CI-equivalent checks passed: Python compilation, full fake-home smoke suite, skill-structure validation, and safety scan. Independent checks proved the initial fork/deployed baseline was byte-identical across 11 deployable files, metadata-only leaves sessions/worktrees/config/logs untouched, restore refuses drift without writes, staged updates roll back, and the four-state archive fixture selects only `archived=0` plus `archived_at=NULL` across all four consumers. Counterfactual checks made the new archive assertions fail under the old predicate. The canonical skill validator passed in a temporary Nix Python/PyYAML environment. Vale findings on changed prose were reviewed; newly introduced sentence-length feedback was fixed and broad pre-existing style noise was rejected.
- **Review gate:** PASSED in review chat `t1-556908` after four passes. The loop fixed exact-column restore safety, contradictory CLI flags, obsolete fixed-path guidance in `SKILL.md`, legacy-manifest coverage, multi-record rollback coverage, and current-vs-legacy preview wording. Final snapshot `2026-07-12/1146` had no P1, P2, or P3 findings.
- **Refactor gate:** PASSED in separate refactor chat `t1-453907`. The bounded refactor fixed inconsistent archive-marker eligibility and the workflow enumeration/metadata-only documentation. Engineer session `855861DB-5790-40F2-A057-5D8076102EC6` implemented the plan; snapshot `2026-07-12/1203` converged with no material behavior-preserving opportunities remaining.
- **Commits:** `6a0e0db9c37cdf8fdeeaa1ce09f93db244d90efb`: `feat: reconcile Codex maintenance baseline`.
- **Issues and action items:** WI-02 owns unified ChatGPT/Codex bundle, process, CLI, state, and log discovery, including removal of the fixed Desktop executable path. WI-04 owns contract-identified restore cutover and removal of the baseline legacy-manifest compatibility branch, plus isolation of smoke tests from the machine's live Codex CLI. WI-05 owns deployment from the fork and restoration of exact fork/installed parity; the installed copy remains intentionally untouched after the reviewed fork fixes.

## WI-02: Contract and unified runtime discovery

- **Goal:** Define and implement capability-based store authority plus fail-closed app, process, CLI, state, and log discovery.
- **Done when:** Read-only discovery classifies current, legacy, app-server, and unknown stores; additive migrations require compatible signatures; process uncertainty blocks mutation; degraded report mode remains useful.
- **Key files:** `scripts/keep_codex_fast.py`, focused tests under `tests/`, plan and ledger.
- **Dependencies:** WI-01.
- **Implementation:** Pending.
- **Verification:** Pending.
- **Review gate:** Pending.
- **Refactor gate:** Pending.
- **Commits:** Pending.
- **Issues and action items:** None recorded.

## WI-03: Feature migration and evidence gates

- **Goal:** Route retained backup, metadata, session, config, worktree, log, manifest, and restore behavior through the supported contract, then remove failed legacy features.
- **Done when:** Each feature declares its required capabilities; metadata-repair-only is isolated; evidence gates close; inconclusive features disappear atomically; no path outside the validated sessions root moves.
- **Key files:** `scripts/keep_codex_fast.py`, `tests/`, `SKILL.md`, `README.md`, plan and ledger.
- **Dependencies:** WI-02.
- **Implementation:** Pending.
- **Verification:** Pending.
- **Review gate:** Pending.
- **Refactor gate:** Pending.
- **Commits:** Pending.
- **Issues and action items:** None recorded.

## WI-04: Recovery and verification harness

- **Goal:** Prove zero-write degraded behavior, partial-failure recovery, privacy, and exact mode boundaries.
- **Done when:** Schema-drift and fault fixtures cover the plan's matrix; output snapshots remain pseudonymous; before/after assertions prove each mode changes only permitted state; interruptions leave usable restoration evidence.
- **Key files:** `scripts/keep_codex_fast.py`, focused tests and fixtures under `tests/`, plan and ledger.
- **Dependencies:** WI-03.
- **Implementation:** Pending.
- **Verification:** Pending.
- **Review gate:** Pending.
- **Refactor gate:** Pending.
- **Commits:** Pending.
- **Issues and action items:** None recorded.

## WI-05: Documentation, CI, and deployment parity

- **Goal:** Align the skill and README with the final contract, run mandatory checks, deploy from the fork, and prove fork/installed parity.
- **Done when:** Documentation matches retained behavior; CI runs every test entry point; prose and project checks pass; deployment comes only from the fork; hashes and report-only output match.
- **Key files:** `SKILL.md`, `README.md`, CI workflow if needed, plan and ledger, deployed skill output.
- **Dependencies:** WI-04.
- **Implementation:** Pending.
- **Verification:** Pending.
- **Review gate:** Pending.
- **Refactor gate:** Pending.
- **Commits:** Pending.
- **Issues and action items:** None recorded.

## Current position

WI-01 is complete and committed. WI-02 is next and has not started.
