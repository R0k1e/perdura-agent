"""The Instance admits Context provisioning through one closed command catalog."""

import pytest
from perdura.kernel.instance.context_provisioning_commands import (
    PROVISION_CONTEXT,
    ProvisionContext,
)
from perdura.kernel.instance.definitions import INSTANCE_COMMANDS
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
    assert INSTANCE_COMMANDS[PROVISION_CONTEXT].data is ProvisionContext
    assert CommandName(retired_command) not in INSTANCE_COMMANDS
