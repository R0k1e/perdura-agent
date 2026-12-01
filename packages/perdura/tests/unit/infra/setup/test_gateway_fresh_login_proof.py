"""Only the credential bytes authenticated by a provider can avoid verification."""

from collections.abc import AsyncIterator, Mapping
from enum import StrEnum
from pathlib import Path
from unittest.mock import AsyncMock, MagicMock

import pytest
from helpers.held_loop_clock import settle_without_elapsed_time
from perdura.abi.plugin.delivery import DeliveryPolicy
from perdura.abi.plugin.gateway import (
    IMAccountPermissionIdentity,
    IMConnectivityLevel,
    IMConnectivityProof,
    IMInteractiveLoginEvent,
    IMInteractiveLoginEventKind,
    IMProviderSpec,
    IMSetupField,
    IMSetupMode,
    IMSetupSessionStartRequest,
    IMSetupSessionState,
    IMSetupSessionStatus,
)
from perdura.abi.plugin.im_profile import IMPluginProfileConfig
from perdura.abi.plugin.ownership import IMProfileOwner, OwnerScopeKind
from perdura.app.messaging_credential_admission import VerifiedMessagingProfile
from perdura.app.plugin_host.registry import PluginRegistry
from perdura.app.setup_dashboard_service import IMProfileSnapshot
from perdura.infra.setup.gateway_sessions import (
    GatewaySetupConfigurationPort,
    GatewaySetupCoordinator,
    GatewaySetupSessionRegistry,
)
from returns.result import Failure, Result, Success


class Verification(StrEnum):
    REJECT = "reject"
    CREDENTIAL_ONLY = "credential_only"
    EXACT_IDENTITY = "exact_identity"


@pytest.mark.anyio
@pytest.mark.parametrize(
    ("transformed", "verification"),
    (
        pytest.param(False, Verification.REJECT, id="unchanged"),
        pytest.param(True, Verification.REJECT, id="changed-rejected"),
        pytest.param(True, Verification.CREDENTIAL_ONLY, id="changed-credential-only"),
        pytest.param(True, Verification.EXACT_IDENTITY, id="changed-identity-verified"),
    ),
)
async def test_a_fresh_login_proof_cannot_authenticate_changed_credential_bytes(
    tmp_path: Path, transformed: bool, verification: Verification
) -> None:
    owner = IMProfileOwner.instance()
    token = "isolated-proof-value"
    returned_token = f" {token} " if transformed else token
    identity = IMAccountPermissionIdentity(
        principal="isolated-account", service="https://isolated.example.test"
    )
    verified_tokens: list[object] = []

    def account_identity(
        profile: IMPluginProfileConfig, secrets: Mapping[str, str]
    ) -> IMAccountPermissionIdentity:
        del secrets
        return IMAccountPermissionIdentity(
            principal=profile.fields["account_id"], service=identity.service
        )

    async def login(
        name: str, fields: dict[str, object], instance_dir: str
    ) -> AsyncIterator[IMInteractiveLoginEvent]:
        del name, fields, instance_dir
        yield IMInteractiveLoginEvent(
            kind=IMInteractiveLoginEventKind.CREDENTIALS_READY,
            fields={"account_id": identity.principal, "token": returned_token},
            account_identity=identity,
            authenticated_credential_fields=("token",),
        )

    async def verify(
        fields: dict[str, object],
    ) -> Result[IMConnectivityProof, str]:
        verified_tokens.append(fields["token"])
        if verification is Verification.REJECT:
            return Failure("The provider refuses the changed credential")
        return Success(
            IMConnectivityProof(
                level=IMConnectivityLevel.CREDENTIAL_VALID,
                summary="The provider accepts the supplied credential",
                account_identity=(
                    identity if verification is Verification.EXACT_IDENTITY else None
                ),
                authenticated_credential_fields=(
                    ("token",) if verification is Verification.EXACT_IDENTITY else ()
                ),
            )
        )

    registry = PluginRegistry()
    registry.gateway_providers["isolated"] = IMProviderSpec(
        platform="isolated",
        supported_owner_scopes=frozenset({OwnerScopeKind.INSTANCE}),
        setup_mode=IMSetupMode.QR,
        setup_fields=(IMSetupField(key="token", label="Token", secret=True),),
        connect_tool_name="connect",
        connect_description="Connect the isolated provider",
        connect_signature="connect()",
        delivery_policy=DeliveryPolicy(
            timeout_seconds=5, max_attempts=1, backoff_seconds=()
        ),
        permission_identity=account_identity,
        needs_interactive_login=lambda _fields: True,
        run_setup_session=login,
        verify_connectivity=verify,
    )
    configuration = MagicMock(spec=GatewaySetupConfigurationPort)
    configuration.instance_dir = tmp_path
    configuration.read_secret_values.return_value = {}
    configuration.resolve_secret_value.return_value = None
    configuration.im_profile_snapshot = AsyncMock(return_value=None)
    configuration.upsert_im_profile = AsyncMock(
        return_value=IMProfileSnapshot(
            owner=owner, platform="isolated", name="main", enabled=True, configured=True
        )
    )
    coordinator = GatewaySetupCoordinator(
        configuration, registry, GatewaySetupSessionRegistry()
    )

    async def finish() -> IMSetupSessionStatus:
        initial = await coordinator.start_gateway_session(
            IMSetupSessionStartRequest(
                platform="isolated", name="main", owner=owner, fields={}
            )
        )
        final = initial
        async for status in coordinator.watch_gateway_session(initial.session_id):
            final = status
        return final

    final = await settle_without_elapsed_time(finish())
    assert verified_tokens == ([token] if transformed else [])
    if transformed and verification is Verification.REJECT:
        assert final.state is IMSetupSessionState.FAILED
        configuration.upsert_im_profile.assert_not_awaited()
    else:
        assert final.state is IMSetupSessionState.COMPLETED
        configuration.upsert_im_profile.assert_awaited_once()
        proof = configuration.upsert_im_profile.await_args.kwargs[
            "authenticated_profile"
        ]
        if transformed and verification is Verification.CREDENTIAL_ONLY:
            assert proof is None
        else:
            assert isinstance(proof, VerifiedMessagingProfile)
            assert proof.account_identity == identity.principal
            assert proof.service_identity == identity.service
            assert dict(proof.verified_fields)["token"] == token
