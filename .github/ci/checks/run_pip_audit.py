#!/usr/bin/env python3
"""Audit Python dependencies and the complete npm lock for advisories to act on.

An advisory fails this check exactly when a released version fixes it. The
package index decides that, not the advisory: an advisory may name a version
before it is published, or never name one. A fix is a newer, stable release that
can be installed and that the advisory does not affect. Every other advisory is
printed as a warning, also in the job summary, and fails by itself once its fix
is released. The Pillow review below records the reason for accepting the
warning while the affected operation is unused. It never suppresses a fix.

pip-audit exits non-zero for two unrelated reasons: it reached a verdict and a
dependency has a known vulnerability, or it never reached a verdict because the
vulnerability service did not answer (a `503 Backend is unhealthy` from PyPI
raises an uncaught `ServiceError`). Only the first says anything about the tree,
and a gate that reports both as one failure sends its reader to look for a code
defect that does not exist.

pip-audit writes its JSON report only once it has a verdict, so the report's
presence is the distinction. No verdict is retried with bounded backoff and, if
every attempt reached none, fails with a diagnostic naming the service as
unavailable and the operation to re-run; an unaudited tree never passes. An
index that does not say which releases exist is treated the same way.

The workspace's own packages are editable installs that are never published
to PyPI; `--skip-editable` keeps them from being queried at all, which is where
the transient failures were observed (`perdura-sdk 0.1.0`, normally a 404 that
pip-audit skips).

The same gate audits the npm lock, including development dependencies, and
judges high and critical advisories. npm's JSON verdict distinguishes a known
vulnerability from a registry error; a missing verdict is retried with the same
bounded backoff. Both ecosystems run even when one reports a vulnerability.

CI security owner: product infra
"""

from __future__ import annotations

import os
import re
import shutil
import subprocess
import sys
import tempfile
import time
from collections.abc import Callable, Iterable, Iterator, Sequence
from dataclasses import dataclass
from enum import StrEnum
from importlib.metadata import packages_distributions
from pathlib import Path
from urllib.parse import quote

import httpx
from packaging.specifiers import InvalidSpecifier, SpecifierSet
from packaging.utils import canonicalize_name
from packaging.version import InvalidVersion, Version
from pydantic import BaseModel, ConfigDict, ValidationError

BACKOFF_SECONDS = (10.0, 30.0)
SERVICE_UNAVAILABLE_EXIT_CODE = 75
REPO_ROOT = Path(__file__).resolve().parents[3]
PYPI = "https://pypi.org/pypi"
NPM_REGISTRY = "https://registry.npmjs.org"


class _Read(BaseModel):
    model_config = ConfigDict(frozen=True, extra="ignore")


class _PythonAdvisory(_Read):
    id: str
    aliases: tuple[str, ...] = ()
    fix_versions: tuple[str, ...] = ()

    @property
    def names(self) -> frozenset[str]:
        return frozenset((self.id, *self.aliases))


class _PythonDependency(_Read):
    name: str
    version: str = ""
    vulns: tuple[_PythonAdvisory, ...] = ()


class _PipAuditReport(_Read):
    dependencies: tuple[_PythonDependency, ...]


class _PyPIFile(_Read):
    yanked: bool = False
    requires_python: str | None = None


class _PyPIProject(_Read):
    releases: dict[str, tuple[_PyPIFile, ...]]


class _PyPIRelease(_Read):
    vulnerabilities: tuple[_PythonAdvisory, ...]


class NpmSeverity(StrEnum):
    INFO = "info"
    LOW = "low"
    MODERATE = "moderate"
    HIGH = "high"
    CRITICAL = "critical"


class _NpmAdvisory(_Read):
    name: str
    url: str
    severity: NpmSeverity
    range: str


class _NpmVulnerability(_Read):
    severity: NpmSeverity
    # An advisory, or the name of the dependency that brings one in.
    via: tuple[_NpmAdvisory | str, ...]
    nodes: tuple[str, ...] = ()


class _NpmAuditReport(_Read):
    vulnerabilities: dict[str, _NpmVulnerability]


class _NpmLocked(_Read):
    version: str = ""
    dev: bool = False


class _NpmLock(_Read):
    packages: dict[str, _NpmLocked]


class _NpmPublished(_Read):
    # npm accepts any value here; a message, when the release is withdrawn.
    deprecated: str | bool = False


class _NpmProject(_Read):
    versions: dict[str, _NpmPublished]


class IndexUnavailable(Exception):
    """The package index did not say which releases exist."""


@dataclass(frozen=True, slots=True)
class Finding:
    """One advisory against one locked package."""

    ecosystem: str
    package: str
    installed: str
    advisory: str
    # The release to upgrade to; None while no released version fixes it.
    fix: str | None
    use: str
    announced: tuple[str, ...] = ()

    def sentence(self) -> str:
        found = f"{self.ecosystem} {self.package} {self.installed}: {self.advisory}"
        if self.fix is not None:
            return f"{found} is fixed in {self.fix}. {self.use}"
        announced = (
            f" (announced for {', '.join(self.announced)})" if self.announced else ""
        )
        if (
            self.ecosystem == "Python"
            and canonicalize_name(self.package) == "pillow"
            and self.installed == "13.0.0"
            and self.advisory == "CVE-2026-137940"
        ):
            return (
                f"{found} has no released fix{announced}. {self.use} "
                "Reviewed ignore: file.show decodes raster images with PIL.Image. "
                "Perdura does not call ImageMath. Remove this review when a fixed "
                "release is available or a code path reaches ImageMath."
            )
        return f"{found} has no released fix{announced}. {self.use}"


def _installable(text: str, files: Iterable[_PyPIFile], running: str) -> Version | None:
    """The release's version, or None when this Python cannot install it."""

    try:
        version = Version(text)
        accepted = any(
            not file.yanked
            and SpecifierSet(file.requires_python or "").contains(running)
            for file in files
        )
    except (InvalidVersion, InvalidSpecifier):
        # A release older than the version standard; no installer accepts it.
        return None
    return version if accepted else None


class PackageIndex:
    """What the public package indexes say about releases."""

    def __init__(self, client: httpx.Client, *, sleep: Callable[[float], None]) -> None:
        self._client = client
        self._sleep = sleep

    def _read[T: BaseModel](self, url: str, shape: type[T]) -> T:
        failures: list[str] = []
        for pause in (*BACKOFF_SECONDS, None):
            try:
                answer = self._client.get(url)
                answer.raise_for_status()
                return shape.model_validate_json(answer.content)
            except (httpx.HTTPError, ValidationError) as error:
                failures.append(f"{type(error).__name__}: {error}".splitlines()[0])
            if pause is not None:
                self._sleep(pause)
        raise IndexUnavailable(f"url={url} last_errors={failures!r}")

    def python_fix(
        self, package: str, installed: str, advisory: _PythonAdvisory
    ) -> str | None:
        """The lowest newer stable release that the advisory does not affect."""

        name = quote(package, safe="")
        releases = self._read(f"{PYPI}/{name}/json", _PyPIProject).releases
        running = ".".join(map(str, sys.version_info[:3]))
        newer = sorted(
            version
            for text, files in releases.items()
            if (version := _installable(text, files, running)) is not None
            and not version.is_prerelease
            and version > Version(installed)
        )
        for version in newer:
            release = self._read(f"{PYPI}/{name}/{version}/json", _PyPIRelease)
            if not any(
                advisory.names & affecting.names
                for affecting in release.vulnerabilities
            ):
                return str(version)
        return None

    def npm_fix(self, installed: str, advisory: _NpmAdvisory) -> str | None:
        """The lowest newer stable release outside the advisory's range."""

        project = self._read(
            f"{NPM_REGISTRY}/{quote(advisory.name, safe='@')}", _NpmProject
        )
        affected = _npm_range(advisory.range)
        current = _npm_version(installed.partition("-")[0])
        newer = sorted(
            version
            for text, published in project.versions.items()
            if not published.deprecated
            and _NPM_STABLE.fullmatch(text)
            and (version := _npm_version(text)) > current
            and not affected(version)
        )
        return ".".join(map(str, newer[0])) if newer else None


type _NpmVersion = tuple[int, int, int]

_NPM_STABLE = re.compile(r"\d+\.\d+\.\d+")
_NPM_COMPARATOR = re.compile(r"(>=|<=|>|<|=)?\s*v?(\d+(?:\.\d+){0,2})(?=\s|$)")


def _npm_version(text: str) -> _NpmVersion:
    parts = [int(part) for part in text.split(".")]
    major, minor, patch = (*parts, 0, 0)[:3]
    return major, minor, patch


def _npm_range(text: str) -> Callable[[_NpmVersion], bool]:
    """Read the range of an advisory: comparators, joined by spaces or ``||``."""

    alternatives: list[list[tuple[str, _NpmVersion]]] = []
    for alternative in text.split("||"):
        clause = alternative.strip()
        if clause == "*":
            return lambda _version: True
        if not clause or _NPM_COMPARATOR.sub("", clause).strip():
            raise IndexUnavailable(f"the advisory's range is not readable: {text!r}")
        alternatives.append(
            [
                (sign or "=", _npm_version(version))
                for sign, version in _NPM_COMPARATOR.findall(clause)
            ]
        )

    def holds(version: _NpmVersion, sign: str, bound: _NpmVersion) -> bool:
        match sign:
            case ">=":
                return version >= bound
            case "<=":
                return version <= bound
            case ">":
                return version > bound
            case "<":
                return version < bound
            case _:
                return version == bound

    return lambda version: any(
        all(holds(version, sign, bound) for sign, bound in clause)
        for clause in alternatives
    )


def _importers(folders: Iterable[Path], suffixes: set[str], line: str) -> Iterator[str]:
    pattern = re.compile(line, re.MULTILINE)
    for folder in folders:
        for path in sorted(folder.rglob("*")):
            if path.suffix in suffixes and pattern.search(
                path.read_text(encoding="utf-8")
            ):
                yield path.relative_to(REPO_ROOT).as_posix()


def _stated_use(importers: Iterable[str]) -> str:
    found = tuple(importers)
    if not found:
        return "Perdura's own code does not import it."
    return f"Perdura's own code imports it in {', '.join(found)}."


def _python_use(package: str) -> str:
    modules = [
        re.escape(module)
        for module, owners in packages_distributions().items()
        if canonicalize_name(package) in map(canonicalize_name, owners)
    ]
    if not modules:
        return "Whether Perdura's own code imports it is not known."
    return _stated_use(
        _importers(
            (*REPO_ROOT.glob("packages/*/src"), *REPO_ROOT.glob("apps/*/src")),
            {".py"},
            rf"^\s*(?:from|import)\s+(?:{'|'.join(modules)})\b",
        )
    )


def _npm_use(package: str, *, development: bool) -> str:
    use = _stated_use(
        _importers(
            REPO_ROOT.glob("apps/*/src"),
            {".ts", ".tsx", ".js", ".mjs"},
            rf"""(?:from|import|require)\s*\(?\s*["']{re.escape(package)}["'/]""",
        )
    )
    return f"{use} Only development tools install it." if development else use


def _diagnostic(cause: str, context: str, expected: str) -> str:
    return f"location=run_pip_audit cause={cause} context={context} expected={expected}"


def _unavailable(cause: str, context: str, expected: str) -> int:
    print(_diagnostic(cause, context, expected), file=sys.stderr)
    return SERVICE_UNAVAILABLE_EXIT_CODE


def _judge(findings: Sequence[Finding], expected: str) -> int:
    """Print every finding, and fail for those that an upgrade ends."""

    fixed = [item.sentence() for item in findings if item.fix is not None]
    unfixed = [item.sentence() for item in findings if item.fix is None]
    for sentence in unfixed:
        print(f"WARNING: {sentence}")
    if fixed:
        print(
            _diagnostic("vulnerable dependency", f"advisories={fixed}", expected),
            file=sys.stderr,
        )
    summary = os.environ.get("GITHUB_STEP_SUMMARY")
    if summary and findings:
        with open(summary, "a", encoding="utf-8") as handle:
            for title, sentences in (
                ("Upgrade needed", fixed),
                ("Warning: advisories without a released fix", unfixed),
            ):
                if sentences:
                    handle.write(f"### {title}\n\n")
                    handle.writelines(f"- {sentence}\n" for sentence in sentences)
                    handle.write("\n")
    return 1 if fixed else 0


def _arguments(report: Path) -> tuple[str, ...]:
    return (
        "--skip-editable",
        "--progress-spinner",
        "off",
        "--format",
        "json",
        "--output",
        str(report),
    )


def audit(
    pip_audit: Sequence[str],
    *,
    index: PackageIndex,
    scratch: Path,
    sleep: Callable[[float], None],
    backoff: Sequence[float] = BACKOFF_SECONDS,
) -> int:
    """Run pip-audit until it reaches a verdict, and judge that verdict."""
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
            return _judge_python(report, completed.stderr.strip(), index)
        stderr_lines = completed.stderr.strip().splitlines()
        failures.append(
            stderr_lines[-1] if stderr_lines else f"returncode={completed.returncode}"
        )
        if attempt < len(backoff):
            sleep(backoff[attempt])
    return _unavailable(
        "vulnerability service unavailable",
        f"attempts={attempts} last_errors={failures!r}",
        "re-run the audit once the service answers; the tree was not audited "
        "and nothing in it was judged",
    )


def _judge_python(report: Path, stderr: str, index: PackageIndex) -> int:
    verdict = _PipAuditReport.model_validate_json(report.read_bytes())
    try:
        findings = [
            Finding(
                ecosystem="Python",
                package=dependency.name,
                installed=dependency.version,
                advisory=advisory.id,
                fix=index.python_fix(dependency.name, dependency.version, advisory),
                use=_python_use(dependency.name),
                announced=advisory.fix_versions,
            )
            for dependency in verdict.dependencies
            for advisory in dependency.vulns
        ]
    except IndexUnavailable as error:
        return _unavailable(
            "package index unavailable",
            str(error),
            "re-run the audit once PyPI answers; whether a fix is released is "
            "not known",
        )
    if not findings:
        print(
            _diagnostic(
                "pip-audit failed", f"stderr={stderr!r}", "a verdict from pip-audit"
            ),
            file=sys.stderr,
        )
        return 1
    return _judge(findings, "upgrade the dependency to the named release")


def npm_audit_command() -> tuple[str, ...] | None:
    mise = shutil.which("mise")
    if mise is None:
        return None
    return (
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
    )


def audit_npm(
    npm_audit: Sequence[str] | None,
    *,
    index: PackageIndex,
    sleep: Callable[[float], None],
    lock: Path = REPO_ROOT / "package-lock.json",
) -> int:
    """Judge the committed npm graph without excluding build dependencies."""
    if npm_audit is None:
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
            tuple(npm_audit),
            cwd=REPO_ROOT,
            check=False,
            capture_output=True,
            text=True,
            encoding="utf-8",
        )
        try:
            report = _NpmAuditReport.model_validate_json(completed.stdout)
        except ValidationError:
            failures.append(
                completed.stderr.strip()
                or completed.stdout.strip()
                or f"returncode={completed.returncode}"
            )
            if attempt < len(BACKOFF_SECONDS):
                sleep(BACKOFF_SECONDS[attempt])
            continue
        return _judge_npm(
            report, completed.returncode, completed.stderr.strip(), index, lock
        )
    return _unavailable(
        "npm vulnerability service unavailable",
        f"attempts={len(failures)} last_errors={failures!r}",
        "re-run the audit once the registry answers; the npm tree was not audited",
    )


def _judge_npm(
    report: _NpmAuditReport,
    returncode: int,
    stderr: str,
    index: PackageIndex,
    lock: Path,
) -> int:
    blocking = (NpmSeverity.HIGH, NpmSeverity.CRITICAL)
    if returncode == 0 and not any(
        item.severity in blocking for item in report.vulnerabilities.values()
    ):
        print("npm dependency audit passed: no high or critical vulnerabilities")
        return 0
    locked = _NpmLock.model_validate_json(lock.read_bytes()).packages
    findings: list[Finding] = []
    try:
        for vulnerability in report.vulnerabilities.values():
            for advisory in vulnerability.via:
                if isinstance(advisory, str) or advisory.severity not in blocking:
                    continue
                affected = _npm_range(advisory.range)
                for node in vulnerability.nodes:
                    package = locked[node]
                    if not affected(_npm_version(package.version.partition("-")[0])):
                        continue
                    findings.append(
                        Finding(
                            ecosystem="npm",
                            package=advisory.name,
                            installed=package.version,
                            advisory=advisory.url,
                            fix=index.npm_fix(package.version, advisory),
                            use=_npm_use(advisory.name, development=package.dev),
                        )
                    )
    except IndexUnavailable as error:
        return _unavailable(
            "package index unavailable",
            str(error),
            "re-run the audit once the npm registry answers; whether a fix is "
            "released is not known",
        )
    if not findings:
        print(
            _diagnostic(
                "npm audit failed",
                f"vulnerabilities={sorted(report.vulnerabilities)} "
                f"returncode={returncode} stderr={stderr!r}",
                "an npm verdict that names its advisories; run mise exec -- npm audit",
            ),
            file=sys.stderr,
        )
        return 1
    return _judge(
        list(dict.fromkeys(findings)),
        "upgrade the dependency ranges and regenerate the root npm lock",
    )


def main() -> int:
    with (
        tempfile.TemporaryDirectory(prefix="perdura-pip-audit-") as scratch,
        httpx.Client(timeout=30.0, follow_redirects=True) as client,
    ):
        index = PackageIndex(client, sleep=time.sleep)
        python_status = audit(
            (sys.executable, "-m", "pip_audit"),
            index=index,
            scratch=Path(scratch),
            sleep=time.sleep,
        )
        npm_status = audit_npm(npm_audit_command(), index=index, sleep=time.sleep)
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
