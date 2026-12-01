"""Unkeyed webhook identity must cover recorded delivery content."""

from __future__ import annotations

from pathlib import Path

import pytest
from helpers.instance_administration import open_instance_administration
from perdura.app.application_boundary import (
    BoundaryCallContext,
    BoundaryError,
    BoundarySourcePlane,
    BoundaryTraceContext,
)
from perdura.app.webhook_use_cases import WebhookUseCases
from perdura.contracts.webhooks import (
    ValidatedWebhookIngress,
    WebhookIngressRequest,
    WebhookResult,
)
from perdura.infra.runtime.instance_lifecycle import InstanceLifecycle
from perdura.kernel.actor.state import InstanceState
from perdura.kernel.instance.webhooks import (
    REGISTER_WEBHOOK_ENDPOINT,
    RegisterWebhookEndpoint,
    WebhookAuthKind,
    WebhookEndpointConfig,
    WebhookEndpointId,
)
from perdura.kernel.messaging.command import Command
from perdura.kernel.messaging.message_log import AppendReceipt
from perdura.primitive.identities import CommandId, MessageId, OccurredAt, RequestId
from returns.result import Result, Success

pytestmark = [
    pytest.mark.contract_family("runtime.events"),
    pytest.mark.no_dashboard_release_input,
]


class _FixedClockRuntime:
    """Expose the public ingress port with a deterministic Instance clock."""

    def __init__(self, runtime: InstanceLifecycle) -> None:
        self._runtime = runtime
        self.commands: list[Command] = []

    @property
    def state(self) -> InstanceState:
        return self._runtime.state

    def command_time(self) -> OccurredAt:
        return OccurredAt(20.0)

    async def submit_instance(self, command: Command) -> AppendReceipt:
        self.commands.append(command)
        return await self._runtime.submit_instance(command)


def _ingress_context() -> BoundaryCallContext:
    return BoundaryCallContext(
        request_id=RequestId("webhook-unkeyed-retry"),
        principal_id="webhook:adr-0242-endpoint",
        capabilities=frozenset({"webhook-ingress:adr-0242-endpoint"}),
        source_plane=BoundarySourcePlane.INGRESS,
        trace_context=BoundaryTraceContext(),
    )


@pytest.mark.anyio
async def test_same_unkeyed_body_with_another_event_does_not_reuse_command_identity(
    tmp_path: Path,
) -> None:
    async with open_instance_administration(tmp_path / "instance") as owner:
        endpoint_id = WebhookEndpointId("adr-0242-endpoint")
        await owner.submit_instance(
            Command(
                command_id=CommandId("register-adr-0242-endpoint"),
                name=REGISTER_WEBHOOK_ENDPOINT,
                data=RegisterWebhookEndpoint(
                    config=WebhookEndpointConfig(
                        endpoint_id=endpoint_id,
                        provider="github",
                        auth_kind=WebhookAuthKind.NONE,
                        deliver_only=True,
                    ),
                    message_id=MessageId("register-adr-0242-endpoint-fact"),
                    occurred_at=OccurredAt(1.0),
                ),
            )
        )
        runtime = _FixedClockRuntime(owner)
        request = WebhookIngressRequest(
            body=b'{"action":"created"}', headers={"content-type": "application/json"}
        )

        results: list[Result[WebhookResult, BoundaryError]] = []
        for event_name in ("issues", "pull_request", "issues"):
            results.append(
                await WebhookUseCases().ingest_authorized(
                    _ingress_context(),
                    runtime,
                    str(endpoint_id),
                    request,
                    ValidatedWebhookIngress(
                        payload={"action": "created"},
                        headers={
                            "content-type": "application/json",
                            "x-github-event": event_name,
                        },
                    ),
                )
            )

        assert len(runtime.commands) == 3
        assert runtime.commands[0].command_id != runtime.commands[1].command_id
        assert (
            runtime.commands[0].data.event_name != runtime.commands[1].data.event_name
        )
        assert runtime.commands[0].command_id == runtime.commands[2].command_id
        assert all(isinstance(result, Success) for result in results)
        assert owner.control_plane_fault is None
