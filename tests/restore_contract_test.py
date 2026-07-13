#!/usr/bin/env python3
"""Focused recovery-contract, journaling, and restore-boundary tests."""

from __future__ import annotations

import argparse
import inspect
import contextlib
import io
import json
import os
import sqlite3
import stat
import sys
import tempfile
import time
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
TESTS_DIR = ROOT / "tests"
if str(TESTS_DIR) not in sys.path:
    sys.path.insert(0, str(TESTS_DIR))
from recovery_fixtures import (  # noqa: E402
    GeneratedRestoreFixture,
    build_manifest_record_envelope,
    create_official_log_store,
    create_sqlx_migration_table,
    execute_restore_for_reason,
    fixture_store_contract,
    make_distinct_preview_home,
    make_fake_home,
    make_generated_restore_fixture,
)
from test_support import install_live_probe_tripwires, load_keep_codex_fast  # noqa: E402
from tree_snapshot import iter_tree_entries  # noqa: E402



def load_module():
    module = load_keep_codex_fast("keep_codex_fast")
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
    install_live_probe_tripwires(module, "smoke tests")
    module.top_node_processes = lambda details=False: module.report("top_node_processes skipped_in_smoke")
    return module


def snapshot_tree(root: Path) -> dict[str, tuple[int, int, int, bytes, tuple[str, ...]]]:
    """Capture recursive paths, contents, identity, timestamps, and directory listings."""

    return {
        entry.relative_path: (
            entry.mode,
            entry.mtime_ns,
            entry.inode,
            entry.payload,
            entry.children,
        )
        for entry in iter_tree_entries(root)
    }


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
            rotate_logs_above_mb=0,
            thread_title_limit=120,
            thread_preview_limit=240,
            repair_thread_metadata_bloat=True,
            metadata_repair_only=True,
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

        manifest_records = [
            json.loads(line)
            for line in (backup / "thread-metadata-repairs.jsonl")
            .read_text(encoding="utf-8")
            .splitlines()
        ]
        assert manifest_records
        assert all(record["operation_kind"] == "thread_metadata_repair" for record in manifest_records)
        assert all(record["completion_state"] == "completed" for record in manifest_records)
        source_contract = manifest_records[0]["source_contract"]
        assert set(source_contract) == {
            "canonical_path",
            "device",
            "inode",
            "migration_version",
            "tables",
            "capabilities",
            "sessions_root",
        }
        assert all(record["source_contract"] == source_contract for record in manifest_records)
        assert manifest_records[0]["preview_column"] == "preview"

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
            rotate_logs_above_mb=0,
            thread_title_limit=120,
            thread_preview_limit=240,
            repair_thread_metadata_bloat=True,
            metadata_repair_only=True,
        )
        assert module.run(args) == 0

        manifest_text = (backup / "thread-metadata-repairs.jsonl").read_text(encoding="utf-8")
        assert '"preview_column": "preview"' in manifest_text

        # Simulate migration/contract identity drift while sentinel metadata remains present.
        drift_title = "drift-title-must-stay"
        drift_first_user_message = "drift-first-user-message-must-stay"
        state_db = paths["state_db"]
        conn = sqlite3.connect(state_db)
        conn.execute("update _sqlx_migrations set version=41")
        conn.execute(
            "update threads set title=?, first_user_message=? where id=?",
            (drift_title, drift_first_user_message, thread_id),
        )
        conn.commit()
        conn.close()

        restore = backup / "restore-thread-metadata.py"
        assert restore.exists()
        target_before = snapshot_tree(paths["codex_home"])
        refusal_reason = None
        try:
            exec(restore.read_text(encoding="utf-8"), {"__name__": "__main__"})
        except SystemExit as exc:
            refusal_reason = str(exc)
        assert refusal_reason == "restore blocked: target_contract_incompatible"
        assert snapshot_tree(paths["codex_home"]) == target_before

        conn = sqlite3.connect(state_db)
        title, first_user_message = conn.execute(
            "select title, first_user_message from threads where id=?",
            (thread_id,),
        ).fetchone()
        conn.close()
        assert title == drift_title, "refused restore must not change unrelated title metadata"
        assert first_user_message == drift_first_user_message, "refused restore must never overwrite first_user_message"


def assert_manifest_without_contract_identity_is_rejected(module) -> None:
    thread_id = "aaaaaaaa-aaaa-aaaa-aaaa-aaaaaaaaaaaa"
    with tempfile.TemporaryDirectory() as td:
        root = Path(td)
        backup = root / "backup"
        backup.mkdir()
        state_db = root / "state.sqlite"
        (root / "sessions").mkdir()
        conn = sqlite3.connect(state_db)
        create_sqlx_migration_table(conn)
        conn.execute(
            "create table threads ("
            "id text primary key, title text, first_user_message text, "
            "rollout_path text, updated_at integer, archived integer, archived_at integer)"
        )
        conn.execute(
            "insert into threads values (?,?,?,?,?,?,?)",
            (
                thread_id,
                "TITLE-SENTINEL",
                "PREVIEW-SENTINEL",
                None,
                1,
                0,
                None,
            ),
        )
        conn.commit()
        conn.close()

        manifest = backup / "thread-metadata-repairs.jsonl"
        manifest.write_text(
            json.dumps(
                {
                    "thread_id": thread_id,
                    "old_title": "untrusted old title",
                    "preview_column": "first_user_message",
                    "old_preview": "untrusted old preview",
                }
            )
            + "\n",
            encoding="utf-8",
        )
        module.write_thread_metadata_restore_script(
            manifest,
            state_db,
            backup,
            fixture_store_contract(module, state_db),
        )
        before = snapshot_tree(root)

        refusal_reason = None
        try:
            exec(
                (backup / "restore-thread-metadata.py").read_text(encoding="utf-8"),
                {"__name__": "__main__"},
            )
        except SystemExit as exc:
            refusal_reason = str(exc)

        assert refusal_reason == "restore blocked: manifest_contract_identity_missing"
        assert snapshot_tree(root) == before


def assert_metadata_restore_preflights_all_records(module) -> None:
    # Every row is validated before read-write access, so a later incompatible record must
    # prevent an otherwise eligible earlier record from being restored.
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
        state_db = td / "state.sqlite"
        conn = sqlite3.connect(state_db)
        create_sqlx_migration_table(conn)
        conn.execute(
            "create table threads ("
            "id text primary key, title text, first_user_message text, "
            "rollout_path text, updated_at integer, archived integer, archived_at integer)"
        )
        conn.executemany(
            "insert into threads values (?,?,?,?,?,?,?)",
            [
                (row_one, "row1 trimmed title", "row1 trimmed fum", None, 1, 0, None),
                (row_two, "ROW2-TITLE-SENTINEL", "ROW2-FUM-SENTINEL", None, 1, 0, None),
            ],
        )
        conn.commit()
        conn.close()
        (td / "sessions").mkdir()
        manifest_fields = build_manifest_record_envelope(state_db, "thread_metadata_repair")
        for record in manifest_records:
            record.update(manifest_fields)
        (backup / "thread-metadata-repairs.jsonl").write_text(
            "".join(json.dumps(rec) + "\n" for rec in manifest_records),
            encoding="utf-8",
        )

        module.write_thread_metadata_restore_script(
            backup / "thread-metadata-repairs.jsonl",
            state_db,
            backup,
            fixture_store_contract(module, state_db),
        )
        refused = False
        try:
            exec((backup / "restore-thread-metadata.py").read_text(encoding="utf-8"), {"__name__": "__main__"})
        except SystemExit as exc:
            refused = exc.code not in (0, None)
        assert refused, "a later refusal must block the whole restore before writes"

        conn = sqlite3.connect(state_db)
        first = conn.execute(
            "select title, first_user_message from threads where id=?", (row_one,)
        ).fetchone()
        second = conn.execute(
            "select title, first_user_message from threads where id=?", (row_two,)
        ).fetchone()
        conn.close()
        assert first == ("row1 trimmed title", "row1 trimmed fum"), "the eligible first record must remain unchanged"
        assert second == ("ROW2-TITLE-SENTINEL", "ROW2-FUM-SENTINEL"), "the refused record must remain unchanged"


def assert_restore_scripts_handle_python_hostile_paths(module) -> None:
    hostile_segment = "hostile-'single'-double\"quote-slash\\-terminal" + "\\"
    thread_id = "aaaaaaaa-aaaa-aaaa-aaaa-aaaaaaaaaaaa"
    with tempfile.TemporaryDirectory() as td:
        root = Path(td) / hostile_segment
        metadata_backup = root / "metadata-backup"
        metadata_backup.mkdir(parents=True)
        metadata_db = root / ("metadata-db-'quote'" + "\\" + ".sqlite")
        conn = sqlite3.connect(metadata_db)
        create_sqlx_migration_table(conn)
        conn.execute(
            "create table threads ("
            "id text primary key, title text, preview text, rollout_path text, "
            "updated_at integer, archived integer, archived_at integer)"
        )
        conn.execute(
            "insert into threads values (?,?,?,?,?,?,?)",
            (thread_id, "current title", "current preview", None, 1, 0, None),
        )
        conn.commit()
        conn.close()
        (root / "sessions").mkdir()
        metadata_manifest = metadata_backup / ("metadata-manifest-'quote'" + "\\")
        metadata_manifest.write_text(
            json.dumps(
                {
                    **build_manifest_record_envelope(metadata_db, "thread_metadata_repair"),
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
            fixture_store_contract(module, metadata_db),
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
        metadata_db.unlink()

        session_backup = root / "session-backup"
        session_backup.mkdir()
        session_db = root / ("session-db-'quote'" + "\\" + ".sqlite")
        archived_rollout = (
            root / "archived_sessions" / "fixture-batch" / ("archived-rollout-'quote'" + "\\")
        )
        original_rollout = root / "sessions" / ("original-rollout-'quote'" + "\\")
        archived_rollout.parent.mkdir(parents=True)
        original_rollout.parent.mkdir(parents=True, exist_ok=True)
        archived_rollout.write_text("restore me\n", encoding="utf-8")
        conn = sqlite3.connect(session_db)
        create_sqlx_migration_table(conn)
        conn.execute(
            "create table threads ("
            "id text primary key, title text, preview text, rollout_path text, "
            "updated_at integer, archived integer, archived_at integer)"
        )
        conn.execute(
            "insert into threads values (?,?,?,?,?,?,?)",
            (thread_id, "title", "preview", str(archived_rollout), 1, 1, 123),
        )
        conn.commit()
        conn.close()
        session_manifest = session_backup / ("session-manifest-'quote'" + "\\")
        session_manifest.write_text(
            json.dumps(
                {
                    **build_manifest_record_envelope(session_db, "session_archive"),
                    "thread_id": thread_id,
                    "from": str(original_rollout),
                    "to": str(archived_rollout),
                    "bytes": archived_rollout.stat().st_size,
                    "old_archived": 0,
                    "new_archived": 1,
                    "old_archived_at": None,
                    "new_archived_at": 123,
                }
            )
            + "\n",
            encoding="utf-8",
        )
        module.write_session_restore_script(
            session_manifest,
            session_db,
            session_backup,
            fixture_store_contract(module, session_db),
        )
        session_restore = session_backup / "restore-sessions.py"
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


def assert_session_restore_round_trip_and_contract_drift(module) -> None:
    thread_id = "aaaaaaaa-aaaa-aaaa-aaaa-aaaaaaaaaaaa"

    def archive_fixture(root: Path):
        paths = make_fake_home(root)
        backup = root / "backup"
        conn = sqlite3.connect(paths["state_db"])
        original_row = conn.execute(
            "select rollout_path, archived, archived_at from threads where id=?",
            (thread_id,),
        ).fetchone()
        conn.close()
        original_payload = paths["rollout"].read_bytes()
        args = argparse.Namespace(
            apply=True,
            backup_only=False,
            details=False,
            wait_for_codex_exit=False,
            codex_home=str(paths["codex_home"]),
            backup_root=str(backup),
            archive_older_than_days=10,
            rotate_logs_above_mb=1000,
            thread_title_limit=120,
            thread_preview_limit=240,
            repair_thread_metadata_bloat=False,
            metadata_repair_only=False,
        )
        assert module.run(args) == 0
        records = [
            json.loads(line)
            for line in (backup / "moved-sessions.jsonl").read_text(encoding="utf-8").splitlines()
        ]
        assert records
        assert all(record["operation_kind"] == "session_archive" for record in records)
        assert all(record["completion_state"] == "completed" for record in records)
        assert all(record["source_contract"] == records[0]["source_contract"] for record in records)
        return paths, backup, records, original_row, original_payload

    with tempfile.TemporaryDirectory() as td:
        paths, backup, _records, original_row, original_payload = archive_fixture(Path(td))
        restore = backup / "restore-sessions.py"
        exec(restore.read_text(encoding="utf-8"), {"__name__": "__main__"})
        assert paths["rollout"].read_bytes() == original_payload
        conn = sqlite3.connect(paths["state_db"])
        restored_row = conn.execute(
            "select rollout_path, archived, archived_at from threads where id=?",
            (thread_id,),
        ).fetchone()
        conn.close()
        assert restored_row == original_row

    with tempfile.TemporaryDirectory() as td:
        root = Path(td)
        paths, backup, records, _original_row, _original_payload = archive_fixture(root)
        archived_rollout = Path(records[0]["to"])
        assert archived_rollout.is_file()
        paths["state_db"].unlink()
        paths["state_db"].write_bytes(b"drifted-contract")
        before = snapshot_tree(root)

        refusal_reason = None
        try:
            exec(
                (backup / "restore-sessions.py").read_text(encoding="utf-8"),
                {"__name__": "__main__"},
            )
        except SystemExit as exc:
            refusal_reason = str(exc)

        assert refusal_reason == "restore blocked: target_file_identity_changed"
        assert snapshot_tree(root) == before
        assert archived_rollout.is_file()


def assert_manifest_journal_boundaries(module) -> None:
    with tempfile.TemporaryDirectory() as td:
        root = Path(td)
        paths = make_fake_home(root)
        backup = root / "backup-journal-order"
        observations = []
        original_write = module.write_manifest_records_durably
        original_fsync = module.os.fsync
        original_replace = module.os.replace
        directory_fsync_count = 0
        durability_events = []

        def observe_replace(source, destination):
            original_replace(source, destination)
            durability_events.append("replace")

        def observe_fsync(file_descriptor):
            nonlocal directory_fsync_count
            original_fsync(file_descriptor)
            if stat.S_ISDIR(os.fstat(file_descriptor).st_mode):
                directory_fsync_count += 1
                durability_events.append("directory_fsync")

        def observe_write(manifest, records):
            before_directory_fsync = directory_fsync_count
            original_write(manifest, records)
            assert directory_fsync_count == before_directory_fsync + 1
            assert durability_events[-2:] == ["replace", "directory_fsync"]
            record = records[-1]
            restore_name = (
                "restore-thread-metadata.py"
                if manifest.name == "thread-metadata-repairs.jsonl"
                else "restore-sessions.py"
            )
            assert (backup / restore_name).is_file()
            conn = sqlite3.connect(paths["state_db"])
            if manifest.name == "thread-metadata-repairs.jsonl":
                current = conn.execute(
                    "select title, preview from threads where id=?",
                    (record["thread_id"],),
                ).fetchone()
                expected = (
                    (record["old_title"], record["old_preview"])
                    if record["completion_state"] == "prepared"
                    else (record["new_title"], record["new_preview"])
                )
                assert current == expected
            else:
                current = conn.execute(
                    "select rollout_path, archived, archived_at from threads where id=?",
                    (record["thread_id"],),
                ).fetchone()
                if record["completion_state"] == "prepared":
                    assert Path(record["from"]).is_file()
                    assert not Path(record["to"]).exists()
                    assert current[0] == record["from"] and current[1:] == (0, None)
                else:
                    assert not Path(record["from"]).exists()
                    assert Path(record["to"]).is_file()
                    assert current[0] == record["to"] and current[1] == 1 and current[2] is not None
            conn.close()
            observations.append((manifest.name, record["completion_state"]))

        module.os.fsync = observe_fsync
        module.os.replace = observe_replace
        module.write_manifest_records_durably = observe_write
        args = argparse.Namespace(
            apply=True,
            backup_only=False,
            details=False,
            wait_for_codex_exit=False,
            codex_home=str(paths["codex_home"]),
            backup_root=str(backup),
            archive_older_than_days=10,
            rotate_logs_above_mb=1000,
            thread_title_limit=120,
            thread_preview_limit=240,
            repair_thread_metadata_bloat=True,
            metadata_repair_only=False,
        )
        try:
            assert module.run(args) == 0
        finally:
            module.write_manifest_records_durably = original_write
            module.os.fsync = original_fsync
            module.os.replace = original_replace

        assert observations == [
            ("thread-metadata-repairs.jsonl", "prepared"),
            ("thread-metadata-repairs.jsonl", "completed"),
            ("moved-sessions.jsonl", "prepared"),
            ("moved-sessions.jsonl", "completed"),
        ]


def assert_prepared_journal_records_restore(module) -> None:
    with tempfile.TemporaryDirectory() as td:
        root = Path(td)
        fixture = make_generated_restore_fixture(module, root, "thread_metadata_repair")
        record = fixture.records[0]
        record["completion_state"] = "prepared"
        fixture.manifest.write_text(json.dumps(record) + "\n", encoding="utf-8")
        assert execute_restore_for_reason(fixture.restore) is None
        conn = sqlite3.connect(fixture.state_db)
        restored = conn.execute(
            "select title, preview from threads where id=?",
            (record["thread_id"],),
        ).fetchone()
        conn.close()
        assert restored == (record["old_title"], record["old_preview"])

    with tempfile.TemporaryDirectory() as td:
        root = Path(td)
        fixture = make_generated_restore_fixture(module, root, "session_archive")
        record = fixture.records[0]
        record["completion_state"] = "prepared"
        conn = sqlite3.connect(fixture.state_db)
        conn.execute(
            "update threads set rollout_path=?, archived=0, archived_at=NULL where id=?",
            (record["from"], record["thread_id"]),
        )
        conn.commit()
        conn.close()
        fixture.manifest.write_text(json.dumps(record) + "\n", encoding="utf-8")
        assert execute_restore_for_reason(fixture.restore) is None
        assert Path(record["from"]).is_file()
        assert not Path(record["to"]).exists()
        conn = sqlite3.connect(fixture.state_db)
        restored = conn.execute(
            "select rollout_path, archived, archived_at from threads where id=?",
            (record["thread_id"],),
        ).fetchone()
        conn.close()
        assert restored == (record["from"], 0, None)


def assert_generated_restore_refusal_matrix(module) -> None:
    scenarios = (
        ("mixed_contracts", "thread_metadata_repair", "restore blocked: manifest_contract_identity_mismatch"),
        ("wrong_operation", "thread_metadata_repair", "restore blocked: manifest_operation_mismatch"),
        ("incomplete_item", "thread_metadata_repair", "restore blocked: manifest_item_incomplete"),
        ("missing_fields", "thread_metadata_repair", "restore blocked: manifest_item_fields_missing"),
        (
            "missing_new_fields",
            "thread_metadata_repair",
            "restore blocked: manifest_item_fields_missing",
        ),
        ("missing_thread_row", "thread_metadata_repair", "restore blocked: thread_state_incompatible"),
        ("metadata_drift", "thread_metadata_repair", "restore blocked: thread_state_incompatible"),
        ("missing_archived_source", "session_archive", "restore blocked: archived_source_missing"),
        ("destination_collision", "session_archive", "restore blocked: destination_exists"),
        ("capability_drift", "thread_metadata_repair", "restore blocked: target_contract_incompatible"),
        ("rollout_escape", "session_archive", "restore blocked: target_contract_incompatible"),
        ("malformed_migration", "session_archive", "restore blocked: target_contract_incompatible"),
        ("path_traversal", "session_archive", "restore blocked: manifest_path_untrusted"),
        ("symlink_escape", "session_archive", "restore blocked: manifest_path_untrusted"),
        (
            "preview_column_mismatch",
            "thread_metadata_repair",
            "restore blocked: target_preview_column_incompatible",
        ),
    )
    for scenario, operation_kind, expected_reason in scenarios:
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            fixture = make_generated_restore_fixture(
                module,
                root,
                operation_kind,
                item_count=2 if scenario == "mixed_contracts" else 1,
            )
            records = fixture.records
            if scenario == "mixed_contracts":
                records[1]["source_contract"] = dict(records[1]["source_contract"])
                records[1]["source_contract"]["inode"] += 1
            elif scenario == "wrong_operation":
                records[0]["operation_kind"] = "session_archive"
            elif scenario == "incomplete_item":
                records[0]["completion_state"] = "unknown"
            elif scenario == "missing_fields":
                records[0].pop("thread_id")
            elif scenario == "missing_new_fields":
                records[0].pop("new_title")
                records[0].pop("new_preview")
            elif scenario == "missing_thread_row":
                conn = sqlite3.connect(fixture.state_db)
                conn.execute("delete from threads where id=?", (records[0]["thread_id"],))
                conn.commit()
                conn.close()
            elif scenario == "metadata_drift":
                conn = sqlite3.connect(fixture.state_db)
                conn.execute(
                    "update threads set title=?, preview=? where id=?",
                    ("drifted title", "drifted preview", records[0]["thread_id"]),
                )
                conn.commit()
                conn.close()
            elif scenario == "missing_archived_source":
                Path(records[0]["to"]).unlink()
            elif scenario == "destination_collision":
                Path(records[0]["from"]).write_bytes(b"collision")
            elif scenario == "capability_drift":
                before_inode = fixture.state_db.stat().st_ino
                conn = sqlite3.connect(fixture.state_db)
                conn.execute("alter table threads drop column preview")
                conn.commit()
                conn.close()
                assert fixture.state_db.stat().st_ino == before_inode
            elif scenario == "rollout_escape":
                escaped_rollout = root / "escaped-rollout.jsonl"
                escaped_rollout.write_bytes(b"escape")
                conn = sqlite3.connect(fixture.state_db)
                conn.execute(
                    "insert into threads values (?,?,?,?,?,?,?)",
                    (
                        "99999999-0000-0000-0000-000000000000",
                        "title",
                        "preview",
                        str(escaped_rollout),
                        1,
                        0,
                        None,
                    ),
                )
                conn.commit()
                conn.close()
            elif scenario == "malformed_migration":
                conn = sqlite3.connect(fixture.state_db)
                conn.execute("update _sqlx_migrations set version=40.5")
                conn.commit()
                conn.close()
            elif scenario == "path_traversal":
                records[0]["from"] = str(fixture.sessions_root / ".." / "escape.jsonl")
            elif scenario == "symlink_escape":
                outside = root / "outside"
                outside.mkdir()
                escaped_source = outside / "escape.jsonl"
                escaped_source.write_bytes(b"session-0")
                linked_parent = root / "archived_sessions" / "linked"
                linked_parent.symlink_to(outside, target_is_directory=True)
                records[0]["to"] = str(linked_parent / escaped_source.name)
            elif scenario == "preview_column_mismatch":
                records[0]["preview_column"] = "first_user_message"

            fixture.manifest.write_text(
                "".join(json.dumps(record) + "\n" for record in records),
                encoding="utf-8",
            )
            before = snapshot_tree(root)
            reason = execute_restore_for_reason(fixture.restore)
            assert reason == expected_reason, (scenario, reason)
            assert snapshot_tree(root) == before, scenario


def assert_originating_mutations_reject_post_selection_changes(module) -> None:
    def payload_snapshot(root: Path):
        return {
            entry.relative_path: (entry.kind, entry.payload, entry.children)
            for entry in iter_tree_entries(root)
        }

    for mutation_kind in ("drift", "delete"):
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            paths = make_fake_home(root)
            backup = root / f"backup-metadata-{mutation_kind}"
            backup.mkdir()
            contract = module.discover_store_contract(paths["codex_home"])
            conn = sqlite3.connect(paths["state_db"])
            original_generator = module.write_thread_metadata_restore_script
            injected_snapshot = None
            injected_database = None

            def generate_then_mutate(*args, **kwargs):
                nonlocal injected_snapshot, injected_database
                original_generator(*args, **kwargs)
                mutation_conn = sqlite3.connect(paths["state_db"])
                if mutation_kind == "delete":
                    mutation_conn.execute("delete from threads")
                else:
                    mutation_conn.execute(
                        "update threads set title=?, preview=?",
                        ("post-selection drift", "post-selection drift"),
                    )
                mutation_conn.commit()
                mutation_conn.close()
                injected_snapshot = payload_snapshot(root)
                injected_database = paths["state_db"].read_bytes()

            module.write_thread_metadata_restore_script = generate_then_mutate
            refused = False
            try:
                module.repair_thread_metadata_bloat(
                    conn,
                    paths["state_db"],
                    backup,
                    contract,
                    module.state_mutation_columns(contract),
                    apply=True,
                    details=False,
                    title_limit=120,
                    preview_limit=240,
                )
            except RuntimeError as exc:
                refused = str(exc) == "thread metadata repair row state changed"
            finally:
                module.write_thread_metadata_restore_script = original_generator
                conn.close()

            assert refused
            assert payload_snapshot(root) == injected_snapshot
            assert paths["state_db"].read_bytes() == injected_database
            assert not (backup / "thread-metadata-repairs.jsonl").exists()

    for mutation_kind in ("drift", "delete"):
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            paths = make_fake_home(root)
            backup = root / f"backup-session-{mutation_kind}"
            backup.mkdir()
            conn = sqlite3.connect(paths["state_db"])
            selected_pins = module.load_pinned_thread_ids(paths["codex_home"])
            contract = module.discover_store_contract(paths["codex_home"])
            candidates = module.active_session_candidates(
                conn,
                selected_pins.pinned_thread_ids,
                paths["codex_home"] / "sessions",
                10,
                module.state_mutation_columns(contract),
            )
            original_pin_loader = module.load_pinned_thread_ids
            pin_read_count = 0
            injected_snapshot = None
            injected_database = None

            def mutate_on_per_item_pin_read(codex_home):
                nonlocal pin_read_count, injected_snapshot, injected_database
                pin_read_count += 1
                if pin_read_count == 2:
                    mutation_conn = sqlite3.connect(paths["state_db"])
                    if mutation_kind == "delete":
                        mutation_conn.execute("delete from threads")
                    else:
                        mutation_conn.execute(
                            "update threads set rollout_path=?",
                            (str(root / "post-selection-drift.jsonl"),),
                        )
                    mutation_conn.commit()
                    mutation_conn.close()
                    injected_snapshot = payload_snapshot(root)
                    injected_database = paths["state_db"].read_bytes()
                return original_pin_loader(codex_home)

            module.load_pinned_thread_ids = mutate_on_per_item_pin_read
            refused = False
            try:
                module.archive_sessions(
                    conn,
                    candidates,
                    selected_pins,
                    paths["codex_home"],
                    paths["state_db"],
                    backup,
                    contract,
                    module.state_mutation_columns(contract),
                    "fixture",
                    True,
                    False,
                )
            except RuntimeError as exc:
                refused = str(exc) == "session archive row state changed"
            finally:
                module.load_pinned_thread_ids = original_pin_loader
                conn.close()

            assert refused and pin_read_count == 2
            assert payload_snapshot(root) == injected_snapshot
            assert paths["state_db"].read_bytes() == injected_database
            assert paths["rollout"].is_file()
            assert not (backup / "moved-sessions.jsonl").exists()


def assert_session_archive_rejects_nested_destination_symlink(module) -> None:
    with tempfile.TemporaryDirectory() as td:
        root = Path(td)
        paths = make_fake_home(root)
        backup = root / "backup-nested-symlink"
        backup.mkdir()
        archive_root = (
            paths["codex_home"]
            / "archived_sessions"
            / "keep-codex-fast-fixture"
        )
        archive_root.mkdir(parents=True)
        outside = root / "outside"
        outside.mkdir()
        nested = archive_root / "2026"
        nested.symlink_to(outside, target_is_directory=True)

        conn = sqlite3.connect(paths["state_db"])
        selected_pins = module.load_pinned_thread_ids(paths["codex_home"])
        contract = module.discover_store_contract(paths["codex_home"])
        candidates = module.active_session_candidates(
            conn,
            selected_pins.pinned_thread_ids,
            paths["codex_home"] / "sessions",
            10,
            module.state_mutation_columns(
                module.discover_store_contract(paths["codex_home"])
            ),
        )
        before = snapshot_tree(root)
        refused = False
        try:
            module.archive_sessions(
                conn,
                candidates,
                selected_pins,
                paths["codex_home"],
                paths["state_db"],
                backup,
                contract,
                module.state_mutation_columns(contract),
                "fixture",
                True,
                False,
            )
        except RuntimeError as exc:
            refused = str(exc) == "session archive destination already exists"
        conn.close()

        assert refused
        assert snapshot_tree(root) == before
        assert not any(outside.iterdir())


def assert_generated_restore_rejects_post_validation_row_changes(module) -> None:
    scenarios = (
        ("thread_metadata_repair", "drift"),
        ("thread_metadata_repair", "delete"),
        ("session_archive", "drift"),
        ("session_archive", "delete"),
    )
    for operation_kind, mutation_kind in scenarios:
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            fixture = make_generated_restore_fixture(module, root, operation_kind)
            record = fixture.records[0]
            original_connect = sqlite3.connect
            injected_snapshot = None
            injected = False

            def connect_with_injection(database, *args, **kwargs):
                nonlocal injected, injected_snapshot
                if not injected and "mode=rw" in str(database):
                    injected = True
                    mutation_conn = original_connect(fixture.state_db)
                    if mutation_kind == "delete":
                        mutation_conn.execute(
                            "delete from threads where id=?",
                            (record["thread_id"],),
                        )
                    elif operation_kind == "thread_metadata_repair":
                        mutation_conn.execute(
                            "update threads set title=?, preview=? where id=?",
                            ("post-validation drift", "post-validation drift", record["thread_id"]),
                        )
                    else:
                        mutation_conn.execute(
                            "update threads set archived=0 where id=?",
                            (record["thread_id"],),
                        )
                    mutation_conn.commit()
                    mutation_conn.close()
                    injected_snapshot = snapshot_tree(root)
                return original_connect(database, *args, **kwargs)

            sqlite3.connect = connect_with_injection
            try:
                reason = execute_restore_for_reason(fixture.restore)
            finally:
                sqlite3.connect = original_connect

            assert injected
            assert reason == "restore blocked: thread_state_incompatible"
            assert snapshot_tree(root) == injected_snapshot


def assert_session_archive_rejects_symlink_boundaries(module) -> None:
    with tempfile.TemporaryDirectory() as td:
        root = Path(td)
        paths = make_fake_home(root)
        conn = sqlite3.connect(paths["state_db"])
        selected_pins = module.load_pinned_thread_ids(paths["codex_home"])
        contract = module.discover_store_contract(paths["codex_home"])
        candidates = module.active_session_candidates(
            conn,
            selected_pins.pinned_thread_ids,
            paths["codex_home"] / "sessions",
            10,
            module.state_mutation_columns(
                module.discover_store_contract(paths["codex_home"])
            ),
        )
        assert len(candidates) == 1
        target = paths["rollout"].with_name("rollout-target.jsonl")
        paths["rollout"].replace(target)
        paths["rollout"].symlink_to(target)
        before = snapshot_tree(root)
        refused = False
        try:
            module.archive_sessions(
                conn,
                candidates,
                selected_pins,
                paths["codex_home"],
                paths["state_db"],
                root / "backup-symlink-source",
                contract,
                module.state_mutation_columns(contract),
                "fixture",
                True,
                False,
            )
        except RuntimeError as exc:
            refused = str(exc) == "session archive source is untrusted"
        conn.close()
        assert refused
        assert snapshot_tree(root) == before

    with tempfile.TemporaryDirectory() as td:
        root = Path(td)
        paths = make_fake_home(root)
        external_archive = root / "external-archive"
        external_archive.mkdir()
        archive_parent = paths["codex_home"] / "archived_sessions"
        archive_parent.symlink_to(external_archive, target_is_directory=True)
        conn = sqlite3.connect(paths["state_db"])
        selected_pins = module.load_pinned_thread_ids(paths["codex_home"])
        contract = module.discover_store_contract(paths["codex_home"])
        candidates = module.active_session_candidates(
            conn,
            selected_pins.pinned_thread_ids,
            paths["codex_home"] / "sessions",
            10,
            module.state_mutation_columns(
                module.discover_store_contract(paths["codex_home"])
            ),
        )
        before = snapshot_tree(root)
        refused = False
        try:
            module.archive_sessions(
                conn,
                candidates,
                selected_pins,
                paths["codex_home"],
                paths["state_db"],
                root / "backup-symlink-root",
                contract,
                module.state_mutation_columns(contract),
                "fixture",
                True,
                False,
            )
        except RuntimeError as exc:
            refused = str(exc) == "session archive root is untrusted"
        conn.close()
        assert refused
        assert snapshot_tree(root) == before

    with tempfile.TemporaryDirectory() as td:
        root = Path(td)
        fixture = make_generated_restore_fixture(module, root, "session_archive")
        archive_parent = root / "archived_sessions"
        external_archive = root / "external-archive"
        archive_parent.replace(external_archive)
        archive_parent.symlink_to(external_archive, target_is_directory=True)
        before = snapshot_tree(root)
        reason = execute_restore_for_reason(fixture.restore)
        assert reason == "restore blocked: manifest_path_untrusted"
        assert snapshot_tree(root) == before


def assert_metadata_restore_already_restored_is_noop(module) -> None:
    with tempfile.TemporaryDirectory() as td:
        root = Path(td)
        fixture = make_generated_restore_fixture(module, root, "thread_metadata_repair")
        record = fixture.records[0]
        conn = sqlite3.connect(fixture.state_db)
        conn.execute(
            "update threads set title=?, preview=? where id=?",
            (record["old_title"], record["old_preview"], record["thread_id"]),
        )
        conn.commit()
        conn.close()

        before = snapshot_tree(root)
        assert execute_restore_for_reason(fixture.restore) is None
        assert snapshot_tree(root) == before


def assert_generated_restore_rejects_uniform_contract_tampering(module) -> None:
    with tempfile.TemporaryDirectory() as td:
        root = Path(td)
        fixture = make_generated_restore_fixture(module, root, "session_archive")
        record = fixture.records[0]
        trusted_contract = dict(record["source_contract"])

        alternate_sessions_root = root / "plugins"
        alternate_sessions_root.mkdir()
        alternate_original = alternate_sessions_root / "rollout.jsonl"
        alternate_archive = root / "archived_sessions" / "alternate" / "rollout.jsonl"
        alternate_archive.parent.mkdir(parents=True)
        alternate_archive.write_bytes(b"session-0")

        altered_contract = dict(trusted_contract)
        altered_contract["sessions_root"] = str(alternate_sessions_root.resolve())
        record["source_contract"] = altered_contract
        record["from"] = str(alternate_original)
        record["to"] = str(alternate_archive)
        fixture.manifest.write_text(json.dumps(record) + "\n", encoding="utf-8")

        generated_text = fixture.restore.read_text(encoding="utf-8")
        assert repr(trusted_contract) in generated_text
        assert repr(altered_contract) not in generated_text

        before = snapshot_tree(root)
        reason = execute_restore_for_reason(fixture.restore)
        assert reason == "restore blocked: manifest_contract_identity_mismatch"
        assert snapshot_tree(root) == before


def assert_restore_helpers_precede_manifest_boundaries(module) -> None:
    for operation_kind in ("thread_metadata_repair", "session_archive"):
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            paths = make_fake_home(root)
            backup = root / f"backup-{operation_kind}"
            backup.mkdir()
            contract = module.discover_store_contract(paths["codex_home"])
            conn = sqlite3.connect(paths["state_db"])
            before_row = conn.execute(
                "select title, preview, rollout_path, archived, archived_at from threads"
            ).fetchone()
            original_write = module.write_manifest_records_durably

            def fail_manifest_write(_manifest, _records):
                raise OSError("injected manifest write failure")

            module.write_manifest_records_durably = fail_manifest_write
            failed = False
            try:
                if operation_kind == "thread_metadata_repair":
                    restore = backup / "restore-thread-metadata.py"
                    module.repair_thread_metadata_bloat(
                        conn,
                        paths["state_db"],
                        backup,
                        contract,
                        module.state_mutation_columns(contract),
                        apply=True,
                        details=False,
                        title_limit=120,
                        preview_limit=240,
                    )
                else:
                    restore = backup / "restore-sessions.py"
                    selected_pins = module.load_pinned_thread_ids(paths["codex_home"])
                    candidates = module.active_session_candidates(
                        conn,
                        selected_pins.pinned_thread_ids,
                    paths["codex_home"] / "sessions",
                    10,
                    module.state_mutation_columns(
                        module.discover_store_contract(paths["codex_home"])
                    ),
                    )
                    module.archive_sessions(
                        conn,
                        candidates,
                        selected_pins,
                        paths["codex_home"],
                        paths["state_db"],
                        backup,
                contract,
                module.state_mutation_columns(contract),
                "fixture",
                        True,
                        False,
                    )
            except OSError as exc:
                failed = str(exc) == "injected manifest write failure"
            finally:
                module.write_manifest_records_durably = original_write

            assert failed and restore.is_file()
            after_row = conn.execute(
                "select title, preview, rollout_path, archived, archived_at from threads"
            ).fetchone()
            conn.close()
            assert after_row == before_row
            assert paths["rollout"].is_file()


def assert_session_archive_preflights_complete_batch(module) -> None:
    with tempfile.TemporaryDirectory() as td:
        root = Path(td)
        paths = make_fake_home(root)
        second_id = "bbbbbbbb-bbbb-bbbb-bbbb-bbbbbbbbbbbb"
        second_rollout = paths["codex_home"] / "sessions" / "2025" / "01" / "second.jsonl"
        second_rollout.parent.mkdir(parents=True, exist_ok=True)
        second_rollout.write_bytes(b"second-session")
        old_timestamp = int(time.time()) - 60 * 60 * 24 * 60
        conn = sqlite3.connect(paths["state_db"])
        conn.execute(
            "insert into threads values (?,?,?,?,?,?,?,?,?)",
            (
                second_id,
                "second",
                "preview",
                "preview",
                str(second_rollout),
                str(root),
                old_timestamp,
                None,
                0,
            ),
        )
        conn.commit()
        selected_pins = module.load_pinned_thread_ids(paths["codex_home"])
        contract = module.discover_store_contract(paths["codex_home"])
        mutation_columns = module.state_mutation_columns(contract)
        candidates = module.active_session_candidates(
            conn,
            selected_pins.pinned_thread_ids,
            paths["codex_home"] / "sessions",
            10,
            mutation_columns,
        )
        assert len(candidates) == 2
        collision_candidate = candidates[-1]
        collision = (
            paths["codex_home"]
            / "archived_sessions"
            / "keep-codex-fast-fixture"
            / collision_candidate.relative
        )
        collision.parent.mkdir(parents=True, exist_ok=True)
        collision.write_bytes(b"collision")
        before_rows = conn.execute(
            "select id, rollout_path, archived, archived_at from threads order by id"
        ).fetchall()

        refused = False
        try:
            module.archive_sessions(
                conn,
                candidates,
                selected_pins,
                paths["codex_home"],
                paths["state_db"],
                root / "backup-preflight",
                contract,
                mutation_columns,
                "fixture",
                True,
                False,
            )
        except RuntimeError as exc:
            refused = str(exc) == "session archive destination already exists"

        after_rows = conn.execute(
            "select id, rollout_path, archived, archived_at from threads order by id"
        ).fetchall()
        conn.close()
        assert refused
        assert before_rows == after_rows
        assert paths["rollout"].is_file() and second_rollout.is_file()


def assert_wal_only_session_restore_succeeds(module) -> None:
    with tempfile.TemporaryDirectory() as td:
        root = Path(td)
        fixture = make_generated_restore_fixture(module, root, "session_archive")
        record = fixture.records[0]
        writer = sqlite3.connect(fixture.state_db)
        assert writer.execute("pragma journal_mode=wal").fetchone()[0] == "wal"
        writer.execute("pragma wal_autocheckpoint=0")
        writer.execute(
            "update threads set rollout_path=?, archived=0, archived_at=NULL where id=?",
            (record["from"], record["thread_id"]),
        )
        writer.commit()
        writer.execute("pragma wal_checkpoint(truncate)")
        writer.execute(
            "update threads set rollout_path=?, archived=1, archived_at=123 where id=?",
            (record["to"], record["thread_id"]),
        )
        writer.commit()
        wal = Path(f"{fixture.state_db}-wal")
        assert wal.is_file() and wal.stat().st_size > 0

        assert execute_restore_for_reason(fixture.restore) is None
        assert Path(record["from"]).read_bytes() == b"session-0"
        assert not Path(record["to"]).exists()
        restored = writer.execute(
            "select rollout_path, archived, archived_at from threads where id=?",
            (record["thread_id"],),
        ).fetchone()
        assert restored == (record["from"], 0, None)
        writer.close()


def assert_session_restore_kill_points_converge(module) -> None:
    scenarios = (
        ("after_first_move", 1, 0),
        ("after_second_move", 2, 0),
        ("after_first_staged_update", 2, 1),
        ("after_second_staged_update", 2, 2),
        ("immediately_after_commit", 2, None),
    )
    for scenario, moved_count, staged_update_count in scenarios:
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            fixture = make_generated_restore_fixture(
                module,
                root,
                "session_archive",
                item_count=2,
            )
            records = fixture.records
            for record in records[:moved_count]:
                Path(record["from"]).parent.mkdir(parents=True, exist_ok=True)
                os.replace(record["to"], record["from"])

            if staged_update_count:
                conn = sqlite3.connect(fixture.state_db)
                conn.execute("begin")
                for record in records[:staged_update_count]:
                    conn.execute(
                        "update threads set rollout_path=?, archived=0, archived_at=NULL where id=?",
                        (record["from"], record["thread_id"]),
                    )
                conn.close()
            elif staged_update_count is None:
                conn = sqlite3.connect(fixture.state_db)
                for record in records:
                    conn.execute(
                        "update threads set rollout_path=?, archived=0, archived_at=NULL where id=?",
                        (record["from"], record["thread_id"]),
                    )
                conn.commit()
                conn.close()

            assert execute_restore_for_reason(fixture.restore) is None, scenario
            for record in records:
                assert Path(record["from"]).is_file(), scenario
                assert not Path(record["to"]).exists(), scenario
            conn = sqlite3.connect(fixture.state_db)
            rows = conn.execute(
                "select id, rollout_path, archived, archived_at from threads order by id"
            ).fetchall()
            conn.close()
            assert rows == [
                (record["thread_id"], record["from"], 0, None)
                for record in records
            ], scenario

            before_rerun = snapshot_tree(root)
            assert execute_restore_for_reason(fixture.restore) is None, scenario
            assert snapshot_tree(root) == before_rerun, scenario


def assert_archive_directory_hierarchy_is_durable_before_commit(module) -> None:
    class TrackingConnection(sqlite3.Connection):
        def commit(self):
            events.append(("commit", None))
            return super().commit()

    with tempfile.TemporaryDirectory() as td:
        root = Path(td)
        paths = make_fake_home(root)
        backup = root / "backup-hierarchy-order"
        backup.mkdir()
        events = []
        conn = sqlite3.connect(paths["state_db"], factory=TrackingConnection)
        selected_pins = module.load_pinned_thread_ids(paths["codex_home"])
        contract = module.discover_store_contract(paths["codex_home"])
        candidates = module.active_session_candidates(
            conn,
            selected_pins.pinned_thread_ids,
            paths["codex_home"] / "sessions",
            10,
            module.state_mutation_columns(
                module.discover_store_contract(paths["codex_home"])
            ),
        )
        assert len(candidates) == 1
        archive_root = paths["codex_home"] / "archived_sessions" / "keep-codex-fast-ordering"
        expected_directories = [
            archive_root.parent,
            archive_root,
            archive_root / "2026",
            archive_root / "2026" / "01",
            archive_root / "2026" / "01" / "01",
        ]
        assert all(not path.exists() for path in expected_directories)

        original_mkdir = Path.mkdir
        original_fsync_parent = module.fsync_parent_directory
        original_replace = module.os.replace

        def tracked_mkdir(path, *args, **kwargs):
            result = original_mkdir(path, *args, **kwargs)
            if path in expected_directories:
                events.append(("mkdir", path))
            return result

        def tracked_fsync_parent(path):
            if path in expected_directories:
                events.append(("directory_entry_fsync", path))
            return original_fsync_parent(path)

        def tracked_replace(source, destination):
            if Path(source) == paths["rollout"]:
                events.append(("rollout_replace", Path(destination)))
            return original_replace(source, destination)

        Path.mkdir = tracked_mkdir
        module.fsync_parent_directory = tracked_fsync_parent
        module.os.replace = tracked_replace
        try:
            result = module.archive_sessions(
                conn,
                candidates,
                selected_pins,
                paths["codex_home"],
                paths["state_db"],
                backup,
                contract,
                module.state_mutation_columns(contract),
                "ordering",
                True,
                False,
            )
        finally:
            Path.mkdir = original_mkdir
            module.fsync_parent_directory = original_fsync_parent
            module.os.replace = original_replace
            conn.close()

        assert result.archived_count == 1
        hierarchy_events = [
            event for event in events
            if event[0] in {"mkdir", "directory_entry_fsync"}
        ]
        assert hierarchy_events == [
            event
            for path in expected_directories
            for event in (("mkdir", path), ("directory_entry_fsync", path))
        ]
        replace_index = next(index for index, event in enumerate(events) if event[0] == "rollout_replace")
        commit_index = next(index for index, event in enumerate(events) if event[0] == "commit")
        assert all(
            events.index(("directory_entry_fsync", path)) < replace_index
            for path in expected_directories
        )
        assert replace_index < commit_index


def assert_old_session_refresh_latches_same_inode_capability_drift(module) -> None:
    with tempfile.TemporaryDirectory() as td:
        root = Path(td)
        paths = make_fake_home(root)
        backup = root / "backup-capability-drift"
        args = argparse.Namespace(
            apply=True,
            backup_only=False,
            details=False,
            wait_for_codex_exit=False,
            codex_home=str(paths["codex_home"]),
            backup_root=str(backup),
            archive_older_than_days=10,
            rotate_logs_above_mb=1000,
            thread_title_limit=120,
            thread_preview_limit=240,
            repair_thread_metadata_bloat=False,
            metadata_repair_only=False,
        )
        original_refresh = module.refresh_phase_authority
        initial_inode = paths["state_db"].stat().st_ino
        rollout_before = paths["rollout"].read_bytes()
        drift_injected = False

        def refresh_with_capability_drift(phase, *refresh_args, **refresh_kwargs):
            nonlocal drift_injected
            if phase == "old_session_archive" and not drift_injected:
                drift_injected = True
                drift = sqlite3.connect(paths["state_db"])
                drift.execute("alter table threads drop column preview")
                drift.commit()
                drift.close()
                assert paths["state_db"].stat().st_ino == initial_inode
            return original_refresh(phase, *refresh_args, **refresh_kwargs)

        module.refresh_phase_authority = refresh_with_capability_drift
        output = io.StringIO()
        try:
            with contextlib.redirect_stdout(output):
                assert module.run(args) == 0
        finally:
            module.refresh_phase_authority = original_refresh

        assert drift_injected
        text = output.getvalue()
        assert (
            "mutation_phase_blocked phase=old_session_archive "
            "reason=old_session_archive_writer_or_state_changed"
        ) in text
        assert paths["rollout"].read_bytes() == rollout_before
        assert not (paths["codex_home"] / "archived_sessions").exists()
        assert not (backup / "moved-sessions.jsonl").exists()
        check = sqlite3.connect(paths["state_db"])
        row = check.execute(
            "select rollout_path, archived, archived_at from threads"
        ).fetchone()
        check.close()
        assert row == (str(paths["rollout"]), 0, None)


def assert_contract_selected_columns_ignore_wrong_affinity_siblings(module) -> None:
    with tempfile.TemporaryDirectory() as td:
        root = Path(td)
        paths = make_fake_home(root)
        backup = root / "backup-preview-affinity"
        backup.mkdir()
        wrong_preview = b"wrong-affinity-preview"
        original_fallback = "F" * 300
        conn = sqlite3.connect(paths["state_db"])
        conn.execute("drop table threads")
        conn.execute(
            "create table threads ("
            "id text primary key, title text, preview blob, first_user_message text, "
            "rollout_path text, updated_at integer, archived integer, archived_at integer)"
        )
        conn.execute(
            "insert into threads values (?,?,?,?,?,?,?,?)",
            (
                "aaaaaaaa-aaaa-aaaa-aaaa-aaaaaaaaaaaa",
                "title",
                sqlite3.Binary(wrong_preview),
                original_fallback,
                str(paths["rollout"]),
                1,
                0,
                None,
            ),
        )
        conn.commit()
        contract = module.discover_store_contract(paths["codex_home"])
        assert contract.supported
        mutation_columns = module.state_mutation_columns(contract)
        assert mutation_columns.preview == "first_user_message"

        module.repair_thread_metadata_bloat(
            conn,
            paths["state_db"],
            backup,
            contract,
            mutation_columns,
            apply=True,
            details=False,
            title_limit=120,
            preview_limit=240,
        )
        repaired = conn.execute(
            "select preview, first_user_message from threads"
        ).fetchone()
        conn.close()
        assert repaired[0] == wrong_preview
        assert len(repaired[1]) == 240

        record = json.loads(
            (backup / "thread-metadata-repairs.jsonl").read_text(encoding="utf-8")
        )
        assert record["preview_column"] == "first_user_message"
        assert execute_restore_for_reason(backup / "restore-thread-metadata.py") is None
        check = sqlite3.connect(paths["state_db"])
        restored = check.execute(
            "select preview, first_user_message from threads"
        ).fetchone()
        check.close()
        assert restored == (wrong_preview, original_fallback)

    with tempfile.TemporaryDirectory() as td:
        root = Path(td)
        paths = make_fake_home(root)
        backup = root / "backup-marker-affinity"
        backup.mkdir()
        wrong_marker = "wrong-affinity-marker"
        conn = sqlite3.connect(paths["state_db"])
        conn.execute("drop table threads")
        conn.execute(
            "create table threads ("
            "id text primary key, title text, preview text, rollout_path text, "
            "updated_at integer, archived text, archived_at integer)"
        )
        conn.execute(
            "insert into threads values (?,?,?,?,?,?,?)",
            (
                "aaaaaaaa-aaaa-aaaa-aaaa-aaaaaaaaaaaa",
                "title",
                "preview",
                str(paths["rollout"]),
                1,
                wrong_marker,
                None,
            ),
        )
        conn.commit()
        selected_pins = module.load_pinned_thread_ids(paths["codex_home"])
        contract = module.discover_store_contract(paths["codex_home"])
        assert contract.supported
        mutation_columns = module.state_mutation_columns(contract)
        assert mutation_columns.archive_markers == ("archived_at",)
        candidates = module.active_session_candidates(
            conn,
            selected_pins.pinned_thread_ids,
            paths["codex_home"] / "sessions",
            10,
            mutation_columns,
        )
        assert len(candidates) == 1

        result = module.archive_sessions(
            conn,
            candidates,
            selected_pins,
            paths["codex_home"],
            paths["state_db"],
            backup,
            contract,
            mutation_columns,
            "marker-affinity",
            True,
            False,
        )
        assert result.archived_count == 1
        archived = conn.execute(
            "select archived, archived_at from threads"
        ).fetchone()
        conn.close()
        assert archived[0] == wrong_marker
        assert isinstance(archived[1], int)

        record = json.loads((backup / "moved-sessions.jsonl").read_text(encoding="utf-8"))
        assert record["old_archived"] is None
        assert record["new_archived"] is None
        assert execute_restore_for_reason(backup / "restore-sessions.py") is None
        check = sqlite3.connect(paths["state_db"])
        restored = check.execute(
            "select rollout_path, archived, archived_at from threads"
        ).fetchone()
        check.close()
        assert restored == (str(paths["rollout"]), wrong_marker, None)
        assert paths["rollout"].is_file()


def assert_nullable_metadata_journals_and_restore(module) -> None:
    scenarios = (
        ("title", "T" * 180, None),
        ("preview", None, "P" * 300),
    )
    for label, original_title, original_preview in scenarios:
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            paths = make_fake_home(root)
            backup = root / f"backup-nullable-{label}"
            backup.mkdir()
            conn = sqlite3.connect(paths["state_db"])
            conn.execute(
                "update threads set title=?, preview=?",
                (original_title, original_preview),
            )
            conn.commit()
            contract = module.discover_store_contract(paths["codex_home"])
            module.repair_thread_metadata_bloat(
                conn,
                paths["state_db"],
                backup,
                contract,
                module.state_mutation_columns(contract),
                apply=True,
                details=False,
                title_limit=120,
                preview_limit=240,
            )
            conn.close()

            manifest = backup / "thread-metadata-repairs.jsonl"
            record = json.loads(manifest.read_text(encoding="utf-8"))
            assert record["completion_state"] == "completed"
            assert record["old_title"] == original_title
            assert record["old_preview"] == original_preview
            assert record["new_title"] is None if original_title is None else len(record["new_title"]) == 120
            assert record["new_preview"] is None if original_preview is None else len(record["new_preview"]) == 240

            check = sqlite3.connect(paths["state_db"])
            repaired = check.execute("select title, preview from threads").fetchone()
            check.close()
            assert repaired == (record["new_title"], record["new_preview"])

            record["completion_state"] = "prepared"
            manifest.write_text(json.dumps(record) + "\n", encoding="utf-8")
            assert execute_restore_for_reason(backup / "restore-thread-metadata.py") is None
            check = sqlite3.connect(paths["state_db"])
            restored = check.execute("select title, preview from threads").fetchone()
            check.close()
            assert restored == (original_title, original_preview)

            check = sqlite3.connect(paths["state_db"])
            check.execute(
                "update threads set title=?, preview=?",
                (record["new_title"], record["new_preview"]),
            )
            check.commit()
            check.close()
            record["completion_state"] = "completed"
            manifest.write_text(json.dumps(record) + "\n", encoding="utf-8")
            assert execute_restore_for_reason(backup / "restore-thread-metadata.py") is None
            check = sqlite3.connect(paths["state_db"])
            completed_restored = check.execute("select title, preview from threads").fetchone()
            check.close()
            assert completed_restored == (original_title, original_preview)


def assert_nullable_archive_markers_round_trip(module) -> None:
    with tempfile.TemporaryDirectory() as td:
        root = Path(td)
        paths = make_fake_home(root)
        backup = root / "backup-nullable-markers"
        backup.mkdir()
        conn = sqlite3.connect(paths["state_db"])
        conn.execute("update threads set archived=NULL, archived_at=NULL")
        conn.commit()
        selected_pins = module.load_pinned_thread_ids(paths["codex_home"])
        contract = module.discover_store_contract(paths["codex_home"])
        candidates = module.active_session_candidates(
            conn,
            selected_pins.pinned_thread_ids,
            paths["codex_home"] / "sessions",
            10,
            module.state_mutation_columns(
                module.discover_store_contract(paths["codex_home"])
            ),
        )
        assert len(candidates) == 1
        assert candidates[0].selected_archived is None
        assert candidates[0].selected_archived_at is None

        result = module.archive_sessions(
            conn,
            candidates,
            selected_pins,
            paths["codex_home"],
            paths["state_db"],
            backup,
            contract,
            module.state_mutation_columns(contract),
            "nullable-markers",
            True,
            False,
        )
        conn.close()
        assert result.archived_count == 1

        manifest = backup / "moved-sessions.jsonl"
        record = json.loads(manifest.read_text(encoding="utf-8"))
        assert record["completion_state"] == "completed"
        assert record["old_archived"] is None
        assert record["old_archived_at"] is None
        assert record["new_archived"] == 1
        assert isinstance(record["new_archived_at"], int)

        record["completion_state"] = "prepared"
        manifest.write_text(json.dumps(record) + "\n", encoding="utf-8")
        assert execute_restore_for_reason(backup / "restore-sessions.py") is None

        check = sqlite3.connect(paths["state_db"])
        restored = check.execute(
            "select rollout_path, archived, archived_at from threads"
        ).fetchone()
        check.close()
        assert restored == (str(paths["rollout"]), None, None)
        assert paths["rollout"].is_file()
        assert not Path(record["to"]).exists()


def assert_atomic_session_moves_are_durable_and_same_device(module) -> None:
    with tempfile.TemporaryDirectory() as td:
        root = Path(td)
        source = root / "source" / "rollout.jsonl"
        destination = root / "destination" / source.name
        source.parent.mkdir()
        destination.parent.mkdir()
        source.write_bytes(b"atomic-move")
        original_stat = Path.stat

        class DeviceMismatch:
            def __init__(self, value):
                self._value = value
                self.st_dev = value.st_dev + 1

            def __getattr__(self, name):
                return getattr(self._value, name)

        def stat_with_device_mismatch(path, *args, **kwargs):
            value = original_stat(path, *args, **kwargs)
            if path == destination.parent:
                return DeviceMismatch(value)
            return value

        Path.stat = stat_with_device_mismatch
        try:
            refused = False
            try:
                module.atomic_replace_with_directory_fsync(source, destination)
            except RuntimeError as exc:
                refused = str(exc) == "session move device mismatch"
        finally:
            Path.stat = original_stat
        assert refused
        assert source.read_bytes() == b"atomic-move"
        assert not destination.exists()

        events = []
        original_replace = module.os.replace
        original_fsync = module.os.fsync

        def tracked_replace(source_path, destination_path):
            events.append("replace")
            return original_replace(source_path, destination_path)

        def tracked_fsync(descriptor):
            if stat.S_ISDIR(os.fstat(descriptor).st_mode):
                events.append("directory_fsync")
            return original_fsync(descriptor)

        module.os.replace = tracked_replace
        module.os.fsync = tracked_fsync
        try:
            module.atomic_replace_with_directory_fsync(source, destination)
        finally:
            module.os.replace = original_replace
            module.os.fsync = original_fsync
        assert events == ["replace", "directory_fsync", "directory_fsync"]
        assert destination.read_bytes() == b"atomic-move"

    with tempfile.TemporaryDirectory() as td:
        root = Path(td)
        fixture = make_generated_restore_fixture(module, root, "session_archive")
        events = []
        original_replace = module.os.replace
        original_fsync = module.os.fsync

        def tracked_replace(source_path, destination_path):
            events.append("replace")
            return original_replace(source_path, destination_path)

        def tracked_fsync(descriptor):
            if stat.S_ISDIR(os.fstat(descriptor).st_mode):
                events.append("directory_fsync")
            return original_fsync(descriptor)

        module.os.replace = tracked_replace
        module.os.fsync = tracked_fsync
        try:
            assert execute_restore_for_reason(fixture.restore) is None
        finally:
            module.os.replace = original_replace
            module.os.fsync = original_fsync
        assert events == ["replace", "directory_fsync", "directory_fsync"]


def assert_generated_session_restore_revalidates_filesystem_at_write_boundary(module) -> None:
    for scenario in ("source_symlink", "source_replacement", "destination_ancestor_symlink"):
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            fixture = make_generated_restore_fixture(module, root, "session_archive")
            record = fixture.records[0]
            archived_source = Path(record["to"])
            external = root / "external"
            external.mkdir()
            external_target = external / "target.jsonl"
            if scenario == "destination_ancestor_symlink":
                nested = fixture.sessions_root / "nested"
                nested.mkdir()
                record["from"] = str(nested / "rollout.jsonl")
                fixture.manifest.write_text(
                    json.dumps(record) + "\n",
                    encoding="utf-8",
                )

            original_connect = sqlite3.connect
            injected = False
            injected_snapshot = None

            def connect_with_filesystem_swap(database, *args, **kwargs):
                nonlocal injected, injected_snapshot
                if not injected and "mode=rw" in str(database):
                    injected = True
                    if scenario == "source_symlink":
                        payload = archived_source.read_bytes()
                        archived_source.unlink()
                        external_target.write_bytes(payload)
                        archived_source.symlink_to(external_target)
                    elif scenario == "source_replacement":
                        payload = archived_source.read_bytes()
                        archived_source.unlink()
                        archived_source.write_bytes(payload)
                    else:
                        nested = Path(record["from"]).parent
                        moved_parent = external / "nested"
                        nested.replace(moved_parent)
                        nested.symlink_to(moved_parent, target_is_directory=True)
                    injected_snapshot = snapshot_tree(root)
                return original_connect(database, *args, **kwargs)

            sqlite3.connect = connect_with_filesystem_swap
            try:
                reason = execute_restore_for_reason(fixture.restore)
            finally:
                sqlite3.connect = original_connect

            assert injected
            assert reason == "restore blocked: manifest_path_untrusted", scenario
            assert snapshot_tree(root) == injected_snapshot, scenario
            if external_target.exists():
                assert external_target.read_bytes() == b"session-0", scenario


def assert_generated_restore_rejects_symlinked_sqlite_companions(module) -> None:
    for scenario in ("regular", "dangling", "external"):
        with tempfile.TemporaryDirectory() as td, tempfile.TemporaryDirectory() as external_td:
            root = Path(td)
            fixture = make_generated_restore_fixture(module, root, "thread_metadata_repair")
            companion = Path(f"{fixture.state_db}-wal")
            if scenario == "regular":
                target = root / "companion-target"
                target.write_bytes(b"companion-bytes")
            elif scenario == "dangling":
                target = root / "missing-companion-target"
            else:
                target = Path(external_td) / "external-companion-target"
                target.write_bytes(b"external-bytes")
            companion.symlink_to(target)
            before = snapshot_tree(root)
            target_before = target.read_bytes() if target.exists() else None

            reason = execute_restore_for_reason(fixture.restore)

            assert reason == "restore blocked: target_contract_unreadable", scenario
            assert snapshot_tree(root) == before, scenario
            if target_before is not None:
                assert target.read_bytes() == target_before, scenario


def assert_readonly_refusal_preserves_sqlite_families(module) -> None:
    for journal_mode in ("wal", "delete"):
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            fixture = make_generated_restore_fixture(module, root, "thread_metadata_repair")
            drift = sqlite3.connect(fixture.state_db)
            drift.execute("alter table threads drop column preview")
            drift.commit()
            drift.close()

            writer = sqlite3.connect(fixture.state_db)
            selected_mode = writer.execute(f"pragma journal_mode={journal_mode}").fetchone()[0]
            assert selected_mode == journal_mode
            if journal_mode == "wal":
                writer.execute("pragma wal_autocheckpoint=0")
                writer.execute("update threads set title='wal-sentinel'")
                writer.commit()
                assert Path(f"{fixture.state_db}-wal").is_file()
            else:
                writer.execute("begin immediate")
                writer.execute("update threads set title='journal-sentinel'")
                assert Path(f"{fixture.state_db}-journal").is_file()

            before = snapshot_tree(root)
            reason = execute_restore_for_reason(fixture.restore)
            assert reason == "restore blocked: target_contract_incompatible"
            assert snapshot_tree(root) == before
            if journal_mode == "wal":
                writer.close()
            else:
                writer.rollback()
                writer.close()


def assert_session_restore_rolls_back_second_move_failure(module) -> None:
    with tempfile.TemporaryDirectory() as td:
        root = Path(td)
        fixture = make_generated_restore_fixture(
            module,
            root,
            "session_archive",
            item_count=2,
        )
        records = fixture.records
        before_payloads = {
            entry.relative_path: (entry.kind, entry.payload, entry.children)
            for entry in iter_tree_entries(root)
        }
        database_before = fixture.state_db.read_bytes()
        original_move = module.os.replace
        move_count = 0

        def fail_second_forward_move(source, destination):
            nonlocal move_count
            move_count += 1
            if move_count == 2:
                raise OSError("injected second move failure")
            return original_move(source, destination)

        module.os.replace = fail_second_forward_move
        failed = False
        try:
            exec(fixture.restore.read_text(encoding="utf-8"), {"__name__": "__main__"})
        except SystemExit as exc:
            failed = str(exc) == "restore blocked: session_move_failed"
        finally:
            module.os.replace = original_move

        assert failed
        after_payloads = {
            entry.relative_path: (entry.kind, entry.payload, entry.children)
            for entry in iter_tree_entries(root)
        }
        assert after_payloads == before_payloads
        assert fixture.state_db.read_bytes() == database_before
        for record in records:
            assert Path(record["to"]).is_file()
            assert not Path(record["from"]).exists()


def assert_originating_session_fault_matrix_preserves_recovery(module) -> None:
    scenarios = ("move", "update", "commit", "interrupt")
    for scenario in scenarios:
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            paths = make_fake_home(root)
            old_timestamp = int(time.time()) - 60 * 60 * 24 * 60
            large_rollout = (
                paths["codex_home"] / "sessions" / "2025" / "01" / "large.jsonl"
            )
            small_rollout = (
                paths["codex_home"] / "sessions" / "2025" / "01" / "small.jsonl"
            )
            large_rollout.parent.mkdir(parents=True, exist_ok=True)
            large_rollout.write_bytes(b"L" * 128)
            small_rollout.write_bytes(b"S")
            setup = sqlite3.connect(paths["state_db"])
            setup.executemany(
                "insert into threads values (?,?,?,?,?,?,?,?,?)",
                (
                    (
                        "bbbbbbbb-bbbb-bbbb-bbbb-bbbbbbbbbbbb",
                        "large",
                        "large preview",
                        "large preview",
                        str(large_rollout),
                        str(root),
                        old_timestamp,
                        None,
                        0,
                    ),
                    (
                        "cccccccc-cccc-cccc-cccc-cccccccccccc",
                        "small",
                        "small preview",
                        "small preview",
                        str(small_rollout),
                        str(root),
                        old_timestamp,
                        None,
                        0,
                    ),
                ),
            )
            setup.commit()
            setup.close()

            class FaultConnection(sqlite3.Connection):
                commit_count = 0

                def commit(self):
                    self.commit_count += 1
                    if scenario == "commit" and self.commit_count == 2:
                        raise OSError("injected commit failure")
                    return super().commit()

            conn = sqlite3.connect(paths["state_db"], factory=FaultConnection)
            selected_pins = module.load_pinned_thread_ids(paths["codex_home"])
            contract = module.discover_store_contract(paths["codex_home"])
            mutation_columns = module.state_mutation_columns(contract)
            candidates = module.active_session_candidates(
                conn,
                selected_pins.pinned_thread_ids,
                paths["codex_home"] / "sessions",
                10,
                mutation_columns,
            )
            assert [candidate.size for candidate in candidates] == [128, 16, 1]
            completed_candidate, failed_candidate, not_attempted_candidate = candidates
            untouched_before = (
                not_attempted_candidate.source.lstat(),
                not_attempted_candidate.source.read_bytes(),
                conn.execute(
                    "select rollout_path, archived, archived_at from threads where id=?",
                    (not_attempted_candidate.thread_id,),
                ).fetchone(),
            )
            backup = root / f"backup-session-{scenario}"
            backup.mkdir()
            original_replace = module.os.replace
            original_archive_thread_row = module.archive_thread_row

            def fail_second_move(source, destination):
                if Path(source) == failed_candidate.source:
                    if scenario == "interrupt":
                        raise KeyboardInterrupt
                    if scenario == "move":
                        raise OSError("injected move failure")
                return original_replace(source, destination)

            def fail_second_update(*args, **kwargs):
                if (
                    scenario == "update"
                    and kwargs["candidate"].thread_id == failed_candidate.thread_id
                ):
                    raise OSError("injected update failure")
                return original_archive_thread_row(*args, **kwargs)

            module.os.replace = fail_second_move
            module.archive_thread_row = fail_second_update
            caught = None
            try:
                module.archive_sessions(
                    conn,
                    candidates,
                    selected_pins,
                    paths["codex_home"],
                    paths["state_db"],
                    backup,
                    contract,
                    mutation_columns,
                    "fault-matrix",
                    True,
                    False,
                )
            except BaseException as exc:
                caught = exc
            finally:
                module.os.replace = original_replace
                module.archive_thread_row = original_archive_thread_row

            if scenario == "interrupt":
                assert isinstance(caught, KeyboardInterrupt)
            else:
                assert isinstance(caught, OSError)
                assert str(caught) == f"injected {scenario} failure"

            manifest = backup / "moved-sessions.jsonl"
            restore = backup / "restore-sessions.py"
            records = [
                json.loads(line)
                for line in manifest.read_text(encoding="utf-8").splitlines()
                if line
            ]
            assert [record["completion_state"] for record in records] == [
                "completed",
                "prepared",
            ]
            assert [record["thread_id"] for record in records] == [
                completed_candidate.thread_id,
                failed_candidate.thread_id,
            ]
            rows = {
                row[0]: row[1:]
                for row in conn.execute(
                    "select id, rollout_path, archived, archived_at from threads"
                ).fetchall()
            }
            conn.close()
            assert rows[completed_candidate.thread_id] == (
                records[0]["to"],
                1,
                records[0]["new_archived_at"],
            )
            assert rows[failed_candidate.thread_id] == (
                str(failed_candidate.source),
                0,
                None,
            )
            untouched_after = (
                not_attempted_candidate.source.lstat(),
                not_attempted_candidate.source.read_bytes(),
                rows[not_attempted_candidate.thread_id],
            )
            assert (
                untouched_after[0].st_mode,
                untouched_after[0].st_mtime_ns,
                untouched_after[0].st_ino,
                untouched_after[1:],
            ) == (
                untouched_before[0].st_mode,
                untouched_before[0].st_mtime_ns,
                untouched_before[0].st_ino,
                untouched_before[1:],
            )
            assert not completed_candidate.source.exists()
            assert failed_candidate.source.is_file()
            assert not_attempted_candidate.source.is_file()

            assert restore.is_file()
            assert execute_restore_for_reason(restore) is None
            final = sqlite3.connect(paths["state_db"])
            final_rows = {
                row[0]: row[1:]
                for row in final.execute(
                    "select id, rollout_path, archived, archived_at from threads"
                ).fetchall()
            }
            final.close()
            for candidate in candidates:
                assert candidate.source.is_file()
                assert final_rows[candidate.thread_id] == (
                    str(candidate.source),
                    0,
                    None,
                )


def assert_transaction_ownership_is_explicit(module) -> None:
    run_source = inspect.getsource(module.run)
    metadata_segment = run_source.split("repair_thread_metadata_bloat(", 1)[1].split(
        "selected_pin_source =", 1
    )[0]
    archive_segment = run_source.split("archive_result = archive_sessions(", 1)[1].split(
        "if archive_result.must_stop_later_mutations:", 1
    )[0]
    assert "conn.commit()" not in metadata_segment
    assert "conn.commit()" not in archive_segment
    assert "conn.commit()" in inspect.getsource(module.repair_thread_metadata_bloat)
    assert "conn.commit()" in inspect.getsource(module.archive_sessions)
    normalization_segment = run_source.split("normalize_sqlite_paths(", 1)[1].split(
        "report_sqlite_path_summary(", 1
    )[0]
    assert "conn.commit()" in normalization_segment


def main() -> int:
    module = load_module()
    assert_metadata_restore_round_trip(module)
    assert_metadata_restore_refuses_schema_drift(module)
    assert_manifest_without_contract_identity_is_rejected(module)
    assert_metadata_restore_preflights_all_records(module)
    assert_restore_scripts_handle_python_hostile_paths(module)
    assert_session_restore_round_trip_and_contract_drift(module)
    assert_manifest_journal_boundaries(module)
    assert_prepared_journal_records_restore(module)
    assert_generated_restore_refusal_matrix(module)
    assert_originating_mutations_reject_post_selection_changes(module)
    assert_session_archive_rejects_nested_destination_symlink(module)
    assert_generated_restore_rejects_post_validation_row_changes(module)
    assert_session_archive_rejects_symlink_boundaries(module)
    assert_metadata_restore_already_restored_is_noop(module)
    assert_generated_restore_rejects_uniform_contract_tampering(module)
    assert_restore_helpers_precede_manifest_boundaries(module)
    assert_session_archive_preflights_complete_batch(module)
    assert_wal_only_session_restore_succeeds(module)
    assert_session_restore_kill_points_converge(module)
    assert_archive_directory_hierarchy_is_durable_before_commit(module)
    assert_old_session_refresh_latches_same_inode_capability_drift(module)
    assert_contract_selected_columns_ignore_wrong_affinity_siblings(module)
    assert_nullable_metadata_journals_and_restore(module)
    assert_nullable_archive_markers_round_trip(module)
    assert_atomic_session_moves_are_durable_and_same_device(module)
    assert_generated_session_restore_revalidates_filesystem_at_write_boundary(module)
    assert_generated_restore_rejects_symlinked_sqlite_companions(module)
    assert_readonly_refusal_preserves_sqlite_families(module)
    assert_session_restore_rolls_back_second_move_failure(module)
    assert_originating_session_fault_matrix_preserves_recovery(module)
    assert_transaction_ownership_is_explicit(module)
    print("restore contract tests passed")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
