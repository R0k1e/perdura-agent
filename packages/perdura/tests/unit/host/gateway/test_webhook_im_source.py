"""Signed IM ingress freezes the endpoint-bound authenticated account once."""

from hashlib import sha256
from hmac import new as sign

import pytest
from helpers.config_service import build_test_config_service
from helpers.instance_state import build_empty_instance_state
from helpers.native_run_operation_boundary import NativeRunOperationBoundary
from perdura.abi.plugin.gateway import (
    GatewayProfile,
    IMAccountPermissionIdentity,
    IMIngressMechanism,
    gateway_profile_id,
)
from perdura.abi.plugin.im_presence import IMConnectionPresence, IMInboundActivity
from perdura.abi.plugin.ownership import IMProfileOwner
from perdura.abi.plugin.permission import MessagingAccountPermissionObject
from perdura.abi.plugin.security import SecretBindingMetadata
from perdura.app.application_boundary import (
    BoundaryCallContext,
    BoundarySourcePlane,
    BoundaryTraceContext,
)
from perdura.app.secret_operations import SecretBindingKey, SecretBindingOwnerKind
from perdura.app.webhook_use_cases import WebhookUseCases
from perdura.contracts.webhooks import WebhookIngressRequest
from perdura.infra.persistence.security.secrets.backend import LocalSecretBackend
from perdura.infra.persistence.security.secrets.operation_backend import (
    SecretOperationBackend,
)
from perdura.infra.transport.gateway.webhook.ingress import (
    ConfiguredWebhookIngressAuthenticator,
)
from perdura.infra.transport.gateway.webhook.models import WebhookIngressGuard
from perdura.kernel.actor.state import LOCAL_INSTANCE_ID
from perdura.kernel.instance.gateways import InstanceGatewayState
from perdura.kernel.instance.settings_models import InstanceSecretBinding
from perdura.kernel.instance.webhooks import (
    ReceiveWebhookDelivery,
    RegisterWebhookEndpoint,
    WebhookAuthKind,
    WebhookEndpointConfig,
    WebhookEndpointId,
    WebhookSecretRef,
    decide_receive_webhook_delivery,
    decide_register_webhook_endpoint,
    reduce_webhook_message,
)
from perdura.kernel.messaging.message_log import AppendReceipt
from perdura.primitive.identities import (
    CommandId,
    LogPosition,
    MessageId,
    OccurredAt,
    RequestId,
    SecretBindingId,
    SecretName,
)
from returns.result import Failure, Success

_SECRET = "test-only-webhook-signing-material"  # pragma: allowlist secret
_BODY = b'{"message":{"message_id":5,"chat":{"id":100},"text":"first contact"}}'


class _Runtime:
    def __init__(self, state):
        self.state = state
        self.commands = []

    def command_time(self):
        return OccurredAt(2)

    async def submit_instance(self, command):
        assert isinstance(command.data, ReceiveWebhookDelivery)
        fact = decide_receive_webhook_delivery(command.data, self.state.webhooks)
        self.state = self.state.model_copy(
            update={"webhooks": reduce_webhook_message(self.state.webhooks, fact)}
        )
        self.commands.append(command)
        return AppendReceipt(
            first_position=LogPosition(1),
            last_position=LogPosition(1),
            message_ids=(fact.meta.id,),
        )


class _Accounts:
    def __init__(self, account, *, mode="valid"):
        self.account = account
        self.mode = mode
        self.reads = 0

    def presence(self):
        return (
            IMConnectionPresence(
                platform=self.account.platform,
                name=self.account.profile_name,
                owner=self.account.owner,
                identity=None,
                awaiting_first_message=False,
                activity=IMInboundActivity(),
            ),
        )

    def bound_account_permission_identity(self, *, profile_id, owner):
        assert profile_id == gateway_profile_id(
            self.account.owner, self.account.platform, self.account.profile_name
        )
        assert owner == self.account.owner
        self.reads += 1
        return IMAccountPermissionIdentity(
            principal="another-account"
            if self.mode == "new_principal"
            or (self.mode == "changed_during_verification" and self.reads > 1)
            else self.account.account_identity,
            service="https://another-service.test"
            if self.mode == "new_service"
            else self.account.service_identity,
        )


def _authenticator(root, *, mode="valid"):
    owner = IMProfileOwner.instance()
    account = MessagingAccountPermissionObject(
        instance_id=LOCAL_INSTANCE_ID,
        owner=owner,
        platform="telegram",
        profile_name="main",
        account_identity="authenticated-account",
        service_identity="https://api.example.test",
    )
    profile = GatewayProfile(
        profile_id=gateway_profile_id(owner, "telegram", "main"),
        owner=owner,
        platform="telegram",
        connection_name="main",
    )
    binding = SecretBindingMetadata(
        name=SecretName("webhook-signing"),
        owner=owner,
        binding_identity=SecretBindingId("webhook-signing-lifetime"),
    )
    backend = SecretOperationBackend(
        root / "operations.json", LocalSecretBackend(root / "values.json")
    )
    receipt = backend.set(
        CommandId("seed-signing-material"),
        SecretBindingKey(
            owner_kind=SecretBindingOwnerKind.INSTANCE,
            owner_id=str(LOCAL_INSTANCE_ID),
            name=str(binding.name),
        ),
        _SECRET,
    )
    assert receipt.revision is not None
    backend.mark_committed(CommandId("seed-signing-material"))
    endpoint = WebhookEndpointConfig(
        endpoint_id=WebhookEndpointId("im-telegram"),
        public_base_url="https://perdura.example",
        enabled_mechanisms=frozenset({IMIngressMechanism.WEBHOOK}),
        provider="telegram",
        profile_id=profile.profile_id,
        auth_kind=WebhookAuthKind.HMAC_SHA256,
        credential_ref=WebhookSecretRef(binding.name),
        credential_binding=binding,
        im_account=None if mode == "missing_binding" else account,
    )
    state = build_empty_instance_state()
    state = state.model_copy(
        update={
            "settings": state.settings.model_copy(
                update={
                    "secret_bindings": (
                        InstanceSecretBinding(
                            name=binding.name,
                            binding_identity=binding.binding_identity,
                            revision=receipt.revision,
                        ),
                    )
                }
            ),
            "gateways": InstanceGatewayState(profiles=(profile,)),
        }
    )
    registered = decide_register_webhook_endpoint(
        RegisterWebhookEndpoint(
            config=endpoint, message_id=MessageId("endpoint"), occurred_at=OccurredAt(1)
        ),
        state.webhooks,
    )
    runtime = _Runtime(
        state.model_copy(
            update={"webhooks": reduce_webhook_message(state.webhooks, registered)}
        )
    )
    boundary = NativeRunOperationBoundary(root / "queries")
    authenticator = ConfiguredWebhookIngressAuthenticator(
        config=build_test_config_service(
            root, secret_backend=backend, instance_state=lambda: runtime.state
        ),
        guard=WebhookIngressGuard(),
        runtime=runtime,
        secret_backend=backend,
        context_configurations=boundary.template.services.configurations,
        im_accounts=_Accounts(account, mode=mode),
    )
    return authenticator, runtime, account


def _request(*, valid=True):
    return WebhookIngressRequest(
        body=_BODY,
        headers={
            "content-type": "application/json",
            "x-webhook-signature": sign(
                (_SECRET if valid else "wrong-key").encode(), _BODY, sha256
            ).hexdigest(),
            "x-webhook-delivery": "upstream-event-1",
        },
    )


@pytest.mark.anyio
async def test_signed_ingress_commits_the_frozen_endpoint_account_snapshot(tmp_path):
    authenticator, runtime, account = _authenticator(tmp_path)
    request = _request()
    authorized = await authenticator.authenticate_delivery("im-telegram", request)
    assert isinstance(authorized, Success), authorized
    admitted = authorized.unwrap()
    assert admitted.ingress.im_source is not None
    assert admitted.ingress.im_source.account == account
    result = await WebhookUseCases().ingest_authorized(
        BoundaryCallContext(
            request_id=RequestId("signed-im-ingress"),
            principal_id=admitted.authorization.principal_id,
            capabilities=admitted.authorization.capabilities,
            source_plane=BoundarySourcePlane.INGRESS,
            trace_context=BoundaryTraceContext(),
        ),
        runtime,
        "im-telegram",
        request,
        admitted.ingress,
    )
    assert isinstance(result, Success), result
    [record] = runtime.state.webhooks.deliveries
    assert record.delivery.im_source == admitted.ingress.im_source
    restored = type(record.delivery).model_validate_json(
        record.delivery.model_dump_json()
    )
    assert restored.im_source == admitted.ingress.im_source
    assert len(runtime.commands) == 1


@pytest.mark.anyio
@pytest.mark.parametrize(
    "mode",
    [
        "missing_binding",
        "new_principal",
        "new_service",
        "changed_during_verification",
        "bad_signature",
    ],
)
async def test_im_ingress_refuses_missing_or_changed_account_or_bad_credential(
    tmp_path, mode
):
    authenticator, runtime, _account = _authenticator(tmp_path, mode=mode)
    result = await authenticator.authenticate_delivery(
        "im-telegram", _request(valid=mode != "bad_signature")
    )
    assert isinstance(result, Failure), result
    assert runtime.commands == []
    assert runtime.state.webhooks.deliveries == ()
