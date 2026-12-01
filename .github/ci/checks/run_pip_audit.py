#!/usr/bin/env python3
"""Audit Python dependencies and the complete npm lock, distinguishing outages.

pip-audit exits non-zero for two unrelated reasons: it reached a verdict and a
dependency has a known vulnerability, or it never reached a verdict because the
vulnerability service did not answer (a `503 Backend is unhealthy` from PyPI
raises an uncaught `ServiceError`). Only the first says anything about the tree,
and a gate that reports both as one failure sends its reader to look for a code
defect that does not exist.

pip-audit writes its JSON report only once it has a verdict, so the report's
presence is the distinction. A verdict with vulnerabilities fails. No verdict is
retried with bounded backoff and, if every attempt reached none, fails with a
diagnostic naming the service as unavailable and the operation to re-run; an
unaudited tree never passes.

The workspace's own packages are editable installs that are never published
to PyPI; `--skip-editable` keeps them from being queried at all, which is where
the transient failures were observed (`perdura-sdk 0.1.0`, normally a 404 that
pip-audit skips).

The same gate audits the npm lock, including development dependencies, and
blocks high and critical advisories. npm's JSON verdict distinguishes a known
vulnerability from a registry error; a missing verdict is retried with the same
bounded backoff. Both ecosystems run even when one reports a vulnerability.

CI security owner: product infra
Reviewed on: 2026-10-01
Ignored advisories: none. A reviewed ignore names its advisory, the affected
package and version, a re-check date, and the condition that removes it.
"""

from __future__ import annotations

import json
import shutil
import subprocess
import sys
import tempfile
import time
from collections.abc import Callable, Sequence
from enum import StrEnum
from pathlib import Path

from pydantic import BaseModel, ConfigDict, ValidationError

IGNORED_VULNERABILITIES: tuple[str, ...] = ()
BACKOFF_SECONDS = (10.0, 30.0)
SERVICE_UNAVAILABLE_EXIT_CODE = 75
REPO_ROOT = Path(__file__).resolve().parents[3]


class NpmSeverity(StrEnum):
    INFO = "info"
    LOW = "low"
    MODERATE = "moderate"
    HIGH = "high"
    CRITICAL = "critical"


class NpmVulnerability(BaseModel):
    model_config = ConfigDict(frozen=True, extra="ignore")

    severity: NpmSeverity


class NpmAuditReport(BaseModel):
    model_config = ConfigDict(frozen=True, extra="ignore")

    vulnerabilities: dict[str, NpmVulnerability]


def _diagnostic(cause: str, context: str, expected: str) -> str:
    return f"location=run_pip_audit cause={cause} context={context} expected={expected}"


def _arguments(report: Path) -> tuple[str, ...]:
    ignored = tuple(
        argument
        for vulnerability in IGNORED_VULNERABILITIES
        for argument in ("--ignore-vuln", vulnerability)
    )
    return (
        "--skip-editable",
        *ignored,
        "--progress-spinner",
        "off",
        "--format",
        "json",
        "--output",
        str(report),
    )


def _vulnerabilities(report: Path) -> tuple[str, ...]:
    document = json.loads(report.read_text(encoding="utf-8"))
    return tuple(
        f"{dependency['name']}=={dependency['version']}:{vulnerability['id']}"
        for dependency in document["dependencies"]
        for vulnerability in dependency.get("vulns", ())
    )


def audit(
    pip_audit: Sequence[str],
    *,
    scratch: Path,
    sleep: Callable[[float], None],
    backoff: Sequence[float] = BACKOFF_SECONDS,
) -> int:
    """Run pip-audit until it reaches a verdict, and report that verdict."""
    attempts = len(backoff) + 1
    failures: list[str] = []
    for attempt in range(attempts):
        report = scratch / f"pip-audit-report-{attempt}.json"
        completed = subprocess.run(
            (*pip_audit, *_arguments(report)),
            check=False,
            capture_output=True,
            text=True,
            encoding="utf-8",
        )
        if completed.returncode == 0:
            print("Python dependency audit passed: no known vulnerabilities")
            return 0
        if report.is_file():
            found = _vulnerabilities(report)
            print(
                _diagnostic(
                    "vulnerable dependency" if found else "pip-audit failed",
                    f"vulnerabilities={list(found)} stderr={completed.stderr.strip()!r}",
                    "upgrade the dependency, or record a reviewed ignore with its "
                    "removal condition in this file",
                ),
                file=sys.stderr,
            )
            return 1
        stderr_lines = completed.stderr.strip().splitlines()
        failures.append(
            stderr_lines[-1] if stderr_lines else f"returncode={completed.returncode}"
        )
        if attempt < len(backoff):
            sleep(backoff[attempt])
    print(
        _diagnostic(
            "vulnerability service unavailable",
            f"attempts={attempts} last_errors={failures!r}",
            "re-run final once the service answers; the tree was not audited "
            "and nothing in it was judged",
        ),
        file=sys.stderr,
    )
    return SERVICE_UNAVAILABLE_EXIT_CODE


def audit_npm(*, sleep: Callable[[float], None]) -> int:
    """Judge the committed npm graph without excluding build dependencies."""
    mise = shutil.which("mise")
    if mise is None:
        print(
            _diagnostic(
                "npm audit unavailable",
                "mise is not on PATH",
                "install the repository toolchain and re-run the dependency audit",
            ),
            file=sys.stderr,
        )
        return 2
    failures: list[str] = []
    for attempt in range(len(BACKOFF_SECONDS) + 1):
        completed = subprocess.run(
            (
                mise,
                "exec",
                "--",
                "npm",
                "audit",
                "--package-lock-only",
                "--include=dev",
                "--include=optional",
                "--include=peer",
                "--audit-level=high",
                "--json",
            ),
            cwd=REPO_ROOT,
            check=False,
            capture_output=True,
            text=True,
            encoding="utf-8",
        )
        try:
            report = NpmAuditReport.model_validate_json(completed.stdout)
        except ValidationError:
            failures.append(
                completed.stderr.strip()
                or completed.stdout.strip()
                or f"returncode={completed.returncode}"
            )
            if attempt < len(BACKOFF_SECONDS):
                sleep(BACKOFF_SECONDS[attempt])
            continue
        found = tuple(
            f"{name}:{vulnerability.severity.value}"
            for name, vulnerability in report.vulnerabilities.items()
            if vulnerability.severity in (NpmSeverity.HIGH, NpmSeverity.CRITICAL)
        )
        if not found and completed.returncode == 0:
            print("npm dependency audit passed: no high or critical vulnerabilities")
            return 0
        print(
            _diagnostic(
                "vulnerable npm dependency" if found else "npm audit failed",
                f"vulnerabilities={list(found)} returncode={completed.returncode} "
                f"stderr={completed.stderr.strip()!r}",
                "upgrade the dependency ranges and regenerate the root npm lock; "
                "run mise exec -- npm audit for advisory details",
            ),
            file=sys.stderr,
        )
        return 1
    print(
        _diagnostic(
            "npm vulnerability service unavailable",
            f"attempts={len(failures)} last_errors={failures!r}",
            "re-run final once the registry answers; the npm tree was not audited",
        ),
        file=sys.stderr,
    )
    return SERVICE_UNAVAILABLE_EXIT_CODE


def main() -> int:
    with tempfile.TemporaryDirectory(prefix="perdura-pip-audit-") as scratch:
        python_status = audit(
            (sys.executable, "-m", "pip_audit"),
            scratch=Path(scratch),
            sleep=time.sleep,
        )
    npm_status = audit_npm(sleep=time.sleep)
    statuses = (python_status, npm_status)
    return next(
        (
            status
            for status in (1, 2, SERVICE_UNAVAILABLE_EXIT_CODE)
            if status in statuses
        ),
        0,
    )


if __name__ == "__main__":
    raise SystemExit(main())
