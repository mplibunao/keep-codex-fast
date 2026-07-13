#!/usr/bin/env python3
"""Backup-first Codex local-state maintenance.

Default mode is a read-only, privacy-safe report. Use --apply to archive/move/normalize.
"""

from __future__ import annotations

import argparse
import hashlib
import json
import os
import platform
import plistlib
import re
import shutil
import sqlite3
import stat
import subprocess
import sys
import time
from dataclasses import dataclass
from datetime import datetime, timedelta
from pathlib import Path


DEFAULT_TITLE_LIMIT = 120
DEFAULT_PREVIEW_LIMIT = 240
SUPPORTED_STATE_MIGRATION = 40
SUPPORTED_LOG_MIGRATION = 2
SQLITE_CANDIDATE_SUFFIXES = (".sqlite", ".db")
SQLITE_COMPANION_SUFFIXES = ("-wal", "-shm", "-journal")
STORE_CANDIDATE_STATUSES = (
    "compatible",
    "lower-version",
    "failed-migration",
    "missing-field",
    "rollout-inconsistent",
    "corrupt",
    "unknown",
)
STATE_CORE_COLUMN_AFFINITIES = {
    "id": "TEXT",
    "title": "TEXT",
    "rollout_path": "TEXT",
    "updated_at": "INTEGER",
}
SQLX_MIGRATION_COLUMN_AFFINITIES = {
    "version": "INTEGER",
    "description": "TEXT",
    "installed_on": "NUMERIC",
    "success": "NUMERIC",
    "checksum": "BLOB",
    "execution_time": "INTEGER",
}
LOG_COLUMN_AFFINITIES = {
    "id": "INTEGER",
    "ts": "INTEGER",
    "ts_nanos": "INTEGER",
    "level": "TEXT",
    "target": "TEXT",
    "feedback_log_body": "TEXT",
    "module_path": "TEXT",
    "file": "TEXT",
    "line": "INTEGER",
    "thread_id": "TEXT",
    "process_uuid": "TEXT",
    "estimated_bytes": "INTEGER",
}
LOG_ROLE_ANCHORS = {
    "ts_nanos",
    "feedback_log_body",
    "process_uuid",
    "estimated_bytes",
}
LOG_ROLE_CORE_FIELDS = {"id", "ts", "level", "target"}
APP_SERVER_TABLE_COLUMN_AFFINITIES = {
    "local_app_server_feature_enablement": {
        "feature_name": "TEXT",
        "enabled": "INTEGER",
        "updated_at": "INTEGER",
    },
    "local_thread_catalog": {
        "host_id": "TEXT",
        "thread_id": "TEXT",
        "source_kind": "TEXT",
        "observation_sequence": "INTEGER",
    },
    "local_thread_catalog_hosts": {
        "host_id": "TEXT",
        "host_kind": "TEXT",
    },
    "local_thread_catalog_metadata": {
        "id": "INTEGER",
        "catalog_revision": "INTEGER",
    },
    "local_thread_catalog_sync_state": {
        "host_id": "TEXT",
        "watermark_updated_at": "REAL",
        "initial_build_complete": "INTEGER",
        "observation_sequence": "INTEGER",
    },
}


@dataclass
class SessionCandidate:
    size: int
    thread_id: str
    title: str | None
    source: Path
    relative: Path
    updated_at: int | None
    selected_archived: int | None
    selected_archived_at: int | None


@dataclass(frozen=True)
class PinSourceReadResult:
    status: str
    ordered_thread_ids: tuple[str, ...] = ()

    @property
    def ok(self) -> bool:
        return self.status == "ok"

    @property
    def pinned_thread_ids(self) -> frozenset[str]:
        return frozenset(self.ordered_thread_ids)


@dataclass(frozen=True)
class ArchiveSessionsResult:
    archived_count: int = 0
    must_stop_later_mutations: bool = False


@dataclass
class ThreadMetadataRepair:
    thread_id: str
    selected_title: str | None
    selected_preview: str | None
    old_title: str | None
    new_title: str | None
    old_preview: str | None
    new_preview: str | None


@dataclass(frozen=True)
class StoreCandidateEvidence:
    path: Path
    scope: str
    role: str
    status: str
    migration_version: int | None
    tables: tuple[str, ...]
    companions: tuple[Path, ...]
    capabilities: tuple[str, ...] = ()
    missing_fields: tuple[str, ...] = ()
    issues: tuple[str, ...] = ()
    state_like: bool = False
    log_like: bool = False


@dataclass(frozen=True)
class StoreFileIdentity:
    canonical_path: Path
    device: int
    inode: int


@dataclass(frozen=True)
class StoreFamilyIdentity:
    main: StoreFileIdentity
    companions: tuple[StoreFileIdentity, ...]


@dataclass(frozen=True)
class LogStoreContract:
    status: str
    log: StoreCandidateEvidence | None
    reason: str
    family_identity: StoreFamilyIdentity | None = None

    @property
    def supported(self) -> bool:
        return (
            self.status == "supported"
            and self.log is not None
            and self.family_identity is not None
        )


@dataclass(frozen=True)
class StateMutationColumns:
    preview: str | None
    archive_markers: tuple[str, ...]


@dataclass(frozen=True)
class StoreContract:
    status: str
    state: StoreCandidateEvidence | None
    candidates: tuple[StoreCandidateEvidence, ...]
    sessions_root: Path
    reason: str
    state_identity: StoreFileIdentity | None = None
    logs: LogStoreContract = LogStoreContract("missing", None, "no-log-signature")

    @property
    def supported(self) -> bool:
        return (
            self.status == "supported"
            and self.state is not None
            and self.state_identity is not None
        )

    @property
    def legacy_candidates(self) -> tuple[StoreCandidateEvidence, ...]:
        return tuple(candidate for candidate in self.candidates if candidate.scope == "legacy")


@dataclass(frozen=True)
class AppBundle:
    name: str
    path: Path
    accepted: bool
    identity_complete: bool
    executable: Path | None = None
    executables: tuple[Path, ...] = ()
    issue: str | None = None
    version: str | None = None
    # Declared basenames of the bundle executables before symlink resolution. A
    # same-directory alias (e.g. `Contents/MacOS/Codex -> Codex-real`) resolves to a
    # different canonical basename, so an unresolved `ps` record would report the
    # alias name that `executables` no longer carries.
    executable_aliases: tuple[str, ...] = ()


@dataclass(frozen=True)
class CliInstallation:
    sources: tuple[str, ...]
    path: Path
    canonical_path: Path | None
    identity: str
    version: str | None
    # Every discovered path basename for this installation. Canonical dedupe collapses
    # differently named aliases (e.g. PATH `codex` and an explicit `CODEX_CLI_PATH`
    # symlink) that resolve to one executable, so `path` alone forgets the other names an
    # unresolved `ps` record could present.
    aliases: tuple[str, ...] = ()


@dataclass(frozen=True)
class RuntimeInventory:
    bundles: tuple[AppBundle, ...]
    clis: tuple[CliInstallation, ...]

    @property
    def writer_identity_complete(self) -> bool:
        has_writer = any(bundle.accepted for bundle in self.bundles) or bool(self.clis)
        return has_writer and all(bundle.identity_complete for bundle in self.bundles) and all(
            cli.canonical_path is not None for cli in self.clis
        )

    @property
    def writer_fingerprint(self) -> tuple[tuple[object, ...], ...]:
        bundles = tuple(
            (
                "bundle",
                bundle.path,
                bundle.accepted,
                bundle.identity_complete,
                bundle.executable,
                bundle.executables,
                bundle.executable_aliases,
            )
            for bundle in self.bundles
        )
        clis = tuple(
            ("cli", cli.sources, cli.path, cli.canonical_path, cli.identity, cli.aliases)
            for cli in self.clis
        )
        return bundles + clis


@dataclass(frozen=True)
class ProcessRecord:
    pid: int
    executable: Path
    arguments: str


@dataclass(frozen=True)
class ProcessProbe:
    status: str
    blockers: tuple[ProcessRecord, ...] = ()
    reason: str | None = None

    def report(self, *, details: bool = False) -> tuple[str, ...]:
        lines = [f"process_probe {self.status}"]
        for record in self.blockers:
            token = hashlib.sha256(str(record.executable).encode()).hexdigest()[:12]
            if details:
                lines.append(f"blocker pid={record.pid} executable={record.executable} args={record.arguments}")
            else:
                lines.append(f"blocker id={token}")
        if self.reason and details:
            lines.append(f"reason={self.reason}")
        return tuple(lines)


@dataclass(frozen=True)
class MutationDecision:
    requested_mode: str
    effective_mode: str
    state_authorized: bool
    runtime_authorized: bool
    process_status: str
    perform_backup: bool
    apply_state: bool
    apply_maintenance: bool
    rotate_log_family: bool
    blocked_reason: str | None = None


def _inside(path: Path, root: Path) -> bool:
    try:
        path.relative_to(root)
        return True
    except ValueError:
        return False


def discover_app_bundles(candidates: tuple[Path, ...]) -> tuple[AppBundle, ...]:
    bundles: list[AppBundle] = []
    for candidate in candidates:
        if not candidate.exists():
            continue
        name = candidate.name
        canonical_bundle = canonical_path(candidate)
        plist_path = candidate / "Contents" / "Info.plist"
        try:
            with plist_path.open("rb") as handle:
                info = plistlib.load(handle)
        except (OSError, plistlib.InvalidFileException):
            bundles.append(AppBundle(name, candidate, False, False, issue="bad_plist"))
            continue
        if info.get("CFBundleIdentifier") != "com.openai.codex":
            bundles.append(AppBundle(name, candidate, False, False, issue="wrong_bundle_id"))
            continue
        version_value = info.get("CFBundleShortVersionString") or info.get("CFBundleVersion")
        version = str(version_value) if version_value is not None else None
        main_name = info.get("CFBundleExecutable")
        macos_root = canonical_bundle / "Contents" / "MacOS"
        direct_name = isinstance(main_name, str) and Path(main_name).name == main_name
        main = macos_root / main_name if direct_name else None
        canonical_main = canonical_path(main) if main is not None else None
        if (
            canonical_main is None
            or canonical_main.parent != canonical_path(macos_root)
            or not main.is_file()
            or not os.access(main, os.X_OK)
        ):
            bundles.append(
                AppBundle(
                    name,
                    candidate,
                    True,
                    False,
                    issue="missing_main_executable",
                    version=version,
                )
            )
            continue
        found = {canonical_main}
        alias_names = {main.name}
        embedded = canonical_bundle / "Contents" / "Resources" / "codex"
        if embedded.exists() or embedded.is_symlink():
            canonical_embedded = canonical_path(embedded)
            if (
                not embedded.is_file()
                or not os.access(embedded, os.X_OK)
                or not _inside(canonical_embedded, canonical_bundle)
            ):
                bundles.append(
                    AppBundle(
                        name,
                        canonical_bundle,
                        True,
                        False,
                        canonical_main,
                        tuple(sorted(found)),
                        "invalid_embedded_cli",
                        version,
                        executable_aliases=tuple(sorted(alias_names)),
                    )
                )
                continue
            found.add(canonical_embedded)
            alias_names.add(embedded.name)
        bundles.append(
            AppBundle(
                name,
                canonical_bundle,
                True,
                True,
                canonical_main,
                tuple(sorted(found)),
                version=version,
                executable_aliases=tuple(sorted(alias_names)),
            )
        )
    return tuple(bundles)


def discover_cli_installations(
    *,
    path_entries: tuple[Path, ...],
    env_cli_path: str | None,
    version_runner,
) -> tuple[CliInstallation, ...]:
    candidates = [("path", entry / "codex") for entry in path_entries]
    if env_cli_path:
        candidates.append(("env", Path(env_cli_path).expanduser()))
    seen: dict[Path, int] = {}
    result: list[CliInstallation] = []
    for source, path in candidates:
        if not path.is_file() or not os.access(path, os.X_OK):
            continue
        try:
            with path.open("rb") as handle:
                first = handle.read(2)
        except OSError:
            continue
        wrapper = first == b"#!"
        resolved = None if wrapper else canonical_path(path)
        key = resolved or canonical_path(path)
        if key in seen:
            index = seen[key]
            existing = result[index]
            merged_sources = (
                existing.sources if source in existing.sources else existing.sources + (source,)
            )
            merged_aliases = (
                existing.aliases if path.name in existing.aliases else existing.aliases + (path.name,)
            )
            if merged_sources != existing.sources or merged_aliases != existing.aliases:
                result[index] = CliInstallation(
                    merged_sources,
                    existing.path,
                    existing.canonical_path,
                    existing.identity,
                    existing.version,
                    merged_aliases,
                )
            continue
        seen[key] = len(result)
        try:
            version = version_runner(path)
        except Exception:
            version = None
        result.append(
            CliInstallation(
                (source,),
                path,
                resolved,
                "script_wrapper" if wrapper else "binary",
                version,
                (path.name,),
            )
        )
    return tuple(result)


def discover_runtime_inventory(
    *, candidates: tuple[Path, ...], path_entries: tuple[Path, ...], env_cli_path: str | None, version_runner
) -> RuntimeInventory:
    return RuntimeInventory(
        discover_app_bundles(candidates),
        discover_cli_installations(path_entries=path_entries, env_cli_path=env_cli_path, version_runner=version_runner),
    )


def command_version_for_path(path: Path) -> str | None:
    return command_version([str(path), "--version"])


def default_app_bundle_candidates() -> tuple[Path, ...]:
    return (
        Path("/Applications/ChatGPT.app"),
        Path("/Applications/Codex.app"),
        Path.home() / "Applications" / "ChatGPT.app",
        Path.home() / "Applications" / "Codex.app",
    )


def discover_current_runtime() -> RuntimeInventory:
    path_entries = tuple(
        Path(entry).expanduser()
        for entry in os.environ.get("PATH", "").split(os.pathsep)
        if entry
    )
    return discover_runtime_inventory(
        candidates=default_app_bundle_candidates(),
        path_entries=path_entries,
        env_cli_path=os.environ.get("CODEX_CLI_PATH"),
        version_runner=command_version_for_path,
    )


def _reported_version(value: str | None, details: bool) -> str:
    if value is None:
        return "unavailable"
    if details:
        return value.replace("\n", " ").replace("\r", " ")
    match = re.search(r"\b\d+(?:\.\d+){1,3}(?:[-+][A-Za-z0-9.-]+)?\b", value)
    return match.group(0) if match else "available"


def report_runtime_inventory(inventory: RuntimeInventory, details: bool) -> None:
    completeness = "complete" if inventory.writer_identity_complete else "incomplete"
    report(
        f"runtime_contract writer_identity={completeness} "
        f"bundles={len(inventory.bundles)} clis={len(inventory.clis)}"
    )
    for index, bundle in enumerate(inventory.bundles, start=1):
        label = f"bundle_{index:03d}"
        version = _reported_version(bundle.version, details)
        issue = bundle.issue or "none"
        report(
            f"runtime_bundle {label} accepted={str(bundle.accepted).lower()} "
            f"identity_complete={str(bundle.identity_complete).lower()} version={version} issue={issue}"
        )
        if details:
            report(f"runtime_bundle_path {label} name={bundle.name} path={bundle.path}")
    for index, cli in enumerate(inventory.clis, start=1):
        label = f"cli_{index:03d}"
        version = _reported_version(cli.version, details)
        sources = ",".join(cli.sources)
        report(
            f"runtime_cli {label} sources={sources} identity={cli.identity} version={version}"
        )
        if details:
            report(f"runtime_cli_path {label} path={cli.path}")


def parse_process_output(output: str) -> tuple[ProcessRecord, ...] | None:
    if not output.strip():
        return None
    records: list[ProcessRecord] = []
    for line in output.splitlines():
        if "\t" in line:
            fields = line.split("\t", 2)
            if len(fields) != 3:
                return None
            pid_text, executable_text, arguments = fields
        else:
            fields = line.strip().split(None, 1)
            if len(fields) != 2:
                return None
            pid_text, executable_text = fields
            arguments = ""
        if not pid_text.isdigit() or not executable_text:
            return None
        executable = Path(executable_text)
        if executable.is_absolute():
            executable = canonical_path(executable)
        records.append(
            ProcessRecord(int(pid_text), executable, arguments)
        )
    return tuple(records) if records else None


def probe_processes(inventory: RuntimeInventory, runner) -> ProcessProbe:
    if not inventory.writer_identity_complete:
        return ProcessProbe("probe_failed", reason="writer_identity_incomplete")
    try:
        parsed = parse_process_output(runner())
    except Exception:
        return ProcessProbe("probe_failed", reason="runner_failure")
    if parsed is None:
        return ProcessProbe("probe_failed", reason="invalid_output")
    exact = {path for bundle in inventory.bundles if bundle.identity_complete for path in bundle.executables}
    exact.update(cli.canonical_path for cli in inventory.clis if cli.canonical_path is not None)
    roots = tuple(bundle.path for bundle in inventory.bundles if bundle.accepted and bundle.identity_complete)
    # Unresolved `ps` output reports a bare basename we cannot canonicalize, so a writer
    # launched through a PATH or bundle alias (e.g. `codex -> codex-real`) presents the
    # alias name, not the canonical one. Fail closed on both the canonical basenames and
    # the discovered alias basenames; absolute records still match `exact` exactly, so
    # unrelated names that merely contain a keyword stay clear.
    writer_names = {path.name for path in exact}
    writer_names.update(
        alias for cli in inventory.clis for alias in cli.aliases
    )
    writer_names.update(
        alias
        for bundle in inventory.bundles
        if bundle.identity_complete
        for alias in bundle.executable_aliases
    )
    unresolved_writer = any(
        not record.executable.is_absolute() and record.executable.name in writer_names
        for record in parsed
    )
    if unresolved_writer:
        return ProcessProbe("probe_failed", reason="unresolved-writer-executable")
    blockers = tuple(
        record
        for record in parsed
        if record.executable in exact
        or any(_inside(record.executable, root) for root in roots)
    )
    return ProcessProbe("blocked" if blockers else "clear", blockers)


def macos_process_runner() -> str:
    if platform.system() != "Darwin":
        raise RuntimeError("macOS process inventory is unavailable")
    return subprocess.check_output(
        ["ps", "-axo", "pid=,comm="],
        text=True,
        stderr=subprocess.DEVNULL,
    )


def probe_current_processes(inventory: RuntimeInventory) -> ProcessProbe:
    return probe_processes(inventory, macos_process_runner)


def wait_for_process_change(inventory: RuntimeInventory) -> ProcessProbe:
    while True:
        time.sleep(2)
        probe = probe_current_processes(inventory)
        if probe.status != "blocked":
            return probe


def now_stamp() -> str:
    return datetime.now().strftime("%Y%m%d-%H%M%S")


def codex_home_from_args(value: str | None) -> Path:
    if value:
        return Path(value).expanduser().resolve()
    override = os.environ.get("CODEX_HOME")
    if override:
        return Path(override).expanduser().resolve()
    return Path.home() / ".codex"


def documents_backup_root() -> Path:
    docs = Path.home() / "Documents" / "Codex" / "codex-backups"
    if docs.parent.exists() or platform.system() == "Windows":
        return docs
    return Path.home() / ".codex" / "backups"


def size_bytes(path: Path) -> int:
    if not path.exists():
        return 0
    if path.is_file():
        return path.stat().st_size
    total = 0
    for item in path.rglob("*"):
        if item.is_file():
            try:
                total += item.stat().st_size
            except OSError:
                pass
    return total


def gb(value: int) -> str:
    return f"{value / 1024 / 1024 / 1024:.3f}"


def mb(value: int) -> str:
    return f"{value / 1024 / 1024:.1f}"


def report(line: str) -> None:
    print(line)


def report_artifact(label: str, path: Path, details: bool) -> None:
    report(f"{label} {path}" if details else f"{label} created")


def manifest_contract_identity(contract: StoreContract) -> dict[str, object]:
    """Serialize the selected state contract identity for private recovery artifacts."""

    if not contract.supported or contract.state is None or contract.state_identity is None:
        raise RuntimeError("source state contract is unavailable")
    identity = contract.state_identity
    return {
        "canonical_path": str(identity.canonical_path),
        "device": identity.device,
        "inode": identity.inode,
        "migration_version": contract.state.migration_version,
        "tables": list(contract.state.tables),
        "capabilities": list(contract.state.capabilities),
        "sessions_root": str(canonical_path(contract.sessions_root)),
    }


def fsync_parent_directory(path: Path) -> None:
    """Make a completed atomic rename durable on the containing filesystem."""

    directory_fd = os.open(path.parent, os.O_RDONLY)
    try:
        os.fsync(directory_fd)
    finally:
        os.close(directory_fd)


def create_directory_hierarchy_durably(directory: Path) -> None:
    """Create each missing directory only after its parent can durably name it."""

    missing: list[Path] = []
    current = directory
    while not os.path.lexists(current):
        missing.append(current)
        if current.parent == current:
            raise RuntimeError("directory hierarchy has no trusted ancestor")
        current = current.parent
    metadata = current.lstat()
    if current.is_symlink() or not stat.S_ISDIR(metadata.st_mode):
        raise RuntimeError("directory hierarchy ancestor is untrusted")
    for child in reversed(missing):
        child.mkdir()
        fsync_parent_directory(child)


def write_text_durably(path: Path, content: str) -> None:
    """Atomically persist text and its directory entry."""

    temporary = path.with_name(f".{path.name}.tmp")
    with temporary.open("w", encoding="utf-8") as handle:
        handle.write(content)
        handle.flush()
        os.fsync(handle.fileno())
    os.replace(temporary, path)
    fsync_parent_directory(path)


def write_manifest_records_durably(
    manifest: Path,
    records: list[dict[str, object]],
) -> None:
    """Atomically persist the complete recovery journal before crossing a mutation boundary."""

    write_text_durably(
        manifest,
        "".join(json.dumps(record, ensure_ascii=False) + "\n" for record in records),
    )


class DurableManifestJournal:
    """Persist prepared and completed item states without owning mutations."""

    def __init__(self, manifest: Path, operation_kind: str) -> None:
        self.manifest = manifest
        self.operation_kind = operation_kind
        self._records: list[dict[str, object]] = []

    def prepare(self, fields: dict[str, object]) -> dict[str, object]:
        record = {
            "operation_kind": self.operation_kind,
            "completion_state": "prepared",
            **fields,
        }
        self._records.append(record)
        write_manifest_records_durably(self.manifest, self._records)
        return record

    def complete(self, record: dict[str, object]) -> None:
        record["completion_state"] = "completed"
        write_manifest_records_durably(self.manifest, self._records)


def sqlite_connect(path: Path, *, readonly: bool) -> sqlite3.Connection:
    if readonly:
        conn = sqlite3.connect(
            f"{canonical_path(path).as_uri()}?mode=ro",
            uri=True,
            timeout=2,
        )
        try:
            conn.execute("pragma query_only=on")
        except Exception:
            conn.close()
            raise
        return conn
    return sqlite3.connect(
        f"{canonical_path(path).as_uri()}?mode=rw",
        uri=True,
        timeout=2,
    )


def sqlite_connect_authorized(
    path: Path,
    identity: StoreFileIdentity,
    *,
    readonly: bool,
) -> sqlite3.Connection:
    """Open only the file identity that discovery authorized."""

    require_store_identity(path, identity)
    conn = sqlite_connect(path, readonly=readonly)
    try:
        require_store_identity(path, identity)
    except Exception:
        conn.close()
        raise
    return conn


def canonical_path(path: Path) -> Path:
    try:
        return path.resolve(strict=False)
    except OSError:
        return path.absolute()


def command_version(command: list[str]) -> str | None:
    try:
        return subprocess.check_output(command, text=True, stderr=subprocess.STDOUT, timeout=5).strip()
    except Exception:
        return None


def sqlite_backup(src: Path, dst: Path) -> None:
    if not src.is_file():
        raise FileNotFoundError("selected state store is unavailable")
    dst.parent.mkdir(parents=True, exist_ok=True)
    source = sqlite_connect(src, readonly=True)
    try:
        target = sqlite3.connect(dst)
        try:
            source.backup(target)
        finally:
            target.close()
    finally:
        source.close()


def copy_if_exists(src: Path, dst: Path) -> None:
    if not src.exists() and not src.is_symlink():
        return
    dst.parent.mkdir(parents=True, exist_ok=True)
    if src.is_symlink():
        shutil.copy2(src, dst, follow_symlinks=False)
    elif src.is_dir():
        shutil.copytree(src, dst, symlinks=True)
    else:
        shutil.copy2(src, dst)
    report(f"backed_up {src.name}")


def backup_metadata(
    codex_home: Path,
    state_db: Path,
    backup_root: Path,
    *,
    expected_identity: StoreFileIdentity,
) -> None:
    destination_is_inside_home = _inside(backup_root.absolute(), codex_home.absolute()) or _inside(
        canonical_path(backup_root),
        canonical_path(codex_home),
    )
    if destination_is_inside_home:
        report("backup_blocked reason=destination_inside_codex_home")
        raise RuntimeError("backup destination is inside Codex home")

    if backup_root.exists():
        try:
            destination_is_empty = backup_root.is_dir() and not any(backup_root.iterdir())
        except OSError:
            report("backup_blocked reason=destination_unreadable")
            raise RuntimeError("backup destination is unreadable") from None
        if not destination_is_empty:
            report("backup_blocked reason=destination_not_empty")
            raise RuntimeError("backup destination is not empty")

    require_store_identity(state_db, expected_identity)
    backup_root.mkdir(parents=True, exist_ok=True)
    for name in [
        ".codex-global-state.json",
        "config.toml",
        "history.jsonl",
        "session_index.jsonl",
        "memories",
        "skills",
        "rules",
        "plugins",
        "automations",
    ]:
        copy_if_exists(codex_home / name, backup_root / name)
    sqlite_backup(state_db, backup_root / state_db.name)
    require_store_identity(state_db, expected_identity)


def load_pinned_thread_ids(codex_home: Path) -> PinSourceReadResult:
    path = codex_home / ".codex-global-state.json"
    try:
        raw = path.read_text(encoding="utf-8")
    except FileNotFoundError:
        return PinSourceReadResult("missing")
    except (OSError, UnicodeError):
        return PinSourceReadResult("unreadable")

    try:
        data = json.loads(raw)
    except json.JSONDecodeError:
        return PinSourceReadResult("malformed")
    if not isinstance(data, dict):
        return PinSourceReadResult("wrong_type")
    if "pinned-thread-ids" not in data:
        return PinSourceReadResult("field_missing")
    ordered_thread_ids = data["pinned-thread-ids"]
    if not isinstance(ordered_thread_ids, list) or any(
        not isinstance(item, str) for item in ordered_thread_ids
    ):
        return PinSourceReadResult("wrong_type")
    return PinSourceReadResult("ok", tuple(ordered_thread_ids))


def pin_source_block_reason(
    selected: PinSourceReadResult,
    current: PinSourceReadResult,
) -> str | None:
    if not selected.ok:
        return f"pin_source_{selected.status}"
    if not current.ok:
        return f"pin_source_{current.status}"
    if current.ordered_thread_ids != selected.ordered_thread_ids:
        return "pin_source_changed"
    return None


def normalize_extended_path(value: str) -> str:
    if value.startswith("\\\\?\\UNC\\"):
        return "\\\\" + value[8:]
    if value.startswith("\\\\?\\"):
        return value[4:]
    return value


def table_columns(conn: sqlite3.Connection, table: str) -> set[str]:
    try:
        return {row[1] for row in conn.execute(f'pragma table_info("{table}")').fetchall()}
    except sqlite3.Error:
        return set()


def has_threads_columns(conn: sqlite3.Connection, required: set[str]) -> bool:
    return required.issubset(table_columns(conn, "threads"))


def state_mutation_columns(contract: StoreContract) -> StateMutationColumns:
    if not contract.supported or contract.state is None:
        raise RuntimeError("state mutation contract is unavailable")
    capabilities = contract.state.capabilities
    preview = next(
        (
            capability.removeprefix("preview:")
            for capability in capabilities
            if capability.startswith("preview:")
        ),
        None,
    )
    archive_markers = tuple(
        name
        for name in ("archived", "archived_at")
        if f"archive:{name}" in capabilities
    )
    return StateMutationColumns(preview, archive_markers)


def active_unarchived_expr(archive_markers: tuple[str, ...]) -> str:
    # Only affinity-qualified contract markers participate, so unsupported same-name columns
    # cannot change selection or be normalized as a side effect of maintenance.
    clauses: list[str] = []
    if "archived" in archive_markers:
        clauses.append("COALESCE(archived,0)=0")
    if "archived_at" in archive_markers:
        clauses.append("archived_at is null")
    if not clauses:
        return "(1=0)"
    return "(" + " and ".join(clauses) + ")"


def _sqlite_affinity(declared_type: str) -> str:
    normalized = declared_type.upper()
    if "INT" in normalized:
        return "INTEGER"
    if any(token in normalized for token in ("CHAR", "CLOB", "TEXT")):
        return "TEXT"
    if not normalized or "BLOB" in normalized:
        return "BLOB"
    if any(token in normalized for token in ("REAL", "FLOA", "DOUB")):
        return "REAL"
    return "NUMERIC"


def _affinity_gaps(actual: dict[str, str], required: dict[str, str]) -> tuple[str, ...]:
    # Shared mechanical comparison for every required-column schema check: report each required
    # column that is absent (bare name) or declared with the wrong SQLite affinity
    # (name:expected). Callers own what a gap means; iteration follows the required mapping so
    # gap ordering stays stable regardless of how the observed columns were enumerated.
    gaps: list[str] = []
    for name, expected_affinity in required.items():
        declared_type = actual.get(name)
        if declared_type is None:
            gaps.append(name)
        elif _sqlite_affinity(declared_type) != expected_affinity:
            gaps.append(f"{name}:{expected_affinity.lower()}")
    return tuple(gaps)


def _strict_canonical_path(path: Path) -> Path | None:
    try:
        return path.resolve(strict=False)
    except (OSError, RuntimeError):
        return None


def _store_file_identity(path: Path) -> StoreFileIdentity | None:
    canonical = _strict_canonical_path(path)
    if canonical is None:
        return None
    try:
        file_stat = canonical.stat()
        if not stat.S_ISREG(file_stat.st_mode):
            return None
    except OSError:
        return None
    return StoreFileIdentity(canonical, file_stat.st_dev, file_stat.st_ino)


def require_store_identity(path: Path, expected: StoreFileIdentity) -> None:
    """Prevent pathname replacement from redirecting backup or mutation to another store."""

    if _store_file_identity(path) != expected:
        raise RuntimeError("selected state store identity changed")


def _store_family_identity(
    candidate: StoreCandidateEvidence,
) -> StoreFamilyIdentity | None:
    try:
        if candidate.path.is_symlink() or any(path.is_symlink() for path in candidate.companions):
            return None
    except OSError:
        return None
    main = _store_file_identity(candidate.path)
    if main is None:
        return None
    companion_identities: list[StoreFileIdentity] = []
    for companion in candidate.companions:
        identity = _store_file_identity(companion)
        if identity is None or identity.canonical_path.parent != main.canonical_path.parent:
            return None
        companion_identities.append(identity)
    return StoreFamilyIdentity(main, tuple(companion_identities))


def require_store_family_identity(
    candidate: StoreCandidateEvidence,
    expected: StoreFamilyIdentity,
) -> None:
    current_candidate = StoreCandidateEvidence(
        candidate.path,
        candidate.scope,
        candidate.role,
        candidate.status,
        candidate.migration_version,
        candidate.tables,
        _sqlite_companions(candidate.path),
    )
    if _store_family_identity(current_candidate) != expected:
        raise RuntimeError("selected log store family identity changed")


def _is_sqlite_candidate(path: Path) -> bool:
    lowered = path.name.lower()
    if lowered.endswith(SQLITE_COMPANION_SUFFIXES):
        return False
    return path.suffix.lower() in SQLITE_CANDIDATE_SUFFIXES


def enumerate_sqlite_candidates(codex_home: Path) -> tuple[tuple[Path, str], ...]:
    """Return direct live and legacy SQLite entries without opening or creating anything."""

    candidates: list[tuple[Path, str]] = []
    for directory, scope in ((codex_home, "top-level"), (codex_home / "sqlite", "legacy")):
        try:
            entries = tuple(directory.iterdir())
        except OSError:
            continue
        for path in entries:
            try:
                is_file = path.is_file()
            except OSError:
                continue
            if is_file and _is_sqlite_candidate(path):
                candidates.append((path, scope))
    candidates.sort(key=lambda item: (0 if item[1] == "top-level" else 1, item[0].name, str(item[0])))
    return tuple(candidates)


def _sqlite_companions(path: Path) -> tuple[Path, ...]:
    companions: list[Path] = []
    for suffix in SQLITE_COMPANION_SUFFIXES:
        companion = Path(f"{path}{suffix}")
        if os.path.lexists(companion):
            companions.append(companion)
    return tuple(companions)


def _candidate_stays_in_scope(path: Path, scope: str, sessions_root: Path) -> bool:
    codex_home = sessions_root.parent
    expected_parent = codex_home if scope == "top-level" else codex_home / "sqlite"
    canonical_path_value = _strict_canonical_path(path)
    canonical_parent = _strict_canonical_path(expected_parent)
    return (
        canonical_path_value is not None
        and canonical_parent is not None
        and canonical_path_value.parent == canonical_parent
    )


def _schema_objects(conn: sqlite3.Connection) -> dict[str, str]:
    rows = conn.execute(
        "select name, type from sqlite_master "
        "where type in ('table', 'view') and name not like 'sqlite_%' order by name"
    ).fetchall()
    return {str(name): str(object_type) for name, object_type in rows}


def _strict_table_info(conn: sqlite3.Connection, table: str) -> dict[str, str]:
    return {
        str(row[1]): str(row[2] or "")
        for row in conn.execute(f'pragma table_info("{table}")').fetchall()
    }


def _migration_evidence(
    conn: sqlite3.Connection,
    objects: dict[str, str],
    *,
    minimum_version: int = SUPPORTED_STATE_MIGRATION,
    role: str = "state",
) -> tuple[str, int | None, tuple[str, ...]]:
    if objects.get("_sqlx_migrations") != "table":
        return "unknown", None, ("missing-ordinary-sqlx-migrations",)
    columns = _strict_table_info(conn, "_sqlx_migrations")
    if not set(SQLX_MIGRATION_COLUMN_AFFINITIES).issubset(columns):
        return "unknown", None, ("invalid-sqlx-migration-fields",)
    # The field-presence check above guarantees every required column exists, so a gap here can
    # only be an affinity mismatch; collapse it to the migration-generic failure name.
    if _affinity_gaps(columns, SQLX_MIGRATION_COLUMN_AFFINITIES):
        return "unknown", None, ("invalid-sqlx-migration-affinities",)

    rows = conn.execute('select version, success from "_sqlx_migrations"').fetchall()
    if not rows:
        return "unknown", None, ("empty-sqlx-migrations",)

    versions: list[int] = []
    failed = False
    for version, success in rows:
        if not isinstance(version, (int, float)) or isinstance(version, bool):
            return "unknown", None, ("nonnumeric-sqlx-migration-version",)
        numeric_version = float(version)
        if not numeric_version.is_integer():
            return "unknown", None, ("nonintegral-sqlx-migration-version",)
        versions.append(int(numeric_version))
        if not isinstance(success, (int, float)) or isinstance(success, bool) or float(success) != 1.0:
            failed = True

    migration_version = max(versions)
    if failed:
        return "failed-migration", migration_version, ("unsuccessful-sqlx-migration",)
    if migration_version < minimum_version:
        return "lower-version", migration_version, (f"{role}-migration-below-baseline",)
    return "compatible", migration_version, ()


def _state_schema_evidence(
    conn: sqlite3.Connection,
) -> tuple[tuple[str, ...], tuple[str, ...], tuple[str, ...]]:
    columns = _strict_table_info(conn, "threads")
    missing: list[str] = list(_affinity_gaps(columns, STATE_CORE_COLUMN_AFFINITIES))

    archive_markers = tuple(
        name
        for name in ("archived", "archived_at")
        if name in columns and _sqlite_affinity(columns[name]) == "INTEGER"
    )
    if not archive_markers:
        missing.append("archived|archived_at")

    preview_column = next(
        (
            name
            for name in ("preview", "first_user_message")
            if name in columns and _sqlite_affinity(columns[name]) == "TEXT"
        ),
        None,
    )
    if preview_column is None:
        missing.append("preview|first_user_message")

    capabilities = ["threads"]
    capabilities.extend(f"archive:{name}" for name in archive_markers)
    if preview_column is not None:
        capabilities.append(f"preview:{preview_column}")
    return tuple(capabilities), tuple(missing), tuple(columns)


def _log_role_is_recognized(columns: dict[str, str]) -> bool:
    return LOG_ROLE_ANCHORS.issubset(columns) and LOG_ROLE_CORE_FIELDS.issubset(columns)


def _inspect_log_candidate(
    path: Path,
    *,
    scope: str,
    companions: tuple[Path, ...],
    conn: sqlite3.Connection,
    objects: dict[str, str],
    tables: tuple[str, ...],
) -> StoreCandidateEvidence | None:
    if "logs" not in objects:
        return None
    columns = _strict_table_info(conn, "logs")
    if not _log_role_is_recognized(columns):
        return None
    if objects.get("logs") != "table":
        return StoreCandidateEvidence(
            path,
            scope,
            "log",
            "missing-field",
            None,
            tables,
            companions,
            missing_fields=("logs:ordinary-table",),
            issues=("logs-not-ordinary-table",),
            log_like=True,
        )

    migration_status, migration_version, migration_issues = _migration_evidence(
        conn,
        objects,
        minimum_version=SUPPORTED_LOG_MIGRATION,
        role="log",
    )
    if migration_status == "unknown":
        return StoreCandidateEvidence(
            path,
            scope,
            "log",
            "missing-field",
            migration_version,
            tables,
            companions,
            capabilities=("logs",),
            missing_fields=("sqlx-migration-contract",),
            issues=migration_issues,
            log_like=True,
        )
    if migration_status != "compatible":
        return StoreCandidateEvidence(
            path,
            scope,
            "log",
            migration_status,
            migration_version,
            tables,
            companions,
            capabilities=("logs",),
            issues=migration_issues,
            log_like=True,
        )

    missing = _affinity_gaps(columns, LOG_COLUMN_AFFINITIES)
    if missing:
        return StoreCandidateEvidence(
            path,
            scope,
            "log",
            "missing-field",
            migration_version,
            tables,
            companions,
            capabilities=("logs",),
            missing_fields=tuple(missing),
            issues=("incomplete-log-schema",),
            log_like=True,
        )
    return StoreCandidateEvidence(
        path,
        scope,
        "log",
        "compatible",
        migration_version,
        tables,
        companions,
        capabilities=("logs", "official-log-v2"),
        log_like=True,
    )


def _inspect_app_server_candidate(
    path: Path,
    *,
    scope: str,
    companions: tuple[Path, ...],
    conn: sqlite3.Connection,
    objects: dict[str, str],
    tables: tuple[str, ...],
) -> StoreCandidateEvidence | None:
    # No single catalog table uniquely identifies this role. Requiring the complete core
    # signature keeps partial or unrelated databases unknown, so they still block authority.
    required_tables = set(APP_SERVER_TABLE_COLUMN_AFFINITIES)
    if not required_tables.issubset(objects):
        return None
    for table, required_columns in APP_SERVER_TABLE_COLUMN_AFFINITIES.items():
        if objects.get(table) != "table":
            return None
        columns = _strict_table_info(conn, table)
        # Any absent column or wrong affinity leaves the core signature incomplete, so the whole
        # database stays unrecognized rather than becoming a state or log candidate.
        if _affinity_gaps(columns, required_columns):
            return None
    return StoreCandidateEvidence(
        path,
        scope,
        "app-server",
        "compatible",
        None,
        tables,
        companions,
        capabilities=("local-thread-catalog",),
    )


def _active_rollouts_are_contained(
    conn: sqlite3.Connection,
    sessions_root: Path,
    capabilities: tuple[str, ...],
) -> bool:
    canonical_sessions_root = _strict_canonical_path(sessions_root)
    if canonical_sessions_root is None:
        return False

    archive_markers = tuple(
        name
        for name in ("archived", "archived_at")
        if f"archive:{name}" in capabilities
    )
    active_expr = active_unarchived_expr(archive_markers)
    rows = conn.execute(
        f"""
        select rollout_path
        from threads
        where {active_expr}
          and rollout_path is not null
          and rollout_path <> ''
        """
    )
    for (raw_rollout_path,) in rows:
        if not isinstance(raw_rollout_path, str):
            return False
        rollout_path = Path(raw_rollout_path)
        if not rollout_path.is_absolute():
            return False
        canonical_rollout = _strict_canonical_path(rollout_path)
        if canonical_rollout is None:
            return False
        try:
            canonical_rollout.relative_to(canonical_sessions_root)
        except ValueError:
            return False
        try:
            if not canonical_rollout.is_file():
                return False
        except OSError:
            return False
    return True


def inspect_sqlite_candidate(
    path: Path,
    *,
    scope: str,
    sessions_root: Path,
) -> StoreCandidateEvidence:
    """Classify one SQLite candidate using a read-only, query-only connection."""

    companions = _sqlite_companions(path)
    if not _candidate_stays_in_scope(path, scope, sessions_root):
        return StoreCandidateEvidence(
            path,
            scope,
            "unknown",
            "unknown",
            None,
            (),
            companions,
            issues=("candidate-outside-declared-scope",),
        )
    conn: sqlite3.Connection | None = None
    try:
        conn = sqlite_connect(path, readonly=True)
        objects = _schema_objects(conn)
        tables = tuple(sorted(name for name, object_type in objects.items() if object_type == "table"))
        state_like = "threads" in objects
        if not state_like:
            log_evidence = _inspect_log_candidate(
                path,
                scope=scope,
                companions=companions,
                conn=conn,
                objects=objects,
                tables=tables,
            )
            if log_evidence is not None:
                return log_evidence
            app_server_evidence = _inspect_app_server_candidate(
                path,
                scope=scope,
                companions=companions,
                conn=conn,
                objects=objects,
                tables=tables,
            )
            if app_server_evidence is not None:
                return app_server_evidence
            return StoreCandidateEvidence(
                path,
                scope,
                "unknown",
                "unknown",
                None,
                tables,
                companions,
                issues=("no-recognized-store-signature",),
            )
        if objects.get("threads") != "table":
            return StoreCandidateEvidence(
                path,
                scope,
                "state",
                "missing-field",
                None,
                tables,
                companions,
                missing_fields=("threads:ordinary-table",),
                issues=("threads-not-ordinary-table",),
                state_like=True,
            )

        migration_status, migration_version, migration_issues = _migration_evidence(conn, objects)
        if migration_status != "compatible":
            return StoreCandidateEvidence(
                path,
                scope,
                "state",
                migration_status,
                migration_version,
                tables,
                companions,
                issues=migration_issues,
                state_like=True,
            )

        capabilities, missing_fields, thread_columns = _state_schema_evidence(conn)
        if missing_fields:
            return StoreCandidateEvidence(
                path,
                scope,
                "state",
                "missing-field",
                migration_version,
                tables,
                companions,
                capabilities=capabilities,
                missing_fields=missing_fields,
                issues=("incomplete-state-schema",),
                state_like=True,
            )
        if not _active_rollouts_are_contained(conn, sessions_root, capabilities):
            return StoreCandidateEvidence(
                path,
                scope,
                "state",
                "rollout-inconsistent",
                migration_version,
                tables,
                companions,
                capabilities=capabilities,
                issues=("active-rollout-outside-sessions-root",),
                state_like=True,
            )
        return StoreCandidateEvidence(
            path,
            scope,
            "state",
            "compatible",
            migration_version,
            tables,
            companions,
            capabilities=capabilities + ("rollout-contained",),
            state_like=True,
        )
    except (OSError, sqlite3.Error):
        return StoreCandidateEvidence(
            path,
            scope,
            "unknown",
            "corrupt",
            None,
            (),
            companions,
            issues=("sqlite-read-failed",),
        )
    finally:
        if conn is not None:
            conn.close()


def _derive_log_contract(
    candidates: tuple[StoreCandidateEvidence, ...],
) -> LogStoreContract:
    compatible_top_level = tuple(
        candidate
        for candidate in candidates
        if candidate.scope == "top-level"
        and candidate.role == "log"
        and candidate.status == "compatible"
    )
    incompatible_top_level = tuple(
        candidate
        for candidate in candidates
        if candidate.scope == "top-level"
        and candidate.role == "log"
        and candidate.status != "compatible"
    )
    if len(compatible_top_level) > 1:
        return LogStoreContract("ambiguous", None, "multiple-compatible-top-level-logs")
    if compatible_top_level and incompatible_top_level:
        return LogStoreContract("ambiguous", None, "conflicting-top-level-log-evidence")
    if len(compatible_top_level) == 1:
        identity = _store_family_identity(compatible_top_level[0])
        if identity is None:
            return LogStoreContract("unsupported", None, "selected-log-family-identity-unavailable")
        return LogStoreContract(
            "supported",
            compatible_top_level[0],
            "single-compatible-top-level-log",
            identity,
        )
    if incompatible_top_level:
        return LogStoreContract("unsupported", None, "top-level-log-contract-incompatible")
    compatible_legacy = any(
        candidate.scope == "legacy"
        and candidate.role == "log"
        and candidate.status == "compatible"
        for candidate in candidates
    )
    if compatible_legacy:
        return LogStoreContract("legacy-only", None, "compatible-log-exists-only-under-sqlite")
    unreadable_top_level = any(
        candidate.scope == "top-level" and candidate.status == "corrupt"
        for candidate in candidates
    )
    if unreadable_top_level:
        return LogStoreContract("unknown", None, "unreadable-top-level-sqlite-candidate")
    return LogStoreContract("missing", None, "no-recognized-log-signature")


def discover_store_contract(codex_home: Path) -> StoreContract:
    """Discover authoritative state evidence without reporting or mutating local state."""

    codex_home = Path(codex_home).expanduser()
    sessions_root = codex_home / "sessions"
    candidates = tuple(
        inspect_sqlite_candidate(path, scope=scope, sessions_root=sessions_root)
        for path, scope in enumerate_sqlite_candidates(codex_home)
    )
    logs = _derive_log_contract(candidates)
    compatible_top_level = tuple(
        candidate
        for candidate in candidates
        if candidate.scope == "top-level" and candidate.role == "state" and candidate.status == "compatible"
    )
    if len(compatible_top_level) > 1:
        return StoreContract(
            "ambiguous",
            None,
            candidates,
            sessions_root,
            "multiple-compatible-top-level-states",
            logs=logs,
        )

    conflicting_top_level = any(
        candidate.scope == "top-level"
        and (
            candidate.role == "unknown"
            or (candidate.state_like and candidate.status != "compatible")
        )
        for candidate in candidates
    )
    if len(compatible_top_level) == 1 and not conflicting_top_level:
        state_identity = _store_file_identity(compatible_top_level[0].path)
        if state_identity is None:
            return StoreContract(
                "unsupported",
                None,
                candidates,
                sessions_root,
                "selected-state-identity-unavailable",
                logs=logs,
            )
        return StoreContract(
            "supported",
            compatible_top_level[0],
            candidates,
            sessions_root,
            "single-compatible-top-level-state",
            state_identity,
            logs,
        )
    if compatible_top_level:
        return StoreContract(
            "unsupported",
            None,
            candidates,
            sessions_root,
            "conflicting-top-level-state-evidence",
            logs=logs,
        )

    incompatible_top_level_state = any(
        candidate.scope == "top-level" and candidate.state_like for candidate in candidates
    )
    compatible_legacy = any(
        candidate.scope == "legacy" and candidate.role == "state" and candidate.status == "compatible"
        for candidate in candidates
    )
    if incompatible_top_level_state:
        status = "unsupported"
        reason = "top-level-state-contract-incompatible"
    elif compatible_legacy:
        status = "legacy-only"
        reason = "compatible-state-exists-only-under-sqlite"
    elif candidates:
        status = "unsupported"
        reason = "sqlite-candidates-unclassified"
    else:
        status = "missing"
        reason = "no-sqlite-candidates"
    return StoreContract(status, None, candidates, sessions_root, reason, logs=logs)


def report_store_contract(contract: StoreContract, details: bool) -> None:
    """Report deterministic contract evidence without disclosing paths by default."""

    top_level_count = sum(candidate.scope == "top-level" for candidate in contract.candidates)
    legacy_count = sum(candidate.scope == "legacy" for candidate in contract.candidates)
    report(f"store_contract status={contract.status} reason={contract.reason}")
    report(
        "store_contract_candidate_counts "
        f"total={len(contract.candidates)} top_level={top_level_count} legacy={legacy_count}"
    )
    status_counts = {
        status: sum(candidate.status == status for candidate in contract.candidates)
        for status in STORE_CANDIDATE_STATUSES
    }
    report(
        "store_contract_candidate_status_counts "
        + " ".join(
            f"{status.replace('-', '_')}={status_counts[status]}"
            for status in STORE_CANDIDATE_STATUSES
        )
    )

    selected_index = next(
        (
            index
            for index, candidate in enumerate(contract.candidates, start=1)
            if candidate == contract.state
        ),
        None,
    )
    if contract.state is None:
        report("store_contract_selected none")
    else:
        capabilities = ",".join(contract.state.capabilities) or "none"
        report(
            f"store_contract_selected candidate_{selected_index:03d} "
            f"migration={contract.state.migration_version} capabilities={capabilities}"
        )

    for index, candidate in enumerate(contract.candidates, start=1):
        label = f"candidate_{index:03d}"
        migration = candidate.migration_version if candidate.migration_version is not None else "none"
        capabilities = ",".join(candidate.capabilities) or "none"
        missing_fields = ",".join(candidate.missing_fields) or "none"
        issues = ",".join(candidate.issues) or "none"
        report(
            f"store_contract_candidate {label} scope={candidate.scope} role={candidate.role} "
            f"status={candidate.status} migration={migration} companions={len(candidate.companions)} "
            f"capabilities={capabilities} missing_fields={missing_fields} issues={issues}"
        )
        if details:
            report(f"store_contract_candidate_path {label} path={candidate.path}")
            for companion_index, companion in enumerate(candidate.companions, start=1):
                report(
                    f"store_contract_companion_path {label} companion_{companion_index:03d} "
                    f"path={companion}"
                )


def report_log_store_contract(contract: StoreContract, details: bool) -> None:
    logs = contract.logs
    report(f"log_store_contract status={logs.status} reason={logs.reason}")
    if logs.log is None:
        report("log_store_contract_selected none")
        return
    selected_index = next(
        index
        for index, candidate in enumerate(contract.candidates, start=1)
        if candidate == logs.log
    )
    report(
        f"log_store_contract_selected candidate_{selected_index:03d} "
        f"migration={logs.log.migration_version} companions={len(logs.log.companions)}"
    )
    if details:
        report(f"log_store_contract_path path={logs.log.path}")
        for index, companion in enumerate(logs.log.companions, start=1):
            report(f"log_store_contract_companion companion_{index:03d} path={companion}")


def bounded_text(value: str, limit: int) -> str:
    text = " ".join(value.split())
    if len(text) <= limit:
        return text
    if limit <= 3:
        return text[:limit]
    return text[: limit - 3].rstrip() + "..."


def report_thread_metadata_bloat(
    conn: sqlite3.Connection,
    mutation_columns: StateMutationColumns,
    *,
    title_limit: int,
    preview_limit: int,
) -> None:
    columns = table_columns(conn, "threads")
    if not {"id", "title"}.issubset(columns):
        report("thread_metadata_bloat skipped_missing_threads_columns")
        return
    archived_expr = active_unarchived_expr(mutation_columns.archive_markers)
    preview_col = mutation_columns.preview
    if preview_col:
        row = conn.execute(
            f"""
            select
              count(*),
              coalesce(sum(length(title)), 0),
              coalesce(sum(length({preview_col})), 0),
              coalesce(max(length(title)), 0),
              coalesce(max(length({preview_col})), 0),
              sum(case when length(title) > ? then 1 else 0 end),
              sum(case when length({preview_col}) > ? then 1 else 0 end),
              sum(case when length({preview_col}) > 10000 then 1 else 0 end)
            from threads
            where {archived_expr}
            """,
            (title_limit, preview_limit),
        ).fetchone()
        (
            active_rows,
            title_chars,
            preview_chars,
            max_title,
            max_preview,
            title_over_limit,
            preview_over_limit,
            preview_over_10k,
        ) = row
    else:
        row = conn.execute(
            f"""
            select
              count(*),
              coalesce(sum(length(title)), 0),
              coalesce(max(length(title)), 0),
              sum(case when length(title) > ? then 1 else 0 end)
            from threads
            where {archived_expr}
            """,
            (title_limit,),
        ).fetchone()
        active_rows, title_chars, max_title, title_over_limit = row
        preview_chars = max_preview = preview_over_limit = preview_over_10k = 0
        preview_col = "none"

    report(f"thread_active_rows {active_rows}")
    report(f"thread_title_chars {title_chars}")
    report(f"thread_preview_source {preview_col}")
    report(f"thread_preview_chars {preview_chars}")
    report(f"thread_max_title_chars {max_title}")
    report(f"thread_max_preview_chars {max_preview}")
    report(f"thread_titles_over_limit {title_over_limit or 0}")
    report(f"thread_preview_over_limit {preview_over_limit or 0}")
    report(f"thread_preview_over_10k {preview_over_10k or 0}")


def repair_thread_metadata_bloat(
    conn: sqlite3.Connection,
    state_db: Path,
    backup_root: Path,
    source_contract: StoreContract,
    mutation_columns: StateMutationColumns,
    *,
    apply: bool,
    details: bool,
    title_limit: int,
    preview_limit: int,
) -> None:
    """Own each applied row's transaction, CAS update, commit, and rollback."""

    required = {"id", "title"}
    if not has_threads_columns(conn, required):
        report("thread_metadata_repair skipped_missing_threads_columns")
        return
    preview_col = mutation_columns.preview
    has_preview = preview_col is not None
    archived_expr = active_unarchived_expr(mutation_columns.archive_markers)
    select_preview = preview_col if preview_col else "''"
    rows = conn.execute(
        f"""
        select id, title, {select_preview}
        from threads
        where {archived_expr}
          and (
            length(title) > ?
            {f"or length({preview_col}) > ?" if has_preview else ""}
          )
        """,
        (title_limit, preview_limit) if has_preview else (title_limit,),
    ).fetchall()

    repairs: list[ThreadMetadataRepair] = []
    for thread_id, title, preview in rows:
        old_title = title
        old_preview = preview if has_preview else None
        new_title = bounded_text(old_title, title_limit) if old_title is not None else None
        new_preview = (
            bounded_text(old_preview, preview_limit)
            if has_preview and old_preview is not None
            else old_preview
        )
        if new_title != old_title or new_preview != old_preview:
            repairs.append(
                ThreadMetadataRepair(
                    str(thread_id),
                    title,
                    preview if has_preview else None,
                    old_title,
                    new_title,
                    old_preview,
                    new_preview,
                )
            )

    report(f"thread_metadata_repair_candidates {len(repairs)}")
    for index, item in enumerate(repairs[:10], start=1):
        label = f"thread_{index:03d}"
        title_delta = (
            len(item.old_title) - len(item.new_title)
            if item.old_title is not None and item.new_title is not None
            else 0
        )
        preview_delta = (
            len(item.old_preview) - len(item.new_preview)
            if item.old_preview is not None and item.new_preview is not None
            else 0
        )
        if details:
            report(
                f"thread_metadata_repair_candidate {label} thread_id={item.thread_id} "
                f"title_delta={title_delta} preview_delta={preview_delta}"
            )
        else:
            report(
                f"thread_metadata_repair_candidate {label} "
                f"title_delta={title_delta} preview_delta={preview_delta}"
            )

    if not apply or not repairs:
        return

    manifest = backup_root / "thread-metadata-repairs.jsonl"
    manifest_source_contract = manifest_contract_identity(source_contract)
    write_thread_metadata_restore_script(
        manifest,
        state_db,
        backup_root,
        source_contract,
        details=details,
    )
    journal = DurableManifestJournal(manifest, "thread_metadata_repair")
    cur = conn.cursor()
    for item in repairs:
        conn.execute("begin immediate")
        try:
            selected_row = cur.execute(
                "select title, " + (preview_col if has_preview else "NULL")
                + " from threads where id=? and " + archived_expr,
                (item.thread_id,),
            ).fetchone()
            expected_row = (
                item.selected_title,
                item.selected_preview if has_preview else None,
            )
            if selected_row != expected_row:
                raise RuntimeError("thread metadata repair row state changed")

            record = journal.prepare({
                "source_contract": manifest_source_contract,
                "thread_id": item.thread_id,
                "old_title": item.old_title,
                "new_title": item.new_title,
                "preview_column": preview_col,
                "old_preview": item.old_preview,
                "new_preview": item.new_preview,
            })
            if has_preview:
                cursor = cur.execute(
                    f"update threads set title=?, {preview_col}=? "
                    f"where id=? and title is ? and {preview_col} is ? and {archived_expr}",
                    (
                        item.new_title,
                        item.new_preview,
                        item.thread_id,
                        item.selected_title,
                        item.selected_preview,
                    ),
                )
            else:
                cursor = cur.execute(
                    f"update threads set title=? "
                    f"where id=? and title is ? and {archived_expr}",
                    (item.new_title, item.thread_id, item.selected_title),
                )
            if cursor.rowcount != 1:
                raise RuntimeError("thread metadata repair row state changed")
            conn.commit()
        except BaseException:
            conn.rollback()
            raise
        journal.complete(record)
    report("thread_metadata_repair applied")
    report_artifact("thread_metadata_repair_manifest", manifest, details)


_RESTORE_MANIFEST_VALIDATION_FRAGMENT = '''try:
    records = [
        json.loads(line)
        for line in manifest.read_text(encoding="utf-8").splitlines()
        if line.strip()
    ]
except (OSError, UnicodeError, json.JSONDecodeError):
    abort("manifest_unreadable")
if not records:
    abort("manifest_empty")

manifest_source_contract = records[0].get("source_contract")
required_contract_keys = {
    "canonical_path",
    "device",
    "inode",
    "migration_version",
    "tables",
    "capabilities",
    "sessions_root",
}
if (
    not isinstance(manifest_source_contract, dict)
    or not required_contract_keys.issubset(manifest_source_contract)
):
    abort("manifest_contract_identity_missing")
if manifest_source_contract != expected_source_contract:
    abort("manifest_contract_identity_mismatch")
source_contract = expected_source_contract
for rec in records:
    if rec.get("operation_kind") != expected_operation:
        abort("manifest_operation_mismatch")
    if rec.get("completion_state") not in {"prepared", "completed"}:
        abort("manifest_item_incomplete")
    if rec.get("source_contract") != source_contract:
        abort("manifest_contract_identity_mismatch")

'''

_RESTORE_FAMILY_SNAPSHOT_VALIDATION_FRAGMENT = '''if not file_identity_matches(db, source_contract):
    abort("target_file_identity_changed")
resolved_db = db.resolve(strict=True)
validated_family_snapshot = sqlite_family_identity(resolved_db)
if validated_family_snapshot is None:
    abort("target_contract_unreadable")
snapshot_holder = tempfile.TemporaryDirectory()
snapshot_db = Path(snapshot_holder.name) / resolved_db.name
try:
    for suffix, _device, _inode, _size, _mtime_ns in validated_family_snapshot:
        shutil.copy2(Path(str(resolved_db) + suffix), Path(str(snapshot_db) + suffix))
except OSError:
    snapshot_holder.cleanup()
    abort("target_contract_unreadable")
if sqlite_family_identity(resolved_db) != validated_family_snapshot:
    snapshot_holder.cleanup()
    abort("target_file_identity_changed")

'''

_RESTORE_CONTRACT_HELPERS_FRAGMENT = '''def sqlite_affinity(declared_type):
    upper = (declared_type or "").upper()
    if "INT" in upper:
        return "INTEGER"
    if any(token in upper for token in ("CHAR", "CLOB", "TEXT")):
        return "TEXT"
    if not upper or "BLOB" in upper:
        return "BLOB"
    if any(token in upper for token in ("REAL", "FLOA", "DOUB")):
        return "REAL"
    return "NUMERIC"

'''

_RESTORE_CONTRACT_VALIDATION_FRAGMENT = '''try:
    validation_conn = sqlite3.connect(snapshot_db.as_uri() + "?mode=ro", uri=True)
    validation_conn.execute("pragma query_only=on")
    migration_rows = validation_conn.execute(
        "select version, success from _sqlx_migrations"
    ).fetchall()
    target_tables = sorted(
        row[0]
        for row in validation_conn.execute(
            "select name from sqlite_master "
            "where type='table' and name not like 'sqlite_%'"
        ).fetchall()
    )
    column_rows = validation_conn.execute('pragma table_info("threads")').fetchall()
    migration_column_rows = validation_conn.execute(
        'pragma table_info("_sqlx_migrations")'
    ).fetchall()
except sqlite3.Error:
    try:
        validation_conn.close()
    except NameError:
        pass
    snapshot_holder.cleanup()
    abort("target_contract_unreadable")

column_affinities = {row[1]: sqlite_affinity(row[2]) for row in column_rows}
migration_column_affinities = {
    row[1]: sqlite_affinity(row[2]) for row in migration_column_rows
}
core_affinities = {
    "id": "TEXT",
    "title": "TEXT",
    "rollout_path": "TEXT",
    "updated_at": "INTEGER",
}
required_migration_affinities = {
    "version": "INTEGER",
    "description": "TEXT",
    "installed_on": "NUMERIC",
    "success": "NUMERIC",
    "checksum": "BLOB",
    "execution_time": "INTEGER",
}
target_capabilities = ["threads"]
archive_markers = [
    name
    for name in ("archived", "archived_at")
    if column_affinities.get(name) == "INTEGER"
]
target_capabilities.extend("archive:" + name for name in archive_markers)
preview_column = next(
    (
        name
        for name in ("preview", "first_user_message")
        if column_affinities.get(name) == "TEXT"
    ),
    None,
)
if preview_column is not None:
    target_capabilities.append("preview:" + preview_column)

rollouts_contained = False
try:
    sessions_root = Path(source_contract["sessions_root"]).resolve(strict=True)
    if {"archived", "archived_at"}.issubset(archive_markers):
        active_expr = "COALESCE(archived,0)=0 and archived_at is null"
    elif "archived" in archive_markers:
        active_expr = "COALESCE(archived,0)=0"
    else:
        active_expr = "archived_at is null"
    rollout_rows = validation_conn.execute(
        "select id, rollout_path from threads where "
        + active_expr
        + " and rollout_path is not null and rollout_path <> ''"
    ).fetchall()

    def rollout_is_contained(thread_id, raw_path):
        if not isinstance(raw_path, str) or not Path(raw_path).is_absolute():
            return False
        try:
            resolved_rollout = Path(raw_path).resolve(strict=True)
        except OSError:
            resolved_rollout = None
        if (
            resolved_rollout is not None
            and resolved_rollout.is_relative_to(sessions_root)
            and resolved_rollout.is_file()
        ):
            return True
        return expected_operation == "session_archive" and any(
            rec.get("completion_state") == "prepared"
            and rec.get("thread_id") == thread_id
            and rec.get("from") == raw_path
            and isinstance(rec.get("to"), str)
            and Path(rec["to"]).is_file()
            for rec in records
        )

    rollouts_contained = all(
        rollout_is_contained(thread_id, raw_path)
        for thread_id, raw_path in rollout_rows
    )
except (OSError, RuntimeError, sqlite3.Error):
    rollouts_contained = False
if rollouts_contained:
    target_capabilities.append("rollout-contained")

migration_values_valid = bool(migration_rows)
migration_versions = []
for version, success in migration_rows:
    if (
        isinstance(version, bool)
        or not isinstance(version, (int, float))
        or not float(version).is_integer()
        or isinstance(success, bool)
        or not isinstance(success, (int, float))
        or float(success) != 1.0
    ):
        migration_values_valid = False
        break
    migration_versions.append(int(float(version)))

contract_incompatible = (
    not migration_values_valid
    or max(migration_versions, default=-1) != source_contract["migration_version"]
    or target_tables != source_contract["tables"]
    or any(column_affinities.get(name) != affinity for name, affinity in core_affinities.items())
    or any(
        migration_column_affinities.get(name) != affinity
        for name, affinity in required_migration_affinities.items()
    )
    or target_capabilities != source_contract["capabilities"]
)
def abort_preflight(reason):
    validation_conn.close()
    snapshot_holder.cleanup()
    abort(reason)

if contract_incompatible:
    abort_preflight("target_contract_incompatible")

'''

def _render_restore_manifest_validation(
    manifest: Path,
    state_db: Path,
    operation_kind: str,
    source_contract: StoreContract,
) -> tuple[str, str]:
    expected_source_contract = manifest_contract_identity(source_contract)
    return (
        f'''import json
import os
import shutil
import sqlite3
import stat
import tempfile
from pathlib import Path

manifest = Path({str(manifest)!r})
db = Path({str(state_db)!r})
expected_operation = {operation_kind!r}
expected_source_contract = {expected_source_contract!r}
sqlite_companion_suffixes = ("-wal", "-shm", "-journal")

def abort(reason):
    raise SystemExit("restore blocked: " + reason)


'''.removesuffix("\n"),
        _RESTORE_MANIFEST_VALIDATION_FRAGMENT,
    )


def _render_restore_family_snapshot_validation() -> tuple[str, str]:
    return (
        '''def file_identity_matches(path, expected):
    try:
        resolved = path.resolve(strict=True)
        metadata = resolved.stat()
    except OSError:
        return False
    return (
        str(resolved) == expected["canonical_path"]
        and metadata.st_dev == expected["device"]
        and metadata.st_ino == expected["inode"]
    )

def sqlite_family_identity(path):
    identity = []
    try:
        canonical_parent = path.parent.resolve(strict=True)
        for suffix in ("",) + sqlite_companion_suffixes:
            member = Path(str(path) + suffix)
            if not os.path.lexists(member):
                continue
            metadata = member.lstat()
            if (
                not stat.S_ISREG(metadata.st_mode)
                or member.parent.resolve(strict=True) != canonical_parent
            ):
                return None
            identity.append(
                (
                    suffix,
                    metadata.st_dev,
                    metadata.st_ino,
                    metadata.st_size,
                    metadata.st_mtime_ns,
                )
            )
    except OSError:
        return None
    return tuple(identity)


'''.removesuffix("\n"),
        _RESTORE_FAMILY_SNAPSHOT_VALIDATION_FRAGMENT,
    )


def _render_restore_contract_validation() -> tuple[str, str]:
    return (
        _RESTORE_CONTRACT_HELPERS_FRAGMENT,
        _RESTORE_CONTRACT_VALIDATION_FRAGMENT,
    )

def _render_restore_write_handoff() -> str:
    return '''def open_target_for_write():
    validation_conn.close()
    snapshot_holder.cleanup()
    if (
        not file_identity_matches(db, source_contract)
        or sqlite_family_identity(resolved_db) != validated_family_snapshot
    ):
        abort("target_file_identity_changed")
    connection = sqlite3.connect(resolved_db.as_uri() + "?mode=rw", uri=True)
    connection.execute("pragma busy_timeout=10000")
    return connection
'''


def render_restore_contract_prelude(
    manifest: Path,
    state_db: Path,
    operation_kind: str,
    source_contract: StoreContract,
) -> str:
    """Render the fail-closed restore lifecycle in write-boundary order."""

    manifest_header, manifest_validation = _render_restore_manifest_validation(
        manifest, state_db, operation_kind, source_contract
    )
    family_helpers, family_snapshot_validation = (
        _render_restore_family_snapshot_validation()
    )
    contract_helpers, contract_validation = _render_restore_contract_validation()
    return "".join((
        manifest_header,
        family_helpers,
        contract_helpers,
        manifest_validation,
        family_snapshot_validation,
        contract_validation,
        _render_restore_write_handoff(),
    ))


def write_thread_metadata_restore_script(
    manifest: Path,
    state_db: Path,
    backup_root: Path,
    source_contract: StoreContract,
    *,
    details: bool = False,
) -> None:
    restore = backup_root / "restore-thread-metadata.py"
    prelude = render_restore_contract_prelude(
        manifest,
        state_db,
        "thread_metadata_repair",
        source_contract,
    )
    write_text_durably(
        restore,
        prelude
        + f'''
# preview and first_user_message can hold different text, so restoration only writes
# the exact preview column recorded for the completed item.
KNOWN_PREVIEW_COLUMNS = {{"preview", "first_user_message"}}
required_item_keys = {{
    "thread_id",
    "old_title",
    "new_title",
    "preview_column",
    "old_preview",
    "new_preview",
}}
restore_items = []
for rec in records:
    if not required_item_keys.issubset(rec) or not (
        isinstance(rec["thread_id"], str)
        and (rec["old_title"] is None or isinstance(rec["old_title"], str))
        and (rec["new_title"] is None or isinstance(rec["new_title"], str))
        and (rec["preview_column"] is None or isinstance(rec["preview_column"], str))
        and (rec["old_preview"] is None or isinstance(rec["old_preview"], str))
        and (rec["new_preview"] is None or isinstance(rec["new_preview"], str))
    ):
        validation_conn.close()
        abort("manifest_item_fields_missing")
    preview_col = rec["preview_column"]
    if preview_col is not None and (
        preview_col not in KNOWN_PREVIEW_COLUMNS
        or column_affinities.get(preview_col) != "TEXT"
        or "preview:" + preview_col not in source_contract["capabilities"]
    ):
        validation_conn.close()
        abort("target_preview_column_incompatible")

    row = validation_conn.execute(
        "select title, " + (preview_col if preview_col is not None else "NULL")
        + " from threads where id=?",
        (rec["thread_id"],),
    ).fetchone()
    if row is None:
        validation_conn.close()
        abort("thread_state_incompatible")
    title, preview = row
    already_restored = (
        title == rec["old_title"]
        and (preview_col is None or preview == rec["old_preview"])
    )
    eligible = (
        title == rec["new_title"]
        and (preview_col is None or preview == rec["new_preview"])
    )
    if not already_restored and not eligible:
        validation_conn.close()
        abort("thread_state_incompatible")
    restore_items.append((rec, eligible and not already_restored))

conn = open_target_for_write()
try:
    conn.execute("begin immediate")
    for rec, needs_update in restore_items:
        preview_col = rec["preview_column"]
        row = conn.execute(
            "select title, " + (preview_col if preview_col is not None else "NULL")
            + " from threads where id=?",
            (rec["thread_id"],),
        ).fetchone()
        expected = (
            (rec["new_title"], rec["new_preview"] if preview_col is not None else None)
            if needs_update
            else (rec["old_title"], rec["old_preview"] if preview_col is not None else None)
        )
        if row != expected:
            abort("thread_state_incompatible")

    for rec, needs_update in restore_items:
        if not needs_update:
            continue
        preview_col = rec["preview_column"]
        if preview_col is None:
            cursor = conn.execute(
                "update threads set title=? where id=? and title is ?",
                (rec["old_title"], rec["thread_id"], rec["new_title"]),
            )
        else:
            cursor = conn.execute(
                "update threads set title=?, " + preview_col
                + "=? where id=? and title is ? and " + preview_col + " is ?",
                (
                    rec["old_title"],
                    rec["old_preview"],
                    rec["thread_id"],
                    rec["new_title"],
                    rec["new_preview"],
                ),
            )
        if cursor.rowcount != 1:
            abort("thread_state_incompatible")
    conn.commit()
except BaseException:
    conn.rollback()
    raise
finally:
    conn.close()
''',
    )
    report_artifact("thread_metadata_restore_script", restore, details)


def normalize_sqlite_paths(conn: sqlite3.Connection, apply: bool) -> int:
    cur = conn.cursor()
    total = 0
    tables = [
        row[0]
        for row in cur.execute(
            "select name from sqlite_master where type='table' and name not like 'sqlite_%'"
        )
    ]
    for table in tables:
        cols = cur.execute(f'pragma table_info("{table}")').fetchall()
        text_cols = [col[1] for col in cols if "TEXT" in (col[2] or "").upper() or col[2] == ""]
        for col in text_cols:
            rows = cur.execute(
                f'select rowid, "{col}" from "{table}" where "{col}" like ?',
                ("\\\\?\\%",),
            ).fetchall()
            changed = 0
            for rowid, value in rows:
                if isinstance(value, str) and value.startswith("\\\\?\\"):
                    changed += 1
                    if apply:
                        cur.execute(
                            f'update "{table}" set "{col}"=? where rowid=?',
                            (normalize_extended_path(value), rowid),
                        )
            if changed:
                report(f"extended_paths {table}.{col} {changed}")
                total += changed
    if total == 0:
        report("extended_paths 0")
    return total


def active_session_candidates(
    conn: sqlite3.Connection,
    pinned_thread_ids: frozenset[str],
    sessions_root: Path,
    archive_older_than_days: int,
    mutation_columns: StateMutationColumns,
) -> list[SessionCandidate]:
    columns = table_columns(conn, "threads")
    if not {"id", "title", "rollout_path", "updated_at"}.issubset(columns):
        return []
    archived_expr = active_unarchived_expr(mutation_columns.archive_markers)
    sessions_root_canonical = canonical_path(sessions_root)
    cutoff = int((datetime.now() - timedelta(days=archive_older_than_days)).timestamp())
    selected_archived = (
        "archived" if "archived" in mutation_columns.archive_markers else "NULL"
    )
    selected_archived_at = (
        "archived_at" if "archived_at" in mutation_columns.archive_markers else "NULL"
    )
    rows = conn.execute(
        f"select id, title, rollout_path, updated_at, "
        f"{selected_archived}, {selected_archived_at} "
        f"from threads where {archived_expr}"
    ).fetchall()
    candidates: list[SessionCandidate] = []
    for thread_id, title, rollout_path, updated_at, archived, archived_at in rows:
        if thread_id in pinned_thread_ids or not rollout_path:
            continue
        if updated_at is not None and int(updated_at) >= cutoff:
            continue
        source = Path(rollout_path)
        try:
            if source.is_symlink() or not source.is_file():
                continue
            canonical_source = source.resolve(strict=True)
            relative = canonical_source.relative_to(sessions_root_canonical)
            source_size = source.stat().st_size
        except (OSError, ValueError):
            continue
        candidates.append(
            SessionCandidate(
                source_size,
                thread_id,
                title,
                source,
                relative,
                updated_at,
                archived,
                archived_at,
            )
        )
    candidates.sort(key=lambda item: item.size, reverse=True)
    return candidates


def session_source_matches_candidate(
    item: SessionCandidate,
    sessions_root: Path,
) -> bool:
    """Require the selected rollout to remain the same bounded regular-file candidate."""

    try:
        if item.source.is_symlink() or not item.source.is_file():
            return False
        canonical_root = sessions_root.resolve(strict=True)
        canonical_source = item.source.resolve(strict=True)
        return (
            item.source.stat().st_size == item.size
            and canonical_source.is_relative_to(canonical_root)
            and canonical_source.relative_to(canonical_root) == item.relative
        )
    except (OSError, ValueError):
        return False


def atomic_replace_with_directory_fsync(source: Path, destination: Path) -> None:
    """Rename one file durably without permitting a cross-device copy fallback."""

    source_parent = source.parent
    destination_parent = destination.parent
    if source_parent.stat().st_dev != destination_parent.stat().st_dev:
        raise RuntimeError("session move device mismatch")
    os.replace(source, destination)
    fsync_parent_directory(source)
    fsync_parent_directory(destination)


def archive_thread_row(
    cur: sqlite3.Cursor,
    *,
    rollout_path: str,
    archived_at: int,
    candidate: SessionCandidate,
    mutation_columns: StateMutationColumns,
) -> sqlite3.Cursor:
    selected_predicate = (
        "id=? and title is ? and rollout_path=? and updated_at is ?"
    )
    selected_values: tuple[object, ...] = (
        candidate.thread_id,
        candidate.title,
        str(candidate.source),
        candidate.updated_at,
    )
    if "archived" in mutation_columns.archive_markers:
        selected_predicate += " and archived is ?"
        selected_values += (candidate.selected_archived,)
    if "archived_at" in mutation_columns.archive_markers:
        selected_predicate += " and archived_at is ?"
        selected_values += (candidate.selected_archived_at,)
    if {"archived", "archived_at"}.issubset(mutation_columns.archive_markers):
        return cur.execute(
            "update threads set rollout_path=?, archived=1, archived_at=? where "
            + selected_predicate,
            (rollout_path, archived_at, *selected_values),
        )
    if "archived" in mutation_columns.archive_markers:
        return cur.execute(
            "update threads set rollout_path=?, archived=1 where " + selected_predicate,
            (rollout_path, *selected_values),
        )
    return cur.execute(
        "update threads set rollout_path=?, archived_at=? where " + selected_predicate,
        (rollout_path, archived_at, *selected_values),
    )


def archive_destination_parent_is_trusted(
    destination: Path,
    archive_root: Path,
    *,
    require_existing_parent: bool,
) -> bool:
    """Keep archive destinations inside real directories under the timestamped root."""

    archive_parent = archive_root.parent
    try:
        if (
            archive_parent.is_symlink()
            or (archive_parent.exists() and not archive_parent.is_dir())
            or archive_root.is_symlink()
            or (archive_root.exists() and not archive_root.is_dir())
        ):
            return False
        current = destination.parent
        while True:
            if os.path.lexists(current) and (
                current.is_symlink() or not current.is_dir()
            ):
                return False
            if current == archive_parent:
                break
            if current.parent == current:
                return False
            current = current.parent
        if archive_root.exists():
            resolved_root = archive_root.resolve(strict=True)
            if require_existing_parent:
                resolved_parent = destination.parent.resolve(strict=True)
                return resolved_parent.is_relative_to(resolved_root)
            existing_parent = destination.parent
            while not existing_parent.exists():
                existing_parent = existing_parent.parent
            return existing_parent.resolve(strict=True).is_relative_to(resolved_root)
        return destination.parent == archive_root or destination.parent.is_relative_to(archive_root)
    except (OSError, RuntimeError):
        return False


def archive_sessions(
    conn: sqlite3.Connection,
    candidates: list[SessionCandidate],
    selected_pin_source: PinSourceReadResult,
    codex_home: Path,
    state_db: Path,
    backup_root: Path,
    source_contract: StoreContract,
    mutation_columns: StateMutationColumns,
    stamp: str,
    apply: bool,
    details: bool,
) -> ArchiveSessionsResult:
    """Own each item's transaction, CAS, atomic rename, compensation, commit, and rollback."""

    total = sum(item.size for item in candidates)
    report(f"old_session_candidates {len(candidates)}")
    report(f"old_session_candidate_gb {gb(total)}")
    for index, item in enumerate(candidates[:10], start=1):
        label = f"session_{index:03d}"
        if details:
            report(
                f"large_session_mb {mb(item.size)} {label} "
                f"thread_id={item.thread_id} title={(item.title or '')[:70]}"
            )
        else:
            report(f"large_session_mb {mb(item.size)} {label}")
    if not apply:
        return ArchiveSessionsResult()

    archive_root = codex_home / "archived_sessions" / f"keep-codex-fast-{stamp}"
    manifest = backup_root / "moved-sessions.jsonl"
    now = int(time.time())
    cur = conn.cursor()

    current_pin_source = load_pinned_thread_ids(codex_home)
    block_reason = pin_source_block_reason(selected_pin_source, current_pin_source)
    if block_reason is not None:
        report(f"mutation_phase_blocked phase=old_session_archive reason={block_reason}")
        return ArchiveSessionsResult()
    if not candidates:
        return ArchiveSessionsResult()

    manifest_source_contract = manifest_contract_identity(source_contract)
    archive_parent = archive_root.parent
    if os.path.lexists(archive_root):
        raise RuntimeError("session archive destination already exists")
    if archive_parent.is_symlink() or (
        archive_parent.exists() and not archive_parent.is_dir()
    ):
        raise RuntimeError("session archive root is untrusted")
    if any(
        not session_source_matches_candidate(item, source_contract.sessions_root)
        for item in candidates
    ):
        raise RuntimeError("session archive source is untrusted")

    destinations: list[Path] = []
    destination_keys: set[Path] = set()
    for item in candidates:
        dest = archive_root / item.relative
        destination_key = canonical_path(dest)
        if (
            destination_key in destination_keys
            or dest.exists()
            or dest.is_symlink()
            or not archive_destination_parent_is_trusted(
                dest,
                archive_root,
                require_existing_parent=False,
            )
        ):
            raise RuntimeError("session archive destination already exists")
        destination_keys.add(destination_key)
        destinations.append(dest)

    write_session_restore_script(
        manifest,
        state_db,
        backup_root,
        source_contract,
        details=details,
    )
    for destination_parent in dict.fromkeys(dest.parent for dest in destinations):
        create_directory_hierarchy_durably(destination_parent)
        if not archive_destination_parent_is_trusted(
            destination_parent / ".boundary-check",
            archive_root,
            require_existing_parent=True,
        ):
            raise RuntimeError("session archive destination changed after preflight")
    archived_count = 0
    must_stop_later_mutations = False
    journal = DurableManifestJournal(manifest, "session_archive")
    for item, dest in zip(candidates, destinations, strict=True):
        if not archive_destination_parent_is_trusted(
            dest,
            archive_root,
            require_existing_parent=False,
        ):
            raise RuntimeError("session archive destination changed after preflight")
        if not archive_destination_parent_is_trusted(
            dest,
            archive_root,
            require_existing_parent=True,
        ):
            raise RuntimeError("session archive destination changed after preflight")
        if item.source.parent.stat().st_dev != dest.parent.stat().st_dev:
            raise RuntimeError("session move device mismatch")

        current_pin_source = load_pinned_thread_ids(codex_home)
        block_reason = pin_source_block_reason(selected_pin_source, current_pin_source)
        if block_reason is not None:
            report(f"mutation_phase_blocked phase=old_session_archive reason={block_reason}")
            must_stop_later_mutations = True
            break
        if dest.exists() or dest.is_symlink():
            raise RuntimeError("session archive destination appeared after preflight")

        conn.execute("begin immediate")
        moved = False
        try:
            selected_columns = ["title", "rollout_path", "updated_at"]
            expected_row: list[object] = [
                item.title,
                str(item.source),
                item.updated_at,
            ]
            if "archived" in mutation_columns.archive_markers:
                selected_columns.append("archived")
                expected_row.append(item.selected_archived)
            if "archived_at" in mutation_columns.archive_markers:
                selected_columns.append("archived_at")
                expected_row.append(item.selected_archived_at)
            selected_row = cur.execute(
                "select " + ", ".join(selected_columns) + " from threads where id=?",
                (item.thread_id,),
            ).fetchone()
            if selected_row != tuple(expected_row):
                raise RuntimeError("session archive row state changed")

            record = journal.prepare({
                "source_contract": manifest_source_contract,
                "thread_id": item.thread_id,
                "bytes": item.size,
                "from": str(item.source),
                "to": str(dest),
                "old_archived": item.selected_archived,
                "new_archived": (
                    1 if "archived" in mutation_columns.archive_markers else None
                ),
                "old_archived_at": item.selected_archived_at,
                "new_archived_at": (
                    now if "archived_at" in mutation_columns.archive_markers else None
                ),
            })
            if not session_source_matches_candidate(item, source_contract.sessions_root):
                raise RuntimeError("session archive source changed after preflight")
            if (
                archive_parent.is_symlink()
                or archive_root.is_symlink()
                or not archive_destination_parent_is_trusted(
                    dest,
                    archive_root,
                    require_existing_parent=True,
                )
            ):
                raise RuntimeError("session archive root changed after preflight")
            atomic_replace_with_directory_fsync(item.source, dest)
            moved = True
            cursor = archive_thread_row(
                cur,
                rollout_path=str(dest),
                archived_at=now,
                candidate=item,
                mutation_columns=mutation_columns,
            )
            if cursor.rowcount != 1:
                raise RuntimeError("session archive row state changed")
            conn.commit()
        except BaseException:
            compensation_error = None
            if moved:
                try:
                    if item.source.exists() or item.source.is_symlink():
                        raise FileExistsError("session archive source appeared during rollback")
                    if not dest.is_file() or dest.is_symlink():
                        raise FileNotFoundError("session archive destination missing during rollback")
                    atomic_replace_with_directory_fsync(dest, item.source)
                except BaseException as error:
                    compensation_error = error
            conn.rollback()
            if compensation_error is not None:
                raise RuntimeError("session archive move compensation failed") from compensation_error
            raise
        journal.complete(record)
        archived_count += 1

    if archived_count:
        report_artifact("archived_sessions_root", archive_root, details)
        report_artifact("archived_sessions_manifest", manifest, details)
    return ArchiveSessionsResult(archived_count, must_stop_later_mutations)


def _render_session_restore_path_validation() -> str:
    return '''
required_item_keys = {
    "thread_id",
    "from",
    "to",
    "bytes",
    "old_archived",
    "new_archived",
    "old_archived_at",
    "new_archived_at",
}
required_session_capabilities = {"threads", "rollout-contained"}
if (
    not required_session_capabilities.issubset(source_contract["capabilities"])
    or not required_session_capabilities.issubset(target_capabilities)
    or not any(
        capability.startswith("archive:")
        for capability in source_contract["capabilities"]
    )
):
    abort_preflight("target_contract_incompatible")

target_home = resolved_db.parent.parent if resolved_db.parent.name == "sqlite" else resolved_db.parent
try:
    target_sessions_root = (target_home / "sessions").resolve(strict=True)
    embedded_sessions_root = Path(source_contract["sessions_root"]).resolve(strict=True)
except OSError:
    abort_preflight("target_contract_incompatible")
if target_sessions_root != embedded_sessions_root:
    abort_preflight("target_contract_incompatible")

def real_directory_identity(path):
    try:
        metadata = path.lstat()
    except OSError:
        return None
    if stat.S_ISLNK(metadata.st_mode) or not stat.S_ISDIR(metadata.st_mode):
        return None
    return (metadata.st_dev, metadata.st_ino)

def bounded_real_parent(path, root):
    if not path.is_absolute():
        return False
    root_identity = real_directory_identity(root)
    if root_identity is None:
        return False
    current = path.parent
    try:
        resolved_root = root.resolve(strict=True)
        while True:
            metadata = current.lstat()
            if stat.S_ISLNK(metadata.st_mode) or not stat.S_ISDIR(metadata.st_mode):
                return False
            if current.resolve(strict=True) == resolved_root:
                break
            if current.parent == current:
                return False
            current = current.parent
        return path.parent.resolve(strict=True).is_relative_to(resolved_root)
    except OSError:
        return False

def confined_member(path, root):
    if path.is_symlink() or not bounded_real_parent(path, root):
        return False
    return True

def regular_file_identity(path):
    try:
        metadata = path.lstat()
    except OSError:
        return None
    if stat.S_ISLNK(metadata.st_mode) or not stat.S_ISREG(metadata.st_mode):
        return None
    return (metadata.st_dev, metadata.st_ino, metadata.st_size)

def fsync_directory(directory):
    descriptor = os.open(directory, os.O_RDONLY)
    try:
        os.fsync(descriptor)
    finally:
        os.close(descriptor)

def atomic_session_replace(source, destination):
    if source.parent.stat().st_dev != destination.parent.stat().st_dev:
        raise OSError("session move device mismatch")
    os.replace(source, destination)
    fsync_directory(source.parent)
    fsync_directory(destination.parent)

sessions_root = Path(source_contract["sessions_root"])
archived_sessions_root = sessions_root.parent / "archived_sessions"
sessions_root_identity = real_directory_identity(sessions_root)
archived_sessions_root_identity = real_directory_identity(archived_sessions_root)
if sessions_root_identity is None or archived_sessions_root_identity is None:
    abort_preflight("manifest_path_untrusted")

'''.removesuffix("\n")


def _render_session_restore_item_preflight() -> str:
    return '''restore_items = []
has_archived = "archive:archived" in source_contract["capabilities"]
has_archived_at = "archive:archived_at" in source_contract["capabilities"]
for rec in records:
    if not required_item_keys.issubset(rec) or not (
        isinstance(rec["thread_id"], str)
        and isinstance(rec["from"], str)
        and isinstance(rec["to"], str)
        and isinstance(rec["bytes"], int)
        and not isinstance(rec["bytes"], bool)
        and rec["bytes"] >= 0
        and (
            rec["old_archived"] is None
            or (isinstance(rec["old_archived"], int) and not isinstance(rec["old_archived"], bool))
        )
        and (
            rec["new_archived"] is None
            or (isinstance(rec["new_archived"], int) and not isinstance(rec["new_archived"], bool))
        )
        and (
            rec["old_archived_at"] is None
            or (isinstance(rec["old_archived_at"], int) and not isinstance(rec["old_archived_at"], bool))
        )
        and (
            rec["new_archived_at"] is None
            or (isinstance(rec["new_archived_at"], int) and not isinstance(rec["new_archived_at"], bool))
        )
    ):
        abort_preflight("manifest_item_fields_missing")
    archived_source = Path(rec["to"])
    original_destination = Path(rec["from"])
    if (
        not confined_member(original_destination, sessions_root)
        or not confined_member(archived_source, archived_sessions_root)
    ):
        abort_preflight("manifest_path_untrusted")

    archived_source_identity = regular_file_identity(archived_source)
    original_source_identity = regular_file_identity(original_destination)
    source_is_archived = archived_source_identity is not None
    source_is_original = original_source_identity is not None
    if source_is_archived and source_is_original:
        abort_preflight("destination_exists")
    if not source_is_archived and not source_is_original:
        abort_preflight("archived_source_missing")
    source_identity = (
        archived_source_identity if source_is_archived else original_source_identity
    )
    assert source_identity is not None
    if source_identity[2] != rec["bytes"]:
        abort_preflight("archived_source_size_mismatch")

    row = validation_conn.execute(
        "select rollout_path, "
        + ("archived" if has_archived else "NULL")
        + ", "
        + ("archived_at" if has_archived_at else "NULL")
        + " from threads where id=?",
        (rec["thread_id"],),
    ).fetchone()
    if row is None:
        abort_preflight("thread_row_missing")
    rollout_path, archived, archived_at = row
    active_state = (
        rollout_path == str(original_destination)
        and (not has_archived or archived == rec["old_archived"])
        and (not has_archived_at or archived_at == rec["old_archived_at"])
    )
    archived_state = (
        rollout_path == str(archived_source)
        and (not has_archived or archived == rec["new_archived"])
        and (not has_archived_at or archived_at == rec["new_archived_at"])
    )
    if not active_state and not archived_state:
        abort_preflight("thread_state_incompatible")
    restore_items.append(
        (
            rec,
            archived_source,
            original_destination,
            source_is_archived,
            not active_state,
            row,
            source_identity,
        )
    )


'''.removesuffix("\n")


def _render_session_restore_write_phase() -> str:
    return '''conn = open_target_for_write()
completed_moves = []
try:
    conn.execute("begin immediate")
    if (
        real_directory_identity(sessions_root) != sessions_root_identity
        or real_directory_identity(archived_sessions_root) != archived_sessions_root_identity
    ):
        abort("manifest_path_untrusted")
    for (
        rec,
        archived_source,
        original_destination,
        needs_move,
        _needs_update,
        validated_row,
        source_identity,
    ) in restore_items:
        live_row = conn.execute(
            "select rollout_path, "
            + ("archived" if has_archived else "NULL")
            + ", "
            + ("archived_at" if has_archived_at else "NULL")
            + " from threads where id=?",
            (rec["thread_id"],),
        ).fetchone()
        current_source = archived_source if needs_move else original_destination
        if live_row != validated_row:
            abort("thread_state_incompatible")
        if (
            not bounded_real_parent(original_destination, sessions_root)
            or not bounded_real_parent(archived_source, archived_sessions_root)
            or regular_file_identity(current_source) != source_identity
        ):
            abort("manifest_path_untrusted")
        if needs_move and os.path.lexists(original_destination):
            abort("destination_exists")
        if (
            needs_move
            and archived_source.parent.stat().st_dev
            != original_destination.parent.stat().st_dev
        ):
            abort("session_move_device_mismatch")

    for (
        rec,
        archived_source,
        original_destination,
        needs_move,
        needs_update,
        validated_row,
        source_identity,
    ) in restore_items:
        if needs_move:
            if (
                real_directory_identity(sessions_root) != sessions_root_identity
                or real_directory_identity(archived_sessions_root)
                != archived_sessions_root_identity
                or not bounded_real_parent(original_destination, sessions_root)
                or not bounded_real_parent(archived_source, archived_sessions_root)
                or regular_file_identity(archived_source) != source_identity
            ):
                abort("manifest_path_untrusted")
            if os.path.lexists(original_destination):
                abort("destination_exists")
            if (
                archived_source.parent.stat().st_dev
                != original_destination.parent.stat().st_dev
            ):
                abort("session_move_device_mismatch")
            try:
                atomic_session_replace(archived_source, original_destination)
            except OSError:
                abort("session_move_failed")
            completed_moves.append((original_destination, archived_source))
        if not needs_update:
            continue
        _rollout_path, archived, archived_at = validated_row
        if has_archived and has_archived_at:
            cursor = conn.execute(
                "update threads set rollout_path=?, archived=?, archived_at=? "
                "where id=? and rollout_path=? and archived is ? and archived_at is ?",
                (
                    str(original_destination),
                    rec["old_archived"],
                    rec["old_archived_at"],
                    rec["thread_id"],
                    str(archived_source),
                    rec["new_archived"],
                    rec["new_archived_at"],
                ),
            )
        elif has_archived:
            cursor = conn.execute(
                "update threads set rollout_path=?, archived=? "
                "where id=? and rollout_path=? and archived is ?",
                (
                    str(original_destination),
                    rec["old_archived"],
                    rec["thread_id"],
                    str(archived_source),
                    rec["new_archived"],
                ),
            )
        else:
            cursor = conn.execute(
                "update threads set rollout_path=?, archived_at=? "
                "where id=? and rollout_path=? and archived_at is ?",
                (
                    str(original_destination),
                    rec["old_archived_at"],
                    rec["thread_id"],
                    str(archived_source),
                    rec["new_archived_at"],
                ),
            )
        if cursor.rowcount != 1:
            abort("thread_state_incompatible")
    conn.commit()
except BaseException:
    compensation_error = None
    for original_destination, archived_source in reversed(completed_moves):
        try:
            if archived_source.exists() or archived_source.is_symlink():
                raise FileExistsError("archive destination appeared during rollback")
            atomic_session_replace(original_destination, archived_source)
        except BaseException as error:
            compensation_error = error
            break
    conn.rollback()
    conn.close()
    if compensation_error is not None:
        raise SystemExit("restore blocked: session_rollback_failed") from compensation_error
    raise
else:
    conn.close()
'''


def write_session_restore_script(
    manifest: Path,
    state_db: Path,
    backup_root: Path,
    source_contract: StoreContract,
    *,
    details: bool = False,
) -> None:
    restore = backup_root / "restore-sessions.py"
    prelude = render_restore_contract_prelude(
        manifest,
        state_db,
        "session_archive",
        source_contract,
    )
    path_validation = _render_session_restore_path_validation()
    item_preflight = _render_session_restore_item_preflight()
    write_phase = _render_session_restore_write_phase()
    write_text_durably(
        restore,
        prelude + path_validation + item_preflight + write_phase,
    )
    report_artifact("session_restore_script", restore, details)


def _log_archive_root_is_bounded(codex_home: Path, archive_root: Path) -> bool:
    archive_parent = archive_root.parent
    try:
        if archive_parent.is_symlink() or archive_root.is_symlink():
            return False
    except OSError:
        return False
    canonical_home = canonical_path(codex_home)
    canonical_parent = canonical_path(archive_parent)
    canonical_root = canonical_path(archive_root)
    return (
        _inside(canonical_parent, canonical_home)
        and canonical_root.parent == canonical_parent
    )


def rotate_logs(
    codex_home: Path,
    contract: LogStoreContract,
    threshold_mb: int,
    stamp: str,
    apply: bool,
    details: bool = False,
) -> None:
    if not contract.supported:
        report("logs_mb unavailable")
        report(f"logs_rotate skipped_contract_status={contract.status}")
        return
    assert contract.log is not None
    assert contract.family_identity is not None
    try:
        require_store_family_identity(contract.log, contract.family_identity)
        members = (
            (contract.log.path, contract.family_identity.main),
            *tuple(zip(contract.log.companions, contract.family_identity.companions)),
        )
        total = sum(path.stat().st_size for path, _identity in members)
    except (OSError, RuntimeError):
        report("logs_mb unavailable")
        report("logs_rotate skipped_identity_changed")
        return
    report(f"logs_mb {mb(total)}")
    if total < threshold_mb * 1024 * 1024:
        report("logs_rotate skipped_below_threshold")
        return
    if apply:
        archive_root = codex_home / "archived_logs" / f"keep-codex-fast-{stamp}"
        if not _log_archive_root_is_bounded(codex_home, archive_root):
            report("logs_rotate skipped_archive_root_untrusted")
            return
        destinations = tuple(archive_root / path.name for path, _identity in members)
        if any(os.path.lexists(destination) for destination in destinations):
            report("logs_rotate skipped_destination_exists")
            return
        try:
            require_store_family_identity(contract.log, contract.family_identity)
            for path, identity in members:
                require_store_identity(path, identity)
        except RuntimeError:
            report("logs_rotate skipped_identity_changed")
            return
        archive_root.mkdir(parents=True, exist_ok=True)
        if not _log_archive_root_is_bounded(codex_home, archive_root):
            report("logs_rotate skipped_archive_root_untrusted")
            return
        moved: list[tuple[Path, Path, StoreFileIdentity]] = []
        try:
            for index, ((path, identity), destination) in enumerate(
                zip(members, destinations)
            ):
                remaining_companions = tuple(
                    member_path
                    for member_path, _member_identity in members[index:]
                    if member_path != contract.log.path
                )
                if _sqlite_companions(contract.log.path) != remaining_companions:
                    raise RuntimeError("selected log companion set changed")
                if (
                    not _log_archive_root_is_bounded(codex_home, archive_root)
                    or os.path.lexists(destination)
                ):
                    raise RuntimeError("log archive destination changed")
                require_store_identity(path, identity)
                shutil.move(str(path), str(destination))
                moved.append((path, destination, identity))
            if _sqlite_companions(contract.log.path):
                raise RuntimeError("new log companion appeared after final move")
        except (OSError, RuntimeError):
            rollback_failed = False
            for source, destination, identity in reversed(moved):
                try:
                    if os.path.lexists(source):
                        rollback_failed = True
                        continue
                    destination_identity = _store_file_identity(destination)
                    if (
                        destination_identity is None
                        or destination_identity.device != identity.device
                        or destination_identity.inode != identity.inode
                    ):
                        rollback_failed = True
                        continue
                    shutil.move(str(destination), str(source))
                    require_store_identity(source, identity)
                except OSError:
                    rollback_failed = True
                except RuntimeError:
                    rollback_failed = True
            if not rollback_failed:
                try:
                    archive_root.rmdir()
                except OSError:
                    pass
                report("logs_rotate skipped_move_race_rolled_back")
                return
            report("logs_rotate partial_move_requires_restore")
            raise RuntimeError("log rotation rollback failed")
        report_artifact("logs_archive_root", archive_root, details)


def top_node_processes(details: bool) -> None:
    system = platform.system()
    report("top_node_processes")
    try:
        if system == "Windows":
            command = (
                "Get-Process node -ErrorAction SilentlyContinue | "
                "Sort-Object WorkingSet64 -Descending | Select-Object -First 10 "
                "Id,ProcessName,@{n='MB';e={[math]::Round($_.WorkingSet64/1MB,1)}},Path | "
                "ConvertTo-Json -Compress"
            )
            output = subprocess.check_output(["powershell", "-NoProfile", "-Command", command], text=True)
            if not output.strip():
                return
            data = json.loads(output)
            rows = data if isinstance(data, list) else [data]
            for row in rows:
                if details:
                    report(f"node_mb {row.get('MB')} pid={row.get('Id')} path={row.get('Path')}")
                else:
                    report(f"node_mb {row.get('MB')} process=node")
            return
        output = subprocess.check_output(["ps", "-axo", "pid=,rss=,comm=,args="], text=True)
        rows = []
        for line in output.splitlines():
            parts = line.strip().split(None, 3)
            if len(parts) >= 3 and "node" in parts[2].lower():
                rows.append((int(parts[1]), line.strip()))
        for rss, line in sorted(rows, reverse=True)[:10]:
            if details:
                report(f"node_mb {rss / 1024:.1f} {line}")
            else:
                report(f"node_mb {rss / 1024:.1f} process=node")
    except Exception as exc:
        report(f"node_process_report_skipped {exc}")


def verify_sizes(codex_home: Path) -> None:
    for rel in ["sessions", "archived_sessions", "archived_logs"]:
        path = codex_home / rel
        if path.exists():
            report(f"size_{rel}_gb {gb(size_bytes(path))}")


def state_writer_fingerprint(
    contract: StoreContract,
    inventory: RuntimeInventory,
) -> tuple[object, ...] | None:
    if not contract.supported or contract.state is None:
        return None
    return (
        contract.state_identity,
        canonical_path(contract.sessions_root),
        contract.state.migration_version,
        contract.state.tables,
        contract.state.capabilities,
        inventory.writer_fingerprint,
    )


def decide_mutation(
    args: argparse.Namespace,
    contract: StoreContract,
    inventory: RuntimeInventory,
    process_probe: ProcessProbe,
    *,
    forced_block_reason: str | None = None,
) -> MutationDecision:
    requested_mode = "apply" if args.apply else "backup-only" if args.backup_only else "report"
    blocked_reason = forced_block_reason
    if requested_mode != "report" and blocked_reason is None:
        if not contract.supported:
            blocked_reason = f"store_contract_{contract.status}:{contract.reason}"
        elif not inventory.writer_identity_complete:
            blocked_reason = "writer_identity_incomplete"
        elif process_probe.status == "blocked":
            blocked_reason = "process_blocked"
        elif process_probe.status != "clear":
            blocked_reason = "process_probe_failed"

    effective_mode = requested_mode if requested_mode == "report" or blocked_reason is None else "report"
    perform_backup = effective_mode in {"backup-only", "apply"}
    apply_state = effective_mode == "apply"
    metadata_repair_only = bool(getattr(args, "metadata_repair_only", False))
    apply_maintenance = apply_state and not metadata_repair_only
    return MutationDecision(
        requested_mode=requested_mode,
        effective_mode=effective_mode,
        state_authorized=contract.supported,
        runtime_authorized=inventory.writer_identity_complete,
        process_status=process_probe.status,
        perform_backup=perform_backup,
        apply_state=apply_state,
        apply_maintenance=apply_maintenance,
        rotate_log_family=apply_maintenance and contract.logs.supported,
        blocked_reason=blocked_reason,
    )


def report_mutation_decision(decision: MutationDecision) -> None:
    report(f"requested_mode {decision.requested_mode}")
    report(f"effective_mode {decision.effective_mode}")
    if decision.effective_mode == "report":
        report("mode_safety read_only=true privacy=pseudonymous")
    elif decision.effective_mode == "backup-only":
        report("mode_safety backup_only=true archives=false state_writes=false")
    else:
        report("mode_safety backup_first=true archive_only=true permanent_delete=false")
    if decision.blocked_reason is not None:
        report(f"mutation_blocked reason={decision.blocked_reason}")


def latch_mutations_after_backup(
    decision: MutationDecision,
    *,
    reason: str,
    process_status: str | None = None,
) -> MutationDecision:
    """Latch mutation off after backup.

    Supplied process evidence replaces process_status; non-process triggers preserve it.
    The latch is one-way and never re-enables mutation.
    """
    return MutationDecision(
        requested_mode=decision.requested_mode,
        effective_mode="backup-only",
        state_authorized=decision.state_authorized,
        runtime_authorized=decision.runtime_authorized,
        process_status=decision.process_status if process_status is None else process_status,
        perform_backup=True,
        apply_state=False,
        apply_maintenance=False,
        rotate_log_family=False,
        blocked_reason=reason,
    )


def refresh_phase_authority(
    phase: str,
    decision: MutationDecision,
    codex_home: Path,
    expected_contract: StoreContract,
    expected_inventory: RuntimeInventory,
    *,
    details: bool,
    require_log_family: bool = False,
) -> tuple[MutationDecision, StoreContract] | None:
    """Refresh authority immediately before one caller-selected mutation phase.

    A downgraded decision is never reconsidered. This one-way latch prevents a later clear
    probe from re-enabling live-state or recovery-artifact writes after any uncertainty.
    """

    try:
        refreshed_contract = discover_store_contract(codex_home)
        refreshed_inventory = discover_current_runtime()
        report(f"pre_{phase}_refresh")
        report_store_contract(refreshed_contract, details)
        report_log_store_contract(refreshed_contract, details)
        report_runtime_inventory(refreshed_inventory, details)
        report(f"pre_{phase}_process_gate")
        process_probe = probe_current_processes(refreshed_inventory)
        for line in process_probe.report(details=details):
            report(line)
    except KeyboardInterrupt:
        report(f"interrupted_before_{phase}")
        return None

    reason: str | None = None
    if state_writer_fingerprint(refreshed_contract, refreshed_inventory) != state_writer_fingerprint(
        expected_contract,
        expected_inventory,
    ):
        reason = f"{phase}_writer_or_state_changed"
    elif process_probe.status == "blocked":
        reason = f"{phase}_process_blocked"
    elif process_probe.status != "clear":
        reason = f"{phase}_process_probe_failed"
    elif require_log_family and (
        not refreshed_contract.logs.supported
        or refreshed_contract.logs.family_identity != expected_contract.logs.family_identity
    ):
        reason = f"{phase}_log_authority_changed"

    if reason is not None:
        report(f"mutation_phase_blocked phase={phase} reason={reason}")
        return (
            latch_mutations_after_backup(
                decision,
                reason=reason,
                process_status=process_probe.status,
            ),
            refreshed_contract,
        )
    return decision, refreshed_contract


def run(args: argparse.Namespace) -> int:
    codex_home = codex_home_from_args(args.codex_home)
    if not codex_home.exists():
        report(f"codex_home_missing {codex_home}" if args.details else "codex_home_missing")
        return 2

    stamp = now_stamp()
    backup_root = (
        Path(args.backup_root).expanduser()
        if args.backup_root
        else documents_backup_root() / f"keep-codex-fast-{stamp}"
    )
    backup_root = backup_root.resolve()
    forced_block_reason: str | None = None
    try:
        contract = discover_store_contract(codex_home)
        inventory = discover_current_runtime()
        report_store_contract(contract, args.details)
        report_log_store_contract(contract, args.details)
        report_runtime_inventory(inventory, args.details)
        initial_fingerprint = state_writer_fingerprint(contract, inventory)
        process_probe = probe_current_processes(inventory)
        for line in process_probe.report(details=args.details):
            report(line)

        if args.apply and args.wait_for_codex_exit and process_probe.status == "blocked":
            report("waiting_for_codex_exit")
            wait_probe = wait_for_process_change(inventory)
            report(f"process_wait_result {wait_probe.status}")
            if wait_probe.status == "clear":
                refreshed_contract = discover_store_contract(codex_home)
                refreshed_inventory = discover_current_runtime()
                report("post_wait_refresh")
                report_store_contract(refreshed_contract, args.details)
                report_log_store_contract(refreshed_contract, args.details)
                report_runtime_inventory(refreshed_inventory, args.details)
                final_probe = probe_current_processes(refreshed_inventory)
                for line in final_probe.report(details=args.details):
                    report(line)
                refreshed_fingerprint = state_writer_fingerprint(
                    refreshed_contract,
                    refreshed_inventory,
                )
                if refreshed_fingerprint != initial_fingerprint:
                    forced_block_reason = "post_wait_writer_or_state_changed"
                contract = refreshed_contract
                inventory = refreshed_inventory
                process_probe = final_probe
            else:
                process_probe = wait_probe
    except KeyboardInterrupt:
        report("interrupted_before_mutation")
        return 130

    decision = decide_mutation(
        args,
        contract,
        inventory,
        process_probe,
        forced_block_reason=forced_block_reason,
    )
    if args.details:
        report(f"codex_home {codex_home}")
        if decision.perform_backup:
            report(f"backup_root {backup_root}")

    if decision.perform_backup:
        assert contract.state is not None
        assert contract.state_identity is not None
        backup_metadata(
            codex_home,
            contract.state.path,
            backup_root,
            expected_identity=contract.state_identity,
        )
    if decision.apply_state:
        try:
            refreshed_contract = discover_store_contract(codex_home)
            refreshed_inventory = discover_current_runtime()
            report("pre_mutation_refresh")
            report_store_contract(refreshed_contract, args.details)
            report_log_store_contract(refreshed_contract, args.details)
            report_runtime_inventory(refreshed_inventory, args.details)
            report("pre_mutation_process_gate")
            pre_mutation_probe = probe_current_processes(refreshed_inventory)
            for line in pre_mutation_probe.report(details=args.details):
                report(line)
        except KeyboardInterrupt:
            report("interrupted_after_backup")
            return 130
        refreshed_fingerprint = state_writer_fingerprint(
            refreshed_contract,
            refreshed_inventory,
        )
        if refreshed_fingerprint != state_writer_fingerprint(contract, inventory):
            decision = latch_mutations_after_backup(
                decision,
                reason="writer_or_state_changed_after_backup",
                process_status=pre_mutation_probe.status,
            )
        elif pre_mutation_probe.status != "clear":
            reason = (
                "process_blocked_after_backup"
                if pre_mutation_probe.status == "blocked"
                else "process_probe_failed_after_backup"
            )
            decision = latch_mutations_after_backup(
                decision,
                reason=reason,
                process_status=pre_mutation_probe.status,
            )
        contract = refreshed_contract
        inventory = refreshed_inventory
    report_mutation_decision(decision)

    authority_contract = contract
    authority_inventory = inventory
    observed_contract = contract
    if contract.supported:
        assert contract.state is not None
        assert contract.state_identity is not None
        state_db = contract.state.path
        conn = sqlite_connect_authorized(
            state_db,
            contract.state_identity,
            readonly=not decision.apply_state,
        )
        conn.execute("pragma busy_timeout=10000")
        if decision.apply_maintenance:
            phase_refresh = refresh_phase_authority(
                "normalize_sqlite_paths",
                decision,
                codex_home,
                authority_contract,
                authority_inventory,
                details=args.details,
            )
            if phase_refresh is None:
                conn.close()
                return 130
            decision, observed_contract = phase_refresh
        normalize_apply = decision.apply_maintenance
        normalize_sqlite_paths(conn, normalize_apply)
        if normalize_apply:
            conn.commit()

        mutation_columns = state_mutation_columns(observed_contract)
        report_thread_metadata_bloat(
            conn,
            mutation_columns,
            title_limit=args.thread_title_limit,
            preview_limit=args.thread_preview_limit,
        )
        metadata_apply_requested = decision.apply_state and args.repair_thread_metadata_bloat
        if metadata_apply_requested:
            phase_refresh = refresh_phase_authority(
                "metadata_repair",
                decision,
                codex_home,
                authority_contract,
                authority_inventory,
                details=args.details,
            )
            if phase_refresh is None:
                conn.close()
                return 130
            decision, observed_contract = phase_refresh
        metadata_apply = decision.apply_state and args.repair_thread_metadata_bloat
        mutation_columns = state_mutation_columns(observed_contract)
        repair_thread_metadata_bloat(
            conn,
            state_db,
            backup_root,
            observed_contract,
            mutation_columns,
            apply=metadata_apply,
            details=args.details,
            title_limit=args.thread_title_limit,
            preview_limit=args.thread_preview_limit,
        )
        selected_pin_source = load_pinned_thread_ids(codex_home)
        if decision.apply_maintenance:
            phase_refresh = refresh_phase_authority(
                "old_session_archive",
                decision,
                codex_home,
                authority_contract,
                authority_inventory,
                details=args.details,
            )
            if phase_refresh is None:
                conn.close()
                return 130
            decision, observed_contract = phase_refresh
        mutation_columns = state_mutation_columns(observed_contract)
        if selected_pin_source.ok:
            candidates = active_session_candidates(
                conn,
                selected_pin_source.pinned_thread_ids,
                observed_contract.sessions_root,
                args.archive_older_than_days,
                mutation_columns,
            )
        else:
            candidates = []
        session_apply = decision.apply_maintenance
        archive_result = archive_sessions(
            conn,
            candidates,
            selected_pin_source,
            codex_home,
            state_db,
            backup_root,
            observed_contract,
            mutation_columns,
            stamp,
            session_apply,
            args.details,
        )
        if archive_result.must_stop_later_mutations:
            decision = latch_mutations_after_backup(
                decision,
                reason="old_session_archive_pin_source_changed",
            )

        if decision.apply_state:
            phase_refresh = refresh_phase_authority(
                "sqlite_maintenance",
                decision,
                codex_home,
                authority_contract,
                authority_inventory,
                details=args.details,
            )
            if phase_refresh is None:
                conn.close()
                return 130
            decision, observed_contract = phase_refresh
        if decision.apply_state:
            try:
                conn.execute("pragma wal_checkpoint(truncate)")
            except Exception as exc:
                report(f"wal_checkpoint_skipped {exc}")
            try:
                conn.execute("pragma optimize")
            except Exception as exc:
                report(f"sqlite_optimize_skipped {exc}")
        conn.close()
    else:
        report(f"state_store skipped_contract_status={contract.status}")

    if decision.rotate_log_family:
        phase_refresh = refresh_phase_authority(
            "log_rotation",
            decision,
            codex_home,
            authority_contract,
            authority_inventory,
            details=args.details,
            require_log_family=True,
        )
        if phase_refresh is None:
            return 130
        decision, observed_contract = phase_refresh
    rotate_logs(
        codex_home,
        observed_contract.logs,
        args.rotate_logs_above_mb,
        stamp,
        decision.rotate_log_family,
        args.details,
    )
    verify_sizes(codex_home)
    top_node_processes(args.details)
    report("done")
    return 0


def parse_args(argv: list[str]) -> argparse.Namespace:
    parser = argparse.ArgumentParser(
        description="Safe, backup-first, archive-only Codex local-state maintenance."
    )
    parser.add_argument("--apply", action="store_true", help="Apply maintenance actions. Default is report-only.")
    parser.add_argument(
        "--backup-only",
        action="store_true",
        help="Create backups without applying maintenance actions. Default report mode writes no files.",
    )
    parser.add_argument(
        "--details",
        action="store_true",
        help="Include raw thread IDs, titles, paths, and process paths in output.",
    )
    parser.add_argument("--wait-for-codex-exit", action="store_true", help="Wait until Codex exits before applying.")
    parser.add_argument("--codex-home", help="Override Codex home. Defaults to CODEX_HOME or ~/.codex.")
    parser.add_argument("--backup-root", help="Override backup output folder.")
    parser.add_argument("--archive-older-than-days", type=int, default=10)
    parser.add_argument("--rotate-logs-above-mb", type=int, default=64)
    parser.add_argument(
        "--thread-title-limit",
        type=int,
        default=DEFAULT_TITLE_LIMIT,
        help="Title length threshold for metadata-bloat reporting and optional repair.",
    )
    parser.add_argument(
        "--thread-preview-limit",
        type=int,
        default=DEFAULT_PREVIEW_LIMIT,
        help="Preview length threshold for metadata-bloat reporting and optional repair.",
    )
    parser.add_argument(
        "--repair-thread-metadata-bloat",
        action="store_true",
        help="With --apply, trim oversized thread title/preview metadata. Default --apply only reports candidates.",
    )
    parser.add_argument(
        "--metadata-repair-only",
        action="store_true",
        help=(
            "With --apply --repair-thread-metadata-bloat, repair only thread title/preview metadata. "
            "Skip session archives, log rotation, and path normalization."
        ),
    )
    args = parser.parse_args(argv)
    if args.apply and args.backup_only:
        parser.error("--apply and --backup-only cannot be used together")
    if args.metadata_repair_only and not args.apply:
        parser.error("--metadata-repair-only requires --apply")
    if args.metadata_repair_only and not args.repair_thread_metadata_bloat:
        parser.error("--metadata-repair-only requires --repair-thread-metadata-bloat")
    if args.thread_title_limit < 20:
        parser.error("--thread-title-limit must be at least 20")
    if args.thread_preview_limit < args.thread_title_limit:
        parser.error("--thread-preview-limit must be greater than or equal to --thread-title-limit")
    return args


if __name__ == "__main__":
    raise SystemExit(run(parse_args(sys.argv[1:])))
