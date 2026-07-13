---
name: "keep-codex-fast"
description: "Use when ChatGPT/Codex feels slow or bloated, when local sessions or logs have grown over time, or when a user wants safe maintenance for ChatGPT/Codex Desktop and CLI state. Provides privacy-safe reporting by default and backup-first archival or log rotation only on request."
metadata:
  short-description: "Safe Codex local-state maintenance"
---

# Keep Codex Fast

Use this skill to inspect and safely maintain local Codex state. The goal is to reduce local drag without surprising the user or losing continuity.

Primary principle: preserve continuity before applying changes. For active repo chats the user may continue, recommend a comprehensive handoff document and reactivation prompt before archiving anything.

## Safety Rules

- Inspect before mutating.
- The first run must be report-only. Report mode must not write files, create backups, move folders, or change local Codex state.
- Back up before applying changes. Use `--backup-only` when the user wants backups without moving or changing local state.
- Archive or move files instead of deleting them. Do not permanently delete user chats, logs, memories, skills, plugins, or automations.
- Write manifests and restore scripts when sessions are moved.
- Discover the supported state and log contracts before backup, then revalidate authority before mutation phases. Missing, ambiguous, or incompatible state authority keeps the run report-only. Uncertain log authority disables only log rotation; later authority drift latches mutation off.
- If a discovered ChatGPT/Codex writer is running, or the process probe is uncertain, default to report-only. Apply changes only after the app is closed or when the user explicitly accepts waiting for it to exit.
- Reject non-empty backup destinations and destinations inside Codex home. A backup failure stops the run before mutation.
- Treat `.codex-global-state.json` and its top-level `pinned-thread-ids` list as the pin authority. Missing, unreadable, malformed, wrong-type, or changed pin evidence blocks session archival; a change during archival stops the batch.
- After backup, contract, runtime, or process drift, a batch-stopping pin change, or a mutation-boundary failure latches later mutation off for the rest of the run. The latch never re-enables mutation.
- Never modify or copy credential files unless the user explicitly asks for that. Back up only the contract-selected state database; `.codex-global-state.json`, `config.toml`, `history.jsonl`, and `session_index.jsonl`; and user-authored `memories`, `skills`, `rules`, `plugins`, and `automations` directories.
- Treat backup folders as private local artifacts because they can contain Codex metadata. Do not ask users to publish or share backups unless they have reviewed them first.
- Do not print raw thread IDs, chat titles, local paths, or process paths unless the user asks for details or runs `--details`.
- Before archiving any active repo chat the user may want to continue, recommend a comprehensive handoff document and reactivation prompt, and require confirmation that the handoff exists or is unnecessary.

## Mental Model

The supported modes are:

- Report: the default; reports contract, runtime, process, session, metadata, log, and size evidence without writes.
- Details: `--details` adds raw IDs, titles, and paths to the requested mode's output. It doesn't grant mutation permission.
- Backup-only: `--backup-only` creates the continuity backup without state mutation.
- Apply: `--apply` creates the backup before archiving eligible old sessions or rotating eligible logs. Normal apply reports metadata-bloat candidates without repairing them; `--repair-thread-metadata-bloat` explicitly adds that repair.
- Metadata-repair-only: `--apply --repair-thread-metadata-bloat --metadata-repair-only` backs up and repairs only oversized thread titles and the contract-selected preview column, then writes the repair manifest and restore helper. It doesn't archive sessions or rotate logs.

When new ChatGPT/Codex Desktop chats stay on thinking, classify the routing log pattern before applying maintenance. Live routing failures aren't cleanup targets.

## Default Workflow

1. Reassure the user: the first run is read-only, privacy-safe, and the skill archives instead of deleting when changes are later applied.
2. Run the bundled script in report mode:

```bash
python scripts/keep_codex_fast.py
```

3. Summarize:
   - active session size
   - archived session size
   - largest active sessions
   - thread metadata bloat: active title/preview character totals, the SQLite preview source column, and length/limit counts
   - log size
   - top Node/dev processes
4. Before applying changes, recommend that the user create handoffs for all active repo chats they may continue. Explain that handoffs let them archive heavy chats and resume from docs in fresh threads.
5. Identify large/old active repo chats that may still matter. For each one the user wants to continue, create or update:
   - a repo-local handoff doc
   - a reactivation prompt that can start a fresh chat without losing the thread
6. If the user wants to apply the recommended maintenance, ask them to close Codex or use `--wait-for-codex-exit`, then run:

```bash
python scripts/keep_codex_fast.py --apply --archive-older-than-days 10
```

7. Verify after applying:

```bash
python scripts/keep_codex_fast.py
```

8. Ask whether the user wants a recurring report-only reminder:
   - weekly for heavy Codex use across many repos/terminals
   - biweekly for lighter use
   - no reminder if they prefer manual maintenance

If the user wants automation and the Codex app automation tool is available, create only a recurring report/reminder automation. Do not recommend recurring mutating maintenance, because automation cannot know whether the user created handoffs. The prompt must say not to pass `--apply`, not to archive, move, rotate, delete, or mutate local state, and to remind the user that manual apply should happen only after handoffs are confirmed and ChatGPT/Codex is closed.

## What Apply Does

- Backs up the continuity inventory to `~/Documents/Codex/codex-backups/keep-codex-fast-*` after validating the state contract and destination.
- Archives eligible old non-pinned sessions to `~/.codex/archived_sessions/` with a durable manifest and contract-bound restore helper. Pin uncertainty blocks archival, and pin changes stop the batch.
- Rotates the contract-selected log family into `~/.codex/archived_logs/` only when above the threshold.
- Reports heavy Node processes without killing them.
- Reports pathological active thread titles and preview metadata through the affinity-qualified preview capability declared by the supported contract. It only repairs metadata when the user explicitly opts in with `--repair-thread-metadata-bloat`.

Report mode does none of those mutations. It only prints counts and pseudonymous candidates. Use `--details` when raw IDs, titles, or paths are needed for diagnosis.

## Recommended Policy

- Keep only the last 7-10 days of non-pinned chats active.
- Use handoff docs for important old threads.
- Start fresh threads from handoff docs instead of repeatedly resuming giant chats.
- Run weekly maintenance if Codex is used daily across many repos/terminals.
- Offer weekly or biweekly report-only reminders after the first successful apply; do not assume the user wants recurring maintenance.
- When in doubt, leave a chat active or ask the user. Never archive a chat that is pinned, current, or explicitly marked as still needed without a handoff.
- Treat title/preview repair as metadata repair only. The full rollout transcript remains in the session JSONL; bounded SQLite fields are for list/navigation display.

## Thread Metadata Bloat

ChatGPT/Codex Desktop can become slow when `threads.title` or the schema-selected preview column stores a full prompt/history-sized value instead of a display title or preview. This affects the thread list/navigation path before the UI renders anything.

The script reports active thread count, total title/preview characters, maximum title/preview length, active titles over the configured title limit, and active previews over the configured preview limit and over 10k characters.

Normal apply mode reports metadata-bloat candidates but does not repair them. If the user explicitly opts in, after backups and only when Codex is not running, run:

```bash
python scripts/keep_codex_fast.py --apply --repair-thread-metadata-bloat
```

That bounds active `threads.title` and the schema-selected preview column (`threads.preview`, or `threads.first_user_message` on legacy schemas). Defaults are 120 characters for titles and 240 characters for previews.

The targeted repair manifest stores the old full title/preview values so the change can be reversed. Treat `thread-metadata-repairs.jsonl`, `restore-thread-metadata.py`, and the whole backup folder as private local artifacts.

This is a local maintenance workaround for metadata bloat. It does not solve app renderer hydration of very large rollout histories; that needs upstream staged/paged thread loading.

## ChatGPT/Codex Desktop Routing Failures

When fresh ChatGPT/Codex Desktop chats stay on thinking, inspect recent Desktop logs before applying cleanup. If the logs show this sequence, treat it as a live Desktop/app-server routing failure:

- `thread/start` succeeds and `Conversation created` logs one conversation ID.
- `turn/start` succeeds for that same visible conversation ID.
- `IAB_LIFECYCLE reassigned browser use route` moves from the visible conversation to a `client-new-thread:*` route.
- `Received turn/started for unknown conversation` appears for different conversation IDs that don't exist in the contract-selected thread store.
- The visible row has a normal working directory (`cwd`), while the unknown IDs are absent from `threads`.

For this pattern, don't archive active chats or repair title/preview metadata. Verify `PRAGMA integrity_check` against the contract-selected state database and check for archive-flag mismatches. If those checks are clean, restore any ineffective profile experiments and report the issue as an upstream ChatGPT/Codex Desktop routing regression with the exact log evidence.

Before deeper isolation, compare the global `codex --version` against the Codex CLI version embedded in the current ChatGPT/Codex Desktop app. If the global CLI is behind the Desktop build, update `@openai/codex` first and retest Desktop. A stale global CLI can reproduce the same unknown-conversation routing pattern even when the local SQLite state and Desktop profile are healthy.

Useful reversible isolation checks are: restart ChatGPT/Codex Desktop, reboot, and reset Electron app-support state by moving it to a timestamped backup. If the unknown-conversation pattern survives those checks, local maintenance is no longer the right layer.

## Handoff Doc + Reactivation Prompt

For important active repo chats, create a handoff before archiving. Prefer a repo-local path such as `docs/codex-handoffs/YYYY-MM-DD-topic.md` or a user-approved docs location.

Use `references/handoff-template.md` when the user wants a concrete template.

A handoff document converts an old chat into durable project memory. It should let a fresh Codex thread continue after reading the repo and the handoff, without needing the original chat history.

Offer this prompt for each active repo chat the user may want to continue:

```text
Create a comprehensive handoff document for this repo/session before I archive Codex history.

Include:
- repo/path and branch
- current goal
- what we already completed
- files touched or investigated
- commands/tests already run
- known errors, warnings, or failing checks
- open decisions
- constraints, user preferences, and do-not-touch areas
- the next 3-7 concrete steps

Also include a reactivation prompt I can paste into a fresh Codex chat so it can continue from this handoff without relying on the old chat context.

Save the handoff in a sensible repo-local place like docs/codex-handoffs/YYYY-MM-DD-topic.md unless this repo already has a better handoff location.
```

The handoff should capture:

- repo/path and branch
- current goal
- what was already done
- key files touched or investigated
- commands/tests already run
- known failures or warnings
- open decisions
- next 3-7 concrete steps
- any constraints, user preferences, or "do not touch" areas

Add a reactivation prompt at the top or bottom:

```text
We are continuing from this handoff. Read this document first, inspect the current repo state, verify what still applies, and continue from the next steps without assuming the old chat context is available.
```

## Automation Reminder Prompt

Offer this after the first report/apply/verify cycle:

```text
Use $keep-codex-fast to create a recurring Codex maintenance reminder.

Schedule it weekly if I use Codex heavily, or biweekly if that seems safer.

The reminder should:
- run the keep-codex-fast report first
- never pass --apply or run mutating maintenance automatically
- never archive, move, rotate, delete, or mutate local Codex state
- remind me to create comprehensive handoff docs and reactivation prompts for active repo chats before any manual apply
- summarize active session size, archived session size, old session candidates, log size, and top Node/dev processes
- report heavy Node/dev processes without killing them
- tell me that manual apply should only happen after I confirm handoffs exist or are not needed and Codex is closed
```

## Anti-Patterns

Avoid these behaviors:

- deleting sessions, logs, memories, plugins, or skills permanently
- applying changes while Codex is actively writing the DB
- archiving important repo chats before creating handoff docs
- treating active history size as "bad" without checking whether the user needs continuity
- treating preview metadata repair as deletion of the actual rollout transcript
- killing Node/dev processes automatically
- promising speed gains as universal fact; frame improvements as local-state maintenance results
- making users feel like they did something wrong by using Codex heavily

## User-Facing Caution

Tell users this does not permanently delete chats or logs. It moves them into archive folders and writes restore helpers.

Also tell users that thread title/preview bloat repair is not part of normal apply. Normal use only reports title/preview bloat. Recommend `--repair-thread-metadata-bloat` only as an optional extra when the report shows large metadata payloads and the user understands that SQLite display metadata will be shortened while the real transcript remains in rollout JSONL.

Also tell users backup folders can contain private local Codex metadata, including old thread titles and first-message previews. They should keep backups local and avoid publishing or sharing them unless they have reviewed what is inside.
