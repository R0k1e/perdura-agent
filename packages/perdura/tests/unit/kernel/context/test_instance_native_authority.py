"""The Instance admits Context provisioning through one closed command catalog."""

import pytest
from perdura.kernel.instance.context_provisioning_definitions import (
    PROVISION_CONTEXT,
    ProvisionContext,
)
from perdura.kernel.instance.definition_core import core_command_definitions
from perdura.kernel.messaging.command_registry import (
    CommandDefinitionNotFoundError,
    CommandDefinitionRegistry,
)
from perdura.primitive.identities import CommandName


@pytest.mark.parametrize(
    "retired_command",
    [
        "instance.provision_job",
        "instance.activate_job",
        "instance.reorder_job",
        "job.archive",
        "job.archive.finalize",
        "job.archive.abort",
        "job.restore",
        "job.restore.finalize",
        "job.restore.abort",
        "job.delete",
        "job.delete.finalize",
        "job.delete.abort",
        "instance.advance_glance_cursor",
    ],
)
def test_native_instance_admits_context_creation_and_refuses_retired_job_commands(
    retired_command,
):
    registry = CommandDefinitionRegistry()
    for definition in core_command_definitions():
        registry.register(definition)
    registry.close()
    assert registry.resolve(PROVISION_CONTEXT).input_model is ProvisionContext
    with pytest.raises(CommandDefinitionNotFoundError):
        registry.resolve(CommandName(retired_command))
