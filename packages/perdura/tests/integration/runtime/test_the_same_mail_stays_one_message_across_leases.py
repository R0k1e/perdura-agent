"""The same mail stays one message however often its account is leased.

Code acquires an email account for its Context, and each acquisition is a
lease of its own. The same mail read again under a renewed lease is the
message the Context already holds, and another Context that reads it holds the
same message identity.
"""

from __future__ import annotations

from pathlib import Path

import httpx
import pytest
from helpers.context_view import view_context
from helpers.host_context_observation import wait_for_context_state
from helpers.host_state import host_server_state
from helpers.http_app import create_test_http_app, http_app_token
from helpers.queued_inference import (
    SCRIPTED_MODEL_ID,
    code_tool_turn,
    scripted_inference,
)
from perdura.abi.plugin.email import (
    EmailAddress,
    EmailEvent,
    EmailExecutionOwner,
    email_connection_identity,
)
from perdura.abi.plugin.gateway import GatewayProfile, GatewayProfileId
from perdura.abi.plugin.ownership import IMProfileOwner
from perdura.app.gateway_ingress_use_cases import (
    CommunicationIngressService,
    normalize_email_event,
)
from perdura.kernel.context.permissions import HostApprovalGrants
from perdura.primitive.identities import ChannelId as KernelChannelId
from perdura.primitive.identities import ContextId as KernelContextId
from perdura.primitive.identities import OccurredAt, OperationId
from perdura.sdk import (
    Client,
    ContextCreateRequest,
    ContextCreateSpec,
    IdempotencyKey,
)
from returns.result import Success

pytestmark = pytest.mark.contract_family("runtime.mailbox")

_WATCHING = "Watching the mailbox."
_ACCEPTED = "The email is accepted."


async def _until_noted(state, context_id: object, notes: int) -> None:
    """Wait until the Context's inferences have ended `notes` times."""

    await wait_for_context_state(
        state,
        context_id=str(context_id),
        predicate=lambda snapshot: len(snapshot.notes) >= notes,
        what=f"the mailbox Context's inference {notes} to end",
    )


@pytest.mark.anyio
async def test_the_same_mail_stays_one_message_after_its_lease_rotates(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    store_root = tmp_path / "email-lease-rotation"
    turns = (
        _WATCHING,
        code_tool_turn("Accepting the email.", '"processed"'),
        _ACCEPTED,
        _WATCHING,
        code_tool_turn("Accepting the other Context's email.", '"processed"'),
        _ACCEPTED,
    )
    async with scripted_inference(store_root, monkeypatch, turns):
        app = create_test_http_app(store_root)
        async with app.router.lifespan_context(app):
            state = host_server_state(app)
            async with Client.connect(
                "http://perdura.test",
                transport=httpx.ASGITransport(app=app),
                token=http_app_token(app),
            ) as client:
                runtime = state.services.plugin_library_runtime
                profile = GatewayProfile(
                    profile_id=GatewayProfileId("email:stable-account"),
                    owner=IMProfileOwner.instance(),
                    platform="email",
                    connection_name="work",
                )
                event = EmailEvent(
                    uidvalidity="1",
                    imap_uid="7",
                    folder="INBOX",
                    subject="One external email",
                    sender=EmailAddress(address="source@example.test"),
                )
                leases: list[str] = []

                async def watching(key: str) -> tuple[KernelContextId, KernelChannelId]:
                    created = await client.contexts.create(
                        ContextCreateRequest(
                            instructions="watch the mailbox",
                            spec=ContextCreateSpec(
                                model_id=SCRIPTED_MODEL_ID, mcp_servers=()
                            ),
                        ),
                        idempotency_key=IdempotencyKey(key),
                    )
                    assert isinstance(created, Success), created
                    started = created.unwrap()
                    await _until_noted(state, started.context_id, 1)
                    return (
                        KernelContextId(str(started.context_id)),
                        KernelChannelId(str(started.channel_id)),
                    )

                async def deliver(
                    acquisition: str,
                    context_id: KernelContextId,
                    channel_id: KernelChannelId,
                ) -> None:
                    # Code acquires the account for its Context; each
                    # acquisition is a lease of its own.
                    owner = EmailExecutionOwner(context_id=context_id, run_id=None)
                    leases.append(
                        str(
                            email_connection_identity(
                                profile.owner,
                                profile.connection_name,
                                owner,
                                acquisition_id=OperationId(acquisition),
                            )
                        )
                    )
                    await CommunicationIngressService(
                        runtime, approval_grants=HostApprovalGrants(), always_allow=None
                    ).ingest_bound(
                        normalize_email_event(
                            profile,
                            event,
                            occurred_at=OccurredAt(runtime.command_time()),
                        ),
                        context_id=context_id,
                        channel_id=channel_id,
                    )

                context_id, channel_id = await watching("mail-lease:first-context")
                await deliver("email-acquire:first", context_id, channel_id)
                await _until_noted(state, context_id, 2)
                # The same mail read again under a renewed lease.
                await deliver("email-acquire:renewed", context_id, channel_id)
                snapshot = await view_context(runtime, context_id)
                observed = [
                    message
                    for message in snapshot.messages
                    if message.content
                    == normalize_email_event(
                        profile, event, occurred_at=OccurredAt(0)
                    ).content
                ]
                assert len(observed) == 1
                assert len(set(leases)) == 2

                other_context, other_channel = await watching(
                    "mail-lease:independent-context"
                )
                await deliver("email-acquire:independent", other_context, other_channel)
                await _until_noted(state, other_context, 2)
                other_snapshot = await view_context(runtime, other_context)
                assert [
                    message.message_id
                    for message in other_snapshot.messages
                    if message.content == observed[0].content
                ] == [observed[0].message_id]
                assert other_context != context_id
