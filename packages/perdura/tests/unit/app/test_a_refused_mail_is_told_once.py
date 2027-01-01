"""A watched mail that cannot be taken in is told to the Context that watches it."""

from __future__ import annotations

from pathlib import Path
from types import SimpleNamespace

import pytest
from helpers.conversation_rows import agent_endpoint, channel_rows, endpoint_row
from helpers.email_delivery import email_delivery_account, email_delivery_credentials
from helpers.stored_ingress import StoredIngress, open_ingress
from perdura.abi.plugin.email import (
    EmailAddress,
    EmailBinding,
    EmailBindingId,
    EmailConnection,
    EmailEvent,
    EmailExecutionOwner,
    email_connection_identity,
)
from perdura.abi.plugin.endpoint import dashboard_endpoint_id
from perdura.abi.plugin.gateway import GatewayProfile, gateway_profile_id
from perdura.abi.plugin.ownership import IMProfileOwner
from perdura.app.context_actor_access import ContextCommandRefused
from perdura.app.email_ingress_use_cases import EmailInboundService
from perdura.kernel.communication.context_opening import operator_channel_id
from perdura.kernel.communication.message_commands import POST_MESSAGE
from perdura.kernel.context.events.source_failure import (
    RecordSourceFailure,
    SourceHandling,
)
from perdura.kernel.messaging.command import Command
from perdura.primitive.identities import ContextId, OperationId, RunId

_CONTEXT = ContextId("context-1")
_OWNER = IMProfileOwner.instance()
_EXECUTION = EmailExecutionOwner(context_id=_CONTEXT, run_id=RunId("run"))
_PLACE = {"imap_uid": "7", "uidvalidity": "1", "folder": "INBOX"}


class _RefusesPosts(StoredIngress):
    """A Context that takes every Command except a new Message."""

    async def submit(self, context_id: ContextId, command: Command, **kept: object):
        if command.name == POST_MESSAGE:
            raise ContextCommandRefused("the mail names a reply that is no message")
        return await super().submit(context_id, command, **kept)


@pytest.mark.anyio
@pytest.mark.parametrize(
    ("event", "item", "reason"),
    [
        (
            EmailEvent(
                **_PLACE,
                sender=None,
                subject="Undelivered",
                raw_headers={"From": "MAILER-DAEMON"},
                refusal="its header names an address that is no mailbox",
            ),
            "imap_uid 7 in INBOX, from MAILER-DAEMON, subject 'Undelivered'",
            "its header names an address that is no mailbox",
        ),
        (
            EmailEvent(
                **_PLACE, sender=None, subject="(no subject)", refusal="unreadable"
            ),
            "imap_uid 7 in INBOX, from a sender that cannot be read, "
            "subject '(no subject)'",
            "unreadable",
        ),
        (
            EmailEvent(
                **_PLACE,
                subject="Offer",
                sender=EmailAddress(address="person@example.test"),
            ),
            "imap_uid 7 in INBOX, from person@example.test, subject 'Offer'",
            "the mail names a reply that is no message",
        ),
    ],
)
async def test_a_refused_mail_is_told_once(
    tmp_path: Path, event: EmailEvent, item: str, reason: str
) -> None:
    agent = agent_endpoint(_CONTEXT)
    runtime = await open_ingress(
        tmp_path,
        GatewayProfile(
            profile_id=gateway_profile_id(_OWNER, "email", "main"),
            owner=_OWNER,
            platform="email",
            connection_name="main",
        ),
        {
            _CONTEXT: (
                endpoint_row(agent),
                *channel_rows(
                    operator_channel_id(_CONTEXT),
                    agent.endpoint_id,
                    dashboard_endpoint_id(_CONTEXT),
                ),
            )
        },
        runtime=_RefusesPosts,
    )
    connection = EmailConnection(
        connection_id=email_connection_identity(
            _OWNER, "main", _EXECUTION, acquisition_id=OperationId("acquire")
        ),
        execution=_EXECUTION,
        owner=_OWNER,
        name="main",
        email_address="agent@example.test",
        credential_selection=email_delivery_credentials(
            email_delivery_account("agent@example.test", owner=_OWNER)
        ),
        acquisition_id=OperationId("acquire"),
    )
    binding = EmailBinding(
        binding_id=EmailBindingId("binding"),
        connection_id=connection.connection_id,
        channel="mail",
        folder="INBOX",
        owner_context_id=_CONTEXT,
    )
    runtime.state = SimpleNamespace(
        gateways=SimpleNamespace(
            email_connections=(connection,), email_bindings=(binding,)
        )
    )

    # Twice, as when the Host starts again and the mail is still unseen.
    for _read in range(2):
        assert await EmailInboundService(runtime).deliver(
            connection_id=str(connection.connection_id),
            connection_name="main",
            event=event,
        )

    told = [
        (command.command_id, command.data)
        for _context_id, command in runtime.submitted
        if isinstance(command.data, RecordSourceFailure)
    ]
    assert len(told) == 2
    assert len({command_id for command_id, _fact in told}) == 1
    _command_id, fact = told[0]
    assert fact.handling is SourceHandling.ITEM_REFUSED
    assert fact.item == item
    assert fact.reason == f"It was not taken in and stays in the mailbox: {reason}"
    await runtime.aclose()
