#!/usr/bin/env python3
"""Focused run-gate tests for runtime authority, waiting, and degradation."""

from __future__ import annotations

import contextlib
import importlib.util
import io
import sqlite3
import sys
import tempfile
from dataclasses import FrozenInstanceError
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
SCRIPT = ROOT / "scripts" / "keep_codex_fast.py"
sys.path.insert(0, str(ROOT / "tests"))
import contract_run_test as run_fixtures  # noqa: E402
import contract_test as store_fixtures  # noqa: E402


def load_module():
    spec = importlib.util.spec_from_file_location("keep_codex_fast_runtime_run", SCRIPT)
    module = importlib.util.module_from_spec(spec)
    sys.modules[spec.name] = module
    assert spec.loader is not None
    spec.loader.exec_module(module)
    module.now_stamp = lambda: "20260712-120000"
    module.top_node_processes = lambda details=False: module.report("top_node_processes stubbed")
    module.subprocess.check_output = lambda *args, **kwargs: (_ for _ in ()).throw(
        AssertionError("run-gate tests must never invoke a live subprocess")
    )
    return module


def runtime(module, *, root="/fixture/ChatGPT.app", version="26.7.12", extra=()):
    bundle_root = Path(root)
    executable = bundle_root / "Contents" / "MacOS" / "ChatGPT"
    primary = module.AppBundle(
        bundle_root.name,
        bundle_root,
        True,
        True,
        executable,
        (executable,),
        version=version,
    )
    return module.RuntimeInventory((primary, *extra), ())


def install_sequences(module, inventories, probes, events):
    inventories = list(inventories)
    probes = list(probes)
    def discover():
        assert inventories, "unexpected runtime discovery"
        inventory = inventories.pop(0)
        events.append(f"discover:{inventory.bundles[0].version}")
        return inventory

    def probe(inventory):
        assert probes, "unexpected process probe"
        result = probes.pop(0)
        events.append(f"probe:{result.status}")
        return result

    def assert_exhausted():
        assert not inventories, f"unused runtime inventories: {len(inventories)}"
        assert not probes, f"unused process probes: {len(probes)}"

    module.discover_current_runtime = discover
    module.probe_current_processes = probe
    module.assert_sequences_exhausted = assert_exhausted


def capture_run(module, args):
    output = io.StringIO()
    with contextlib.redirect_stdout(output):
        result = module.run(args)
    if hasattr(module, "assert_sequences_exhausted"):
        module.assert_sequences_exhausted()
    return result, output.getvalue()


def assert_blocked_and_failed_degrade(module_factory) -> None:
    for status in ("clear", "blocked", "probe_failed"):
        with tempfile.TemporaryDirectory() as temporary:
            root = Path(temporary)
            home, _state, _rollout = run_fixtures.make_supported_home(root)
            backup = root / f"unused-report-{status}"
            module = module_factory()
            install_sequences(
                module,
                [runtime(module)],
                [module.ProcessProbe(status)],
                [],
            )
            before = run_fixtures.snapshot_tree(home)
            result, output = capture_run(
                module,
                run_fixtures.make_args(home, backup, "report"),
            )
            assert result == 0 and f"process_probe {status}" in output
            assert "mutation_blocked" not in output
            assert run_fixtures.snapshot_tree(home) == before
            assert not backup.exists()

    for mode in ("backup-only", "apply", "metadata-only"):
        for status in ("blocked", "probe_failed"):
            with tempfile.TemporaryDirectory() as temporary:
                root = Path(temporary)
                home, _state, _rollout = run_fixtures.make_supported_home(root)
                backup = root / f"backup-{mode}-{status}"
                module = module_factory()
                install_sequences(
                    module,
                    [runtime(module)],
                    [module.ProcessProbe(status)],
                    [],
                )
                before = run_fixtures.snapshot_tree(home)
                result, output = capture_run(
                    module,
                    run_fixtures.make_args(home, backup, mode),
                )
                assert result == 0
                assert "effective_mode report" in output
                assert f"mutation_blocked reason=process_{status}" in output
                assert run_fixtures.snapshot_tree(home) == before
                assert not backup.exists()

    with tempfile.TemporaryDirectory() as temporary:
        root = Path(temporary)
        home, _state, _rollout = run_fixtures.make_supported_home(root)
        backup = root / "backup-incomplete"
        module = module_factory()
        incomplete = module.RuntimeInventory((), ())
        module.discover_current_runtime = lambda: incomplete
        runner_called = False

        def fail_if_called():
            nonlocal runner_called
            runner_called = True
            return "1 launchd\n"

        module.probe_current_processes = lambda inventory: module.probe_processes(
            inventory,
            fail_if_called,
        )
        result, output = capture_run(
            module,
            run_fixtures.make_args(home, backup, "apply"),
        )
        assert result == 0
        assert "mutation_blocked reason=writer_identity_incomplete" in output
        assert not runner_called and not backup.exists()


def assert_wait_refresh_order_and_version_drift(module_factory) -> None:
    with tempfile.TemporaryDirectory() as temporary:
        root = Path(temporary)
        home, _state, rollout = run_fixtures.make_supported_home(root)
        backup = root / "backup-wait"
        module = module_factory()
        events = []
        versions = [f"{index}.0.0" for index in range(1, 9)]
        install_sequences(
            module,
            [runtime(module, version=version) for version in versions],
            [
                module.ProcessProbe("blocked"),
                *(module.ProcessProbe("clear") for _ in range(8)),
            ],
            events,
        )
        module.time.sleep = lambda seconds: events.append("sleep")
        original_backup = module.backup_metadata

        def recorded_backup(*args, **kwargs):
            events.append("backup")
            return original_backup(*args, **kwargs)

        module.backup_metadata = recorded_backup
        args = run_fixtures.make_args(home, backup, "apply")
        args.wait_for_codex_exit = True
        result, output = capture_run(module, args)
        assert result == 0
        assert "waiting_for_codex_exit" in output
        assert "effective_mode apply" in output
        assert backup.is_dir() and not rollout.exists()
        assert events == [
            "discover:1.0.0",
            "probe:blocked",
            "sleep",
            "probe:clear",
            "discover:2.0.0",
            "probe:clear",
            "backup",
            "discover:3.0.0",
            "probe:clear",
            "discover:4.0.0",
            "probe:clear",
            "discover:5.0.0",
            "probe:clear",
            "discover:6.0.0",
            "probe:clear",
            "discover:7.0.0",
            "probe:clear",
            "discover:8.0.0",
            "probe:clear",
        ]

    with tempfile.TemporaryDirectory() as temporary:
        root = Path(temporary)
        home, _state, rollout = run_fixtures.make_supported_home(root)
        backup = root / "backup-writer-change"
        module = module_factory()
        events = []
        install_sequences(
            module,
            [runtime(module, root="/fixture/one.app"), runtime(module, root="/fixture/two.app")],
            [
                module.ProcessProbe("blocked"),
                module.ProcessProbe("clear"),
                module.ProcessProbe("clear"),
            ],
            events,
        )
        module.time.sleep = lambda seconds: None
        args = run_fixtures.make_args(home, backup, "apply")
        args.wait_for_codex_exit = True
        result, output = capture_run(module, args)
        assert result == 0
        assert "mutation_blocked reason=post_wait_writer_or_state_changed" in output
        assert not backup.exists() and rollout.exists()


def assert_interrupt_wait_is_zero_write(module_factory) -> None:
    with tempfile.TemporaryDirectory() as temporary:
        root = Path(temporary)
        home, _state, _rollout = run_fixtures.make_supported_home(root)
        backup = root / "backup-interrupt"
        module = module_factory()
        inventory = runtime(module)
        module.discover_current_runtime = lambda: inventory
        probe_calls = 0

        def always_blocked(_inventory):
            nonlocal probe_calls
            probe_calls += 1
            return module.ProcessProbe("blocked")

        sleep_calls = 0

        def interrupt_after_retries(_seconds):
            nonlocal sleep_calls
            sleep_calls += 1
            if sleep_calls == 3:
                raise KeyboardInterrupt

        module.probe_current_processes = always_blocked
        module.time.sleep = interrupt_after_retries
        before = run_fixtures.snapshot_tree(home)
        args = run_fixtures.make_args(home, backup, "apply")
        args.wait_for_codex_exit = True
        result, output = capture_run(module, args)
        assert result == 130
        assert "interrupted_before_mutation" in output
        assert probe_calls == 3 and sleep_calls == 3
        assert run_fixtures.snapshot_tree(home) == before
        assert not backup.exists()


def assert_post_backup_gates(module_factory) -> None:
    with tempfile.TemporaryDirectory() as temporary:
        root = Path(temporary)
        home, _state, rollout = run_fixtures.make_supported_home(root)
        backup = root / "backup-later-block"
        module = module_factory()
        install_sequences(
            module,
            [runtime(module), runtime(module)],
            [module.ProcessProbe("clear"), module.ProcessProbe("blocked")],
            [],
        )
        before = run_fixtures.snapshot_tree(home)
        result, output = capture_run(module, run_fixtures.make_args(home, backup, "apply"))
        assert result == 0
        assert "effective_mode backup-only" in output
        assert "mutation_blocked reason=process_blocked_after_backup" in output
        assert run_fixtures.snapshot_tree(home) == before
        assert (backup / "private-authoritative-state.db").is_file()
        assert rollout.exists()

    with tempfile.TemporaryDirectory() as temporary:
        root = Path(temporary)
        home, _state, rollout = run_fixtures.make_supported_home(root)
        backup = root / "backup-new-state"
        module = module_factory()
        install_sequences(
            module,
            [runtime(module) for _ in range(2)],
            [module.ProcessProbe("clear") for _ in range(2)],
            [],
        )
        original_backup = module.backup_metadata

        def add_state_after_backup(*args, **kwargs):
            original_backup(*args, **kwargs)
            store_fixtures.make_state_store(home / "second-state.db", rollout_path=rollout)

        module.backup_metadata = add_state_after_backup
        result, output = capture_run(module, run_fixtures.make_args(home, backup, "apply"))
        assert result == 0
        assert "mutation_blocked reason=writer_or_state_changed_after_backup" in output
        assert rollout.exists() and not (home / "archived_sessions").exists()

    with tempfile.TemporaryDirectory() as temporary:
        root = Path(temporary)
        home, _state, rollout = run_fixtures.make_supported_home(root)
        backup = root / "backup-new-app"
        module = module_factory()
        second_root = Path("/fixture/SecondChatGPT.app")
        second_executable = second_root / "Contents" / "MacOS" / "ChatGPT"
        second_bundle = module.AppBundle(
            second_root.name,
            second_root,
            True,
            True,
            second_executable,
            (second_executable,),
            version="99.0.0",
        )
        install_sequences(
            module,
            [runtime(module), runtime(module, extra=(second_bundle,))],
            [module.ProcessProbe("clear"), module.ProcessProbe("clear")],
            [],
        )
        result, output = capture_run(module, run_fixtures.make_args(home, backup, "apply"))
        assert result == 0
        assert "mutation_blocked reason=writer_or_state_changed_after_backup" in output
        assert rollout.exists() and not (home / "archived_sessions").exists()


def assert_log_uncertainty_only_skips_rotation(module_factory) -> None:
    with tempfile.TemporaryDirectory() as temporary:
        root = Path(temporary)
        home, _state, rollout = run_fixtures.make_supported_home(root)
        second_log = home / "second-telemetry.db"
        run_fixtures.make_log_store(second_log)
        first_log = home / "logs_2.sqlite"
        backup = root / "backup-log-ambiguous"
        module = module_factory()
        install_sequences(
            module,
            [runtime(module) for _ in range(6)],
            [module.ProcessProbe("clear") for _ in range(6)],
            [],
        )
        result, output = capture_run(module, run_fixtures.make_args(home, backup, "apply"))
        assert result == 0
        assert "effective_mode apply" in output
        assert "log_store_contract status=ambiguous" in output
        assert "logs_rotate skipped_contract_status=ambiguous" in output
        assert not rollout.exists()
        assert first_log.is_file() and second_log.is_file()

    with tempfile.TemporaryDirectory() as temporary:
        root = Path(temporary)
        home, _state, rollout = run_fixtures.make_supported_home(root)
        first_log = home / "logs_2.sqlite"
        second_log = home / "second-after-backup.db"
        backup = root / "backup-log-refresh"
        module = module_factory()
        install_sequences(
            module,
            [runtime(module) for _ in range(7)],
            [module.ProcessProbe("clear") for _ in range(7)],
            [],
        )
        original_backup = module.backup_metadata

        def add_log_after_backup(*args, **kwargs):
            original_backup(*args, **kwargs)
            run_fixtures.make_log_store(second_log)

        module.backup_metadata = add_log_after_backup
        result, output = capture_run(module, run_fixtures.make_args(home, backup, "apply"))
        assert result == 0
        assert "effective_mode apply" in output
        assert "log_store_contract status=ambiguous" in output
        assert "logs_rotate skipped_contract_status=ambiguous" in output
        assert not rollout.exists()
        assert first_log.is_file() and second_log.is_file()


def assert_metadata_only_isolation(module_factory) -> None:
    with tempfile.TemporaryDirectory() as temporary:
        root = Path(temporary)
        home, state, rollout = run_fixtures.make_supported_home(root)
        backup = root / "backup-metadata-only"
        config_before = (home / "config.toml").read_bytes()
        log_before = (home / "logs_2.sqlite").read_bytes()
        worktree = home / "worktrees" / "fixture-worktree"
        module = module_factory()
        install_sequences(
            module,
            [runtime(module) for _ in range(4)],
            [module.ProcessProbe("clear") for _ in range(4)],
            [],
        )
        result, output = capture_run(
            module,
            run_fixtures.make_args(home, backup, "metadata-only"),
        )
        assert result == 0 and "effective_mode apply" in output
        assert rollout.is_file() and worktree.is_dir()
        assert (home / "config.toml").read_bytes() == config_before
        assert (home / "logs_2.sqlite").read_bytes() == log_before
        conn = sqlite3.connect(state)
        try:
            title = conn.execute("select title from threads").fetchone()[0]
        finally:
            conn.close()
        assert len(title) <= 8
        assert not (home / "archived_sessions").exists()
        assert not (home / "archived_logs").exists()


def assert_all_mutating_phases_are_freshly_gated(module_factory) -> None:
    with tempfile.TemporaryDirectory() as temporary:
        root = Path(temporary)
        home, _state, _rollout = run_fixtures.make_supported_home(root)
        backup = root / "backup-all-phase-gates"
        module = module_factory()
        install_sequences(
            module,
            [runtime(module) for _ in range(7)],
            [module.ProcessProbe("clear") for _ in range(7)],
            [],
        )
        phases = []
        original_refresh = module.refresh_phase_authority

        def recorded_refresh(phase, *args, **kwargs):
            phases.append(phase)
            return original_refresh(phase, *args, **kwargs)

        module.refresh_phase_authority = recorded_refresh
        args = run_fixtures.make_args(home, backup, "apply")
        result, _output = capture_run(module, args)
        assert result == 0
        assert phases == [
            "normalize_sqlite_paths",
            "metadata_repair",
            "old_session_archive",
            "sqlite_maintenance",
            "log_rotation",
        ]


def assert_process_block_latches_after_session_archive(module_factory) -> None:
    with tempfile.TemporaryDirectory() as temporary:
        root = Path(temporary)
        home, _state, rollout = run_fixtures.make_supported_home(root)
        backup = root / "backup-process-phase-block"
        config = home / "config.toml"
        worktree = home / "worktrees" / "fixture-worktree"
        log = home / "logs_2.sqlite"
        config_before = config.read_bytes()
        log_before = log.read_bytes()
        module = module_factory()
        events = []
        install_sequences(
            module,
            [runtime(module) for _ in range(6)],
            [
                *(module.ProcessProbe("clear") for _ in range(5)),
                module.ProcessProbe("blocked"),
            ],
            events,
        )
        sqlite_maintenance = []
        original_authorized_connect = module.sqlite_connect_authorized

        class TrackingConnection:
            def __init__(self, connection):
                self.connection = connection

            def execute(self, statement, *args, **kwargs):
                normalized = " ".join(statement.lower().split())
                if "wal_checkpoint" in normalized or normalized == "pragma optimize":
                    sqlite_maintenance.append(normalized)
                return self.connection.execute(statement, *args, **kwargs)

            def __getattr__(self, name):
                return getattr(self.connection, name)

        def tracked_connect(*args, **kwargs):
            return TrackingConnection(original_authorized_connect(*args, **kwargs))

        module.sqlite_connect_authorized = tracked_connect
        result, output = capture_run(module, run_fixtures.make_args(home, backup, "apply"))
        assert result == 0
        assert "mutation_phase_blocked phase=sqlite_maintenance" in output
        assert not rollout.exists(), "the already-authorized session phase must remain committed"
        assert config.read_bytes() == config_before
        assert worktree.is_dir()
        assert log.read_bytes() == log_before
        assert not (home / "archived_logs").exists()
        assert sqlite_maintenance == []
        assert len(events) == 12 and events[-1] == "probe:blocked"


def assert_state_drift_latches_after_session_archive(module_factory) -> None:
    with tempfile.TemporaryDirectory() as temporary:
        root = Path(temporary)
        home, _state, rollout = run_fixtures.make_supported_home(root)
        backup = root / "backup-state-phase-drift"
        config = home / "config.toml"
        worktree = home / "worktrees" / "fixture-worktree"
        log = home / "logs_2.sqlite"
        config_before = config.read_bytes()
        log_before = log.read_bytes()
        module = module_factory()
        events = []
        install_sequences(
            module,
            [runtime(module) for _ in range(6)],
            [module.ProcessProbe("clear") for _ in range(6)],
            events,
        )
        original_archive_sessions = module.archive_sessions
        unknown_peer = home / "new-unclassified-peer.db"

        def archive_then_add_unknown_peer(*args, **kwargs):
            result = original_archive_sessions(*args, **kwargs)
            conn = sqlite3.connect(unknown_peer)
            conn.execute("create table unexpected_catalog (id integer)")
            conn.commit()
            conn.close()
            return result

        module.archive_sessions = archive_then_add_unknown_peer
        result, output = capture_run(module, run_fixtures.make_args(home, backup, "apply"))
        assert result == 0
        assert (
            "mutation_phase_blocked phase=sqlite_maintenance "
            "reason=sqlite_maintenance_writer_or_state_changed"
        ) in output
        assert unknown_peer.is_file()
        assert not rollout.exists()
        assert config.read_bytes() == config_before
        assert worktree.is_dir()
        assert log.read_bytes() == log_before
        assert not (home / "archived_logs").exists()
        assert len(events) == 12 and events[-1] == "probe:clear"


def assert_phase_gate_interrupt_returns_130(module_factory) -> None:
    with tempfile.TemporaryDirectory() as temporary:
        root = Path(temporary)
        home, state, rollout = run_fixtures.make_supported_home(root)
        backup = root / "backup-phase-interrupt"
        module = module_factory()
        inventory = runtime(module)
        module.discover_current_runtime = lambda: inventory
        probe_calls = 0

        def interrupt_normalize(_inventory):
            nonlocal probe_calls
            probe_calls += 1
            if probe_calls == 3:
                raise KeyboardInterrupt
            return module.ProcessProbe("clear")

        module.probe_current_processes = interrupt_normalize
        before = run_fixtures.snapshot_tree(home)
        result, output = capture_run(module, run_fixtures.make_args(home, backup, "apply"))
        assert result == 130
        assert "interrupted_before_normalize_sqlite_paths" in output
        assert probe_calls == 3
        assert run_fixtures.snapshot_tree(home) == before
        assert (backup / state.name).is_file()
        assert rollout.exists()


def assert_version_and_path_redaction(module_factory) -> None:
    with tempfile.TemporaryDirectory(prefix="private-runtime-canary-") as temporary:
        root = Path(temporary)
        home, _state, _rollout = run_fixtures.make_supported_home(root)
        backup = root / "unused-backup"
        module = module_factory()
        canary = "PRIVATE_VERSION_PATH_CANARY"
        cli_path = root / canary / "codex"
        inventory = module.RuntimeInventory(
            (),
            (
                module.CliInstallation(
                    ("env",),
                    cli_path,
                    cli_path,
                    "binary",
                    f"codex 1.2.3 {cli_path}",
                ),
            ),
        )
        module.discover_current_runtime = lambda: inventory
        module.probe_current_processes = lambda current: module.ProcessProbe("clear")
        args = run_fixtures.make_args(home, backup, "report")
        result, output = capture_run(module, args)
        assert result == 0
        assert canary not in output and str(cli_path) not in output
        assert "version=1.2.3" in output
        args.details = True
        result, detailed = capture_run(module, args)
        assert result == 0
        assert canary in detailed and str(cli_path) in detailed

    module = module_factory()
    missing = Path("/private/PRIVATE_MISSING_HOME_CANARY")
    args = run_fixtures.make_args(missing, missing / "backup", "report")
    result, output = capture_run(module, args)
    assert result == 2 and str(missing) not in output
    args.details = True
    result, output = capture_run(module, args)
    assert result == 2 and str(missing) in output


def assert_mutation_decision_is_frozen(module_factory) -> None:
    module = module_factory()
    args = run_fixtures.make_args(Path("/fixture/home"), Path("/fixture/backup"), "report")
    contract = module.StoreContract(
        "missing",
        None,
        (),
        Path("/fixture/home/sessions"),
        "fixture",
    )
    decision = module.decide_mutation(
        args,
        contract,
        runtime(module),
        module.ProcessProbe("clear"),
    )
    try:
        decision.effective_mode = "apply"
        raise AssertionError("MutationDecision must be frozen")
    except FrozenInstanceError:
        pass


def assert_mutation_latch_preserves_or_replaces_process_status(module_factory) -> None:
    module = module_factory()
    original = module.MutationDecision(
        requested_mode="apply",
        effective_mode="apply",
        state_authorized=True,
        runtime_authorized=True,
        process_status="blocked",
        perform_backup=True,
        apply_state=True,
        apply_maintenance=True,
        rotate_log_family=True,
    )

    preserved = module.latch_mutations_after_backup(
        original,
        reason="old_session_archive_pin_source_changed",
    )
    replaced = module.latch_mutations_after_backup(
        original,
        reason="process_probe_failed_after_backup",
        process_status="probe_failed",
    )

    assert original.effective_mode == "apply"
    assert original.apply_state and original.apply_maintenance and original.rotate_log_family
    assert preserved.process_status == "blocked"
    assert replaced.process_status == "probe_failed"
    for result, reason in (
        (preserved, "old_session_archive_pin_source_changed"),
        (replaced, "process_probe_failed_after_backup"),
    ):
        assert result.requested_mode == original.requested_mode
        assert result.state_authorized == original.state_authorized
        assert result.runtime_authorized == original.runtime_authorized
        assert result.effective_mode == "backup-only"
        assert result.perform_backup
        assert not result.apply_state
        assert not result.apply_maintenance
        assert not result.rotate_log_family
        assert result.blocked_reason == reason


def main() -> None:
    assert_blocked_and_failed_degrade(load_module)
    assert_wait_refresh_order_and_version_drift(load_module)
    assert_interrupt_wait_is_zero_write(load_module)
    assert_post_backup_gates(load_module)
    assert_log_uncertainty_only_skips_rotation(load_module)
    assert_metadata_only_isolation(load_module)
    assert_all_mutating_phases_are_freshly_gated(load_module)
    assert_process_block_latches_after_session_archive(load_module)
    assert_state_drift_latches_after_session_archive(load_module)
    assert_phase_gate_interrupt_returns_130(load_module)
    assert_version_and_path_redaction(load_module)
    assert_mutation_decision_is_frozen(load_module)
    assert_mutation_latch_preserves_or_replaces_process_status(load_module)
    print("runtime run tests passed")


if __name__ == "__main__":
    main()
