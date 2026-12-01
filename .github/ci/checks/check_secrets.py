#!/usr/bin/env python3
"""Fail on a tracked secret the baseline does not record, and write nothing.

The detect-secrets commit hook is a bookkeeper: when a recorded secret moves to
another line it rewrites `.secrets.baseline` and exits non-zero so the author
stages the refreshed file. That is the right behavior at commit time and the
wrong one for the final gate. Merging members moves lines without any commit
hook having run, so the hook failed every batch until someone committed a
refresh, and it rewrote the frozen tree the gate was judging.

This check asks only the security question. It loads the baseline the way the
hook does -- the baseline's own plugins and filters, including its excluded-file
patterns -- scans every tracked file, and subtracts what the baseline records.
detect-secrets matches a recorded secret by file, type and hash, never by line,
so a moved secret is still recorded; a secret that no longer occurs is simply
absent from the scan. What remains is a secret nobody recorded, and each one is
named. Source identity slots in Signetum records may hold verified Git object
identities; those are public provenance, not secrets. Only matching hexadecimal
findings in those slots are removed after checking the actual Git object type.
Free text, unknown identities and every other detector remain unchanged.

The scan is local only. detect-secrets can verify a candidate by sending it to
its provider (the IBM Cloud IAM detector posts it to iam.cloud.ibm.com) and
drop it when the provider rejects it; that made the verdict depend on a network
request and sent repository strings out. The baseline therefore records no
verification filter, every detect-secrets command line passes --no-verify, and
this check refuses a baseline that re-enables verification. A candidate that
is not a secret is recorded in the baseline instead.

Usage:
    check_secrets.py [--repository <path>]

The repository defaults to the one containing this file; the member and final
gates both run it on the whole tree. Exit status is 0 when nothing unrecorded is found, 1 when something is, and 2
when the baseline cannot be read or enables network verification.
"""

from __future__ import annotations

import argparse
import json
import os
import re
import subprocess
import sys
import tomllib
from pathlib import Path
from typing import TYPE_CHECKING

if TYPE_CHECKING:
    from typing import Annotated

    from tools.perdura_development.scripts.validation.local_launch_contract import (
        LaunchEffect,
        local_launch_effect,
    )

from detect_secrets.core import baseline
from detect_secrets.core.potential_secret import PotentialSecret
from detect_secrets.core.secrets_collection import SecretsCollection
from detect_secrets.exceptions import UnableToReadBaselineError
from detect_secrets.settings import get_settings

REPOSITORY_ROOT = Path(__file__).resolve().parents[3]
BASELINE = ".secrets.baseline"
VERIFICATION_FILTER = (
    "detect_secrets.filters.common.is_ignored_due_to_verification_policies"
)


class NetworkVerificationEnabledError(Exception):
    """The baseline would make the scan send candidates to their providers."""


def _diagnostic(cause: str, context: str, expected: str) -> str:
    return f"location=check_secrets cause={cause} context={context} expected={expected}"


def _tracked_files(
    repository: Path,
) -> Annotated[
    tuple[str, ...],
    local_launch_effect(
        LaunchEffect.DATA_ONLY,
        reason="The fixed git ls-files command reads source names for the offline secret scan and starts no dependency operation.",
    ),
]:
    completed = subprocess.run(
        ["git", "-C", str(repository), "ls-files", "-z"],
        check=True,
        capture_output=True,
        text=True,
        encoding="utf-8",
    )
    return tuple(name for name in completed.stdout.split("\0") if name)


def _source_identity_candidates(path: Path) -> tuple[tuple[str, str], ...]:
    """Only source identity slots are eligible; free text is always scanned."""
    if len(path.parts) != 3 or path.parts[0] != "changes":
        return ()
    candidates: list[tuple[str, str]] = []
    try:
        if path.name == "change.toml":
            payload = tomllib.loads(path.read_text(encoding="utf-8"))
            value = payload["change"]["contract"]["approved_base"]
            if isinstance(value, str):
                candidates.append((value, "commit"))
        elif path.name == "events.jsonl":
            for line in path.read_text(encoding="utf-8").splitlines():
                event = json.loads(line)
                proof = event.get("approval") if isinstance(event, dict) else None
                if isinstance(proof, dict):
                    for key, kind in (("commit", "commit"), ("blob", "blob")):
                        value = proof.get(key)
                        if isinstance(value, str):
                            candidates.append((value, kind))
    except (KeyError, TypeError, ValueError):
        return ()
    return tuple(candidates)


def _is_known_source_identity(repository: Path, candidate: str, kind: str) -> bool:
    if re.fullmatch(r"[0-9a-f]{40}|[0-9a-f]{64}", candidate) is None:
        return False
    result = subprocess.run(
        ["git", "-C", str(repository), "cat-file", "-t", candidate],
        check=False,
        capture_output=True,
        text=True,
    )
    return result.returncode == 0 and result.stdout.strip() == kind


def unrecorded_secrets(
    repository: Path, files: tuple[str, ...] | None = None
) -> SecretsCollection:
    """Scan tracked files with the baseline's settings, minus the baseline.

    ``files`` narrows the scan to those tracked files, as a member judges only
    what it changed; the baseline still subtracts by file, type and hash.

    detect-secrets resolves file names and its excluded-file patterns relative
    to the working directory, exactly as the hook sees them when pre-commit
    runs it from the repository root, so the scan runs from there too.
    """
    os.chdir(repository)
    recorded = baseline.load(baseline.load_from_file(BASELINE), filename=BASELINE)
    if VERIFICATION_FILTER in get_settings().filters:
        raise NetworkVerificationEnabledError(VERIFICATION_FILTER)
    scanned = SecretsCollection()
    tracked = _tracked_files(repository)
    if files is not None:
        wanted = frozenset(files)
        tracked = tuple(name for name in tracked if name in wanted)
    if tracked:
        scanned.scan_files(*tracked)
    verified = SecretsCollection()
    for filename in tracked:
        for candidate, kind in sorted(set(_source_identity_candidates(Path(filename)))):
            if _is_known_source_identity(repository, candidate, kind):
                verified[filename].add(
                    PotentialSecret("Hex High Entropy String", filename, candidate)
                )
    return scanned - recorded - verified


def main(argv: list[str]) -> int:
    parser = argparse.ArgumentParser(
        description="Fail on a tracked secret the baseline does not record."
    )
    parser.add_argument("--repository", type=Path, default=REPOSITORY_ROOT)
    parser.add_argument(
        "--files",
        nargs="*",
        default=None,
        help="scan only these repository-relative tracked files",
    )
    arguments = parser.parse_args(argv)
    repository = arguments.repository.resolve()
    try:
        unrecorded = unrecorded_secrets(
            repository, None if arguments.files is None else tuple(arguments.files)
        )
    except UnableToReadBaselineError as error:
        print(
            _diagnostic(
                "baseline cannot be read",
                f"path={repository / BASELINE} error={error!r}",
                "a readable detect-secrets baseline",
            ),
            file=sys.stderr,
        )
        return 2
    except NetworkVerificationEnabledError as error:
        print(
            _diagnostic(
                "baseline enables network verification",
                f"path={repository / BASELINE} filter={error}",
                "a baseline without the verification filter, regenerated with "
                f"'detect-secrets scan --baseline {BASELINE} --no-verify'",
            ),
            file=sys.stderr,
        )
        return 2
    findings = sorted(
        (secret.filename, secret.line_number, secret.type)
        for _filename, secret in unrecorded
    )
    for filename, line_number, secret_type in findings:
        print(
            _diagnostic(
                "secret not recorded in the baseline",
                f"{filename}:{line_number} type={secret_type!r}",
                "remove it, mark a false positive with an inline "
                "'pragma: allowlist secret' comment, or record it with "
                f"'detect-secrets scan --baseline {BASELINE} --no-verify'",
            ),
            file=sys.stderr,
        )
    if findings:
        return 1
    print("Secret check passed: every tracked secret is recorded in the baseline")
    return 0


if __name__ == "__main__":
    raise SystemExit(main(sys.argv[1:]))
