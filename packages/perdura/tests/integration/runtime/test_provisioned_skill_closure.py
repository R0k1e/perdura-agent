"""Declared Skill packages activate through their actual admitted binding."""

from __future__ import annotations

import json
from pathlib import Path

import httpx
import pytest
from helpers.context_completion import RunOutcomeStatus, wait_for_context_completion
from helpers.host_context_observation import (
    PARK_PROGRAM,
    parked,
    wait_for_context_state,
)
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
from perdura.kernel.context.code_run_state import CodeRunOutcome
from perdura.kernel.context.inference_reading import inference_read_facts
from perdura.primitive.identities import ContextId as RuntimeContextId
from perdura.sdk import (
    AddressableChannelInteractionRequestData,
    ChannelId,
    Client,
    ConfirmationResponse,
    ContextCreateRequest,
    ContextCreateSpec,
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

# The first CodeRun: the naive call the closure exists to make succeed -- no
# plugin.* call, no path lookup, no access request. It does not report, so
# the request after it can carry the activated Skill.
_NAIVE_ACTIVATE_PROGRAM = execute_python_turn(
    "Activating the provisioned Skill.",
    """try:
    activated = await skill.activate("vendor-onboarding")
    activation_error = None
except OperationFailed as failure:
    activated = None
    activation_error = str(failure)""",
)

# The second CodeRun reports the first one's outcome; the request that asked
# for it is the one the Skill assertions below read.
_REPORT_ACTIVATION_PROGRAM = execute_python_turn(
    "Reporting the activation outcome.",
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
                "execution": {
                    "max_code_runs_without_progress": 1,
                    "max_system_recovery_restarts": 1,
                }
            },
        )
    ask = execute_python_turn(
        "Activate the admitted Skill and retain a pending confirmation.",
        'await skill.activate("vendor-onboarding")\n'
        "confirmation = me.dashboard.request_confirmation(\n"
        '    question="Proceed?", body="Use the admitted package.")\n' + PARK_PROGRAM,
    )
    finish = execute_python_turn(
        "Read the original confirmation after system recovery.",
        "answer = await confirmation\n"
        'report = {"confirmed": answer["confirmed"]}\n' + written_report_return(),
    )
    death = execute_python_turn(
        "Lose the sandbox while the original confirmation remains pending.",
        "import os\nimport signal\nos.kill(os.getpid(), signal.SIGKILL)",
    )
    park = execute_python_turn(
        "Keep the recovered confirmation pending for the operator.", PARK_PROGRAM
    )
    # The first death follows the wake message, so it is progress; the second
    # repeats it without new input and, at a limit of one, ends the attempt,
    # which closes the code tool and asks once more for a plain answer.
    stopped = "The sandbox stopped twice."
    turns = (
        (ask, death, death, stopped, park, finish) if sandbox_death else (ask, finish)
    )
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
                        instructions="Retain the admitted Skill across Host recovery",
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
                    predicate=lambda snapshot: parked(snapshot)
                    and len(snapshot.code_runs.settled) == 1,
                    what="the first inference to park with its confirmation pending",
                )
                (asked,) = initial.code_runs.settled
                assert asked.outcome is CodeRunOutcome.SUCCEEDED, asked
                admitted = initial.code_runs.admissions[0]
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
                # The request that asked and the one its settlement answered.
                assert inference.request_count == 2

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
                        predicate=lambda snapshot: len(snapshot.code_runs.settled) >= 3
                        and parked(snapshot),
                        what="the inference ending after repeated sandbox loss",
                    )
                    failed_execution = inference_read_facts(ended)[-1]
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
                        predicate=lambda snapshot: parked(snapshot)
                        and len(inference_read_facts(snapshot))
                        > len(inference_read_facts(ended))
                        and inference_read_facts(snapshot)[-1].phase
                        is RunPhase.SUCCEEDED,
                        what="a fresh inference retaining the unanswered confirmation",
                    )
                    assert failed_execution in inference_read_facts(recovered)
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
                # An answer to code that has ended wakes nobody; the person
                # says it was answered, and that inference reads it.
                answered = await client.channels.send_message(
                    ContextId(started.context_id),
                    ChannelId(started.channel_id),
                    MessageRequest(message="The confirmation is answered."),
                    idempotency_key=IdempotencyKey("skill-recovery:answered"),
                )
                assert isinstance(answered, Success), answered
                code_runs = len(recovered.code_runs.settled) + 1 if sandbox_death else 2
                completed = await wait_for_context_state(
                    state,
                    context_id=started.context_id,
                    predicate=lambda snapshot: parked(snapshot)
                    and len(snapshot.code_runs.settled) == code_runs,
                    what="the inference that read the answer to end",
                )
                assert (
                    inference_read_facts(completed)[-1].phase is RunPhase.SUCCEEDED
                ), inference_read_facts(completed)[-1]
                steps = await read_test_context_steps(
                    store_root, ContextId(started.context_id)
                )
                assert len(steps) == code_runs
                replacement = await read_test_context_step_context(
                    store_root,
                    ContextId(started.context_id),
                    steps[-1].step_id,
                )
                # The CodeRun that read the answer was decided with exactly the
                # instructions admitted before the source changed.
                assert any(
                    "# skill: vendor-onboarding\n" + admitted_source in message.content
                    for message in replacement.full_context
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
                snapshot = state.services.runtime.resident_state(
                    RuntimeContextId(started.context_id)
                )
                first = snapshot.code_runs.inference_admission(
                    admitted.origin.operation_id
                )
                assert first is not None
                assert first.origin == admitted.origin
                assert first.configuration_ref == admitted.configuration_ref
                assert first.execution_skills == admitted.execution_skills
                # The inference that read the answer carries the Skill the first
                # one activated.
                answering = snapshot.code_runs.admissions[-1]
                assert [pin.name for pin in answering.effective_skills] == [
                    "vendor-onboarding"
                ], answering.effective_skills


@pytest.mark.anyio
async def test_run_declared_plugin_reaches_active_skill_with_one_naive_call(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Package admission and actual owned binding reach the next request.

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
    ) as inference:
        async with open_test_http_client(store_root) as client:
            spec = ContextCreateSpec(
                model_id=SCRIPTED_MODEL_ID,
                mcp_servers=[],
                sandbox=SandboxMode.FULL_ACCESS,
                plugins=[skill_source],
            )
            started_result_created = await client.contexts.create(
                ContextCreateRequest(
                    instructions="onboard a vendor using the provisioned Skill",
                    spec=spec,
                ),
                idempotency_key=IdempotencyKey("run:provisioned-skill-closure"),
            )
            assert isinstance(started_result_created, Success), started_result_created
            started_result = await wait_for_context_completion(
                client, SDKContextIdentity(started_result_created.unwrap().context_id)
            )

            assert isinstance(started_result, Success), started_result
            run = started_result.unwrap()

            assert run.status is RunOutcomeStatus.RETURNED, run.error
            context_id = ContextId(run.context_id)
            report = await read_written_json_object(
                store_root, context_id, context="provisioned skill closure output"
            )

            activation_error = report.get("activation_error")
            assert activation_error is None, (
                "skill.activate('vendor-onboarding') must succeed in the first CodeRun "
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

            # The activation's CodeRun result carries the Skill's complete body
            # once: it is readable on the next request, not at the next
            # inference. The front is not rewritten for it: the next request
            # keeps every message the first one sent.
            opening, after_activation = inference.received_payloads[:2]
            sent = opening["messages"]
            assert after_activation["messages"][: len(sent)] == sent
            added = json.dumps(after_activation["messages"][len(sent) :])
            assert "# skill: vendor-onboarding" in added, added
            assert (
                json.dumps(after_activation["messages"]).count(
                    json.dumps(_SKILL_BODY_SENTENCE)[1:-1]
                )
                == 1
            ), added

            second_result_created = await client.contexts.create(
                ContextCreateRequest(
                    instructions="onboard a vendor again with the admitted Skill",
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
            assert second.status is RunOutcomeStatus.RETURNED, ("reuse", second.error)

    assert second.context_id != run.context_id
    assert second.step_count == run.step_count, "reuse runs the same CodeRuns"


pytestmark = pytest.mark.contract_family("runtime.plugins")
