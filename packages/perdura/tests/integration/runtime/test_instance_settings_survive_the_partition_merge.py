"""An Instance store from revision 5 opens with the settings it had.

Revision 6 keeps one current-state partition per Instance object. A real Host
records plugin, IM, email and webhook settings; the store is then laid out as
revision 5 left it and opened again, so the Host's own upgrade merges it.
"""

from __future__ import annotations

import hashlib
import hmac
import json
import shutil
import sqlite3
from contextlib import closing
from pathlib import Path

import pytest
from helpers.email_delivery import email_delivery_account, email_delivery_credentials
from helpers.http_sdk_lane_app import (
    LaneHost,
    application_services,
    call_context,
    headers,
    open_lane_host,
)
from helpers.revision5_instance_partitions import split_instance_objects
from helpers.sqlite_transaction import sqlite_transaction
from perdura.abi.plugin.email import (
    EmailBinding,
    EmailBindingId,
    EmailConnection,
    EmailExecutionOwner,
    email_connection_identity,
)
from perdura.abi.plugin.endpoint import im_session_endpoint_id
from perdura.abi.plugin.gateway import (
    GatewayProfile,
    GatewaySession,
    GatewaySessionId,
    gateway_profile_id,
)
from perdura.abi.plugin.ownership import IMProfileOwner
from perdura.abi.plugin.security import SecretBindingMetadata
from perdura.abi.plugin.webhook import WebhookEndpointId, WebhookSecretRef
from perdura.app.application_boundary import MutationCallContext
from perdura.infra.persistence.instance.damage_before_switch import (
    unreadable_before_switch,
)
from perdura.infra.persistence.instance.store_layout import (
    instance_message_log_path,
    instance_upgrade_snapshot_root,
)
from perdura.infra.persistence.instance.upgrade_snapshot import (
    UPGRADE_SNAPSHOT_FORMAT_REVISION,
    UpgradeSnapshotManifest,
    upgrade_snapshot_store,
)
from perdura.kernel.actor.state import InstanceState
from perdura.kernel.instance.gateways import (
    REGISTER_EMAIL_CONNECTION,
    REGISTER_GATEWAY_PROFILE,
    REGISTER_GATEWAY_SESSION,
    SET_EMAIL_BINDING,
    RegisterEmailConnection,
    RegisterGatewayProfile,
    RegisterGatewaySession,
    SetEmailBinding,
)
from perdura.kernel.instance.webhooks import (
    REGISTER_WEBHOOK_ENDPOINT,
    RegisterWebhookEndpoint,
    WebhookAuthKind,
    WebhookEndpointConfig,
)
from perdura.kernel.messaging.command import Command
from perdura.primitive.idempotency import IdempotencyKey
from perdura.primitive.identities import (
    CommandId,
    ContextId,
    MessageId,
    OccurredAt,
    OperationId,
    RunId,
)
from returns.result import Success

pytestmark = [pytest.mark.anyio, pytest.mark.contract_family("runtime.storage")]

_SECRET = "merge-webhook-secret-value"  # pragma: allowlist secret
_SECRET_NAME = "MERGE_WEBHOOK_SECRET"  # pragma: allowlist secret
_OBJECT_PARTITIONS = (
    "instance.connection",
    "instance.directory",
    "instance.plugin",
    "instance.resource",
    "instance.settings",
)


def _partitions(root: Path) -> tuple[str, ...]:
    with closing(
        sqlite3.connect(f"{instance_message_log_path(root).as_uri()}?mode=ro", uri=True)
    ) as connection:
        return tuple(
            str(name)
            for (name,) in connection.execute(
                "SELECT partition FROM actor_state_partition ORDER BY partition"
            )
        )


async def _submit(
    host: LaneHost, name: str, command_name: object, data: object
) -> None:
    services = application_services(host)
    command = Command(
        command_id=CommandId(f"merge:{name}"),
        name=command_name,  # type: ignore[arg-type]
        data=data,  # type: ignore[arg-type]
    )
    await host.loop.run(lambda: services.runtime.submit_instance(command))


async def _secret_binding(host: LaneHost) -> SecretBindingMetadata:
    services = application_services(host)
    written = await host.loop.run(
        lambda: services.settings.dashboard_write_instance_secret(
            MutationCallContext(
                call=call_context("merge-secret"),
                idempotency_key=IdempotencyKey("merge-secret"),
            ),
            services.runtime,
            _SECRET_NAME,
            _SECRET,
        )
    )
    assert isinstance(written, Success)
    binding = next(
        item
        for item in services.runtime.state.settings.secret_bindings
        if item.name == _SECRET_NAME
    )
    return SecretBindingMetadata(
        name=binding.name,
        owner=IMProfileOwner.instance(),
        binding_identity=binding.binding_identity,
    )


async def _record_settings(host: LaneHost) -> None:
    activated = await host.http.post(
        "/ui-api/v1/plugins/tool-web/0.1.0/activate",
        params={"scope": "instance"},
        headers=headers("merge-activate", "merge-activate"),
    )
    assert activated.status_code == 200, activated.text
    credential = await _secret_binding(host)
    await _submit(
        host,
        "webhook",
        REGISTER_WEBHOOK_ENDPOINT,
        RegisterWebhookEndpoint(
            config=WebhookEndpointConfig(
                endpoint_id=WebhookEndpointId("merge-endpoint"),
                provider="merge",
                auth_kind=WebhookAuthKind.HMAC_SHA256,
                credential_ref=WebhookSecretRef(_SECRET_NAME),
                credential_binding=credential,
                deliver_only=True,
            ),
            message_id=MessageId("merge:webhook:0"),
            occurred_at=OccurredAt(1.0),
        ),
    )
    body = json.dumps({"event": "merge"}).encode("utf-8")
    delivered = await host.http.post(
        "/ingress/v1/webhooks/merge-endpoint",
        content=body,
        headers={
            **headers("merge-webhook-delivery"),
            "content-type": "application/json",
            "x-webhook-signature": hmac.new(
                _SECRET.encode("utf-8"), body, hashlib.sha256
            ).hexdigest(),
        },
    )
    assert delivered.status_code == 200, delivered.text
    owner = IMProfileOwner.instance()
    profile = GatewayProfile(
        profile_id=gateway_profile_id(owner, "telegram", "main"),
        owner=owner,
        platform="telegram",
        connection_name="main",
    )
    await _submit(
        host,
        "profile",
        REGISTER_GATEWAY_PROFILE,
        RegisterGatewayProfile(
            profile=profile,
            message_id=MessageId("merge:profile:0"),
            occurred_at=OccurredAt(2.0),
        ),
    )
    await _submit(
        host,
        "session",
        REGISTER_GATEWAY_SESSION,
        RegisterGatewaySession(
            session=GatewaySession(
                session_id=GatewaySessionId(
                    im_session_endpoint_id("telegram", "main", "room")
                ),
                profile_id=profile.profile_id,
                platform="telegram",
                connection_name="main",
            ),
            message_id=MessageId("merge:session:0"),
            occurred_at=OccurredAt(3.0),
        ),
    )
    personal = application_services(host).runtime.state.contexts.personal_context_id
    assert personal is not None
    execution = EmailExecutionOwner(context_id=personal, run_id=RunId("merge-run"))
    address = "agent@example.test"
    connection = EmailConnection(
        connection_id=email_connection_identity(
            owner, "main", execution, acquisition_id=OperationId("merge-acquire")
        ),
        execution=execution,
        owner=owner,
        name="main",
        email_address=address,
        credential_selection=email_delivery_credentials(
            email_delivery_account(address, owner=owner)
        ),
        acquisition_id=OperationId("merge-acquire"),
    )
    await _submit(
        host,
        "email-connection",
        REGISTER_EMAIL_CONNECTION,
        RegisterEmailConnection(
            connection=connection,
            message_id=MessageId("merge:email-connection:0"),
            occurred_at=OccurredAt(4.0),
        ),
    )
    await _submit(
        host,
        "email-binding",
        SET_EMAIL_BINDING,
        SetEmailBinding(
            binding=EmailBinding(
                binding_id=EmailBindingId("merge-binding"),
                connection_id=connection.connection_id,
                channel="inbox",
                folder="INBOX",
                owner_context_id=ContextId(personal),
            ),
            message_id=MessageId("merge:email-binding:0"),
            occurred_at=OccurredAt(5.0),
        ),
    )


async def _dashboard(host: LaneHost) -> dict[str, object]:
    views: dict[str, object] = {}
    for name, path in (
        ("catalog", "/ui-api/v1/plugins/catalog"),
        ("connections", "/ui-api/v1/plugins/im/connections"),
        ("settings", "/ui-api/v1/settings/instance"),
        ("plugin", "/ui-api/v1/plugins/tool-web/0.1.0/config"),
    ):
        response = await host.http.get(path, headers=headers(f"merge-{name}"))
        assert response.status_code == 200, response.text
        views[name] = response.json()
    return views


def _switch_from(root: Path, name: str, tmp_path: Path) -> Path:
    """An Instance whose version switch snapshot holds only this Instance store."""

    switched = tmp_path / name
    store = instance_message_log_path(root).relative_to(root)
    copy = upgrade_snapshot_store(switched, store)
    copy.parent.mkdir(parents=True)
    shutil.copyfile(instance_message_log_path(root), copy)
    (instance_upgrade_snapshot_root(switched) / "manifest.json").write_text(
        UpgradeSnapshotManifest(
            format_revision=UPGRADE_SNAPSHOT_FORMAT_REVISION,
            return_revision="earlier",
            taken_at=0.0,
            stores=(store,),
        ).model_dump_json()
    )
    return switched


def _durable(state: InstanceState) -> dict[str, object]:
    """What the operator configured; connection runtime facts are re-derived."""

    return state.model_dump(
        mode="json",
        exclude={
            "log_position": True,
            "gateways": {"runtime_failures", "runtime_ready"},
        },
    )


async def test_a_revision_5_instance_store_keeps_its_settings(tmp_path: Path) -> None:
    root = tmp_path / "instance"
    async with open_lane_host(root) as host:
        await _record_settings(host)
        before_views = await _dashboard(host)
        before = application_services(host).runtime.state
    assert _partitions(root) == _OBJECT_PARTITIONS
    assert before.webhooks.endpoints and before.webhooks.deliveries
    assert before.settings.secret_bindings
    assert before.plugins.activations
    assert before.gateways.profiles and before.gateways.sessions
    assert before.gateways.email_connections and before.gateways.email_bindings
    personal = before.contexts.personal_context_id
    assert personal is not None
    switched_from_merged = _switch_from(root, "switch-merged", tmp_path)

    with sqlite_transaction(instance_message_log_path(root)) as connection:
        split_instance_objects(connection)
        connection.execute("PRAGMA user_version = 5")
    assert len(_partitions(root)) == 22
    switched_from_revision_5 = _switch_from(root, "switch-revision-5", tmp_path)

    async with open_lane_host(root) as host:
        after_views = await _dashboard(host)
        after = application_services(host).runtime.state

    assert _partitions(root) == _OBJECT_PARTITIONS
    assert after_views == before_views
    assert _durable(after) == _durable(before)
    # A Context ready before the switch is found in a snapshot of either shape.
    refusal = ValueError("refused after the switch")
    for switched in (switched_from_merged, switched_from_revision_5):
        assert unreadable_before_switch(switched, personal, refusal)
        assert not unreadable_before_switch(switched, ContextId("absent"), refusal)
