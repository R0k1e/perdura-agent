"""Perdura-owned execution deviation ledger and human review projections."""

from __future__ import annotations

import argparse
import fcntl
import json
import os
import re
import sys
import tomllib
from collections.abc import Callable, Iterable, Sequence
from datetime import UTC, datetime
from enum import StrEnum
from pathlib import Path, PurePosixPath

from pydantic import BaseModel, ConfigDict, Field, ValidationError, model_validator
from validation.git_command import GitResult, run_git
from validation.repository_manifest import DELIVERY_BRANCH
from validation.repository_modules import repository_module

_IDENTIFIER = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._/-]*$")
# Every batch branch is named `batch/<base>`; delivery reads this prefix here.


_decision_shape = repository_module(".github/ci/checks/check_doc_links.py")
_DECISIONS_DIRECTORY = _decision_shape.DECISIONS_DIRECTORY


class DeviationError(ValueError):
    """The requested deviation operation violates the workflow contract."""


class DeviationClass(StrEnum):
    IMPLEMENTATION_CLARIFICATION = "implementation_clarification"
    SAFE_SUPPORTING_CHANGE = "safe_supporting_change"
    DECISION_REQUIRED = "decision_required"


class ResolutionKind(StrEnum):
    RESOLVED_IN_SPECIFICATION = "resolved_in_specification"
    RESOLVED_IN_DECISION = "resolved_in_decision"
    RESOLVED_IN_ARCHITECTURE = "resolved_in_architecture"
    RESOLVED_IN_TESTS = "resolved_in_tests"
    NO_AUTHORITY_CHANGE = "no_authority_change"
    DEFERRED = "deferred"
    REJECTED = "rejected"


class Event(BaseModel):
    """One strict immutable append-only deviation event."""

    model_config = ConfigDict(frozen=True, extra="forbid", strict=True)

    event: str
    id: str = Field(min_length=1)
    change_id: str = Field(min_length=1)
    member: str = Field(min_length=1)
    at: datetime
    summary: str | None = None
    classification: DeviationClass | None = None
    original_commitment: str | None = None
    action: str | None = None
    impact: str | None = None
    resolution: ResolutionKind | None = None
    targets: tuple[str, ...] = ()
    reason: str | None = None
    implemented: bool | None = None

    @model_validator(mode="after")
    def valid_shape(self) -> Event:
        if (
            _IDENTIFIER.fullmatch(self.id) is None
            or _IDENTIFIER.fullmatch(self.change_id) is None
        ):
            raise ValueError("event identity is invalid")
        if self.event == "discovered":
            required = (
                self.summary,
                self.classification,
                self.original_commitment,
                self.action,
                self.impact,
            )
            if any(value is None for value in required) or self.resolution is not None:
                raise ValueError("discovery fields are invalid")
        elif self.event == "resolved":
            if (
                self.resolution is None
                or self.reason is None
                or self.implemented is None
            ):
                raise ValueError("resolution fields are invalid")
            if any(
                value is not None
                for value in (
                    self.summary,
                    self.classification,
                    self.original_commitment,
                    self.action,
                    self.impact,
                )
            ):
                raise ValueError("resolution carries discovery fields")
        elif self.event == "retracted":
            # A retraction withdraws one standing resolution and says why. It
            # never carries a replacement, so "change my mind" is always two
            # separate records and the new disposition is judged on its own.
            if not self.reason:
                raise ValueError("retraction requires a reason")
            if (
                self.resolution is not None
                or self.implemented is not None
                or self.targets
                or any(
                    value is not None
                    for value in (
                        self.summary,
                        self.classification,
                        self.original_commitment,
                        self.action,
                        self.impact,
                    )
                )
            ):
                raise ValueError("retraction carries resolution or discovery fields")
        else:
            raise ValueError("event kind is invalid")
        return self


class Retraction(BaseModel):
    """One withdrawn resolution, retained so the change of mind stays visible."""

    model_config = ConfigDict(frozen=True, extra="forbid", strict=True)

    at: datetime
    member: str
    reason: str
    retracted_resolution: ResolutionKind
    retracted_at: datetime


class LedgerScope(BaseModel):
    """One ledger a reader reconciles, and whose deviations it judges.

    `origin` is the worktree whose Git common directory holds the ledger, or
    `None` for the reader's own. `members` names the members whose deviations
    are judged and reported; `None` judges every member, which is how a change
    the batch first delivers is reconciled.
    """

    model_config = ConfigDict(frozen=True, extra="forbid", strict=True)

    change_id: str
    origin: Path | None
    members: frozenset[str] | None


class DeviationState(BaseModel):
    """What one deviation identity currently says, and what it used to say."""

    model_config = ConfigDict(frozen=True, extra="forbid", strict=True)

    discovered: Event
    resolved: Event | None = None
    retractions: tuple[Retraction, ...] = ()


def _run_git(
    repository: Path, *arguments: str, input_bytes: bytes | None = None
) -> GitResult:
    return run_git(repository.resolve(), *arguments, input_bytes=input_bytes)


def _git(repository: Path, *arguments: str) -> str:
    completed = _run_git(repository, *arguments)
    if completed.returncode != 0:
        raise DeviationError(
            completed.stderr.strip()
            or f"git {' '.join(arguments)} failed at {repository}"
        )
    return completed.stdout.strip()


def _ledger_root(repository: Path) -> Path:
    common = _git(repository, "rev-parse", "--path-format=absolute", "--git-common-dir")
    return Path(common).resolve() / "perdura-development" / "changes"


def ledger_path(repository: Path, change_id: str) -> Path:
    """Return the sole ledger path shared by all linked worktrees."""
    if _IDENTIFIER.fullmatch(change_id) is None:
        raise DeviationError(f"invalid change identity: {change_id}")
    return _ledger_root(repository) / change_id / "deviations.jsonl"


def checked_out_branch(repository: Path) -> str:
    """Return the branch checked out at `repository`; a detached HEAD has none."""
    try:
        return _git(repository, "symbolic-ref", "--quiet", "--short", "HEAD")
    except DeviationError as error:
        raise DeviationError(f"no branch is checked out at {repository}") from error


def _require_package(repository: Path, change_id: str, branch: str) -> None:
    if not (repository / "changes" / change_id).is_dir():
        raise DeviationError(
            f"change package changes/{change_id}/ is absent from {repository} "
            f"(branch {branch})"
        )


def require_change_workspace(repository: Path, change_id: str, member: str) -> None:
    """Refuse a discovery or resolution from anywhere but the package workspace.

    A change's proposal, approval and implementation live on one branch, so the
    member a deviation names is the branch checked out where its package is. A
    batch is no exception: a resolution follows its decision through numbering,
    so nothing has to be re-resolved where the renamed files are.
    """
    branch = checked_out_branch(repository)
    if member != branch:
        raise DeviationError(
            f"member {member} is not the branch checked out at {repository} "
            f"({branch}); write the ledger from the workspace of the branch "
            "that holds the change package"
        )
    _require_package(repository, change_id, branch)


def member_workspace_registered(repository: Path, member: str) -> bool:
    """Whether any registered worktree of the repository has `member` checked out."""
    listed = _git(repository, "worktree", "list", "--porcelain")
    return f"branch refs/heads/{member}" in listed.splitlines()


def require_resolution_workspace(repository: Path, change_id: str, member: str) -> None:
    """While the member's branch is checked out somewhere, only its own
    workspace resolves its deviations; once none has it, any worktree may."""
    if member_workspace_registered(repository, member):
        require_change_workspace(repository, change_id, member)


def changes_naming_member(repository: Path, member: str) -> tuple[str, ...]:
    """Return every change whose ledger holds a record naming `member`.

    A ledger whose text never contains `member` as a JSON string cannot name
    it and is not parsed, so another change's ledger -- including one written
    under an older event shape -- never decides this member's result. A ledger
    that does contain it is read strictly, and an unreadable one is an error.
    """
    root = _ledger_root(repository)
    if not root.is_dir():
        return ()
    mention = json.dumps(member, ensure_ascii=False)
    named: list[str] = []
    for ledger in sorted(root.rglob("deviations.jsonl")):
        if mention not in ledger.read_text(encoding="utf-8"):
            continue
        change_id = ledger.parent.relative_to(root).as_posix()
        if any(event.member == member for event in _parse_events(ledger, change_id)):
            named.append(change_id)
    return tuple(named)


def _parse_events(target: Path, change_id: str) -> tuple[Event, ...]:
    """Decode the persisted records; a line number names a malformed one."""
    if not target.exists():
        return ()
    events: list[Event] = []
    for number, line in enumerate(
        target.read_text(encoding="utf-8").splitlines(), start=1
    ):
        try:
            event = Event.model_validate_json(line)
        except ValidationError as error:
            raise DeviationError(
                f"invalid deviation event at line {number}: {error}"
            ) from error
        if event.change_id != change_id:
            raise DeviationError(
                f"deviation event at line {number} belongs to another change"
            )
        events.append(event)
    return tuple(events)


def _retraction(withdrawn: Event, event: Event) -> Retraction:
    resolution = withdrawn.resolution
    reason = event.reason
    if resolution is None or reason is None:
        raise DeviationError(f"retraction record is incomplete: {event.id}")
    return Retraction(
        at=event.at,
        member=event.member,
        reason=reason,
        retracted_resolution=resolution,
        retracted_at=withdrawn.at,
    )


def reduce_events(
    repository: Path,
    events: Iterable[Event],
    *,
    judged_members: frozenset[str] | None,
    judged_ids: frozenset[str] | None = None,
) -> tuple[DeviationState, ...]:
    """Reduce one ordered event stream to states, or refuse it.

    The stream's structure is checked whole. Resolutions are judged against
    the tree, and states returned, only for the deviations whose member is in
    `judged_members` (every member when it is `None`) and, when `judged_ids`
    is given, whose identity it names: a record a member reconciled when its
    change was delivered is not judged again against a tree a later delivery
    changed.

    This is the sole legality authority over a deviation ledger. The reader
    applies it to the persisted records and the writer applies it to those
    records plus the candidate it is about to append, so a stream the reader
    would refuse can never be written in the first place.

    A retraction withdraws one resolution and returns its deviation to
    pending. It removes rather than converts: whatever resolution is left
    standing is judged here on its own terms, so retracting cannot make an
    illegal disposition legal however often it is repeated. Only a resolution
    can be retracted; a discovery cannot, because ``rejected`` already states
    that a discovery does not belong to the delivered change, and erasing the
    record that something was found is the one thing an audit cannot afford.

    Retractions are applied before any disposition is judged, and each one
    withdraws the earliest resolution for its deviation that is still
    standing. Both properties are what makes this a repair path rather than
    another way to write: a ledger already holding a resolution its own loader
    refuses raises on that record before a later retraction is ever reached if
    the two are judged in one pass, so the escape hatch could not open the
    door it exists for. Ordering by earliest is exact where it matters,
    because only a ledger written before this rule can hold more than one
    resolution at a time, and there the wrong record is always the earlier one.
    """
    states: list[DeviationState] = []
    for state in reduce_structure(events):
        discovered = state.discovered
        if judged_members is not None and discovered.member not in judged_members:
            continue
        if judged_ids is not None and discovered.id not in judged_ids:
            continue
        if state.resolved is not None:
            _validate_resolution(repository, discovered, state.resolved)
        states.append(state)
    return tuple(states)


def reduce_structure(events: Iterable[Event]) -> tuple[DeviationState, ...]:
    """Every deviation's state, having checked the stream's structure only.

    Nothing is judged against a tree here; `reduce_events` adds that for the
    deviations it is asked about.
    """
    discoveries: dict[str, Event] = {}
    standing: dict[str, list[Event]] = {}
    withdrawn: dict[str, list[Retraction]] = {}
    for event in events:
        if event.event == "discovered":
            if event.id in discoveries:
                raise DeviationError(f"duplicate deviation discovery: {event.id}")
            discoveries[event.id] = event
            standing[event.id] = []
            withdrawn[event.id] = []
            continue
        discovered = discoveries.get(event.id)
        if discovered is None:
            raise DeviationError(
                f"deviation {event.event} before discovery: {event.id}"
            )
        stage = "retraction" if event.event == "retracted" else "resolution"
        if event.member != discovered.member:
            raise DeviationError(f"deviation member changed during {stage}: {event.id}")
        if event.event == "retracted":
            if not standing[event.id]:
                raise DeviationError(f"no standing resolution to retract: {event.id}")
            withdrawn[event.id].append(_retraction(standing[event.id].pop(0), event))
            continue
        standing[event.id].append(event)
    states: list[DeviationState] = []
    for key in sorted(discoveries):
        current = standing[key]
        if len(current) > 1:
            raise DeviationError(f"duplicate deviation resolution: {key}")
        states.append(
            DeviationState(
                discovered=discoveries[key],
                resolved=current[0] if current else None,
                retractions=tuple(withdrawn[key]),
            )
        )
    return tuple(states)


def _encoded(event: Event) -> bytes:
    encoded = event.model_dump_json(exclude_none=True).encode() + b"\n"
    if len(encoded) > 65_536:
        raise DeviationError("deviation event exceeds the atomic record bound")
    return encoded


def _write_locked(descriptor: int, events: Iterable[Event]) -> None:
    for event in events:
        encoded = _encoded(event)
        if os.write(descriptor, encoded) != len(encoded):
            raise DeviationError("deviation event append was incomplete")
    os.fsync(descriptor)


def append_event(
    repository: Path, event: Event, *, expected_resolution: Event | None = None
) -> Path:
    """Append one event, having proven the deviation it writes still loads.

    A write judges only its own deviation, against the whole stream's
    structure: an invalid entry elsewhere in the ledger is reported by
    `status` and `final` and never blocks this write. A resolution of a
    deviation whose standing resolution the tree refuses -- a legacy deferral
    to a file, for instance -- replaces it: the invalid one is retracted by
    the same append, so the repair path is the ordinary `resolve`.
    """
    target = ledger_path(repository, event.change_id)
    target.parent.mkdir(parents=True, exist_ok=True)
    _encoded(event)
    descriptor = os.open(target, os.O_APPEND | os.O_CREAT | os.O_WRONLY, 0o600)
    try:
        # The exclusive lock spans the trial and the write, so a concurrent
        # writer cannot slip a record between them and make both candidates
        # individually legal but jointly unreadable.
        fcntl.flock(descriptor, fcntl.LOCK_EX)
        persisted = _parse_events(target, event.change_id)
        if expected_resolution is not None:
            standing = next(
                (
                    state.resolved
                    for state in reduce_structure(persisted)
                    if state.discovered.id == event.id
                ),
                None,
            )
            if standing != expected_resolution:
                raise DeviationError(
                    f"standing resolution moved: {event.change_id}/{event.id}; "
                    "rescan before retiring its targets"
                )
        written = (*_replaced_resolution(repository, persisted, event), event)
        reduce_events(
            repository,
            (*persisted, *written),
            judged_members=None,
            judged_ids=frozenset({event.id}),
        )
        _write_locked(descriptor, written)
    finally:
        os.close(descriptor)
    return target


def _replaced_resolution(
    repository: Path, persisted: Sequence[Event], event: Event
) -> tuple[Event, ...]:
    """The retraction a resolution writes first when it replaces an invalid one."""
    if event.event != "resolved":
        return ()
    standing = next(
        (
            state
            for state in reduce_structure(persisted)
            if state.discovered.id == event.id
        ),
        None,
    )
    if standing is None or standing.resolved is None:
        return ()
    try:
        _validate_resolution(repository, standing.discovered, standing.resolved)
    except DeviationError as refusal:
        return (
            Event(
                event="retracted",
                id=event.id,
                change_id=event.change_id,
                member=event.member,
                at=event.at,
                reason=f"replaced by a valid resolution; the standing one is refused: {refusal}",
            ),
        )
    return ()


def read_states(
    repository: Path,
    change_id: str,
    *,
    origin: Path | None = None,
    judged_members: frozenset[str] | None = None,
) -> tuple[DeviationState, ...]:
    target = ledger_path(repository if origin is None else origin, change_id)
    if not target.exists():
        return ()
    with target.open("rb") as handle:
        fcntl.flock(handle.fileno(), fcntl.LOCK_SH)
        return reduce_events(
            repository,
            _parse_events(target, change_id),
            judged_members=judged_members,
        )


def deleted_authorities(repository: Path, base: str) -> frozenset[str]:
    """Absent files and directories removed by this member's own commits."""
    retained: set[PurePosixPath] = set()
    for raw_path in _git(
        repository, "ls-tree", "-r", "-z", "--name-only", "HEAD"
    ).split("\0"):
        if raw_path:
            path = PurePosixPath(raw_path)
            retained.update((path, *path.parents))
    deleted = _git(
        repository,
        "log",
        "--first-parent",
        "--no-merges",
        "--format=",
        "--name-only",
        "--diff-filter=D",
        "--no-renames",
        f"{base}..HEAD",
    )
    authorities: set[str] = set()
    for raw_path in deleted.splitlines():
        if not raw_path:
            continue
        path = PurePosixPath(raw_path)
        for candidate in (path, *path.parents):
            if str(candidate) != "." and candidate not in retained:
                authorities.add(candidate.as_posix())
    return frozenset(authorities)


def _missing_targets(repository: Path, resolved: Event) -> tuple[str, ...]:
    return tuple(
        target
        for target in resolved.targets
        if not (repository / current_target(repository, target)).exists()
    )


def stranded_resolutions(repository: Path, base: str) -> tuple[DeviationState, ...]:
    """Standing resolutions affected by this member's deleted authorities.

    Only relevant ledgers are parsed, so unrelated legacy shapes do not
    decide this member's readiness. Relevant unreadable ledgers fail closed.
    """
    authorities = deleted_authorities(repository, base)
    if not authorities:
        return ()
    mentions = tuple(json.dumps(path)[:-1] for path in authorities)
    affected: list[DeviationState] = []
    root = _ledger_root(repository)
    for ledger in sorted(root.rglob("deviations.jsonl")):
        with ledger.open("rb") as handle:
            fcntl.flock(handle.fileno(), fcntl.LOCK_SH)
            content = handle.read().decode("utf-8")
            if not any(mention in content for mention in mentions):
                continue
            change = ledger.parent.relative_to(root).as_posix()
            states = reduce_structure(_parse_events(ledger, change))
        for state in states:
            resolved = state.resolved
            if resolved is None or resolved.resolution == ResolutionKind.DEFERRED:
                continue
            missing = _missing_targets(repository, resolved)
            if any(
                target == authority or target.startswith(f"{authority}/")
                for target in missing
                for authority in authorities
            ):
                affected.append(state)
    return tuple(affected)


def retirement_errors(repository: Path, base: str) -> tuple[str, ...]:
    """Actionable member refusals for unresolved deletion responsibility."""
    return tuple(
        f"resolution targets retired without reconciliation: "
        f"{state.discovered.change_id}/{state.discovered.id}: "
        f"{', '.join(_missing_targets(repository, state.resolved))}; "
        "use deviation_ledger.py retire from the approved deleting package"
        for state in stranded_resolutions(repository, base)
        if state.resolved is not None
    )


def retire_targets(
    repository: Path,
    change_id: str,
    member: str,
    authority: str,
    direction: str,
    *,
    check: bool,
) -> dict[str, object]:
    """Retire obsolete resolutions from their approved deleting workspace."""
    require_change_workspace(repository, change_id, member)
    approval_view(repository, change_id)
    prefix = PurePosixPath("changes") / change_id / "specs"
    path = PurePosixPath(authority)
    if (
        path.parent != prefix
        or path.suffix != ".toml"
        or ".." in path.parts
        or not direction.strip()
    ):
        raise DeviationError(
            "retirement requires its approved specification and owner direction"
        )
    # Read the committed approval: an uncommitted draft cannot grant a write
    # exception to another member's standing resolution.
    approval_view(repository, change_id, commit="HEAD")
    review = tomllib.loads(
        _git(repository, "show", f"HEAD:changes/{change_id}/review.toml")
    )["review"]
    specification = tomllib.loads(_git(repository, "show", f"HEAD:{authority}"))[
        "specification"
    ]
    if (
        review.get("status") != "approved"
        or review.get("implementation_authorized") is not True
        or specification.get("status") != "approved"
        or specification.get("implementation_authorized") is not True
    ):
        raise DeviationError("retirement package and specification must be approved")
    receipts = repository_module(
        "tools/perdura_development/scripts/validation/validation_receipt.py"
    )
    base = receipts.workspace_base(repository)
    if not deleted_authorities(repository, base):
        raise DeviationError(
            "member has no committed authority deletion since its recorded base"
        )
    states = stranded_resolutions(repository, base)
    rows: list[dict[str, object]] = []
    for state in states:
        previous = state.resolved
        if previous is None:
            raise DeviationError("retirement candidate has no standing resolution")
        missing = _missing_targets(repository, previous)
        retained = tuple(target for target in previous.targets if target not in missing)
        event = Event(
            event="resolved",
            id=state.discovered.id,
            change_id=state.discovered.change_id,
            member=state.discovered.member,
            at=datetime.now(UTC),
            resolution=ResolutionKind.NO_AUTHORITY_CHANGE,
            targets=tuple(dict.fromkeys((authority, *retained))),
            reason=(
                f"Authority retired by changes/{change_id} ({member}). "
                f"Owner direction: {direction}. Retired targets: {', '.join(missing)}. "
                "Existing targets are retained; this records evidence retirement, "
                "not a new implementation of the historical discovery."
            ),
            implemented=False,
        )
        _validate_resolution(repository, state.discovered, event)
        if not check:
            append_event(repository, event, expected_resolution=previous)
        rows.append(
            {
                "change": event.change_id,
                "id": event.id,
                "retired_targets": missing,
                "retained_targets": retained,
            }
        )
    return {
        "status": "checked" if check else "retired",
        "deleting_change": change_id,
        "row_count": len(rows),
        "rows": rows,
    }


def reconciliation_summary(
    repository: Path, scopes: tuple[LedgerScope, ...]
) -> dict[str, object]:
    changes: list[dict[str, object]] = []
    pending: list[str] = []
    count = 0
    retraction_count = 0
    extra_work: list[str] = []
    unfinished_work: list[str] = []
    authority_updates: set[str] = set()
    for scope in sorted(
        set(scopes),
        key=lambda item: (item.change_id, str(item.origin), sorted(item.members or ())),
    ):
        change_id = scope.change_id
        rows: list[dict[str, object]] = []
        for state in read_states(
            repository,
            change_id,
            origin=scope.origin,
            judged_members=scope.members,
        ):
            discovered = state.discovered
            resolved = state.resolved
            count += 1
            retraction_count += len(state.retractions)
            if resolved is None:
                pending.append(f"{change_id}/{discovered.id}")
            else:
                targets = [
                    current_target(repository, item) for item in resolved.targets
                ]
                authority_updates.update(targets)
                if resolved.resolution == ResolutionKind.DEFERRED:
                    unfinished_work.append(f"{change_id}/{discovered.id}")
            rows.append(
                {
                    "id": discovered.id,
                    "summary": discovered.summary,
                    "classification": discovered.classification,
                    "member": discovered.member,
                    "resolution": resolved.resolution if resolved else "pending",
                    "targets": (
                        [current_target(repository, item) for item in resolved.targets]
                        if resolved
                        else []
                    ),
                    "reason": resolved.reason if resolved else "",
                    "retractions": [
                        item.model_dump(mode="json") for item in state.retractions
                    ],
                }
            )
            if discovered.classification == DeviationClass.SAFE_SUPPORTING_CHANGE:
                extra_work.append(f"{change_id}/{discovered.id}")
        changes.append(
            {
                "change_id": change_id,
                "members": None if scope.members is None else sorted(scope.members),
                "deviations": rows,
            }
        )
    if pending:
        raise DeviationError(f"unresolved deviations: {', '.join(pending)}")
    return {
        "changes": changes,
        "deviation_count": count,
        "retraction_count": retraction_count,
        "extra_work": extra_work,
        "unfinished_work": unfinished_work,
        "authority_updates": sorted(authority_updates),
    }


def _package_reader(
    repository: Path, change_id: str, commit: str | None
) -> tuple[Callable[[str], str], tuple[str, ...]]:
    """Read one change package from the working tree, or from a commit's tree.

    Returns a reader of a package-relative file and the package's
    specification file names in order.
    """
    if commit is None:
        change = repository.resolve() / "changes" / change_id

        def read_working(relative: str) -> str:
            return (change / relative).read_text(encoding="utf-8")

        names = tuple(
            path.relative_to(change).as_posix()
            for path in sorted((change / "specs").glob("*.toml"))
        )
        return read_working, names
    prefix = f"changes/{change_id}"

    def read_committed(relative: str) -> str:
        completed = _run_git(repository, "show", f"{commit}:{prefix}/{relative}")
        if completed.returncode != 0:
            raise OSError(
                completed.stderr.strip() or f"{prefix}/{relative} is absent at {commit}"
            )
        return completed.stdout_bytes.decode("utf-8")

    listed = _run_git(repository, "ls-tree", "--name-only", commit, f"{prefix}/specs/")
    names = tuple(
        sorted(
            f"specs/{Path(name).name}"
            for name in listed.stdout.splitlines()
            if name.endswith(".toml")
        )
    )
    return read_committed, names


def approval_view(
    repository: Path, change_id: str, *, commit: str | None = None
) -> dict[str, object]:
    """The approved, implementation-authorized view of one change package.

    Reads the working tree, or the tree of `commit` when one is named, and
    raises `DeviationError` when the package is not approved there.
    """
    read, specification_names = _package_reader(repository, change_id, commit)
    try:
        review = tomllib.loads(read("review.toml"))["review"]
    except (OSError, KeyError, tomllib.TOMLDecodeError) as error:
        raise DeviationError(f"approved Review is unavailable: {error}") from error
    clauses = review.get("clauses")
    if not isinstance(clauses, list):
        raise DeviationError("Review clauses are unavailable")
    outcomes = [
        item.get("statement")
        for item in clauses
        if isinstance(item, dict) and item.get("disposition") == "covered"
    ]
    non_goals = [
        {"statement": item.get("statement"), "reason": item.get("reason")}
        for item in clauses
        if isinstance(item, dict) and item.get("disposition") == "out_of_scope"
    ]
    deferred = [
        item.get("statement")
        for item in clauses
        if isinstance(item, dict) and item.get("disposition") == "deferred"
    ]
    if not outcomes or not all(isinstance(item, str) and item for item in outcomes):
        raise DeviationError("Review commitments are invalid")
    evidence: list[str] = []
    for path in specification_names:
        try:
            specification = tomllib.loads(read(path))["specification"]
        except (OSError, KeyError, tomllib.TOMLDecodeError) as error:
            raise DeviationError(f"Specification is unavailable: {path}") from error
        if (
            specification.get("status") != "approved"
            or specification.get("implementation_authorized") is not True
        ):
            raise DeviationError(
                f"Specification is not implementation-authorized: {path}"
            )
        acceptance = specification.get("acceptance", ())
        if isinstance(acceptance, list):
            evidence.extend(str(item) for item in acceptance)
    return {
        "change_id": change_id,
        "outcomes": outcomes,
        "non_goals": non_goals,
        "deferred": deferred,
        "acceptance": evidence,
        "autonomy": {
            "continue": ["implementation_clarification", "safe_supporting_change"],
            "freeze_affected_work": ["decision_required"],
        },
    }


def current_target(repository: Path, raw_target: str) -> str:
    """The repository path a recorded target names in this tree.

    Batch numbering renames `docs/decisions/ADP-<slug>.md` to
    `ADR-NNNN-<slug>.md` and keeps the slug, so an absent proposal target names
    the one numbered decision holding its slug. Every other target names
    exactly the path it was written with.
    """
    if (repository.resolve() / raw_target).exists():
        return raw_target
    target = PurePosixPath(raw_target)
    named = _decision_shape.DECISION_FILENAME_RE.fullmatch(target.name)
    if (
        target.parent.as_posix() != _DECISIONS_DIRECTORY
        or named is None
        or named.group("kind") != _decision_shape.PROPOSAL_KIND
        or named.group("number") is not None
    ):
        return raw_target
    holders = _decision_shape.numbered_decisions_by_slug(
        repository.resolve() / _DECISIONS_DIRECTORY
    ).get(named.group("slug"), ())
    if len(holders) > 1:
        candidates = ", ".join(f"{_DECISIONS_DIRECTORY}/{name}" for name in holders)
        raise DeviationError(
            f"resolution target {raw_target} was numbered ambiguously: "
            f"its slug is held by {candidates}"
        )
    if not holders:
        return raw_target
    return f"{_DECISIONS_DIRECTORY}/{holders[0]}"


_FOLLOW_UP_TARGET = re.compile(
    r"^changes/(?P<change>[A-Za-z0-9][A-Za-z0-9._-]*)"
    r"(?:#(?P<clause>[A-Za-z0-9][A-Za-z0-9._-]*))?$"
)


class FollowUpState(StrEnum):
    OPEN = "open"
    DELIVERED = "delivered"


def _review_blobs(repository: Path, revisions: Iterable[str]) -> tuple[bytes, ...]:
    """The contents of every `revision:path` object that exists, in one Git call."""
    requests = "".join(f"{revision}\n" for revision in revisions)
    completed = _run_git(
        repository, "cat-file", "--batch", input_bytes=requests.encode()
    )
    if completed.returncode != 0:
        raise DeviationError(completed.stderr.strip())
    output = completed.stdout_bytes
    blobs: list[bytes] = []
    offset = 0
    while offset < len(output):
        header_end = output.index(b"\n", offset)
        header = output[offset:header_end].split()
        offset = header_end + 1
        if len(header) == 3 and header[1] == b"blob":
            size = int(header[2])
            blobs.append(output[offset : offset + size])
            offset += size + 1
    return tuple(blobs)


def _last_delivered_commit(repository: Path, path: str) -> str | None:
    """The last `origin/product` commit that holds `path`: one that wrote it."""
    completed = _run_git(
        repository,
        "log",
        "-1",
        "--format=%H",
        "--diff-filter=AM",
        DELIVERY_BRANCH,
        "--",
        path,
    )
    if completed.returncode != 0:
        return None
    return completed.stdout.strip() or None


def _declared_clauses(review: bytes) -> frozenset[str]:
    try:
        parsed = tomllib.loads(review.decode("utf-8"))
    except (UnicodeDecodeError, tomllib.TOMLDecodeError):
        return frozenset()
    clauses = parsed.get("review", {}).get("clauses", [])
    return frozenset(
        str(clause["id"])
        for clause in clauses
        if isinstance(clause, dict) and "id" in clause
    )


def follow_up_target(
    repository: Path, deferring_change: str, target: str, judging_ref: str = "HEAD"
) -> FollowUpState:
    """Check one deferral target and report whether its follow-up is delivered.

    The target is `changes/<change-id>` or `changes/<change-id>#<CLAUSE-ID>`,
    names a change other than the deferring one, and some commit holds that
    change's `review.toml`: the judging tree, a local branch, or the last
    `origin/product` commit holding it, which keeps a delivered package that
    later left the tree verifiable. The clause form also requires that review
    to declare the clause. Only Git objects are read.
    """
    match = _FOLLOW_UP_TARGET.fullmatch(target)
    if match is None:
        raise DeviationError(
            f"deferral target {target} is not changes/<change-id> or "
            "changes/<change-id>#<CLAUSE-ID>"
        )
    change = match.group("change")
    if change == deferring_change:
        raise DeviationError(f"deferral target {target} names the deferring change")
    review = f"changes/{change}/review.toml"
    delivered = _last_delivered_commit(repository, review)
    branches = _git(repository, "for-each-ref", "--format=%(refname)", "refs/heads/")
    revisions = (
        judging_ref,
        *branches.splitlines(),
        *(() if delivered is None else (delivered,)),
    )
    blobs = _review_blobs(
        repository, (f"{revision}:{review}" for revision in revisions)
    )
    if not blobs:
        raise DeviationError(f"deferral target {target}: no commit holds {review}")
    clause = match.group("clause")
    if clause is not None and not any(
        clause in _declared_clauses(blob) for blob in blobs
    ):
        raise DeviationError(
            f"deferral target {target}: {review} declares no clause {clause}"
        )
    return FollowUpState.OPEN if delivered is None else FollowUpState.DELIVERED


def _validate_deferral(
    repository: Path, discovered: Event, resolved: Event, judging_ref: str = "HEAD"
) -> FollowUpState:
    if len(resolved.targets) != 1:
        raise DeviationError(
            f"a deferral names exactly one follow-up target: {resolved.id}"
        )
    return follow_up_target(
        repository, discovered.change_id, resolved.targets[0], judging_ref
    )


def _validate_resolution(repository: Path, discovered: Event, resolved: Event) -> None:
    if resolved.resolution is None:
        raise DeviationError(f"resolution is absent: {resolved.id}")
    if resolved.resolution == ResolutionKind.DEFERRED:
        _validate_deferral(repository, discovered, resolved)
    else:
        _validate_authority_targets(repository, resolved)
    if (
        discovered.classification == DeviationClass.DECISION_REQUIRED
        and resolved.implemented is True
    ):
        if resolved.resolution not in {
            ResolutionKind.RESOLVED_IN_SPECIFICATION,
            ResolutionKind.RESOLVED_IN_DECISION,
        }:
            raise DeviationError(
                f"decision-required deviation was implemented without authority: {resolved.id}"
            )


def _validate_authority_targets(repository: Path, resolved: Event) -> None:
    target_required = resolved.resolution in {
        ResolutionKind.RESOLVED_IN_SPECIFICATION,
        ResolutionKind.RESOLVED_IN_DECISION,
        ResolutionKind.RESOLVED_IN_ARCHITECTURE,
        ResolutionKind.RESOLVED_IN_TESTS,
    }
    if target_required and not resolved.targets:
        raise DeviationError(f"resolution requires an authority target: {resolved.id}")
    for raw_target in resolved.targets:
        target = PurePosixPath(raw_target)
        if target.is_absolute() or ".." in target.parts or str(target) in {"", "."}:
            raise DeviationError(
                f"resolution target is not repository-relative: {raw_target}"
            )
        current = current_target(repository, raw_target)
        path = repository.resolve() / current
        if not path.exists():
            raise DeviationError(f"resolution target is absent: {raw_target}")
        if resolved.resolution == ResolutionKind.RESOLVED_IN_DECISION:
            content = path.read_text(encoding="utf-8")
            if (
                not current.startswith(f"{_DECISIONS_DIRECTORY}/")
                or "Status: Accepted" not in content
            ):
                raise DeviationError(
                    f"decision resolution target is not accepted: {current}"
                )


class FollowUp(BaseModel):
    """One standing deferral and the state of the follow-up it names."""

    model_config = ConfigDict(frozen=True, extra="forbid", strict=True)

    change: str
    id: str
    summary: str
    target: str
    state: FollowUpState


class InvalidDeferral(BaseModel):
    """One standing deferral whose target fails the follow-up rule."""

    model_config = ConfigDict(frozen=True, extra="forbid", strict=True)

    change: str
    id: str
    targets: tuple[str, ...]
    reason: str

    @property
    def deviation(self) -> str:
        return f"{self.change}/{self.id}"


class OpenDeviations(BaseModel):
    """Every open deviation of every ledger, as `final` judges them."""

    model_config = ConfigDict(frozen=True, extra="forbid", strict=True)

    pending: tuple[str, ...]
    invalid_deferrals: tuple[InvalidDeferral, ...]
    follow_ups: tuple[FollowUp, ...]
    in_flight: int
    unreadable: tuple[str, ...] = ()


def _changes_in(repository: Path, revision: str) -> frozenset[str]:
    completed = _run_git(
        repository, "ls-tree", "-d", "--name-only", revision, "changes/"
    )
    if completed.returncode != 0:
        return frozenset()
    return frozenset(
        PurePosixPath(line).name for line in completed.stdout.splitlines() if line
    )


def _delivered_changes(repository: Path) -> frozenset[str]:
    """Every change whose package some `origin/product` commit held."""
    completed = _run_git(
        repository, "log", "--format=", "--name-only", DELIVERY_BRANCH, "--", "changes/"
    )
    if completed.returncode != 0:
        return frozenset()
    return frozenset(
        PurePosixPath(line).parts[1]
        for line in completed.stdout.splitlines()
        if len(PurePosixPath(line).parts) > 2
    )


def open_deviations(
    repository: Path, judging_ref: str, admitted: tuple[str, ...]
) -> OpenDeviations:
    """Judge every pending and deferred deviation of every ledger.

    A deviation is in flight when its change is neither delivered (no
    `origin/product` commit held its package) nor carried by one of the
    `admitted` member commits; in-flight deviations are counted, not judged.
    Every other pending deviation is reported, and every other deferral is
    checked against the follow-up rule at `judging_ref`. Other standing
    resolutions are not judged again.
    """
    root = _ledger_root(repository)
    if not root.is_dir():
        return OpenDeviations(
            pending=(), invalid_deferrals=(), follow_ups=(), in_flight=0
        )
    unreadable: list[str] = []
    delivered = _delivered_changes(repository)
    carried = frozenset().union(
        *(_changes_in(repository, commit) for commit in admitted)
    )
    pending: list[str] = []
    invalid: list[InvalidDeferral] = []
    follow_ups: list[FollowUp] = []
    in_flight = 0
    for ledger in sorted(root.rglob("deviations.jsonl")):
        change_id = ledger.parent.relative_to(root).as_posix()
        try:
            with ledger.open("rb") as handle:
                fcntl.flock(handle.fileno(), fcntl.LOCK_SH)
                states = reduce_structure(_parse_events(ledger, change_id))
        except DeviationError as error:
            # A ledger written under an older event shape cannot be read by
            # this model and has no sanctioned writer; it is reported, as it
            # never decides another change's result (`changes_naming_member`).
            # A batch's own ledgers are still read strictly by reconciliation.
            unreadable.append(f"{change_id}: {error}")
            continue
        judged = change_id in delivered or change_id in carried
        for state in states:
            resolved = state.resolved
            open_state = (
                resolved is None or resolved.resolution == ResolutionKind.DEFERRED
            )
            if not open_state:
                continue
            if not judged:
                in_flight += 1
                continue
            discovered = state.discovered
            if resolved is None:
                pending.append(f"{change_id}/{discovered.id}")
                continue
            try:
                follow_up = _validate_deferral(
                    repository, discovered, resolved, judging_ref
                )
            except DeviationError as error:
                invalid.append(
                    InvalidDeferral(
                        change=change_id,
                        id=discovered.id,
                        targets=resolved.targets,
                        reason=str(error),
                    )
                )
                continue
            follow_ups.append(
                FollowUp(
                    change=change_id,
                    id=discovered.id,
                    summary=discovered.summary or "",
                    target=resolved.targets[0],
                    state=follow_up,
                )
            )
    return OpenDeviations(
        pending=tuple(pending),
        invalid_deferrals=tuple(invalid),
        follow_ups=tuple(follow_ups),
        in_flight=in_flight,
        unreadable=tuple(unreadable),
    )


MANIFEST_CHECKOUT = "<repo>"


class PriorState(StrEnum):
    PENDING = "pending"
    DEFERRED = "deferred"


class ManifestRow(BaseModel):
    """One reconciliation a manifest applies to one deviation."""

    model_config = ConfigDict(frozen=True, extra="forbid")

    change: str = Field(min_length=1)
    id: str = Field(min_length=1)
    member: str = Field(min_length=1)
    expected_prior: PriorState
    expected_prior_targets: tuple[str, ...] = ()
    retraction_reason: str | None = None
    resolution: ResolutionKind
    targets: tuple[str, ...] = ()
    reason: str = Field(min_length=1)
    implemented: bool = False
    source: str | None = None
    evidence: str | None = None

    @model_validator(mode="after")
    def consistent(self) -> ManifestRow:
        deferred = self.expected_prior is PriorState.DEFERRED
        if deferred and not self.retraction_reason:
            raise ValueError(f"a deferred row states its retraction reason: {self.id}")
        if not deferred and (self.retraction_reason or self.expected_prior_targets):
            raise ValueError(f"a pending row carries no prior resolution: {self.id}")
        return self

    @property
    def deviation(self) -> str:
        return f"{self.change}/{self.id}"


class Manifest(BaseModel):
    model_config = ConfigDict(frozen=True, extra="forbid")

    schema_version: int
    row: tuple[ManifestRow, ...]


class ManifestRefused(DeviationError):
    """Rows the manifest could not apply; nothing was written."""

    def __init__(self, refused: dict[str, str]) -> None:
        super().__init__(
            "manifest refused: "
            + "; ".join(f"{name}: {reason}" for name, reason in refused.items())
        )
        self.refused = refused


def _row_events(row: ManifestRow, at: datetime) -> tuple[Event, ...]:
    retraction = (
        (
            Event(
                event="retracted",
                id=row.id,
                change_id=row.change,
                member=row.member,
                at=at,
                reason=row.retraction_reason,
            ),
        )
        if row.expected_prior is PriorState.DEFERRED
        else ()
    )
    return (
        *retraction,
        Event(
            event="resolved",
            resolution=row.resolution,
            targets=row.targets,
            reason=row.reason,
            implemented=row.implemented,
            id=row.id,
            change_id=row.change,
            member=row.member,
            at=at,
        ),
    )


def _row_refusal(
    repository: Path, row: ManifestRow, state: DeviationState | None
) -> str | None:
    if state is None:
        return "no such discovery"
    if state.discovered.member != row.member:
        return f"the discovery's member is {state.discovered.member}"
    resolved = state.resolved
    if row.expected_prior is PriorState.PENDING and resolved is not None:
        return f"expected pending, found {resolved.resolution}"
    if row.expected_prior is PriorState.DEFERRED and (
        resolved is None
        or resolved.resolution != ResolutionKind.DEFERRED
        or resolved.targets != row.expected_prior_targets
    ):
        found = (
            "pending"
            if resolved is None
            else f"{resolved.resolution} {resolved.targets}"
        )
        return f"expected deferred {row.expected_prior_targets}, found {found}"
    if member_workspace_registered(repository, row.member):
        return "the member's workspace is registered; resolve it there"
    return None


def reconcile_manifest(
    repository: Path, manifest: Path, *, check: bool
) -> dict[str, object]:
    """Apply a manifest of retractions and resolutions, all or nothing.

    Every row is checked first: its discovery exists, its member is the
    discovery's, its deviation is in the expected prior state, its member has
    no registered workspace, and its resolution is legal. Only when every row
    passes are the events appended, retraction before resolution, while every
    affected ledger is locked. `check` validates and writes nothing.
    """
    try:
        parsed = Manifest.model_validate(
            tomllib.loads(manifest.read_text(encoding="utf-8"))
        )
    except (OSError, tomllib.TOMLDecodeError, ValidationError) as error:
        raise DeviationError(f"manifest is unreadable: {error}") from error
    # A member recorded as a checkout path is written with `<repo>` for the
    # main checkout, so the committed manifest names no developer path.
    checkout = str(_ledger_root(repository).parents[2])
    by_change: dict[str, list[ManifestRow]] = {}
    for row in parsed.row:
        located = row.model_copy(
            update={"member": row.member.replace(MANIFEST_CHECKOUT, checkout)}
        )
        by_change.setdefault(row.change, []).append(located)
    at = datetime.now(UTC)
    descriptors: dict[str, int] = {}
    try:
        for change_id in sorted(by_change):
            target = ledger_path(repository, change_id)
            if not target.exists():
                raise ManifestRefused(
                    {row.deviation: "no ledger" for row in by_change[change_id]}
                )
            descriptor = os.open(target, os.O_APPEND | os.O_WRONLY)
            descriptors[change_id] = descriptor
            fcntl.flock(descriptor, fcntl.LOCK_EX)
        refused: dict[str, str] = {}
        planned: dict[str, list[Event]] = {}
        for change_id, rows in sorted(by_change.items()):
            events = list(_parse_events(ledger_path(repository, change_id), change_id))
            states = {state.discovered.id: state for state in reduce_structure(events)}
            seen: set[str] = set()
            for row in rows:
                reason = (
                    "named twice"
                    if row.id in seen
                    else _row_refusal(repository, row, states.get(row.id))
                )
                seen.add(row.id)
                candidate = _row_events(row, at)
                if reason is None:
                    try:
                        _validate_resolution(
                            repository, states[row.id].discovered, candidate[-1]
                        )
                    except DeviationError as error:
                        reason = str(error)
                if reason is not None:
                    refused[row.deviation] = reason
                    continue
                events.extend(candidate)
                planned.setdefault(change_id, []).extend(candidate)
            reduce_structure(events)
        if refused:
            raise ManifestRefused(refused)
        if not check:
            for change_id, events_to_write in planned.items():
                _write_locked(descriptors[change_id], events_to_write)
    finally:
        for descriptor in descriptors.values():
            os.close(descriptor)
    resolutions: dict[str, int] = {}
    for row in parsed.row:
        resolutions[row.resolution.value] = resolutions.get(row.resolution.value, 0) + 1
    return {
        "status": "checked" if check else "reconciled",
        "row_count": len(parsed.row),
        "retractions": sum(
            1 for row in parsed.row if row.expected_prior is PriorState.DEFERRED
        ),
        "resolutions": dict(sorted(resolutions.items())),
    }


def _parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser()
    parser.add_argument("--repository", type=Path, default=Path("."))
    commands = parser.add_subparsers(dest="command", required=True)
    approval = commands.add_parser("approval")
    approval.add_argument("--change", required=True)
    record = commands.add_parser("record")
    for name in ("change", "id", "member", "summary", "commitment", "action", "impact"):
        record.add_argument(f"--{name}", required=True)
    record.add_argument(
        "--class", dest="classification", choices=tuple(DeviationClass), required=True
    )
    resolve = commands.add_parser("resolve")
    for name in ("change", "id", "member", "reason"):
        resolve.add_argument(f"--{name}", required=True)
    resolve.add_argument("--resolution", choices=tuple(ResolutionKind), required=True)
    resolve.add_argument("--target", action="append", default=[])
    resolve.add_argument("--implemented", action="store_true")
    retract = commands.add_parser("retract")
    for name in ("change", "id", "member", "reason"):
        retract.add_argument(f"--{name}", required=True)
    reconcile = commands.add_parser("reconcile")
    reconcile.add_argument("--manifest", type=Path, required=True)
    reconcile.add_argument("--check", action="store_true")
    retire = commands.add_parser("retire")
    for name in ("change", "member", "authority", "direction"):
        retire.add_argument(f"--{name}", required=True)
    retire.add_argument("--check", action="store_true")
    status = commands.add_parser("status")
    selection = status.add_mutually_exclusive_group(required=True)
    selection.add_argument("--change", action="append")
    selection.add_argument("--all", dest="all_changes", action="store_true")
    return parser


def _status(
    repository: Path, parsed: argparse.Namespace
) -> tuple[int, dict[str, object]]:
    if not parsed.all_changes:
        return 0, {
            "status": "reconciled",
            **reconciliation_summary(
                repository,
                tuple(
                    LedgerScope(change_id=change_id, origin=None, members=None)
                    for change_id in parsed.change
                ),
            ),
        }
    aggregate = open_deviations(repository, "HEAD", ())
    reconciled = not aggregate.pending and not aggregate.invalid_deferrals
    return (0 if reconciled else 2), {
        "status": "reconciled" if reconciled else "refused",
        **aggregate.model_dump(mode="json"),
    }


def main(arguments: list[str] | None = None) -> int:
    parsed = _parser().parse_args(arguments)
    repository = parsed.repository.resolve()
    code = 0
    try:
        if parsed.command == "approval":
            result = approval_view(repository, parsed.change)
        elif parsed.command == "record":
            require_change_workspace(repository, parsed.change, parsed.member)
            event = Event(
                event="discovered",
                id=parsed.id,
                change_id=parsed.change,
                member=parsed.member,
                at=datetime.now(UTC),
                summary=parsed.summary,
                classification=DeviationClass(parsed.classification),
                original_commitment=parsed.commitment,
                action=parsed.action,
                impact=parsed.impact,
            )
            result = {
                "status": "recorded",
                "ledger": str(append_event(repository, event)),
            }
        elif parsed.command == "resolve":
            require_resolution_workspace(repository, parsed.change, parsed.member)
            event = Event(
                event="resolved",
                id=parsed.id,
                change_id=parsed.change,
                member=parsed.member,
                at=datetime.now(UTC),
                resolution=ResolutionKind(parsed.resolution),
                targets=tuple(parsed.target),
                reason=parsed.reason,
                implemented=parsed.implemented,
            )
            result = {
                "status": "resolved",
                "ledger": str(append_event(repository, event)),
            }
        elif parsed.command == "retract":
            event = Event(
                event="retracted",
                id=parsed.id,
                change_id=parsed.change,
                member=parsed.member,
                at=datetime.now(UTC),
                reason=parsed.reason,
            )
            result = {
                "status": "retracted",
                "ledger": str(append_event(repository, event)),
            }
        elif parsed.command == "reconcile":
            result = reconcile_manifest(
                repository, parsed.manifest.resolve(), check=parsed.check
            )
        elif parsed.command == "retire":
            result = retire_targets(
                repository,
                parsed.change,
                parsed.member,
                parsed.authority,
                parsed.direction,
                check=parsed.check,
            )
        else:
            code, result = _status(repository, parsed)
    except ManifestRefused as refusal:
        print(
            json.dumps(
                {
                    "schema_version": 1,
                    "status": "refused",
                    "reason": str(refusal),
                    "rows": sorted(refusal.refused),
                },
                sort_keys=True,
            )
        )
        return 2
    except (
        DeviationError,
        OSError,
        KeyError,
        ValidationError,
        tomllib.TOMLDecodeError,
    ) as error:
        print(
            json.dumps(
                {"schema_version": 1, "status": "refused", "reason": str(error)},
                sort_keys=True,
            )
        )
        return 2
    print(json.dumps({"schema_version": 1, **result}, sort_keys=True))
    return code


if __name__ == "__main__":
    sys.exit(main())
