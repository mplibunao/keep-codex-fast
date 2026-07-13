#!/usr/bin/env python3
"""Run-level contract authorization tests using temporary Codex homes."""

from __future__ import annotations

import argparse
import contextlib
import io
import os
import re
import sqlite3
import sys
import tempfile
import time
from dataclasses import replace
from pathlib import Path


ROOT = Path(__file__).resolve().parents[1]
TESTS_DIR = ROOT / "tests"
SNAPSHOT_DIR = TESTS_DIR / "output_snapshots"
OUTPUT_SNAPSHOT_NAMES = (
    "report",
    "backup-only",
    "apply",
    "metadata-only",
    "degraded-contract",
    "running-app",
    "probe-failure",
)
FIXTURE_THREAD_ID = "aaaaaaaa-aaaa-aaaa-aaaa-aaaaaaaaaaaa"
FIXTURE_THREAD_TITLE = "Fixture thread"
FIXTURE_THREAD_PREVIEW = "Fixture preview"
OUTPUT_TIMESTAMP_RE = re.compile(r"\b\d{8}-\d{6}\b")
if str(TESTS_DIR) not in sys.path:
    sys.path.insert(0, str(TESTS_DIR))
import contract_test as fixtures  # noqa: E402
from tree_snapshot import iter_tree_entries  # noqa: E402
from test_support import install_live_probe_tripwires, load_keep_codex_fast  # noqa: E402



SnapshotEntry = tuple[str, int, int, bytes, tuple[str, ...]]


def load_module():
    module = load_keep_codex_fast("keep_codex_fast_contract_run")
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
        AssertionError("contract tests must never enter the live wait path")
    )
    install_live_probe_tripwires(module, "contract tests")
    module.top_node_processes = lambda details=False: module.report("top_node_processes stubbed")
    module.now_stamp = lambda: "20260712-120000"
    return module


def snapshot_tree(root: Path) -> dict[str, SnapshotEntry]:
    """Capture recursive identity, contents, timestamps, and directory listings."""

    return {
        entry.relative_path: (
            entry.kind,
            entry.mtime_ns,
            entry.inode,
            entry.payload,
            entry.children,
        )
        for entry in iter_tree_entries(root)
        if not (entry.kind == "symlink" and entry.is_symlinked_directory)
    }


def make_log_store(path: Path) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    conn = sqlite3.connect(path)
    try:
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
            values (2, 'log contract', 1, x'00', 1)
            """
        )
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
            values (1, 1, 'INFO', 'fixture', 'run fixture', 'fixture-process', 11)
            """
        )
        conn.commit()
    finally:
        conn.close()


def add_maintenance_bait(codex_home: Path, *, log_store: bool = True) -> None:
    codex_home.mkdir(parents=True, exist_ok=True)
    (codex_home / ".codex-global-state.json").write_text(
        '{"pinned-thread-ids":[]}', encoding="utf-8"
    )
    (codex_home / "config.toml").write_text(
        '[projects."/private/secret-contract-project"]\ntrust_level = "trusted"\n',
        encoding="utf-8",
    )
    (codex_home / "history.jsonl").write_text('{"fixture":"continuity"}\n', encoding="utf-8")
    worktree = codex_home / "worktrees" / "fixture-worktree"
    worktree.mkdir(parents=True)
    (worktree / "payload.txt").write_text("fixture", encoding="utf-8")
    old_time = time.time() - 60 * 86400
    os.utime(worktree, (old_time, old_time))
    if log_store:
        make_log_store(codex_home / "logs_2.sqlite")


def make_supported_home(root: Path) -> tuple[Path, Path, Path]:
    codex_home = root / ".codex"
    add_maintenance_bait(codex_home)
    rollout = fixtures.make_rollout(
        codex_home / "sessions",
        "private-supported-rollout-aaaaaaaa-aaaa-aaaa-aaaa-aaaaaaaaaaaa.jsonl",
    )
    state_db = codex_home / "private-authoritative-state.db"
    fixtures.make_state_store(state_db, rollout_path=rollout)
    return codex_home, state_db, rollout


def make_args(codex_home: Path, backup_root: Path, mode: str) -> argparse.Namespace:
    metadata_only = mode == "metadata-only"
    return argparse.Namespace(
        apply=mode in {"apply", "metadata-only"},
        backup_only=mode == "backup-only",
        details=False,
        wait_for_codex_exit=False,
        codex_home=str(codex_home),
        backup_root=str(backup_root),
        archive_older_than_days=10,
        rotate_logs_above_mb=0,
        thread_title_limit=8,
        thread_preview_limit=8,
        repair_thread_metadata_bloat=metadata_only or mode == "apply",
        metadata_repair_only=metadata_only,
    )


def run_capture(module, args: argparse.Namespace) -> str:
    output = io.StringIO()
    with contextlib.redirect_stdout(output):
        assert module.run(args) == 0
    return output.getvalue()


def normalize_output(output: str, temporary_root: Path) -> str:
    """Normalize only timestamps, the temporary root, and platform separators."""

    normalized = output
    root_spellings = {str(temporary_root), str(temporary_root.resolve())}
    for root_spelling in sorted(root_spellings, key=len, reverse=True):
        normalized = normalized.replace(root_spelling, "<TEMP_ROOT>")
    normalized = OUTPUT_TIMESTAMP_RE.sub("<TIMESTAMP>", normalized)
    return normalized.replace("\\", "/")


def changed_top_levels(
    before: dict[str, SnapshotEntry],
    after: dict[str, SnapshotEntry],
) -> set[str]:
    return {
        relative_path.split("/", 1)[0]
        for relative_path in set(before) | set(after)
        if relative_path != "." and before.get(relative_path) != after.get(relative_path)
    }


def changed_home_surfaces(
    before: dict[str, SnapshotEntry],
    after: dict[str, SnapshotEntry],
    state_db_name: str,
) -> set[str]:
    surfaces: set[str] = set()
    for relative_path in set(before) | set(after):
        if relative_path == "." or before.get(relative_path) == after.get(relative_path):
            continue
        top_level = relative_path.split("/", 1)[0]
        if top_level == state_db_name or top_level.startswith(f"{state_db_name}-"):
            surfaces.add("state-database")
        elif top_level in {"sessions", "archived_sessions"}:
            surfaces.add("sessions")
        elif (
            top_level == "logs_2.sqlite"
            or top_level.startswith("logs_2.sqlite-")
            or top_level == "archived_logs"
        ):
            surfaces.add("logs")
        else:
            surfaces.add(f"unexpected:{top_level}")
    return surfaces


def common_redaction_canaries(
    temporary_root: Path,
    codex_home: Path,
    backup_root: Path,
) -> tuple[str, ...]:
    return (
        FIXTURE_THREAD_ID,
        FIXTURE_THREAD_TITLE,
        FIXTURE_THREAD_PREVIEW,
        str(temporary_root),
        str(temporary_root.resolve()),
        str(codex_home),
        str(codex_home.resolve()),
        str(backup_root),
        "/fixture/ChatGPT.app",
    )


def capture_output_snapshot(
    snapshot_name: str,
    temporary_root: Path,
) -> tuple[str, str, tuple[str, ...]]:
    backup_root = temporary_root / f"backup-{snapshot_name}"
    module = load_module()

    if snapshot_name == "degraded-contract":
        codex_home, _status, _candidate_status, private_names = make_unsupported_home(
            temporary_root, "missing-field"
        )
        args = make_args(codex_home, backup_root, "apply")
        redaction_canaries = (
            *common_redaction_canaries(temporary_root, codex_home, backup_root),
            *private_names,
        )
    else:
        codex_home, state_db, rollout = make_supported_home(temporary_root)
        mode = (
            snapshot_name
            if snapshot_name in {"report", "backup-only", "apply", "metadata-only"}
            else "apply"
        )
        args = make_args(codex_home, backup_root, mode)
        if snapshot_name == "running-app":
            module.probe_current_processes = lambda inventory: module.ProcessProbe("blocked")
        elif snapshot_name == "probe-failure":
            module.probe_current_processes = lambda inventory: module.ProcessProbe("probe_failed")
        redaction_canaries = (
            *common_redaction_canaries(temporary_root, codex_home, backup_root),
            "/private/secret-contract-project",
            state_db.name,
            rollout.name,
        )

    output = run_capture(module, args)
    return output, normalize_output(output, temporary_root), redaction_canaries


def assert_normalized_output_snapshots() -> None:
    for snapshot_name in OUTPUT_SNAPSHOT_NAMES:
        captures: list[str] = []
        for _ in range(2):
            with tempfile.TemporaryDirectory() as td:
                raw_output, normalized_output, redaction_canaries = capture_output_snapshot(
                    snapshot_name, Path(td)
                )
                for redaction_canary in redaction_canaries:
                    assert redaction_canary not in raw_output, (
                        f"{snapshot_name} disclosed fixture-private output: {redaction_canary!r}"
                    )
                captures.append(normalized_output)
        assert captures[0] == captures[1], f"{snapshot_name} output was nondeterministic"
        expected = (SNAPSHOT_DIR / f"{snapshot_name}.txt").read_text(encoding="utf-8")
        assert captures[0] == expected, f"{snapshot_name} output snapshot changed"

    with tempfile.TemporaryDirectory() as td:
        root = Path(td)
        codex_home, _state_db, _rollout = make_supported_home(root)
        module = load_module()
        default_args = make_args(codex_home, root / "unused-default", "report")
        default_output = run_capture(module, default_args)
        detailed_args = argparse.Namespace(**vars(default_args))
        detailed_args.details = True
        detailed_output = run_capture(load_module(), detailed_args)
        for redaction_canary in (
            FIXTURE_THREAD_ID,
            FIXTURE_THREAD_TITLE,
            str(codex_home.resolve()),
        ):
            assert redaction_canary not in default_output
            assert redaction_canary in detailed_output


def instrument_supported_run(module) -> list[str]:
    events: list[str] = []
    original_connect = module.sqlite_connect
    original_backup = module.backup_metadata

    def checked_connect(path: Path, *, readonly: bool):
        events.append("sqlite-ro" if readonly else "sqlite-rw")
        return original_connect(path, readonly=readonly)

    def checked_backup(
        codex_home: Path,
        state_db: Path,
        backup_root: Path,
        *,
        expected_identity,
    ) -> None:
        events.append("backup")
        original_backup(
            codex_home,
            state_db,
            backup_root,
            expected_identity=expected_identity,
        )

    module.sqlite_connect = checked_connect
    module.backup_metadata = checked_backup
    return events


def assert_supported_modes() -> None:
    expected_changes_by_mode = {
        "report": (set(), set()),
        "backup-only": (set(), {"backup-backup-only"}),
        "apply": (
            {"state-database", "sessions", "logs"},
            {".codex", "backup-apply"},
        ),
        "metadata-only": (
            {"state-database"},
            {".codex", "backup-metadata-only"},
        ),
    }
    for mode, (
        expected_home_surfaces,
        expected_root_changes,
    ) in expected_changes_by_mode.items():
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            codex_home, state_db, rollout = make_supported_home(root)
            backup_root = root / f"backup-{mode}"
            module = load_module()
            events = instrument_supported_run(module)
            root_before = snapshot_tree(root)
            before = snapshot_tree(codex_home)
            config_before = (codex_home / "config.toml").read_bytes()
            log_before = (codex_home / "logs_2.sqlite").read_bytes()
            worktree = codex_home / "worktrees" / "fixture-worktree"
            worktree_before = snapshot_tree(worktree)
            output = run_capture(module, make_args(codex_home, backup_root, mode))
            after = snapshot_tree(codex_home)
            root_after = snapshot_tree(root)
            assert changed_home_surfaces(before, after, state_db.name) == expected_home_surfaces
            assert changed_top_levels(root_before, root_after) == expected_root_changes

            assert "store_contract status=supported reason=single-compatible-top-level-state" in output
            assert "migration=40 capabilities=threads," in output
            assert "store_contract_candidate_path" not in output
            assert state_db.name not in output
            assert str(backup_root) not in output
            selected_line = next(
                line for line in output.splitlines() if line.startswith("store_contract_selected ")
            )
            selected_label = selected_line.split()[1]
            assert any(
                line.startswith(f"store_contract_candidate {selected_label} ")
                and "scope=top-level role=state status=compatible" in line
                for line in output.splitlines()
            )

            if mode == "report":
                assert snapshot_tree(codex_home) == before
                assert not backup_root.exists()
                assert "effective_mode report" in output
                assert "sqlite-rw" not in events
            elif mode == "backup-only":
                assert snapshot_tree(codex_home) == before
                assert "effective_mode backup-only" in output
                assert (backup_root / state_db.name).is_file()
                assert not (backup_root / "state_5.sqlite").exists()
                assert (backup_root / "config.toml").is_file()
                assert (backup_root / "history.jsonl").is_file()
                assert rollout.is_file()
                assert "sqlite-rw" not in events
                backup_conn = sqlite3.connect(backup_root / state_db.name)
                try:
                    assert backup_conn.execute(
                        "select max(version) from _sqlx_migrations where success=1"
                    ).fetchone() == (40,)
                finally:
                    backup_conn.close()
            elif mode == "apply":
                assert "effective_mode apply" in output
                assert (backup_root / state_db.name).is_file()
                assert not (backup_root / "state_5.sqlite").exists()
                assert "backup" in events and "sqlite-rw" in events
                assert events.index("backup") < events.index("sqlite-rw")
                source_conn = sqlite3.connect(state_db)
                backup_conn = sqlite3.connect(backup_root / state_db.name)
                try:
                    assert source_conn.execute("select archived from threads").fetchone() == (1,)
                    assert backup_conn.execute("select archived from threads").fetchone() == (0,)
                finally:
                    source_conn.close()
                    backup_conn.close()
                assert not rollout.exists()
                assert snapshot_tree(worktree) == worktree_before, (
                    "normal apply must preserve the worktree tree, bytes, and metadata"
                )
                restore = backup_root / "restore-sessions.py"
                assert restore.is_file()
                assert str(state_db) in restore.read_text(encoding="utf-8")
                metadata_restore = backup_root / "restore-thread-metadata.py"
                assert metadata_restore.is_file()
                assert str(state_db) in metadata_restore.read_text(encoding="utf-8")
                assert module.discover_store_contract(codex_home).status == "supported"
            else:
                assert "effective_mode apply" in output
                assert (backup_root / state_db.name).is_file()
                assert "backup" in events and "sqlite-rw" in events
                assert events.index("backup") < events.index("sqlite-rw")
                source_conn = sqlite3.connect(state_db)
                backup_conn = sqlite3.connect(backup_root / state_db.name)
                try:
                    archived, rollout_path, title, preview = source_conn.execute(
                        "select archived, rollout_path, title, preview from threads"
                    ).fetchone()
                    assert archived == 0
                    assert rollout_path == str(rollout)
                    assert len(title) <= 8 and len(preview) <= 8
                    assert backup_conn.execute("select archived from threads").fetchone() == (0,)
                finally:
                    source_conn.close()
                    backup_conn.close()
                assert rollout.is_file()
                assert worktree.is_dir()
                assert (codex_home / "config.toml").read_bytes() == config_before
                assert (codex_home / "logs_2.sqlite").read_bytes() == log_before
                assert (backup_root / "restore-thread-metadata.py").is_file()
                assert str(state_db) in (backup_root / "restore-thread-metadata.py").read_text(
                    encoding="utf-8"
                )
                assert not (backup_root / "restore-sessions.py").exists()
                assert not (codex_home / "archived_sessions").exists()
                assert not (codex_home / "archived_logs").exists()
                assert module.discover_store_contract(codex_home).status == "supported"


def make_unsupported_home(root: Path, scenario: str) -> tuple[Path, str, str, tuple[str, ...]]:
    codex_home = root / ".codex"
    add_maintenance_bait(codex_home, log_store=scenario != "missing")
    private_names = ["secret-contract-project", "fixture-worktree"]
    expected_status = "unsupported"
    expected_candidate_status = ""

    if scenario == "missing":
        expected_status = "missing"
    elif scenario == "legacy-only":
        rollout = fixtures.make_rollout(codex_home / "sessions", "private-legacy-rollout.jsonl")
        state = codex_home / "sqlite" / "private-legacy-state.sqlite"
        fixtures.make_state_store(state, rollout_path=rollout)
        private_names.append(state.name)
        expected_status = "legacy-only"
        expected_candidate_status = "status=compatible"
    elif scenario == "ambiguous":
        rollout = fixtures.make_rollout(codex_home / "sessions", "private-ambiguous-rollout.jsonl")
        for name in ("private-state-a.sqlite", "private-state-b.db"):
            fixtures.make_state_store(codex_home / name, rollout_path=rollout)
            private_names.append(name)
        expected_status = "ambiguous"
        expected_candidate_status = "status=compatible"
    elif scenario == "v39":
        state = codex_home / "private-v39-state.sqlite"
        fixtures.make_state_store(state, migration_version=39)
        private_names.append(state.name)
        expected_candidate_status = "status=lower-version"
    elif scenario == "failed-migration":
        state = codex_home / "private-failed-state.sqlite"
        fixtures.make_state_store(state, migration_success=0)
        private_names.append(state.name)
        expected_candidate_status = "status=failed-migration"
    elif scenario == "corrupt":
        state = codex_home / "private-corrupt-state.db"
        state.write_bytes(b"private corrupt sqlite payload")
        private_names.append(state.name)
        expected_candidate_status = "status=corrupt"
    elif scenario == "missing-field":
        state = codex_home / "private-incomplete-state.sqlite"
        fixtures.make_state_store(state, missing_column="updated_at")
        private_names.append(state.name)
        expected_candidate_status = "status=missing-field"
    elif scenario == "rollout-escape":
        escaped = fixtures.make_rollout(root / "private-sessions-escape", "private-escape.jsonl")
        state = codex_home / "private-escape-state.sqlite"
        fixtures.make_state_store(state, rollout_path=escaped)
        private_names.extend((state.name, str(escaped)))
        expected_candidate_status = "status=rollout-inconsistent"
    elif scenario == "unknown-peer":
        rollout = fixtures.make_rollout(codex_home / "sessions", "private-peer-rollout.jsonl")
        state = codex_home / "private-peer-state.sqlite"
        fixtures.make_state_store(state, rollout_path=rollout)
        unknown = codex_home / "private-unclassified-catalog.db"
        conn = sqlite3.connect(unknown)
        conn.execute("create table app_catalog (id integer)")
        conn.commit()
        conn.close()
        private_names.extend((state.name, unknown.name))
        expected_candidate_status = "status=unknown"
    else:
        raise AssertionError(f"unknown scenario: {scenario}")

    return codex_home, expected_status, expected_candidate_status, tuple(private_names)


def install_unsupported_tripwires(module) -> dict[str, list[bool]]:
    calls: dict[str, list[bool]] = {"sqlite_readonly": [], "report_only_mutators": []}
    original_connect = module.sqlite_connect

    def readonly_connect(path: Path, *, readonly: bool):
        calls["sqlite_readonly"].append(readonly)
        assert readonly, "unsupported contracts must never open writable SQLite"
        return original_connect(path, readonly=readonly)

    module.sqlite_connect = readonly_connect

    def forbidden(*args, **kwargs):
        raise AssertionError("unsupported contracts must not reach state or backup mutation")

    module.backup_metadata = forbidden
    module.normalize_sqlite_paths = forbidden
    module.report_thread_metadata_bloat = forbidden
    module.repair_thread_metadata_bloat = forbidden
    module.active_session_candidates = forbidden
    module.archive_sessions = forbidden

    original_logs = module.rotate_logs

    def report_only_logs(codex_home, log_contract, threshold_mb, stamp, apply, details=False):
        assert apply is False and details is False
        calls["report_only_mutators"].append(True)
        return original_logs(codex_home, log_contract, threshold_mb, stamp, apply, details)

    module.rotate_logs = report_only_logs
    return calls


def assert_unsupported_mode_matrix() -> None:
    scenarios = (
        "missing",
        "legacy-only",
        "ambiguous",
        "v39",
        "failed-migration",
        "corrupt",
        "missing-field",
        "rollout-escape",
        "unknown-peer",
    )
    modes = ("report", "backup-only", "apply", "metadata-only")
    for scenario in scenarios:
        for mode in modes:
            with tempfile.TemporaryDirectory() as td:
                root = Path(td)
                codex_home, expected_status, candidate_status, private_names = make_unsupported_home(
                    root, scenario
                )
                backup_root = root / f"private-backup-{scenario}-{mode}"
                module = load_module()
                calls = install_unsupported_tripwires(module)
                before = snapshot_tree(root)
                output = run_capture(module, make_args(codex_home, backup_root, mode))
                after = snapshot_tree(root)

                assert after == before, f"{scenario}/{mode} changed the fixture tree"
                assert not backup_root.exists(), f"{scenario}/{mode} created a backup root"
                assert f"store_contract status={expected_status}" in output
                if candidate_status:
                    assert candidate_status in output
                assert "effective_mode report" in output
                assert "store_contract_candidate_path" not in output
                assert str(codex_home) not in output
                assert str(backup_root) not in output
                for private_name in private_names:
                    assert private_name not in output
                if mode == "report":
                    assert "mutation_blocked" not in output
                else:
                    assert f"mutation_blocked reason=store_contract_{expected_status}:" in output
                assert all(calls["sqlite_readonly"])
                assert len(calls["report_only_mutators"]) == 1


def assert_contract_path_disclosure_is_opt_in() -> None:
    with tempfile.TemporaryDirectory() as td:
        codex_home, state_db, wal, shm = fixtures.make_wal_only_state_family(
            Path(td),
            include_shm=True,
        )
        module = load_module()
        contract = module.discover_store_contract(codex_home)
        assert contract.supported

        default_output = io.StringIO()
        with contextlib.redirect_stdout(default_output):
            module.report_store_contract(contract, False)
        detailed_output = io.StringIO()
        with contextlib.redirect_stdout(detailed_output):
            module.report_store_contract(contract, True)

        for path in (state_db, wal, shm):
            assert str(path) not in default_output.getvalue()
            assert path.name not in default_output.getvalue()
            assert str(path) in detailed_output.getvalue()
        repeated = io.StringIO()
        with contextlib.redirect_stdout(repeated):
            module.report_store_contract(contract, False)
        assert repeated.getvalue() == default_output.getvalue()


def assert_run_uses_contract_sessions_root() -> None:
    with tempfile.TemporaryDirectory() as td:
        root = Path(td)
        codex_home, _, _ = make_supported_home(root)
        alternate_sessions_root = root / "private-validated-sessions-root"
        alternate_sessions_root.mkdir()
        backup_root = root / "unused-backup"
        module = load_module()
        original_discover = module.discover_store_contract
        observed: dict[str, object] = {}

        def alternate_contract(home: Path):
            return replace(
                original_discover(home),
                sessions_root=alternate_sessions_root,
            )

        def session_candidates(
            conn,
            pinned: frozenset[str],
            sessions_root: Path,
            days: int,
            mutation_columns,
        ):
            observed["sessions"] = sessions_root
            observed["mutation_columns"] = mutation_columns
            return []

        module.discover_store_contract = alternate_contract
        module.active_session_candidates = session_candidates
        output = run_capture(module, make_args(codex_home, backup_root, "report"))

        assert "store_contract status=supported" in output
        assert observed == {
            "sessions": alternate_sessions_root,
            "mutation_columns": module.state_mutation_columns(
                alternate_contract(codex_home)
            ),
        }
        assert str(alternate_sessions_root) not in output
        assert not backup_root.exists()


def assert_selected_store_failure_stops_mutation() -> None:
    for failure_stage in ("before-backup", "during-backup", "after-backup"):
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            codex_home, state_db, rollout = make_supported_home(root)
            backup_root = root / f"backup-{failure_stage}"
            holding = root / f"held-{failure_stage}.db"
            config_before = (codex_home / "config.toml").read_bytes()
            log_before = (codex_home / "logs_2.sqlite").read_bytes()
            worktree = codex_home / "worktrees" / "fixture-worktree"
            module = load_module()

            if failure_stage == "before-backup":
                original_discover = module.discover_store_contract

                def disappearing_discover(home: Path):
                    contract = original_discover(home)
                    state_db.rename(holding)
                    return contract

                module.discover_store_contract = disappearing_discover
            elif failure_stage == "during-backup":
                def failing_sqlite_backup(source: Path, destination: Path) -> None:
                    raise OSError("injected backup failure")

                module.sqlite_backup = failing_sqlite_backup
            else:
                original_backup = module.backup_metadata

                def disappearing_backup(
                    home: Path,
                    selected_state: Path,
                    backup: Path,
                    *,
                    expected_identity,
                ) -> None:
                    original_backup(
                        home,
                        selected_state,
                        backup,
                        expected_identity=expected_identity,
                    )
                    selected_state.rename(holding)

                module.backup_metadata = disappearing_backup

            output = io.StringIO()
            failed_closed = False
            with contextlib.redirect_stdout(output):
                try:
                    module.run(make_args(codex_home, backup_root, "apply"))
                except (FileNotFoundError, OSError, RuntimeError, sqlite3.OperationalError):
                    failed_closed = True

            if failure_stage == "after-backup":
                assert not failed_closed
                assert "mutation_blocked reason=writer_or_state_changed_after_backup" in output.getvalue()
                assert "effective_mode backup-only" in output.getvalue()
            else:
                assert failed_closed, f"{failure_stage} must stop the run"
            if failure_stage == "during-backup":
                assert state_db.is_file()
                assert not holding.exists()
            else:
                assert holding.is_file()
                assert not state_db.exists(), "a writable connection must never recreate a missing store"
            assert rollout.is_file(), "session archival must not run after store disappearance"
            assert worktree.is_dir(), "store failure must leave unrelated worktrees untouched"
            assert (codex_home / "config.toml").read_bytes() == config_before
            assert (codex_home / "logs_2.sqlite").read_bytes() == log_before
            assert not (codex_home / "archived_sessions").exists()
            assert not (codex_home / "archived_logs").exists()
            if failure_stage == "before-backup":
                assert not backup_root.exists()
            elif failure_stage == "after-backup":
                assert (backup_root / state_db.name).is_file()
            else:
                assert backup_root.is_dir()
                assert not (backup_root / state_db.name).exists()


def assert_same_path_replacement_is_rejected() -> None:
    with tempfile.TemporaryDirectory() as td:
        root = Path(td)
        codex_home, state_db, authorized_rollout = make_supported_home(root)
        replacement_rollout = fixtures.make_rollout(
            codex_home / "sessions",
            "private-replacement-rollout-bbbbbbbb-bbbb-bbbb-bbbb-bbbbbbbbbbbb.jsonl",
        )
        replacement_db = root / "private-replacement-state.db"
        fixtures.make_state_store(replacement_db, rollout_path=replacement_rollout)
        authorized_holding = root / "private-authorized-original.db"
        backup_root = root / "backup-same-path-replacement"
        module = load_module()
        original_backup = module.backup_metadata

        def swapping_backup(
            home: Path,
            selected_state: Path,
            backup: Path,
            *,
            expected_identity,
        ) -> None:
            original_backup(
                home,
                selected_state,
                backup,
                expected_identity=expected_identity,
            )
            selected_state.rename(authorized_holding)
            replacement_db.rename(selected_state)

        module.backup_metadata = swapping_backup
        output = io.StringIO()
        with contextlib.redirect_stdout(output):
            assert module.run(make_args(codex_home, backup_root, "apply")) == 0

        assert "mutation_blocked reason=writer_or_state_changed_after_backup" in output.getvalue()
        assert "effective_mode backup-only" in output.getvalue()
        assert str(state_db) not in output.getvalue()
        assert str(backup_root) not in output.getvalue()
        assert authorized_holding.is_file() and state_db.is_file()
        authorized_conn = sqlite3.connect(authorized_holding)
        replacement_conn = sqlite3.connect(state_db)
        backup_conn = sqlite3.connect(backup_root / state_db.name)
        try:
            assert authorized_conn.execute("select archived from threads").fetchone() == (0,)
            assert replacement_conn.execute("select archived from threads").fetchone() == (0,)
            assert backup_conn.execute("select rollout_path from threads").fetchone() == (
                str(authorized_rollout),
            )
        finally:
            authorized_conn.close()
            replacement_conn.close()
            backup_conn.close()
        assert authorized_rollout.is_file()
        assert replacement_rollout.is_file()
        assert not (codex_home / "archived_sessions").exists()
        assert not (codex_home / "archived_logs").exists()


def main() -> int:
    assert_supported_modes()
    assert_normalized_output_snapshots()
    assert_unsupported_mode_matrix()
    assert_contract_path_disclosure_is_opt_in()
    assert_run_uses_contract_sessions_root()
    assert_selected_store_failure_stops_mutation()
    assert_same_path_replacement_is_rejected()
    print("contract run tests passed")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
