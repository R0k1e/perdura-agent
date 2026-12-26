"""An IM send reports to the Agent that sent it that the provider accepted it.

A real Host, sandbox and delivery executor run against the Feishu transport
double of ``helpers.im_activation``; the Agent's turns are scripted. The Agent
sets up and activates a Feishu chat, sends one message on the attached session
and parks. The provider's acceptance then wakes it, and the woken Step records
the outcome items it holds. They are read as the Agent reads them: by kind and
gist values. The activation greeting is reported by its activation Handle, so
it produces no second outcome item.
"""

from __future__ import annotations

import threading
from pathlib import Path

import anyio
import pytest
from helpers.context_completion import (
    wait_for_store_completion,
)
from helpers.context_view import view_context
from helpers.conversation_runs import converse, post_directed_message
from helpers.execution_path import native_execution
from helpers.host_context_observation import wait_for_context_state
from helpers.host_state import host_server_state
from helpers.http_sdk_lane_app import open_lane_host
from helpers.im_activation import (
    FIRST_MESSAGE,
    PARKED_MARKER,
    TYPED_ACTIVATE_TURN,
    TYPED_SETUP_TURN,
    ActivationInference,
    install_feishu_doubles,
    marked,
)
from helpers.native_communication_inference import (
    NativeCommunicationInference,
    wait_for_communication_code,
    wait_for_delivery_inputs,
)
from helpers.queued_inference import (
    SCRIPTED_MODEL_ID,
    configure_local_provider,
    execute_python_turn,
    written_report_return,
)
from helpers.runtime_budgets import RUNTIME_OBSERVATION_BUDGET_SECONDS
from helpers.tool_sandbox_lane_support import (
    patch_context_permission_rules,
    read_written_json_object,
)
from perdura.abi.plugin.ownership import IMProfileOwner
from perdura.abi.plugin.permission import (
    MessagingCounterpartKind,
    MessagingCounterpartPermissionObject,
    ObjectPermissionRuleDraft,
    PermissionLevel,
    PermissionRuleLifetime,
    PermissionRulesDraft,
)
from perdura.abi.plugin.secret_binding_permission import secret_binding_object
from perdura.abi.plugin.security import SecretBindingMetadata
from perdura.kernel.instance.rows import LOCAL_INSTANCE_ID
from perdura.primitive.identities import ContextId
from perdura.sdk import (
    ContextCreateRequest,
    ContextCreateSpec,
    IdempotencyKey,
)
from perdura.sdk import ContextId as SdkContextId
from returns.result import Success

from tools.perdura_development.scripts.validation.local_launch_contract import (
    LaunchEffect,
    local_launch_effect,
)

pytestmark = pytest.mark.anyio

_SUCCEEDED = "communication.delivery_succeeded"

_SEND_TURN = execute_python_turn(
    "Send one status message on the attached chat and wait for how it ends.",
    """outcome = await activation
await item.complete()
session = next(
    s for s in await profile.sessions() if s.session_id == outcome["attached_session_id"]
)
sent_id = (await session.send("Status: all green.")).message_id
greeting_id = outcome["verification_message_id"]
seen = []
await suspend()""",
)

_RECORD_TURN = execute_python_turn(
    "Record the send outcomes that reached me.",
    """import json
from pathlib import Path

seen.extend(
    item.gist for item in me.mailbox[me.step] if item.meta["name"] == "communication.delivery_succeeded"
)
(Path(me.agentdir) / f"step-report-{me.step}.json").write_text(
    json.dumps({"sent": sent_id, "greeting": greeting_id, "seen": seen}),
    encoding="utf-8",
)
if not any(gist.get("message_id") == sent_id for gist in seen):
    await suspend()
return True""",
)


@local_launch_effect(
    LaunchEffect.DATA_ONLY,
    reason="Reuse the fixed synthetic IM setup, activation and send programs with native waits and a receipt report.",
)
def _native_turns():
    setup = execute_python_turn(
        "Set up the synthetic IM account.",
        TYPED_SETUP_TURN.code.removesuffix("await suspend()\n") + "await setup",
    )
    send = execute_python_turn(
        "Activate the discovered conversation and send its status.",
        TYPED_ACTIVATE_TURN.code.removesuffix("await suspend()\n")
        + _SEND_TURN.code.removesuffix("await suspend()")
        + '\nreport = {"sent": sent_id, "greeting": greeting_id}\n'
        + written_report_return("report", return_value=None),
    )
    return setup, send


async def test_an_accepted_im_send_reaches_its_sender(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    store_root = tmp_path / "instance"
    doubles = install_feishu_doubles(monkeypatch, threading.Event())
    task = "tell the chat the status"
    send_request = "Activate the discovered IM chat and send its status."
    selected: NativeCommunicationInference | ActivationInference
    if native_execution():
        directed = NativeCommunicationInference()
        setup, send = _native_turns()
        directed.answer_when(task, setup)
        directed.answer_when(send_request, send)
        selected = directed
    else:
        selected = ActivationInference(
            (TYPED_SETUP_TURN, TYPED_ACTIVATE_TURN, _SEND_TURN, *(_RECORD_TURN,) * 3),
            TYPED_ACTIVATE_TURN,
            _SEND_TURN,
        )
    with selected as inference:
        await configure_local_provider(store_root, inference.port, monkeypatch)
        async with open_lane_host(store_root) as host:
            try:
                created = await host.sdk.contexts.create(
                    ContextCreateRequest(
                        instructions=task,
                        spec=ContextCreateSpec(
                            model_id=SCRIPTED_MODEL_ID, mcp_servers=[]
                        ),
                    ),
                    idempotency_key=IdempotencyKey("im-send-outcome"),
                )
                assert isinstance(created, Success), created
                context_id = ContextId(str(created.unwrap().context_id))
                host_state = host_server_state(host.app)
                if isinstance(inference, NativeCommunicationInference):
                    await wait_for_communication_code(host_state, str(context_id), 1)
                else:
                    ready = await anyio.to_thread.run_sync(
                        inference.activation_requested.wait,
                        RUNTIME_OBSERVATION_BUDGET_SECONDS,
                    )
                    assert ready
                snapshot = await view_context(
                    host_server_state(host.app).services.runtime, context_id
                )
                [account] = [
                    admission.account
                    for configuration in snapshot.record.declarations.plugin_configurations
                    if str(configuration.name) == "feishu"
                    for admission in configuration.credential_admissions
                    if admission.account.profile_name == "work"
                ]
                work = next(
                    double
                    for double in doubles
                    if double.app_id == account.account_identity
                )
                work.inbound.put_nowait(FIRST_MESSAGE)
                with anyio.fail_after(RUNTIME_OBSERVATION_BUDGET_SECONDS):
                    await work.ingress_consumed.wait()
                counterpart = MessagingCounterpartPermissionObject(
                    instance_id=account.instance_id,
                    account=account,
                    counterpart_kind=MessagingCounterpartKind.CHAT,
                    counterpart_id=FIRST_MESSAGE.chat_id,
                )
                current = await host.http.get(
                    f"/ui-api/v1/contexts/{context_id}/permissions"
                )
                assert current.status_code == 200, current.text
                granted = await host.http.patch(
                    f"/ui-api/v1/contexts/{context_id}/permissions",
                    headers={"Idempotency-Key": "grant-feishu-account-and-chat"},
                    json={
                        "expected_revision": current.json()["revision"],
                        "permissions": {
                            "rules": [
                                {
                                    "object": target.model_dump(mode="json"),
                                    "level": "read_write",
                                    "lifetime": "task",
                                }
                                for target in (account, counterpart)
                            ]
                        },
                    },
                )
                assert granted.status_code == 200, granted.text
                if isinstance(inference, NativeCommunicationInference):
                    await post_directed_message(host, str(context_id), send_request)
                    await wait_for_communication_code(host_state, str(context_id), 2)
                    notices = await wait_for_delivery_inputs(
                        host_state, str(context_id), inference
                    )
                    report = await read_written_json_object(
                        store_root, context_id, context="IM send outcome report"
                    )
                    report["seen"] = [
                        notice["body"]
                        for notice in notices
                        if notice["kind"] == _SUCCEEDED
                    ]
                else:
                    inference.activation_released.set()
                    await marked(store_root, context_id, PARKED_MARKER)
                    await wait_for_context_state(
                        host_server_state(host.app),
                        context_id=str(context_id),
                        predicate=lambda state: any(
                            operation.request.name == "im.activation"
                            and operation.outcome is not None
                            for operation in state.operations
                        ),
                        what="the activation to settle on its delivered greeting",
                    )
                    inference.report_released.set()
                    completed = await wait_for_store_completion(
                        host.store_root, SdkContextId(str(context_id))
                    )
                    assert isinstance(completed, Success), completed
                    report = await read_written_json_object(
                        store_root, context_id, context="IM send outcome report"
                    )
            finally:
                if isinstance(inference, ActivationInference):
                    inference.activation_released.set()
                    inference.report_released.set()

    assert [request.text for request in work.sent][-1] == "Status: all green."
    seen = report["seen"]
    assert isinstance(seen, list), report
    assert [gist["message_id"] for gist in seen] == [report["sent"]]
    (accepted,) = seen
    assert accepted["subject"] is None
    assert accepted["refused_recipients"] == []
    assert report["greeting"] != report["sent"]


async def test_a_forbidden_account_secret_keeps_its_adapter_from_opening(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The Agent still starts, and the account connects once the rule is gone."""

    store_root = tmp_path / "instance"
    doubles = install_feishu_doubles(monkeypatch, threading.Event())
    task = "connect the chat"
    setup, _ = _native_turns()
    with NativeCommunicationInference() as inference:
        inference.answer_when(task, setup)
        await configure_local_provider(store_root, inference.port, monkeypatch)
        async with open_lane_host(store_root) as host:
            created = (
                await host.sdk.contexts.create(
                    ContextCreateRequest(
                        instructions=task,
                        spec=ContextCreateSpec(
                            model_id=SCRIPTED_MODEL_ID, mcp_servers=[]
                        ),
                    ),
                    idempotency_key=IdempotencyKey("im-forbidden-secret"),
                )
            ).unwrap()
            context_id = ContextId(str(created.context_id))
            host_state = host_server_state(host.app)
            await wait_for_communication_code(host_state, str(context_id), 1)
            state = await view_context(host_state.services.runtime, context_id)
            rules = PermissionRulesDraft(
                rules=tuple(
                    ObjectPermissionRuleDraft(
                        object=secret_binding_object(
                            LOCAL_INSTANCE_ID,
                            SecretBindingMetadata(
                                name=item.name,
                                owner=IMProfileOwner.context(context_id),
                                binding_identity=item.binding_identity,
                            ),
                        ),
                        level=PermissionLevel.NONE,
                        lifetime=PermissionRuleLifetime.CONTINUING,
                    )
                    for item in state.record.declarations.secret_bindings
                )
            )
            assert rules.rules
            await patch_context_permission_rules(
                host.http, str(context_id), rules, idempotency_key="forbid"
            )
        doubles.clear()
        async with open_lane_host(store_root) as host:
            await converse(host, str(context_id), "Are you there?")
            assert not doubles
            await patch_context_permission_rules(
                host.http,
                str(context_id),
                PermissionRulesDraft(),
                idempotency_key="lift",
            )
        async with open_lane_host(store_root) as host:
            await converse(host, str(context_id), "Are you there again?")
            assert [double.app_id for double in doubles] == ["cli_typed"]
