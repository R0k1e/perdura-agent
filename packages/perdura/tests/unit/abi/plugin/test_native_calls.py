"""A reply's native calls cross the ABI as its first call and the rest.

ONE-CALL-001/002/003.
"""

from __future__ import annotations

import pytest
from perdura.abi.plugin.native_calls import (
    NO_NATIVE_CALLS,
    NativeCallPart,
    native_calls,
)
from perdura.abi.plugin.provider import ModelAdditionalCall, ModelToolCall
from perdura.abi.plugin.responses_output import assemble_responses_output_items

_LOCATION = "test.native_calls"


def _part(
    call_id: object = "call_a",
    name: object = "execute_python",
    arguments: object = '{"code": "print(1)"}',
) -> NativeCallPart:
    return NativeCallPart(call_id=call_id, name=name, arguments=arguments)


def test_no_parts_are_no_calls() -> None:
    assert native_calls([], location=_LOCATION) == NO_NATIVE_CALLS


def test_the_first_call_is_the_tool_call_and_the_rest_are_kept_as_received() -> None:
    calls = native_calls(
        [
            _part(),
            _part(call_id="call_b", arguments={"code": "print(2)"}),
            _part(call_id=None, name=None, arguments="{not json"),
        ],
        location=_LOCATION,
    )

    assert calls.tool_calls == (
        ModelToolCall(
            call_id="call_a", name="execute_python", arguments={"code": "print(1)"}
        ),
    )
    assert calls.additional_calls == (
        ModelAdditionalCall(
            call_id="call_b", name="execute_python", arguments='{"code": "print(2)"}'
        ),
        ModelAdditionalCall(call_id=None, name=None, arguments="{not json"),
    )


@pytest.mark.parametrize(
    "first",
    [
        _part(arguments="{not json"),
        _part(arguments="[1]"),
        _part(arguments=None),
        _part(call_id=" "),
        _part(name=None),
    ],
)
def test_an_unreadable_first_call_is_retained_for_step_classification(
    first: NativeCallPart,
) -> None:
    calls = native_calls([first, _part(call_id="call_b")], location=_LOCATION)
    assert calls.tool_calls == ()
    assert calls.malformed_call is not None
    assert len(calls.additional_calls) == 1


def test_a_parsed_argument_object_is_left_for_step_code_validation() -> None:
    calls = native_calls([_part(arguments={"script": "print(1)"})], location=_LOCATION)
    assert calls.tool_calls[0].arguments == {"script": "print(1)"}
    assert calls.malformed_call is None


def _call(call_id: str) -> dict[str, object]:
    return {"type": "function_call", "id": f"fc_{call_id}", "call_id": call_id}


def test_streamed_items_are_the_source_in_output_index_order() -> None:
    first, second = _call("a"), _call("b")

    assert assemble_responses_output_items({1: second, 0: first}, [first, second]) == [
        first,
        second,
    ]


def test_a_repeated_identity_counts_once() -> None:
    call = _call("a")

    assert assemble_responses_output_items({0: call, 1: call}, [call]) == [call]


def test_a_terminal_only_identity_is_appended_after_the_stream() -> None:
    message = {"type": "message", "id": "msg_1"}
    call = _call("a")

    assert assemble_responses_output_items({0: message}, [call]) == [message, call]


def test_with_nothing_streamed_the_terminal_snapshot_is_the_source() -> None:
    first, second = _call("a"), _call("b")
    anonymous = {"type": "message"}

    assert assemble_responses_output_items({}, [first, anonymous, second]) == [
        first,
        anonymous,
        second,
    ]


def test_a_terminal_item_without_identity_is_not_matched_against_the_stream() -> None:
    call = _call("a")

    assert assemble_responses_output_items({0: call}, [{"type": "message"}]) == [call]
