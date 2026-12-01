"""An admitted Run renders timestamps from its frozen settings everywhere."""

from pathlib import Path

import pytest
from helpers.native_external_runs import native_external_runs
from helpers.requester_approval import UnexpectedRequesterApprovalTargets
from helpers.run_operation_services import isolated_run_services
from perdura.abi.execution.syscall import StepOperationOrigin
from perdura.abi.notice.agent_context import AgentDataPlaneFilesystem
from perdura.infra.runtime.context_live_permissions import RunLivePermissionFactory
from perdura.infra.runtime.execution.run_owned_operation_executor import (
    RunOwnedOperationExecutor,
)
from perdura.infra.runtime.execution.run_owned_operation_factory import (
    NativeRunOwnedOperationBuilderFactory,
)
from perdura.kernel.context.permissions import GoalApprovalGrants
from perdura.kernel.context.settings_reading import read_context_settings
from perdura.kernel.context.work.wait import DeadlineWorkWait
from perdura.kernel.context.work.wait_render import render_work_wait
from perdura.kernel.execution.agent_projection import build_agent_data_plane
from perdura.kernel.execution.directives import RunActivation
from perdura.kernel.operation.deadline import create_local_deadline
from perdura.primitive.identities import ContextId, OccurredAt, OperationId, StepId


@pytest.mark.anyio
@pytest.mark.contract_family("public.api")
async def test_run_operation_and_prompt_keep_the_admitted_timezone(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("TZ", "Asia/Singapore")
    async with native_external_runs(tmp_path) as opened:
        response = await opened.client.post(
            "/api/v1/contexts",
            headers={"Idempotency-Key": "timezone-authority"},
            json={
                "goal": "Read one frozen execution timezone",
                "spec": {"model_id": "explicit-model", "mcp_servers": []},
            },
        )
        assert response.status_code == 200, response.text
        context_id = ContextId(response.json()["context_id"])
        await opened.conversation.dispatch_pending_context_conversation(context_id)
        state = await opened.contexts.snapshot(context_id)
        run = state.runs[0]
        settings = run.configuration.settings
        activation = RunActivation(
            run=run,
            goal_signature=state.record.goal_signature,
            attempt=1,
            settings=settings,
            file_policy=await opened.configurations.runtime_file_policy(state),
        )
        services = isolated_run_services(
            state, tmp_path, opened.secret_backend, coordinator=opened.coordinator
        )
        factory = NativeRunOwnedOperationBuilderFactory(
            live_permissions_factory=RunLivePermissionFactory(
                opened.contexts,
                opened.configurations,
                opened.coordinator,
                services.file_sources.filesystems,
            ),
            goal_grants=GoalApprovalGrants(),
            requester_targets=UnexpectedRequesterApprovalTargets(),
            activation=activation,
            contexts=opened.contexts,
            access=opened.reads,
            commands=opened.commands,
            coordinator=opened.coordinator,
            configurations=opened.configurations,
            clock=lambda: OccurredAt(1767225600),
            deadline_factory=lambda: create_local_deadline(5),
            secret_backend=opened.secret_backend,
            plugin_agent=services.plugin_agent,
            resources=lambda _: services.resources,
            submission_files=services.submission_files,
            file_sources=services.file_sources,
            interaction_support=services.interaction_support,
            im_admission=services.im_admission,
            instance_state=lambda: opened.instance.state,
            settings=opened.settings,
            context_messages=services.context_messages,
            public_base_url="",
            endpoint_limit=8,
            deliveries_per_minute=60,
            channel_history=services.channel_history,
            past_is_retrievable=True,
        )
        builder = factory(
            instance_root=tmp_path,
            activation=activation,
            filesystem_projection=services.filesystem_projection,
            sandbox_profile=services.sandbox_profile,
        )
        executor = builder(
            operation_id=OperationId("timezone-operation"),
            operation_origin=StepOperationOrigin(step_id=StepId("timezone-step")),
            step_id=StepId("timezone-step"),
            deadline=create_local_deadline(5),
        )
        assert isinstance(executor, RunOwnedOperationExecutor)
        plane = build_agent_data_plane(
            state=state,
            skills=(),
            contributions=(),
            filesystem=AgentDataPlaneFilesystem(),
            run=run,
            settings=settings,
            reference_inputs=(),
        )
        readings = read_context_settings(
            instance=opened.instance.state.settings, configuration=run.configuration
        )
        assert readings["user_timezone"].value == settings.user_timezone
        assert executor.user_timezone == plane.timezone_policy.user_timezone
        wait = DeadlineWorkWait(due_at=OccurredAt(1767225600))
        assert render_work_wait(
            wait, user_timezone=executor.user_timezone
        ) == render_work_wait(wait, user_timezone=plane.timezone_policy.user_timezone)
