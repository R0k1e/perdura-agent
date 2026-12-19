"""The Instance admits one bounded first-discovery source until explicit release."""

import pytest
from helpers.context_execution import responsible_descriptor
from helpers.instance_state import build_empty_instance_state
from perdura.abi.context import ContextRevision
from perdura.abi.plugin.gateway import GatewayProfile, gateway_profile_id
from perdura.abi.plugin.ownership import IMProfileOwner, OwnerScopeKind
from perdura.abi.plugin.permission import MessagingAccountPermissionObject
from perdura.abi.plugin.resource import MediaType, ResourceDigest
from perdura.abi.tool.availability import AgentRole
from perdura.kernel.actor.state import InstanceState
from perdura.kernel.communication.message_commands import POST_MESSAGE
from perdura.kernel.context.models import ContextDeclarations
from perdura.kernel.instance.context_provisioning import (
    ContextDirectory,
    ContextProvisioningIntent,
    acknowledge_context_ready,
    admit_context_intent,
)
from perdura.kernel.instance.gateways import (
    InstanceGatewayState,
    RemoveGatewayProfile,
    decide_remove_gateway_profile,
    reduce_gateway_message,
)
from perdura.kernel.instance.im_discovery import (
    ConsumeIMDiscovery,
    DiscardIMDiscovery,
    ReserveIMDiscovery,
    RetainIMDiscovery,
    decide_consume_im_discovery,
    decide_discard_im_discovery,
    decide_reserve_im_discovery,
    decide_retain_im_discovery,
    reduce_im_discovery_message,
    require_im_discovery,
)
from perdura.kernel.instance.im_discovery_models import (
    IMDiscoveryHeader,
    IMDiscoveryRefusalKind,
    IMDiscoveryRefused,
    im_discovery_source_key,
)
from perdura.kernel.messaging.idempotency import (
    derive_ingress_command_id,
    derive_message_id,
)
from perdura.kernel.messaging.message_log import AppendReceipt
from perdura.kernel.resource.errors import ResourceNotRegistered
from perdura.kernel.resource.models import (
    ByteCount,
    ResourceRecord,
    ResourceScope,
    ResourceState,
    canonical_resource_locator,
)
from perdura.primitive.identities import (
    ContextId,
    LogPosition,
    MessageId,
    OccurredAt,
    OperationId,
    ResourceId,
)


def _header(
    index: int = 0,
    *,
    owner: IMProfileOwner | None = None,
    name: str = "main",
    principal: str = "bot-before-login",
    provider_key: str | None = None,
    sender_id: str = "person",
    reserved_bytes: int = 30,
    attachment_digests: tuple[ResourceDigest, ...] = (ResourceDigest("b" * 64),),
) -> IMDiscoveryHeader:
    account = MessagingAccountPermissionObject(
        instance_id="local",
        owner=owner or IMProfileOwner.instance(),
        platform="telegram",
        profile_name=name,
        account_identity=principal,
        service_identity="https://im.example.test",
    )
    profile_id = gateway_profile_id(
        account.owner, account.platform, account.profile_name
    )
    key = provider_key or f"provider-{index}"
    chat_id = f"chat-{index}"
    return IMDiscoveryHeader(
        source_key=im_discovery_source_key(
            account=account,
            profile_id=profile_id,
            chat_id=chat_id,
            sender_id=sender_id,
            provider_key=key,
        ),
        account=account,
        profile_id=profile_id,
        chat_id=chat_id,
        sender_id=sender_id,
        provider_key=key,
        occurred_at=OccurredAt(1),
        reserved_bytes=reserved_bytes,
        packet_digest=ResourceDigest("a" * 64),
        attachment_digests=attachment_digests,
    )


def _state(*headers: IMDiscoveryHeader) -> InstanceState:
    profiles = {
        header.profile_id: GatewayProfile(
            profile_id=header.profile_id,
            owner=header.account.owner,
            platform=header.account.platform,
            connection_name=header.account.profile_name,
        )
        for header in headers
    }
    directory = ContextDirectory()
    context_owners = tuple(
        dict.fromkeys(
            header.account.owner.owner_id
            for header in headers
            if header.account.owner.scope is OwnerScopeKind.CONTEXT
        )
    )
    for owner in context_owners:
        context_id = ContextId(owner)
        intent = ContextProvisioningIntent(
            context_id=context_id,
            parent_context_id=None,
            layer=AgentRole.PERSONAL,
            operation_id=OperationId(f"create:{owner}"),
            instructions="Own the configured IM profile",
            initial_responsible=responsible_descriptor(context_id),
            initial_declarations=ContextDeclarations(),
            parent_endpoint=None,
        )
        message_id = MessageId(f"intent:{owner}")
        directory = admit_context_intent(directory, intent, message_id)
        directory = acknowledge_context_ready(
            directory, context_id, message_id, MessageId(f"ready:{owner}")
        )
    # Context configurations remain in the Context owner, not a duplicate
    # Instance profile catalog. The trusted admission records their revision.
    instance_profiles = tuple(
        profile
        for profile in profiles.values()
        if profile.owner.scope is OwnerScopeKind.INSTANCE
    )
    return build_empty_instance_state().model_copy(
        update={
            "gateways": InstanceGatewayState(profiles=instance_profiles),
            "contexts": directory,
        }
    )


def _reserve(state: InstanceState, header: IMDiscoveryHeader) -> InstanceState:
    message = decide_reserve_im_discovery(
        ReserveIMDiscovery(
            header=header,
            context_profile_revision=ContextRevision(
                context_id=ContextId(header.account.owner.owner_id), revision=0
            )
            if header.account.owner.scope is OwnerScopeKind.CONTEXT
            else None,
            message_id=MessageId(f"reserve:{header.source_key}"),
            occurred_at=OccurredAt(2),
        ),
        state,
    )
    return state.model_copy(
        update={"gateways": reduce_im_discovery_message(state.gateways, message)}
    )


def _resources(state: InstanceState) -> InstanceState:
    records = tuple(
        ResourceRecord(
            resource_id=ResourceId(name),
            digest=ResourceDigest(digest * 64),
            size=ByteCount(size),
            media_type=MediaType("application/octet-stream"),
            locator=canonical_resource_locator(ResourceDigest(digest * 64)),
        )
        for name, digest, size in (("packet", "a", 10), ("attachment", "b", 20))
    )
    return state.model_copy(
        update={
            "resources": ResourceState(scope=ResourceScope.INSTANCE, records=records)
        }
    )


def _retain(state: InstanceState, header: IMDiscoveryHeader) -> InstanceState:
    message = decide_retain_im_discovery(
        RetainIMDiscovery(
            source_key=header.source_key,
            packet_resource_id=ResourceId("packet"),
            attachment_resource_ids=(ResourceId("attachment"),),
            message_id=MessageId("retained"),
            occurred_at=OccurredAt(3),
        ),
        state,
    )
    return state.model_copy(
        update={"gateways": reduce_im_discovery_message(state.gateways, message)}
    )


@pytest.mark.parametrize(
    "owner", [IMProfileOwner.instance(), IMProfileOwner.context(ContextId("owner"))]
)
def test_reserved_input_survives_state_roundtrip_and_publishes_only_registered_refs(
    owner,
) -> None:
    header = _header(owner=owner)
    state = _reserve(_state(header), header)
    reserved = require_im_discovery(state.gateways, header.source_key)
    assert reserved.packet_resource_id is None
    with pytest.raises(ResourceNotRegistered):
        _retain(state, header)
    resumed = InstanceState.model_validate_json(state.model_dump_json())
    assert resumed.gateways.im_discoveries == state.gateways.im_discoveries
    assert (
        _reserve(resumed, header).gateways.im_discoveries
        == state.gateways.im_discoveries
    )
    retained = _retain(_resources(resumed), header)
    published = require_im_discovery(retained.gateways, header.source_key)
    assert published.packet_resource_id == ResourceId("packet")
    assert published.attachment_resource_ids == (ResourceId("attachment"),)
    assert (
        _reserve(retained, header).gateways.im_discoveries
        == retained.gateways.im_discoveries
    )


def test_same_source_cannot_change_its_packet_after_reservation() -> None:
    header = _header()
    state = _reserve(_state(header), header)
    changed = IMDiscoveryHeader.model_validate(
        {**header.model_dump(), "packet_digest": "c" * 64}
    )
    with pytest.raises(IMDiscoveryRefused) as error:
        _reserve(state, changed)
    assert error.value.kind is IMDiscoveryRefusalKind.SOURCE_CHANGED
    assert require_im_discovery(state.gateways, header.source_key).header == header


@pytest.mark.parametrize(
    "proof", [None, ContextRevision(context_id=ContextId("wrong-owner"), revision=0)]
)
def test_context_profile_reservation_refuses_missing_or_foreign_revision(proof) -> None:
    header = _header(owner=IMProfileOwner.context(ContextId("owner")))
    state = _state(header)
    command = ReserveIMDiscovery(
        header=header,
        context_profile_revision=proof,
        message_id=MessageId("reserve-wrong-origin"),
        occurred_at=OccurredAt(2),
    )
    with pytest.raises(IMDiscoveryRefused) as error:
        decide_reserve_im_discovery(command, state)
    assert error.value.kind is IMDiscoveryRefusalKind.PROFILE_UNAVAILABLE
    assert state.gateways.im_discoveries == ()


def test_context_profile_reservation_refuses_an_owner_without_a_ready_directory_entry() -> (
    None
):
    header = _header(owner=IMProfileOwner.context(ContextId("owner")))
    state = _state(header).model_copy(update={"contexts": ContextDirectory()})
    with pytest.raises(IMDiscoveryRefused) as error:
        _reserve(state, header)
    assert error.value.kind is IMDiscoveryRefusalKind.PROFILE_UNAVAILABLE
    assert state.gateways.im_discoveries == ()


@pytest.mark.parametrize(
    "sender_id,provider_key",
    [("person", "later-event"), ("other-person", "provider-0")],
)
def test_another_event_cannot_replace_the_first_input_in_the_same_slot(
    sender_id, provider_key
) -> None:
    header = _header()
    state = _reserve(_state(header), header)
    later = _header(sender_id=sender_id, provider_key=provider_key)
    with pytest.raises(IMDiscoveryRefused) as error:
        _reserve(state, later)
    assert error.value.kind is IMDiscoveryRefusalKind.SLOT_OCCUPIED
    assert len(state.gateways.im_discoveries) == 1
    assert require_im_discovery(state.gateways, header.source_key).header == header


def test_another_authenticated_account_uses_its_own_slot_without_replacing_the_old_one() -> (
    None
):
    first = _header()
    after_login = _header(principal="bot-after-login")
    assert first.source_key != after_login.source_key
    state = _reserve(_reserve(_state(first), first), after_login)
    assert tuple(row.header.account for row in state.gateways.im_discoveries) == (
        first.account,
        after_login.account,
    )


@pytest.mark.parametrize(
    "kind",
    [
        IMDiscoveryRefusalKind.PROFILE_CAPACITY,
        IMDiscoveryRefusalKind.INSTANCE_CAPACITY,
        IMDiscoveryRefusalKind.BYTE_CAPACITY,
    ],
)
def test_capacity_exhaustion_refuses_new_input_without_eviction(kind) -> None:
    if kind is IMDiscoveryRefusalKind.PROFILE_CAPACITY:
        headers = tuple(
            _header(index, reserved_bytes=1, attachment_digests=())
            for index in range(64)
        )
        next_header = _header(64, reserved_bytes=1, attachment_digests=())
    elif kind is IMDiscoveryRefusalKind.INSTANCE_CAPACITY:
        headers = tuple(
            _header(
                index,
                name=f"profile-{index // 64}",
                reserved_bytes=1,
                attachment_digests=(),
            )
            for index in range(256)
        )
        next_header = _header(
            256, name="new-profile", reserved_bytes=1, attachment_digests=()
        )
    else:
        headers = (_header(reserved_bytes=64 * 1024 * 1024, attachment_digests=()),)
        next_header = _header(1, reserved_bytes=1, attachment_digests=())
    state = _state(*headers, next_header)
    for header in headers:
        state = _reserve(state, header)
    before = state.gateways.im_discoveries
    with pytest.raises(IMDiscoveryRefused) as error:
        _reserve(state, next_header)
    assert error.value.kind is kind
    assert state.gateways.im_discoveries == before


@pytest.mark.parametrize("change", ["digest", "size", "attachment_order"])
def test_publication_cannot_escape_its_reserved_content_or_budget(change) -> None:
    header = _header()
    state = _resources(_reserve(_state(header), header))
    if change == "digest":
        wrong = state.resources.records[0].model_copy(
            update={"digest": ResourceDigest("c" * 64)}
        )
        resources = state.resources.model_copy(
            update={"records": (wrong, *state.resources.records[1:])}
        )
        state = state.model_copy(update={"resources": resources})
    elif change == "size":
        record = require_im_discovery(state.gateways, header.source_key)
        changed = IMDiscoveryHeader.model_validate(
            {**header.model_dump(), "reserved_bytes": 31}
        )
        state = state.model_copy(
            update={
                "gateways": state.gateways.model_copy(
                    update={
                        "im_discoveries": (
                            record.model_copy(update={"header": changed}),
                        )
                    }
                )
            }
        )
    else:
        record = require_im_discovery(state.gateways, header.source_key)
        changed = IMDiscoveryHeader.model_validate(
            {**header.model_dump(), "attachment_digests": ("c" * 64,)}
        )
        state = state.model_copy(
            update={
                "gateways": state.gateways.model_copy(
                    update={
                        "im_discoveries": (
                            record.model_copy(update={"header": changed}),
                        )
                    }
                )
            }
        )
    with pytest.raises(ValueError):
        _retain(state, header)
    assert (
        require_im_discovery(state.gateways, header.source_key).packet_resource_id
        is None
    )


def test_consumption_requires_the_matching_context_ingress_receipt_and_releases_capacity() -> (
    None
):
    header = _header()
    state = _retain(_resources(_reserve(_state(header), header)), header)
    command_id = derive_ingress_command_id(header.source_key, POST_MESSAGE)
    receipt = AppendReceipt(
        first_position=LogPosition(1),
        last_position=LogPosition(1),
        message_ids=(MessageId("wrong-source"),),
    )
    command = ConsumeIMDiscovery(
        source_key=header.source_key,
        context_id=ContextId("authorized-context"),
        context_command_id=command_id,
        context_receipt=receipt,
        message_id=MessageId("consume"),
        occurred_at=OccurredAt(4),
    )
    with pytest.raises(ValueError):
        decide_consume_im_discovery(command, state)
    correct = receipt.model_copy(
        update={"message_ids": (derive_message_id(command_id, 0),)}
    )
    consumed = decide_consume_im_discovery(
        command.model_copy(update={"context_receipt": correct}), state
    )
    released = state.model_copy(
        update={"gateways": reduce_im_discovery_message(state.gateways, consumed)}
    )
    assert released.gateways.im_discoveries == ()
    assert released.resources == state.resources
    later = _header(provider_key="after-consumption")
    assert len(_reserve(released, later).gateways.im_discoveries) == 1


def test_only_the_actual_account_owner_can_discard_pending_input() -> None:
    header = _header()
    state = _reserve(_state(header), header)
    command = DiscardIMDiscovery(
        source_key=header.source_key,
        owner=IMProfileOwner.context(ContextId("unrelated")),
        message_id=MessageId("discard"),
        occurred_at=OccurredAt(4),
    )
    with pytest.raises(PermissionError):
        decide_discard_im_discovery(command, state)
    discarded = decide_discard_im_discovery(
        command.model_copy(update={"owner": header.account.owner}), state
    )
    released = reduce_im_discovery_message(state.gateways, discarded)
    assert released.im_discoveries == ()


def test_actual_profile_removal_releases_only_its_pending_references() -> None:
    first, other = _header(), _header(1, name="other")
    state = _reserve(_reserve(_state(first, other), first), other)
    removed = decide_remove_gateway_profile(
        RemoveGatewayProfile(
            profile_id=first.profile_id,
            message_id=MessageId("removed"),
            occurred_at=OccurredAt(4),
        ),
        state.gateways,
    )
    after = reduce_gateway_message(state.gateways, removed)
    assert tuple(row.header.source_key for row in after.im_discoveries) == (
        other.source_key,
    )


@pytest.mark.parametrize("consume_first", (True, False))
def test_the_other_terminal_command_reports_an_ended_source(
    consume_first: bool,
) -> None:
    header = _header()
    state = _retain(_resources(_reserve(_state(header), header)), header)
    command_id = derive_ingress_command_id(header.source_key, POST_MESSAGE)
    consume = ConsumeIMDiscovery(
        source_key=header.source_key,
        context_id=ContextId("authorized-context"),
        context_command_id=command_id,
        context_receipt=AppendReceipt(
            first_position=LogPosition(1),
            last_position=LogPosition(1),
            message_ids=(derive_message_id(command_id, 0),),
        ),
        message_id=MessageId("consume"),
        occurred_at=OccurredAt(4),
    )
    discard = DiscardIMDiscovery(
        source_key=header.source_key,
        owner=header.account.owner,
        message_id=MessageId("discard"),
        occurred_at=OccurredAt(4),
    )
    first = (
        decide_consume_im_discovery(consume, state)
        if consume_first
        else decide_discard_im_discovery(discard, state)
    )
    ended = state.model_copy(
        update={"gateways": reduce_im_discovery_message(state.gateways, first)}
    )
    with pytest.raises(IMDiscoveryRefused) as caught:
        if consume_first:
            decide_discard_im_discovery(discard, ended)
        else:
            decide_consume_im_discovery(consume, ended)
    assert caught.value.kind is IMDiscoveryRefusalKind.SOURCE_ENDED
    assert ended.resources == state.resources
