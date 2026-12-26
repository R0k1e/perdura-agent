"""Hooks know a call by the name a release gave it, whatever it is called now."""

from __future__ import annotations

import json
from pathlib import Path

import pytest
from helpers.builtin_plugins import builtin_registry
from helpers.plugin_validation import validate_plugin
from perdura.abi.tool.visible_handles import ChannelHandle
from perdura.app.plugin_host.validation.model import RuleId, RuleSeverity
from perdura.primitive.identities import ContextId

_FIXTURES = Path(__file__).resolve().parents[2] / "fixtures"

# What v0.1.4 offered and nothing does any more: a hook on it has nothing left
# to act on, and its package is told so.
_WITHOUT_A_SUCCESSOR = {
    "agents.attach_reference",
    "agents.cancel_subscription",
    "agents.capabilities",
    "agents.deliveries",
    "agents.fetch",
    "agents.result",
    "events.action.msg",
    "events.action.spawn",
    "events.subscription.history",
    "suspend",
    "verify",
    "work.item.wait",
    "work.item.withdraw",
}


def test_every_released_name_is_known_to_hooks_or_has_no_successor() -> None:
    released = set(json.loads((_FIXTURES / "released_call_names.json").read_text()))
    assert released - builtin_registry().names_known_to_hooks() == _WITHOUT_A_SUCCESSOR


def test_a_hook_keeps_to_the_calls_its_name_had_in_the_release() -> None:
    released = set(json.loads((_FIXTURES / "released_call_names.json").read_text()))
    surfaces = builtin_registry()
    for present in released & surfaces.names_known_to_hooks():
        others = [
            call
            for name in released
            if name != present
            and (call := surfaces.released_call(present, name)) is not None
        ]
        kept = surfaces.released_call(present, present) is not None
        for call in others:
            assert call.present_name_was_another_call is not kept, (present, call)


@pytest.mark.parametrize(
    ("person", "reply", "method", "names"),
    [
        (True, "", "send", ["user_channel.send"]),
        (True, "message", "send", ["user_channel.send"]),
        (False, "", "send", []),
        (True, "message", "reply", ["user_channel_reply.reply"]),
        (False, "message", "reply", ["channel_reply.reply"]),
        (True, "", "messages", ["user_channel.messages"]),
        (True, "message", "messages", ["user_channel_reply.messages"]),
        (False, "message", "thread", ["channel_reply.thread"]),
        (False, "", "thread", []),
        (True, "", "request_secret", ["user_channel.request_secret"]),
        (True, "message", "request_input", ["user_channel_reply.request_input"]),
    ],
)
def test_a_channel_call_has_the_released_name_of_the_handle_it_was_made_on(
    person: bool, reply: str, method: str, names: list[str]
) -> None:
    handle = ChannelHandle(
        channel_id="channel",
        owner_context_id=ContextId("context"),
        person_present=person,
        reply_to_message_id=reply,
    )
    assert [
        call.name
        for call in handle.contract.released_as[method]
        if call.applies(handle.identity_data())
    ] == names


def test_a_hook_on_a_name_no_tool_has_is_named_and_its_package_accepted() -> None:
    known = builtin_registry().names_known_to_hooks()
    packages = _FIXTURES / "v0_1_4_plugins"
    (warning,) = validate_plugin(packages / "example_hook", hooked_names=known)
    assert warning.rule_id is RuleId.SURFACE_HOOK_SELECTS_NO_CALL
    assert warning.severity is RuleSeverity.WARNING
    assert "shell.run" in warning.remediation.problem
    assert not validate_plugin(packages / "hooks_by_tool_name", hooked_names=known)
