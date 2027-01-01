"""A scripted inference server: one enqueued response per agent turn.

An agent's own posted message remains mailbox context but does not wake the
posting Run. A `send()` followed by `suspend()` waits for a different eligible
wake; its own echo can join that later Step's input. Budget scripted turns for
actual external deliveries and declared wakes, not for an own echo alone.

Being cut off is a failure here rather than a silent truncation. A test whose
assertions happen to land before the refused turn will otherwise pass while its
agent never finished, and go red later for reasons that look random.

An admitted Step reserves every eligible pending delivery at once. An operator
answer committed before that Step is admitted joins that same inbox. A driver
that needs separate parking and answering Steps must order itself against the
Run rather than against wall clock:
serve the parking turn first with `await_script_consumed`, then `enqueue_response`
what the answer should wake, then answer. A Step reserves its inbox when it
starts, which is before the provider request that serves it, so an answer
committed after that request cannot reach the parked Step.

This module is the only implementation of that endpoint. Callers reach it
through `scripted_inference`, which also points the instance at it: a server
nobody configured a provider for answers no requests, and a provider configured
against a server nobody started is a connection refused. A test that must
subclass the server -- to act in the window it holds a request open -- pairs the
two itself with `configure_local_provider`. A worker lane keeps one server for
every test its Host serves, writes its models once before that Host starts, and
starts each test's script with `load`.
"""

from __future__ import annotations

import ast
import json
import re
import socket
import threading
import time
from collections import deque
from collections.abc import AsyncIterator, Mapping, Sequence
from contextlib import asynccontextmanager
from dataclasses import dataclass, field, replace
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from uuid import uuid4

import anyio
import pytest
from perdura.app.application_boundary import (
    BoundaryCallContext,
    BoundarySourcePlane,
    BoundaryTraceContext,
    MutationCallContext,
)
from perdura.app.code_run_submission import MAX_CODE_WAIT_SECONDS
from perdura.app.provider_configuration import ProviderSetRequest
from perdura.bootstrap.settings_command import open_settings_command
from perdura.contracts.config.models import ModelEntryPatch
from perdura.infra.setup.constants import (
    SETUP_PROVIDER_TEST_INSTRUCTIONS,
)
from perdura.primitive.idempotency import IdempotencyKey
from perdura.primitive.identities import MessageId, PrincipalId, RequestId
from returns.result import Failure

from helpers.context_view import ContextView
from helpers.runtime_budgets import RUNTIME_OBSERVATION_BUDGET_SECONDS
from helpers.slow_machine import starting_late
from tools.perdura_development.scripts.validation.local_launch_contract import (
    LaunchEffect,
    local_launch_effect,
)

SCRIPTED_MODEL_ID = "fake-model"
SCRIPTED_PROVIDER_API_KEY = "local-test-key"  # pragma: allowlist secret
# A Chat request addressed under this route is answered as one JSON completion,
# the reply a model configured with `stream=False` expects. The route is part of
# that model's `api_base`, so one server answers a streamed and an unstreamed
# model side by side.
UNSTREAMED_ROUTE = "/unstreamed"


@dataclass(frozen=True)
class ExecutePythonTurn:
    """One scripted Agent turn as a native execute_python call.

    `summary` is the assistant text beside the call. `code` is the complete
    executable body. This helper does not parse XML or markdown fences.
    """

    summary: str
    code: str
    # What the call states beside its code, such as how long it waits.
    options: Mapping[str, object] = field(default_factory=dict)
    # The exact text of a call no code tool would write, sent instead of both.
    raw_arguments: str | None = None
    opening_reference: bool = False
    # For a test of the window itself: the call reaches the product as written.
    default_window: bool = False

    def replace(self, old: str, new: str, count: int = -1) -> ExecutePythonTurn:
        """Return a copy whose code has one substring replaced."""

        return replace(self, code=self.code.replace(old, new, count))

    def replacing(self, old: str, new: str) -> ExecutePythonTurn:
        """Return a copy whose code has one substring replaced."""

        return self.replace(old, new)

    @property
    def arguments(self) -> str:
        """The arguments of the call, with the code as it is now."""

        if self.raw_arguments is not None:
            return self.raw_arguments
        return json.dumps({"code": self.code, **self.options})


_OPENING_REFERENCE_SLOT = "refs=[opening_request]"


def execute_python_turn(
    summary: str, code: str, *, opening_reference: bool = False
) -> ExecutePythonTurn:
    """Build one scripted turn; optionally cite the actual opening Message.

    Tests explicitly mark that citation as `refs=[opening_request]`; native
    code receives the Message identity in the model's opening input.
    """

    if not summary.strip():
        raise ValueError("execute_python_turn: summary must be non-empty")
    if not code.strip():
        raise ValueError("execute_python_turn: code must be non-empty")
    if opening_reference:
        if _OPENING_REFERENCE_SLOT not in code:
            raise ValueError("opening_reference requires an opening_request citation")
    return ExecutePythonTurn(
        summary=summary, code=code, opening_reference=opening_reference
    )


def opening_work_reference(state: ContextView) -> MessageId:
    """The exact opening citation used in the Context's first execution.

    It is the input its first inference read, which may be the creation Message.
    """

    message_id = state.inferences[0].origin.input_message_id
    assert message_id is not None and state.opened_with(message_id)
    return message_id


def code_tool_turn(
    summary: str,
    code: str,
    *,
    background: bool = False,
    wait: float | None = None,
    notify: str | None = None,
    title: str | None = None,
    cancel: tuple[str, ...] = (),
    default_window: bool = False,
) -> ExecutePythonTurn:
    """One native code call that also states the code tool's window options.

    ``cancel`` names the CodeRuns the call cancels before its code runs.
    ``default_window`` leaves the wait unstated, so the product's own applies.
    """

    turn = execute_python_turn(summary, code)
    options: dict[str, object] = {}
    if background:
        options["wait"] = 0
    elif wait is not None:
        options["wait"] = wait
    if notify is not None:
        options["notify"] = notify
    if title is not None:
        options["title"] = title
    if cancel:
        options["cancel"] = list(cancel)
    return ExecutePythonTurn(
        summary=turn.summary,
        code=turn.code,
        options=options,
        default_window=default_window,
    )


# The wait of a code call whose next scripted turn reads its result. After a
# shorter window the inference goes on, and that turn's code runs beside code
# it was written to follow. The product admits no longer wait than this one.
WAIT_FOR_RESULT_SECONDS = MAX_CODE_WAIT_SECONDS

STEP_REPORT_FILE_PREFIX = "step-report-"
# The native report file: a CodeRun knows no number of its own to name it by.
NATIVE_REPORT_FILE_NAME = f"{STEP_REPORT_FILE_PREFIX}latest.json"
# Marks the end of a native script that reports or reads its final value.
# The scripted server answers this code's result with a reply that calls no
# tool, which ends the inference where a Step's `return` ended its Run.
NATIVE_REPORT_RETURN_MARKER = "perdura-test: report returned"
NATIVE_REPORT_RETURN_REPLY = "The report is written."


@local_launch_effect(
    LaunchEffect.DATA_ONLY,
    reason="The emitted result expression is restricted to a Python name or a literal value and contains no process or dependency acquisition.",
)
def return_expression(expression: str | None = None) -> str:
    """Read a bound name or literal as the final value of a scripted execution.

    A CodeRun records its final expression, and the script ends the inference
    when that result arrives.
    """

    if expression is not None:
        expression = expression.strip()
        parsed = ast.parse(expression, mode="eval").body
        if not isinstance(parsed, ast.Name):
            ast.literal_eval(parsed)
    value = "None" if expression is None else expression
    return f"{value}  # {NATIVE_REPORT_RETURN_MARKER}"


def _waiting_for_its_result(arguments: str) -> str:
    """The arguments of a call that ends with its code, unless it states a wait."""

    try:
        stated = json.loads(arguments)
    except ValueError:
        # A call that is malformed on purpose.
        return arguments
    if not isinstance(stated, dict) or {"wait", "background"} & stated.keys():
        return arguments
    return json.dumps({**stated, "wait": WAIT_FOR_RESULT_SECONDS})


def step_report_file_name(step_index: int) -> str:
    """The name of a report in a retained Step-format fixture."""

    return f"{STEP_REPORT_FILE_PREFIX}{step_index}.json"


@local_launch_effect(
    LaunchEffect.DATA_ONLY,
    reason="This producer emits JSON file-writing and a constant return; its name argument is validated as a binding identifier and its return value as bool or None, never caller-supplied executable code.",
)
def written_report_return(
    name: str = "report", *, return_value: bool | None = True
) -> str:
    """Write `name` as JSON and record the selected constant as the final value.

    The latest report replaces the previous file under `me.agentdir`, and the
    scripted server ends the inference once it reads the CodeRun's result.
    """

    if not name.isidentifier():
        raise ValueError("written_report_return: name must be a binding identifier")
    if return_value is not None and not isinstance(return_value, bool):
        raise ValueError("written_report_return: return_value must be bool or None")

    # One return statement, so the launch check reads the program as one string
    # that callers can prepend their own literal to.
    return (
        "import json\n"
        "from pathlib import Path\n"
        f'(Path(me.agentdir) / "{NATIVE_REPORT_FILE_NAME}")'
        f'.write_text(json.dumps({name}), encoding="utf-8")\n'
        f"{return_value!r}  # {NATIVE_REPORT_RETURN_MARKER}\n"
    )


@local_launch_effect(
    LaunchEffect.DATA_ONLY,
    reason="Wrap only written_report_return's validated binding-name JSON report writer in one execute_python turn; no caller-supplied code is forwarded.",
)
def written_report_turn(name: str = "report") -> ExecutePythonTurn:
    """A Step of its own that writes the report an earlier Step bound and returns.

    For a Task whose work Step shows or prints by nature: that Step's return
    would wait for its output, so it binds `name` and ends, and this Step,
    which produces no output, is the one that returns.
    """

    return execute_python_turn(
        "Recording the report and returning.", written_report_return(name)
    )


@dataclass(frozen=True)
class OutputLimitTurn:
    """One Responses or Chat reply cut off at the output budget.

    `arguments` is the raw function-call argument text. None means the reply
    carried no function call. On Responses, `reason` None omits
    `incomplete_details`; on Chat it defaults to `length`.
    """

    arguments: str | None
    reason: str | None = "max_output_tokens"
    prose: str = ""


@dataclass(frozen=True)
class ProviderRefusal:
    """One request refused the way a provider refuses it: a status and a JSON body.

    An integer turn sends the status with the HTTP server's own HTML page; this
    sends the body a provider's API sends, so a test can observe what the
    runtime does with the provider's own error.
    """

    status: int
    body: dict[str, object]
    location: str = ""  # Where a redirect status sends the client.


@dataclass(frozen=True)
class CutAfterUsageTurn:
    """One streamed Chat reply whose connection breaks after it stated its usage.

    The provider has measured the call, and the client has no answer from it.
    """

    input_tokens: int
    output_tokens: int


@dataclass(frozen=True)
class ItemCeilingTurn:
    """One Responses reply the provider stopped at the output-item ceiling.

    Each message is one completed message item. Each reasoning text is one
    reasoning item; an empty string is an item with no body. `code` is a
    parseable execute_python body the reply also carried.
    """

    messages: tuple[str, ...] = ("alpha paragraph", "beta paragraph")
    reasoning_texts: tuple[str, ...] = ("reasoning-body-not-a-message", "", "")
    code: str = 'return "should-not-run"\n'


@dataclass(frozen=True)
class SeveralCallsTurn:
    """One reply carrying several native execute_python calls.

    A route that ignores `parallel_tool_calls=false` answers this way. Each code
    is one call, in model order, with the id `several_calls_call_id(request, i)`.
    `repeat_first` surfaces the first call's `response.output_item.done` once
    more, at the next output index under the same call id, while the terminal
    snapshot lists it once (Responses route only).
    """

    summary: str
    codes: tuple[str, ...]
    repeat_first: bool = False


def several_calls_call_id(request_count: int, index: int) -> str:
    """The call id of a SeveralCallsTurn's call `index` on request `request_count`."""

    return f"call-{request_count}-{index}"


# One scripted turn: a native execute_python call, assistant text with no
# call (NO_CALL), an HTTP status to fail the request with so a test can
# drive a provider outage, a refusal carrying the provider's own body, a
# Responses reply cut off at the output budget, one stopped at the
# output-item ceiling, or one carrying several calls.
type ScriptedTurn = (
    ExecutePythonTurn
    | str
    | int
    | ProviderRefusal
    | OutputLimitTurn
    | CutAfterUsageTurn
    | ItemCeilingTurn
    | SeveralCallsTurn
)


def _several_calls_event_stream(
    turn: SeveralCallsTurn, *, request_count: int, tool: str
) -> bytes:
    """SSE for one completed Responses reply carrying several function calls."""

    items = [
        {
            "type": "function_call",
            "id": f"fc-{request_count}-{index}",
            "call_id": several_calls_call_id(request_count, index),
            "name": tool,
            "arguments": json.dumps({"code": code}),
            "status": "completed",
        }
        for index, code in enumerate(turn.codes)
    ]
    streamed = [*items, items[0]] if turn.repeat_first else items
    response: dict[str, object] = {
        "id": f"resp-{request_count}",
        "created_at": 1,
        "model": SCRIPTED_MODEL_ID,
        "object": "response",
        "output": items,
        "parallel_tool_calls": True,
        "tool_choice": None,
        "tools": [],
        "status": "completed",
        "usage": {
            "input_tokens": 10,
            "input_tokens_details": {"cache_write_tokens": 0, "cached_tokens": 0},
            "output_tokens": 5,
            "output_tokens_details": {"reasoning_tokens": 0},
            "total_tokens": 15,
        },
    }
    events: list[dict[str, object]] = [
        {
            "type": "response.output_text.delta",
            "content_index": 0,
            "delta": turn.summary,
            "item_id": "msg-1",
            "logprobs": [],
            "output_index": 0,
            "sequence_number": 1,
        }
    ]
    events.extend(
        {
            "type": "response.output_item.done",
            "output_index": index,
            "sequence_number": index + 2,
            "item": item,
        }
        for index, item in enumerate(streamed)
    )
    events.append(
        {
            "type": "response.completed",
            "response": response,
            "sequence_number": len(streamed) + 2,
        }
    )
    payload = "".join(f"data: {json.dumps(event)}\n\n" for event in events)
    return f"{payload}data: [DONE]\n\n".encode()


def _chat_output_limit_reply(
    turn: OutputLimitTurn, *, request_count: int, streamed: bool, tool: str
) -> tuple[bytes, str]:
    calls = (
        []
        if turn.arguments is None
        else [
            {
                "index": 0,
                "id": f"call-{request_count}",
                "type": "function",
                "function": {"name": tool, "arguments": turn.arguments},
            }
        ]
    )
    message = {"role": "assistant", "content": turn.prose, "tool_calls": calls}
    choice = {"index": 0, "finish_reason": turn.reason or "length"}
    payload = {
        "id": f"chatcmpl-{request_count}",
        "object": "chat.completion",
        "created": 1,
        "model": SCRIPTED_MODEL_ID,
        "choices": [{**choice, "message": message}],
        "usage": {"prompt_tokens": 10, "completion_tokens": 5, "total_tokens": 15},
    }
    if not streamed:
        return json.dumps(payload).encode(), "application/json"
    payload["object"] = "chat.completion.chunk"
    payload["choices"] = [{**choice, "delta": message}]
    return (
        f"data: {json.dumps(payload)}\n\ndata: [DONE]\n\n".encode(),
        "text/event-stream",
    )


def _output_limit_event_stream(
    turn: OutputLimitTurn, *, request_count: int, tool: str
) -> bytes:
    """SSE for one incomplete Responses reply, including a cut-off call."""

    item = None
    if turn.arguments is not None:
        item = {
            "type": "function_call",
            "id": f"fc-{request_count}",
            "call_id": f"call-{request_count}",
            "name": tool,
            "arguments": turn.arguments,
        }
    response: dict[str, object] = {
        "id": f"resp-{request_count}",
        "created_at": 1,
        "model": SCRIPTED_MODEL_ID,
        "object": "response",
        "output": [item] if item is not None else [],
        "parallel_tool_calls": False,
        "tool_choice": "auto",
        "tools": [],
        "status": "incomplete",
        "usage": {
            "input_tokens": 10,
            "input_tokens_details": {
                "cache_write_tokens": 0,
                "cached_tokens": 0,
            },
            "output_tokens": 5,
            "output_tokens_details": {"reasoning_tokens": 0},
            "total_tokens": 15,
        },
    }
    if turn.reason is not None:
        response["incomplete_details"] = {"reason": turn.reason}
    events: list[dict[str, object]] = []
    if turn.prose:
        events.append(
            {
                "type": "response.output_text.delta",
                "content_index": 0,
                "delta": turn.prose,
                "item_id": "msg-1",
                "logprobs": [],
                "output_index": 0,
                "sequence_number": 1,
            }
        )
    if item is not None:
        events.append(
            {
                "type": "response.output_item.done",
                "output_index": 0,
                "sequence_number": 2,
                "item": item,
            }
        )
    events.append(
        {
            "type": "response.incomplete",
            "response": response,
            "sequence_number": 3,
        }
    )
    payload = "".join(f"data: {json.dumps(event)}\n\n" for event in events)
    return f"{payload}data: [DONE]\n\n".encode()


def _item_ceiling_event_stream(turn: ItemCeilingTurn, *, request_count: int) -> bytes:
    """SSE for one incomplete Responses reply stopped at max_messages."""

    items: list[dict[str, object]] = []
    for index, text in enumerate(turn.reasoning_texts):
        reasoning: dict[str, object] = {
            "type": "reasoning",
            "id": f"rs-{request_count}-{index}",
            "summary": [],
            "encrypted_content": f"enc-ceiling-{request_count}-{index}",
        }
        if text:
            reasoning["content"] = [{"type": "reasoning_text", "text": text}]
        items.append(reasoning)
    for index, text in enumerate(turn.messages):
        items.append(
            {
                "type": "message",
                "id": f"msg-{request_count}-{index}",
                "role": "assistant",
                "status": "completed",
                "content": [
                    {"type": "output_text", "text": text, "annotations": []},
                ],
            }
        )
    if turn.code:
        items.append(
            {
                "type": "function_call",
                "id": f"fc-{request_count}",
                "call_id": f"call-{request_count}",
                "name": "execute_python",
                "arguments": json.dumps({"code": turn.code}),
            }
        )
    response: dict[str, object] = {
        "id": f"resp-{request_count}",
        "created_at": 1,
        "model": SCRIPTED_MODEL_ID,
        "object": "response",
        "output": items,
        "parallel_tool_calls": False,
        "tool_choice": "auto",
        "tools": [],
        "status": "incomplete",
        "incomplete_details": {"reason": "max_messages"},
        "usage": {
            "input_tokens": 11,
            "output_tokens": 7,
            "total_tokens": 18,
            "output_tokens_details": {"reasoning_tokens": 4},
        },
    }
    events: list[dict[str, object]] = [
        {
            "type": "response.output_item.done",
            "output_index": index,
            "sequence_number": index + 1,
            "item": item,
        }
        for index, item in enumerate(items)
    ]
    events.append(
        {
            "type": "response.incomplete",
            "response": response,
            "sequence_number": len(items) + 1,
        }
    )
    payload = "".join(f"data: {json.dumps(event)}\n\n" for event in events)
    return f"{payload}data: [DONE]\n\n".encode()


@dataclass(frozen=True)
class ProviderRequest:
    """One inference request as its handler thread received it."""

    payload: object
    connection: socket.socket


def reserve_local_port() -> int:
    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as sock:
        sock.bind(("127.0.0.1", 0))
        return int(sock.getsockname()[1])


_LAST_OBSERVATION_CHARACTERS = 600
_SCRIPT_CONSUMED_TIMEOUT_SECONDS = RUNTIME_OBSERVATION_BUDGET_SECONDS


def _describe_last_message(payload: object) -> str:
    """The final message of the turn being refused.

    Running out of scripted turns is a fact about the *previous* turn: the agent
    needed one more than the script allows. That last message is the error it
    raised, and it is the one place the reason survives -- the runtime's own log
    renders the conversation as `<N messages>`.

    The message of a new inference opens with its history and ends with the
    `[Input]` that woke it, so both ends are kept.
    """
    if not isinstance(payload, dict):
        return "<a request body that is not an object>"
    messages = payload.get("messages")
    if not isinstance(messages, list) or not messages:
        return "<a request carrying no messages>"
    last = messages[-1]
    if not isinstance(last, dict):
        return "<a final message that is not an object>"
    content = last.get("content")
    text = content if isinstance(content, str) else json.dumps(content)
    if len(text) <= _LAST_OBSERVATION_CHARACTERS:
        return f"[{last.get('role')}] {text}"
    _, marker, woken_by = text.rpartition("[Input]")
    reason = f" {marker}{woken_by[:_LAST_OBSERVATION_CHARACTERS]}" if marker else ""
    return f"[{last.get('role')}] {text[:_LAST_OBSERVATION_CHARACTERS]}...{reason}"


def input_text(payload: object) -> str:
    """What a request asks the model to answer, JSON-escaped.

    That is the `[Input]` of the newest user message carrying one, which later
    requests of the same inference repeat ahead of their results, followed by
    what that input names: the entry of each Message it gives by id, and the
    instructions when the Context has just opened. The rest of the history is
    left out: it shows earlier inputs and what arrived since. A later request
    also carries the tool results it newly asks about, and not the code that
    produced them. A request with no `[Input]` asks with its newest user
    message.
    """

    asked = _prompt_texts(payload, ("user",))
    for text in reversed(asked):
        _, marker, woken_by = text.rpartition("[Input]\n")
        if marker:
            named = _named_entries("\n\n".join(asked), woken_by)
            answered = (woken_by, *named, *_new_results(payload))
            return json.dumps("\n\n".join(answered), ensure_ascii=False)
    return json.dumps(asked[-1] if asked else "", ensure_ascii=False)


def request_text(payload: object) -> str:
    """All that the messages of a request show the model, in the order sent."""

    roles = ("system", "developer", "user", "assistant", "tool")
    return "\n\n".join(_prompt_texts(payload, roles))


def _new_results(payload: object) -> list[str]:
    """The tool results a request ends with, which no answer has seen yet."""

    if not isinstance(payload, dict):
        return []
    messages = payload.get("messages")
    if not isinstance(messages, list):
        messages = payload.get("input")
    if not isinstance(messages, list):
        return []
    results: list[str] = []
    for message in reversed(messages):
        if not isinstance(message, dict):
            break
        if message.get("role") == "tool":
            result = message.get("content")
        elif message.get("type") == "function_call_output":
            result = message.get("output")
        else:
            break
        results.append(result if isinstance(result, str) else json.dumps(result))
    return results[::-1]


def _prompt_texts(
    payload: object, roles: tuple[str, ...] = ("system", "developer", "user")
) -> list[str]:
    """The text of each message of a request in these roles, in order."""

    if not isinstance(payload, dict):
        return []
    messages = payload.get("messages")
    if not isinstance(messages, list):
        messages = payload.get("input")
    if not isinstance(messages, list):
        return []
    texts: list[str] = []
    for message in messages:
        if not isinstance(message, dict) or message.get("role") not in roles:
            continue
        content = message.get("content")
        if isinstance(content, str):
            texts.append(content)
        elif isinstance(content, list):
            texts.append(
                "\n".join(
                    part["text"]
                    for part in content
                    if isinstance(part, dict) and isinstance(part.get("text"), str)
                )
            )
    return texts


_ENTRY_HEADER = re.compile(r"^\[[^\]\n]*\]", re.MULTILINE)


def shown_state(payload: object) -> str:
    """Read the latest row for each id from the snapshot and its updates."""

    rows: dict[str, str] = {}
    for message in _prompt_texts(payload, ("user",)):
        for section in message.split("[Current state]\n")[1:]:
            body = section.split("\n\n[", 1)[0]
            for row in re.split(
                r"\n(?=\[[^\]\n]+\]|[^\n]+ withdrawn$)", body, flags=re.MULTILINE
            ):
                if row.startswith("["):
                    rows[row.partition("]")[0][1:]] = row
                elif row.endswith(" withdrawn"):
                    rows.pop(row.removesuffix(" withdrawn"), None)
    return "\n".join(rows.values())


def _named_entries(prompt: str, woken_by: str) -> list[str]:
    """The prompt's entries that hold what an `[Input]` names by reference."""

    try:
        current, _ = json.JSONDecoder().raw_decode(woken_by.lstrip())
    except ValueError:
        return []
    message_ids: set[str] = set()
    opening = False
    pending = [current]
    while pending:
        value = pending.pop()
        if isinstance(value, dict):
            opening = opening or "opening" in value
            if isinstance(value.get("message_id"), str):
                message_ids.add(value["message_id"])
            pending.extend(value.values())
        elif isinstance(value, list):
            pending.extend(value)
    return [
        f"{header}\n{body}"
        for header, body in _entries(prompt)
        if (opening and header.endswith(" instructions]"))
        or any(body.startswith(f"{message_id} ") for message_id in message_ids)
    ]


def _entries(prompt: str) -> list[tuple[str, str]]:
    """Each `[header]` of a prompt with the text under it."""

    starts = [header.start() for header in _ENTRY_HEADER.finditer(prompt)]
    entries: list[tuple[str, str]] = []
    for start, end in zip(starts, (*starts[1:], len(prompt)), strict=True):
        header, _, body = prompt[start:end].partition("\n")
        entries.append((header, body))
    return entries


def instructed_with(payload: object, instructions: str) -> bool:
    """Whether the asking Context's standing instructions start this way.

    This names the Context a request is from: its code and history may quote
    the instructions of others.
    """

    return any(
        header.endswith("instructions]") and body.startswith(instructions)
        for text in _prompt_texts(payload)
        for header, body in _entries(text)
    )


def is_setup_provider_test_request(payload: object) -> bool:
    if not isinstance(payload, dict):
        return False
    messages = payload.get("messages")
    first = messages[0] if isinstance(messages, list) and messages else None
    return isinstance(first, dict) and (
        first.get("content") == SETUP_PROVIDER_TEST_INSTRUCTIONS
    )


def _opening_reference_from_request(payload: object) -> str | None:
    """Read the opening Message id from the current native Provider input."""

    if not isinstance(payload, dict):
        return None
    messages = payload.get("messages")
    if not isinstance(messages, list):
        messages = payload.get("input")
    if not isinstance(messages, list):
        return None

    for message in reversed(messages):
        if not isinstance(message, dict) or message.get("role") != "user":
            continue
        content = message.get("content")
        if isinstance(content, str):
            texts = [content]
        elif isinstance(content, list):
            texts = [
                part["text"]
                for part in content
                if isinstance(part, dict) and isinstance(part.get("text"), str)
            ]
        else:
            continue
        for text in reversed(texts):
            _, marker, body = text.rpartition("[Input]\n")
            if not marker:
                continue
            try:
                current, _ = json.JSONDecoder().raw_decode(body.lstrip())
            except ValueError:
                return None
            if not isinstance(current, dict):
                return None
            opening = current.get("opening")
            if not isinstance(opening, dict):
                return None
            identity = opening.get("message_id")
            return identity if isinstance(identity, str) and identity else None
    return None


def _answers_a_report_return(payload: object) -> bool:
    """Whether a request's last message is the result of a native report call."""

    if not isinstance(payload, dict):
        return False
    chat = payload.get("messages")
    if isinstance(chat, list) and chat and isinstance(chat[-1], dict):
        answered = (
            chat[-1].get("tool_call_id") if chat[-1].get("role") == "tool" else None
        )
        calls = [
            (call.get("id"), call.get("function"))
            for message in chat
            if isinstance(message, dict)
            and isinstance(tool_calls := message.get("tool_calls"), list)
            for call in tool_calls
            if isinstance(call, dict)
        ]
        return answered is not None and any(
            call_id == answered
            and isinstance(function, dict)
            and NATIVE_REPORT_RETURN_MARKER in str(function.get("arguments"))
            for call_id, function in calls
        )
    items = payload.get("input")
    if isinstance(items, list) and items and isinstance(items[-1], dict):
        last = items[-1]
        if last.get("type") != "function_call_output":
            return False
        return any(
            isinstance(item, dict)
            and item.get("type") == "function_call"
            and item.get("call_id") == last.get("call_id")
            and NATIVE_REPORT_RETURN_MARKER in str(item.get("arguments"))
            for item in items
        )
    return False


def _wakes_for_reports_alone(payload: object) -> bool:
    """Whether a request only tells that report code ended after its window.

    Code still running when its window closes ends as an input of its own, at a
    time no script can place. The input names the CodeRun, and the CodeRun's
    code shows whether it was a report. A message read beside it keeps the
    request in the script: that one needs an answer of its own.
    """

    inputs = _new_inputs(payload)
    if not inputs:
        return False
    asked = _prompt_texts(payload, ("user",))
    reports = {
        body.partition("\n")[0]
        for header, body in _entries("\n\n".join(asked))
        if header.endswith(" code]") and NATIVE_REPORT_RETURN_MARKER in body
    }
    return all(item.get("code_run_settled") in reports for item in inputs)


def _new_inputs(payload: object) -> list[dict[str, object]]:
    """Each input a request brings: the one that leads it and those beside it.

    None for a request that goes on after a tool result.
    """

    asked = _prompt_texts(payload, ("user",))
    if not asked or not _ends_with_a_user_message(payload):
        return []
    _, _, woken_by = asked[-1].rpartition("[Input]\n")
    try:
        current, _ = json.JSONDecoder().raw_decode(woken_by.lstrip())
    except ValueError:
        return []
    if not isinstance(current, dict):
        return []
    return [current, *current.get("claimed", ())]


def _brought(payload: object) -> set[str]:
    """What a request brings, by the kind each input names.

    An input whose stored row does not read names no kind and stays an `input`.
    """

    return {
        str(fact["kind"])
        if isinstance(fact := item.get("input"), dict) and "kind" in fact
        else next(iter(item))
        for item in _new_inputs(payload)
    }


def _ends_with_a_user_message(payload: object) -> bool:
    if not isinstance(payload, dict):
        return False
    messages = payload.get("messages") or payload.get("input")
    return (
        isinstance(messages, list)
        and bool(messages)
        and isinstance(messages[-1], dict)
        and messages[-1].get("role") == "user"
    )


def requested_execute_python_tool(payload: object) -> bool:
    return _requested_python_tool(payload) == "execute_python"


def _requested_python_tool(payload: object) -> str | None:
    if not isinstance(payload, dict):
        return None
    raw_tools = payload.get("tools")
    if not isinstance(raw_tools, list):
        return None
    for raw_tool in raw_tools:
        if not isinstance(raw_tool, dict):
            continue
        function = raw_tool.get("function")
        name = (
            function.get("name") if isinstance(function, dict) else raw_tool.get("name")
        )
        if isinstance(name, str) and name in {"execute_python", "code"}:
            return name
    return None


class QueuedInferenceServer:
    """A provider that answers each request with the next turn of a script.

    A code call that states no wait is sent with the longest one, so a program
    has ended before the next turn is given and before its Run is.
    """

    def __init__(
        self,
        responses: Sequence[ScriptedTurn],
        *,
        measures_request_size: bool = False,
    ) -> None:
        # Off, every request reports 10 input tokens. On, it reports one token
        # per four request characters, so the context budget sees a prompt
        # that grows as its conversation grows.
        self.measures_request_size = measures_request_size
        self.cached_input_tokens: int | None = None
        self.request_count = 0
        self._request_observation_lock = threading.Lock()
        # Not `requests`: image and recording subclasses already own that name
        # for their own rows. A raw payload appended there hides their fields.
        self.received_payloads: list[object] = []
        # The same receipt as the payload and session identity, before response work.
        self.received_request_times: list[float] = []
        self.search_request_count = 0
        self.search_requests: list[dict[str, object]] = []
        self.search_authorizations: list[str] = []
        # Hosted-search requests refused before the fixture's own answer, in
        # order: a test that needs the upstream to refuse a search enqueues
        # the refusals here.
        self.search_refusals: deque[ProviderRefusal] = deque()
        # Counts requests that arrived with nothing left to answer them. A test
        # whose assertions pass while this is non-zero passed despite its agent
        # being cut off, which is worth being able to assert against.
        self.exhausted_requests = 0
        # The last message of each refused request: the observation the
        # agent asked one more turn about, usually the error its Step raised.
        # A failing test reports these, since the runtime itself only records
        # that the model request failed.
        self.refused_observations: list[str] = []
        # How many turns the current script held when it started.
        self.loaded_turns = len(responses)
        # A test that drives the agent from outside -- posting a message, then
        # reading what the run recorded -- has no run to await, so it needs the
        # server to say when the script has been consumed.
        self.first_response_sent = threading.Event()
        self.first_response_requested = threading.Event()
        self._first_response_released = threading.Event()
        self._first_response_released.set()
        self._first_response_lock = threading.Lock()
        self._first_scripted_response_claimed = False
        self.all_scripted_responses_sent = threading.Event()
        # The conversation identity each scripted request named, in the order
        # of `received_payloads`; None when a request named none.
        self.received_session_ids: list[str | None] = []
        self._responses: deque[ScriptedTurn] = deque(responses)
        self._marked_answers: list[tuple[str, ScriptedTurn]] = []
        self._marked_answers_lock = threading.Lock()
        self._noted_alone: frozenset[str] = frozenset()
        outer = self

        class Handler(BaseHTTPRequestHandler):
            def do_POST(self) -> None:
                length = int(self.headers.get("Content-Length", "0"))
                request_payload = json.loads(self.rfile.read(length))
                if self.path.rstrip("/").endswith("/responses") and any(
                    isinstance(tool, dict) and tool.get("type") == "web_search"
                    for tool in request_payload.get("tools", [])
                ):
                    outer.search_request_count += 1
                    outer.search_requests.append(request_payload)
                    outer.search_authorizations.append(
                        self.headers.get("Authorization", "")
                    )
                    if outer.search_refusals:
                        refusal = outer.search_refusals.popleft()
                        body = json.dumps(refusal.body).encode()
                        self.send_response(refusal.status)
                        self.send_header("Content-Type", "application/json")
                        self.send_header("Content-Length", str(len(body)))
                        self.end_headers()
                        self.wfile.write(body)
                        return
                    body = (
                        f"data: {json.dumps({'type': 'response.completed', 'response': {'output': [{'type': 'web_search_call', 'action': {'sources': [{'title': 'Fixture Search', 'url': 'https://search.example/result'}]}}]}})}\n\n"
                        "data: [DONE]\n\n"
                    ).encode()
                    self.send_response(200)
                    self.send_header("Content-Type", "text/event-stream")
                    self.send_header("Content-Length", str(len(body)))
                    self.end_headers()
                    self.wfile.write(body)
                    return
                if (
                    self.path.rstrip("/").endswith("/chat/completions")
                    and "web_search_options" in request_payload
                ):
                    # A Chat Completions server-side search, which reaches the
                    # same endpoint the Agent's own turns do and would
                    # otherwise be counted as one of them. Answered without
                    # citations: this fixture serves no search, and a
                    # citation-free response is exactly how a deployment that
                    # does not implement the option answers. The executor
                    # raises its retryable provider error on that, so
                    # `web.search` still fails -- it now fails after asking
                    # rather than before, which is what declaring a
                    # provider-native route for this capability changed.
                    outer.search_request_count += 1
                    outer.search_requests.append(request_payload)
                    outer.search_authorizations.append(
                        self.headers.get("Authorization", "")
                    )
                    body = (
                        "data: "
                        + json.dumps(
                            {"choices": [{"delta": {"content": "no search performed"}}]}
                        )
                        + "\n\ndata: [DONE]\n\n"
                    ).encode()
                    self.send_response(200)
                    self.send_header("Content-Type", "text/event-stream")
                    self.send_header("Content-Length", str(len(body)))
                    self.end_headers()
                    self.wfile.write(body)
                    return
                with outer._request_observation_lock:
                    outer.request_count += 1
                    outer.received_payloads.append(request_payload)
                    outer.received_request_times.append(time.time())
                    outer.received_session_ids.append(self.headers.get("session_id"))
                answered_outside_the_script = outer._answer_outside_the_script(
                    ProviderRequest(payload=request_payload, connection=self.connection)
                )
                if answered_outside_the_script is None and not outer._responses:
                    # An exhausted queue means this test asked for more inference
                    # turns than it enqueued. That is a fixture error, not the
                    # transient outage a 500 claims -- and the runtime believes
                    # the claim: a 500 maps to UNAVAILABLE, which the retry
                    # policy treats as retryable, so it backs off ten times
                    # (2+4+8+16+32+60*4 = ~300s) against a server that cannot
                    # recover. Tests then passed while sleeping five minutes.
                    # 400 with a real error body is what a provider sends for a
                    # request it will not serve, and it is not retried.
                    outer.exhausted_requests += 1
                    observation = _describe_last_message(request_payload)
                    outer.refused_observations.append(observation)
                    body = json.dumps(
                        {
                            "error": {
                                "message": (
                                    "test inference response queue exhausted; "
                                    f"request {outer.request_count} has no "
                                    "enqueued response; the agent asked for this "
                                    f"turn after observing {observation}"
                                ),
                                "type": "invalid_request_error",
                                "code": "queue_exhausted",
                            }
                        }
                    ).encode()
                    self.send_response(400)
                    self.send_header("Content-Type", "application/json")
                    self.send_header("Content-Length", str(len(body)))
                    self.end_headers()
                    self.wfile.write(body)
                    return
                first_scripted = False
                if answered_outside_the_script is None:
                    with outer._first_response_lock:
                        if not outer._first_scripted_response_claimed:
                            outer._first_scripted_response_claimed = True
                            first_scripted = True
                if first_scripted:
                    outer.first_response_requested.set()
                    if not outer._first_response_released.wait(
                        _SCRIPT_CONSUMED_TIMEOUT_SECONDS
                    ):
                        self.send_error(
                            400, "fixture did not release its first response"
                        )
                        return
                content = (
                    outer._select_response()
                    if answered_outside_the_script is None
                    else answered_outside_the_script
                )
                if isinstance(content, int):
                    self.send_error(content, "test provider failure")
                    if not outer._responses:
                        outer.all_scripted_responses_sent.set()
                    return
                if isinstance(content, ProviderRefusal):
                    body = json.dumps(content.body).encode()
                    self.send_response(content.status)
                    if content.location:
                        self.send_header("Location", content.location)
                    self.send_header("Content-Type", "application/json")
                    self.send_header("Content-Length", str(len(body)))
                    self.end_headers()
                    self.wfile.write(body)
                    if not outer._responses:
                        outer.all_scripted_responses_sent.set()
                    return
                if isinstance(content, CutAfterUsageTurn):
                    chunk = {
                        "id": f"chatcmpl-{outer.request_count}",
                        "object": "chat.completion.chunk",
                        "created": 1,
                        "model": SCRIPTED_MODEL_ID,
                        "choices": [],
                        "usage": {
                            "prompt_tokens": content.input_tokens,
                            "completion_tokens": content.output_tokens,
                            "total_tokens": content.input_tokens
                            + content.output_tokens,
                        },
                    }
                    body = f"data: {json.dumps(chunk)}\n\n".encode()
                    self.send_response(200)
                    self.send_header("Content-Type", "text/event-stream")
                    # More than is sent, so the client sees the reply break off.
                    self.send_header("Content-Length", str(len(body) + 1))
                    self.end_headers()
                    self.wfile.write(body)
                    self.close_connection = True
                    if not outer._responses:
                        outer.all_scripted_responses_sent.set()
                    return
                if isinstance(content, OutputLimitTurn):
                    if self.path.rstrip("/").endswith("/responses"):
                        body = _output_limit_event_stream(
                            content,
                            request_count=outer.request_count,
                            tool=_requested_python_tool(request_payload)
                            or "execute_python",
                        )
                        content_type = "text/event-stream"
                    else:
                        body, content_type = _chat_output_limit_reply(
                            content,
                            request_count=outer.request_count,
                            streamed=not self.path.startswith(f"{UNSTREAMED_ROUTE}/"),
                            tool=_requested_python_tool(request_payload)
                            or "execute_python",
                        )
                    self.send_response(200)
                    self.send_header("Content-Type", content_type)
                    self.send_header("Content-Length", str(len(body)))
                    self.end_headers()
                    self.wfile.write(body)
                    outer.first_response_sent.set()
                    if not outer._responses:
                        outer.all_scripted_responses_sent.set()
                    return
                if isinstance(content, ItemCeilingTurn):
                    if not self.path.rstrip("/").endswith("/responses"):
                        raise RuntimeError(
                            "ItemCeilingTurn is served only on the Responses route"
                        )
                    body = _item_ceiling_event_stream(
                        content, request_count=outer.request_count
                    )
                    self.send_response(200)
                    self.send_header("Content-Type", "text/event-stream")
                    self.send_header("Content-Length", str(len(body)))
                    self.end_headers()
                    self.wfile.write(body)
                    outer.first_response_sent.set()
                    if not outer._responses:
                        outer.all_scripted_responses_sent.set()
                    return
                if isinstance(content, ExecutePythonTurn) and content.opening_reference:
                    reference = _opening_reference_from_request(request_payload)
                    if reference is None:
                        outer.exhausted_requests += 1
                        outer.refused_observations.append(
                            "the opening Message was absent from the Provider input"
                        )
                        self.send_error(
                            400, "script requires an opening Message citation"
                        )
                        return
                    content = replace(
                        content,
                        code=content.code.replace(
                            _OPENING_REFERENCE_SLOT, f"refs=[{reference!r}]"
                        ),
                        opening_reference=False,
                    )
                raw_arguments = None
                if isinstance(content, ExecutePythonTurn):
                    raw_arguments = content.arguments
                    if _requested_python_tool(request_payload) == "code":
                        if not content.default_window:
                            raw_arguments = _waiting_for_its_result(raw_arguments)
                        code, raw_arguments = starting_late(content.code, raw_arguments)
                        content = replace(content, code=code)
                if isinstance(content, SeveralCallsTurn) and self.path.rstrip(
                    "/"
                ).endswith("/responses"):
                    body = _several_calls_event_stream(
                        content,
                        request_count=outer.request_count,
                        tool=_requested_python_tool(request_payload)
                        or "execute_python",
                    )
                    self.send_response(200)
                    self.send_header("Content-Type", "text/event-stream")
                    self.send_header("Content-Length", str(len(body)))
                    self.end_headers()
                    self.wfile.write(body)
                    outer.first_response_sent.set()
                    if not outer._responses:
                        outer.all_scripted_responses_sent.set()
                    return
                if isinstance(content, SeveralCallsTurn):
                    if content.repeat_first:
                        raise RuntimeError(
                            "SeveralCallsTurn.repeat_first is served only on the "
                            "Responses route"
                        )
                    chat_calls = [
                        (several_calls_call_id(outer.request_count, index), code)
                        for index, code in enumerate(content.codes)
                    ]
                    content = content.summary
                    native_parts: tuple[str, str] | None = None
                else:
                    native_parts = (
                        (content.summary, content.code)
                        if isinstance(content, ExecutePythonTurn)
                        else None
                    )
                    chat_calls = (
                        [(f"call-{outer.request_count}", native_parts[1])]
                        if native_parts is not None
                        else []
                    )
                python_tool = (
                    _requested_python_tool(request_payload) or "execute_python"
                )
                if self.path.rstrip("/").endswith("/responses"):
                    if native_parts is not None:
                        summary, code = native_parts
                        response = {
                            "id": f"resp-{outer.request_count}",
                            "created_at": 1,
                            "model": SCRIPTED_MODEL_ID,
                            "object": "response",
                            "output": [
                                {
                                    "type": "function_call",
                                    "id": f"call-{outer.request_count}",
                                    "call_id": f"call-{outer.request_count}",
                                    "name": python_tool,
                                    "arguments": raw_arguments
                                    if raw_arguments is not None
                                    else json.dumps({"code": code}),
                                    "status": "completed",
                                }
                            ],
                            "parallel_tool_calls": False,
                            "tool_choice": "auto",
                            "tools": request_payload.get("tools", []),
                            "status": "completed",
                            "usage": {
                                "input_tokens": outer.input_tokens(request_payload),
                                "input_tokens_details": {
                                    "cache_write_tokens": 0,
                                    "cached_tokens": 0,
                                },
                                "output_tokens": 5,
                                "output_tokens_details": {"reasoning_tokens": 0},
                                "total_tokens": 15,
                            },
                        }
                    else:
                        response = {
                            "id": f"resp-{outer.request_count}",
                            "created_at": 1,
                            "model": SCRIPTED_MODEL_ID,
                            "object": "response",
                            "output": [],
                            "parallel_tool_calls": False,
                            "tool_choice": "auto",
                            "tools": [],
                            "status": "completed",
                            "usage": {
                                "input_tokens": outer.input_tokens(request_payload),
                                "input_tokens_details": {
                                    "cache_write_tokens": 0,
                                    "cached_tokens": 0,
                                },
                                "output_tokens": 5,
                                "output_tokens_details": {"reasoning_tokens": 0},
                                "total_tokens": 15,
                            },
                        }
                    response_text = (
                        native_parts[0] if native_parts is not None else content
                    )
                    call_events: list[dict[str, object]] = []
                    if native_parts is not None:
                        item = response["output"][0]
                        call_events = [
                            {
                                "type": "response.output_item.added",
                                "output_index": 0,
                                "sequence_number": 2,
                                "item": {
                                    **item,
                                    "arguments": "",
                                    "status": "in_progress",
                                },
                            },
                            {
                                "type": "response.function_call_arguments.delta",
                                "item_id": item["id"],
                                "output_index": 0,
                                "sequence_number": 3,
                                "delta": item["arguments"],
                            },
                            {
                                "type": "response.function_call_arguments.done",
                                "item_id": item["id"],
                                "output_index": 0,
                                "sequence_number": 4,
                                "arguments": item["arguments"],
                            },
                            {
                                "type": "response.output_item.done",
                                "output_index": 0,
                                "sequence_number": 5,
                                "item": item,
                            },
                        ]
                    call_events_text = "".join(
                        f"data: {json.dumps(event)}\n\n" for event in call_events
                    )
                    body = (
                        f"data: {json.dumps({'type': 'response.output_text.delta', 'content_index': 0, 'delta': response_text, 'item_id': 'msg-1', 'logprobs': [], 'output_index': 0, 'sequence_number': 1})}\n\n"
                        f"{call_events_text}"
                        f"data: {json.dumps({'type': 'response.completed', 'response': response, 'sequence_number': len(call_events) + 2})}\n\n"
                        "data: [DONE]\n\n"
                    ).encode()
                    self.send_response(200)
                    self.send_header("Content-Type", "text/event-stream")
                    self.send_header("Content-Length", str(len(body)))
                    self.end_headers()
                    self.wfile.write(body)
                    outer.first_response_sent.set()
                    if not outer._responses:
                        outer.all_scripted_responses_sent.set()
                    return
                response_text = native_parts[0] if native_parts is not None else content
                chat_tool_calls = [
                    {
                        "index": index,
                        "id": call_id,
                        "type": "function",
                        "function": {
                            "name": python_tool,
                            "arguments": raw_arguments
                            if raw_arguments is not None
                            else json.dumps({"code": code}),
                        },
                    }
                    for index, (call_id, code) in enumerate(chat_calls)
                ]
                if self.path.startswith(f"{UNSTREAMED_ROUTE}/"):
                    message: dict[str, object] = {
                        "role": "assistant",
                        "content": response_text,
                    }
                    if chat_tool_calls:
                        message["tool_calls"] = [
                            {
                                key: value
                                for key, value in call.items()
                                if key != "index"
                            }
                            for call in chat_tool_calls
                        ]
                    body = json.dumps(
                        {
                            "id": f"chatcmpl-{outer.request_count}",
                            "object": "chat.completion",
                            "created": 1,
                            "model": SCRIPTED_MODEL_ID,
                            "choices": [
                                {
                                    "index": 0,
                                    "message": message,
                                    "finish_reason": (
                                        "tool_calls" if chat_tool_calls else "stop"
                                    ),
                                }
                            ],
                            "usage": outer.chat_usage(request_payload),
                        }
                    ).encode()
                    self.send_response(200)
                    self.send_header("Content-Type", "application/json")
                    self.send_header("Content-Length", str(len(body)))
                    self.end_headers()
                    self.wfile.write(body)
                    outer.first_response_sent.set()
                    if not outer._responses:
                        outer.all_scripted_responses_sent.set()
                    return
                delta: dict[str, object] = {
                    "role": "assistant",
                    "content": response_text,
                }
                if chat_tool_calls:
                    delta["tool_calls"] = chat_tool_calls
                payload = {
                    "id": f"chatcmpl-{outer.request_count}",
                    "object": "chat.completion.chunk",
                    "created": 1,
                    "model": SCRIPTED_MODEL_ID,
                    "choices": [
                        {
                            "index": 0,
                            "delta": delta,
                            "finish_reason": None,
                        }
                    ],
                }
                terminal = {
                    "id": f"chatcmpl-{outer.request_count}",
                    "object": "chat.completion.chunk",
                    "created": 1,
                    "model": SCRIPTED_MODEL_ID,
                    "choices": [
                        {
                            "index": 0,
                            "delta": {},
                            "finish_reason": (
                                "tool_calls" if chat_tool_calls else "stop"
                            ),
                        }
                    ],
                    "usage": outer.chat_usage(request_payload),
                }
                body = (
                    f"data: {json.dumps(payload)}\n\n"
                    f"data: {json.dumps(terminal)}\n\n"
                    "data: [DONE]\n\n"
                ).encode()
                self.send_response(200)
                self.send_header("Content-Type", "text/event-stream")
                self.send_header("Content-Length", str(len(body)))
                self.end_headers()
                self.wfile.write(body)
                outer.first_response_sent.set()
                if not outer._responses:
                    outer.all_scripted_responses_sent.set()

            def log_message(self, format: str, *args: object) -> None:
                del format, args

        self._server = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
        self.port = int(self._server.server_address[1])
        self._thread = threading.Thread(target=self._server.serve_forever, daemon=True)

    def _answer_outside_the_script(
        self, request: ProviderRequest
    ) -> ScriptedTurn | None:
        """Answer this request without spending a scripted turn, or decline.

        The extension point for a server whose answer depends on what was asked
        rather than on the order it was asked in: two calls open at once have no
        order a script can name. It runs on the request's own handler thread, so
        a subclass may hold the request open here, watch `request.connection` for
        the client leaving, and answer whichever request it recognises. `None`
        leaves the request to the script, which is every request by default.
        """
        if _answers_a_report_return(request.payload) or _wakes_for_reports_alone(
            request.payload
        ):
            return NATIVE_REPORT_RETURN_REPLY
        marked = self._marked_answer(request.payload)
        if marked is not None:
            return marked
        brought = _brought(request.payload)
        return "Noted." if brought and brought <= self._noted_alone else None

    def _marked_answer(self, payload: object) -> ScriptedTurn | None:
        """Spend the first marked answer this request's input names."""

        if not self._marked_answers:
            return None
        # A marker in any language matches the text the request carries.
        asked = input_text(payload)
        with self._marked_answers_lock:
            for index, (marker, turn) in enumerate(self._marked_answers):
                if marker in asked:
                    del self._marked_answers[index]
                    return turn
        return None

    def answer_when(self, marker: str, turn: ScriptedTurn) -> QueuedInferenceServer:
        """Answer the first request whose input contains `marker` with `turn`.

        Two Contexts ask concurrently once a CodeRun hands work to another, so
        their turns have no order a script can name; the marker names what the
        answered inference works on (see `input_text`), never what its history
        or instructions show. A marked answer is spent once and outside the
        script. `load` drops any not yet spent.
        """

        with self._marked_answers_lock:
            self._marked_answers.append((marker, turn))
        return self

    def note_alone(self, *kinds: str) -> QueuedInferenceServer:
        """Answer with a remark each request that brings nothing but these.

        What opens an Agent, ends or falls due asks the Agent by itself or
        beside a message, as time decides. A script that notes it here holds
        only the turns for messages. A kind is named as an input names it, such
        as `opening`, `call_settled` or `work.idle_reminded`. `load` drops them.
        """

        self._noted_alone |= frozenset(kinds)
        return self

    def input_tokens(self, request_payload: object) -> int:
        """The input tokens this server reports for one request."""

        if not self.measures_request_size:
            return 10
        return max(10, len(json.dumps(request_payload)) // 4)

    def chat_usage(self, request_payload: object) -> dict[str, object]:
        inputs = self.input_tokens(request_payload)
        usage: dict[str, object] = {
            "prompt_tokens": inputs,
            "completion_tokens": 5,
            "total_tokens": inputs + 5,
        }
        if self.cached_input_tokens is not None:
            usage["prompt_tokens_details"] = {"cached_tokens": self.cached_input_tokens}
        return usage

    def _select_response(self) -> ScriptedTurn:
        """Take the next scripted turn. Called only with the queue non-empty.

        The extension point for a server that must act in the window it holds
        the request open -- the only place a test can reach the process while
        the runtime is between preparing a Step and executing it.
        """
        return self._responses.popleft()

    def enqueue_response(self, response: ScriptedTurn) -> None:
        self._responses.append(response)
        self.all_scripted_responses_sent.clear()

    def hold_first_response(self) -> None:
        """Arm before Context creation; release after its actual-target setup."""
        with self._first_response_lock:
            if self._first_scripted_response_claimed:
                raise ValueError(
                    "First-response hold must precede scripted Agent responses"
                )
            self.first_response_requested.clear()
            self._first_response_released.clear()

    def release_first_response(self) -> None:
        self._first_response_released.set()

    def load(self, responses: Sequence[ScriptedTurn]) -> QueuedInferenceServer:
        """Start a new script on a server that outlives one test.

        Everything a test reads off the server -- counts, payloads, the
        consumption events -- describes this script alone, so it starts from
        nothing. Call it only while no Agent is asking: a request already in
        flight would be counted against the new script.
        """
        self.request_count = 0
        self.received_payloads.clear()
        self.received_request_times.clear()
        self.received_session_ids.clear()
        self.search_request_count = 0
        self.search_requests.clear()
        self.search_authorizations.clear()
        self.search_refusals.clear()
        self.exhausted_requests = 0
        self.refused_observations.clear()
        self.first_response_sent.clear()
        self.first_response_requested.clear()
        self._first_response_released.set()
        self._first_scripted_response_claimed = False
        self.all_scripted_responses_sent.clear()
        self._responses = deque(responses)
        with self._marked_answers_lock:
            self._marked_answers.clear()
        self._noted_alone = frozenset()
        self.loaded_turns = len(self._responses)
        return self

    @property
    def unserved_turns(self) -> int:
        """How many enqueued turns no request has taken yet."""
        return len(self._responses)

    async def await_script_consumed(
        self,
        timeout_seconds: float = _SCRIPT_CONSUMED_TIMEOUT_SECONDS,
    ) -> None:
        """Block until every enqueued turn has been served.

        The milestone an outside driver needs before it applies a stimulus: the
        last enqueued program is the turn currently running, so a Message
        committed from here on belongs to a later Step than that one.
        """
        served = await anyio.to_thread.run_sync(
            self.all_scripted_responses_sent.wait,
            timeout_seconds,
        )
        if served:
            return
        raise AssertionError(
            "location=QueuedInferenceServer.await_script_consumed "
            "cause=the enqueued script was not consumed within "
            f"{timeout_seconds}s context=requests={self.request_count}, "
            f"unserved={len(self._responses)} "
            "expected=the agent to reach the turn this driver waits on"
        )

    def refused_turn_notes(self) -> list[str]:
        """One line per refused request, naming what the agent had observed."""
        return [
            f"QueuedInferenceServer refused turn {index}: the agent asked after "
            f"observing {observation}"
            for index, observation in enumerate(self.refused_observations, start=1)
        ]

    def __enter__(self) -> QueuedInferenceServer:
        self._thread.start()
        return self

    def __exit__(self, *exc: object) -> None:
        self.release_first_response()
        self._server.shutdown()
        self._server.server_close()
        if exc[0] is not None:
            # A failure is already on its way out. Raising here would replace
            # the first thing that went wrong with a consequence of it, so the
            # refused turns join it as a note instead.
            failure = exc[1]
            if isinstance(failure, BaseException):
                for note in self.refused_turn_notes():
                    failure.add_note(note)
            return
        if not self.exhausted_requests:
            return
        raise AssertionError(
            "location=QueuedInferenceServer.__exit__ "
            f"cause=the agent asked for {self.exhausted_requests} turn(s) the "
            f"script does not enqueue context=requests={self.request_count}, "
            f"enqueued={self.request_count - self.exhausted_requests} "
            "expected=a run that ends within its script; assertions that pass "
            "while the agent was cut off describe a half-run\n"
            + "\n".join(self.refused_turn_notes())
        )


class UnmeasuredInferenceServer(QueuedInferenceServer):
    """A provider that supplies no input measurement for budget tests."""

    def input_tokens(self, request_payload: object) -> int:
        return 0


class StalledInferenceServer:
    """An OpenAI-compatible SSE peer that connects, then goes permanently silent.

    ``chunk_deltas`` is the small number of real content chunks emitted before
    the connection goes silent forever; the default ``("pending",)`` keeps the
    original one-chunk-then-silence behavior so unrelated existing callers are
    unaffected. ``chunk_interval_seconds`` optionally spaces those chunks out,
    for a test that wants to prove the idle window resets on each one rather
    than accumulating toward a fixed total.
    """

    def __init__(
        self,
        *,
        chunk_deltas: Sequence[str] = ("pending",),
        chunk_interval_seconds: float = 0.0,
        finish: bool = False,
    ) -> None:
        self.request_started = threading.Event()
        self._release = threading.Event()
        self.request_count = 0
        self._chunk_deltas = tuple(chunk_deltas)
        self._chunk_interval_seconds = chunk_interval_seconds
        outer = self

        class Handler(BaseHTTPRequestHandler):
            protocol_version = "HTTP/1.1"

            def do_POST(self) -> None:
                length = int(self.headers.get("Content-Length", "0"))
                self.rfile.read(length)
                outer.request_count += 1
                self.send_response(200)
                self.send_header("Content-Type", "text/event-stream")
                self.send_header("Cache-Control", "no-cache")
                self.end_headers()
                for index, delta in enumerate(outer._chunk_deltas):
                    self.wfile.write(
                        (
                            "data: "
                            f"{json.dumps({'choices': [{'delta': {'content': delta}}]})}"
                            "\n\n"
                        ).encode()
                    )
                    self.wfile.flush()
                    if index == 0:
                        outer.request_started.set()
                    if (
                        outer._chunk_interval_seconds > 0.0
                        and index < len(outer._chunk_deltas) - 1
                    ):
                        time.sleep(outer._chunk_interval_seconds)
                if not outer._chunk_deltas:
                    outer.request_started.set()
                if finish:
                    self.wfile.write(
                        b'data: {"choices":[{"delta":{},"finish_reason":"stop"}]}\n\n'
                        b"data: [DONE]\n\n"
                    )
                    self.close_connection = True
                    return
                outer._release.wait()

            def log_message(self, format: str, *args: object) -> None:
                del format, args

        self._server = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
        self.port = int(self._server.server_address[1])
        self._server.daemon_threads = True
        self._thread = threading.Thread(target=self._server.serve_forever, daemon=True)

    def __enter__(self) -> StalledInferenceServer:
        self._thread.start()
        return self

    def __exit__(self, *exc: object) -> None:
        self._release.set()
        self._server.shutdown()
        self._server.server_close()

        if exc[0] is not None:
            return
        if self.request_count == 0:
            raise AssertionError(
                "location=StalledInferenceServer.__exit__ "
                "cause=the runtime never opened the stalled provider request "
                f"context=port={self.port} expected=request_count>=1"
            )


@dataclass(frozen=True)
class ScriptedModel:
    """One model entry an Instance reaches its scripted endpoint through.

    `stream=False` addresses the server under `UNSTREAMED_ROUTE`, so the
    model's Chat turns come back as the single JSON completion it expects.
    """

    model_id: str = SCRIPTED_MODEL_ID
    protocol: str = "openai"
    model_name: str = SCRIPTED_MODEL_ID
    stream: bool | None = None
    context_window: int | None = None
    max_tokens: int | None = None
    api_key: str = SCRIPTED_PROVIDER_API_KEY

    def entry(self, inference_port: int) -> ModelEntryPatch:
        route = UNSTREAMED_ROUTE if self.stream is False else ""
        model_entry: dict[str, object] = {
            "model_id": self.model_id,
            "protocol": self.protocol,
            "model_name": self.model_name,
            "api_base": f"http://127.0.0.1:{inference_port}{route}/v1",
            "api_key": self.api_key,
        }
        if self.stream is not None:
            model_entry["stream"] = self.stream
        if self.context_window is not None:
            model_entry["context_window"] = self.context_window
        if self.max_tokens is not None:
            model_entry["args"] = {"max_tokens": self.max_tokens}
        return ModelEntryPatch.model_validate(model_entry)


async def write_scripted_models(
    store_root: Path,
    inference_port: int,
    models: Sequence[ScriptedModel],
) -> None:
    """Write these models, the first one the default, in one settings Command.

    The models are written by the same settings Command `perdura provider set`
    submits, through the settings-command composition, in this process. That
    composition holds the exclusive Instance lock, so it runs before the Host
    of this Instance starts, never while it is live.
    """
    if not models:
        raise ValueError(
            "location=write_scripted_models cause=no model to write "
            f"context=store_root={store_root!s} expected=at least one model"
        )
    async with open_settings_command(config=None, store_root=store_root) as services:
        for index, model in enumerate(models):
            result = await services.provider_configuration.set_provider(
                MutationCallContext(
                    call=BoundaryCallContext(
                        request_id=RequestId(uuid4().hex),
                        principal_id=PrincipalId("local-cli"),
                        capabilities=frozenset(),
                        source_plane=BoundarySourcePlane.LOCAL_CLI,
                        trace_context=BoundaryTraceContext(),
                    ),
                    idempotency_key=IdempotencyKey(uuid4().hex),
                ),
                ProviderSetRequest(
                    model_entry=model.entry(inference_port),
                    make_default=index == 0,
                ),
            )
            if isinstance(result, Failure):
                raise RuntimeError(
                    "location=write_scripted_models cause=the provider settings "
                    f"Command was refused context=store_root={store_root!s}, "
                    f"inference_port={inference_port}, "
                    f"model_id={model.model_id!r}, failure={result.failure()!r}"
                )


async def configure_local_provider(
    store_root: Path,
    inference_port: int,
    monkeypatch: pytest.MonkeyPatch,
    *,
    provider: str = "openai",
    api_key_env: str = "OPENAI_API_KEY",
    model_name: str = SCRIPTED_MODEL_ID,
    stream: bool | None = None,
) -> None:
    """Point the instance at the local scripted endpoint.

    `scripted_inference` is the way in for a test that just needs a script; this
    is for the one that constructs the server itself, because it needs to act in
    the window it holds a request open.

    The API key is exported through ``monkeypatch`` so it is unwound with the
    test instead of leaking into later tests in the same worker process.
    """
    monkeypatch.setenv(api_key_env, SCRIPTED_PROVIDER_API_KEY)
    await write_scripted_models(
        store_root,
        inference_port,
        (ScriptedModel(protocol=provider, model_name=model_name, stream=stream),),
    )


@asynccontextmanager
async def scripted_inference(
    store_root: Path,
    monkeypatch: pytest.MonkeyPatch,
    responses: Sequence[ScriptedTurn],
    *,
    provider: str = "openai",
    api_key_env: str = "OPENAI_API_KEY",
    model_name: str = SCRIPTED_MODEL_ID,
    stream: bool | None = None,
) -> AsyncIterator[QueuedInferenceServer]:
    """Point one instance at a local endpoint replaying exactly these turns.

    The server outlives the client on purpose: what a Run recorded is read back
    while the endpoint is still up, so a read that quietly drove another turn
    would move `request_count`. Each program that states no wait has ended before
    the next turn is given; `code_tool_turn(default_window=True)` leaves that out.
    """
    with QueuedInferenceServer(responses) as inference:
        await configure_local_provider(
            store_root,
            inference.port,
            monkeypatch,
            provider=provider,
            api_key_env=api_key_env,
            model_name=model_name,
            stream=stream,
        )
        yield inference


__all__ = [
    "SCRIPTED_MODEL_ID",
    "SCRIPTED_PROVIDER_API_KEY",
    "UNSTREAMED_ROUTE",
    "CutAfterUsageTurn",
    "ExecutePythonTurn",
    "ItemCeilingTurn",
    "OutputLimitTurn",
    "ProviderRefusal",
    "ProviderRequest",
    "QueuedInferenceServer",
    "ScriptedModel",
    "ScriptedTurn",
    "SeveralCallsTurn",
    "StalledInferenceServer",
    "UnmeasuredInferenceServer",
    "configure_local_provider",
    "execute_python_turn",
    "input_text",
    "opening_work_reference",
    "request_text",
    "reserve_local_port",
    "return_expression",
    "scripted_inference",
    "several_calls_call_id",
    "step_report_file_name",
    "write_scripted_models",
    "written_report_return",
    "written_report_turn",
]
