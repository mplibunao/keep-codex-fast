#!/usr/bin/env python3
"""Smoke tests for keep-codex-fast using a fake Codex home."""

from __future__ import annotations

import argparse
import contextlib
import io
import importlib.util
import json
import os
import sqlite3
import sys
import tempfile
import time
from pathlib import Path


ROOT = Path(__file__).resolve().parents[1]
SCRIPT = ROOT / "scripts" / "keep_codex_fast.py"


def load_module():
    spec = importlib.util.spec_from_file_location("keep_codex_fast", SCRIPT)
    module = importlib.util.module_from_spec(spec)
    sys.modules["keep_codex_fast"] = module
    assert spec.loader is not None
    spec.loader.exec_module(module)
    fixture_executable = Path("/fixture/ChatGPT.app/Contents/MacOS/ChatGPT")
    fixture_inventory = module.RuntimeInventory(
        (
            module.AppBundle(
                "ChatGPT.app",
                Path("/fixture/ChatGPT.app"),
                True,
                True,
                fixture_executable,
                (fixture_executable,),
                version="26.7.12",
            ),
        ),
        (),
    )
    module.discover_current_runtime = lambda: fixture_inventory
    module.probe_current_processes = lambda inventory: module.ProcessProbe("clear")
    module.wait_for_process_change = lambda inventory: (_ for _ in ()).throw(
        AssertionError("smoke tests must never enter the live wait path")
    )
    module.subprocess.check_output = lambda *args, **kwargs: (_ for _ in ()).throw(
        AssertionError("smoke tests must never invoke a live subprocess probe")
    )
    module.top_node_processes = lambda details=False: module.report("top_node_processes skipped_in_smoke")
    return module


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
        '[projects."C:\\\\DefinitelyMissingKeepCodexFast"]\ntrust_level = "trusted"\n',
        encoding="utf-8",
    )

    worktree = codex_home / "worktrees" / "oldtree"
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
            r"\\?\C:\DefinitelyMissingKeepCodexFast",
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


def make_archive_marker_matrix_home(root: Path) -> dict[str, object]:
    """Fake home whose threads table carries both archive markers and one row for every
    (archived, archived_at) combination. Each row is otherwise a maintenance candidate — old,
    oversized title/preview metadata, has_user_event=0, a suspicious `/` cwd, and a real
    rollout under sessions/ — so the active/unarchived invariant is the only thing that can
    exclude a row. That lets every helper consumer be checked against one shared definition."""
    codex_home = root / ".codex"
    sessions = codex_home / "sessions" / "2026" / "01" / "01"
    sessions.mkdir(parents=True)
    (codex_home / ".codex-global-state.json").write_text('{"pinned-thread-ids":[]}', encoding="utf-8")

    old_time = time.time() - 30 * 86400
    archived_at_ts = int(old_time)  # any non-null timestamp is an archived marker
    long_title = "Title " + ("x" * 300)
    long_preview = "Preview " + ("y" * 600)

    # (thread_id, archived, archived_at): only the canonical active control is unarchived.
    ACTIVE_ID = "aaaaaaaa-aaaa-aaaa-aaaa-aaaaaaaaaaaa"
    TIMESTAMP_MISMATCH_ID = "bbbbbbbb-bbbb-bbbb-bbbb-bbbbbbbbbbbb"
    BOOLEAN_MISMATCH_ID = "cccccccc-cccc-cccc-cccc-cccccccccccc"
    ARCHIVED_ID = "dddddddd-dddd-dddd-dddd-dddddddddddd"
    rows = [
        (ACTIVE_ID, 0, None),                    # canonical active control
        (TIMESTAMP_MISMATCH_ID, 0, archived_at_ts),  # archived=0 but archived_at set
        (BOOLEAN_MISMATCH_ID, 1, None),          # archived=1 but archived_at null
        (ARCHIVED_ID, 1, archived_at_ts),        # canonical archived control
    ]

    rollouts: dict[str, Path] = {}
    state_db = codex_home / "state_5.sqlite"
    conn = sqlite3.connect(state_db)
    create_sqlx_migration_table(conn)
    conn.execute(
        "create table threads (id text primary key, title text, first_user_message text, preview text, rollout_path text, cwd text, updated_at integer, archived_at integer, archived integer, has_user_event integer)"
    )
    for thread_id, archived, archived_at in rows:
        rollout = sessions / f"rollout-2026-01-01T00-00-00-{thread_id}.jsonl"
        rollout.write_text('{"type":"test"}\n', encoding="utf-8")
        os.utime(rollout, (old_time, old_time))
        rollouts[thread_id] = rollout
        conn.execute(
            "insert into threads values (?,?,?,?,?,?,?,?,?,?)",
            (
                thread_id,
                long_title,
                long_preview,
                long_preview,
                str(rollout),
                "/",
                int(old_time),
                archived_at,
                archived,
                0,
            ),
        )
    conn.commit()
    conn.close()

    return {
        "codex_home": codex_home,
        "state_db": state_db,
        "active_id": ACTIVE_ID,
        "timestamp_mismatch_id": TIMESTAMP_MISMATCH_ID,
        "boolean_mismatch_id": BOOLEAN_MISMATCH_ID,
        "archived_id": ARCHIVED_ID,
        "rollouts": rollouts,
    }


def make_malformed_local_task_home(root: Path, *, include_archived_column: bool = True) -> dict[str, Path]:
    codex_home = root / ".codex"
    sessions = codex_home / "sessions" / "2026" / "01" / "01"
    sessions.mkdir(parents=True)
    malformed_rollout = sessions / "rollout-2026-01-01T00-00-00-bbbbbbbb-bbbb-bbbb-bbbb-bbbbbbbbbbbb.jsonl"
    temp_rollout = sessions / "rollout-2026-01-01T00-00-00-dddddddd-dddd-dddd-dddd-dddddddddddd.jsonl"
    normal_rollout = sessions / "rollout-2026-01-01T00-00-01-cccccccc-cccc-cccc-cccc-cccccccccccc.jsonl"
    malformed_rollout.write_text('{"type":"malformed"}\n', encoding="utf-8")
    temp_rollout.write_text('{"type":"temp"}\n', encoding="utf-8")
    normal_rollout.write_text('{"type":"normal"}\n', encoding="utf-8")

    (codex_home / ".codex-global-state.json").write_text('{"pinned-thread-ids":[]}', encoding="utf-8")
    state_db = codex_home / "state_5.sqlite"
    conn = sqlite3.connect(state_db)
    create_sqlx_migration_table(conn)
    if include_archived_column:
        conn.execute(
            """
            create table threads (
                id text primary key,
                title text,
                first_user_message text,
                rollout_path text,
                cwd text,
                updated_at integer,
                archived_at integer,
                archived integer,
                has_user_event integer
            )
            """
        )
        insert_sql = "insert into threads values (?,?,?,?,?,?,?,?,?)"
        malformed_values = (
            "bbbbbbbb-bbbb-bbbb-bbbb-bbbbbbbbbbbb",
            "<codex reminder>You are operating in text only mode.",
            "",
            str(malformed_rollout),
            "/",
            int(time.time()),
            None,
            0,
            0,
        )
        normal_values = (
            "cccccccc-cccc-cccc-cccc-cccccccccccc",
            "Normal user thread",
            "Normal user thread",
            str(normal_rollout),
            "/",
            int(time.time()),
            None,
            0,
            1,
        )
        temp_values = (
            "dddddddd-dddd-dddd-dddd-dddddddddddd",
            "You are the Discover agent.",
            "",
            str(temp_rollout),
            "/private/var/folders/aa/bb/T",
            int(time.time()),
            None,
            0,
            0,
        )
    else:
        conn.execute(
            """
            create table threads (
                id text primary key,
                title text,
                first_user_message text,
                rollout_path text,
                cwd text,
                updated_at integer,
                archived_at integer,
                has_user_event integer
            )
            """
        )
        insert_sql = "insert into threads values (?,?,?,?,?,?,?,?)"
        malformed_values = (
            "bbbbbbbb-bbbb-bbbb-bbbb-bbbbbbbbbbbb",
            "<codex reminder>You are operating in text only mode.",
            "",
            str(malformed_rollout),
            "/",
            int(time.time()),
            None,
            0,
        )
        normal_values = (
            "cccccccc-cccc-cccc-cccc-cccccccccccc",
            "Normal user thread",
            "Normal user thread",
            str(normal_rollout),
            "/",
            int(time.time()),
            None,
            1,
        )
        temp_values = (
            "dddddddd-dddd-dddd-dddd-dddddddddddd",
            "You are the Discover agent.",
            "",
            str(temp_rollout),
            "/private/var/folders/aa/bb/T",
            int(time.time()),
            None,
            0,
        )
    conn.execute(insert_sql, malformed_values)
    conn.execute(insert_sql, normal_values)
    conn.execute(insert_sql, temp_values)
    conn.commit()
    conn.close()
    return {
        "codex_home": codex_home,
        "malformed_rollout": malformed_rollout,
        "temp_rollout": temp_rollout,
        "normal_rollout": normal_rollout,
        "state_db": state_db,
    }


def assert_report_mode(module) -> None:
    with tempfile.TemporaryDirectory() as td:
        paths = make_fake_home(Path(td))
        backup = Path(td) / "backup-report"
        args = argparse.Namespace(
            apply=False,
            backup_only=False,
            details=False,
            wait_for_codex_exit=False,
            codex_home=str(paths["codex_home"]),
            backup_root=str(backup),
            archive_older_than_days=10,
            worktree_older_than_days=7,
            rotate_logs_above_mb=0,
            thread_title_limit=120,
            thread_preview_limit=240,
            repair_thread_metadata_bloat=False,
        )
        output = io.StringIO()
        with contextlib.redirect_stdout(output):
            assert module.run(args) == 0
        text = output.getvalue()
        assert paths["rollout"].exists(), "report mode must not move sessions"
        assert paths["worktree"].exists(), "report mode must not move worktrees"
        assert paths["log_file"].exists(), "report mode must not rotate logs"
        assert not backup.exists(), "report mode must not create backup artifacts"
        assert "aaaaaaaa-aaaa-aaaa-aaaa-aaaaaaaaaaaa" not in text
        assert str(paths["codex_home"]) not in text
        conn = sqlite3.connect(paths["state_db"])
        title, first_user_message, preview = conn.execute(
            "select title, first_user_message, preview from threads where id=?",
            ("aaaaaaaa-aaaa-aaaa-aaaa-aaaaaaaaaaaa",),
        ).fetchone()
        conn.close()
        assert len(title) > 120, "report mode must not trim titles"
        assert len(first_user_message) > 240, "report mode must not trim first-message metadata"
        assert len(preview) > 240, "report mode must not trim previews"


def assert_backup_only_mode(module) -> None:
    with tempfile.TemporaryDirectory() as td:
        paths = make_fake_home(Path(td))
        backup = Path(td) / "backup-only"
        args = argparse.Namespace(
            apply=False,
            backup_only=True,
            details=False,
            wait_for_codex_exit=False,
            codex_home=str(paths["codex_home"]),
            backup_root=str(backup),
            archive_older_than_days=10,
            worktree_older_than_days=7,
            rotate_logs_above_mb=0,
            thread_title_limit=120,
            thread_preview_limit=240,
            repair_thread_metadata_bloat=False,
        )
        assert module.run(args) == 0
        assert paths["rollout"].exists(), "backup-only mode must not move sessions"
        assert paths["worktree"].exists(), "backup-only mode must not move worktrees"
        assert paths["log_file"].exists(), "backup-only mode must not rotate logs"
        assert (backup / "state_5.sqlite").exists()
        assert (backup / "config.toml").exists()
        assert not (backup / "moved-sessions.jsonl").exists()
        conn = sqlite3.connect(paths["state_db"])
        title, first_user_message, preview = conn.execute(
            "select title, first_user_message, preview from threads where id=?",
            ("aaaaaaaa-aaaa-aaaa-aaaa-aaaaaaaaaaaa",),
        ).fetchone()
        conn.close()
        assert len(title) > 120, "backup-only mode must not trim titles"
        assert len(first_user_message) > 240, "backup-only mode must not trim first-message metadata"
        assert len(preview) > 240, "backup-only mode must not trim previews"


def assert_session_alias_detection(module) -> None:
    with tempfile.TemporaryDirectory() as td:
        root = Path(td)
        real_root = root / "real"
        alias_root = root / "alias"
        real_root.mkdir()
        try:
            alias_root.symlink_to(real_root, target_is_directory=True)
        except OSError:
            return

        paths = make_fake_home(real_root)
        alias_home = alias_root / ".codex"
        conn = module.sqlite_connect(alias_home / "state_5.sqlite", readonly=True)
        try:
            candidates = module.active_session_candidates(
                conn,
                alias_home,
                alias_home / "sessions",
                10,
            )
        finally:
            conn.close()
        assert len(candidates) == 1


def assert_apply_mode(module) -> None:
    with tempfile.TemporaryDirectory() as td:
        paths = make_fake_home(Path(td))
        backup = Path(td) / "backup-apply"
        args = argparse.Namespace(
            apply=True,
            backup_only=False,
            details=False,
            wait_for_codex_exit=False,
            codex_home=str(paths["codex_home"]),
            backup_root=str(backup),
            archive_older_than_days=10,
            worktree_older_than_days=7,
            rotate_logs_above_mb=0,
            thread_title_limit=120,
            thread_preview_limit=240,
            repair_thread_metadata_bloat=True,
        )
        assert module.run(args) == 0

        conn = sqlite3.connect(paths["state_db"])
        archived, archived_at, rollout_path, cwd, title, first_user_message, preview = conn.execute(
            "select archived, archived_at, rollout_path, cwd, title, first_user_message, preview from threads where id=?",
            ("aaaaaaaa-aaaa-aaaa-aaaa-aaaaaaaaaaaa",),
        ).fetchone()
        conn.close()

        assert archived == 1
        assert archived_at is not None
        assert "archived_sessions" in rollout_path
        assert cwd == r"C:\DefinitelyMissingKeepCodexFast"
        assert len(title) <= 120
        assert len(first_user_message) > 240
        assert len(preview) <= 240
        assert not paths["rollout"].exists()
        assert not paths["worktree"].exists()
        assert not paths["log_file"].exists()
        assert "DefinitelyMissingKeepCodexFast" not in (paths["codex_home"] / "config.toml").read_text(
            encoding="utf-8"
        )
        assert (backup / "restore-sessions.py").exists()
        assert (backup / "restore-thread-metadata.py").exists()
        assert (backup / "moved-sessions.jsonl").exists()
        assert (backup / "thread-metadata-repairs.jsonl").exists()
        assert (backup / "moved-worktrees.jsonl").exists()
        session_index = paths["codex_home"] / "session_index.jsonl"
        assert session_index.exists()
        assert "aaaaaaaa-aaaa-aaaa-aaaa-aaaaaaaaaaaa" in session_index.read_text(encoding="utf-8")


def assert_normal_apply_does_not_repair_thread_metadata(module) -> None:
    with tempfile.TemporaryDirectory() as td:
        paths = make_fake_home(Path(td))
        backup = Path(td) / "backup-normal-apply"
        args = argparse.Namespace(
            apply=True,
            backup_only=False,
            details=False,
            wait_for_codex_exit=False,
            codex_home=str(paths["codex_home"]),
            backup_root=str(backup),
            archive_older_than_days=10,
            worktree_older_than_days=7,
            rotate_logs_above_mb=64,
            thread_title_limit=120,
            thread_preview_limit=240,
            repair_thread_metadata_bloat=False,
        )
        assert module.run(args) == 0

        conn = sqlite3.connect(paths["state_db"])
        title, first_user_message, preview = conn.execute(
            "select title, first_user_message, preview from threads where id=?",
            ("aaaaaaaa-aaaa-aaaa-aaaa-aaaaaaaaaaaa",),
        ).fetchone()
        conn.close()

        assert len(title) > 120, "normal apply must not trim titles without explicit repair flag"
        assert len(first_user_message) > 240, "normal apply must not trim first-message metadata without explicit repair flag"
        assert len(preview) > 240, "normal apply must not trim previews without explicit repair flag"
        assert not (backup / "thread-metadata-repairs.jsonl").exists()
        assert not (backup / "restore-thread-metadata.py").exists()


def assert_metadata_repair_only_mode(module) -> None:
    with tempfile.TemporaryDirectory() as td:
        paths = make_fake_home(Path(td))
        backup = Path(td) / "backup-metadata-only"
        args = argparse.Namespace(
            apply=True,
            backup_only=False,
            details=False,
            wait_for_codex_exit=False,
            codex_home=str(paths["codex_home"]),
            backup_root=str(backup),
            archive_older_than_days=10,
            worktree_older_than_days=7,
            rotate_logs_above_mb=0,
            thread_title_limit=120,
            thread_preview_limit=240,
            repair_thread_metadata_bloat=True,
            metadata_repair_only=True,
            archive_malformed_local_tasks=False,
        )
        assert module.run(args) == 0

        conn = sqlite3.connect(paths["state_db"])
        archived, archived_at, rollout_path, cwd, title, first_user_message, preview = conn.execute(
            "select archived, archived_at, rollout_path, cwd, title, first_user_message, preview from threads where id=?",
            ("aaaaaaaa-aaaa-aaaa-aaaa-aaaaaaaaaaaa",),
        ).fetchone()
        conn.close()

        assert archived == 0
        assert archived_at is None
        assert rollout_path == str(paths["rollout"])
        assert cwd == r"\\?\C:\DefinitelyMissingKeepCodexFast"
        assert len(title) <= 120
        assert len(first_user_message) > 240
        assert len(preview) <= 240
        assert paths["rollout"].exists()
        assert paths["worktree"].exists()
        assert paths["log_file"].exists()
        assert "DefinitelyMissingKeepCodexFast" in (paths["codex_home"] / "config.toml").read_text(
            encoding="utf-8"
        )
        assert (backup / "state_5.sqlite").exists()
        assert (backup / "restore-thread-metadata.py").exists()
        assert (backup / "thread-metadata-repairs.jsonl").exists()
        assert not (backup / "restore-sessions.py").exists()
        assert not (backup / "moved-sessions.jsonl").exists()
        assert not (backup / "moved-worktrees.jsonl").exists()
        assert not (backup / "pruned-projects.txt").exists()


def assert_metadata_repair_only_rejects_malformed_archive(module) -> None:
    # The one explicit contradictory mutation combo must be rejected outright.
    with contextlib.redirect_stderr(io.StringIO()):
        try:
            module.parse_args(
                [
                    "--apply",
                    "--repair-thread-metadata-bloat",
                    "--metadata-repair-only",
                    "--archive-malformed-local-tasks",
                ]
            )
        except SystemExit as exc:
            assert exc.code not in (0, None), "rejection must exit non-zero"
        else:
            raise AssertionError(
                "parse_args must reject --metadata-repair-only with --archive-malformed-local-tasks"
            )

    # Ordinary threshold/default arguments that metadata-only intentionally ignores stay valid.
    accepted = module.parse_args(
        [
            "--apply",
            "--repair-thread-metadata-bloat",
            "--metadata-repair-only",
            "--archive-older-than-days",
            "3",
            "--worktree-older-than-days",
            "2",
            "--rotate-logs-above-mb",
            "1",
        ]
    )
    assert accepted.metadata_repair_only is True
    assert accepted.archive_malformed_local_tasks is False


def assert_metadata_restore_round_trip(module) -> None:
    thread_id = "aaaaaaaa-aaaa-aaaa-aaaa-aaaaaaaaaaaa"
    with tempfile.TemporaryDirectory() as td:
        paths = make_distinct_preview_home(Path(td))
        backup = Path(td) / "backup-restore-roundtrip"

        conn = sqlite3.connect(paths["state_db"])
        orig_title, orig_first_user_message, orig_preview = conn.execute(
            "select title, first_user_message, preview from threads where id=?",
            (thread_id,),
        ).fetchone()
        conn.close()
        assert orig_preview != orig_first_user_message, "fixture must make the two preview columns differ"

        args = argparse.Namespace(
            apply=True,
            backup_only=False,
            details=False,
            wait_for_codex_exit=False,
            codex_home=str(paths["codex_home"]),
            backup_root=str(backup),
            archive_older_than_days=10,
            worktree_older_than_days=7,
            rotate_logs_above_mb=0,
            thread_title_limit=120,
            thread_preview_limit=240,
            repair_thread_metadata_bloat=True,
            metadata_repair_only=True,
            archive_malformed_local_tasks=False,
        )
        assert module.run(args) == 0

        # Repair trims title and the selected preview column only; first_user_message is untouched.
        conn = sqlite3.connect(paths["state_db"])
        title, first_user_message, preview = conn.execute(
            "select title, first_user_message, preview from threads where id=?",
            (thread_id,),
        ).fetchone()
        conn.close()
        assert len(title) <= 120
        assert len(preview) <= 240
        assert first_user_message == orig_first_user_message, "repair must not touch first_user_message"

        manifest_text = (backup / "thread-metadata-repairs.jsonl").read_text(encoding="utf-8")
        assert '"preview_column": "preview"' in manifest_text

        restore = backup / "restore-thread-metadata.py"
        assert restore.exists()
        exec(restore.read_text(encoding="utf-8"), {"__name__": "__main__"})

        conn = sqlite3.connect(paths["state_db"])
        title, first_user_message, preview = conn.execute(
            "select title, first_user_message, preview from threads where id=?",
            (thread_id,),
        ).fetchone()
        conn.close()
        assert title == orig_title
        assert preview == orig_preview, "restore must return the preview column to its own captured value"
        assert first_user_message == orig_first_user_message, "restore must leave first_user_message unchanged"


def assert_metadata_restore_refuses_schema_drift(module) -> None:
    thread_id = "aaaaaaaa-aaaa-aaaa-aaaa-aaaaaaaaaaaa"
    with tempfile.TemporaryDirectory() as td:
        paths = make_distinct_preview_home(Path(td))
        backup = Path(td) / "backup-restore-drift"
        args = argparse.Namespace(
            apply=True,
            backup_only=False,
            details=False,
            wait_for_codex_exit=False,
            codex_home=str(paths["codex_home"]),
            backup_root=str(backup),
            archive_older_than_days=10,
            worktree_older_than_days=7,
            rotate_logs_above_mb=0,
            thread_title_limit=120,
            thread_preview_limit=240,
            repair_thread_metadata_bloat=True,
            metadata_repair_only=True,
            archive_malformed_local_tasks=False,
        )
        assert module.run(args) == 0

        manifest_text = (backup / "thread-metadata-repairs.jsonl").read_text(encoding="utf-8")
        assert '"preview_column": "preview"' in manifest_text

        # Simulate schema drift: the target no longer has a preview column, only
        # first_user_message, holding sentinel metadata the restore must never overwrite.
        drift_title = "drift-title-must-stay"
        drift_first_user_message = "drift-first-user-message-must-stay"
        state_db = paths["state_db"]
        state_db.unlink()
        conn = sqlite3.connect(state_db)
        create_sqlx_migration_table(conn)
        conn.execute(
            "create table threads (id text primary key, title text, first_user_message text, rollout_path text, cwd text, updated_at integer, archived_at integer, archived integer)"
        )
        conn.execute(
            "insert into threads (id, title, first_user_message) values (?,?,?)",
            (thread_id, drift_title, drift_first_user_message),
        )
        conn.commit()
        conn.close()

        restore = backup / "restore-thread-metadata.py"
        assert restore.exists()
        refused = False
        try:
            exec(restore.read_text(encoding="utf-8"), {"__name__": "__main__"})
        except SystemExit as exc:
            refused = exc.code not in (0, None)
        assert refused, "restore must fail closed when the recorded preview column is absent"

        conn = sqlite3.connect(state_db)
        title, first_user_message = conn.execute(
            "select title, first_user_message from threads where id=?",
            (thread_id,),
        ).fetchone()
        conn.close()
        assert title == drift_title, "refused restore must not change unrelated title metadata"
        assert first_user_message == drift_first_user_message, "refused restore must never overwrite first_user_message"


def assert_legacy_manifest_restore(module) -> None:
    # Legacy manifests predate the recorded preview column: they carry
    # old_first_user_message and no preview_column key, so the restore helper must map
    # them to first_user_message and refuse when that column is gone.
    thread_id = "aaaaaaaa-aaaa-aaaa-aaaa-aaaaaaaaaaaa"
    legacy_record = {
        "thread_id": thread_id,
        "old_title": "legacy original title",
        "new_title": "legacy trimmed title",
        "old_first_user_message": "legacy original first message",
        "new_first_user_message": "legacy trimmed first message",
    }

    def build_restore(backup: Path, state_db: Path) -> Path:
        backup.mkdir()
        (backup / "thread-metadata-repairs.jsonl").write_text(
            json.dumps(legacy_record) + "\n", encoding="utf-8"
        )
        module.write_thread_metadata_restore_script(
            backup / "thread-metadata-repairs.jsonl", state_db, backup
        )
        return backup / "restore-thread-metadata.py"

    with tempfile.TemporaryDirectory() as td:
        td = Path(td)

        # first_user_message present: restore title + first_user_message, leave preview untouched.
        state_db = td / "state-present.sqlite"
        conn = sqlite3.connect(state_db)
        create_sqlx_migration_table(conn)
        conn.execute(
            "create table threads (id text primary key, title text, first_user_message text, preview text)"
        )
        conn.execute(
            "insert into threads values (?,?,?,?)",
            (thread_id, "current title", "current first message", "PREVIEW-SENTINEL-KEEP"),
        )
        conn.commit()
        conn.close()
        restore = build_restore(td / "legacy-present", state_db)
        exec(restore.read_text(encoding="utf-8"), {"__name__": "__main__"})
        conn = sqlite3.connect(state_db)
        title, first_user_message, preview = conn.execute(
            "select title, first_user_message, preview from threads where id=?", (thread_id,)
        ).fetchone()
        conn.close()
        assert title == "legacy original title"
        assert first_user_message == "legacy original first message"
        assert preview == "PREVIEW-SENTINEL-KEEP", "legacy restore must not touch the unrelated preview column"

        # first_user_message absent: fail closed, leave unrelated title/preview unchanged.
        state_db = td / "state-absent.sqlite"
        conn = sqlite3.connect(state_db)
        create_sqlx_migration_table(conn)
        conn.execute("create table threads (id text primary key, title text, preview text)")
        conn.execute(
            "insert into threads values (?,?,?)",
            (thread_id, "DRIFT-TITLE-KEEP", "PREVIEW-SENTINEL-KEEP"),
        )
        conn.commit()
        conn.close()
        restore = build_restore(td / "legacy-absent", state_db)
        refused = False
        try:
            exec(restore.read_text(encoding="utf-8"), {"__name__": "__main__"})
        except SystemExit as exc:
            refused = exc.code not in (0, None)
        assert refused, "legacy restore must fail closed when first_user_message is absent"
        conn = sqlite3.connect(state_db)
        title, preview = conn.execute(
            "select title, preview from threads where id=?", (thread_id,)
        ).fetchone()
        conn.close()
        assert title == "DRIFT-TITLE-KEEP", "refused legacy restore must not change unrelated title"
        assert preview == "PREVIEW-SENTINEL-KEEP", "refused legacy restore must not change unrelated preview"


def assert_metadata_restore_rolls_back_staged_update(module) -> None:
    # A refusal on a later manifest record must roll back an earlier staged update: the
    # generated restore applies every record in one transaction and commits only after the
    # whole manifest succeeds, so a mid-run abort must leave every touched row untouched.
    row_one = "aaaaaaaa-aaaa-aaaa-aaaa-aaaaaaaaaaaa"
    row_two = "bbbbbbbb-bbbb-bbbb-bbbb-bbbbbbbbbbbb"
    manifest_records = [
        # Valid: first_user_message exists on this schema, so this record stages an update.
        {
            "thread_id": row_one,
            "old_title": "ROW1-RESTORED-TITLE",
            "new_title": "row1 trimmed title",
            "preview_column": "first_user_message",
            "old_preview": "ROW1-RESTORED-FUM",
            "new_preview": "row1 trimmed fum",
        },
        # Refusal: the recorded preview column is absent from this schema.
        {
            "thread_id": row_two,
            "old_title": "ROW2-RESTORED-TITLE",
            "new_title": "row2 trimmed title",
            "preview_column": "preview",
            "old_preview": "ROW2-RESTORED-PREVIEW",
            "new_preview": "row2 trimmed preview",
        },
    ]
    with tempfile.TemporaryDirectory() as td:
        td = Path(td)
        backup = td / "backup-rollback"
        backup.mkdir()
        (backup / "thread-metadata-repairs.jsonl").write_text(
            "".join(json.dumps(rec) + "\n" for rec in manifest_records), encoding="utf-8"
        )
        state_db = td / "state.sqlite"
        conn = sqlite3.connect(state_db)
        create_sqlx_migration_table(conn)
        conn.execute("create table threads (id text primary key, title text, first_user_message text)")
        conn.executemany(
            "insert into threads values (?,?,?)",
            [
                (row_one, "ROW1-TITLE-SENTINEL", "ROW1-FUM-SENTINEL"),
                (row_two, "ROW2-TITLE-SENTINEL", "ROW2-FUM-SENTINEL"),
            ],
        )
        conn.commit()
        conn.close()

        module.write_thread_metadata_restore_script(
            backup / "thread-metadata-repairs.jsonl", state_db, backup
        )
        refused = False
        try:
            exec((backup / "restore-thread-metadata.py").read_text(encoding="utf-8"), {"__name__": "__main__"})
        except SystemExit as exc:
            refused = exc.code not in (0, None)
        assert refused, "a later refusal must abort the whole restore"

        conn = sqlite3.connect(state_db)
        first = conn.execute(
            "select title, first_user_message from threads where id=?", (row_one,)
        ).fetchone()
        second = conn.execute(
            "select title, first_user_message from threads where id=?", (row_two,)
        ).fetchone()
        conn.close()
        assert first == ("ROW1-TITLE-SENTINEL", "ROW1-FUM-SENTINEL"), "the first record's staged update must roll back"
        assert second == ("ROW2-TITLE-SENTINEL", "ROW2-FUM-SENTINEL"), "the refused record must remain unchanged"


def assert_restore_scripts_handle_python_hostile_paths(module) -> None:
    hostile_segment = "hostile-'single'-double\"quote-slash\\-terminal" + "\\"
    thread_id = "aaaaaaaa-aaaa-aaaa-aaaa-aaaaaaaaaaaa"
    with tempfile.TemporaryDirectory() as td:
        root = Path(td) / hostile_segment
        metadata_backup = root / "metadata-backup"
        metadata_backup.mkdir(parents=True)
        metadata_db = root / ("metadata-db-'quote'" + "\\")
        conn = sqlite3.connect(metadata_db)
        conn.execute("create table threads (id text primary key, title text, preview text)")
        conn.execute(
            "insert into threads values (?,?,?)",
            (thread_id, "current title", "current preview"),
        )
        conn.commit()
        conn.close()
        metadata_manifest = metadata_backup / ("metadata-manifest-'quote'" + "\\")
        metadata_manifest.write_text(
            json.dumps(
                {
                    "thread_id": thread_id,
                    "old_title": "restored title",
                    "new_title": "current title",
                    "preview_column": "preview",
                    "old_preview": "restored preview",
                    "new_preview": "current preview",
                }
            )
            + "\n",
            encoding="utf-8",
        )
        module.write_thread_metadata_restore_script(
            metadata_manifest,
            metadata_db,
            metadata_backup,
        )
        metadata_restore = metadata_backup / "restore-thread-metadata.py"
        metadata_code = compile(
            metadata_restore.read_text(encoding="utf-8"),
            str(metadata_restore),
            "exec",
        )
        exec(metadata_code, {"__name__": "__main__"})
        conn = sqlite3.connect(metadata_db)
        restored_metadata = conn.execute(
            "select title, preview from threads where id=?",
            (thread_id,),
        ).fetchone()
        conn.close()
        assert restored_metadata == ("restored title", "restored preview")

        session_backup = root / "session-backup"
        session_backup.mkdir()
        session_db = root / ("session-db-'quote'" + "\\")
        archived_rollout = root / ("archived-rollout-'quote'" + "\\")
        original_rollout = root / ("original-rollout-'quote'" + "\\")
        archived_rollout.write_text("restore me\n", encoding="utf-8")
        conn = sqlite3.connect(session_db)
        conn.execute(
            "create table threads (id text primary key, rollout_path text, archived integer, archived_at integer)"
        )
        conn.execute(
            "insert into threads values (?,?,?,?)",
            (thread_id, str(archived_rollout), 1, 123),
        )
        conn.commit()
        conn.close()
        session_manifest = session_backup / ("session-manifest-'quote'" + "\\")
        session_manifest.write_text(
            json.dumps(
                {
                    "thread_id": thread_id,
                    "from": str(original_rollout),
                    "to": str(archived_rollout),
                    "bytes": archived_rollout.stat().st_size,
                }
            )
            + "\n",
            encoding="utf-8",
        )
        module.write_session_restore_script(
            session_manifest,
            session_db,
            session_backup,
            restore_name="restore-hostile-session.py",
        )
        session_restore = session_backup / "restore-hostile-session.py"
        session_code = compile(
            session_restore.read_text(encoding="utf-8"),
            str(session_restore),
            "exec",
        )
        exec(session_code, {"__name__": "__main__"})
        assert original_rollout.read_text(encoding="utf-8") == "restore me\n"
        assert not archived_rollout.exists()
        conn = sqlite3.connect(session_db)
        restored_session = conn.execute(
            "select rollout_path, archived, archived_at from threads where id=?",
            (thread_id,),
        ).fetchone()
        conn.close()
        assert restored_session == (str(original_rollout), 0, None)


def assert_malformed_local_task_report_mode(module) -> None:
    with tempfile.TemporaryDirectory() as td:
        paths = make_malformed_local_task_home(Path(td))
        args = argparse.Namespace(
            apply=False,
            backup_only=False,
            details=False,
            wait_for_codex_exit=False,
            codex_home=str(paths["codex_home"]),
            backup_root=str(Path(td) / "backup-report"),
            archive_older_than_days=10,
            worktree_older_than_days=7,
            rotate_logs_above_mb=64,
            thread_title_limit=120,
            thread_preview_limit=240,
            repair_thread_metadata_bloat=False,
            archive_malformed_local_tasks=False,
        )
        output = io.StringIO()
        with contextlib.redirect_stdout(output):
            assert module.run(args) == 0
        text = output.getvalue()
        assert "malformed_local_task_candidates 2" in text
        assert "malformed_local_task_root_cwd 1" in text
        assert "malformed_local_task_temp_cwd 1" in text
        assert paths["malformed_rollout"].exists()
        assert paths["temp_rollout"].exists()
        assert paths["normal_rollout"].exists()


def assert_malformed_local_task_archive_is_explicit(module) -> None:
    with tempfile.TemporaryDirectory() as td:
        paths = make_malformed_local_task_home(Path(td))
        backup = Path(td) / "backup-apply"
        args = argparse.Namespace(
            apply=True,
            backup_only=False,
            details=False,
            wait_for_codex_exit=False,
            codex_home=str(paths["codex_home"]),
            backup_root=str(backup),
            archive_older_than_days=99999,
            worktree_older_than_days=99999,
            rotate_logs_above_mb=64,
            thread_title_limit=120,
            thread_preview_limit=240,
            repair_thread_metadata_bloat=False,
            archive_malformed_local_tasks=False,
        )
        output = io.StringIO()
        with contextlib.redirect_stdout(output):
            assert module.run(args) == 0
        assert "malformed_local_task_archive skipped_flag_required" in output.getvalue()
        assert paths["malformed_rollout"].exists()
        assert paths["temp_rollout"].exists()


def assert_malformed_local_task_archive_mode(module) -> None:
    with tempfile.TemporaryDirectory() as td:
        paths = make_malformed_local_task_home(Path(td))
        backup = Path(td) / "backup-apply"
        args = argparse.Namespace(
            apply=True,
            backup_only=False,
            details=False,
            wait_for_codex_exit=False,
            codex_home=str(paths["codex_home"]),
            backup_root=str(backup),
            archive_older_than_days=99999,
            worktree_older_than_days=99999,
            rotate_logs_above_mb=64,
            thread_title_limit=120,
            thread_preview_limit=240,
            repair_thread_metadata_bloat=False,
            archive_malformed_local_tasks=True,
        )
        assert module.run(args) == 0

        conn = sqlite3.connect(paths["state_db"])
        malformed = conn.execute(
            "select archived, archived_at, rollout_path from threads where id=?",
            ("bbbbbbbb-bbbb-bbbb-bbbb-bbbbbbbbbbbb",),
        ).fetchone()
        normal = conn.execute(
            "select archived, archived_at, rollout_path from threads where id=?",
            ("cccccccc-cccc-cccc-cccc-cccccccccccc",),
        ).fetchone()
        temp = conn.execute(
            "select archived, archived_at, rollout_path from threads where id=?",
            ("dddddddd-dddd-dddd-dddd-dddddddddddd",),
        ).fetchone()
        conn.close()

        assert malformed[0] == 1
        assert malformed[1] is not None
        assert "archived_sessions" in malformed[2]
        assert temp[0] == 1
        assert temp[1] is not None
        assert "archived_sessions" in temp[2]
        assert normal[0] == 0
        assert normal[1] is None
        assert paths["normal_rollout"].exists()
        assert not paths["malformed_rollout"].exists()
        assert not paths["temp_rollout"].exists()
        assert (backup / "moved-malformed-local-tasks.jsonl").exists()
        assert (backup / "restore-malformed-local-tasks.py").exists()
        assert not (backup / "restore-sessions.py").exists()


def assert_malformed_local_task_archive_without_archived_column(module) -> None:
    with tempfile.TemporaryDirectory() as td:
        paths = make_malformed_local_task_home(Path(td), include_archived_column=False)
        backup = Path(td) / "backup-apply"
        args = argparse.Namespace(
            apply=True,
            backup_only=False,
            details=False,
            wait_for_codex_exit=False,
            codex_home=str(paths["codex_home"]),
            backup_root=str(backup),
            archive_older_than_days=99999,
            worktree_older_than_days=99999,
            rotate_logs_above_mb=64,
            thread_title_limit=120,
            thread_preview_limit=240,
            repair_thread_metadata_bloat=False,
            archive_malformed_local_tasks=True,
        )
        assert module.run(args) == 0

        conn = sqlite3.connect(paths["state_db"])
        malformed = conn.execute(
            "select archived_at, rollout_path from threads where id=?",
            ("bbbbbbbb-bbbb-bbbb-bbbb-bbbbbbbbbbbb",),
        ).fetchone()
        normal = conn.execute(
            "select archived_at, rollout_path from threads where id=?",
            ("cccccccc-cccc-cccc-cccc-cccccccccccc",),
        ).fetchone()
        conn.close()

        assert malformed[0] is not None
        assert "archived_sessions" in malformed[1]
        assert normal[0] is None

        restore = backup / "restore-malformed-local-tasks.py"
        assert restore.exists()
        namespace = {"__name__": "__main__"}
        exec(restore.read_text(encoding="utf-8"), namespace)

        conn = sqlite3.connect(paths["state_db"])
        restored = conn.execute(
            "select archived_at, rollout_path from threads where id=?",
            ("bbbbbbbb-bbbb-bbbb-bbbb-bbbbbbbbbbbb",),
        ).fetchone()
        conn.close()
        assert restored[0] is None
        assert restored[1] == str(paths["malformed_rollout"])
        assert paths["malformed_rollout"].exists()


def assert_active_unarchived_expr_matrix(module) -> None:
    # Truth table for active_unarchived_expr() across every schema shape. Exercises the
    # predicate directly against in-memory rows so the result is independent of any consumer.
    def selected(columns: set[str], schema: str, rows: list[tuple]) -> set[str]:
        conn = sqlite3.connect(":memory:")
        try:
            conn.execute(f"create table threads ({schema})")
            placeholders = ",".join("?" for _ in rows[0])
            conn.executemany(f"insert into threads values ({placeholders})", rows)
            expr = module.active_unarchived_expr(columns)
            return {row[0] for row in conn.execute(f"select id from threads where {expr}")}

        finally:
            conn.close()

    # Both markers present: either marker signaling archived excludes the row, so only the
    # canonical active row (archived=0 AND archived_at IS NULL) survives.
    both = selected(
        {"archived", "archived_at"},
        "id text, archived integer, archived_at integer",
        [
            ("active", 0, None),
            ("timestamp_mismatch", 0, 111),
            ("boolean_mismatch", 1, None),
            ("archived", 1, 111),
        ],
    )
    assert both == {"active"}, "both markers: only archived=0 AND archived_at IS NULL is active"

    # archived-only schema keeps the boolean marker as the authority.
    flag_only = selected(
        {"archived"},
        "id text, archived integer",
        [("active", 0), ("archived", 1)],
    )
    assert flag_only == {"active"}, "archived-only schema must use the boolean marker"

    # archived_at-only schema keeps the timestamp marker as the authority.
    timestamp_only = selected(
        {"archived_at"},
        "id text, archived_at integer",
        [("active", None), ("archived", 111)],
    )
    assert timestamp_only == {"active"}, "archived_at-only schema must use the timestamp marker"

    # No archive markers: fail closed so unknown archive state is never treated as active.
    no_marker = selected(
        set(),
        "id text",
        [("unknown",)],
    )
    assert no_marker == set(), "schema without archive markers must fail closed"


def assert_archive_marker_matrix_consumers(module) -> None:
    with tempfile.TemporaryDirectory() as td:
        paths = make_archive_marker_matrix_home(Path(td))
        codex_home = paths["codex_home"]
        active_id = paths["active_id"]
        rollouts = paths["rollouts"]
        backup = Path(td) / "backup-matrix"

        assert all(p.exists() for p in rollouts.values())

        conn = sqlite3.connect(paths["state_db"])
        try:
            output = io.StringIO()
            with contextlib.redirect_stdout(output):
                module.report_thread_metadata_bloat(conn, title_limit=120, preview_limit=240)
                module.repair_thread_metadata_bloat(
                    conn,
                    codex_home,
                    paths["state_db"],
                    backup,
                    apply=False,
                    details=False,
                    title_limit=120,
                    preview_limit=240,
                )
            text = output.getvalue()

            session_ids = [
                c.thread_id
                for c in module.active_session_candidates(
                    conn,
                    codex_home,
                    codex_home / "sessions",
                    10,
                )
            ]
            malformed_ids = [
                c.thread_id
                for c in module.malformed_local_task_candidates(
                    conn,
                    codex_home,
                    codex_home / "sessions",
                )
            ]

            # After all selection/report calls, no consumer may have flipped an archive marker.
            after = {
                row[0]: (row[1], row[2])
                for row in conn.execute("select id, archived, archived_at from threads")
            }
        finally:
            conn.close()

        # Every consumer agrees on the single active row via active_unarchived_expr().
        assert "thread_active_rows 1" in text, "metadata report must count only the active row"
        assert "thread_metadata_repair_candidates 1" in text, "repair must target only the active row"
        assert set(session_ids) == {active_id} and len(session_ids) == 1, (
            "session archival must exclude both archive-marker mismatches"
        )
        assert set(malformed_ids) == {active_id} and len(malformed_ids) == 1, (
            "malformed-task selection must exclude both archive-marker mismatches"
        )

        # Non-mutation: selection/report-only calls leave rollouts and archive markers intact.
        assert all(p.exists() for p in rollouts.values()), "selection/report must not move rollouts"
        assert not backup.exists(), "apply=False repair must not write backup artifacts"
        assert after[active_id] == (0, None)
        assert after[paths["timestamp_mismatch_id"]][1] is not None, "timestamp mismatch must stay archived"
        assert after[paths["boolean_mismatch_id"]][0] == 1, "boolean mismatch must stay archived"
        assert after[paths["archived_id"]][0] == 1 and after[paths["archived_id"]][1] is not None


def main() -> int:
    module = load_module()
    assert_active_unarchived_expr_matrix(module)
    assert_archive_marker_matrix_consumers(module)
    assert_report_mode(module)
    assert_backup_only_mode(module)
    assert_session_alias_detection(module)
    assert_normal_apply_does_not_repair_thread_metadata(module)
    assert_metadata_repair_only_mode(module)
    assert_metadata_repair_only_rejects_malformed_archive(module)
    assert_metadata_restore_round_trip(module)
    assert_metadata_restore_refuses_schema_drift(module)
    assert_legacy_manifest_restore(module)
    assert_metadata_restore_rolls_back_staged_update(module)
    assert_restore_scripts_handle_python_hostile_paths(module)
    assert_malformed_local_task_report_mode(module)
    assert_malformed_local_task_archive_is_explicit(module)
    assert_malformed_local_task_archive_mode(module)
    assert_malformed_local_task_archive_without_archived_column(module)
    assert_apply_mode(module)
    print("smoke tests passed")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
