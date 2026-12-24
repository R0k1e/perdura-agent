"""A real Host returns automatic authority cards to their exact IM requester."""

import tempfile
from pathlib import Path

import anyio
import pytest
from helpers.context_completion import RunOutcomeStatus, run_outcome
from helpers.conversation_runs import post_directed_message
from helpers.execution_path import native_execution
from helpers.host_context_observation import wait_for_context_state
from helpers.host_state import host_server_state
from helpers.http_sdk_lane_app import headers, open_lane_host
from helpers.native_communication_inference import (
    NativeCommunicationInference,
    wait_for_communication_code,
)
from helpers.queued_inference import (
    SCRIPTED_MODEL_ID,
    ExecutePythonTurn,
    QueuedInferenceServer,
    configure_local_provider,
    execute_python_turn,
)
from helpers.runtime_budgets import RUNTIME_OBSERVATION_BUDGET_SECONDS
from helpers.scripted_feishu_transport import ScriptedFeishuTransport, card_values
from perdura.abi.execution.run_phase import RunPhase
from perdura.abi.execution.syscall import CodeRunOperationOrigin, OperationOutcome
from perdura.abi.plugin.interaction_protocol import ApprovalRequest
from perdura.abi.plugin.ownership import IMProfileOwner
from perdura.abi.plugin.permission import (
    FilesystemPermissionObject,
    MessagingAccountPermissionObject,
    MessagingCounterpartKind,
    MessagingCounterpartPermissionObject,
    PermissionLevel,
)
from perdura.kernel.actor.state import LOCAL_INSTANCE_ID
from perdura.kernel.communication.models import (
    InteractionRequestContent,
    TextMessageContent,
)
from perdura.kernel.communication.queries import interaction_response_for
from perdura.kernel.legacy.runs import run_by_id
from perdura.sdk import ContextCreateRequest, ContextCreateSpec, IdempotencyKey
from returns.result import Success

from tools.perdura_development.scripts.validation.local_launch_contract import (
    LaunchEffect,
    local_launch_effect,
)

pytestmark = [pytest.mark.anyio, pytest.mark.contract_family("runtime.messaging")]


async def _grant_requester(host, owner, transport):
    account = MessagingAccountPermissionObject(
        instance_id=LOCAL_INSTANCE_ID,
        owner=IMProfileOwner.instance(),
        platform="feishu",
        profile_name="main",
        account_identity=transport.app_id,
        service_identity="https://open.feishu.cn",
    )
    counterpart = MessagingCounterpartPermissionObject(
        instance_id=account.instance_id,
        account=account,
        counterpart_kind=MessagingCounterpartKind.CHAT,
        counterpart_id=transport.chat_id,
    )
    current = await host.http.get(f"/ui-api/v1/contexts/{owner}/permissions")
    assert current.status_code == 200, current.text
    granted = await host.http.patch(
        f"/ui-api/v1/contexts/{owner}/permissions",
        headers={"Idempotency-Key": "grant-exact-requester"},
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


@local_launch_effect(
    LaunchEffect.DATA_ONLY,
    reason="The synthetic chat identifier is quoted into a fixed conversation activation program; no process or installer is generated.",
)
def _bind_conversation(chat_id: str) -> str:
    return (
        "profiles = await comms.list_configured()\n"
        'profile = next(p for p in profiles if p.platform == "feishu" and p.name == "main")\n'
        f'activation = profile.activate_for_context(chat_id={chat_id!r}, greeting="Connection ready.")\n'
        'binding_work = await work.create("Bind IM", refs=[], done_when="The confirmation has a terminal provider outcome.")\n'
        "await binding_work.start()\n"
        "await suspend()"
    )


@local_launch_effect(
    LaunchEffect.DATA_ONLY,
    reason="Only the allocated external File path is inserted into a fixed outside write attempt; no process or installer is generated.",
)
def _file_attempt(source: Path, *, allowed: bool) -> str:
    return f"""from pathlib import Path
assert Path({str(source)!r}).read_text() == "unapproved external bytes"
try:
    Path({str(source)!r}).write_text("first approved write")
    Path({str(source)!r}).write_text("second approved write")
except (PermissionError, OperationFailed) as error:
    if {allowed!r}:
        raise RuntimeError(f"Approved original write could not continue: {{type(error).__name__}}: {{error}}") from error
return True"""


@local_launch_effect(
    LaunchEffect.DATA_ONLY,
    reason="Joins this module's fixed conversation binding scripts into one native turn; no process or installer is generated.",
)
def _native_turn(summary: str, *codes: str) -> ExecutePythonTurn:
    return execute_python_turn(summary, "".join(codes))


# Allow once covers one Operation; the code writes twice, so the person
# allows the write for the task, always, or declines it.
@pytest.mark.parametrize(
    "decision", ("for_task", "always", "deny"), ids=("task", "continuing", "decline")
)
async def test_a_file_miss_reaches_its_im_requester_and_only_the_answer_writes_rules(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, decision: str
) -> None:
    with tempfile.TemporaryDirectory(
        prefix="perdura-im-file-", dir="/var/tmp"
    ) as directory:
        source = Path(directory).resolve() / "outside.txt"
        source.write_text("unapproved external bytes")
        store = tmp_path / "instance"
        transport = ScriptedFeishuTransport(monkeypatch)
        turns = (
            execute_python_turn(
                "Bind the explicitly configured conversation.",
                _bind_conversation(transport.chat_id),
            ),
            execute_python_turn(
                "Read the acknowledged binding and finish its Work.",
                "await activation\nawait binding_work.complete()\nreturn {}",
            ),
            execute_python_turn(
                "Attempt the outside write and continue the same call after its answer.",
                _file_attempt(source, allowed=decision != "deny"),
            ),
        )
        binding_request = "Bind the synthetic requester conversation"
        file_request = "Write the external File twice in the current task"
        selected: QueuedInferenceServer
        if native_execution():
            native = NativeCommunicationInference()
            native.answer_when(
                binding_request,
                _native_turn(
                    turns[0].summary,
                    turns[0].code.removesuffix("await suspend()"),
                    turns[1].code.replace("return {}", "{}"),
                ),
            )
            native.answer_when(file_request, turns[2].replace("return True", "True"))
            selected = native
        else:
            selected = QueuedInferenceServer(turns)
        with selected as inference:
            await configure_local_provider(store, inference.port, monkeypatch)
            async with open_lane_host(store) as host:
                try:
                    if not isinstance(inference, NativeCommunicationInference):
                        inference.hold_first_response()
                    catalog = await host.http.get("/ui-api/v1/plugins/catalog")
                    assert catalog.status_code == 200, catalog.text
                    version = next(
                        item["latest_version"]
                        for item in catalog.json()["packages"]
                        if item["name"] == "feishu"
                    )
                    activated = await host.http.post(
                        f"/ui-api/v1/plugins/feishu/{version}/activate",
                        params={"scope": "instance"},
                        headers=headers("activate-feishu", "activate-feishu"),
                    )
                    assert activated.status_code == 200, activated.text
                    configured = await host.http.post(
                        f"/ui-api/v1/plugins/feishu/{version}/config",
                        json={
                            "values": {
                                "profiles": [
                                    {
                                        "name": "main",
                                        "enabled": True,
                                        "fields": {
                                            "app_id": transport.app_id,
                                            "app_secret": "synthetic-app-secret",
                                        },
                                        "account_identity": {
                                            "principal": transport.app_id,
                                            "service": "https://open.feishu.cn",
                                        },
                                    }
                                ]
                            }
                        },
                        headers=headers("configure-feishu", "configure-feishu"),
                    )
                    assert configured.status_code == 200, configured.text
                    with anyio.fail_after(RUNTIME_OBSERVATION_BUDGET_SECONDS):
                        await transport.message(
                            "discover-chat", "Discover this conversation"
                        )
                    created = await host.sdk.contexts.create(
                        ContextCreateRequest(
                            instructions=(
                                "IM requester test."
                                if isinstance(inference, NativeCommunicationInference)
                                else binding_request
                            ),
                            spec=ContextCreateSpec(
                                model_id=SCRIPTED_MODEL_ID,
                                mcp_servers=(),
                                # A permission-rule draft is not a creation field. A stored rule does not grant or deny.
                            ),
                        ),
                        idempotency_key=IdempotencyKey("im-file-requester"),
                    )
                    assert isinstance(created, Success), created
                    owner = str(created.unwrap().context_id)
                    await _grant_requester(host, owner, transport)
                    state = host_server_state(host.app)
                    if isinstance(inference, NativeCommunicationInference):
                        await post_directed_message(host, owner, binding_request)
                        await wait_for_communication_code(state, owner, 1)
                        # The bound conversation's discovered message reaches
                        # the Context once; its inference ends before the
                        # requester asks, so the request starts its own.
                        initialized = await wait_for_context_state(
                            state,
                            context_id=owner,
                            predicate=lambda current: any(
                                isinstance(item.content, TextMessageContent)
                                and item.content.text == "Discover this conversation"
                                for item in current.communication.all_messages()
                            )
                            and current.code_runs.active_inference() is None
                            and all(
                                item.claimed_by is not None
                                for item in current.inbox.all_entries()
                            ),
                            what="the discovered message's inference to end",
                        )
                    else:
                        inference.release_first_response()
                        initialized = await wait_for_context_state(
                            state,
                            context_id=owner,
                            predicate=lambda current: run_outcome(current).status
                            is not RunOutcomeStatus.PENDING
                            or any(run.phase is RunPhase.FAILED for run in current.runs)
                            or any(
                                step.terminal is not None
                                and step.terminal.error is not None
                                for step in current.steps
                            ),
                            what="initial conversation binding completes before an IM task",
                        )
                    assert all(
                        run.phase is not RunPhase.FAILED for run in initialized.runs
                    ), [(run.phase, run.error) for run in initialized.runs]
                    assert all(
                        step.terminal is None or step.terminal.error is None
                        for step in initialized.steps
                    ), [(step.step_id, step.terminal) for step in initialized.steps]
                    with anyio.fail_after(RUNTIME_OBSERVATION_BUDGET_SECONDS):
                        await transport.message(
                            "file-request",
                            file_request,
                        )
                        admitted = await wait_for_context_state(
                            state,
                            context_id=owner,
                            predicate=lambda current: any(
                                isinstance(item.content, InteractionRequestContent)
                                and isinstance(item.content.request, ApprovalRequest)
                                for item in current.communication.all_messages()
                            )
                            or any(
                                item.request.name == "file.python_io"
                                and item.error is not None
                                for item in current.operations.operations
                            ),
                            what="the native authorization card or its exact preparation refusal",
                        )
                        assert any(
                            isinstance(item.content, InteractionRequestContent)
                            and isinstance(item.content.request, ApprovalRequest)
                            for item in admitted.communication.all_messages()
                        ), [
                            item.error.developer.summary
                            for item in admitted.operations.operations
                            if item.request.name == "file.python_io"
                            and item.error is not None
                        ]
                        await transport.card_sent.wait()
                    card = transport.cards[-1]
                    buttons = card_values(card)
                    # Task is the provider's approve button; continuing uses the
                    # same typed SDK action with the canonical durable decision.
                    value = next(
                        item
                        for item in buttons
                        if item["response"]["decision"]
                        == ("deny" if decision == "deny" else "approve")
                    )
                    value = {
                        **value,
                        "response": {**value["response"], "decision": decision},
                    }
                    before = await wait_for_context_state(
                        state,
                        context_id=owner,
                        predicate=lambda current: any(
                            isinstance(item.content, InteractionRequestContent)
                            for item in current.communication.all_messages()
                        ),
                        what="the exact automatic File request is committed",
                    )
                    request_id = value["request_message_id"]
                    request = before.communication.posted_message(request_id)
                    assert isinstance(request.content, InteractionRequestContent)
                    approval = request.content.request
                    assert isinstance(approval, ApprovalRequest)
                    requirements = tuple(
                        requirement
                        for permission in approval.permissions
                        for requirement in permission.requirements
                    )
                    assert len(requirements) == 1
                    requirement = requirements[0]
                    assert isinstance(requirement.object, FilesystemPermissionObject)
                    assert requirement.object.path == str(source)
                    assert requirement.level is PermissionLevel.READ_WRITE
                    assert approval.goal_epoch == before.record.permission_goal_epoch
                    if isinstance(inference, NativeCommunicationInference):
                        [incoming] = [
                            message
                            for message in before.communication.all_messages()
                            if isinstance(message.content, TextMessageContent)
                            and message.content.text == file_request
                        ]
                        assert request.content.from_code
                        assert request.channel_id == incoming.channel_id
                    else:
                        assert (
                            request.channel_id
                            == run_by_id(
                                before, request.content.run_id
                            ).invocation.communication_origin.channel_id
                        )
                    pending = tuple(
                        item
                        for item in before.operations.operations
                        if item.outcome is None
                        and item.run_id == request.content.run_id
                        and item.request.name == "file.python_io"
                    )
                    assert len(pending) == 1, before.operations
                    original = pending[0]
                    if isinstance(inference, NativeCommunicationInference):
                        assert isinstance(original.origin, CodeRunOperationOrigin)
                        [record] = [
                            record
                            for record in before.code_runs.records
                            if record.claim_id == original.origin.claim_message_id
                        ]
                        submission = before.code_runs.submission(record.code_run_id)
                        assert submission is not None
                        assert submission.inference_origin is not None
                        assert (
                            submission.inference_origin.input_message_id
                            == incoming.message_id
                        )
                        assert submission.conversation_reply_to is None
                    assert source.read_text() == "unapproved external bytes"
                    with anyio.fail_after(RUNTIME_OBSERVATION_BUDGET_SECONDS):
                        await transport.click(value)
                    after = await wait_for_context_state(
                        state,
                        context_id=owner,
                        predicate=lambda current: interaction_response_for(
                            current.communication, request.message_id
                        )
                        is not None,
                        what="the SDK click commits through the sole interaction writer",
                    )
                    after = await wait_for_context_state(
                        state,
                        context_id=owner,
                        predicate=lambda current: current.operations.require(
                            original.operation_id
                        ).outcome
                        is not None
                        and (
                            len(current.code_runs.settled) >= 2
                            if isinstance(inference, NativeCommunicationInference)
                            else run_outcome(current).status
                            is not RunOutcomeStatus.PENDING
                            or any(
                                step.terminal is not None
                                and step.terminal.error is not None
                                for step in current.steps
                            )
                        ),
                        what="the original outside write resumes after its IM answer",
                    )
                    assert all(
                        step.terminal is None or step.terminal.error is None
                        for step in after.steps
                    ), [(step.step_id, step.terminal) for step in after.steps]
                    if isinstance(inference, NativeCommunicationInference):
                        await wait_for_communication_code(state, owner, 2)
                    settled = after.operations.require(original.operation_id)
                    allowed = decision != "deny"
                    assert (settled.outcome is OperationOutcome.SUCCEEDED) is allowed
                    assert source.read_text() == (
                        "second approved write"
                        if allowed
                        else "unapproved external bytes"
                    )
                    assert len(transport.cards) == 1
                    stored = tuple(
                        entry
                        for entry in state.services.runtime.state.settings.always_allow
                        if entry.target == str(source)
                    )
                    assert len(stored) == (1 if decision == "always" else 0)
                    if stored:
                        assert stored[0].kind.value == "write-outside"
                    rules = await host.http.get(
                        f"/ui-api/v1/contexts/{owner}/permissions"
                    )
                    assert rules.status_code == 200, rules.text
                    assert not any(
                        item["object"] == requirement.object.model_dump(mode="json")
                        for item in rules.json()["local_permissions"]["rules"]
                    )
                finally:
                    inference.release_first_response()
                    transport.close()
