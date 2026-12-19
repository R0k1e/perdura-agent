"""MESSAGE-AUTHORITY-002/004: the
descriptor-to-authority resolver is total over the closed
`EndpointDescriptor` union, and `channel_use_cases.endpoint_identity`
derives `is_user` from that same resolver rather than a second decision.
"""

from __future__ import annotations

import string

from helpers.context_execution import responsible_descriptor
from hypothesis import given
from hypothesis import strategies as st
from perdura.abi.notice.message import MessageAuthority
from perdura.abi.plugin.endpoint import (
    EndpointKind,
    ImportedSpeakerRole,
    context_endpoint_id,
    email_endpoint_id,
)
from perdura.abi.tool.availability import AgentRole
from perdura.app.channel_use_cases import endpoint_identity
from perdura.kernel.communication.models import (
    CommunicationEndpoint,
    EmailEndpointDescriptor,
    EndpointDescriptor,
    ImEndpointDescriptor,
    ImportedEndpointDescriptor,
    resolve_endpoint_authority,
)
from perdura.kernel.communication.reducer import CommunicationState, EndpointProjection
from perdura.kernel.context.models import ContextRecord
from perdura.kernel.context.state import ContextState
from perdura.primitive.identities import ContextId, EndpointId, OccurredAt

_SEGMENT = st.text(
    alphabet=string.ascii_lowercase + string.digits, min_size=1, max_size=8
)


@given(context_id=_SEGMENT)
def test_context_descriptor_resolves_agent_and_is_user_agrees(context_id: str) -> None:
    descriptor = responsible_descriptor(ContextId(context_id))

    assert resolve_endpoint_authority(descriptor) is MessageAuthority.AGENT
    _assert_endpoint_identity_agrees(
        endpoint_id=context_endpoint_id(context_id), descriptor=descriptor
    )


@given(platform=_SEGMENT, connection=_SEGMENT, name=_SEGMENT)
def test_im_descriptor_resolves_user_and_is_user_agrees(
    platform: str, connection: str, name: str
) -> None:
    descriptor = ImEndpointDescriptor(
        kind=EndpointKind.IM,
        platform=platform,
        connection=connection,
        session=None,
        name=name,
        owner_context_id=None,
        profile_id=None,
        profile_owner=None,
    )

    assert resolve_endpoint_authority(descriptor) is MessageAuthority.USER
    # session=None matches the two-segment id form (no session component),
    # per CommunicationEndpoint._validate_descriptor_matches_identity.
    _assert_endpoint_identity_agrees(
        endpoint_id=EndpointId(f"im:{platform}:{connection}"),
        descriptor=descriptor,
    )


@given(mailbox_address=_SEGMENT)
def test_email_descriptor_resolves_external(mailbox_address: str) -> None:
    descriptor = EmailEndpointDescriptor(
        kind=EndpointKind.EMAIL,
        mailbox_address=f"{mailbox_address}@example.com",
    )

    # Total over the closed union: an email descriptor never raises, and no
    # producer of AgentVisibleMessageMeta.authority for an email-sourced
    # Message can silently fall back to USER.
    assert resolve_endpoint_authority(descriptor) is MessageAuthority.EXTERNAL
    _assert_endpoint_identity_agrees(
        endpoint_id=email_endpoint_id(f"{mailbox_address}@example.com"),
        descriptor=descriptor,
    )


@given(
    source=_SEGMENT, conversation=_SEGMENT, name=_SEGMENT, is_user_speaker=st.booleans()
)
def test_imported_descriptor_resolves_by_speaker_role_and_is_user_agrees(
    source: str, conversation: str, name: str, is_user_speaker: bool
) -> None:
    role = (
        ImportedSpeakerRole.USER if is_user_speaker else ImportedSpeakerRole.ASSISTANT
    )
    descriptor = ImportedEndpointDescriptor(
        kind=EndpointKind.IMPORTED,
        source=source,
        conversation=conversation,
        role=role,
        name=name,
    )
    expected = MessageAuthority.USER if is_user_speaker else MessageAuthority.AGENT

    assert resolve_endpoint_authority(descriptor) is expected
    endpoint_id = EndpointId(f"imported:{source}:{conversation}:{role.value}")
    _assert_endpoint_identity_agrees(endpoint_id=endpoint_id, descriptor=descriptor)


def _assert_endpoint_identity_agrees(
    *,
    endpoint_id: EndpointId,
    descriptor: EndpointDescriptor,
) -> None:
    """MESSAGE-AUTHORITY-004: no second decision of `is_user` exists --
    `channel_use_cases.endpoint_identity` must equal the shared resolver."""

    endpoint = CommunicationEndpoint(endpoint_id=endpoint_id, descriptor=descriptor)
    projection = EndpointProjection(endpoint=endpoint, registered_at=OccurredAt(0.0))

    owner = ContextId("authority-property")
    state = ContextState(
        record=ContextRecord(
            context_id=owner,
            parent_context_id=None,
            layer=AgentRole.PERSONAL,
            title="Authority property",
            instructions="",
        ),
        communication=CommunicationState(endpoints=(projection,)),
    )
    identity = endpoint_identity(state, endpoint_id)

    assert identity.is_user == (
        resolve_endpoint_authority(descriptor) is MessageAuthority.USER
    )
