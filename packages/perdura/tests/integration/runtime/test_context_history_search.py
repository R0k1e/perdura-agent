"""A native Agent searches the exact records its Context kept across upgrade."""

from pathlib import Path
from time import time

import pytest
from helpers.conversation_runs import (
    personal_context_id,
    post_directed_message,
)
from helpers.conversation_state import conversation_of
from helpers.host_context_observation import wait_for_context_state
from helpers.host_state import host_server_state
from helpers.http_sdk_lane_app import open_lane_host
from helpers.queued_inference import (
    code_tool_turn,
    scripted_inference,
)
from helpers.runtime_context import runtime_context
from perdura.abi.execution.context import ExecutionSettings
from perdura.abi.execution.run_phase import RunPhase
from perdura.abi.notice.message import (
    Message,
    MessageAuthority,
    MessageMeta,
    MessageSourceKind,
    RuntimeMessageSource,
)
from perdura.abi.notice.message_definition import MessageScope
from perdura.abi.notice.message_name import MessageName
from perdura.infra.persistence.context.layout import (
    context_store_path,
    context_store_root,
)
from perdura.infra.persistence.message_log.sqlite import SQLiteMessageLog
from perdura.infra.runtime.python_value_repository import (
    FilesystemPythonValueRepository,
)
from perdura.kernel.communication.models import ContextEndpointDescriptor
from perdura.kernel.context.admission import admit_run, resolve_run_configuration
from perdura.kernel.context.code_run_state import CodeRunOutcome
from perdura.kernel.context.current_state import plan_context_state_commit
from perdura.kernel.context.inference_reading import inference_read_facts
from perdura.kernel.context.messages import RunAdmitted
from perdura.kernel.context.resolution import ContextLineage
from perdura.kernel.context.state import ContextState
from perdura.kernel.execution.models import (
    StepExecutionRecord,
    StepOutput,
    StepTerminal,
    StepTerminalKind,
)
from perdura.kernel.execution.python_value import (
    PythonValueProducer,
    PythonValueProducerId,
    PythonValueProducerKind,
    PythonValueSlot,
)
from perdura.kernel.messaging.actor_current_state import ActorStateOwnerId
from perdura.kernel.messaging.command import CommandFingerprint
from perdura.kernel.messaging.definition_installation import (
    EffectiveMessageDefinitionRegistry,
)
from perdura.kernel.messaging.definition_publication_names import RUN_ADMITTED
from perdura.kernel.run.commands import RunReturn
from perdura.kernel.run.messages import (
    RUN_STARTED,
    STEP_EXIT_RECORDED,
    STEP_STARTED,
    RunStarted,
    StepExitRecorded,
    StepStarted,
)
from perdura.kernel.run.models import RunInvocation
from perdura.kernel.run.projections import StepProjection
from perdura.primitive.identities import (
    CommandId,
    CommandName,
    ContextId,
    LogPosition,
    MessageId,
    OccurredAt,
    OperationId,
    RunId,
    RuntimeComponentId,
    StepId,
    StepSeq,
)
from pydantic import BaseModel

pytestmark = pytest.mark.contract_family("runtime.execution")


async def _seed_legacy_step(
    root: Path,
    initial: ContextState,
    definitions: EffectiveMessageDefinitionRegistry,
) -> None:
    """Write one retained Step from the old format without executing it."""
    context_id = initial.record.context_id
    assert not initial.runs
    assert initial.record.responsible_endpoint_id is not None
    responsible = initial.communication.endpoint(
        initial.record.responsible_endpoint_id
    ).endpoint.descriptor
    assert isinstance(responsible, ContextEndpointDescriptor)
    run_id = RunId("archived-search-run")
    step_id = StepId("archived-search-step")
    lineage = ContextLineage(nodes=(initial.record,))
    now = time()
    source = RuntimeMessageSource(
        kind=MessageSourceKind.RUNTIME,
        content_authority=MessageAuthority.RUNTIME,
        component_id=RuntimeComponentId("archived-search-fixture"),
    )

    def fact(name: MessageName, payload: BaseModel, key: str, offset: float) -> Message:
        return Message(
            meta=MessageMeta(
                id=MessageId(key), name=name, source=source, at=OccurredAt(now + offset)
            ),
            data=payload,
        )

    admitted = admit_run(
        initial,
        RunInvocation(
            context_id=context_id,
            run_id=run_id,
            operation_id=OperationId("archived-search-admission"),
        ),
        lineage,
        configuration=resolve_run_configuration(
            initial, lineage, defaults=ExecutionSettings(default_model_id="fake-model")
        ),
        responsible=responsible,
        system_recovery_ceiling=3,
    )
    run = admitted.run(run_id).model_copy(
        update={
            "admitted_message_id": MessageId("archived-search-admitted"),
            "admitted_at": OccurredAt(now),
        }
    )
    started = StepProjection(
        context_id=context_id,
        run_id=run_id,
        step_id=step_id,
        seq=StepSeq(0),
        attempt=1,
        started_message_id=MessageId("archived-search-step-started"),
        started_at=OccurredAt(now + 0.002),
        inbox_message_ids=(),
    )
    returned = FilesystemPythonValueRepository(
        context_store_root(root, context_id)
    ).write(
        None,
        producer=PythonValueProducer(
            kind=PythonValueProducerKind.CONTEXT,
            producer_id=PythonValueProducerId(str(context_id)),
        ),
        slot=PythonValueSlot.CONTEXT_RETURN_VALUE,
        created_at=OccurredAt(now + 0.003),
    )
    output = StepOutput(value=returned)
    execution = StepExecutionRecord(
        canonical_code=(
            "shared_history_marker = 'legacy'\n"
            "await me.mailbox[me.step][0].reply('Kept the first record')\n"
            "return"
        ),
        runtime_context=runtime_context(
            context_id=context_id, run_id=run_id, step_id=step_id
        ),
        execution_result=output,
        execution_ms=0,
        text_output="",
    )
    terminal = StepTerminal(kind=StepTerminalKind.COMPLETED, output=output, error=None)
    step = started.model_copy(
        update={
            "terminal": terminal,
            "execution": execution,
            "terminal_message_id": MessageId("archived-search-step-exit"),
            "terminal_at": OccurredAt(now + 0.003),
        }
    )
    facts = (
        fact(RUN_ADMITTED, RunAdmitted(run=run), "archived-search-admitted", 0),
        fact(RUN_STARTED, RunStarted(run_id=run_id), "archived-search-started", 0.001),
        fact(
            STEP_STARTED,
            StepStarted(step=started),
            "archived-search-step-started",
            0.002,
        ),
        fact(
            STEP_EXIT_RECORDED,
            StepExitRecorded(
                context_id=context_id,
                run_id=run_id,
                step_id=step_id,
                attempt=1,
                terminal=terminal,
                execution=execution,
                transition=RunReturn(value=returned),
                phase=RunPhase.SUCCEEDED,
            ),
            "archived-search-step-exit",
            0.003,
        ),
    )
    finished = run.model_copy(
        update={
            "phase": RunPhase.SUCCEEDED,
            "attempt": 1,
            "step_ids": (step_id,),
            "started_at": OccurredAt(now + 0.001),
            "settled_at": OccurredAt(now + 0.003),
            "transition_message_id": MessageId("archived-search-step-exit"),
            "transitioned_at": OccurredAt(now + 0.003),
        }
    )
    resulting = admitted.with_execution(finished).model_copy(
        update={"steps": (step,), "conversation": conversation_of((step,))}
    )
    owner = ActorStateOwnerId(str(context_id))
    log = await SQLiteMessageLog.open(
        context_store_path(root, context_id),
        definitions=definitions,
        scope=MessageScope.CONTEXT,
        owner_id=owner,
        existing_only=True,
    )
    try:
        await log.commit_batch(
            command_id=CommandId("archived-search-fixture"),
            command_name=CommandName("search_fixture.archived"),
            command_fingerprint=CommandFingerprint("b" * 64),
            messages=facts,
            next_state=resulting,
            state_plan=plan_context_state_commit(
                initial,
                resulting,
                resulting_position=LogPosition(initial.log_position + len(facts)),
                owner_id=owner,
            ),
        )
    finally:
        await log.close()


@pytest.mark.anyio
async def test_native_search_reads_retained_steps_code_runs_and_messages(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("PERDURA_EXPERIMENTAL_ASYNC_RUNTIME", "1")
    async with scripted_inference(
        tmp_path,
        monkeypatch,
        (
            code_tool_turn(
                "Keep the second record.",
                "shared_history_marker = 'native-code-marker'\n"
                "print('native-observation-marker')\n"
                "shared_history_marker",
            ),
            code_tool_turn(
                "Read the exact records by query and source identity.",
                "agent = me.get(me.context_id)\n"
                "hits = await agent.search('SHARED_HISTORY_MARKER', plane='code')\n"
                "assert len(hits) == 2, hits\n"
                "assert hits[0]['step'] == 0, hits\n"
                "assert 'native-code-marker' in hits[1]['code'], hits\n"
                "assert (await agent.search('shared_history_marker', plane='code', limit=1)) == hits[:1]\n"
                "observations = await agent.search('native-observation-marker', plane='observation')\n"
                "assert len(observations) == 1, observations\n"
                "assert observations[0]['code_run_id'] == hits[1]['code_run_id']\n"
                "assert 'native-observation-marker' in str(observations[0]['observation'])\n"
                "mail = await agent.search('native-message-marker', plane='mailbox', limit=1)\n"
                "assert len(mail) == 1, mail\n"
                "refs = await me.history(refs=[mail[0]['message_id'], hits[1]['code_run_id'], hits[0]['code_run_id']])\n"
                "assert refs['items'][0]['message']['content']['text'] == 'native-message-marker'\n"
                "assert refs['items'][1]['code'] == hits[1]['code']\n"
                "assert refs['items'][2]['code_run_id'] == hits[0]['code_run_id']\n"
                "page = await me.history(limit=1)\n"
                "assert page['items'][0]['code_run_id'] == hits[1]['code_run_id']\n"
                "older = await me.history(limit=1, before=page['next_before'])\n"
                "assert older['items'][0]['code_run_id'] == hits[0]['code_run_id']\n"
                "mail[0]['message_id']",
            ),
            "The records are readable.",
        ),
    ) as inference:
        async with open_lane_host(tmp_path) as host:
            context = await personal_context_id(host)
            runtime = host_server_state(host.app).services.runtime
            initial = await runtime.context_snapshot(ContextId(context))
            definitions = runtime.contexts.artifacts_for(
                ContextId(context)
            ).message_definitions
        await _seed_legacy_step(tmp_path, initial, definitions)

        async with open_lane_host(tmp_path) as host:
            message_id = await post_directed_message(
                host, context, "native-message-marker"
            )
            state = await wait_for_context_state(
                host_server_state(host.app),
                context_id=context,
                predicate=lambda snapshot: len(snapshot.code_runs.settled) == 2
                and inference_read_facts(snapshot)[-1].phase is RunPhase.SUCCEEDED,
                what="native history search and its source read",
            )
            recorded, searched = state.code_runs.settled
            assert recorded.outcome is CodeRunOutcome.SUCCEEDED, recorded.traceback
            assert searched.outcome is CodeRunOutcome.SUCCEEDED, searched.traceback
            assert searched.value_excerpt == repr(message_id)
            assert len(state.steps) == 1
            assert len(state.code_runs.settled) == 2
            assert inference.request_count == 3
            assert inference.exhausted_requests == 0
