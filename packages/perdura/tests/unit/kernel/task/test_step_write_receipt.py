"""One Step, one bounded receipt, spent in the order the decision fixes.

Replaces `test_write_diff_messages.py`, whose module is deleted: its per-write
classification cases live on here as the receipt's per-entry classification,
including the created-file case whose assertion used to be that nothing was
projected at all.

The budget-order case is the one built to fail against the plausible wrong
implementation. Rendering entries until the message is full satisfies the
cap and nothing else: its counts may never be reached, its last element is cut
in half, and a reader cannot tell a truncated receipt from a small change set.
Each assertion below names which of those it refuses.
"""

from __future__ import annotations

import ast

import pytest
from helpers.compound_context_facts import observations
from helpers.context_definitions import context_commands
from helpers.long_context_history import LONG_CONTEXT_ID, long_context
from helpers.python_values import python_value_ref
from helpers.runtime_context import runtime_context
from perdura.abi.execution.file_write_capture import (
    FILE_WRITE_OP_OPEN_WRITE,
    FILE_WRITE_OP_RMTREE,
    FILE_WRITE_OP_UNLINK,
    CapturedFileChangeKind,
    CapturedFileWrite,
    WriteContentCaptureStatus,
)
from perdura.abi.execution.workdir_snapshot import (
    WORKDIR_TRAVERSAL_ENTRY_CEILING,
    WorkdirChange,
    WorkdirChangeKind,
    WorkdirSnapshotDelta,
)
from perdura.abi.json import JsonObject
from perdura.abi.notice.message import (
    Message,
    MessageAuthority,
    MessageMeta,
    MessageSourceKind,
    RuntimeMessageSource,
)
from perdura.abi.notice.message_transform import (
    AgentViewContext,
    MessagePresentation,
)
from perdura.kernel.config import StepExecutionConfig
from perdura.kernel.context.state import ContextState
from perdura.kernel.context.work.records import WorkState
from perdura.kernel.execution.agent_prompt_mailbox_fold import mailbox_gist_characters
from perdura.kernel.execution.message_visibility import STEP_WRITE_RECEIPT_VISIBILITY
from perdura.kernel.execution.models import (
    AttemptOrdinal,
    StepExecutionRecord,
    StepOutput,
    StepTerminal,
    StepTerminalKind,
)
from perdura.kernel.execution.step_write_receipt import (
    DIRECTORY_COUNT_LIMIT,
    PATH_BYTE_LIMIT,
    RECEIPT_RENDERED_CHARACTER_CAP,
    SAMPLE_HEAD_LINES,
    SAMPLE_LINE_CHARACTER_LIMIT,
    SAMPLE_MIDDLE_LINES,
    SAMPLE_TAIL_LINES,
    SAMPLED_FILE_LIMIT,
    STEP_WRITE_RECEIPT,
    StepWriteReceipt,
    WriteReceiptCounts,
    WriteReceiptDirectoryCount,
    WriteReceiptEntryKind,
    WriteReceiptKindCounts,
    WriteReceiptObservationSource,
    WriteReceiptProjection,
    step_write_receipt_message_definition,
)
from perdura.kernel.execution.step_write_receipt_transform import (
    StepWriteReceiptPresentation,
    agent_visible_receipt,
    step_write_receipt_guide,
)
from perdura.kernel.run.commands import RecordStepExit, RunContinue
from perdura.primitive.identities import (
    MessageId,
    OccurredAt,
    OperationId,
    RunId,
    RuntimeComponentId,
    StepId,
)
from perdura.primitive.operation_identity import derive_operation_id
from perdura.primitive.text import clip_cell
from support.rendered_item import render_one_item

_RUN = RunId("run-0")
_STEP = StepId("run-0:step-0")
_WORKDIR = "/contexts/long-context/runs/run-0/workdir"


def _message(name, message_id: str, data, at: float) -> Message:
    return Message(
        meta=MessageMeta(
            id=MessageId(message_id),
            name=name,
            source=RuntimeMessageSource(
                kind=MessageSourceKind.RUNTIME,
                content_authority=MessageAuthority.RUNTIME,
                component_id=RuntimeComponentId("actor:context:run"),
            ),
            at=OccurredAt(at),
        ),
        data=data,
    )


def _active_started_state() -> ContextState:
    recorded = long_context(
        runs=1,
        steps_per_run=1,
        messages_per_run=0,
    ).state
    return ContextState.model_validate(
        {**recorded.model_dump(mode="python"), "work": WorkState()}
    )


def _exit_batch(
    captures: tuple[CapturedFileWrite, ...], delta: WorkdirSnapshotDelta
) -> tuple[Message, ...]:
    output = StepOutput(value=python_value_ref("step-output"))
    command = RecordStepExit(
        context_id=LONG_CONTEXT_ID,
        run_id=_RUN,
        step_id=_STEP,
        attempt=AttemptOrdinal(1),
        terminal=StepTerminal(
            kind=StepTerminalKind.COMPLETED, output=output, error=None
        ),
        execution=StepExecutionRecord(
            execution_ms=0.0,
            canonical_code="pass",
            runtime_context=runtime_context(
                context_id=LONG_CONTEXT_ID, run_id=_RUN, step_id=_STEP
            ),
            execution_result=output,
            text_output="",
        ),
        transition=RunContinue(),
        message_id=MessageId("step-completed"),
        occurred_at=OccurredAt(9001),
        source=RuntimeMessageSource(
            kind=MessageSourceKind.RUNTIME,
            content_authority=MessageAuthority.RUNTIME,
            component_id=RuntimeComponentId("test:receipt"),
        ),
        captured_file_writes=captures,
        workdir_delta=delta,
    )
    definition = next(
        item
        for item in context_commands(
            StepExecutionConfig(runtime_operation_timeout_seconds=5)
        )
        if str(item.name) == "run.record_step_exit"
    )
    return definition.decision(command, _active_started_state())


def _operation_id(ordinal: int) -> OperationId:
    return OperationId(
        derive_operation_id(step_id=str(_STEP), operation_ordinal=ordinal)
    )


def _capture(
    ordinal: int,
    relative_path: str,
    *,
    op_name: str = FILE_WRITE_OP_OPEN_WRITE,
    before_status: WriteContentCaptureStatus = WriteContentCaptureStatus.ABSENT,
    before_text: str | None = None,
    after_status: WriteContentCaptureStatus = WriteContentCaptureStatus.CAPTURED,
    after_text: str | None = "written\n",
) -> CapturedFileWrite:
    return CapturedFileWrite(
        operation_id=_operation_id(ordinal),
        op_name=op_name,
        path=f"{_WORKDIR}/{relative_path}",
        before_status=before_status,
        before_text=before_text,
        after_status=after_status,
        after_text=after_text,
    )


def _receipt(
    *,
    captures: tuple[CapturedFileWrite, ...] = (),
    delta: WorkdirSnapshotDelta | None = None,
) -> StepWriteReceipt | None:
    """Drive the real Step-exit decision and return the receipt it minted."""

    batch = _exit_batch(
        captures,
        delta
        if delta is not None
        else WorkdirSnapshotDelta(root=_WORKDIR, available=True),
    )
    receipts = [
        message.data
        for message in observations(batch)
        if message.meta.name == STEP_WRITE_RECEIPT
    ]
    if not receipts:
        return None
    assert len(receipts) == 1, f"one receipt per Step; got {len(receipts)}"
    payload = receipts[0]
    assert isinstance(payload, StepWriteReceipt)
    return payload


def _rendered_characters(payload: StepWriteReceipt) -> tuple[int, JsonObject]:
    """What the Mailbox counts for this item, and the projection it renders.

    The measure is the Mailbox's own: the characters of the gist the row
    shows, which is what its one bound is compared with.
    """

    projection = StepWriteReceiptPresentation()(
        _message(STEP_WRITE_RECEIPT, "receipt", payload, 4.0),
        AgentViewContext(),
    )
    return mailbox_gist_characters(projection.data), projection.data


def test_a_step_that_changed_no_file_posts_no_receipt() -> None:
    """`a_silent_step_posts_nothing`: the Task pays no context for thinking."""

    assert _receipt() is None


def _rewritten_mtime(relative_path: str) -> WorkdirSnapshotDelta:
    """The traversal's view of a rewrite: the size is the same, the mtime moved."""

    return WorkdirSnapshotDelta(
        root=_WORKDIR,
        available=True,
        changes=(
            WorkdirChange(
                relative_path=relative_path,
                kind=WorkdirChangeKind.FILE_MODIFIED,
                size_bytes=5,
            ),
        ),
    )


def test_rewriting_a_file_with_the_content_it_held_posts_no_receipt() -> None:
    payload = _receipt(
        captures=(
            _capture(
                2,
                "note.txt",
                before_status=WriteContentCaptureStatus.CAPTURED,
                before_text="same\n",
                after_text="same\n",
            ),
        ),
        delta=_rewritten_mtime("note.txt"),
    )

    assert payload is None


def test_an_unchanged_binary_rewrite_is_decided_by_its_bytes() -> None:
    digest = "a" * 64
    unchanged = CapturedFileWrite(
        operation_id=_operation_id(2),
        op_name=FILE_WRITE_OP_OPEN_WRITE,
        path=f"{_WORKDIR}/image.bin",
        before_status=WriteContentCaptureStatus.NOT_UTF8,
        before_sha256=digest,
        after_status=WriteContentCaptureStatus.NOT_UTF8,
        after_sha256=digest,
    )
    changed = unchanged.model_copy(
        update={"operation_id": _operation_id(3), "after_sha256": "b" * 64}
    )

    assert _receipt(captures=(unchanged,), delta=_rewritten_mtime("image.bin")) is None
    payload = _receipt(captures=(changed,))
    assert payload is not None
    assert payload.receipt.counts.changed_total == 1


def test_a_receipt_counts_only_the_paths_whose_content_changed() -> None:
    payload = _receipt(
        captures=(
            _capture(
                2,
                "note.txt",
                before_status=WriteContentCaptureStatus.CAPTURED,
                before_text="same\n",
                after_text="same\n",
            ),
            _capture(
                3,
                "edited.txt",
                before_status=WriteContentCaptureStatus.CAPTURED,
                before_text="before\n",
                after_text="after\n",
            ),
        ),
        delta=_rewritten_mtime("note.txt"),
    )

    assert payload is not None
    assert payload.receipt.counts.changed_total == 1
    assert tuple(entry.path for entry in payload.receipt.changed) == ("edited.txt",)


def test_a_file_edited_and_restored_within_one_step_is_no_change() -> None:
    payload = _receipt(
        captures=(
            _capture(
                2,
                "note.txt",
                before_status=WriteContentCaptureStatus.CAPTURED,
                before_text="same\n",
                after_text="draft\n",
            ),
            _capture(
                3,
                "note.txt",
                before_status=WriteContentCaptureStatus.CAPTURED,
                before_text="draft\n",
                after_text="same\n",
            ),
        ),
        delta=_rewritten_mtime("note.txt"),
    )

    assert payload is None


def test_one_step_posts_one_runtime_receipt_naming_every_path() -> None:
    """`one_step_one_receipt`, minus the mailbox half the integration test owns.

    Three text files, one binary and one directory written in one block. The
    receipt is one Message with `RuntimeMessageSource`, which
    `resolve_message_source_authority` short-circuits to `RUNTIME` without
    consulting any binding, so the authority is a property of construction.
    """

    payload = _receipt(
        captures=(
            _capture(2, "notes/alpha.txt", after_text="alpha\n" * 40),
            _capture(3, "notes/beta.txt", after_text="beta\n" * 20),
            _capture(4, "notes/gamma.txt", after_text="gamma\n"),
            _capture(
                5,
                "assets/logo.png",
                after_status=WriteContentCaptureStatus.NOT_UTF8,
                after_text=None,
            ),
            _capture(
                6,
                "scratch",
                op_name=FILE_WRITE_OP_RMTREE,
                before_status=WriteContentCaptureStatus.NOT_A_REGULAR_FILE,
                after_status=WriteContentCaptureStatus.NOT_A_REGULAR_FILE,
                after_text=None,
            ),
        )
    )

    assert payload is not None
    receipt = payload.receipt
    assert receipt.counts.changed_total == 5
    assert tuple(entry.path for entry in receipt.changed) == (
        "notes/alpha.txt",
        "notes/beta.txt",
        "notes/gamma.txt",
        "assets/logo.png",
        "scratch",
    )
    sampled = tuple(content.path for content in receipt.content)
    assert sampled == ("notes/alpha.txt", "notes/beta.txt", "notes/gamma.txt")
    binary = next(entry for entry in receipt.changed if entry.path.endswith(".png"))
    assert binary.kind is WriteReceiptEntryKind.BINARY
    assert binary.path not in sampled
    listing = next(
        directory for directory in receipt.directories if directory.directory == "notes"
    )
    assert listing.entries == ("alpha.txt", "beta.txt", "gamma.txt")
    assert listing.entries_total == 3


def test_the_receipt_message_is_minted_with_a_runtime_source() -> None:
    batch = _exit_batch(
        (_capture(2, "one.txt"),),
        WorkdirSnapshotDelta(root=_WORKDIR, available=True),
    )

    receipts = [m for m in observations(batch) if m.meta.name == STEP_WRITE_RECEIPT]

    assert len(receipts) == 1
    assert receipts[0].meta.source.kind is MessageSourceKind.RUNTIME


def test_a_created_file_carries_its_sample_with_no_prior_observation() -> None:
    """`a_created_file_is_carried`.

    A created file has an `ABSENT` before-side, which the superseded
    projection returned `None` for, and no `file.show` precedes it here. The
    receipt is the observation, so requiring one to earn it would be circular.
    """

    payload = _receipt(captures=(_capture(2, "created.txt", after_text="one\ntwo\n"),))

    assert payload is not None
    (content,) = payload.receipt.content
    assert content.path == "created.txt"
    assert content.change is None
    assert content.sample is not None
    assert content.sample.head == ("one", "two")
    assert content.sample.lines_total == 2


def test_a_modified_file_with_both_sides_captured_carries_the_diff() -> None:
    """`an_uncapturable_write_keeps_its_statement`, positive half."""

    payload = _receipt(
        captures=(
            _capture(
                2,
                "edited.txt",
                before_status=WriteContentCaptureStatus.CAPTURED,
                before_text="before\n",
                after_text="after\n",
            ),
        )
    )

    assert payload is not None
    (content,) = payload.receipt.content
    assert content.sample is None
    assert content.change is not None
    assert content.change.kind is CapturedFileChangeKind.DIFF
    assert content.change.diff is not None
    assert content.change.diff.old_text == "before\n"
    assert content.change.diff.new_text == "after\n"


def test_an_uncapturable_write_states_the_recorded_reason_and_no_content() -> None:
    """`an_uncapturable_write_keeps_its_statement`, refusal half.

    The reason is the recorded `WriteContentCaptureStatus`, never a guess, and
    it rides the changed-path entry rather than the content pass so the spend
    order can never drop the statement while keeping the path.
    """

    payload = _receipt(
        captures=(
            _capture(
                2,
                "huge.bin",
                after_status=WriteContentCaptureStatus.OVER_THRESHOLD,
                after_text=None,
            ),
            _capture(
                3,
                "image.png",
                after_status=WriteContentCaptureStatus.NOT_UTF8,
                after_text=None,
            ),
        )
    )

    assert payload is not None
    reasons = {entry.path: entry.no_diff_reason for entry in payload.receipt.changed}
    assert reasons == {
        "huge.bin": WriteContentCaptureStatus.OVER_THRESHOLD,
        "image.png": WriteContentCaptureStatus.NOT_UTF8,
    }
    assert payload.receipt.content == ()


def test_a_deleted_file_is_counted_as_removed_and_carries_no_content() -> None:
    payload = _receipt(
        captures=(
            _capture(
                2,
                "gone.txt",
                op_name=FILE_WRITE_OP_UNLINK,
                before_status=WriteContentCaptureStatus.CAPTURED,
                before_text="was here\n",
                after_status=WriteContentCaptureStatus.ABSENT,
                after_text=None,
            ),
        )
    )

    assert payload is not None
    (entry,) = payload.receipt.changed
    assert entry.kind is WriteReceiptEntryKind.REMOVED
    assert payload.receipt.counts.by_kind.removed == 1
    assert payload.receipt.content == ()


def test_a_shell_written_file_is_named_with_a_size_and_no_content() -> None:
    """`a_shell_write_is_named_without_content`.

    The traversal reads `(size, mtime_ns)` and opens nothing, so an entry only
    it saw states its source and carries no sample, no diff, and no
    fabricated before-side.
    """

    payload = _receipt(
        delta=WorkdirSnapshotDelta(
            root=_WORKDIR,
            available=True,
            changes=(
                WorkdirChange(
                    relative_path="out/copied.bin",
                    kind=WorkdirChangeKind.FILE_ADDED,
                    size_bytes=4096,
                ),
            ),
        )
    )

    assert payload is not None
    (entry,) = payload.receipt.changed
    assert entry.path == "out/copied.bin"
    assert entry.size_bytes == 4096
    assert entry.observed_by is WriteReceiptObservationSource.TRAVERSAL
    assert entry.kind is WriteReceiptEntryKind.UNCAPTURED
    assert payload.receipt.content == ()
    assert payload.receipt.counts.by_kind.uncaptured == 1


def test_the_two_sources_join_into_one_entry_per_path() -> None:
    """A path both sources saw is one entry, and the reading side wins."""

    payload = _receipt(
        captures=(_capture(2, "out/report.md", after_text="body\n"),),
        delta=WorkdirSnapshotDelta(
            root=_WORKDIR,
            available=True,
            changes=(
                WorkdirChange(
                    relative_path="out/report.md",
                    kind=WorkdirChangeKind.FILE_ADDED,
                    size_bytes=5,
                ),
            ),
        ),
    )

    assert payload is not None
    (entry,) = payload.receipt.changed
    assert entry.observed_by is WriteReceiptObservationSource.CAPTURE
    assert payload.receipt.counts.changed_total == 1


def test_an_unavailable_snapshot_says_so_rather_than_reporting_the_workdir() -> None:
    """The first Step of a residency has nothing to compare against."""

    payload = _receipt(
        captures=(_capture(2, "one.txt"),),
        delta=WorkdirSnapshotDelta(root=_WORKDIR, available=False),
    )

    assert payload is not None
    assert payload.receipt.traversal_unavailable is True
    assert payload.receipt.counts.changed_total == 1


def test_the_traversal_ceiling_is_declared_apart_from_the_message_cap() -> None:
    """A walk that stopped before counting the rest states `truncated`."""

    payload = _receipt(
        captures=(_capture(2, "one.txt"),),
        delta=WorkdirSnapshotDelta(root=_WORKDIR, available=True, truncated=True),
    )

    assert payload is not None
    assert payload.receipt.truncated is True


def test_the_sixth_file_keeps_its_path_and_size_without_a_sample() -> None:
    """`an_omitted_sample_still_names_its_file`."""

    captures = tuple(
        _capture(index + 2, f"out/file-{index}.txt", after_text="x\n" * (60 - index))
        for index in range(6)
    )

    payload = _receipt(captures=captures)

    assert payload is not None
    receipt = payload.receipt
    assert len(receipt.content) == SAMPLED_FILE_LIMIT
    sampled = {content.path for content in receipt.content}
    listed = {entry.path: entry for entry in receipt.changed}
    (unsampled_path,) = set(listed) - sampled
    assert listed[unsampled_path].size_bytes is not None
    assert receipt.counts.changed_total == 6
    assert receipt.counts.by_kind.text == 6
    assert receipt.samples_not_listed == 1


def test_a_long_line_is_cut_with_a_visible_marker() -> None:
    long_line = "z" * (SAMPLE_LINE_CHARACTER_LIMIT + 50)

    payload = _receipt(captures=(_capture(2, "wide.txt", after_text=long_line + "\n"),))

    assert payload is not None
    (content,) = payload.receipt.content
    assert content.sample is not None
    (rendered,) = content.sample.head
    assert rendered != long_line
    assert rendered == clip_cell(long_line, SAMPLE_LINE_CHARACTER_LIMIT)
    assert len(rendered) == SAMPLE_LINE_CHARACTER_LIMIT


def test_a_long_file_samples_head_middle_and_tail() -> None:
    lines = [f"line-{index}" for index in range(200)]

    payload = _receipt(
        captures=(_capture(2, "long.txt", after_text="\n".join(lines) + "\n"),)
    )

    assert payload is not None
    (content,) = payload.receipt.content
    assert content.sample is not None
    assert len(content.sample.head) == SAMPLE_HEAD_LINES
    assert len(content.sample.middle) == SAMPLE_MIDDLE_LINES
    assert len(content.sample.tail) == SAMPLE_TAIL_LINES
    assert content.sample.head[0] == "line-0"
    assert content.sample.tail[-1] == "line-199"
    assert content.sample.lines_total == 200


def test_forty_files_are_capped_and_still_counted_in_full() -> None:
    """`a_large_change_set_is_capped_and_still_counted`."""

    captures = tuple(
        _capture(
            index + 2,
            f"section-{index % 4}/file-{index:02d}.txt",
            after_text="content line\n" * (80 - index),
        )
        for index in range(40)
    )

    payload = _receipt(captures=captures)

    assert payload is not None
    receipt = payload.receipt
    rendered, _projected = _rendered_characters(payload)
    assert rendered <= RECEIPT_RENDERED_CHARACTER_CAP
    assert len(receipt.content) <= SAMPLED_FILE_LIMIT
    assert receipt.counts.changed_total == 40
    assert receipt.counts.by_kind.text == 40
    assert sum(row.changed for row in receipt.counts.by_directory) == 40
    assert receipt.truncated is True


def test_the_budget_is_spent_in_order_and_states_what_it_left_out() -> None:
    """`the_cap_is_spent_in_order` (RECEIPT-007).

    Twelve files whose lines are past a hundred and twenty characters, so five
    full samples alone would exceed the cap several times over. Each
    assertion refuses one failure mode of the plausible implementation that
    renders entries until the message is full:

    * the rendered characters are within the cap;
    * the counts are the whole change set's, not the part that fit -- a
      render-until-full pass reaches them last or not at all;
    * every changed path is present with its size, including the ones that
      carry no content;
    * the content it does carry is a prefix of the descending-size order, so
      no smaller file is carried while a larger one is not;
    * it states how many files carry no content, so "more changed than fits"
      is never readable as "nothing else changed".
    """

    wide = "w" * 400
    captures = tuple(
        _capture(
            index + 2,
            f"bulk/wide-{index:02d}.txt",
            after_text=(wide + "\n") * (60 - index),
        )
        for index in range(12)
    )

    payload = _receipt(captures=captures)

    assert payload is not None
    receipt = payload.receipt
    rendered, _projected = _rendered_characters(payload)
    assert rendered <= RECEIPT_RENDERED_CHARACTER_CAP, (
        "the cap is the master; five full samples of these files exceed it "
        f"several times over. rendered={rendered}"
    )
    assert receipt.counts.changed_total == 12
    assert receipt.counts.by_kind.text == 12
    listed = {entry.path: entry for entry in receipt.changed}
    assert len(listed) == 12, (
        "pass 2 is bought before any content, so no file loses its path to "
        f"make room for another file's sample; listed={sorted(listed)}"
    )
    assert all(entry.size_bytes is not None for entry in listed.values())
    sizes = [entry.size_bytes or 0 for entry in receipt.changed]
    assert sizes == sorted(sizes, reverse=True)
    carried = [content.path for content in receipt.content]
    assert carried == [entry.path for entry in receipt.changed[: len(carried)]], (
        f"the carried set is a prefix of the descending-size order; carried={carried}"
    )
    assert receipt.samples_not_listed == 12 - len(carried)
    assert receipt.samples_not_listed > 0
    assert receipt.truncated is True


def test_a_receipt_that_cannot_list_every_path_still_states_the_true_total() -> None:
    """The declared gap: twenty thousand paths do not fit in one Mailbox item.

    The order is what makes that safe rather than silent. The counts were
    bought in pass 1 and are never droppable, so a receipt that could list
    almost nothing still states the real total, its breakdown, and how many
    paths it could not name.
    """

    changes = tuple(
        WorkdirChange(
            relative_path=f"deep/tree/branch-{index:03d}/leaf-{index:05d}.dat",
            kind=WorkdirChangeKind.FILE_ADDED,
            size_bytes=index + 1,
        )
        for index in range(400)
    )

    payload = _receipt(
        delta=WorkdirSnapshotDelta(root=_WORKDIR, available=True, changes=changes)
    )

    assert payload is not None
    receipt = payload.receipt
    rendered, _projected = _rendered_characters(payload)
    assert rendered <= RECEIPT_RENDERED_CHARACTER_CAP
    assert receipt.counts.changed_total == 400
    assert receipt.counts.by_kind.uncaptured == 400
    assert receipt.counts.directories_total == 400
    assert receipt.counts.directories_not_counted > 0
    assert len(receipt.changed) < 400
    assert receipt.paths_not_listed == 400 - len(receipt.changed)
    assert receipt.truncated is True


def test_the_presentation_projects_the_same_bounded_receipt_it_recorded() -> None:
    """The persisted payload is already bounded, so nothing downstream grows it.

    The Agent-visible projection is a narrower view of that same bounded
    receipt, not an identical dump of it (MBX-002/MBX-004): it carries every
    path, kind and size the persisted receipt does, but omits the internal
    `observed_by` source marker and the zero-valued counts a real change
    always leaves at zero for an unused kind.
    """

    payload = _receipt(captures=(_capture(2, "one.txt", after_text="hello\n"),))

    assert payload is not None
    rendered, projected = _rendered_characters(payload)
    assert rendered <= RECEIPT_RENDERED_CHARACTER_CAP
    persisted = payload.receipt.model_dump(mode="json")
    counts = projected["counts"]
    assert isinstance(counts, dict)
    assert counts["changed_total"] == persisted["counts"]["changed_total"]
    by_kind = counts["by_kind"]
    assert by_kind == {"text": 1}
    assert isinstance(by_kind, dict)
    changed = projected["changed"]
    assert changed == [{"path": "one.txt", "kind": "text", "size_bytes": 6}]
    assert isinstance(changed, list)
    first_changed = changed[0]
    assert isinstance(first_changed, dict)


def test_the_guide_no_longer_restates_the_now_static_preamble() -> None:
    """MBX-003: the three-sentence preamble moved to the static instruction's
    `[inbound_observation]` block (commit f22a9cfdc), so this contributor no
    longer states it -- a Step that leaves nothing Step-specific to say (no
    partial sample, no first read, no matching checkable WorkItem) now
    renders no guide line at all.
    """

    payload = _receipt(captures=(_capture(2, "one.txt"),))
    assert payload is not None

    guides = step_write_receipt_guide(
        _message(STEP_WRITE_RECEIPT, "receipt", payload, 4.0),
        AgentViewContext(),
    )

    assert guides == ()


def test_the_counts_alone_always_fit_inside_the_cap() -> None:
    """The one thing nothing may displace must be affordable at its worst.

    Pass 1 is emitted unconditionally, so if the counts at their largest could
    not fit, the "inside the cap for every change set, without exception"
    invariant would be false in exactly the case it matters. This builds the
    maximal pass-1 block -- every counter at the traversal ceiling and eight
    directory rows of full-length paths at their widest rendering -- and asserts it fits with
    room to spare, so a later widening of either bound fails here rather than
    silently over the cap.
    """

    # A backslash is the printable character the rendering doubles, so a path
    # of them is the widest a bounded path renders.
    longest_directory = "\\" * PATH_BYTE_LIMIT
    envelope = WriteReceiptProjection(
        counts=WriteReceiptCounts(
            changed_total=WORKDIR_TRAVERSAL_ENTRY_CEILING,
            by_kind=WriteReceiptKindCounts(
                text=WORKDIR_TRAVERSAL_ENTRY_CEILING,
                binary=WORKDIR_TRAVERSAL_ENTRY_CEILING,
                removed=WORKDIR_TRAVERSAL_ENTRY_CEILING,
                directory=WORKDIR_TRAVERSAL_ENTRY_CEILING,
                uncaptured=WORKDIR_TRAVERSAL_ENTRY_CEILING,
            ),
            by_directory=tuple(
                WriteReceiptDirectoryCount(
                    directory=f"{longest_directory}{index}",
                    changed=WORKDIR_TRAVERSAL_ENTRY_CEILING,
                )
                for index in range(DIRECTORY_COUNT_LIMIT)
            ),
            directories_total=WORKDIR_TRAVERSAL_ENTRY_CEILING,
            directories_not_counted=WORKDIR_TRAVERSAL_ENTRY_CEILING,
        ),
        paths_not_listed=WORKDIR_TRAVERSAL_ENTRY_CEILING,
        listings_not_listed=WORKDIR_TRAVERSAL_ENTRY_CEILING,
        samples_not_listed=WORKDIR_TRAVERSAL_ENTRY_CEILING,
    )

    rendered = mailbox_gist_characters(agent_visible_receipt(envelope))

    assert rendered < RECEIPT_RENDERED_CHARACTER_CAP, f"rendered={rendered}"


@pytest.mark.parametrize(
    "file_count,line_count,line_width",
    [
        (1, 1, 1),
        (1, 5_000, 400),
        (7, 3, 4_000),
        (60, 1, 10),
        (300, 40, 200),
        (2_000, 2, 30),
    ],
)
def test_every_change_set_renders_inside_the_cap(
    file_count: int, line_count: int, line_width: int
) -> None:
    """The cap is a property of the specification, not of the change set.

    A sweep over shapes that stress different passes: one tiny file, one
    enormous one, a few very wide ones, many small ones, and a path list long
    enough that pass 2 itself is cut. Each must render inside the cap and each
    must still state its own true total.
    """

    text = ("x" * line_width + "\n") * line_count
    captures = tuple(
        _capture(
            index + 2, f"tree/branch-{index % 9}/file-{index:05d}.txt", after_text=text
        )
        for index in range(file_count)
    )

    payload = _receipt(captures=captures)

    assert payload is not None
    rendered, _projected = _rendered_characters(payload)
    assert rendered <= RECEIPT_RENDERED_CHARACTER_CAP, f"rendered={rendered}"
    assert payload.receipt.counts.changed_total == file_count
    assert payload.receipt.counts.by_kind.text == file_count


def test_a_runtime_owned_write_outside_the_workspace_is_not_the_steps_effect() -> None:
    """The receipt's scope is the Task workspace, and only the workspace.

    The interception layer ledgers every write it sees while Agent code runs,
    and some of those are the runtime's own: `file.show` materializes shown
    media under the runtime artifacts root, which is outside the workdir
    entirely. Reporting such a write would attribute the runtime's effect to
    the Agent's Step, and for shown media it would carry into the Agent's
    prompt, as sampled text, the very bytes `file.show` delivers only as a
    media block.
    """

    runtime_write = CapturedFileWrite(
        operation_id=_operation_id(2),
        op_name=FILE_WRITE_OP_OPEN_WRITE,
        path="/contexts/long-context/runs/run-0/runtime/media-inputs/b0423673/shown.png",
        before_status=WriteContentCaptureStatus.ABSENT,
        after_status=WriteContentCaptureStatus.CAPTURED,
        after_text="fake-image-bytes",
    )

    payload = _receipt(captures=(runtime_write, _capture(3, "notes.txt")))

    assert payload is not None
    assert [entry.path for entry in payload.receipt.changed] == ["notes.txt"]
    assert payload.receipt.counts.changed_total == 1
    "".join(
        line
        for content in payload.receipt.content
        if content.sample is not None
        for line in content.sample.head
    )


def test_a_write_into_the_private_root_is_not_the_steps_effect() -> None:
    """`me.taskdir` is skipped on both sides, for the reason the decision gives.

    The traversal never descends into it, and a capture under it is refused
    here on the same terms: it is the runtime-owned subtree holding Plugin,
    Plugin-data and memory trees, and a receipt that listed them would report
    the runtime's own churn as the Agent's effect. The two sources describe
    exactly the same tree, which is what makes the counts mean one thing.
    """

    payload = _receipt(
        captures=(
            _capture(2, ".perdura/memory/note.md"),
            _capture(3, "kept.txt"),
        )
    )

    assert payload is not None
    assert [entry.path for entry in payload.receipt.changed] == ["kept.txt"]
    assert payload.receipt.counts.changed_total == 1


def test_a_capture_with_no_known_workspace_is_not_reported() -> None:
    """A Step whose peer reported no workdir has no workspace to scope to.

    Reporting every capture in that case is what produced a runtime-owned
    write in an Agent's prompt, so the answer is that this runtime cannot say
    what the Step changed in its workspace, not that everything it saw
    belongs to the Agent.
    """

    payload = _receipt(
        captures=(_capture(2, "notes.txt"),),
        delta=WorkdirSnapshotDelta(),
    )

    assert payload is None


def _mailbox_row(payload: StepWriteReceipt) -> list[str]:
    """The receipt's one row, through the real pipeline and Mailbox renderer."""

    rendered = render_one_item(
        definition=step_write_receipt_message_definition(lambda state, _message: state),
        presentation=MessagePresentation(projector=StepWriteReceiptPresentation()),
        visibility=STEP_WRITE_RECEIPT_VISIBILITY,
        message=_message(STEP_WRITE_RECEIPT, "receipt", payload, 4.0),
        context=AgentViewContext(),
    )
    return rendered.splitlines()


@pytest.mark.parametrize(
    "file_count,line_count,line_width",
    [(1, 5_000, 400), (7, 3, 4_000), (300, 40, 200), (2_000, 2, 30)],
)
def test_a_maximal_receipt_is_shown_whole_in_the_mailbox(
    file_count: int, line_count: int, line_width: int
) -> None:
    """AUTHORED-001: the receipt's budget is the Mailbox's bound, so it never folds.

    The row's gist line holds the whole projection, as the structure it is, and
    no line of the row points at the coordinate for the rest.
    """

    text = ("x" * line_width + "\n") * line_count
    payload = _receipt(
        captures=tuple(
            _capture(
                index + 2,
                f"tree/branch-{index % 9}/file-{index:05d}.txt",
                after_text=text,
            )
            for index in range(file_count)
        )
    )
    assert payload is not None
    _characters, projected = _rendered_characters(payload)

    row = _mailbox_row(payload)

    gist_line = next(line for line in row if line.startswith("gist"))
    _label, _, literal = gist_line.partition(" = ")
    shown = ast.literal_eval(literal)
    assert isinstance(shown, dict)
    assert shown.keys() == projected.keys()
    assert shown["counts"] == projected["counts"]
    assert [line for line in row if f"{row[0]}.gist" in line] == []


@pytest.mark.parametrize(
    "large_text",
    ["after\n" * 35000, "\x00" * 9000],
    ids=("raw-budget", "rendered-budget"),
)
def test_an_over_budget_diff_keeps_an_after_sample_and_later_content(
    large_text: str,
) -> None:
    payload = _receipt(
        captures=(
            _capture(
                2,
                "large.txt",
                before_status=WriteContentCaptureStatus.CAPTURED,
                before_text="before\n" + large_text,
                after_text=large_text,
            ),
            _capture(3, "later.txt", after_text="later\n"),
        )
    )
    assert payload is not None
    contents = {content.path: content for content in payload.receipt.content}
    assert contents["large.txt"].sample is not None
    assert contents["later.txt"].sample is not None
    assert payload.receipt.truncated is True
    rendered, _projected = _rendered_characters(payload)
    assert rendered <= RECEIPT_RENDERED_CHARACTER_CAP
