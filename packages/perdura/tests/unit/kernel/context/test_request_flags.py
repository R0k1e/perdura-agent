"""Every input that continues work carries the flags of the request behind it."""

import pytest
from helpers.communication_state import with_messages
from helpers.context_definitions import context_message_registry
from helpers.context_execution import bind_responsible
from perdura.abi.execution.context import ExecutionSettings
from perdura.abi.execution.process_boundary import SandboxMode
from perdura.abi.execution.run_phase import RunPhase
from perdura.abi.execution.sandbox_policy import ApprovalPolicy, RequestFlags
from perdura.abi.execution.syscall import (
    CodeRunOperationOrigin,
    OperationPhase,
    OperationRecord,
    OperationState,
)
from perdura.abi.json import JsonValue
from perdura.abi.notice.message import (
    MessageAuthority,
    MessageMeta,
    MessageSourceKind,
    RuntimeMessageSource,
    revalidate_replaced_nodes,
)
from perdura.abi.notice.message_name import MessageName, parse_message_name
from perdura.abi.notice.message_transform import MESSAGE_POSTED
from perdura.abi.notice.message_visibility import WakeNever
from perdura.abi.plugin.endpoint import (
    EndpointKind,
    context_endpoint_id,
    dashboard_endpoint_id,
)
from perdura.abi.tool.availability import AgentRole
from perdura.kernel.communication.models import (
    CommunicationEndpoint,
    ImEndpointDescriptor,
    MessageContentKind,
    PostedCommunicationMessage,
    TextMessageContent,
)
from perdura.kernel.communication.reducer import EndpointProjection
from perdura.kernel.context.code_run_state import (
    CODE_RUN_SETTLED,
    CODE_RUN_STILL_RUNNING,
    INFERENCE_CONTEXT_FULL,
    CodeRunClaim,
    CodeRunId,
    CodeRunLimit,
    CodeRunOrigin,
    CodeRunRecord,
    CodeRunState,
    CodeRunSubmission,
    ContextInferenceOrigin,
    InferenceAdmission,
    InferenceLifecycle,
    InferencePhase,
    inference_public_id,
)
from perdura.kernel.context.conversation_projection import OWN_INPUTS
from perdura.kernel.context.definitions import context_message_definitions
from perdura.kernel.context.delegation import (
    DELEGATION_SETTLED,
    WORK_CANCEL_REQUESTED,
    WORK_IDLE_REMINDED,
)
from perdura.kernel.context.delegation_records import DelegationRecord
from perdura.kernel.context.events.messages import EVENT_FIRED, EVENT_TIMER_MISSED
from perdura.kernel.context.events.models import (
    EventState,
    EventSubscription,
    EventSubscriptionRecord,
)
from perdura.kernel.context.events.source_failure import SOURCE_FAILURE_MESSAGE_NAMES
from perdura.kernel.context.metadata_commands import CONTEXT_METADATA_CHANGED
from perdura.kernel.context.models import ContextDeclarations, ContextRecord
from perdura.kernel.context.received_message import CONTEXT_MESSAGE_RECEIVED
from perdura.kernel.context.request_flags import (
    INPUT_FLAGS,
    carried_flags,
    configurations_read_for_flags,
    posted_flags,
)
from perdura.kernel.context.resolution import ContextLineage, resolve_context
from perdura.kernel.context.result_delivered import CONTEXT_RESULT_DELIVERED
from perdura.kernel.context.skill.commands import RUN_SKILL_DEACTIVATED
from perdura.kernel.context.state import ContextState
from perdura.kernel.delivery.messages import DELIVERY_SUCCEEDED
from perdura.kernel.inbox.frame import RunInboxFrame
from perdura.kernel.inbox.models import InboxEntry, InboxState
from perdura.kernel.run.configuration_storage import configuration_ref
from perdura.kernel.run.models import RunInvocation, RunRecord
from perdura.kernel.run.runtime_projection import (
    code_run_security,
    limit_beside_running_code,
    limit_sentence,
    narrowest_flags,
)
from perdura.kernel.syscall.messages import SYSCALL_SUCCEEDED
from perdura.primitive.derived_index import DerivedIndex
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

pytestmark = pytest.mark.contract_family("runtime.execution")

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


def _run(
    record: ContextRecord, identity: str, sandbox: SandboxMode, *, recorded: bool
) -> RunRecord:
    return RunRecord.model_construct(
        invocation=RunInvocation(
            context_id=_OWNER,
            run_id=RunId(identity),
            operation_id=OperationId(identity),
        ),
        permission_goal_epoch=0,
        phase=RunPhase.SUCCEEDED,
        request_flags=RequestFlags(sandbox=sandbox) if recorded else None,
        transition_message_id=MessageId(f"{identity}-ended"),
        configuration=resolve_context(
            ContextLineage(nodes=(record,)),
            defaults=ExecutionSettings(
                sandbox=_INSTANCE.sandbox, approval=_INSTANCE.approval
            ),
            run_sandbox=sandbox,
        ),
    )


def _state(
    *,
    goal_epoch: int = 0,
    layer: AgentRole = AgentRole.PERSONAL,
    recorded: bool = True,
):
    """Two requests of one goal, each with code, a timer, a call and a delegation."""

    record = ContextRecord(
        context_id=_OWNER,
        parent_context_id=None,
        layer=layer,
        title="Research",
        instructions="Keep the ledger",
        permission_goal_epoch=goal_epoch,
    )
    state = bind_responsible(ContextState(record=record))
    owner = state.communication.endpoint(context_endpoint_id(_OWNER))
    helper = owner.model_copy(
        update={
            "endpoint": owner.endpoint.model_copy(
                update={
                    "endpoint_id": context_endpoint_id(_HELPER),
                    "descriptor": owner.endpoint.descriptor.model_copy(
                        update={"context_id": _HELPER}
                    ),
                }
            )
        }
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
    return state.model_copy(
        update={
            "communication": state.communication.model_copy(
                update={
                    "endpoints": (*state.communication.endpoints, helper, dashboard)
                }
            ),
            "runs": tuple(
                _run(record, identity, sandbox, recorded=recorded)
                for identity, sandbox in _SANDBOXES.items()
            ),
            "code_runs": CodeRunState(
                records=tuple(
                    CodeRunRecord(
                        seq=seq,
                        code_run_id=CodeRunId(f"{identity}-{kind}"),
                        submitted_message_id=MessageId(f"{identity}-{kind}-sent"),
                        submitted_at=_AT,
                        origin=CodeRunOrigin.INFERENCE
                        if kind == "code"
                        else CodeRunOrigin.SUBSCRIPTION,
                        run_id=RunId(identity) if kind == "code" else None,
                        subscription_id=SubscriptionId(f"{identity}-timer")
                        if kind == "action"
                        else None,
                        claim_id=MessageId(f"{identity}-{kind}-claim"),
                        work_item_ids=(WorkItemId(f"{identity}-work"),)
                        if kind == "code"
                        else (),
                    )
                    for seq, (identity, kind) in enumerate(
                        (identity, kind)
                        for identity in _SANDBOXES
                        for kind in ("code", "action")
                    )
                )
            ),
            "events": EventState.model_construct(
                subscriptions=tuple(
                    sorted(
                        (
                            *(
                                EventSubscriptionRecord.model_construct(
                                    subscription=EventSubscription.model_construct(
                                        subscription_id=SubscriptionId(
                                            f"{identity}-timer"
                                        ),
                                        registered_by_run_id=RunId(identity),
                                        request_flags=None,
                                    )
                                )
                                for identity in _SANDBOXES
                            ),
                            # Code registered these; they name no Run, only flags.
                            *(
                                EventSubscriptionRecord.model_construct(
                                    subscription=EventSubscription.model_construct(
                                        subscription_id=SubscriptionId(
                                            f"{identity}-{kind}"
                                        ),
                                        registered_by_run_id=None,
                                        request_flags=RequestFlags(sandbox=sandbox),
                                    )
                                )
                                for identity, sandbox in _SANDBOXES.items()
                                for kind in ("watch", "hook")
                            ),
                        ),
                        # Events are looked up by a sorted search.
                        key=lambda record: record.subscription.subscription_id,
                    )
                )
            ),
            "operations": OperationState.model_construct(
                operations=tuple(
                    OperationRecord.model_construct(
                        operation_id=OperationId(f"{identity}-call"),
                        context_id=_OWNER,
                        run_id=None,
                        phase=OperationPhase.EXECUTING,
                        origin=CodeRunOperationOrigin(
                            claim_message_id=MessageId(f"{identity}-code-claim")
                        ),
                        result=None,
                    )
                    for identity in _SANDBOXES
                )
            ),
            "delegations": tuple(
                DelegationRecord(
                    delegation_id=MessageId(f"{identity}-delegation"),
                    receiver_context_id=_HELPER,
                    work_item_id=WorkItemId(f"{identity}-delegated"),
                    request_message_id=MessageId(f"{identity}-asked"),
                    task="Sum the ledger",
                    sent_at=_AT,
                    code_run_id=CodeRunId(f"{identity}-code"),
                )
                for identity in _SANDBOXES
            ),
        }
    )


def _native_state(
    *, layer: AgentRole = AgentRole.PERSONAL, goal_epoch: int = 0
) -> ContextState:
    state = _state(layer=layer, goal_epoch=goal_epoch)
    admissions = tuple(
        InferenceAdmission(
            context_id=state.record.context_id,
            origin=ContextInferenceOrigin(
                operation_id=run.invocation.operation_id,
                input_message_id=MessageId(f"{run.invocation.run_id}-input"),
            ),
            admission_message_id=MessageId(f"{run.invocation.run_id}-admitted"),
            admitted_at=_AT,
            request_message_id=MessageId(f"{run.invocation.run_id}-input"),
            configuration_ref=configuration_ref(run.configuration),
            request_flags=run.request_flags or RequestFlags(),
            permission_goal_epoch=run.permission_goal_epoch,
            goal_revision=0,
            responsible_endpoint_id=context_endpoint_id(_OWNER),
            lifecycle=InferenceLifecycle(
                phase=InferencePhase.SUCCEEDED,
                terminal_message_id=run.transition_message_id,
                settled_at=_AT,
            ),
        )
        for run in state.runs
    )
    return state.model_copy(
        update={
            "runs": (),
            "code_runs": state.code_runs.model_copy(
                update={
                    "admissions": admissions,
                    "records": tuple(
                        item.model_copy(
                            update={
                                "inference_id": None
                                if item.run_id is None
                                else OperationId(str(item.run_id)),
                                "run_id": None,
                            }
                        )
                        for item in state.code_runs.records
                    ),
                }
            ),
        }
    )


def _carried(
    state: ContextState, input_id: str | None, *, recovery_of: str | None = None
) -> RequestFlags:
    return carried_flags(
        state,
        None if input_id is None else MessageId(input_id),
        recovery_of=None if recovery_of is None else RunId(recovery_of),
        instance=_INSTANCE,
    )


def _with_fact(
    state: ContextState, name: MessageName, payload: JsonValue, *, version: int = 1
) -> ContextState:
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
        source_context_id=state.record.context_id,
        source_message_id=frame.message_id,
        frame=frame,
    )
    return state.model_copy(update={"inbox": InboxState(entries=(entry,))})


def _with_messages(
    state: ContextState, *messages: PostedCommunicationMessage
) -> ContextState:
    return state.model_copy(
        update={"communication": with_messages(state.communication, messages)}
    )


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
        lambda run: {"claim": _claim(f"{run}-code"), "outcome": "succeeded"},
    ),
    "subscription-code-result": (
        CODE_RUN_SETTLED,
        lambda run: {"claim": _claim(f"{run}-action"), "outcome": "failed"},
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
                "operation_id": "inference",
                "input_message_id": "asked",
            },
            "input_message_id": "asked",
            "progress_chain": "chain",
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
            "source": {
                "kind": "timer",
                "schedule_id": "schedule",
                "fired_at": 1,
                "fire_ordinal": 1,
            },
        },
    ),
    "file": (
        EVENT_FIRED,
        lambda run: {
            "subscription_id": f"{run}-watch",
            "source": {
                "kind": "file",
                "path": "inbox/one.txt",
                "change": "created",
                "occurred_at": 1,
            },
        },
    ),
    "webhook": (
        EVENT_FIRED,
        lambda run: {
            "subscription_id": f"{run}-hook",
            "source": {
                "kind": "webhook",
                "endpoint_id": "orders",
                "event_name": "order.created",
                "headers": [],
                "payload": {"order": "42"},
                "occurred_at": 1,
            },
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
    assert _carried(_state(), None, recovery_of=run) == expected
    assert _carried(_state(), f"{run}-ended") == expected


def test_a_new_goal_ends_the_flags_of_the_old_one() -> None:
    name, payload = _FACTS["code-result"]
    for run in _SANDBOXES:
        state = _with_fact(_state(goal_epoch=1), name, payload(run))
        assert _carried(state, "input") == RequestFlags()
        assert _carried(state, None, recovery_of=run) == RequestFlags()


def test_an_input_without_a_known_request_takes_the_narrowest_flags() -> None:
    assert _carried(_state(), "unknown") == RequestFlags(sandbox=SandboxMode.READ_ONLY)
    untraced = _with_fact(
        _state(), CODE_RUN_SETTLED, {"claim": _claim("lost"), "outcome": "succeeded"}
    )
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
    state = _with_messages(_state(layer=AgentRole.WORKSPACE), message)
    state = state.model_copy(
        update={
            "record": state.record.model_copy(update={"parent_context_id": _HELPER})
        }
    )
    assert _carried(state, "input") == RequestFlags()


def test_a_posted_message_states_the_flags_of_the_code_that_sent_it() -> None:
    sent = _message(
        context_endpoint_id(_OWNER), identity="sent", code_run_id="wide-code"
    )
    state = _with_messages(_state(), sent)
    assert posted_flags(state, sent) == RequestFlags(sandbox=SandboxMode.FULL_ACCESS)
    record = state.code_runs.records[0]
    for item in state.code_runs.records:
        if item.code_run_id == "wide-code":
            record = item
    limit = CodeRunLimit(
        flags=RequestFlags(sandbox=SandboxMode.READ_ONLY),
        beside=CodeRunId("narrow-code"),
    )
    limited = state.model_copy(
        update={
            "code_runs": state.code_runs.with_record(
                record.model_copy(update={"limit": limit})
            )
        }
    )
    assert posted_flags(limited, sent) == limit.flags
    delivery = _with_fact(
        limited,
        DELIVERY_SUCCEEDED,
        {
            "delivery_id": "delivery",
            "message_id": str(sent.message_id),
            "provider_receipt": {"receipt_id": "accepted"},
            "circuit_breaker": {"provider": "feishu"},
        },
    )
    assert _carried(delivery, "input") == limit.flags


def _waking_inputs() -> frozenset[MessageName]:
    """Every Message the model can be woken by, as the registry declares them."""

    registry = context_message_registry()
    return OWN_INPUTS | {
        item.name
        for item in context_message_definitions()
        if registry.has_visibility(item.name)
        and not isinstance(registry.resolve_visibility(item.name).wake, WakeNever)
    }


def test_every_kind_of_input_states_where_its_flags_come_from() -> None:
    """A new waking Message without an entry in `INPUT_FLAGS` fails here."""

    messages = {MESSAGE_POSTED, CONTEXT_MESSAGE_RECEIVED}
    assert _waking_inputs() - messages - INPUT_FLAGS.keys() == set()
    assert {name for name, source in INPUT_FLAGS.items() if source is None} == set(
        SOURCE_FAILURE_MESSAGE_NAMES
    )


def test_a_recorded_run_is_never_opened_for_its_flags() -> None:
    """An ended Run's configuration is read for an older record only, and alone."""

    name, payload = _FACTS["code-result"]
    for recorded, read in ((True, ()), (False, (RunId("narrow"),))):
        state = _with_fact(_state(recorded=recorded), name, payload("narrow"))
        assert (
            configurations_read_for_flags(state, MessageId("input"), recovery_of=None)
            == read
        )
        assert _carried(state, "input") == RequestFlags(sandbox=SandboxMode.READ_ONLY)


def test_an_old_input_without_a_source_goes_by_unfinished_and_latest_work() -> None:
    state = _state(recorded=False)
    ended = state.model_copy(
        update={"operations": OperationState.model_construct(operations=())}
    )
    assert configurations_read_for_flags(
        ended, MessageId("unknown"), recovery_of=None
    ) == (RunId("wide"),)
    assert _carried(ended, "unknown") == RequestFlags()
    assert _carried(state, "unknown") == RequestFlags(sandbox=SandboxMode.READ_ONLY)


def test_a_child_takes_the_flags_its_parent_states_for_the_work() -> None:
    stated = RequestFlags(sandbox=SandboxMode.READ_ONLY)
    state = _with_messages(
        _state(layer=AgentRole.CHILD),
        _message(context_endpoint_id(_HELPER), request_flags=stated),
    )
    state = state.model_copy(
        update={
            "record": state.record.model_copy(update={"parent_context_id": _HELPER})
        }
    )
    assert _carried(state, "input") == stated
    unstated = _with_messages(state, _message(context_endpoint_id(_HELPER)))
    assert _carried(unstated, "input") == RequestFlags()


def test_a_child_opens_under_the_flags_of_the_work_that_created_it() -> None:
    state = _state(layer=AgentRole.CHILD)
    state = state.model_copy(
        update={
            "runs": (),
            "record": state.record.model_copy(
                update={
                    "opened_message_id": MessageId("opened"),
                    "declarations": ContextDeclarations(
                        settings=ExecutionSettings(sandbox=SandboxMode.READ_ONLY)
                    ),
                }
            ),
        }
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
    state = _state()
    running = CodeRunClaim.model_validate(_claim("narrow-code"))
    submission = CodeRunSubmission.model_construct(
        code_run_id=running.code_run_id,
        context_id=_OWNER,
        subscription_id=None,
        inference_origin=ContextInferenceOrigin(
            run_id=RunId("narrow"),
            operation_id=OperationId("inference"),
            input_message_id=MessageId("asked"),
        ),
    )
    state = state.model_copy(
        update={
            "code_runs": state.code_runs.model_copy(
                update={"pending": (submission,), "running": (running,)}
            )
        }
    )
    wide = RequestFlags(sandbox=SandboxMode.FULL_ACCESS)
    limit = limit_beside_running_code(state, wide, instance=_INSTANCE)
    assert limit == CodeRunLimit(
        flags=RequestFlags(sandbox=SandboxMode.READ_ONLY),
        beside=running.code_run_id,
    )
    read_only = RequestFlags(sandbox=SandboxMode.READ_ONLY)
    assert limit_beside_running_code(state, read_only, instance=_INSTANCE) is None

    record = state.code_runs.record(CodeRunId("wide-code"))
    assert record is not None
    limited = state.model_copy(
        update={
            "code_runs": state.code_runs.with_record(
                record.model_copy(update={"limit": limit})
            )
        }
    )
    own = submission.model_copy(update={"code_run_id": record.code_run_id})
    assert code_run_security(limited, own) == limit.flags
    assert "CodeRun narrow-code" in (limit_sentence(limited, own.code_run_id) or "")
    # What the limited code started goes on under its request's own flags.
    name, payload = _FACTS["code-result"]
    assert _carried(_with_fact(limited, name, payload("wide")), "input") == wide


@pytest.mark.parametrize("layer", (AgentRole.PERSONAL, AgentRole.WORKSPACE))
def test_native_inputs_use_their_own_recorded_authority_after_admission(layer) -> None:
    state = _native_state(layer=layer)
    narrow = RequestFlags(sandbox=SandboxMode.READ_ONLY, approval=ApprovalPolicy.NEVER)
    posted = _with_messages(
        state,
        _message(dashboard_endpoint_id(_OWNER), request_flags=narrow),
    )
    assert not posted.runs
    assert _carried(posted, "input") == narrow
    assert _carried(posted, "narrow-ended") == RequestFlags(
        sandbox=SandboxMode.READ_ONLY
    )
    assert (
        configurations_read_for_flags(
            posted, MessageId("narrow-ended"), recovery_of=None
        )
        == ()
    )
    ordinary = _with_messages(state, _message(dashboard_endpoint_id(_OWNER)))
    assert _carried(ordinary, "input") == RequestFlags()


def test_unnamed_native_input_keeps_the_latest_and_unfinished_request_flags() -> None:
    state = _native_state().model_copy(
        update={"operations": OperationState.model_construct(operations=())}
    )
    # The latest recorded request is wide; instance settings still narrow
    # an input with unknown source.
    assert _carried(state, "unknown") == RequestFlags()
    narrow, wide = state.code_runs.admissions
    active = narrow.model_copy(update={"lifecycle": InferenceLifecycle()})
    state = state.model_copy(
        update={
            "code_runs": state.code_runs.model_copy(
                update={"admissions": (wide, active)}
            )
        }
    )
    assert _carried(state, "unknown") == RequestFlags(sandbox=SandboxMode.READ_ONLY)


def test_native_code_result_and_control_use_the_actual_inference_id() -> None:
    state = _native_state()
    name, payload = _FACTS["code-result"]
    expected = RequestFlags(sandbox=SandboxMode.READ_ONLY)
    settled = _with_fact(state, name, payload("narrow"))
    assert _carried(settled, "input") == expected
    assert (
        configurations_read_for_flags(settled, MessageId("input"), recovery_of=None)
        == ()
    )
    controlled = state.model_copy(
        update={
            "record": state.record.model_copy(
                update={
                    "control_message_id": MessageId("retry-input"),
                    "control_inference_id": OperationId("narrow"),
                }
            )
        }
    )
    assert _carried(controlled, "retry-input") == expected
    assert (
        configurations_read_for_flags(
            controlled, MessageId("retry-input"), recovery_of=None
        )
        == ()
    )


def test_native_terminal_from_an_old_goal_does_not_carry_its_flags() -> None:
    state = _native_state(goal_epoch=1)
    assert _carried(state, "narrow-ended") == RequestFlags()


def test_native_subscription_code_messages_carry_the_subscription_flags() -> None:
    narrow = RequestFlags(sandbox=SandboxMode.READ_ONLY)
    state = _native_state(layer=AgentRole.WORKSPACE)
    action = state.code_runs.record(CodeRunId("narrow-action"))
    assert action is not None
    state = state.model_copy(
        update={
            "code_runs": state.code_runs.with_record(
                action.model_copy(
                    update={"subscription_id": SubscriptionId("narrow-watch")}
                )
            )
        }
    )
    sent = _message(
        context_endpoint_id(_OWNER), identity="sent", code_run_id="narrow-action"
    )
    reply = _message(context_endpoint_id(_HELPER), reply_to="sent")
    state = _with_messages(state, sent, reply)
    assert posted_flags(state, sent) == narrow
    assert _carried(state, "input") == narrow


def test_active_inference_index_carries_exact_authority_between_state_versions(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setenv("PERDURA_CROSS_CHECK_INCREMENTAL_STATE", "1")
    narrow, wide = _native_state().code_runs.admissions
    queued = narrow.model_copy(update={"lifecycle": InferenceLifecycle()})
    queue = CodeRunState().with_inference_admission(queued)
    assert queue.active_inference() is queued
    carried = queue.model_copy()
    assert carried.active_inference() is queued
    updated = carried.with_inference_skills(queued.origin.operation_id, ())
    active = updated.active_inference()
    assert active is not None and active.current_execution_skills == ()
    assert active.origin == queued.origin
    with_retained = updated.with_inference_admission(wide)
    assert with_retained.active_inference() is active

    # A cold reader validates the same persisted evidence, including a retained
    # historical admission supplied after the active one during upgrade.
    reopened = CodeRunState.model_validate(with_retained.model_dump())
    assert reopened.active_inference() == active
    installed = revalidate_replaced_nodes(
        with_retained,
        previous=updated,
        model_type=CodeRunState,
        location="active-inference append",
    )
    assert installed.active_inference() == active
    copied = installed.model_copy()
    assert (
        revalidate_replaced_nodes(
            copied,
            previous=installed,
            model_type=CodeRunState,
            location="active-inference unchanged",
        ).active_inference()
        == active
    )
    terminal = narrow.lifecycle
    assert terminal is not None
    settled = with_retained.with_inference_lifecycle(
        queued.origin.operation_id, terminal
    )
    assert settled.active_inference() is None
    assert settled.admissions[-1] is wide
    assert settled.admissions[0].lifecycle == terminal
    assert with_retained.active_inference() is active

    duplicate = wide.model_copy(update={"lifecycle": InferenceLifecycle()})
    with pytest.raises(ValueError, match="active Inference"):
        updated.with_inference_admission(duplicate)
    with pytest.raises(ValueError, match="active Inference"):
        CodeRunState(admissions=(queued, duplicate))
    damaged = CodeRunState.model_construct(admissions=(queued, duplicate))
    with pytest.raises(ValueError, match="active Inference"):
        damaged.active_inference()


def test_actor_revalidation_carries_active_inference_index(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.delenv("PERDURA_CROSS_CHECK_INCREMENTAL_STATE", raising=False)
    narrow, wide = _native_state().code_runs.admissions
    queued = narrow.model_copy(update={"lifecycle": InferenceLifecycle()})
    owner = CodeRunState().with_inference_admission(queued)
    retained = owner.with_inference_admission(wide)
    assert retained.active_inference() is queued
    rebuilds = 0
    lookup = DerivedIndex.of

    def counted(index, state, build):
        def measured():
            nonlocal rebuilds
            if isinstance(state, CodeRunState):
                rebuilds += 1
            return build()

        return lookup(index, state, measured)

    monkeypatch.setattr(DerivedIndex, "of", counted)
    installed = revalidate_replaced_nodes(
        retained,
        previous=owner,
        model_type=CodeRunState,
        location="Actor installed native inference state",
    )
    assert installed.active_inference() == queued
    assert rebuilds == 0
    copied = installed.model_copy(update={"uses_stored_goal_revision": True})
    advanced = revalidate_replaced_nodes(
        copied,
        previous=installed,
        model_type=CodeRunState,
        location="Actor unchanged native inference state",
    )
    assert advanced.active_inference() == queued
    assert rebuilds == 0


def test_retained_alias_and_direct_inference_identity_keep_exact_authority() -> None:
    state = _native_state()
    narrow, wide = state.code_runs.admissions
    legacy_id = RunId("distinct-retained-run")
    retained = narrow.model_copy(
        update={
            "origin": narrow.origin.model_copy(update={"run_id": legacy_id}),
            "legacy_proof_message_id": MessageId("old-provider-request"),
        }
    )
    restored = CodeRunState.model_validate(
        state.code_runs.model_copy(update={"admissions": (retained, wide)}).model_dump()
    )
    assert restored.inference_admission(narrow.origin.operation_id) == retained
    assert restored.admission_for_legacy_run(legacy_id) == retained
    assert restored.inference_for_public_id(legacy_id) == retained
    assert inference_public_id(retained.origin) == legacy_id
    canonical = InferenceAddress(str(legacy_id))
    direct = InferenceAddress(str(narrow.origin.operation_id))
    assert restored.inference_for_public_id(direct) == retained
    assert restored.canonical_inference_address(direct) == canonical
    assert restored.canonical_inference_address(canonical) == canonical
    wide_address = InferenceAddress(str(wide.origin.operation_id))
    assert restored.canonical_inference_address(wide_address) == wide_address
    assert (
        restored.admission_for_legacy_run(RunId(str(wide.origin.operation_id))) is None
    )
    assert (
        restored.inference_for_public_id(RunId(str(wide.origin.operation_id))) == wide
    )
    assert wide.origin.run_id is None

    state = state.model_copy(update={"code_runs": restored})
    assert _carried(state, None, recovery_of=str(legacy_id)) == RequestFlags(
        sandbox=SandboxMode.READ_ONLY
    )
    assert configurations_read_for_flags(state, None, recovery_of=legacy_id) == ()

    # An old alias can coincide with another native Inference's actual id.
    # The read boundary must refuse that address while direct authority remains exact.
    collision = retained.model_copy(
        update={
            "origin": retained.origin.model_copy(
                update={"run_id": RunId(str(wide.origin.operation_id))}
            )
        }
    )
    ambiguous = restored.model_copy(update={"admissions": (collision, wide)})
    with pytest.raises(ValueError, match="ambiguously"):
        ambiguous.inference_for_public_id(RunId(str(wide.origin.operation_id)))
    with pytest.raises(ValueError, match="ambiguously"):
        ambiguous.canonical_inference_address(direct)
    assert ambiguous.inference_admission(wide.origin.operation_id) == wide
