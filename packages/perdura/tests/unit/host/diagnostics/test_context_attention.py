"""Attention navigation preserves canonical diagnostic owner and Step identity."""

import pytest
from helpers.held_contexts import HeldContext, HeldContexts
from helpers.inbox_entries import inbox_entry
from helpers.work_rows import queued_inference
from perdura.abi.observability import AttentionKind, ContextUnavailableCause
from perdura.abi.runtime_diagnostics import (
    RuntimeDiagnosticCode,
    RuntimeDiagnosticRecord,
    RuntimeDiagnosticSeverity,
)
from perdura.abi.tool.availability import AgentRole
from perdura.app.context_actor_access import ContextRuntimeUnavailableError
from perdura.infra.diagnostics.attention import build_attention_view
from perdura.kernel.context.code_run_state import InferenceLifecycle, InferencePhase
from perdura.kernel.context.flag_rows import refused_inputs
from perdura.kernel.context.models import ContextRecord
from perdura.kernel.context.result_delivered import CONTEXT_RESULT_DELIVERED
from perdura.kernel.context.rows import INFERENCE
from perdura.primitive.identities import (
    ContextId,
    InferenceAddress,
    MessageId,
    OccurredAt,
    RunId,
)

_HOST_RUN = "application-current"


class _Reads(HeldContexts):
    """The Contexts of an Instance, as its diagnostics ask them."""

    def __init__(self, *names: str) -> None:
        super().__init__(
            HeldContext(
                ContextRecord(
                    context_id=ContextId(name),
                    parent_context_id=None,
                    layer=AgentRole.PERSONAL,
                    title="Context",
                    instructions="Inspect",
                )
            )
            for name in names
        )
        self._names = tuple(ContextId(name) for name in names)

    def context_ids(self) -> tuple[ContextId, ...]:
        return self._names

    def require_available(self, context_id: ContextId) -> None:
        self.at(context_id)


_READS = _Reads("one", "two")


@pytest.mark.anyio
async def test_same_opaque_run_names_remain_separate_and_keep_the_recorded_step():
    records = tuple(
        RuntimeDiagnosticRecord(
            diagnostic_id=f"diagnostic-{owner}",
            context_id=ContextId(owner),
            inference_id=InferenceAddress("same-run"),
            code_run_id="same-step",
            severity=RuntimeDiagnosticSeverity.ERROR,
            code=RuntimeDiagnosticCode.INFERENCE_FAILED,
            occurred_at=1,
            summary="Provider refused",
        )
        for owner in ("one", "two", "temporarily-unavailable")
    )
    view = await build_attention_view(
        _READS, host_runtime_id=_HOST_RUN, diagnostics=records, limit=20
    )
    assert {
        (
            item.context_id,
            item.inference_id,
            item.latest_code_run_id,
            item.latest_code_run_number,
        )
        for item in view
    } == {
        (ContextId(owner), RunId("same-run"), "same-step", None)
        for owner in ("one", "two", "temporarily-unavailable")
    }
    assert all(item.occurrence_count == 1 for item in view)
    scoped = await build_attention_view(
        _READS,
        host_runtime_id=_HOST_RUN,
        diagnostics=records,
        limit=20,
        context_id=ContextId("one"),
    )
    assert tuple(item.context_id for item in scoped) == (ContextId("one"),)


class UnavailableReads(_Reads):
    """The rows of `one` answer as ever; its owner is known to have failed."""

    def require_available(self, context_id):
        if context_id == ContextId("one"):
            raise ContextRuntimeUnavailableError(context_id)
        super().require_available(context_id)


@pytest.mark.anyio
async def test_unavailable_owner_retains_recorded_fault_and_sibling_attention():
    records = tuple(
        RuntimeDiagnosticRecord(
            diagnostic_id=key,
            context_id=owner,
            inference_id=None if run is None else InferenceAddress(str(run)),
            severity=RuntimeDiagnosticSeverity.ERROR,
            code=code,
            occurred_at=1,
            summary=key,
        )
        for key, owner, run, code in (
            (
                "owner-failed",
                ContextId("one"),
                None,
                RuntimeDiagnosticCode.CONTEXT_OWNER_FAILED,
            ),
            (
                "unknown-run-state",
                ContextId("one"),
                RunId("old-run"),
                RuntimeDiagnosticCode.INFERENCE_FAILED,
            ),
            (
                "sibling",
                ContextId("two"),
                RunId("same-run"),
                RuntimeDiagnosticCode.INFERENCE_FAILED,
            ),
        )
    )
    view = await build_attention_view(
        UnavailableReads("one", "two"),
        host_runtime_id=_HOST_RUN,
        diagnostics=records,
        limit=20,
    )
    assert {(item.context_id, item.inference_id, item.subject) for item in view} == {
        (ContextId("one"), None, RuntimeDiagnosticCode.CONTEXT_OWNER_FAILED.value),
        (ContextId("one"), None, ContextUnavailableCause.OWNER_FAILED.value),
        (
            ContextId("two"),
            RunId("same-run"),
            RuntimeDiagnosticCode.INFERENCE_FAILED.value,
        ),
    }
    scoped = await build_attention_view(
        UnavailableReads("one", "two"),
        host_runtime_id=_HOST_RUN,
        diagnostics=records,
        limit=20,
        context_id=ContextId("one"),
    )
    assert {(item.kind, item.context_id, item.inference_id) for item in scoped} == {
        (AttentionKind.DIAGNOSTIC, ContextId("one"), None),
        (AttentionKind.CONTEXT_UNAVAILABLE, ContextId("one"), None),
    }
    # A Run of an owner that cannot open has no readable state to report.
    assert (
        await build_attention_view(
            UnavailableReads("one", "two"),
            host_runtime_id=_HOST_RUN,
            diagnostics=records,
            limit=20,
            context_id=ContextId("one"),
            inference_id=InferenceAddress("old-run"),
        )
        == ()
    )
    # Without a recorded fault the unavailable owner is still one item, never a
    # failed query.
    (only,) = await build_attention_view(
        UnavailableReads("one", "two"),
        host_runtime_id=_HOST_RUN,
        diagnostics=(),
        limit=20,
    )
    assert (only.kind, only.context_id, only.unavailable_context_id) == (
        AttentionKind.CONTEXT_UNAVAILABLE,
        ContextId("one"),
        ContextId("one"),
    )


async def test_an_input_of_unknown_work_waits_only_for_the_next_message() -> None:
    """The page says what frees it, and the next Inference does."""

    reads = _Reads("one")
    held = reads.at(ContextId("one"))

    async def said() -> list[str]:
        view = await build_attention_view(
            reads, host_runtime_id=_HOST_RUN, diagnostics=(), limit=20
        )
        return [item.summary for item in view if item.kind is AttentionKind.INPUT_WAITS]

    ended = InferenceLifecycle(
        phase=InferencePhase.SUCCEEDED,
        terminal_message_id=MessageId("ended"),
        settled_at=OccurredAt(5),
    )
    told = inbox_entry(
        MessageId("told"),
        source_context_id=ContextId("one"),
        name=str(CONTEXT_RESULT_DELIVERED),
        payload={
            "context_id": "below",
            "operation_id": "not-recorded",
            "owner_run_id": "released-run",
            "title": None,
            "files": [{"id": "file-1", "name": "report.md"}],
        },
    )
    held.write(lambda tx: tx.put(queued_inference("lost", lifecycle=ended), told))
    assert await said() == []
    held.damage(INFERENCE.name, "lost")
    (waits,) = await said()
    assert "write it a new message, and it reads both" in waits
    held.write(lambda tx: tx.put(queued_inference("next", lifecycle=ended)))
    assert not any("write it a new message" in text for text in await said())
    assert held.ask(refused_inputs) == ()
