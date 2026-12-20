"""Invocation admission for one Context writer."""

from __future__ import annotations

from perdura.abi.execution.context import ExecutionSettings
from perdura.abi.plugin.ownership import OwnerScopeKind
from perdura.kernel.communication.models import ContextEndpointDescriptor
from perdura.kernel.context.code_run_definitions import continued_inference
from perdura.kernel.context.models import (
    INITIAL_PERMISSION_GOAL_EPOCH,
    retain_definition_pins,
)
from perdura.kernel.context.open_lineage import require_open_lineage
from perdura.kernel.context.resolution import (
    ContextLineage,
    ResolvedContext,
    resolve_context,
)
from perdura.kernel.context.state import ContextState
from perdura.kernel.instance.settings_models import ResolvedSettings
from perdura.kernel.run.models import SETTLED_RUN_PHASES, RunInvocation, RunRecord
from perdura.primitive.identities import MessageId, RunId


def run_carrying_flags(
    state: ContextState,
    *,
    recovery_of: RunId | None,
    wake_message_id: MessageId | None,
) -> RunId | None:
    """The earlier Run whose flags a new one goes on under, if any."""

    if (
        recovery_of is None
        and wake_message_id is not None
        and (full := continued_inference(state, wake_message_id)) is not None
    ):
        return full.inference_origin.run_id
    return recovery_of


def resolve_run_configuration(
    state: ContextState,
    lineage: ContextLineage,
    *,
    defaults: ExecutionSettings | ResolvedSettings,
    recovery_of: RunId | None = None,
    wake_message_id: MessageId | None = None,
) -> ResolvedContext:
    """Consume operator creation flags for one Run, never as workspace settings.

    The initial declaration is already retained by provisioning. Recovery may
    carry flags from the exact failed Run, and a Run that goes on with the work
    of a full inference carries those of that inference's Run. A different goal
    or independent execution resolves only the Instance controls.
    """
    carried_from = run_carrying_flags(
        state, recovery_of=recovery_of, wake_message_id=wake_message_id
    )
    flags = ExecutionSettings()
    if (
        not state.runs
        and state.record.permission_goal_epoch == INITIAL_PERMISSION_GOAL_EPOCH
        and state.record.creation_requires_activation
        and state.record.creation_message_id is not None
    ):
        flags = state.record.declarations.settings
    elif carried_from is not None:
        previous = state.run(carried_from)
        if previous.permission_goal_epoch == state.record.permission_goal_epoch:
            flags = ExecutionSettings(
                **{
                    name: getattr(previous.configuration.settings, name)
                    for name in ("sandbox", "approval")
                    if previous.configuration.setting_origin_for(name).scope
                    is OwnerScopeKind.CONTEXT
                }
            )
    return resolve_context(
        lineage,
        defaults=defaults,
        run_sandbox=flags.sandbox,
        run_approval=flags.approval,
    )


def admit_run(
    state: ContextState,
    invocation: RunInvocation,
    lineage: ContextLineage,
    *,
    configuration: ResolvedContext,
    responsible: ContextEndpointDescriptor,
    system_recovery_ceiling: int,
) -> ContextState:
    """Admit once by source Operation identity while freezing the policy lineage."""

    existing = state.run_for_operation(invocation.operation_id)
    if existing is not None:
        if existing.invocation != invocation:
            raise ValueError(
                "Run operation identity was reused with another invocation"
            )
        return state
    if invocation.context_id != state.record.context_id:
        raise ValueError("Run targets another Context")
    if state.record.paused:
        raise ValueError("A paused Context queues input until resume")
    if lineage.nodes[-1] != state.record:
        raise ValueError("Run admission lineage is stale for its owning Context")
    require_open_lineage(lineage.nodes)
    responsible_endpoint_id = state.record.responsible_endpoint_id
    if responsible_endpoint_id is None:
        raise ValueError("Run admission requires an actual responsible endpoint")
    descriptor = state.communication.endpoint(
        responsible_endpoint_id
    ).endpoint.descriptor
    if (
        not isinstance(descriptor, ContextEndpointDescriptor)
        or descriptor.context_id != state.record.context_id
    ):
        raise ValueError("Run responsible endpoint belongs to another Context")
    if descriptor != responsible:
        raise ValueError("Run admission responsible endpoint changed")
    defaults = ResolvedSettings(
        values=configuration.settings,
        origin={item.name: item.scope for item in configuration.setting_origins},
        plugin_configurations=configuration.instance_configurations,
    )
    if (
        configuration.lineage != lineage.revisions
        or configuration
        != resolve_run_configuration(
            state,
            lineage,
            defaults=defaults,
            recovery_of=invocation.recovery_of,
            wake_message_id=invocation.wake_message_id,
        )
    ):
        raise ValueError(
            "Run admission configuration does not resolve its actual lineage"
        )
    recovery_restarts = 0
    if invocation.recovery_of is not None:
        previous = state.run(invocation.recovery_of)
        if (
            not state.runs
            or previous != state.runs[-1]
            or previous.phase not in SETTLED_RUN_PHASES
        ):
            raise ValueError("Execution recovery requires the latest settled execution")
        recovery_restarts = previous.system_recovery_restarts + 1
    admitted = RunRecord(
        permission_goal_epoch=state.record.permission_goal_epoch,
        system_recovery_restarts=recovery_restarts,
        system_recovery_ceiling=system_recovery_ceiling,
        responsible_endpoint_id=responsible_endpoint_id,
        invocation=invocation,
        configuration=configuration,
        driver=descriptor.driver,
    )
    return state.with_admitted_run(
        admitted,
        definition_pins=retain_definition_pins(
            state.definition_pins,
            (
                item.binding
                for item in admitted.configuration.plugins
                if item.binding is not None
            ),
        ),
    )
