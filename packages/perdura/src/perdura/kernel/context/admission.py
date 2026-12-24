"""Invocation admission for one Context writer."""

from __future__ import annotations

from perdura.abi.execution.context import ExecutionSettings
from perdura.abi.execution.sandbox_policy import RequestFlags
from perdura.kernel.communication.models import ContextEndpointDescriptor
from perdura.kernel.context.conversation import InferenceInvocation
from perdura.kernel.context.open_lineage import require_open_lineage
from perdura.kernel.context.request_flags import carried_flags
from perdura.kernel.context.resolution import (
    ContextLineage,
    ResolvedContext,
    resolve_context,
)
from perdura.kernel.context.state import ContextState
from perdura.kernel.core_plugins import CORE_PLUGINS
from perdura.kernel.instance.settings_models import ResolvedSettings
from perdura.kernel.run.models import RunInvocation
from perdura.primitive.identities import EndpointId, MessageId, RunId


def resolve_run_configuration(
    state: ContextState,
    lineage: ContextLineage,
    *,
    defaults: ExecutionSettings | ResolvedSettings,
    recovery_of: RunId | None = None,
    input_message_id: MessageId | None = None,
) -> ResolvedContext:
    """Resolve one Run's configuration under the flags of the request it serves.

    The flags are the Run's own, never workspace settings: `carried_flags`
    reads them from the input the Run answers or the Run it recovers.
    """
    flags = carried_flags(
        state,
        input_message_id,
        recovery_of=recovery_of,
        instance=RequestFlags(sandbox=lineage.sandbox, approval=lineage.approval),
    )
    return resolve_context(
        lineage,
        defaults=defaults,
        run_sandbox=flags.sandbox,
        run_approval=flags.approval,
    )


def validate_admission(
    state: ContextState,
    invocation: RunInvocation | InferenceInvocation,
    lineage: ContextLineage,
    *,
    configuration: ResolvedContext,
    responsible: ContextEndpointDescriptor,
) -> EndpointId:
    """Check the actual Context lineage and immutable request authority."""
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
        core_bindings=tuple(
            item.binding
            for item in configuration.plugins
            if item.name in CORE_PLUGINS and item.binding is not None
        ),
    )
    if (
        configuration.lineage != lineage.revisions
        or configuration
        != resolve_run_configuration(
            state,
            lineage,
            defaults=defaults,
            recovery_of=invocation.recovery_of,
            input_message_id=invocation.input_message_id,
        )
    ):
        raise ValueError(
            "Run admission configuration does not resolve its actual lineage"
        )
    return responsible_endpoint_id
