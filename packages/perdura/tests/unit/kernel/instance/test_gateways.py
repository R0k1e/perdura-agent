from __future__ import annotations

import pytest
from helpers.email_delivery import email_delivery_account, email_delivery_credentials
from perdura.abi.plugin.email import (
    EmailBinding,
    EmailBindingId,
    EmailExecutionOwner,
    email_connection_identity,
)
from perdura.abi.plugin.gateway_profile_generation import (
    GatewayProfileFailureStage,
    GatewayProfileRuntimeFailure,
    GatewayProfileRuntimeReady,
    RuntimeGenerationId,
)
from perdura.abi.plugin.ownership import IMProfileOwner
from perdura.kernel.instance.gateway_profile_generations import (
    MarkGatewayProfileRuntimeFailed,
    MarkGatewayProfileRuntimeReady,
)
from perdura.kernel.instance.gateways import (
    EmailConnection,
    GatewayProfile,
    GatewayProfileId,
    GatewaySession,
    GatewaySessionId,
    GatewaySessionUpdated,
    InstanceGatewayState,
    RegisterEmailConnection,
    RegisterGatewayProfile,
    RegisterGatewaySession,
    RemoveEmailConnection,
    RemoveGatewaySession,
    SetEmailBinding,
    UpdateGatewaySession,
    decide_mark_gateway_profile_runtime_failed,
    decide_mark_gateway_profile_runtime_ready,
    decide_register_email_connection,
    decide_register_gateway_profile,
    decide_register_gateway_session,
    decide_remove_email_connection,
    decide_remove_gateway_session,
    decide_set_email_binding,
    decide_update_gateway_session,
    reduce_gateway_message,
)
from perdura.primitive.identities import (
    ContextId,
    MessageId,
    OccurredAt,
    OperationId,
    RunId,
)

_EMAIL_EXECUTION_OWNER = EmailExecutionOwner(
    context_id=ContextId("context"), run_id=RunId("run")
)


def _session() -> GatewaySession:
    return GatewaySession(
        session_id=GatewaySessionId("feishu-main"),
        profile_id=GatewayProfileId("feishu-profile-main"),
        platform="feishu",
        connection_name="main",
    )


def test_im_session_is_replayed_from_messages_without_sidecar_state() -> None:
    empty = InstanceGatewayState()
    profile = GatewayProfile(
        profile_id=GatewayProfileId("feishu-profile-main"),
        owner=IMProfileOwner.instance(),
        platform="feishu",
        connection_name="main",
    )
    profile_message = decide_register_gateway_profile(
        RegisterGatewayProfile(
            profile=profile,
            message_id=MessageId("gateway-profile-registered-1"),
            occurred_at=OccurredAt(0.5),
        ),
        empty,
    )
    with_profile = reduce_gateway_message(empty, profile_message)
    registration = RegisterGatewaySession(
        session=_session(),
        message_id=MessageId("gateway-session-registered-1"),
        occurred_at=OccurredAt(1.0),
    )

    registered_message = decide_register_gateway_session(registration, with_profile)
    registered = reduce_gateway_message(with_profile, registered_message)

    assert registered.session(GatewaySessionId("feishu-main")) == _session()
    with pytest.raises(ValueError, match="unique identity"):
        decide_register_gateway_session(registration, registered)

    removal = RemoveGatewaySession(
        session_id=GatewaySessionId("feishu-main"),
        message_id=MessageId("gateway-session-removed-1"),
        occurred_at=OccurredAt(2.0),
    )
    removed = reduce_gateway_message(
        registered,
        decide_remove_gateway_session(removal, registered),
    )

    assert removed == with_profile


def test_gateway_session_metadata_update_is_replayed_without_changing_identity() -> (
    None
):
    profile = GatewayProfile(
        profile_id=GatewayProfileId("feishu-profile-main"),
        owner=IMProfileOwner.instance(),
        platform="feishu",
        connection_name="main",
    )
    existing = _session()
    state = InstanceGatewayState(profiles=(profile,), sessions=(existing,))
    enriched = existing.model_copy(
        update={"title": "Project Alpha", "display_name": "Alice Chen"}
    )

    message = decide_update_gateway_session(
        UpdateGatewaySession(
            session=enriched,
            message_id=MessageId("gateway-session-updated-1"),
            occurred_at=OccurredAt(1.0),
        ),
        state,
    )

    updated = reduce_gateway_message(state, message)

    assert message.meta.name == "gateway.session_updated"
    assert GatewaySessionUpdated.model_validate(message.data).session == enriched
    assert updated.session(existing.session_id) == enriched


def test_im_runtime_failure_is_replayed_by_profile_identity() -> None:
    empty = InstanceGatewayState()
    profile = GatewayProfile(
        profile_id=GatewayProfileId("feishu:default"),
        owner=IMProfileOwner.instance(),
        platform="feishu",
        connection_name="default",
    )
    registered = reduce_gateway_message(
        empty,
        decide_register_gateway_profile(
            RegisterGatewayProfile(
                profile=profile,
                message_id=MessageId("gateway-profile-registered"),
                occurred_at=OccurredAt(1.0),
            ),
            empty,
        ),
    )
    failure = GatewayProfileRuntimeFailure(
        profile_id=profile.profile_id,
        platform=profile.platform,
        connection_name=profile.connection_name,
        generation_id=RuntimeGenerationId("generation-1"),
        stage=GatewayProfileFailureStage.INGRESS,
        error_type="ValueError",
        error_message="session registration failed",
    )
    message = decide_mark_gateway_profile_runtime_failed(
        MarkGatewayProfileRuntimeFailed(
            failure=failure,
            message_id=MessageId("gateway-profile-failed"),
            occurred_at=OccurredAt(2.0),
        ),
        registered,
    )

    failed = reduce_gateway_message(registered, message)

    assert failed.runtime_failure(profile.profile_id) == failure
    assert message.meta.name == "runtime.gateway_connection.failed"

    ready_runtime = GatewayProfileRuntimeReady(
        profile_id=profile.profile_id,
        platform=profile.platform,
        connection_name=profile.connection_name,
        generation_id=RuntimeGenerationId("generation-2"),
    )
    ready_message = decide_mark_gateway_profile_runtime_ready(
        MarkGatewayProfileRuntimeReady(
            runtime=ready_runtime,
            message_id=MessageId("gateway-profile-ready"),
            occurred_at=OccurredAt(3.0),
        ),
        failed,
    )
    recovered = reduce_gateway_message(failed, ready_message)

    assert recovered.runtime_failure(profile.profile_id) is None
    assert recovered.ready_runtime(profile.profile_id) == ready_runtime


def test_email_connection_removal_atomically_removes_its_bindings() -> None:
    empty = InstanceGatewayState()
    owner = IMProfileOwner.instance()
    connection = EmailConnection(
        execution=_EMAIL_EXECUTION_OWNER,
        connection_id=email_connection_identity(
            owner,
            "main",
            _EMAIL_EXECUTION_OWNER,
            acquisition_id=OperationId("email-acquire"),
        ),
        owner=owner,
        name="main",
        email_address="ops@example.com",
        credential_selection=email_delivery_credentials(
            email_delivery_account("ops@example.com", owner=owner)
        ),
        acquisition_id=OperationId("email-acquire"),
    )
    registered = reduce_gateway_message(
        empty,
        decide_register_email_connection(
            RegisterEmailConnection(
                connection=connection,
                message_id=MessageId("email-connection-registered-1"),
                occurred_at=OccurredAt(1.0),
            ),
            empty,
        ),
    )
    binding = EmailBinding(
        binding_id=EmailBindingId("mail-main-inbox"),
        connection_id=connection.connection_id,
        channel="ops",
        folder="INBOX",
        owner_context_id=_EMAIL_EXECUTION_OWNER.context_id,
    )
    bound = reduce_gateway_message(
        registered,
        decide_set_email_binding(
            SetEmailBinding(
                binding=binding,
                message_id=MessageId("email-binding-set-1"),
                occurred_at=OccurredAt(2.0),
            ),
            registered,
        ),
    )

    removed = reduce_gateway_message(
        bound,
        decide_remove_email_connection(
            RemoveEmailConnection(
                connection_id=connection.connection_id,
                message_id=MessageId("email-connection-removed-1"),
                occurred_at=OccurredAt(3.0),
            ),
            bound,
        ),
    )
    assert removed.email_connections == ()
    assert removed.email_bindings == ()
