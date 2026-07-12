#!/usr/bin/env python3
"""Focused official-v2 log-role and exact-family rotation tests."""

from __future__ import annotations

import contextlib
import importlib.util
import io
import os
import sqlite3
import sys
import tempfile
from dataclasses import replace
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
SCRIPT = ROOT / "scripts" / "keep_codex_fast.py"
sys.path.insert(0, str(ROOT / "tests"))
import contract_test as state_fixtures  # noqa: E402


LOG_COLUMNS = {
    "id": "integer primary key",
    "ts": "integer not null",
    "ts_nanos": "integer not null",
    "level": "text not null",
    "target": "text not null",
    "feedback_log_body": "text not null",
    "module_path": "text",
    "file": "text",
    "line": "integer",
    "thread_id": "text",
    "process_uuid": "text not null",
    "estimated_bytes": "integer not null",
}


def load_module():
    spec = importlib.util.spec_from_file_location("keep_codex_fast_logs", SCRIPT)
    module = importlib.util.module_from_spec(spec)
    sys.modules[spec.name] = module
    assert spec.loader is not None
    spec.loader.exec_module(module)
    return module


def make_migrations(conn: sqlite3.Connection, version: int, success: int) -> None:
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
        values (?, 'log fixture', ?, x'00', 1)
        """,
        (version, success),
    )


def make_log_store(
    path: Path,
    *,
    version: int = 2,
    success: int = 1,
    omitted: tuple[str, ...] = (),
    affinity_overrides: dict[str, str] | None = None,
    as_view: bool = False,
    lookalike: bool = False,
) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    conn = sqlite3.connect(path)
    try:
        make_migrations(conn, version, success)
        if lookalike:
            conn.execute("create table logs (id integer primary key, message text)")
        else:
            overrides = affinity_overrides or {}
            definitions = [
                f"{name} {overrides.get(name, definition)}"
                for name, definition in LOG_COLUMNS.items()
                if name not in omitted
            ]
            if as_view:
                conn.execute(f"create table log_rows ({', '.join(definitions)})")
                selected = ", ".join(name for name in LOG_COLUMNS if name not in omitted)
                conn.execute(f"create view logs as select {selected} from log_rows")
            else:
                conn.execute(f"create table logs ({', '.join(definitions)})")
        conn.commit()
    finally:
        conn.close()


def selected_log(module, codex_home: Path):
    contract = module.discover_store_contract(codex_home)
    assert contract.logs.supported, (contract.logs.status, contract.logs.reason)
    assert contract.logs.log is not None
    return contract


def capture(function, *args, **kwargs) -> str:
    output = io.StringIO()
    with contextlib.redirect_stdout(output):
        function(*args, **kwargs)
    return output.getvalue()


def family_contract(module, codex_home: Path, *, companions=("-wal", "-shm")):
    path = codex_home / "private-telemetry.db"
    make_log_store(path)
    evidence = module.inspect_sqlite_candidate(
        path,
        scope="top-level",
        sessions_root=codex_home / "sessions",
    )
    companion_paths = tuple(Path(f"{path}{suffix}") for suffix in companions)
    for index, companion in enumerate(companion_paths, start=1):
        companion.write_bytes(f"companion-{index}".encode())
    evidence = replace(evidence, companions=companion_paths)
    identity = module._store_family_identity(evidence)
    assert identity is not None
    return module.LogStoreContract("supported", evidence, "fixture", identity)


def assert_role_matrix(module) -> None:
    for version in (2, 3):
        with tempfile.TemporaryDirectory() as temporary:
            home = Path(temporary) / ".codex"
            make_log_store(home / "telemetry.db", version=version)
            contract = selected_log(module, home)
            assert contract.logs.log.path.name == "telemetry.db"
            assert contract.logs.log.migration_version == version

    cases = (
        ("lower.db", {"version": 1}, "lower-version"),
        ("failed.db", {"success": 0}, "failed-migration"),
        ("missing.db", {"omitted": ("file", "line")}, "missing-field"),
        ("wrong-type.db", {"affinity_overrides": {"line": "text"}}, "missing-field"),
        ("view.db", {"as_view": True}, "missing-field"),
    )
    for name, kwargs, expected_status in cases:
        with tempfile.TemporaryDirectory() as temporary:
            home = Path(temporary) / ".codex"
            make_log_store(home / name, **kwargs)
            contract = module.discover_store_contract(home)
            candidate = next(item for item in contract.candidates if item.path.name == name)
            assert candidate.role == "log" and candidate.status == expected_status
            assert contract.logs.status == "unsupported"

    with tempfile.TemporaryDirectory() as temporary:
        home = Path(temporary) / ".codex"
        make_log_store(home / "logs_2.sqlite", lookalike=True)
        contract = module.discover_store_contract(home)
        candidate = contract.candidates[0]
        assert candidate.role == "unknown" and candidate.status == "unknown"
        assert contract.logs.status == "missing"

    with tempfile.TemporaryDirectory() as temporary:
        home = Path(temporary) / ".codex"
        make_log_store(home / "sqlite" / "legacy.db")
        contract = module.discover_store_contract(home)
        assert contract.logs.status == "legacy-only"

    with tempfile.TemporaryDirectory() as temporary:
        home = Path(temporary) / ".codex"
        log = home / "telemetry.db"
        make_log_store(log)
        Path(f"{log}-wal").symlink_to(home / "missing-wal-target")
        contract = module.discover_store_contract(home)
        assert contract.logs.status == "unsupported"
        assert contract.logs.reason == "selected-log-family-identity-unavailable"

    with tempfile.TemporaryDirectory() as temporary:
        home = Path(temporary) / ".codex"
        make_log_store(home / "one.db")
        make_log_store(home / "two.db")
        contract = module.discover_store_contract(home)
        assert contract.logs.status == "ambiguous"

    with tempfile.TemporaryDirectory() as temporary:
        home = Path(temporary) / ".codex"
        make_log_store(home / "good.db")
        make_log_store(home / "drifted.db", omitted=("file", "line"))
        contract = module.discover_store_contract(home)
        assert contract.logs.status == "ambiguous"

    with tempfile.TemporaryDirectory() as temporary:
        home = Path(temporary) / ".codex"
        rollout = state_fixtures.make_rollout(home / "sessions")
        state_fixtures.make_state_store(home / "state.db", rollout_path=rollout)
        make_log_store(home / "one.db")
        make_log_store(home / "two.db")
        contract = module.discover_store_contract(home)
        assert contract.supported
        assert contract.logs.status == "ambiguous"


def assert_family_rotation(module) -> None:
    with tempfile.TemporaryDirectory() as temporary:
        home = Path(temporary) / ".codex"
        home.mkdir(parents=True)
        contract = family_contract(module, home)
        assert contract.log is not None
        bait = home / "private-telemetry.db-old"
        bait.write_text("bait", encoding="utf-8")
        lookalike = home / "logs_2.sqlite"
        lookalike.write_text("unrelated bait", encoding="utf-8")
        output = capture(module.rotate_logs, home, contract, 0, "fixture", True)
        archive = home / "archived_logs" / "keep-codex-fast-fixture"
        assert "logs_archive_root created" in output
        for path in (contract.log.path, *contract.log.companions):
            assert not path.exists()
            assert (archive / path.name).is_file()
        assert bait.read_text(encoding="utf-8") == "bait"
        assert lookalike.read_text(encoding="utf-8") == "unrelated bait"

    for mutation in ("main-swap", "new-companion"):
        with tempfile.TemporaryDirectory() as temporary:
            home = Path(temporary) / ".codex"
            home.mkdir(parents=True)
            contract = family_contract(module, home, companions=("-wal",))
            assert contract.log is not None
            if mutation == "main-swap":
                contract.log.path.unlink()
                make_log_store(contract.log.path)
            else:
                Path(f"{contract.log.path}-shm").write_bytes(b"new companion")
            output = capture(module.rotate_logs, home, contract, 0, "fixture", True)
            assert "logs_rotate skipped_identity_changed" in output
            assert not (home / "archived_logs").exists()

    with tempfile.TemporaryDirectory() as temporary:
        home = Path(temporary) / ".codex"
        outside = Path(temporary) / "outside"
        home.mkdir(parents=True)
        outside.mkdir()
        contract = family_contract(module, home, companions=())
        (home / "archived_logs").symlink_to(outside, target_is_directory=True)
        output = capture(module.rotate_logs, home, contract, 0, "fixture", True)
        assert "logs_rotate skipped_archive_root_untrusted" in output
        assert contract.log is not None and contract.log.path.is_file()
        assert tuple(outside.iterdir()) == ()

    with tempfile.TemporaryDirectory() as temporary:
        home = Path(temporary) / ".codex"
        home.mkdir(parents=True)
        contract = family_contract(module, home, companions=())
        assert contract.log is not None
        archive = home / "archived_logs" / "keep-codex-fast-fixture"
        archive.mkdir(parents=True)
        (archive / contract.log.path.name).symlink_to(archive / "missing-target")
        output = capture(module.rotate_logs, home, contract, 0, "fixture", True)
        assert "logs_rotate skipped_destination_exists" in output
        assert contract.log.path.is_file()

    with tempfile.TemporaryDirectory() as temporary:
        home = Path(temporary) / ".codex"
        home.mkdir(parents=True)
        contract = family_contract(module, home, companions=("-wal",))
        assert contract.log is not None
        wal = contract.log.companions[0]
        authorized_main = contract.family_identity.main
        original_move = module.shutil.move
        swapped = False

        def swap_after_main(source, destination):
            nonlocal swapped
            result = original_move(source, destination)
            if not swapped and Path(source) == contract.log.path:
                swapped = True
                wal.unlink()
                wal.write_bytes(b"replacement-wal")
            return result

        module.shutil.move = swap_after_main
        try:
            output = capture(module.rotate_logs, home, contract, 0, "fixture", True)
        finally:
            module.shutil.move = original_move
        assert "logs_rotate skipped_move_race_rolled_back" in output
        module.require_store_identity(contract.log.path, authorized_main)
        assert wal.read_bytes() == b"replacement-wal"
        assert not (home / "archived_logs" / "keep-codex-fast-fixture").exists()

    with tempfile.TemporaryDirectory() as temporary:
        home = Path(temporary) / ".codex"
        home.mkdir(parents=True)
        contract = family_contract(module, home, companions=("-wal",))
        assert contract.log is not None
        wal = contract.log.companions[0]
        shm = Path(f"{contract.log.path}-shm")
        original_move = module.shutil.move

        def create_shm_after_wal(source, destination):
            result = original_move(source, destination)
            if Path(source) == wal:
                shm.write_bytes(b"late-shm")
            return result

        module.shutil.move = create_shm_after_wal
        try:
            output = capture(module.rotate_logs, home, contract, 0, "fixture", True)
        finally:
            module.shutil.move = original_move
        assert "logs_rotate skipped_move_race_rolled_back" in output
        module.require_store_identity(contract.log.path, contract.family_identity.main)
        module.require_store_identity(wal, contract.family_identity.companions[0])
        assert shm.read_bytes() == b"late-shm"
        assert not (home / "archived_logs" / "keep-codex-fast-fixture").exists()


def assert_reporting_privacy(module) -> None:
    with tempfile.TemporaryDirectory(prefix="private-log-canary-") as temporary:
        home = Path(temporary) / ".codex"
        home.mkdir(parents=True)
        log_contract = family_contract(module, home)
        store_contract = module.StoreContract(
            "missing",
            None,
            (log_contract.log,),
            home / "sessions",
            "fixture",
            logs=log_contract,
        )
        default = capture(module.report_log_store_contract, store_contract, False)
        detailed = capture(module.report_log_store_contract, store_contract, True)
        assert str(home) not in default
        assert str(home) in detailed
        assert "companions=2" in default


def main() -> None:
    module = load_module()
    assert_role_matrix(module)
    assert_family_rotation(module)
    assert_reporting_privacy(module)
    print("log contract tests passed")


if __name__ == "__main__":
    main()
