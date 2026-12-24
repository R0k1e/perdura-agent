from __future__ import annotations

import pytest
from helpers.email_delivery import email_delivery_account, email_delivery_credentials
from helpers.instance_rows import instance_rows, run_command
from perdura.abi.notice.message import Message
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
    RemoveEmailBinding,
    RemoveEmailConnection,
    RemoveGatewaySession,
    SetEmailBinding,
    UpdateGatewaySession,
)
from perdura.primitive.identities import (
    ContextId,
    MessageId,
    OccurredAt,
    OperationId,
    RunId,
)
from pydantic import BaseModel


def _run(
    state: InstanceGatewayState, data: BaseModel
) -> tuple[InstanceGatewayState, tuple[Message, ...]]:
    rows, facts = run_command(instance_rows(gateways=state), data)
    return rows.gateways, facts


def _after(state: InstanceGatewayState, data: BaseModel) -> InstanceGatewayState:
    return _run(state, data)[0]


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
    with_profile, (profile_message,) = _run(
        empty,
        RegisterGatewayProfile(
            profile=profile,
            message_id=MessageId("gateway-profile-registered-1"),
            occurred_at=OccurredAt(0.5),
        ),
    )

    registration = RegisterGatewaySession(
        session=_session(),
        message_id=MessageId("gateway-session-registered-1"),
        occurred_at=OccurredAt(1.0),
    )

    registered, (registered_message,) = _run(with_profile, registration)

    assert registered.session(GatewaySessionId("feishu-main")) == _session()
    with pytest.raises(ValueError, match="unique identity"):
        _after(registered, registration)

    removal = RemoveGatewaySession(
        session_id=GatewaySessionId("feishu-main"),
        message_id=MessageId("gateway-session-removed-1"),
        occurred_at=OccurredAt(2.0),
    )
    removed = _after(registered, removal)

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

    updated, (message,) = _run(
        state,
        UpdateGatewaySession(
            session=enriched,
            message_id=MessageId("gateway-session-updated-1"),
            occurred_at=OccurredAt(1.0),
        ),
    )

    assert message.meta.name == "gateway.session_updated"
    assert GatewaySessionUpdated.model_validate(message.data).session == enriched
    assert updated.session(existing.session_id) == enriched


@pytest.mark.parametrize("retired", [False, True])
def test_a_profile_identity_is_registered_once(retired: bool) -> None:
    profile = GatewayProfile(
        profile_id=GatewayProfileId("feishu:default"),
        owner=IMProfileOwner.instance(),
        platform="feishu",
        connection_name="default",
    )
    held = profile.model_copy(update={"retired": retired})

    with pytest.raises(ValueError, match="identity must be unique"):
        _run(
            InstanceGatewayState(profiles=(held,)),
            RegisterGatewayProfile(
                profile=profile,
                message_id=MessageId("gateway-profile-registered-again"),
                occurred_at=OccurredAt(1.0),
            ),
        )


def test_im_runtime_failure_is_replayed_by_profile_identity() -> None:
    empty = InstanceGatewayState()
    profile = GatewayProfile(
        profile_id=GatewayProfileId("feishu:default"),
        owner=IMProfileOwner.instance(),
        platform="feishu",
        connection_name="default",
    )
    registered = _after(
        empty,
        RegisterGatewayProfile(
            profile=profile,
            message_id=MessageId("gateway-profile-registered"),
            occurred_at=OccurredAt(1.0),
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
    failed, (message,) = _run(
        registered,
        MarkGatewayProfileRuntimeFailed(
            failure=failure,
            message_id=MessageId("gateway-profile-failed"),
            occurred_at=OccurredAt(2.0),
        ),
    )

    assert failed.runtime_failure(profile.profile_id) == failure
    assert message.meta.name == "runtime.gateway_connection.failed"

    ready_runtime = GatewayProfileRuntimeReady(
        profile_id=profile.profile_id,
        platform=profile.platform,
        connection_name=profile.connection_name,
        generation_id=RuntimeGenerationId("generation-2"),
    )
    recovered, (ready_message,) = _run(
        failed,
        MarkGatewayProfileRuntimeReady(
            runtime=ready_runtime,
            message_id=MessageId("gateway-profile-ready"),
            occurred_at=OccurredAt(3.0),
        ),
    )

    assert recovered.runtime_failure(profile.profile_id) is None
    assert recovered.ready_runtime(profile.profile_id) == ready_runtime


def test_an_email_connection_is_removed_only_once_nothing_is_bound_to_it() -> None:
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
    registered = _after(
        empty,
        RegisterEmailConnection(
            connection=connection,
            message_id=MessageId("email-connection-registered-1"),
            occurred_at=OccurredAt(1.0),
        ),
    )
    binding = EmailBinding(
        binding_id=EmailBindingId("mail-main-inbox"),
        connection_id=connection.connection_id,
        channel="ops",
        folder="INBOX",
        owner_context_id=_EMAIL_EXECUTION_OWNER.context_id,
    )
    bound = _after(
        registered,
        SetEmailBinding(
            binding=binding,
            message_id=MessageId("email-binding-set-1"),
            occurred_at=OccurredAt(2.0),
        ),
    )

    remove = RemoveEmailConnection(
        connection_id=connection.connection_id,
        message_id=MessageId("email-connection-removed-1"),
        occurred_at=OccurredAt(4.0),
    )
    with pytest.raises(ValueError, match="live bindings"):
        _after(bound, remove)

    unbound = _after(
        bound,
        RemoveEmailBinding(
            binding_id=binding.binding_id,
            message_id=MessageId("email-binding-removed-1"),
            occurred_at=OccurredAt(3.0),
        ),
    )
    assert unbound.email_bindings == ()
    assert _after(unbound, remove).email_connections == ()
