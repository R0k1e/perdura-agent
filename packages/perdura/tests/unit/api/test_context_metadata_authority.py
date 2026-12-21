"""Dashboard reads and metadata writes use actual Context Actors and SQLite."""

from pathlib import Path
from unittest.mock import MagicMock

import httpx
import pytest
from fastapi import FastAPI, Request
from helpers.actor_deadline import actor_test_deadline
from helpers.context_definitions import context_commands
from helpers.context_plugin_services import _call
from helpers.native_active_run import native_active_run
from helpers.native_external_runs import native_external_runs
from helpers.workspace_folders import workspace_folder_policy
from perdura.abi.execution.driver_spec import LlmDriverSpec
from perdura.abi.notice.message import (
    MessageAuthority,
    MessageSourceKind,
    RuntimeMessageSource,
)
from perdura.abi.plugin.channel import CommunicationOrigin
from perdura.abi.plugin.endpoint import (
    EndpointKind,
    context_endpoint_id,
    dashboard_endpoint_id,
)
from perdura.abi.plugin.interaction_protocol import (
    ApprovalRequest,
    ChoiceOption,
    ChooseOneRequest,
    CollectSecretRequest,
    InteractionIntent,
    SecretField,
)
from perdura.abi.plugin.permission import (
    ContextPermissionObject,
    PermissionLevel,
    PermissionRequest,
    PermissionRequirement,
)
from perdura.api.http.dashboard.context_channels import router as channels_router
from perdura.api.http.dashboard.contexts import router as dashboard_router
from perdura.api.http.dashboard.interactions import router as interactions_router
from perdura.api.http.deps import get_application_services
from perdura.api.http.public.context_lifecycle import router as public_router
from perdura.api.http.streaming import LiveStreamLifetime
from perdura.app.application_boundary import BoundarySourcePlane, ForbiddenBoundaryError
from perdura.app.channel_use_cases import ChannelUseCases
from perdura.app.context_dashboard_queries import ContextDashboardQueries
from perdura.app.context_provisioning import ContextProvisioningService
from perdura.app.context_result_queries import ContextResultQueries
from perdura.app.context_use_cases import ContextUseCases
from perdura.app.interaction_use_cases import (
    InteractionUseCases,
    SecretInteractionUseCases,
)
from perdura.app.secret_operations import SecretBindingKey, SecretBindingOwnerKind
from perdura.contracts.public.context_metadata import (
    ContextMetadataPatchRequest,
    ContextMetadataView,
)
from perdura.kernel.actor.domain_command import CommandAuthorizationDenied
from perdura.kernel.actor.state import LOCAL_INSTANCE_ID
from perdura.kernel.communication.context_opening import operator_channel_id
from perdura.kernel.communication.message_commands import (
    POST_MESSAGE,
    PostCommunicationMessage,
)
from perdura.kernel.communication.models import (
    ContextEndpointDescriptor,
    InteractionRequestContent,
    MessageContentKind,
)
from perdura.kernel.config import StepExecutionConfig
from perdura.kernel.context.commands import OpenContext
from perdura.kernel.context.definitions import OPEN_CONTEXT, context_message_definitions
from perdura.kernel.context.lifecycle_commands import (
    FINALIZE_CONTEXT_CLOSE,
    REQUEST_CONTEXT_CLOSE,
    FinalizeContextClose,
    RequestContextClose,
)
from perdura.kernel.context.messages import CONTEXT_OPENED
from perdura.kernel.context.metadata_commands import (
    CHANGE_CONTEXT_METADATA,
    CONTEXT_METADATA_CHANGED,
    ChangeContextMetadata,
)
from perdura.kernel.context.permissions import HostApprovalGrants
from perdura.kernel.context.work.commands import (
    COMPLETE_WORK,
    CREATE_WORK,
    START_WORK,
    UPDATE_WORK,
)
from perdura.kernel.context.work.messages import WORK_COMPLETED
from perdura.kernel.context.work.models import (
    CompleteWorkItem,
    CreateWorkItem,
    StartWorkItem,
    UpdateWorkItem,
)
from perdura.kernel.context.work.origin import WorkItemOrigin
from perdura.kernel.execution.models import StepOutput, StepTerminal, StepTerminalKind
from perdura.kernel.messaging.command import Command
from perdura.kernel.messaging.command_registry import CommandDefinitionRegistry
from perdura.kernel.messaging.idempotency import (
    derive_ingress_command_id,
    derive_message_id,
)
from perdura.kernel.operation.deadline import create_local_deadline
from perdura.kernel.run.commands import RecordStepExit, RunWait
from perdura.kernel.run.definitions import RECORD_STEP_EXIT
from perdura.primitive.identities import (
    CommandId,
    ContextId,
    LogPosition,
    MessageId,
    OccurredAt,
    RuntimeComponentId,
    WorkItemId,
)
from pydantic import ValidationError
from returns.result import Failure


def _boundary(runtime, *, principal="local:operator"):
    class Services:
        contexts = ContextUseCases(
            MagicMock(spec=ContextDashboardQueries),
            runtime=runtime,
            provisioning=MagicMock(spec=ContextProvisioningService),
            folders=workspace_folder_policy(Path("/nonexistent-perdura-instance")),
        )

    app = FastAPI()
    app.include_router(dashboard_router)
    app.include_router(public_router)
    app.dependency_overrides[get_application_services] = Services

    @app.middleware("http")
    async def identity(request: Request, call_next):
        request.state.principal_id = principal
        request.state.capabilities = frozenset()
        request.state.request_id = "native-metadata"
        return await call_next(request)

    return app


def _dashboard_boundary(opened):
    runtime = opened.bootstrap.runtime
    clock = opened.instance.command_time

    class Services:
        contexts = ContextUseCases(
            ContextDashboardQueries(
                opened.reads,
                clock=clock,
                result_queries=ContextResultQueries(opened.reads, clock=clock),
            ),
            runtime=runtime,
            provisioning=MagicMock(spec=ContextProvisioningService),
            folders=workspace_folder_policy(Path("/nonexistent-perdura-instance")),
        )
        channels = ChannelUseCases(runtime)
        interactions = InteractionUseCases(
            runtime, approval_grants=HostApprovalGrants()
        )
        secret_interactions = SecretInteractionUseCases(runtime, opened.settings)

    app = FastAPI()
    app.state.live_stream_lifetime = LiveStreamLifetime()
    for router in (dashboard_router, channels_router, interactions_router):
        app.include_router(router)
    app.dependency_overrides[get_application_services] = Services

    @app.middleware("http")
    async def identity(request: Request, call_next):
        request.state.principal_id = "local:operator"
        request.state.capabilities = frozenset()
        request.state.request_id = "native-dashboard"
        return await call_next(request)

    return app


@pytest.mark.anyio
@pytest.mark.parametrize("prefix", ["/ui-api/v1", "/api/v1"])
async def test_metadata_patch_replays_original_fact_after_changes_and_sqlite_recovery(
    tmp_path, prefix
):
    context_id = ContextId("personal")
    path = f"{prefix}/contexts/{context_id}"
    request = {"expected_revision": 0, "title": "Investigate"}
    async with native_external_runs(tmp_path) as opened:
        app = _boundary(opened.bootstrap.runtime)
        async with httpx.AsyncClient(
            transport=httpx.ASGITransport(app=app), base_url="http://native.test"
        ) as client:
            first = await client.patch(
                path, headers={"Idempotency-Key": "first"}, json=request
            )
            assert first.status_code == 200, first.text
            assert first.json()["title_source"] == "manual"
            changed = await client.patch(
                path,
                headers={"Idempotency-Key": "second"},
                json={"expected_revision": 1, "title": "Incident"},
            )
            assert changed.status_code == 200, changed.text
            assert changed.json() == {
                "context_id": "personal",
                "title": "Incident",
                "instructions": first.json()["instructions"],
                "revision": 2,
                "title_source": "manual",
            }
            title_only = await client.patch(
                path,
                headers={"Idempotency-Key": "title-only"},
                json={"expected_revision": 2, "title": "  Revised  "},
            )
            assert title_only.status_code == 200, title_only.text
            assert title_only.json()["instructions"] == first.json()["instructions"]
            assert title_only.json()["title"] == "Revised"
            same_value = await client.patch(
                path,
                headers={"Idempotency-Key": "same-value"},
                json={"expected_revision": 3, "title": "Revised"},
            )
            assert same_value.status_code == 200, same_value.text
            assert same_value.json() == {**title_only.json(), "revision": 4}
            title_replay = await client.patch(
                path,
                headers={"Idempotency-Key": "title-only"},
                json={"expected_revision": 2, "title": "  Revised  "},
            )
            assert title_replay.status_code == 200, title_replay.text
            assert title_replay.json() == title_only.json()
            later_goal = await client.patch(
                path,
                headers={"Idempotency-Key": "later-goal"},
                json={"expected_revision": 4, "instructions": "A later goal"},
            )
            assert later_goal.status_code == 200, later_goal.text
            assert later_goal.json()["instructions"] == "A later goal"
            assert later_goal.json()["title"] == "Revised"
            title_after_goal = await client.patch(
                path,
                headers={"Idempotency-Key": "title-only"},
                json={"expected_revision": 2, "title": "  Revised  "},
            )
            assert title_after_goal.status_code == 200, title_after_goal.text
            assert title_after_goal.json() == title_only.json()
            canonical = await opened.contexts.snapshot(context_id)
            assert canonical.record.title == title_only.json()["title"]
            assert canonical.record.instructions == "A later goal"
            settled = await opened.contexts.snapshot(context_id)
            replay = await client.patch(
                path, headers={"Idempotency-Key": "first"}, json=request
            )
            assert replay.status_code == 200, replay.text
            assert replay.json() == first.json()
            conflict = await client.patch(
                path,
                headers={"Idempotency-Key": "first"},
                json={"expected_revision": 0, "title": "Different"},
            )
            assert conflict.status_code == 409, conflict.text
            assert conflict.json()["detail"]["code"] == "idempotency_conflict"
            stale = await client.patch(
                path,
                headers={"Idempotency-Key": "stale"},
                json={"expected_revision": 0, "title": "Stale"},
            )
            assert stale.status_code == 409, stale.text
            assert await opened.contexts.snapshot(context_id) == settled
    async with native_external_runs(tmp_path, recover=True) as recovered:
        assert await recovered.contexts.snapshot(context_id) == settled
        async with httpx.AsyncClient(
            transport=httpx.ASGITransport(app=_boundary(recovered.bootstrap.runtime)),
            base_url="http://native.test",
        ) as client:
            replay = await client.patch(
                path, headers={"Idempotency-Key": "first"}, json=request
            )
        assert replay.status_code == 200, replay.text
        assert replay.json() == first.json()
        async with httpx.AsyncClient(
            transport=httpx.ASGITransport(app=_boundary(recovered.bootstrap.runtime)),
            base_url="http://native.test",
        ) as client:
            title_replay = await client.patch(
                path,
                headers={"Idempotency-Key": "title-only"},
                json={"expected_revision": 2, "title": "  Revised  "},
            )
        assert title_replay.status_code == 200, title_replay.text
        assert title_replay.json() == title_only.json()
        assert await recovered.contexts.snapshot(context_id) == settled


@pytest.mark.anyio
async def test_metadata_patch_requires_authenticated_operator_ingress(tmp_path):
    async with native_external_runs(tmp_path) as opened:
        runtime = opened.bootstrap.runtime
        state = await opened.contexts.snapshot(ContextId("personal"))
        async with httpx.AsyncClient(
            transport=httpx.ASGITransport(app=_boundary(runtime, principal=None)),
            base_url="http://native.test",
        ) as client:
            response = await client.patch(
                "/ui-api/v1/contexts/personal",
                headers={"Idempotency-Key": "anonymous"},
                json={"expected_revision": 0, "title": "Denied"},
            )
        assert response.status_code == 401, response.text
        call = _call("bridge-metadata")
        call = call.model_copy(
            update={
                "call": call.call.model_copy(
                    update={"source_plane": BoundarySourcePlane.BRIDGE}
                )
            }
        )
        result = await ContextUseCases(
            MagicMock(spec=ContextDashboardQueries),
            runtime=runtime,
            provisioning=MagicMock(spec=ContextProvisioningService),
            folders=workspace_folder_policy(Path("/nonexistent-perdura-instance")),
        ).patch_metadata(
            call,
            ContextId("personal"),
            ContextMetadataPatchRequest(expected_revision=0, title="Denied"),
        )
        assert isinstance(result, Failure)
        assert isinstance(result.failure(), ForbiddenBoundaryError)
        assert await opened.contexts.snapshot(ContextId("personal")) == state


@pytest.mark.anyio
async def test_metadata_patch_cannot_write_a_canonically_closed_context(tmp_path):
    context_id = ContextId("personal")
    async with native_external_runs(tmp_path) as opened:
        for name, model in (
            (REQUEST_CONTEXT_CLOSE, RequestContextClose),
            (FINALIZE_CONTEXT_CLOSE, FinalizeContextClose),
        ):
            state = await opened.contexts.snapshot(context_id)
            command_id = CommandId(f"metadata-test:{name}")
            await opened.commands.submit(
                context_id,
                Command(
                    command_id=command_id,
                    name=name,
                    data=model(
                        context_id=context_id,
                        expected_revision=state.record.revision,
                        message_id=derive_message_id(command_id, 0),
                        occurred_at=opened.instance.command_time(),
                        source=RuntimeMessageSource(
                            kind=MessageSourceKind.RUNTIME,
                            content_authority=MessageAuthority.RUNTIME,
                            component_id=RuntimeComponentId("test.metadata"),
                        ),
                    ),
                ),
                deadline=create_local_deadline(5),
            )
        closed = await opened.contexts.snapshot(context_id)
        async with httpx.AsyncClient(
            transport=httpx.ASGITransport(app=_boundary(opened.bootstrap.runtime)),
            base_url="http://native.test",
        ) as client:
            response = await client.patch(
                "/ui-api/v1/contexts/personal",
                headers={"Idempotency-Key": "closed"},
                json={"expected_revision": closed.record.revision, "title": "Denied"},
            )
        assert response.status_code == 403, response.text
        assert await opened.contexts.snapshot(context_id) == closed


@pytest.mark.anyio
async def test_dashboard_waiting_run_is_not_a_pending_operator_request(tmp_path):
    async with native_active_run(tmp_path) as (opened, context_id, run_id, step_id):
        state = await opened.contexts.snapshot(context_id)
        await opened.commands.submit(
            context_id,
            Command(
                command_id=CommandId("dashboard-park"),
                name=RECORD_STEP_EXIT,
                data=RecordStepExit(
                    context_id=context_id,
                    run_id=run_id,
                    step_id=step_id,
                    attempt=state.run(run_id).attempt,
                    terminal=StepTerminal(
                        kind=StepTerminalKind.COMPLETED,
                        output=StepOutput(value=None),
                        error=None,
                    ),
                    transition=RunWait(message_ids=()),
                    message_id=MessageId("dashboard-parked"),
                    occurred_at=OccurredAt(6),
                    source=RuntimeMessageSource(
                        kind=MessageSourceKind.RUNTIME,
                        content_authority=MessageAuthority.RUNTIME,
                        component_id=RuntimeComponentId("test.dashboard"),
                    ),
                ),
            ),
            deadline=actor_test_deadline(),
        )
        canonical = await opened.contexts.snapshot(context_id)
        async with httpx.AsyncClient(
            transport=httpx.ASGITransport(app=_dashboard_boundary(opened)),
            base_url="http://native.test",
        ) as client:
            response = await client.get(f"/ui-api/v1/contexts/{context_id}/progress")
            attention = await client.get("/ui-api/v1/attention")
        assert response.status_code == attention.status_code == 200
        progress = response.json()
        assert progress["context_id"] == context_id
        assert [
            (run["context_id"], run["inference_id"], run["phase"])
            for run in progress["inferences"]
        ] == [(context_id, run_id, canonical.run(run_id).phase.value)]
        assert canonical.run(run_id).phase.value == "waiting"
        assert (
            progress["pending_requests"] == attention.json()["pending_requests"] == []
        )
        assert progress["plan_counts"] is None
        assert await opened.contexts.snapshot(context_id) == canonical


@pytest.mark.anyio
async def test_dashboard_work_commands_survive_recovery_without_settling_the_run(
    tmp_path,
):
    work_id = WorkItemId("investigate")
    async with native_active_run(tmp_path) as (opened, context_id, run_id, step_id):
        initial = await opened.contexts.snapshot(context_id)
        trace = {"run_id": run_id, "step_id": step_id}
        commands = (
            (
                CREATE_WORK,
                CreateWorkItem(
                    initial_refs=(),
                    **trace,
                    context_id=context_id,
                    work_item_id=work_id,
                    goal="Investigate",
                    origin=WorkItemOrigin.RUNTIME,
                    message_id=MessageId("work-created"),
                    occurred_at=OccurredAt(6),
                ),
                "ready",
                "Investigate",
            ),
            (
                START_WORK,
                StartWorkItem(
                    **trace,
                    work_item_id=work_id,
                    message_id=MessageId("work-started"),
                    occurred_at=OccurredAt(7),
                ),
                "active",
                "Investigate",
            ),
            (
                UPDATE_WORK,
                UpdateWorkItem(
                    **trace,
                    work_item_id=work_id,
                    goal="Investigate the evidence",
                    message_id=MessageId("work-revised"),
                    occurred_at=OccurredAt(8),
                ),
                "active",
                "Investigate the evidence",
            ),
            (
                COMPLETE_WORK,
                CompleteWorkItem(
                    **trace,
                    work_item_id=work_id,
                    message_id=MessageId("work-completed"),
                    occurred_at=OccurredAt(9),
                ),
                "completed",
                "Investigate the evidence",
            ),
        )
        async with httpx.AsyncClient(
            transport=httpx.ASGITransport(app=_dashboard_boundary(opened)),
            base_url="http://native.test",
        ) as client:
            for name, data, phase, goal in commands:
                command = Command(
                    command_id=CommandId(f"dashboard:{name}"), name=name, data=data
                )
                receipt = await opened.commands.submit(
                    context_id, command, deadline=actor_test_deadline()
                )
                replay = await opened.commands.submit(
                    context_id, command, deadline=actor_test_deadline()
                )
                assert replay == receipt
                progress = await client.get(
                    f"/ui-api/v1/contexts/{context_id}/progress"
                )
                detail = await client.get(
                    f"/ui-api/v1/contexts/{context_id}/work-items/{work_id}"
                )
                assert progress.status_code == detail.status_code == 200
                item = progress.json()["work_items"][0]
                canonical = await opened.contexts.snapshot(context_id)
                assert (
                    item["context_id"],
                    item["work_item_id"],
                    item["phase"],
                    item["goal"],
                ) == (
                    context_id,
                    work_id,
                    phase,
                    goal,
                )
                assert item["phase"] == canonical.work.require(work_id).phase.value
                assert {key: detail.json()[key] for key in item} == item
                assert (
                    detail.json()["created_by_inference_id"],
                    detail.json()["created_from"]["code_run_id"],
                ) == (run_id, step_id)
                assert canonical.runs == initial.runs
                assert tuple(
                    head for item in canonical.work.items for head in item.results
                ) == tuple(head for item in initial.work.items for head in item.results)
                assert progress.json()["plan_counts"] == {
                    "total": 1,
                    "completed": int(phase == "completed"),
                }
            settled_work = canonical.work
            completions = await opened.contexts.read_by_name(
                context_id, WORK_COMPLETED, after=LogPosition(0), limit=10
            )
            assert len(completions) == 1
            assert completions[0][2].meta.id == MessageId("work-completed")
            final_detail = detail.json()
    async with native_external_runs(tmp_path, recover=True) as recovered:
        assert (await recovered.contexts.snapshot(context_id)).work == settled_work
        async with httpx.AsyncClient(
            transport=httpx.ASGITransport(app=_dashboard_boundary(recovered)),
            base_url="http://native.test",
        ) as client:
            detail = await client.get(
                f"/ui-api/v1/contexts/{context_id}/work-items/{work_id}"
            )
        assert detail.status_code == 200, detail.text
        assert detail.json() == final_detail
        assert (
            await recovered.contexts.read_by_name(
                context_id, WORK_COMPLETED, after=LogPosition(0), limit=10
            )
            == completions
        )


@pytest.mark.anyio
@pytest.mark.parametrize(
    "kind", ["deny", "choice", "custom", "secret", "secret_rejected"]
)
async def test_dashboard_interaction_outcome_is_the_canonical_channel_reply(
    tmp_path, kind
):
    plaintext = "private-dashboard-credential-value"
    async with native_active_run(tmp_path) as (opened, context_id, run_id, step_id):
        channel_id = operator_channel_id(context_id)
        request_id = MessageId(f"dashboard-request:{kind}")
        if kind == "deny":
            card = ApprovalRequest(
                goal_epoch=(
                    await opened.contexts.snapshot(context_id)
                ).record.permission_goal_epoch,
                intent=InteractionIntent.APPROVAL,
                title="Send report",
                permissions=(
                    PermissionRequest(
                        requirements=(
                            PermissionRequirement(
                                object=ContextPermissionObject(
                                    instance_id=LOCAL_INSTANCE_ID, context_id=context_id
                                ),
                                level=PermissionLevel.READ,
                            ),
                        ),
                        reason="Inspect the participating Context",
                    ),
                ),
            )
            answer = {"intent": "approval", "decision": "deny", "comment": "Keep draft"}
        elif kind in {"choice", "custom"}:
            card = ChooseOneRequest(
                intent=InteractionIntent.CHOOSE_ONE,
                title="Destination",
                body="Choose destination",
                question="Where?",
                options=(
                    ChoiceOption(value="staging", label="Staging"),
                    ChoiceOption(value="production", label="Production"),
                ),
            )
            answer = {
                "intent": "choose_one",
                "selected_value": "staging" if kind == "choice" else None,
                "custom_text": "Canary cluster" if kind == "custom" else "",
            }
        else:
            card = CollectSecretRequest(
                intent=InteractionIntent.COLLECT_SECRET,
                title="Credentials",
                body="Provide credential",
                fields=(SecretField(key="password", label="Password"),),
            )
            answer = None
        await opened.commands.submit(
            context_id,
            Command(
                command_id=CommandId(f"post:{kind}"),
                name=POST_MESSAGE,
                data=PostCommunicationMessage(
                    channel_id=channel_id,
                    sender_endpoint_id=context_endpoint_id(context_id),
                    content=InteractionRequestContent(
                        kind=MessageContentKind.INTERACTION_REQUEST,
                        context_id=context_id,
                        run_id=run_id,
                        request=card,
                    ),
                    attachments=(),
                    message_id=request_id,
                    occurred_at=OccurredAt(6),
                    reply_to=None,
                    origin=CommunicationOrigin(
                        context_id=context_id, run_id=run_id, step_id=step_id
                    ),
                ),
            ),
            deadline=actor_test_deadline(),
        )
        async with httpx.AsyncClient(
            transport=httpx.ASGITransport(app=_dashboard_boundary(opened)),
            base_url="http://native.test",
        ) as client:
            before = await client.get("/ui-api/v1/attention")
            assert before.status_code == 200, before.text
            assert [
                (item["context_id"], item["channel_id"], item["message_id"])
                for item in before.json()["pending_requests"]
            ] == [(context_id, channel_id, request_id)]
            body = {"channel_id": channel_id, "reply_to_message_id": request_id}
            if answer is None:
                rejected = kind == "secret_rejected"
                body.update(
                    {
                        "rejected": rejected,
                        "answers": []
                        if rejected
                        else [{"field_key": "password", "value": plaintext}],
                    }
                )
                if not rejected:
                    body["scope"] = "context"
                endpoint = "respond-secret"
            else:
                body["response"] = answer
                endpoint = "respond"
            result = await client.post(
                f"/ui-api/v1/contexts/{context_id}/channels/messages/{endpoint}",
                headers={"Idempotency-Key": f"answer:{kind}"},
                json=body,
            )
            assert result.status_code == 200, result.text
            progress = await client.get(f"/ui-api/v1/contexts/{context_id}/progress")
            attention = await client.get("/ui-api/v1/attention")
            history = await client.get(
                f"/ui-api/v1/contexts/{context_id}/channels/{channel_id}/messages"
            )
            thread = await client.get(
                f"/ui-api/v1/contexts/{context_id}/channels/{channel_id}/reply-thread",
                params={"anchor": request_id},
            )
        for response in (progress, attention, history, thread):
            assert response.status_code == 200, response.text
        assert (
            progress.json()["pending_requests"]
            == attention.json()["pending_requests"]
            == []
        )
        canonical = await opened.contexts.snapshot(context_id)
        posted = canonical.communication.posted_message(
            MessageId(result.json()["message_id"])
        )
        assert posted is not None
        assert posted.reply_to == request_id
        assert posted.sender_endpoint_id == dashboard_endpoint_id(context_id)
        response_rows = [
            row
            for row in history.json()["messages"]
            if row["message_id"] == posted.message_id
        ]
        assert len(response_rows) == 1
        row = response_rows[0]
        assert row["data"] == posted.content.model_dump(mode="json")
        assert posted.content.answered_by_policy is False
        assert row["meta"]["reply_parent"]["message_id"] == request_id
        assert (result.json()["context_id"], result.json()["inference_id"]) == (
            context_id,
            run_id,
        )
        request_row = next(
            row for row in history.json()["messages"] if row["message_id"] == request_id
        )
        original = canonical.communication.posted_message(request_id)
        assert original.origin == CommunicationOrigin(
            context_id=context_id, run_id=run_id, step_id=step_id
        )
        assert original.origin is not None
        assert request_row["meta"]["origin"] == {
            "context_id": context_id,
            "inference_id": run_id,
            "code_run_id": step_id,
        }
        assert (
            request_row["data"]["context_id"],
            request_row["data"]["inference_id"],
        ) == (
            context_id,
            run_id,
        )
        assert request_row["data"]["lifecycle"]["state"] == "answered"
        assert thread.json()["root"]["message_id"] == request_id
        assert [reply["message_id"] for reply in thread.json()["replies"]] == [
            posted.message_id
        ]
        if answer is not None:
            assert all(
                row["data"]["response"][key] == value for key, value in answer.items()
            )
        elif kind == "secret":
            stored = row["data"]["response"]["answers"][0]
            assert (
                opened.secret_backend.resolve(
                    SecretBindingKey(
                        owner_kind=SecretBindingOwnerKind.CONTEXT,
                        owner_id=str(context_id),
                        name=stored["secret_name"],
                    ),
                    stored["secret_revision"],
                )
                == plaintext
            )
        else:
            assert row["data"]["response"]["rejected"] is True
            assert row["data"]["response"]["answers"] == []
        committed = await opened.contexts.read_after(
            context_id, LogPosition(0), limit=200
        )
        assert committed[-1][0] == canonical.log_position
        for _position, _schema, message in committed:
            assert plaintext not in message.model_dump_json()
        for serialized in (
            canonical.model_dump_json(),
            result.text,
            progress.text,
            attention.text,
            history.text,
            thread.text,
        ):
            assert plaintext not in serialized


def test_metadata_commands_require_a_revision_and_concrete_intent():
    envelope = dict(
        context_id=ContextId("personal"),
        message_id=MessageId("metadata"),
        occurred_at=OccurredAt(1),
        source=RuntimeMessageSource(
            kind=MessageSourceKind.RUNTIME,
            content_authority=MessageAuthority.RUNTIME,
            component_id=RuntimeComponentId("operator"),
        ),
    )
    with pytest.raises(ValidationError, match="expected_revision"):
        ChangeContextMetadata.model_validate({**envelope, "title": "Only a title"})
    with pytest.raises(ValidationError, match="requires a title"):
        ChangeContextMetadata.model_validate({**envelope, "expected_revision": 0})
    assert (
        ChangeContextMetadata(**envelope, expected_revision=0, title="Title").title
        == "Title"
    )
    both = ChangeContextMetadata(
        **envelope, expected_revision=0, title="Title", instructions="Replacement"
    )
    assert both.title == "Title"
    assert both.instructions == "Replacement"
    goal_only = ChangeContextMetadata(
        **envelope, expected_revision=0, instructions="Replacement"
    )
    assert goal_only.title is None
    assert goal_only.instructions == "Replacement"
    with pytest.raises(ValidationError, match="must not be blank"):
        ChangeContextMetadata(**envelope, expected_revision=0, instructions="   ")


def test_metadata_fingerprints_ignore_only_append_envelope_identity():
    registry = CommandDefinitionRegistry()
    for definition in context_commands(
        StepExecutionConfig(runtime_operation_timeout_seconds=5)
    ):
        registry.register(definition)
    registry.close()
    source = RuntimeMessageSource(
        kind=MessageSourceKind.RUNTIME,
        content_authority=MessageAuthority.RUNTIME,
        component_id=RuntimeComponentId("operator"),
    )
    opened = Command(
        command_id=CommandId("open"),
        name=OPEN_CONTEXT,
        data=OpenContext(
            context_id=ContextId("personal"),
            provisioning_message_id=MessageId("provision"),
            initial_responsible=ContextEndpointDescriptor(
                kind=EndpointKind.CONTEXT,
                context_id=ContextId("personal"),
                display_name="Personal",
                role="assistant",
                driver=LlmDriverSpec(description="Assist"),
            ),
            parent_endpoint=None,
            message_id=MessageId("opened"),
            occurred_at=OccurredAt(1),
            source=source,
        ),
    )
    updated = Command(
        command_id=CommandId("update"),
        name=CHANGE_CONTEXT_METADATA,
        data=ChangeContextMetadata(
            context_id=ContextId("personal"),
            expected_revision=0,
            title="Replacement",
            message_id=MessageId("updated"),
            occurred_at=OccurredAt(2),
            source=source,
        ),
    )
    for command in (opened, updated):
        retry = command.model_copy(
            update={
                "data": command.data.model_copy(
                    update={
                        "message_id": MessageId(f"retry-{command.command_id}"),
                        "occurred_at": OccurredAt(91),
                    }
                )
            }
        )
        assert registry.fingerprint(command) == registry.fingerprint(retry)
    different_intent = updated.model_copy(
        update={"data": updated.data.model_copy(update={"title": "Another title"})}
    )
    assert registry.fingerprint(updated) != registry.fingerprint(different_intent)


@pytest.mark.anyio
async def test_metadata_projection_is_typed_and_wrong_fact_family_is_refused(tmp_path):
    async with native_external_runs(tmp_path) as opened:
        original = await opened.contexts.snapshot(ContextId("personal"))
        definition = next(
            item
            for item in context_commands(
                StepExecutionConfig(runtime_operation_timeout_seconds=5)
            )
            if item.name == CHANGE_CONTEXT_METADATA
        )
        request = ChangeContextMetadata(
            context_id=original.record.context_id,
            expected_revision=original.record.revision,
            title="Changed",
            message_id=MessageId("metadata-fact"),
            occurred_at=OccurredAt(2),
            source=RuntimeMessageSource(
                kind=MessageSourceKind.RUNTIME,
                content_authority=MessageAuthority.RUNTIME,
                component_id=RuntimeComponentId("operator"),
            ),
        )
        (fact,) = definition.decision(request, original)
        assert fact.meta.name == CONTEXT_METADATA_CHANGED
        assert fact.data.title == "Changed"
        reducer = next(
            item.reducer
            for item in context_message_definitions()
            if item.name == CONTEXT_METADATA_CHANGED
        )
        wrong_family = fact.model_copy(
            update={"meta": fact.meta.model_copy(update={"name": CONTEXT_OPENED})}
        )
        with pytest.raises(ValueError, match="Metadata reducer received another fact"):
            reducer(original, wrong_family)
        assert await opened.contexts.snapshot(original.record.context_id) == original
        renamed = reducer(original, fact)
        assert renamed.record.instructions == original.record.instructions
        view = ContextMetadataView(
            context_id=original.record.context_id,
            title=fact.data.title,
            instructions=renamed.record.instructions,
            revision=original.record.revision + 1,
        )
        assert ContextMetadataView.model_validate(view.model_dump()) == view
        assert view.model_dump(mode="json") == {
            "context_id": "personal",
            "title": "Changed",
            "instructions": original.record.instructions,
            "revision": 1,
            "title_source": "unknown",
        }


@pytest.mark.anyio
async def test_title_edit_commits_one_fact_without_inbox_delivery_after_first_step(
    tmp_path,
):
    async with native_active_run(tmp_path) as (opened, context_id, run_id, step_id):
        before = await opened.contexts.snapshot(context_id)
        assert before.run(run_id).step_ids == (step_id,)
        key = "metadata-after-first-step"
        app = _boundary(opened.bootstrap.runtime)
        async with httpx.AsyncClient(
            transport=httpx.ASGITransport(app=app), base_url="http://native.test"
        ) as client:
            response = await client.patch(
                f"/api/v1/contexts/{context_id}",
                headers={"Idempotency-Key": key},
                json={
                    "expected_revision": before.record.revision,
                    "title": "Updated title",
                },
            )
        assert response.status_code == 200, response.text
        command_id = derive_ingress_command_id(key, CHANGE_CONTEXT_METADATA)
        receipt = await opened.contexts.read_command_receipt(context_id, command_id)
        assert receipt is not None
        messages = []
        for identity in receipt.receipt.message_ids:
            positioned = await opened.contexts.get_message(context_id, identity)
            assert positioned is not None
            messages.append(positioned[2])
        assert tuple(message.meta.name for message in messages) == (
            CONTEXT_METADATA_CHANGED,
        )
        (canonical,) = messages
        after = await opened.contexts.snapshot(context_id)
        assert after.record.instructions == before.record.instructions
        assert after.record.title == "Updated title"
        assert after.inbox == before.inbox
        assert all(
            item.message_id != canonical.meta.id for item in after.inbox.deliveries
        )


@pytest.mark.anyio
async def test_title_fact_before_first_step_is_committed_but_not_delivered(
    tmp_path,
):
    async with native_external_runs(tmp_path) as opened:
        admission = await opened.client.post(
            "/api/v1/contexts",
            headers={"Idempotency-Key": "metadata-queued-run"},
            json={
                "instructions": "Observe metadata later",
                "spec": {
                    "model_id": "model",
                    "mcp_servers": [],
                },
            },
        )
        assert admission.status_code == 200, admission.text
        context_id = ContextId(admission.json()["context_id"])
        before = await opened.contexts.snapshot(context_id)
        assert all(not run.step_ids for run in before.runs)
        wrong_id = CommandId("metadata-wrong-context")
        with pytest.raises(CommandAuthorizationDenied):
            await opened.commands.submit(
                context_id,
                Command(
                    command_id=wrong_id,
                    name=CHANGE_CONTEXT_METADATA,
                    data=ChangeContextMetadata(
                        context_id=ContextId("another-context"),
                        expected_revision=before.record.revision,
                        title="Must not commit",
                        message_id=MessageId("metadata-wrong-context-fact"),
                        occurred_at=OccurredAt(20),
                        source=RuntimeMessageSource(
                            kind=MessageSourceKind.RUNTIME,
                            content_authority=MessageAuthority.RUNTIME,
                            component_id=RuntimeComponentId("test.metadata-owner"),
                        ),
                    ),
                ),
                deadline=actor_test_deadline(),
            )
        assert await opened.contexts.snapshot(context_id) == before
        assert await opened.contexts.read_command_receipt(context_id, wrong_id) is None
        key = "metadata-before-first-step"
        body = {
            "expected_revision": before.record.revision,
            "title": "Updated before start",
        }
        async with httpx.AsyncClient(
            transport=httpx.ASGITransport(app=_boundary(opened.bootstrap.runtime)),
            base_url="http://native.test",
        ) as client:
            path = f"/api/v1/contexts/{context_id}"
            response = await client.patch(
                path, headers={"Idempotency-Key": key}, json=body
            )
            assert response.status_code == 200, response.text
            after = await opened.contexts.snapshot(context_id)
            receipt = await opened.contexts.read_command_receipt(
                context_id, derive_ingress_command_id(key, CHANGE_CONTEXT_METADATA)
            )
            assert receipt is not None
            assert len(receipt.receipt.message_ids) == 1
            assert after.log_position == before.log_position + 1
            assert after.inbox == before.inbox
            replay = await client.patch(
                path, headers={"Idempotency-Key": key}, json=body
            )
            assert replay.status_code == 200, replay.text
            assert replay.json() == response.json()
            assert await opened.contexts.snapshot(context_id) == after
            stale = await client.patch(
                path,
                headers={"Idempotency-Key": "metadata-stale-after-summary"},
                json=body,
            )
            assert stale.status_code == 409, stale.text
            assert await opened.contexts.snapshot(context_id) == after
            later = await client.patch(
                path,
                headers={"Idempotency-Key": "metadata-following-summary"},
                json={
                    "expected_revision": after.record.revision,
                    "title": "Still writable",
                },
            )
            assert later.status_code == 200, later.text
            assert later.json()["instructions"] == before.record.instructions
