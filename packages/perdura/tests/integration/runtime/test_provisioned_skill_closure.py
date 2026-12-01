"""Declared Skill packages activate through their actual admitted binding."""

from __future__ import annotations

from pathlib import Path

import httpx
import pytest
from helpers.context_completion import wait_for_context_completion
from helpers.host_context_observation import wait_for_context_state
from helpers.host_state import host_server_state
from helpers.http_app import (
    create_test_http_app,
    http_app_token,
    open_test_http_client,
    read_test_context_step_context,
    read_test_context_steps,
)
from helpers.queued_inference import (
    SCRIPTED_MODEL_ID,
    execute_python_turn,
    scripted_inference,
    written_report_return,
)
from helpers.sandbox_killing_inference import write_runtime_overlay
from helpers.tool_sandbox_lane_support import json_object, read_written_json_object
from perdura.abi.execution.process_boundary import SandboxMode
from perdura.abi.execution.run_phase import RunPhase
from perdura.abi.notice.agent_context import (
    AgentDataPlaneSectionKind,
    SectionPlacement,
    data_plane_sections_at,
)
from perdura.contracts.dashboard.steps import (
    DashboardStepFullContextView,
)
from perdura.kernel.execution.agent_prompt_instruction_entries import ACTIVATED_MARKER
from perdura.kernel.syscall.recorded_prompt import assemble_recorded_prompt
from perdura.primitive.identities import ContextId as RuntimeContextId
from perdura.primitive.identities import RunId as RuntimeRunId
from perdura.primitive.identities import StepId as RuntimeStepId
from perdura.sdk import (
    AddressableChannelInteractionRequestData,
    ChannelId,
    Client,
    ConfirmationResponse,
    ContextCreateRequest,
    ContextCreateSpec,
    ContextGoalStatus,
    ContextId,
    IdempotencyKey,
    InteractionIntent,
    InteractionReply,
    InteractionRequestLifecycleState,
    MessageRequest,
)
from perdura.sdk import ContextId as SDKContextIdentity
from returns.result import Success

_VENDOR_ONBOARDING_SKILL_MD = """---
name: vendor-onboarding
description: Onboard a new vendor using the provisioned CLI.
metadata:
  version: 1.0.0
  when_to_use: Use when a task asks to onboard a vendor.
---

# Vendor Onboarding

Use the provisioned `himalaya` CLI through the shell, never the built-in
email profile.
"""

_SKILL_BODY_SENTENCE = "Use the provisioned `himalaya` CLI through the shell"

# Step 1: the naive call the closure exists to make succeed -- no plugin.*
# call, no path lookup, no access request. Unchanged from Phase 0 except that
# it no longer returns, so a second Step can observe the [Skills] prompt.
_NAIVE_ACTIVATE_PROGRAM = execute_python_turn(
    "Activating the provisioned Skill in the first Step.",
    """try:
    activated = await skill.activate("vendor-onboarding")
    activation_error = None
except OperationFailed as failure:
    activated = None
    activation_error = str(failure)""",
)

# Step 2: report the first Step's outcome and prove a declared package is not
# a Task filesystem capability. It is also the Step whose prompt the
# [Instructions] assertion below reads.
_REPORT_ACTIVATION_PROGRAM = execute_python_turn(
    "Reporting the Step 1 activation outcome.",
    """report = {
    "activated": activated,
    "activation_error": activation_error,
}
"""
    + written_report_return(),
)


@pytest.mark.anyio
@pytest.mark.parametrize(
    "sandbox_death", [False, True], ids=["host-reopen", "sandbox-death"]
)
async def test_recovered_run_keeps_its_skill_package_and_pending_confirmation(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, sandbox_death: bool
) -> None:
    source = tmp_path / "vendor-onboarding"
    source.mkdir()
    entrypoint = source / "SKILL.md"
    admitted_source = _VENDOR_ONBOARDING_SKILL_MD
    entrypoint.write_text(admitted_source, encoding="utf-8")
    store_root = tmp_path / "instance"
    if sandbox_death:
        write_runtime_overlay(
            store_root,
            {
                "step_execution": {
                    "max_steps_without_progress": 1,
                    "max_system_recovery_restarts": 1,
                }
            },
        )
    ask = execute_python_turn(
        "Activate the admitted Skill and retain a pending confirmation.",
        'await skill.activate("vendor-onboarding")\n'
        "confirmation = await me.dashboard.request_confirmation(\n"
        '    title="Proceed?", body="Use the admitted package.")\n'
        "await suspend()",
    )
    finish = execute_python_turn(
        "Read the original confirmation after system recovery.",
        "answer = await confirmation.get()\n"
        'report = {"confirmed": answer["confirmed"]}\n' + written_report_return(),
    )
    death = execute_python_turn(
        "Lose the sandbox while the original confirmation remains pending.",
        "import os\nimport signal\nos.kill(os.getpid(), signal.SIGKILL)",
    )
    park = execute_python_turn(
        "Keep the recovered confirmation pending for the operator.", "await suspend()"
    )
    # The first death follows the wake message, so it is progress; the second
    # repeats it without new input and, at a limit of one, ends the attempt,
    # which system recovery then replaces.
    turns = (ask, death, death, park, finish) if sandbox_death else (ask, finish)
    async with scripted_inference(store_root, monkeypatch, turns) as inference:
        app = create_test_http_app(store_root)
        async with app.router.lifespan_context(app):
            state = host_server_state(app)
            async with Client.connect(
                "http://perdura.test",
                transport=httpx.ASGITransport(app=app),
                token=http_app_token(app),
            ) as client:
                result = await client.contexts.create(
                    ContextCreateRequest(
                        goal="Retain the admitted Skill across Host recovery",
                        spec=ContextCreateSpec(
                            model_id=SCRIPTED_MODEL_ID,
                            plugins=[source],
                            mcp_servers=[],
                            sandbox=SandboxMode.FULL_ACCESS,
                        ),
                    ),
                    idempotency_key=IdempotencyKey("skill-recovery:start"),
                )
                assert isinstance(result, Success), result
                started = result.unwrap()
                initial = await wait_for_context_state(
                    state,
                    context_id=started.context_id,
                    predicate=lambda snapshot: bool(snapshot.runs)
                    and snapshot.runs[0].phase is RunPhase.WAITING,
                    what="the first execution waiting for confirmation",
                )
                initial_execution = initial.runs[0].invocation.run_id
                requests = await client.channels.list_messages(
                    ContextId(started.context_id),
                    ChannelId(started.channel_id),
                    kind="interaction_request",
                )
                assert isinstance(requests, Success), requests
                (pending,) = requests.unwrap().messages
                first_steps = await read_test_context_steps(
                    store_root, ContextId(started.context_id)
                )
                assert len(first_steps) == 1
                assert inference.request_count == 1
                admitted = state.services.runtime.resident_state(
                    RuntimeContextId(started.context_id)
                ).run(RuntimeRunId(initial_execution))

        entrypoint.write_text(
            admitted_source.replace("# Vendor Onboarding", "# Changed after admission"),
            encoding="utf-8",
        )
        app = create_test_http_app(store_root)
        async with app.router.lifespan_context(app):
            state = host_server_state(app)
            async with Client.connect(
                "http://perdura.test",
                transport=httpx.ASGITransport(app=app),
                token=http_app_token(app),
            ) as client:
                if sandbox_death:
                    sent = await client.channels.send_message(
                        ContextId(started.context_id),
                        ChannelId(started.channel_id),
                        MessageRequest(
                            message="Observe residency replacement before answering."
                        ),
                        idempotency_key=IdempotencyKey("skill-recovery:wake"),
                    )
                    assert isinstance(sent, Success), sent
                    ended = await wait_for_context_state(
                        state,
                        context_id=started.context_id,
                        predicate=lambda snapshot: len(snapshot.steps) >= 3
                        and snapshot.runs[-1].phase is RunPhase.FAILED,
                        what="the execution ending after repeated sandbox loss",
                    )
                    failed_execution = ended.runs[-1]
                    recovery_input = await client.channels.send_message(
                        ContextId(started.context_id),
                        ChannelId(started.channel_id),
                        MessageRequest(
                            message="Continue with the pending confirmation after sandbox loss."
                        ),
                        idempotency_key=IdempotencyKey("skill-recovery:after-loss"),
                    )
                    assert isinstance(recovery_input, Success), recovery_input
                    recovered = await wait_for_context_state(
                        state,
                        context_id=started.context_id,
                        predicate=lambda snapshot: len(snapshot.steps) == 4
                        and snapshot.runs[-1].phase is RunPhase.WAITING,
                        what="a fresh execution retaining the unanswered confirmation",
                    )
                    assert (
                        recovered.run(failed_execution.invocation.run_id)
                        == failed_execution
                    )
                retained_requests = await client.channels.list_messages(
                    ContextId(started.context_id),
                    ChannelId(started.channel_id),
                    kind="interaction_request",
                )
                assert isinstance(retained_requests, Success), retained_requests
                (retained_request,) = retained_requests.unwrap().messages
                assert retained_request.message_id == pending.message_id
                assert isinstance(
                    retained_request.data, AddressableChannelInteractionRequestData
                )
                assert retained_request.data.lifecycle.state is (
                    InteractionRequestLifecycleState.AWAITING_RESPONSE
                )
                response = await client.interactions.respond(
                    ContextId(started.context_id),
                    InteractionReply(
                        channel_id=str(pending.channel),
                        reply_to_message_id=str(pending.message_id),
                        response=ConfirmationResponse(
                            intent=InteractionIntent.CONFIRMATION, confirmed=True
                        ),
                    ),
                    idempotency_key=IdempotencyKey("skill-recovery:confirm"),
                )
                assert isinstance(response, Success), response
                completed = await wait_for_context_completion(
                    client, ContextId(started.context_id)
                )
                assert isinstance(completed, Success), completed
                assert completed.unwrap().status is ContextGoalStatus.RETURNED, (
                    completed
                )
                steps = await read_test_context_steps(
                    store_root, ContextId(started.context_id)
                )
                assert len(steps) == (5 if sandbox_death else 2)
                replacement = await read_test_context_step_context(
                    store_root,
                    ContextId(started.context_id),
                    steps[3 if sandbox_death else 1].step_id,
                )
                assert replacement.data_plane_sections is not None
                snapshot = state.services.runtime.resident_state(
                    RuntimeContextId(started.context_id)
                )
                prompt = assemble_recorded_prompt(
                    RuntimeStepId(steps[3 if sandbox_death else 1].step_id), snapshot
                )
                assert prompt is not None
                assert prompt.current_state is not None
                instructions = tuple(
                    section.body
                    for section in prompt.current_state.full_sections
                    if section.kind is AgentDataPlaneSectionKind.INSTRUCTIONS
                )
                assert instructions == (
                    "# skill: vendor-onboarding\n" + admitted_source,
                )
                # Recovery deliberately re-emits FULL state; each typed snapshot
                # must still contain exactly the originally admitted instructions.
                for record in snapshot.step_prompts.records:
                    segment = record.turn.state_segment
                    if segment is None:
                        continue
                    historical_instructions = tuple(
                        section.body
                        for section in segment.sections
                        if section.kind is AgentDataPlaneSectionKind.INSTRUCTIONS
                    )
                    if historical_instructions:
                        assert historical_instructions == (
                            "# skill: vendor-onboarding\n" + admitted_source,
                        )
                assert all(
                    message.content.count(admitted_source) == 1
                    for message in replacement.full_context
                    if admitted_source in message.content
                )
                assert not any(
                    "# Changed after admission" in message.content
                    for message in replacement.full_context
                )
                report = await read_written_json_object(
                    store_root,
                    ContextId(started.context_id),
                    context="recovered confirmation report",
                )
                assert report == {"confirmed": True}
                assert inference.request_count == (5 if sandbox_death else 2)
                settled = state.services.runtime.resident_state(
                    RuntimeContextId(started.context_id)
                ).run(RuntimeRunId(initial_execution))
                assert settled.invocation == admitted.invocation
                assert settled.configuration.plugins == admitted.configuration.plugins
                assert settled.execution_skills == admitted.execution_skills


@pytest.mark.anyio
async def test_run_declared_plugin_reaches_active_skill_with_one_naive_call(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Package admission and actual owned binding reach the next Step.

    A second Job then reuses the package already admitted in the Instance. This
    is the public boundary regression for the Cat4 failure: the two runs have
    different Job identities and share one Instance store. The second run does
    not resubmit the package source: it discovers the immutable Catalog package
    and receives its own Job/Task binding.
    """
    skill_source = tmp_path / "vendor-onboarding"
    skill_source.mkdir(parents=True)
    (skill_source / "SKILL.md").write_text(
        _VENDOR_ONBOARDING_SKILL_MD, encoding="utf-8"
    )

    store_root = tmp_path / "instance"
    async with scripted_inference(
        store_root,
        monkeypatch,
        (_NAIVE_ACTIVATE_PROGRAM, _REPORT_ACTIVATION_PROGRAM) * 2,
    ):
        async with open_test_http_client(store_root) as client:
            spec = ContextCreateSpec(
                model_id=SCRIPTED_MODEL_ID,
                mcp_servers=[],
                sandbox=SandboxMode.FULL_ACCESS,
                plugins=[skill_source],
            )
            started_result_created = await client.contexts.create(
                ContextCreateRequest(
                    goal="onboard a vendor using the provisioned Skill", spec=spec
                ),
                idempotency_key=IdempotencyKey("run:provisioned-skill-closure"),
            )
            assert isinstance(started_result_created, Success), started_result_created
            started_result = await wait_for_context_completion(
                client, SDKContextIdentity(started_result_created.unwrap().context_id)
            )

            assert isinstance(started_result, Success), started_result
            run = started_result.unwrap()

            assert run.status is ContextGoalStatus.RETURNED, run.error
            context_id = ContextId(run.context_id)
            report = await read_written_json_object(
                store_root, context_id, context="provisioned skill closure output"
            )

            activation_error = report.get("activation_error")
            assert activation_error is None, (
                "skill.activate('vendor-onboarding') must succeed in the first Step "
                "with no prior plugin.* call once ContextCreateSpec.plugins admits and binds "
                f"the declared package; production refusal: {activation_error}"
            )
            activated = json_object(
                report.get("activated"), context="skill.activate receipt"
            )
            assert activated.get("state") == "active", activated
            assert activated.get("name") == "vendor-onboarding", activated

            # A declared package is not a Task filesystem capability: this run
            # declares no mounts, and none was fabricated to carry the package.

            steps = await read_test_context_steps(store_root, context_id)
            step_one = await read_test_context_step_context(
                store_root, context_id, steps[0].step_id
            )
            step_two = await read_test_context_step_context(
                store_root, context_id, steps[1].step_id
            )
            assert step_one.data_plane_sections is not None
            assert step_two.data_plane_sections is not None

            # Step 1 activated the Skill mid-cycle. Step 2's state segment carries its
            # complete body as one added Instructions entry marked active: the Skill is
            # readable on the Step after the activation, not at the next floor advance.
            instructions_section = next(
                (
                    section
                    for section in step_two.data_plane_sections
                    if section.kind is AgentDataPlaneSectionKind.INSTRUCTIONS
                ),
                None,
            )
            assert instructions_section is not None, (
                "Step 2's state segment must carry the Skill the previous Step "
                f"activated; sections={[s.kind for s in step_two.data_plane_sections]!r}"
            )
            assert instructions_section.placement is SectionPlacement.STATE
            assert instructions_section.body.startswith(
                f"# skill: vendor-onboarding{ACTIVATED_MARKER}\n"
            )
            assert _SKILL_BODY_SENTENCE in instructions_section.body

            # The front is not rewritten for it: the system message and the definition
            # segment Step 2 sends are exactly what Step 1 sent, and nothing about the
            # activation is deferred behind a notice.
            assert step_two.full_context[0] == step_one.full_context[0]
            assert data_plane_sections_at(
                step_two.data_plane_sections, SectionPlacement.DEFINITION
            ) == data_plane_sections_at(
                step_one.data_plane_sections, SectionPlacement.DEFINITION
            )
            assert _full_text(step_two).count(_SKILL_BODY_SENTENCE) == 1

            second_result_created = await client.contexts.create(
                ContextCreateRequest(
                    goal="onboard a vendor again with the admitted Skill",
                    spec=spec.model_copy(update={"plugins": []}),
                ),
                idempotency_key=IdempotencyKey("run:provisioned-skill-reuse"),
            )
            assert isinstance(second_result_created, Success), second_result_created
            second_result = await wait_for_context_completion(
                client, SDKContextIdentity(second_result_created.unwrap().context_id)
            )
            assert isinstance(second_result, Success), second_result
            second = second_result.unwrap()
            assert second.status is ContextGoalStatus.RETURNED, ("reuse", second.error)

    assert second.context_id != run.context_id
    assert second.own_step_count == run.own_step_count, "reuse takes the same Steps"
    assert second.step_count == run.step_count, "reuse takes the same Steps"


def _full_text(context: DashboardStepFullContextView) -> str:
    return "\n".join(
        message.content if isinstance(message.content, str) else ""
        for message in context.full_context
    )


pytestmark = pytest.mark.contract_family("runtime.plugins")
