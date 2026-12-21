"""A webhook subscription names an endpoint the instance has registered.

`events.subscribe` over `events.source.webhook(endpoint_id)` is refused at the
call when no endpoint with that id is registered, or when another Context owns
it, and the refusal names the id as a typed field. A registered endpoint
subscribes as before. All three are read from one CodeRun through the
Public HTTP run API.
"""

from __future__ import annotations

from pathlib import Path

import pytest
from helpers.context_completion import (
    RunOutcome,
    RunOutcomeStatus,
    wait_for_context_completion,
)
from helpers.http_app import open_test_http_client
from helpers.instance_administration import open_instance_administration
from helpers.queued_inference import (
    code_tool_turn,
    scripted_inference,
    written_report_return,
)
from helpers.tool_sandbox_lane_support import read_written_json_object
from helpers.webhook_endpoints import (
    register_deliver_only_webhook_endpoint,
    register_owned_webhook_endpoint,
)
from perdura.abi.plugin.events import WEBHOOK_ENDPOINT_NOT_REGISTERED
from perdura.abi.plugin.ownership import IMProfileOwner as AdmittedEndpointOwner
from perdura.abi.plugin.webhook import WebhookEndpointId
from perdura.primitive.identities import ContextId
from perdura.sdk import (
    Client,
    ContextCreateRequest,
    ContextCreateSpec,
    IdempotencyKey,
    IMProfileOwner,
    OwnerScopeKind,
)
from perdura.sdk import (
    ContextId as SDKContextId,
)
from returns.result import Success

from tools.perdura_development.scripts.validation.local_launch_contract import (
    LaunchEffect,
    local_launch_effect,
)

_ABSENT_ENDPOINT = "endpoint-nobody-registered"
_FOREIGN_ENDPOINT = "endpoint-owned-by-another-context"
_REGISTERED_ENDPOINT = "endpoint-the-instance-registered"


@local_launch_effect(
    LaunchEffect.DATA_ONLY,
    reason="Only the three fixture endpoint identifiers are inserted into a fixed subscription probe and report.",
)
def _subscription_source() -> str:
    return f"""async def subscribe(endpoint_id):
    try:
        subscription = await events.subscribe(
            source=events.source.webhook(endpoint_id),
        )
    except OperationFailure as failure:
        return {{
            "subscribed": False,
            "failure": type(failure).__name__,
            "code": str(failure.error.code),
            "expected": failure.error.expected,
            "details": failure.error.details,
        }}
    return {{"subscribed": True, "endpoint_id": subscription.source.endpoint_id}}

outcomes = {{
    "absent": await subscribe({_ABSENT_ENDPOINT!r}),
    "foreign": await subscribe({_FOREIGN_ENDPOINT!r}),
    "registered": await subscribe({_REGISTERED_ENDPOINT!r}),
}}
webhook_rows = [
    row
    for row in await events.list_subscriptions()
    if row["source"]["kind"] == "webhook"
]
subscribe_report = {{
    "outcomes": outcomes,
    "webhook_subscriptions": [
        {{"endpoint_id": row["source"]["endpoint_id"], "status": row["status"]}}
        for row in webhook_rows
    ],
}}
""" + written_report_return("subscribe_report")


def _subscribe_program():
    return code_tool_turn(
        "Subscribing to three webhook endpoints.",
        _subscription_source(),
    )


async def _admitted_endpoint_owner(
    store_root: Path, endpoint_id: str
) -> IMProfileOwner:
    """Public draft of the owner the Host admits for this committed endpoint.

    An absent Context owner is the Instance endpoint. It is not the caller
    Context, and a missing registration is not replaced with one.
    """

    async with open_instance_administration(store_root) as runtime:
        registered = runtime.state.webhooks.endpoint(WebhookEndpointId(endpoint_id))
    assert registered is not None, endpoint_id
    owner_context_id = registered.config.owner_context_id
    admitted = (
        AdmittedEndpointOwner.instance()
        if owner_context_id is None
        else AdmittedEndpointOwner.context(owner_context_id)
    )
    return IMProfileOwner(
        scope=OwnerScopeKind(admitted.scope.value),
        owner_id=admitted.owner_id,
    )


async def _run(
    client: Client, task: str, *, endpoint_owner: IMProfileOwner
) -> RunOutcome:
    result = await client.contexts.create(
        ContextCreateRequest(
            instructions=task,
            spec=ContextCreateSpec(
                model_id="fake-model",
                mcp_servers=(),
                # A permission-rule draft is not a creation field. A stored rule does not grant or deny.
            ),
        ),
        idempotency_key=IdempotencyKey(f"run:{task}"),
    )
    assert isinstance(result, Success), result
    completed = await wait_for_context_completion(
        client, SDKContextId(result.unwrap().context_id)
    )
    assert isinstance(completed, Success), completed
    return completed.unwrap()


@pytest.mark.anyio
async def test_only_a_registered_endpoint_this_context_may_use_is_subscribed(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setenv("PERDURA_EXPERIMENTAL_ASYNC_RUNTIME", "1")
    store_root = tmp_path / "instance"
    async with scripted_inference(store_root, monkeypatch, (_subscribe_program(),)):
        await register_deliver_only_webhook_endpoint(store_root, _REGISTERED_ENDPOINT)
        await register_owned_webhook_endpoint(
            store_root,
            _FOREIGN_ENDPOINT,
            owner_context_id=ContextId("context-someone-else"),
            name="orders",
        )
        endpoint_owner = await _admitted_endpoint_owner(
            store_root, _REGISTERED_ENDPOINT
        )
        async with open_test_http_client(store_root) as client:
            run = await _run(
                client,
                "subscribe to three webhook endpoints",
                endpoint_owner=endpoint_owner,
            )

            assert run.status is RunOutcomeStatus.RETURNED, run.error

            report = await read_written_json_object(
                store_root,
                run.context_id,
                context="webhook subscriptions",
            )

    outcomes = report["outcomes"]
    assert isinstance(outcomes, dict)
    for facet, endpoint_id in (
        ("absent", _ABSENT_ENDPOINT),
        ("foreign", _FOREIGN_ENDPOINT),
    ):
        refused = outcomes[facet]
        assert isinstance(refused, dict)
        assert refused["subscribed"] is False, (facet, refused)
        assert refused["failure"] == "OperationFailed", (facet, refused)
        assert refused["code"] == WEBHOOK_ENDPOINT_NOT_REGISTERED, (facet, refused)
        assert refused["expected"] is True, (facet, refused)
        details = refused["details"]
        assert isinstance(details, dict)
        assert details["endpoint_id"] == endpoint_id, (facet, refused)
    assert outcomes["registered"] == {
        "subscribed": True,
        "endpoint_id": _REGISTERED_ENDPOINT,
    }, "a registered endpoint is subscribed"
    # The refused calls registered nothing: only the admitted subscription is
    # listed, so none that could never fire is left active.
    assert report["webhook_subscriptions"] == [
        {"endpoint_id": _REGISTERED_ENDPOINT, "status": "active"}
    ]


pytestmark = pytest.mark.contract_family("runtime.events")
