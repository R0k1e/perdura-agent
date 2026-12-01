"""Canonical named secret bindings without their rotating values or revisions."""

from perdura.abi.plugin.ownership import IMProfileOwner
from perdura.abi.plugin.permission import (
    PermissionLevel,
    PermissionRequirement,
    SecretBindingPermissionObject,
)
from perdura.abi.plugin.security import (
    SecretBindingMetadata,
    SecretBindingMetadataReader,
    referenced_secret_names,
)
from perdura.primitive.identities import ContextId, InstanceId
from perdura.primitive.secret_identity import canonical_secret_name


def secret_binding_object(
    instance_id: InstanceId, binding: SecretBindingMetadata
) -> SecretBindingPermissionObject:
    """Consume the actual binding lifetime, independent of its rotating value."""
    return SecretBindingPermissionObject(
        instance_id=instance_id,
        owner=binding.owner,
        name=binding.name,
        binding_identity=binding.binding_identity,
    )


def secret_reference_requirements(
    value: object, *, instance_id: InstanceId, resolver: SecretBindingMetadataReader
) -> tuple[PermissionRequirement, ...]:
    """Prepare Host-use requirements without resolving any credential value."""
    return tuple(
        PermissionRequirement(
            object=secret_binding_object(instance_id, resolver.binding_metadata(name)),
            level=PermissionLevel.READ,
        )
        for name in dict.fromkeys(
            canonical_secret_name(name) for name in referenced_secret_names(value)
        )
    )


def owned_secret_requirements(
    requirements: tuple[PermissionRequirement, ...], *, context_id: ContextId
) -> tuple[PermissionRequirement, ...]:
    """The secret reads a Context owns by default; an explicit none still wins."""
    owner = IMProfileOwner.context(context_id)
    return tuple(
        requirement
        for requirement in requirements
        if isinstance(requirement.object, SecretBindingPermissionObject)
        and requirement.object.owner == owner
    )
