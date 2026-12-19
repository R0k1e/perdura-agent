"""Maintenance uses the durable history and idle deadline of a Context."""

from collections.abc import AsyncIterator
from contextlib import asynccontextmanager
from pathlib import Path
from re import fullmatch
from time import time

import anyio
import pytest
from helpers.conversation_runs import (
    answered,
    converse,
    personal_context_id,
    post_directed_message,
)
from helpers.host_context_observation import wait_for_context_state
from helpers.host_state import host_server_state
from helpers.http_sdk_lane_app import open_lane_host
from helpers.instance_settings import set_instance_settings
from helpers.permissions_preview import run_permissions_preview
from helpers.queued_inference import (
    SCRIPTED_MODEL_ID,
    code_tool_turn,
    execute_python_turn,
    scripted_inference,
)
from helpers.runtime_budgets import RUNTIME_OBSERVATION_BUDGET_SECONDS
from helpers.streaming_origin import StreamingOrigin
from helpers.wire_recording_origin import WireRecordingOrigin
from perdura.abi.context import ContextLifecycle
from perdura.abi.execution.run_phase import RunPhase
from perdura.abi.execution.step_mode import StepMode
from perdura.abi.execution.syscall import (
    CodeRunOperationOrigin,
    OperationOutcome,
    OperationPhase,
)
from perdura.abi.notice.message import (
    MessageAuthority,
    MessageSourceKind,
    RuntimeMessageSource,
)
from perdura.abi.notice.message_definition import MessageScope
from perdura.abi.notice.message_name import parse_message_name
from perdura.abi.plugin.endpoint import context_endpoint_id
from perdura.abi.plugin.provider import ModelCompletion
from perdura.abi.plugin.resource import MediaType
from perdura.abi.resource_attachment import ResourceAttachment, SubmittedResource
from perdura.abi.result_reference import PublicationFile
from perdura.abi.tool.communication_message import AWAIT_MESSAGE_REPLY
from perdura.app.context_admission import ContextAdmissionCoordinator
from perdura.app.context_agent_reads import context_execution_history
from perdura.app.context_conversation_dispatch import ContextConversationDispatcher
from perdura.app.context_runtime_queries import ContextRuntimeQueries
from perdura.bootstrap.context_code_residency import ContextCodeRuntimeFactory
from perdura.infra.persistence.context.layout import context_store_path
from perdura.infra.persistence.message_log.current_state_record import (
    read_current_state_partitions,
)
from perdura.infra.runtime.context_execution import ContextRunLoop, ExecuteCodeRun
from perdura.infra.runtime.context_host import ContextHostRuntime
from perdura.infra.runtime.schedule_service import SystemScheduleClock
from perdura.kernel.communication.context_opening import (
    operator_channel_id,
    parent_context_channel_id,
)
from perdura.kernel.communication.message_commands import (
    POST_MESSAGE,
    PostCommunicationMessage,
)
from perdura.kernel.communication.models import MessageContentKind, TextMessageContent
from perdura.kernel.context.code_run_definitions import InferenceEnded
from perdura.kernel.context.code_run_state import CodeRunOutcome, CodeRunSubmission
from perdura.kernel.context.commands import ContextCommandRefused
from perdura.kernel.context.file_permissions import CurrentFilePolicy
from perdura.kernel.context.maintenance_history import (
    COMMIT_MAINTAINED_HISTORY,
    CommitMaintainedHistory,
    apply_maintained_history,
    prepare_maintenance_history,
)
from perdura.kernel.context.metadata_commands import (
    CHANGE_CONTEXT_METADATA,
    ChangeContextMetadata,
)
from perdura.kernel.context.state import ContextState
from perdura.kernel.context.work.commands import (
    CANCEL_WORK,
    COMPLETE_WORK,
    CREATE_WORK,
    START_WORK,
)
from perdura.kernel.context.work.models import (
    CancelWorkItem,
    CompleteWorkItem,
    CreateWorkItem,
    StartWorkItem,
)
from perdura.kernel.context.work.origin import WorkItemOrigin
from perdura.kernel.context.work.records import WorkCancellationReason
from perdura.kernel.messaging.actor_state_partitions import ActorStatePartition
from perdura.kernel.messaging.command import Command
from perdura.kernel.operation.deadline import create_local_deadline
from perdura.kernel.run.maintenance_round import (
    MAINTENANCE_HISTORY_LIMIT,
    MaintainedContextHistory,
    MaintenanceEntry,
)
from perdura.kernel.run.models import SETTLED_RUN_PHASES
from perdura.kernel.run.special_requests import RunMaintenanceRequested
from perdura.primitive.identities import (
    CommandId,
    ContextId,
    LogPosition,
    MessageId,
    OccurredAt,
    RuntimeComponentId,
    WorkItemId,
)
from perdura.sdk import (
    ContextCreateRequest,
    ContextCreateSpec,
    IdempotencyKey,
    PublicContextControlRequest,
)
from perdura.sdk import ContextId as PublicContextId
from returns.result import Success

from tools.perdura_development.scripts.validation.local_launch_contract import (
    LaunchEffect,
    local_launch_effect,
)

pytestmark = pytest.mark.contract_family("runtime.execution")


# Committed progress from the live Python process: one recorded WorkItem creation,
# then a wait that only a cancellation or a restart ends.
_PROGRESS_THEN_WAIT = (
    "import asyncio\n"
    "await work.create('Progress item', done_when='It is recorded.')\n"
    "await asyncio.Event().wait()"
)


@pytest.mark.anyio
async def test_default_instruction_edits_keep_the_legacy_partition_catalog(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.delenv("PERDURA_EXPERIMENTAL_ASYNC_RUNTIME", raising=False)
    async with open_lane_host(tmp_path) as host:
        created = await host.http.post(
            "/ui-api/v1/contexts",
            json={"name": "Review invoices"},
            headers={"Idempotency-Key": "legacy-instructions-workspace"},
        )
        assert created.status_code == 200, created.text
        owner = ContextId(created.json()["context_id"])
        runtime = host_server_state(host.app).services.runtime
        assert isinstance(runtime, ContextHostRuntime)
        for key, edit in (
            ("first-instructions", {"instructions": "Check invoice 42"}),
            ("title-only", {"title": "Invoice review"}),
            ("second-instructions", {"instructions": "Check invoice 43"}),
        ):
            state = await runtime.contexts.current(owner)
            changed = await host.http.patch(
                f"/ui-api/v1/contexts/{owner}",
                json={"expected_revision": state.record.revision, **edit},
                headers={"Idempotency-Key": key},
            )
            assert changed.status_code == 200, changed.text
        assert (
            await runtime.contexts.current(owner)
        ).code_runs.goal_revision.value == 2

    materialization = read_current_state_partitions(
        context_store_path(tmp_path, owner),
        scope=MessageScope.CONTEXT,
        partitions=(ActorStatePartition.CONTEXT_METADATA,),
    )
    assert materialization.root is not None
    assert ActorStatePartition.CONTEXT_CODE_GOAL_REVISION not in {
        item.partition for item in materialization.root.partitions
    }

    async with open_lane_host(tmp_path) as host:
        runtime = host_server_state(host.app).services.runtime
        assert isinstance(runtime, ContextHostRuntime)
        reopened = await runtime.contexts.current(owner)
        assert reopened.record.instructions == "Check invoice 43"
        assert reopened.code_runs.goal_revision.value == 2


_NORMAL = execute_python_turn(
    "Answering the incoming message.",
    'await me.mailbox[me.step][0].reply("done")\nreturn',
)
_MAINTAIN = execute_python_turn("Maintaining the namespace.", "maintained = True")


@pytest.mark.anyio
async def test_short_executions_share_the_maintenance_round_after_restart(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    turns = (_NORMAL, _NORMAL, _NORMAL, _MAINTAIN, _NORMAL, _NORMAL)
    async with scripted_inference(tmp_path, monkeypatch, turns):
        await set_instance_settings(
            tmp_path, ("--observation-window", "1", "--observation-window-ceiling", "2")
        )
        async with open_lane_host(tmp_path) as host:
            context_id = await personal_context_id(host)
            for i in range(3):
                await converse(host, context_id, f"Before maintenance {i}")
            before = host_server_state(host.app).services.runtime.resident_state(
                ContextId(context_id)
            )
            assert [step.mode for step in before.steps] == [StepMode.NORMAL] * 3
            assert len({step.run_id for step in before.steps}) == 3

        async with open_lane_host(tmp_path) as host:
            await converse(host, context_id, "Cross the ceiling")
            await converse(host, context_id, "After the round reset")
            after = host_server_state(host.app).services.runtime.resident_state(
                ContextId(context_id)
            )

    assert [step.mode for step in after.steps] == [
        StepMode.NORMAL,
        StepMode.NORMAL,
        StepMode.NORMAL,
        StepMode.MAINTENANCE,
        StepMode.NORMAL,
        StepMode.NORMAL,
    ]
    frame = after.inbox.frame(after.steps[3].inbox_message_ids[0])
    request = RunMaintenanceRequested.model_validate(frame.payload)
    assert request.effective_interval_steps == 3
    assert tuple(reference.step_id for reference in request.evidence_steps) == tuple(
        step.step_id for step in before.steps
    )


@pytest.mark.anyio
@pytest.mark.parametrize("paused", [False, True])
async def test_idle_schedule_uses_outstanding_steps_once(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, paused: bool
) -> None:
    armed = anyio.Event()
    advance = anyio.Event()
    deadline: OccurredAt | None = None
    clock = SystemScheduleClock.wait_until
    now: float | None = None

    async def wait_until(self: SystemScheduleClock, due: OccurredAt) -> None:
        nonlocal deadline, now
        if due < time() + 1000:
            await clock(self, due)
            return
        deadline = due
        armed.set()
        await advance.wait()
        now = float(due)

    def schedule_time(self: SystemScheduleClock) -> float:
        return time() if now is None else now

    monkeypatch.setattr(SystemScheduleClock, "wait_until", wait_until)
    monkeypatch.setattr(SystemScheduleClock, "now", schedule_time)
    async with scripted_inference(tmp_path, monkeypatch, (_NORMAL,)) as inference:
        async with open_lane_host(tmp_path) as host:
            context_id = await personal_context_id(host)
            state = host_server_state(host.app)
            runtime = state.services.runtime
            assert isinstance(runtime, ContextHostRuntime)
            context = ContextId(context_id)
            assert (
                await runtime.conversations.reconcile_idle_maintenance(
                    context, OccurredAt(time() + 3600), lambda *_: True
                )
                is None
            )
            assert not runtime.resident_state(context).runs
            await converse(host, context_id, "Leave some names to maintain")
            with anyio.fail_after(RUNTIME_OBSERVATION_BUDGET_SECONDS):
                await armed.wait()
            waiting = runtime.resident_state(context)
            assert [step.mode for step in waiting.steps] == [StepMode.NORMAL]
            settled_at = waiting.runs[-1].settled_at
            assert settled_at is not None
            assert deadline == settled_at + 1800
            if paused:
                owner = PublicContextId(context_id)
                current = (await host.sdk.contexts.state(owner)).unwrap()
                (
                    await host.sdk.contexts.pause(
                        owner,
                        PublicContextControlRequest(
                            expected_revision=current.control_revision
                        ),
                        idempotency_key=IdempotencyKey("pause-before-idle"),
                    )
                ).unwrap()
                assert (
                    await runtime.conversations.reconcile_idle_maintenance(
                        context, OccurredAt(time() + 3600), lambda *_: True
                    )
                    is None
                )
                assert len(runtime.resident_state(context).runs) == 1
                return

            assert (
                await runtime.conversations.reconcile_idle_maintenance(
                    context, OccurredAt(time() + 3600), lambda *_: False
                )
                is None
            )
            assert len(runtime.resident_state(context).runs) == 1
            owner = PublicContextId(context_id)
            before = (await host.sdk.contexts.state(owner)).unwrap()
            inference.load((_MAINTAIN,))
            inference.hold_first_response()
            try:
                advance.set()
                assert await anyio.to_thread.run_sync(
                    inference.first_response_requested.wait, 10.0
                )
                during = (await host.sdk.contexts.state(owner)).unwrap()
                assert during.status is before.status
                current = runtime.resident_state(context)
                boundary = current.communication.messages[-1]
                late_message = MessageId("maintenance-concurrent-message")
                await runtime.commands.submit(
                    context,
                    Command(
                        command_id=CommandId("maintenance-concurrent-message"),
                        name=POST_MESSAGE,
                        data=PostCommunicationMessage(
                            channel_id=boundary.channel_id,
                            sender_endpoint_id=context_endpoint_id(context),
                            content=TextMessageContent(
                                kind=MessageContentKind.TEXT,
                                text="Arrived during Maintenance",
                            ),
                            attachments=(),
                            message_id=late_message,
                            occurred_at=OccurredAt(time()),
                            reply_to=None,
                            origin=None,
                        ),
                    ),
                    deadline=create_local_deadline(RUNTIME_OBSERVATION_BUDGET_SECONDS),
                )
                maintained = MaintainedContextHistory(
                    revision=1,
                    channel_id=boundary.channel_id,
                    through_message_id=boundary.message_id,
                    entries=("The user asked to retain working names.",),
                )
                await runtime.commands.submit(
                    context,
                    Command(
                        command_id=CommandId("maintenance-history-edit"),
                        name=COMMIT_MAINTAINED_HISTORY,
                        data=CommitMaintainedHistory(
                            run_id=current.runs[-1].invocation.run_id,
                            history=maintained,
                            message_id=MessageId("maintenance-history-committed"),
                            occurred_at=OccurredAt(time()),
                            source=RuntimeMessageSource(
                                kind=MessageSourceKind.RUNTIME,
                                content_authority=MessageAuthority.RUNTIME,
                                component_id=RuntimeComponentId("maintenance"),
                            ),
                        ),
                    ),
                    deadline=create_local_deadline(RUNTIME_OBSERVATION_BUDGET_SECONDS),
                )
            finally:
                inference.release_first_response()
            settled = await wait_for_context_state(
                state,
                context_id=context_id,
                predicate=lambda snapshot: len(snapshot.runs) == 2
                and snapshot.runs[-1].phase is RunPhase.SUCCEEDED,
                what="the idle Maintenance execution to settle",
            )
            assert settled.maintained_history == maintained
            assert settled.communication.posted_message(boundary.message_id) == boundary
            assert settled.communication.posted_message(
                late_message
            ).content == TextMessageContent(
                kind=MessageContentKind.TEXT, text="Arrived during Maintenance"
            )
            assert [step.mode for step in settled.steps] == [
                StepMode.NORMAL,
                StepMode.MAINTENANCE,
            ]
            after = (await host.sdk.contexts.state(owner)).unwrap()
            assert after.status is before.status
            assert (
                await runtime.conversations.reconcile_idle_maintenance(
                    context, OccurredAt(time() + 3600), lambda *_: True
                )
                is None
            )
            assert len(runtime.resident_state(context).runs) == 2


@pytest.mark.anyio
async def test_a_returned_workspace_runs_no_idle_maintenance(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    keep_watching = execute_python_turn(
        "Keep the workspace watching after it returned.",
        "await events.subscribe(source=events.source.timer.every(3600.0, max_fires=3))\nreturn True",
    )
    async with scripted_inference(tmp_path, monkeypatch, (keep_watching, _MAINTAIN)):
        async with open_lane_host(tmp_path) as host:
            created = await host.sdk.contexts.create(
                ContextCreateRequest(
                    instructions="Return and keep watching",
                    spec=ContextCreateSpec(model_id=SCRIPTED_MODEL_ID, mcp_servers=[]),
                ),
                idempotency_key=IdempotencyKey("returned-workspace"),
            )
            assert isinstance(created, Success), created
            context_id = str(created.unwrap().context_id)
            state = host_server_state(host.app)
            runtime = state.services.runtime
            assert isinstance(runtime, ContextHostRuntime)
            settled = await wait_for_context_state(
                state,
                context_id=context_id,
                predicate=lambda snapshot: bool(snapshot.runs)
                and snapshot.runs[-1].phase in SETTLED_RUN_PHASES,
                what="the workspace Run to return",
            )
            assert settled.record.lifecycle is ContextLifecycle.OPEN
            assert [step.mode for step in settled.steps] == [StepMode.NORMAL]
            context = ContextId(context_id)
            assert (
                await runtime.conversations.reconcile_idle_maintenance(
                    context, OccurredAt(time() + 3600), lambda *_: True
                )
                is None
            )
            await anyio.sleep(1)
            after = runtime.resident_state(context)
            assert len(after.runs) == len(settled.runs)
            assert [step.mode for step in after.steps] == [StepMode.NORMAL]


@pytest.mark.anyio
async def test_native_code_restores_the_committed_context_namespace(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.delenv("PERDURA_EXPERIMENTAL_ASYNC_RUNTIME", raising=False)
    async with scripted_inference(
        tmp_path,
        monkeypatch,
        (
            execute_python_turn(
                "Keep the invoice values in the Context namespace.",
                'invoice_values = [40, 2]\nawait me.mailbox[me.step][0].reply("Saved")\nreturn',
            ),
            execute_python_turn(
                "Update the saved values.",
                "invoice_values.append(8)\nsum(invoice_values)",
            ),
            "The new total is 50.",
            execute_python_turn(
                "Read the saved values and check their provenance.",
                "page = await me.context.history(limit=1)\n"
                "assert page['items'][0]['result'] == '50'\n"
                "older = await me.context.history(limit=1, before=page['next_before'])\n"
                "assert older['items'][0]['step'] == 0 and 'next_before' not in older\n"
                "sum(invoice_values)",
            ),
            "The saved total is 50.",
        ),
    ):
        async with open_lane_host(tmp_path) as host:
            context = await personal_context_id(host)
            await converse(host, context, "Keep the invoice values")
            await wait_for_context_state(
                host_server_state(host.app),
                context_id=context,
                predicate=lambda snapshot: snapshot.namespace_head is not None,
                what="the legacy Step to commit its namespace",
            )

        monkeypatch.setenv("PERDURA_EXPERIMENTAL_ASYNC_RUNTIME", "1")
        async with open_lane_host(tmp_path) as host:
            await post_directed_message(host, context, "Read the saved total")
            observed = await wait_for_context_state(
                host_server_state(host.app),
                context_id=context,
                predicate=lambda snapshot: (
                    bool(snapshot.code_runs.settled)
                    and all(run.phase in SETTLED_RUN_PHASES for run in snapshot.runs)
                ),
                what="native CodeRun to settle after reading the restored namespace",
            )
            (code,) = observed.code_runs.settled
            assert code.outcome is CodeRunOutcome.SUCCEEDED
            assert code.value_excerpt == "50"
            assert code.namespace_commit is not None
            assert code.namespace_commit.predecessor is not None
            first_claim_id = code.claim.claim_id
            assert observed.namespace_head is not None
            assert observed.namespace_head.code_run_claim_id == first_claim_id

        async with open_lane_host(tmp_path) as host:
            await post_directed_message(host, context, "Read the updated total")
            observed = await wait_for_context_state(
                host_server_state(host.app),
                context_id=context,
                predicate=lambda snapshot: len(snapshot.code_runs.settled) == 2,
                what="native CodeRun to settle after a second Host restart",
            )
            second = next(
                code
                for code in observed.code_runs.settled
                if code.claim.claim_id != first_claim_id
            )
            assert second.outcome is CodeRunOutcome.SUCCEEDED
            assert second.value_excerpt == "50"
            assert second.namespace_commit is not None
            assert second.namespace_commit.predecessor is not None
            assert (
                second.namespace_commit.predecessor.code_run_claim_id == first_claim_id
            )
            runtime = host_server_state(host.app).services.runtime
            assert isinstance(runtime, ContextHostRuntime)
            page = await context_execution_history(runtime.contexts, observed, limit=3)
            history = page.items
            assert len(history) == 3
            assert history[0]["step_id"] == observed.steps[0].step_id
            assert history[1]["code_run_id"] != history[2]["code_run_id"]
            assert history[1]["code"] == "invoice_values.append(8)\nsum(invoice_values)"
            assert history[2]["result"] == "50"
            assert "step" not in history[2]
            cursor = history[1]["terminal_message_id"]
            assert isinstance(cursor, str)
            older = await context_execution_history(
                runtime.contexts, observed, limit=1, before=MessageId(cursor)
            )
            assert older.next_before is None
            assert older.items == [history[0]]


@pytest.mark.anyio
@local_launch_effect(
    LaunchEffect.DATA_ONLY,
    reason="The Python program only interpolates a repr-quoted URL from the local streaming fixture and reads its downloaded file.",
)
async def test_native_download_waits_for_the_body_without_blocking_conversation(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("PERDURA_EXPERIMENTAL_ASYNC_RUNTIME", "1")
    with StreamingOrigin() as origin:
        url = origin.url("/gated?count=2&size=65536")
        async with scripted_inference(
            tmp_path,
            monkeypatch,
            (
                code_tool_turn(
                    "Download a file and report its size.",
                    "import asyncio\n"
                    "from pathlib import Path\n"
                    f"transfer = asyncio.ensure_future(web.download({url!r}, filename='sample.bin', timeout=45))\n"
                    "path = await transfer\n"
                    "Path(path).stat().st_size",
                    background=True,
                    notify="never",
                ),
                "The download is still running.",
                "The download has finished.",
            ),
        ):
            run_permissions_preview(tmp_path)
            async with open_lane_host(tmp_path) as host:
                context = await personal_context_id(host)
                anchor = await post_directed_message(
                    host, context, "Download the sample"
                )
                server = host_server_state(host.app)
                waiting = await wait_for_context_state(
                    server,
                    context_id=context,
                    predicate=lambda state: (
                        any(
                            record.request.name == "operation.result.read"
                            and record.phase is OperationPhase.EXECUTING
                            for record in state.operations.operations
                        )
                        and answered(state, anchor)
                    )
                    or bool(state.code_runs.settled),
                    what="the managed Python download to wait for its file",
                )
                assert waiting.code_runs.running, waiting.code_runs.settled
                progress = await host.http.get(
                    f"/ui-api/v1/contexts/{context}/progress"
                )
                assert progress.status_code == 200, progress.text
                assert progress.json()["code_execution"] == {
                    "active": True,
                    "queued": 0,
                    "waits": ["download"],
                }
                channel = operator_channel_id(ContextId(context))
                history = await host.http.get(
                    f"/ui-api/v1/contexts/{context}/channels/{channel}/messages",
                    params={"limit": 50},
                )
                assert history.status_code == 200, history.text
                original = next(
                    msg
                    for msg in history.json()["messages"]
                    if msg["message_id"] == anchor
                )
                (delivery,) = original["run_inbox_deliveries"]
                assert delivery["phase"] == "consumed"
                assert delivery["inference_operation_id"] is not None
                assert delivery["step_id"] is None
                assert await anyio.to_thread.run_sync(
                    origin.first_block_written.wait, 10
                )
                other = await post_directed_message(host, context, "Can you reply now?")
                concurrent = await wait_for_context_state(
                    server,
                    context_id=context,
                    predicate=lambda state: answered(state, other),
                    what="the Agent to reply while the download origin holds the body",
                )
                assert concurrent.code_runs.running[0] == waiting.code_runs.running[0]
                origin.release.set()
                settled = await wait_for_context_state(
                    server,
                    context_id=context,
                    predicate=lambda state: bool(state.code_runs.settled),
                    what="the managed Python download to return its file",
                )
                (completed,) = settled.code_runs.settled
                assert completed.outcome is CodeRunOutcome.SUCCEEDED
                assert completed.value_excerpt == "131072"


@pytest.mark.anyio
@local_launch_effect(
    LaunchEffect.DATA_ONLY,
    reason="The program interpolates a repr-quoted local fixture URL and uses an opaque credential reference.",
)
async def test_native_download_resolves_an_opaque_credential(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("PERDURA_EXPERIMENTAL_ASYNC_RUNTIME", "1")
    with WireRecordingOrigin() as origin:
        async with scripted_inference(
            tmp_path,
            monkeypatch,
            (
                execute_python_turn(
                    "Download the protected file.",
                    "from pathlib import Path\n"
                    "from perdura.abi.plugin.security import OpaqueSecretRef\n"
                    "reference = str(OpaqueSecretRef(name='download_token'))\n"
                    f"path = await web.download({origin.url('/fixture')!r}, "
                    "headers={'Authorization': reference})\n"
                    "Path(path).stat().st_size",
                ),
                "The protected file was downloaded.",
            ),
        ):
            run_permissions_preview(tmp_path)
            async with open_lane_host(tmp_path) as host:
                context = await personal_context_id(host)
                settings = await host.http.get(
                    f"/ui-api/v1/contexts/{context}/settings"
                )
                bound = await host.http.patch(
                    f"/ui-api/v1/contexts/{context}/secrets/download_token",
                    json={
                        "expected_revision": settings.json()["revision"],
                        "decision": "bind",
                        "value": "fixture-download-credential",
                    },
                    headers={"Idempotency-Key": "native-download-credential"},
                )
                assert bound.status_code == 200, bound.text
                await post_directed_message(
                    host, context, "Download the protected file"
                )
                state = await wait_for_context_state(
                    host_server_state(host.app),
                    context_id=context,
                    predicate=lambda snapshot: bool(snapshot.code_runs.settled),
                    what="the credentialed download to settle",
                )
                assert state.code_runs.settled[0].outcome is CodeRunOutcome.SUCCEEDED, (
                    state.code_runs.settled[0].traceback
                )
                assert (
                    dict(origin.only_request_for("/fixture").headers)["authorization"]
                    == "fixture-download-credential"
                )


@pytest.mark.anyio
@local_launch_effect(
    LaunchEffect.DATA_ONLY,
    reason="The program interpolates a repr-quoted local fixture URL and Message ID and cancels the resulting download.",
)
async def test_native_download_cancellation_reaches_the_awaiting_python(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("PERDURA_EXPERIMENTAL_ASYNC_RUNTIME", "1")
    with StreamingOrigin() as origin:
        async with scripted_inference(tmp_path, monkeypatch, ("",)) as inference:
            run_permissions_preview(tmp_path)
            async with open_lane_host(tmp_path) as host:
                context = await personal_context_id(host)
                # The script names the message id once the message exists,
                # before the held first turn answers.
                inference.hold_first_response()
                anchor = await post_directed_message(host, context, "Start a download")
                assert await anyio.to_thread.run_sync(
                    inference.first_response_requested.wait, 10.0
                )
                inference.load(
                    (
                        execute_python_turn(
                            "Cancel the download when the operator replies.",
                            "import asyncio\n"
                            "from perdura.abi.execution.syscall import OperationCancelled\n"
                            "from perdura.abi.tool.communication_message import CommunicationMessageHandle\n"
                            f"download = await web.download({origin.url('/gated?count=2&size=65536')!r}).handle()\n"
                            f"await CommunicationMessageHandle(message_id={anchor!r}).response()\n"
                            "await asyncio.create_task(download.cancel())\n"
                            "try:\n"
                            "    await download\n"
                            "except OperationCancelled:\n"
                            "    result = 1\n"
                            "else:\n"
                            "    result = 0\n"
                            "result",
                        ),
                        "The download was cancelled.",
                    )
                )
                server = host_server_state(host.app)
                waiting = await wait_for_context_state(
                    server,
                    context_id=context,
                    predicate=lambda state: any(
                        op.request.name == AWAIT_MESSAGE_REPLY
                        and op.phase is OperationPhase.EXECUTING
                        for op in state.operations.operations
                    )
                    or bool(state.code_runs.settled),
                    what="the CodeRun to wait for the cancellation message",
                )
                assert waiting.code_runs.running, waiting.code_runs.settled
                assert await anyio.to_thread.run_sync(
                    origin.first_block_written.wait, 10
                )
                channel = operator_channel_id(ContextId(context))
                posted = await host.http.post(
                    f"/api/v1/contexts/{context}/channels/{channel}/messages",
                    json={"message": "Cancel", "reply_to_message_id": anchor},
                    headers={"Idempotency-Key": "native-download-cancel"},
                )
                assert posted.status_code == 200, posted.text
                state = await wait_for_context_state(
                    server,
                    context_id=context,
                    predicate=lambda snapshot: bool(snapshot.code_runs.settled),
                    what="the CodeRun to observe its cancelled download",
                )
                assert state.code_runs.settled[0].value_excerpt == "1"
                assert any(
                    op.request.name == "web.download"
                    and op.outcome is OperationOutcome.CANCELLED
                    for op in state.operations.operations
                )


@pytest.mark.anyio
async def test_code_run_cannot_await_an_unowned_download(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("PERDURA_EXPERIMENTAL_ASYNC_RUNTIME", "1")
    async with scripted_inference(
        tmp_path,
        monkeypatch,
        (
            execute_python_turn(
                "Check whether I can read this download.",
                "from perdura.abi.execution.current_context import get_sandbox_ctx\n"
                "try:\n"
                "    await get_sandbox_ctx().sys_call('operation.result.read', "
                "{'operation_id': 'unknown-download', 'settle_seconds': None})\n"
                "except Exception:\n"
                "    result = 1\n"
                "else:\n"
                "    result = 0\n"
                "result",
            ),
            "The download is unavailable.",
        ),
    ):
        async with open_lane_host(tmp_path) as host:
            context = await personal_context_id(host)
            await post_directed_message(host, context, "Read an unknown download")
            settled = await wait_for_context_state(
                host_server_state(host.app),
                context_id=context,
                predicate=lambda snapshot: bool(snapshot.code_runs.settled),
                what="the CodeRun to receive a refusal for the unknown download",
            )
            assert settled.code_runs.settled[0].value_excerpt == "1", (
                settled.code_runs.settled[0].traceback
            )
            operation = next(
                item
                for item in settled.operations.operations
                if item.request.name == "operation.result.read"
            )
            assert operation.error is not None
            assert operation.error.developer is not None


@local_launch_effect(
    LaunchEffect.DATA_ONLY,
    reason="Accepts one Message ID as repr-quoted data and awaits its reply.",
)
def _await_reply_program(message_id: str) -> str:
    """Await the first reply to the message the model was shown."""

    return (
        "from perdura.abi.tool.communication_message import CommunicationMessageHandle\n"
        f"name = await CommunicationMessageHandle(message_id={message_id!r}).response()\n"
        "len(name['text'])"
    )


@pytest.mark.anyio
async def test_matching_followup_resumes_the_same_code_run(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("PERDURA_EXPERIMENTAL_ASYNC_RUNTIME", "1")
    async with scripted_inference(tmp_path, monkeypatch, ("",)) as inference:
        async with open_lane_host(tmp_path) as host:
            context = await personal_context_id(host)
            # The model reads the message id from its prompt; the script names
            # it once the message exists, before the held first turn answers.
            inference.hold_first_response()
            anchor = await post_directed_message(host, context, "Wait for a filename")
            assert await anyio.to_thread.run_sync(
                inference.first_response_requested.wait, 10.0
            )
            inference.load(
                (
                    code_tool_turn(
                        "Use the filename supplied as a direct reply.",
                        _await_reply_program(anchor),
                        background=True,
                    ),
                    "I am waiting for the filename.",
                    "I can answer while waiting for the filename.",
                    "The filename was received.",
                    "I am ready for another request.",
                )
            )
            server = host_server_state(host.app)
            waiting = await wait_for_context_state(
                server,
                context_id=context,
                predicate=lambda snapshot: bool(snapshot.code_runs.running)
                and any(
                    item.request.name == AWAIT_MESSAGE_REPLY
                    and item.phase is OperationPhase.EXECUTING
                    for item in snapshot.operations.operations
                ),
                what="the original CodeRun to await its anchored reply",
            )
            other = await post_directed_message(host, context, "Can you respond now?")
            still_waiting = await wait_for_context_state(
                server,
                context_id=context,
                predicate=lambda snapshot: answered(snapshot, other),
                what="the independent response to a message outside the awaited thread",
            )
            assert still_waiting.code_runs.running[0] == waiting.code_runs.running[0]
            channel = operator_channel_id(ContextId(context))
            posted = await host.http.post(
                f"/api/v1/contexts/{context}/channels/{channel}/messages",
                json={"message": "invoice.pdf", "reply_to_message_id": anchor},
                headers={"Idempotency-Key": "workspace-input-filename"},
            )
            assert posted.status_code == 200, posted.text
            settled = await wait_for_context_state(
                server,
                context_id=context,
                predicate=lambda snapshot: bool(snapshot.code_runs.settled),
                what="the direct reply to resume the waiting CodeRun",
            )
            (run,) = settled.code_runs.settled
            assert run.claim == waiting.code_runs.running[0]
            assert run.outcome is CodeRunOutcome.SUCCEEDED
            assert run.value_excerpt == "11"
            assert run.namespace_commit is not None
            followup = next(
                msg.message_id
                for msg in settled.communication.messages
                if msg.reply_to == anchor
                and msg.sender_endpoint_id
                == settled.communication.posted_message(anchor).sender_endpoint_id
            )
            barrier = await post_directed_message(host, context, "Are you ready?")
            completed = await wait_for_context_state(
                server,
                context_id=context,
                predicate=lambda snapshot: answered(snapshot, barrier),
                what="ordinary conversation after the CodeRun reply",
            )
            assert not any(
                msg.reply_to == followup for msg in completed.communication.messages
            )


@pytest.mark.anyio
async def test_code_exception_preserves_the_resident_namespace(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("PERDURA_EXPERIMENTAL_ASYNC_RUNTIME", "1")
    async with scripted_inference(
        tmp_path,
        monkeypatch,
        (
            execute_python_turn(
                "Prepare two values before reporting a failed calculation.",
                "import os\nprocess_id = os.getpid()\nvalues = [40, 2]\n"
                "raise ValueError('The original calculation failed')",
            ),
            "The first calculation failed.",
            execute_python_turn(
                "Retry using the values already in the live interpreter.",
                "assert os.getpid() == process_id\nsum(values)",
            ),
            "The saved values total 42.",
        ),
    ):
        async with open_lane_host(tmp_path) as host:
            context = await personal_context_id(host)
            await converse(host, context, "Run the first calculation")
            server = host_server_state(host.app)
            failed = await wait_for_context_state(
                server,
                context_id=context,
                predicate=lambda snapshot: bool(snapshot.code_runs.settled),
                what="the failed CodeRun to settle",
            )
            assert failed.code_runs.settled[0].outcome is CodeRunOutcome.FAILED
            # The live namespace keeps what the failed CodeRun bound, and each
            # settlement commits it.
            assert failed.namespace_head is not None

            await converse(host, context, "Retry using the saved values")
            settled = await wait_for_context_state(
                server,
                context_id=context,
                predicate=lambda snapshot: len(snapshot.code_runs.settled) == 2,
                what="the retry to settle in the resident process",
            )
            retry = settled.code_runs.settled[-1]
            assert retry.outcome is CodeRunOutcome.SUCCEEDED
            assert retry.value_excerpt == "42"
            assert retry.namespace_commit is not None


@pytest.mark.anyio
async def test_host_runs_code_submissions_in_the_native_context_sandbox(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("PERDURA_EXPERIMENTAL_ASYNC_RUNTIME", "1")
    async with scripted_inference(
        tmp_path,
        monkeypatch,
        (
            execute_python_turn(
                "Write the result to a file and return twelve.",
                "from pathlib import Path\n"
                "Path('native-progress.txt').write_text('12')\n"
                "3 * 4",
            ),
            "The result is 12.",
        ),
    ):
        async with open_lane_host(tmp_path) as host:
            context = await personal_context_id(host)
            await converse(host, context, "Compute 3 times 4")
            observed = await wait_for_context_state(
                host_server_state(host.app),
                context_id=context,
                predicate=lambda snapshot: bool(snapshot.code_runs.settled)
                and all(run.phase in SETTLED_RUN_PHASES for run in snapshot.runs),
                what="the CodeRun and its inference to end on the production Host",
            )
            (code,) = observed.code_runs.settled
            assert code.outcome is CodeRunOutcome.SUCCEEDED
            assert code.value_excerpt == "12"
            effects = observed.operations.recent_of_code_run(
                code.claim.claim_id, limit=16
            )
            assert any(
                "write" in effect.request.name
                and effect.outcome is OperationOutcome.SUCCEEDED
                and "native-progress.txt" in str(effect.request.arguments)
                for effect in effects
            )
            assert not observed.steps


@local_launch_effect(
    LaunchEffect.DATA_ONLY,
    reason="Accepts one Context ID as data in a fixed sandbox handoff program.",
)
def _invoice_handoff_program(workspace_id: str, *, twice: bool = False) -> str:
    if fullmatch(r"(?:[0-9a-f]{64}|a_[a-z2-7]{12,52})", workspace_id) is None:
        raise ValueError("Expected a Workspace Context ID")
    invoice = (
        "from perdura.abi.tool.agent_handle import AgentHandle\n"
        f"workspace = AgentHandle(context_id={workspace_id!r})\n"
        "await workspace.send('Check invoice 42')\n"
    )
    if twice:
        invoice += "await workspace.send('Check its payment receipt')\n"
    return invoice + "None"


@local_launch_effect(
    LaunchEffect.DATA_ONLY,
    reason="Accepts a Channel ID, the reply text and a Message ID as repr-quoted data.",
)
def _reply_program(channel_id: str, text: str, handoff_id: str | None = None) -> str:
    """Answer the handoff this inference took, from code.

    Without ``handoff_id`` the handoff is the one the program's ``item`` cites.
    """

    handoff = (
        "item.ref_records[0]['message_id']" if handoff_id is None else repr(handoff_id)
    )
    return (
        "from perdura.abi.tool.communication_message import send_to_channel\n"
        f"await send_to_channel({channel_id!r}, {text!r}, reply_to={handoff})\n"
    )


def noted(state: ContextState, text: str) -> bool:
    """Whether an inference of this Context ended with ``text``, its own note."""

    return any(note.text == text for note in state.code_runs.notes)


def _parent_channel(workspace: str, personal: str) -> str:
    return str(parent_context_channel_id(ContextId(workspace), ContextId(personal)))


@pytest.mark.anyio
async def test_two_handoffs_to_one_workspace_have_distinct_delivery_ids(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("PERDURA_EXPERIMENTAL_ASYNC_RUNTIME", "1")
    recipient: ContextId | None = None
    dispatch = ContextConversationDispatcher.dispatch_pending_context_conversation

    async def hold_recipient(
        dispatcher: ContextConversationDispatcher, context_id: ContextId
    ) -> None:
        if context_id != recipient:
            await dispatch(dispatcher, context_id)

    monkeypatch.setattr(
        ContextConversationDispatcher,
        "dispatch_pending_context_conversation",
        hold_recipient,
    )
    async with scripted_inference(
        tmp_path, monkeypatch, ("Describe invoice review.",)
    ) as inference:
        async with open_lane_host(tmp_path) as host:
            personal = await personal_context_id(host)
            created = (
                await host.sdk.contexts.create(
                    ContextCreateRequest(
                        instructions="Review invoices",
                        spec=ContextCreateSpec(
                            model_id=SCRIPTED_MODEL_ID, mcp_servers=[]
                        ),
                    ),
                    idempotency_key=IdempotencyKey("two-invoice-handoffs"),
                )
            ).unwrap()
            server = host_server_state(host.app)
            workspace = str(created.context_id)
            await wait_for_context_state(
                server,
                context_id=workspace,
                predicate=lambda snapshot: bool(snapshot.runs)
                and snapshot.runs[-1].phase in SETTLED_RUN_PHASES,
                what="the Workspace to complete opening",
            )
            recipient = ContextId(workspace)
            inference.load(
                (
                    execute_python_turn(
                        "Send two independent instructions.",
                        _invoice_handoff_program(workspace, twice=True),
                    ),
                    "",
                )
            )
            first_request = await post_directed_message(
                host, personal, "Check the invoice and payment"
            )
            settled = await wait_for_context_state(
                server,
                context_id=personal,
                predicate=lambda snapshot: bool(snapshot.code_runs.settled)
                and all(run.phase in SETTLED_RUN_PHASES for run in snapshot.runs),
                what="the CodeRun to submit both deliveries",
            )
            (run,) = settled.code_runs.settled
            assert run.outcome is CodeRunOutcome.SUCCEEDED
            runtime = server.services.runtime
            assert isinstance(runtime, ContextHostRuntime)
            messages = runtime.resident_state(recipient).communication.messages
            (invoice, payment) = tuple(
                message
                for message in messages
                if getattr(message.content, "text", None)
                in {"Check invoice 42", "Check its payment receipt"}
            )
            assert invoice.message_id != payment.message_id
            inference.load(
                (
                    execute_python_turn(
                        "Send the follow-up to the same Workspace.",
                        _invoice_handoff_program(workspace),
                    ),
                    "",
                )
            )
            second_request = await post_directed_message(
                host, personal, "Independently check the invoice"
            )
            await wait_for_context_state(
                server,
                context_id=personal,
                predicate=lambda snapshot: len(snapshot.code_runs.settled) == 2
                and all(run.phase in SETTLED_RUN_PHASES for run in snapshot.runs),
                what="the second Personal request to complete its delegation",
            )
            (independent,) = tuple(
                message
                for message in runtime.resident_state(recipient).communication.messages
                if getattr(message.content, "text", None) == "Check invoice 42"
                and message.message_id != invoice.message_id
            )
            requests = (
                (first_request, invoice.message_id, WorkItemId("first-invoice")),
                (
                    second_request,
                    independent.message_id,
                    WorkItemId("independent-invoice"),
                ),
            )
            for _, delivery, work_id in requests:
                submitted = (
                    (
                        CREATE_WORK,
                        CreateWorkItem(
                            work_item_id=work_id,
                            context_id=recipient,
                            goal=str(work_id),
                            origin=WorkItemOrigin.RUNTIME,
                            initial_refs=(delivery,),
                            message_id=MessageId(f"{work_id}-created"),
                            occurred_at=OccurredAt(time()),
                        ),
                    ),
                    (
                        START_WORK,
                        StartWorkItem(
                            work_item_id=work_id,
                            message_id=MessageId(f"{work_id}-started"),
                            occurred_at=OccurredAt(time()),
                        ),
                    ),
                )
                for name, data in submitted:
                    await runtime.commands.submit(
                        recipient,
                        Command(
                            command_id=CommandId(str(data.message_id)),
                            name=name,
                            data=data,
                        ),
                        deadline=create_local_deadline(
                            RUNTIME_OBSERVATION_BUDGET_SECONDS
                        ),
                    )
            projected = await host.http.get(
                "/ui-api/v1/personal/delegations",
                params=[
                    ("request_message_id", str(request)) for request, _, _ in requests
                ],
            )
            assert projected.status_code == 200, projected.text
            assert {
                (
                    row["request_message_id"],
                    row["workspace_id"],
                    row["work_item_id"],
                    row["phase"],
                )
                for row in projected.json()
            } == {
                (str(request), workspace, str(work_id), "active")
                for request, _, work_id in requests
            }
            assert not any(
                message.reply_to in {first_request, second_request}
                for message in runtime.resident_state(
                    ContextId(personal)
                ).communication.messages
            )


@pytest.mark.anyio
@local_launch_effect(
    LaunchEffect.DATA_ONLY,
    reason="The programs quote the streaming fixture URL and the recorded Workspace WorkItem identity as literal data.",
)
async def test_personal_can_await_a_delegated_workspace_work_item(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("PERDURA_EXPERIMENTAL_ASYNC_RUNTIME", "1")
    with StreamingOrigin() as origin:
        async with scripted_inference(
            tmp_path, monkeypatch, ("Workspace ready.",)
        ) as inference:
            run_permissions_preview(tmp_path)
            async with open_lane_host(tmp_path) as host:
                personal = await personal_context_id(host)
                created = (
                    await host.sdk.contexts.create(
                        ContextCreateRequest(
                            instructions="Review invoices",
                            spec=ContextCreateSpec(
                                model_id=SCRIPTED_MODEL_ID, mcp_servers=[]
                            ),
                        ),
                        idempotency_key=IdempotencyKey("await-delegated-workspace"),
                    )
                ).unwrap()
                workspace = str(created.context_id)
                server = host_server_state(host.app)
                await wait_for_context_state(
                    server,
                    context_id=workspace,
                    predicate=lambda state: bool(state.runs)
                    and state.runs[-1].phase in SETTLED_RUN_PHASES,
                    what="the Workspace to finish opening",
                )
                inference.load(
                    (
                        code_tool_turn(
                            "Delegate invoice verification and await the resulting WorkItem.",
                            "from pathlib import Path\n"
                            "from perdura.abi.tool.agent_handle import AgentHandle\n"
                            "from perdura.plugins.builtin.work.tools.work_handle import WorkItemHandle\n"
                            f"workspace = AgentHandle(context_id={workspace!r})\n"
                            "Path('invoice-note.txt').write_text('Verify the amount and date.')\n"
                            "sent = await workspace.send('Check invoice 42', files=['invoice-note.txt'])\n"
                            "receipt = await sent.response()\n"
                            "child = WorkItemHandle(**receipt['work_item'])\n"
                            "result = await child\n"
                            "result['phase']",
                            background=True,
                        ),
                        "I delegated the invoice check.",
                        code_tool_turn(
                            "Start the delegated WorkItem while fetching its evidence.",
                            "item = await work.create('Verify invoice 42', done_when='The invoice has been checked.')\n"
                            "await item.start()\n"
                            f"invoice = web.download({origin.url('/gated?count=2')!r}, timeout=45)\n"
                            "await invoice\n"
                            "await item.complete()\n"
                            "item.phase",
                            background=True,
                        ),
                        "I started checking invoice 42.",
                    )
                )
                await post_directed_message(
                    host, personal, "Delegate invoice verification"
                )
                workspace_waiting = await wait_for_context_state(
                    server,
                    context_id=workspace,
                    predicate=lambda state: any(
                        op.request.name == "operation.result.read"
                        and op.phase is OperationPhase.EXECUTING
                        for op in state.operations.operations
                    )
                    or bool(state.code_runs.settled),
                    what="the Workspace to start its delegated WorkItem",
                )
                assert workspace_waiting.code_runs.running, (
                    workspace_waiting.code_runs.settled
                )
                (child_item,) = workspace_waiting.work.items
                assert child_item.goal == "Verify invoice 42"
                forwarded = next(
                    msg
                    for msg in workspace_waiting.communication.messages
                    if isinstance(msg.content, TextMessageContent)
                    and msg.content.text == "Check invoice 42"
                )
                assert tuple(file.name for file in forwarded.attachments) == (
                    "invoice-note.txt",
                )
                inference.load(
                    (
                        "The delegated work has finished.",
                        "Invoice verification is complete.",
                    )
                )
                waiting = await wait_for_context_state(
                    server,
                    context_id=personal,
                    predicate=lambda state: any(
                        op.request.name == "work.await_completion"
                        and op.phase is OperationPhase.EXECUTING
                        for op in state.operations.operations
                    )
                    or bool(state.code_runs.settled),
                    what="Personal to wait on the active Workspace WorkItem",
                )
                assert waiting.code_runs.running, waiting.code_runs.settled
                origin.release.set()
                done = await wait_for_context_state(
                    server,
                    context_id=personal,
                    predicate=lambda state: bool(state.code_runs.settled),
                    what="the same Personal CodeRun to receive the Workspace terminal",
                )
                assert done.code_runs.settled[-1].claim == waiting.code_runs.running[0]
                assert done.code_runs.settled[-1].value_excerpt == "'completed'"
                # Each settled CodeRun wakes its Context for one closing reply;
                # those wakes are admitted after the CodeRun settles.
                await inference.await_script_consumed()
                for context_id in (workspace, personal):
                    await wait_for_context_state(
                        server,
                        context_id=context_id,
                        predicate=lambda state: not state.code_runs.running
                        and bool(state.runs)
                        and all(run.phase in SETTLED_RUN_PHASES for run in state.runs),
                        what="the delegation's Runs to settle",
                    )
                runtime = server.services.runtime
                assert isinstance(runtime, ContextHostRuntime)
                inference.load(("Invoice 42 was verified.",))
                await converse(host, personal, "Record the verdict for invoice 42.")
                await wait_for_context_state(
                    server,
                    context_id=personal,
                    predicate=lambda state: bool(state.runs)
                    and all(run.phase in SETTLED_RUN_PHASES for run in state.runs),
                    what="the verdict conversation to finish before Maintenance",
                )
                inference.load(
                    (
                        execute_python_turn(
                            "Retain the completed invoice verification.",
                            "entry = args['history'][-1]\n"
                            "args['history'][:] = [dict(entry, text='Invoice 42 verified.')]\n"
                            "args",
                        ),
                    )
                )
                context = ContextId(personal)
                due_at = await runtime.conversations.reconcile_idle_maintenance(
                    context, OccurredAt(time()), lambda *_: True
                )
                assert due_at is not None
                await runtime.conversations.reconcile_idle_maintenance(
                    context, due_at, lambda *_: True
                )
                maintained = await wait_for_context_state(
                    server,
                    context_id=personal,
                    predicate=lambda state: state.maintained_history is not None,
                    what="Maintenance to curate the delegation's conversation",
                )
                assert maintained.maintained_history is not None
                edit = maintained.maintained_history.edit
                assert edit is not None
                assert any(
                    entry.text == "Invoice 42 verified." for entry in edit.history
                )
                assert any(
                    outcome.claim == waiting.code_runs.running[0]
                    and outcome.value_excerpt == "'completed'"
                    for outcome in maintained.code_runs.settled
                )


@pytest.mark.anyio
async def test_native_host_routes_interleaved_workspace_results_after_restart(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("PERDURA_EXPERIMENTAL_ASYNC_RUNTIME", "1")
    paused_deliveries: set[ContextId] = set()
    delayed_reply_owner: ContextId | None = None
    second_report = "Independent invoice verification report"
    dispatch = ContextConversationDispatcher.dispatch_pending_context_conversation

    async def pause_result_delivery(
        dispatcher: ContextConversationDispatcher, context_id: ContextId
    ) -> None:
        if context_id in paused_deliveries:
            return
        if context_id == delayed_reply_owner and any(
            getattr(message.content, "text", None) == second_report
            for message in runtime.resident_state(context_id).communication.messages
        ):
            return
        await dispatch(dispatcher, context_id)

    monkeypatch.setattr(
        ContextConversationDispatcher,
        "dispatch_pending_context_conversation",
        pause_result_delivery,
    )
    opening = execute_python_turn(
        "Keep the Workspace open for future work.",
        "await events.subscribe(source=events.source.timer.every(3600.0, max_fires=3), "
        ")\nTrue",
    )
    async with scripted_inference(tmp_path, monkeypatch, (opening, "")) as inference:
        async with open_lane_host(tmp_path) as host:
            personal = await personal_context_id(host)
            created = (
                await host.sdk.contexts.create(
                    ContextCreateRequest(
                        instructions="Review invoices",
                        spec=ContextCreateSpec(
                            model_id=SCRIPTED_MODEL_ID, mcp_servers=[]
                        ),
                    ),
                    idempotency_key=IdempotencyKey("native-invoice-workspace"),
                )
            ).unwrap()
            workspace = str(created.context_id)
            server = host_server_state(host.app)
            await wait_for_context_state(
                server,
                context_id=workspace,
                predicate=lambda snapshot: bool(snapshot.runs)
                and snapshot.runs[-1].phase in SETTLED_RUN_PHASES,
                what="the Workspace to complete opening",
            )
            permission_path = f"/ui-api/v1/contexts/{workspace}/permissions"
            permission_before = await host.http.get(permission_path)
            assert permission_before.status_code == 200, permission_before.text
            inference.load(
                (
                    execute_python_turn(
                        "Use the invoice working subdirectory.",
                        "import os\nfrom pathlib import Path\n"
                        "Path('invoices').mkdir()\nos.chdir('invoices')\n"
                        "Path('cwd-proof.txt').write_text('ready')\n"
                        "Path.cwd().name",
                    ),
                    "The invoice directory is ready.",
                )
            )
            move_id = await post_directed_message(
                host, workspace, "Work from the invoice subdirectory"
            )
            moved = await wait_for_context_state(
                server,
                context_id=workspace,
                predicate=lambda snapshot: answered(snapshot, move_id),
                what="the Workspace Python process to change its working directory",
            )
            changed_directory = moved.code_runs.settled[-1]
            assert changed_directory.outcome is CodeRunOutcome.SUCCEEDED
            assert changed_directory.value_excerpt == "'invoices'"
            assert (
                await host.http.get(permission_path)
            ).json() == permission_before.json()
            inference.load(
                (
                    execute_python_turn(
                        "Delegate the invoice work.",
                        _invoice_handoff_program(workspace),
                    ),
                    execute_python_turn(
                        "Complete the Workspace's own invoice WorkItem.",
                        "item = await work.create('Invoice 42 work complete', "
                        "done_when='Invoice 42 has been checked.')\n"
                        "await item.start()\n"
                        "from pathlib import Path\n"
                        "Path('managed-invoice.txt').write_text('Invoice 42 verified by Python.')\n"
                        "await item.complete(files=['managed-invoice.txt'])\n"
                        + _reply_program(
                            _parent_channel(workspace, personal),
                            "Invoice 42 was checked.",
                        )
                        + "item.phase",
                    ),
                    "I reported the check.",
                )
            ).answer_when("import AgentHandle", "")
            anchor = await post_directed_message(
                host, personal, "Have the invoice workspace check invoice 42"
            )
            target = await wait_for_context_state(
                server,
                context_id=workspace,
                predicate=lambda snapshot: noted(snapshot, "I reported the check.")
                and any(
                    getattr(message.content, "text", None) == "Invoice 42 was checked."
                    for message in snapshot.communication.messages
                ),
                what="Workspace inference to answer the handoff",
            )
            (handoff,) = tuple(
                message
                for message in target.communication.messages
                if getattr(message.content, "text", None) == "Check invoice 42"
            )
            assert any(
                message.reply_to == handoff.message_id
                and getattr(message.content, "text", None) == "Invoice 42 was checked."
                for message in target.communication.messages
            )
            assert not target.steps
            (work_from_code,) = target.work.items
            assert work_from_code.phase.value == "completed"
            assert tuple(ref.message_id for ref in work_from_code.refs) == (
                handoff.message_id,
            )
            observed = await wait_for_context_state(
                server,
                context_id=personal,
                predicate=lambda snapshot: sum(
                    message.reply_to == anchor
                    and getattr(message.content, "text", None)
                    == "Invoice 42 was checked."
                    for message in snapshot.communication.messages
                )
                == 1
                and any(
                    message.reply_to == anchor
                    and getattr(message.content, "text", None)
                    == "Invoice 42 work complete"
                    for message in snapshot.communication.messages
                )
                and bool(snapshot.code_runs.settled),
                what="the forwarded Workspace reply and the settled handoff",
            )
            (managed_delivery,) = tuple(
                message
                for message in observed.communication.messages
                if message.reply_to == anchor
                and getattr(message.content, "text", None) == "Invoice 42 work complete"
            )
            (managed_attachment,) = managed_delivery.attachments
            assert managed_attachment.name == "managed-invoice.txt"
            live_runtime = server.services.runtime
            assert isinstance(live_runtime, ContextHostRuntime)
            assert (
                live_runtime.resources(ContextId(personal)).read(
                    managed_attachment.resource_id
                )
                == b"Invoice 42 verified by Python."
            )
            (delegation,) = observed.code_runs.settled
            assert delegation.outcome is CodeRunOutcome.SUCCEEDED
            assert delegation.conversation_reply_to == anchor
            assert inference.request_count == 4
            assert not observed.steps
            provider_messages = inference.received_payloads[0]["messages"]
            assert any(
                workspace in str(message.get("content"))
                and "Review invoices" in str(message.get("content"))
                for message in provider_messages
            )

            inference.load(("The latest conversation is separate.",))
            later_anchor = await post_directed_message(
                host, personal, "A separate question"
            )
            await wait_for_context_state(
                server,
                context_id=personal,
                predicate=lambda snapshot: answered(snapshot, later_anchor),
                what="an unrelated Personal request to end its inference",
            )
            runtime = server.services.runtime
            assert isinstance(runtime, ContextHostRuntime)
            owner = ContextId(workspace)
            paused_deliveries.add(owner)
            work = WorkItemId("verify-invoice-result")
            at = OccurredAt(time())
            source = runtime.resources(owner)
            invoice = b"Invoice 42: checked."
            resource = await source.register(
                idempotency_key=IdempotencyKey("invoice-report-file"),
                data=invoice,
                media_type=MediaType("text/plain"),
                occurred_at=at,
            )
            reply_id = MessageId("invoice-workspace-reply-with-file")
            await runtime.commands.submit(
                owner,
                Command(
                    command_id=CommandId(str(reply_id)),
                    name=POST_MESSAGE,
                    data=PostCommunicationMessage(
                        channel_id=parent_context_channel_id(
                            owner, ContextId(personal)
                        ),
                        sender_endpoint_id=context_endpoint_id(owner),
                        content=TextMessageContent(
                            kind=MessageContentKind.TEXT,
                            text="Attached invoice evidence",
                        ),
                        attachments=(
                            ResourceAttachment(
                                resource_id=resource, name="evidence.txt"
                            ),
                        ),
                        reply_to=handoff.message_id,
                        message_id=reply_id,
                        occurred_at=at,
                        origin=None,
                    ),
                ),
                deadline=create_local_deadline(RUNTIME_OBSERVATION_BUDGET_SECONDS),
            )
            for name, data in (
                (
                    CREATE_WORK,
                    CreateWorkItem(
                        work_item_id=work,
                        context_id=owner,
                        goal="Verify invoice 42",
                        initial_refs=(handoff.message_id,),
                        origin=WorkItemOrigin.RUNTIME,
                        message_id=MessageId("invoice-work-created"),
                        occurred_at=at,
                    ),
                ),
                (
                    START_WORK,
                    StartWorkItem(
                        work_item_id=work,
                        message_id=MessageId("invoice-work-started"),
                        occurred_at=at,
                    ),
                ),
                (
                    COMPLETE_WORK,
                    CompleteWorkItem(
                        work_item_id=work,
                        title="Invoice verification report",
                        files=(
                            PublicationFile(
                                path="report.txt",
                                resource=SubmittedResource(
                                    resource_id=resource, name="report.txt"
                                ),
                            ),
                        ),
                        message_id=MessageId("invoice-work-completed"),
                        occurred_at=at,
                    ),
                ),
            ):
                await runtime.commands.submit(
                    owner,
                    Command(
                        command_id=CommandId(str(data.message_id)), name=name, data=data
                    ),
                    deadline=create_local_deadline(RUNTIME_OBSERVATION_BUDGET_SECONDS),
                )

            assert not any(
                getattr(message.content, "text", None) == "Invoice verification report"
                for message in runtime.resident_state(
                    ContextId(personal)
                ).communication.messages
            )

            inference.load((opening, ""))
            second = (
                await host.sdk.contexts.create(
                    ContextCreateRequest(
                        instructions="Independently review invoices",
                        spec=ContextCreateSpec(
                            model_id=SCRIPTED_MODEL_ID, mcp_servers=[]
                        ),
                    ),
                    idempotency_key=IdempotencyKey("native-second-invoice-workspace"),
                )
            ).unwrap()
            second_owner = ContextId(second.context_id)
            await wait_for_context_state(
                server,
                context_id=str(second_owner),
                predicate=lambda snapshot: bool(snapshot.runs)
                and snapshot.runs[-1].phase in SETTLED_RUN_PHASES,
                what="the second Workspace to complete opening",
            )
            delayed_reply_owner = second_owner
            # The second Workspace's first turn is held until the handoff it
            # answers exists, so its script can name that message.
            inference.load(("",)).answer_when(
                "second workspace independently",
                execute_python_turn(
                    "Delegate the independent invoice check.",
                    _invoice_handoff_program(str(second_owner)),
                ),
            ).answer_when("import AgentHandle", "")
            inference.hold_first_response()
            second_anchor = await post_directed_message(
                host,
                personal,
                "Have the second workspace independently check invoice 42",
            )
            assert await anyio.to_thread.run_sync(
                inference.first_response_requested.wait,
                RUNTIME_OBSERVATION_BUDGET_SECONDS,
            )
            (second_handoff,) = tuple(
                message.message_id
                for message in runtime.resident_state(
                    second_owner
                ).communication.messages
                if getattr(message.content, "text", None) == "Check invoice 42"
            )
            # The held turn was counted before the script that answers it.
            held_requests = inference.request_count
            inference.load(
                (
                    execute_python_turn(
                        "Report the independent check.",
                        _reply_program(
                            _parent_channel(str(second_owner), personal),
                            second_report,
                            str(second_handoff),
                        )
                        + "None",
                    ),
                    "",
                )
            ).answer_when("import AgentHandle", "")
            await wait_for_context_state(
                server,
                context_id=str(second_owner),
                predicate=lambda snapshot: any(
                    getattr(message.content, "text", None) == second_report
                    for message in snapshot.communication.messages
                ),
                what="the second Workspace to persist its reply",
            )
            assert not any(
                getattr(message.content, "text", None) == second_report
                for message in runtime.resident_state(
                    ContextId(personal)
                ).communication.messages
            )
            # Its follow-up turn ends before the restart; a host stop would
            # otherwise end that turn without consuming its scripted answer.
            await wait_for_context_state(
                server,
                context_id=str(second_owner),
                predicate=lambda snapshot: bool(snapshot.runs)
                and snapshot.runs[-1].phase in SETTLED_RUN_PHASES,
                what="the second Workspace to end its turn",
            )

            requests = [
                ("request_message_id", str(item))
                for item in (anchor, second_anchor, later_anchor)
            ]
            response = await host.http.get(
                "/ui-api/v1/personal/delegations", params=requests
            )
            assert response.status_code == 200, response.text
            delegations = response.json()
            assert {
                (
                    row["request_message_id"],
                    row["workspace_id"],
                    row["work_item_id"],
                    row["phase"],
                )
                for row in delegations
            } == {
                (str(anchor), workspace, str(work), "completed"),
                (str(anchor), workspace, str(work_from_code.work_item_id), "completed"),
            }

        paused_deliveries.clear()
        delayed_reply_owner = None
        async with open_lane_host(tmp_path) as host:
            server = host_server_state(host.app)
            refreshed = await host.http.get(
                "/ui-api/v1/personal/delegations", params=requests
            )
            assert refreshed.status_code == 200, refreshed.text
            assert refreshed.json() == delegations
            result = await wait_for_context_state(
                server,
                context_id=personal,
                predicate=lambda snapshot: any(
                    message.reply_to == anchor
                    and getattr(message.content, "text", None)
                    == "Invoice verification report"
                    for message in snapshot.communication.messages
                )
                and any(
                    message.reply_to == second_anchor
                    and getattr(message.content, "text", None) == second_report
                    for message in snapshot.communication.messages
                )
                and any(
                    message.reply_to == anchor
                    and getattr(message.content, "text", None)
                    == "Attached invoice evidence"
                    for message in snapshot.communication.messages
                ),
                what="the background result on the original Personal request",
            )
            (delivery,) = tuple(
                message
                for message in result.communication.messages
                if getattr(message.content, "text", None)
                == "Invoice verification report"
            )
            assert delivery.reply_to == anchor
            (attachment,) = delivery.attachments
            assert attachment.name == "report.txt"
            runtime = server.services.runtime
            assert isinstance(runtime, ContextHostRuntime)
            assert (
                runtime.resources(ContextId(personal)).read(attachment.resource_id)
                == invoice
            )
            await runtime.conversations.dispatch_pending_context_conversation(
                ContextId(workspace)
            )
            await runtime.conversations.dispatch_pending_context_conversation(
                second_owner
            )
            projected = runtime.resident_state(ContextId(personal))
            for title, expected_anchor in (
                ("Invoice verification report", anchor),
                (second_report, second_anchor),
                ("Attached invoice evidence", anchor),
            ):
                assert [
                    message.reply_to
                    for message in projected.communication.messages
                    if getattr(message.content, "text", None) == title
                ] == [expected_anchor]
            evidence_reply = next(
                message
                for message in projected.communication.messages
                if getattr(message.content, "text", None) == "Attached invoice evidence"
            )
            (evidence,) = evidence_reply.attachments
            assert evidence.name == "evidence.txt"
            assert (
                runtime.resources(ContextId(personal)).read(evidence.resource_id)
                == invoice
            )
            # The delegation, the report, its settlement wake and the Personal
            # follow-up. The second Workspace ended its turn before the restart,
            # so the count is read once every scripted answer is consumed.
            await inference.await_script_consumed()
            assert held_requests + inference.request_count == 4

            cancelled_id = WorkItemId("cancelled-invoice-review")
            sibling_id = WorkItemId("active-invoice-review")
            for item_id in (cancelled_id, sibling_id):
                for name, data in (
                    (
                        CREATE_WORK,
                        CreateWorkItem(
                            work_item_id=item_id,
                            context_id=owner,
                            goal=f"Review {item_id}",
                            initial_refs=(handoff.message_id,),
                            origin=WorkItemOrigin.RUNTIME,
                            message_id=MessageId(f"{item_id}-created"),
                            occurred_at=OccurredAt(time()),
                        ),
                    ),
                    (
                        START_WORK,
                        StartWorkItem(
                            work_item_id=item_id,
                            message_id=MessageId(f"{item_id}-started"),
                            occurred_at=OccurredAt(time()),
                        ),
                    ),
                ):
                    await runtime.commands.submit(
                        owner,
                        Command(
                            command_id=CommandId(str(data.message_id)),
                            name=name,
                            data=data,
                        ),
                        deadline=create_local_deadline(
                            RUNTIME_OBSERVATION_BUDGET_SECONDS
                        ),
                    )
            cancel_url = (
                f"/ui-api/v1/personal/delegations/{workspace}/{cancelled_id}:cancel"
            )
            wrong = await host.http.post(
                cancel_url,
                params={"request_message_id": str(later_anchor)},
                headers={"Idempotency-Key": "wrong-invoice-request"},
            )
            assert wrong.status_code == 404, wrong.text
            for _ in range(2):
                cancelled = await host.http.post(
                    cancel_url,
                    params={"request_message_id": str(anchor)},
                    headers={"Idempotency-Key": "cancel-invoice-review"},
                )
                assert cancelled.status_code == 204, cancelled.text
            snapshot = await runtime.current(owner)
            assert snapshot.work.require(cancelled_id).phase.value == "cancelled"
            assert snapshot.work.require(sibling_id).phase.value == "active"


@pytest.mark.anyio
async def test_native_host_replies_during_code_and_recovers_its_interrupted_claim(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("PERDURA_EXPERIMENTAL_ASYNC_RUNTIME", "1")
    async with scripted_inference(
        tmp_path,
        monkeypatch,
        (
            code_tool_turn(
                "Record some progress and wait for more work.",
                _PROGRESS_THEN_WAIT,
                background=True,
            ),
            "The job is running.",
            "I can reply while the job is running.",
            "The earlier job was interrupted.",
        ),
    ) as inference:
        async with open_lane_host(tmp_path) as host:
            context = await personal_context_id(host)
            await post_directed_message(host, context, "Start the long job")
            server = host_server_state(host.app)
            running = await wait_for_context_state(
                server,
                context_id=context,
                predicate=lambda snapshot: bool(snapshot.code_runs.running)
                and any(
                    str(operation.request.name) == "work.create"
                    and operation.outcome is OperationOutcome.SUCCEEDED
                    for operation in snapshot.operations.operations
                ),
                what="committed progress from the live Python process",
            )
            claim = running.code_runs.running[0]
            assert claim is not None
            follow_up = await post_directed_message(host, context, "Can you reply now?")
            replied = await wait_for_context_state(
                server,
                context_id=context,
                predicate=lambda snapshot: answered(snapshot, follow_up),
                what="an independent inference while the CodeRun waits",
            )
            assert replied.code_runs.running[0] == claim

        async with open_lane_host(tmp_path) as host:
            (await host.sdk.contexts.state(PublicContextId(context))).unwrap()
            recovered = await wait_for_context_state(
                host_server_state(host.app),
                context_id=context,
                predicate=lambda snapshot: bool(snapshot.code_runs.settled)
                and len(snapshot.runs) > len(replied.runs)
                and all(run.phase in SETTLED_RUN_PHASES for run in snapshot.runs),
                what="the recovered CodeRun outcome to wake an inference",
            )
            (settlement,) = recovered.code_runs.settled
            assert settlement.outcome is CodeRunOutcome.INTERRUPTED
            assert settlement.claim == claim
            (progress,) = running.operations.recent_of_code_run(
                claim.claim_id, limit=16
            )
            assert progress.request.name == "work.create"
            assert progress.outcome is OperationOutcome.SUCCEEDED
            assert any(
                str(progress.terminal_message_id) in str(message.get("content"))
                and "work.create" in str(message.get("content"))
                for message in inference.received_payloads[-1]["messages"]
            )
            assert not recovered.code_runs.running
            assert not recovered.steps


@pytest.mark.anyio
async def test_maintenance_freezes_each_workspace_channel_independently(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("PERDURA_EXPERIMENTAL_ASYNC_RUNTIME", "1")
    async with scripted_inference(
        tmp_path,
        monkeypatch,
        (
            execute_python_turn(
                "Open the Workspace for invoice updates.",
                "await events.subscribe(source=events.source.timer.every(3600.0, max_fires=3), "
                ")\nTrue",
            ),
            "",
            "Invoice status noted.",
        ),
    ):
        async with open_lane_host(tmp_path) as host:
            personal = ContextId(await personal_context_id(host))
            created = (
                await host.sdk.contexts.create(
                    ContextCreateRequest(
                        instructions="Review invoices",
                        spec=ContextCreateSpec(
                            model_id=SCRIPTED_MODEL_ID, mcp_servers=[]
                        ),
                    ),
                    idempotency_key=IdempotencyKey("maintenance-workspace-channels"),
                )
            ).unwrap()
            owner = ContextId(str(created.context_id))
            server = host_server_state(host.app)
            runtime = server.services.runtime
            assert isinstance(runtime, ContextHostRuntime)
            await wait_for_context_state(
                server,
                context_id=str(owner),
                predicate=lambda snapshot: bool(snapshot.runs)
                and snapshot.runs[-1].phase in SETTLED_RUN_PHASES,
                what="the Workspace to complete opening",
            )
            await converse(host, str(owner), "Record the invoice status")
            parent_channel = parent_context_channel_id(owner, personal)

            async def report(identity: str) -> MessageId:
                message_id = MessageId(identity)
                await runtime.commands.submit(
                    owner,
                    Command(
                        command_id=CommandId(identity),
                        name=POST_MESSAGE,
                        data=PostCommunicationMessage(
                            channel_id=parent_channel,
                            sender_endpoint_id=context_endpoint_id(owner),
                            content=TextMessageContent(
                                kind=MessageContentKind.TEXT, text=identity
                            ),
                            attachments=(),
                            message_id=message_id,
                            occurred_at=OccurredAt(time()),
                            reply_to=None,
                            origin=None,
                        ),
                    ),
                    deadline=create_local_deadline(RUNTIME_OBSERVATION_BUDGET_SECONDS),
                )
                return message_id

            parent_source = await report("Invoice status for Personal")
            before = await runtime.contexts.snapshot(owner)
            prepared = prepare_maintenance_history(before)
            assert prepared is not None and prepared.edit is not None
            assert prepared.through(parent_channel) == parent_source
            assert len(prepared.boundaries()) == 2
            assert len({entry.channel_id for entry in prepared.edit.history}) == 2

            late = await report("Late parent-channel update")
            current = await runtime.contexts.snapshot(owner)
            conflicting = prepared.edit.history[-1].model_copy(
                update={"sources": (late,)}
            )
            invalid = prepared.model_copy(
                update={
                    "edit": prepared.edit.model_copy(update={"history": (conflicting,)})
                }
            )
            with pytest.raises(ContextCommandRefused, match="frozen channel range"):
                apply_maintained_history(current, invalid)
            accepted = apply_maintained_history(current, prepared)
            assert accepted.maintained_history is not None
            assert accepted.maintained_history.edit == prepared.edit
            assert accepted.maintained_history.boundaries() == prepared.boundaries()
            next_edit = prepare_maintenance_history(accepted)
            assert next_edit is not None and next_edit.edit is not None
            assert next_edit.through(parent_channel) == late
            assert next_edit.edit.history[-1].sources == (late,)

            full_history = (
                *prepared.edit.history,
                *(
                    MaintenanceEntry(id=f"retained-{index}", text="Keep this evidence")
                    for index in range(
                        MAINTENANCE_HISTORY_LIMIT - len(prepared.edit.history)
                    )
                ),
            )
            full = prepared.model_copy(
                update={
                    "edit": prepared.edit.model_copy(update={"history": full_history})
                }
            )
            filled = apply_maintained_history(current, full)
            page = prepare_maintenance_history(filled)
            assert page is not None and page.edit is not None and page.page is not None
            assert page.through(parent_channel) == late
            assert page.edit.history[-1].sources == (late,)
            left, right = page.page.start, page.page.stop
            unseen = full_history[right:]
            assert unseen
            changed = page.edit.history[0].model_copy(
                update={"text": "Reviewed in the first page"}
            )
            edit = page.edit.model_copy(
                update={"history": (changed, *page.edit.history[1:])}
            )
            collected = apply_maintained_history(
                filled, page.model_copy(update={"edit": edit})
            )
            assert collected.maintained_history is not None
            assert collected.maintained_history.edit is not None
            assert collected.maintained_history.edit.history == (
                *full_history[:left],
                *edit.history,
                *unseen,
            )
            conflicting_id = changed.model_copy(update={"id": unseen[-1].id})
            duplicate = edit.model_copy(
                update={"history": (conflicting_id, *edit.history[1:])}
            )
            with pytest.raises(
                ContextCommandRefused, match="unique outside the edited page"
            ):
                apply_maintained_history(
                    filled, page.model_copy(update={"edit": duplicate})
                )
            with pytest.raises(
                ContextCommandRefused, match="outdated history revision"
            ):
                apply_maintained_history(collected, page)
            reopened = prepare_maintenance_history(collected)
            assert reopened is not None and reopened.edit is not None
            assert reopened.edit.history == unseen
            erased = reopened.edit.model_copy(update={"history": ()})
            compacted = apply_maintained_history(
                collected, reopened.model_copy(update={"edit": erased})
            )
            assert compacted.maintained_history is not None
            assert compacted.maintained_history.edit is not None
            assert compacted.maintained_history.edit.history == (
                *full_history[:left],
                *edit.history,
            )


@pytest.mark.anyio
async def test_native_maintenance_preserves_the_live_tail_and_projects_it_after_restart(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("PERDURA_EXPERIMENTAL_ASYNC_RUNTIME", "1")
    initial = "Keep the approved invoice status"
    summary = "The invoice status is approved."
    late = "The payment date is Friday"
    async with scripted_inference(
        tmp_path, monkeypatch, ("I saved the status.",)
    ) as inference:
        async with open_lane_host(tmp_path) as host:
            context_id = await personal_context_id(host)
            await converse(host, context_id, initial)
            state = host_server_state(host.app)
            runtime = state.services.runtime
            assert isinstance(runtime, ContextHostRuntime)
            context = ContextId(context_id)
            previous = await wait_for_context_state(
                state,
                context_id=context_id,
                predicate=lambda snapshot: bool(snapshot.runs)
                and all(run.phase in SETTLED_RUN_PHASES for run in snapshot.runs),
                what="the ordinary conversation to finish before Maintenance",
            )
            boundary = previous.communication.messages[-1]
            inference.load(
                (
                    execute_python_turn(
                        "Curate the approved invoice status.",
                        "first = args['history'][0]\n"
                        "args['standing_context'][:] = [dict(first, id='approval', text='Retain the approval outcome.')]\n"
                        f"args['history'][:] = [dict(args['history'][-1], text={summary!r})]\n"
                        "args",
                    ),
                    "I saved the payment date.",
                )
            )
            inference.hold_first_response()
            try:
                due_at = await runtime.conversations.reconcile_idle_maintenance(
                    context, OccurredAt(time()), lambda *_: True
                )
                assert due_at is not None
                await runtime.conversations.reconcile_idle_maintenance(
                    context, due_at, lambda *_: True
                )
                assert await anyio.to_thread.run_sync(
                    inference.first_response_requested.wait, 10.0
                )
                late_id = await post_directed_message(host, context_id, late)
            finally:
                inference.release_first_response()
            settled = await wait_for_context_state(
                state,
                context_id=context_id,
                predicate=lambda snapshot: bool(snapshot.code_runs.settled)
                and answered(snapshot, late_id),
                what="the Maintenance CodeRun and the concurrent message's inference",
            )
            maintained = settled.maintained_history
            assert maintained is not None, [
                (item.outcome, item.detail, item.traceback)
                for item in settled.code_runs.settled
            ]
            assert maintained.through_message_id == boundary.message_id
            assert maintained.edit is not None
            (standing,) = maintained.edit.standing_context
            (history,) = maintained.edit.history
            assert standing.text == "Retain the approval outcome."
            assert history.text == summary
            assert history.sources == (boundary.message_id,)
            assert settled.communication.posted_message(boundary.message_id) == boundary
            assert not settled.steps

        inference.load(
            ("The status and payment date are available.", "The status is approved.")
        )
        inference.cached_input_tokens = 6
        async with open_lane_host(tmp_path) as host:
            await converse(host, context_id, "Summarize the current invoice")
            await converse(host, context_id, "What is the approved status?")
            contents = [
                str(message["content"])
                for payload in inference.received_payloads
                for message in payload["messages"]
                if message["role"] == "user"
            ]
            first, second = contents
            assert late in first
            assert initial not in first
            assert first != second
            prefix, mailbox, _ = first.partition('{"instructions"')
            assert mailbox
            assert summary in prefix
            assert "Retain the approval outcome." in prefix
            assert second.startswith(prefix + mailbox)
            recovered = host_server_state(host.app).services.runtime
            assert isinstance(recovered, ContextHostRuntime)
            replies = await recovered.read_by_name(
                context,
                parse_message_name("inference.reply_recorded"),
                after=LogPosition(0),
                limit=16,
            )
            usage = [
                ModelCompletion.model_validate(message.data.provider_completion).usage
                for _, _, message in replies
                if isinstance(message.data, InferenceEnded)
            ]
            assert [row.cached_input_tokens for row in usage] == [None, None, 6, 6]
            assert all(row.input_tokens == 10 for row in usage)
            assert all(row.cache_write_input_tokens is None for row in usage)


@pytest.mark.anyio
@pytest.mark.parametrize("coalesced", [False, True])
async def test_context_cancel_stops_live_code_and_allows_a_new_submission(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, coalesced: bool
) -> None:
    monkeypatch.setenv("PERDURA_EXPERIMENTAL_ASYNC_RUNTIME", "1")
    starting = anyio.Event()
    release = anyio.Event()
    open_residency = ContextCodeRuntimeFactory.__call__

    @asynccontextmanager
    async def hold_initial_residency(
        self: ContextCodeRuntimeFactory,
        submission: CodeRunSubmission,
        *,
        file_policy: CurrentFilePolicy,
    ) -> AsyncIterator[ExecuteCodeRun]:
        async with open_residency(self, submission, file_policy=file_policy) as execute:
            if not starting.is_set():
                starting.set()
                await release.wait()
            yield execute

    if coalesced:
        monkeypatch.setattr(
            ContextCodeRuntimeFactory, "__call__", hold_initial_residency
        )
    async with scripted_inference(
        tmp_path,
        monkeypatch,
        (
            execute_python_turn(
                "Run until cancelled.",
                _PROGRESS_THEN_WAIT,
            ),
            "The job was cancelled.",
            execute_python_turn("Calculate the new result.", "6 * 7"),
            "The new result is 42.",
        ),
    ):
        async with open_lane_host(tmp_path) as host:
            context = await personal_context_id(host)
            await post_directed_message(host, context, "Start a long task")
            server = host_server_state(host.app)
            if coalesced:
                with anyio.fail_after(RUNTIME_OBSERVATION_BUDGET_SECONDS):
                    await starting.wait()
            running = await wait_for_context_state(
                server,
                context_id=context,
                predicate=lambda snapshot: bool(snapshot.code_runs.running)
                and (
                    coalesced
                    or any(
                        operation.request.name == "work.create"
                        and operation.outcome is OperationOutcome.SUCCEEDED
                        for operation in snapshot.operations.operations
                    )
                ),
                what="the active CodeRun before Context control",
            )
            owner = PublicContextId(context)
            try:
                cancelled = (
                    await host.sdk.contexts.cancel(
                        owner,
                        PublicContextControlRequest(
                            expected_revision=running.record.control_revision
                        ),
                        idempotency_key=IdempotencyKey("cancel-running-code"),
                    )
                ).unwrap()
                if coalesced:
                    paused = (
                        await host.sdk.contexts.pause(
                            owner,
                            PublicContextControlRequest(
                                expected_revision=cancelled.control_revision
                            ),
                            idempotency_key=IdempotencyKey("pause-after-cancel"),
                        )
                    ).unwrap()
                    (
                        await host.sdk.contexts.resume(
                            owner,
                            PublicContextControlRequest(
                                expected_revision=paused.control_revision
                            ),
                            idempotency_key=IdempotencyKey("resume-after-cancel"),
                        )
                    ).unwrap()
            finally:
                release.set()
            stopped = await wait_for_context_state(
                server,
                context_id=context,
                predicate=lambda snapshot: noted(snapshot, "The job was cancelled."),
                what="the cancelled CodeRun's reply",
            )
            (stopped_code,) = stopped.code_runs.settled
            assert stopped_code.outcome is CodeRunOutcome.CANCELLED
            assert stopped_code.claim == running.code_runs.running[0]

            await post_directed_message(host, context, "Multiply 6 by 7")
            completed = await wait_for_context_state(
                server,
                context_id=context,
                predicate=lambda snapshot: noted(snapshot, "The new result is 42."),
                what="the next CodeRun to start in a new Python residency and finish",
            )
            assert completed.code_runs.settled[-1].outcome is CodeRunOutcome.SUCCEEDED
            assert completed.code_runs.settled[-1].value_excerpt == "42"
            assert not completed.steps


@local_launch_effect(
    LaunchEffect.DATA_ONLY,
    reason="Accepts only a Context ID for a fixed WorkItem Handle await.",
)
def _operator_work_wait_program(context_id: str) -> str:
    if fullmatch(r"(?:[0-9a-f]{32,64}|a_[a-z2-7]{12,52})", context_id) is None:
        raise ValueError("Expected a Context ID")
    return (
        "from perdura.plugins.builtin.work.tools.work_handle import WorkItemHandle\n"
        f"item = WorkItemHandle(context_id={context_id!r}, work_item_id='operator-review')\n"
        "outcome = await item\n"
        "outcome['phase'], outcome['terminal_message_id']"
    )


@pytest.mark.anyio
@pytest.mark.parametrize("reopen", [False, True])
async def test_native_work_item_wait_releases_on_durable_completion(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, reopen: bool
) -> None:
    monkeypatch.setenv("PERDURA_EXPERIMENTAL_ASYNC_RUNTIME", "1")
    coordinators: list[ContextAdmissionCoordinator] = []
    open_residency = ContextCodeRuntimeFactory.__call__

    @asynccontextmanager
    async def observe_residency(
        self: ContextCodeRuntimeFactory,
        submission: CodeRunSubmission,
        *,
        file_policy: CurrentFilePolicy,
    ) -> AsyncIterator[ExecuteCodeRun]:
        coordinators.append(self.runtime.coordinator)
        async with open_residency(self, submission, file_policy=file_policy) as execute:
            yield execute

    monkeypatch.setattr(ContextCodeRuntimeFactory, "__call__", observe_residency)
    async with scripted_inference(tmp_path, monkeypatch, ()) as inference:
        async with open_lane_host(tmp_path) as host:
            context = await personal_context_id(host)
            server = host_server_state(host.app)
            runtime = server.services.runtime
            assert isinstance(runtime, ContextHostRuntime)
            owner = ContextId(context)
            work = WorkItemId("operator-review")
            for name, data in (
                (
                    CREATE_WORK,
                    CreateWorkItem(
                        work_item_id=work,
                        context_id=owner,
                        goal="Approve the review",
                        initial_refs=(),
                        origin=WorkItemOrigin.RUNTIME,
                        message_id=MessageId("create-operator-review"),
                        occurred_at=OccurredAt(time()),
                    ),
                ),
                (
                    START_WORK,
                    StartWorkItem(
                        work_item_id=work,
                        message_id=MessageId("start-operator-review"),
                        occurred_at=OccurredAt(time()),
                    ),
                ),
            ):
                await runtime.commands.submit(
                    owner,
                    Command(
                        command_id=CommandId(str(data.message_id)), name=name, data=data
                    ),
                    deadline=create_local_deadline(RUNTIME_OBSERVATION_BUDGET_SECONDS),
                )
            inference.load(
                (
                    execute_python_turn(
                        "Wait for the review.", _operator_work_wait_program(context)
                    ),
                    "The review is complete.",
                    execute_python_turn(
                        "Attempt a wait using foreign ownership.",
                        _operator_work_wait_program("a" * 64),
                    ),
                    "The foreign wait was denied.",
                )
            )
            await post_directed_message(host, context, "Wait for the review")
            waiting = await wait_for_context_state(
                server,
                context_id=context,
                predicate=lambda snapshot: any(
                    operation.request.name == "work.await_completion"
                    and operation.outcome is None
                    for operation in snapshot.operations.operations
                ),
                what="the live CodeRun to await the committed WorkItem",
            )
            assert waiting.code_runs.running
            completion = CompleteWorkItem(
                work_item_id=work,
                message_id=MessageId("complete-operator-review"),
                occurred_at=OccurredAt(time()),
            )
            # Keep the reader out until both transitions commit, so the test
            # exercises the log even if the live WorkItem is already active again.
            (coordinator,) = coordinators
            async with coordinator.hold():
                await runtime.commands.submit_held(
                    owner,
                    Command(
                        command_id=CommandId(str(completion.message_id)),
                        name=COMPLETE_WORK,
                        data=completion,
                    ),
                    deadline=create_local_deadline(RUNTIME_OBSERVATION_BUDGET_SECONDS),
                )
                if reopen:
                    await runtime.commands.submit_held(
                        owner,
                        Command(
                            command_id=CommandId("reopen-operator-review"),
                            name=START_WORK,
                            data=StartWorkItem(
                                work_item_id=work,
                                message_id=MessageId("reopen-operator-review"),
                                occurred_at=OccurredAt(time()),
                            ),
                        ),
                        deadline=create_local_deadline(
                            RUNTIME_OBSERVATION_BUDGET_SECONDS
                        ),
                    )
            settled = await wait_for_context_state(
                server,
                context_id=context,
                predicate=lambda snapshot: noted(snapshot, "The review is complete."),
                what="the result of awaiting a completed WorkItem",
            )
            (code,) = settled.code_runs.settled
            assert code.outcome is CodeRunOutcome.SUCCEEDED
            assert code.value_excerpt == "('completed', 'complete-operator-review')"
            assert settled.work.require(work).phase.value == (
                "active" if reopen else "completed"
            )
            assert not settled.steps

            await post_directed_message(host, context, "Check the foreign wait")
            refused = await wait_for_context_state(
                server,
                context_id=context,
                predicate=lambda snapshot: noted(
                    snapshot, "The foreign wait was denied."
                ),
                what="the foreign WorkItem receiver to be refused",
            )
            assert refused.code_runs.settled[-1].outcome is CodeRunOutcome.FAILED
            assert (
                "WorkItem is unavailable in this Context"
                in refused.code_runs.settled[-1].detail
            )


async def _start_runtime_work_item(
    runtime: ContextHostRuntime, owner: ContextId, work: WorkItemId
) -> None:
    for name, data in (
        (
            CREATE_WORK,
            CreateWorkItem(
                work_item_id=work,
                context_id=owner,
                goal=f"Work on {work}",
                initial_refs=(),
                origin=WorkItemOrigin.RUNTIME,
                message_id=MessageId(f"create-{work}"),
                occurred_at=OccurredAt(time()),
            ),
        ),
        (
            START_WORK,
            StartWorkItem(
                work_item_id=work,
                message_id=MessageId(f"start-{work}"),
                occurred_at=OccurredAt(time()),
            ),
        ),
    ):
        await runtime.commands.submit(
            owner,
            Command(command_id=CommandId(str(data.message_id)), name=name, data=data),
            deadline=create_local_deadline(RUNTIME_OBSERVATION_BUDGET_SECONDS),
        )


@pytest.mark.anyio
@pytest.mark.parametrize("revise_goal", (False, True))
async def test_native_event_code_checks_its_instructions_before_dispatch_after_restart(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, revise_goal: bool
) -> None:
    monkeypatch.setenv("PERDURA_EXPERIMENTAL_ASYNC_RUNTIME", "1")
    inspected_revised_goal = anyio.Event()
    enqueue_event_code = ContextRunLoop.enqueue_event_code

    async def observe_dispatch(
        loop: ContextRunLoop, state: ContextState, *, after: LogPosition
    ) -> LogPosition:
        result = await enqueue_event_code(loop, state, after=after)
        if state.code_runs.goal_revision.value == 1 and not state.record.paused:
            inspected_revised_goal.set()
        return result

    monkeypatch.setattr(ContextRunLoop, "enqueue_event_code", observe_dispatch)
    async with scripted_inference(
        tmp_path,
        monkeypatch,
        (
            execute_python_turn(
                "Register this invoice calculation.",
                "async def invoice_total(event):\n"
                "    return {'invoice': 42}[event['work_item_id']]\n"
                "subscription = await events.subscribe("
                "events.source.work_item('invoice'), invoice_total, "
                "name='Invoice calculation')\n"
                "subscription",
            ),
            "The job is registered.",
        ),
    ) as inference:
        async with open_lane_host(tmp_path) as host:
            context = await personal_context_id(host)
            owner = ContextId(context)
            server = host_server_state(host.app)
            runtime = server.services.runtime
            assert isinstance(runtime, ContextHostRuntime)
            await _start_runtime_work_item(runtime, owner, WorkItemId("invoice"))
            await post_directed_message(host, context, "Register this background job")
            opening = await wait_for_context_state(
                server,
                context_id=context,
                predicate=lambda snapshot: noted(snapshot, "The job is registered."),
                what="the registration CodeRun and its receipt",
            )
            (registration,) = opening.code_runs.settled
            assert registration.outcome is CodeRunOutcome.SUCCEEDED
            (event,) = opening.events.subscriptions
            assert event.subscription.name == "Invoice calculation"
            paused = (
                await host.sdk.contexts.pause(
                    PublicContextId(context),
                    PublicContextControlRequest(
                        expected_revision=opening.record.control_revision
                    ),
                    idempotency_key=IdempotencyKey("pause-before-code-event-fire"),
                )
            ).unwrap()
            fire = Command(
                command_id=CommandId("complete-invoice"),
                name=COMPLETE_WORK,
                data=CompleteWorkItem(
                    work_item_id=WorkItemId("invoice"),
                    message_id=MessageId("complete-invoice"),
                    occurred_at=OccurredAt(time()),
                ),
            )
            for _ in range(2):
                await runtime.commands.submit(
                    owner,
                    fire,
                    deadline=create_local_deadline(RUNTIME_OBSERVATION_BUDGET_SECONDS),
                )
            assert not runtime.resident_state(owner).code_runs.pending
            if revise_goal:
                previous = runtime.resident_state(owner)
                await runtime.commands.submit(
                    owner,
                    Command(
                        command_id=CommandId("revise-invoice-goal"),
                        name=CHANGE_CONTEXT_METADATA,
                        data=ChangeContextMetadata(
                            context_id=owner,
                            expected_revision=previous.record.revision,
                            instructions="Calculate the replacement invoice.",
                            message_id=MessageId("invoice-goal-revised"),
                            occurred_at=OccurredAt(time()),
                            source=RuntimeMessageSource(
                                kind=MessageSourceKind.RUNTIME,
                                content_authority=MessageAuthority.RUNTIME,
                                component_id=RuntimeComponentId("test"),
                            ),
                        ),
                    ),
                    deadline=create_local_deadline(RUNTIME_OBSERVATION_BUDGET_SECONDS),
                )
                assert runtime.resident_state(owner).code_runs.goal_revision.value == 1

        if revise_goal:
            inference.enqueue_response("I can calculate the replacement invoice.")
        async with open_lane_host(tmp_path) as host:
            (
                await host.sdk.contexts.resume(
                    PublicContextId(context),
                    PublicContextControlRequest(
                        expected_revision=paused.control_revision
                    ),
                    idempotency_key=IdempotencyKey("resume-after-code-event-fire"),
                )
            ).unwrap()
            if revise_goal:
                with anyio.fail_after(RUNTIME_OBSERVATION_BUDGET_SECONDS):
                    await inspected_revised_goal.wait()
                runtime = host_server_state(host.app).services.runtime
                assert isinstance(runtime, ContextHostRuntime)
                observed = runtime.resident_state(owner)
                assert observed.code_runs.settled == (registration,)
                assert not observed.code_runs.pending
                assert await anyio.to_thread.run_sync(
                    inference.all_scripted_responses_sent.wait,
                    RUNTIME_OBSERVATION_BUDGET_SECONDS,
                )
                assert inference.request_count == 3
                assert "Calculate the replacement invoice." in str(
                    inference.received_payloads[-1]["messages"]
                )
                activity = await host.http.get(
                    f"/ui-api/v1/contexts/{context}/events/activity"
                )
                assert activity.status_code == 200, activity.text
                (firing,) = activity.json()
                assert firing["outcome"] == "cancelled"
                assert firing["execution"]["error"] == (
                    "The Context goal changed before this handler could run."
                )
                return
            observed = await wait_for_context_state(
                host_server_state(host.app),
                context_id=context,
                predicate=lambda snapshot: len(snapshot.code_runs.settled) == 2,
                what="the retained event CodeRun to settle after restart",
            )
            original, code = observed.code_runs.settled
            assert original == registration
            assert code.outcome is CodeRunOutcome.SUCCEEDED
            assert code.value_excerpt == "42"
            assert not observed.steps
            assert inference.request_count == 2
            activity = await host.http.get(
                f"/ui-api/v1/contexts/{context}/events/activity"
            )
            assert activity.status_code == 200, activity.text
            (firing,) = activity.json()
            assert firing["occurrence"]["terminal_message_id"] == "complete-invoice"
            assert firing["outcome"] == "succeeded"
            assert firing["execution"]["phase"] == "settled"
            assert firing["execution"].get("error") is None


@pytest.mark.anyio
@pytest.mark.parametrize("cancel", (False, True))
async def test_native_work_item_event_continues_after_restart(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, cancel: bool
) -> None:
    monkeypatch.setenv("PERDURA_EXPERIMENTAL_ASYNC_RUNTIME", "1")
    async with scripted_inference(
        tmp_path,
        monkeypatch,
        (
            execute_python_turn(
                "Register the continuation.",
                "async def continue_review(event):\n"
                "    return event['terminal_message_id']\n"
                "await events.subscribe(\n"
                "    events.source.work_item('review'),\n"
                "    continue_review,\n"
                "    name='Review continuation',\n"
                ")",
            ),
            "The continuation is registered.",
        ),
    ) as inference:
        work = WorkItemId("review")
        terminal_id = MessageId("end-review")
        async with open_lane_host(tmp_path) as host:
            context = await personal_context_id(host)
            owner = ContextId(context)
            server = host_server_state(host.app)
            runtime = server.services.runtime
            assert isinstance(runtime, ContextHostRuntime)
            for name, data in (
                (
                    CREATE_WORK,
                    CreateWorkItem(
                        work_item_id=work,
                        context_id=owner,
                        goal="Review the invoice",
                        initial_refs=(),
                        origin=WorkItemOrigin.RUNTIME,
                        message_id=MessageId("create-review"),
                        occurred_at=OccurredAt(time()),
                    ),
                ),
                (
                    START_WORK,
                    StartWorkItem(
                        work_item_id=work,
                        message_id=MessageId("start-review"),
                        occurred_at=OccurredAt(time()),
                    ),
                ),
            ):
                await runtime.commands.submit(
                    owner,
                    Command(
                        command_id=CommandId(str(data.message_id)), name=name, data=data
                    ),
                    deadline=create_local_deadline(RUNTIME_OBSERVATION_BUDGET_SECONDS),
                )
            await post_directed_message(host, context, "Continue after review")
            opening = await wait_for_context_state(
                server,
                context_id=context,
                predicate=lambda snapshot: noted(
                    snapshot, "The continuation is registered."
                ),
                what="the WorkItem subscription receipt",
            )
            (registration,) = opening.code_runs.settled
            assert registration.outcome is CodeRunOutcome.SUCCEEDED
            paused = (
                await host.sdk.contexts.pause(
                    PublicContextId(context),
                    PublicContextControlRequest(
                        expected_revision=opening.record.control_revision
                    ),
                    idempotency_key=IdempotencyKey("hold-review-handler"),
                )
            ).unwrap()
            at = OccurredAt(time())
            terminal = Command(
                command_id=CommandId(str(terminal_id)),
                name=CANCEL_WORK if cancel else COMPLETE_WORK,
                data=CancelWorkItem(
                    work_item_id=work,
                    reason=WorkCancellationReason.REQUESTED,
                    message_id=terminal_id,
                    occurred_at=at,
                )
                if cancel
                else CompleteWorkItem(
                    work_item_id=work,
                    message_id=terminal_id,
                    occurred_at=at,
                ),
            )
            for _ in range(2):
                await runtime.commands.submit(
                    owner,
                    terminal,
                    deadline=create_local_deadline(RUNTIME_OBSERVATION_BUDGET_SECONDS),
                )
            assert not runtime.resident_state(owner).code_runs.pending

        async with open_lane_host(tmp_path) as host:
            (
                await host.sdk.contexts.resume(
                    PublicContextId(context),
                    PublicContextControlRequest(
                        expected_revision=paused.control_revision
                    ),
                    idempotency_key=IdempotencyKey("resume-review-handler"),
                )
            ).unwrap()
            observed = await wait_for_context_state(
                host_server_state(host.app),
                context_id=context,
                predicate=lambda snapshot: len(snapshot.code_runs.settled) == 2,
                what="the WorkItem continuation after restart",
            )
            assert observed.code_runs.settled[-1].value_excerpt == repr(terminal_id)
            response = await host.http.get(
                f"/ui-api/v1/contexts/{context}/events/activity"
            )
            assert response.status_code == 200, response.text
            (firing,) = response.json()
            assert firing["occurrence"]["terminal_message_id"] == terminal_id
            assert firing["occurrence"]["phase"] == (
                "cancelled" if cancel else "completed"
            )
            assert firing["outcome"] == "succeeded"
            assert inference.request_count == 2


@pytest.mark.anyio
async def test_managed_python_creates_and_completes_its_work_item(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("PERDURA_EXPERIMENTAL_ASYNC_RUNTIME", "1")
    async with scripted_inference(
        tmp_path,
        monkeypatch,
        (
            execute_python_turn(
                "Record the review work and complete it.",
                "item = await work.create('Review invoice', "
                "done_when='Invoice 42 has been checked.')\n"
                "await item.start()\n"
                "from pathlib import Path\n"
                "Path('valid.txt').write_text('Checked.')\n"
                "try:\n"
                "    await item.complete(files=['valid.txt', 'missing.txt'])\n"
                "except Exception:\n"
                "    pass\n"
                "else:\n"
                "    raise AssertionError('Completion accepted a missing file')\n"
                "await item.complete()\n"
                "item.phase",
            ),
            "Invoice 42 has been checked.",
            execute_python_turn(
                "Recheck the amount of the same invoice.",
                "await item.start()\nawait item.complete()\n'second check'",
            ),
            "I checked it again.",
            execute_python_turn(
                "Create a separate WorkItem.",
                "await work.create('Unrelated purchase', done_when='Purchase checked.')",
            ),
            "I recorded the separate purchase.",
            execute_python_turn(
                "Read the work item's original execution.",
                "page = await me.context.history(limit=1, work_item_id=item.work_item_id)\n"
                "assert len(page['items']) == 1\n"
                "assert 'second check' in page['items'][0]['code']\n"
                "older = await me.context.history(limit=1, work_item_id=item.work_item_id, before=page['next_before'])\n"
                "assert len(older['items']) == 1\n"
                "assert 'Review invoice' in older['items'][0]['code']\n"
                "assert 'next_before' not in older\n"
                "assert not (await me.context.history(work_item_id='unrelated'))['items']\n"
                "page['items'][0]['status']",
            ),
            "I found the recorded check.",
        ),
    ):
        async with open_lane_host(tmp_path) as host:
            context = await personal_context_id(host)
            anchor = await post_directed_message(host, context, "Check invoice 42")
            settled = await wait_for_context_state(
                host_server_state(host.app),
                context_id=context,
                predicate=lambda snapshot: bool(snapshot.code_runs.settled),
                what="the native WorkItem mutations to settle",
            )
            (code,) = settled.code_runs.settled
            assert code.outcome is CodeRunOutcome.SUCCEEDED, code.detail
            assert code.value_excerpt == "'completed'"
            (item,) = settled.work.items
            assert item.phase.value == "completed"
            assert item.origin is WorkItemOrigin.AGENT
            assert tuple(ref.message_id for ref in item.refs) == (anchor,)
            assert not settled.results.versions
            assert any(
                op.request.name == "work.complete"
                and op.outcome is OperationOutcome.FAILED
                for op in settled.operations.operations
            )
            assert not settled.steps
            for instruction, reply in (
                ("Check invoice 42 again", "I checked it again."),
                ("Record a separate purchase", "I recorded the separate purchase."),
            ):
                await post_directed_message(host, context, instruction)
                await wait_for_context_state(
                    host_server_state(host.app),
                    context_id=context,
                    predicate=lambda snapshot, reply=reply: noted(snapshot, reply),
                    what=reply,
                )
            await post_directed_message(
                host, context, "Find the original check for invoice 42"
            )
            read = await wait_for_context_state(
                host_server_state(host.app),
                context_id=context,
                predicate=lambda snapshot: noted(
                    snapshot, "I found the recorded check."
                ),
                what="the WorkItem-specific history query to finish",
            )
            assert read.code_runs.settled[-1].outcome is CodeRunOutcome.SUCCEEDED
            assert read.code_runs.settled[-1].value_excerpt == "'succeeded'"


@pytest.mark.anyio
async def test_managed_judgment_runs_without_another_user_message(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("PERDURA_EXPERIMENTAL_ASYNC_RUNTIME", "1")
    final_text = "Use the approved invoice amount of 42."
    async with scripted_inference(
        tmp_path,
        monkeypatch,
        (
            execute_python_turn(
                "Request a judgment about the invoice.",
                "amount = 42\nraise NeedsDecision('Choose the approved invoice amount')",
            ),
            execute_python_turn("Reuse the approved amount.", "amount"),
            final_text,
        ),
    ) as inference:
        async with open_lane_host(tmp_path) as host:
            context = await personal_context_id(host)
            anchor = await post_directed_message(host, context, "Resolve the invoice")
            settled = await wait_for_context_state(
                host_server_state(host.app),
                context_id=context,
                predicate=lambda snapshot: noted(snapshot, final_text),
                what="an automatic judgment and its result on the original request",
            )
            judgment, continuation = settled.code_runs.settled
            assert judgment.outcome is CodeRunOutcome.NEEDS_DECISION
            assert judgment.decision is not None
            assert judgment.decision.reason == "Choose the approved invoice amount"
            assert continuation.outcome is CodeRunOutcome.SUCCEEDED
            assert continuation.value_excerpt == "42"
            assert not settled.steps
            assert inference.request_count == 3
            decision_messages = inference.received_payloads[1]["messages"]
            assert any(
                "needs_decision" in str(message.get("content"))
                and judgment.decision.reason in str(message["content"])
                for message in decision_messages
            )
        async with open_lane_host(tmp_path) as host:
            runtime = host_server_state(host.app).services.runtime
            assert isinstance(runtime, ContextHostRuntime)
            retained = await runtime.snapshot(ContextId(context))
            assert retained.code_runs.settled == (judgment, continuation)
            assert noted(retained, final_text)
            assert not any(
                message.reply_to == anchor
                for message in retained.communication.messages
            )
            assert inference.request_count == 3


@pytest.mark.anyio
async def test_policy_change_replaces_idle_code_residency(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("PERDURA_EXPERIMENTAL_ASYNC_RUNTIME", "1")
    changed = False
    original = ContextRuntimeQueries.runtime_file_policy

    async def policy(
        queries: ContextRuntimeQueries, state: ContextState
    ) -> CurrentFilePolicy:
        current = await original(queries, state)
        if not changed:
            return current
        return current.model_copy(
            update={"lineage": current.lineage.model_copy(update={"network": False})}
        )

    monkeypatch.setattr(ContextRuntimeQueries, "runtime_file_policy", policy)
    async with scripted_inference(
        tmp_path,
        monkeypatch,
        (
            execute_python_turn(
                "Remember the prior interpreter and invoice value.",
                "import os\nprior_pid = os.getpid()\ninvoice_value = 42\ninvoice_value",
            ),
            "The amount is 42.",
            execute_python_turn(
                "Check the replacement interpreter can read committed values.",
                "import os\nassert os.getpid() != prior_pid\ninvoice_value",
            ),
            "The amount is still 42.",
        ),
    ):
        async with open_lane_host(tmp_path) as host:
            context = await personal_context_id(host)
            await converse(host, context, "Record the invoice amount")
            server = host_server_state(host.app)
            await wait_for_context_state(
                server,
                context_id=context,
                predicate=lambda snapshot: snapshot.namespace_head is not None,
                what="the original CodeRun namespace to commit",
            )
            changed = True
            await converse(host, context, "Check the posted amount")
            after = await wait_for_context_state(
                server,
                context_id=context,
                predicate=lambda snapshot: len(snapshot.code_runs.settled) == 2,
                what="code under the changed policy to settle",
            )
            latest = after.code_runs.settled[-1]
            assert latest.outcome is CodeRunOutcome.SUCCEEDED
            assert latest.value_excerpt == "42"


@pytest.mark.anyio
async def test_native_conversation_stays_native_after_instruction_edit(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("PERDURA_EXPERIMENTAL_ASYNC_RUNTIME", "1")
    async with scripted_inference(
        tmp_path,
        monkeypatch,
        (
            execute_python_turn(
                "Remember the prior interpreter and invoice value.",
                "import os\nprior_pid = os.getpid()\ninvoice_value = 42\ninvoice_value",
            ),
            "The amount is 42.",
            "I will check the revised goal.",
            execute_python_turn(
                "Check the replacement interpreter can read committed values.",
                "import os\nassert os.getpid() != prior_pid\ninvoice_value",
            ),
            "The amount is still 42.",
        ),
    ):
        async with open_lane_host(tmp_path) as host:
            context = await personal_context_id(host)
            await converse(host, context, "Record the invoice amount")
            server = host_server_state(host.app)
            before = await wait_for_context_state(
                server,
                context_id=context,
                predicate=lambda snapshot: snapshot.namespace_head is not None
                and noted(snapshot, "The amount is 42."),
                what="the original CodeRun namespace to commit",
            )
            runtime = server.services.runtime
            assert isinstance(runtime, ContextHostRuntime)
            owner = ContextId(context)
            await runtime.commands.submit(
                owner,
                Command(
                    command_id=CommandId("change-idle-invoice-goal"),
                    name=CHANGE_CONTEXT_METADATA,
                    data=ChangeContextMetadata(
                        context_id=owner,
                        expected_revision=before.record.revision,
                        instructions="Check the posted invoice amount",
                        message_id=MessageId("idle-invoice-goal"),
                        occurred_at=OccurredAt(time()),
                        source=RuntimeMessageSource(
                            kind=MessageSourceKind.RUNTIME,
                            content_authority=MessageAuthority.RUNTIME,
                            component_id=RuntimeComponentId("test"),
                        ),
                    ),
                ),
                deadline=create_local_deadline(RUNTIME_OBSERVATION_BUDGET_SECONDS),
            )
            revised = await wait_for_context_state(
                server,
                context_id=context,
                predicate=lambda snapshot: any(
                    run.invocation.wake_message_id == MessageId("idle-invoice-goal")
                    and run.phase in SETTLED_RUN_PHASES
                    for run in snapshot.runs
                )
                or bool(snapshot.steps),
                what="the goal revision to settle without a legacy Step",
            )
            assert not revised.steps
            await post_directed_message(host, context, "Check the posted amount")
            after = await wait_for_context_state(
                server,
                context_id=context,
                predicate=lambda snapshot: len(snapshot.code_runs.settled) == 2
                or bool(snapshot.steps),
                what="code under the changed policy to settle",
            )
            assert not after.steps
            assert len(after.code_runs.settled) == 2
            latest = after.code_runs.settled[-1]
            assert latest.outcome is CodeRunOutcome.SUCCEEDED
            assert latest.value_excerpt == "42"


@pytest.mark.anyio
async def test_parent_instruction_change_interrupts_waiting_workspace_code(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("PERDURA_EXPERIMENTAL_ASYNC_RUNTIME", "1")
    async with scripted_inference(
        tmp_path,
        monkeypatch,
        (
            execute_python_turn(
                "Keep the Workspace available.",
                "await events.subscribe(source=events.source.timer.every(3600.0, max_fires=3), "
                ")\nTrue",
            ),
            "",
            execute_python_turn(
                "Wait in the Workspace until it is safe to proceed.",
                _PROGRESS_THEN_WAIT,
            ),
            "The authority changed.",
            "The authority changed.",
        ),
    ):
        async with open_lane_host(tmp_path) as host:
            parent = ContextId(await personal_context_id(host))
            opened = (
                await host.sdk.contexts.create(
                    ContextCreateRequest(
                        instructions="Check the invoice",
                        spec=ContextCreateSpec(
                            model_id=SCRIPTED_MODEL_ID, mcp_servers=[]
                        ),
                    ),
                    idempotency_key=IdempotencyKey("ancestor-policy-workspace"),
                )
            ).unwrap()
            workspace = str(opened.context_id)
            server = host_server_state(host.app)
            runtime = server.services.runtime
            assert isinstance(runtime, ContextHostRuntime)
            await wait_for_context_state(
                server,
                context_id=workspace,
                predicate=lambda snapshot: bool(snapshot.runs)
                and snapshot.runs[-1].phase in SETTLED_RUN_PHASES,
                what="the Workspace to finish opening",
            )
            await post_directed_message(host, workspace, "Begin the check")
            active = await wait_for_context_state(
                server,
                context_id=workspace,
                predicate=lambda snapshot: bool(snapshot.code_runs.running)
                and (claim := snapshot.code_runs.running[0]) is not None
                and any(
                    op.origin == CodeRunOperationOrigin(claim_message_id=claim.claim_id)
                    and op.request.name == "work.create"
                    and op.outcome is OperationOutcome.SUCCEEDED
                    for op in snapshot.operations.operations
                ),
                what="the Workspace to reach its live code wait",
            )
            assert active.record.parent_context_id == parent
            previous = await runtime.contexts.current(parent)
            await runtime.commands.submit(
                parent,
                Command(
                    command_id=CommandId("change-ancestor-goal"),
                    name=CHANGE_CONTEXT_METADATA,
                    data=ChangeContextMetadata(
                        context_id=parent,
                        expected_revision=previous.record.revision,
                        instructions="Review all approved invoices",
                        message_id=MessageId("changed-ancestor-goal"),
                        occurred_at=OccurredAt(time()),
                        source=RuntimeMessageSource(
                            kind=MessageSourceKind.RUNTIME,
                            content_authority=MessageAuthority.RUNTIME,
                            component_id=RuntimeComponentId("test"),
                        ),
                    ),
                ),
                deadline=create_local_deadline(RUNTIME_OBSERVATION_BUDGET_SECONDS),
            )
            revised = await runtime.contexts.current(parent)
            assert (
                revised.record.permission_goal_epoch
                != previous.record.permission_goal_epoch
            )
            stopped = await wait_for_context_state(
                server,
                context_id=workspace,
                predicate=lambda snapshot: any(
                    item.claim == active.code_runs.running[0]
                    for item in snapshot.code_runs.settled
                ),
                what="the parent's change to interrupt Workspace code",
            )
            latest = stopped.code_runs.settled[-1]
            assert latest.outcome is CodeRunOutcome.CANCELLED
            assert (
                latest.detail
                == "The Context execution authority changed during this CodeRun"
            )
            assert latest.namespace_commit is None


@pytest.mark.anyio
@pytest.mark.parametrize("change_goal", [False, True], ids=["policy", "instructions"])
async def test_changed_authority_cancels_an_active_code_run(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, change_goal: bool
) -> None:
    monkeypatch.setenv("PERDURA_EXPERIMENTAL_ASYNC_RUNTIME", "1")
    changed = False
    original = ContextRuntimeQueries.runtime_file_policy

    async def policy(
        queries: ContextRuntimeQueries, state: ContextState
    ) -> CurrentFilePolicy:
        current = await original(queries, state)
        if not changed:
            return current
        return current.model_copy(
            update={"lineage": current.lineage.model_copy(update={"network": False})}
        )

    monkeypatch.setattr(ContextRuntimeQueries, "runtime_file_policy", policy)
    async with scripted_inference(
        tmp_path,
        monkeypatch,
        (
            execute_python_turn(
                "Start work under the first goal.",
                _PROGRESS_THEN_WAIT,
            ),
            # The inference that waited inline reads the cancellation; under a
            # revised goal its reply is refused and its Run fails.
            "The first check stopped.",
            *(("I will use the revised goal.",) if change_goal else ()),
        ),
    ):
        async with open_lane_host(tmp_path) as host:
            context = await personal_context_id(host)
            owner = ContextId(context)
            await post_directed_message(host, context, "Check the first invoice")
            server = host_server_state(host.app)
            running = await wait_for_context_state(
                server,
                context_id=context,
                predicate=lambda snapshot: bool(snapshot.code_runs.running)
                and any(
                    operation.request.name == "work.create"
                    and operation.outcome is OperationOutcome.SUCCEEDED
                    for operation in snapshot.operations.operations
                ),
                what="the old code to reach its asynchronous wait",
            )
            assert running.code_runs.running
            runtime = server.services.runtime
            assert isinstance(runtime, ContextHostRuntime)
            changed = not change_goal
            await runtime.commands.submit(
                owner,
                Command(
                    command_id=CommandId("supersede-running-invoice"),
                    name=CHANGE_CONTEXT_METADATA,
                    data=ChangeContextMetadata(
                        context_id=owner,
                        expected_revision=running.record.revision,
                        instructions="Check the replacement invoice."
                        if change_goal
                        else None,
                        title=None if change_goal else "Invoice review",
                        message_id=MessageId("replacement-invoice-goal"),
                        occurred_at=OccurredAt(time()),
                        source=RuntimeMessageSource(
                            kind=MessageSourceKind.RUNTIME,
                            content_authority=MessageAuthority.RUNTIME,
                            component_id=RuntimeComponentId("test"),
                        ),
                    ),
                ),
                deadline=create_local_deadline(RUNTIME_OBSERVATION_BUDGET_SECONDS),
            )
            stopped = await wait_for_context_state(
                server,
                context_id=context,
                predicate=lambda snapshot: bool(snapshot.code_runs.settled),
                what="the superseded CodeRun to stop without an operator cancel",
            )
            (settled,) = stopped.code_runs.settled
            assert settled.claim == running.code_runs.running[0]
            assert settled.outcome is CodeRunOutcome.CANCELLED
            assert settled.detail == (
                "The Context goal changed during this CodeRun"
                if change_goal
                else "The Context execution authority changed during this CodeRun"
            )
            assert not stopped.code_runs.pending
            assert stopped.namespace_head is None
            if not change_goal:
                await wait_for_context_state(
                    server,
                    context_id=context,
                    predicate=lambda snapshot: noted(
                        snapshot, "The first check stopped."
                    ),
                    what="the waiting inference to report the cancellation",
                )
            if change_goal:
                await wait_for_context_state(
                    server,
                    context_id=context,
                    predicate=lambda snapshot: any(
                        run.invocation.wake_message_id
                        == MessageId("replacement-invoice-goal")
                        and run.phase in SETTLED_RUN_PHASES
                        for run in snapshot.runs
                    ),
                    what="the revised goal inference to settle",
                )
