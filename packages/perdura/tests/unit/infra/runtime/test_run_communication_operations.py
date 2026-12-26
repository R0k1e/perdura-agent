"""Native Run communication keeps exact message ownership and validates inputs."""

from contextlib import asynccontextmanager
from pathlib import Path

import pytest
from helpers.actor_deadline import actor_test_deadline
from helpers.email_delivery import email_delivery_account, email_delivery_credentials
from helpers.native_im_run import NativeCallPorts, native_im_run
from helpers.prepared_communication import prepared_channel
from perdura.abi.context import ContextRevision
from perdura.abi.execution.filesystem_identity import FilesystemNamespace
from perdura.abi.execution.run_owned_operations import InteractionOperation
from perdura.abi.execution.workdir import FileAccess
from perdura.abi.plugin.channel import ChannelOperation, IMSessionBindingStatus
from perdura.abi.plugin.configuration_value_source import PluginConfigValueSource
from perdura.abi.plugin.email import (
    EmailAddress,
    EmailDeliveryRoute,
    EmailExecutionOwner,
    EmailOutboundIntent,
)
from perdura.abi.plugin.endpoint import (
    EndpointKind,
    context_endpoint_id,
    dashboard_endpoint_id,
    email_endpoint_id,
    im_session_endpoint_id,
)
from perdura.abi.plugin.gateway import IMAccountPermissionIdentity, gateway_profile_id
from perdura.abi.plugin.ownership import IMProfileOwner, OwnerScopeKind
from perdura.abi.plugin.permission import (
    MessagingAccountPermissionObject,
    MessagingCounterpartKind,
    MessagingCounterpartPermissionObject,
)
from perdura.app.plugin_host.runtime_config_binding import ProjectedRuntimeConfigService
from perdura.infra.runtime.execution.run_communication_operations import required_text
from perdura.kernel.communication.channel_commands import (
    ADD_MEMBER,
    CREATE_CHANNEL,
    REMOVE_MEMBER,
    AddChannelMember,
    CreateChannel,
    RemoveChannelMember,
)
from perdura.kernel.communication.command_support import (
    owned_message_command_id,
)
from perdura.kernel.communication.context_opening import operator_channel_id
from perdura.kernel.communication.models import (
    ChannelDefinition,
    ChannelName,
    ImEndpointDescriptor,
)
from perdura.kernel.context.filesystem import ContextFilesystemProjection
from perdura.kernel.instance.rows import LOCAL_INSTANCE_ID
from perdura.kernel.messaging.command import Command
from perdura.primitive.identities import (
    ChannelId,
    CommandId,
    ContextId,
    MessageId,
    OccurredAt,
)


def _account(context_id):
    return MessagingAccountPermissionObject(
        instance_id=LOCAL_INSTANCE_ID,
        owner=IMProfileOwner.context(context_id),
        platform="telegram",
        profile_name="account",
        account_identity="synthetic-bot",
        service_identity="https://telegram.example.test",
    )


class _FamilyStep(NativeCallPorts):
    """What the telegram provider and an interaction are handed for one call."""

    def __init__(self, executor, profile_name: str = "account") -> None:
        super().__init__(executor)
        self.profile_name = profile_name

    @property
    def im_operations(self):
        return self.run_owned_operations.conversations.im_admission

    async def resolve_runtime_config(self, plugin_name):
        if plugin_name != "telegram":
            raise LookupError("This fixture did not configure that provider")
        return _telegram_configuration(self.context_id, self.profile_name)


def _telegram_configuration(context_id, profile_name):
    return ProjectedRuntimeConfigService(
        payload={
            "profiles": [
                {
                    "name": profile_name,
                    "enabled": True,
                    "account_identity": {
                        "principal": "synthetic-bot",
                        "service": "https://telegram.example.test",
                    },
                }
            ]
        },
        secret_value_reader=lambda: {},
        value_sources=(
            PluginConfigValueSource(
                field_name="profiles",
                entry_key=profile_name,
                owner_kind=OwnerScopeKind.CONTEXT,
                context_origin=ContextRevision(context_id=context_id, revision=0),
            ),
        ),
    )


class _ProjectionPublication:
    """Exercise the real projection refusal without claiming a readable native view."""

    def __init__(self, projection):
        self.projection = projection

    async def read_held(self, caller, path):
        self.projection.resolve(Path(path), required_access=FileAccess.READ_ONLY)
        raise AssertionError("This metadata-only fixture cannot read publication bytes")


def _projection(context_id, root: Path) -> ContextFilesystemProjection:
    workdir = root / "workdir"
    workdir.mkdir(exist_ok=True)
    return ContextFilesystemProjection(
        context_id=context_id,
        run_id=None,
        workdir=workdir,
        workspace_access=FileAccess.READ_WRITE,
        shared_root=root / "shared",
        user_root=root,
        workspace_namespace=FilesystemNamespace.HOST,
        user_namespace=FilesystemNamespace.HOST,
    )


class _Family:
    """The calls that running code makes on the Channels of its Context."""

    def __init__(self, runtime, root: Path) -> None:
        self.runtime = runtime
        self.root = root
        self.context_id = runtime.context_id
        self.operator = operator_channel_id(runtime.context_id)
        self.sender = context_endpoint_id(runtime.context_id)
        self.admission: object | None = None
        self._calls = 0

    async def executor(self, operation, arguments, **collaborators):
        self._calls += 1
        if self.admission is not None:
            collaborators.setdefault("im_admission", self.admission)
        projection = _projection(self.context_id, self.root)
        collaborators.setdefault("filesystem_projection", projection)
        collaborators.setdefault("submission_files", _ProjectionPublication(projection))
        return await self.runtime.executor(
            str(operation), arguments, f"family-{self._calls}", **collaborators
        )

    async def channel(self, operation, arguments):
        executor = await self.executor(operation, arguments)
        return await prepared_channel(
            executor,
            operation,
            arguments,
            context=_FamilyStep(
                executor, profile_name=str(arguments.get("name", "account"))
            ),
        )

    async def interaction(self, operation, arguments):
        executor = await self.executor(operation, arguments)
        context = _FamilyStep(executor)
        prepared = await executor.prepare_host_operation(operation, arguments, context)
        try:
            await context.require_permissions(
                prepared.requirements,
                ownership=prepared.ownership,
                refusal_aliases=prepared.refusal_aliases,
            )
            async with self.runtime.opened.coordinator.hold():
                return await prepared.invoke(context)
        finally:
            prepared.close()

    async def operator_command(self, key: str, name, data) -> None:
        await self.runtime.submit(
            self.context_id,
            Command(command_id=CommandId(key), name=name, data=data),
            deadline=actor_test_deadline(),
        )

    async def channel_of_members(self, *endpoints) -> ChannelId:
        """A further Channel holding these members, made by the product Commands."""

        channel_id = ChannelId("other-channel")
        await self.operator_command(
            "other-channel",
            CREATE_CHANNEL,
            CreateChannel(
                channel=ChannelDefinition(
                    channel_id=channel_id, name=ChannelName("Other")
                ),
                message_id=MessageId("other-channel-created"),
                occurred_at=OccurredAt(9),
            ),
        )
        for index, endpoint_id in enumerate(endpoints):
            await self.operator_command(
                f"other-member-{index}",
                ADD_MEMBER,
                AddChannelMember(
                    channel_id=channel_id,
                    endpoint_id=endpoint_id,
                    message_id=MessageId(f"other-member-{index}-added"),
                    occurred_at=OccurredAt(9),
                ),
            )
        return channel_id


@asynccontextmanager
async def _family(tmp_path: Path):
    async with native_im_run(tmp_path) as runtime:
        account = _account(runtime.context_id)
        peer = MessagingCounterpartPermissionObject(
            instance_id=LOCAL_INSTANCE_ID,
            account=account,
            counterpart_kind=MessagingCounterpartKind.CHAT,
            counterpart_id="123",
        )
        await runtime.permit(account, peer)
        yield _Family(runtime, tmp_path)


_ATTACH = {"platform": "telegram", "name": "account", "chat_id": "123"}


class SessionAdmission:
    def __init__(self, owner):
        self.owner = owner

    def bound_account_permission_identity(self, *, profile_id, owner):
        expected_owner = IMProfileOwner.context(self.owner)
        if owner != expected_owner or profile_id != gateway_profile_id(
            expected_owner, "telegram", "account"
        ):
            raise PermissionError("This SDK peer did not bind that account")
        return IMAccountPermissionIdentity(
            principal="synthetic-bot", service="https://telegram.example.test"
        )

    def session_descriptor(self, *, platform, name, chat_id):
        profile_owner = IMProfileOwner.context(self.owner)
        return ImEndpointDescriptor(
            kind=EndpointKind.IM,
            platform=platform,
            connection=name,
            session=chat_id,
            name="Actual provider session",
            owner_context_id=self.owner,
            profile_id=gateway_profile_id(profile_owner, platform, name),
            profile_owner=profile_owner,
        )


def test_owned_message_identity_includes_context_channel_and_name() -> None:
    a, channel = ContextId("a"), ChannelId("c")
    identities = {
        owned_message_command_id(a, channel, "i"),
        owned_message_command_id(ContextId("b"), channel, "i"),
        owned_message_command_id(a, channel, "j"),
        owned_message_command_id(a, ChannelId("d"), "i"),
    }
    assert len(identities) == 4


@pytest.mark.parametrize("value", [None, "", "  ", 42])
def test_required_channel_identity_refuses_missing_value(value) -> None:
    with pytest.raises(ValueError):
        required_text({"channel_id": value}, "channel_id")


async def test_send_history_reply_thread_and_exact_origin(tmp_path) -> None:
    async with _family(tmp_path) as family:
        first = await family.channel(
            ChannelOperation.SEND, {"channel_id": family.operator, "text": "First"}
        )
        # The Dashboard shows a posted Message itself: no provider has to send it.
        assert first["delivery_state"] == "delivered"
        second = await family.channel(
            ChannelOperation.SEND,
            {
                "channel_id": family.operator,
                "text": "Reply",
                "reply_to_message_id": first["message_id"],
            },
        )
        view = await family.runtime.view()
        posted = view.message(MessageId(second["message_id"]))
        assert posted.origin is None
        assert posted.code_run_id == family.runtime.claim.code_run_id
        assert posted.sender_endpoint_id == family.sender
        history = await family.channel(
            ChannelOperation.MESSAGES, {"channel_id": family.operator, "limit": 1}
        )
        assert len(history["messages"]) == 1
        assert history["has_more"] is True
        thread = await family.channel(
            ChannelOperation.THREAD,
            {
                "channel_id": family.operator,
                "reply_to_message_id": second["message_id"],
            },
        )
        assert thread["root"]["message_id"] == first["message_id"]
        assert [reply["message_id"] for reply in thread["replies"]] == [
            second["message_id"]
        ]


async def test_owned_send_retries_preserve_first_message(tmp_path) -> None:
    async with _family(tmp_path) as family:
        family.admission = SessionAdmission(family.context_id)
        attached = await family.channel(ChannelOperation.ATTACH_IM_SESSION, _ATTACH)
        channel_id = attached["channel_id"]
        executor = await family.executor(
            ChannelOperation.SEND, {"channel_id": channel_id, "text": "Original"}
        )
        communication = executor
        count = len((await family.runtime.view()).messages)
        first = await communication.post_owned_message(
            channel_id=channel_id,
            identity="welcome",
            text="Original",
            account=_account(family.context_id),
        )
        position = (await family.runtime.view()).position
        replay = await communication.post_owned_message(
            channel_id=channel_id,
            identity="welcome",
            text="Original",
            account=_account(family.context_id),
        )
        assert replay == first
        with pytest.raises(ValueError, match="Nothing was sent: identity 'welcome'"):
            await communication.post_owned_message(
                channel_id=channel_id,
                identity="welcome",
                text="Changed",
                account=_account(family.context_id),
            )
        view = await family.runtime.view()
        assert view.message(first.message_id).content.text == "Original"
        assert len(view.messages) == count + 1
        assert view.position == position


async def test_im_attachment_requires_actual_admission(tmp_path) -> None:
    async with _family(tmp_path) as family:
        # The product's own admission, where no account was ever bound.
        arguments = {"platform": "telegram", "name": "bot", "chat_id": "123"}
        before = await family.runtime.view()
        with pytest.raises(PermissionError):
            await family.channel(ChannelOperation.ATTACH_IM_SESSION, arguments)
        after = await family.runtime.view()
        assert after.channels == before.channels
        assert after.endpoints == before.endpoints
        assert after.memberships == before.memberships


async def test_email_intent_retains_recipient_roles_and_exact_origin(tmp_path):
    async with _family(tmp_path) as family:
        executor = await family.executor("email.send", {})
        receipt = await executor.submit_outbound_email(
            EmailOutboundIntent(
                account=email_delivery_account("sender@example.test"),
                credential_selection=email_delivery_credentials(
                    email_delivery_account("sender@example.test")
                ),
                route=EmailDeliveryRoute(
                    owner=IMProfileOwner.instance(),
                    name="main",
                    execution=EmailExecutionOwner(
                        context_id=family.context_id, run_id=None
                    ),
                ),
                sender=EmailAddress(address="sender@example.test"),
                to=(EmailAddress(address="to@example.test"),),
                cc=(EmailAddress(address="cc@example.test"),),
                bcc=(EmailAddress(address="bcc@example.test"),),
                subject="Report",
                text="Ready",
            )
        )
        view = await family.runtime.view()
        posted = view.message(receipt.message_id)
        assert posted.code_run_id == family.runtime.claim.code_run_id
        (delivery,) = (
            send.delivery
            for send in view.sends
            if send.operation.operation_id == receipt.delivery_id
        )
        target = delivery.provider_target
        assert target.to_endpoint_ids == (email_endpoint_id("to@example.test"),)
        assert target.cc_endpoint_ids == (email_endpoint_id("cc@example.test"),)
        assert target.bcc_endpoint_ids == (email_endpoint_id("bcc@example.test"),)


async def test_channel_history_refuses_a_nonmember(
    tmp_path,
):
    async with _family(tmp_path) as family:
        channel_id = await family.channel_of_members(family.sender)
        await family.channel(
            ChannelOperation.SEND, {"channel_id": channel_id, "text": "Original"}
        )
        await family.operator_command(
            "sender-removed",
            REMOVE_MEMBER,
            RemoveChannelMember(
                channel_id=channel_id,
                endpoint_id=family.sender,
                message_id=MessageId("sender-removed"),
                occurred_at=OccurredAt(9),
            ),
        )
        with pytest.raises(PermissionError):
            await family.channel(ChannelOperation.MESSAGES, {"channel_id": channel_id})
        with pytest.raises(PermissionError):
            await family.channel(
                ChannelOperation.SEND, {"channel_id": channel_id, "text": "Refused"}
            )
        texts = [
            getattr(message.content, "text", None)
            for message in (await family.runtime.view()).messages
        ]
        assert "Original" in texts
        assert "Refused" not in texts


async def test_native_im_attachment_retains_profile_and_detach_revokes_membership(
    tmp_path,
):
    async with _family(tmp_path) as family:
        family.admission = SessionAdmission(family.context_id)
        attached = await family.channel(ChannelOperation.ATTACH_IM_SESSION, _ATTACH)

        async def binding():
            executor = await family.executor(ChannelOperation.MESSAGES, {})
            return executor.im_session_binding(
                platform="telegram", name="account", chat_id="123"
            )

        bound = await binding()
        assert bound.status is IMSessionBindingStatus.ATTACHED
        assert bound.channel_id == attached["channel_id"]
        view = await family.runtime.view()
        endpoint = view.endpoint(
            im_session_endpoint_id("telegram", "account", "123")
        ).endpoint
        assert endpoint.descriptor.profile_owner == IMProfileOwner.context(
            family.context_id
        )
        detached = await family.channel(ChannelOperation.DETACH_IM_SESSION, _ATTACH)
        assert attached["owner_context_id"] == str(family.context_id)
        assert detached["owner_context_id"] is None
        assert (await binding()).status is IMSessionBindingStatus.DISCOVERED


async def test_native_im_attachment_refuses_admission_for_another_context(tmp_path):
    async with _family(tmp_path) as family:
        family.admission = SessionAdmission(ContextId("another-context"))
        before = await family.runtime.view()
        with pytest.raises(PermissionError):
            await family.channel(ChannelOperation.ATTACH_IM_SESSION, _ATTACH)
        after = await family.runtime.view()
        assert after.channels == before.channels
        assert after.endpoints == before.endpoints
        assert after.memberships == before.memberships


async def test_send_refuses_a_file_outside_its_actual_source(tmp_path):
    async with _family(tmp_path) as family:
        before = (await family.runtime.view()).messages
        with pytest.raises(ValueError):
            await family.channel(
                ChannelOperation.SEND,
                {
                    "channel_id": family.operator,
                    "text": "File",
                    "files": ["/notes.md"],
                },
            )
        assert (await family.runtime.view()).messages == before


async def test_interaction_on_provider_channel_adds_its_existing_operator_reader(
    tmp_path,
):
    async with _family(tmp_path) as family:
        family.admission = SessionAdmission(family.context_id)
        attached = await family.channel(ChannelOperation.ATTACH_IM_SESSION, _ATTACH)
        channel_id = attached["channel_id"]
        descriptor = await family.interaction(
            InteractionOperation.REQUEST_CONFIRMATION,
            {"channel_id": channel_id, "title": "Confirm report"},
        )
        view = await family.runtime.view()
        posted = view.message(MessageId(descriptor["request_message_id"]))
        assert posted.channel_id == channel_id
        assert (
            sum(
                1
                for membership in view.memberships
                if membership.channel_id == channel_id
                and membership.endpoint_id == dashboard_endpoint_id(family.context_id)
            )
            == 1
        )


async def test_interaction_requires_user_before_adding_operator_membership(tmp_path):
    async with _family(tmp_path) as family:
        channel_id = await family.channel_of_members(family.sender)
        before = await family.runtime.view()
        with pytest.raises(PermissionError):
            await family.interaction(
                InteractionOperation.REQUEST_CONFIRMATION,
                {"channel_id": channel_id, "title": "Confirm report"},
            )
        after = await family.runtime.view()
        assert after.channels == before.channels
        assert after.memberships == before.memberships
        assert after.messages == before.messages
