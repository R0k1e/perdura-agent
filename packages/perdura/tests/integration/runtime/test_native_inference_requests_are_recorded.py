"""Every request of a native inference can be read back as the model received it.

A real Host runs each Context on the CodeRun path and a scripted endpoint keeps
what it received. Each test reads the recorded requests from the Dashboard and
compares them with those payloads.
"""

import base64
import hashlib
import io
import json
import sqlite3
from pathlib import Path

import anyio
import pytest
from helpers.conversation_runs import (
    converse,
    personal_context_id,
    post_directed_message,
)
from helpers.host_context_observation import wait_for_context_state
from helpers.host_state import host_server_state
from helpers.http_sdk_lane_app import LaneHost, headers, open_lane_host
from helpers.instance_settings import set_instance_settings
from helpers.queued_inference import (
    SCRIPTED_PROVIDER_API_KEY,
    ExecutePythonTurn,
    NamingAnswer,
    ProviderRefusal,
    code_tool_turn,
    scripted_inference,
)
from helpers.runtime_budgets import RUNTIME_OBSERVATION_BUDGET_SECONDS
from perdura.abi.json import is_string_object_dict
from perdura.infra.persistence.context.layout import (
    context_store_path,
    context_workspace_root,
)
from perdura.infra.persistence.message_log.payload_bytes import decode_payload_bytes
from perdura.kernel.communication.context_opening import operator_channel_id
from perdura.kernel.context.code_run_state import (
    InferenceAdmission,
    InferencePhase,
    inference_public_id,
)
from perdura.kernel.context.state import ContextState
from perdura.primitive.identities import ContextId
from PIL import Image

pytestmark = [pytest.mark.anyio, pytest.mark.contract_family("runtime.execution")]

_RULE = "Quote every price in kroner."


@pytest.fixture(autouse=True)
def _native(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("PERDURA_EXPERIMENTAL_ASYNC_RUNTIME", "1")


def _dict(value: object) -> dict[str, object]:
    assert is_string_object_dict(value)
    return value


def _list(value: object) -> list[object]:
    assert isinstance(value, list)
    return list(value)


def _text(content: object) -> str:
    """The text of one message; a block without text stands as its kind."""

    if content is None or isinstance(content, str):
        return content or ""
    return "\n".join(
        str(block.get("text", f"<{block['type']}>"))
        for block in map(_dict, _list(content))
    )


def _code(arguments: object) -> object:
    return json.loads(str(arguments))["code"]


def _sent(payload: object) -> dict[str, object]:
    """A received provider request in the terms the Dashboard states one."""

    request = _dict(payload)
    return {
        "messages": [
            (
                message["role"],
                _text(message.get("content")),
                [
                    (call["id"], _code(_dict(call["function"])["arguments"]))
                    for call in map(_dict, _list(message.get("tool_calls") or []))
                ],
                message.get("tool_call_id"),
            )
            for message in map(_dict, _list(request["messages"]))
        ],
        # The adapter wraps each tool in its own protocol's envelope.
        "tools": [
            {"type": tool["type"], **_dict(tool["function"])}
            for tool in map(_dict, _list(request.get("tools") or []))
        ],
    }


def _read(view: dict[str, object]) -> dict[str, object]:
    return {
        "messages": [
            (
                message["role"],
                _text(message["content"]),
                [
                    (call["call_id"], call["code"])
                    for call in map(_dict, _list(message["tool_calls"]))
                ],
                message["tool_call_id"],
            )
            for message in map(_dict, _list(view["messages"]))
        ],
        "tools": view["tools"],
    }


async def _get(host: LaneHost, path: str) -> dict[str, object]:
    response = await host.http.get(path)
    assert response.status_code == 200, response.text
    return _dict(response.json())


async def _requests(
    host: LaneHost, context: str, run_id: str
) -> list[dict[str, object]]:
    """Every recorded request of one inference, oldest first, page by page."""

    path = f"/ui-api/v1/contexts/{context}/inferences/{run_id}/requests"
    refs: list[dict[str, object]] = []
    before = ""
    while True:
        page = await _get(host, f"{path}?limit=2{before}")
        refs.extend(map(_dict, _list(page["items"])))
        if page["next_before"] is None:
            break
        before = f"&before={page['next_before']}"
    return [await _get(host, f"{path}/{ref['request_id']}") for ref in reversed(refs)]


async def _replies(
    host: LaneHost, context: str, run_id: str
) -> list[dict[str, object]]:
    return [
        request
        for request in await _requests(host, context, run_id)
        if request["purpose"] != "naming"
    ]


def _stored_sections(root: Path, context: str) -> list[str]:
    with sqlite3.connect(
        f"{context_store_path(root, ContextId(context)).as_uri()}?mode=ro", uri=True
    ) as connection:
        return [
            decode_payload_bytes(body)
            for (body,) in connection.execute("SELECT body FROM prompt_section")
        ]


async def test_each_request_reads_back_as_sent_after_everything_changed(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    async with scripted_inference(
        tmp_path,
        monkeypatch,
        (
            code_tool_turn("Add.", "'x' * 900 + str(19 + 23)"),
            code_tool_turn("Add again.", "1 + 1"),
            "Added.",
            "Yen it is.",
        ),
    ) as inference:
        async with open_lane_host(tmp_path) as host:
            context = await personal_context_id(host)
            rules = context_workspace_root(tmp_path, ContextId(context)) / "AGENTS.md"
            rules.parent.mkdir(parents=True, exist_ok=True)
            rules.write_text(f"{_RULE}\n", encoding="utf-8")
            first = await converse(host, context, "Add 19 and 23")
            rules.write_text("Quote every price in yen.\n", encoding="utf-8")
            second = await converse(host, context, "And now?")

        async with open_lane_host(tmp_path) as host:
            loop = await _replies(host, context, first)
            after = await _replies(host, context, second)
            assert [request["turn"] for request in loop] == [0, 1, 2]
            assert [_read(request) for request in (*loop, *after)] == [
                _sent(payload) for payload in inference.received_payloads
            ]
            assert _RULE in str(loop[0]["messages"])
            assert _RULE not in str(after[0]["messages"])

            runs = await _get(
                host, f"/ui-api/v1/contexts/{context}/code-runs?inference_id={first}"
            )
            for request, code_run in zip(
                loop, map(_dict, _list(runs["items"])), strict=False
            ):
                prompt = await _get(
                    host,
                    f"/ui-api/v1/contexts/{context}/code-runs/"
                    f"{code_run['code_run_id']}/prompt",
                )
                assert prompt["messages"] == request["messages"]

            history = await _get(
                host, f"/ui-api/v1/contexts/{context}/history/messages?limit=200"
            )
            raw = [
                _dict(row["data"])
                for row in map(_dict, _list(history["records"]))
                if row["message_name"] == "inference.prompt_recorded"
            ]
            replies = [row for row in raw if row["purpose"] == "reply"]
            assert len(replies) == 4
            assert len({str(row["revision"]) for row in replies}) == 4
            assert _RULE not in json.dumps(raw)

    # Three requests carried the rule and one copy of it is kept.
    assert sum(_RULE in section for section in _stored_sections(tmp_path, context)) == 1


async def test_a_refused_request_and_its_retry_each_have_a_record(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    async with scripted_inference(
        tmp_path,
        monkeypatch,
        (
            ProviderRefusal(status=400, body={"error": {"message": "refused"}}),
            "Better now.",
        ),
    ) as inference:
        async with open_lane_host(tmp_path) as host:
            context = await personal_context_id(host)
            refused = await converse(host, context, "Try this")
            answered = await converse(host, context, "Try that")
            records = [
                request
                for run_id in (refused, answered)
                for request in await _replies(host, context, run_id)
            ]
            assert [_read(request) for request in records] == [
                _sent(payload) for payload in inference.received_payloads
            ]
            assert len(records) == 2


async def _all_replies(
    host: LaneHost, context: str, state: ContextState
) -> list[dict[str, object]]:
    return [
        request
        for admission in state.code_runs.admissions
        for request in await _replies(
            host, context, str(inference_public_id(admission.origin))
        )
    ]


def _ended_phase(admission: InferenceAdmission) -> bool:
    return (
        admission.lifecycle is not None
        and admission.lifecycle.phase is not InferencePhase.QUEUED
    )


def _all_ended(state: ContextState) -> bool:
    return bool(state.code_runs.admissions) and all(
        _ended_phase(admission) for admission in state.code_runs.admissions
    )


async def _ended(host: LaneHost, context: str) -> ContextState:
    """The Context once every inference and the Maintenance it asks for ended."""

    server = host_server_state(host.app)
    await server.services.runtime.snapshot(ContextId(context))
    return await wait_for_context_state(
        server,
        context_id=context,
        predicate=lambda state: _all_ended(state)
        and not any(item.urgent for item in state.context_sections.head.requests),
        what="every inference to end",
    )


async def test_a_corrected_answer_has_its_own_request(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    script = (
        ExecutePythonTurn("Add.", "total = (1 + "),
        code_tool_turn("Add again.", "1 + 2"),
        "Done.",
    )
    async with scripted_inference(tmp_path, monkeypatch, script) as inference:
        async with open_lane_host(tmp_path) as host:
            context = await personal_context_id(host)
            run_id = await converse(host, context, "Add one and two")
            records = await _replies(host, context, run_id)
            runs = await _get(
                host, f"/ui-api/v1/contexts/{context}/code-runs?inference_id={run_id}"
            )
            (code_run,) = map(_dict, _list(runs["items"]))
            prompt = await _get(
                host,
                f"/ui-api/v1/contexts/{context}/code-runs/"
                f"{code_run['code_run_id']}/prompt",
            )
    assert [_read(request) for request in records] == [
        _sent(payload) for payload in inference.received_payloads
    ]
    assert [request["turn"] for request in records] == [0, 1, 2]
    # The code that ran was written from the request that named the error.
    assert prompt["messages"] == records[1]["messages"]


async def test_a_stopped_request_and_the_one_asked_again_each_have_a_record(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    await set_instance_settings(
        tmp_path,
        (
            "--retry",
            json.dumps({"max_attempts": 5, "wait_min": 50.0, "wait_max": 50.0}),
        ),
    )
    overloaded = ProviderRefusal(
        status=503, body={"error": {"message": "overloaded", "type": "overloaded"}}
    )
    script = (code_tool_turn("Add.", "1 + 2"), overloaded, "Done.")
    async with scripted_inference(tmp_path, monkeypatch, script) as inference:
        async with open_lane_host(tmp_path) as host:
            context = await personal_context_id(host)
            await post_directed_message(host, context, "Add one and two")
            # The Host stops while the second request waits to be tried again.
            with anyio.fail_after(RUNTIME_OBSERVATION_BUDGET_SECONDS):
                while len(inference.received_payloads) < 2:
                    await anyio.sleep(0.02)
        async with open_lane_host(tmp_path) as host:
            state = await _ended(host, context)
            records = await _all_replies(host, context, state)
    assert len(state.code_runs.admissions) == 1
    assert [_read(request) for request in records] == [
        _sent(payload) for payload in inference.received_payloads
    ]
    assert len(records) == 3


async def test_work_continued_after_a_full_context_is_recorded_throughout(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    full = ProviderRefusal(
        status=400,
        body={
            "error": {
                "message": "This model's maximum context length was exceeded",
                "type": "invalid_request_error",
                "code": "context_length_exceeded",
            }
        },
    )
    script = (code_tool_turn("Add.", "1 + 2"), full, "Tidy.", "Done.")
    async with scripted_inference(tmp_path, monkeypatch, script) as inference:
        async with open_lane_host(tmp_path) as host:
            context = await personal_context_id(host)
            await post_directed_message(host, context, "Add one and two")
            with anyio.fail_after(RUNTIME_OBSERVATION_BUDGET_SECONDS):
                while len(inference.received_payloads) < 4:
                    await anyio.sleep(0.02)
            state = await _ended(host, context)
            records = await _all_replies(host, context, state)
    assert [_read(request) for request in records] == [
        _sent(payload) for payload in inference.received_payloads
    ]
    assert [request["purpose"] for request in records] == [
        "reply",
        "reply",
        "maintenance",
        "reply",
    ]


async def test_a_maintenance_request_is_recorded_as_one(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    async with scripted_inference(
        tmp_path,
        monkeypatch,
        (code_tool_turn("Ask.", "await me.maintain('tidy')"), "Asked.", "Tidy."),
    ) as inference:
        async with open_lane_host(tmp_path) as host:
            context = await personal_context_id(host)
            await converse(host, context, "Tidy up")
            state = await wait_for_context_state(
                host_server_state(host.app),
                context_id=context,
                predicate=lambda snapshot: any(
                    admission.maintenance and _ended_phase(admission)
                    for admission in snapshot.code_runs.admissions
                ),
                what="Maintenance to end",
            )
            (maintained,) = [
                admission
                for admission in state.code_runs.admissions
                if admission.maintenance
            ]
            (request,) = await _requests(
                host, context, str(inference_public_id(maintained.origin))
            )
            assert request["purpose"] == "maintenance"
            assert _read(request) == _sent(inference.received_payloads[-1])


async def test_the_naming_request_is_recorded_beside_the_reply(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    async with scripted_inference(tmp_path, monkeypatch, ("Hello.",)) as inference:
        inference.naming_answers.append(NamingAnswer("A greeting"))
        async with open_lane_host(tmp_path) as host:
            context = await personal_context_id(host)
            run_id = await converse(host, context, "Hello")
            await wait_for_context_state(
                host_server_state(host.app),
                context_id=context,
                predicate=lambda state: any(
                    state.recorded_name(run.invocation.run_id) for run in state.runs
                ),
                what="the name of the inference",
            )
            (naming,) = [
                request
                for request in await _requests(host, context, run_id)
                if request["purpose"] == "naming"
            ]
            assert _read(naming) == _sent(inference.naming_payloads[0])


async def test_an_image_is_recorded_by_reference(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    buffer = io.BytesIO()
    Image.new("RGB", (8, 8), (200, 30, 30)).save(buffer, "PNG")
    image = buffer.getvalue()
    async with scripted_inference(
        tmp_path, monkeypatch, ("Red.",), model_name="gpt-4o"
    ) as inference:
        async with open_lane_host(tmp_path) as host:
            context = await personal_context_id(host)
            uploaded = await host.http.post(
                f"/api/v1/contexts/{context}/upload",
                files={"file": ("photo.png", image, "image/png")},
                headers=headers("upload", "upload"),
            )
            assert uploaded.status_code == 200, uploaded.text
            posted = await host.http.post(
                f"/api/v1/contexts/{context}/channels/"
                f"{operator_channel_id(ContextId(context))}/messages",
                json={
                    "message": "What colour?",
                    "attachments": [
                        {
                            "name": "photo.png",
                            "resource_id": uploaded.json()["resource_id"],
                        }
                    ],
                },
                headers=headers("photo", "photo"),
            )
            assert posted.status_code == 200, posted.text
            state = await wait_for_context_state(
                host_server_state(host.app),
                context_id=context,
                predicate=_all_ended,
                what="the reply about the image",
            )
            (request,) = await _replies(
                host,
                context,
                str(inference_public_id(state.code_runs.admissions[-1].origin)),
            )
    encoded = base64.b64encode(image).decode("ascii")
    assert encoded in json.dumps(inference.received_payloads[0])
    recorded = json.dumps(request["messages"])
    assert encoded not in recorded
    assert hashlib.sha256(image).hexdigest() in recorded


async def test_a_secret_in_a_request_is_masked_in_its_record(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    async with scripted_inference(tmp_path, monkeypatch, ("Noted.",)) as inference:
        async with open_lane_host(tmp_path) as host:
            context = await personal_context_id(host)
            run_id = await converse(
                host, context, f"The key is {SCRIPTED_PROVIDER_API_KEY} today"
            )
            (request,) = await _replies(host, context, run_id)
            assert SCRIPTED_PROVIDER_API_KEY in json.dumps(
                inference.received_payloads[0]
            )
            recorded = json.dumps(request)
            assert "The key is <secret:agent-input> today" in recorded
            assert SCRIPTED_PROVIDER_API_KEY not in recorded
    assert not any(
        SCRIPTED_PROVIDER_API_KEY in section
        for section in _stored_sections(tmp_path, context)
    )
