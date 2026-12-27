"""An Agent registers, lists, and removes the webhook endpoint it listens on."""

from __future__ import annotations

import hashlib
import hmac
import json
from collections.abc import AsyncIterator, Awaitable, Callable
from contextlib import asynccontextmanager
from pathlib import Path

import anyio
import httpx
import pytest
from helpers.config_service import build_test_secret_backend
from helpers.context_completion import (
    wait_for_store_completion,
)
from helpers.context_view import ContextView, view_context
from helpers.conversation_runs import answered
from helpers.host_context_observation import wait_for_context_state
from helpers.host_state import host_server_state
from helpers.http_app import create_test_http_app, http_app_token
from helpers.instance_administration import open_instance_administration
from helpers.queued_inference import (
    QueuedInferenceServer,
    code_tool_turn,
    scripted_inference,
    written_report_return,
)
from helpers.runtime_budgets import (
    FILE_NOTIFICATION_BACKSTOP_SECONDS,
    RUNTIME_OBSERVATION_BUDGET_SECONDS,
)
from helpers.stored_secret import stored_secret
from helpers.tool_sandbox_lane_support import (
    create_agent_context,
    execute_agent_program,
    patch_context_permission_rules,
    read_written_json_object,
)
from perdura.abi.execution.agent_failure import TOOL_ARGUMENT_INVALID
from perdura.abi.execution.run_phase import RunPhase
from perdura.abi.json import JsonObject
from perdura.abi.plugin.events import (
    WEBHOOK_ENDPOINT_NOT_REGISTERED,
    WebhookEventSource,
)
from perdura.abi.plugin.interaction_protocol import ApprovalRequest
from perdura.abi.plugin.ownership import IMProfileOwner
from perdura.abi.plugin.permission import (
    ObjectPermissionRuleDraft,
    PermissionRuleLifetime,
    PermissionRulesDraft,
    WebhookEndpointPermissionObject,
)
from perdura.abi.plugin.secret_binding_permission import secret_binding_object
from perdura.abi.plugin.webhook import (
    WEBHOOK_ENDPOINT_NOT_FOUND,
    WebhookEndpointId,
)
from perdura.app.secret_operations import SecretBindingKey, SecretBindingOwnerKind
from perdura.infra.persistence.security.secrets.operation_backend import (
    SecretOperationBackend,
)
from perdura.infra.runtime.instance_lifecycle import InstanceLifecycle
from perdura.kernel.communication.models import InteractionRequestContent
from perdura.kernel.context.code_run_state import CodeRunOutcome, InferencePhase
from perdura.kernel.context.security_commands import ContextSecretChanged
from perdura.kernel.instance.rows import LOCAL_INSTANCE_ID
from perdura.kernel.instance.webhooks import (
    RECEIVE_WEBHOOK_DELIVERY,
    REGISTER_WEBHOOK_ENDPOINT,
    ReceiveWebhookDelivery,
    RegisterWebhookEndpoint,
    WebhookEndpointRegistered,
)
from perdura.kernel.messaging.command import Command
from perdura.primitive.identities import (
    CommandId,
    ContextId,
    MessageId,
)
from perdura.sdk import (
    ChannelId,
    Client,
    ContextCreated,
    IdempotencyKey,
    MessageRequest,
)
from perdura.sdk import ContextId as SDKContextId
from perdura.sdk._generated.models import (
    OwnerScopeKind,
    PermissionLevel,
)
from returns.result import Success

from tools.perdura_development.scripts.validation.local_launch_contract import (
    LaunchEffect,
    local_launch_effect,
)

_PUBLIC_BASE = "https://hooks.example.com"
_PROPOSED_ENDPOINT_ID = "orders-proposal"
_INSTANCE_OVERLAY = f"public_base_url: {_PUBLIC_BASE}\n"


def _hmac_header(body: bytes, secret: str) -> str:
    return hmac.new(secret.encode("utf-8"), body, hashlib.sha256).hexdigest()


@local_launch_effect(
    LaunchEffect.DATA_ONLY,
    reason="The registration program and its fixed replay extension call fixture webhook operations and write a report.",
)
def _registration_source(extra: str) -> str:
    return (
        """try:
    endpoint = await events.webhook.register("orders", endpoint_id="orders-proposal")
except OperationFailure as failure:
    report = {
        "registered": False,
        "failure": type(failure).__name__,
        "code": str(failure.error.code),
        "expected": failure.error.expected,
        "details": failure.error.details,
        "requestable": failure.error.details.get("requestable_permissions") or [],
        "listed": await events.webhook.list(),
    }
else:
    listed = await events.webhook.list()
    report = {
        "registered": True,
        "endpoint": endpoint,
        "listed": listed,
    }
"""
        + extra
        + written_report_return()
    )


@local_launch_effect(
    LaunchEffect.DATA_ONLY,
    reason="The fixed program registers and subscribes to a fixture webhook and writes its report.",
)
def _registration_subscription_source() -> str:
    return """endpoint = await events.webhook.register("orders", endpoint_id="orders-proposal")
subscription = await events.subscribe(
    source=events.source.webhook(endpoint["endpoint_id"]),
)
listed = await events.webhook.list()
report = {
    "endpoint": endpoint,
    "listed": listed,
    "subscription_id": subscription.subscription_id,
}
""" + written_report_return()


@local_launch_effect(
    LaunchEffect.DATA_ONLY,
    reason="The fixed program probes a plaintext-secret refusal, registers a fixture webhook and writes the subscription report.",
)
def _registration_park_source() -> str:
    return """try:
    await events.webhook.register("plain", secret="visible-secret")  # pragma: allowlist secret
except OperationFailure as failure:
    plaintext_failure = str(failure.error.code)
else:
    plaintext_failure = None
endpoint = await events.webhook.register("orders", endpoint_id="orders-proposal")
subscription = await events.subscribe(
    source=events.source.webhook(endpoint["endpoint_id"]),
)
listed = await events.webhook.list()
report = {
    "plaintext_failure": plaintext_failure,
    "endpoint": endpoint,
    "listed": listed,
    "subscription_id": subscription.subscription_id,
}
""" + written_report_return()


@local_launch_effect(
    LaunchEffect.DATA_ONLY,
    reason="The fixed retry program calls the fixture webhook register operation and writes its refusal report.",
)
def _registration_retry_source() -> str:
    return """try:
    await events.webhook.register("orders", endpoint_id="orders-proposal")
except OperationFailure as failure:
    report = {"code": str(failure.error.code), "details": failure.error.details}
else:
    report = {"replayed": True}
""" + written_report_return()


@local_launch_effect(
    LaunchEffect.DATA_ONLY,
    reason="The fixed removal program tries the existing webhook credential lifetime and writes the report.",
)
def _removal_source() -> str:
    return """if report["registered"]:
    await events.webhook.remove(proposed_id)
    try:
        await events.webhook.register("orders", endpoint_id=proposed_id)
    except OperationFailure as failure:
        report["spent_type"] = failure.error.details.get("exception_type")
    else:
        report["spent_type"] = None
    report["after_removal"] = await events.webhook.list()
""" + written_report_return()


@local_launch_effect(
    LaunchEffect.DATA_ONLY,
    reason="Only a fixture-owned webhook identifier is inserted into the fixed cross-Context list, subscribe and remove refusal probe.",
)
def _foreign_probe_source(endpoint_id: str) -> str:
    return f"""
async def refused(call):
    try:
        await call()
        return {{"code": None}}
    except OperationFailure as failure:
        return {{
            "code": str(failure.error.code),
            "details": failure.error.details,
        }}

report = {{
    "listed": await events.webhook.list(),
    "subscribe": await refused(lambda: events.subscribe(
        source=events.source.webhook({endpoint_id!r}),
    )),
    "unknown": await refused(lambda: events.webhook.remove("wh-nobody")),
    "foreign": await refused(lambda: events.webhook.remove({endpoint_id!r})),
}}
""" + written_report_return()


def _register_program(*, extra: str = "") -> object:
    return code_tool_turn(
        "Registering a webhook endpoint.",
        _registration_source(extra),
    )


def _register_and_subscribe_program() -> object:
    return code_tool_turn(
        "Registering a webhook endpoint and subscribing to it.",
        _registration_subscription_source(),
    )


def _register_subscribe_and_park_program() -> object:
    return code_tool_turn(
        "Registering a webhook endpoint for later deliveries.",
        _registration_park_source(),
    )


_RETURN_AFTER_WAKE_PROGRAM = "The webhook delivery arrived."


def _configure_webhook_context(
    app: object,
) -> Callable[[ContextCreated], Awaitable[None]]:
    async def configure(created: ContextCreated) -> None:
        rules = [
            ObjectPermissionRuleDraft(
                object=WebhookEndpointPermissionObject(
                    instance_id=str(LOCAL_INSTANCE_ID),
                    owner=IMProfileOwner(
                        scope=OwnerScopeKind.CONTEXT, owner_id=str(created.context_id)
                    ),
                    endpoint_identity=_PROPOSED_ENDPOINT_ID,
                ),
                level=PermissionLevel.READ_WRITE,
                lifetime=PermissionRuleLifetime.TASK,
            )
        ]
        async with httpx.AsyncClient(
            transport=httpx.ASGITransport(app=app),
            base_url="http://perdura.test",
            headers={"Authorization": f"Bearer {http_app_token(app)}"},
        ) as http:
            await patch_context_permission_rules(
                http,
                str(created.context_id),
                PermissionRulesDraft(rules=rules),
                idempotency_key=f"webhook-rules:{created.context_id}",
            )

    return configure


async def _start_agent_program(
    client: Client,
    task: str,
    *,
    app: object,
    inference: QueuedInferenceServer,
) -> ContextCreated:
    return await create_agent_context(
        client,
        task,
        inference=inference,
        configure_created=_configure_webhook_context(app),
        idempotency_key=f"start:{task}",
    )


async def _wait_for_report(
    store_root: Path, context_id: str, *, app: object, context: str
) -> JsonObject:
    with anyio.fail_after(RUNTIME_OBSERVATION_BUDGET_SECONDS):
        while True:
            try:
                return await read_written_json_object(
                    store_root,
                    ContextId(context_id),
                    context=context,
                )
            except AssertionError:
                snapshot = await view_context(
                    host_server_state(app).services.runtime, ContextId(context_id)
                )
                for code in snapshot.code_run_ends:
                    if code.outcome is not CodeRunOutcome.SUCCEEDED:
                        raise AssertionError(
                            f"{context}: CodeRun failed before writing its report: "
                            f"{code.detail or code.traceback}"
                        ) from None
                await anyio.sleep(0.05)


async def _wait_for_attached_target(
    app: object, endpoint_id: str, context_id: ContextId
) -> None:
    runtime = host_server_state(app).services.runtime
    with anyio.fail_after(FILE_NOTIFICATION_BACKSTOP_SECONDS):
        while True:
            record = runtime.state.webhooks.endpoint(WebhookEndpointId(endpoint_id))
            if record is not None and any(
                target.context_id == context_id for target in record.config.targets
            ):
                return
            await anyio.sleep(0.05)


@asynccontextmanager
async def _open_host(
    store_root: Path,
    monkeypatch: pytest.MonkeyPatch,
    turns: tuple[object, ...],
) -> AsyncIterator[tuple[object, Client, QueuedInferenceServer]]:
    store_root.mkdir(parents=True, exist_ok=True)
    (store_root / "config.yml").write_text(_INSTANCE_OVERLAY, encoding="utf-8")
    async with scripted_inference(store_root, monkeypatch, turns) as inference:
        app = create_test_http_app(store_root)
        async with app.router.lifespan_context(app):
            transport = httpx.ASGITransport(app=app)
            async with Client.connect(
                "http://perdura.test",
                transport=transport,
                token=http_app_token(app),
            ) as client:
                yield app, client, inference


async def _post_delivery(
    app: object,
    endpoint_id: str,
    *,
    body: bytes,
    signature: str | None,
) -> httpx.Response:
    transport = httpx.ASGITransport(app=app)
    headers = {"content-type": "application/json"}
    if signature is not None:
        headers["x-webhook-signature"] = signature
    async with httpx.AsyncClient(
        transport=transport, base_url="http://perdura.test"
    ) as http:
        return await http.post(
            f"/ingress/v1/webhooks/{endpoint_id}",
            content=body,
            headers=headers,
        )


async def _webhook_fire_dump(
    app: object,
    context_id: ContextId,
    endpoint_id: str,
) -> JsonObject:
    runtime = host_server_state(app).services.runtime
    record = runtime.state.webhooks.endpoint(WebhookEndpointId(endpoint_id))
    snapshot = await view_context(runtime, context_id)
    deliveries = [
        item
        for item in runtime.state.webhooks.deliveries
        if str(item.delivery.endpoint_id) == endpoint_id
    ]
    return {
        "context_lifecycle": snapshot.record.lifecycle.value,
        "inference_phases": [
            None if item.lifecycle is None else item.lifecycle.phase.value
            for item in snapshot.inferences
        ],
        "endpoint_found": record is not None,
        "deliver_only": None if record is None else record.config.deliver_only,
        "targets": (
            []
            if record is None
            else [
                {
                    "context_id": str(target.context_id),
                    "subscription_id": str(target.subscription_id),
                }
                for target in record.config.targets
            ]
        ),
        "deliveries": [
            {
                "payload": item.delivery.payload,
                "payload_type": type(item.delivery.payload).__name__,
                "event_name": item.delivery.event_name,
                "routed": None
                if item.routed_message_id is None
                else str(item.routed_message_id),
                "effect_count": item.effect_count,
                "outcomes": [
                    {
                        "status": outcome.status.value,
                        "error_type": outcome.error_type,
                        "error_message": outcome.error_message,
                    }
                    for outcome in item.target_outcomes
                ],
            }
            for item in deliveries
        ],
        "subscriptions": [
            {
                "id": str(item.subscription.subscription_id),
                "source_type": type(item.subscription.source).__name__,
                "source": (
                    item.subscription.source.model_dump(mode="json")
                    if hasattr(item.subscription.source, "model_dump")
                    else str(item.subscription.source)
                ),
                "fire_count": item.fire_count,
                "cancelled": item.cancelled,
                "status": item.status.value,
            }
            for item in snapshot.subscriptions
        ],
    }


async def _wait_for_fire(
    app: object,
    context_id: ContextId,
    endpoint_id: str,
) -> ContextView:
    runtime = host_server_state(app).services.runtime
    try:
        with anyio.fail_after(FILE_NOTIFICATION_BACKSTOP_SECONDS):
            while True:
                snapshot = await view_context(runtime, context_id)
                if any(
                    item.fire_count > 0
                    and isinstance(item.subscription.source, WebhookEventSource)
                    and str(item.subscription.source.endpoint_id) == endpoint_id
                    and (
                        firing := snapshot.last_firing(
                            item.subscription.subscription_id
                        )
                    )
                    is not None
                    and any(
                        admission.origin.input_message_id == firing
                        and admission.lifecycle is not None
                        and admission.lifecycle.phase is InferencePhase.SUCCEEDED
                        for admission in snapshot.inferences
                    )
                    for item in snapshot.subscriptions
                ):
                    return snapshot
                await anyio.sleep(0.05)
    except TimeoutError as error:
        raise AssertionError(
            "webhook fire was not observed; "
            f"dump={await _webhook_fire_dump(app, context_id, endpoint_id)!r}"
        ) from error


async def _plaintext_secret(
    store_root: Path,
    app: object,
    context_id: ContextId,
    name: str,
) -> str:
    runtime = host_server_state(app).services.runtime
    context = await view_context(runtime, context_id)
    binding = next(
        item
        for item in context.record.declarations.secret_bindings
        if item.name == name
    )
    value = await stored_secret(
        build_test_secret_backend(store_root),
        SecretBindingKey(
            owner_kind=SecretBindingOwnerKind.CONTEXT,
            owner_id=str(context_id),
            name=name,
        ),
        binding.revision,
    )
    assert value is not None, name
    return value


async def _deny_the_blocked_request(app: object, context_id: ContextId) -> None:
    """Keep the rule on the card that names it, which ends the waiting call."""

    asked = await wait_for_context_state(
        host_server_state(app),
        context_id=str(context_id),
        predicate=lambda snapshot: any(
            isinstance(item.content, InteractionRequestContent)
            for item in snapshot.messages
        ),
        what="the card that names the blocking rule",
    )
    card = next(
        item
        for item in asked.messages
        if isinstance(item.content, InteractionRequestContent)
    )
    assert isinstance(card.content, InteractionRequestContent)
    assert isinstance(card.content.request, ApprovalRequest)
    assert card.content.request.blocks
    async with httpx.AsyncClient(
        transport=httpx.ASGITransport(app=app),
        base_url="http://perdura.test",
        headers={"Authorization": f"Bearer {http_app_token(app)}"},
    ) as operator:
        denied = await operator.post(
            f"/api/v1/contexts/{context_id}/channels/messages/respond",
            json={
                "channel_id": str(card.channel_id),
                "reply_to_message_id": str(card.message_id),
                "response": {"intent": "approval", "decision": "deny"},
            },
            headers={"Idempotency-Key": "keep-the-webhook-rule"},
        )
    assert denied.status_code == 200, denied.text


@pytest.mark.anyio
@pytest.mark.parametrize("change", ("forbidding-none", "recreate"))
async def test_same_webhook_creation_refuses_a_forbidden_or_replaced_binding(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, change: str
) -> None:
    generated = []
    reads = []
    registrations = []
    receipts = []
    original_generate = SecretOperationBackend.set_generated
    original_resolve = SecretOperationBackend.resolve
    original_submit = InstanceLifecycle.submit_instance

    def generate(backend, command_id, binding):
        generated.append(binding)
        return original_generate(backend, command_id, binding)

    def resolve(backend, binding, revision):
        if str(binding.name).startswith("webhook."):
            reads.append(binding)
        return original_resolve(backend, binding, revision)

    async def submit(runtime, command):
        receipt = await original_submit(runtime, command)
        if command.name == REGISTER_WEBHOOK_ENDPOINT:
            registrations.append(command)
            receipts.append(receipt)
        return receipt

    monkeypatch.setattr(SecretOperationBackend, "set_generated", generate)
    monkeypatch.setattr(SecretOperationBackend, "resolve", resolve)
    monkeypatch.setattr(InstanceLifecycle, "submit_instance", submit)
    initial = code_tool_turn(
        "Create one webhook lifetime.",
        """endpoint = await events.webhook.register("orders", endpoint_id="orders-proposal")""",
    )
    retry = code_tool_turn(
        "Retry the same proposal after its current authority changed.",
        _registration_retry_source(),
    )
    store_root = tmp_path / "instance"
    async with _open_host(store_root, monkeypatch, (initial, "Registered.", retry)) as (
        app,
        client,
        inference,
    ):
        created = await _start_agent_program(
            client, "hold one exact webhook creation", app=app, inference=inference
        )
        context_id = ContextId(created.context_id)
        state = host_server_state(app)
        await wait_for_context_state(
            state,
            context_id=str(context_id),
            predicate=lambda snapshot: snapshot.latest_phase is RunPhase.SUCCEEDED,
            what="the first webhook creation to finish before changing authority",
        )
        [creation] = registrations
        config = creation.data.config
        binding = config.credential_binding
        assert binding is not None
        exact_object = secret_binding_object(LOCAL_INSTANCE_ID, binding)
        async with httpx.AsyncClient(
            transport=httpx.ASGITransport(app=app),
            base_url="http://perdura.test",
            headers={"Authorization": f"Bearer {http_app_token(app)}"},
        ) as operator:
            if change == "forbidding-none":
                path = f"/ui-api/v1/contexts/{context_id}/permissions"
                current = await operator.get(path)
                assert current.status_code == 200, current.text
                rules = [
                    {key: rule[key] for key in ("object", "level", "lifetime")}
                    for rule in current.json()["local_permissions"]["rules"]
                ]
                rules.append(
                    {
                        "object": exact_object.model_dump(mode="json"),
                        "level": "none",
                        "lifetime": "continuing",
                    }
                )
                await patch_context_permission_rules(
                    operator,
                    str(context_id),
                    PermissionRulesDraft.model_validate({"rules": rules}),
                    idempotency_key="deny-exact-generated-webhook-binding",
                )
            else:
                path = f"/ui-api/v1/contexts/{context_id}"
                for decision in ("inherit", "bind"):
                    current = await operator.get(path + "/settings")
                    assert current.status_code == 200, current.text
                    body = {
                        "decision": decision,
                        "expected_revision": current.json()["revision"],
                    }
                    if decision == "bind":
                        body["value"] = (
                            "replacement-webhook-credential"  # pragma: allowlist secret
                        )
                    changed = await operator.patch(
                        path + "/secrets/" + str(binding.name),
                        json=body,
                        headers={"Idempotency-Key": "webhook-lifetime-" + decision},
                    )
                    assert changed.status_code == 200, changed.text
                replacement = next(
                    item
                    for item in (
                        await view_context(state.services.runtime, context_id)
                    ).record.declarations.secret_bindings
                    if item.name == binding.name
                )
                assert replacement.binding_identity != binding.binding_identity
        read_count = len(reads)
        sent = await client.channels.send_message(
            SDKContextId(str(context_id)),
            ChannelId(created.channel_id),
            MessageRequest(message="Retry the same webhook proposal now."),
            idempotency_key=IdempotencyKey("retry-exact-webhook-creation"),
        )
        assert isinstance(sent, Success), sent
        if change == "forbidding-none":
            await _deny_the_blocked_request(app, context_id)
        await wait_for_context_state(
            state,
            context_id=str(context_id),
            predicate=lambda snapshot: answered(
                snapshot, str(sent.unwrap().message_id)
            ),
            what="the explicit webhook replay refusal report",
        )
        report = await read_written_json_object(
            store_root, context_id, context="current webhook replay refusal"
        )
        if change == "forbidding-none":
            assert report["code"] == "object_permission_denied", report
        else:
            assert report["code"] == "kernel_operation_refused", report
            assert report["details"]["exception_type"] == "PermissionError", report
        assert len(reads) == read_count
        assert len(generated) == 1
        assert all(command == creation for command in registrations)
        assert all(receipt == receipts[0] for receipt in receipts)
        assert len(receipts[0].message_ids) == 1
        assert (
            state.services.runtime.state.webhooks.endpoint(config.endpoint_id).config
            == config
        )
        cards = await client.channels.list_messages(
            SDKContextId(str(context_id)),
            ChannelId(created.channel_id),
            kind="interaction_request",
        )
        assert isinstance(cards, Success), cards
        assert len(cards.unwrap().messages) == (change == "forbidding-none")


@pytest.mark.anyio
async def test_a_creation_proposal_replays_conflicts_and_stays_spent_after_removal(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    generated = []
    registrations = []
    receipts = []
    value_reads = []
    original_generate = SecretOperationBackend.set_generated
    original_resolve = SecretOperationBackend.resolve
    original_submit = InstanceLifecycle.submit_instance

    def generate(backend, command_id, binding):
        generated.append((command_id, binding))
        return original_generate(backend, command_id, binding)

    def resolve(backend, binding, revision):
        if str(binding.name).startswith("webhook."):
            value_reads.append(binding)
        return original_resolve(backend, binding, revision)

    async def submit(runtime, command):
        receipt = await original_submit(runtime, command)
        if command.name == REGISTER_WEBHOOK_ENDPOINT:
            registrations.append(command)
            receipts.append(receipt)
        return receipt

    monkeypatch.setattr(SecretOperationBackend, "set_generated", generate)
    monkeypatch.setattr(SecretOperationBackend, "resolve", resolve)
    monkeypatch.setattr(InstanceLifecycle, "submit_instance", submit)
    program = _register_program(
        extra="""
if report["registered"]:
    proposed_id = endpoint["endpoint_id"]
    report["replayed"] = await events.webhook.register("orders", endpoint_id=proposed_id)
    try:
        await events.webhook.register("different-orders", endpoint_id=proposed_id)
    except OperationFailure as failure:
        report["changed_type"] = failure.error.details.get("exception_type")
    else:
        report["changed_type"] = None
""",
    )
    remove_program = code_tool_turn(
        "Remove the webhook with its exact generated credential authority.",
        _removal_source(),
    )
    store_root = tmp_path / "instance"
    async with _open_host(store_root, monkeypatch, (program, remove_program)) as (
        app,
        client,
        inference,
    ):
        run = await _start_agent_program(
            client,
            "retry one webhook creation proposal",
            app=app,
            inference=inference,
        )
        context_id = ContextId(run.context_id)
        state = host_server_state(app)
        await wait_for_context_state(
            state,
            context_id=str(context_id),
            predicate=lambda snapshot: snapshot.latest_phase is RunPhase.SUCCEEDED,
            what="the exact creation replay to finish before authorizing removal",
        )
        [creation] = {command.command_id: command for command in registrations}.values()
        binding = creation.data.config.credential_binding
        assert binding is not None
        async with httpx.AsyncClient(
            transport=httpx.ASGITransport(app=app),
            base_url="http://perdura.test",
            headers={"Authorization": f"Bearer {http_app_token(app)}"},
        ) as operator:
            current = await operator.get(
                f"/ui-api/v1/contexts/{context_id}/permissions"
            )
            assert current.status_code == 200, current.text
            rules = [
                {key: rule[key] for key in ("object", "level", "lifetime")}
                for rule in current.json()["local_permissions"]["rules"]
            ]
            rules.append(
                {
                    "object": secret_binding_object(
                        LOCAL_INSTANCE_ID, binding
                    ).model_dump(mode="json"),
                    "level": "read_write",
                    "lifetime": "continuing",
                }
            )
            await patch_context_permission_rules(
                operator,
                str(context_id),
                PermissionRulesDraft.model_validate({"rules": rules}),
                idempotency_key="authorize-exact-webhook-credential-removal",
            )
        sent = await client.channels.send_message(
            SDKContextId(str(context_id)),
            ChannelId(run.channel_id),
            MessageRequest(message="Remove the webhook and verify the spent proposal."),
            idempotency_key=IdempotencyKey("remove-and-refuse-spent-webhook"),
        )
        assert isinstance(sent, Success), sent
        await wait_for_context_state(
            state,
            context_id=str(context_id),
            predicate=lambda snapshot: answered(
                snapshot, str(sent.unwrap().message_id)
            ),
            what="the explicit webhook removal and spent-proposal report",
        )
        report = await read_written_json_object(
            store_root, context_id, context="webhook proposal retry"
        )
        assert report["registered"] is True, report
        assert report["replayed"] == report["endpoint"]
        assert report["changed_type"] == "CommandIdReuseDetected"
        assert report["spent_type"] == "PermissionError"
        assert report["after_removal"] == []
        assert len(generated) == 1
        assert value_reads == []
        creation = registrations[0]
        assert isinstance(creation.data, RegisterWebhookEndpoint)
        runtime = host_server_state(app).services.runtime
        committed = await runtime.read_instance_command_receipt(creation.command_id)
        assert committed is not None
        assert all(receipt == committed.receipt for receipt in receipts)
        assert len(committed.receipt.message_ids) == 1
        fact = await runtime.read_instance_message(committed.receipt.message_ids[0])
        assert fact is not None and isinstance(fact.data, WebhookEndpointRegistered)
        assert fact.data.config == creation.data.config
        secret_command_id, address = generated[0]
        secret_receipt = await runtime.contexts.read_command_receipt(
            context_id, secret_command_id
        )
        assert secret_receipt is not None
        secret_fact = await runtime.contexts.get_message(
            context_id, secret_receipt.receipt.message_ids[0]
        )
        assert secret_fact is not None
        assert isinstance(secret_fact[2].data, ContextSecretChanged)
        binding = fact.data.config.credential_binding
        assert binding is not None
        assert secret_fact[2].data.binding.binding_identity == binding.binding_identity
        assert address.name == binding.name
        assert await stored_secret(
            build_test_secret_backend(store_root),
            address,
            secret_fact[2].data.binding.revision,
        )
        snapshot = await view_context(runtime, context_id)
        assert [
            item
            for item in snapshot.messages
            if isinstance(item.content, InteractionRequestContent)
            and isinstance(item.content.request, ApprovalRequest)
        ] == []


@pytest.mark.anyio
async def test_register_subscribe_and_a_verified_delivery_fires(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    store_root = tmp_path / "instance"
    async with _open_host(
        store_root,
        monkeypatch,
        (_register_subscribe_and_park_program(), _RETURN_AFTER_WAKE_PROGRAM),
    ) as (app, client, inference):
        started = await _start_agent_program(
            client,
            "register and subscribe to orders",
            app=app,
            inference=inference,
        )
        report = await _wait_for_report(
            store_root,
            started.context_id,
            app=app,
            context="register subscribe",
        )
        assert report["plaintext_failure"] == TOOL_ARGUMENT_INVALID, (
            "a plaintext secret is refused before anything registers"
        )
        endpoint = report["endpoint"]
        assert endpoint["name"] == "orders"
        assert (
            endpoint["url"]
            == f"{_PUBLIC_BASE}/ingress/v1/webhooks/{endpoint['endpoint_id']}"
        )
        assert endpoint["verify"] == "hmac"
        assert endpoint["secret_generated"] is True
        assert endpoint["secret"]["kind"] == "opaque_secret_ref"
        assert endpoint["sends"]["header"] == "X-Webhook-Signature"
        listed = report["listed"]
        assert isinstance(listed, list)
        assert [row["endpoint_id"] for row in listed] == [endpoint["endpoint_id"]], (
            "only the registered endpoint is listed"
        )
        secret_name = endpoint["secret"]["name"]
        context_id = ContextId(started.context_id)
        secret = await _plaintext_secret(store_root, app, context_id, secret_name)
        await _wait_for_attached_target(app, endpoint["endpoint_id"], context_id)
        await wait_for_context_state(
            host_server_state(app),
            context_id=str(context_id),
            predicate=lambda snapshot: snapshot.latest_phase is RunPhase.SUCCEEDED,
            what="the registration inference to end before the webhook delivery",
        )
        body = json.dumps({"order": "42"}).encode("utf-8")
        accepted = await _post_delivery(
            app,
            endpoint["endpoint_id"],
            body=body,
            signature=_hmac_header(body, secret),
        )
        assert accepted.status_code == 200, accepted.text
        await _wait_for_fire(app, context_id, endpoint["endpoint_id"])
        rejected = await _post_delivery(
            app,
            endpoint["endpoint_id"],
            body=body,
            signature=_hmac_header(body, "wrong-secret-value"),
        )
        assert rejected.status_code == 401
        unsigned = await _post_delivery(
            app, endpoint["endpoint_id"], body=body, signature=None
        )
        assert unsigned.status_code == 401
        snapshot = await view_context(
            host_server_state(app).services.runtime, context_id
        )
        fires = [
            item.fire_count
            for item in snapshot.subscriptions
            if isinstance(item.subscription.source, WebhookEventSource)
        ]
        assert fires == [1]
        result = await wait_for_store_completion(
            store_root, SDKContextId(started.context_id)
        )
        assert isinstance(result, Success), result


@pytest.mark.anyio
async def test_pending_delivery_fires_once_after_host_restart(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    store_root = tmp_path / "instance"
    async with _open_host(
        store_root, monkeypatch, (_register_and_subscribe_program(),)
    ) as (app, client, inference):
        run = await execute_agent_program(
            client,
            "register before delivery recovery",
            inference=inference,
            configure_created=_configure_webhook_context(app),
        )
        context_id = ContextId(run.context_id)
        report = await read_written_json_object(
            store_root, context_id, context="recovery registration"
        )
        endpoint_id = report["endpoint"]["endpoint_id"]
        await _wait_for_attached_target(app, endpoint_id, context_id)

    received_message_id = MessageId("webhook-pending-before-restart")
    async with open_instance_administration(store_root) as instance:
        await instance.submit_instance(
            Command(
                command_id=CommandId("receive-before-host-restart"),
                name=RECEIVE_WEBHOOK_DELIVERY,
                data=ReceiveWebhookDelivery(
                    endpoint_id=WebhookEndpointId(endpoint_id),
                    delivery_id="orders-recovery",
                    event_name="order.created",
                    payload={"order": "42"},
                    headers=(),
                    message_id=received_message_id,
                    occurred_at=instance.command_time(),
                ),
            )
        )
        pending = next(
            item
            for item in instance.state.webhooks.deliveries
            if item.received_message_id == received_message_id
        )
        assert pending.routed_message_id is None

    async with _open_host(store_root, monkeypatch, (_RETURN_AFTER_WAKE_PROGRAM,)) as (
        app,
        _client,
        inference,
    ):
        woke = await _wait_for_fire(app, context_id, endpoint_id)
        assert inference.request_count == 1
        runtime = host_server_state(app).services.runtime
        with anyio.fail_after(FILE_NOTIFICATION_BACKSTOP_SECONDS):
            while True:
                routed = next(
                    item
                    for item in runtime.state.webhooks.deliveries
                    if item.received_message_id == received_message_id
                )
                if routed.routed_message_id is not None:
                    break
                await anyio.sleep(0.05)
        assert routed.effect_count == 1

    async with _open_host(store_root, monkeypatch, ()) as (app, _client, _inference):
        runtime = host_server_state(app).services.runtime
        context = await view_context(runtime, context_id)
        assert len(context.inferences) == len(woke.inferences)
        subscription = next(
            item
            for item in context.subscriptions
            if str(item.subscription.subscription_id) == report["subscription_id"]
        )
        assert subscription.fire_count == 1
        recovered = next(
            item
            for item in runtime.state.webhooks.deliveries
            if item.received_message_id == received_message_id
        )
        assert recovered.routed_message_id == routed.routed_message_id
        assert recovered.effect_count == 1


@pytest.mark.anyio
async def test_register_uses_enabled_network_without_an_endpoint_rule(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    generated = []
    original_generate = SecretOperationBackend.set_generated

    def generate(backend, command_id, binding):
        generated.append(command_id)
        return original_generate(backend, command_id, binding)

    monkeypatch.setattr(SecretOperationBackend, "set_generated", generate)
    store_root = tmp_path / "instance"
    async with _open_host(store_root, monkeypatch, (_register_program(),)) as (
        app,
        client,
        inference,
    ):
        run = await execute_agent_program(
            client,
            "register and be asked for Network",
            inference=inference,
            configure_created=_configure_webhook_context(app),
        )
        report = await read_written_json_object(
            store_root,
            ContextId(run.context_id),
            context="network ask",
        )
        assert report["registered"] is True
        assert [row["endpoint_id"] for row in report["listed"]] == [
            report["endpoint"]["endpoint_id"]
        ]
        snapshot = await view_context(
            host_server_state(app).services.runtime, ContextId(run.context_id)
        )
        assert not any(
            isinstance(item.content, InteractionRequestContent)
            and isinstance(item.content.request, ApprovalRequest)
            for item in snapshot.messages
        )
        assert len(generated) == 1


@pytest.mark.anyio
async def test_another_context_cannot_list_subscribe_or_remove_an_owned_endpoint(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """One Host: the owner registers, then a Run in another Context probes it."""

    store_root = tmp_path / "instance"
    store_root.mkdir(parents=True, exist_ok=True)
    (store_root / "config.yml").write_text(_INSTANCE_OVERLAY, encoding="utf-8")
    async with _open_host(store_root, monkeypatch, (_register_program(),)) as (
        app,
        client,
        inference,
    ):
        owner = await execute_agent_program(
            client,
            "owner registers",
            inference=inference,
            configure_created=_configure_webhook_context(app),
        )
        owner_report = await read_written_json_object(
            store_root,
            ContextId(owner.context_id),
            context="owner",
        )
        assert owner_report["registered"] is True, owner_report
        endpoint_id = owner_report["endpoint"]["endpoint_id"]

        inference.enqueue_response(
            code_tool_turn(
                "Listing, subscribing and removing from another Context.",
                _foreign_probe_source(endpoint_id),
            )
        )
        other = await execute_agent_program(
            client,
            "other Context probes",
        )
        assert other.context_id != owner.context_id
        report = await read_written_json_object(
            store_root,
            ContextId(other.context_id),
            context="other Context",
        )
    assert report["listed"] == [], "another Context lists none of the owner's"
    assert report["subscribe"]["code"] == WEBHOOK_ENDPOINT_NOT_REGISTERED
    assert report["subscribe"]["details"]["endpoint_id"] == endpoint_id
    assert report["unknown"]["code"] == WEBHOOK_ENDPOINT_NOT_FOUND
    assert report["foreign"]["code"] == WEBHOOK_ENDPOINT_NOT_FOUND, (
        "removing an owned endpoint from another Context reads as not found"
    )
    assert set(report["unknown"]["details"]) == set(report["foreign"]["details"])
    assert report["unknown"]["details"]["endpoint_id"] == "wh-nobody"
    assert report["foreign"]["details"]["endpoint_id"] == endpoint_id
