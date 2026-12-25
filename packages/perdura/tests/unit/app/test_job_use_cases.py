"""Current Context opening replaces the retired Job provisioning façade.

Context provisioning, exact Run start/cancel, lifecycle and metadata behavior are
covered by ``test_context_provisioning``, ``test_run_use_case``,
``test_context_lifecycle_use_cases`` and ``test_context_metadata_use_cases``.
This module keeps the migrated no-default-greeting Work contract at the current
Context opening boundary.
"""

from helpers.context_execution import responsible_descriptor
from perdura.kernel.communication.channel_records import CommunicationState
from perdura.kernel.communication.context_opening import opening_communication_facts
from perdura.kernel.context.work.messages import WORK_CREATED
from perdura.primitive.identities import ContextId, MessageId, OccurredAt


def test_context_opening_creates_no_default_greeting_work_item() -> None:
    context_id = ContextId("research")
    facts = opening_communication_facts(
        responsible=responsible_descriptor(context_id),
        parent_endpoint=None,
        opening_message_id=MessageId("context-opened"),
        occurred_at=OccurredAt(1.0),
        communication=CommunicationState(),
    )

    assert facts
    assert all(str(fact.meta.name).startswith("communication.") for fact in facts)
    assert all(fact.meta.name != WORK_CREATED for fact in facts)
