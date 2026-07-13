# ChatGPT/Codex unification modernization: exec-plan progress report

Progress report for orchestrate-loop execution of [the modernization plan](2026-07-12-chatgpt-codex-unification-audit.md). The status table indexes every implementation unit and records whether the mandatory verification, review, refactor, commit, and ledger-update gates ran.

Branch:

- `feature/chatgpt-codex-maintenance-modernization`, created from `archive-malformed-local-tasks`
- Last updated: `2026-07-13T03:45:33Z`

## Autonomy boundaries

- Live Codex state stays read-only during implementation and verification. Mutating checks use temporary homes and fixture databases.
- The installed skill at `/Users/mp/.codex/skills/keep-codex-fast` is deployment output. Source changes land in MP's fork first.
- Existing uncommitted fork and deployed-only behavior must be reconciled before modernization; no file is replaced wholesale without a behavioral comparison.
- An evidence gate that remains inconclusive follows the plan's hard-cutover rule and removes the feature atomically.
- Every work unit must pass independent verification, iterative review, iterative refactor analysis, and a commit gate before the next unit starts.
- No destructive Git commands or history rewrites are allowed.
- Every delegated implementation or review brief must require `/Users/mp/.codex/RTK.md` before shell use because RepoPrompt child sessions do not inherit that global instruction reliably.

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
| WI-02 | Contract and unified runtime discovery | COMPLETE | PASSED (`review-wi-02-4AFE15`) | PASSED (`wi-02-refactor-gate-524921`) | `fe39451` |
| WI-03 | Feature migration and evidence gates | IN PROGRESS | PENDING | PENDING | |
| WI-04 | Recovery and verification harness | PENDING | PENDING | PENDING | |
| WI-05 | Documentation, CI, and deployment parity | PENDING | PENDING | PENDING | |

## WI-01: Canonical baseline reconciliation

- **Goal:** Merge intentional fork, working-tree, and deployed-only behavior into MP's fork without changing product behavior.
- **Done when:** Every difference has a disposition; version probing, preview selection, routing triage, Malformed-task reporting and archival, and metadata-repair-only live in the fork; baseline tests pass; the reconciled state is committed.
- **Key files:** `scripts/keep_codex_fast.py`, `tests/smoke_test.py`, `SKILL.md`, `README.md`, plan and ledger.
- **Dependencies:** None.
- **Implementation:** Pair session `71C341E7-5FB8-4D6E-81E7-689578D2A8D0` reconciled all 11 deployable files, preserving version reporting, current/legacy preview selection, routing triage, Malformed-task reporting and archival, and deployed-only metadata-repair-only isolation. Review-loop fixes made metadata restore fail closed on column drift, rejected contradictory mutation flags, corrected current-schema guidance, and added round-trip, legacy, rollback, and no-collateral-write coverage. Refactor session `855861DB-5790-40F2-A057-5D8076102EC6` centralized the two-marker active-state invariant and documented the isolated repair workflow.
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
- **Implementation:** Harness agents `/root/wi02a_patch` and `/root/wi02a_integrate` implemented capability-based state discovery and routed backup, authorization, restore, and reporting through the selected contract. RepoPrompt session `07911EB7-42B3-4A4E-A955-EF3A70FBB585` implemented bounded bundle, CLI, and process discovery. Harness agent `/root/wi02b_integrate` integrated official log-role discovery, exact log-family rotation, privacy-safe output, and fresh mutation gates. The contract accepts additive state migrations from the v40 baseline. It classifies the five-table app-server signature without filenames, while official additive log v2 has a separate signature. Nested stores remain inventory and can't authorize mutation. State and log authority bind to canonical path plus device/inode. Runtime identity retains canonical executable paths and every bundle or merged CLI alias; incomplete discovery or unresolved exact writer names fail closed without broad keyword matching. Eight independently mutating phases re-discover store, runtime, and process evidence through a one-way downgrade that also stops later backup-root artifacts. Restore generators use Python-safe path literals. Review-fix agents `/root/wi02_reviewfix_impl` and `/root/wi02_reviewfix_audit` closed authority, gating, rollback, parser, and recovery counterexamples. RepoPrompt session `252A85AF-DE77-4B20-B0ED-9A7AD639B964` closed the unresolved symlink-alias finding, including canonical-path merging. RepoPrompt session `17E8D8CD-8F16-4123-846E-355FDC7684F0` completed the approved affinity-mechanics refactor.
- **Verification:** All six entry points pass: `contract_test.py`, `contract_run_test.py`, `runtime_discovery_test.py`, `log_contract_test.py`, `runtime_run_test.py`, and `smoke_test.py`. Seven-file no-bytecode compilation, CI skill-structure validation, the CI safety scan, whitespace and final-newline checks for tracked and new files, and `git diff --check` pass. Fixtures prove v40/v41 support, ordinary SQLx migration enforcement, ambiguity and unknown-peer zero-write, nested legacy isolation, rollout containment, five-table app-server classification, official log v2 affinities, exact WAL/SHM family identity and rollback, runtime/process drift latching, backup-only artifact gating, interruption exit 130, hostile restore paths, canonical and alias process matching, alias-only fingerprint drift, and default redaction. Tests inject runtime/process/version evidence and hard-fail live subprocess paths. A schema-only immutable read of the current app-server catalog established the five-table signature without reading record data. The post-refactor 62,150-character smoke/report output is byte-for-byte identical to the stored pre-refactor baseline; the independent auditor also confirmed byte-identical contract and log reports.
- **Review gate:** PASSED in RepoPrompt chat `review-wi-02-4AFE15` after three iterative passes. The first pass found unknown top-level peers authorizing stale state, one process probe covering multiple mutation phases, and unsafe raw-string restore paths. The second pass closed those findings and found unresolved CLI symlink aliases. The fix retains bundle and CLI aliases across canonical-path merging and fingerprints alias drift. The third pass reported no remaining P1, P2, or P3 findings. Independent read-only agents reproduced each pre-fix counterexample and re-audited the stable tree clean.
- **Refactor gate:** PASSED in separate RepoPrompt chat `wi-02-refactor-gate-524921`. The chat selected one material low-risk refactor: `_affinity_gaps` now centralizes only required-column affinity comparison while callers retain all role, status, issue, capability, alternative-field, and fail-closed policy. The same chat re-reviewed the helper and reported no remaining material pre-commit refactor opportunity.
- **Commits:** `fe39451aa1c0567133d9251872f5a62721df2839`: `feat: discover unified Codex runtime state`.
- **Issues and action items:** No accepted WI-02 product gap remains.
  - **RepoPrompt stalls:** Sessions `F61C2582-7208-4741-A650-3DDDF640FF4A`, `828BA13D-6A31-43DA-AB2C-C854101B277B`, and `70CD97C8-B53D-43E4-975F-E84F7C0FA93A` stopped before edits. Harness agents provided the documented fallback while RepoPrompt remained authoritative for review and refactor.
  - **RTK correction:** Refactor session `17E8D8CD-8F16-4123-846E-355FDC7684F0` had two failed transient-file creation calls and left no artifact. Its initial read-only status/list command omitted RTK and used a compound shell command. The orchestrator corrected the session before further shell use, and every later command used one RTK-prefixed invocation.
  - **Workflow deviation:** The orchestrator dispatched the single approved refactor directly from the review chat's detailed edit shape instead of generating the separate plan-mode export first. A retrospective plan-mode audit couldn't certify test structure because RepoPrompt omitted the six test files from its supplied contents. The ledger records that result as a process deviation, not evidence. The valid refactor evidence remains the original separate chat and same-chat follow-up, the full six-suite run, byte-identical reports, and the independent audit. WI-03 must create any required plan-mode refactor export before editing.
  - **Next ownership:** WI-03 owns retained-feature migration and evidence-gate decisions. The installed copy remains untouched until WI-05 deployment parity.

## WI-03: Feature migration and evidence gates

- **Goal:** Route retained backup, metadata, session, config, worktree, log, manifest, and restore behavior through the supported contract, then remove failed legacy features.
- **Done when:** Each feature declares its required capabilities; metadata-repair-only is isolated; evidence gates close; inconclusive features disappear atomically; no path outside the validated sessions root moves.
- **Key files:** `scripts/keep_codex_fast.py`, `tests/`, `SKILL.md`, `README.md`, plan and ledger.
- **Dependencies:** WI-02.
- **Implementation:** WI-03A closed all remaining evidence gates before product edits. Current official issue reports confirm that the session index, global-state pin and project/workspace metadata, and Codex-managed worktree root remain active state, but don't establish supported mutation formats or lifecycle heuristics. The resulting hard-cut dispositions remove **Session-index title writes**, **Malformed-task reporting and archival**, **Configuration pruning**, and the movement portion of **Worktree reporting and movement**. Neutral configuration and worktree reports follow the audit plan's **Reporting ownership gate**. Retained session archival follows the audit plan's **Pin protection** rule. The retained backup inventory is limited to the contract-selected state database, current non-credential continuity files, and user-authored extensions; machine identity and derived cache/version files are omitted. WI-03B removed **Malformed-task reporting and archival** atomically from implementation (candidate model, cwd predicate, reporting, archival mutation phase, CLI flag, and conflict validation), tests, and `SKILL.md`/`README.md` guidance in engineer session `EB556670-FA5E-496E-A13B-80FA3991720E`. Retained old-session archival, pin loading and protection, `archive_thread_row`, manifests, restore helpers, and validated sessions-root routing are unchanged. A review fix added positive pin coverage: a pinned old session survives apply-mode archival while an unpinned one archives. The approved refactor removed the orphaned `restore_name` parameter from `write_session_restore_script()`, which now always writes `restore-sessions.py`; the hostile-path restore test uses the fixed filename.
- **Verification:** WI-03A passed `git diff --check`, expected-disposition and closed-gate searches, a transient-artifact search, and an added-line privacy scan for absolute user paths and Codex thread/state identifiers; RepoPrompt workflow session identifiers are permitted provenance. Vale findings on edited prose were reviewed; style errors were fixed, while dictionary misses for product terms such as worktree, rollout, and cwd were rejected. The post-refactor state passed normative-definition uniqueness searches, an unchanged seven-feature decision-substance matrix, a terminology inventory with zero obsolete-label hits, `rtk git diff --check`, and a two-file-only scope check. Product verification remains pending code changes. WI-03B passed all six test entry points, the no-bytecode compile check, zero-reference searches for the deleted feature and for the removed `restore_name`/alternate restore filename, `git diff --check`, and a six-file scope check. Vale on the two edited docs surfaced only pre-existing style/dictionary noise, which was rejected.
- **Review gate:** WI-03A documentation review PASSED in RepoPrompt chat `review-wi-03a-797586` after four iterative passes. The loop recorded the configuration/worktree reporting condition as a closed gate with a fail-closed implementation-time rule, corrected the privacy-scan verification claim to permit RepoPrompt workflow session identifiers as provenance, added official issue reports to the evidence-gate policy as a narrowly scoped fourth category for behavioral ownership and continuity only, rewrote Work item 5 around applying recorded dispositions instead of closing gates, and fixed the gate-count wording. The final pass reported no substantive findings. The overall WI-03 review gate for product code changes remains pending. WI-03B code review PASSED in RepoPrompt chat `review-wi-03b-deletion-41C6D9` after two passes; the single P2 (no surviving positive pin coverage) was fixed with the pinned-survival test, and fail-closed pin-source cases were explicitly deferred to the dedicated pin-protection unit. The final pass was clean.
- **Refactor gate:** WI-03A refactor analysis ran in separate RepoPrompt chat `untitled-chat-4F4DBC` and found two material consolidation opportunities. The mandatory separate plan-mode export was generated in chat `refactor-wi-03a-docs-A9C7CE` before edits. The implemented refactor centralized the named **Reporting ownership gate** and normative **Pin protection** rule in the audit plan, converted all consumers to references, and normalized the four feature-family labels. Same-chat re-analysis confirmed that no condition was lost and no material opportunity remains. One cosmetic Work item 5 phrasing clarification was applied, and a proposal to remove or rename the Open questions section was declined. The overall WI-03 refactor gate for product code changes remains pending. WI-03B refactor analysis ran in separate RepoPrompt chat `refactor-wi-03b-2CDF25`; one material opportunity (orphaned `restore_name` configurability) was planned through a mandatory plan-mode oracle export before edits and implemented. Same-chat re-analysis found no remaining material or cosmetic opportunities. Two plan/analysis `context_builder` calls failed transiently with “final context is missing”; the analysis and plan export completed through oracle chats over the already-built selection.
- **Commits:** `e0027efc038d4b7cf911f29aea33a5cfbe00a02f`: `docs: close remaining Codex evidence gates` (WI-03A checkpoint). `ae68033268c101c9b2b36685c4734a3f46ab2a1c`: `feat: remove malformed local task archival` (WI-03B).
- **Issues and action items:**
  - **Evidence delegation:** RepoPrompt session-index exploration completed and identified the missing write-contract proof. Two parallel RepoPrompt scouts failed before reading files because their managed child sessions lacked file and search tools. Harness agents then completed the malformed-task and config/worktree/pin investigations without live mutation. The provisioning failures are workflow diagnostics, not product evidence.
  - **Workflow diagnostics:** RepoPrompt pair session `75110CC8-9A88-40AC-8496-CFB8834E0E4E` stalled without edits and was cancelled; the harness fallback produced WI-03A. The initial mandatory `context_builder` review failed twice: the first call returned no typed direct response, and the second managed child lacked the required Git, read, and selection tools. In this session, `context_builder` review provisioning worked for the WI-03A review, and the earlier child-tool provisioning failure did not recur. Two later `context_builder` refactor-analysis calls failed before response generation with “final context is missing” and connection `none`. The refactor analysis instead ran as a fresh RepoPrompt oracle chat over the already-built selection, and the subsequent plan-mode `context_builder` export succeeded. Oracle plan exports currently land under the installed copy's transient `prompt-exports/` directory; these workflow artifacts aren't deployment content and are excluded from parity expectations until WI-05.
  - **Evidence scope:** Recent reports in the official `openai/codex` tracker are current behavioral evidence, but they aren't maintained source or official mutation-format documentation. The dispositions use them to establish ownership and continuity value only; unsupported writes and lifecycle judgments still follow the hard-cutover rule.
  - **Privacy correction:** An initial read-only live-state schema probe recursively exposed generated key names containing private identifiers and one private path in transient tool output. The probe made no changes, its raw output was discarded, and no private value was copied into the repository. Subsequent live inspection is restricted to an explicit list of exact keys and aggregate type/count output. Only the safe fact that top-level `pinned-thread-ids` is a list was retained as evidence.
  - **Next ownership:** WI-03 code changes must remove each rejected feature as one unit and adapt the backup inventory. Controlled fixtures must prove the audit plan's **Pin protection** rule before the review gate.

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

WI-01 and WI-02 are complete and committed. WI-03 is in progress, its evidence gates are closed, and the malformed-task deletion has landed. The next unit deletes **Session-index title writes**. The installed copy remains untouched.
