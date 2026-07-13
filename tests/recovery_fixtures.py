"""Fixture builders for generated restore-contract tests."""

from __future__ import annotations

import argparse
import json
import os
import sqlite3
import time
from dataclasses import dataclass
from pathlib import Path


OPAQUE_CWD_CANARY = r"\\?\C:\DefinitelyMissingKeepCodexFast"


@dataclass
class GeneratedRestoreFixture:
    state_db: Path
    manifest: Path
    restore: Path
    records: list[dict[str, object]]
    sessions_root: Path


def create_sqlx_migration_table(conn: sqlite3.Connection, version: int = 40) -> None:
    conn.execute(
        """
        create table _sqlx_migrations (
            version bigint primary key,
            description text not null,
            installed_on timestamp not null default current_timestamp,
            success boolean not null,
            checksum blob not null,
            execution_time bigint not null
        )
        """
    )
    conn.execute(
        """
        insert into _sqlx_migrations
            (version, description, success, checksum, execution_time)
        values (?, 'smoke fixture', 1, x'00', 1)
        """,
        (version,),
    )


def create_official_log_store(path: Path) -> None:
    conn = sqlite3.connect(path)
    create_sqlx_migration_table(conn, version=2)
    conn.execute(
        """
        create table logs (
            id integer primary key,
            ts integer not null,
            ts_nanos integer not null,
            level text not null,
            target text not null,
            feedback_log_body text not null,
            module_path text,
            file text,
            line integer,
            thread_id text,
            process_uuid text not null,
            estimated_bytes integer not null
        )
        """
    )
    conn.execute(
        """
        insert into logs
            (ts, ts_nanos, level, target, feedback_log_body, process_uuid, estimated_bytes)
        values (1, 1, 'INFO', 'fixture', 'fixture log', 'fixture-process', 11)
        """
    )
    conn.commit()
    conn.close()


def make_fake_home(root: Path) -> dict[str, Path]:
    codex_home = root / ".codex"
    sessions = codex_home / "sessions" / "2026" / "01" / "01"
    sessions.mkdir(parents=True)
    rollout = sessions / "rollout-2026-01-01T00-00-00-aaaaaaaa-aaaa-aaaa-aaaa-aaaaaaaaaaaa.jsonl"
    rollout.write_text('{"type":"test"}\n', encoding="utf-8")
    old_time = time.time() - 30 * 86400
    os.utime(rollout, (old_time, old_time))

    (codex_home / ".codex-global-state.json").write_text('{"pinned-thread-ids":[]}', encoding="utf-8")
    (codex_home / "config.toml").write_text(
        '[projects."/fixture/project"]\ntrust_level = "trusted"\n',
        encoding="utf-8",
    )

    worktree = codex_home / "worktrees" / "fixture-worktree"
    worktree.mkdir(parents=True)
    (worktree / "file.txt").write_text("x", encoding="utf-8")
    os.utime(worktree, (old_time, old_time))

    log_file = codex_home / "logs_2.sqlite"
    create_official_log_store(log_file)

    state_db = codex_home / "state_5.sqlite"
    conn = sqlite3.connect(state_db)
    create_sqlx_migration_table(conn)
    conn.execute(
        "create table threads (id text primary key, title text, first_user_message text, preview text, rollout_path text, cwd text, updated_at integer, archived_at integer, archived integer)"
    )
    long_title = "Title " + ("x" * 300)
    long_preview = "Preview " + ("y" * 600)
    conn.execute(
        "insert into threads values (?,?,?,?,?,?,?,?,?)",
        (
            "aaaaaaaa-aaaa-aaaa-aaaa-aaaaaaaaaaaa",
            long_title,
            long_preview,
            long_preview,
            str(rollout),
            OPAQUE_CWD_CANARY,
            int(old_time),
            None,
            0,
        ),
    )
    conn.commit()
    conn.close()

    return {
        "codex_home": codex_home,
        "rollout": rollout,
        "worktree": worktree,
        "log_file": log_file,
        "state_db": state_db,
    }


def make_distinct_preview_home(root: Path) -> dict[str, Path]:
    """Fake home where threads.preview and threads.first_user_message hold different
    oversized text, so restore round-trips and schema-drift refusals can prove the two
    columns are never conflated."""
    paths = make_fake_home(root)
    conn = sqlite3.connect(paths["state_db"])
    conn.execute(
        "update threads set first_user_message=?, preview=? where id=?",
        (
            "first-user-message " + ("f" * 600),
            "preview-column " + ("p" * 600),
            "aaaaaaaa-aaaa-aaaa-aaaa-aaaaaaaaaaaa",
        ),
    )
    conn.commit()
    conn.close()
    return paths


def fixture_store_contract(module, state_db: Path):
    contract = module.discover_store_contract(state_db.parent)
    assert contract.supported
    assert contract.state is not None and contract.state.path == state_db
    return contract


def build_manifest_record_envelope(state_db: Path, operation_kind: str) -> dict[str, object]:
    identity = state_db.resolve().stat()
    conn = sqlite3.connect(state_db)
    migration_version = conn.execute(
        "select max(version) from _sqlx_migrations where success=1"
    ).fetchone()[0]
    tables = sorted(
        row[0]
        for row in conn.execute(
            "select name from sqlite_master "
            "where type='table' and name not like 'sqlite_%'"
        ).fetchall()
    )
    column_rows = conn.execute('pragma table_info("threads")').fetchall()
    conn.close()
    column_types = {row[1]: (row[2] or "").upper() for row in column_rows}
    capabilities = ["threads"]
    capabilities.extend(
        f"archive:{name}"
        for name in ("archived", "archived_at")
        if "INT" in column_types.get(name, "")
    )
    preview_column = next(
        (
            name
            for name in ("preview", "first_user_message")
            if "TEXT" in column_types.get(name, "")
        ),
        None,
    )
    if preview_column is not None:
        capabilities.append(f"preview:{preview_column}")
    capabilities.append("rollout-contained")
    sessions_root = state_db.parent / "sessions"
    return {
        "operation_kind": operation_kind,
        "completion_state": "completed",
        "source_contract": {
            "canonical_path": str(state_db.resolve()),
            "device": identity.st_dev,
            "inode": identity.st_ino,
            "migration_version": migration_version,
            "tables": tables,
            "capabilities": capabilities,
            "sessions_root": str(sessions_root.resolve()),
        },
    }


def make_generated_restore_fixture(
    module,
    root: Path,
    operation_kind: str,
    *,
    item_count: int = 1,
) -> GeneratedRestoreFixture:
    state_db = root / "state.sqlite"
    sessions_root = root / "sessions"
    sessions_root.mkdir()
    conn = sqlite3.connect(state_db)
    create_sqlx_migration_table(conn)
    conn.execute(
        "create table threads ("
        "id text primary key, title text, preview text, rollout_path text, "
        "updated_at integer, archived integer, archived_at integer)"
    )
    records = []
    for index in range(item_count):
        thread_id = f"{index + 1:08d}-0000-0000-0000-000000000000"
        original = sessions_root / f"rollout-{index}.jsonl"
        if operation_kind == "session_archive":
            archived = (
                root / "archived_sessions" / "fixture-batch" / f"rollout-{index}.jsonl"
            )
            archived.parent.mkdir(parents=True, exist_ok=True)
            payload = f"session-{index}".encode()
            archived.write_bytes(payload)
            conn.execute(
                "insert into threads values (?,?,?,?,?,?,?)",
                (thread_id, "title", "preview", str(archived), 1, 1, 123),
            )
            records.append(
                {
                    "thread_id": thread_id,
                    "from": str(original),
                    "to": str(archived),
                    "bytes": len(payload),
                    "old_archived": 0,
                    "new_archived": 1,
                    "old_archived_at": None,
                    "new_archived_at": 123,
                }
            )
        else:
            conn.execute(
                "insert into threads values (?,?,?,?,?,?,?)",
                (thread_id, "current title", "current preview", None, 1, 0, None),
            )
            records.append(
                {
                    "thread_id": thread_id,
                    "old_title": "restored title",
                    "new_title": "current title",
                    "preview_column": "preview",
                    "old_preview": "restored preview",
                    "new_preview": "current preview",
                }
            )
    conn.commit()
    conn.close()
    manifest = root / (
        "moved-sessions.jsonl"
        if operation_kind == "session_archive"
        else "thread-metadata-repairs.jsonl"
    )
    fields = build_manifest_record_envelope(state_db, operation_kind)
    for record in records:
        record.update(fields)
    manifest.write_text(
        "".join(json.dumps(record) + "\n" for record in records),
        encoding="utf-8",
    )
    if operation_kind == "session_archive":
        module.write_session_restore_script(
            manifest,
            state_db,
            root,
            fixture_store_contract(module, state_db),
        )
        restore = root / "restore-sessions.py"
    else:
        module.write_thread_metadata_restore_script(
            manifest,
            state_db,
            root,
            fixture_store_contract(module, state_db),
        )
        restore = root / "restore-thread-metadata.py"
    return GeneratedRestoreFixture(
        state_db=state_db,
        manifest=manifest,
        restore=restore,
        records=records,
        sessions_root=sessions_root,
    )


def execute_restore_for_reason(restore: Path) -> str | None:
    try:
        exec(restore.read_text(encoding="utf-8"), {"__name__": "__main__"})
    except SystemExit as exc:
        return str(exc)
    return None


