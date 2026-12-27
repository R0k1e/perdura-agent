"""A Context records what it asked a model, and that it should tidy its notes."""

import pytest
from helpers.context_store import CONTEXT, SOURCE, open_context_store
from perdura.abi.execution.sandbox_policy import RequestFlags
from perdura.abi.plugin.endpoint import context_endpoint_id
from perdura.kernel.context.code_run_state import (
    ContextInferenceOrigin,
    InferenceAdmission,
    InferenceLifecycle,
)
from perdura.kernel.context.commands import ContextCommandRefused
from perdura.kernel.context.configuration_reference import RunConfigurationRef
from perdura.kernel.context.context_editing import (
    REQUEST_MAINTENANCE,
    RequestMaintenance,
)
from perdura.kernel.context.context_sections import (
    MAINTENANCE_REQUEST_LIMIT,
    ContextSectionsHead,
    MaintenanceRequest,
    PromptPrefix,
    PromptSending,
)
from perdura.kernel.context.inference_commands import INFERENCE_COMMANDS
from perdura.kernel.context.inference_prompt_record import (
    RECORD_INFERENCE_PROMPT,
    InferencePromptPurpose,
    InferencePromptRecorded,
    RecordInferencePrompt,
    prompt_revision,
)
from perdura.kernel.context.section_rows import sections_head
from perdura.primitive.identities import MessageId, OccurredAt, OperationId

ACTIVE = InferenceAdmission(
    context_id=CONTEXT,
    origin=ContextInferenceOrigin(
        operation_id=OperationId("first"), input_message_id=MessageId("first-input")
    ),
    admission_message_id=MessageId("first-admitted"),
    admitted_at=OccurredAt(1.0),
    request_message_id=MessageId("first-input"),
    configuration_ref=RunConfigurationRef(sha256="0" * 64, size=1),
    request_flags=RequestFlags(),
    permission_goal_epoch=0,
    goal_revision=0,
    model_id="model-a",
    responsible_endpoint_id=context_endpoint_id(CONTEXT),
    lifecycle=InferenceLifecycle(),
)


def _prompt(
    *,
    inference: str = "first",
    model: str = "model-a",
    purpose: InferencePromptPurpose = InferencePromptPurpose.REPLY,
) -> RecordInferencePrompt:
    messages = [{"role": "user", "content": "Hello"}]
    return RecordInferencePrompt(
        message_id=MessageId("prompt-1"),
        occurred_at=OccurredAt(2.0),
        source=SOURCE,
        request=InferencePromptRecorded(
            context_id=CONTEXT,
            purpose=purpose,
            inference_id=OperationId(inference),
            model_id=model,
            requested_at=OccurredAt(2.0),
            revision=prompt_revision(messages, []),
            messages=messages,
            tools=[],
        ),
    )


def _request(number: int, *, message_id: str | None = None) -> RequestMaintenance:
    return RequestMaintenance(
        request=MaintenanceRequest(
            request_id=MessageId(f"tidy-{number}"),
            reason="The notes are out of date",
            at=OccurredAt(2.0),
        ),
        message_id=MessageId(message_id or f"tidy-{number}"),
        occurred_at=OccurredAt(2.0),
        source=SOURCE,
    )


async def test_a_prompt_of_the_running_inference_is_recorded(tmp_path) -> None:
    store = await open_context_store(tmp_path / "domain.db", ACTIVE)

    committed = await store.run(
        INFERENCE_COMMANDS, RECORD_INFERENCE_PROMPT, _prompt(), command_id="prompt"
    )

    assert committed.transaction is not None
    assert [str(fact.meta.name) for fact in committed.transaction.facts] == [
        "inference.prompt_recorded"
    ]
    await store.log.close()


@pytest.mark.parametrize(
    "prompt",
    [
        _prompt(inference="unknown"),
        _prompt(model="model-b"),
        _prompt(purpose=InferencePromptPurpose.MAINTENANCE),
    ],
    ids=["another inference", "another model", "another purpose"],
)
async def test_a_prompt_the_admission_does_not_cover_is_refused(
    tmp_path, prompt
) -> None:
    store = await open_context_store(tmp_path / "domain.db", ACTIVE)

    with pytest.raises(ContextCommandRefused):
        await store.run(
            INFERENCE_COMMANDS, RECORD_INFERENCE_PROMPT, prompt, command_id="prompt"
        )
    await store.log.close()


async def test_maintenance_is_asked_for_once_per_request_within_a_bound(
    tmp_path,
) -> None:
    store = await open_context_store(tmp_path / "domain.db")
    for number in range(MAINTENANCE_REQUEST_LIMIT + 2):
        await store.run(
            INFERENCE_COMMANDS,
            REQUEST_MAINTENANCE,
            _request(number),
            command_id=f"ask-{number}",
        )

    requests = (await store.read(sections_head)).requests

    assert [request.request_id for request in requests] == [
        f"tidy-{number}" for number in range(2, MAINTENANCE_REQUEST_LIMIT + 2)
    ]
    with pytest.raises(ContextCommandRefused):
        await store.run(
            INFERENCE_COMMANDS,
            REQUEST_MAINTENANCE,
            _request(99, message_id="another"),
            command_id="misnamed",
        )
    await store.log.close()


async def test_first_request_seals_the_retained_tail_even_without_an_arrival(
    tmp_path,
) -> None:
    head = ContextSectionsHead(version=12, published_version=12, refresh=True)
    store = await open_context_store(tmp_path / "domain.db", ACTIVE, head)
    sending = PromptSending(
        prefix=PromptPrefix(
            program="v1",
            system="System",
            agent="Agent",
            standing="",
            history="",
            told=(),
        ),
        whole_chars=1000,
        through=12,
        block=((0, 120),),
        window=10,
        half_budget=10000,
        changes=(),
    )
    await store.run(
        INFERENCE_COMMANDS,
        RECORD_INFERENCE_PROMPT,
        _prompt().model_copy(update={"sending": sending}),
        command_id="prompt",
    )
    assert (await store.read(sections_head)).blocks == (((0, 120),),)
    await store.log.close()
