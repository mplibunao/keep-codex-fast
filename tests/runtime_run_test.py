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
    last_inventory = inventories[-1]

    def discover():
        nonlocal last_inventory
        if inventories:
            last_inventory = inventories.pop(0)
        events.append(f"discover:{last_inventory.bundles[0].version}")
        return last_inventory

    def probe(inventory):
        assert probes, "unexpected process probe"
        result = probes.pop(0)
        events.append(f"probe:{result.status}")
        return result

    module.discover_current_runtime = discover
    module.probe_current_processes = probe


def capture_run(module, args):
    output = io.StringIO()
    with contextlib.redirect_stdout(output):
        result = module.run(args)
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
        versions = [f"{index}.0.0" for index in range(1, 11)]
        install_sequences(
            module,
            [runtime(module, version=version) for version in versions],
            [
                module.ProcessProbe("blocked"),
                *(module.ProcessProbe("clear") for _ in range(10)),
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
            "discover:9.0.0",
            "probe:clear",
            "discover:10.0.0",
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
            [runtime(module) for _ in range(8)],
            [module.ProcessProbe("clear") for _ in range(8)],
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
            [runtime(module) for _ in range(8)],
            [module.ProcessProbe("clear") for _ in range(8)],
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
            [runtime(module) for _ in range(9)],
            [module.ProcessProbe("clear") for _ in range(9)],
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
        worktree = home / "worktrees" / "private-stale-worktree"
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
        assert not (home / "archived_worktrees").exists()
        assert not (home / "archived_logs").exists()


def assert_all_mutating_phases_are_freshly_gated(module_factory) -> None:
    with tempfile.TemporaryDirectory() as temporary:
        root = Path(temporary)
        home, _state, _rollout = run_fixtures.make_supported_home(root)
        backup = root / "backup-all-phase-gates"
        module = module_factory()
        install_sequences(
            module,
            [runtime(module) for _ in range(10)],
            [module.ProcessProbe("clear") for _ in range(10)],
            [],
        )
        phases = []
        original_refresh = module.refresh_phase_authority

        def recorded_refresh(phase, *args, **kwargs):
            phases.append(phase)
            return original_refresh(phase, *args, **kwargs)

        module.refresh_phase_authority = recorded_refresh
        args = run_fixtures.make_args(home, backup, "apply")
        args.archive_malformed_local_tasks = True
        result, _output = capture_run(module, args)
        assert result == 0
        assert phases == [
            "normalize_sqlite_paths",
            "metadata_repair",
            "malformed_task_archive",
            "old_session_archive",
            "sqlite_maintenance",
            "config_prune",
            "worktree_move",
            "log_rotation",
        ]


def assert_process_block_latches_after_session_archive(module_factory) -> None:
    with tempfile.TemporaryDirectory() as temporary:
        root = Path(temporary)
        home, _state, rollout = run_fixtures.make_supported_home(root)
        backup = root / "backup-process-phase-block"
        config = home / "config.toml"
        worktree = home / "worktrees" / "private-stale-worktree"
        log = home / "logs_2.sqlite"
        config_before = config.read_bytes()
        log_before = log.read_bytes()
        module = module_factory()
        events = []
        install_sequences(
            module,
            [runtime(module) for _ in range(8)],
            [
                *(module.ProcessProbe("clear") for _ in range(5)),
                module.ProcessProbe("blocked"),
                module.ProcessProbe("clear"),
                module.ProcessProbe("clear"),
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
        assert not (backup / "pruned-projects.txt").exists()
        assert not (backup / "moved-worktrees.jsonl").exists()
        assert not (home / "archived_worktrees").exists()
        assert not (home / "archived_logs").exists()
        assert sqlite_maintenance == []
        assert len(events) == 12 and events[-1] == "probe:blocked"


def assert_runtime_drift_latches_before_config(module_factory) -> None:
    with tempfile.TemporaryDirectory() as temporary:
        root = Path(temporary)
        home, _state, rollout = run_fixtures.make_supported_home(root)
        backup = root / "backup-runtime-phase-drift"
        config = home / "config.toml"
        worktree = home / "worktrees" / "private-stale-worktree"
        log = home / "logs_2.sqlite"
        config_before = config.read_bytes()
        log_before = log.read_bytes()
        module = module_factory()
        events = []
        inventories = [runtime(module) for _ in range(6)]
        inventories.extend(
            (
                runtime(module, root="/fixture/ReplacementChatGPT.app", version="drift"),
                runtime(module),
            )
        )
        install_sequences(
            module,
            inventories,
            [module.ProcessProbe("clear") for _ in range(8)],
            events,
        )
        result, output = capture_run(module, run_fixtures.make_args(home, backup, "apply"))
        assert result == 0
        assert "mutation_phase_blocked phase=config_prune reason=config_prune_writer_or_state_changed" in output
        assert not rollout.exists()
        assert config.read_bytes() == config_before
        assert worktree.is_dir()
        assert log.read_bytes() == log_before
        assert not (backup / "pruned-projects.txt").exists()
        assert not (backup / "moved-worktrees.jsonl").exists()
        assert not (home / "archived_worktrees").exists()
        assert not (home / "archived_logs").exists()
        assert len(events) == 14 and events[-2:] == ["discover:drift", "probe:clear"]


def assert_state_drift_latches_after_session_archive(module_factory) -> None:
    with tempfile.TemporaryDirectory() as temporary:
        root = Path(temporary)
        home, _state, rollout = run_fixtures.make_supported_home(root)
        backup = root / "backup-state-phase-drift"
        config = home / "config.toml"
        worktree = home / "worktrees" / "private-stale-worktree"
        log = home / "logs_2.sqlite"
        config_before = config.read_bytes()
        log_before = log.read_bytes()
        module = module_factory()
        events = []
        install_sequences(
            module,
            [runtime(module) for _ in range(8)],
            [module.ProcessProbe("clear") for _ in range(8)],
            events,
        )
        original_archive_sessions = module.archive_sessions
        unknown_peer = home / "new-unclassified-peer.db"

        def archive_then_add_unknown_peer(*args, **kwargs):
            original_archive_sessions(*args, **kwargs)
            conn = sqlite3.connect(unknown_peer)
            conn.execute("create table unexpected_catalog (id integer)")
            conn.commit()
            conn.close()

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
        assert not (backup / "pruned-projects.txt").exists()
        assert not (backup / "moved-worktrees.jsonl").exists()
        assert not (home / "archived_worktrees").exists()
        assert not (home / "archived_logs").exists()
        assert len(events) == 12 and events[-1] == "probe:clear"


def assert_backup_only_artifact_gate_is_fail_closed(module_factory) -> None:
    with tempfile.TemporaryDirectory() as temporary:
        root = Path(temporary)
        home, state, _rollout = run_fixtures.make_supported_home(root)
        backup = root / "backup-only-phase-block"
        config_before = (home / "config.toml").read_bytes()
        worktree = home / "worktrees" / "private-stale-worktree"
        log_before = (home / "logs_2.sqlite").read_bytes()
        module = module_factory()
        events = []
        install_sequences(
            module,
            [runtime(module) for _ in range(3)],
            [
                module.ProcessProbe("clear"),
                module.ProcessProbe("blocked"),
                module.ProcessProbe("clear"),
            ],
            events,
        )
        result, output = capture_run(
            module,
            run_fixtures.make_args(home, backup, "backup-only"),
        )
        assert result == 0
        assert "mutation_phase_blocked phase=config_prune reason=config_prune_process_blocked" in output
        assert (backup / state.name).is_file()
        assert not (backup / "pruned-projects.txt").exists()
        assert (home / "config.toml").read_bytes() == config_before
        assert worktree.is_dir()
        assert (home / "logs_2.sqlite").read_bytes() == log_before
        assert len(events) == 4 and events[-1] == "probe:blocked"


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


def main() -> None:
    assert_blocked_and_failed_degrade(load_module)
    assert_wait_refresh_order_and_version_drift(load_module)
    assert_interrupt_wait_is_zero_write(load_module)
    assert_post_backup_gates(load_module)
    assert_log_uncertainty_only_skips_rotation(load_module)
    assert_metadata_only_isolation(load_module)
    assert_all_mutating_phases_are_freshly_gated(load_module)
    assert_process_block_latches_after_session_archive(load_module)
    assert_runtime_drift_latches_before_config(load_module)
    assert_state_drift_latches_after_session_archive(load_module)
    assert_backup_only_artifact_gate_is_fail_closed(load_module)
    assert_phase_gate_interrupt_returns_130(load_module)
    assert_version_and_path_redaction(load_module)
    assert_mutation_decision_is_frozen(load_module)
    print("runtime run tests passed")


if __name__ == "__main__":
    main()
