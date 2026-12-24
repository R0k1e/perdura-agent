"""Public-boundary fill of an OpaqueSecretRef at channel send and locator.fill."""

from __future__ import annotations

from unittest.mock import AsyncMock, MagicMock

import pytest
from helpers.actor_deadline import actor_test_deadline
from helpers.communication_state import with_messages
from helpers.context_definitions import fixture_delivery_policy
from helpers.direct_tool_invoker import direct_tool_invoker
from helpers.native_run_communication import FamilyContext
from helpers.native_run_operation_boundary import NativeRunOperationBoundary
from helpers.prepared_communication import prepared_native_channel
from helpers.secret_resolver import secret_resolver_from_mapping
from perdura.abi.execution.current_context import set_sandbox_ctx
from perdura.abi.execution.deadline import LocalDeadline
from perdura.abi.execution.tool_invocation import set_tool_invoker
from perdura.abi.json import project_boundary_model
from perdura.abi.plugin.channel import ChannelOperation
from perdura.abi.plugin.security import OpaqueSecretRef
from perdura.abi.tool.communication_message import send_to_channel
from perdura.app.delivery_executor import (
    DeliveryProviderRequest,
    DurableDeliveryExecutor,
)
from perdura.app.plugin_host.secret_resolver import (
    SecretResolver,
)
from perdura.kernel.communication.context_opening import operator_channel_id
from perdura.kernel.communication.messages import ProviderTarget
from perdura.kernel.communication.models import (
    MessageContentKind,
    TextMessageContent,
)
from perdura.kernel.context.state import ContextState
from perdura.kernel.delivery.commands import AcknowledgedDeliveryOutcome
from perdura.kernel.delivery.models import DeliveryPhase, ProviderReceipt
from perdura.kernel.messaging.command import Command
from perdura.kernel.resource.models import ResourceRecord
from perdura.plugins.builtin.browser.locator_chain import (
    dump_wire_arguments,
)
from perdura.plugins.builtin.browser.locator_replay import call_member
from perdura.plugins.builtin.browser.locator_surface import LOCATOR_MEMBERS
from perdura.primitive.identities import ContextId, RunId, StepId

STORED = "provider-sees-this"  # pragma: allowlist secret


@pytest.fixture(autouse=True)
def _direct_tool_invoker():
    set_tool_invoker(direct_tool_invoker())
    yield
    set_tool_invoker(None)
    set_sandbox_ctx(None)


@pytest.mark.anyio
async def test_channel_send_stores_the_placeholder_and_returns_the_message_id(
    tmp_path,
) -> None:
    boundary = NativeRunOperationBoundary(tmp_path)
    context = boundary.family
    channel_id = operator_channel_id(context.context_id)

    async def syscall(operation: str, payload):
        return await prepared_native_channel(
            boundary, ChannelOperation(operation), payload
        )

    ctx = MagicMock()
    ctx.sys_call = AsyncMock(side_effect=syscall)
    set_sandbox_ctx(ctx)
    ref = OpaqueSecretRef(name="api_token")

    handle = await send_to_channel(str(channel_id), ref)

    (operation, payload), _ = ctx.sys_call.call_args
    assert operation == ChannelOperation.SEND.value
    assert payload["text"] == project_boundary_model(ref)
    posted = context.state.communication.posted_message(handle.message_id)
    assert posted.content == TextMessageContent(
        kind=MessageContentKind.TEXT, text=str(ref)
    )
    assert posted.origin is not None
    assert posted.origin.context_id == boundary.template.context_id
    assert posted.origin.run_id == boundary.template.run_id
    assert posted.origin.step_id == boundary.template.step_id
    assert handle.message_id == str(posted.message_id)


class _DeliveryRuntime:
    """The native family fixture's canonical commands exposed to the real delivery executor."""

    def __init__(self, context: FamilyContext):
        self.context = context

    async def current(self, context_id: ContextId) -> ContextState:
        return (await self.snapshot(context_id)).current_view()

    async def snapshot(self, context_id: ContextId) -> ContextState:
        assert context_id == self.context.context_id
        return self.context.state

    def new_deadline(self) -> LocalDeadline:
        return actor_test_deadline()

    async def submit(
        self, context_id: ContextId, command: Command, *, deadline: LocalDeadline
    ):
        assert context_id == self.context.context_id
        return await self.context.submit(command)

    def command_time(self):
        return self.context.clock()


class _UnusedResources:
    async def read(self, context_id: ContextId, record: ResourceRecord) -> bytes:
        raise AssertionError("This text delivery has no attachments")


class _Provider:
    supports_idempotency = True

    def __init__(self):
        self.requests: list[DeliveryProviderRequest] = []

    async def send(
        self, request: DeliveryProviderRequest, *, idempotency_key: str
    ) -> AcknowledgedDeliveryOutcome:
        self.requests.append(request)
        return AcknowledgedDeliveryOutcome(
            receipt=ProviderReceipt(receipt_id="secret-delivery")
        )


@pytest.mark.anyio
async def test_delivery_fills_send_text_for_the_provider(tmp_path) -> None:
    boundary = NativeRunOperationBoundary(tmp_path)
    context = boundary.family
    ref = OpaqueSecretRef(name="api_token")
    receipt = await prepared_native_channel(
        boundary,
        ChannelOperation.SEND,
        {
            "channel_id": operator_channel_id(context.context_id),
            "text": project_boundary_model(ref),
        },
    )
    posted = context.state.communication.posted_message(receipt["message_id"])
    selections: list[tuple[ContextId, RunId | None]] = []

    async def factory(state: ContextState, run_id: RunId | None) -> SecretResolver:
        assert state is context.state
        selections.append((state.record.context_id, run_id))
        return secret_resolver_from_mapping({"api_token": STORED})

    provider = _Provider()

    async def prepare(state: ContextState, target: ProviderTarget) -> None:
        assert state.record.context_id == context.context_id

    executor = DurableDeliveryExecutor(
        runtime=_DeliveryRuntime(context),
        providers=lambda target: provider,
        resources=_UnusedResources(),
        delivery_policies=fixture_delivery_policy,
        prepare_delivery=prepare,
        secret_resolvers=factory,
    )
    await executor.catch_up(context.context_id)

    assert len(provider.requests) == 1
    assert provider.requests[0].message_id == posted.message_id
    assert provider.requests[0].content == TextMessageContent(
        kind=MessageContentKind.TEXT, text=STORED
    )
    assert tuple(item.phase for item in context.state.delivery.deliveries) == (
        DeliveryPhase.SUCCEEDED,
    )
    assert selections == [(context.context_id, context.run_id)]
    assert posted.content == TextMessageContent(
        kind=MessageContentKind.TEXT, text=str(ref)
    )
    assert context.state.communication.posted_message(receipt["message_id"]) == posted


@pytest.mark.anyio
@pytest.mark.parametrize("foreign", ["context", "step"])
async def test_delivery_refuses_foreign_provenance_before_resolving_credentials(
    tmp_path, foreign
):
    boundary = NativeRunOperationBoundary(tmp_path)
    context = boundary.family
    receipt = await prepared_native_channel(
        boundary,
        ChannelOperation.SEND,
        {
            "channel_id": operator_channel_id(context.context_id),
            "text": project_boundary_model(OpaqueSecretRef(name="api_token")),
        },
    )
    posted = context.state.communication.posted_message(receipt["message_id"])
    assert posted.origin is not None
    update = (
        {"context_id": ContextId("foreign")}
        if foreign == "context"
        else {"step_id": StepId("foreign-step")}
    )
    posted = posted.model_copy(
        update={"origin": posted.origin.model_copy(update=update)}
    )

    async def factory(state: ContextState, run_id: RunId | None) -> SecretResolver:
        raise AssertionError("A foreign source must not resolve credentials")

    context.state = context.state.model_copy(
        update={
            "communication": with_messages(
                context.state.communication,
                tuple(
                    posted if item.message_id == posted.message_id else item
                    for item in context.state.communication.all_messages()
                ),
            )
        }
    )
    provider = _Provider()

    async def prepare(state, target):
        return None

    executor = DurableDeliveryExecutor(
        runtime=_DeliveryRuntime(context),
        providers=lambda target: provider,
        resources=_UnusedResources(),
        delivery_policies=fixture_delivery_policy,
        prepare_delivery=prepare,
        secret_resolvers=factory,
    )
    with pytest.raises((RuntimeError, ValueError)):
        await executor.catch_up(context.context_id)
    assert provider.requests == []


@pytest.mark.anyio
async def test_locator_fill_types_the_value_the_boundary_filled() -> None:
    fill = next(member for member in LOCATOR_MEMBERS if member.name == "fill")
    seen: list[object] = []

    class _Locator:
        async def fill(self, **kwargs: object) -> None:
            seen.append(kwargs["value"])

    answer = await call_member(
        _Locator(),
        fill,
        chain=None,
        arguments=dump_wire_arguments({"value": STORED}),
        deadline=actor_test_deadline(),
    )

    assert seen == [STORED]
    assert answer == {"value": None}
