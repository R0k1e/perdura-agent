"""Create the personal Context without copying Instance defaults."""

import os
from pathlib import Path

from perdura.abi.execution.driver_spec import LlmDriverSpec
from perdura.abi.execution.filesystem_identity import FilesystemNamespace
from perdura.abi.plugin.endpoint import EndpointKind
from perdura.abi.plugin.ownership import PluginBinding
from perdura.abi.plugin.permission import (
    FilesystemObjectExtent,
    FilesystemPermissionObject,
    ObjectPermissionRule,
    PermissionConfiguration,
    PermissionLevel,
    PermissionRuleLifetime,
    PermissionRuleProvenance,
)
from perdura.abi.tool.availability import AgentRole
from perdura.infra.plugin.message_definition_package import BuiltinPluginPackageIdentity
from perdura.kernel.actor.state import LOCAL_INSTANCE_ID, InstanceState
from perdura.kernel.communication.models import ContextEndpointDescriptor
from perdura.kernel.context.display_title import PERSONAL_CONTEXT_SEEDED_TITLE
from perdura.kernel.context.models import ContextDeclarations
from perdura.kernel.instance.context_provisioning import ContextProvisioningIntent
from perdura.kernel.instance.context_provisioning_definitions import PROVISION_CONTEXT
from perdura.kernel.messaging.idempotency import (
    derive_ingress_command_id,
    derive_message_id,
)
from perdura.primitive.idempotency import IdempotencyKey
from perdura.primitive.identities import ContextId, OperationId
from perdura.primitive.setup_phase import SetupPhase

_HOST_CREDENTIAL_DIRECTORIES = (".ssh", ".gnupg", ".aws")
_HOST_CREDENTIAL_FILES = (
    ".netrc",
    ".git-credentials",
    ".docker/config.json",
    ".codex/auth.json",
    ".claude/.credentials.json",
)


def default_file_refusals(*, host_home: Path) -> tuple[FilesystemPermissionObject, ...]:
    """The ordinary File denials a new Personal Context starts with."""

    # Instance-private state has its own ungrantable storage boundary. A File
    # denial of the whole instance would also forbid the actual sealed runtime
    # a default installation constructs there; it is not an operator decision.
    home = Path(os.path.realpath(host_home))
    selectors = (
        *(
            (FilesystemObjectExtent.DIRECTORY, home / name)
            for name in _HOST_CREDENTIAL_DIRECTORIES
        ),
        *(
            (FilesystemObjectExtent.EXACT, home / name)
            for name in _HOST_CREDENTIAL_FILES
        ),
    )
    return tuple(
        FilesystemPermissionObject(
            instance_id=LOCAL_INSTANCE_ID,
            namespace=FilesystemNamespace.HOST,
            owner_context_id=None,
            path=str(path),
            extent=extent,
        )
        for extent, path in selectors
    )


def personal_context_intent(
    *,
    state: InstanceState,
    context_id: ContextId,
    operation_id: OperationId,
    builtin_packages: frozenset[BuiltinPluginPackageIdentity],
    file_refusals: tuple[FilesystemPermissionObject, ...],
) -> ContextProvisioningIntent:
    """Provision the personal Context without copying Instance defaults."""
    existing = state.contexts.personal_context_id
    if existing is not None:
        return next(
            entry.intent
            for entry in state.contexts.entries
            if entry.intent.context_id == existing
        )
    completed = state.setup.phase is SetupPhase.COMPLETE
    model_id = state.settings.default_model_id
    if completed and (
        not model_id
        or not any(item.model_id == model_id for item in state.settings.models)
    ):
        raise ValueError("Completed setup requires its configured selected model")
    command_id = derive_ingress_command_id(
        IdempotencyKey(str(operation_id)), PROVISION_CONTEXT
    )
    provisioning_message_id = derive_message_id(command_id, 0)
    bindings: list[PluginBinding] = []
    for name, version, digest in sorted(builtin_packages):
        binding = state.plugins.binding(name)
        if binding is None or (binding.version, binding.content_digest) != (
            version,
            digest,
        ):
            raise ValueError(
                "Personal Context seed requires exact reconciled builtin binding"
            )
        bindings.append(
            PluginBinding(
                name=name,
                version=version,
                content_digest=digest,
                binding_message_id=provisioning_message_id,
            )
        )
    return ContextProvisioningIntent(
        context_id=context_id,
        parent_context_id=None,
        layer=AgentRole.PERSONAL,
        operation_id=operation_id,
        title=PERSONAL_CONTEXT_SEEDED_TITLE,
        instructions=(
            "You are the user's entry point. Handle small, bounded requests yourself "
            "through delivery. Anything to keep doing after the current exchange gets its own "
            "workspace under its own owner: a reminder, a recurring brief, a watch, or a project "
            "that needs continuing state or coordinated work. Open it with "
            "workspace.open(instructions) and keep its Handle to observe progress and exchange messages."
        ),
        initial_responsible=ContextEndpointDescriptor(
            kind=EndpointKind.CONTEXT,
            context_id=context_id,
            display_name="Assistant",
            role="Personal assistant",
            driver=LlmDriverSpec(model_id=None, description=""),
        ),
        initial_declarations=ContextDeclarations(
            plugin_bindings=tuple(bindings),
            permissions=PermissionConfiguration(
                rules=tuple(
                    ObjectPermissionRule(
                        id=f"{command_id}:file-refusal:{index}",
                        object=target,
                        level=PermissionLevel.NONE,
                        lifetime=PermissionRuleLifetime.CONTINUING,
                        owner_context_id=context_id,
                        provenance=PermissionRuleProvenance.OPERATOR_EDIT,
                    )
                    for index, target in enumerate(file_refusals)
                )
            ),
        ),
        parent_endpoint=None,
    )
