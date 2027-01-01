"""The commits at which a member phase passed, so a follow-up reruns less.

Records live under the Git common directory keyed by commit. They are local
selection inputs, never committed: a missing or mismatched record means the
whole contribution is owed.
"""

from __future__ import annotations

import hashlib
import platform
import subprocess
import tempfile
from pathlib import Path

from pydantic import BaseModel, ConfigDict

PASS_SCHEMA = 1
# Inputs that decide how a test behaves beyond the source it executes; a record
# from a different identity says nothing about this tree.
_IDENTITY_INPUTS = (
    "conftest.py",
    "pyproject.toml",
    "uv.lock",
    "tools/perdura_development/config/test-gates.toml",
)


class PassRecord(BaseModel):
    model_config = ConfigDict(frozen=True, extra="forbid")

    schema_version: int
    shard: str
    commit: str
    tree: str
    base: str
    identity: str


def _git(repository: Path, *arguments: str) -> str:
    return subprocess.run(  # noqa: S603 -- fixed Git argv, no shell
        ("git", "-C", str(repository), *arguments),
        check=True,
        capture_output=True,
        text=True,
    ).stdout


def _records(repository: Path, shard: str) -> Path:
    common = _git(
        repository, "rev-parse", "--path-format=absolute", "--git-common-dir"
    ).strip()
    return Path(common) / "perdura" / "test-passes" / shard


def _identity(repository: Path, commit: str) -> str:
    """Digest of the committed inputs and interpreter a test outcome depends on."""
    digest = hashlib.sha256(
        f"{PASS_SCHEMA}:{platform.python_version()}:{platform.machine()}".encode()
    )
    for path in _IDENTITY_INPUTS:
        try:
            content = _git(repository, "show", f"{commit}:{path}").encode()
        except subprocess.CalledProcessError:
            content = b""
        digest.update(path.encode() + b"\0" + content + b"\0")
    return digest.hexdigest()


def record_pass(repository: Path, shard: str, base: str) -> None:
    """Record that `shard` passed for the clean committed tree at HEAD."""
    if _git(repository, "status", "--porcelain", "--untracked-files=normal").strip():
        return
    commit = _git(repository, "rev-parse", "HEAD").strip()
    record = PassRecord(
        schema_version=PASS_SCHEMA,
        shard=shard,
        commit=commit,
        tree=_git(repository, "rev-parse", f"{commit}^{{tree}}").strip(),
        base=base,
        identity=_identity(repository, commit),
    )
    target = _records(repository, shard) / f"{commit}.json"
    target.parent.mkdir(parents=True, exist_ok=True)
    with tempfile.NamedTemporaryFile(dir=target.parent, delete=False) as staging:
        staging.write(record.model_dump_json().encode())
    Path(staging.name).replace(target)


def nearest_pass(repository: Path, shard: str, base: str) -> str | None:
    """The nearest first-parent commit after `base` this shard passed at."""
    head = _git(repository, "rev-parse", "HEAD").strip()
    identity = _identity(repository, head)
    records = _records(repository, shard)
    if not records.is_dir():
        return None
    for commit in _git(
        repository, "rev-list", "--first-parent", f"{base}..{head}"
    ).split():
        path = records / f"{commit}.json"
        if not path.is_file():
            continue
        try:
            record = PassRecord.model_validate_json(path.read_bytes())
        except (OSError, ValueError):
            return None
        tree = _git(repository, "rev-parse", f"{commit}^{{tree}}").strip()
        if (
            record.commit != commit
            or record.tree != tree
            or record.base != base
            or record.identity != identity
        ):
            return None
        return commit
    return None


def paths_since(repository: Path, commit: str) -> frozenset[str]:
    return frozenset(
        _git(repository, "diff", "--name-only", "--no-renames", commit, "HEAD").split(
            "\n"
        )
    ) - {""}
