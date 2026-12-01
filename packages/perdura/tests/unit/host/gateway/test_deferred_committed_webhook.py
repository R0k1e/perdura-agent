"""Committed provider parsing loads only when a matching delivery is planned."""

from pathlib import Path

from perdura.abi.notice.message import (
    Message,
    MessageAuthority,
    MessageMeta,
    MessageSourceKind,
    RuntimeMessageSource,
)
from perdura.abi.plugin.module_reference import (
    PluginCallableReference,
    PluginModulePackage,
)
from perdura.app.webhook_ingress_saga import CommittedWebhookIngressPlanner
from perdura.infra.plugin.package_archive import (
    build_canonical_source_package,
    materialize_plugin_package_contents,
    read_plugin_package_contents,
)
from perdura.infra.runtime.builtin_plugin_packages import builtin_plugins_root
from perdura.infra.runtime.webhook_delivery_supervisor import (
    DeferredCommittedWebhookIngressPlanner,
    load_committed_webhook_planner,
)
from perdura.kernel.instance.webhooks import (
    WEBHOOK_DELIVERY_RECEIVED,
    WebhookDeliveryReceived,
    WebhookEndpointConfig,
    WebhookEndpointId,
)
from perdura.primitive.identities import MessageId, OccurredAt, RuntimeComponentId


def test_deferred_planner_ignores_other_providers_and_loads_exact_telegram_package(
    tmp_path: Path,
) -> None:
    requested: list[str] = []
    package = build_canonical_source_package(builtin_plugins_root() / "telegram")
    root = tmp_path / "telegram"
    materialize_plugin_package_contents(
        read_plugin_package_contents(
            package.content, expected_digest=package.content_digest
        ),
        target_root=root,
    )

    def resolve() -> CommittedWebhookIngressPlanner:
        requested.append(str(package.content_digest))
        return load_committed_webhook_planner(
            PluginModulePackage(
                name=package.manifest.name,
                content_digest=package.content_digest,
                root=root,
            ),
            PluginCallableReference(
                module="committed_webhook",
                attribute="TelegramCommittedWebhookIngressPlanner",
            ),
        )

    planner = DeferredCommittedWebhookIngressPlanner(
        provider="telegram", resolve=resolve
    )
    unrelated = WebhookEndpointConfig(
        endpoint_id=WebhookEndpointId("github-main"), provider="github"
    )
    telegram = WebhookEndpointConfig(
        endpoint_id=WebhookEndpointId("telegram-main"), provider="telegram"
    )
    committed = Message(
        meta=MessageMeta(
            id=MessageId("delivery"),
            name=WEBHOOK_DELIVERY_RECEIVED,
            source=RuntimeMessageSource(
                kind=MessageSourceKind.RUNTIME,
                content_authority=MessageAuthority.RUNTIME,
                component_id=RuntimeComponentId("instance"),
            ),
            at=OccurredAt(1),
        ),
        data=WebhookDeliveryReceived(
            endpoint_id=telegram.endpoint_id,
            delivery_id=None,
            event_name="telegram.webhook",
            headers=(),
            payload={
                "update_id": 1,
                "message": {
                    "message_id": 5,
                    "from": {"id": 9, "first_name": "Bob"},
                    "chat": {"id": 100},
                    "text": "hello",
                },
            },
        ),
    )
    assert planner.plan(unrelated, committed, connection_name="") == ()
    assert requested == []
    intents = planner.plan(telegram, committed, connection_name="main:exact/route")
    assert requested == [str(package.content_digest)]
    assert [
        (intent.connection_name, intent.event.chat_id, intent.event.text)
        for intent in intents
    ] == [("main:exact/route", "100", "hello")]
