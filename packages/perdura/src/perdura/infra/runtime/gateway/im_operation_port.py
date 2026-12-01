"""Production IM operations over setup coordination and live transport control."""

from __future__ import annotations

from collections.abc import AsyncIterator, Mapping
from pathlib import Path
from typing import Protocol

from perdura.abi.json import JsonObject
from perdura.abi.plugin.gateway import (
    GatewayProfile,
    GatewayProfileId,
    GatewaySetupSessionPort,
    GatewaySpecSource,
    IMAccountPermissionIdentity,
    IMDirectConversation,
    IMOperationPort,
    IMSetupSessionStartRequest,
    IMSetupSessionStatus,
)
from perdura.abi.plugin.im_profile import IMPluginProfileConfig
from perdura.abi.plugin.interaction import Interaction
from perdura.abi.plugin.ownership import IMProfileOwner
from perdura.primitive.identities import EndpointId, OperationId


class IMTransportControlPort(Protocol):
    def bound_account_permission_identity(
        self, *, profile_id: GatewayProfileId, owner: IMProfileOwner
    ) -> IMAccountPermissionIdentity: ...

    def require_interaction_supported(
        self,
        *,
        endpoint_id: EndpointId,
        interaction: Interaction,
    ) -> None: ...

    async def connect(self, profile: GatewayProfile) -> None: ...

    async def disconnect(self, *, platform: str, name: str) -> JsonObject: ...

    async def greet_setup_person(
        self, *, platform: str, name: str, person: str, text: str
    ) -> IMDirectConversation | None: ...


class CoordinatedIMOperationPort(IMOperationPort):
    def __init__(
        self,
        *,
        setup: GatewaySetupSessionPort,
        transport: IMTransportControlPort,
        gateway_specs: GatewaySpecSource,
    ) -> None:
        self._gateway_specs = gateway_specs
        self._setup = setup
        self._transport = transport

    def bound_account_permission_identity(
        self, *, profile_id: GatewayProfileId, owner: IMProfileOwner
    ) -> IMAccountPermissionIdentity:
        return self._transport.bound_account_permission_identity(
            profile_id=profile_id, owner=owner
        )

    def account_permission_identity(
        self,
        *,
        platform: str,
        profile: IMPluginProfileConfig,
        secrets: Mapping[str, str],
    ) -> IMAccountPermissionIdentity:
        spec = self._gateway_specs.require_gateway_spec(platform)
        if spec.permission_identity is None:
            raise ValueError("IM provider has no canonical account identity contract")
        return spec.permission_identity(profile, secrets)

    def require_interaction_supported(
        self,
        *,
        endpoint_id: EndpointId,
        interaction: Interaction,
    ) -> None:
        self._transport.require_interaction_supported(
            endpoint_id=endpoint_id,
            interaction=interaction,
        )

    async def disconnect(self, *, platform: str, name: str) -> JsonObject:
        return await self._transport.disconnect(platform=platform, name=name)

    async def greet_setup_person(
        self, *, platform: str, name: str, person: str, text: str
    ) -> IMDirectConversation | None:
        return await self._transport.greet_setup_person(
            platform=platform, name=name, person=person, text=text
        )

    async def reserve_setup_session(
        self,
        request: IMSetupSessionStartRequest,
        *,
        owner_private_root: str | None,
    ) -> IMSetupSessionStatus:
        return await self._setup.reserve_setup_session(
            request,
            owner_private_root=_private_root(owner_private_root),
        )

    async def start_setup_session(
        self,
        session_id: str,
        lifecycle_operation_id: OperationId,
        *,
        owner_private_root: str | None,
    ) -> IMSetupSessionStatus:
        del owner_private_root
        return await self._setup.start_setup_session(
            session_id,
            lifecycle_operation_id,
        )

    async def reserve_setup_refresh(
        self,
        session_id: str,
        owner: IMProfileOwner,
        *,
        owner_private_root: str | None,
    ) -> IMSetupSessionStatus:
        return await self._setup.reserve_setup_refresh(
            session_id,
            owner,
            owner_private_root=_private_root(owner_private_root),
        )

    async def start_setup_refresh(
        self,
        session_id: str,
        lifecycle_operation_id: OperationId,
        *,
        owner_private_root: str | None,
    ) -> IMSetupSessionStatus:
        del owner_private_root
        return await self._setup.start_setup_refresh(
            session_id,
            lifecycle_operation_id,
        )

    def watch_setup_session(
        self, session_id: str
    ) -> AsyncIterator[IMSetupSessionStatus]:
        return self._setup.watch_gateway_session(session_id)

    def cancel_setup_session(self, session_id: str) -> IMSetupSessionStatus:
        return self._setup.cancel_gateway_session(session_id)

    async def cancel_setup_session_and_wait(
        self, session_id: str
    ) -> IMSetupSessionStatus:
        return await self._setup.cancel_gateway_session_and_wait(session_id)

    def get_setup_session(self, session_id: str) -> IMSetupSessionStatus:
        return self._setup.get_gateway_session(session_id)

    def get_setup_session_owner(self, session_id: str) -> IMProfileOwner:
        return self._setup.get_setup_session_owner(session_id)


def _private_root(owner_private_root: str | None) -> Path | None:
    return Path(owner_private_root) if owner_private_root is not None else None


__all__ = [
    "CoordinatedIMOperationPort",
    "IMTransportControlPort",
]
