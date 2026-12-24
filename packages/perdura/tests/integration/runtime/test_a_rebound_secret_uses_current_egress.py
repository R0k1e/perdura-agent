"""An operator rebound name is usable only through its exact current authority.

The rebound binding is the Context's own, so its read is an owned default: the
only card names the endpoint, and an explicit none on the exact current binding
still refuses before HTTP.
"""

import json
from pathlib import Path

import httpx
import pytest
from helpers.host_context_observation import wait_for_context_state
from helpers.host_state import host_server_state
from helpers.http_app import create_test_http_app, http_app_token
from helpers.queued_inference import execute_python_turn, scripted_inference
from helpers.tool_sandbox_lane_support import (
    create_agent_context,
)
from helpers.wire_recording_origin import WireRecordingOrigin
from perdura.abi.execution.process_boundary import SandboxMode
from perdura.abi.execution.run_phase import RunPhase
from perdura.abi.execution.syscall import OperationPhase
from perdura.abi.plugin.interaction_protocol import ApprovalRequest
from perdura.kernel.communication.models import InteractionRequestContent
from perdura.kernel.context.inference_reading import inference_read_facts
from perdura.kernel.context.state import ContextState
from perdura.primitive.idempotency import IdempotencyKey
from perdura.sdk import (
    ChannelId,
    Client,
    ContextId,
    MessageRequest,
)
from returns.result import Success

from tools.perdura_development.scripts.validation.local_launch_contract import (
    LaunchEffect,
    local_launch_effect,
)

pytestmark = pytest.mark.contract_family("runtime.execution")
_NAME = "argument-only-token"
_OLD_VALUE = "isolated-old-egress-value"
_NEW_VALUE = "isolated-rebound-egress-value"


@local_launch_effect(
    LaunchEffect.PREPARED_RUNTIME,
    reason="Emit fixed prepared Agent code that consumes an actual opaque reference and calls the allocated loopback HTTP origin; no environment acquisition occurs.",
)
def _probe(url):
    return execute_python_turn(
        "Use the listed current opaque reference at its HTTP boundary.",
        f"""from perdura.abi.execution.syscall import OperationFailure
rows = await workspace.secrets.list()
reference = next((row["reference"] for row in rows if row["name"] == {_NAME!r}
                 and row["origin"]["context_id"] == me.context_id), None)
if reference is not None:
    try:
        request = web.request("POST", {url!r}, headers={{"X-Synthetic-Token": reference}})
        result = await request
    except OperationFailure:
        pass
""",
    )


async def _decide_secret(http, context_id, decision, key, *, value=None):
    settings = await http.get(f"/ui-api/v1/contexts/{context_id}/settings")
    assert settings.status_code == 200, settings.text
    body = {"expected_revision": settings.json()["revision"], "decision": decision}
    if value is not None:
        body["value"] = value
    changed = await http.patch(
        f"/ui-api/v1/contexts/{context_id}/secrets/{_NAME}",
        headers={"Idempotency-Key": key},
        json=body,
    )
    assert changed.status_code == 200, changed.text


async def _call(client, host, created, number, *, send=True):
    runtime = host.services.runtime
    if send:
        sent = await client.channels.send_message(
            ContextId(created.context_id),
            ChannelId(created.channel_id),
            MessageRequest(message=f"Probe the configured binding ({number})."),
            idempotency_key=IdempotencyKey(f"secret-egress-probe-{number}"),
        )
        assert isinstance(sent, Success), sent

    def finished(state: ContextState):
        calls = tuple(
            record
            for record in state.operations.operations
            if record.request.name == "web.request_start"
        )
        return (
            len(calls) == number
            and all(record.phase is OperationPhase.SETTLED for record in calls)
            and _idle(state)
        )

    await wait_for_context_state(
        host,
        context_id=created.context_id,
        predicate=finished,
        what="the exact new Web call to settle",
    )
    return await runtime.snapshot(created.context_id)


def _idle(state: ContextState) -> bool:
    """Whether every admitted inference ended and no code waits to run."""
    return (
        bool(state.code_runs.admissions)
        and state.code_runs.active_inference() is None
        and not state.code_runs.pending
    )


def _ended_inferences(state: ContextState) -> int:
    return sum(
        1 for fact in inference_read_facts(state) if fact.phase is RunPhase.SUCCEEDED
    )


@pytest.mark.anyio
@local_launch_effect(
    LaunchEffect.PREPARED_RUNTIME,
    reason="The real Host runs fixed Agent turns under its prepared sandbox against a temporary HTTP origin, with operator secret edits and approval replies; no installer executes.",
)
async def test_rebound_argument_reference_requires_its_current_secret_and_endpoint_before_http(
    tmp_path: Path, monkeypatch
):
    root = tmp_path / "instance"
    with WireRecordingOrigin() as origin:
        turns = (
            "Waiting for the operator to configure the synthetic binding.",
            _probe(origin.url("/probe")),
            "Probed.",
            _probe(origin.url("/probe")),
            "Probed.",
        )
        async with scripted_inference(root, monkeypatch, turns):
            app = create_test_http_app(root)
            async with app.router.lifespan_context(app):
                host = host_server_state(app)
                runtime = host.services.runtime
                transport = httpx.ASGITransport(app=app)
                async with (
                    Client.connect(
                        "http://perdura.test",
                        transport=transport,
                        token=http_app_token(app),
                    ) as client,
                    httpx.AsyncClient(
                        base_url="http://perdura.test",
                        transport=transport,
                        headers={"Authorization": f"Bearer {http_app_token(app)}"},
                    ) as operator,
                ):
                    created = await create_agent_context(
                        client,
                        "Exercise a rebound synthetic reference",
                        sandbox=SandboxMode.WORKSPACE_WRITE,
                    )
                    await wait_for_context_state(
                        host,
                        context_id=created.context_id,
                        predicate=_idle,
                        what="the opening inference to end before operator edits",
                    )
                    await _decide_secret(
                        operator,
                        created.context_id,
                        "bind",
                        "bind-old",
                        value=_OLD_VALUE,
                    )
                    old = await runtime.snapshot(created.context_id)
                    old_binding = next(
                        item
                        for item in old.record.declarations.secret_bindings
                        if item.name == _NAME
                    )
                    await _decide_secret(
                        operator, created.context_id, "inherit", "remove-old"
                    )
                    await _decide_secret(
                        operator,
                        created.context_id,
                        "bind",
                        "bind-new",
                        value=_NEW_VALUE,
                    )
                    rebound = await runtime.snapshot(created.context_id)
                    new_binding = next(
                        item
                        for item in rebound.record.declarations.secret_bindings
                        if item.name == _NAME
                    )
                    assert new_binding.binding_identity != old_binding.binding_identity

                    admitted = await _call(client, host, created, 1)
                    (request,) = origin.requests_for("/probe")
                    assert dict(request.headers)["x-synthetic-token"] == _NEW_VALUE
                    assert _OLD_VALUE not in json.dumps(dict(request.headers))
                    assert _NEW_VALUE not in admitted.model_dump_json()
                    assert not any(
                        isinstance(message.content, InteractionRequestContent)
                        and isinstance(message.content.request, ApprovalRequest)
                        for message in admitted.communication.all_messages()
                    )
                    await _decide_secret(
                        operator, created.context_id, "inherit", "remove-current"
                    )
                    sent = await client.channels.send_message(
                        ContextId(created.context_id),
                        ChannelId(created.channel_id),
                        MessageRequest(message="Probe after removing the binding."),
                        idempotency_key=IdempotencyKey("removed-secret-probe"),
                    )
                    assert isinstance(sent, Success), sent
                    final = await wait_for_context_state(
                        host,
                        context_id=created.context_id,
                        predicate=lambda state: _ended_inferences(state) >= 3
                        and _idle(state),
                        what="the removed binding to stay unavailable without an HTTP request",
                    )
                    assert len(origin.requests_for("/probe")) == 1
                    assert _NEW_VALUE not in final.model_dump_json()
                    assert (
                        sum(
                            1
                            for message in final.communication.all_messages()
                            if isinstance(message.content, InteractionRequestContent)
                            and isinstance(message.content.request, ApprovalRequest)
                        )
                        == 0
                    )
