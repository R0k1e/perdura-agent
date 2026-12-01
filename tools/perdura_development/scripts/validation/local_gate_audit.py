"""Audit one chunk of test files in a spawned process.

The checker is loaded by path under a stable module name. Spawn cannot import
a worker that lives on the checker's ``__main__`` module.
"""

from __future__ import annotations

import importlib.util
import sys
import time
from pathlib import Path
from types import ModuleType


def _checker() -> ModuleType:
    root = Path(__file__).resolve().parents[4]
    path = root / ".github/ci/checks/check_local_gate_environment.py"
    name = "perdura_local_gate_environment"
    existing = sys.modules.get(name)
    if existing is not None:
        return existing
    spec = importlib.util.spec_from_file_location(name, path)
    if spec is None or spec.loader is None:
        raise ImportError(f"local-gate checker is unavailable: {path}")
    module = importlib.util.module_from_spec(spec)
    sys.modules[name] = module
    spec.loader.exec_module(module)
    return module


def audit_chunk(root: str, files: tuple[str, ...]) -> list[dict[str, object]]:
    """Audit each file from a clear module map.

    Walking a body records nested functions on the module that owns them.
    Keeping that map across files would make a later file see an earlier
    file's walk, so each file starts from its own parse.
    """

    checker = _checker()
    audit = checker.Audit(Path(root), files)
    results: list[dict[str, object]] = []
    for path in files:
        audit.modules.clear()
        audit.begin_observation()
        started = time.time()
        try:
            audit._audit_one_test(path)
        except (OSError, ValueError, SyntaxError) as error:
            results.append(
                {
                    "path": path,
                    "error": f"{type(error).__name__}: {error}",
                    "started": started,
                    "ended": time.time(),
                }
            )
            continue
        results.append(
            {
                "path": path,
                "findings": tuple(
                    (finding.test, finding.location, finding.reason)
                    for finding in audit.findings
                ),
                "dependencies": tuple(sorted(audit.file_observed)),
                "opaque": tuple(sorted(audit.file_opaque)),
                "started": started,
                "ended": time.time(),
            }
        )
    return results
