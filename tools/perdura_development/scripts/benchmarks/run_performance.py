"""Run the repository's measured regression budgets serially."""

import os
import shutil
import subprocess
import tomllib
from pathlib import Path


def main() -> int:
    with Path("tools/perdura_development/config/budgets.toml").open("rb") as stream:
        dashboard_budget = tomllib.load(stream)["dashboard_step_filter"]["budget_ms"]

    environment = dict(os.environ)
    environment.pop("PYTEST_ADDOPTS", None)
    uv = shutil.which("uv")
    npm = shutil.which("npm")
    if uv is None or npm is None:
        raise RuntimeError("Run the performance suite with the repository toolchain")
    # Only tooling resolved from the active Mise environment is executed.
    backend = subprocess.run(  # noqa: S603
        [
            uv,
            "run",
            "--no-sync",
            "python",
            "tools/perdura_development/scripts/validation/test_gate.py",
            "performance",
        ],
        env=environment,
        check=False,
    )
    environment["PERDURA_DASHBOARD_PERFORMANCE_BUDGET_MS"] = str(dashboard_budget)
    dashboard = subprocess.run(  # noqa: S603
        [
            npm,
            "--ignore-scripts",
            "--workspace",
            "perdura-dashboard-web",
            "test",
            "--",
            "--config",
            "scripts/performance.vitest.config.mjs",
        ],
        env=environment,
        check=False,
    )
    return backend.returncode or dashboard.returncode


if __name__ == "__main__":
    raise SystemExit(main())
