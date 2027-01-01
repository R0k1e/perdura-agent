"""What the scripted inference fixture owes a test that fails against it.

Each behaviour below was learned from a failure that cost hours to read.

Teardown must complete with a client still attached. A sandboxed process killed
mid-request leaves a connection open with no request written on it. A
single-threaded `HTTPServer` cannot return to its accept loop while a handler
blocks on such a client, so `shutdown()` never returns — and because that
happens in teardown, the whole pytest session stops producing output rather
than failing. That is how it surfaced: a CI job that emitted nothing for an
hour and had to be cancelled. The threshold below is deliberately generous; it
distinguishes "returns" from "never returns", it does not measure speed.

An exhausted queue must say what the agent saw. Running out of scripted turns
means the agent needed one more than the script allows, which is a defect
signal about the *previous* turn — and the runtime's own log abbreviates the
conversation to `<N messages>`, so the observation that drove the extra turn is
recorded nowhere. The fixture is the only place holding both facts at once.

A test that drives the agent from outside — posting a message and then reading
what the Run recorded — never awaits a Run, so the script being consumed is the
only edge it can wait on. That signal must survive a turn being enqueued after
the wait was already satisfied, or such a test reads a Run that is still going.
"""

import ast
import json
import socket
import threading

import httpx
import pytest
from helpers import queued_inference
from helpers.queued_inference import (
    WAIT_FOR_RESULT_SECONDS,
    ExecutePythonTurn,
    QueuedInferenceServer,
    code_tool_turn,
    execute_python_turn,
)
from helpers.runtime_budgets import RUNTIME_OBSERVATION_BUDGET_SECONDS

_STEP_TOOL: dict[str, object] = {
    "type": "function",
    "function": {"name": "execute_python", "parameters": {"type": "object"}},
}
# A turn nothing will ask for. Short because the assertion is that the wait
# gives up and says so, not how long it is willing to hold.
_UNREACHED_TURN_CEILING_SECONDS = 0.25


@pytest.fixture
def anyio_backend() -> str:
    return "asyncio"


def test_the_scripted_server_keeps_ownership_while_the_os_selects_its_port(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as occupied:
        occupied.bind(("127.0.0.1", 0))
        occupied.listen()
        occupied_port = int(occupied.getsockname()[1])
        monkeypatch.setattr(
            queued_inference,
            "reserve_local_port",
            lambda: occupied_port,
        )

        with QueuedInferenceServer(("served",)) as server:
            assert server.port != occupied_port
            assert _post_turn(server.port, "start")[0] == 200


def test_the_scripted_inference_server_closes_with_a_client_still_attached() -> None:
    server = QueuedInferenceServer(())
    server.__enter__()
    lingering = socket.create_connection(("127.0.0.1", server.port))
    closed = threading.Event()

    def close() -> None:
        server.__exit__(None, None, None)
        closed.set()

    threading.Thread(target=close, daemon=True).start()
    try:
        returned = closed.wait(RUNTIME_OBSERVATION_BUDGET_SECONDS)
    finally:
        lingering.close()

    assert returned, (
        "fixture teardown never returned while a client held a connection; "
        f"ceiling_seconds={RUNTIME_OBSERVATION_BUDGET_SECONDS}"
    )


def _post_turn(
    port: int, content: str, *, tools: tuple[object, ...] = (_STEP_TOOL,)
) -> tuple[int, bytes]:
    """One inference request. A served one is an SSE stream, a refusal is JSON."""
    payload: dict[str, object] = {
        "messages": [{"role": "user", "content": content}],
        "model": "fake",
    }
    if tools:
        payload["tools"] = list(tools)
    response = httpx.post(
        f"http://127.0.0.1:{port}/v1/chat/completions",
        json=payload,
        timeout=RUNTIME_OBSERVATION_BUDGET_SECONDS,
    )
    return response.status_code, response.content


def test_an_exhausted_queue_names_what_the_agent_last_saw() -> None:
    """Without this, the failure reports the symptom and buries the cause.

    A batch verification once ended at "request 5 has no enqueued response",
    which says only that an agent wanted another turn. Why it wanted one — the
    error its previous step raised, sitting in the very request being refused —
    took a separate investigation to guess at, and was never established.
    """
    # Exhausting the queue is the subject here, so teardown's refusal is
    # expected rather than incidental.
    with pytest.raises(AssertionError):
        with QueuedInferenceServer(("first turn",)) as server:
            first_status, _served = _post_turn(server.port, "start")
            assert first_status == 200

            status, body = _post_turn(
                server.port, "RuntimeError: the UI verification returned '8', not '7'"
            )

    assert status == 400, body
    refusal = json.loads(body)
    error = refusal["error"]
    assert isinstance(error, dict)
    message = str(error["message"])
    assert "queue exhausted" in message
    assert server.exhausted_requests == 1


def test_a_truncated_agent_fails_its_test_at_teardown() -> None:
    """Running out of turns is a defect signal even when the assertions pass.

    A batch verification recorded an exhausted queue that appeared in no failure
    at all: some test's agent was cut off mid-run and the test still went green,
    because its assertions happened to land before the turn that was refused.
    Such a test is half-run. It reports success today and fails whenever timing
    shifts, which is one source of the shard's random reds.
    """
    with pytest.raises(AssertionError) as refusal:
        with QueuedInferenceServer(("only turn",)) as server:
            assert _post_turn(server.port, "start")[0] == 200
            assert _post_turn(server.port, "one turn too many")[0] == 400

    assert "asked for 1 turn(s) the script does not enqueue" in str(refusal.value)
    assert "half-run" in str(refusal.value)


def test_a_native_execute_python_turn_emits_one_tool_call() -> None:
    turn = execute_python_turn("Returning the answer.", "return 1")
    with QueuedInferenceServer((turn,)) as server:
        status, body = _post_turn(server.port, "start")

    assert status == 200
    payload = json.loads(body.split(b"\n", 1)[0].removeprefix(b"data: "))
    delta = payload["choices"][0]["delta"]
    assert delta["content"] == "Returning the answer."
    assert delta["tool_calls"][0]["function"]["name"] == "execute_python"
    assert json.loads(delta["tool_calls"][0]["function"]["arguments"]) == {
        "code": "return 1"
    }


def test_a_native_turn_replace_rewrites_code_not_the_summary() -> None:
    turn = execute_python_turn(
        "Parking until the timer fires.", "await wait(__SECONDS__)"
    )
    rewritten = turn.replace("__SECONDS__", "2.0")
    assert rewritten.summary == turn.summary
    assert rewritten.code == "await wait(2.0)"


def test_a_complete_run_leaves_teardown_silent() -> None:
    with QueuedInferenceServer(("only turn",)) as server:
        assert _post_turn(server.port, "start")[0] == 200

    assert server.exhausted_requests == 0


def test_a_scripted_status_fails_only_that_turn() -> None:
    """An enqueued status drives a provider outage the agent must survive."""
    with QueuedInferenceServer((503, "recovered")) as server:
        failed_status, _body = _post_turn(server.port, "start")
        served_status, served = _post_turn(server.port, "retry")

    assert failed_status == 503
    assert served_status == 200
    assert b"recovered" in served
    assert server.exhausted_requests == 0


def test_the_script_reports_when_it_has_been_consumed() -> None:
    with QueuedInferenceServer(("first", "second")) as server:
        assert not server.first_response_sent.is_set()

        assert _post_turn(server.port, "start")[0] == 200
        assert server.first_response_sent.wait(RUNTIME_OBSERVATION_BUDGET_SECONDS)
        assert not server.all_scripted_responses_sent.is_set()

        assert _post_turn(server.port, "again")[0] == 200
        assert server.all_scripted_responses_sent.wait(
            RUNTIME_OBSERVATION_BUDGET_SECONDS
        )

        # A turn enqueued afterwards re-opens the wait, so a reader that was
        # about to observe a finished Run observes the one still to come.
        server.enqueue_response("third")
        assert not server.all_scripted_responses_sent.is_set()

        assert _post_turn(server.port, "once more")[0] == 200
        assert server.all_scripted_responses_sent.wait(
            RUNTIME_OBSERVATION_BUDGET_SECONDS
        )

    assert server.request_count == 3
    assert server.exhausted_requests == 0


@pytest.mark.parametrize(
    "refused_turn", [400, queued_inference.ProviderRefusal(400, {"error": {}})]
)
def test_a_script_that_ends_in_a_refusal_is_consumed(
    refused_turn: int | queued_inference.ProviderRefusal,
) -> None:
    """A refusal spends its turn, so a driver must not wait for another."""
    with QueuedInferenceServer(("first", refused_turn)) as server:
        assert _post_turn(server.port, "start")[0] == 200
        assert not server.all_scripted_responses_sent.is_set()

        assert _post_turn(server.port, "again")[0] == 400
        assert server.all_scripted_responses_sent.wait(
            RUNTIME_OBSERVATION_BUDGET_SECONDS
        )


@pytest.mark.anyio
async def test_awaiting_the_consumed_script_returns_once_the_last_turn_is_served() -> (
    None
):
    """The edge a driver orders its stimulus against.

    An interaction answered before the parking turn is admitted joins that
    turn's inbox instead of waking the one after it, and the script then runs a
    program one position early. Waiting on the served turn removes that race,
    because a Step reserves its inbox before the request that serves it.
    """
    with QueuedInferenceServer(("only turn",)) as server:
        assert _post_turn(server.port, "start")[0] == 200

        await server.await_script_consumed(RUNTIME_OBSERVATION_BUDGET_SECONDS)

    assert server.request_count == 1
    assert server.exhausted_requests == 0


@pytest.mark.anyio
async def test_awaiting_an_unreached_turn_names_what_is_still_unserved() -> None:
    with QueuedInferenceServer(("never reached",)) as server:
        with pytest.raises(AssertionError) as refusal:
            await server.await_script_consumed(_UNREACHED_TURN_CEILING_SECONDS)

    assert "was not consumed" in str(refusal.value)
    assert "unserved=1" in str(refusal.value)
    assert server.request_count == 0
    assert server.exhausted_requests == 0


def test_stalled_server_keeps_ownership_while_the_os_selects_its_port(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as occupied:
        occupied.bind(("127.0.0.1", 0))
        occupied.listen()
        occupied_port = int(occupied.getsockname()[1])
        monkeypatch.setattr(
            queued_inference, "reserve_local_port", lambda: occupied_port
        )
        with queued_inference.StalledInferenceServer() as server:
            assert server.port != occupied_port
            with socket.create_connection(("127.0.0.1", server.port)) as client:
                client.sendall(
                    b"POST /v1/chat/completions HTTP/1.1\r\n"
                    b"Host: 127.0.0.1\r\nContent-Length: 2\r\n\r\n{}"
                )
                assert server.request_started.wait(RUNTIME_OBSERVATION_BUDGET_SECONDS)


_CODE_TOOL: dict[str, object] = {
    "type": "function",
    "function": {"name": "code", "parameters": {"type": "object"}},
}


def _post_call_result(port: int, code: str) -> tuple[int, bytes]:
    """The request a native inference sends once its code call has a result."""

    payload: dict[str, object] = {
        "messages": [
            {"role": "user", "content": "start"},
            {
                "role": "assistant",
                "content": "Writing the report.",
                "tool_calls": [
                    {
                        "id": "call-1",
                        "type": "function",
                        "function": {
                            "name": "code",
                            "arguments": json.dumps({"code": code}),
                        },
                    }
                ],
            },
            {"role": "tool", "tool_call_id": "call-1", "content": "succeeded"},
        ],
        "model": "fake",
        "tools": [_CODE_TOOL],
    }
    response = httpx.post(
        f"http://127.0.0.1:{port}/v1/chat/completions",
        json=payload,
        timeout=RUNTIME_OBSERVATION_BUDGET_SECONDS,
    )
    return response.status_code, response.content


def test_a_native_report_ends_with_its_value_not_a_return() -> None:
    """A CodeRun has no `me.step` and compiles no top-level `return`."""

    native_code = queued_inference.written_report_return()

    assert "me.step" not in native_code
    assert queued_inference.NATIVE_REPORT_FILE_NAME in native_code
    module = ast.parse(native_code)
    assert not any(isinstance(node, ast.Return) for node in ast.walk(module))
    last = module.body[-1]
    assert isinstance(last, ast.Expr)
    assert isinstance(last.value, ast.Constant)
    assert last.value.value is True


def test_the_result_of_a_native_report_ends_the_inference_off_the_script() -> None:
    """Where a Step's `return` ended its Run, a reply without a call ends it."""

    report = queued_inference.written_report_return()
    with QueuedInferenceServer(()) as server:
        status, body = _post_call_result(server.port, report)

    assert status == 200
    first = json.loads(body.split(b"\n", 1)[0].removeprefix(b"data: "))
    delta = first["choices"][0]["delta"]
    assert delta["content"] == queued_inference.NATIVE_REPORT_RETURN_REPLY
    assert not delta.get("tool_calls")
    assert server.exhausted_requests == 0


@pytest.mark.parametrize(
    ("beside", "answered_off_the_script"),
    [
        ([], True),
        ([{"code_run_settled": "r_other"}], False),
        ([{"message_id": "m_1", "channel_id": "c_1"}], False),
    ],
    ids=["the-report-alone", "beside-other-code", "beside-a-message"],
)
def test_a_report_ending_after_its_window_spends_no_turn_of_another_agent(
    beside: list[dict[str, object]], answered_off_the_script: bool
) -> None:
    """On a slow machine its Agent asks once more, whenever the code ends."""

    report = queued_inference.written_report_return()
    current: dict[str, object] = {"code_run_settled": "r_report"}
    if beside:
        current["claimed"] = beside
    prompt = (
        f"[Tail]\n[e_1 code]\nr_report\n{report}\n\n"
        "[e_2 code]\nr_other\nprint(1)\n\n"
        f"[Input]\n{json.dumps(current)}"
    )
    with QueuedInferenceServer(("for another Agent",)) as server:
        status, _ = _post_turn(server.port, prompt)
        assert status == 200
        assert server.unserved_turns == (1 if answered_off_the_script else 0)


@pytest.mark.parametrize(
    ("current", "noted"),
    [
        ({"opening": {"message_id": "m_1"}}, True),
        ({"input": {"kind": "work.idle_reminded"}}, True),
        (
            {
                "opening": {"message_id": "m_1"},
                "claimed": [{"input": {"kind": "work.idle_reminded"}}],
            },
            True,
        ),
        ({"call_settled": {"name": "email.connect"}}, False),
        ({"input": {"message_id": "m_3", "unreadable": "damaged"}}, False),
        (
            {
                "message_id": "m_2",
                "channel_id": "c_1",
                "claimed": [{"opening": {"message_id": "m_1"}}],
            },
            False,
        ),
    ],
    ids=[
        "opening",
        "reminder",
        "both",
        "another-kind",
        "unreadable",
        "beside-a-message",
    ],
)
def test_what_a_script_notes_alone_spends_none_of_its_turns(
    current: dict[str, object], noted: bool
) -> None:
    """Whether it came by itself or beside a message is decided by time."""

    with QueuedInferenceServer(("for the message",)) as server:
        server.note_alone("opening", "work.idle_reminded")
        status, _ = _post_turn(server.port, f"[Input]\n{json.dumps(current)}")
        assert status == 200
        assert server.unserved_turns == (1 if noted else 0)


def _stated(turn: ExecutePythonTurn) -> dict[str, object]:
    """The arguments the product reads in the call a scripted turn is sent as."""

    with QueuedInferenceServer((turn,)) as server:
        status, body = _post_turn(server.port, "start", tools=(_CODE_TOOL,))
    assert status == 200
    calls = [
        call
        for line in body.splitlines()
        if line.startswith(b"data: {")
        for choice in json.loads(line.removeprefix(b"data: "))["choices"]
        for call in choice["delta"].get("tool_calls") or ()
    ]
    return json.loads("".join(call["function"]["arguments"] for call in calls))


def _stated_wait(turn: ExecutePythonTurn) -> object:
    return _stated(turn).get("wait")


def test_code_that_is_completed_later_is_the_code_the_call_states() -> None:
    turn = code_tool_turn("Ask.", "ask(NAME)", background=True, title="Ask")

    assert _stated(turn.replacing("NAME", "'one'")) == {
        "code": "ask('one')",
        "wait": 0,
        "title": "Ask",
    }


def test_a_program_is_waited_for_unless_the_script_says_otherwise() -> None:
    report = queued_inference.return_expression("1")

    assert _stated_wait(execute_python_turn("Bind.", "x = 1")) == (
        WAIT_FOR_RESULT_SECONDS
    )
    assert _stated_wait(code_tool_turn("Bind.", "x = 1", wait=5)) == 5
    assert _stated_wait(code_tool_turn("Bind.", "x = 1", background=True)) == 0
    assert _stated_wait(execute_python_turn("Report.", report)) == (
        WAIT_FOR_RESULT_SECONDS
    )
    # This one keeps the window of the product.
    assert _stated_wait(code_tool_turn("Bind.", "x = 1", default_window=True)) is None
