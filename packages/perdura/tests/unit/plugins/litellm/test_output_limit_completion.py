"""An exhausted Responses output budget is a length completion, not a retry."""

from __future__ import annotations

import json
from types import SimpleNamespace

import pytest
from helpers.config_service import build_test_runtime_config
from helpers.mock_provider import ChatSdkStream
from perdura.abi.plugin.provider import (
    ModelToolCall,
    ProviderErrorCode,
)
from perdura.app.config.experiment import ExperimentConfig
from perdura.infra.runtime.inference.registry import project_provider_config
from perdura.infra.runtime.inference.retry import is_retryable_inference_error
from perdura.kernel.execution.profile_config import ModelConfig
from perdura.kernel.operation.deadline import create_local_deadline
from perdura.plugins.builtin.litellm.service import LiteLLMService

_ABSENT = object()
_TRUNCATED = '{"code": "kept = 1\\nshown = kept +'


def _service(*, provider: str, stream: bool) -> LiteLLMService:
    model_id = "responses-model" if provider == "responses" else "chat-model"
    config = ExperimentConfig(
        observation_window_ceiling=40,
        runtime=build_test_runtime_config(),
        default_model_id=model_id,
        models={
            model_id: ModelConfig(
                model_name="gpt-5-mini" if provider == "responses" else "gpt-4.1",
                provider=provider,
                stream=stream,
            )
        },
    )
    return LiteLLMService(project_provider_config(config, {}), model_id)


def _function_call(
    raw_arguments: str,
    *,
    name: str = "execute_python",
    call_id: str = "call_1",
) -> dict[str, object]:
    return {
        "type": "function_call",
        "id": f"fc_{call_id}",
        "call_id": call_id,
        "name": name,
        "arguments": raw_arguments,
    }


def _response(
    *,
    status: str,
    output: list[object],
    reason: object = _ABSENT,
    prose: str = "",
) -> SimpleNamespace:
    items: list[object] = []
    if prose:
        items.append(
            SimpleNamespace(type="message", content=[SimpleNamespace(text=prose)])
        )
    items.extend(output)
    payload: dict[str, object] = {"status": status, "output": items, "usage": None}
    if reason is not _ABSENT:
        payload["incomplete_details"] = SimpleNamespace(reason=reason)
    return SimpleNamespace(**payload)


def _install_responses(
    monkeypatch: pytest.MonkeyPatch,
    response: SimpleNamespace,
    *,
    stream: bool,
    calls: dict[str, object],
) -> None:
    async def _fake_aresponses(**kwargs: object) -> object:
        count = calls.get("n", 0)
        assert isinstance(count, int)
        calls["n"] = count + 1
        calls["kwargs"] = kwargs
        if not stream:
            return response

        async def _events() -> object:
            output_index = 0
            for item in response.output:
                if getattr(item, "type", None) == "message":
                    continue
                if isinstance(item, dict) and item.get("type") == "function_call":
                    yield SimpleNamespace(
                        type="response.output_item.done",
                        output_index=output_index,
                        item=item,
                    )
                    output_index += 1
            prose = ""
            for item in response.output:
                if getattr(item, "type", None) == "message":
                    prose += getattr(item.content[0], "text", "")
            if prose:
                yield SimpleNamespace(
                    type="response.output_text.delta",
                    delta=prose,
                )
            event_type = (
                "response.completed"
                if response.status == "completed"
                else "response.incomplete"
            )
            yield SimpleNamespace(
                type=event_type,
                response=SimpleNamespace(
                    status=response.status,
                    output=[],
                    incomplete_details=getattr(response, "incomplete_details", None),
                    usage=None,
                ),
            )

        return _events()

    monkeypatch.setattr(
        "perdura.plugins.builtin.litellm.service.litellm.aresponses",
        _fake_aresponses,
    )


async def _complete(service: LiteLLMService, **request_kwargs: object):
    return await service.complete(
        [{"role": "user", "content": "continue"}],
        deadline=create_local_deadline(30.0),
        stream_idle_timeout_seconds=5.0,
        model_name=service.model_name,
        request_kwargs=request_kwargs,
    )


@pytest.mark.asyncio
@pytest.mark.parametrize("stream", [True, False])
@pytest.mark.parametrize("reason", ["max_output_tokens", _ABSENT, ""])
async def test_an_output_limit_with_no_body_is_one_length_completion(
    monkeypatch: pytest.MonkeyPatch,
    stream: bool,
    reason: object,
) -> None:
    service = _service(provider="responses", stream=stream)
    calls: dict[str, object] = {}
    _install_responses(
        monkeypatch,
        _response(status="incomplete", output=[], reason=reason),
        stream=stream,
        calls=calls,
    )

    result = await _complete(service, max_output_tokens=128)

    assert calls["n"] == 1
    assert calls["kwargs"]["max_output_tokens"] == 128  # type: ignore[index]
    completion = result.unwrap()
    assert completion.finish_reason == "length"
    assert completion.content == ""
    assert completion.tool_calls == ()


@pytest.mark.asyncio
@pytest.mark.parametrize("stream", [True, False])
async def test_truncated_execute_python_arguments_stay_on_the_completion(
    monkeypatch: pytest.MonkeyPatch,
    stream: bool,
) -> None:
    service = _service(provider="responses", stream=stream)
    calls: dict[str, object] = {}
    _install_responses(
        monkeypatch,
        _response(
            status="incomplete",
            output=[_function_call(_TRUNCATED)],
            reason="max_output_tokens",
            prose="draft",
        ),
        stream=stream,
        calls=calls,
    )

    result = await _complete(service)

    assert calls["n"] == 1
    completion = result.unwrap()
    assert completion.finish_reason == "length"
    assert completion.tool_calls == ()
    assert completion.content == _TRUNCATED


@pytest.mark.asyncio
@pytest.mark.parametrize("stream", [True, False])
async def test_a_parsed_execute_python_call_stays_a_length_completion(
    monkeypatch: pytest.MonkeyPatch,
    stream: bool,
) -> None:
    service = _service(provider="responses", stream=stream)
    calls: dict[str, object] = {}
    raw = '{"code": "kept = 1\\nprint(kept)\\n"}'
    _install_responses(
        monkeypatch,
        _response(
            status="incomplete",
            output=[
                _function_call(raw, call_id="call_a"),
                _function_call('{"code": "print(2)"}', call_id="call_b"),
            ],
            reason="max_output_tokens",
            prose="note",
        ),
        stream=stream,
        calls=calls,
    )

    completion = (await _complete(service)).unwrap()

    assert completion.finish_reason == "length"
    assert completion.content == "note"
    assert completion.tool_calls == (
        ModelToolCall(
            call_id="call_a",
            name="execute_python",
            arguments={"code": "kept = 1\nprint(kept)\n"},
        ),
    )


@pytest.mark.asyncio
@pytest.mark.parametrize("stream", [True, False])
async def test_content_filter_keeps_a_valid_call_off_the_length_path(
    monkeypatch: pytest.MonkeyPatch,
    stream: bool,
) -> None:
    service = _service(provider="responses", stream=stream)
    _install_responses(
        monkeypatch,
        _response(
            status="incomplete",
            output=[_function_call('{"code": "kept = 1\\n"}')],
            reason="content_filter",
        ),
        stream=stream,
        calls={},
    )

    completion = (await _complete(service)).unwrap()

    assert completion.finish_reason == "content_filter"
    assert completion.tool_calls[0].arguments == {"code": "kept = 1\n"}


@pytest.mark.asyncio
@pytest.mark.parametrize("stream", [True, False])
@pytest.mark.parametrize(
    ("case_value_1",),
    [
        pytest.param(
            "content_filter",
            id="an_empty_content_filter_stays_a_retryable_empty_completion",
        ),
        pytest.param(
            "server_error", id="an_unknown_incomplete_reason_is_not_the_output_limit"
        ),
        pytest.param(
            "steered", id="an_empty_steered_reply_stays_a_retryable_empty_completion"
        ),
    ],
)
async def test_an_empty_content_filter_stays_a_retryable_empty_completion(
    monkeypatch: pytest.MonkeyPatch, stream: bool, case_value_1: str
) -> None:
    service = _service(provider="responses", stream=stream)
    _install_responses(
        monkeypatch,
        _response(status="incomplete", output=[], reason=case_value_1),
        stream=stream,
        calls={},
    )
    completion = (await _complete(service)).unwrap()
    assert completion.content == ""
    assert completion.finish_reason == case_value_1


@pytest.mark.asyncio
@pytest.mark.parametrize("stream", [True, False])
async def test_content_filter_still_rejects_truncated_arguments(
    monkeypatch: pytest.MonkeyPatch,
    stream: bool,
) -> None:
    service = _service(provider="responses", stream=stream)
    calls: dict[str, object] = {}
    _install_responses(
        monkeypatch,
        _response(
            status="incomplete",
            output=[_function_call(_TRUNCATED)],
            reason="content_filter",
        ),
        stream=stream,
        calls=calls,
    )

    completion = (await _complete(service)).unwrap()
    assert calls["n"] == 1
    assert completion.malformed_call is not None
    assert completion.malformed_call.arguments == _TRUNCATED


@pytest.mark.asyncio
@pytest.mark.parametrize("stream", [True, False])
async def test_a_completed_empty_body_stays_a_retryable_empty_completion(
    monkeypatch: pytest.MonkeyPatch,
    stream: bool,
) -> None:
    service = _service(provider="responses", stream=stream)
    _install_responses(
        monkeypatch,
        _response(status="completed", output=[]),
        stream=stream,
        calls={},
    )

    completion = (await _complete(service)).unwrap()
    assert completion.content == ""
    assert completion.finish_reason == "stop"


@pytest.mark.asyncio
@pytest.mark.parametrize("stream", [True, False])
async def test_a_context_window_error_stays_context_overflow(
    monkeypatch: pytest.MonkeyPatch,
    stream: bool,
) -> None:
    service = _service(provider="responses", stream=stream)
    calls: dict[str, object] = {}

    async def _overflow(**kwargs: object) -> object:
        del kwargs
        count = calls.get("n", 0)
        assert isinstance(count, int)
        calls["n"] = count + 1
        raise RuntimeError("context_length_exceeded")

    monkeypatch.setattr(
        "perdura.plugins.builtin.litellm.service.litellm.aresponses",
        _overflow,
    )

    error = (await _complete(service)).failure()

    assert calls["n"] == 1
    assert error.code is ProviderErrorCode.CONTEXT_OVERFLOW
    assert not is_retryable_inference_error(error)


@pytest.mark.asyncio
async def test_a_chat_completion_that_is_empty_and_length_stays_retryable(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    service = _service(provider="openai", stream=True)

    class _EmptyLengthStream:
        def __aiter__(self) -> _EmptyLengthStream:
            return self

        async def __anext__(self) -> SimpleNamespace:
            if hasattr(self, "_done"):
                raise StopAsyncIteration
            self._done = True
            return SimpleNamespace(
                choices=[
                    SimpleNamespace(
                        delta=SimpleNamespace(content=""),
                        finish_reason="length",
                    )
                ],
                usage=None,
            )

    async def _fake_acompletion(**kwargs: object) -> ChatSdkStream[SimpleNamespace]:
        del kwargs
        return ChatSdkStream(_EmptyLengthStream())

    monkeypatch.setattr(
        "perdura.plugins.builtin.litellm.service.litellm.acompletion",
        _fake_acompletion,
    )

    completion = (await _complete(service)).unwrap()
    assert completion.content == ""
    assert completion.finish_reason == "length"


_CEILING_TEXT = "goodbye\n\nworld"
_REASONING_BODY = "reasoning-body-not-a-message"
_SENTINEL_DELTA = "SHOULD-NOT-APPEAR"
_ENCRYPTED = "enc-ceiling-body"


def _reasoning_item(index: int, text: str) -> dict[str, object]:
    item: dict[str, object] = {
        "type": "reasoning",
        "id": f"rs-{index}",
        "encrypted_content": f"{_ENCRYPTED}-{index}",
    }
    if text:
        item["content"] = [{"type": "reasoning_text", "text": text}]
    return item


def _message_dict(parts: tuple[str, ...]) -> dict[str, object]:
    return {
        "type": "message",
        "role": "assistant",
        "content": [{"type": "output_text", "text": part} for part in parts],
    }


def _namespace_message(text: str) -> SimpleNamespace:
    return SimpleNamespace(type="message", content=[SimpleNamespace(text=text)])


def _provider_usage() -> SimpleNamespace:
    return SimpleNamespace(
        input_tokens=11,
        output_tokens=7,
        total_tokens=18,
        output_tokens_details=SimpleNamespace(reasoning_tokens=4),
    )


def _items_response(
    *,
    status: str,
    output: list[object],
    reason: object = _ABSENT,
    usage: SimpleNamespace | None = None,
) -> SimpleNamespace:
    payload: dict[str, object] = {"status": status, "output": output, "usage": usage}
    if reason is not _ABSENT:
        payload["incomplete_details"] = SimpleNamespace(reason=reason)
    return SimpleNamespace(**payload)


def _ceiling_output() -> list[object]:
    return [
        _reasoning_item(0, _REASONING_BODY),
        _reasoning_item(1, ""),
        _reasoning_item(2, ""),
        _message_dict(("good", "bye")),
        _message_dict(("world",)),
        _function_call(json.dumps({"code": 'return "should-not-run"\n'})),
    ]


def _install_items(
    monkeypatch: pytest.MonkeyPatch,
    response: SimpleNamespace,
    *,
    stream: bool,
    calls: dict[str, object],
    deltas: tuple[str, ...] = (),
    thin_terminal: bool = False,
) -> None:
    async def _fake_aresponses(**kwargs: object) -> object:
        count = calls.get("n", 0)
        assert isinstance(count, int)
        calls["n"] = count + 1
        calls["kwargs"] = kwargs
        if not stream:
            return response

        async def _events() -> object:
            for delta in deltas:
                yield SimpleNamespace(type="response.output_text.delta", delta=delta)
            for index, item in enumerate(response.output):
                yield SimpleNamespace(
                    type="response.output_item.done",
                    output_index=index,
                    item=item,
                )
            event_type = (
                "response.completed"
                if response.status == "completed"
                else "response.incomplete"
            )
            yield SimpleNamespace(
                type=event_type,
                response=SimpleNamespace(
                    status=response.status,
                    output=[] if thin_terminal else list(response.output),
                    incomplete_details=getattr(response, "incomplete_details", None),
                    usage=getattr(response, "usage", None),
                ),
            )

        return _events()

    monkeypatch.setattr(
        "perdura.plugins.builtin.litellm.service.litellm.aresponses",
        _fake_aresponses,
    )


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("stream", "thin_terminal"),
    [(False, False), (True, False), (True, True)],
    ids=["body", "stream", "thin-terminal"],
)
@pytest.mark.parametrize("with_usage", [True, False])
async def test_an_item_ceiling_keeps_message_items_separate(
    monkeypatch: pytest.MonkeyPatch,
    stream: bool,
    thin_terminal: bool,
    with_usage: bool,
) -> None:
    service = _service(provider="responses", stream=stream)
    calls: dict[str, object] = {}
    _install_items(
        monkeypatch,
        _items_response(
            status="incomplete",
            output=_ceiling_output(),
            reason="max_messages",
            usage=_provider_usage() if with_usage else None,
        ),
        stream=stream,
        calls=calls,
        deltas=(_SENTINEL_DELTA,),
        thin_terminal=thin_terminal,
    )

    completion = (await _complete(service)).unwrap()

    assert calls["n"] == 1
    assert completion.finish_reason == "max_messages"
    assert len(completion.tool_calls) == 1
    assert completion.content == _CEILING_TEXT
    assert completion.reasoning_continuity is None
    assert completion.item_counts is not None
    assert completion.item_counts.reasoning == 3
    assert completion.item_counts.message == 2
    if with_usage:
        assert completion.usage.input_tokens == 11
        assert completion.usage.output_tokens == 7
        assert completion.usage.total_tokens == 18
        assert completion.usage.reasoning_tokens == 4
    else:
        assert completion.usage.input_tokens is None
        assert completion.usage.output_tokens is None
        assert completion.usage.total_tokens is None
        assert completion.usage.reasoning_tokens is None


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("stream", "thin_terminal"),
    [(False, False), (True, False), (True, True)],
    ids=["body", "stream", "thin-terminal"],
)
async def test_an_item_ceiling_with_only_reasoning_is_not_empty(
    monkeypatch: pytest.MonkeyPatch,
    stream: bool,
    thin_terminal: bool,
) -> None:
    service = _service(provider="responses", stream=stream)
    calls: dict[str, object] = {}
    _install_items(
        monkeypatch,
        _items_response(
            status="incomplete",
            output=[_reasoning_item(0, _REASONING_BODY), _reasoning_item(1, "")],
            reason="max_messages",
        ),
        stream=stream,
        calls=calls,
        deltas=(_SENTINEL_DELTA,),
        thin_terminal=thin_terminal,
    )

    completion = (await _complete(service)).unwrap()

    assert calls["n"] == 1
    assert completion.finish_reason == "max_messages"
    assert completion.tool_calls == ()
    assert completion.content == ""
    assert completion.item_counts is not None
    assert completion.item_counts.reasoning == 2
    assert completion.item_counts.message == 0
    assert completion.reasoning_continuity is None


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("stream", "thin_terminal"),
    [(False, False), (True, False), (True, True)],
    ids=["body", "stream", "thin-terminal"],
)
async def test_a_completed_reply_keeps_its_call_without_reasoning_replay(
    monkeypatch: pytest.MonkeyPatch,
    stream: bool,
    thin_terminal: bool,
) -> None:
    service = _service(provider="responses", stream=stream)
    reasoning = _reasoning_item(0, "kept-reasoning")
    reasoning["id"] = "rs-kept"
    reasoning["encrypted_content"] = "enc-kept"
    _install_items(
        monkeypatch,
        _items_response(
            status="completed",
            output=[reasoning, _function_call('{"code": "kept = 1\\n"}')],
        ),
        stream=stream,
        calls={},
        thin_terminal=thin_terminal,
    )

    completion = (await _complete(service)).unwrap()

    assert completion.finish_reason == "stop"
    assert completion.reasoning_continuity is None
    assert completion.tool_calls[0].arguments == {"code": "kept = 1\n"}


@pytest.mark.asyncio
@pytest.mark.parametrize("stream", [True, False])
@pytest.mark.parametrize(
    ("status", "reason", "finish"),
    [
        ("completed", _ABSENT, "stop"),
        ("incomplete", "content_filter", "content_filter"),
        ("incomplete", "max_output_tokens", "length"),
    ],
)
async def test_stop_length_and_content_filter_still_join_message_text(
    monkeypatch: pytest.MonkeyPatch,
    stream: bool,
    status: str,
    reason: object,
    finish: str,
) -> None:
    service = _service(provider="responses", stream=stream)
    if stream:
        output: list[object] = [
            _namespace_message("ITEM-ALPHA"),
            _namespace_message("ITEM-BETA"),
        ]
        deltas = ("alpha", "beta")
    else:
        output = [_namespace_message("alpha"), _namespace_message("beta")]
        deltas = ()
    _install_items(
        monkeypatch,
        _items_response(status=status, output=output, reason=reason),
        stream=stream,
        calls={},
        deltas=deltas,
    )

    completion = (await _complete(service)).unwrap()

    assert completion.finish_reason == finish
    assert completion.content == "alphabeta"
    assert completion.tool_calls == ()


@pytest.mark.asyncio
@pytest.mark.parametrize("stream", [True, False])
async def test_a_stop_sequence_on_an_item_ceiling_reply_stays_stop(
    monkeypatch: pytest.MonkeyPatch,
    stream: bool,
) -> None:
    service = _service(provider="responses", stream=stream)
    if stream:
        output: list[object] = [_namespace_message("ITEM")]
        deltas = ("alphaSTOP beta",)
    else:
        output = [_namespace_message("alphaSTOP beta")]
        deltas = ()
    _install_items(
        monkeypatch,
        _items_response(status="incomplete", output=output, reason="max_messages"),
        stream=stream,
        calls={},
        deltas=deltas,
    )

    completion = (await _complete(service, stop=["STOP"])).unwrap()

    assert completion.finish_reason == "stop"
    assert completion.content == "alpha"


@pytest.mark.asyncio
@pytest.mark.parametrize("stream", [True, False])
async def test_steered_stays_a_distinct_strict_reason(
    monkeypatch: pytest.MonkeyPatch,
    stream: bool,
) -> None:
    service = _service(provider="responses", stream=stream)
    calls: dict[str, object] = {}
    _install_items(
        monkeypatch,
        _items_response(
            status="incomplete",
            output=[
                _namespace_message("kept"),
                _function_call('{"code": "kept = 1\\n"}'),
            ],
            reason="steered",
        ),
        stream=stream,
        calls=calls,
        deltas=("kept",) if stream else (),
    )

    completion = (await _complete(service)).unwrap()

    assert calls["n"] == 1
    assert completion.finish_reason == "steered"
    assert completion.content == "kept"
    assert completion.tool_calls[0].arguments == {"code": "kept = 1\n"}


@pytest.mark.asyncio
@pytest.mark.parametrize("stream", [True, False])
async def test_steered_still_rejects_truncated_arguments(
    monkeypatch: pytest.MonkeyPatch,
    stream: bool,
) -> None:
    service = _service(provider="responses", stream=stream)
    calls: dict[str, object] = {}
    _install_responses(
        monkeypatch,
        _response(
            status="incomplete",
            output=[_function_call(_TRUNCATED)],
            reason="steered",
        ),
        stream=stream,
        calls=calls,
    )

    completion = (await _complete(service)).unwrap()
    assert calls["n"] == 1
    assert completion.malformed_call is not None
    assert completion.malformed_call.arguments == _TRUNCATED


@pytest.mark.asyncio
async def test_a_chat_call_cut_at_the_output_limit_keeps_its_code(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A streamed Chat call the output limit cut is its raw arguments, not a
    malformed reply, so its code reaches the length policy."""

    service = _service(provider="openai", stream=True)
    chunks = [
        SimpleNamespace(
            choices=[
                SimpleNamespace(
                    delta=SimpleNamespace(
                        content="",
                        tool_calls=[
                            SimpleNamespace(
                                index=0,
                                id="call_1" if index == 0 else None,
                                function=SimpleNamespace(
                                    name="execute_python" if index == 0 else None,
                                    arguments=part,
                                ),
                            )
                        ],
                    ),
                    finish_reason=None,
                )
            ],
            usage=None,
        )
        for index, part in enumerate((_TRUNCATED[:10], _TRUNCATED[10:]))
    ]
    chunks.append(
        SimpleNamespace(
            choices=[
                SimpleNamespace(
                    delta=SimpleNamespace(content=""), finish_reason="length"
                )
            ],
            usage=None,
        )
    )

    async def _chunks() -> object:
        for chunk in chunks:
            yield chunk

    async def _fake_acompletion(**kwargs: object) -> ChatSdkStream[SimpleNamespace]:
        del kwargs
        return ChatSdkStream(_chunks())

    monkeypatch.setattr(
        "perdura.plugins.builtin.litellm.service.litellm.acompletion",
        _fake_acompletion,
    )
    result = await _complete(service)

    completion = result.unwrap()
    assert completion.finish_reason == "length"
    assert completion.tool_calls == ()
    assert completion.content == _TRUNCATED


@pytest.mark.asyncio
async def test_a_responses_call_cut_before_its_done_event_keeps_its_code(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A Responses call the limit cut before its done event, absent from the
    terminal snapshot, is read from its added event and argument deltas."""

    service = _service(provider="responses", stream=True)

    async def _fake_aresponses(**kwargs: object) -> object:
        del kwargs

        async def _events() -> object:
            yield SimpleNamespace(
                type="response.output_item.added",
                output_index=0,
                item=_function_call(""),
            )
            for part in (_TRUNCATED[:10], _TRUNCATED[10:]):
                yield SimpleNamespace(
                    type="response.function_call_arguments.delta",
                    output_index=0,
                    delta=part,
                )
            yield SimpleNamespace(
                type="response.incomplete",
                response=SimpleNamespace(
                    status="incomplete",
                    output=[],
                    incomplete_details=SimpleNamespace(reason="max_output_tokens"),
                    usage=None,
                ),
            )

        return _events()

    monkeypatch.setattr(
        "perdura.plugins.builtin.litellm.service.litellm.aresponses",
        _fake_aresponses,
    )
    result = await _complete(service)

    completion = result.unwrap()
    assert completion.finish_reason == "length"
    assert completion.tool_calls == ()
    assert completion.content == _TRUNCATED
