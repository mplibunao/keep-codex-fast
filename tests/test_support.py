"""Shared mechanics for hermetic test module loading."""

from __future__ import annotations

import importlib.util
import sys
from pathlib import Path
from types import ModuleType


def load_keep_codex_fast(module_name: str) -> ModuleType:
    """Load the production module under a suite-specific isolated name."""

    root = Path(__file__).resolve().parents[1]
    script = root / "scripts" / "keep_codex_fast.py"
    spec = importlib.util.spec_from_file_location(module_name, script)
    module = importlib.util.module_from_spec(spec)
    sys.modules[module_name] = module
    assert spec.loader is not None
    spec.loader.exec_module(module)
    return module


def install_live_probe_tripwires(module, suite_label: str) -> None:
    """Fail loudly if a suite reaches the machine's subprocess or CLI probes."""

    module.subprocess.check_output = lambda *args, **kwargs: (_ for _ in ()).throw(
        AssertionError(f"{suite_label} must never invoke a live subprocess probe")
    )
    module.command_version_for_path = lambda path: (_ for _ in ()).throw(
        AssertionError(f"{suite_label} must never invoke a live CLI version probe")
    )
