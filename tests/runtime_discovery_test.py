#!/usr/bin/env python3
"""Focused tests for injected runtime identity discovery and process probing."""

from __future__ import annotations

import contextlib
import importlib.util
import io
import os
import plistlib
import sys
import tempfile
from dataclasses import FrozenInstanceError, replace
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
SCRIPT = ROOT / "scripts" / "keep_codex_fast.py"


def load_module():
    spec = importlib.util.spec_from_file_location("keep_codex_fast_runtime", SCRIPT)
    module = importlib.util.module_from_spec(spec)
    sys.modules[spec.name] = module
    assert spec.loader is not None
    spec.loader.exec_module(module)
    return module


def executable(path: Path, payload: bytes = b"binary") -> Path:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_bytes(payload)
    path.chmod(0o755)
    return path


def bundle(root: Path, name: str, *, bundle_id="com.openai.codex", main="Codex", plist=True, create_main=True) -> Path:
    app = root / name
    (app / "Contents").mkdir(parents=True)
    if plist:
        with (app / "Contents" / "Info.plist").open("wb") as handle:
            plistlib.dump({"CFBundleIdentifier": bundle_id, "CFBundleExecutable": main}, handle)
    if create_main:
        executable(app / "Contents" / "MacOS" / main)
    return app


def inventory(module, apps=(), path_entries=(), env=None, versions=lambda path: "codex 1"):
    return module.discover_runtime_inventory(
        candidates=tuple(apps), path_entries=tuple(path_entries), env_cli_path=env, version_runner=versions
    )


def main() -> None:
    module = load_module()
    with tempfile.TemporaryDirectory() as temporary:
        root = Path(temporary)
        chatgpt = bundle(root, "ChatGPT.app")
        codex = bundle(root, "Codex.app")
        executable(chatgpt / "Contents" / "Helpers" / "renderer")
        embedded = executable(codex / "Contents" / "Resources" / "codex")

        assert len(inventory(module, [chatgpt]).bundles) == 1
        assert len(inventory(module, [codex]).bundles) == 1
        both = inventory(module, [chatgpt, codex, root / "Absent.app"])
        assert len(both.bundles) == 2
        assert embedded.resolve() in both.bundles[1].executables
        assert both.writer_identity_complete
        assert inventory(module, [root / "Absent.app"]).bundles == ()
        assert not inventory(module, [root / "Absent.app"]).writer_identity_complete

        bad = root / "Bad.app"
        (bad / "Contents").mkdir(parents=True)
        (bad / "Contents" / "Info.plist").write_text("bad")
        wrong = bundle(root, "Wrong.app", bundle_id="example.invalid")
        missing = bundle(root, "Missing.app", create_main=False)
        broken = inventory(module, [bad, wrong, missing]).bundles
        assert [item.issue for item in broken] == ["bad_plist", "wrong_bundle_id", "missing_main_executable"]
        assert all(not item.identity_complete for item in broken)
        assert not inventory(module, [wrong]).writer_identity_complete

        traversal = bundle(root, "Traversal.app", main="../escape")
        escaped_target = executable(root / "escaped-main")
        escaped = bundle(root, "Escaped.app", create_main=False)
        (escaped / "Contents" / "MacOS").mkdir()
        (escaped / "Contents" / "MacOS" / "Codex").symlink_to(escaped_target)
        nonexec = bundle(root, "NonExecutable.app")
        (nonexec / "Contents" / "MacOS" / "Codex").chmod(0o644)
        adversarial_mains = inventory(module, [traversal, escaped, nonexec]).bundles
        assert all(not item.identity_complete for item in adversarial_mains)

        bounded = bundle(root, "Bounded.app")
        nested = executable(bounded / "Contents" / "Resources" / "nested" / "codex")
        outside_embedded = executable(root / "outside-embedded")
        embedded_link = bounded / "Contents" / "Resources" / "codex"
        embedded_link.parent.mkdir(parents=True, exist_ok=True)
        embedded_link.symlink_to(outside_embedded)
        bounded_bundle = inventory(module, [bounded]).bundles[0]
        assert nested.resolve() not in bounded_bundle.executables
        assert outside_embedded.resolve() not in bounded_bundle.executables
        assert not bounded_bundle.identity_complete
        assert not inventory(module, [bounded]).writer_identity_complete

        bin_dir = root / "bin"
        real = executable(bin_dir / "codex-real")
        (bin_dir / "codex").symlink_to(real)
        alias_dir = root / "alias"
        alias_dir.mkdir()
        (alias_dir / "codex").symlink_to(real)
        wrapper_dir = root / "wrapper"
        wrapper = executable(wrapper_dir / "codex", b"#!/bin/sh\nexec elsewhere\n")
        linked_wrapper_target = executable(root / "linked-wrapper-target", b"#!/bin/sh\nexec elsewhere\n")
        linked_wrapper_dir = root / "linked-wrapper"
        linked_wrapper_dir.mkdir()
        linked_wrapper = linked_wrapper_dir / "codex"
        linked_wrapper.symlink_to(linked_wrapper_target)
        sparse_dir = root / "sparse"
        sparse = executable(sparse_dir / "codex")
        with sparse.open("r+b") as handle:
            handle.seek(128 * 1024 * 1024)
            handle.write(b"x")
            handle.seek(0)
            handle.write(b"\x7fE")
        calls = []

        def versions(path):
            calls.append(path)
            if path == wrapper:
                raise RuntimeError("no version")
            return "codex 1"

        cli_inventory = inventory(
            module, path_entries=[bin_dir, alias_dir, wrapper_dir, sparse_dir], env=str(real), versions=versions
        )
        clis = cli_inventory.clis
        assert len(clis) == 3
        assert clis[0].canonical_path == real.resolve()
        assert clis[0].sources == ("path", "env")
        assert clis[1].identity == "script_wrapper" and clis[1].canonical_path is None and clis[1].version is None
        assert clis[2].canonical_path == sparse.resolve()
        assert not cli_inventory.writer_identity_complete

        linked_wrapper_inventory = inventory(
            module,
            path_entries=[linked_wrapper_dir],
            env=str(linked_wrapper),
        )
        assert linked_wrapper_inventory.clis[0].identity == "script_wrapper"
        assert linked_wrapper_inventory.clis[0].canonical_path is None
        assert linked_wrapper_inventory.clis[0].sources == ("path", "env")
        assert not linked_wrapper_inventory.writer_identity_complete
        linked_runner_called = False

        def linked_untrusted_runner():
            nonlocal linked_runner_called
            linked_runner_called = True
            return "1\t/bin/other\tclear"

        linked_probe = module.probe_processes(linked_wrapper_inventory, linked_untrusted_runner)
        assert linked_probe.status == "probe_failed"
        assert linked_probe.reason == "writer_identity_incomplete"
        assert not linked_runner_called

        nonexec_cli_dir = root / "nonexec-cli"
        nonexec_cli = executable(nonexec_cli_dir / "codex")
        nonexec_cli.chmod(0o644)
        assert inventory(module, path_entries=[nonexec_cli_dir]).clis == ()

        unavailable_version = inventory(module, path_entries=[sparse_dir], versions=lambda path: None)
        assert unavailable_version.writer_identity_complete and unavailable_version.clis[0].version is None

        runtime = inventory(module, [chatgpt], [bin_dir])
        main_exe = chatgpt / "Contents" / "MacOS" / "Codex"
        helper = chatgpt / "Contents" / "Helpers" / "renderer"
        cli = bin_dir / "codex"
        for blocker in (main_exe, helper, cli):
            probe = module.probe_processes(runtime, lambda blocker=blocker: f"42\t{blocker.resolve()}\t--anything")
            assert probe.status == "blocked" and len(probe.blockers) == 1

        unrelated = executable(root / "other")
        runner_called = False

        def untrusted_runner():
            nonlocal runner_called
            runner_called = True
            return f"9\t{unrelated}\tclear"

        incomplete_probe = module.probe_processes(cli_inventory, untrusted_runner)
        assert incomplete_probe.status == "probe_failed"
        assert incomplete_probe.reason == "writer_identity_incomplete"
        assert not runner_called
        assert module.probe_processes(runtime, lambda: f"9\t{unrelated}\tCodex.app app-server").status == "clear"

        assert module.probe_processes(runtime, lambda: "").status == "probe_failed"
        assert module.probe_processes(runtime, lambda: "garbage").status == "probe_failed"
        assert module.probe_processes(runtime, lambda: f"1\t{main_exe.resolve()}").status == "probe_failed"
        assert module.probe_processes(runtime, lambda: "1 launchd\n").status == "clear"
        unrelated_spaced = module.parse_process_output("42 Google Chrome Helper\n")
        assert unrelated_spaced == (
            module.ProcessRecord(42, Path("Google Chrome Helper"), ""),
        )
        assert module.probe_processes(
            runtime,
            lambda: "42 Google Chrome Helper\n",
        ).status == "clear"
        assert module.probe_processes(runtime, lambda: "43 Codex Helper\n").status == "clear"
        unresolved_writer = module.probe_processes(runtime, lambda: "1 Codex\n")
        assert unresolved_writer.status == "probe_failed"
        assert unresolved_writer.reason == "unresolved-writer-executable"

        # The bin_dir CLI is `codex -> codex-real`, so an unresolved `ps` record must fail
        # closed on both the discovered alias basename `codex` and the canonical basename
        # `codex-real`.
        cli_alias_probe = module.probe_processes(runtime, lambda: "1 codex\n")
        assert cli_alias_probe.status == "probe_failed"
        assert cli_alias_probe.reason == "unresolved-writer-executable"
        cli_canonical_probe = module.probe_processes(runtime, lambda: "1 codex-real\n")
        assert cli_canonical_probe.status == "probe_failed"
        assert cli_canonical_probe.reason == "unresolved-writer-executable"
        # Exact-basename safety only: names that merely contain a writer keyword stay clear.
        for benign in ("43 Codex Helper\n", "1 codex-helper\n", "1 codextool\n", "1 mycodex\n"):
            assert module.probe_processes(runtime, lambda benign=benign: benign).status == "clear"

        # A bundle whose main and embedded executables are same-directory symlink aliases
        # resolves to different canonical basenames, so writer safety must fail closed on
        # the declared alias names, not only the canonical targets.
        alias_app = bundle(root, "AliasBundle.app", create_main=False)
        alias_main_real = executable(alias_app / "Contents" / "MacOS" / "Codex-real")
        (alias_app / "Contents" / "MacOS" / "Codex").symlink_to(alias_main_real)
        alias_embedded_real = executable(alias_app / "Contents" / "Resources" / "codex-embedded-real")
        (alias_app / "Contents" / "Resources" / "codex").symlink_to(alias_embedded_real)
        alias_inventory = inventory(module, [alias_app])
        alias_bundle = alias_inventory.bundles[0]
        assert alias_bundle.identity_complete and alias_inventory.writer_identity_complete
        assert alias_bundle.executable_aliases == ("Codex", "codex")
        for declared_alias in ("1 Codex\n", "1 codex\n"):
            probe = module.probe_processes(alias_inventory, lambda payload=declared_alias: payload)
            assert probe.status == "probe_failed" and probe.reason == "unresolved-writer-executable"
        for canonical_basename in ("1 Codex-real\n", "1 codex-embedded-real\n"):
            probe = module.probe_processes(alias_inventory, lambda payload=canonical_basename: payload)
            assert probe.status == "probe_failed" and probe.reason == "unresolved-writer-executable"
        assert module.probe_processes(alias_inventory, lambda: "1 codexish\n").status == "clear"
        # Alias drift is gated by the writer fingerprint so authority is re-evaluated.
        drifted_alias_bundle = module.AppBundle(
            alias_bundle.name,
            alias_bundle.path,
            alias_bundle.accepted,
            alias_bundle.identity_complete,
            alias_bundle.executable,
            alias_bundle.executables,
            alias_bundle.issue,
            alias_bundle.version,
            alias_bundle.executable_aliases + ("codex-drift",),
        )
        assert (
            module.RuntimeInventory((alias_bundle,), ()).writer_fingerprint
            != module.RuntimeInventory((drifted_alias_bundle,), ()).writer_fingerprint
        )

        # Canonical dedupe collapses a PATH `codex` and an explicit `CODEX_CLI_PATH`
        # `private-explicit-codex` that both resolve to `codex-real` into one installation,
        # retaining only the first path. Writer safety must still fail closed on every
        # discovered alias basename, not just the retained one.
        explicit_alias = bin_dir / "private-explicit-codex"
        explicit_alias.symlink_to(real)
        deduped_inventory = inventory(module, [chatgpt], [bin_dir], env=str(explicit_alias))
        deduped_clis = deduped_inventory.clis
        assert len(deduped_clis) == 1
        assert deduped_clis[0].path == bin_dir / "codex"
        assert deduped_clis[0].sources == ("path", "env")
        assert deduped_clis[0].aliases == ("codex", "private-explicit-codex")
        assert deduped_inventory.writer_identity_complete
        for writer_name in ("1 codex\n", "1 private-explicit-codex\n", "1 codex-real\n"):
            probe = module.probe_processes(deduped_inventory, lambda payload=writer_name: payload)
            assert probe.status == "probe_failed" and probe.reason == "unresolved-writer-executable"
        for benign in ("1 codex-helper\n", "43 Codex Helper\n", "1 private-explicit\n"):
            assert module.probe_processes(deduped_inventory, lambda payload=benign: payload).status == "clear"
        # The collapsed alias name must not leak into default (non-detail) reporting.
        deduped_report = io.StringIO()
        with contextlib.redirect_stdout(deduped_report):
            module.report_runtime_inventory(deduped_inventory, details=False)
        assert "private-explicit-codex" not in deduped_report.getvalue()
        # Alias-only CLI drift (identical sources/path/canonical/identity/version) must still
        # change the writer fingerprint so a collapsed-alias change re-evaluates authority.
        base_cli = deduped_clis[0]
        drifted_cli = replace(base_cli, aliases=base_cli.aliases + ("private-explicit-codex-2",))
        assert (
            base_cli.sources,
            base_cli.path,
            base_cli.canonical_path,
            base_cli.identity,
            base_cli.version,
        ) == (
            drifted_cli.sources,
            drifted_cli.path,
            drifted_cli.canonical_path,
            drifted_cli.identity,
            drifted_cli.version,
        )
        assert base_cli.aliases != drifted_cli.aliases
        assert (
            module.RuntimeInventory((), (base_cli,)).writer_fingerprint
            != module.RuntimeInventory((), (drifted_cli,)).writer_fingerprint
        )

        spaced = bundle(root, "Chat GPT.app")
        spaced_runtime = inventory(module, [spaced])
        spaced_main = (spaced / "Contents" / "MacOS" / "Codex").resolve()
        ps_shape = f"  314 {spaced_main}\n"
        parsed_ps = module.parse_process_output(ps_shape)
        assert parsed_ps is not None
        assert parsed_ps == (module.ProcessRecord(314, spaced_main, ""),)
        assert module.probe_processes(spaced_runtime, lambda: ps_shape).status == "blocked"

        runner_commands = []
        original_system = module.platform.system
        original_check_output = module.subprocess.check_output
        module.platform.system = lambda: "Darwin"

        def fake_ps(command, **kwargs):
            runner_commands.append((command, kwargs))
            return ps_shape

        module.subprocess.check_output = fake_ps
        try:
            assert module.macos_process_runner() == ps_shape
        finally:
            module.platform.system = original_system
            module.subprocess.check_output = original_check_output
        assert runner_commands[0][0] == ["ps", "-axo", "pid=,comm="]

        version_one = module.RuntimeInventory(
            runtime.bundles,
            tuple(
                module.CliInstallation(
                    cli.sources,
                    cli.path,
                    cli.canonical_path,
                    cli.identity,
                    "codex 1.2.3",
                )
                for cli in runtime.clis
            ),
        )
        version_two = module.RuntimeInventory(
            runtime.bundles,
            tuple(
                module.CliInstallation(
                    cli.sources,
                    cli.path,
                    cli.canonical_path,
                    cli.identity,
                    "codex 9.9.9",
                )
                for cli in runtime.clis
            ),
        )
        assert version_one.writer_fingerprint == version_two.writer_fingerprint

        def failed():
            raise OSError("ps failed")

        assert module.probe_processes(runtime, failed).status == "probe_failed"
        blocked = module.probe_processes(runtime, lambda: f"77\t{main_exe.resolve()}\tsecret")
        safe = "\n".join(blocked.report())
        detailed = "\n".join(blocked.report(details=True))
        assert str(main_exe.resolve()) not in safe and "pid=77" not in safe and "secret" not in safe
        assert str(main_exe.resolve()) in detailed and "pid=77" in detailed and "secret" in detailed
        try:
            blocked.status = "clear"
            raise AssertionError("ProcessProbe must be frozen")
        except FrozenInstanceError:
            pass

    print("runtime discovery tests passed")


if __name__ == "__main__":
    main()
