"""Lifecycle dispatch for Handles across one Python-runtime replacement.

``HandleSpec.lifecycle_kind`` is the single authority for what happens to a
Handle when the runtime is replaced. ``DURABLE_CONTROL`` is reconciled against
the kernel state that owns it, ``RESOURCE`` is reconciled against the
host-resident driver that owns its external runtime object (a persistent
shell session, a browser session, a background download): that object lives
in the driver, not in the sandboxed Python runtime that was replaced, so it is
observed through the same Context-held authority used at Step start.
``LOGICAL_VIEW`` produced by a declared pure attribute is rebuilt from identity
without acquiring a resource or replaying input; other logical views are dropped. Every binding is resolved
independently, so one malformed Handle cannot prevent ordinary values or other
Handles from being installed.
"""

from __future__ import annotations

from collections.abc import Mapping

from perdura.abi.json import JsonValue, validate_json_value
from perdura.abi.notice.agent_context import (
    AgentDataPlaneHandleRecovery,
    AgentHandleRecoveryOutcome,
)
from perdura.abi.plugin.interaction_protocol import INTERACTION_REQUEST_HANDLE_TYPES
from perdura.abi.plugin.ownership import (
    ContributionOwnerChain,
)
from perdura.abi.tool.handle import handle_capabilities, require_declared_states
from perdura.abi.tool.handle_status import (
    HandleCapability,
    HandleStates,
    ReferenceState,
    SessionState,
)
from perdura.abi.tool.specification import HandleLifecycleKind
from perdura.kernel.context.observation import ContextObservationMessages
from perdura.kernel.execution.handle_authorities import (
    BROWSER_WAIT_HANDLE_TYPE,
    CODE_HANDLE_TYPE,
    CONTEXT_HANDLE_TYPE,
    EMAIL_CONNECT_HANDLE_TYPE,
    EVENT_SUBSCRIPTION_HANDLE_TYPE,
    IM_ACTIVATION_HANDLE_TYPE,
    IM_SETUP_HANDLE_TYPE,
    WEB_REQUEST_HANDLE_TYPE,
    WEB_SEARCH_HANDLE_TYPE,
    WORK_ITEM_HANDLE_TYPE,
    CommunicationMessageAuthority,
    ContextAuthority,
    ContextStateReader,
    DurableControlAuthority,
    DurableControlObservation,
    EventSubscriptionAuthority,
    HeldObjectAuthority,
    InteractionRequestAuthority,
    OperationAuthority,
    ResourceAuthorityIndex,
    WorkItemAuthority,
)
from perdura.kernel.execution.handle_registry import (
    HandleClassRegistry,
    handle_spec_for_class,
)
from perdura.kernel.execution.namespace_generation import (
    NamespaceHandleBinding,
    RestoredHandleBinding,
)
from perdura.primitive.identities import ContextId, RunId
from pydantic import BaseModel, ConfigDict


def context_state_durable_control_authorities(
    reader: ContextStateReader,
    context_id: ContextId,
    run_id: RunId,
    *,
    messages: ContextObservationMessages,
    user_timezone: str | None = None,
) -> dict[str, DurableControlAuthority]:
    """Return the kernel authority for every host-readable durable Handle type."""

    return {
        WORK_ITEM_HANDLE_TYPE: WorkItemAuthority(
            reader=reader,
            context_id=context_id,
            run_id=run_id,
            user_timezone=user_timezone,
        ),
        CONTEXT_HANDLE_TYPE: ContextAuthority(reader=reader, messages=messages),
        CODE_HANDLE_TYPE: OperationAuthority(reader=reader, context_id=context_id),
        WEB_SEARCH_HANDLE_TYPE: OperationAuthority(
            reader=reader, context_id=context_id
        ),
        WEB_REQUEST_HANDLE_TYPE: OperationAuthority(
            reader=reader, context_id=context_id
        ),
        EMAIL_CONNECT_HANDLE_TYPE: OperationAuthority(
            reader=reader, context_id=context_id
        ),
        IM_SETUP_HANDLE_TYPE: OperationAuthority(reader=reader, context_id=context_id),
        IM_ACTIVATION_HANDLE_TYPE: OperationAuthority(
            reader=reader, context_id=context_id
        ),
        BROWSER_WAIT_HANDLE_TYPE: OperationAuthority(
            reader=reader, context_id=context_id
        ),
        "CommunicationMessageHandle": CommunicationMessageAuthority(
            reader=reader, context_id=context_id
        ),
        EVENT_SUBSCRIPTION_HANDLE_TYPE: EventSubscriptionAuthority(
            reader=reader,
            context_id=context_id,
        ),
        **{
            handle_type: InteractionRequestAuthority(
                reader=reader,
                context_id=context_id,
                intent=intent,
            )
            for intent, handle_type in INTERACTION_REQUEST_HANDLE_TYPES.items()
        },
    }


class HandleRecoveryPlan(BaseModel):
    """The Handles to install and the report of what every name lost."""

    model_config = ConfigDict(frozen=True, extra="forbid")

    handles: tuple[RestoredHandleBinding, ...] = ()
    report: tuple[AgentDataPlaneHandleRecovery, ...] = ()


def _entry(
    binding: NamespaceHandleBinding,
    outcome: AgentHandleRecoveryOutcome,
    detail: str,
) -> AgentDataPlaneHandleRecovery:
    return AgentDataPlaneHandleRecovery(
        public_path=binding.public_path,
        handle_type=binding.handle_type,
        outcome=outcome,
        detail=detail,
    )


def _validated_fields(
    binding: NamespaceHandleBinding,
    data: Mapping[str, object],
    states: HandleStates,
    handle_classes: HandleClassRegistry,
) -> tuple[tuple[str, JsonValue], ...]:
    """Prove the Handle builds here, then carry exactly the fields it was built from.

    Validation runs on the host so the whole binding set is known constructible
    before the sandbox installs any of it, and so that a state named for a
    capability this Handle does not declare is rejected before it travels.
    """

    handle_class = handle_classes.resolve(binding.handle_type)
    require_declared_states(
        handle_class,
        states,
        location=f"handle_recovery._validated_fields[{binding.public_path!r}]",
    )
    handle_class.model_validate(dict(data))
    return tuple(
        (
            str(key),
            validate_json_value(
                value,
                location=(
                    "handle_recovery._validated_fields"
                    f"[{binding.public_path!r}.{key!r}]"
                ),
            ),
        )
        for key, value in sorted(data.items())
    )


def _unreconciled_recovery(
    binding: NamespaceHandleBinding,
    identity: Mapping[str, JsonValue],
    states: HandleStates,
    detail: str,
    handle_classes: HandleClassRegistry,
) -> tuple[RestoredHandleBinding, AgentDataPlaneHandleRecovery]:
    """Bind the name to its identity alone and report why nothing else is known.

    An authority nobody could reach leaves the reference unknown rather than
    gone, because the object it names may still be there. An authority that
    answers and does not hold the object is different: a session died with the
    runtime that held it and can be replaced, while anything else the owning
    authority no longer has is simply gone.
    """

    return (
        RestoredHandleBinding(
            public_path=binding.public_path,
            handle_type=binding.handle_type,
            data=_validated_fields(binding, identity, states, handle_classes),
            states=states,
            path=binding.path,
        ),
        _entry(binding, AgentHandleRecoveryOutcome.UNRECONCILED, detail),
    )


def _unheld_resource_states(
    handle_type: str,
    identity: Mapping[str, JsonValue],
    authority: HeldObjectAuthority,
    context_id: ContextId,
    handle_classes: HandleClassRegistry,
) -> HandleStates:
    """Say what a driver that no longer holds an object leaves behind."""

    handle_class = handle_classes.resolve(handle_type)
    recorded = authority.recorded_end(identity, context_id=context_id)
    if HandleCapability.SESSION in handle_capabilities(handle_class):
        return HandleStates(
            session=recorded if recorded is not None else SessionState.CRASHED
        )
    return HandleStates(reference=ReferenceState.GONE)


def _resource_recovery(
    binding: NamespaceHandleBinding,
    identity: Mapping[str, JsonValue],
    authority: HeldObjectAuthority | None,
    chain: ContributionOwnerChain,
    context_id: ContextId,
    handle_classes: HandleClassRegistry,
) -> tuple[RestoredHandleBinding, AgentDataPlaneHandleRecovery]:
    if authority is None:
        return _unreconciled_recovery(
            binding,
            identity,
            HandleStates(reference=ReferenceState.UNKNOWN),
            f"the {binding.handle_type} could not be checked after recovery; "
            "the object may still exist",
            handle_classes,
        )
    if not authority.holds(identity, context_id=context_id):
        return _unreconciled_recovery(
            binding,
            identity,
            _unheld_resource_states(
                binding.handle_type, identity, authority, context_id, handle_classes
            ),
            f"this {binding.handle_type} is no longer available",
            handle_classes,
        )
    return (
        RestoredHandleBinding(
            public_path=binding.public_path,
            handle_type=binding.handle_type,
            data=_validated_fields(binding, identity, HandleStates(), handle_classes),
            states=HandleStates(),
            path=binding.path,
        ),
        _entry(
            binding,
            AgentHandleRecoveryOutcome.RECONCILED,
            f"the host driver confirmed this {binding.handle_type}'s external "
            "runtime object is still held by this Context",
        ),
    )


async def _durable_control_recovery(
    binding: NamespaceHandleBinding,
    identity: Mapping[str, JsonValue],
    authority: DurableControlAuthority | None,
    handle_classes: HandleClassRegistry,
) -> tuple[RestoredHandleBinding, AgentDataPlaneHandleRecovery]:
    if authority is None:
        return _unreconciled_recovery(
            binding,
            identity,
            HandleStates(reference=ReferenceState.UNKNOWN),
            f"this {binding.handle_type} could not be checked after recovery",
            handle_classes,
        )
    observation = await authority.observe(identity)
    if observation is None:
        return _unreconciled_recovery(
            binding,
            identity,
            HandleStates(reference=ReferenceState.GONE),
            f"this {binding.handle_type} is no longer available",
            handle_classes,
        )
    return (
        RestoredHandleBinding(
            public_path=binding.public_path,
            handle_type=binding.handle_type,
            data=_validated_fields(
                binding, observation.data, observation.states, handle_classes
            ),
            states=observation.states,
            path=binding.path,
        ),
        _entry(
            binding,
            AgentHandleRecoveryOutcome.RECONCILED,
            "restored from recorded state",
        ),
    )


async def plan_handle_recovery(
    bindings: tuple[NamespaceHandleBinding, ...],
    *,
    handle_classes: HandleClassRegistry,
    authorities: Mapping[str, DurableControlAuthority],
    resource_authority_index: ResourceAuthorityIndex,
    context_id: ContextId,
    chain: ContributionOwnerChain,
) -> HandleRecoveryPlan:
    """Resolve each binding independently and report every recovery outcome."""

    if not bindings:
        return HandleRecoveryPlan()
    restored: list[RestoredHandleBinding] = []
    report: list[AgentDataPlaneHandleRecovery] = []
    for binding in bindings:
        if not handle_classes.is_declared(binding.handle_type):
            report.append(
                _entry(
                    binding,
                    AgentHandleRecoveryOutcome.DROPPED,
                    f"the {binding.handle_type} type is no longer available, so its "
                    "name was not restored",
                )
            )
            continue
        identity = {str(key): value for key, value in binding.identity}
        try:
            spec = handle_spec_for_class(handle_classes.resolve(binding.handle_type))
            if spec.lifecycle_kind is HandleLifecycleKind.LOGICAL_VIEW:
                if handle_classes.is_attribute_target(binding.handle_type):
                    states = HandleStates()
                    restored.append(
                        RestoredHandleBinding(
                            public_path=binding.public_path,
                            handle_type=binding.handle_type,
                            data=_validated_fields(
                                binding, identity, states, handle_classes
                            ),
                            states=states,
                            path=binding.path,
                        )
                    )
                    report.append(
                        _entry(
                            binding,
                            AgentHandleRecoveryOutcome.RECONCILED,
                            "pure attribute view rebuilt from immutable identity; no external effect was replayed",
                        )
                    )
                    continue
                report.append(
                    _entry(
                        binding,
                        AgentHandleRecoveryOutcome.DROPPED,
                        f"{binding.handle_type} is a view that was not restored. "
                        "For a message, read the original from the Mailbox or channel "
                        "history; do not send it again. For another view, read the "
                        "existing object again without repeating its external effect.",
                    )
                )
                continue
            if spec.lifecycle_kind is HandleLifecycleKind.RESOURCE:
                handle, entry = _resource_recovery(
                    binding,
                    identity,
                    resource_authority_index.resolve_held_object_authority(
                        binding.handle_type,
                        chain=chain,
                    ),
                    chain,
                    context_id,
                    handle_classes,
                )
                restored.append(handle)
                report.append(entry)
                continue
            handle, entry = await _durable_control_recovery(
                binding,
                identity,
                authorities.get(binding.handle_type),
                handle_classes,
            )
            restored.append(handle)
            report.append(entry)
        except (TypeError, ValueError):
            report.append(
                _entry(
                    binding,
                    AgentHandleRecoveryOutcome.DROPPED,
                    f"this {binding.handle_type} could not be restored",
                )
            )
    return HandleRecoveryPlan(handles=tuple(restored), report=tuple(report))


__all__ = [
    "BROWSER_WAIT_HANDLE_TYPE",
    "CODE_HANDLE_TYPE",
    "EMAIL_CONNECT_HANDLE_TYPE",
    "EVENT_SUBSCRIPTION_HANDLE_TYPE",
    "IM_ACTIVATION_HANDLE_TYPE",
    "IM_SETUP_HANDLE_TYPE",
    "WEB_REQUEST_HANDLE_TYPE",
    "WEB_SEARCH_HANDLE_TYPE",
    "WORK_ITEM_HANDLE_TYPE",
    "ContextStateReader",
    "DurableControlAuthority",
    "DurableControlObservation",
    "EventSubscriptionAuthority",
    "HandleRecoveryPlan",
    "InteractionRequestAuthority",
    "OperationAuthority",
    "ResourceAuthorityIndex",
    "WorkItemAuthority",
    "context_state_durable_control_authorities",
    "plan_handle_recovery",
]
