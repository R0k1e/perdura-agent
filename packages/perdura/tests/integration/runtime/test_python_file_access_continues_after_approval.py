"""An outside write asks; an ordinary read does not. Approval permits the write."""

import os
import tempfile
import threading
from collections.abc import Iterator, Sequence
from pathlib import Path

import anyio
import pytest
from helpers.context_completion import (
    RunOutcomeStatus,
    run_outcome,
    wait_for_context_completion,
)
from helpers.conversation_runs import personal_context_id, post_directed_message
from helpers.host_context_observation import (
    describe_context_progress,
    parked,
    wait_for_context_state,
)
from helpers.host_state import host_server_state
from helpers.http_sdk_lane_app import headers, open_lane_host
from helpers.queued_inference import (
    QueuedInferenceServer,
    ScriptedTurn,
    configure_local_provider,
    execute_python_turn,
    return_expression,
    scripted_inference,
)
from helpers.runtime_budgets import RUNTIME_OBSERVATION_BUDGET_SECONDS
from perdura.abi.execution.run_phase import RunPhase
from perdura.abi.execution.sandbox_policy import AlwaysAllowEntry, EscalationKind
from perdura.abi.execution.syscall import (
    CodeRunOperationOrigin,
    OperationAuthorizationState,
    OperationOutcome,
    OperationPhase,
    OperationRecord,
    SyscallErrorCode,
)
from perdura.abi.plugin.interaction_protocol import ApprovalTermination
from perdura.abi.plugin.permission import PermissionLevel
from perdura.infra.persistence.instance.store_layout import instance_api_token_path
from perdura.kernel.communication.models import InteractionRequestContent
from perdura.kernel.context.code_run_state import inference_public_id
from perdura.kernel.context.inference_reading import inference_read_facts
from perdura.kernel.context.state import ContextState
from perdura.kernel.run.models import SETTLED_RUN_PHASES
from perdura.primitive.identities import InferenceAddress, MessageId
from perdura.sdk import (
    ContextCreateRequest,
    ContextCreateSpec,
    ContextId,
    IdempotencyKey,
    RunInteractionMode,
)
from returns.result import Success

from tools.perdura_development.scripts.validation.local_launch_contract import (
    LaunchEffect,
    local_launch_effect,
)

pytestmark = pytest.mark.contract_family("runtime.context")


def _settled(state: ContextState) -> bool:
    """The latest Run reached its outcome."""

    return run_outcome(state).status is not RunOutcomeStatus.PENDING


@pytest.fixture
def host_files() -> Iterator[Path]:
    with tempfile.TemporaryDirectory(
        prefix="perdura-file-io-",
        # Host files must not live in the Task's private IPC or /tmp views.
        dir="/var/tmp",
    ) as directory:
        yield Path(directory).resolve()


@local_launch_effect(
    LaunchEffect.DATA_ONLY,
    reason="The fixed Agent attempts one mkdir in a temporary external folder and launches no commands.",
)
@pytest.mark.anyio
@pytest.mark.parametrize(
    ("termination", "expected"),
    (
        (ApprovalTermination.DENY, OperationOutcome.FAILED),
        (ApprovalTermination.CANCEL, OperationOutcome.CANCELLED),
    ),
)
async def test_denial_and_cancellation_settle_the_original_call_distinctly(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    host_files: Path,
    termination: ApprovalTermination,
    expected: OperationOutcome,
) -> None:
    instance = tmp_path / "instance"
    destination = host_files / "not-created"
    program = (
        "from pathlib import Path\ntry:\n"
        f"    Path({str(destination)!r}).mkdir()\n"
        "except Exception:\n    pass\nTrue"
    )
    async with scripted_inference(
        instance,
        monkeypatch,
        (
            execute_python_turn(
                "Try the operation after an operator decision.", program
            ),
            execute_python_turn(
                "Finish after the stopped operation.", return_expression("True")
            ),
        ),
    ):
        async with open_lane_host(instance) as host:
            created = await host.sdk.contexts.create(
                ContextCreateRequest(
                    instructions="Respect the operator's negative authorization decision",
                    spec=ContextCreateSpec(model_id="fake-model", mcp_servers=()),
                ),
                idempotency_key=IdempotencyKey("negative-authorization"),
            )
            assert isinstance(created, Success), created
            owner = created.unwrap().context_id
            waiting = await wait_for_context_state(
                host_server_state(host.app),
                context_id=owner,
                predicate=lambda state: len(_awaiting(state)) == 1,
                what="the original directory operation's authorization",
            )
            [operation] = _awaiting(waiting)
            [card] = _cards(waiting)
            assert not destination.exists()
            await _answer(host, owner, card, "deny", termination)
            stopped = await wait_for_context_state(
                host_server_state(host.app),
                context_id=owner,
                predicate=lambda state: state.operations.require(
                    operation.operation_id
                ).phase
                is OperationPhase.SETTLED,
                what="the operator decision to settle the original operation",
            )
            terminal = stopped.operations.require(operation.operation_id)
            assert terminal.request == operation.request
            assert terminal.outcome is expected
            assert terminal.error is not None
            assert terminal.error.code == SyscallErrorCode(
                "authorization_cancelled"
                if termination is ApprovalTermination.CANCEL
                else "object_permission_denied"
            )
            assert not destination.exists()
            assert len(_cards(stopped)) == 1


def _cards(state: ContextState):
    return [
        message
        for message in state.communication.all_messages()
        if isinstance(message.content, InteractionRequestContent)
        and message.content.request.intent.value == "approval"
    ]


class _HoldContinuation(QueuedInferenceServer):
    """Serve the first turn, then hold the next until the test releases it."""

    def __init__(self, responses: Sequence[ScriptedTurn]) -> None:
        super().__init__(responses)
        self.continuation_requested = threading.Event()
        self.release_continuation = threading.Event()

    def _select_response(self) -> ScriptedTurn:
        if self.request_count > 1:
            self.continuation_requested.set()
            if not self.release_continuation.wait(RUNTIME_OBSERVATION_BUDGET_SECONDS):
                raise TimeoutError("the continuation turn was not released")
        return super()._select_response()


def _awaiting(state: ContextState):
    return tuple(
        operation
        for operation in state.operations.operations
        if operation.phase is OperationPhase.REQUEST_COMMITTED
        and operation.authorization is not None
        and operation.authorization.state is OperationAuthorizationState.AWAITING
    )


def _calling_code(operation: OperationRecord) -> MessageId:
    """The claim of the CodeRun whose call made the operation."""

    origin = operation.origin
    assert isinstance(origin, CodeRunOperationOrigin), origin
    return origin.claim_message_id


def _inference_open(state: ContextState, inference_id: InferenceAddress) -> bool:
    return any(
        fact.inference_id == inference_id and fact.phase not in SETTLED_RUN_PHASES
        for fact in inference_read_facts(state)
    )


def _inference_running_code(
    state: ContextState, claim_id: MessageId
) -> InferenceAddress:
    """The open Inference whose CodeRun is running under this claim."""

    submission = state.code_runs.running_submission(claim_id)
    assert submission is not None and submission.inference_origin is not None, (
        describe_context_progress(state)
    )
    inference_id = inference_public_id(submission.inference_origin)
    assert _inference_open(state, inference_id), describe_context_progress(state)
    return inference_id


def _code_ended(state: ContextState, claim_id: MessageId) -> bool:
    return any(item.claim.claim_id == claim_id for item in state.code_runs.settled)


async def _answer(host, context_id, card, decision, termination=None):
    response = {"intent": "approval", "decision": decision}
    if termination is not None:
        response["termination"] = termination.value
    answered = await host.http.post(
        f"/api/v1/contexts/{context_id}/channels/messages/respond",
        json={
            "channel_id": str(card.channel_id),
            "reply_to_message_id": str(card.message_id),
            "response": response,
        },
        headers=headers(f"answer-{card.message_id}", f"answer-{card.message_id}"),
    )
    assert answered.status_code == 200, answered.text


@local_launch_effect(
    LaunchEffect.DATA_ONLY,
    reason="The Agent uses fixed pathlib operations on synthetic file fixtures.",
)
@pytest.mark.anyio
@pytest.mark.parametrize(
    ("decision", "scope"),
    (
        ("for_task", "directory"),
        ("always", "directory"),
        ("approve", "exact"),
        ("deny", None),
    ),
)
async def test_card_scope_controls_later_file_operations(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    host_files: Path,
    decision: str,
    scope: str | None,
) -> None:
    instance = tmp_path / "instance"
    home = host_files / "home"
    folder = host_files / "addressed"
    first = folder / "result.txt"
    sibling = folder / "remove.txt"
    protected = home / ".ssh" / "fixture.txt"
    protected.parent.mkdir(parents=True)
    protected.write_text("synthetic protected data")
    folder.mkdir()
    sibling.write_text("remove me")
    link = folder / "protected.txt"
    link.symlink_to(protected)
    monkeypatch.setenv("HOME", str(home))
    program = f"""from pathlib import Path
first = Path({str(first)!r})
sibling = Path({str(sibling)!r})
protected = Path({str(link)!r})
try:
    first.write_text("created")
except PermissionError:
    assert {decision!r} == "deny"
else:
    assert {decision!r} != "deny"
    assert first.read_text() == "created"
    assert sibling.read_text() == "remove me"
    try:
        sibling.write_text("rewritten")
    except PermissionError:
        assert {scope!r} == "exact"
    else:
        assert {scope!r} == "directory"
        assert sibling.read_text() == "rewritten"
        sibling.unlink()
        try:
            protected.read_text()
        except PermissionError:
            pass
        else:
            raise AssertionError("A folder approval covered a protected read")
""" + return_expression()
    async with scripted_inference(
        instance,
        monkeypatch,
        (execute_python_turn("Use the requested folder.", program),),
    ):
        async with open_lane_host(instance) as host:
            context_id = await personal_context_id(host)
            await post_directed_message(
                host, context_id, f"Work in the folder {folder}."
            )
            server = host_server_state(host.app)

            def settled(state: ContextState) -> bool:
                return parked(state)

            waiting = await wait_for_context_state(
                server,
                context_id=context_id,
                predicate=lambda state: bool(_cards(state)) or settled(state),
                what="the first outside file write to ask",
            )
            assert len(_cards(waiting)) == 1, describe_context_progress(waiting)
            [card] = _cards(waiting)
            request = card.content.request
            [entry] = request.always_allow
            assert entry.target == str(first)
            [offered] = [
                option
                for option in request.scope_options
                if option.target == str(folder)
            ]
            assert not first.exists()

            async def respond(message, action, scope=None):
                payload = {"intent": "approval", "decision": action}
                if scope is not None:
                    payload["scope"] = scope.model_dump(mode="json")
                key = f"folder-answer-{message.message_id}-{'invalid' if scope is not None and scope.target == str(folder.parent) else action}"
                return await host.http.post(
                    f"/ui-api/v1/contexts/{context_id}/channels/messages/respond",
                    json={
                        "channel_id": str(message.channel_id),
                        "reply_to_message_id": str(message.message_id),
                        "response": payload,
                    },
                    headers=headers(key, key),
                )

            invalid = await respond(
                card,
                "for_task",
                offered.model_copy(update={"target": str(folder.parent)}),
            )
            assert 400 <= invalid.status_code < 500, invalid.text
            assert "not offered" in invalid.text
            assert not first.exists()
            selected = offered if scope == "directory" else None
            approved = await respond(card, decision, selected)
            assert approved.status_code == 200, approved.text
            if scope:
                later = await wait_for_context_state(
                    server,
                    context_id=context_id,
                    predicate=lambda state: len(_cards(state)) == 2 or settled(state),
                    what="the first uncovered file operation",
                )
                cards = _cards(later)
                if scope == "exact":
                    assert len(cards) == 2, describe_context_progress(later)
                if len(cards) == 2:
                    _, next_card = cards
                    next_request = next_card.content.request
                    [next_entry] = next_request.always_allow
                    if scope == "exact":
                        assert next_entry.target == str(sibling)
                    else:
                        assert next_request.scope_options == ()
                        assert next_entry.kind is EscalationKind.READ_PROTECTED
                        assert next_entry.target == str(protected)
                    denied = await respond(next_card, "deny")
                    assert denied.status_code == 200, denied.text

            final = await wait_for_context_state(
                server,
                context_id=context_id,
                predicate=settled,
                what="the original file operation and later effects to settle",
            )
            assert inference_read_facts(final)[-1].phase is RunPhase.SUCCEEDED, (
                describe_context_progress(final)
            )
            assert len(_cards(final)) in (
                (1, 2) if scope == "directory" else (2 if scope else 1,)
            )
            assert first.exists() == bool(scope)
            assert sibling.exists() == (scope != "directory")
            assert protected.read_text() == "synthetic protected data"
            settings = await host.http.get("/ui-api/v1/settings/instance")
            assert settings.status_code == 200, settings.text
            [always_allow] = [
                field["effective_value"]
                for field in settings.json()["fields"]
                if field["key"] == "execution.always_allow"
            ]
            assert [AlwaysAllowEntry.model_validate(item) for item in always_allow] == (
                [offered] if decision == "always" else []
            )


@local_launch_effect(
    LaunchEffect.DATA_ONLY,
    reason="The api parameter selects fixed read/write/show programs over temporary files; it never supplies a package or bootstrap command.",
)
@pytest.mark.anyio
@pytest.mark.parametrize("api", ("pathlib", "open", "os", "shutil", "show"))
@pytest.mark.parametrize("decision", ("approve", "always"))
async def test_python_file_approval_continues_the_original_call(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    decision: str,
    host_files: Path,
    api: str,
) -> None:
    interaction_mode = RunInteractionMode.INTERACTIVE
    instance = tmp_path / "instance"
    source = host_files / "outside" / "source.txt"
    source.parent.mkdir()
    source.write_text("approved bytes")
    destination = host_files / "output" / "result.txt"
    destination.parent.mkdir()
    # Closed IO objects cannot enter the durable namespace value graph.
    # Release ordinary open() bindings before the Step publishes its namespace.
    programs = {
        "show": f"shown = await show(path=Path({str(source)!r}))\nvalue = Path({str(source)!r}).read_text()\nexpected_value = value\nPath({str(destination)!r}).write_text(value)",
        "pathlib": f"value = Path({str(source)!r}).read_text()\nexpected_value = value\nPath({str(destination)!r}).write_text(value)",
        "open": f"with open({str(source)!r}) as handle:\n    value = handle.read()\ndel handle\nexpected_value = value\nwith open({str(destination)!r}, 'w') as handle:\n    handle.write(value)\ndel handle",
        "os": f"import os\nfd = os.open({str(source)!r}, os.O_RDONLY)\nvalue = os.read(fd, 1024).decode()\nos.close(fd)\nexpected_value = value\nfd = os.open({str(destination)!r}, os.O_WRONLY | os.O_CREAT | os.O_TRUNC)\nos.write(fd, value.encode())\nos.close(fd)",
        "shutil": f"value = Path({str(source)!r}).read_text()\nexpected_value = value\ntry:\n    Path({str(destination)!r}).stat()\nexcept FileNotFoundError:\n    pass\nimport shutil\nshutil.copy2({str(source)!r}, {str(destination)!r})\nvalue = Path({str(destination)!r}).read_text()",
    }
    program = programs[api]
    async with scripted_inference(instance, monkeypatch, ()) as inference:
        async with open_lane_host(instance) as host:
            inference.enqueue_response(
                execute_python_turn(
                    "Read the source and write the destination after approval.",
                    "from pathlib import Path\n"
                    + program
                    + (
                        '\nassert shown["text"] == "approved bytes", shown'
                        if api == "show"
                        else ""
                    )
                    + '\nassert value == expected_value == "approved bytes"'
                    + (
                        ""
                        if api == "show"
                        else "\n" + return_expression("expected_value")
                    ),
                )
            )
            if api == "show":
                inference.enqueue_response(
                    execute_python_turn(
                        "Return after observing the displayed file.",
                        return_expression("expected_value"),
                    )
                )
            created = await host.sdk.contexts.create(
                ContextCreateRequest(
                    instructions="Use approved external files",
                    spec=ContextCreateSpec(
                        model_id="fake-model",
                        mcp_servers=(),
                        interaction_mode=interaction_mode,
                    ),
                ),
                idempotency_key=IdempotencyKey("ordinary-file-io"),
            )
            assert isinstance(created, Success), created
            context_id = created.unwrap().context_id

            def awaiting_approval(state):
                facts = inference_read_facts(state)
                if facts and facts[-1].phase is RunPhase.FAILED and not _cards(state):
                    errors = tuple(
                        op.error.developer.summary
                        for op in state.operations.operations
                        if op.error is not None
                    )
                    raise AssertionError(
                        f"The call failed before its authorization card: {errors}"
                    )
                return bool(_cards(state))

            observed = await wait_for_context_state(
                host_server_state(host.app),
                context_id=context_id,
                predicate=awaiting_approval,
                what="the outside write awaiting its approval",
            )
            [card] = _cards(observed)
            [blocked_code] = observed.code_runs.running
            assert not _settled(observed)
            assert inference_read_facts(observed)[-1].phase is not RunPhase.FAILED
            assert source.read_text() == "approved bytes"
            assert not destination.exists()
            requested_requirements = tuple(
                requirement
                for permission in card.content.request.permissions
                for requirement in permission.requirements
            )
            assert requested_requirements
            assert all(
                getattr(item.object, "path", None) == str(destination)
                for item in requested_requirements
            )
            # The card names the boundary it leaves as a typed kind, so a surface
            # words its heading without reading the recorded sentence.
            assert {
                kind
                for permission in card.content.request.permissions
                for kind in permission.boundaries
            } == {EscalationKind.WRITE_OUTSIDE}
            assert any(
                item.level is PermissionLevel.READ_WRITE
                for item in requested_requirements
            )
            await _answer(host, context_id, card, decision)
            answered = 1
            if api == "shutil" and decision == "approve":
                # A one-time approval covers its own call only. copy2 then
                # sets the destination's times and mode by path: each is a
                # further outside write, which asks again.
                while True:
                    asked = await wait_for_context_state(
                        host_server_state(host.app),
                        context_id=context_id,
                        predicate=lambda state, seen=answered: len(_cards(state)) > seen
                        or not state.code_runs.running,
                        what="copy2's next metadata write or its end",
                    )
                    if len(_cards(asked)) == answered:
                        break
                    follow_up = _cards(asked)[answered]
                    assert {
                        getattr(item.object, "path", None)
                        for permission in follow_up.content.request.permissions
                        for item in permission.requirements
                    } == {str(destination)}
                    await _answer(host, context_id, follow_up, decision)
                    answered += 1
                assert answered > 1
            final = await wait_for_context_state(
                host_server_state(host.app),
                context_id=context_id,
                predicate=lambda state: _settled(state) and not state.code_runs.running,
                what="the original file call completing after approval",
            )
            result = await wait_for_context_completion(host.sdk, ContextId(context_id))
            assert isinstance(result, Success), result
            assert result.unwrap().status.value == "returned", result.unwrap()
            assert result.unwrap().output == "approved bytes"
            assert destination.read_text() == "approved bytes"
            assert source.read_text() == "approved bytes"
            assert any(
                getattr(item.object, "path", None) == str(destination)
                and item.level is PermissionLevel.READ_WRITE
                for item in requested_requirements
            )
            assert len(final.code_runs.settled) == (2 if api == "show" else 1)
            assert final.code_runs.settled[0].claim == blocked_code
            assert len(_cards(final)) == answered
            rules = final.record.declarations.permissions.rules
            targets = {str(source), str(destination)}
            file_rules = [
                rule for rule in rules if getattr(rule.object, "path", None) in targets
            ]
            assert not file_rules
            settings = await host.http.get("/ui-api/v1/settings/instance")
            assert settings.status_code == 200, settings.text
            if decision == "approve":
                assert "write-outside" not in settings.text
            else:
                assert "write-outside" in settings.text
                assert str(destination) in settings.text


@local_launch_effect(
    LaunchEffect.DATA_ONLY,
    reason="The fixed Agent attempts one outside write over temporary files and launches no commands.",
)
@pytest.mark.anyio
async def test_a_non_interactive_run_posts_no_card_for_an_outside_write(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    host_files: Path,
) -> None:
    instance = tmp_path / "instance"
    destination = host_files / "output" / "result.txt"
    destination.parent.mkdir()
    program = (
        "from pathlib import Path\ntry:\n"
        f"    Path({str(destination)!r}).write_text('refused')\n"
        "except Exception:\n    pass\nTrue"
    )
    async with scripted_inference(
        instance,
        monkeypatch,
        (
            execute_python_turn("Try the outside write.", program),
            execute_python_turn("Finish after the refusal.", return_expression("True")),
        ),
    ):
        async with open_lane_host(instance) as host:
            created = await host.sdk.contexts.create(
                ContextCreateRequest(
                    instructions="A run that cannot ask must not wait for approval",
                    spec=ContextCreateSpec(
                        model_id="fake-model",
                        mcp_servers=(),
                        interaction_mode=RunInteractionMode.NON_INTERACTIVE,
                    ),
                ),
                idempotency_key=IdempotencyKey("non-interactive-outside-write"),
            )
            assert isinstance(created, Success), created
            final = await wait_for_context_state(
                host_server_state(host.app),
                context_id=created.unwrap().context_id,
                predicate=lambda state: _settled(state),
                what="the non-interactive Run to settle without a card",
            )
            assert not _cards(final)
            assert not _awaiting(final)
            assert not destination.exists()


@local_launch_effect(
    LaunchEffect.DATA_ONLY,
    reason="The restarted Host cancels a file-handle slice whose caller Step has ended; the program does not supply a package or bootstrap command.",
)
@pytest.mark.anyio
async def test_a_pre_effect_file_approval_survives_restart_and_runs_once(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    host_files: Path,
) -> None:
    instance = tmp_path / "instance"
    source = host_files / "outside" / "source.txt"
    source.parent.mkdir()
    source.write_text("approved bytes")
    destination = host_files / "output" / "result.txt"
    destination.parent.mkdir()
    program = (
        "from pathlib import Path\n"
        f"value = Path({str(source)!r}).read_text()\n"
        f"Path({str(destination)!r}).write_text(value)\n"
        "value"
    )
    inference = _HoldContinuation(
        (
            execute_python_turn("Write the approved file.", program),
            execute_python_turn(
                "Finish after the original write.", return_expression('"resumed"')
            ),
        )
    )
    with inference:
        await configure_local_provider(instance, inference.port, monkeypatch)
        async with open_lane_host(instance) as host:
            created = await host.sdk.contexts.create(
                ContextCreateRequest(
                    instructions="Use approved external files after a restart",
                    spec=ContextCreateSpec(model_id="fake-model", mcp_servers=()),
                ),
                idempotency_key=IdempotencyKey("file-approval-restart"),
            )
            assert isinstance(created, Success), created
            context_id = created.unwrap().context_id
            waiting = await wait_for_context_state(
                host_server_state(host.app),
                context_id=context_id,
                predicate=lambda state: len(_awaiting(state)) == 1
                and bool(_cards(state)),
                what="the outside write to record its authorization wait",
            )
            [operation] = _awaiting(waiting)
            operation_id = operation.operation_id
            claim_id = _calling_code(operation)
            inference_id = _inference_running_code(waiting, claim_id)
            [card] = _cards(waiting)
            assert not destination.exists()
        async with open_lane_host(instance) as restarted:

            def _still_waiting(state: ContextState) -> bool:
                try:
                    preserved_operation = state.operations.get(operation_id)
                except LookupError:
                    # The restarted Host has not loaded this history yet.
                    return False
                return (
                    preserved_operation is not None
                    and preserved_operation.phase is OperationPhase.REQUEST_COMMITTED
                    and _inference_open(state, inference_id)
                    and _code_ended(state, claim_id)
                )

            resumed = await wait_for_context_state(
                host_server_state(restarted.app),
                context_id=context_id,
                predicate=_still_waiting,
                what="the same authorization wait to remain after Host restart",
            )
            preserved = resumed.operations.require(operation_id)
            assert preserved.authorization is not None
            assert preserved.authorization.state is OperationAuthorizationState.AWAITING
            assert preserved.request == operation.request
            assert not destination.exists()
            assert len(_cards(resumed)) == 1
            signaled = await anyio.to_thread.run_sync(
                inference.continuation_requested.wait, 60
            )
            assert signaled, "the restarted Run did not schedule a continuation Step"
            await _answer(restarted, context_id, card, "approve")
            inference.release_continuation.set()
            finished = await wait_for_context_state(
                host_server_state(restarted.app),
                context_id=context_id,
                predicate=lambda state: (
                    state.operations.require(operation_id).phase
                    is OperationPhase.SETTLED
                ),
                what="the original write to finish once after approval",
            )
            completed = finished.operations.require(operation_id)
            # Path.write_text is an open, then a later write of the bytes.
            # Only the open was waiting. The bytes died with the caller, so
            # the restart must not create the destination or report success.
            assert completed.outcome is OperationOutcome.CANCELLED
            assert completed.error is not None
            assert completed.error.code == SyscallErrorCode(
                "authorization_source_not_live"
            )
            assert completed.request == operation.request
            assert not destination.exists()
            assert source.read_text() == "approved bytes"
            assert (
                sum(
                    1
                    for item in finished.operations.operations
                    if item.request == operation.request
                    and item.outcome is OperationOutcome.SUCCEEDED
                )
                == 0
            )
            assert len(_cards(finished)) == 1


@local_launch_effect(
    LaunchEffect.DATA_ONLY,
    reason="The restarted Host resumes one recorded mkdir. The program supplies no package or bootstrap command.",
)
@pytest.mark.anyio
async def test_a_pre_effect_directory_creation_resumes_once_after_restart(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    host_files: Path,
) -> None:
    instance = tmp_path / "instance"
    destination = host_files / "output" / "made"
    destination.parent.mkdir()
    program = f"from pathlib import Path\nPath({str(destination)!r}).mkdir()\n'made'"
    inference = _HoldContinuation(
        (
            execute_python_turn("Create the approved directory.", program),
            execute_python_turn(
                "Finish after the original directory.", return_expression('"resumed"')
            ),
        )
    )
    with inference:
        await configure_local_provider(instance, inference.port, monkeypatch)
        async with open_lane_host(instance) as host:
            created = await host.sdk.contexts.create(
                ContextCreateRequest(
                    instructions="Create an approved directory after a restart",
                    spec=ContextCreateSpec(model_id="fake-model", mcp_servers=()),
                ),
                idempotency_key=IdempotencyKey("directory-approval-restart"),
            )
            assert isinstance(created, Success), created
            context_id = created.unwrap().context_id
            waiting = await wait_for_context_state(
                host_server_state(host.app),
                context_id=context_id,
                predicate=lambda state: len(_awaiting(state)) == 1
                and bool(_cards(state)),
                what="the directory creation to record its authorization wait",
            )
            [operation] = _awaiting(waiting)
            operation_id = operation.operation_id
            inference_id = _inference_running_code(waiting, _calling_code(operation))
            arguments = operation.request.arguments
            assert isinstance(arguments, dict)
            assert arguments.get("action") == "mkdir"
            assert operation.request.name == "file.python_io"
            [card] = _cards(waiting)
            assert not destination.exists()
        async with open_lane_host(instance) as restarted:

            def _still_waiting(state: ContextState) -> bool:
                try:
                    preserved_operation = state.operations.get(operation_id)
                except LookupError:
                    # The restarted Host has not loaded this history yet.
                    return False
                return (
                    preserved_operation is not None
                    and preserved_operation.phase is OperationPhase.REQUEST_COMMITTED
                    and preserved_operation.authorization is not None
                    and preserved_operation.authorization.state
                    is OperationAuthorizationState.AWAITING
                    and _inference_open(state, inference_id)
                )

            resumed = await wait_for_context_state(
                host_server_state(restarted.app),
                context_id=context_id,
                predicate=_still_waiting,
                what="the same directory authorization to remain after Host restart",
            )
            preserved = resumed.operations.require(operation_id)
            assert preserved.request == operation.request
            assert not destination.exists()
            assert len(_cards(resumed)) == 1
            signaled = await anyio.to_thread.run_sync(
                inference.continuation_requested.wait, 60
            )
            assert signaled, "the restarted Run did not schedule a continuation Step"
            await _answer(restarted, context_id, card, "approve")
            inference.release_continuation.set()
            finished = await wait_for_context_state(
                host_server_state(restarted.app),
                context_id=context_id,
                predicate=lambda state: (
                    state.operations.require(operation_id).phase
                    is OperationPhase.SETTLED
                    and _settled(state)
                ),
                what="the original directory creation to finish once after approval",
            )
            completed = finished.operations.require(operation_id)
            assert completed.outcome is OperationOutcome.SUCCEEDED
            assert completed.error is None
            assert completed.request == operation.request
            assert destination.is_dir()
            assert (
                sum(
                    1
                    for item in finished.operations.operations
                    if item.request == operation.request
                    and item.outcome is OperationOutcome.SUCCEEDED
                )
                == 1
            )
            assert len(_cards(finished)) == 1


@pytest.mark.anyio
@pytest.mark.parametrize(
    ("api", "protected_source"),
    (
        ("pathlib", "home"),
        ("bytes", "home"),
        ("open", "home"),
        ("os", "home"),
        ("pathlib", "token"),
        ("pathlib", "symlink-spelled"),
        ("pathlib", "symlink-resolved"),
    ),
)
@pytest.mark.parametrize("decision", ("approve", "deny"))
@local_launch_effect(
    LaunchEffect.PREPARED_RUNTIME,
    reason="Execute the controlled protected-read program on the prepared Task runtime.",
)
async def test_protected_python_reads_wait_before_reading_and_keep_the_original_call(
    tmp_path: Path,
    host_files: Path,
    monkeypatch: pytest.MonkeyPatch,
    api: str,
    decision: str,
    protected_source: str,
) -> None:
    home = tmp_path / "home"
    instance = host_files / "instance"
    home.mkdir()
    if protected_source.startswith("symlink-"):
        resolved_root = host_files / "protected-target"
        resolved_root.mkdir()
        (home / ".ssh").symlink_to(resolved_root, target_is_directory=True)
        protected = (
            home / ".ssh" if protected_source == "symlink-spelled" else resolved_root
        ) / "fixture.txt"
    else:
        protected = (
            home / ".ssh" / "fixture.txt"
            if protected_source == "home"
            else instance_api_token_path(instance)
        )
    protected.parent.mkdir(parents=True, exist_ok=True)
    contents = (
        "synthetic protected read bytes" if protected_source != "token" else "T" * 43
    )
    protected.write_text(contents)
    protected.chmod(0o600)
    monkeypatch.setenv("HOME", str(home))
    reads = []
    identity = protected.stat()
    original_read, original_pread = os.read, os.pread

    def observe_read(descriptor, *args):
        actual = os.fstat(descriptor)
        if (actual.st_dev, actual.st_ino) == (identity.st_dev, identity.st_ino):
            reads.append(descriptor)
        return original_read(descriptor, *args)

    def observe_pread(descriptor, *args):
        actual = os.fstat(descriptor)
        if (actual.st_dev, actual.st_ino) == (identity.st_dev, identity.st_ino):
            reads.append(descriptor)
        return original_pread(descriptor, *args)

    monkeypatch.setattr(os, "read", observe_read)
    monkeypatch.setattr(os, "pread", observe_pread)
    programs = {
        "pathlib": f"value = Path({str(protected)!r}).read_text()",
        "bytes": f"value = Path({str(protected)!r}).read_bytes().decode()",
        "open": f"with open({str(protected)!r}) as stream:\n    value = stream.read()\ndel stream",
        "os": f"import os\nfd = os.open({str(protected)!r}, os.O_RDONLY)\ntry:\n    value = os.read(fd, 1024).decode()\nfinally:\n    os.close(fd)",
    }
    code = "from pathlib import Path\ntry:\n" + "\n".join(
        "    " + line for line in programs[api].splitlines()
    )
    code += "\nexcept PermissionError:\n    report = {'refused': True}\nelse:\n    report = {'value': value}"
    async with scripted_inference(
        instance,
        monkeypatch,
        (
            execute_python_turn(
                "Read the explicitly requested protected fixture.", code
            ),
            # Leave the execution active so its next Step can consume the
            # approval answer before returning the original call's report.
            execute_python_turn(
                "Return the observed read result.", return_expression("report")
            ),
        ),
    ):
        async with open_lane_host(instance) as host:
            # Host startup authenticates its own transport before Agent IO exists.
            reads.clear()
            created = await host.sdk.contexts.create(
                ContextCreateRequest(
                    instructions="Read the protected fixture once",
                    spec=ContextCreateSpec(model_id="fake-model", mcp_servers=()),
                ),
                idempotency_key=IdempotencyKey("protected-read"),
            )
            assert isinstance(created, Success), created
            context_id = created.unwrap().context_id
            waiting = await wait_for_context_state(
                host_server_state(host.app),
                context_id=context_id,
                predicate=lambda current: bool(_cards(current)) or _settled(current),
                what="the protected read to await its actual approval",
            )
            assert len(_cards(waiting)) == 1, waiting.model_dump_json()
            (card,) = _cards(waiting)
            (code,) = waiting.code_runs.running
            assert reads == []
            assert contents not in waiting.model_dump_json()
            await _answer(host, context_id, card, decision)
            finished = await wait_for_context_state(
                host_server_state(host.app),
                context_id=context_id,
                predicate=lambda current: _settled(current),
                what="the original protected read to complete after its answer",
            )
            result = await wait_for_context_completion(host.sdk, ContextId(context_id))
            assert isinstance(result, Success), result
            assert result.unwrap().status.value == "returned", result.unwrap()
            assert result.unwrap().output == (
                {"value": contents} if decision == "approve" else {"refused": True}
            )
            assert len(finished.code_runs.settled) == 2
            assert finished.code_runs.settled[0].claim == code
            assert len(_cards(finished)) == 1
            if decision == "approve":
                assert reads
            else:
                assert reads == []
                assert contents not in finished.model_dump_json()
