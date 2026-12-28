"""Code is submitted once and settled once, with everything it did or nothing."""

import pytest
from helpers.context_store import CONTEXT, SOURCE, ContextStore, open_context_store
from helpers.conversation_rows import code_call
from helpers.inbox_entries import instructions_input
from helpers.python_values import encoded_python_value
from perdura.abi.execution.developer_diagnostic import DeveloperDiagnostic
from perdura.abi.execution.file_read_capture import CapturedSourceReads
from perdura.abi.execution.run_inbox_delivery import InputClaim, InputClaimKind
from perdura.abi.execution.sandbox_policy import RequestFlags
from perdura.abi.execution.source_version import (
    SourceRead,
    SourceVersion,
    SourceVersionKind,
)
from perdura.abi.execution.syscall import (
    CodeRunOperationOrigin,
    OperationAuthorization,
    OperationAuthorizationState,
    OperationOutcome,
    OperationOutcomeCertainty,
    OperationPhase,
    SyscallError,
    SyscallErrorCategory,
    SyscallErrorCode,
    SyscallName,
    SyscallRequest,
    SyscallResult,
)
from perdura.abi.notice.data_plane_observation import (
    AgentDataPlaneNamespaceObservation,
    AgentDataPlaneVariable,
)
from perdura.abi.notice.message import MessageAuthority
from perdura.abi.plugin.endpoint import context_endpoint_id
from perdura.abi.plugin.provider import ModelCompletion
from perdura.abi.plugin.provider_usage import UsageMetrics
from perdura.kernel.context import code_run_commands
from perdura.kernel.context.code_run_commands import CODE_RUN_COMMANDS
from perdura.kernel.context.code_run_definitions import (
    CODE_RUN_NAMESPACE_OBSERVED,
    REMIND_CODE_RUN,
    SETTLE_CODE_RUN,
    RemindCodeRun,
    SettleCodeRun,
    SubmitCodeRun,
)
from perdura.kernel.context.code_run_state import (
    CODE_RUN_GOAL_CHANGED,
    SUBMIT_CODE_RUN,
    CodeGoalRevision,
    CodeRunClaim,
    CodeRunId,
    CodeRunOutcome,
    CodeRunSettlement,
    CodeRunStillRunning,
    CodeRunSubmission,
    ContextInferenceOrigin,
    InferenceAdmission,
    InferenceLifecycle,
    NamespaceChange,
)
from perdura.kernel.context.commands import ContextCommandRefused
from perdura.kernel.context.configuration_reference import RunConfigurationRef
from perdura.kernel.context.context_sections import (
    ContextEdit,
    ContextEditEntry,
    ContextEntry,
    ContextSegmentEdit,
)
from perdura.kernel.context.control_commands import CONTROL_COMMANDS
from perdura.kernel.context.inference_commands import INFERENCE_COMMANDS
from perdura.kernel.context.metadata_commands import (
    CHANGE_CONTEXT_METADATA,
    ChangeContextMetadata,
)
from perdura.kernel.context.namespace_rows import NAMESPACE_INTERVAL, namespace_window
from perdura.kernel.context.open_code import open_code_runs
from perdura.kernel.context.rows import (
    CODE_RUN,
    CODE_RUN_CLAIM,
    CODE_RUN_RECORD,
    CODE_RUN_SETTLEMENT,
    INPUT,
    NAMESPACE,
    NAMESPACE_VIEW,
    TURN,
    latest,
)
from perdura.kernel.context.section_rows import read_sections, sections_head
from perdura.kernel.context.source_rows import latest_read_of
from perdura.kernel.context.submitted_code import code_of
from perdura.kernel.execution.namespace_generation import (
    NamespaceGenerationCommit,
    NamespaceGenerationRef,
    NamespaceLineageEntry,
)
from perdura.kernel.execution.namespace_observation import StepNamespaceChangeCounts
from perdura.kernel.execution.namespace_state import CodeRuntimePreparation
from perdura.kernel.messaging.row_commands import row_command
from perdura.kernel.operation.records import NativeOperationRecord
from perdura.primitive.identities import LogPosition, MessageId, OccurredAt, OperationId

_ORIGIN = ContextInferenceOrigin(
    operation_id=OperationId("inference"), input_message_id=MessageId("asked")
)
_ANSWER = ModelCompletion(
    content="",
    usage=UsageMetrics(input_tokens=3, output_tokens=1, total_tokens=4),
    finish_reason="tool_calls",
).model_dump(mode="json")


def _inference() -> InferenceAdmission:
    return InferenceAdmission(
        context_id=CONTEXT,
        origin=_ORIGIN,
        admission_message_id=MessageId("admitted"),
        admitted_at=OccurredAt(1.0),
        request_message_id=MessageId("asked"),
        configuration_ref=RunConfigurationRef(sha256="0" * 64, size=1),
        request_flags=RequestFlags(),
        permission_goal_epoch=0,
        goal_revision=0,
        responsible_endpoint_id=context_endpoint_id(CONTEXT),
        lifecycle=InferenceLifecycle(),
    )


def _submission(name: str, *, code: str = "x = 1", turn: int = 0) -> CodeRunSubmission:
    return CodeRunSubmission(
        code_run_id=CodeRunId(name),
        context_id=CONTEXT,
        canonical_code=code,
        inputs=CodeRuntimePreparation(args=encoded_python_value({})),
        inference_origin=_ORIGIN,
        inference_turn=turn,
        write_names=("x",),
    )


def _submits(submission: CodeRunSubmission) -> SubmitCodeRun:
    return SubmitCodeRun(
        submission=submission,
        provider_completion=_ANSWER,
        requested_at=OccurredAt(1.5),
        message_id=MessageId(f"{submission.code_run_id}-submitted"),
        occurred_at=OccurredAt(2.0),
        source=SOURCE,
    )


def _claim(name: str) -> CodeRunClaim:
    return CodeRunClaim(
        code_run_id=CodeRunId(name),
        context_id=CONTEXT,
        claim_id=MessageId(f"{name}-claim"),
    )


def _settles(
    name: str,
    *,
    awaited: bool = True,
    commits: bool = False,
    outcome: CodeRunOutcome = CodeRunOutcome.SUCCEEDED,
    **reported: object,
) -> SettleCodeRun:
    message_id = MessageId(f"{name}-settled")
    return SettleCodeRun(
        settlement=CodeRunSettlement(
            claim=_claim(name),
            outcome=outcome,
            namespace_commit=NamespaceGenerationCommit(
                generation=NamespaceGenerationRef(
                    step_terminal_message_id=message_id, manifest_sha256="a" * 64
                ),
                predecessor=None,
            )
            if commits
            else None,
            **reported,
        ),
        awaited=awaited,
        message_id=message_id,
        occurred_at=OccurredAt(3.0),
        source=SOURCE,
    )


async def _submit(store: ContextStore, submission: CodeRunSubmission) -> None:
    await store.run(
        CODE_RUN_COMMANDS,
        SUBMIT_CODE_RUN,
        _submits(submission),
        command_id=f"{submission.code_run_id}-submit",
    )


async def _settle(store: ContextStore, data: SettleCodeRun):
    return await store.run(
        CODE_RUN_COMMANDS,
        SETTLE_CODE_RUN,
        data,
        command_id=f"{data.settlement.claim.code_run_id}-settle",
    )


async def _running(tmp_path, *rows) -> ContextStore:
    """A Context whose Inference submitted one CodeRun that now runs."""

    store = await open_context_store(tmp_path / "domain.db", _inference(), *rows)
    await _submit(store, _submission("one"))
    await store.step(lambda tx: tx.put(_claim("one")))
    return store


async def _settled(store: ContextStore, name: str = "one") -> CodeRunSettlement:
    held = await store.read(lambda rows: rows.get(CODE_RUN_SETTLEMENT, name))
    assert held is not None
    return held


async def test_an_awaited_result_reaches_its_inference_and_no_other(tmp_path) -> None:
    store = await _running(tmp_path)

    first = await _settle(store, _settles("one", value_excerpt="1"))
    again = await _settle(store, _settles("one", value_excerpt="1"))

    assert again.receipt == first.receipt and again.transaction is None
    settled = await _settled(store)
    assert settled.claimed_inline and not settled.wakes
    assert await store.read(lambda rows: rows.get(INPUT, "one-settled")) is None
    assert await store.read(open_code_runs) == ()
    assert await store.read(lambda rows: code_of(rows, CodeRunId("one"))) == "x = 1"
    assert await store.read(lambda rows: rows.all(CODE_RUN_CLAIM)) == ()
    record = await store.read(lambda rows: rows.get(CODE_RUN_RECORD, "one"))
    assert record is not None and record.settled_at == 3.0
    (turn,) = await store.read(lambda rows: rows.where(TURN, "inference", "inference"))
    assert turn.code_run_id == "one"
    tail = (await store.read(read_sections)).tail
    assert [entry.text for entry in tail] == ["one\nx = 1", "one succeeded\nvalue: 1"]

    with pytest.raises(ContextCommandRefused, match="running claim"):
        await store.run(
            CODE_RUN_COMMANDS, SETTLE_CODE_RUN, _settles("one"), command_id="other"
        )
    await store.log.close()


async def test_a_code_run_is_submitted_once_and_names_what_it_shares(tmp_path) -> None:
    store = await _running(tmp_path)

    with pytest.raises(ContextCommandRefused, match="already exists"):
        await store.run(
            CODE_RUN_COMMANDS,
            SUBMIT_CODE_RUN,
            _submits(_submission("one", turn=1)),
            command_id="again",
        )
    await _submit(store, _submission("two", turn=1))

    beside = await store.read(lambda rows: rows.get(CODE_RUN, "two"))
    assert beside is not None
    assert [item.code_run_id for item in beside.name_collisions] == ["one"]
    await store.log.close()


async def test_a_result_nobody_waits_for_becomes_an_input_with_its_answers(
    tmp_path,
) -> None:
    lost = NativeOperationRecord(
        operation_id=OperationId("wait"),
        context_id=CONTEXT,
        run_id=None,
        origin=CodeRunOperationOrigin(claim_message_id=MessageId("one-claim")),
        request=SyscallRequest(
            name=SyscallName("message.await_reply"),
            result_authority=MessageAuthority.RUNTIME,
            arguments={"message_id": "question"},
        ),
        request_message_id=MessageId("wait:requested"),
        requested_at=OccurredAt(1.0),
        deadline_at=None,
        host_handle_source_operation_id=None,
        phase=OperationPhase.SETTLED,
        outcome=OperationOutcome.CANCELLED,
        terminal_message_id=MessageId("wait:ended"),
        terminal_at=OccurredAt(2.0),
        error=SyscallError(
            category=SyscallErrorCategory.VALIDATION,
            code=SyscallErrorCode("cancelled"),
            developer=DeveloperDiagnostic(summary="cancelled"),
            agent_sentence="cancelled",
            details={},
        ),
    )
    answer = instructions_input(
        MessageId("answer"),
        context_id=CONTEXT,
        claimed_by=InputClaim(kind=InputClaimKind.CODE, consumer_id="wait"),
    )
    store = await _running(tmp_path, lost, answer)

    await _settle(store, _settles("one", awaited=False))

    settled = await _settled(store)
    assert settled.wakes and settled.unread_answers == ("answer",)
    waiting = await store.read(lambda rows: rows.where(INPUT, "unclaimed", "1"))
    assert {str(entry.message_id) for entry in waiting} == {"answer", "one-settled"}
    await store.log.close()


async def test_a_namespace_commits_only_on_the_head_the_code_started_from(
    tmp_path,
) -> None:
    store = await _running(tmp_path)
    await _submit(store, _submission("two", turn=1))
    await store.step(lambda tx: tx.put(_claim("two")))

    await _settle(store, _settles("one", commits=True))
    await _settle(store, _settles("two", commits=True))

    head = await store.read(lambda rows: rows.get(NAMESPACE, "singleton"))
    assert head is not None and head.code_run_claim_id == "one-claim"
    assert (await _settled(store, "one")).outcome is CodeRunOutcome.SUCCEEDED
    overtaken = await _settled(store, "two")
    assert overtaken.outcome is CodeRunOutcome.CANCELLED
    assert overtaken.namespace_commit is None
    await store.log.close()


async def test_code_of_replaced_instructions_ends_cancelled(tmp_path) -> None:
    store = await _running(tmp_path)
    await store.step(lambda tx: tx.put(CodeGoalRevision(value=1)))

    await _settle(store, _settles("one", commits=True))

    settled = await _settled(store)
    assert settled.outcome is CodeRunOutcome.CANCELLED
    assert settled.detail == CODE_RUN_GOAL_CHANGED
    assert not settled.wakes and not settled.claimed_inline
    assert await store.read(lambda rows: rows.get(NAMESPACE, "singleton")) is None
    await store.log.close()


async def _remind(store: ContextStore, name: str, number: int) -> None:
    await store.run(
        INFERENCE_COMMANDS,
        REMIND_CODE_RUN,
        RemindCodeRun(
            reminder=CodeRunStillRunning(
                code_run_id=CodeRunId(name),
                context_id=CONTEXT,
                claim_id=MessageId(f"{name}-claim"),
                ordinal=number,
                elapsed_seconds=60.0 * number,
            ),
            message_id=MessageId(f"{name}-reminder-{number}"),
            occurred_at=OccurredAt(2.5),
            source=SOURCE,
        ),
        command_id=f"{name}-reminder-{number}",
    )


async def _waiting(store: ContextStore) -> list[str]:
    held = await store.read(lambda rows: rows.where(INPUT, "unclaimed", "1"))
    return [str(entry.message_id) for entry in held]


async def _two_running(tmp_path) -> ContextStore:
    store = await open_context_store(tmp_path / "domain.db", _inference())
    for turn, name in enumerate(("one", "two")):
        submission = _submission(name, turn=turn)
        await _submit(
            store, submission.model_copy(update={"progress_reminder_seconds": 60.0})
        )
        await store.step(lambda tx, name=name: tx.put(_claim(name)))
    return store


async def test_a_reminder_ends_with_the_code_it_is_about(tmp_path) -> None:
    store = await _two_running(tmp_path)
    await _remind(store, "one", 1)
    await _remind(store, "two", 1)

    await _settle(store, _settles("one", awaited=False))

    assert await _waiting(store) == ["two-reminder-1", "one-settled"]
    await store.log.close()


async def test_new_instructions_end_what_earlier_code_reported(tmp_path) -> None:
    store = await _two_running(tmp_path)
    await _settle(store, _settles("one", awaited=False))
    await _remind(store, "two", 1)

    await store.run(
        CONTROL_COMMANDS,
        CHANGE_CONTEXT_METADATA,
        ChangeContextMetadata(
            context_id=CONTEXT,
            expected_revision=0,
            instructions="Keep the garden.",
            message_id=MessageId("instructed"),
            occurred_at=OccurredAt(4.0),
            source=SOURCE,
        ),
        command_id="instruct",
    )
    # The earlier code may run on for a moment. It tells nothing any more.
    await _remind(store, "two", 2)

    assert await _waiting(store) == ["instructed"]
    await store.log.close()


@pytest.mark.parametrize("finished", [True, False])
async def test_a_context_edit_applies_only_when_its_code_finished(
    tmp_path, finished: bool
) -> None:
    store = await _running(tmp_path)
    edit = ContextEdit(
        version=0,
        tail=ContextSegmentEdit(
            entries=(ContextEditEntry(kind="note", text="Remember this."),)
        ),
    )

    done = await _settle(
        store,
        _settles(
            "one",
            outcome=CodeRunOutcome.SUCCEEDED if finished else CodeRunOutcome.FAILED,
            context_edit=edit,
        ),
    )

    assert done.transaction is not None
    names = [str(fact.meta.name) for fact in done.transaction.facts]
    assert names == (
        ["context.edited", "code_run.settled"] if finished else ["code_run.settled"]
    )
    settled = await _settled(store)
    assert settled.context_edit is None
    pending = (await store.read(sections_head)).pending or ()
    added = [
        entry
        for entry in pending
        if isinstance(entry, ContextEntry) and entry.kind == "note"
    ]
    assert [entry.text for entry in added] == (["Remember this."] if finished else [])
    assert settled.context_notes
    if finished:
        assert any(added[0].id in note for note in settled.context_notes)
    await store.log.close()


async def test_the_files_code_read_are_its_reads_and_the_latest_ones(tmp_path) -> None:
    store = await _running(tmp_path)

    def read(version: str) -> SourceRead:
        return SourceRead(
            source="/work/a.txt",
            version=SourceVersion(kind=SourceVersionKind.DIGEST, value=version),
        )

    await _settle(
        store,
        _settles(
            "one",
            source_reads=CapturedSourceReads(
                operation_id=OperationId("reads"), reads=(read("old"), read("new"))
            ),
        ),
    )

    assert await store.read(
        lambda rows: latest_read_of(
            rows, "/work/a.txt", claim_id=MessageId("another-claim")
        )
    ) == (read("new"),)
    settled = await _settled(store)
    assert settled.source_reads is None and settled.operations == ()
    await store.log.close()


async def test_a_settlement_that_dies_midway_leaves_the_code_running(tmp_path) -> None:
    store = await _running(tmp_path)
    before = await store.everything()

    class Died(BaseException):
        pass

    def dies(tx, data) -> None:
        code_run_commands.settle_code_run(tx, data)
        raise Died

    data = _settles("one", awaited=False, commits=True)
    with pytest.raises(Died):
        await store.run(
            {SETTLE_CODE_RUN: row_command(SettleCodeRun, dies)},
            SETTLE_CODE_RUN,
            data,
            command_id="one-settle",
        )
    assert await store.everything() == before

    done = await _settle(store, data)
    assert done.transaction is not None
    assert await store.read(lambda rows: rows.get(INPUT, "one-settled")) is not None
    await store.log.close()


@pytest.mark.parametrize(
    "outcome",
    [CodeRunOutcome.FAILED, CodeRunOutcome.CANCELLED, CodeRunOutcome.INTERRUPTED],
)
async def test_code_that_did_not_finish_tells_what_it_had_done(
    tmp_path, outcome: CodeRunOutcome
) -> None:
    ended = {
        "phase": OperationPhase.SETTLED,
        "outcome": OperationOutcome.SUCCEEDED,
        "terminal_message_id": MessageId("created:ended"),
        "terminal_at": OccurredAt(2.5),
        "result": SyscallResult(value={"external_ref": "created-1"}),
    }
    created = code_call("created", "tool.create", {})
    sending = code_call("sending", "im.send", {})
    waiting = code_call("waiting", "web.fetch", {})
    running = code_call("running", "shell.spawn", {})
    queued = code_call("queued", "shell.spawn", {})
    leaving = code_call("leaving", "shell.spawn", {})
    origin = {"origin": CodeRunOperationOrigin(claim_message_id=MessageId("one-claim"))}
    store = await _running(
        tmp_path,
        NativeOperationRecord.model_validate({**dict(created), **origin, **ended}),
        NativeOperationRecord.model_validate(
            {**dict(sending), **origin, "phase": OperationPhase.EXECUTING}
        ),
        NativeOperationRecord.model_validate(
            {**dict(waiting), **origin, "phase": OperationPhase.REQUEST_COMMITTED}
        ),
        NativeOperationRecord.model_validate(
            {
                **dict(running),
                **origin,
                "phase": OperationPhase.EXECUTING,
                "returned_handle": True,
            }
        ),
        NativeOperationRecord.model_validate(
            {
                **dict(queued),
                **origin,
                "phase": OperationPhase.REQUEST_COMMITTED,
                "returned_handle": True,
            }
        ),
        # It asked when it was to leave its queue, after its Handle was given.
        NativeOperationRecord.model_validate(
            {
                **dict(leaving),
                **origin,
                "phase": OperationPhase.REQUEST_COMMITTED,
                "returned_handle": True,
                "authorization": OperationAuthorization(
                    state=OperationAuthorizationState.AWAITING,
                    request_message_ids=(MessageId("card"),),
                    goal_epoch=0,
                ),
            }
        ),
    )

    await _settle(
        store,
        _settles(
            "one",
            outcome=outcome,
            stdout_tail="created created-1\nbefore failure\n",
            traceback="RuntimeError: boom",
        ),
    )

    settled = await _settled(store)
    assert settled.outcome is outcome
    assert {
        str(call.operation_id): (call.outcome, call.certainty)
        for call in settled.operations
    } == {
        "call-created": (
            OperationOutcome.SUCCEEDED,
            OperationOutcomeCertainty.TERMINAL_RESULT,
        ),
        "call-sending": (None, OperationOutcomeCertainty.MAY_HAVE_RUN),
        "call-waiting": (None, OperationOutcomeCertainty.NOT_STARTED),
        "call-running": (None, OperationOutcomeCertainty.RUNNING),
        "call-queued": (None, OperationOutcomeCertainty.RUNNING),
        "call-leaving": (None, OperationOutcomeCertainty.NOT_STARTED),
    }
    assert [
        str(call.operation_id) for call in settled.operations if call.waits_for_approval
    ] == ["call-waiting", "call-leaving"]
    # The Inference goes on, and its model reads what the code printed and why
    # it stopped.
    assert settled.claimed_inline
    told = (await store.read(read_sections)).tail[-1].text
    assert "before failure" in told and "RuntimeError: boom" in told
    assert all(name in told for name in ("tool.create", "im.send", "web.fetch"))
    await store.log.close()


@pytest.mark.parametrize(
    ("category", "traceback", "detail"),
    [
        (SyscallErrorCategory.POLICY, None, "Permissions changed. Not permitted."),
        (SyscallErrorCategory.EXTERNAL, None, "Permissions changed"),
        (SyscallErrorCategory.POLICY, "It was refused.", "Permissions changed"),
    ],
    ids=["refused", "failed", "told-by-the-traceback"],
)
async def test_cancelled_code_tells_why_its_call_was_refused(
    tmp_path, category: SyscallErrorCategory, traceback: str | None, detail: str
) -> None:
    refused = {
        "origin": CodeRunOperationOrigin(claim_message_id=MessageId("one-claim")),
        "phase": OperationPhase.SETTLED,
        "outcome": OperationOutcome.FAILED,
        "terminal_message_id": MessageId("sending:ended"),
        "terminal_at": OccurredAt(2.5),
        "error": SyscallError(
            category=category,
            code=SyscallErrorCode("refused"),
            developer=DeveloperDiagnostic(summary="refused"),
            agent_sentence="Not permitted.",
            details={},
        ),
    }
    sending = code_call("sending", "im.send", {})
    store = await _running(
        tmp_path, NativeOperationRecord.model_validate({**dict(sending), **refused})
    )

    await _settle(
        store,
        _settles(
            "one",
            outcome=CodeRunOutcome.CANCELLED,
            detail="Permissions changed",
            traceback=traceback,
        ),
    )

    assert (await _settled(store)).detail == detail
    told = (await store.read(read_sections)).tail[-1].text
    assert ("Not permitted." in told) is detail.endswith("Not permitted.")
    await store.log.close()


async def test_repeated_code_without_effect_reaches_the_limit(tmp_path) -> None:
    store = await open_context_store(tmp_path / "domain.db", _inference())
    limited = []
    for number in range(7):
        name = f"run-{number}"
        await _submit(store, _submission(name, turn=number))
        await store.step(lambda tx, name=name: tx.put(_claim(name)))
        await _settle(store, _settles(name))
        limited.append((await _settled(store, name)).progress_limited)
    assert limited == [False] * 5 + [True] * 2
    await store.log.close()


@pytest.mark.parametrize(
    ("name", "code"),
    [
        ("deep-parens", "(" * 1200 + "f()" + ")" * 1200),
        ("deep-binop", "a" + "+a" * 3000),
        ("null-byte", "f()\x00"),
        ("oversized", "x = 1\n" * 30_000),
    ],
    ids=["deep-parens", "deep-binop", "null-byte", "oversized"],
)
async def test_submitting_pathological_code_commits_with_no_head_call(
    tmp_path, name: str, code: str
) -> None:
    store = await open_context_store(tmp_path / f"{name}.db", _inference())
    try:
        await _submit(store, _submission(name, code=code))
        record = await store.read(lambda rows: rows.get(CODE_RUN_RECORD, name))
        assert record is not None
        assert record.head_call is None
    finally:
        await store.log.close()


async def _leave_bound(
    store: ContextStore,
    name: str,
    turn: int,
    variables: dict[str, str],
    head: NamespaceLineageEntry | None,
) -> NamespaceLineageEntry:
    """Settle one more CodeRun that leaves these names bound to these values."""

    await _submit(store, _submission(name, turn=turn))
    claim = _claim(name)
    await store.step(lambda tx: tx.put(claim))
    generation = NamespaceGenerationRef(
        step_terminal_message_id=MessageId(f"{name}-settled"),
        manifest_sha256=f"{turn:064x}",
    )
    await _settle(
        store,
        SettleCodeRun(
            settlement=CodeRunSettlement(
                claim=claim,
                outcome=CodeRunOutcome.SUCCEEDED,
                namespace_commit=NamespaceGenerationCommit(
                    generation=generation, predecessor=head
                ),
            ),
            awaited=True,
            namespace=AgentDataPlaneNamespaceObservation(
                variables=tuple(
                    AgentDataPlaneVariable(
                        public_path=path,
                        value_type="int",
                        bounded_value_excerpt=value,
                        estimated_bytes=28,
                        value_fingerprint=f"fp-{value}",
                        last_changed_step_id=str(claim.claim_id),
                    )
                    for path, value in variables.items()
                ),
                functions=(),
                handles=(),
                variable_memory_total_bytes=56,
            ).model_dump(mode="json"),
            message_id=MessageId(f"{name}-settled"),
            occurred_at=OccurredAt(3.0 + turn),
            source=SOURCE,
        ),
    )
    return NamespaceLineageEntry(
        code_run_claim_id=claim.claim_id, generation=generation
    )


async def test_settle_code_run_counts_namespace_deltas_and_preserves_unchanged_writers(
    tmp_path,
) -> None:
    store = await open_context_store(tmp_path / "ns_counts.db", _inference())
    try:
        head: NamespaceLineageEntry | None = None
        snapshots = (
            ("r1", {"a": "1", "b": "2"}, 2),
            ("r2", {"a": "1", "b": "3"}, 1),
            ("r3", {"a": "1", "b": "3"}, 0),
        )
        for turn, (name, variables, expected) in enumerate(snapshots):
            head = await _leave_bound(store, name, turn, variables, head)
            record = await store.read(lambda rows, n=name: rows.get(CODE_RUN_RECORD, n))
            assert record is not None
            assert record.namespace_change_counts == StepNamespaceChangeCounts(
                variables=expected, functions=0, handles=0
            )
        view = await store.read(lambda rows: latest(rows, NAMESPACE_VIEW))
        assert view is not None
        writers = {
            v.public_path: v.last_changed_step_id for v in view.observed().variables
        }
        assert writers == {"a": "r1-claim", "b": "r2-claim"}
    finally:
        await store.log.close()


async def test_namespace_history_crosses_a_checkpoint_without_losing_the_predecessor(
    tmp_path,
) -> None:
    store = await open_context_store(tmp_path / "history.db", _inference())
    try:
        head = None
        for turn in range(NAMESPACE_INTERVAL + 2):
            head = await _leave_bound(
                store, f"run-{turn}", turn, {"x": str(turn)}, head
            )
        for turn in (0, NAMESPACE_INTERVAL, NAMESPACE_INTERVAL + 1):
            changes = await store.read(
                lambda rows, turn=turn: rows.facts.namespace_changes(
                    MessageId(f"run-{turn}-settled")
                )
            )
            window = namespace_window(changes)
            assert window is not None
            assert window.current.observation.variables[0].bounded_value_excerpt == str(
                turn
            )
            assert window.current.lifetimes[0].writes == turn + 1
            if turn:
                assert window.previous is not None
                assert window.previous.observation.variables[
                    0
                ].bounded_value_excerpt == str(turn - 1)
    finally:
        await store.log.close()


async def test_a_namespace_entry_says_only_what_the_code_changed(tmp_path) -> None:
    store = await open_context_store(tmp_path / "ns_change.db", _inference())
    kept = {f"kept_{index}": "1" for index in range(200)}
    left = (
        ("first", {**kept, "total": "1", "gone": "1"}),
        ("second", {**kept, "total": "2", "added": "1"}),
        ("third", {**kept, "total": "2", "added": "1"}),
    )
    try:
        head: NamespaceLineageEntry | None = None
        for turn, (name, variables) in enumerate(left):
            head = await _leave_bound(store, name, turn, variables, head)
        entries = [
            NamespaceChange.model_validate(item[-1].data)
            for item in await store.log.read_by_name(
                CODE_RUN_NAMESPACE_OBSERVED, after=LogPosition(0), limit=10
            )
        ]
        view = await store.read(lambda rows: latest(rows, NAMESPACE_VIEW))
        assert await store.read(lambda rows: rows.all(NAMESPACE_VIEW)) == (view,)
        history = await store.log.read_history(after=LogPosition(0), limit=100)
    finally:
        await store.log.close()

    assert view is not None
    # Raw history shows the whole beside the entry it is the state after.
    assert [
        record.named and record.named.stored
        for record in history.records
        if record.message_name == CODE_RUN_NAMESPACE_OBSERVED
    ] == [None, None, view.model_dump(mode="json")]
    assert {item.public_path for item in view.observed().variables} == set(left[2][1])
    changes = [
        AgentDataPlaneNamespaceObservation.model_validate(entry.changed)
        for entry in entries
    ]
    assert [
        ({item.public_path for item in change.variables}, entry.removed)
        for change, entry in zip(changes, entries, strict=True)
    ] == [
        (set(left[0][1]), ()),
        ({"total", "added"}, ("gone",)),
        (set(), ()),
    ]
    assert [writer.code_run_id for writer in entries[1].writers] == ["second"]
    assert len(entries[2].model_dump_json()) < 1_000
