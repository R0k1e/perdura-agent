"""Merging captured/traversed writes and spending the receipt's budget.

``step_write_receipt_budget.py`` keeps
the per-path merged fact (``_ChangedPath``), the checkable-candidate input
shape, and the small pure text-bounding helpers a merged fact's own
``.content()`` needs. This module owns the pipeline built on top of them --
merging the two write sources, matching checkable WorkItems, and spending the
four-pass budget (`RECEIPT-007`) -- and is the one ``decide_record_step_
exit`` imports ``build_step_write_receipt`` from; the docstring on the
declaring module explains why the import direction runs this way.
"""

from __future__ import annotations

from collections import Counter, defaultdict
from pathlib import PurePosixPath

from perdura.abi.execution.file_write_capture import (
    CapturedFileWrite,
    WriteContentCaptureStatus,
)
from perdura.abi.execution.syscall import OperationState
from perdura.abi.execution.workdir import PERDURA_ROOT_RELATIVE
from perdura.abi.execution.workdir_snapshot import (
    WorkdirChange,
    WorkdirChangeKind,
    WorkdirSnapshotDelta,
    workdir_relative_path,
)
from perdura.abi.json import JsonValue
from perdura.kernel.execution.agent_prompt_namespace_rendering import python_literal
from perdura.kernel.execution.captured_write_messages import captured_content_unchanged
from perdura.kernel.execution.run_operation_facts import run_operation_facts
from perdura.kernel.execution.step_write_receipt import (
    DIRECTORY_COUNT_LIMIT,
    DIRECTORY_LISTING_ENTRY_LIMIT,
    DIRECTORY_LISTING_LIMIT,
    FIRST_READ_INPUT_LIMIT,
    RECEIPT_RENDERED_CHARACTER_CAP,
    SAMPLED_FILE_LIMIT,
    StepWriteReceiptBody,
    WriteReceiptCheckableWorkItem,
    WriteReceiptContent,
    WriteReceiptCounts,
    WriteReceiptDirectoryCount,
    WriteReceiptDirectoryListing,
    WriteReceiptEntry,
    WriteReceiptEntryKind,
    WriteReceiptKindCounts,
    WriteReceiptObservationSource,
    WriteReceiptProjection,
)
from perdura.kernel.execution.step_write_receipt_budget import (
    _CAPTURED,
    _NO_DIFF_STATUSES,
    CheckableWorkItemCandidate,
    _ChangedPath,
    _path_fits,
    _sample,
)
from perdura.kernel.execution.step_write_receipt_transform import (
    agent_visible_content,
    agent_visible_directory_listing,
    agent_visible_entry,
    agent_visible_receipt,
)
from perdura.kernel.run.commands import RecordStepExit


def step_changes_files(command: RecordStepExit) -> bool:
    """Whether this Step changed a file in its workspace.

    The same merge `build_step_write_receipt` mints its receipt from, so
    the two cannot disagree about what a changed file is.
    """

    return bool(_merged_changes(command.captured_file_writes, command.workdir_delta))


def build_step_write_receipt(
    command: RecordStepExit,
    operations: OperationState,
    *,
    checkable_work_item_candidates: tuple[CheckableWorkItemCandidate, ...] = (),
) -> StepWriteReceiptBody | None:
    """Zero or one `step.write_receipt` Message for one Step's exit.

    Pure: reads the Command and the already-committed Operation authority, and
    performs no filesystem I/O. A Step that changed no file mints nothing, so
    a Task that reads and thinks pays no context for this at all.

    `operations` answers one question and only one: which of this Step's reads
    no earlier Step of this Task had already made. It is the existing ledger
    every capture already lands in, read here rather than duplicated -- and it
    holds nothing from this batch, because this Step's own captures are
    committed alongside the Message built here.

    `checkable_work_item_candidates` is the caller's own read of live Work
    state (never re-derived here); each candidate is kept, as a bare goal, only
    when its `done_when` actually names one of this Step's own written paths
    (MBX-005/MBX-009's "a contributor whose fact determines no call returns
    nothing", applied at mint time so the guide itself reads no Job state).
    """

    changes = _merged_changes(command.captured_file_writes, command.workdir_delta)
    if not changes:
        return None
    receipt = _assemble(
        changes,
        traversal_truncated=command.workdir_delta.truncated,
        traversal_unavailable=not command.workdir_delta.available,
    )
    first_read, inputs_not_listed = _first_read_inputs(command, operations, receipt)
    return StepWriteReceiptBody(
        receipt=receipt,
        first_read_inputs=first_read,
        inputs_not_listed=inputs_not_listed,
        checkable_work_items=_matching_checkable_work_items(
            checkable_work_item_candidates, receipt
        ),
    )


def _matching_checkable_work_items(
    candidates: tuple[CheckableWorkItemCandidate, ...],
    receipt: WriteReceiptProjection,
) -> tuple[WriteReceiptCheckableWorkItem, ...]:
    """Every candidate whose ``done_when`` names one of this Step's writes.

    A ``WorkRef`` (`kernel/job/work/records.py`) relates a WorkItem to a
    Message or a Handle identity, never to a filesystem path, so there is no
    ref-side text to search; the match is against ``done_when`` alone -- its
    script source and its closed scalar inputs, the two places a path an
    Agent wrote into a check script could actually appear.
    """

    written = tuple(
        entry.path
        for entry in receipt.changed
        if entry.kind is WriteReceiptEntryKind.TEXT
    )
    if not written or not candidates:
        return ()
    return tuple(
        WriteReceiptCheckableWorkItem(goal=candidate.goal)
        for candidate in candidates
        if _candidate_names_a_written_path(candidate, written)
    )


def _candidate_names_a_written_path(
    candidate: CheckableWorkItemCandidate,
    written: tuple[str, ...],
) -> bool:
    haystacks = (candidate.done_when_source,)
    for path in written:
        name = PurePosixPath(path).name
        for haystack in haystacks:
            if path in haystack or (name and name in haystack):
                return True
    return False


def _first_read_inputs(
    command: RecordStepExit,
    operations: OperationState,
    receipt: WriteReceiptProjection,
) -> tuple[tuple[str, ...], int]:
    """The inputs this Step read first, when it also wrote a text product.

    Both halves are required, and neither is a claim of derivation: the
    runtime sees a Step's read set and its write set and never which write
    used which read. What it can say -- and all this says -- is that both
    happened in the one Step.

    "Previously unread" is answered from the Operation authority, where
    the Step exit fold records every capture with its path in
    `SyscallRequest.arguments`. The carried index gives the answer by Run and
    path from committed operations.
    """

    if not command.captured_file_reads or not any(
        entry.kind is WriteReceiptEntryKind.TEXT for entry in receipt.changed
    ):
        return (), 0
    already_read = run_operation_facts(operations).read
    first_read: list[str] = []
    for capture in command.captured_file_reads:
        if (command.run_id, capture.path) in already_read or capture.path in first_read:
            continue
        first_read.append(capture.path)
    fitted: list[str] = []
    not_listed = 0
    for path in first_read:
        relative = _agent_relative_read_path(command.workdir_delta.root, path)
        if not _path_fits(relative):
            not_listed += 1
            continue
        if len(fitted) == FIRST_READ_INPUT_LIMIT:
            not_listed += 1
            continue
        fitted.append(relative)
    return tuple(fitted), not_listed


def _agent_relative_read_path(root: str, absolute_path: str) -> str:
    """State a first-read path relative to ``me.workspace`` or ``me.taskdir``.

    `workdir_relative_path` is the write receipt's own scoping rule, and it
    refuses (returns `None` for) anything under the Task's `.perdura` root --
    correct for a *written* effect, which is never the Agent's when it lands
    there, but a first *read* under that root (`me.taskdir`) is a legitimate
    fact an Agent may want named, so it is resolved here rather than folded
    into a helper whose contract is "this is not the Agent's own effect".
    A path outside both known capability roots -- or one this Step's own
    Command carries no workdir root to test against -- is stated as given,
    left to the byte-length bound every rendered path already carries.
    """

    workdir_relative = workdir_relative_path(root, absolute_path)
    if workdir_relative is not None:
        return f"me.workspace/{workdir_relative}"
    if root:
        candidate = PurePosixPath(absolute_path)
        private_root = PurePosixPath(root) / PERDURA_ROOT_RELATIVE
        if candidate.is_relative_to(private_root):
            remainder = candidate.relative_to(private_root)
            return "me.taskdir" if str(remainder) == "." else f"me.taskdir/{remainder}"
    return absolute_path


def _merged_changes(
    captures: tuple[CapturedFileWrite, ...],
    delta: WorkdirSnapshotDelta,
) -> tuple[_ChangedPath, ...]:
    """Join the two sources into one entry per path.

    The capture side wins where both saw a path, because it is the only one
    that read anything; the traversal's size fills in where a capture has
    none. A path written more than once in a Step is one entry stating that
    Step's net effect: the first capture's before-side and the last capture's
    after-side.

    A path whose captured net effect left its bytes as they were is no
    change: rewriting a file with the content it already held is reported by
    neither source, although the traversal sees its modification time move.

    The receipt's scope is the Task workspace, and `workdir_relative_path` is
    the single place that decides what is in it. A capture outside that scope
    is dropped here rather than reported: the interception layer ledgers
    every write it sees, and some of those are the runtime's own, made on the
    Agent's behalf into roots the Agent does not own. Keeping the two sources
    to one scope is also what lets the counts mean a single thing.
    """

    root = delta.root
    by_path: dict[str, list[CapturedFileWrite]] = defaultdict(list)
    for capture in captures:
        relative = workdir_relative_path(root, capture.path)
        if relative is None:
            continue
        by_path[relative].append(capture)
    traversal_sizes = {
        change.relative_path: change.size_bytes for change in delta.changes
    }
    merged: dict[str, _ChangedPath] = {}
    unchanged: set[str] = set()
    for path, entries in by_path.items():
        if _leaves_content_unchanged(first=entries[0], last=entries[-1]):
            unchanged.add(path)
            continue
        merged[path] = _captured_change(
            path,
            first=entries[0],
            last=entries[-1],
            traversal_size=traversal_sizes.get(path),
        )
    for change in delta.changes:
        if change.relative_path in merged or change.relative_path in unchanged:
            continue
        merged[change.relative_path] = _traversed_change(change)
    return tuple(
        sorted(
            merged.values(),
            key=lambda entry: (-(entry.size_bytes or 0), entry.path),
        )
    )


def _leaves_content_unchanged(
    *,
    first: CapturedFileWrite,
    last: CapturedFileWrite,
) -> bool:
    """Whether a path's first before-side and last after-side hold the same bytes.

    Raw byte identity decides where both sides carry a digest; otherwise two
    captured texts decide. A side that was absent, a directory, or not
    captured at all states no content, so it never counts as unchanged.
    """

    return captured_content_unchanged(
        before_status=first.before_status,
        before_sha256=first.before_sha256,
        before_text=first.before_text,
        after_status=last.after_status,
        after_sha256=last.after_sha256,
        after_text=last.after_text,
    )


def _captured_change(
    path: str,
    *,
    first: CapturedFileWrite,
    last: CapturedFileWrite,
    traversal_size: int | None,
) -> _ChangedPath:
    after_status = last.after_status
    after_text = last.after_text if after_status is _CAPTURED else None
    before_text = first.before_text if first.before_status is _CAPTURED else None
    kind = _captured_kind(after_status)
    no_diff_reason = _no_diff_reason(first.before_status, after_status)
    size_bytes = (
        len(after_text.encode("utf-8")) if after_text is not None else traversal_size
    )
    return _ChangedPath(
        path=path,
        kind=kind,
        size_bytes=size_bytes,
        observed_by=WriteReceiptObservationSource.CAPTURE,
        no_diff_reason=no_diff_reason,
        before_text=before_text if after_text is not None else None,
        after_text=after_text,
        operation_ids=(last.operation_id,),
    )


_CAPTURED_KINDS = {
    WriteContentCaptureStatus.CAPTURED: WriteReceiptEntryKind.TEXT,
    WriteContentCaptureStatus.ABSENT: WriteReceiptEntryKind.REMOVED,
    WriteContentCaptureStatus.NOT_UTF8: WriteReceiptEntryKind.BINARY,
    WriteContentCaptureStatus.NOT_A_REGULAR_FILE: WriteReceiptEntryKind.DIRECTORY,
    WriteContentCaptureStatus.OVER_THRESHOLD: WriteReceiptEntryKind.UNCAPTURED,
}

_TRAVERSED_KINDS = {
    WorkdirChangeKind.FILE_ADDED: WriteReceiptEntryKind.UNCAPTURED,
    WorkdirChangeKind.FILE_MODIFIED: WriteReceiptEntryKind.UNCAPTURED,
    WorkdirChangeKind.FILE_REMOVED: WriteReceiptEntryKind.REMOVED,
    WorkdirChangeKind.DIRECTORY_ADDED: WriteReceiptEntryKind.DIRECTORY,
    WorkdirChangeKind.DIRECTORY_REMOVED: WriteReceiptEntryKind.REMOVED,
}


def _captured_kind(
    after_status: WriteContentCaptureStatus | None,
) -> WriteReceiptEntryKind:
    if after_status is None:
        # A ledger flushed to the Host always carries a resolved after-side
        # (`_validated_captured_file_writes` refuses otherwise). Nothing was
        # read here either way, and that is what the entry says.
        return WriteReceiptEntryKind.UNCAPTURED
    return _CAPTURED_KINDS[after_status]


def _no_diff_reason(
    before_status: WriteContentCaptureStatus,
    after_status: WriteContentCaptureStatus | None,
) -> WriteContentCaptureStatus | None:
    if after_status in _NO_DIFF_STATUSES:
        return after_status
    if before_status in _NO_DIFF_STATUSES:
        return before_status
    return None


def _traversed_change(change: WorkdirChange) -> _ChangedPath:
    return _ChangedPath(
        path=change.relative_path,
        kind=_TRAVERSED_KINDS[change.kind],
        size_bytes=change.size_bytes,
        observed_by=WriteReceiptObservationSource.TRAVERSAL,
    )


def _assemble(
    changes: tuple[_ChangedPath, ...],
    *,
    traversal_truncated: bool,
    traversal_unavailable: bool,
) -> WriteReceiptProjection:
    """Spend the budget in the four declared passes, whole elements only.

    Every cost is counted in the characters of the Python literal the Mailbox
    renders the Agent-visible receipt as. The budget is the cap minus a
    worst-case envelope: the receipt with every list present and empty, every
    counter at the largest value it could take, and every flag stated. Because
    each of those can only shrink, the finished receipt is never larger than
    the envelope plus the elements it admitted, and the arithmetic below is a
    bound rather than an estimate.
    """

    fitting = tuple(change for change in changes if _path_fits(change.path))
    oversized = len(changes) - len(fitting)
    counts = _counts(changes)
    contents = _content_candidates(fitting)
    listings = _listings(fitting)
    envelope: JsonValue = {
        **agent_visible_receipt(
            WriteReceiptProjection(
                counts=counts,
                paths_not_listed=len(changes),
                listings_not_listed=len(listings),
                samples_not_listed=len(changes),
                truncated=True,
                traversal_unavailable=True,
            )
        ),
        "changed": [],
        "directories": [],
        "content": [],
    }
    budget = RECEIPT_RENDERED_CHARACTER_CAP - _rendered_size(envelope)
    spent = 0
    capped = False

    listed: list[WriteReceiptEntry] = []
    for change in fitting:
        entry = change.entry()
        cost = _element_cost(agent_visible_entry(entry))
        if spent + cost > budget:
            capped = True
            break
        listed.append(entry)
        spent += cost

    shown: list[WriteReceiptDirectoryListing] = []
    if not capped:
        for listing in listings:
            cost = _element_cost(agent_visible_directory_listing(listing))
            if spent + cost > budget:
                capped = True
                break
            shown.append(listing)
            spent += cost

    carried: list[WriteReceiptContent] = []
    if not capped:
        for candidate in contents:
            remaining = budget - spent
            oversized_diff = candidate.before_text is not None and (
                len(candidate.before_text) + len(candidate.after_text or "") > remaining
            )
            # Avoid rendering whole captured sides that cannot fit even before
            # escaping. The same bounded after-side sample handles an escaped
            # literal whose actual cost exceeds the remaining budget below.
            content = None if oversized_diff else candidate.content()
            if oversized_diff or (
                content is not None
                and _element_cost(agent_visible_content(content)) > remaining
            ):
                capped = True
                content = (
                    WriteReceiptContent(
                        path=candidate.path, sample=_sample(candidate.after_text)
                    )
                    if candidate.after_text is not None
                    else None
                )
            if content is None:
                continue
            cost = _element_cost(agent_visible_content(content))
            if cost > remaining:
                capped = True
                continue
            carried.append(content)
            spent += cost

    return WriteReceiptProjection(
        counts=counts,
        changed=tuple(listed),
        paths_not_listed=oversized + (len(fitting) - len(listed)),
        directories=tuple(shown),
        listings_not_listed=len(listings) - len(shown),
        content=tuple(carried),
        samples_not_listed=len(changes) - len(carried),
        truncated=capped or traversal_truncated,
        traversal_unavailable=traversal_unavailable,
    )


def _counts(changes: tuple[_ChangedPath, ...]) -> WriteReceiptCounts:
    kinds = Counter(change.kind for change in changes)
    directories = Counter(_parent_directory(change.path) for change in changes)
    ranked = sorted(directories.items(), key=lambda item: (-item[1], item[0]))
    return WriteReceiptCounts(
        changed_total=len(changes),
        by_kind=WriteReceiptKindCounts(
            text=kinds[WriteReceiptEntryKind.TEXT],
            binary=kinds[WriteReceiptEntryKind.BINARY],
            removed=kinds[WriteReceiptEntryKind.REMOVED],
            directory=kinds[WriteReceiptEntryKind.DIRECTORY],
            uncaptured=kinds[WriteReceiptEntryKind.UNCAPTURED],
        ),
        by_directory=tuple(
            WriteReceiptDirectoryCount(directory=directory, changed=changed)
            for directory, changed in ranked[:DIRECTORY_COUNT_LIMIT]
        ),
        directories_total=len(ranked),
        directories_not_counted=max(len(ranked) - DIRECTORY_COUNT_LIMIT, 0),
    )


def _listings(
    changes: tuple[_ChangedPath, ...],
) -> tuple[WriteReceiptDirectoryListing, ...]:
    """One listing per directory this Step wrote into in bulk.

    "In bulk" is more than one changed path under the same directory: a
    directory that received a single file is already fully described by that
    file's own entry, and a listing for it would be the same fact spelled
    twice.
    """

    grouped: dict[str, list[str]] = defaultdict(list)
    for change in changes:
        grouped[_parent_directory(change.path)].append(PurePosixPath(change.path).name)
    ranked = sorted(
        ((directory, names) for directory, names in grouped.items() if len(names) > 1),
        key=lambda item: (-len(item[1]), item[0]),
    )
    return tuple(
        WriteReceiptDirectoryListing(
            directory=directory,
            entries=tuple(sorted(names)[:DIRECTORY_LISTING_ENTRY_LIMIT]),
            entries_total=len(names),
        )
        for directory, names in ranked[:DIRECTORY_LISTING_LIMIT]
    )


def _content_candidates(
    changes: tuple[_ChangedPath, ...],
) -> tuple[_ChangedPath, ...]:
    """At most five files whose content the runtime actually read, largest first.

    The selector is total and consults nothing but size: never the task
    description, never a WorkItem goal, never any other prose, because a
    selector that reads prose makes the receipt's completeness a property of
    how the user happened to phrase something. `changes` already arrives in
    descending byte size, so this is a prefix of that order and stays one.
    """

    readable = tuple(change for change in changes if change.after_text is not None)
    return readable[:SAMPLED_FILE_LIMIT]


def _parent_directory(path: str) -> str:
    parent = str(PurePosixPath(path).parent)
    return parent if parent not in {"", "."} else "."


def _element_cost(element: JsonValue) -> int:
    """One element's own rendered characters plus the separator before it."""

    return _rendered_size(element) + len(", ")


def _rendered_size(element: JsonValue) -> int:
    return len(python_literal(element))


__all__ = ["build_step_write_receipt"]
