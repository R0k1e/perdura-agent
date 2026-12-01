"""`step.write_receipt` rendered whole, through the real pipeline (MBX-008).

The invariant: `file.show` is offered only for a partial sample, never for
one the receipt already carries in full or as a complete diff; a `check()` is
offered once per active WorkItem `StepWriteReceipt.checkable_work_items`
already names (matched against this Step's own written paths at Step exit,
`step_write_receipt_budget.py`), named by its goal and never its
`work_item_id` (MBX-004); a removal-only receipt asks for no judgement at
all. The projection also drops the internal fields `[Handles]`/the Agent
never acts on: `operation_ids`, `observed_by`, and every zero count or false
flag (MBX-002/MBX-004).

`StepWriteReceiptPresentation` and `step_write_receipt_guide` are the real,
production classes/functions from `perdura.kernel.execution.step_write_receipt`,
registered here against the real `STEP_WRITE_RECEIPT` message name and
`STEP_WRITE_RECEIPT_VISIBILITY`, and rendered through the real
`render_one_item` harness -- only the `StepWriteReceipt` payload itself is
hand-built, which `support.rendered_item`'s own contract calls out as the
one input a test constructs directly.
"""

from __future__ import annotations

import pytest
from helpers.builtin_plugins import register_standard_plugins
from perdura.abi.execution.file_write_capture import (
    CapturedFileChange,
    CapturedFileChangeKind,
    WholeFileDiff,
)
from perdura.abi.notice.message import (
    Message,
    MessageAuthority,
    MessageMeta,
    MessageSourceKind,
    RuntimeMessageSource,
)
from perdura.abi.notice.message_transform import (
    AgentViewContext,
    MessageGuideContribution,
    MessagePresentation,
)
from perdura.abi.tool.documentation_snapshot import ToolDocsSnapshot
from perdura.app.plugin_host.context import PluginContext
from perdura.app.plugin_host.registry import PluginRegistry
from perdura.infra.runtime.registration import RuntimeDriverRegistry
from perdura.infra.runtime.sandbox.network_egress import host_configured_egress
from perdura.kernel.execution.message_visibility import STEP_WRITE_RECEIPT_VISIBILITY
from perdura.kernel.execution.step_write_receipt import (
    STEP_WRITE_RECEIPT,
    StepWriteReceipt,
    WriteReceiptCheckableWorkItem,
    WriteReceiptContent,
    WriteReceiptCounts,
    WriteReceiptEntry,
    WriteReceiptEntryKind,
    WriteReceiptKindCounts,
    WriteReceiptObservationSource,
    WriteReceiptProjection,
    WriteReceiptSample,
    step_write_receipt_message_definition,
)
from perdura.kernel.execution.step_write_receipt_transform import (
    StepWriteReceiptPresentation,
    step_write_receipt_guide,
)
from perdura.kernel.vfs.dispatcher import VFSDispatcher
from perdura.primitive.identities import (
    ContextId,
    MessageId,
    OccurredAt,
    OperationId,
    RunId,
    StepId,
)
from support.rendered_item import render_one_item

_CONTEXT = ContextId("context-1")
_RUN = RunId("run-1")
_STEP = StepId("step-1")


@pytest.fixture(scope="module")
def tool_docs() -> ToolDocsSnapshot:
    registry = PluginRegistry()
    register_standard_plugins(
        PluginContext(
            plugin_name="builtin",
            egress=host_configured_egress,
            registry=registry,
            driver_registry=RuntimeDriverRegistry(VFSDispatcher(), browser_driver=None),
        )
    )
    return registry.build_tool_docs_snapshot()


def _message(payload: StepWriteReceipt, message_id: str) -> Message:
    return Message(
        meta=MessageMeta(
            id=MessageId(message_id),
            name=STEP_WRITE_RECEIPT,
            source=RuntimeMessageSource(
                kind=MessageSourceKind.RUNTIME,
                content_authority=MessageAuthority.RUNTIME,
                component_id="actor:context:run",
            ),
            at=OccurredAt(1.0),
        ),
        data=payload,
    )


def _render(payload: StepWriteReceipt, tool_docs: ToolDocsSnapshot) -> str:
    return render_one_item(
        definition=step_write_receipt_message_definition(
            reducer=lambda state, message: state
        ),
        presentation=MessagePresentation(projector=StepWriteReceiptPresentation()),
        visibility=STEP_WRITE_RECEIPT_VISIBILITY,
        message=_message(payload, "receipt-1"),
        context=AgentViewContext(tool_docs_snapshot=tool_docs),
        guide_contributions=(
            (
                MessageGuideContribution(
                    target=STEP_WRITE_RECEIPT,
                    contributor_id="step-write-receipt",
                    contributor=step_write_receipt_guide,
                    injection_rule=(
                        "Runs when a step.write_receipt Message is projected "
                        "to the Agent. Names the calls that judge the written "
                        "product: show for a partial sample, check() for "
                        "an active WorkItem whose done_when this Step's own "
                        "written path matched at Step exit."
                    ),
                ),
                "step_write_receipt",
            ),
        ),
    )


def test_a_fully_shown_file_offers_no_file_show(tool_docs: ToolDocsSnapshot) -> None:
    payload = StepWriteReceipt(
        context_id=_CONTEXT,
        run_id=_RUN,
        step_id=_STEP,
        receipt=WriteReceiptProjection(
            counts=WriteReceiptCounts(
                changed_total=1, by_kind=WriteReceiptKindCounts(text=1)
            ),
            changed=(
                WriteReceiptEntry(
                    path="notes.md",
                    kind=WriteReceiptEntryKind.TEXT,
                    size_bytes=6,
                    observed_by=WriteReceiptObservationSource.CAPTURE,
                ),
            ),
            content=(
                # `head` alone carries every line: `lines_total` equals what
                # was carried, so this sample is the whole file, not an
                # excerpt (`_sample_is_partial` is false).
                WriteReceiptContent(
                    path="notes.md",
                    sample=WriteReceiptSample(head=("hello",), lines_total=1),
                ),
            ),
        ),
    )

    text = _render(payload, tool_docs)

    assert (
        step_write_receipt_guide(
            _message(payload, "receipt-1"),
            AgentViewContext(tool_docs_snapshot=tool_docs),
        )
        == ()
    )
    assert payload.receipt.changed[0].path in text


def test_a_partial_sample_offers_file_show(tool_docs: ToolDocsSnapshot) -> None:
    lines = tuple(f"line-{index}" for index in range(200))
    payload = StepWriteReceipt(
        context_id=_CONTEXT,
        run_id=_RUN,
        step_id=_STEP,
        receipt=WriteReceiptProjection(
            counts=WriteReceiptCounts(
                changed_total=1, by_kind=WriteReceiptKindCounts(text=1)
            ),
            changed=(
                WriteReceiptEntry(
                    path="report.md",
                    kind=WriteReceiptEntryKind.TEXT,
                    size_bytes=2000,
                    observed_by=WriteReceiptObservationSource.CAPTURE,
                ),
            ),
            content=(
                WriteReceiptContent(
                    path="report.md",
                    sample=WriteReceiptSample(
                        head=lines[:8],
                        middle=lines[8:16],
                        tail=lines[-6:],
                        lines_total=200,
                    ),
                ),
            ),
        ),
    )

    text = _render(payload, tool_docs)

    assert "report.md" in text
    assert (
        step_write_receipt_guide(
            _message(payload, "receipt-1"),
            AgentViewContext(tool_docs_snapshot=tool_docs),
        )
        != ()
    )


def test_a_diffs_full_new_side_is_not_offered_a_re_show(
    tool_docs: ToolDocsSnapshot,
) -> None:
    """A diff always carries its new side whole, so it never needs `file.show`;
    `operation_ids` -- an internal Operation-authority id -- never reaches the
    rendered text (MBX-004)."""

    payload = StepWriteReceipt(
        context_id=_CONTEXT,
        run_id=_RUN,
        step_id=_STEP,
        receipt=WriteReceiptProjection(
            counts=WriteReceiptCounts(
                changed_total=1, by_kind=WriteReceiptKindCounts(text=1)
            ),
            changed=(
                WriteReceiptEntry(
                    path="edited.md",
                    kind=WriteReceiptEntryKind.TEXT,
                    size_bytes=12,
                    observed_by=WriteReceiptObservationSource.CAPTURE,
                ),
            ),
            content=(
                WriteReceiptContent(
                    path="edited.md",
                    change=CapturedFileChange(
                        path="edited.md",
                        kind=CapturedFileChangeKind.DIFF,
                        diff=WholeFileDiff(
                            path="edited.md", new_text="after\n", old_text="before\n"
                        ),
                        operation_ids=(OperationId("op-42"),),
                    ),
                ),
            ),
        ),
    )

    _render(payload, tool_docs)

    assert (
        step_write_receipt_guide(
            _message(payload, "receipt-1"),
            AgentViewContext(tool_docs_snapshot=tool_docs),
        )
        == ()
    )


def test_a_matching_checkable_work_item_is_named_by_goal(
    tool_docs: ToolDocsSnapshot,
) -> None:
    """MBX-005/MBX-009/MBX-004: `check()` is offered, named by the WorkItem's
    goal, once `checkable_work_items` names it -- the receipt never carries a
    `work_item_id` for this."""

    payload = StepWriteReceipt(
        context_id=_CONTEXT,
        run_id=_RUN,
        step_id=_STEP,
        receipt=WriteReceiptProjection(
            counts=WriteReceiptCounts(
                changed_total=1, by_kind=WriteReceiptKindCounts(text=1)
            ),
            changed=(
                WriteReceiptEntry(
                    path="digest.md",
                    kind=WriteReceiptEntryKind.TEXT,
                    size_bytes=6,
                    observed_by=WriteReceiptObservationSource.CAPTURE,
                ),
            ),
            content=(
                WriteReceiptContent(
                    path="digest.md",
                    sample=WriteReceiptSample(head=("digest",), lines_total=1),
                ),
            ),
        ),
        checkable_work_items=(WriteReceiptCheckableWorkItem(goal="Write the digest"),),
    )

    _render(payload, tool_docs)

    assert (
        step_write_receipt_guide(
            _message(payload, "receipt-1"),
            AgentViewContext(tool_docs_snapshot=tool_docs),
        )
        != ()
    )


def test_a_removal_only_receipt_asks_for_no_judgement(
    tool_docs: ToolDocsSnapshot,
) -> None:
    """A Step that only deleted files has nothing to judge (MBX-015 G1)."""

    payload = StepWriteReceipt(
        context_id=_CONTEXT,
        run_id=_RUN,
        step_id=_STEP,
        receipt=WriteReceiptProjection(
            counts=WriteReceiptCounts(
                changed_total=1, by_kind=WriteReceiptKindCounts(removed=1)
            ),
            changed=(
                WriteReceiptEntry(
                    path="obsolete.md",
                    kind=WriteReceiptEntryKind.REMOVED,
                    observed_by=WriteReceiptObservationSource.CAPTURE,
                ),
            ),
        ),
    )

    text = _render(payload, tool_docs)

    assert (
        step_write_receipt_guide(
            _message(payload, "receipt-1"),
            AgentViewContext(tool_docs_snapshot=tool_docs),
        )
        == ()
    )
    assert payload.receipt.changed[0].path in text
