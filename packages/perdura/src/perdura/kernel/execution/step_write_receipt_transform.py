"""Agent-visible projection and guide for one Step's write receipt.

``step_write_receipt.py`` keeps
the receipt's contract -- Message name, shapes, and the budget table -- and
this one owns turning a persisted ``StepWriteReceipt`` into what the Agent
reads and the guide that names the calls its own written product determines.
Re-exported unchanged from ``step_write_receipt.py``, so no existing importer
needed to change its import path.
"""

from __future__ import annotations

from perdura.abi.execution.file_write_capture import CapturedFileChange
from perdura.abi.json import JsonObject
from perdura.abi.notice.message import Message, require_closed_frozen_model_instance
from perdura.abi.notice.message_transform import (
    AgentViewContext,
    AgentVisibleMessageProjection,
)
from perdura.abi.tool.documentation_snapshot import (
    render_next_call_guide,
)
from perdura.kernel.execution.step_write_receipt import (
    StepWriteReceipt,
    WriteReceiptContent,
    WriteReceiptCounts,
    WriteReceiptDirectoryListing,
    WriteReceiptEntry,
    WriteReceiptEntryKind,
    WriteReceiptProjection,
    WriteReceiptSample,
)


class StepWriteReceiptPresentation:
    def __call__(
        self,
        message: Message,
        context: AgentViewContext,
    ) -> AgentVisibleMessageProjection:
        del context
        payload = require_closed_frozen_model_instance(
            message.data,
            model_type=StepWriteReceipt,
            location="task.step_write_receipt.projection",
        )
        return AgentVisibleMessageProjection(
            data=agent_visible_receipt(
                payload.receipt, inputs_not_listed=payload.inputs_not_listed
            )
        )


def agent_visible_receipt(
    receipt: WriteReceiptProjection, *, inputs_not_listed: int = 0
) -> JsonObject:
    """The receipt the Agent reads: no internal id, no zero count, no false flag.

    MBX-004/MBX-002: ``CapturedFileChange.operation_ids`` is an internal Operation-
    authority identifier the Agent never passes back, so it is never carried
    here; ``WriteReceiptEntry.observed_by`` names which of the receipt's two
    *internal* sources saw a path, a fact about the runtime's own plumbing
    rather than one the Agent acts on. A count or flag that is zero or false
    states nothing an omission does not already state -- the field's absence
    is itself "none" -- so it is left out rather than rendered as a
    zero/false value the Agent must first parse to discover it means nothing.
    The persisted ``WriteReceiptProjection`` this is built from keeps every
    field; only this projection narrows.
    """

    visible: JsonObject = {"counts": _agent_visible_counts(receipt.counts)}
    if receipt.changed:
        visible["changed"] = [agent_visible_entry(entry) for entry in receipt.changed]
    if receipt.paths_not_listed:
        visible["paths_not_listed"] = receipt.paths_not_listed
    if receipt.directories:
        visible["directories"] = [
            agent_visible_directory_listing(listing) for listing in receipt.directories
        ]
    if receipt.listings_not_listed:
        visible["listings_not_listed"] = receipt.listings_not_listed
    if receipt.content:
        visible["content"] = [
            agent_visible_content(content) for content in receipt.content
        ]
    if receipt.samples_not_listed:
        visible["samples_not_listed"] = receipt.samples_not_listed
    if receipt.truncated:
        visible["truncated"] = True
    if inputs_not_listed:
        visible["inputs_not_listed"] = inputs_not_listed
    return visible


def _agent_visible_counts(counts: WriteReceiptCounts) -> JsonObject:
    visible: JsonObject = {
        "changed_total": counts.changed_total,
        "by_kind": {
            name: value
            for name, value in (
                ("text", counts.by_kind.text),
                ("binary", counts.by_kind.binary),
                ("removed", counts.by_kind.removed),
                ("directory", counts.by_kind.directory),
                ("uncaptured", counts.by_kind.uncaptured),
            )
            if value
        },
    }
    if counts.by_directory:
        visible["by_directory"] = [
            {"directory": row.directory, "changed": row.changed}
            for row in counts.by_directory
        ]
    if counts.directories_total:
        visible["directories_total"] = counts.directories_total
    if counts.directories_not_counted:
        visible["directories_not_counted"] = counts.directories_not_counted
    return visible


def agent_visible_entry(entry: WriteReceiptEntry) -> JsonObject:
    visible: JsonObject = {"path": entry.path, "kind": entry.kind.value}
    if entry.size_bytes is not None:
        visible["size_bytes"] = entry.size_bytes
    if entry.no_diff_reason is not None:
        visible["no_diff_reason"] = entry.no_diff_reason.value
    return visible


def agent_visible_directory_listing(
    listing: WriteReceiptDirectoryListing,
) -> JsonObject:
    visible: JsonObject = {"directory": listing.directory}
    if listing.entries:
        visible["entries"] = list(listing.entries)
    if listing.entries_total:
        visible["entries_total"] = listing.entries_total
    return visible


def _agent_visible_change(change: CapturedFileChange) -> JsonObject:
    visible: JsonObject = {"path": change.path, "kind": change.kind.value}
    if change.diff is not None:
        visible["diff"] = {
            "path": change.diff.path,
            "new_text": change.diff.new_text,
            "old_text": change.diff.old_text,
        }
    if change.no_diff_reason is not None:
        visible["no_diff_reason"] = change.no_diff_reason.value
    return visible


def agent_visible_content(content: WriteReceiptContent) -> JsonObject:
    visible: JsonObject = {"path": content.path}
    if content.sample is not None:
        visible["sample"] = {
            "head": list(content.sample.head),
            "middle": list(content.sample.middle),
            "tail": list(content.sample.tail),
            "lines_total": content.sample.lines_total,
        }
    if content.change is not None:
        visible["change"] = _agent_visible_change(content.change)
    return visible


def step_write_receipt_guide(
    message: Message,
    context: AgentViewContext,
) -> tuple[str, ...]:
    """Say what a Step-specific fact about this receipt determines.

    Whose writes these are, that the content is the Task's own unjudged
    product, and that observing it is not itself new work are now stated once
    in the static instruction's ``[inbound_observation]`` block (MBX-003,
    commit f22a9cfdc adds it beside the observation-definition sentence), so
    this guide no longer restates them.

    What remains is Step-specific: which inputs this same Step read for the
    first time (co-occurrence only -- which write used which read is not
    something the runtime can see), and which calls judge the written
    product. Whether the content is right stays the Agent's to decide; this
    guide names calls, never a verdict.
    """

    payload = require_closed_frozen_model_instance(
        message.data,
        model_type=StepWriteReceipt,
        location="task.step_write_receipt.guide",
    )
    return (
        *_first_read_sentence(payload),
        *_judge_product_guides(payload, context),
    )


def _sample_is_partial(sample: WriteReceiptSample) -> bool:
    """Whether this sample is a bounded excerpt rather than the file in full.

    ``_sample`` (``step_write_receipt_budget.py``) puts every line in
    ``head`` and leaves ``middle``/``tail`` empty exactly when the whole file
    fits the three sample budgets, and ``lines_total`` then equals what was
    carried. Any other case is a head/middle/tail excerpt of a longer file --
    the only shape a re-show can add anything to.
    """

    carried = len(sample.head) + len(sample.middle) + len(sample.tail)
    return sample.lines_total > carried


def _judge_product_guides(
    payload: StepWriteReceipt,
    context: AgentViewContext,
) -> tuple[str, ...]:
    """Name the calls that judge a text product this Step's code wrote.

    MBX-005: a file whose sample is already complete -- or whose content is a
    diff, whose new side is always carried in full -- needs no ``file.show``;
    only a partial sample does. A file this receipt could not sample at all
    is stated as a count, never as a list of paths that only grows. A
    ``check()`` is offered once per WorkItem `checkable_work_items` already
    names -- the runtime's own match of that WorkItem's ``done_when`` against
    this Step's written paths, decided at Step exit -- and named by its goal
    (MBX-004), never by a bare "the active WorkItem".

    A receipt naming no written text at all (a removal-only Step) has
    nothing here to judge and returns nothing (MBX-015 G1).
    """

    if not any(
        entry.kind is WriteReceiptEntryKind.TEXT for entry in payload.receipt.changed
    ):
        return ()
    guides: list[str] = []
    partial_paths = tuple(
        content.path
        for content in payload.receipt.content
        if content.sample is not None and _sample_is_partial(content.sample)
    )
    if partial_paths:
        guides.extend(
            render_next_call_guide(
                context.tool_docs_snapshot,
                "show",
                "Your code wrote " + ", ".join(partial_paths) + "; the sample "
                "above is partial, so show it to judge the complete content.",
            )
        )
    if payload.receipt.samples_not_listed:
        guides.append(
            f"{payload.receipt.samples_not_listed} written file(s) carry no "
            "sample in this receipt. If you have not already observed their "
            "content, show the ones you need to judge."
        )
    for item in payload.checkable_work_items:
        guides.append(
            f"This Step wrote a path named in the done_when of WorkItem {item.goal!r}."
        )
    return tuple(guides)


def _first_read_sentence(payload: StepWriteReceipt) -> tuple[str, ...]:
    # Native observation can include implementation files; those are not
    # inputs the Agent should be asked to inspect or paths it can address.
    inputs = tuple(
        path for path in payload.first_read_inputs if not path.startswith("/")
    )
    if not inputs:
        return ()
    return (
        "This Step read these relative paths for the first time without showing "
        "their content: " + ", ".join(inputs) + ".",
    )


__all__ = [
    "StepWriteReceiptPresentation",
    "agent_visible_receipt",
    "step_write_receipt_guide",
]
