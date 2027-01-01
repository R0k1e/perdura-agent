"""Immutable v0.1.4 fixture: a package builds and reads types of the interface.

Written for and run on tag v0.1.4. Do not modify to fit later hosts. No Host
interface of v0.1.4 gave a package one of these, so building one, reading its
fields and having a wrong one refused is all a package could do with them.
"""

from __future__ import annotations

from perdura.abi.execution.run_inbox_delivery import RunInboxDeliveryPhase
from perdura.abi.json import JsonObject
from perdura.abi.notice.message import MessageAuthority
from perdura.abi.plugin.channel import (
    ChannelInteractionRequestData,
    ChannelMessageMeta,
    ChannelMessageView,
    ChannelRunInboxDeliveryView,
    ChannelSenderIdentity,
    ChannelTextMessageData,
    CommunicationOrigin,
    InteractionRequestLifecycleState,
    InteractionRequestLifecycleView,
)
from perdura.abi.plugin.config_provider import ProviderAppConfigDefinition
from perdura.abi.plugin.context import PluginContext
from perdura.abi.plugin.declarations import PluginToolSurfaceDeclaration
from perdura.abi.plugin.interaction_protocol import (
    ConfirmationRequest,
    InteractionIntent,
)
from perdura.abi.plugin.links import LinkMap
from perdura.abi.tool.definition import Tool, tool_contract
from perdura.abi.tool.specification import (
    CallableExecutionKind,
    CallableExecutionSpec,
    ToolCallKind,
    ToolGist,
    ToolReturnKind,
    ToolTier,
)
from perdura.primitive.identities import ChannelId, ContextId, MessageId, RunId, StepId
from pydantic import BaseModel, ValidationError

_CONTEXT = ContextId("context-1")


class _Account(BaseModel):
    host: str
    password: str


def _deliveries() -> list[ChannelRunInboxDeliveryView]:
    return [
        ChannelRunInboxDeliveryView(
            context_id=_CONTEXT,
            run_id=RunId("run-1"),
            phase=RunInboxDeliveryPhase.PENDING,
            step_id=None,
            run_failed=False,
        ),
        ChannelRunInboxDeliveryView(
            context_id=_CONTEXT,
            run_id=RunId("run-2"),
            phase=RunInboxDeliveryPhase.CONSUMED,
            step_id=StepId("step-2"),
            run_failed=True,
        ),
        ChannelRunInboxDeliveryView(
            context_id=_CONTEXT,
            run_id=RunId("run-3"),
            phase=RunInboxDeliveryPhase.RESERVED,
            step_id=StepId("step-3"),
            run_failed=False,
        ),
    ]


def _message() -> ChannelMessageView:
    return ChannelMessageView(
        message_id=MessageId("message-1"),
        channel=ChannelId("channel-1"),
        meta=ChannelMessageMeta(
            name="communication.message_posted",
            sender_endpoint_id="endpoint-1",
            sender_name="Agent",
            sender_is_user=False,
            sender_identity=ChannelSenderIdentity(
                endpoint_id="endpoint-1",
                endpoint_kind="context",
                display_name="Agent",
                avatar_label="A",
                is_user=False,
            ),
            origin=CommunicationOrigin(
                context_id=_CONTEXT, run_id=RunId("run-1"), step_id=StepId("step-1")
            ),
        ),
        data=ChannelTextMessageData(text="hello"),
        run_inbox_deliveries=_deliveries(),
        created_at=1.0,
    )


def _refused(build: object) -> bool:
    assert callable(build)
    try:
        build()
    except ValidationError:
        return True
    return False


def report() -> JsonObject:
    message = _message()
    origin = message.meta.origin
    assert origin is not None
    card = ChannelInteractionRequestData(
        context_id=_CONTEXT,
        run_id=RunId("run-1"),
        request=ConfirmationRequest(
            intent=InteractionIntent.CONFIRMATION, title="Go on?", body=""
        ),
        lifecycle=InteractionRequestLifecycleView(
            state=InteractionRequestLifecycleState.AWAITING_RESPONSE
        ),
    )
    provider = ProviderAppConfigDefinition(
        provider_id=" mail ",
        payload_model=_Account,
        static_paths=("host",),
        secret_paths=("password",),
    )
    links = LinkMap(
        visible_modules=frozenset({"web"}),
        visible_top_level_tools=frozenset({"show"}),
        visible_tool_qualified_names=frozenset({"web.search"}),
    )
    twice = [*_deliveries(), *_deliveries()]
    return {
        "deliveries": [
            [
                str(item.context_id),
                str(item.run_id),
                item.phase.value,
                None if item.step_id is None else str(item.step_id),
                item.run_failed,
            ]
            for item in message.run_inbox_deliveries
        ],
        "origin": [
            str(origin.kind),
            str(origin.context_id),
            str(origin.run_id),
            str(origin.step_id),
        ],
        "card_run_id": str(card.run_id),
        "provider": [
            provider.provider_id,
            provider.payload_model.__name__,
            *provider.static_paths,
            *provider.secret_paths,
        ],
        "links": [
            *links.visible_modules,
            *links.visible_top_level_tools,
            *links.visible_tool_qualified_names,
        ],
        "refused": [
            _refused(
                lambda: _deliveries()[0].model_validate(
                    {**_deliveries()[0].model_dump(), "step_id": "step-1"}
                )
            ),
            _refused(
                lambda: ProviderAppConfigDefinition(
                    provider_id="mail.box",
                    payload_model=_Account,
                    static_paths=(),
                    secret_paths=(),
                )
            ),
            _refused(
                lambda: ChannelMessageView(
                    message_id=message.message_id,
                    channel=message.channel,
                    meta=message.meta,
                    data=message.data,
                    run_inbox_deliveries=twice,
                    created_at=1.0,
                )
            ),
        ],
    }


class ReleasedTypesTool(Tool):
    contract = tool_contract(
        name="released_types",
        description="Build the types of the released interface and read them.",
        signature="await released_types() -> dict[str, object]",
        execution=CallableExecutionSpec(
            kind=CallableExecutionKind.PURE_CONSTRUCTOR,
        ),
        tier=ToolTier.SIGNED,
        call_kind=ToolCallKind.LOCAL,
        return_kind=ToolReturnKind.VALUE,
        gist=ToolGist.VALUE,
        result_authority=MessageAuthority.RUNTIME,
    )

    async def __call__(self) -> JsonObject:
        return report()


def register(ctx: PluginContext) -> None:
    ctx.declare_tool_surface(PluginToolSurfaceDeclaration(tools=(ReleasedTypesTool,)))
