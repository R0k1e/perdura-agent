"""What an owner of Contexts works with when no package is installed."""

from pathlib import Path

from perdura.infra.persistence.context.layout import context_resources_root
from perdura.infra.resource.store import ContentAddressedResourceStore
from perdura.infra.runtime.context_supervisor import ContextActorArtifacts
from perdura.kernel.context.command_table import context_commands
from perdura.kernel.messaging.rows import RowReader
from perdura.kernel.resource.models import ResourceRecord
from perdura.primitive.identities import ContextId

from helpers.context_definitions import context_message_registry, no_effective_skills


def bare_context_artifacts(instance_root: Path) -> ContextActorArtifacts:
    """Every core Command, over the resource bytes below this root."""

    def bytes_match(context_id: ContextId, record: ResourceRecord) -> bool:
        return ContentAddressedResourceStore(
            context_resources_root(instance_root, context_id)
        ).verify(record)

    def any_packages(_rows: RowReader) -> None:
        return None

    return ContextActorArtifacts(
        commands=context_commands(
            skill_is_effective=no_effective_skills, bytes_match=bytes_match
        ),
        message_definitions=context_message_registry(),
        require_packages=any_packages,
    )
