"""Shared verification of explicit batch admission ancestry."""

from __future__ import annotations

import re
from pathlib import Path
from typing import Protocol

_SHA = re.compile(r"^[0-9a-f]{40}$")
_MEMBER = re.compile(
    r"^branch=(?P<branch>\S+) original=(?P<original>[0-9a-f]{40}) "
    r"patch-id=(?P<patch_id>\S+) summary=(?P<summary>.+)$"
)


class GitReader(Protocol):
    def __call__(self, repository: Path, /, *arguments: str) -> str: ...


class MemberPatchReader(Protocol):
    def __call__(self, repository: Path, branch: str, original: str) -> str: ...


def parse_batch_member(value: str, *, commit: str) -> dict[str, str]:
    match = _MEMBER.fullmatch(value)
    if match is None:
        raise ValueError(
            f"malformed Batch-Member record: commit={commit} value={value!r}"
        )
    patch_id = match.group("patch_id")
    if _SHA.fullmatch(patch_id) is None:
        raise ValueError(f"invalid stable patch-id: commit={commit} value={patch_id!r}")
    return {
        "branch": match.group("branch"),
        "original": match.group("original"),
        "integrated": commit,
        "patch_id": patch_id,
        "summary": match.group("summary"),
    }


def batch_member_history(
    repository: Path,
    base: str,
    tip: str,
    *,
    git: GitReader,
    member_patch: MemberPatchReader,
) -> tuple[dict[str, str], ...]:
    if _SHA.fullmatch(base) is None or _SHA.fullmatch(tip) is None:
        raise ValueError("Batch provenance requires exact base and tip commits")
    commits = git(
        repository, "rev-list", "--first-parent", "--reverse", f"{base}..{tip}"
    )
    records: list[dict[str, str]] = []
    seen: set[str] = set()
    for commit in commits.splitlines():
        parents = git(repository, "rev-list", "--parents", "-n", "1", commit).split()
        values = git(
            repository,
            "log",
            "-1",
            "--format=%(trailers:key=Batch-Member,valueonly)",
            commit,
        ).splitlines()
        if not values:
            if len(parents) > 2:
                raise ValueError(f"batch merge has no Batch-Member record: {commit}")
            continue
        if len(values) != 1:
            raise ValueError(f"commit has multiple Batch-Member records: {commit}")
        record = parse_batch_member(values[0], commit=commit)
        if record["original"] in seen:
            raise ValueError(f"member is recorded more than once: {record['original']}")
        if len(parents) != 3 or parents[2] != record["original"]:
            raise ValueError(
                f"Batch-Member commit is not a merge of its recorded original: {commit}"
            )
        if (
            member_patch(repository, record["branch"], record["original"])
            != record["patch_id"]
        ):
            raise ValueError(
                f"recorded patch-id disagrees with the member's change: {commit}"
            )
        seen.add(record["original"])
        records.append(record)
    return tuple(records)
