"""What one bounded Mailbox observation of a Step's writes is, and may cost.

A Step's effect on the filesystem used to reach the Agent only as a per-write
item that was silent on a created file and silent on any path the Task had not
already `file.show`n. This module declares the one item per Step that replaces
it: its Message name, the shapes an entry may take, and the budget table those
shapes are bounded by. Judging the content stays the Agent's.

The two sources are the ones the runtime already has. `RecordStepExit.
captured_file_writes` carries whole-file before/after text for a write that
crossed a patched Python name. `RecordStepExit.workdir_delta` carries one
`scandir` traversal's `(size, mtime_ns)` comparison, which sees a file a shell
wrote as a path and a size and nothing else -- and says so, per entry, rather
than presenting a size as if it were a reading. Both are read at one scope, the
Task workspace, and `workdir_relative_path` is where that is decided; the
capture ledger is the one that needs the decision applied to it, because it
holds every write the interception layer saw, including writes the runtime
makes on the Agent's behalf outside the workdir.

The budget below is a contract, not a tuning surface, and the numbers appear
once here because `RECEIPT-002` is one budget table. They are maxima on what a
single entry may cost, never a promise that any given entry fits: the cap is
the master, and `step_write_receipt_budget` is where it is spent, in the order
`RECEIPT-007` fixes. That module reads these declarations; this one reads
nothing of its arithmetic, which is what keeps the contract readable on its
own.
"""

from __future__ import annotations

from enum import StrEnum, unique

from perdura.abi.execution.file_write_capture import (
    CapturedFileChange,
    WriteContentCaptureStatus,
)
from perdura.abi.notice.message_definition import (
    MessageDefinition,
    MessageReducer,
    MessageScope,
)
from perdura.abi.notice.message_name import parse_message_name
from perdura.primitive.identities import ContextId, RunId, SchemaVersion, StepId
from perdura.primitive.text import MAILBOX_ITEM_TEXT_CHAR_LIMIT
from pydantic import BaseModel, ConfigDict, Field, model_validator

STEP_WRITE_RECEIPT = parse_message_name("step.write_receipt")

# The whole rendered message, in the characters the Mailbox counts for one
# item's gist: the Python literal of the Agent-visible projection, which is
# what `render_mailbox` (`perdura.kernel.execution.agent_prompt_rendering`)
# puts in the item's `gist` line. It is the Mailbox's own bound for one item,
# so a receipt is shown whole and never folded.
RECEIPT_RENDERED_CHARACTER_CAP = MAILBOX_ITEM_TEXT_CHAR_LIMIT

# What one entry may cost. Maxima, never promises: whether a given entry gets
# to spend them is the cap's decision, made in pass order.
SAMPLED_FILE_LIMIT = 5
SAMPLE_HEAD_LINES = 8
SAMPLE_MIDDLE_LINES = 8
SAMPLE_TAIL_LINES = 6
SAMPLE_LINE_CHARACTER_LIMIT = 120
DIRECTORY_LISTING_ENTRY_LIMIT = 8
DIRECTORY_LISTING_LIMIT = 8
DIRECTORY_COUNT_LIMIT = 8

# Paths over this many UTF-8 bytes are counted in `paths_not_listed` rather
# than listed cut. Without a bound, eight directory rows of four-kilobyte
# paths would exceed the cap on their own and the counts -- the one thing
# nothing may displace -- would not fit.
PATH_BYTE_LIMIT = 160


@unique
class WriteReceiptEntryKind(StrEnum):
    """What one changed path is, as far as the two sources can tell.

    `UNCAPTURED` is not a fifth kind of file; it is the honest answer when
    nobody read the content: a shell-written file the traversal saw, or a
    write the capture layer refused because it was over the threshold. The
    decision's three named kinds (`TEXT`, `BINARY`, `REMOVED`) each require a
    reading or a disappearance to establish, and inventing one for a path the
    runtime never opened is exactly what this receipt must not do.
    """

    TEXT = "text"
    BINARY = "binary"
    REMOVED = "removed"
    DIRECTORY = "directory"
    UNCAPTURED = "uncaptured"


@unique
class WriteReceiptObservationSource(StrEnum):
    """Which of the receipt's two sources saw this entry.

    `TRAVERSAL` is the per-entry statement that content was not captured:
    the traversal reads `(size, mtime_ns)` and never opens a file, so an
    entry it alone saw can carry a path and a size and nothing more.
    """

    CAPTURE = "capture"
    TRAVERSAL = "traversal"


class WriteReceiptKindCounts(BaseModel):
    """The change set counted by kind, over everything, before any truncation."""

    model_config = ConfigDict(frozen=True, extra="forbid")

    text: int = 0
    binary: int = 0
    removed: int = 0
    directory: int = 0
    uncaptured: int = 0


class WriteReceiptDirectoryCount(BaseModel):
    """How many changed paths one directory holds."""

    model_config = ConfigDict(frozen=True, extra="forbid")

    directory: str
    changed: int


class WriteReceiptCounts(BaseModel):
    """Pass 1. The whole change set's size, never displaced by anything below.

    `by_directory` is itself bounded, at `DIRECTORY_COUNT_LIMIT`, and states
    how many directories it did not name. That bound is structural rather
    than budgetary: nothing about how full the message is can shrink it, which
    is what makes the counts droppable by nothing.
    """

    model_config = ConfigDict(frozen=True, extra="forbid")

    changed_total: int
    by_kind: WriteReceiptKindCounts
    by_directory: tuple[WriteReceiptDirectoryCount, ...] = ()
    directories_total: int = 0
    directories_not_counted: int = 0


class WriteReceiptEntry(BaseModel):
    """Pass 2. One changed path with its size, and how it came to be known.

    `no_diff_reason` is the recorded `WriteContentCaptureStatus` when the
    capture layer refused this write's content -- the existing "the file
    changed and no difference is available" statement, carried on the entry
    rather than beside the content below, so the spend order can never drop
    it while keeping the path.
    """

    model_config = ConfigDict(frozen=True, extra="forbid")

    path: str
    kind: WriteReceiptEntryKind
    size_bytes: int | None = None
    observed_by: WriteReceiptObservationSource
    no_diff_reason: WriteContentCaptureStatus | None = None


class WriteReceiptDirectoryListing(BaseModel):
    """Pass 3. One directory that received several changed paths at once."""

    model_config = ConfigDict(frozen=True, extra="forbid")

    directory: str
    entries: tuple[str, ...] = ()
    entries_total: int = 0


class WriteReceiptSample(BaseModel):
    """A bounded reading of one file's content: head, middle, and tail.

    `lines_total` is the file's real line count, so a sample is never
    mistakable for the whole file. `middle` and `tail` are empty when the
    whole file fits in the three budgets, because repeating the same lines
    under three headings would be a longer way of saying less.
    """

    model_config = ConfigDict(frozen=True, extra="forbid")

    head: tuple[str, ...] = ()
    middle: tuple[str, ...] = ()
    tail: tuple[str, ...] = ()
    lines_total: int = 0


class WriteReceiptContent(BaseModel):
    """Pass 4. One file's content, in whichever of the two forms it has.

    `change` is the existing `CapturedFileChange`/`WholeFileDiff` shape, for a modified
    file whose before and after sides were both captured. `sample` is the
    bounded reading, for a created file -- whose "difference" is its entire
    content, which is why a bounded sample is what makes it projectable at
    all. Exactly one is present; neither is ever synthesized for a file the
    runtime did not read.
    """

    model_config = ConfigDict(frozen=True, extra="forbid")

    path: str
    sample: WriteReceiptSample | None = None
    change: CapturedFileChange | None = None

    @model_validator(mode="after")
    def _require_exactly_one_form(self) -> WriteReceiptContent:
        if (self.sample is None) == (self.change is None):
            raise ValueError(
                "WriteReceiptContent: exactly one of sample or change must be "
                f"present; path={self.path!r}"
            )
        return self


class WriteReceiptProjection(BaseModel):
    """The whole bounded receipt: what the Step wrote, and what did not fit.

    Every omission is named and counted. `paths_not_listed`,
    `listings_not_listed` and `samples_not_listed` are the three classes a
    receipt can leave out. `truncated` is true when the walk stopped before
    it could count the rest, or when the cap is why a counted class is short.
    """

    model_config = ConfigDict(frozen=True, extra="forbid")

    counts: WriteReceiptCounts
    changed: tuple[WriteReceiptEntry, ...] = ()
    paths_not_listed: int = 0
    directories: tuple[WriteReceiptDirectoryListing, ...] = ()
    listings_not_listed: int = 0
    content: tuple[WriteReceiptContent, ...] = ()
    samples_not_listed: int = 0
    truncated: bool = False
    traversal_unavailable: bool = False

    @model_validator(mode="before")
    @classmethod
    def _read_prior_cut_keys(cls, data: object) -> object:
        if not isinstance(data, dict):
            return data
        renamed = dict(data)
        if "listings_not_listed" not in renamed and "listings_not_shown" in renamed:
            renamed["listings_not_listed"] = renamed["listings_not_shown"]
        if "samples_not_listed" not in renamed and "files_not_sampled" in renamed:
            renamed["samples_not_listed"] = renamed["files_not_sampled"]
        if "truncated" not in renamed:
            renamed["truncated"] = bool(
                renamed.get("message_capped") or renamed.get("traversal_truncated")
            )
        for old in (
            "listings_not_shown",
            "files_not_sampled",
            "message_capped",
            "traversal_truncated",
        ):
            renamed.pop(old, None)
        return renamed


# How many first-read input paths the guide sentence may name
# (the-guide-goes-where-the-observation-happens, BRIEF-004). Not part of the
# budget table above and deliberately not spent by it: the sentence is a guide
# line, rendered outside the projection the cap governs, so it can neither
# displace a receipt entry nor be displaced by one.
FIRST_READ_INPUT_LIMIT = 5


class WriteReceiptCheckableWorkItem(BaseModel):
    """One active WorkItem whose done_when names a path this Step wrote.

    Carries only the goal a guide names it by (MBX-004: ``[Handles]`` shows a
    WorkItem's goal, never its ``work_item_id``). Matched once, at Step exit,
    against this Step's own written text paths and each candidate WorkItem's
    live ``done_when`` (``perdura.kernel.execution.step_write_receipt_budget``) --
    the same "decided from Work state so a guide reads no Job state" rule
    ``work_check_available`` followed before it, replaced by this per-item
    shape so the guide can name which WorkItem's criterion actually concerns
    what was written, instead of a bare "some WorkItem is checkable" flag.
    """

    model_config = ConfigDict(frozen=True, extra="forbid")

    goal: str = Field(min_length=1)


class StepWriteReceiptBody(BaseModel):
    """The canonical fact: this Task's Step changed these files.

    `first_read_inputs` is the second place an effect's inputs return as an
    observation: the paths this
    Step read that no earlier Step of this Task had read, present only when
    the same Step also wrote a text product. Paths and nothing else -- no
    sample, no excerpt, no content hash -- because `CapturedFileRead` carries
    no content and producing one would mean re-reading the file at Step end.

    Its coverage bound is stated here rather than in a footnote: read capture
    is the Python interception layer, so an input a Step read by running a
    command in the Shell produces no capture and is invisible to this field.
    An empty tuple therefore means "no first read was captured", never "this
    Step read nothing".
    """

    model_config = ConfigDict(frozen=True, extra="forbid")

    receipt: WriteReceiptProjection
    first_read_inputs: tuple[str, ...] = ()
    inputs_not_listed: int = 0
    # The goals of the active, checkable WorkItems whose done_when names a
    # path this Step wrote (MBX-005/MBX-009): the one Step shape where a
    # check preview is a call the receipt already determines. Decided at Step
    # exit from Work state, because a guide reads no Job state.
    checkable_work_items: tuple[WriteReceiptCheckableWorkItem, ...] = ()


class StepWriteReceipt(StepWriteReceiptBody):
    context_id: ContextId
    run_id: RunId
    step_id: StepId


def step_write_receipt_message_definition(
    reducer: MessageReducer,
) -> MessageDefinition:
    return MessageDefinition(
        name=STEP_WRITE_RECEIPT,
        scope=MessageScope.CONTEXT,
        payload=StepWriteReceipt,
        schema_version=SchemaVersion(1),
        reducer=reducer,
    )


__all__ = [
    "DIRECTORY_COUNT_LIMIT",
    "DIRECTORY_LISTING_ENTRY_LIMIT",
    "DIRECTORY_LISTING_LIMIT",
    "PATH_BYTE_LIMIT",
    "RECEIPT_RENDERED_CHARACTER_CAP",
    "SAMPLED_FILE_LIMIT",
    "SAMPLE_HEAD_LINES",
    "SAMPLE_LINE_CHARACTER_LIMIT",
    "SAMPLE_MIDDLE_LINES",
    "SAMPLE_TAIL_LINES",
    "STEP_WRITE_RECEIPT",
    "StepWriteReceipt",
    "WriteReceiptCheckableWorkItem",
    "WriteReceiptContent",
    "WriteReceiptCounts",
    "WriteReceiptDirectoryCount",
    "WriteReceiptDirectoryListing",
    "WriteReceiptEntry",
    "WriteReceiptEntryKind",
    "WriteReceiptKindCounts",
    "WriteReceiptObservationSource",
    "WriteReceiptProjection",
    "WriteReceiptSample",
    "step_write_receipt_message_definition",
]
