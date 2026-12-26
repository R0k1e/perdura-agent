"""Every input that continues work carries the flags of the request behind it."""

import pytest
from helpers.context_execution import responsible_descriptor
from helpers.held_contexts import HeldContext
from helpers.work_rows import subscribes
from perdura.abi.execution.context import ExecutionSettings
from perdura.abi.execution.process_boundary import SandboxMode
from perdura.abi.execution.sandbox_policy import ApprovalPolicy, RequestFlags
from perdura.abi.execution.syscall import (
    CodeRunOperationOrigin,
    OperationPhase,
    SyscallName,
    SyscallRequest,
)
from perdura.abi.json import JsonValue
from perdura.abi.notice.message import (
    MessageAuthority,
    MessageMeta,
    MessageSourceKind,
    RuntimeMessageSource,
)
from perdura.abi.notice.message_name import MessageName, parse_message_name
from perdura.abi.plugin.endpoint import (
    EndpointKind,
    context_endpoint_id,
    dashboard_endpoint_id,
)
from perdura.abi.tool.availability import AgentRole
from perdura.kernel.communication.channel_records import EndpointProjection
from perdura.kernel.communication.models import (
    CommunicationEndpoint,
    ImEndpointDescriptor,
    MessageContentKind,
    PostedCommunicationMessage,
    TextMessageContent,
)
from perdura.kernel.context.code_run_state import (
    CODE_RUN_SETTLED,
    CODE_RUN_STILL_RUNNING,
    INFERENCE_CONTEXT_FULL,
    CodeRunClaim,
    CodeRunId,
    CodeRunLimit,
    CodeRunOrigin,
    CodeRunRecord,
    ContextInferenceOrigin,
    InferenceAdmission,
    InferenceLifecycle,
    InferencePhase,
)
from perdura.kernel.context.configuration_reference import RunConfigurationRef
from perdura.kernel.context.definitions import context_message_definitions
from perdura.kernel.context.delegation import (
    DELEGATION_SETTLED,
    WORK_CANCEL_REQUESTED,
    WORK_IDLE_REMINDED,
)
from perdura.kernel.context.delegation_records import Delegation
from perdura.kernel.context.events.messages import EVENT_FIRED, EVENT_TIMER_MISSED
from perdura.kernel.context.flag_rows import (
    AGENT_INPUT_NAMES,
    carried_flags,
    code_run_flags,
    limit_beside_running_code,
    posted_flags,
    refused_inputs,
    submitted_flags,
)
from perdura.kernel.context.metadata_commands import CONTEXT_METADATA_CHANGED
from perdura.kernel.context.models import ContextDeclarations, ContextRecord
from perdura.kernel.context.result_delivered import CONTEXT_RESULT_DELIVERED
from perdura.kernel.context.rows import (
    CODE_RUN_CLAIM,
    CODE_RUN_RECORD,
    DELEGATION,
    ENDPOINT,
    INFERENCE,
    INPUT,
    MESSAGE,
    OPERATION,
    SUBSCRIPTION,
    addressed_inference,
)
from perdura.kernel.context.skill.commands import RUN_SKILL_DEACTIVATED
from perdura.kernel.inbox.frame import RunInboxFrame
from perdura.kernel.inbox.models import InboxEntry
from perdura.kernel.messaging.message_log import StoredRowInvalid
from perdura.kernel.operation.records import NativeOperationRecord
from perdura.kernel.run.runtime_projection import narrowest_flags
from perdura.kernel.syscall.messages import SYSCALL_SUCCEEDED
from perdura.primitive.identities import (
    ChannelId,
    ContextId,
    InferenceAddress,
    LogPosition,
    MessageId,
    OccurredAt,
    OperationId,
    RunId,
    RuntimeComponentId,
    SchemaVersion,
    SubscriptionId,
    WorkItemId,
)

_AT = OccurredAt(1)
_OWNER = ContextId("research")
_HELPER = ContextId("helper")
_INSTANCE = RequestFlags(
    sandbox=SandboxMode.WORKSPACE_WRITE, approval=ApprovalPolicy.ON_REQUEST
)
_SANDBOXES = {
    "narrow": SandboxMode.READ_ONLY,
    "wide": SandboxMode.FULL_ACCESS,
}


def _endpoint(context_id: ContextId) -> EndpointProjection:
    return EndpointProjection(
        endpoint=CommunicationEndpoint(
            endpoint_id=context_endpoint_id(context_id),
            descriptor=responsible_descriptor(context_id),
        ),
        registered_at=_AT,
    )


def _admission(identity: str, sandbox: SandboxMode) -> InferenceAdmission:
    """One ended Inference, which an older history recorded as the Run of one name."""

    return InferenceAdmission(
        context_id=_OWNER,
        origin=ContextInferenceOrigin(
            run_id=RunId(identity),
            operation_id=OperationId(identity),
            input_message_id=MessageId(f"{identity}-input"),
        ),
        legacy_proof_message_id=MessageId(f"{identity}-provider-request"),
        admission_message_id=MessageId(f"{identity}-admitted"),
        admitted_at=_AT,
        request_message_id=MessageId(f"{identity}-input"),
        configuration_ref=RunConfigurationRef(sha256="0" * 64, size=1),
        request_flags=RequestFlags(sandbox=sandbox),
        permission_goal_epoch=0,
        goal_revision=0,
        responsible_endpoint_id=context_endpoint_id(_OWNER),
        lifecycle=InferenceLifecycle(
            phase=InferencePhase.SUCCEEDED,
            terminal_message_id=MessageId(f"{identity}-ended"),
            settled_at=_AT,
        ),
    )


def _code_record(seq: int, identity: str, kind: str) -> CodeRunRecord:
    return CodeRunRecord(
        seq=seq,
        code_run_id=CodeRunId(f"{identity}-{kind}"),
        submitted_message_id=MessageId(f"{identity}-{kind}-sent"),
        submitted_at=_AT,
        origin=CodeRunOrigin.INFERENCE
        if kind == "code"
        else CodeRunOrigin.SUBSCRIPTION,
        inference_id=OperationId(identity) if kind == "code" else None,
        subscription_id=SubscriptionId(f"{identity}-timer")
        if kind == "action"
        else None,
        claim_id=MessageId(f"{identity}-{kind}-claim"),
        work_item_ids=(WorkItemId(f"{identity}-work"),) if kind == "code" else (),
    )


def _open_call(identity: str) -> NativeOperationRecord:
    return NativeOperationRecord(
        operation_id=OperationId(f"{identity}-call"),
        context_id=_OWNER,
        run_id=None,
        host_handle_source_operation_id=None,
        origin=CodeRunOperationOrigin(
            claim_message_id=MessageId(f"{identity}-code-claim")
        ),
        request=SyscallRequest(
            name=SyscallName("communication.channel.send"),
            result_authority=MessageAuthority.RUNTIME,
            arguments={},
        ),
        request_message_id=MessageId(f"{identity}-call:requested"),
        requested_at=_AT,
        phase=OperationPhase.EXECUTING,
        deadline_at=None,
    )


def _subscriptions():
    for identity, sandbox in _SANDBOXES.items():
        # The timer names what registered it; code registered the others,
        # which name no Run, only flags.
        for kind, run, flags in (
            ("timer", RunId(identity), None),
            ("watch", None, RequestFlags(sandbox=sandbox)),
            ("hook", None, RequestFlags(sandbox=sandbox)),
        ):
            record = subscribes(f"{identity}-{kind}", f"{identity}-work")
            yield record.model_copy(
                update={
                    "subscription": record.subscription.model_copy(
                        update={
                            "owner_context_id": _OWNER,
                            "registered_by_run_id": run,
                            "request_flags": flags,
                        }
                    )
                }
            )


def _state(
    *,
    goal_epoch: int = 0,
    layer: AgentRole = AgentRole.PERSONAL,
    parent: ContextId | None = None,
    requests: bool = True,
    calls: bool = True,
    **declared: object,
) -> HeldContext:
    """Two requests of one goal, each with code, a timer, a call and a delegation."""

    held = HeldContext(
        ContextRecord(
            context_id=_OWNER,
            parent_context_id=parent,
            layer=layer,
            title="Research",
            instructions="Keep the ledger",
            permission_goal_epoch=goal_epoch,
            **declared,
        )
    )
    dashboard = EndpointProjection(
        endpoint=CommunicationEndpoint(
            endpoint_id=dashboard_endpoint_id(_OWNER),
            descriptor=ImEndpointDescriptor(
                kind=EndpointKind.IM,
                platform="dashboard",
                connection="default",
                session=_OWNER,
                name="Operator",
                owner_context_id=_OWNER,
                profile_id=None,
                profile_owner=None,
            ),
        ),
        registered_at=_AT,
    )
    rows = [
        (ENDPOINT, _endpoint(_OWNER)),
        (ENDPOINT, _endpoint(_HELPER)),
        (ENDPOINT, dashboard),
    ]
    if requests:
        rows += [(INFERENCE, _admission(*item)) for item in _SANDBOXES.items()]
    rows += [
        (CODE_RUN_RECORD, _code_record(seq, identity, kind))
        for seq, (identity, kind) in enumerate(
            (identity, kind) for identity in _SANDBOXES for kind in ("code", "action")
        )
    ]
    rows += [(SUBSCRIPTION, record) for record in _subscriptions()]
    if calls:
        rows += [(OPERATION, _open_call(identity)) for identity in _SANDBOXES]
    rows += [
        (
            DELEGATION,
            Delegation(
                delegation_id=MessageId(f"{identity}-delegation"),
                receiver_context_id=_HELPER,
                work_item_id=WorkItemId(f"{identity}-delegated"),
                request_message_id=MessageId(f"{identity}-asked"),
                task="Sum the ledger",
                sent_at=_AT,
                code_run_id=CodeRunId(f"{identity}-code"),
            ),
        )
        for identity in _SANDBOXES
    ]
    return _put(held, *rows)


def _put(held: HeldContext, *rows: tuple[object, object]) -> HeldContext:
    held.write(lambda tx: [tx.put(row) for _kind, row in rows])
    return held


def _carried(held: HeldContext, input_id: str | None) -> RequestFlags:
    return held.ask(
        lambda rows: carried_flags(
            rows,
            None if input_id is None else MessageId(input_id),
            instance=_INSTANCE,
        )
    )


def _posted(held: HeldContext, sent: PostedCommunicationMessage):
    return held.ask(lambda rows: posted_flags(rows, sent))


def _with_fact(
    held: HeldContext, name: MessageName, payload: JsonValue, *, version: int = 1
) -> HeldContext:
    frame = RunInboxFrame(
        message_id=MessageId("input"),
        schema_version=SchemaVersion(version),
        meta=MessageMeta(
            id=MessageId("input"),
            name=name,
            at=_AT,
            source=RuntimeMessageSource(
                kind=MessageSourceKind.RUNTIME,
                content_authority=MessageAuthority.RUNTIME,
                component_id=RuntimeComponentId("test"),
            ),
        ),
        payload=payload,
    )
    entry = InboxEntry(
        message_id=frame.message_id,
        position=LogPosition(1),
        source_context_id=_OWNER,
        source_message_id=frame.message_id,
        frame=frame,
    )
    return _put(held, (INPUT, entry))


def _with_messages(
    held: HeldContext, *messages: PostedCommunicationMessage
) -> HeldContext:
    return _put(held, *((MESSAGE, message) for message in messages))


def _message(
    sender: str,
    *,
    identity: str = "input",
    reply_to: str | None = None,
    code_run_id: str | None = None,
    request_flags: RequestFlags | None = None,
) -> PostedCommunicationMessage:
    return PostedCommunicationMessage(
        message_id=MessageId(identity),
        channel_id=ChannelId("channel"),
        sender_endpoint_id=sender,
        content=TextMessageContent(kind=MessageContentKind.TEXT, text="Go on"),
        attachments=(),
        reply_to=None if reply_to is None else MessageId(reply_to),
        occurred_at=_AT,
        origin=None,
        code_run_id=code_run_id,
        request_flags=request_flags,
    )


def _claim(code_run_id: str) -> dict[str, JsonValue]:
    return {
        "code_run_id": code_run_id,
        "context_id": str(_OWNER),
        "claim_id": f"{code_run_id}-claim",
    }


_FACTS = {
    "code-result": (
        CODE_RUN_SETTLED,
        lambda run: {"code_run_id": f"{run}-code"},
    ),
    "subscription-code-result": (
        CODE_RUN_SETTLED,
        lambda run: {"code_run_id": f"{run}-action"},
    ),
    "long-running-reminder": (
        CODE_RUN_STILL_RUNNING,
        lambda run: _claim(f"{run}-code") | {"ordinal": 1, "elapsed_seconds": 600.0},
    ),
    "context-full": (
        INFERENCE_CONTEXT_FULL,
        lambda run: {
            "context_id": str(_OWNER),
            "inference_origin": {
                "run_id": run,
                "operation_id": run,
                "input_message_id": "asked",
            },
            "input_message_id": "asked",
            "progress_chain": "chain",
            "progress_limited": False,
            "maintenance_request_id": "maintain",
            "reason": "full",
        },
    ),
    "idle-work": (
        WORK_IDLE_REMINDED,
        lambda run: {
            "context_id": str(_OWNER),
            "after_run_id": run,
            "open_work_item_ids": [f"{run}-work"],
        },
    ),
    "delegation-result": (
        DELEGATION_SETTLED,
        lambda run: {
            "delegation_id": f"{run}-delegation",
            "receiver_context_id": str(_HELPER),
            "work_item_id": f"{run}-delegated",
            "outcome": {
                "phase": "completed",
                "terminal_message_id": "done",
            },
        },
    ),
    "work-cancel": (
        WORK_CANCEL_REQUESTED,
        lambda run: {"work_item_id": f"{run}-work"},
    ),
    "timer": (
        EVENT_FIRED,
        lambda run: {
            "subscription_id": f"{run}-timer",
        },
    ),
    "file": (
        EVENT_FIRED,
        lambda run: {
            "subscription_id": f"{run}-watch",
        },
    ),
    "webhook": (
        EVENT_FIRED,
        lambda run: {
            "subscription_id": f"{run}-hook",
        },
    ),
    "missed-timer": (
        EVENT_TIMER_MISSED,
        lambda run: {
            "subscription_id": f"{run}-timer",
            "owner_context_id": str(_OWNER),
            "schedule_id": "schedule",
            "missed_count": 1,
            "first_missed_at": 1,
            "last_missed_at": 1,
            "next_due_at": None,
        },
    ),
    "call-end": (SYSCALL_SUCCEEDED, lambda run: {"operation_id": f"{run}-call"}),
    "delivered-result": (
        CONTEXT_RESULT_DELIVERED,
        lambda run: {"operation_id": f"{run}-call", "owner_run_id": run},
    ),
    "plugin-fact": (
        parse_message_name("file.shown"),
        lambda run: {"operation_id": f"{run}-call"},
    ),
    "skill": (
        RUN_SKILL_DEACTIVATED,
        lambda run: {"context_id": str(_OWNER), "run_id": run, "name": "ledger"},
    ),
}


@pytest.mark.parametrize("run", _SANDBOXES)
@pytest.mark.parametrize("fact", _FACTS)
def test_a_fact_about_started_work_carries_its_flags(fact: str, run: str) -> None:
    name, payload = _FACTS[fact]
    state = _with_fact(_state(), name, payload(run))
    assert _carried(state, "input") == RequestFlags(sandbox=_SANDBOXES[run])


@pytest.mark.parametrize("run", _SANDBOXES)
def test_a_recovery_and_a_retry_carry_the_flags_they_go_on_from(run: str) -> None:
    expected = RequestFlags(sandbox=_SANDBOXES[run])
    assert _carried(_state(), f"{run}-ended") == expected


@pytest.mark.parametrize("told_by", ["result", "reply"])
def test_a_damaged_delegation_widens_no_flags(told_by: str) -> None:
    """The narrow request has ended and a wide one followed: neither is assumed."""

    name, payload = _FACTS["delegation-result"]
    reply = _message(context_endpoint_id(_HELPER), reply_to="narrow-asked")
    state = _state(calls=False)
    if told_by == "reply":
        _with_messages(state, reply)
    else:
        _with_fact(state, name, payload("narrow"))
    assert _carried(state, "input") == RequestFlags(sandbox=SandboxMode.READ_ONLY)
    state.damage(DELEGATION.name, "narrow-delegation")
    with pytest.raises(StoredRowInvalid) as refused:
        _carried(state, "input")
    assert (refused.value.kind, refused.value.key) == (
        DELEGATION.name,
        "narrow-delegation",
    )


def test_a_damaged_inference_widens_no_flags() -> None:
    """The narrow request has ended and a wide one followed: neither is assumed."""

    name, payload = _FACTS["code-result"]
    state = _with_fact(_state(calls=False), name, payload("narrow"))
    assert _carried(state, "input") == RequestFlags(sandbox=SandboxMode.READ_ONLY)
    state.damage(INFERENCE.name, "narrow")
    with pytest.raises(StoredRowInvalid):
        _carried(state, "input")
    ((_waiting, damage),) = state.ask(refused_inputs)
    assert (damage.kind, damage.key) == (INFERENCE.name, "narrow")


def test_code_of_a_damaged_inference_may_do_the_least() -> None:
    least = RequestFlags(sandbox=SandboxMode.READ_ONLY, approval=ApprovalPolicy.NEVER)
    running = CodeRunClaim.model_validate(_claim("wide-code"))
    state = _put(_state(), (CODE_RUN_CLAIM, running))
    record = state.ask(lambda rows: rows.get(CODE_RUN_RECORD, "wide-code"))
    assert record is not None
    state.damage(INFERENCE.name, "wide")
    assert state.ask(lambda rows: code_run_flags(rows, record)) == least
    # Code of another request beside it takes no more, for one process runs both.
    limit = state.ask(
        lambda rows: limit_beside_running_code(
            rows,
            RequestFlags(sandbox=SandboxMode.FULL_ACCESS),
            instance=_INSTANCE,
        )
    )
    assert limit == CodeRunLimit(flags=least, beside=running.code_run_id)


def test_a_new_goal_ends_the_flags_of_the_old_one() -> None:
    name, payload = _FACTS["code-result"]
    for run in _SANDBOXES:
        state = _with_fact(_state(goal_epoch=1), name, payload(run))
        assert _carried(state, "input") == RequestFlags()
        assert _carried(state, f"{run}-ended") == RequestFlags()


def test_an_input_without_a_known_request_takes_the_narrowest_flags() -> None:
    assert _carried(_state(), "unknown") == RequestFlags(sandbox=SandboxMode.READ_ONLY)
    untraced = _with_fact(_state(), CODE_RUN_SETTLED, {"code_run_id": "lost"})
    assert _carried(untraced, "input") == RequestFlags(sandbox=SandboxMode.READ_ONLY)


def test_a_message_from_a_person_starts_its_own_request() -> None:
    state = _with_messages(_state(), _message(dashboard_endpoint_id(_OWNER)))
    assert _carried(state, "input") == RequestFlags()
    changed = _with_fact(_state(), CONTEXT_METADATA_CHANGED, {})
    assert _carried(changed, "input") == RequestFlags()


@pytest.mark.parametrize("run", _SANDBOXES)
@pytest.mark.parametrize("asked", ["message", "delegation"])
def test_a_reply_from_below_goes_on_with_the_work_that_asked(
    run: str, asked: str
) -> None:
    question = _message(
        context_endpoint_id(_OWNER), identity="question", code_run_id=f"{run}-code"
    )
    reply = _message(
        context_endpoint_id(_HELPER),
        reply_to="question" if asked == "message" else f"{run}-asked",
    )
    state = _with_messages(_state(), question, reply)
    assert _carried(state, "input") == RequestFlags(sandbox=_SANDBOXES[run])


@pytest.mark.parametrize("sent", [SandboxMode.READ_ONLY, None])
def test_a_message_from_below_stays_within_the_work_that_sent_it(
    sent: SandboxMode | None,
) -> None:
    """Asked or not, and also after every request of the sender has ended."""

    flags = RequestFlags(sandbox=sent)
    ended = _state(layer=AgentRole.WORKSPACE)
    unasked = _with_messages(
        ended, _message(context_endpoint_id(_HELPER), request_flags=flags)
    )
    assert _carried(unasked, "input") == flags
    question = _message(
        context_endpoint_id(_OWNER), identity="question", code_run_id="wide-code"
    )
    reply = _message(
        context_endpoint_id(_HELPER), reply_to="question", request_flags=flags
    )
    assert _carried(_with_messages(ended, question, reply), "input") == RequestFlags(
        sandbox=sent or SandboxMode.FULL_ACCESS
    )


def test_a_message_from_another_workspace_leaves_the_flags_of_this_one() -> None:
    narrow = RequestFlags(sandbox=SandboxMode.READ_ONLY)
    message = _message(context_endpoint_id(_HELPER), request_flags=narrow)
    assert _carried(_with_messages(_state(), message), "input") == RequestFlags()
    state = _with_messages(_state(layer=AgentRole.WORKSPACE, parent=_HELPER), message)
    assert _carried(state, "input") == RequestFlags()


def test_a_posted_message_states_the_flags_of_the_code_that_sent_it() -> None:
    sent = _message(
        context_endpoint_id(_OWNER), identity="sent", code_run_id="wide-code"
    )
    state = _with_messages(_state(), sent)
    assert _posted(state, sent) == RequestFlags(sandbox=SandboxMode.FULL_ACCESS)
    record = state.ask(lambda rows: rows.get(CODE_RUN_RECORD, "wide-code"))
    limit = CodeRunLimit(
        flags=RequestFlags(sandbox=SandboxMode.READ_ONLY),
        beside=CodeRunId("narrow-code"),
    )
    limited = _put(state, (CODE_RUN_RECORD, record.model_copy(update={"limit": limit})))
    assert _posted(limited, sent) == limit.flags
    delivery = _with_fact(
        limited,
        SYSCALL_SUCCEEDED,
        {
            "operation_id": "send-1",
            "result": {"value": {"receipt_id": "accepted"}},
        },
    )
    assert _carried(delivery, "input") == limit.flags


# The facts that are no input. A received message reads as the posted one it copies.
_NO_INPUTS = frozenset(
    """
    code_run.cancel_requested code_run.claimed code_run.namespace_observed
    code_run.submitted communication.channel_closed communication.channel_created
    communication.channel_renamed communication.endpoint_registered
    communication.endpoint_removed communication.member_added
    communication.member_removed communication.read_cursor_advanced
    context.builtin_plugins_upgraded context.changed context.close_requested
    context.closed context.controlled context.conversation_input_assigned
    context.creation_activated context.edited context.inference_skill_activated
    context.inference_skill_deactivated context.input_routed
    context.maintenance_requested context.message_received context.opened
    context.permissions_changed context.plugin_bound
    context.plugin_configuration_released context.plugin_configured
    context.plugin_disabled context.plugin_released context.reclaim_archived
    context.reference_attached context.reference_unlinked context.reopened
    context.resource_exported context.resource_grants_changed
    context.resource_registered context.resource_removed context.secret_changed
    context.settings_changed context.steps_carried context.workspace_grant_revoked
    context.workspace_granted event.source_condition_failed
    event.subscription_cancelled event.subscription_registered
    event.subscription_resumed event.subscription_updated inference.admitted
    inference.prompt_recorded inference.reply_recorded inference.request_recorded
    inference.terminated observation.show result.version_published run.admitted
    run.cancel_requested run.compression_requested run.context_budget_unrelievable
    run.failed run.maintenance_requested run.named run.opening_brief
    run.pause_requested run.started schedule.cancelled schedule.fired
    schedule.registered step.check_receipt step.exit_recorded step.started
    step.write_receipt syscall.authorization_noted syscall.execution_started
    syscall.postponed syscall.queued syscall.requested value.adopted work.cancelled
    work.completed work.created work.delegated work.started work.updated
    """.split()
)


def test_every_kind_of_input_states_where_its_flags_come_from() -> None:
    """A new fact fails here until it has an entry or is said to be no input."""

    facts = {str(item.name) for item in context_message_definitions()}
    released = {
        "handle.ready",
        "run.skill_activated",
        "run.skill_deactivated",
        "step.report",
    }
    inputs = {str(name) for name in AGENT_INPUT_NAMES}
    assert inputs.isdisjoint(_NO_INPUTS)
    assert facts == inputs | _NO_INPUTS | released


def test_an_old_input_without_a_source_goes_by_unfinished_and_latest_work() -> None:
    assert _carried(_state(calls=False), "unknown") == RequestFlags()
    assert _carried(_state(), "unknown") == RequestFlags(sandbox=SandboxMode.READ_ONLY)


def test_a_child_takes_the_flags_its_parent_states_for_the_work() -> None:
    stated = RequestFlags(sandbox=SandboxMode.READ_ONLY)
    state = _with_messages(
        _state(layer=AgentRole.CHILD, parent=_HELPER),
        _message(context_endpoint_id(_HELPER), request_flags=stated),
    )
    assert _carried(state, "input") == stated
    unstated = _with_messages(
        _state(layer=AgentRole.CHILD, parent=_HELPER),
        _message(context_endpoint_id(_HELPER)),
    )
    assert _carried(unstated, "input") == RequestFlags()


def test_a_child_opens_under_the_flags_of_the_work_that_created_it() -> None:
    state = _state(
        layer=AgentRole.CHILD,
        requests=False,
        opened_message_id=MessageId("opened"),
        declarations=ContextDeclarations(
            settings=ExecutionSettings(sandbox=SandboxMode.READ_ONLY)
        ),
    )
    assert _carried(state, "opened") == RequestFlags(sandbox=SandboxMode.READ_ONLY)


def test_the_narrowest_flags_are_chosen_for_each_field() -> None:
    never = RequestFlags(sandbox=SandboxMode.FULL_ACCESS, approval=ApprovalPolicy.NEVER)
    read_only = RequestFlags(sandbox=SandboxMode.READ_ONLY)
    assert narrowest_flags((never, read_only), instance=_INSTANCE) == RequestFlags(
        sandbox=SandboxMode.READ_ONLY, approval=ApprovalPolicy.NEVER
    )
    # A field the Instance decides stays the Instance's while it is narrowest.
    assert (
        narrowest_flags(
            (RequestFlags(), RequestFlags(sandbox=SandboxMode.FULL_ACCESS)),
            instance=_INSTANCE,
        )
        == RequestFlags()
    )


def test_code_beside_narrower_code_records_whose_flags_it_has() -> None:
    running = CodeRunClaim.model_validate(_claim("narrow-code"))
    state = _put(_state(), (CODE_RUN_CLAIM, running))

    def beside(flags: RequestFlags) -> CodeRunLimit | None:
        return state.ask(
            lambda rows: limit_beside_running_code(rows, flags, instance=_INSTANCE)
        )

    wide = RequestFlags(sandbox=SandboxMode.FULL_ACCESS)
    limit = beside(wide)
    assert limit == CodeRunLimit(
        flags=RequestFlags(sandbox=SandboxMode.READ_ONLY),
        beside=running.code_run_id,
    )
    assert beside(RequestFlags(sandbox=SandboxMode.READ_ONLY)) is None

    record = state.ask(lambda rows: rows.get(CODE_RUN_RECORD, "wide-code"))
    assert record is not None
    limited = record.model_copy(update={"limit": limit})
    _put(state, (CODE_RUN_RECORD, limited))
    assert state.ask(lambda rows: code_run_flags(rows, limited)) == limit.flags
    _flags, reason = state.ask(lambda rows: submitted_flags(rows, limited.code_run_id))
    assert "CodeRun narrow-code" in (reason or "")
    # What the limited code started goes on under its request's own flags.
    name, payload = _FACTS["code-result"]
    assert _carried(_with_fact(state, name, payload("wide")), "input") == wide


@pytest.mark.parametrize("layer", (AgentRole.PERSONAL, AgentRole.WORKSPACE))
def test_native_inputs_use_their_own_recorded_authority_after_admission(layer) -> None:
    narrow = RequestFlags(sandbox=SandboxMode.READ_ONLY, approval=ApprovalPolicy.NEVER)
    posted = _with_messages(
        _state(layer=layer),
        _message(dashboard_endpoint_id(_OWNER), request_flags=narrow),
    )
    assert _carried(posted, "input") == narrow
    assert _carried(posted, "narrow-ended") == RequestFlags(
        sandbox=SandboxMode.READ_ONLY
    )
    ordinary = _with_messages(
        _state(layer=layer), _message(dashboard_endpoint_id(_OWNER))
    )
    assert _carried(ordinary, "input") == RequestFlags()


def test_unnamed_native_input_keeps_the_latest_and_unfinished_request_flags() -> None:
    state = _state(calls=False)
    # The latest recorded request is wide; instance settings still narrow
    # an input with unknown source.
    assert _carried(state, "unknown") == RequestFlags()
    active = _admission("narrow", SandboxMode.READ_ONLY).model_copy(
        update={"lifecycle": InferenceLifecycle()}
    )
    _put(
        state,
        (INFERENCE, active),
        (INFERENCE, _admission("wide", SandboxMode.FULL_ACCESS)),
    )
    assert _carried(state, "unknown") == RequestFlags(sandbox=SandboxMode.READ_ONLY)


def test_native_code_result_and_control_use_the_actual_inference_id() -> None:
    name, payload = _FACTS["code-result"]
    expected = RequestFlags(sandbox=SandboxMode.READ_ONLY)
    settled = _with_fact(_state(), name, payload("narrow"))
    assert _carried(settled, "input") == expected
    controlled = _state(
        control_message_id=MessageId("retry-input"),
        control_inference_id=OperationId("narrow"),
    )
    assert _carried(controlled, "retry-input") == expected


def test_native_terminal_from_an_old_goal_does_not_carry_its_flags() -> None:
    assert _carried(_state(goal_epoch=1), "narrow-ended") == RequestFlags()


def test_native_subscription_code_messages_carry_the_subscription_flags() -> None:
    narrow = RequestFlags(sandbox=SandboxMode.READ_ONLY)
    action = _code_record(1, "narrow", "action").model_copy(
        update={"subscription_id": SubscriptionId("narrow-watch")}
    )
    sent = _message(
        context_endpoint_id(_OWNER), identity="sent", code_run_id="narrow-action"
    )
    reply = _message(context_endpoint_id(_HELPER), reply_to="sent")
    state = _with_messages(
        _put(_state(layer=AgentRole.WORKSPACE), (CODE_RUN_RECORD, action)), sent, reply
    )
    assert _posted(state, sent) == narrow
    assert _carried(state, "input") == narrow


def test_retained_alias_and_direct_inference_identity_keep_exact_authority() -> None:
    retained = _admission("narrow", SandboxMode.READ_ONLY)
    retained = retained.model_copy(
        update={
            "origin": retained.origin.model_copy(
                update={"run_id": RunId("distinct-retained-run")}
            )
        }
    )
    wide = _admission("wide", SandboxMode.FULL_ACCESS)
    wide = wide.model_copy(
        update={
            "origin": wide.origin.model_copy(update={"run_id": None}),
            "legacy_proof_message_id": None,
        }
    )
    state = _put(_state(requests=False), (INFERENCE, retained), (INFERENCE, wide))

    def named(address: str) -> InferenceAdmission | None:
        return state.ask(
            lambda rows: addressed_inference(rows, InferenceAddress(address))
        )

    assert named("narrow") == retained
    assert named("distinct-retained-run") == retained
    assert named("wide") == wide
    assert _carried(state, "narrow-ended") == RequestFlags(
        sandbox=SandboxMode.READ_ONLY
    )

    # An old alias can coincide with another native Inference's actual id.
    # The read boundary must refuse that address while direct authority remains exact.
    _put(
        state,
        (
            INFERENCE,
            retained.model_copy(
                update={
                    "origin": retained.origin.model_copy(
                        update={"run_id": RunId("wide")}
                    )
                }
            ),
        ),
    )
    with pytest.raises(ValueError, match="ambiguously"):
        named("wide")
