#!/usr/bin/env python3
"""Smoke tests for keep-codex-fast using a fake Codex home."""

from __future__ import annotations

import argparse
import contextlib
import io
import json
import os
import sqlite3
import sys
import tempfile
import time
from dataclasses import dataclass
from pathlib import Path


ROOT = Path(__file__).resolve().parents[1]
TESTS_DIR = ROOT / "tests"
if str(TESTS_DIR) not in sys.path:
    sys.path.insert(0, str(TESTS_DIR))
from tree_snapshot import iter_tree_entries  # noqa: E402
from recovery_fixtures import (  # noqa: E402
    OPAQUE_CWD_CANARY,
    create_official_log_store,
    create_sqlx_migration_table,
    make_fake_home,
)
from test_support import install_live_probe_tripwires, load_keep_codex_fast  # noqa: E402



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


def assert_cli_help_omits_deleted_normalization_wording(module) -> None:
    output = io.StringIO()
    with contextlib.redirect_stdout(output):
        try:
            module.parse_args(["--help"])
        except SystemExit as exc:
            assert exc.code == 0
        else:
            raise AssertionError("--help must exit successfully")

    assert "normaliz" not in output.getvalue().lower()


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


def make_pinned_session_home(root: Path) -> dict[str, Path]:
    paths = make_fake_home(root)
    pinned_id = "aaaaaaaa-aaaa-aaaa-aaaa-aaaaaaaaaaaa"
    unpinned_id = "bbbbbbbb-bbbb-bbbb-bbbb-bbbbbbbbbbbb"
    codex_home = paths["codex_home"]
    (codex_home / ".codex-global-state.json").write_text(
        json.dumps({"pinned-thread-ids": [pinned_id]}),
        encoding="utf-8",
    )

    unpinned_rollout = codex_home / "sessions" / "2026" / "01" / "01" / (
        f"rollout-2026-01-01T00-00-01-{unpinned_id}.jsonl"
    )
    unpinned_rollout.write_text('{"type":"test"}\n', encoding="utf-8")
    old_time = time.time() - 30 * 86400
    os.utime(unpinned_rollout, (old_time, old_time))

    conn = sqlite3.connect(paths["state_db"])
    conn.execute(
        "insert into threads values (?,?,?,?,?,?,?,?,?)",
        (
            unpinned_id,
            "Unpinned old session",
            "Fixture preview",
            "Fixture preview",
            str(unpinned_rollout),
            str(root),
            int(old_time),
            None,
            0,
        ),
    )
    conn.commit()
    conn.close()
    return {
        **paths,
        "pinned_id": pinned_id,
        "unpinned_id": unpinned_id,
        "unpinned_rollout": unpinned_rollout,
    }


def make_archive_marker_matrix_home(root: Path) -> dict[str, object]:
    """Fake home whose threads table carries both archive markers and one row for every
    (archived, archived_at) combination. Each row is otherwise a maintenance candidate — old,
    oversized title/preview metadata and a real rollout under sessions/ — so the
    active/unarchived invariant is the only thing that can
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
        "create table threads (id text primary key, title text, first_user_message text, preview text, rollout_path text, updated_at integer, archived_at integer, archived integer)"
    )
    for thread_id, archived, archived_at in rows:
        rollout = sessions / f"rollout-2026-01-01T00-00-00-{thread_id}.jsonl"
        rollout.write_text('{"type":"test"}\n', encoding="utf-8")
        os.utime(rollout, (old_time, old_time))
        rollouts[thread_id] = rollout
        conn.execute(
            "insert into threads values (?,?,?,?,?,?,?,?)",
            (
                thread_id,
                long_title,
                long_preview,
                long_preview,
                str(rollout),
                int(old_time),
                archived_at,
                archived,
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
        assert paths["worktree"].exists(), "report mode must leave unrelated worktrees untouched"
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
            rotate_logs_above_mb=0,
            thread_title_limit=120,
            thread_preview_limit=240,
            repair_thread_metadata_bloat=False,
        )
        assert module.run(args) == 0
        assert paths["rollout"].exists(), "backup-only mode must not move sessions"
        assert paths["worktree"].exists(), "backup-only mode must leave unrelated worktrees untouched"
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


def assert_exact_backup_inventory(module) -> None:
    with tempfile.TemporaryDirectory() as td:
        root = Path(td)
        paths = make_fake_home(root)
        codex_home = paths["codex_home"]
        backup = root / "backup-inventory"

        continuity_files = {
            ".codex-global-state.json": b'{"pinned-thread-ids":[]}',
            "config.toml": b'fixture = "config"\n',
            "history.jsonl": b'{"fixture":"history"}\n',
            "session_index.jsonl": b'{"fixture":"session-index"}\n',
        }
        for name, payload in continuity_files.items():
            (codex_home / name).write_bytes(payload)

        user_directories = ("memories", "skills", "rules", "plugins", "automations")
        nested_directory_sentinels = (
            "node_modules",
            ".git",
            ".next",
            "dist",
            "build",
            ".venv",
            "__pycache__",
            ".pytest_cache",
        )
        for name in user_directories[:-1]:
            source = codex_home / name
            nested = source / "nested"
            nested.mkdir(parents=True)
            (nested / "payload.bin").write_bytes(f"fixture-{name}".encode())
            for nested_directory_name in nested_directory_sentinels:
                sentinel = source / nested_directory_name / "nested" / "sentinel.bin"
                sentinel.parent.mkdir(parents=True)
                sentinel.write_bytes(b"\x00\xff" + f"{name}:{nested_directory_name}".encode())

        top_level_target = root / "top-level-user-directory"
        top_level_target.mkdir()
        (top_level_target / "payload.bin").write_bytes(b"top-level-target")
        (codex_home / user_directories[-1]).symlink_to(
            top_level_target,
            target_is_directory=True,
        )

        symlink_source = codex_home / user_directories[0]
        (symlink_source / "internal-link").symlink_to(Path("nested") / "payload.bin")
        external_credential_target = root / ("au" + "th.json")
        external_credential_payload = b"external-credential-target"
        external_credential_target.write_bytes(external_credential_payload)
        (symlink_source / "external-link").symlink_to(external_credential_target)
        (symlink_source / "dangling-link").symlink_to("missing-target")

        omitted_entries = ("installation_id", "models_cache.json", "version.json")
        for name in omitted_entries:
            (codex_home / name).write_bytes(f"omitted-{name}".encode())
        credential_entries = ("au" + "th.json", "credentials.json")
        for name in credential_entries:
            (codex_home / name).write_bytes(f"credential-{name}".encode())

        args = argparse.Namespace(
            apply=False,
            backup_only=True,
            details=False,
            wait_for_codex_exit=False,
            codex_home=str(codex_home),
            backup_root=str(backup),
            archive_older_than_days=10,
            rotate_logs_above_mb=0,
            thread_title_limit=120,
            thread_preview_limit=240,
            repair_thread_metadata_bloat=False,
        )
        assert module.run(args) == 0

        expected_entries = {
            *continuity_files,
            *user_directories,
            paths["state_db"].name,
        }
        assert {entry.name for entry in backup.iterdir()} == expected_entries
        for name, payload in continuity_files.items():
            assert (backup / name).read_bytes() == payload
        def tree_payloads(root: Path):
            return {
                entry.relative_path: (entry.kind, entry.payload, entry.children)
                for entry in iter_tree_entries(root)
            }

        for name in user_directories:
            assert tree_payloads(backup / name) == tree_payloads(codex_home / name)

        for name in ("internal-link", "external-link", "dangling-link"):
            source_link = symlink_source / name
            backup_link = backup / user_directories[0] / name
            assert source_link.is_symlink()
            assert backup_link.is_symlink()
            assert os.readlink(backup_link) == os.readlink(source_link)
        assert (backup / user_directories[-1]).is_symlink()
        assert os.readlink(backup / user_directories[-1]) == os.readlink(
            codex_home / user_directories[-1]
        )
        assert not any(
            entry.kind == "file" and entry.payload == external_credential_payload
            for entry in iter_tree_entries(backup / user_directories[0])
        )

        for name in (*omitted_entries, *credential_entries):
            assert not (backup / name).exists()


def assert_nonempty_backup_destination_is_rejected(module) -> None:
    with tempfile.TemporaryDirectory() as td:
        root = Path(td)
        paths = make_fake_home(root)
        backup = root / "backup-stale"
        backup.mkdir()
        omitted_sentinel = backup / "installation_id"
        credential_sentinel = backup / ("au" + "th.json")
        omitted_sentinel.write_bytes(b"stale-omitted")
        credential_sentinel.write_bytes(b"stale-credential")

        live_before = snapshot_tree(paths["codex_home"])
        backup_before = snapshot_tree(backup)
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
            repair_thread_metadata_bloat=False,
        )

        output = io.StringIO()
        failed_closed = False
        with contextlib.redirect_stdout(output):
            try:
                module.run(args)
            except RuntimeError:
                failed_closed = True

        assert failed_closed
        assert "backup_blocked reason=destination_not_empty" in output.getvalue()
        assert str(backup) not in output.getvalue()
        assert snapshot_tree(backup) == backup_before
        assert snapshot_tree(paths["codex_home"]) == live_before


def assert_backup_destination_inside_home_is_rejected(module) -> None:
    with tempfile.TemporaryDirectory() as td:
        paths = make_fake_home(Path(td))
        backup = paths["codex_home"] / "memories" / "nested-backup"
        backup.mkdir(parents=True)
        (backup / "canary.bin").write_bytes(b"destination-canary")

        live_before = snapshot_tree(paths["codex_home"])
        backup_before = snapshot_tree(backup)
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
            repair_thread_metadata_bloat=False,
        )

        output = io.StringIO()
        failed_closed = False
        with contextlib.redirect_stdout(output):
            try:
                module.run(args)
            except RuntimeError:
                failed_closed = True

        assert failed_closed
        assert "backup_blocked reason=destination_inside_codex_home" in output.getvalue()
        assert str(backup) not in output.getvalue()
        assert snapshot_tree(backup) == backup_before
        assert snapshot_tree(paths["codex_home"]) == live_before


def assert_default_backup_root_is_external(module) -> None:
    with tempfile.TemporaryDirectory() as td:
        root = Path(td)
        original_home = os.environ.get("HOME")
        original_now_stamp = module.now_stamp
        try:
            for index, mode in enumerate(("backup-only", "apply"), start=1):
                user_home = root / mode
                paths = make_fake_home(user_home)
                os.environ["HOME"] = str(user_home)
                stamp = f"20260713-12000{index}"
                module.now_stamp = lambda stamp=stamp: stamp
                documents_root = user_home / "Documents" / "Codex"
                assert not documents_root.exists()

                args = module.parse_args([f"--{mode}"])
                output = io.StringIO()
                with contextlib.redirect_stdout(output):
                    assert module.run(args) == 0

                backup = documents_root / "codex-backups" / f"keep-codex-fast-{stamp}"
                assert backup.is_dir()
                assert (backup / paths["state_db"].name).is_file()
                assert not backup.is_relative_to(paths["codex_home"])
                assert not (paths["codex_home"] / "backups").exists()
                assert "backup_blocked" not in output.getvalue()
                if mode == "backup-only":
                    assert paths["rollout"].is_file()
                else:
                    assert not paths["rollout"].exists()
        finally:
            module.now_stamp = original_now_stamp
            if original_home is None:
                os.environ.pop("HOME", None)
            else:
                os.environ["HOME"] = original_home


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
                frozenset(),
                alias_home / "sessions",
                10,
                module.state_mutation_columns(
                    module.discover_store_contract(alias_home)
                ),
            )
        finally:
            conn.close()
        assert len(candidates) == 1


def assert_apply_mode(module) -> None:
    with tempfile.TemporaryDirectory() as td:
        paths = make_fake_home(Path(td))
        config_before = (paths["codex_home"] / "config.toml").read_bytes()
        worktree_before = snapshot_tree(paths["worktree"])
        backup = Path(td) / "backup-apply"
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
        assert cwd.encode("utf-8") == OPAQUE_CWD_CANARY.encode("utf-8")
        assert len(title) <= 120
        assert len(first_user_message) > 240
        assert len(preview) <= 240
        assert not paths["rollout"].exists()
        assert snapshot_tree(paths["worktree"]) == worktree_before, (
            "normal apply must preserve the worktree tree, bytes, and metadata"
        )
        assert not paths["log_file"].exists()
        assert (paths["codex_home"] / "config.toml").read_bytes() == config_before
        assert (backup / "restore-sessions.py").exists()
        assert (backup / "restore-thread-metadata.py").exists()
        assert (backup / "moved-sessions.jsonl").exists()
        assert (backup / "thread-metadata-repairs.jsonl").exists()


def assert_pinned_session_survives_old_session_archive(module) -> None:
    with tempfile.TemporaryDirectory() as td:
        paths = make_pinned_session_home(Path(td))
        args = argparse.Namespace(
            apply=True,
            backup_only=False,
            details=False,
            wait_for_codex_exit=False,
            codex_home=str(paths["codex_home"]),
            backup_root=str(Path(td) / "backup-pinned-session"),
            archive_older_than_days=10,
            rotate_logs_above_mb=64,
            thread_title_limit=120,
            thread_preview_limit=240,
            repair_thread_metadata_bloat=False,
        )
        assert module.run(args) == 0

        conn = sqlite3.connect(paths["state_db"])
        pinned = conn.execute(
            "select archived, archived_at, rollout_path from threads where id=?",
            (paths["pinned_id"],),
        ).fetchone()
        unpinned = conn.execute(
            "select archived, archived_at, rollout_path from threads where id=?",
            (paths["unpinned_id"],),
        ).fetchone()
        conn.close()

        assert pinned == (0, None, str(paths["rollout"]))
        assert paths["rollout"].exists()
        assert unpinned[0] == 1
        assert unpinned[1] is not None
        assert "archived_sessions" in unpinned[2]
        assert not paths["unpinned_rollout"].exists()


@dataclass(frozen=True)
class PinArchiveObservation:
    output: str
    paths: dict[str, Path]
    backup: Path
    archived_state: tuple[object, ...]
    title: str
    preview: str
    sqlite_statements: frozenset[str]


def _run_pin_archive_case(
    module,
    root: Path,
    *,
    initial_pin_bytes: bytes | None,
    before_old_session_archive_refresh=None,
    repair_metadata: bool = False,
    trace_sqlite: bool = False,
) -> PinArchiveObservation:
    paths = make_fake_home(root)
    pin_source = paths["codex_home"] / ".codex-global-state.json"
    if initial_pin_bytes is None:
        pin_source.unlink()
    else:
        pin_source.write_bytes(initial_pin_bytes)

    backup = root / "backup-pin"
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
        repair_thread_metadata_bloat=repair_metadata,
    )

    original_refresh = module.refresh_phase_authority
    original_authorized_connect = module.sqlite_connect_authorized
    sqlite_statements: list[str] = []

    if before_old_session_archive_refresh is not None:
        def refresh_with_pin_change(phase, *refresh_args, **refresh_kwargs):
            if phase == "old_session_archive":
                before_old_session_archive_refresh(pin_source)
            return original_refresh(phase, *refresh_args, **refresh_kwargs)

        module.refresh_phase_authority = refresh_with_pin_change

    if trace_sqlite:
        def tracked_authorized_connect(*connect_args, **connect_kwargs):
            conn = original_authorized_connect(*connect_args, **connect_kwargs)
            conn.set_trace_callback(sqlite_statements.append)
            return conn

        module.sqlite_connect_authorized = tracked_authorized_connect

    output = io.StringIO()
    try:
        with contextlib.redirect_stdout(output):
            assert module.run(args) == 0
    finally:
        module.refresh_phase_authority = original_refresh
        module.sqlite_connect_authorized = original_authorized_connect

    conn = sqlite3.connect(paths["state_db"])
    archived_state = conn.execute(
        "select archived, archived_at, rollout_path from threads where id=?",
        ("aaaaaaaa-aaaa-aaaa-aaaa-aaaaaaaaaaaa",),
    ).fetchone()
    title, preview = conn.execute(
        "select title, preview from threads where id=?",
        ("aaaaaaaa-aaaa-aaaa-aaaa-aaaaaaaaaaaa",),
    ).fetchone()
    conn.close()
    assert archived_state is not None
    return PinArchiveObservation(
        output.getvalue(),
        paths,
        backup,
        archived_state,
        title,
        preview,
        frozenset(statement.strip().lower() for statement in sqlite_statements),
    )


def _assert_pin_archive_blocked(
    observation: PinArchiveObservation,
    expected_reason: str,
) -> None:
    paths = observation.paths
    assert (
        f"mutation_phase_blocked phase=old_session_archive reason={expected_reason}"
        in observation.output
    )
    assert observation.archived_state == (0, None, str(paths["rollout"]))
    assert paths["rollout"].exists()
    assert not (paths["codex_home"] / "archived_sessions").exists()
    assert not (observation.backup / "moved-sessions.jsonl").exists()
    assert "aaaaaaaa-aaaa-aaaa-aaaa-aaaaaaaaaaaa" not in observation.output
    assert str(paths["codex_home"]) not in observation.output


def assert_invalid_pin_source_reads_block_old_session_archive(module) -> None:
    invalid_cases = (
        (None, "pin_source_missing"),
        (b"{", "pin_source_malformed"),
        (b"\xff", "pin_source_unreadable"),
        (b"{}", "pin_source_field_missing"),
        (b'{"pinned-thread-ids":"fixture"}', "pin_source_wrong_type"),
        (b'{"pinned-thread-ids":[7]}', "pin_source_wrong_type"),
    )
    for initial_pin_bytes, expected_reason in invalid_cases:
        with tempfile.TemporaryDirectory() as td:
            observation = _run_pin_archive_case(
                module,
                Path(td),
                initial_pin_bytes=initial_pin_bytes,
            )
            _assert_pin_archive_blocked(observation, expected_reason)
            assert not observation.paths["log_file"].exists()


def assert_pin_snapshot_changes_block_old_session_archive(module) -> None:
    snapshot_changes = (
        (
            b'{"pinned-thread-ids":[]}',
            ["aaaaaaaa-aaaa-aaaa-aaaa-aaaaaaaaaaaa"],
        ),
        (
            json.dumps(
                {
                    "pinned-thread-ids": [
                        "bbbbbbbb-bbbb-bbbb-bbbb-bbbbbbbbbbbb",
                        "cccccccc-cccc-cccc-cccc-cccccccccccc",
                    ]
                }
            ).encode(),
            [
                "cccccccc-cccc-cccc-cccc-cccccccccccc",
                "bbbbbbbb-bbbb-bbbb-bbbb-bbbbbbbbbbbb",
            ],
        ),
    )
    for initial_pin_bytes, changed_ids in snapshot_changes:
        def replace_pin_snapshot(pin_source, replacement=changed_ids):
            pin_source.write_text(
                json.dumps({"pinned-thread-ids": replacement}),
                encoding="utf-8",
            )

        with tempfile.TemporaryDirectory() as td:
            observation = _run_pin_archive_case(
                module,
                Path(td),
                initial_pin_bytes=initial_pin_bytes,
                before_old_session_archive_refresh=replace_pin_snapshot,
            )
            _assert_pin_archive_blocked(observation, "pin_source_changed")
            assert not observation.paths["log_file"].exists()


def assert_pin_archive_block_has_narrow_blast_radius(module) -> None:
    with tempfile.TemporaryDirectory() as td:
        observation = _run_pin_archive_case(
            module,
            Path(td),
            initial_pin_bytes=b"[]",
            repair_metadata=True,
            trace_sqlite=True,
        )

        _assert_pin_archive_blocked(observation, "pin_source_wrong_type")
        assert len(observation.title) <= 120 and len(observation.preview) <= 240
        assert (observation.backup / "thread-metadata-repairs.jsonl").exists()
        assert (observation.backup / "restore-thread-metadata.py").exists()
        assert "pragma wal_checkpoint(truncate)" in observation.sqlite_statements
        assert "pragma optimize" in observation.sqlite_statements
        assert not observation.paths["log_file"].exists()


def assert_per_move_pin_change_stops_later_mutations(module) -> None:
    with tempfile.TemporaryDirectory() as td:
        root = Path(td)
        paths = make_pinned_session_home(root)
        pin_source = paths["codex_home"] / ".codex-global-state.json"
        pin_source.write_text('{"pinned-thread-ids":[]}', encoding="utf-8")
        paths["unpinned_rollout"].write_bytes(b'{"type":"test"}\n' + (b"x" * 64))

        backup = root / "backup-pin-per-move"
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
            repair_thread_metadata_bloat=False,
        )

        original_move = module.atomic_replace_with_directory_fsync
        original_latch = module.latch_mutations_after_backup
        targeted_move_count = 0
        latch_calls: list[tuple[str, str | None]] = []

        def move_then_change_pin_source(source, destination):
            nonlocal targeted_move_count
            result = original_move(source, destination)
            if Path(source) == paths["unpinned_rollout"] and targeted_move_count == 0:
                targeted_move_count += 1
                pin_source.write_text(
                    json.dumps({"pinned-thread-ids": [paths["pinned_id"]]}),
                    encoding="utf-8",
                )
            return result

        def tracked_latch(decision, *, reason, process_status=None):
            latch_calls.append((reason, process_status))
            return original_latch(
                decision,
                reason=reason,
                process_status=process_status,
            )

        module.atomic_replace_with_directory_fsync = move_then_change_pin_source
        module.latch_mutations_after_backup = tracked_latch
        output = io.StringIO()
        try:
            with contextlib.redirect_stdout(output):
                assert module.run(args) == 0
        finally:
            module.atomic_replace_with_directory_fsync = original_move
            module.latch_mutations_after_backup = original_latch

        conn = sqlite3.connect(paths["state_db"])
        pinned = conn.execute(
            "select archived, archived_at, rollout_path from threads where id=?",
            (paths["pinned_id"],),
        ).fetchone()
        unpinned = conn.execute(
            "select archived, archived_at, rollout_path from threads where id=?",
            (paths["unpinned_id"],),
        ).fetchone()
        conn.close()

        text = output.getvalue()
        assert targeted_move_count == 1
        assert latch_calls == [("old_session_archive_pin_source_changed", None)]
        assert "mutation_phase_blocked phase=old_session_archive reason=pin_source_changed" in text
        assert unpinned[0] == 1 and unpinned[1] is not None
        assert "archived_sessions" in unpinned[2]
        assert not paths["unpinned_rollout"].exists()
        assert pinned == (0, None, str(paths["rollout"]))
        assert paths["rollout"].exists()
        assert len((backup / "moved-sessions.jsonl").read_text(encoding="utf-8").splitlines()) == 1
        assert (backup / "restore-sessions.py").exists()
        assert paths["log_file"].exists(), "later mutation phases must stay disabled"
        assert "pre_sqlite_maintenance_refresh" not in text
        assert "pre_log_rotation_refresh" not in text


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
        session_index = paths["codex_home"] / "session_index.jsonl"
        sentinel = b'{"fixture":"session-index-sentinel"}\n'
        session_index.write_bytes(sentinel)
        backup = Path(td) / "backup-metadata-only"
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
        assert session_index.read_bytes() == sentinel
        assert (backup / "state_5.sqlite").exists()
        backup_session_index = backup / "session_index.jsonl"
        assert backup_session_index.exists()
        assert backup_session_index.read_bytes() == sentinel
        assert (backup / "restore-thread-metadata.py").exists()
        assert (backup / "thread-metadata-repairs.jsonl").exists()
        assert not (backup / "restore-sessions.py").exists()
        assert not (backup / "moved-sessions.jsonl").exists()


def assert_live_cli_probe_is_hard_failed(module) -> None:
    refusal = None
    try:
        module.command_version_for_path(Path("/fixture/codex"))
    except AssertionError as exc:
        refusal = str(exc)
    assert refusal == "smoke tests must never invoke a live CLI version probe"


def assert_active_unarchived_expr_matrix(module) -> None:
    # Truth table for active_unarchived_expr() across every schema shape. Exercises the
    # predicate directly against in-memory rows so the result is independent of any consumer.
    def selected(markers: tuple[str, ...], schema: str, rows: list[tuple]) -> set[str]:
        conn = sqlite3.connect(":memory:")
        try:
            conn.execute(f"create table threads ({schema})")
            placeholders = ",".join("?" for _ in rows[0])
            conn.executemany(f"insert into threads values ({placeholders})", rows)
            expr = module.active_unarchived_expr(markers)
            return {row[0] for row in conn.execute(f"select id from threads where {expr}")}

        finally:
            conn.close()

    # Both markers present: either marker signaling archived excludes the row, so only the
    # canonical active row (archived=0 AND archived_at IS NULL) survives.
    both = selected(
        ("archived", "archived_at"),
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
        ("archived",),
        "id text, archived integer",
        [("active", 0), ("archived", 1)],
    )
    assert flag_only == {"active"}, "archived-only schema must use the boolean marker"

    # archived_at-only schema keeps the timestamp marker as the authority.
    timestamp_only = selected(
        ("archived_at",),
        "id text, archived_at integer",
        [("active", None), ("archived", 111)],
    )
    assert timestamp_only == {"active"}, "archived_at-only schema must use the timestamp marker"

    # No archive markers: fail closed so unknown archive state is never treated as active.
    no_marker = selected(
        (),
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
        contract = module.discover_store_contract(paths["codex_home"])
        mutation_columns = module.state_mutation_columns(contract)
        try:
            output = io.StringIO()
            with contextlib.redirect_stdout(output):
                module.report_thread_metadata_bloat(
                    conn,
                    mutation_columns,
                    title_limit=120,
                    preview_limit=240,
                )
                module.repair_thread_metadata_bloat(
                    conn,
                    paths["state_db"],
                    backup,
                    contract,
                    mutation_columns,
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
                    frozenset(),
                    codex_home / "sessions",
                    10,
                    mutation_columns,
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

        # Non-mutation: selection/report-only calls leave rollouts and archive markers intact.
        assert all(p.exists() for p in rollouts.values()), "selection/report must not move rollouts"
        assert not backup.exists(), "apply=False repair must not write backup artifacts"
        assert after[active_id] == (0, None)
        assert after[paths["timestamp_mismatch_id"]][1] is not None, "timestamp mismatch must stay archived"
        assert after[paths["boolean_mismatch_id"]][0] == 1, "boolean mismatch must stay archived"
        assert after[paths["archived_id"]][0] == 1 and after[paths["archived_id"]][1] is not None


def main() -> int:
    module = load_module()
    assert_cli_help_omits_deleted_normalization_wording(module)
    assert_active_unarchived_expr_matrix(module)
    assert_archive_marker_matrix_consumers(module)
    assert_report_mode(module)
    assert_backup_only_mode(module)
    assert_exact_backup_inventory(module)
    assert_nonempty_backup_destination_is_rejected(module)
    assert_backup_destination_inside_home_is_rejected(module)
    assert_default_backup_root_is_external(module)
    assert_session_alias_detection(module)
    assert_normal_apply_does_not_repair_thread_metadata(module)
    assert_metadata_repair_only_mode(module)
    assert_live_cli_probe_is_hard_failed(module)
    assert_apply_mode(module)
    assert_pinned_session_survives_old_session_archive(module)
    assert_invalid_pin_source_reads_block_old_session_archive(module)
    assert_pin_snapshot_changes_block_old_session_archive(module)
    assert_pin_archive_block_has_narrow_blast_radius(module)
    assert_per_move_pin_change_stops_later_mutations(module)
    print("smoke tests passed")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
