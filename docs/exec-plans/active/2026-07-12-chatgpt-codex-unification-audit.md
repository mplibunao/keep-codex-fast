# ChatGPT/Codex unification audit plan

## Goal

Revalidate every `keep-codex-fast` report and maintenance path against the unified ChatGPT/Codex local-state contract, then remove obsolete behavior. Make MP's fork the durable source. Preserve report-first, backup-first, archive-only safety.

## Background

- OpenAI's July 9, 2026 Codex CLI 0.144.0 release moved Codex into the ChatGPT desktop app while preserving existing projects, settings, and workflows. The Codex docs now redirect to the ChatGPT Learn host, while the CLI and app-server remain supported surfaces. See the official [Codex changelog](https://developers.openai.com/codex/changelog), [ChatGPT Learn changelog](https://learn.chatgpt.com/docs/changelog), and [CLI reference redirect](https://developers.openai.com/codex/cli/reference).
- Read-only inspection on July 12 found `/Applications/ChatGPT.app` with bundle ID `com.openai.codex`, embedded `codex-cli 0.144.0-alpha.4`, and global `codex-cli 0.144.1`. The current version probe still hardcodes `/Applications/Codex.app/Contents/Resources/codex` at `scripts/keep_codex_fast.py:185`; process safety matching is similarly tied to old Codex names at `scripts/keep_codex_fast.py:137-167`.
- The maintenance premise remains current. The authoritative top-level `~/.codex/state_5.sqlite` is at SQLx migration v40 with the expected `threads` table, and `~/.codex/logs_2.sqlite` remains the live log store. The state DB is about 1.28 GB plus a 67 MB write-ahead log (WAL), logs are about 2.05 GB, and `sessions/` contains roughly 2,600 rollout JSON Lines (JSONL) files. The script still opens `state_5.sqlite` at `scripts/keep_codex_fast.py:1001-1004`, rotates `logs_2.sqlite*` at `scripts/keep_codex_fast.py:894-905`, and joins `threads.rollout_path` to `sessions/` at `scripts/keep_codex_fast.py:562-584`.
- The unified app introduced parallel state that the skill doesn't classify: `~/.codex/sqlite/` contains older v35 copies of the same SQLx stores plus a distinct `codex-dev.db` app-server catalog. Store authority is currently encoded by fixed top-level filenames rather than explicit discovery and migration-version checks.
- Runtime schema adaptation is already a strong seam worth preserving: `table_columns`, `active_unarchived_expr`, `thread_preview_column`, and `archive_thread_row` probe column variants at `scripts/keep_codex_fast.py:281-304` and `scripts/keep_codex_fast.py:661-680`. Hardcoded product contracts remain in malformed-task predicates at `scripts/keep_codex_fast.py:599-648`, process identity at `scripts/keep_codex_fast.py:137-167`, fixed database names at `scripts/keep_codex_fast.py:895` and `scripts/keep_codex_fast.py:1001`, and app-path/version detection at `scripts/keep_codex_fast.py:176-200`.
- All report/apply behavior converges in `run()` at `scripts/keep_codex_fast.py:953-1054`. `effective_apply`, `effective_backup`, and `maintenance_apply` at `scripts/keep_codex_fast.py:963-974` are the central fail-closed mutation gates. Tests load and monkeypatch the module through `tests/smoke_test.py:22-31`, then exercise schema variants and each mode through fixtures beginning at `tests/smoke_test.py:33` and `tests/smoke_test.py:89`.
- `/Users/mp/references/ai/keep-codex-fast` is the real Git checkout: `origin` is MP's GitHub fork and `upstream` is `vibeforge1111/keep-codex-fast`. Upstream `main` is dormant at `e74c449`; MP's malformed-task archive is committed as `3d43f73` on `archive-malformed-local-tasks`.
- `/Users/mp/.codex/skills/keep-codex-fast` is a deployed, non-Git copy. Both checkouts contain uncommitted version-probe, preview-column, and Desktop-routing work, while the deployed copy alone contains `--metadata-repair-only` and its test. Reconciliation must preserve this deployed-only behavior before the fork becomes the sole editable source.
- User decisions: use an MP-owned fork as canonical source, retain an upstream remote for optional future pulls, treat the installed skill as deployment output, hard-cut behavior contradicted by the current product, and retain only safeguards validated by current schema or behavior.

## Approach

### Current execution seam

The current script has one synchronous orchestration path in scripts/keep_codex_fast.py:953-1054:

1. resolve Codex home and backup destination;
2. probe running processes;
3. derive effective apply and backup modes;
4. back up fixed paths;
5. open a fixed state database;
6. run reports and optional mutations;
7. prune config, move worktrees, rotate logs, and report sizes.

The existing mutation gate treats a failed process probe like an empty result. This can permit mutation when scripts/keep_codex_fast.py:137-167 cannot prove that Codex is closed.

The modernized gate remains centralized in run():

```text
mutation requested
AND process enumeration succeeded
AND no discovered ChatGPT/Codex writer is running
AND exactly one supported live-state contract is authoritative
= mutation permitted
```

Report mode remains available for every contract status. Uncertainty always blocks backup of an assumed database and every mutation.

The state relationships remain:

- threads.rollout_path joins database rows to rollout JSONL under the sessions root;
- preview supersedes first_user_message when the supported contract declares it;
- archived or archived_at defines active state;
- has_user_event, cwd, and rollout_path feed malformed-task classification;
- archive operations move a rollout and update its thread row;
- manifests and restore helpers reverse those changes.

### Chosen design

Keep the portable single-script implementation and make a bounded internal refactor:

1. Reconcile every intentional fork, working-tree, and deployed-only change into MP’s Git fork before behavioral edits.
2. Capture a sanitized read-only contract snapshot from the unified app.
3. Define a capability-based supported contract and feature-specific requirements.
4. Discover app, process, state, log, and rollout roles before backup or mutation.
5. Pass the discovered contract through existing report and maintenance functions.
6. Preserve the centralized safety gates and make process/store uncertainty fail closed.
7. Remove obsolete behavior only after a bounded evidence gate; inconclusive evidence defaults to deletion.
8. Deploy only from the canonical fork and verify exact fork/installed parity.

A package split or plugin framework is out of scope. The script’s direct deployment model remains appropriate.

### Supported-contract policy

The current supported baseline is the July 2026 unified product:

- ChatGPT.app carries bundle ID com.openai.codex and an embedded Codex CLI.
- The authoritative state and log stores are top-level SQLx-managed databases under Codex home.
- Nested copies under ~/.codex/sqlite are legacy observations and never mutation targets.
- The state store has the threads role, required core columns, and rollout paths coherent with the sessions root.
- The app-server catalog is a distinct role and can never be selected as thread state.

A schema-only, read-only observation of the current catalog grounds the filename-independent app-server role. Discovery requires all five ordinary tables with these core affinities:

- `local_app_server_feature_enablement`: `feature_name` TEXT, `enabled` INTEGER, and `updated_at` INTEGER;
- `local_thread_catalog`: `host_id` TEXT, `thread_id` TEXT, `source_kind` TEXT, and `observation_sequence` INTEGER;
- `local_thread_catalog_hosts`: `host_id` TEXT and `host_kind` TEXT;
- `local_thread_catalog_metadata`: `id` INTEGER and `catalog_revision` INTEGER;
- `local_thread_catalog_sync_state`: `host_id` TEXT, `watermark_updated_at` REAL, `initial_build_complete` INTEGER, and `observation_sequence` INTEGER.

A partial signature or an incompatible affinity remains unknown and blocks assumed state authority.

Migration v40 is the observed baseline, not an exact permanent pin. A higher migration is eligible only when the database role, required tables and column types, and bounded coherence checks still match. Additive columns do not block maintenance. A lower migration, missing or changed required fields, multiple compatible top-level candidates, or inconsistent rollout roots makes the contract report-only. Each feature additionally declares the columns and files it needs; an unsupported feature is skipped explicitly without weakening the overall contract.

Discovery may inventory top-level SQLite/DB candidates and one nested sqlite directory, but it must:

- open databases read-only;
- treat WAL and SHM files as companions rather than candidates;
- classify by observed tables and migrations rather than filename alone;
- explain pseudonymously why each candidate was accepted or rejected;
- avoid creating directories, backups, checkpoints, or files in report mode.

### Process-safety boundary

Mutation is blocked when process enumeration finds any executable that is:

- inside a discovered ChatGPT.app or supported Codex.app bundle;
- the discovered embedded or global Codex executable;
- an app-server executable associated with those installations.

Unrelated processes that merely contain “codex” or “ChatGPT” in arguments don't match. If process enumeration fails or lacks permission, the tool blocks mutation. Wait-for-exit may run only after a successful probe identifies blockers; a probe error stops the operation.

The writer fingerprint includes canonical executable identities and every discovered CLI or bundle alias basename. An unresolved process row fails closed only when its complete basename equals one of those names. After backup, each independently mutating phase requires fresh store, runtime, and process evidence. One failed refresh permanently disables every later live-state and recovery-artifact write in that run.

This intentionally favors a clear operator rule: close ChatGPT/Codex before maintenance.

### Evidence-gate policy

An investigation gate closes from one or more of:

- sanitized read-only evidence from the current installation;
- maintained openai/codex source or official product documentation;
- official openai/codex issue reports, solely to establish behavioral ownership and continuity value, never mutation formats, lifecycle semantics, or inactivity heuristics;
- a controlled temporary-home fixture or replay that proves the behavior and safety boundary.

A gate that remains inconclusive is deleted under the hard-cutover policy. Deletion includes the flag, implementation, tests, SKILL.md guidance, and README copy as one isolated change. Because future upstream pulls remain plausible, feature deletions land after the reconciled baseline and as isolated commits.

Windows extended-path reporting, normalization, and Windows-only process matching are deleted now. The maintained target is MP’s current macOS installation, and no current Windows validation environment is in scope.

### Evidence-gate decisions (July 12, 2026)

Current reports in the official `openai/codex` issue tracker establish that `session_index.jsonl`, `.codex-global-state.json`, its top-level `pinned-thread-ids` field, project/workspace metadata, and Codex-managed `~/.codex/worktrees` remain active product state. Those reports describe current behavior. They aren't maintained source or a mutation-format and lifecycle contract. This evidence supports continuity backups and neutral inventory. It doesn't support synthetic index records, broken-task classification, configuration rewrites, or worktree inactivity judgments.

The remaining gates close as follows:

- **Session-index title writes: delete.** Current evidence confirms that the file remains relevant, but no maintained source, official documentation, or controlled replay proves that the skill's custom `{id, thread_name, updated_at}` append is a supported update operation. Retain `session_index.jsonl` in continuity backups.
- **Malformed-task reporting and archival: delete.** No post-unification source/log correlation validates the no-user-event plus root-or-temporary-cwd predicate as a product contract. Controlled fixtures also select a user-content rollout when `has_user_event` is null, miss `/private/tmp`, and fail open when pin JSON is malformed. Remove the report, archive mode, flags, tests, and user guidance together; neutral thread reporting remains available through validated state capabilities.
- **Configuration pruning: delete.** Project/workspace metadata remains current, but string-sliced `config.toml` rewrites have no proven parse, reload, concurrency, or ownership contract. Configuration pruning remains deleted in every case. Neutral configuration reporting follows the **Reporting ownership gate**.
- **Worktree reporting and movement: delete/adapt.** `~/.codex/worktrees` remains Codex-managed, but directory modification time isn't evidence of inactivity and no current lifecycle or restore contract validates movement. Worktree movement remains deleted in every case. Neutral worktree reporting follows the **Reporting ownership gate**.
- **Reporting ownership gate.** Neutral configuration reporting survives only when the discovered supported contract proves ownership of the exact configuration source. Neutral worktree reporting survives only when that contract proves ownership of the exact worktree root. If the applicable ownership can't be proven, the corresponding neutral report is removed by default. Configuration pruning and worktree movement are deleted in every case.
- **Pin protection: keep and fail closed.** A sanitized, exact-key read confirms that the current top-level pin source is a list named `pinned-thread-ids`. Immediately before mutation, session archival must re-read the pin source and stop when the file is missing, malformed, the field has the wrong type, or the pin source changed after selection.
- **Backup inventory: retain continuity data, omit derived state.** Back up the contract-selected state database, `.codex-global-state.json`, `config.toml`, `history.jsonl`, `session_index.jsonl`, and user-authored `memories`, `skills`, `rules`, `plugins`, and `automations`. Continue excluding credentials. Omit derived or machine-identity entries (`installation_id`, `models_cache.json`, and `version.json`) because no recovery need justifies copying them.

### Canonical-source reconciliation

Before modernization:

1. Record fork HEAD, remotes, branch, dirty files, and deployed-copy hashes.
2. Classify each difference as committed fork behavior, intentional working-tree behavior, deployed-only behavior, deployment-only material, or obsolete conflict.
3. Preserve version reporting, preview-column selection, routing triage, Malformed-task reporting and archival, and the deployed-only metadata-repair-only mode in the fork.
4. Resolve overlapping edits by behavior and tests rather than preferring one file wholesale.
5. Run the combined pre-modernization suite and record a clean baseline commit.
6. Stop editing the installed skill independently.

The reconciliation baseline is the code rollback point and separates accidental feature loss from intentional modernization.

### Mutation and recovery lifecycle

Backup creation must succeed before the first mutation. Archive batches preflight sources, destinations, and manifest creation. Per-item manifest state is durable before its corresponding database update. A move, database update, commit, or manifest failure stops that batch and all later mutations, preserves completed records, and directs restoration.

Keyboard interruption while waiting or before mutation exits without changes. Interruption after a completed move preserves backup and manifest state and stops further work. WAL checkpoint and optimize run only after a successful commit against the authoritative state store.

Restore helpers record the source contract identity and refuse an incompatible target instead of attempting legacy fallback.

### Reporting contract

Keep line-oriented stdout and default pseudonymity. Report mode adds a small stable contract-status family covering:

- supported, missing, unknown, ambiguous, process-probe-failed, and rollout-inconsistent states;
- selected state/log roles and migration information;
- legacy candidate counts;
- the reason mutation was blocked.

Exact key names and ordering remain implementation decisions, then become test assertions once chosen. Raw paths, IDs, titles, and process details remain available only through details mode.

## Feature dispositions

All unlisted safety invariants retain current behavior. Credentials stay excluded, report mode never writes, details disclosure is opt-in, and process reporting never kills. Backups stay private, and important sessions require handoffs before archival.

| Feature group | Disposition | Final contract or decision gate |
| --- | --- | --- |
| Default report and details modes | Keep/adapt | Remain write-free and pseudonymous by default; add contract status and legacy-store classification. |
| Backup-only and backup destination | Adapt | Back up only a proven authoritative database plus confirmed non-credential continuity files. Skip ambiguous database backup and report why. |
| Backup inventory | Keep/adapt | Back up the contract-selected state database, current non-credential continuity files, and user-authored extensions. Omit machine identity and derived cache/version files. |
| Global and explicit CLI version reports | Keep | Continue PATH and operator-override detection. |
| Desktop bundle version report | Replace | Discover ChatGPT/Codex bundles and embedded executables; remove the fixed Codex.app path. |
| Running-app block and wait-for-exit | Replace | Use the process boundary above. Probe failure blocks mutation; waiting requires a successful probe. |
| Fixed state_5.sqlite authority | Replace | Select by top-level role, capability signature, migration baseline, and rollout coherence. |
| Nested ~/.codex/sqlite stores and codex-dev.db | Adapt/forbid | Inventory and label them; never mutate them as thread state under the current contract. |
| Fixed logs_2.sqlite family | Replace | Identify the authoritative log role and companions before reporting or rotation. |
| Schema-probing helpers | Adapt | Preserve them inside the supported-contract adapter and feature requirement checks. |
| Windows extended paths and Windows-only processes | Delete | Remove reporting, normalization, tests, and docs because the maintained target is current macOS. |
| Thread metadata-bloat report | Keep | Preserve totals, limits, maxima, preview source, and pseudonymous candidates. |
| Preview-column selection | Adapt | Use the field declared by the supported contract; never mutate an unsupported schema variant. |
| Metadata repair, manifest, and restore | Keep/adapt | Remain explicit, backup-first, transcript-preserving, contract-recorded, and schema-refusing on restore mismatch. |
| Session-index title writes | Delete | Remove the custom writes. `session_index.jsonl` remains backup-only continuity data because current evidence doesn't prove the write schema or update semantics. |
| Metadata-repair-only mode | Adapt | Preserve the deployed-only capability; require apply plus metadata repair and suppress every unrelated maintenance path. |
| Old-session reporting and archival | Keep/adapt | Use the authoritative state and validated sessions root; preserve age policy, handoffs, pins, manifests, and restore. |
| Pin protection | Keep/adapt | Retained session archival follows the **Pin protection** rule. |
| Malformed-task reporting and archival | Delete | Post-unification evidence doesn't validate the synthetic-failure predicate. Remove reporting and archival atomically. |
| Root/temp cwd predicates | Delete | Remove these unsupported malformed-task signals with the feature. |
| Configuration pruning | Adapt/delete | Configuration pruning remains deleted; neutral configuration reporting follows the **Reporting ownership gate**. |
| Worktree reporting and movement | Adapt/delete | Worktree movement remains deleted; neutral inventory and size reporting follows the **Reporting ownership gate**. |
| Log-size reporting and rotation | Keep/adapt | Report the authoritative family including companions; rotate only when the app is closed and authority is proven. |
| Aggregate directory sizes | Adapt | Separate active, archived, legacy, and unknown roots rather than combining them. |
| Top Node/dev process report | Keep | Diagnostic only; report unusually large actionable processes and never kill. |
| Desktop routing-failure guidance | Adapt | Use ChatGPT/Codex names and discovered versions while preserving that live routing regressions are not cleanup targets. |
| SQLite integrity and archive-flag triage | Keep | Remain read-only diagnostic guidance. |
| Configuration pruning path rewrite | Delete | Remove the rewrite with configuration pruning; no safe parse, reload, concurrency, or ownership contract supports replacement. |
| Archive/restore manifests | Adapt | Add contract identity, operation kind, and per-item completion state. |
| WAL checkpoint and optimize | Adapt | Run only after successful mutation and commit on the authoritative state. |
| Broad exception swallowing in safety probes | Delete | Replace with explicit success/error results so uncertainty blocks mutation. |
| Standalone Codex.app as sole identity | Delete | Unified bundle discovery replaces it. |
| Recurring report reminder and handoff workflow | Keep | Remain report-only automation and the human continuity gate. |

## Work items

### Work item 1: Establish the canonical baseline

**Goal:** Merge every intentional fork, working-tree, and deployed-only behavior into MP’s Git checkout before changing behavior.

**Done when:**

- every differing file has a recorded disposition;
- version probing, preview selection, routing triage, Malformed-task reporting and archival, and metadata-repair-only exist in the fork;
- the deployed-only test passes from the fork;
- the full pre-modernization suite passes without reading the installed copy;
- a clean baseline commit and deployed-copy hash inventory are recorded.

**Key files:** scripts/keep_codex_fast.py, tests/smoke_test.py, SKILL.md, README.md, this plan.

**Dependencies:** None.

**Size:** Medium.

### Work item 2: Publish the supported-contract specification and close immediate gates

**Goal:** Convert the read-only evidence into the explicit capability, version-tolerance, process, and feature policies that implementation consumes.

**Done when:**

- the plan records the state-role signature, v40 baseline with additive-version policy, required core fields, rollout coherence rule, legacy-store policy, and process-blocking boundary;
- a sanitized snapshot inventories current bundles, executables, stores, migrations, tables, and aggregate relationships without private values;
- source/doc evidence closes the backup inventory, pin source, session-index, config, and worktree gates where possible;
- Windows behavior is recorded as deleted;
- unresolved gates name their later fixture/replay method and default-to-delete outcome.

**Key files:** this plan; temporary private snapshot outside Git.

**Dependencies:** Work item 1.

**Size:** Medium.

### Work item 3: Add read-only contract discovery and fail-closed policy

**Goal:** Replace fixed database authority with explicit discovery while keeping degraded report mode useful.

**Done when:**

- discovery classifies state, logs, app-server catalog, legacy, and unknown candidates read-only;
- exactly one compatible top-level state candidate is required for mutation;
- additive future migrations pass only when required signatures still match;
- unknown, ambiguous, lower-version, missing-field, and rollout-inconsistent fixtures remain write-free;
- run() derives mutation permission once and passes the contract downstream;
- no state-dependent function constructs its own fixed database path.

**Key files:** scripts/keep_codex_fast.py and focused tests under tests/.

**Dependencies:** Work item 2.

**Size:** Large.

### Work item 4: Modernize app, process, CLI, and log detection

**Goal:** Detect the unified runtime without false negatives or broad substring matches.

**Done when:**

- ChatGPT/Codex bundles and embedded/global executables are discovered independently;
- exact discovered writers block apply;
- process-query failure blocks mutation;
- unrelated processes containing product words do not match;
- wait-for-exit stops on probe failure and handles interruption without writes;
- log reporting and rotation use the proven log family.

**Key files:** scripts/keep_codex_fast.py and focused tests under tests/.

**Dependencies:** Work item 3.

**Size:** Medium.

### Work item 5: Route retained features and apply recorded dispositions

**Goal:** Make every retained report, backup, mutation, and restore path consume the supported contract, then apply the recorded feature dispositions atomically.

**Done when:**

- backup, metadata, sessions, retained configuration and worktree reporting, logs, manifests, checkpoints, and restore use the contract-selected resources;
- each feature declares and tests its required capabilities;
- **Session-index title writes** and **Malformed-task reporting and archival** are removed across flags, implementation, tests, SKILL.md, and README in isolated changes;
- the recorded backup inventory is applied;
- retained session archival and controlled fixtures satisfy the **Pin protection** rule;
- configuration pruning and worktree movement are deleted, and neutral configuration and worktree reporting follows the **Reporting ownership gate**;
- controlled fixtures verify the recorded dispositions and their safety boundaries;
- paths outside the validated sessions root are never moved.

**Key files:** scripts/keep_codex_fast.py, tests/, SKILL.md, README.md.

**Dependencies:** Work items 2 through 4.

**Size:** Large.

### Work item 6: Finalize isolated metadata repair

**Goal:** Preserve metadata-repair-only as an explicit operation that cannot trigger unrelated maintenance.

**Done when:**

- argument parsing rejects disallowed flag combinations;
- the mode performs discovery, safety reporting, backup, metadata reporting, repair, and post-verification only;
- sessions, malformed tasks, paths, config, worktrees, and logs remain unchanged;
- unknown contract, ambiguous authority, process probe failure, or running app blocks repair;
- supported repair and restore round trips pass.

**Key files:** scripts/keep_codex_fast.py and tests/.

**Dependencies:** Work item 5.

**Size:** Medium.

### Work item 7: Prove recovery, privacy, and behavioral boundaries

**Goal:** Verify safety under schema drift, partial failures, and every user-visible mode without building a separate golden-test subsystem.

**Done when:**

- temporary-home fixtures cover supported, additive-newer, legacy-only, ambiguous, missing-field, app-server-catalog, corrupt, and rollout-escape stores;
- injected process, backup, manifest, move, update, and commit failures stop at the first unsafe boundary;
- normalized output snapshots cover report, backup-only, apply, metadata-only, degraded contract, running app, and probe failure;
- default snapshots contain no raw IDs, titles, or paths, while details mode discloses only on request;
- before/after filesystem and database assertions prove that each mode changes only its permitted state;
- interruption tests preserve recoverable manifest state.

**Key files:** tests/ and scripts/keep_codex_fast.py.

**Dependencies:** Work items 3 through 6.

**Size:** Medium.

### Work item 8: Align documentation and CI

**Goal:** Make the skill, README, plan, and required checks describe the final unified contract without duplication.

**Done when:**

- SKILL.md uses ChatGPT/Codex terminology and accurate modes, safety gates, and routing triage;
- README points installation to MP’s fork and describes the installed directory as deployment output;
- rejected features disappear from both docs;
- the plan records final evidence and dispositions;
- CI executes every focused test entry point;
- project checks and prose review pass.

**Key files:** SKILL.md, README.md, this plan, and the existing CI workflow if needed.

**Dependencies:** Work items 2 and 5 through 7.

**Size:** Medium.

### Work item 9: Deploy from the fork and prove parity

**Goal:** Replace the independently edited installed copy with verified fork output.

**Done when:**

- all project checks pass in the fork;
- the user-level skill deployment workflow installs from the fork;
- deployable-file hashes show no unexplained fork/installed drift;
- a report-only run from each location produces the same sanitized output;
- private snapshots, backups, and temporary verification artifacts are absent from Git and deployment.

**Outcome:** Completed on 2026-07-14. Canonical-source deployment, installed-path parity, sanitized report parity, and private-artifact checks passed. See [WI-05 in the progress ledger](chatgpt-codex-unification-progress-ledger.md#wi-05-documentation-ci-and-deployment-parity) for implementation and verification evidence.

**Key files:** fork deployable files and /Users/mp/.codex/skills/keep-codex-fast as deployment output.

**Dependencies:** Work items 1 through 8.

**Size:** Small.

## Verification strategy

### 1. Live contract snapshot

Use a purpose-built read-only snapshot against the actual unified installation. Record bundle IDs, embedded/global versions, resolved process executables, database roles, SQLx migrations, table/column signatures, WAL presence, aggregate thread counts, rollout coherence, and log families without private values.

Capture hashes or page counts, mtimes, and directory listings before and after. Success requires identical state and agreement between the snapshot and the implementation’s selected authority.

### 2. Schema-drift and fault fixtures

Create temporary homes for:

- the supported baseline and an additive future migration;
- missing required fields, legacy-only state, stale nested copies, and two plausible top-level stores;
- an app-server catalog, corrupt database, and rollout escape;
- process-query, backup, manifest, move, update, and commit failures.

Success requires zero mutation under unsupported or ambiguous contracts and usable restoration evidence after partial failures.

### 3. Normalized report/apply comparisons

Capture normalized stdout and before/after state for report, backup-only, normal apply, metadata-only repair, any retained optional archive, unknown contract, ambiguous store, running app, and process-probe failure.

Normalize only nondeterministic timestamps, temporary roots, and path separators. Success requires pseudonymous default output and exactly the allowed changes for the selected mode.

### 4. Independent app/process/version cross-check

Compare the script’s discovery with direct OS bundle metadata and resolved executable versions. Use a synthetic process table for ChatGPT/Codex writers, global CLI, app-server, unrelated keyword matches, generic helpers, and enumeration failure.

Success requires agreement on installation/version facts, blocking of discovered writers, rejection of unrelated matches, and fail-closed uncertainty.

## Risks and migration

- **False state authority:** capability signatures, top-level role policy, rollout coherence, and ambiguity refusal prevent selection by filename or mtime alone.
- **Future migration drift:** additive migrations remain usable only while required signatures match; removals or type changes degrade to report-only.
- **False process negative:** exact discovered executables and explicit probe success are required before mutation.
- **Partial archive divergence:** preflight, durable per-item manifests, immediate stop, and fault tests preserve recovery.
- **Loss of deployed-only behavior:** reconciliation and a baseline commit precede every product change.
- **Upstream merge friction:** keep upstream pullable and land evidence-driven deletions as isolated changes after the baseline.
- **Documentation drift:** flags, tests, SKILL.md, and README change atomically for each retained or removed feature.
- **Rollback:** code rolls back to the reconciled baseline; state rolls back through private backups and contract-aware restore helpers.

## Open questions

No user decisions or evidence gates remain open. The July 12 dispositions and controlled **Pin protection** fixtures are implemented. Documentation, CI, deployment, and parity verification are complete. Lifecycle status is recorded in the [WI-05 progress ledger](chatgpt-codex-unification-progress-ledger.md#wi-05-documentation-ci-and-deployment-parity).

## References

- `SKILL.md:29-37`: current mode model
- `SKILL.md:82-183`: apply behavior, metadata repair, malformed tasks, and routing triage
- `scripts/keep_codex_fast.py:137-200`: process and version detection
- `scripts/keep_codex_fast.py:281-304`: schema-probing helpers
- `scripts/keep_codex_fast.py:953-1054`: orchestration and mutation gates
- `tests/smoke_test.py:22-115`: test harness and schema fixtures
- [Codex changelog](https://developers.openai.com/codex/changelog)
- [ChatGPT Learn changelog](https://learn.chatgpt.com/docs/changelog)
- [Codex CLI reference](https://developers.openai.com/codex/cli/reference)
- [Codex configuration reference](https://developers.openai.com/codex/config-reference)
- [OpenAI Codex releases](https://github.com/openai/codex/releases)
- [OpenAI Codex log migrations](https://github.com/openai/codex/tree/main/codex-rs/state/logs_migrations)
- [OpenAI Codex log runtime](https://github.com/openai/codex/blob/main/codex-rs/state/src/runtime/logs.rs)
- [Session-index regeneration report](https://github.com/openai/codex/issues/28068)
- [Pinned-thread synchronization report](https://github.com/openai/codex/issues/25204)
- [Global-state project and history recovery report](https://github.com/openai/codex/issues/19615)
- [Codex-managed worktree report](https://github.com/openai/codex/issues/10599)
