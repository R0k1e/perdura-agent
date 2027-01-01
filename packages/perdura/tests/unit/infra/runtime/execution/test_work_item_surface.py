"""Agent-visible work item wait and cancellation behavior over the real kernel path.

Every call below travels the production route: the declared ``WorkItemHandle``
method, the real visible-tool invoker, the real VFS syscall dispatcher, the real
``RunOwnedOperations``, and the real Work Command definitions that decide
and reduce the canonical Work facts. The fixture isolates external providers. Public argument binding,
recorded-source admission and canonical command/reducer behavior stay real;
this component boundary makes no Host or HTTP acceptance claim.
"""

from __future__ import annotations

from collections.abc import AsyncIterator, Iterator
from contextlib import contextmanager
from pathlib import Path
from typing import ClassVar

import pytest
from helpers.code_call_operations import (
    CodeCallContext,
    CodeCallPorts,
    open_code_call_context,
)
from perdura.abi.execution.current_context import set_sandbox_ctx
from perdura.abi.execution.syscall import (
    OperationPhase,
    SyscallName,
    SyscallRequest,
)
from perdura.abi.execution.tool_invocation import set_tool_invoker
from perdura.abi.execution.tool_outcome import ToolOutcomeReport, ToolReturned
from perdura.abi.json import JsonObject, JsonValue
from perdura.abi.notice.message import (
    MessageAuthority,
)
from perdura.abi.plugin.ownership import contribution_owner_chain
from perdura.abi.tool.effect import ToolEffect
from perdura.abi.tool.handle import project_local_handle_state
from perdura.abi.tool.object_reference import OBJECT_GET, ResolvedObject
from perdura.infra.runtime.sandbox.bootstrap_builtins import (
    invoke_visible_tool_async,
    tool_contract_payload,
)
from perdura.kernel.context.change import (
    CONTEXT_CHANGED,
    ContextChanged,
    WorkChangeCause,
    WorkChangeLine,
    WorkChangeTransition,
)
from perdura.kernel.context.rows import WORK_ITEM
from perdura.kernel.context.work.commands import CREATE_WORK
from perdura.kernel.context.work.messages import WORK_CANCELLED
from perdura.kernel.context.work.models import (
    CancelWorkItem,
    CreateWorkItem,
    WorkCancellationOutcome,
    WorkCancellationReason,
    WorkCancelled,
)
from perdura.kernel.context.work.origin import WorkItemOrigin
from perdura.kernel.context.work.records import WorkItemRecord, WorkPhase
from perdura.kernel.vfs.dispatcher import VFSDispatcher
from perdura.plugins.builtin.primitives.execution_provider import (
    PrimitiveExecutionProvider,
)
from perdura.plugins.builtin.work.execution_provider import WorkExecutionProvider
from perdura.plugins.builtin.work.tools.work_handle import WorkItemHandle
from perdura.plugins.builtin.work.tools.work_tool_defs import WorkCreateTool
from perdura.primitive.identities import (
    MessageId,
    OccurredAt,
    WorkItemId,
)
from pydantic import ValidationError

_WORK_ITEM_ID = WorkItemId("work-item-surface")
_MAILBOX_MESSAGE_ID = MessageId("question-posted")


@pytest.fixture(autouse=True)
def _sandbox_dispatch() -> Iterator[None]:
    set_sandbox_ctx(None)
    set_tool_invoker(invoke_visible_tool_async)
    yield
    set_sandbox_ctx(None)
    set_tool_invoker(None)


def _creation(context: CodeCallContext) -> CreateWorkItem:
    return CreateWorkItem(
        work_item_id=_WORK_ITEM_ID,
        context_id=context.context_id,
        goal="await the answer",
        initial_refs=(_MAILBOX_MESSAGE_ID,),
        origin=WorkItemOrigin.AGENT,
        message_id=MessageId("work-item-surface-created"),
        occurred_at=OccurredAt(context.held.time),
    )


@pytest.fixture
async def context(tmp_path: Path) -> AsyncIterator[CodeCallContext]:
    """Running code, a message of the person and one active WorkItem."""

    opened = await open_code_call_context(tmp_path)
    try:
        await opened.held.hears(str(_MAILBOX_MESSAGE_ID))
        await opened.held.happens(CREATE_WORK, _creation(opened))
        yield opened
    finally:
        await opened.held.close()


async def _work(
    context: CodeCallContext, identity: str = str(_WORK_ITEM_ID)
) -> WorkItemRecord:
    item = await context.rows(lambda rows: rows.get(WORK_ITEM, identity))
    assert item is not None
    return item


class _Sandbox:
    """Sandbox surface routing every Tool call through the real kernel dispatcher."""

    run_id = None
    namespace_ref: ClassVar[dict[str, object]] = {}

    def __init__(self, context: CodeCallContext) -> None:
        self._context = context
        self.context_id = str(context.context_id)
        self.services: dict[str, object] = {}
        self._dispatcher = VFSDispatcher()
        self._dispatcher.register_kernel_ops(
            tuple(PrimitiveExecutionProvider().ops()),
            owner=contribution_owner_chain(context_lineage=(context.context_id,))[0],
        )
        self._dispatcher.register_kernel_ops(
            tuple(WorkExecutionProvider().ops()),
            owner=contribution_owner_chain(context_lineage=(context.context_id,))[0],
        )
        self.calls: list[tuple[str, JsonObject]] = []
        self.tool_outcome_reports: list[ToolOutcomeReport] = []

    @contextmanager
    def tool_scope(self, tool_name: str, effect: ToolEffect | None) -> Iterator[None]:
        del effect
        del tool_name
        yield None

    async def report_tool_outcome(self, report: ToolOutcomeReport) -> None:
        self.tool_outcome_reports.append(report)

    async def sys_call(self, name: str, arguments: JsonObject) -> JsonValue:
        if name == OBJECT_GET:
            # The CodeRun host answers this: here, from the item's own row.
            item = await _work(self._context, str(arguments["object_id"]))
            return ResolvedObject(
                handle_type="WorkItemHandle",
                fields={
                    "context_id": str(item.context_id),
                    "work_item_id": str(item.work_item_id),
                    "goal": item.goal,
                    "phase": item.phase.value,
                },
            ).model_dump(mode="json")
        self.calls.append((name, arguments))
        call = await self._context.records_call(
            name, arguments, phase=OperationPhase.EXECUTING
        )
        result = await self._dispatcher.dispatch(
            SyscallRequest(
                name=SyscallName(name),
                result_authority=MessageAuthority.RUNTIME,
                arguments=arguments,
            ),
            CodeCallPorts(self._context.executor(call, services=self.services)),
        )
        return result.value


def _bound_work_item(context: CodeCallContext) -> tuple[WorkItemHandle, _Sandbox]:
    sandbox = _Sandbox(context)
    set_sandbox_ctx(sandbox)
    handle = WorkItemHandle(
        work_item_id=str(_WORK_ITEM_ID),
        context_id=str(context.context_id),
        goal="await the answer",
        phase=WorkPhase.ACTIVE.value,
    )
    return handle, sandbox


def _mailbox_item(message_id: MessageId = _MAILBOX_MESSAGE_ID) -> str:
    """The Message id Agent code cites as a Work ref."""

    return str(message_id)


async def _committed_cancellation(context: CodeCallContext) -> WorkCancelled:
    """The one ``work.cancelled`` fact the last committed batch carries."""

    (fact,) = [
        message
        for message in await context.committed()
        if message.meta.name == WORK_CANCELLED
    ]
    return WorkCancelled.model_validate(fact.data)


async def _committed_cancel_line(context: CodeCallContext) -> WorkChangeLine:
    """The one Work line the last batch tells of the cancellation it committed."""

    committed = await context.committed()
    (cancelled,) = [item for item in committed if item.meta.name == WORK_CANCELLED]
    (changed,) = [item for item in committed if item.meta.name == CONTEXT_CHANGED]
    assert changed.meta.caused_by == cancelled.meta.id
    lines = tuple(
        line
        for line in ContextChanged.model_validate(changed.data).lines
        if isinstance(line, WorkChangeLine)
    )
    assert len(lines) == 1
    return lines[0]


async def test_foreign_context_work_handle_cannot_cancel_a_colliding_local_identity(
    context: CodeCallContext,
):
    work, sandbox = _bound_work_item(context)

    async def owned_elsewhere(request: object, operation_id: object) -> None:
        raise PermissionError("The WorkItem belongs to another Context")

    sandbox.services = {"cancel_delegated": owned_elsewhere}
    foreign = work.model_copy(update={"context_id": "foreign-context"})
    with pytest.raises(PermissionError, match="another Context"):
        await foreign.cancel()
    assert context.commands == []
    assert (await _work(context)).phase is WorkPhase.ACTIVE


@pytest.mark.parametrize("receiver", ["", 42])
async def test_work_mutation_refuses_a_malformed_explicit_context_receiver(
    context: CodeCallContext, receiver
):
    _, sandbox = _bound_work_item(context)
    with pytest.raises(ValidationError):
        await sandbox.sys_call(
            "work.cancel", {"context_id": receiver, "work_item_id": _WORK_ITEM_ID}
        )
    assert context.commands == []


@pytest.mark.anyio
async def test_complete_no_longer_accepts_an_output_refs_keyword(
    context: CodeCallContext,
) -> None:
    """COMPLETE-NO-LONGER-ACCEPTS-OUTPUT-REFS (output-refs-deletion.toml).

    ``output_refs`` is deleted outright from ``complete()``'s signature, not
    merged into ``evidence``. Passing it is a TypeError
    at the tool-call boundary, the same shape any other removed keyword
    produces -- never a kernel-level refusal, because the kernel command no
    longer has anywhere to put the value at all.
    """

    work_item, _sandbox = _bound_work_item(context)
    mailbox_item = _mailbox_item()

    with pytest.raises(TypeError, match="output_refs"):
        await work_item.complete(  # type: ignore[call-arg]
            output_refs=[{"message": mailbox_item, "kind": "file"}]
        )

    assert context.commands == []
    assert (await _work(context)).phase is WorkPhase.ACTIVE


@pytest.mark.anyio
async def test_cancel_with_no_argument_commits_the_abandoned_outcome(
    context: CodeCallContext,
) -> None:
    """CANCEL-OUTCOME-003: the default is exactly today's cancel.

    The outcome dimension is orthogonal, so the no-argument call is asserted
    field for field against what it committed before the dimension existed: the
    same reason, the same phase, the same job.changed line, and the same
    after-state. `abandoned` is a genuine default, not a compatibility shim.
    """

    work_item, sandbox = _bound_work_item(context)

    await work_item.cancel()

    cancelled = CancelWorkItem.model_validate(context.commands[-1].data)
    assert cancelled.reason is WorkCancellationReason.REQUESTED
    assert cancelled.result is WorkCancellationOutcome.ABANDONED
    assert cancelled.note is None
    committed = await _committed_cancellation(context)
    assert committed.result is WorkCancellationOutcome.ABANDONED
    assert committed.note is None
    assert committed.reason is WorkCancellationReason.REQUESTED
    line = await _committed_cancel_line(context)
    assert line.transition is WorkChangeTransition.CANCELLED
    assert line.cause is WorkChangeCause.OWNER_CALL
    assert (await _work(context)).phase is WorkPhase.CANCELLED
    assert work_item.phase == WorkPhase.CANCELLED.value
    # No Agent-authored string travels the syscall path to the committed reason.
    assert [name for name, _arguments in sandbox.calls] == ["work.cancel"]
    assert all("reason" not in arguments for _name, arguments in sandbox.calls)


@pytest.mark.anyio
async def test_a_failed_cancel_travels_from_the_call_to_the_row_and_the_line(
    context: CodeCallContext,
) -> None:
    """CANCEL-OUTCOME-007: one Agent call, one Command, one fact, one line.

    The whole chain is production: the declared WorkItemHandle method, the
    real visible-tool invoker, the real VFS dispatcher, the real
    RunOwnedOperations, the real Work Command definitions and their
    reducers. Nothing between the Agent call and the committed facts is
    replaced.
    """

    work_item, sandbox = _bound_work_item(context)
    note = "tried both documented paths; each returned 404 with no alternate route"

    after = await work_item.cancel(result="failed", note=note)

    # The submitted Command.
    submitted = CancelWorkItem.model_validate(context.commands[-1].data)
    assert submitted.work_item_id == _WORK_ITEM_ID
    assert submitted.result is WorkCancellationOutcome.FAILED
    assert submitted.note == note
    assert submitted.reason is WorkCancellationReason.REQUESTED

    # The committed work.cancelled fact.
    committed = await _committed_cancellation(context)
    assert committed.work_item_id == _WORK_ITEM_ID
    assert committed.result is WorkCancellationOutcome.FAILED
    assert committed.note == note
    assert committed.reason is WorkCancellationReason.REQUESTED

    # The committed job.changed Work line, in the same batch.
    line = await _committed_cancel_line(context)
    assert line.transition is WorkChangeTransition.CANCELLED
    assert line.cause is WorkChangeCause.OWNER_CALL
    assert line.owner_context_id == context.context_id

    # The item's own state and its Handle.
    assert (await _work(context)).phase is WorkPhase.CANCELLED
    assert work_item.phase == WorkPhase.CANCELLED.value

    # The call's own Mailbox row: the after-state, unchanged by the outcome.
    # Stated as a relation between two observations rather than as an equality
    # on one projection's key set: the same call with the default outcome
    # produces the same after-state, so the outcome reaches no handle field.
    abandoned = await open_code_call_context(context.root / "abandoned")
    await abandoned.held.hears(str(_MAILBOX_MESSAGE_ID))
    await abandoned.held.happens(CREATE_WORK, _creation(abandoned))
    abandoned_item, _abandoned_sandbox = _bound_work_item(abandoned)
    abandoned_after = await abandoned_item.cancel()
    await abandoned.held.close()

    assert after == abandoned_after
    assert after == {
        **project_local_handle_state(work_item).details,
        "active_subscriptions": [],
    }
    assert after["phase"] == WorkPhase.CANCELLED.value
    reported = sandbox.tool_outcome_reports[-1]
    assert isinstance(reported, ToolReturned)
    assert reported.value == after

    # One operation, and the Agent's account never becomes the reason.
    assert [name for name, _arguments in sandbox.calls] == ["work.cancel"]
    assert all("reason" not in arguments for _name, arguments in sandbox.calls)


@pytest.mark.anyio
@pytest.mark.parametrize(
    "kwargs",
    [
        {"result": "failed"},
        {"result": "failed", "note": None},
        {"result": "failed", "note": "   "},
    ],
    ids=["omitted", "none", "blank"],
)
async def test_a_failed_cancel_without_a_note_is_refused(
    context: CodeCallContext,
    kwargs: dict[str, object],
) -> None:
    """CANCEL-OUTCOME-002: a failed cancel without a note is refused and leaves the item active."""

    work_item, _sandbox = _bound_work_item(context)

    with pytest.raises(ValueError, match="note="):
        await work_item.cancel(**kwargs)  # type: ignore[arg-type]

    assert context.receipts == []
    assert (await _work(context)).phase is WorkPhase.ACTIVE
    assert work_item.phase == WorkPhase.ACTIVE.value


def test_cancel_contract_states_failed_requires_a_note() -> None:
    cancel_spec = next(
        method
        for method in WorkItemHandle.contract.custom_methods
        if method.name == "cancel"
    )
    description = cancel_spec.description.lower()
    assert "failed" in description
    assert "note=" in description
    assert "required" in description or "requires" in description
    assert "optional account" not in description


@pytest.mark.anyio
async def test_a_cancel_result_outside_the_closed_set_is_a_binding_refusal(
    context: CodeCallContext,
) -> None:
    """CANCEL-OUTCOME-002: a value outside the set is shape, not domain.

    The Agent is shown the tool's own signature, exactly as an out-of-set
    `work.list(phase=...)` already is, and no Operation exists.
    """

    work_item, _sandbox = _bound_work_item(context)

    with pytest.raises(TypeError):
        await work_item.cancel(result="cancelled")  # type: ignore[arg-type]

    assert context.commands == []
    assert (await _work(context)).phase is WorkPhase.ACTIVE


async def _call_create(sandbox: _Sandbox, *args: object, **kwargs: object) -> object:
    """Call the real `work.create` tool the way a Module binds it.

    The tool instance, its declared contract, and the visible-tool invoker are
    the production ones; only the sandbox behind `sys_call` is the harness.
    """

    contract = WorkCreateTool.contract
    tool = WorkCreateTool()
    tool.setup(sandbox)
    return await invoke_visible_tool_async(
        sandbox,
        tool_name="work.create",
        signature=contract.signature,
        description=contract.description,
        contract_payload=tool_contract_payload(contract),
        fn=tool,
        call_args=args,
        call_kwargs=kwargs,
    )


@pytest.mark.anyio
async def test_work_create_without_refs_records_no_citations(
    context: CodeCallContext,
) -> None:
    _work_item, sandbox = _bound_work_item(context)
    handle = await _call_create(
        sandbox, "Book the confirmed hotel stay", done_when=["the stay is booked"]
    )
    assert isinstance(handle, WorkItemHandle)
    assert (await _work(context, handle.work_item_id)).refs == ()
    assert len(context.commands) == 1


@pytest.mark.anyio
async def test_work_create_accepts_an_empty_ref_list(context: CodeCallContext) -> None:
    """Both an explicit empty list and omission record no citations."""

    _work_item, sandbox = _bound_work_item(context)

    handle = await _call_create(
        sandbox, "Book the hotel", refs=[], done_when=["the stay is booked"]
    )

    assert isinstance(handle, WorkItemHandle)
    assert len(context.commands) == 1


@pytest.mark.anyio
@pytest.mark.parametrize(
    "refs",
    [(), None, "me.task"],
    ids=["empty-tuple", "none", "bare-string"],
)
async def test_work_create_refuses_a_non_list_refs_as_a_type_error(
    context: CodeCallContext,
    refs: object,
) -> None:
    """A non-list is a type error, with no remedy essay, and no Operation."""

    _work_item, sandbox = _bound_work_item(context)

    with pytest.raises(TypeError):
        await _call_create(
            sandbox, "Book the hotel", refs=refs, done_when=["the stay is booked"]
        )

    assert context.commands == []


@pytest.mark.anyio
async def test_work_create_without_done_when_records_no_clause(
    context: CodeCallContext,
) -> None:
    _work_item, sandbox = _bound_work_item(context)
    cited = _mailbox_item()

    await _call_create(sandbox, "Book the hotel", refs=[cited])

    assert not context.commands[-1].data.done_when


@pytest.mark.anyio
@pytest.mark.parametrize(
    "done_when",
    [[], "", {"source": "return True"}],
    ids=["empty-list", "blank", "legacy-mapping"],
)
async def test_work_create_refuses_ill_shaped_done_when_before_any_operation(
    context: CodeCallContext,
    done_when: object,
) -> None:
    _work_item, sandbox = _bound_work_item(context)
    cited = _mailbox_item()

    with pytest.raises((ValueError, TypeError)):
        await _call_create(sandbox, "Book the hotel", refs=[cited], done_when=done_when)

    assert context.commands == []


_EXECUTOR_CLOCK = 10.0


@pytest.mark.anyio
async def test_a_work_create_operation_with_no_initial_refs_is_refused_at_the_host(
    context: CodeCallContext,
) -> None:
    """WCR-PATH-001: the Host executor reads `initial_refs` as required."""

    _work_item, sandbox = _bound_work_item(context)

    with pytest.raises(ValueError, match="initial_refs"):
        await sandbox.sys_call("work.create", {"goal": "Book the hotel"})

    assert context.commands == []


@pytest.mark.anyio
async def test_a_work_mutation_returns_the_items_declared_projection(
    context: CodeCallContext,
) -> None:
    """The terminal value extends the item projection with live subscriptions."""

    work_item, sandbox = _bound_work_item(context)

    cancelled = await work_item.cancel()

    projection = project_local_handle_state(work_item).details
    assert cancelled == {**projection, "active_subscriptions": []}
    assert cancelled["phase"] == WorkPhase.CANCELLED.value
    assert cancelled["goal"] == "await the answer"
    reported = sandbox.tool_outcome_reports[-1]
    assert isinstance(reported, ToolReturned)
    assert reported.value == cancelled


@pytest.mark.anyio
async def test_state_projects_the_same_fields_as_a_mutation(
    context: CodeCallContext,
) -> None:
    work_item, _sandbox = _bound_work_item(context)

    cancelled = await work_item.cancel()
    observed = await work_item.state()

    assert isinstance(cancelled, dict)
    assert cancelled["active_subscriptions"] == []
    state_fields = {
        key: value for key, value in cancelled.items() if key != "active_subscriptions"
    }
    assert {key: observed[key] for key in state_fields} == state_fields
    assert observed["reference"] == "present"


@pytest.mark.anyio
async def test_work_create_sends_every_cited_ref_as_a_required_initial_ref(
    context: CodeCallContext,
) -> None:
    """WCR-PATH-001: the tool always states `initial_refs`; none is defaulted."""

    _work_item, sandbox = _bound_work_item(context)
    cited = _mailbox_item()

    await _call_create(
        sandbox,
        "Book the hotel",
        refs=[cited],
        done_when=["the stay is booked"],
    )

    assert sandbox.calls == [
        (
            "work.create",
            {
                "goal": "Book the hotel",
                "initial_refs": [str(_MAILBOX_MESSAGE_ID)],
                "done_when": ["the stay is booked"],
            },
        )
    ]


@pytest.mark.anyio
async def test_work_create_accepts_a_done_when_sentence(
    context: CodeCallContext,
) -> None:
    _work_item, sandbox = _bound_work_item(context)
    cited = _mailbox_item()

    await _call_create(
        sandbox, "Book the hotel", refs=[cited], done_when="the stay is booked"
    )

    assert sandbox.calls == [
        (
            "work.create",
            {
                "goal": "Book the hotel",
                "initial_refs": [str(_MAILBOX_MESSAGE_ID)],
                "done_when": ["the stay is booked"],
            },
        )
    ]


@pytest.mark.anyio
async def test_a_null_work_receiver_selects_the_current_context(
    context: CodeCallContext,
):
    _, sandbox = _bound_work_item(context)
    await sandbox.sys_call(
        "work.cancel", {"context_id": None, "work_item_id": _WORK_ITEM_ID}
    )
    assert (await _work(context)).phase is WorkPhase.CANCELLED
