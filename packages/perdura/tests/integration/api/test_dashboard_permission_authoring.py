"""A stored permission rule does not open or close a network endpoint.

Network on is inside the sandbox. Network off with approval never refuses,
and an always-allow entry for that endpoint permits it. The dashboard rule
editor is not that authority.
"""

from contextlib import asynccontextmanager
from pathlib import Path

import httpx
import pytest
from helpers.context_view import view_context
from helpers.host_state import host_server_state
from helpers.http_app import create_test_http_app, http_app_token
from helpers.streaming_origin import EchoOrigin
from perdura.abi.execution.network import NetworkDestinationRequirement
from perdura.abi.execution.sandbox_policy import (
    AlwaysAllowEntry,
    ApprovalPolicy,
    EscalationKind,
)
from perdura.abi.plugin.host_egress import NetworkEgressDenied
from perdura.abi.plugin.network_permission import network_endpoint_requirement
from perdura.abi.plugin.permission import (
    NetworkNamespace,
    ObjectPermissionRuleDraft,
    PermissionDeniedError,
    PermissionLevel,
    PermissionRuleLifetime,
    PermissionRulesDraft,
    PermissionUnavailableError,
    PermissionUnavailableReason,
)
from perdura.app.context_live_permissions import ContextLivePermissions
from perdura.contracts.dashboard.context_permissions import (
    DashboardContextPermissionsView,
)
from perdura.contracts.dashboard.contexts import DashboardPersonalContextView
from perdura.infra.runtime.sandbox import network_egress
from perdura.infra.runtime.sandbox.network_egress import TaskEgressAuthority
from perdura.kernel.context.resolution import ContextLineage
from perdura.kernel.instance.rows import LOCAL_INSTANCE_ID
from perdura.primitive.identities import ContextId

pytestmark = pytest.mark.anyio


async def _personal_context_permissions(client):
    personal_response = await client.get("/ui-api/v1/personal-context")
    assert personal_response.status_code == 200, personal_response.text
    personal = DashboardPersonalContextView.model_validate(personal_response.json())
    response = await client.get(
        f"/ui-api/v1/contexts/{personal.context_id}/permissions"
    )
    assert response.status_code == 200, response.text
    return personal.context_id, DashboardContextPermissionsView.model_validate(
        response.json()
    )


def _draft(current, *additions):
    return PermissionRulesDraft(
        rules=(
            *(
                ObjectPermissionRuleDraft(
                    id=rule.id,
                    object=rule.object,
                    level=rule.level,
                    lifetime=rule.lifetime,
                )
                for rule in current.local_permissions.rules
            ),
            *additions,
        )
    )


async def _patch(client, owner, current, draft, key):
    return await client.patch(
        f"/ui-api/v1/contexts/{owner}/permissions",
        headers={"Idempotency-Key": key},
        json={
            "expected_revision": current.revision,
            "permissions": draft.model_dump(mode="json"),
        },
    )


class _CurrentLineage:
    def __init__(
        self,
        runtime,
        *,
        network: bool = True,
        approval: ApprovalPolicy = ApprovalPolicy.ON_REQUEST,
        always_allow: tuple[AlwaysAllowEntry, ...] = (),
    ):
        self.runtime = runtime
        self.network = network
        self.approval = approval
        self.always_allow = always_allow

    async def lineage(self, context_id: ContextId) -> ContextLineage:
        nodes = []
        while context_id is not None:
            record = (await view_context(self.runtime, context_id)).record
            nodes.append(record)
            context_id = record.parent_context_id
        return ContextLineage(
            nodes=tuple(reversed(nodes)),
            network=self.network,
            approval=self.approval,
            always_allow=self.always_allow,
        )


class _CurrentPolicyAdmission:
    """The real resolver without a Step or an operator interaction owner."""

    def __init__(self, live: ContextLivePermissions):
        self.live = live

    async def require_permissions(self, requirements, *, reason, ownership=()):
        decision = await self.live.resolve(requirements, ownership=ownership)
        if decision.denied:
            raise PermissionDeniedError(decision.denied)
        if decision.missing:
            raise PermissionUnavailableError(
                decision.missing, reason=PermissionUnavailableReason.SOURCE_NOT_LIVE
            )


async def test_an_address_rule_is_refused_and_always_allow_decides(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
):
    contacts = []
    actual_connect = network_egress.connect_tcp

    @asynccontextmanager
    async def recording_connect(addresses, port, *, policy, proxy=None):
        contacts.append((addresses, port))
        async with actual_connect(
            addresses, port, policy=policy, proxy=proxy
        ) as stream:
            yield stream

    monkeypatch.setattr(network_egress, "connect_tcp", recording_connect)
    app = create_test_http_app(tmp_path / "instance")
    with EchoOrigin() as echo:
        destination = NetworkDestinationRequirement(host=echo.host, port=echo.port)
        requirement = network_endpoint_requirement(
            destination,
            instance_id=LOCAL_INSTANCE_ID,
            namespace=NetworkNamespace.TASK,
            level=PermissionLevel.READ_WRITE,
        )
        async with app.router.lifespan_context(app):
            async with httpx.AsyncClient(
                base_url="http://perdura.test",
                transport=httpx.ASGITransport(app=app),
                headers={"Authorization": f"Bearer {http_app_token(app)}"},
            ) as client:
                owner, current = await _personal_context_permissions(client)
                runtime = host_server_state(app).services.runtime
                open_network = TaskEgressAuthority(
                    admission=_CurrentPolicyAdmission(
                        ContextLivePermissions(owner, _CurrentLineage(runtime))
                    ),
                )
                async with open_network.open_tcp(destination) as stream:
                    await stream.send(b"inside")
                    await stream.send_eof()
                    assert await stream.receive() == b"inside"
                denial = ObjectPermissionRuleDraft(
                    object=requirement.object,
                    level=PermissionLevel.NONE,
                    lifetime=PermissionRuleLifetime.CONTINUING,
                )
                denied = await _patch(
                    client,
                    owner,
                    current,
                    _draft(current, denial),
                    "address-none",
                )
                assert denied.status_code == 400, denied.text
                assert (
                    "A rule cannot block or allow this: "
                    f"task endpoint {echo.host}:{echo.port}. Set the sandbox mode"
                ) in denied.text
                assert await _personal_context_permissions(client) == (owner, current)
                async with open_network.open_tcp(destination) as stream:
                    await stream.send(b"still-inside")
                    await stream.send_eof()
                    assert await stream.receive() == b"still-inside"
                other = NetworkDestinationRequirement(
                    host=echo.host, port=1 if echo.port != 1 else 2
                )
                assert await open_network.authorize(other) is None
                assert len(contacts) == 2
                closed = TaskEgressAuthority(
                    admission=_CurrentPolicyAdmission(
                        ContextLivePermissions(
                            owner,
                            _CurrentLineage(
                                runtime,
                                network=False,
                                approval=ApprovalPolicy.NEVER,
                            ),
                        )
                    ),
                )
                with pytest.raises(NetworkEgressDenied) as refusal:
                    await closed.authorize(destination)
                assert refusal.value.refusal is not None
                assert isinstance(
                    refusal.value.refusal.to_exception(), PermissionDeniedError
                )
                permitted = TaskEgressAuthority(
                    admission=_CurrentPolicyAdmission(
                        ContextLivePermissions(
                            owner,
                            _CurrentLineage(
                                runtime,
                                network=False,
                                approval=ApprovalPolicy.NEVER,
                                always_allow=(
                                    AlwaysAllowEntry(
                                        kind=EscalationKind.NETWORK,
                                        target=f"{echo.host}:{echo.port}",
                                    ),
                                ),
                            ),
                        )
                    ),
                )
                assert await permitted.authorize(destination) is None
                with pytest.raises(NetworkEgressDenied):
                    await permitted.authorize(other)
                assert len(contacts) == 2
