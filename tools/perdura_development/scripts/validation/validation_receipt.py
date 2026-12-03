"""Create and verify validation receipts bound to an exact repository state.

The member gate is rewritten so a member is judged only for the paths and
findings it owns. Every receipt this module publishes carries a nested
`evidence` document -- one conformant `reposeal.validation-evidence@3`
document, modelled by the `Common*` classes below -- and a
`delivery_drift_behind` count beside the fields already here.

This module previously carried a reader-side tolerance stub
(`NextSchemaEvidence`) so the copy of this file delivered on `product` could
admit a receipt from this widened writer before the writer itself landed.
That tolerance has retired: there is one current schema again, `evidence` is
a required field, and every field this module's writer produces publishes
unexcluded.
"""

from __future__ import annotations

import json
import os
import platform
import posixpath
import re
import shlex
import subprocess
import sys
import tomllib
from collections.abc import Iterable, Sequence
from datetime import UTC, datetime
from enum import Enum
from hashlib import sha256
from http.client import HTTPSConnection
from io import BytesIO
from pathlib import Path, PurePosixPath
from typing import Annotated, Literal, NoReturn
from urllib.parse import quote

import typer
import yaml

if __package__:
    from .batch_provenance import batch_member_history
    from .git_command import (
        GitCommandError,
        changed_paths,
        git_output_bytes,
        run_git,
    )
    from .repository_inventory import RepositoryInventoryError, repository_inventory
    from .repository_manifest import DELIVERY_BRANCH
    from .repository_modules import repository_module
else:
    from batch_provenance import batch_member_history
    from git_command import GitCommandError, changed_paths, git_output_bytes, run_git
    from repository_inventory import RepositoryInventoryError, repository_inventory
    from repository_manifest import DELIVERY_BRANCH
    from repository_modules import repository_module
from pydantic import (
    BaseModel,
    ConfigDict,
    Field,
    JsonValue,
    ValidationError,
    model_validator,
)

REPO_ROOT = Path(__file__).resolve().parents[4]
LOCKFILE = REPO_ROOT / "uv.lock"
# The gate manifest, as a repository-relative path.
MANIFEST_PATH = "tools/perdura_development/config/test-gates.toml"

# The common validation-evidence protocol this repository publishes.
#
# The identifier is the protocol's, not its publisher's: upstream renamed the
# project after v3 was cut and the identifier did not move with it, so renaming
# it here would be Perdura inventing a protocol nobody else speaks.
#
# Receipts declare this protocol and the digest of its vendored schema,
# tools/perdura_development/schemas/reposeal/validation-evidence-v3.schema.json.
EVIDENCE_PROTOCOL = "reposeal.validation-evidence@3"
EVIDENCE_SCHEMA_VERSION = 3
EVIDENCE_SCHEMA_DIGEST = (
    "sha256:0c3d852d5f2a21856cfde4f31088f4a8527f98cf63d53614d073966187e5be12"
)
_DIGEST_PATTERN = r"^sha256:[0-9a-f]{64}$"
_GIT_IDENTITY_PATTERN = r"^[0-9a-f]{40,64}$"


def member_contribution_paths(
    repository: Path,
    delivery_ref: str,
    *,
    head: str = "HEAD",
    added_only: bool = False,
) -> tuple[str, ...]:
    """The paths a member itself changed: its one member path set.

    Every path is judged against the delivery branch and each verified batch
    tip the member synchronized with, so a path a `workspace-sync` merge
    carried in unchanged from either source is not this member's. Selection,
    the member receipt and the commit-shape checks all read this set.
    """
    # A member may import batch and delivery histories in either order. A path
    # carried unchanged by either source is not this member's contribution.
    changed: set[str] | None = None
    for source in _member_contribution_refs(repository, delivery_ref, head):
        try:
            paths = set(
                changed_paths(
                    repository,
                    f"{source}...{head}",
                    no_renames=True,
                    diff_filter="A" if added_only else None,
                    pathspec=(_decision_shape().DECISIONS_DIRECTORY,)
                    if added_only
                    else (),
                )
            )
        except GitCommandError as error:
            raise ValueError(
                f"cannot inspect member paths: stderr={error.stderr.strip()!r}"
            ) from error
        changed = paths if changed is None else changed & paths
    return tuple(sorted(changed or ()))


def _decision_shape():
    """`check_doc_links.py`, the one definition of a decision's name and shape.

    A proposal is authored unnumbered (`ADP-<slug>.md`) and only the delivery
    mint assigns a number, so a member is judged here against that one naming
    rule, `DECISION_FILENAME_RE`.
    """
    return repository_module(".github/ci/checks/check_doc_links.py")


def _deviation_ledger():
    """`deviation_ledger.py`, the one reader of the deviation ledger."""
    return repository_module("tools/perdura_development/scripts/deviation_ledger.py")


def _unpackaged_ledger_changes(repository: Path) -> tuple[str, ...]:
    """Failures for changes the ledger ties to this member but its tree lacks.

    A member carries the change package it implements; a member no ledger
    record names has no such tie and is unaffected.
    """
    ledger = _deviation_ledger()
    try:
        branch = ledger.checked_out_branch(repository)
        changes = ledger.changes_naming_member(repository, branch)
    except ledger.DeviationError as error:
        return (f"cannot read the deviation ledger: {error}",)
    return tuple(
        f"change package missing: the deviation ledger names {branch} for change "
        f"{change_id}, but changes/{change_id}/specs/ is absent from this member; "
        "implement a change on the branch that holds its package"
        for change_id in changes
        if not (repository / "changes" / change_id / "specs").is_dir()
    )


def _added_numbered_decision_paths(
    repository: Path, delivery_ref: str
) -> tuple[str, ...]:
    """Decision files this member added whose name already carries a number.

    Scoped to `docs/decisions` and to files git reports as newly added
    (`--diff-filter=A`, `--no-renames` so a hand-renamed bypass -- `git mv` an
    existing proposal straight to a numbered name -- still counts as an
    addition rather than hiding behind rename detection). A file already
    present on the delivery branch is never reported here even if this member
    edits it, so correcting a stale sentence in an existing decision, or
    writing a reciprocal `Superseded by:` line, is unaffected.

    Delivery and verified imported batch histories exclude decisions their
    admission authority already numbered, independently of the frozen base.
    """
    added: list[str] = []
    for path in member_contribution_paths(repository, delivery_ref, added_only=True):
        named = _decision_shape().DECISION_FILENAME_RE.fullmatch(Path(path).name)
        if named is not None and named.group("number") is not None:
            added.append(path)
    return tuple(added)


def _carried_packages(repository: Path, delivery_ref: str) -> tuple[str, ...]:
    """Change packages this member adds or modifies, or its ledger names."""
    carried = {
        PurePosixPath(path).parts[1]
        for path in member_contribution_paths(repository, delivery_ref)
        if len(PurePosixPath(path).parts) > 2
        and PurePosixPath(path).parts[0] == "changes"
    }
    ledger = _deviation_ledger()
    try:
        branch = ledger.checked_out_branch(repository)
        named = ledger.changes_naming_member(repository, branch)
    except ledger.DeviationError:
        # `_unpackaged_ledger_changes` reports an unreadable ledger.
        named = ()
    # A named package this member lacks is reported as missing, not judged here.
    carried.update(
        change_id
        for change_id in named
        if (repository / "changes" / change_id / "specs").is_dir()
    )
    return tuple(sorted(carried))


def _approved_at(repository: Path, commit: str, change_ids: tuple[str, ...]) -> bool:
    ledger = _deviation_ledger()
    for change_id in change_ids:
        try:
            ledger.approval_view(repository, change_id, commit=commit)
        except ledger.DeviationError:
            return False
    return True


def _plan_stage_errors(
    repository: Path, base_commit: str, delivery_ref: str
) -> tuple[str, ...]:
    """Judge a member's stage by its own commits and its packages' approval.

    A member with no own non-merge commit on its first-parent line has nothing
    to deliver. A member whose carried package is not approved at HEAD, or with
    no own commit after the commit at which every carried package became
    approved, is still proposing work.
    """
    line = tuple(
        _git_output(
            repository,
            "rev-list",
            "--first-parent",
            "--reverse",
            f"{base_commit}..HEAD",
        ).split()
    )
    merges = frozenset(
        _git_output(
            repository,
            "rev-list",
            "--first-parent",
            "--merges",
            f"{base_commit}..HEAD",
        ).split()
    )
    own = tuple(commit for commit in line if commit not in merges)
    if not own:
        return (
            "nothing to deliver: no own commit follows the workspace base "
            f"{base_commit}",
        )
    carried = _carried_packages(repository, delivery_ref)
    if not carried:
        return ()
    if not _approved_at(repository, "HEAD", carried):
        return (
            "plan stage: a carried change package is not approved and "
            f"implementation-authorized at HEAD; packages={list(carried)}",
        )
    candidates = (base_commit, *line)
    approval_point = next(
        index
        for index, commit in enumerate(candidates)
        if _approved_at(repository, commit, carried)
    )
    if any(commit in own for commit in candidates[approval_point + 1 :]):
        return ()
    return (
        "plan stage: no own commit follows the approval of the carried change "
        f"packages; packages={list(carried)} approved_at={candidates[approval_point]}",
    )


_BATCH_SYNC = re.compile(
    r"^branch=(?P<branch>batch/(?P<base>[0-9a-f]{40})) tip=(?P<tip>[0-9a-f]{40})$"
)


def member_patch_id(repository: Path, branch: str, original: str) -> str:
    source = foreign_member_source(repository, original)
    owner = repository if source is None else source.authority()
    record = read_workspace_record(workspace_record_path(branch, owner))
    return stable_patch_id(record.base_commit, original, repository)


def _is_ancestor(repository: Path, ancestor: str, descendant: str) -> bool:
    completed = run_git(repository, "merge-base", "--is-ancestor", ancestor, descendant)
    return completed.returncode == 0


class BatchSync(BaseModel):
    """One verified `Batch-Sync` merge: the batch branch and its exact tip."""

    model_config = ConfigDict(frozen=True, extra="forbid", strict=True)

    batch_branch: str
    tip: str


def verified_batch_syncs(
    repository: Path, base_commit: str, head: str = "HEAD"
) -> tuple[BatchSync, ...]:
    """Every `Batch-Sync` merge on the first-parent line `base_commit..head`.

    Each must name its exact second parent, a tip its declared batch branch
    holds, and a batch history that verifies. Whether that batch admitted this
    member is not asked: synchronizing never admits. This verification supplies
    contribution accounting, not a member eligibility exception.
    """
    merges = _git_output(
        repository, "rev-list", "--first-parent", "--merges", f"{base_commit}..{head}"
    )
    syncs: list[BatchSync] = []
    for merge in merges.splitlines():
        stated = _git_output(
            repository,
            "log",
            "-1",
            "--format=%(trailers:key=Batch-Sync,valueonly)",
            merge,
        )
        if not stated:
            continue
        match = _BATCH_SYNC.fullmatch(stated)
        if match is None:
            raise ValueError(f"invalid Batch-Sync provenance: merge={merge}")
        source = match.group("tip")
        parents = _git_output(
            repository, "rev-list", "--parents", "-n", "1", merge
        ).split()
        if len(parents) != 3 or parents[2] != source:
            raise ValueError(
                f"Batch-Sync does not name its exact second parent: merge={merge}"
            )
        if not _is_ancestor(repository, source, "refs/heads/" + match.group("branch")):
            raise ValueError(
                f"Batch-Sync source is not in its declared batch: merge={merge}"
            )
        if not _is_ancestor(repository, match.group("base"), source):
            raise ValueError(f"Batch-Sync base is not its ancestor: merge={merge}")
        batch_member_history(
            repository,
            match.group("base"),
            source,
            git=_git_output,
            member_patch=member_patch_id,
        )
        syncs.append(BatchSync(batch_branch=match.group("branch"), tip=source))
    return tuple(syncs)


def _member_contribution_refs(
    repository: Path, delivery_ref: str, head: str = "HEAD"
) -> tuple[str, ...]:
    try:
        syncs = verified_batch_syncs(repository, delivery_ref, head)
    except ValueError:
        # An unverified source cannot exclude paths from the contribution.
        return (delivery_ref,)
    return (delivery_ref, *(sync.tip for sync in syncs))


def delivery_drift_behind(repository: Path) -> int | None:
    """Count commits the delivery branch carries which this member does not.

    Measured against the delivery branch tip, never against the member's own
    base: a base is an ancestor of the member by construction, so a count taken
    against it is always zero and says nothing about how current the tree is.
    Returns None where the delivery branch is unavailable, which is an ordinary
    state for a repository fixture without a remote.
    """
    completed = run_git(repository, "rev-list", "--count", f"HEAD..{DELIVERY_BRANCH}")
    if completed.returncode != 0:
        return None
    try:
        return int(completed.stdout.strip())
    except ValueError:
        return None


def member_commit_shape_errors(
    repository: Path, base_commit: str, delivery_ref: str
) -> tuple[str, ...]:
    """Judge cleanliness, recorded-base ancestry and package readiness.

    Contribution accounting uses `delivery_ref`; ancestry uses only this
    member's immutable recorded base, regardless of later delivery progress.
    """
    checks: list[tuple[tuple[str, ...], str]] = [
        (("status", "--porcelain"), "worktree is dirty"),
    ]
    errors: list[str] = []
    for arguments, cause in checks:
        completed = run_git(repository, *arguments)
        if completed.returncode != 0:
            errors.append(
                f"cannot inspect member commit shape: command={' '.join(arguments)}, "
                f"stderr={completed.stderr.strip()!r}"
            )
            continue
        if completed.stdout.strip():
            errors.append(cause)

    ancestry = run_git(repository, "merge-base", "--is-ancestor", base_commit, "HEAD")
    if ancestry.returncode == 1:
        errors.append(f"member does not descend from its recorded base: {base_commit}")
    elif ancestry.returncode != 0:
        errors.append(
            f"cannot inspect recorded-base ancestry: stderr={ancestry.stderr.strip()!r}"
        )

    try:
        errors.extend(_plan_stage_errors(repository, base_commit, delivery_ref))
    except ValueError as error:
        errors.append(str(error))

    # A member never adds a numbered decision file (docs/decisions/README.md):
    # numbers are minted at integration, outside the member worktree this
    # function judges. So any member that has added one did so by hand.
    try:
        for path in _added_numbered_decision_paths(repository, delivery_ref):
            errors.append(
                "adds a pre-numbered decision file: "
                f"{path} -- a member names an unnumbered "
                "'docs/decisions/ADP-<slug>.md'; final mints the number when "
                "it freezes the batch (docs/decisions/README.md)"
            )
    except ValueError as error:
        errors.append(str(error))

    errors.extend(_unpackaged_ledger_changes(repository))
    ledger = _deviation_ledger()
    try:
        errors.extend(ledger.retirement_errors(repository, base_commit))
    except (ledger.DeviationError, OSError, UnicodeError) as error:
        errors.append(f"cannot reconcile deleted resolution targets: {error}")
    return tuple(errors)


class ReceiptGate(str, Enum):
    TARGETED = "targeted"
    CHANGED = "changed"
    FINAL = "final"
    STATIC = "static"
    MEMBER = "member"


class FinalReceiptShard(str, Enum):
    UNIT = "unit"
    INTEGRATION = "integration"
    COMPATIBILITY = "compatibility"


# Bounds of one recovered node's first-failure record. With the solo-retry
# ceiling of thirty nodes they keep the record near 30 KB.
FIRST_FAILURE_EXCEPTION_TYPE_LIMIT = 128
FIRST_FAILURE_LOCATION_LIMIT = 256
FIRST_FAILURE_MESSAGE_LIMIT = 512


def bounded_text(text: str, limit: int) -> str:
    """Return `text` cut to at most `limit` characters, marked when cut."""
    if len(text) <= limit:
        return text
    cut = len(text)
    # The marker's own width depends on how much it reports cut; settle it.
    while True:
        marker = f"...[{cut} characters cut]"
        kept = limit - len(marker)
        if len(text) - kept == cut:
            return text[:kept] + marker
        cut = len(text) - kept


class FailurePhase(str, Enum):
    SETUP = "setup"
    CALL = "call"
    TEARDOWN = "teardown"


class FailureKind(str, Enum):
    """What a first failure was, read from its report record.

    `assertion` is a failed assert, `timeout` a deadline type, `crash` a worker
    that died running the node, and `error` any other exception.
    """

    ASSERTION = "assertion"
    TIMEOUT = "timeout"
    CRASH = "crash"
    ERROR = "error"


class FirstFailure(BaseModel):
    """Why a node the solo retry recovered failed in the parallel run."""

    model_config = ConfigDict(frozen=True, extra="forbid")

    node_id: str = Field(min_length=1)
    shard: FinalReceiptShard
    phase: FailurePhase
    kind: FailureKind
    exception_type: str = Field(
        min_length=1, max_length=FIRST_FAILURE_EXCEPTION_TYPE_LIMIT
    )
    message: str = Field(max_length=FIRST_FAILURE_MESSAGE_LIMIT)
    location: str = Field(min_length=1, max_length=FIRST_FAILURE_LOCATION_LIMIT)
    duration_seconds: float = Field(ge=0)


def _validated_commit_sha(revision: str) -> str:
    if re.fullmatch(r"[0-9a-f]{40}", revision) is None:
        raise ValueError(
            "expected exactly 40 lowercase hexadecimal commit characters; "
            f"revision={revision!r}"
        )
    return revision


class ToolchainIdentity(BaseModel):
    model_config = ConfigDict(frozen=True, extra="forbid")

    python: str
    uv: str
    system: str
    machine: str


class UnitSelectionMode(str, Enum):
    FULL = "full"
    DEPENDENCE = "dependence"


class MemberEvidence(BaseModel):
    model_config = ConfigDict(frozen=True, extra="forbid")

    commit: str
    base_commit: str
    changed_paths_sha256: str
    executed_changed_targets: tuple[str, ...]
    executed_modified_tests: tuple[str, ...]
    unit_shard_complete: bool
    executed_unit_tests: tuple[str, ...] = ()
    unit_selection_fallbacks: tuple[str, ...] = ()
    unit_selection: UnitSelectionMode = UnitSelectionMode.FULL
    frontend_required: bool
    frontend_complete: bool
    desktop_required: bool
    desktop_complete: bool
    requires_final: bool
    stable_patch_id: str

    @model_validator(mode="after")
    def _require_complete_member_evidence(self) -> MemberEvidence:
        _validated_commit_sha(self.commit)
        _validated_commit_sha(self.base_commit)
        if re.fullmatch(r"[0-9a-f]{64}", self.changed_paths_sha256) is None:
            raise ValueError(
                "MemberEvidence.changed_paths_sha256: expected exactly 64 "
                "lowercase hexadecimal characters"
            )
        _validated_commit_sha(self.stable_patch_id)
        if (
            self.unit_selection is UnitSelectionMode.FULL
            or self.unit_selection_fallbacks
        ) and not self.unit_shard_complete:
            raise ValueError(
                "MemberEvidence.unit_shard_complete: member evidence requires "
                "the complete unit shard"
            )
        if self.frontend_required and not self.frontend_complete:
            raise ValueError(
                "MemberEvidence.frontend_complete: selected frontend evidence "
                "must complete before publication"
            )
        if self.desktop_required and not self.desktop_complete:
            raise ValueError(
                "MemberEvidence.desktop_complete: selected desktop evidence "
                "must complete before publication"
            )
        if len(set(self.executed_unit_tests)) != len(self.executed_unit_tests):
            raise ValueError(
                "MemberEvidence.executed_unit_tests: duplicate targets are forbidden"
            )
        if len(set(self.executed_changed_targets)) != len(
            self.executed_changed_targets
        ):
            raise ValueError(
                "MemberEvidence.executed_changed_targets: duplicate targets are forbidden"
            )
        if len(set(self.executed_modified_tests)) != len(self.executed_modified_tests):
            raise ValueError(
                "MemberEvidence.executed_modified_tests: duplicate targets are forbidden"
            )
        return self


class CiObligations(BaseModel):
    """The manifest-owned hosted obligations outside the local partition."""

    model_config = ConfigDict(frozen=True, extra="forbid")
    required_jobs: tuple[str, ...] = Field(min_length=1)
    aggregate_job: str = Field(pattern=r"^[A-Za-z0-9_-]+$")

    @model_validator(mode="after")
    def _distinct_jobs(self) -> CiObligations:
        if (
            len(set(self.required_jobs)) != len(self.required_jobs)
            or any(
                re.fullmatch(r"[A-Za-z0-9_-]+", name) is None
                for name in self.required_jobs
            )
            or self.aggregate_job in self.required_jobs
        ):
            raise ValueError(
                "CI obligations require distinct bounded job IDs and a separate aggregator"
            )
        return self


class CiJobCompletion(BaseModel):
    model_config = ConfigDict(frozen=True, extra="forbid")
    job: str
    job_id: int = Field(gt=0)
    conclusion: Literal["success"]
    completed_execution_steps: tuple[str, ...] = Field(min_length=1)


class CiCompletionProof(BaseModel):
    """GitHub's observed job verdicts for one exact source and run attempt."""

    model_config = ConfigDict(frozen=True, extra="forbid")
    provider: Literal["github-actions"] = "github-actions"
    repository: str = Field(pattern=r"^[A-Za-z0-9_.-]+/[A-Za-z0-9_.-]+$")
    source_sha: str = Field(pattern=_GIT_IDENTITY_PATTERN)
    source_tree: str = Field(pattern=_GIT_IDENTITY_PATTERN)
    run_head_sha: str = Field(pattern=_GIT_IDENTITY_PATTERN)
    source_binding: Literal["direct", "pull-request-merge", "pull-request-event"]
    pull_request_number: int | None = Field(default=None, gt=0)
    merge_base_sha: str | None = Field(default=None, pattern=_GIT_IDENTITY_PATTERN)
    workflow: Literal[".github/workflows/ci.yml"] = ".github/workflows/ci.yml"
    run_id: int = Field(gt=0)
    run_attempt: int = Field(gt=0)
    observed_at: str
    jobs: tuple[CiJobCompletion, ...] = Field(min_length=1)

    @model_validator(mode="after")
    def _source_binding(self) -> CiCompletionProof:
        if len({job.job_id for job in self.jobs}) != len(self.jobs):
            raise ValueError(
                "CI completion proof cannot reuse one provider job ID for multiple obligations"
            )
        observed = datetime.fromisoformat(self.observed_at)
        if observed.tzinfo is None or observed.utcoffset() != UTC.utcoffset(observed):
            raise ValueError(
                "CI completion observation requires an ISO-8601 UTC timestamp"
            )
        if self.source_binding == "direct":
            if (
                self.source_sha != self.run_head_sha
                or self.pull_request_number is not None
                or self.merge_base_sha is not None
            ):
                raise ValueError("Direct CI completion must bind the provider run head")
        elif (
            self.source_sha == self.run_head_sha
            or self.pull_request_number is None
            or self.merge_base_sha is None
        ):
            raise ValueError(
                "PR merge completion requires its distinct candidate, PR number and base"
            )
        return self


class PerduraValidationScope(BaseModel):
    model_config = ConfigDict(frozen=True, extra="forbid")
    local_excluded_markers: tuple[str, ...]
    required_ci_jobs: tuple[str, ...]
    pending_ci_jobs: tuple[str, ...]
    ci_completion: CiCompletionProof | None = None

    @model_validator(mode="after")
    def _completed_or_pending(self) -> PerduraValidationScope:
        completed = (
            ()
            if self.ci_completion is None
            else tuple(job.job for job in self.ci_completion.jobs)
        )
        if (
            len(set(self.required_ci_jobs)) != len(self.required_ci_jobs)
            or len(set(self.pending_ci_jobs)) != len(self.pending_ci_jobs)
            or len(set(completed)) != len(completed)
            or set(completed) & set(self.pending_ci_jobs)
            or set((*completed, *self.pending_ci_jobs)) != set(self.required_ci_jobs)
        ):
            raise ValueError(
                "Every required CI job must have exactly one completed or pending outcome"
            )
        return self


def _manifest_ci_scope(content: bytes) -> tuple[tuple[str, ...], CiObligations | None]:
    manifest = tomllib.loads(content.decode())
    markers = tuple(manifest.get("dedicated_markers", ()))
    raw = manifest.get("ci_obligations")
    return markers, None if raw is None else CiObligations.model_validate(raw)


def _scope_for_tree(
    repository: Path, snapshot: ReceiptTree | None = None
) -> tuple[tuple[str, ...], CiObligations | None]:
    content = (
        (repository / MANIFEST_PATH).read_bytes()
        if snapshot is None
        else git_output_bytes(repository, "show", f"{snapshot.commit}:{MANIFEST_PATH}")
    )
    return _manifest_ci_scope(content)


class CommonArtifactIdentity(BaseModel):
    """One file the evidence binds by path and content digest."""

    model_config = ConfigDict(frozen=True, extra="forbid")

    path: str = Field(min_length=1)
    digest: str = Field(pattern=_DIGEST_PATTERN)


class CommonToolIdentity(BaseModel):
    model_config = ConfigDict(frozen=True, extra="forbid")

    name: str = Field(min_length=1)
    identity: str = Field(min_length=1)


class CommonEvidenceIdentity(BaseModel):
    model_config = ConfigDict(frozen=True, extra="forbid")

    commit: str = Field(pattern=_GIT_IDENTITY_PATTERN)
    tree: str = Field(pattern=_GIT_IDENTITY_PATTERN)
    base: str | None = Field(default=None, pattern=_GIT_IDENTITY_PATTERN)
    configuration: CommonArtifactIdentity
    profiles: tuple[str, ...]
    graph: str = Field(pattern=_DIGEST_PATTERN)
    lockfiles: tuple[CommonArtifactIdentity, ...]
    tools: tuple[CommonToolIdentity, ...]


class CommonValidationSelection(BaseModel):
    model_config = ConfigDict(frozen=True, extra="forbid")

    changed_paths_digest: str = Field(pattern=_DIGEST_PATTERN)
    rules: tuple[str, ...]
    profiles: tuple[str, ...]
    gates: tuple[str, ...]
    shards: tuple[str, ...]
    modified_tests: tuple[str, ...]
    external_obligations: tuple[str, ...]
    unexplained: tuple[str, ...]
    requires_final: bool
    reasons: tuple[str, ...]


class ShardEvidenceClass(str, Enum):
    """Whether a shard's result is a function of the tree alone.

    Declared because the protocol requires every shard outcome to say so. Perdura
    records the distinction alongside hosted CI obligations. Mutable external
    checks run in the manifest-owned CI jobs; local final evidence cannot claim
    those pending jobs have completed.
    """

    TREE = "tree"
    WORLD = "world"


class ShardOutcomeStatus(str, Enum):
    PASSED = "passed"
    WAIVED = "waived"


class CommonShardOutcome(BaseModel):
    """One shard's outcome, identified by what ran rather than by its name.

    `execution.shards` carries outcomes, not names: a bare name says a shard
    was mentioned, while `command_digest` says which exact argv produced the
    result.
    """

    model_config = ConfigDict(frozen=True, extra="forbid")

    name: str = Field(min_length=1)
    command_digest: str = Field(pattern=_DIGEST_PATTERN)
    evidence: ShardEvidenceClass
    status: ShardOutcomeStatus
    observed_at: str | None = Field(default=None, min_length=1)
    waivers: tuple[str, ...] = ()
    findings: tuple[str, ...] = ()


class CommonValidationExecution(BaseModel):
    model_config = ConfigDict(frozen=True, extra="forbid")

    gates: tuple[str, ...]
    shards: tuple[CommonShardOutcome, ...]
    external_obligations: tuple[str, ...]


class CommonValidationCompleteness(BaseModel):
    model_config = ConfigDict(frozen=True, extra="forbid")

    member: bool
    final: bool
    required_shards: tuple[str, ...]
    world_shards: tuple[str, ...]


class CommonValidationProvenance(BaseModel):
    model_config = ConfigDict(frozen=True, extra="forbid")

    stable_patch_id: str | None = Field(default=None, pattern=_GIT_IDENTITY_PATTERN)


class CommonValidationEvidence(BaseModel):
    """One `reposeal.validation-evidence@3` document, exactly as published.

    This is the protocol surface and nothing else: it carries no Perdura field,
    so each receipt validates one self-contained protocol document.
    Perdura's own facts live beside it on `ValidationReceipt`, and the detail the
    protocol has no field for lives under `extensions.perdura`.
    """

    model_config = ConfigDict(frozen=True, extra="forbid")

    schema_version: Literal[3]
    protocol: Literal["reposeal.validation-evidence@3"]
    schema_digest: str = Field(pattern=_DIGEST_PATTERN)
    identity: CommonEvidenceIdentity
    selection: CommonValidationSelection | None
    execution: CommonValidationExecution
    completeness: CommonValidationCompleteness
    provenance: CommonValidationProvenance
    extensions: dict[str, JsonValue]
    valid: Literal[True]

    @model_validator(mode="after")
    def _bind_the_vendored_schema(self) -> CommonValidationEvidence:
        if self.schema_digest != EVIDENCE_SCHEMA_DIGEST:
            raise ValueError(
                "CommonValidationEvidence.schema_digest: evidence was written "
                f"against another schema; expected={EVIDENCE_SCHEMA_DIGEST}, "
                f"actual={self.schema_digest}"
            )
        return self


def command_digest(command: Sequence[str]) -> str:
    """Identify one executed command by the canonical JSON of its argv.

    Canonical because two runs of the same command must produce the same
    digest on any machine: no whitespace variation, no key ordering, and no
    shell quoting convention participates.
    """
    canonical = json.dumps(list(command), separators=(",", ":"), sort_keys=True)
    return "sha256:" + sha256(canonical.encode("utf-8")).hexdigest()


class PhaseTiming(BaseModel):
    model_config = ConfigDict(frozen=True, extra="forbid")

    phase: str = Field(min_length=1)
    seconds: float = Field(ge=0, allow_inf_nan=False)
    workers: int | None = Field(default=None, ge=0)


class FinalSliceEvidence(BaseModel):
    """The exact file membership of one successful, partial final run."""

    model_config = ConfigDict(frozen=True, extra="forbid")

    index: int = Field(ge=0)
    count: int = Field(ge=2)
    files: tuple[str, ...] = Field(min_length=1)

    @model_validator(mode="after")
    def _canonical_slice(self) -> FinalSliceEvidence:
        if self.index >= self.count or self.files != tuple(sorted(set(self.files))):
            raise ValueError("slice index must be in range and files sorted and unique")
        return self


class ValidationReceipt(BaseModel):
    model_config = ConfigDict(frozen=True, extra="forbid")

    # The published protocol document, nested rather than flattened: the
    # schema forbids additional properties, so a receipt that mixed Perdura's own
    # fields into the same object would not be a document any other reader of
    # this protocol could accept.
    evidence: CommonValidationEvidence
    tree: str
    working_tree_sha256: str
    lockfile_sha256: str
    manifest_sha256: str
    gate: ReceiptGate
    completed_shards: tuple[FinalReceiptShard, ...]
    compatibility_base: str | None = None  # Retained for historical receipts.
    static_analysis: bool = False
    toolchain: ToolchainIdentity
    member: MemberEvidence | None = None
    # Every node id that reached a genuine FAILED verdict in a final shard's
    # parallel run and then passed a solo (-n 0) retry, from whichever shards
    # this run executed.
    # Deliberately excluded from `_mismatches`: it describes what happened
    # during a run, not an identity a freshly-built "expected" receipt could
    # predict.
    flaky_recovered_node_ids: tuple[str, ...] = ()
    # Why each of `flaky_recovered_node_ids` failed in the parallel run, in
    # the same order.
    # The report-log it is read from is scratch the shard unlinks, so this is
    # the only copy that outlives the run. Defaulted because a receipt
    # published before it carries recovered ids only as an empty tuple.
    flaky_recovered_first_failures: tuple[FirstFailure, ...] = ()
    # How many node ids `integration_final`'s report-log settled to a pass,
    # fail or skip verdict. Always 0 unless `FinalReceiptShard.INTEGRATION` is
    # in `completed_shards`. Excluded from `_mismatches` for the same reason as
    # `flaky_recovered_node_ids`: it describes what a run observed, not an
    # identity a freshly-built "expected" receipt could predict.
    integration_terminal_test_count: int
    # Which storage the integration run used, and how full it got. The
    # automatic RAM volume mounts only when the host can spare it at that
    # moment (`_planned_ramdisk_size_mb`), so two runs of one tree can differ
    # in this alone. Refused without integration evidence and excluded from
    # `_mismatches` because it describes a run rather than an identity.
    integration_ram_volume_attached: bool
    integration_ram_volume_peak_bytes: int
    # How far behind the delivery branch this member stands. Recorded so batch
    # assembly can see the integration work a member carries; never a refusal,
    # because refusing on it is chasing the delivery branch by another name.
    # Excluded from `_mismatches` for the same reason as the fields above: it
    # moves when `product` moves, so no later expected-receipt rebuild
    # reproduces it.
    delivery_drift_behind: int | None = None
    phase_timings: tuple[PhaseTiming, ...] = ()
    started_at: str | None = None
    inherited_test_evidence_from: str | None = None
    final_slice: FinalSliceEvidence | None = None

    @model_validator(mode="after")
    def _require_canonical_shard_evidence(self) -> ValidationReceipt:
        if self.final_slice is not None and (
            self.gate is not ReceiptGate.FINAL
            or self.completed_shards
            not in (
                (FinalReceiptShard.UNIT,),
                (FinalReceiptShard.INTEGRATION,),
            )
        ):
            raise ValueError(
                "slice evidence requires one unit or integration final shard"
            )
        if self.started_at is not None:
            timestamp = datetime.fromisoformat(self.started_at)
            if timestamp.tzinfo is None or timestamp.utcoffset() != UTC.utcoffset(
                timestamp
            ):
                raise ValueError(
                    "ValidationReceipt.started_at: expected an ISO-8601 UTC timestamp"
                )
        if self.inherited_test_evidence_from is not None:
            _validated_commit_sha(self.inherited_test_evidence_from)
            if (
                self.member is None
                or self.inherited_test_evidence_from == self.member.commit
            ):
                raise ValueError(
                    "ValidationReceipt.inherited_test_evidence_from: requires a different member ancestor"
                )
        allowed_final_shards = (
            (FinalReceiptShard.UNIT,),
            (FinalReceiptShard.INTEGRATION,),
            (FinalReceiptShard.COMPATIBILITY,),
            (
                FinalReceiptShard.UNIT,
                FinalReceiptShard.INTEGRATION,
                FinalReceiptShard.COMPATIBILITY,
            ),
        )
        if self.gate is ReceiptGate.FINAL:
            if self.completed_shards not in allowed_final_shards:
                raise ValueError(
                    "ValidationReceipt.completed_shards: final evidence must be "
                    "one canonical shard or the ordered complete shard set; "
                    f"actual={self.completed_shards!r}"
                )
        elif self.completed_shards:
            raise ValueError(
                "ValidationReceipt.completed_shards: non-final evidence cannot "
                f"claim final shards; gate={self.gate.value!r} "
                f"actual={self.completed_shards!r}"
            )
        includes_compatibility = (
            FinalReceiptShard.COMPATIBILITY in self.completed_shards
        )
        if not includes_compatibility and self.compatibility_base is not None:
            raise ValueError(
                "ValidationReceipt.compatibility_base: allowed only when "
                "compatibility evidence is present; "
                f"completed_shards={self.completed_shards!r} "
                f"compatibility_base={self.compatibility_base!r}"
            )
        if self.compatibility_base is not None:
            _validated_commit_sha(self.compatibility_base)
        complete_final = (
            self.gate is ReceiptGate.FINAL
            and self.completed_shards == tuple(FinalReceiptShard)
        )
        expects_static = complete_final or self.gate is ReceiptGate.STATIC
        if self.static_analysis is not expects_static:
            raise ValueError(
                "ValidationReceipt.static_analysis: complete final evidence and "
                "static evidence carry the static gate; a single shard does "
                f"not; gate={self.gate.value!r} "
                f"completed_shards={self.completed_shards!r} "
                f"static_analysis={self.static_analysis!r}"
            )
        expects_member = self.gate is ReceiptGate.MEMBER
        if expects_member != (self.member is not None):
            raise ValueError(
                "ValidationReceipt.member: member evidence is required exactly "
                f"for the member gate; gate={self.gate.value!r}"
            )
        for failure in self.flaky_recovered_first_failures:
            if not (
                self.gate is ReceiptGate.MEMBER
                or (
                    self.gate is ReceiptGate.FINAL
                    and failure.shard in self.completed_shards
                )
            ):
                raise ValueError(
                    "ValidationReceipt.flaky_recovered_node_ids: a recovered node "
                    "requires evidence of the shard it ran in; "
                    f"node_id={failure.node_id!r} shard={failure.shard.value!r} "
                    f"gate={self.gate.value!r} "
                    f"completed_shards={self.completed_shards!r}"
                )
        if len(set(self.flaky_recovered_node_ids)) != len(
            self.flaky_recovered_node_ids
        ):
            raise ValueError(
                "ValidationReceipt.flaky_recovered_node_ids: duplicate node ids "
                "are forbidden"
            )
        first_failure_node_ids = tuple(
            failure.node_id for failure in self.flaky_recovered_first_failures
        )
        if first_failure_node_ids != self.flaky_recovered_node_ids:
            raise ValueError(
                "ValidationReceipt.flaky_recovered_first_failures: must name "
                "exactly flaky_recovered_node_ids, in order; "
                f"first_failures={first_failure_node_ids!r} "
                f"recovered={self.flaky_recovered_node_ids!r}"
            )
        if (
            self.integration_terminal_test_count
            and FinalReceiptShard.INTEGRATION not in self.completed_shards
        ):
            raise ValueError(
                "ValidationReceipt.integration_terminal_test_count: requires "
                "completed integration evidence; "
                f"completed_shards={self.completed_shards!r}"
            )
        if self.integration_terminal_test_count < 0:
            raise ValueError(
                "ValidationReceipt.integration_terminal_test_count: must not "
                "be negative"
            )
        if (
            self.integration_ram_volume_attached
            or self.integration_ram_volume_peak_bytes
        ) and FinalReceiptShard.INTEGRATION not in self.completed_shards:
            raise ValueError(
                "ValidationReceipt.integration_ram_volume_attached/"
                "integration_ram_volume_peak_bytes: require completed "
                f"integration evidence; completed_shards={self.completed_shards!r}"
            )
        if self.integration_ram_volume_peak_bytes < 0:
            raise ValueError(
                "ValidationReceipt.integration_ram_volume_peak_bytes: must not "
                "be negative"
            )
        if (
            self.integration_ram_volume_peak_bytes
            and not self.integration_ram_volume_attached
        ):
            raise ValueError(
                "ValidationReceipt.integration_ram_volume_peak_bytes: a peak "
                "requires an attached volume; "
                f"peak_bytes={self.integration_ram_volume_peak_bytes}"
            )
        if self.delivery_drift_behind is not None and self.delivery_drift_behind < 0:
            raise ValueError(
                "ValidationReceipt.delivery_drift_behind: must not be "
                f"negative; actual={self.delivery_drift_behind}"
            )
        _validate_receipt_ci_scope(self)
        return self


app = typer.Typer(add_completion=False, no_args_is_help=True)


def _validate_receipt_ci_scope(receipt: ValidationReceipt) -> None:
    content = (REPO_ROOT / MANIFEST_PATH).read_bytes()
    if sha256(content).hexdigest() != receipt.manifest_sha256:
        content = git_output_bytes(
            REPO_ROOT, "show", f"{receipt.evidence.identity.commit}:{MANIFEST_PATH}"
        )
    if sha256(content).hexdigest() != receipt.manifest_sha256:
        raise ValueError(
            "Cannot resolve the receipt's exact manifest to validate its scope"
        )
    markers, obligations = _manifest_ci_scope(content)
    perdura = receipt.evidence.extensions.get("perdura")
    raw_scope = perdura.get("validation_scope") if isinstance(perdura, dict) else None
    # Old manifests had no hosted-obligation contract. They retain only their
    # actual historical scope; a new manifest can never use that absence as a
    # compatibility default claiming CI completion.
    if raw_scope is None:
        if obligations is not None:
            raise ValueError(
                "This manifest requires explicit local/hosted validation scope"
            )
        return
    scope = PerduraValidationScope.model_validate(raw_scope)
    required = () if obligations is None else obligations.required_jobs
    if scope.local_excluded_markers != markers or scope.required_ci_jobs != required:
        raise ValueError(
            "Receipt scope differs from its exact manifest's local exclusions or CI obligations"
        )
    proof = scope.ci_completion
    if proof is not None and (
        proof.source_sha != receipt.evidence.identity.commit
        or proof.source_tree != receipt.tree
    ):
        raise ValueError(
            "CI completion proof does not bind this exact source commit and tree"
        )
    if proof is not None:
        if obligations is None or tuple(job.job for job in proof.jobs) != required:
            raise ValueError(
                "CI proof must complete the exact ordered manifest obligations"
            )
        workflow = git_output_bytes(
            REPO_ROOT, "show", f"{proof.source_sha}:.github/workflows/ci.yml"
        ).decode()
        expected_steps = _required_ci_execution_steps(obligations, workflow)
        if any(
            job.completed_execution_steps != expected_steps[job.job]
            for job in proof.jobs
        ):
            raise ValueError(
                "CI proof execution steps differ from the exact source workflow"
            )
        if proof.source_binding != "direct":
            parents = tuple(
                _git_output(
                    REPO_ROOT, "show", "-s", "--format=%P", proof.source_sha
                ).split()
            )
            if parents != (proof.merge_base_sha, proof.run_head_sha):
                raise ValueError(
                    "CI PR proof differs from the source commit's actual merge parents"
                )
    completed = (
        set() if proof is None else {f"perdura.ci.{job.job}" for job in proof.jobs}
    )
    declared_completed = {
        name
        for name in receipt.evidence.execution.external_obligations
        if name.startswith("perdura.ci.")
    }
    if declared_completed != completed:
        raise ValueError(
            "Common execution may name only genuinely completed CI obligations"
        )
    expected_final = (
        receipt.gate is ReceiptGate.FINAL
        and receipt.completed_shards == tuple(FinalReceiptShard)
        and receipt.static_analysis
        and not scope.pending_ci_jobs
    )
    if receipt.evidence.completeness.final != expected_final:
        raise ValueError(
            "Final completeness requires local partitions and every hosted obligation; no legacy completion boolean can replace proof"
        )


def _diagnostic(location: str, cause: str, context: str) -> str:
    return f"[validation_receipt] location={location}; cause={cause}; context={context}"


def _fail(location: str, cause: str, context: str) -> NoReturn:
    typer.echo(_diagnostic(location, cause, context), err=True)
    raise typer.Exit(code=2)


def _digest(path: Path) -> str:
    try:
        return sha256(path.read_bytes()).hexdigest()
    except OSError as error:
        _fail(
            str(path),
            "cannot read validation input",
            f"error={error}",
        )


def _git_tree(repository: Path = REPO_ROOT) -> str:
    completed = run_git(repository, "rev-parse", "HEAD^{tree}")
    if completed.returncode != 0:
        _fail(
            "git rev-parse",
            "cannot resolve current repository tree",
            f"stderr={completed.stderr.strip()}",
        )
    tree = completed.stdout.strip()
    if not tree:
        _fail(
            "git rev-parse",
            "repository tree is empty",
            "revision=HEAD",
        )
    return tree


def resolve_git_revision(revision: str) -> str:
    """Validate one already-resolved Git commit identity."""

    try:
        return _validated_commit_sha(revision)
    except ValueError:
        _fail(
            "Git revision",
            "revision must be an exact commit SHA",
            f"revision={revision!r}, expected=40 lowercase hexadecimal characters",
        )


def _uv_version(repository: Path = REPO_ROOT) -> str:
    completed = subprocess.run(
        ["uv", "--version"],
        cwd=repository,
        check=False,
        capture_output=True,
        text=True,
        encoding="utf-8",
    )
    if completed.returncode != 0:
        _fail(
            "uv --version",
            "cannot resolve the active uv toolchain",
            f"stderr={completed.stderr.strip()}",
        )
    version = completed.stdout.strip()
    if not version:
        _fail(
            "uv --version",
            "uv returned an empty version",
            "command=uv --version",
        )
    return version


def _working_tree_sha256(repository: Path = REPO_ROOT) -> str:
    try:
        paths = repository_inventory(repository)
    except RepositoryInventoryError as error:
        _fail(
            "repository inventory",
            "cannot enumerate the working tree",
            str(error),
        )
    return _content_digest(
        (relative, _working_file_bytes(repository, relative)) for relative in paths
    )


def _working_file_bytes(repository: Path, relative: str) -> bytes:
    path = (repository / relative).resolve()
    if not path.is_file():
        return b"<deleted>"
    try:
        return path.read_bytes()
    except OSError as error:
        _fail(
            str(path),
            "cannot read a working-tree file",
            f"relative_path={relative}, error={error}",
        )


def _content_digest(entries: Iterable[tuple[str, bytes]]) -> str:
    digest = sha256()
    for relative, content in entries:
        digest.update(relative.encode("utf-8"))
        digest.update(b"\0")
        digest.update(content)
        digest.update(b"\0")
    return digest.hexdigest()


class ReceiptTree(BaseModel):
    """Inputs of one immutable clean committed tree, never validation success."""

    model_config = ConfigDict(frozen=True, extra="forbid")
    commit: str
    tree: str
    content_digest: str
    lock_digest: str
    manifest_digest: str


def _receipt_tree(repository: Path, commit: str) -> ReceiptTree:
    revision = _validated_commit_sha(commit)
    listing = git_output_bytes(repository, "ls-tree", "-rz", "--full-tree", revision)
    entries: list[tuple[str, str]] = []
    links: set[str] = set()
    for raw_entry in listing.split(b"\0"):
        if not raw_entry:
            continue
        header, raw_path = raw_entry.split(b"\t", 1)
        mode, kind, object_id = header.decode().split()
        if kind != "blob" or mode not in {"100644", "100755", "120000"}:
            raise ValueError(
                f"historical receipt input is not a regular blob: {raw_path!r}"
            )
        entries.append((raw_path.decode(), object_id))
        if mode == "120000":
            links.add(raw_path.decode())
    objects = git_output_bytes(
        repository,
        "cat-file",
        "--batch",
        input_bytes="".join(f"{oid}\n" for _, oid in entries).encode(),
    )
    stream = BytesIO(objects)
    content: dict[str, bytes] = {}
    for name, object_id in entries:
        header = stream.readline().decode().split()
        if len(header) != 3 or header[0] != object_id or header[1] != "blob":
            raise ValueError(f"historical receipt blob is unavailable: {name}")
        content[name] = stream.read(int(header[2]))
        if stream.read(1) != b"\n":
            raise ValueError(f"historical receipt blob is incomplete: {name}")
    projected: dict[str, bytes] = {}
    for name in content:
        resolved = name
        seen: set[str] = set()
        while resolved in links:
            if resolved in seen:
                raise ValueError(f"historical receipt symlink cycle: {name}")
            seen.add(resolved)
            target = content[resolved].decode()
            resolved = posixpath.normpath(
                posixpath.join(posixpath.dirname(resolved), target)
            )
            if target.startswith("/") or resolved == ".." or resolved.startswith("../"):
                raise ValueError(f"historical receipt symlink escapes its tree: {name}")
        if resolved in content:
            projected[name] = content[resolved]
        else:
            raise ValueError(f"historical receipt target is not a blob: {name}")
    return ReceiptTree(
        commit=revision,
        tree=_git_output(repository, "rev-parse", f"{revision}^{{tree}}"),
        content_digest=_content_digest(sorted(projected.items())),
        lock_digest=sha256(projected[LOCKFILE.name]).hexdigest(),
        manifest_digest=sha256(projected[MANIFEST_PATH]).hexdigest(),
    )


def _toolchain(repository: Path = REPO_ROOT) -> ToolchainIdentity:
    return ToolchainIdentity(
        python=sys.version.splitlines()[0],
        uv=_uv_version(repository),
        system=platform.system(),
        machine=platform.machine(),
    )


def _common_evidence(
    gate: ReceiptGate,
    completed_shards: tuple[FinalReceiptShard, ...],
    static_analysis: bool,
    member: MemberEvidence | None,
    repository: Path,
    executed_shards: tuple[CommonShardOutcome, ...],
    flaky_recovered_node_ids: tuple[str, ...],
    snapshot: ReceiptTree | None = None,
    ci_completion: CiCompletionProof | None = None,
) -> CommonValidationEvidence:
    """Project this repository's validation facts into the common protocol."""
    tree = _git_tree(repository) if snapshot is None else snapshot.tree
    commit = (
        member.commit
        if member is not None
        else _git_output(repository, "rev-parse", "HEAD")
    )
    base = member.base_commit if member is not None else None
    lockfile_digest = "sha256:" + (
        _digest(repository / LOCKFILE.name)
        if snapshot is None
        else snapshot.lock_digest
    )
    manifest_digest = "sha256:" + (
        _digest(repository / MANIFEST_PATH)
        if snapshot is None
        else snapshot.manifest_digest
    )
    toolchain = _toolchain(repository)
    excluded_markers, ci_obligations = _scope_for_tree(repository, snapshot)
    required_ci_jobs = () if ci_obligations is None else ci_obligations.required_jobs
    scope = PerduraValidationScope(
        local_excluded_markers=excluded_markers,
        required_ci_jobs=required_ci_jobs,
        pending_ci_jobs=required_ci_jobs if ci_completion is None else (),
        ci_completion=ci_completion,
    )
    selection = (
        None
        if member is None
        else CommonValidationSelection(
            changed_paths_digest="sha256:" + member.changed_paths_sha256,
            rules=("perdura.test-gates",),
            profiles=("perdura@1",),
            gates=(gate.value,),
            shards=tuple(
                dict.fromkeys(
                    (
                        *member.executed_unit_tests,
                        *member.executed_changed_targets,
                        *member.executed_modified_tests,
                    )
                )
            ),
            modified_tests=member.executed_modified_tests,
            external_obligations=(
                *(("perdura.frontend",) if member.frontend_required else ()),
                *(("perdura.desktop",) if member.desktop_required else ()),
            ),
            unexplained=(),
            requires_final=member.requires_final or bool(required_ci_jobs),
            reasons=(
                "the repository selector matched this member's exact changed tree",
                *member.unit_selection_fallbacks,
            ),
        )
    )
    world_shards = tuple(
        outcome.name
        for outcome in executed_shards
        if outcome.evidence is ShardEvidenceClass.WORLD
    )
    return CommonValidationEvidence(
        schema_version=EVIDENCE_SCHEMA_VERSION,
        protocol=EVIDENCE_PROTOCOL,
        schema_digest=EVIDENCE_SCHEMA_DIGEST,
        identity=CommonEvidenceIdentity(
            commit=commit,
            tree=tree,
            base=base,
            configuration=CommonArtifactIdentity(
                path=MANIFEST_PATH, digest=manifest_digest
            ),
            profiles=("perdura@1",),
            graph=manifest_digest,
            lockfiles=(
                CommonArtifactIdentity(path=LOCKFILE.name, digest=lockfile_digest),
            ),
            tools=(
                CommonToolIdentity(name="python", identity=toolchain.python),
                CommonToolIdentity(name="uv", identity=toolchain.uv),
            ),
        ),
        selection=selection,
        execution=CommonValidationExecution(
            gates=(gate.value,),
            shards=executed_shards,
            external_obligations=(
                *(
                    ("perdura.frontend",)
                    if member is not None and member.frontend_complete
                    else ()
                ),
                *(
                    ("perdura.desktop",)
                    if member is not None and member.desktop_complete
                    else ()
                ),
                *(
                    f"perdura.ci.{job.job}"
                    for job in (() if ci_completion is None else ci_completion.jobs)
                ),
            ),
        ),
        completeness=CommonValidationCompleteness(
            member=gate is ReceiptGate.MEMBER and member is not None,
            final=(
                gate is ReceiptGate.FINAL
                and completed_shards == tuple(FinalReceiptShard)
                and static_analysis
                and not scope.pending_ci_jobs
            ),
            required_shards=tuple(outcome.name for outcome in executed_shards),
            world_shards=world_shards,
        ),
        provenance=CommonValidationProvenance(
            stable_patch_id=member.stable_patch_id if member is not None else None
        ),
        extensions={
            "perdura": {
                "completed_final_shards": [item.value for item in completed_shards],
                "static_analysis": static_analysis,
                "validation_scope": scope.model_dump(mode="json"),
                "flaky_recovered_node_ids": list(flaky_recovered_node_ids),
            }
        },
        valid=True,
    )


def _current_receipt(
    gate: ReceiptGate,
    completed_shards: tuple[FinalReceiptShard, ...],
    static_analysis: bool = False,
    member: MemberEvidence | None = None,
    repository: Path = REPO_ROOT,
    flaky_recovered_first_failures: tuple[FirstFailure, ...] = (),
    integration_terminal_test_count: int = 0,
    integration_ram_volume_attached: bool = False,
    integration_ram_volume_peak_bytes: int = 0,
    executed_shards: tuple[CommonShardOutcome, ...] = (),
    snapshot: ReceiptTree | None = None,
    phase_timings: tuple[PhaseTiming, ...] = (),
    started_at: str | None = None,
    inherited_test_evidence_from: str | None = None,
    final_slice: FinalSliceEvidence | None = None,
    ci_completion: CiCompletionProof | None = None,
) -> ValidationReceipt:
    flaky_recovered_node_ids = tuple(
        failure.node_id for failure in flaky_recovered_first_failures
    )
    return ValidationReceipt(
        final_slice=final_slice,
        phase_timings=phase_timings,
        started_at=started_at,
        inherited_test_evidence_from=inherited_test_evidence_from,
        evidence=_common_evidence(
            gate,
            completed_shards,
            static_analysis,
            member,
            repository,
            executed_shards,
            flaky_recovered_node_ids,
            snapshot,
            ci_completion,
        ),
        tree=_git_tree(repository) if snapshot is None else snapshot.tree,
        working_tree_sha256=_working_tree_sha256(repository)
        if snapshot is None
        else snapshot.content_digest,
        lockfile_sha256=_digest(repository / LOCKFILE.name)
        if snapshot is None
        else snapshot.lock_digest,
        manifest_sha256=_digest(repository / MANIFEST_PATH)
        if snapshot is None
        else snapshot.manifest_digest,
        gate=gate,
        completed_shards=completed_shards,
        static_analysis=static_analysis,
        toolchain=_toolchain(repository),
        member=member,
        flaky_recovered_node_ids=flaky_recovered_node_ids,
        flaky_recovered_first_failures=flaky_recovered_first_failures,
        integration_terminal_test_count=integration_terminal_test_count,
        integration_ram_volume_attached=integration_ram_volume_attached,
        integration_ram_volume_peak_bytes=integration_ram_volume_peak_bytes,
        delivery_drift_behind=(
            delivery_drift_behind(repository) if gate is ReceiptGate.MEMBER else None
        ),
    )


def _load_receipt(path: Path) -> ValidationReceipt:
    try:
        return ValidationReceipt.model_validate_json(path.read_text(encoding="utf-8"))
    except (OSError, ValidationError) as error:
        _fail(
            str(path),
            "receipt cannot be read or validated",
            f"error={error}",
        )


def _mismatches(
    actual: ValidationReceipt, expected: ValidationReceipt
) -> tuple[str, ...]:
    mismatches: list[str] = []
    # Only the parts of the common envelope a freshly-built expected receipt
    # can reproduce. `execution` and `completeness` describe what one run did
    # -- which shards it started, and when it observed the world -- so they are
    # compared no more than `flaky_recovered_node_ids` is.
    for field in ("protocol", "schema_digest", "identity", "selection", "provenance"):
        if getattr(actual.evidence, field) != getattr(expected.evidence, field):
            mismatches.append(f"evidence.{field}")
    if actual.tree != expected.tree:
        mismatches.append("tree")
    if actual.working_tree_sha256 != expected.working_tree_sha256:
        mismatches.append("working_tree_sha256")
    if actual.lockfile_sha256 != expected.lockfile_sha256:
        mismatches.append("lockfile_sha256")
    if actual.manifest_sha256 != expected.manifest_sha256:
        mismatches.append("manifest_sha256")
    if actual.gate != expected.gate:
        mismatches.append("gate")
    if actual.completed_shards != expected.completed_shards:
        mismatches.append("completed_shards")
    if actual.compatibility_base != expected.compatibility_base:
        mismatches.append("compatibility_base")
    if actual.static_analysis != expected.static_analysis:
        mismatches.append("static_analysis")
    if actual.toolchain != expected.toolchain:
        mismatches.append("toolchain")
    if actual.member != expected.member:
        mismatches.append("member")
    if actual.final_slice != expected.final_slice:
        mismatches.append("final_slice")
    return tuple(mismatches)


def publish_validation_receipt(
    *,
    gate: ReceiptGate,
    completed_shards: tuple[FinalReceiptShard, ...],
    static_analysis: bool = False,
    member: MemberEvidence | None = None,
    output: Path,
    repository: Path = REPO_ROOT,
    flaky_recovered_first_failures: tuple[FirstFailure, ...] = (),
    integration_terminal_test_count: int = 0,
    integration_ram_volume_attached: bool = False,
    integration_ram_volume_peak_bytes: int = 0,
    executed_shards: tuple[CommonShardOutcome, ...] = (),
    phase_timings: tuple[PhaseTiming, ...] = (),
    started_at: str | None = None,
    inherited_test_evidence_from: str | None = None,
    final_slice: FinalSliceEvidence | None = None,
    ci_completion: CiCompletionProof | None = None,
) -> None:
    """Atomically publish evidence after the caller's validation succeeds."""

    receipt = _current_receipt(
        gate,
        completed_shards,
        static_analysis,
        member,
        repository,
        flaky_recovered_first_failures,
        integration_terminal_test_count,
        integration_ram_volume_attached,
        integration_ram_volume_peak_bytes,
        executed_shards,
        phase_timings=phase_timings,
        started_at=started_at,
        inherited_test_evidence_from=inherited_test_evidence_from,
        final_slice=final_slice,
        ci_completion=ci_completion,
    )
    temporary_output = output.with_suffix(f"{output.suffix}.tmp")
    try:
        output.parent.mkdir(parents=True, exist_ok=True)
        temporary_output.write_text(
            # The complete published schema: `evidence` carries the real,
            # required `reposeal.validation-evidence@3` document, and every
            # other field -- `delivery_drift_behind` included -- publishes
            # unexcluded. `final_slice` is written only for a sliced final
            # shard: an unsliced receipt omits it, so its readers parse it
            # whether or not they already know slices.
            receipt.model_dump_json(
                indent=2,
                exclude={"final_slice"} if receipt.final_slice is None else None,
            ),
            encoding="utf-8",
        )
        temporary_output.replace(output)
    except OSError as error:
        _fail(
            str(output),
            "cannot publish validation receipt",
            f"error={error}, gate={gate.value}, completed_shards={completed_shards}",
        )
    typer.echo(
        f"operation=publish gate={gate.value} output={output} "
        f"completed_shards={tuple(item.value for item in completed_shards)} "
        f"flaky_recovered={len(flaky_recovered_first_failures)} "
        "flaky_recovered_details=flaky_recovered_first_failures "
        f"integration_terminal_tests={integration_terminal_test_count} "
        f"integration_ram_volume_attached={integration_ram_volume_attached} "
        f"integration_ram_volume_peak_bytes={integration_ram_volume_peak_bytes} "
        "result=passed"
    )


def _git_output(
    repository: Path, *arguments: str, input_text: str | None = None
) -> str:
    completed = run_git(
        repository,
        *arguments,
        input_bytes=None if input_text is None else input_text.encode("utf-8"),
    )
    if completed.returncode != 0:
        _fail(
            f"git {' '.join(arguments)}",
            "cannot derive member receipt identity",
            f"stderr={completed.stderr.strip()}",
        )
    return completed.stdout.strip()


def _common_directory(repository: Path) -> Path:
    common_directory = Path(_git_output(repository, "rev-parse", "--git-common-dir"))
    if not common_directory.is_absolute():
        common_directory = (repository / common_directory).resolve()
    return common_directory


class WorkspaceBaseError(ValueError):
    """A workspace's immutable base cannot be read or would be contradicted."""


class WorkspaceRecord(BaseModel):
    """One workspace's immutable base, written once when it is created."""

    model_config = ConfigDict(frozen=True, extra="forbid", strict=True)

    schema_version: int
    branch: str
    base_commit: str


def workspace_record_path(branch: str, repository: Path = REPO_ROOT) -> Path:
    """Where one branch's base record lives, beside the validation receipts.

    The branch name is URL-quoted whole, so a branch containing a slash is one
    file rather than a directory tree, and two branches never collide.
    """
    if not branch:
        raise WorkspaceBaseError("a workspace record needs a branch name")
    return (
        _common_directory(repository)
        / "perdura"
        / "workspaces"
        / f"{quote(branch, safe='')}.json"
    )


def workspace_record_shape(
    branch: str, base_commit: str = "<40-hex-commit-sha>"
) -> str:
    """The exact JSON an operator writes to adopt a pre-existing worktree."""
    return json.dumps(
        {"schema_version": 1, "branch": branch, "base_commit": base_commit},
        sort_keys=True,
    )


def read_workspace_record(path: Path) -> WorkspaceRecord:
    try:
        return WorkspaceRecord.model_validate_json(path.read_text(encoding="utf-8"))
    except (OSError, ValidationError) as error:
        raise WorkspaceBaseError(
            f"workspace base record cannot be read: path={path}, error={error}"
        ) from error


def workspace_branch(repository: Path = REPO_ROOT) -> str:
    branch = _git_output(repository, "rev-parse", "--abbrev-ref", "HEAD")
    if branch == "HEAD":
        raise WorkspaceBaseError(
            "a detached HEAD is not a workspace: check out the workspace branch"
        )
    return branch


def workspace_base(repository: Path = REPO_ROOT) -> str:
    """The base this workspace was created from.

    Read rather than accepted as an argument: one tree yields one member
    verdict, and the base backing it cannot be misreported.
    """
    branch = workspace_branch(repository)
    path = workspace_record_path(branch, repository)
    if not path.is_file():
        raise WorkspaceBaseError(
            f"this workspace has no recorded base: path={path}. "
            "workspace-open writes it; a worktree created before the record "
            "existed is adopted by writing that file once, containing "
            f"{workspace_record_shape(branch)}"
        )
    record = read_workspace_record(path)
    if record.branch != branch:
        raise WorkspaceBaseError(
            "workspace base record names another branch: "
            f"path={path}, recorded={record.branch}, checked_out={branch}"
        )
    return _validated_commit_sha(record.base_commit)


def member_receipt_path(commit: str, repository: Path = REPO_ROOT) -> Path:
    resolved_commit = _validated_commit_sha(commit)
    return (
        _common_directory(repository)
        / "perdura"
        / "validation"
        / "members"
        / f"{resolved_commit}.json"
    )


class StoredRecoveries(BaseModel):
    """How often one node was recovered across the stored receipts read."""

    model_config = ConfigDict(frozen=True, extra="forbid")

    node_id: str = Field(min_length=1)
    receipts: int = Field(ge=1)
    kinds: tuple[FailureKind, ...]


def recent_recoveries(
    window: int, repository: Path = REPO_ROOT
) -> dict[str, StoredRecoveries]:
    """Recovered nodes in the `window` most recently published receipts.

    The member and final receipts already stored under the Git common directory
    are the record; nothing else is written. A receipt that cannot be read, or
    a recovery without a recorded kind, contributes what it can and no more.
    """
    root = _common_directory(repository) / "perdura" / "validation"
    stored = [
        path
        for directory in ("members", "final")
        for path in (root / directory).glob("*.json")
        if path.is_file()
    ]
    stored.sort(key=lambda path: path.stat().st_mtime_ns, reverse=True)
    counted: dict[str, int] = {}
    kinds: dict[str, set[FailureKind]] = {}
    for path in stored[:window]:
        try:
            payload = json.loads(path.read_text(encoding="utf-8"))
        except (OSError, ValueError):
            continue
        if not isinstance(payload, dict):
            continue
        failures = payload.get("flaky_recovered_first_failures")
        if not isinstance(failures, list):
            continue
        seen: set[str] = set()
        for failure in failures:
            node_id = failure.get("node_id") if isinstance(failure, dict) else None
            if not isinstance(node_id, str) or node_id in seen:
                continue
            seen.add(node_id)
            counted[node_id] = counted.get(node_id, 0) + 1
            try:
                kinds.setdefault(node_id, set()).add(FailureKind(failure.get("kind")))
            except ValueError:
                kinds.setdefault(node_id, set())
    return {
        node_id: StoredRecoveries(
            node_id=node_id,
            receipts=count,
            kinds=tuple(sorted(kinds[node_id], key=lambda kind: kind.value)),
        )
        for node_id, count in counted.items()
    }


def stable_patch_id(base_commit: str, commit: str, repository: Path = REPO_ROOT) -> str:
    """The one identity of a member's change: its whole diff against its base.

    `git diff <base>...<commit>` is every change the member carries relative
    to the base its workspace was opened from, however many commits made it
    and whether or not its tip is a merge of the delivery branch -- a clean
    merge commit has no diff of its own, so the tip alone identifies nothing.
    The member receipt records this value and admission records the same one,
    which is what lets a stable patch-id stand for reusable member evidence.
    """
    patch = _git_output(
        repository,
        "diff",
        "--binary",
        f"{_validated_commit_sha(base_commit)}...{_validated_commit_sha(commit)}",
    )
    patch_id_output = _git_output(repository, "patch-id", "--stable", input_text=patch)
    if not patch_id_output:
        raise ValueError(
            "a member with no change against its base has no patch identity: "
            f"base={base_commit}, commit={commit}"
        )
    return _validated_commit_sha(patch_id_output.split(maxsplit=1)[0])


def build_member_evidence(
    *,
    base_commit: str,
    changed_paths: tuple[str, ...],
    executed_changed_targets: tuple[str, ...],
    executed_modified_tests: tuple[str, ...],
    frontend_required: bool,
    frontend_complete: bool,
    desktop_required: bool,
    desktop_complete: bool,
    requires_final: bool,
    executed_unit_tests: tuple[str, ...] = (),
    unit_selection_fallbacks: tuple[str, ...] = (),
    unit_shard_complete: bool = True,
    unit_selection: UnitSelectionMode = UnitSelectionMode.FULL,
    repository: Path = REPO_ROOT,
    commit: str | None = None,
) -> MemberEvidence:
    resolved_base = _validated_commit_sha(base_commit)
    commit = _validated_commit_sha(
        _git_output(repository, "rev-parse", "HEAD") if commit is None else commit
    )
    patch_id = stable_patch_id(resolved_base, commit, repository)
    changed_digest = sha256(
        "\0".join(sorted(changed_paths)).encode("utf-8")
    ).hexdigest()
    return MemberEvidence(
        commit=commit,
        base_commit=resolved_base,
        changed_paths_sha256=changed_digest,
        executed_changed_targets=tuple(dict.fromkeys(executed_changed_targets)),
        executed_modified_tests=tuple(dict.fromkeys(executed_modified_tests)),
        unit_shard_complete=unit_shard_complete,
        executed_unit_tests=executed_unit_tests,
        unit_selection_fallbacks=unit_selection_fallbacks,
        unit_selection=unit_selection,
        frontend_required=frontend_required,
        frontend_complete=frontend_complete,
        desktop_required=desktop_required,
        desktop_complete=desktop_complete,
        requires_final=requires_final,
        stable_patch_id=patch_id,
    )


def publish_member_validation_receipt(
    member: MemberEvidence,
    repository: Path = REPO_ROOT,
    executed_shards: tuple[CommonShardOutcome, ...] = (),
    flaky_recovered_first_failures: tuple[FirstFailure, ...] = (),
    phase_timings: tuple[PhaseTiming, ...] = (),
    started_at: str | None = None,
    inherited_test_evidence_from: str | None = None,
) -> Path:
    output = member_receipt_path(member.commit, repository)
    publish_validation_receipt(
        gate=ReceiptGate.MEMBER,
        completed_shards=(),
        member=member,
        phase_timings=phase_timings,
        started_at=started_at,
        inherited_test_evidence_from=inherited_test_evidence_from,
        output=output,
        repository=repository,
        executed_shards=executed_shards,
        flaky_recovered_first_failures=flaky_recovered_first_failures,
    )
    return output


def read_member_evidence(receipt: Path) -> MemberEvidence:
    try:
        validation_receipt = ValidationReceipt.model_validate_json(
            receipt.read_text(encoding="utf-8")
        )
    except (OSError, ValidationError) as error:
        raise ValueError(
            f"member receipt cannot be read or validated: path={receipt}, error={error}"
        ) from error
    if (
        validation_receipt.gate is not ReceiptGate.MEMBER
        or validation_receipt.member is None
    ):
        raise ValueError(
            f"member receipt has the wrong gate: path={receipt}, "
            f"gate={validation_receipt.gate.value}"
        )
    return validation_receipt.member


def member_receipt_mismatches(
    receipt: Path,
    base_commit: str,
    repository: Path = REPO_ROOT,
    *,
    commit: str | None = None,
) -> tuple[str, ...]:
    actual = _load_receipt(receipt)
    if actual.gate is not ReceiptGate.MEMBER or actual.member is None:
        return ("gate",)
    completed = actual.member
    if not _is_ancestor(repository, base_commit, commit or "HEAD"):
        return ("member.base_commit",)
    member_paths = member_contribution_paths(
        repository, DELIVERY_BRANCH, head=commit or "HEAD"
    )
    if not member_paths:
        # An unchanged tree cannot have valid member evidence: its stable
        # patch-id is empty, while MemberEvidence requires a real patch-id.
        # Treat an old receipt as stale instead of constructing impossible
        # evidence and leaking a validation error from the mismatch check.
        return ("member",)
    expected_member = build_member_evidence(
        base_commit=base_commit,
        changed_paths=member_paths,
        executed_changed_targets=completed.executed_changed_targets,
        executed_modified_tests=completed.executed_modified_tests,
        executed_unit_tests=completed.executed_unit_tests,
        unit_selection_fallbacks=completed.unit_selection_fallbacks,
        unit_shard_complete=completed.unit_shard_complete,
        unit_selection=completed.unit_selection,
        frontend_required=completed.frontend_required,
        frontend_complete=completed.frontend_complete,
        desktop_required=completed.desktop_required,
        desktop_complete=completed.desktop_complete,
        requires_final=completed.requires_final,
        repository=repository,
        commit=commit,
    )
    expected = _current_receipt(
        ReceiptGate.MEMBER,
        (),
        member=expected_member,
        repository=repository,
        snapshot=None if commit is None else _receipt_tree(repository, commit),
    )
    return _mismatches(actual, expected)


class ReceiptVerdictKind(str, Enum):
    READY = "ready"
    MISSING = "missing"
    COMMIT_MISMATCH = "commit_mismatch"
    FIELDS = "fields"
    INVALID = "invalid"


class ReceiptVerdict(BaseModel):
    """The one judgement of a member receipt against an exact commit and base."""

    model_config = ConfigDict(frozen=True, extra="forbid")

    kind: ReceiptVerdictKind
    receipt: Path
    recorded_commit: str | None = None
    mismatches: tuple[str, ...] = ()
    error: str | None = None


def member_receipt_verdict(
    receipt: Path,
    base_commit: str | None,
    repository: Path = REPO_ROOT,
    *,
    commit: str | None = None,
    expected_commit: str | None = None,
) -> ReceiptVerdict:
    """Judge `receipt` once: missing, unreadable, for another commit, stale, or ready.

    `base_commit` None judges against the base the receipt records. `commit`
    judges against that commit's objects rather than the working tree, and
    `expected_commit` is the commit the receipt must have been written for.
    """
    if not receipt.is_file():
        return ReceiptVerdict(kind=ReceiptVerdictKind.MISSING, receipt=receipt)
    try:
        evidence = read_member_evidence(receipt)
        if expected_commit is not None and evidence.commit != expected_commit:
            return ReceiptVerdict(
                kind=ReceiptVerdictKind.COMMIT_MISMATCH,
                receipt=receipt,
                recorded_commit=evidence.commit,
            )
        mismatches = member_receipt_mismatches(
            receipt,
            evidence.base_commit if base_commit is None else base_commit,
            repository,
            commit=commit,
        )
    except ValueError as error:
        return ReceiptVerdict(
            kind=ReceiptVerdictKind.INVALID, receipt=receipt, error=str(error)
        )
    if mismatches:
        return ReceiptVerdict(
            kind=ReceiptVerdictKind.FIELDS, receipt=receipt, mismatches=mismatches
        )
    return ReceiptVerdict(kind=ReceiptVerdictKind.READY, receipt=receipt)


def nearest_member_test_evidence(
    base_commit: str,
    repository: Path = REPO_ROOT,
) -> ValidationReceipt | None:
    """Read the nearest receipted ancestor, refusing incompatible evidence."""
    ancestors = run_git(
        repository,
        "rev-list",
        "--topo-order",
        "--ancestry-path",
        f"{base_commit}..HEAD",
    )
    if ancestors.returncode != 0:
        return None
    for commit in ancestors.stdout.splitlines()[1:]:
        path = member_receipt_path(commit, repository)
        if not path.is_file():
            continue
        try:
            receipt = ValidationReceipt.model_validate_json(
                path.read_text(encoding="utf-8")
            )
            if receipt.member is None or receipt.member.base_commit != base_commit:
                return None
            if member_receipt_mismatches(path, base_commit, repository, commit=commit):
                return None
            if (
                receipt.manifest_sha256 != _digest(repository / MANIFEST_PATH)
                or receipt.lockfile_sha256 != _digest(repository / LOCKFILE.name)
                or receipt.toolchain != _toolchain(repository)
            ):
                return None
            return receipt
        except (OSError, ValueError, typer.Exit):
            return None
    return None


def combine_slice_receipts(
    paths: tuple[Path, ...],
    shard: FinalReceiptShard,
    selections: tuple[tuple[str, ...], ...],
    output: Path,
    *,
    repository: Path = REPO_ROOT,
) -> None:
    """Promote only a complete set of current, successful slice receipts."""
    expected = _current_receipt(ReceiptGate.FINAL, (shard,), repository=repository)
    receipts = tuple(_load_receipt(path) for path in paths)
    by_index: dict[int, ValidationReceipt] = {}
    for receipt in receipts:
        outcomes = receipt.evidence.execution.shards
        if not outcomes or any(
            outcome.status is not ShardOutcomeStatus.PASSED for outcome in outcomes
        ):
            _fail(
                "combine-slices",
                "slice requires observed passing execution evidence",
                str(paths),
            )
        selected = receipt.final_slice
        if (
            selected is None
            or selected.count != len(selections)
            or selected.index in by_index
        ):
            _fail(
                "combine-slices", "missing, duplicate or incompatible slice", str(paths)
            )
        canonical = FinalSliceEvidence(
            index=selected.index,
            count=len(selections),
            files=selections[selected.index],
        )
        mismatches = _mismatches(
            receipt, expected.model_copy(update={"final_slice": canonical})
        )
        if mismatches:
            _fail(
                "combine-slices",
                "slice evidence does not match current selection",
                str(mismatches),
            )
        by_index[selected.index] = receipt
    if set(by_index) != set(range(len(selections))):
        _fail("combine-slices", "slice coverage is incomplete", str(sorted(by_index)))
    flattened = tuple(path for files in selections for path in files)
    if len(flattened) != len(set(flattened)):
        _fail("combine-slices", "slice coverage overlaps", str(selections))
    ordered = tuple(by_index[index] for index in range(len(selections)))
    publish_validation_receipt(
        gate=ReceiptGate.FINAL,
        completed_shards=(shard,),
        output=output,
        repository=repository,
        flaky_recovered_first_failures=tuple(
            failure
            for receipt in ordered
            for failure in receipt.flaky_recovered_first_failures
        ),
        integration_terminal_test_count=sum(
            receipt.integration_terminal_test_count for receipt in ordered
        ),
        integration_ram_volume_attached=any(
            receipt.integration_ram_volume_attached for receipt in ordered
        ),
        integration_ram_volume_peak_bytes=max(
            receipt.integration_ram_volume_peak_bytes for receipt in ordered
        ),
        executed_shards=tuple(
            outcome.model_copy(update={"name": f"{outcome.name}:slice-{index}"})
            for index, receipt in enumerate(ordered)
            for outcome in receipt.evidence.execution.shards
        ),
        phase_timings=tuple(
            PhaseTiming(
                phase=f"{shard.value}-{index}",
                seconds=round(
                    sum(timing.seconds for timing in receipt.phase_timings), 3
                ),
                workers=max(
                    (timing.workers or 0 for timing in receipt.phase_timings),
                    default=0,
                ),
            )
            for index, receipt in enumerate(ordered)
        ),
        started_at=min(
            (
                receipt.started_at
                for receipt in ordered
                if receipt.started_at is not None
            ),
            default=None,
        ),
    )


# Provider envelopes are immutable snapshots. Extra API fields are ignored
# because this boundary reads only the identities and verdicts it validates.
class _GitHubStep(BaseModel):
    model_config = ConfigDict(frozen=True, extra="ignore")
    name: str
    status: str
    conclusion: str | None


class _GitHubJob(BaseModel):
    model_config = ConfigDict(frozen=True, extra="ignore")
    id: int
    name: str
    head_sha: str
    status: str
    conclusion: str | None
    steps: tuple[_GitHubStep, ...]


class _GitHubJobs(BaseModel):
    model_config = ConfigDict(frozen=True, extra="ignore")
    total_count: int
    jobs: tuple[_GitHubJob, ...]


class _GitHubRepository(BaseModel):
    model_config = ConfigDict(frozen=True, extra="ignore")
    full_name: str


class _GitHubCommitRef(BaseModel):
    model_config = ConfigDict(frozen=True, extra="ignore")
    sha: str


class _GitHubPullRequest(BaseModel):
    model_config = ConfigDict(frozen=True, extra="ignore")
    number: int
    head: _GitHubCommitRef
    base: _GitHubCommitRef


class _GitHubPullRequestEvent(BaseModel):
    model_config = ConfigDict(frozen=True, extra="ignore")
    pull_request: _GitHubPullRequest


class _GitHubCommit(BaseModel):
    model_config = ConfigDict(frozen=True, extra="ignore")
    sha: str
    tree: _GitHubCommitRef
    parents: tuple[_GitHubCommitRef, ...]


class _GitHubRun(BaseModel):
    model_config = ConfigDict(frozen=True, extra="ignore")
    id: int
    run_attempt: int
    head_sha: str
    path: str
    repository: _GitHubRepository
    event: str
    pull_requests: tuple[_GitHubPullRequest, ...] = ()


def _github_json(path: str, token: str) -> object:
    # A fixed TLS host and no redirect handling keep this read-only credential
    # from following a caller-controlled API URL or redirect destination.
    connection = HTTPSConnection("api.github.com", timeout=30)
    try:
        connection.request(
            "GET",
            path,
            headers={
                "Authorization": f"Bearer {token}",
                "Accept": "application/vnd.github+json",
                "X-GitHub-Api-Version": "2022-11-28",
                "User-Agent": "perdura-validation-receipt",
            },
        )
        response = connection.getresponse()
        if response.status != 200:
            raise ValueError(
                f"GitHub evidence query failed with HTTP {response.status}"
            )
        return json.loads(response.read(4 * 1024 * 1024))
    finally:
        connection.close()


def _executes_hosted_acceptance(run: str) -> bool:
    """Recognize actual bounded shell argv, never comments or help/no-op text.

    Required jobs currently use unconditional uv/Python invocations, optionally
    under sudo. Shell control flow is deliberately not inferred as successful
    execution: introducing it requires an explicit authority review.
    """
    commands: list[list[str]] = []
    for line in run.replace("\\\n", " ").splitlines():
        try:
            lexer = shlex.shlex(line, posix=True, punctuation_chars=True)
            lexer.whitespace_split = True
            argv = list(lexer)
        except ValueError:
            return False
        if not argv:
            continue
        if argv[0] in {
            "if",
            "then",
            "else",
            "elif",
            "fi",
            "for",
            "while",
            "until",
            "case",
            "function",
            "!",
        } or any(token in {"&&", "||", "|", "&", ";", "(", ")"} for token in argv):
            return False
        commands.append(argv)
    for argv in commands:
        if argv[0] == "sudo":
            argv = argv[1:]
            while argv and argv[0].startswith("--preserve-env="):
                argv = argv[1:]
        if (
            len(argv) < 5
            or argv[0] not in {"uv", "${UV_EXECUTABLE}"}
            or argv[1] != "run"
        ):
            continue
        index = 2
        while index < len(argv) and argv[index] == "--no-sync":
            index += 1
        if index + 1 >= len(argv) or argv[index] != "python":
            continue
        program = argv[index + 1 :]
        if any(argument in {"--help", "-h", "--version"} for argument in program):
            continue
        if program[0] == ".github/ci/checks/run_pip_audit.py" and len(program) == 1:
            return True
        if (
            len(program) >= 4
            and program[:2]
            == [
                "tools/perdura_development/scripts/validation/test_gate.py",
                "ci-environment",
            ]
            and "--marker" in program
        ):
            return True
    return False


def _required_ci_execution_steps(
    obligations: CiObligations,
    workflow_content: str | None = None,
) -> dict[str, tuple[str, ...]]:
    workflow = yaml.safe_load(
        (REPO_ROOT / ".github/workflows/ci.yml").read_text()
        if workflow_content is None
        else workflow_content
    )
    if not isinstance(workflow, dict) or not isinstance(workflow.get("jobs"), dict):
        raise ValueError("CI workflow has no job mapping")
    required: dict[str, tuple[str, ...]] = {}
    for name in obligations.required_jobs:
        job = workflow["jobs"].get(name)
        if not isinstance(job, dict) or not isinstance(job.get("steps"), list):
            raise ValueError(f"CI obligation {name!r} has no executable steps")
        steps = tuple(
            step["name"]
            for step in job["steps"]
            if isinstance(step, dict)
            and isinstance(step.get("name"), str)
            and isinstance(step.get("run"), str)
            and _executes_hosted_acceptance(step["run"])
        )
        if not steps:
            raise ValueError(
                f"CI obligation {name!r} has no real installation or audit execution step"
            )
        required[name] = steps
    return required


def _observe_github_ci_completion(run_id: int) -> CiCompletionProof:
    _, obligations = _scope_for_tree(REPO_ROOT)
    if obligations is None:
        raise ValueError("The source manifest declares no CI obligations")
    if (
        os.environ.get("GITHUB_ACTIONS") != "true"
        or os.environ.get("GITHUB_JOB") != obligations.aggregate_job
    ):
        raise ValueError(
            "CI completion observation belongs to the manifest's hosted aggregation job"
        )
    repository = os.environ.get("GITHUB_REPOSITORY", "")
    if re.fullmatch(r"[A-Za-z0-9_.-]+/[A-Za-z0-9_.-]+", repository) is None:
        raise ValueError("GitHub repository identity is unavailable")
    attempt = int(os.environ.get("GITHUB_RUN_ATTEMPT", "0"))
    token = os.environ.get("GITHUB_TOKEN", "")
    source = _git_output(REPO_ROOT, "rev-parse", "HEAD")
    if (
        not token
        or str(run_id) != os.environ.get("GITHUB_RUN_ID")
        or attempt < 1
        or source != os.environ.get("GITHUB_SHA")
    ):
        raise ValueError(
            "CI run identity, read credential or exact source SHA is unavailable"
        )
    if _git_output(REPO_ROOT, "status", "--porcelain", "--untracked-files=no"):
        raise ValueError("CI completion cannot attest a modified source tree")
    prefix = f"/repos/{repository}/actions/runs/{run_id}"
    run = _GitHubRun.model_validate(_github_json(prefix, token))
    if (run.id, run.run_attempt, run.path, run.repository.full_name) != (
        run_id,
        attempt,
        ".github/workflows/ci.yml",
        repository,
    ):
        raise ValueError(
            "GitHub run does not match this workflow, repository and attempt"
        )
    binding: Literal["direct", "pull-request-merge", "pull-request-event"] = "direct"
    pull_request_number = None
    if run.head_sha != source:
        parents = tuple(
            _git_output(REPO_ROOT, "show", "-s", "--format=%P", source).split()
        )
        matching_pull_requests = [
            pr
            for pr in run.pull_requests
            if parents == (pr.base.sha, pr.head.sha) and pr.head.sha == run.head_sha
        ]
        if run.event != "pull_request":
            raise ValueError("Source differs from a non-PR GitHub run head")
        if not run.pull_requests:
            if os.environ.get("GITHUB_EVENT_NAME") != "pull_request":
                raise ValueError(
                    "PR merge completion has no provider PR event identity"
                )
            event_path = os.environ.get("GITHUB_EVENT_PATH", "")
            if not event_path:
                raise ValueError("PR merge completion has no provider event payload")
            event = _GitHubPullRequestEvent.model_validate_json(
                Path(event_path).read_bytes()
            )
            pr = event.pull_request
            matching_pull_requests = (
                [pr]
                if parents == (pr.base.sha, pr.head.sha) and pr.head.sha == run.head_sha
                else []
            )
            binding = "pull-request-event"
        else:
            binding = "pull-request-merge"
        if len(matching_pull_requests) != 1:
            raise ValueError(
                "Source is not the exact provider PR event base/head merge candidate"
            )
        remote = _GitHubCommit.model_validate(
            _github_json(f"/repos/{repository}/git/commits/{source}", token)
        )
        if (
            remote.sha != source
            or remote.tree.sha != _git_tree()
            or tuple(parent.sha for parent in remote.parents) != parents
        ):
            raise ValueError(
                "GitHub does not bind this exact PR merge commit, tree and parents"
            )
        pull_request_number = matching_pull_requests[0].number
    jobs: list[_GitHubJob] = []
    page = 1
    while True:
        result = _GitHubJobs.model_validate(
            _github_json(
                f"{prefix}/attempts/{attempt}/jobs?per_page=100&page={page}", token
            )
        )
        jobs.extend(result.jobs)
        if len(jobs) >= result.total_count:
            break
        if not result.jobs:
            raise ValueError(
                "GitHub job pagination ended before all outcomes were observed"
            )
        page += 1
    completed: list[CiJobCompletion] = []
    for name, steps in _required_ci_execution_steps(obligations).items():
        matching = [job for job in jobs if job.name == name]
        if len(matching) != 1:
            raise ValueError(f"Required CI job {name!r} is missing or ambiguous")
        job = matching[0]
        if (
            job.head_sha not in (source, run.head_sha)
            or job.status != "completed"
            or job.conclusion != "success"
        ):
            raise ValueError(
                f"Required CI job {name!r} did not complete successfully for this source"
            )
        for step_name in steps:
            matches = [step for step in job.steps if step.name == step_name]
            if (
                len(matches) != 1
                or matches[0].status != "completed"
                or matches[0].conclusion != "success"
            ):
                raise ValueError(
                    f"Required CI execution step {name!r}/{step_name!r} was empty, skipped or unsuccessful"
                )
        completed.append(
            CiJobCompletion(
                job=name,
                job_id=job.id,
                conclusion="success",
                completed_execution_steps=steps,
            )
        )
    return CiCompletionProof(
        repository=repository,
        source_sha=source,
        source_tree=_git_tree(),
        run_head_sha=run.head_sha,
        source_binding=binding,
        pull_request_number=pull_request_number,
        merge_base_sha=None
        if pull_request_number is None
        else matching_pull_requests[0].base.sha,
        run_id=run_id,
        run_attempt=attempt,
        observed_at=datetime.now(UTC).isoformat(),
        jobs=tuple(completed),
    )


@app.command()
def combine_final(
    unit_receipt: Annotated[Path, typer.Option("--unit-receipt")],
    integration_receipt: Annotated[Path, typer.Option("--integration-receipt")],
    compatibility_receipt: Annotated[Path, typer.Option("--compatibility-receipt")],
    static_receipt: Annotated[Path, typer.Option("--static-receipt")],
    output: Annotated[Path, typer.Option("--output")],
    ci_run_id: Annotated[int | None, typer.Option("--ci-run-id")] = None,
) -> None:
    """Combine successful final-shard and static evidence for one tree state.

    Shards run on separate runners and the static gate on another, so the
    combined receipt is the first place all four can be checked against one
    repository state. A missing static receipt cannot be combined away.
    """

    unit = _load_receipt(unit_receipt)
    integration = _load_receipt(integration_receipt)
    compatibility = _load_receipt(compatibility_receipt)
    static = _load_receipt(static_receipt)
    expected_unit = _current_receipt(
        ReceiptGate.FINAL,
        (FinalReceiptShard.UNIT,),
    )
    expected_integration = _current_receipt(
        ReceiptGate.FINAL,
        (FinalReceiptShard.INTEGRATION,),
    )
    expected_compatibility = _current_receipt(
        ReceiptGate.FINAL,
        (FinalReceiptShard.COMPATIBILITY,),
    )
    expected_static = _current_receipt(ReceiptGate.STATIC, (), static_analysis=True)
    unit_mismatches = _mismatches(unit, expected_unit)
    integration_mismatches = _mismatches(integration, expected_integration)
    compatibility_mismatches = _mismatches(
        compatibility,
        expected_compatibility,
    )
    static_mismatches = _mismatches(static, expected_static)
    if (
        unit_mismatches
        or integration_mismatches
        or compatibility_mismatches
        or static_mismatches
    ):
        _fail(
            "combine-final",
            "final evidence does not match current repository state",
            f"unit_mismatches={unit_mismatches}, "
            f"integration_mismatches={integration_mismatches}, "
            f"compatibility_mismatches={compatibility_mismatches}, "
            f"static_mismatches={static_mismatches}",
        )
    try:
        ci_completion = (
            None if ci_run_id is None else _observe_github_ci_completion(ci_run_id)
        )
    except (ValueError, OSError) as error:
        _fail("combine-final", "hosted CI completion proof refused", str(error))
    publish_validation_receipt(
        gate=ReceiptGate.FINAL,
        completed_shards=(
            FinalReceiptShard.UNIT,
            FinalReceiptShard.INTEGRATION,
            FinalReceiptShard.COMPATIBILITY,
        ),
        ci_completion=ci_completion,
        executed_shards=static.evidence.execution.shards
        + unit.evidence.execution.shards
        + integration.evidence.execution.shards
        + compatibility.evidence.execution.shards,
        static_analysis=True,
        output=output,
        phase_timings=static.phase_timings
        + unit.phase_timings
        + compatibility.phase_timings
        + integration.phase_timings,
        started_at=min(
            (
                receipt.started_at
                for receipt in (static, unit, compatibility, integration)
                if receipt.started_at is not None
            ),
            default=None,
        ),
        # Recovered nodes come from each shard's own receipt; the integration
        # observations below can only be nonzero/true for integration
        # (ValidationReceipt's own validator enforces both). Carried forward
        # rather than recomputed so the combined receipt records exactly what
        # each shard's own run observed.
        flaky_recovered_first_failures=(
            unit.flaky_recovered_first_failures
            + integration.flaky_recovered_first_failures
            + compatibility.flaky_recovered_first_failures
        ),
        integration_terminal_test_count=integration.integration_terminal_test_count,
        integration_ram_volume_attached=integration.integration_ram_volume_attached,
        integration_ram_volume_peak_bytes=(
            integration.integration_ram_volume_peak_bytes
        ),
    )


@app.command()
def verify(
    gate: Annotated[ReceiptGate, typer.Option("--gate")],
    receipt: Annotated[Path, typer.Option("--receipt")],
) -> None:
    """Verify that a receipt still describes the current repository state."""
    if gate is ReceiptGate.MEMBER:
        try:
            member_base = workspace_base(REPO_ROOT)
        except ValueError as error:
            _fail(str(receipt), "member receipt verification refused", str(error))
        verdict = member_receipt_verdict(receipt, member_base, REPO_ROOT)
        if verdict.kind is ReceiptVerdictKind.FIELDS:
            _fail(
                str(receipt),
                "receipt does not match current repository state",
                f"mismatches={verdict.mismatches}",
            )
        if verdict.kind is not ReceiptVerdictKind.READY:
            _fail(
                str(receipt),
                "member receipt verification refused",
                verdict.error
                or f"receipt={verdict.receipt} verdict={verdict.kind.value}",
            )
        typer.echo(
            f"operation=verify gate={gate.value} receipt={receipt} result=passed"
        )
        return
    actual = _load_receipt(receipt)
    expected_shards = (
        (
            FinalReceiptShard.UNIT,
            FinalReceiptShard.INTEGRATION,
            FinalReceiptShard.COMPATIBILITY,
        )
        if gate is ReceiptGate.FINAL
        else ()
    )
    expected = _current_receipt(
        gate,
        expected_shards,
        static_analysis=gate in (ReceiptGate.FINAL, ReceiptGate.STATIC),
    )
    mismatches = _mismatches(actual, expected)
    if mismatches:
        _fail(
            str(receipt),
            "receipt does not match current repository state",
            f"mismatches={mismatches}, expected_tree={expected.tree}, "
            f"actual_tree={actual.tree}",
        )
    typer.echo(f"operation=verify gate={gate.value} receipt={receipt} result=passed")


class ForeignMemberSource(BaseModel):
    """Private routing to original authorities, not a validation attestation."""

    model_config = ConfigDict(frozen=True, extra="forbid")
    batch: str
    original: str
    branch: str
    worktree: Path
    common: Path
    origin: str
    base: str
    receipt_sha256: str

    def authority(self) -> Path:
        if _common_directory(self.worktree) != self.common:
            raise ValueError("foreign source common directory changed")
        if _git_output(self.worktree, "branch", "--show-current") != self.branch:
            raise ValueError("foreign source branch ownership changed")
        record = read_workspace_record(
            workspace_record_path(self.branch, self.worktree)
        )
        if record.base_commit != self.base:
            raise ValueError("foreign source immutable base changed")
        return self.worktree


def foreign_source_path(repository: Path, batch: str, original: str) -> Path:
    _validated_commit_sha(original)
    return (
        _common_directory(repository)
        / "perdura"
        / "batches"
        / quote(batch, safe="")
        / "members"
        / f"{original}.json"
    )


def foreign_member_source(
    repository: Path, original: str
) -> ForeignMemberSource | None:
    _validated_commit_sha(original)
    root = _common_directory(repository) / "perdura" / "batches"
    candidates = tuple(root.glob(f"*/members/{original}.json"))
    sources = tuple(
        ForeignMemberSource.model_validate_json(path.read_text()) for path in candidates
    )
    if any(
        source.original != original
        or path != foreign_source_path(repository, source.batch, original)
        for path, source in zip(candidates, sources, strict=True)
    ):
        raise ValueError(
            f"foreign source routing identity disagrees with its key: {original}"
        )
    if not sources:
        imported = _git_output(
            repository, "for-each-ref", "--format=%(refname)", "refs/perdura/imports/"
        )
        if any(
            reference.endswith("/" + original) for reference in imported.splitlines()
        ):
            raise ValueError(f"foreign source routing is unavailable: {original}")
        return None
    first = sources[0]
    if any(
        item.model_copy(update={"batch": first.batch}) != first for item in sources[1:]
    ):
        raise ValueError(f"ambiguous foreign source routing: {original}")
    return first


if __name__ == "__main__":
    app()
