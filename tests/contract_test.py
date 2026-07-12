#!/usr/bin/env python3
"""Focused contract tests for read-only SQLite store discovery."""

from __future__ import annotations

import importlib.util
import os
import shutil
import sqlite3
import sys
import tempfile
from dataclasses import FrozenInstanceError
from pathlib import Path


ROOT = Path(__file__).resolve().parents[1]
SCRIPT = ROOT / "scripts" / "keep_codex_fast.py"


def load_module():
    spec = importlib.util.spec_from_file_location("keep_codex_fast_contract", SCRIPT)
    module = importlib.util.module_from_spec(spec)
    sys.modules[spec.name] = module
    assert spec.loader is not None
    spec.loader.exec_module(module)
    return module


def snapshot_tree(root: Path) -> dict[str, tuple[str, int, int, bytes]]:
    """Capture recursive paths, payload bytes, and mtimes without following symlinks."""

    snapshot: dict[str, tuple[str, int, int, bytes]] = {}
    for current, directories, files in os.walk(root, followlinks=False):
        current_path = Path(current)
        for name in sorted(directories + files):
            path = current_path / name
            relative = path.relative_to(root).as_posix()
            stat = path.lstat()
            if path.is_symlink():
                snapshot[relative] = (
                    "symlink",
                    stat.st_mtime_ns,
                    stat.st_ino,
                    os.readlink(path).encode(),
                )
            elif path.is_file():
                snapshot[relative] = ("file", stat.st_mtime_ns, stat.st_ino, path.read_bytes())
            else:
                snapshot[relative] = ("directory", stat.st_mtime_ns, stat.st_ino, b"")
    return snapshot


def discover_without_writes(module, codex_home: Path):
    before = snapshot_tree(codex_home)
    contract = module.discover_store_contract(codex_home)
    after = snapshot_tree(codex_home)
    assert after == before, "store discovery must preserve every path, byte, and mtime"
    return contract


def make_rollout(sessions_root: Path, name: str = "rollout.jsonl") -> Path:
    rollout = sessions_root / "2026" / "07" / "12" / name
    rollout.parent.mkdir(parents=True, exist_ok=True)
    rollout.write_text('{"type":"test"}\n', encoding="utf-8")
    return rollout


def make_state_store(
    path: Path,
    *,
    migration_version: int = 40,
    migration_success: int = 1,
    rollout_path: Path | None = None,
    missing_column: str | None = None,
    additive_column: bool = False,
    archived: int = 0,
) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    columns = [
        "id text primary key",
        "title text",
        "rollout_path text",
        "updated_at integer",
        "archived integer",
        "preview text",
    ]
    if missing_column is not None:
        columns = [column for column in columns if column.split()[0] != missing_column]
    if additive_column:
        columns.append("future_payload blob")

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
            values (?, 'state contract', ?, x'00', 1)
            """,
            (migration_version, migration_success),
        )
        conn.execute(f"create table threads ({', '.join(columns)})")
        values = {
            "id": "aaaaaaaa-aaaa-aaaa-aaaa-aaaaaaaaaaaa",
            "title": "Fixture thread",
            "rollout_path": str(rollout_path) if rollout_path is not None else "",
            "updated_at": 1,
            "archived": archived,
            "preview": "Fixture preview",
            "future_payload": b"future",
        }
        present_columns = [column.split()[0] for column in columns]
        placeholders = ", ".join("?" for _ in present_columns)
        conn.execute(
            f"insert into threads ({', '.join(present_columns)}) values ({placeholders})",
            tuple(values[name] for name in present_columns),
        )
        conn.commit()
    finally:
        conn.close()


def make_app_server_store(
    path: Path,
    *,
    omit_table: str | None = None,
    wrong_affinity: tuple[str, str] | None = None,
) -> None:
    definitions = {
        "local_app_server_feature_enablement": (
            "feature_name text primary key, enabled integer, updated_at integer"
        ),
        "local_thread_catalog": (
            "host_id text, thread_id text, source_kind text, observation_sequence integer, "
            "primary key (host_id, thread_id)"
        ),
        "local_thread_catalog_hosts": "host_id text primary key, host_kind text",
        "local_thread_catalog_metadata": "id integer primary key, catalog_revision integer",
        "local_thread_catalog_sync_state": (
            "host_id text primary key, watermark_updated_at real, "
            "initial_build_complete integer, observation_sequence integer"
        ),
    }
    path.parent.mkdir(parents=True, exist_ok=True)
    conn = sqlite3.connect(path)
    try:
        for table, definition in definitions.items():
            if table == omit_table:
                continue
            if wrong_affinity is not None and table == wrong_affinity[0]:
                column = wrong_affinity[1]
                definition = definition.replace(f"{column} integer", f"{column} text")
            conn.execute(f"create table {table} ({definition})")
        conn.commit()
    finally:
        conn.close()


def replace_migration_table(path: Path, definition: str) -> None:
    conn = sqlite3.connect(path)
    try:
        conn.execute("drop table _sqlx_migrations")
        conn.execute(f"create table _sqlx_migrations ({definition})")
        columns = {row[1] for row in conn.execute('pragma table_info("_sqlx_migrations")')}
        values = {
            "version": 40,
            "description": "state contract",
            "installed_on": "2026-07-12 00:00:00",
            "success": 1,
            "checksum": b"\x00",
            "execution_time": 1,
        }
        names = tuple(values.keys() & columns)
        conn.execute(
            f"insert into _sqlx_migrations ({', '.join(names)}) values ({', '.join('?' for _ in names)})",
            tuple(values[name] for name in names),
        )
        conn.commit()
    finally:
        conn.close()


def only_candidate(contract):
    assert len(contract.candidates) == 1
    return contract.candidates[0]


def assert_frozen(value) -> None:
    try:
        value.status = "changed"
    except FrozenInstanceError:
        return
    raise AssertionError(f"{type(value).__name__} must be immutable")


def assert_v40_supported_and_readonly(module) -> None:
    with tempfile.TemporaryDirectory() as td:
        codex_home = Path(td) / ".codex"
        rollout = make_rollout(codex_home / "sessions")
        store = codex_home / "state.sqlite"
        make_state_store(store, rollout_path=rollout)
        (codex_home / "orphan.sqlite-wal").write_bytes(b"wal companion")
        (codex_home / "orphan.db-shm").write_bytes(b"shm companion")
        (codex_home / "orphan.db-journal").write_bytes(b"journal companion")

        enumerated = module.enumerate_sqlite_candidates(codex_home)
        assert enumerated == ((store, "top-level"),), "companions must never become candidates"

        before = snapshot_tree(codex_home)
        conn = module.sqlite_connect(store, readonly=True)
        try:
            assert conn.execute("pragma query_only").fetchone() == (1,)
            try:
                conn.execute("create table forbidden_write (id integer)")
            except sqlite3.OperationalError:
                pass
            else:
                raise AssertionError("read-only query-only connections must reject writes")
        finally:
            conn.close()
        assert snapshot_tree(codex_home) == before

        missing = codex_home / "must-not-be-created.sqlite"
        try:
            module.sqlite_connect(missing, readonly=True)
        except sqlite3.OperationalError:
            pass
        else:
            raise AssertionError("mode=ro must refuse a missing database")
        assert not missing.exists()

        contract = discover_without_writes(module, codex_home)
        candidate = only_candidate(contract)
        assert contract.status == "supported"
        assert contract.state == candidate
        assert contract.supported is True
        assert candidate.status == "compatible"
        assert candidate.role == "state"
        assert candidate.migration_version == 40
        assert "rollout-contained" in candidate.capabilities
        assert_frozen(candidate)
        assert_frozen(contract)


def assert_additive_v41_supported(module) -> None:
    with tempfile.TemporaryDirectory() as td:
        codex_home = Path(td) / ".codex"
        rollout = make_rollout(codex_home / "sessions")
        make_state_store(
            codex_home / "state-future.db",
            migration_version=41,
            rollout_path=rollout,
            additive_column=True,
        )
        contract = discover_without_writes(module, codex_home)
        candidate = only_candidate(contract)
        assert contract.status == "supported"
        assert candidate.status == "compatible"
        assert candidate.migration_version == 41


def assert_v39_unsupported(module) -> None:
    with tempfile.TemporaryDirectory() as td:
        codex_home = Path(td) / ".codex"
        codex_home.mkdir()
        make_state_store(codex_home / "state-old.sqlite", migration_version=39)
        contract = discover_without_writes(module, codex_home)
        assert contract.status == "unsupported"
        assert contract.state is None
        assert only_candidate(contract).status == "lower-version"


def assert_failed_migration_unsupported(module) -> None:
    with tempfile.TemporaryDirectory() as td:
        codex_home = Path(td) / ".codex"
        codex_home.mkdir()
        make_state_store(
            codex_home / "state-failed.sqlite",
            migration_version=40,
            migration_success=0,
        )
        contract = discover_without_writes(module, codex_home)
        candidate = only_candidate(contract)
        assert contract.status == "unsupported"
        assert candidate.status == "failed-migration"
        assert candidate.migration_version == 40


def assert_faux_migration_tables_are_unknown(module) -> None:
    definitions = (
        "version bigint primary key, success boolean not null",
        """
        version blob primary key,
        description text not null,
        installed_on timestamp not null,
        success blob not null,
        checksum blob not null,
        execution_time bigint not null
        """,
    )
    for definition in definitions:
        with tempfile.TemporaryDirectory() as td:
            codex_home = Path(td) / ".codex"
            codex_home.mkdir()
            store = codex_home / "state-faux.sqlite"
            make_state_store(store)
            replace_migration_table(store, definition)
            contract = discover_without_writes(module, codex_home)
            assert contract.status == "unsupported"
            assert only_candidate(contract).status == "unknown"


def assert_missing_field_unsupported(module) -> None:
    with tempfile.TemporaryDirectory() as td:
        codex_home = Path(td) / ".codex"
        codex_home.mkdir()
        make_state_store(codex_home / "state-incomplete.sqlite", missing_column="updated_at")
        contract = discover_without_writes(module, codex_home)
        candidate = only_candidate(contract)
        assert contract.status == "unsupported"
        assert candidate.status == "missing-field"
        assert "updated_at" in candidate.missing_fields


def assert_corrupt_unsupported(module) -> None:
    with tempfile.TemporaryDirectory() as td:
        codex_home = Path(td) / ".codex"
        codex_home.mkdir()
        (codex_home / "broken.db").write_bytes(b"not a sqlite database")
        contract = discover_without_writes(module, codex_home)
        candidate = only_candidate(contract)
        assert contract.status == "unsupported"
        assert candidate.status == "corrupt"
        assert candidate.role == "unknown"


def assert_nested_compatible_is_legacy_only(module) -> None:
    with tempfile.TemporaryDirectory() as td:
        codex_home = Path(td) / ".codex"
        rollout = make_rollout(codex_home / "sessions")
        make_state_store(codex_home / "sqlite" / "state-legacy.sqlite", rollout_path=rollout)
        contract = discover_without_writes(module, codex_home)
        candidate = only_candidate(contract)
        assert contract.status == "legacy-only"
        assert contract.state is None
        assert candidate.scope == "legacy"
        assert candidate.status == "compatible"
        assert contract.legacy_candidates == (candidate,)


def assert_two_top_level_states_are_ambiguous(module) -> None:
    with tempfile.TemporaryDirectory() as td:
        codex_home = Path(td) / ".codex"
        rollout = make_rollout(codex_home / "sessions")
        make_state_store(codex_home / "state-a.sqlite", rollout_path=rollout)
        make_state_store(codex_home / "state-b.db", rollout_path=rollout)
        contract = discover_without_writes(module, codex_home)
        assert contract.status == "ambiguous"
        assert contract.state is None
        assert [candidate.status for candidate in contract.candidates] == ["compatible", "compatible"]


def assert_conflicting_top_level_evidence_is_unsupported(module) -> None:
    for peer_kind in ("lower-version", "missing-field", "corrupt"):
        with tempfile.TemporaryDirectory() as td:
            codex_home = Path(td) / ".codex"
            rollout = make_rollout(codex_home / "sessions")
            make_state_store(codex_home / "state-supported.sqlite", rollout_path=rollout)
            peer = codex_home / f"state-{peer_kind}.db"
            if peer_kind == "lower-version":
                make_state_store(peer, migration_version=39)
            elif peer_kind == "missing-field":
                make_state_store(peer, missing_column="updated_at")
            else:
                peer.write_bytes(b"not a sqlite database")
            contract = discover_without_writes(module, codex_home)
            assert contract.status == "unsupported"
            assert contract.state is None
            assert "compatible" in {candidate.status for candidate in contract.candidates}
            assert peer_kind in {candidate.status for candidate in contract.candidates}


def assert_sessions_prefix_escape_rejected(module) -> None:
    with tempfile.TemporaryDirectory() as td:
        codex_home = Path(td) / ".codex"
        (codex_home / "sessions").mkdir(parents=True)
        escaped = make_rollout(codex_home / "sessions-evil")
        make_state_store(codex_home / "state.sqlite", rollout_path=escaped)
        contract = discover_without_writes(module, codex_home)
        assert contract.status == "unsupported"
        assert only_candidate(contract).status == "rollout-inconsistent"


def assert_sessions_symlink_escape_rejected(module) -> None:
    with tempfile.TemporaryDirectory() as td:
        root = Path(td)
        codex_home = root / ".codex"
        sessions = codex_home / "sessions"
        sessions.mkdir(parents=True)
        outside = root / "outside"
        escaped = make_rollout(outside)
        alias = sessions / "escape"
        alias.symlink_to(outside, target_is_directory=True)
        stored_path = alias / escaped.relative_to(outside)
        make_state_store(codex_home / "state.sqlite", rollout_path=stored_path)
        contract = discover_without_writes(module, codex_home)
        assert contract.status == "unsupported"
        assert only_candidate(contract).status == "rollout-inconsistent"


def assert_nonexistent_rollout_rejected(module) -> None:
    with tempfile.TemporaryDirectory() as td:
        codex_home = Path(td) / ".codex"
        sessions = codex_home / "sessions"
        sessions.mkdir(parents=True)
        missing = sessions / "2026" / "07" / "12" / "missing.jsonl"
        make_state_store(codex_home / "state.sqlite", rollout_path=missing)
        contract = discover_without_writes(module, codex_home)
        assert contract.status == "unsupported"
        assert only_candidate(contract).status == "rollout-inconsistent"


def assert_top_level_symlink_cannot_elevate_legacy_store(module) -> None:
    with tempfile.TemporaryDirectory() as td:
        codex_home = Path(td) / ".codex"
        rollout = make_rollout(codex_home / "sessions")
        legacy = codex_home / "sqlite" / "state-legacy.sqlite"
        make_state_store(legacy, rollout_path=rollout)
        alias = codex_home / "state-alias.sqlite"
        alias.symlink_to(legacy)
        contract = discover_without_writes(module, codex_home)
        assert contract.status == "legacy-only"
        assert contract.state is None
        by_name = {candidate.path.name: candidate for candidate in contract.candidates}
        assert by_name[alias.name].status == "unknown"
        assert by_name[alias.name].issues == ("candidate-outside-declared-scope",)
        assert by_name[legacy.name].scope == "legacy"
        assert by_name[legacy.name].status == "compatible"


def assert_archived_escape_does_not_poison_active_coherence(module) -> None:
    with tempfile.TemporaryDirectory() as td:
        codex_home = Path(td) / ".codex"
        (codex_home / "sessions").mkdir(parents=True)
        escaped = make_rollout(Path(td) / "archived-outside")
        make_state_store(codex_home / "state.sqlite", rollout_path=escaped, archived=1)
        contract = discover_without_writes(module, codex_home)
        assert contract.status == "supported", "only active nonempty rollouts define coherence"


def assert_named_unknown_stores_are_non_authoritative(module) -> None:
    with tempfile.TemporaryDirectory() as td:
        codex_home = Path(td) / ".codex"
        codex_home.mkdir()
        for name, table in (("logs_2.sqlite", "logs"), ("codex-dev.db", "app_catalog")):
            conn = sqlite3.connect(codex_home / name)
            conn.execute(f"create table {table} (id integer)")
            conn.commit()
            conn.close()
        contract = discover_without_writes(module, codex_home)
        assert contract.status == "unsupported"
        assert contract.state is None
        assert {candidate.path.name: candidate.status for candidate in contract.candidates} == {
            "codex-dev.db": "unknown",
            "logs_2.sqlite": "unknown",
        }
        assert all(candidate.role == "unknown" for candidate in contract.candidates)


def assert_unknown_top_level_peers_block_state_authority(module) -> None:
    with tempfile.TemporaryDirectory() as td:
        codex_home = Path(td) / ".codex"
        rollout = make_rollout(codex_home / "sessions")
        make_state_store(codex_home / "state.sqlite", rollout_path=rollout)
        for name, table in (("logs_2.sqlite", "logs"), ("codex-dev.db", "app_catalog")):
            conn = sqlite3.connect(codex_home / name)
            conn.execute(f"create table {table} (id integer)")
            conn.commit()
            conn.close()
        contract = discover_without_writes(module, codex_home)
        assert contract.status == "unsupported"
        assert contract.state is None
        assert contract.reason == "conflicting-top-level-state-evidence"
        assert all(
            candidate.role == "unknown"
            for candidate in contract.candidates
            if candidate.path.name != "state.sqlite"
        )


def assert_strong_app_server_signature_is_distinct_non_state(module) -> None:
    with tempfile.TemporaryDirectory() as td:
        codex_home = Path(td) / ".codex"
        rollout = make_rollout(codex_home / "sessions")
        make_state_store(codex_home / "state.sqlite", rollout_path=rollout)
        make_app_server_store(codex_home / "renamed-catalog.sqlite")
        make_app_server_store(codex_home / "sqlite" / "legacy-location.db")
        contract = discover_without_writes(module, codex_home)
        assert contract.status == "supported"
        by_name = {candidate.path.name: candidate for candidate in contract.candidates}
        assert by_name["renamed-catalog.sqlite"].role == "app-server"
        assert by_name["renamed-catalog.sqlite"].status == "compatible"
        assert by_name["legacy-location.db"].role == "app-server"
        assert by_name["legacy-location.db"].scope == "legacy"


def assert_partial_app_server_signature_remains_unknown(module) -> None:
    for kwargs in (
        {"omit_table": "local_thread_catalog_sync_state"},
        {"wrong_affinity": ("local_thread_catalog", "observation_sequence")},
    ):
        with tempfile.TemporaryDirectory() as td:
            codex_home = Path(td) / ".codex"
            rollout = make_rollout(codex_home / "sessions")
            make_state_store(codex_home / "state.sqlite", rollout_path=rollout)
            make_app_server_store(codex_home / "partial-catalog.db", **kwargs)
            contract = discover_without_writes(module, codex_home)
            candidate = next(
                item for item in contract.candidates if item.path.name == "partial-catalog.db"
            )
            assert candidate.role == "unknown"
            assert contract.status == "unsupported"
            assert contract.reason == "conflicting-top-level-state-evidence"


def make_wal_only_state_family(root: Path, *, include_shm: bool) -> tuple[Path, Path, Path, Path]:
    codex_home = root / ".codex"
    rollout = make_rollout(codex_home / "sessions")
    escaped = make_rollout(root / "outside")
    source_root = root / "wal-source"
    source_root.mkdir()
    source = source_root / "state.sqlite"
    make_state_store(source, rollout_path=escaped, missing_column="preview")

    writer = sqlite3.connect(source)
    writer.execute("pragma wal_autocheckpoint=0")
    assert writer.execute("pragma journal_mode=wal").fetchone() == ("wal",)
    writer.execute("update _sqlx_migrations set version=41")
    writer.execute("alter table threads add column preview text")
    writer.execute(
        "update threads set rollout_path=?, preview='WAL-only preview'",
        (str(rollout),),
    )
    writer.commit()

    store = codex_home / "state.sqlite"
    wal = Path(f"{store}-wal")
    shm = Path(f"{store}-shm")
    try:
        shutil.copy2(source, store)
        shutil.copy2(Path(f"{source}-wal"), wal)
        if include_shm:
            shutil.copy2(Path(f"{source}-shm"), shm)
    finally:
        writer.close()
    return codex_home, store, wal, shm


def make_store_family_readonly(codex_home: Path, files: tuple[Path, ...]) -> tuple[int, dict[Path, int]]:
    original_directory_mode = codex_home.stat().st_mode
    original_modes = {path: path.stat().st_mode for path in files}
    for path in files:
        path.chmod(0o444)
    codex_home.chmod(0o555)
    return original_directory_mode, original_modes


def restore_store_family_modes(
    codex_home: Path,
    original_directory_mode: int,
    original_modes: dict[Path, int],
) -> None:
    codex_home.chmod(original_directory_mode)
    for path, mode in original_modes.items():
        path.chmod(mode)


def assert_real_wal_family_stays_byte_identical(module) -> None:
    with tempfile.TemporaryDirectory() as td:
        codex_home, store, wal, shm = make_wal_only_state_family(
            Path(td),
            include_shm=True,
        )

        original_directory_mode, original_modes = make_store_family_readonly(
            codex_home,
            (store, wal, shm),
        )
        try:
            assert wal.is_file() and shm.is_file()
            before = snapshot_tree(codex_home)
            contract = module.discover_store_contract(codex_home)
            after = snapshot_tree(codex_home)
            assert after == before
            candidate = only_candidate(contract)
            assert contract.status == "supported"
            assert candidate.migration_version == 41
            assert "preview:preview" in candidate.capabilities
            assert "rollout-contained" in candidate.capabilities
            assert candidate.companions == (wal, shm)
        finally:
            restore_store_family_modes(codex_home, original_directory_mode, original_modes)


def assert_missing_shm_wal_family_never_creates_companion(module) -> None:
    with tempfile.TemporaryDirectory() as td:
        codex_home, store, wal, shm = make_wal_only_state_family(
            Path(td),
            include_shm=False,
        )
        assert wal.is_file() and not shm.exists()
        original_directory_mode, original_modes = make_store_family_readonly(
            codex_home,
            (store, wal),
        )
        try:
            before = snapshot_tree(codex_home)
            contract = module.discover_store_contract(codex_home)
            after = snapshot_tree(codex_home)
            assert after == before
            assert not shm.exists()
            candidate = only_candidate(contract)
            if contract.status == "supported":
                assert candidate.status == "compatible"
                assert candidate.migration_version == 41
                assert "preview:preview" in candidate.capabilities
                assert "rollout-contained" in candidate.capabilities
            else:
                assert contract.status == "unsupported"
                assert contract.state is None
                assert candidate.status in {"corrupt", "unknown"}
            assert candidate.companions == (wal,)
        finally:
            restore_store_family_modes(codex_home, original_directory_mode, original_modes)


def assert_missing_when_only_companions_exist(module) -> None:
    with tempfile.TemporaryDirectory() as td:
        codex_home = Path(td) / ".codex"
        codex_home.mkdir()
        (codex_home / "orphan.sqlite-wal").write_bytes(b"orphan")
        (codex_home / "orphan.db-journal").write_bytes(b"orphan")
        contract = discover_without_writes(module, codex_home)
        assert contract.status == "missing"
        assert contract.candidates == ()


def assert_affinity_gaps_mechanics(module) -> None:
    affinity_gaps = module._affinity_gaps
    # (label, actual columns, required mapping, expected gaps) — covers absent columns, wrong
    # affinities rendered as name:expected, empty declarations resolving to BLOB, and gap
    # ordering that must follow the required mapping rather than the observed-column order.
    cases = (
        ("all-present-exact", {"id": "TEXT", "ts": "integer"}, {"id": "TEXT", "ts": "INTEGER"}, ()),
        ("absent-column-is-bare-name", {"id": "text"}, {"id": "TEXT", "ts": "INTEGER"}, ("ts",)),
        ("wrong-affinity-is-name-expected", {"id": "text", "ts": "text"}, {"id": "TEXT", "ts": "INTEGER"}, ("ts:integer",)),
        ("empty-declaration-matches-blob", {"payload": ""}, {"payload": "BLOB"}, ()),
        ("empty-declaration-mismatches-text", {"body": ""}, {"body": "TEXT"}, ("body:text",)),
        ("absent-before-mismatch-in-required-order", {"b": "text"}, {"a": "INTEGER", "b": "INTEGER"}, ("a", "b:integer")),
        ("order-follows-required-not-actual", {"z": "text", "a": "text"}, {"a": "INTEGER", "z": "INTEGER"}, ("a:integer", "z:integer")),
    )
    for label, actual, required, expected in cases:
        result = affinity_gaps(actual, required)
        assert isinstance(result, tuple), f"{label}: gaps must be a tuple"
        assert result == expected, f"{label}: expected {expected!r}, got {result!r}"


def main() -> int:
    module = load_module()
    assert_affinity_gaps_mechanics(module)
    assert_v40_supported_and_readonly(module)
    assert_additive_v41_supported(module)
    assert_v39_unsupported(module)
    assert_failed_migration_unsupported(module)
    assert_faux_migration_tables_are_unknown(module)
    assert_missing_field_unsupported(module)
    assert_corrupt_unsupported(module)
    assert_nested_compatible_is_legacy_only(module)
    assert_two_top_level_states_are_ambiguous(module)
    assert_conflicting_top_level_evidence_is_unsupported(module)
    assert_sessions_prefix_escape_rejected(module)
    assert_sessions_symlink_escape_rejected(module)
    assert_nonexistent_rollout_rejected(module)
    assert_top_level_symlink_cannot_elevate_legacy_store(module)
    assert_archived_escape_does_not_poison_active_coherence(module)
    assert_named_unknown_stores_are_non_authoritative(module)
    assert_unknown_top_level_peers_block_state_authority(module)
    assert_strong_app_server_signature_is_distinct_non_state(module)
    assert_partial_app_server_signature_remains_unknown(module)
    assert_real_wal_family_stays_byte_identical(module)
    assert_missing_shm_wal_family_never_creates_companion(module)
    assert_missing_when_only_companions_exist(module)
    print("contract tests passed")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
