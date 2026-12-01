"""A wait condition is refused at registration when it reads a member that is not there.

The registration boundary is the Agent-visible ``wait`` tool: it turns the
condition an Agent wrote into the Work wait the kernel records. An expression
that reads ``message.name`` or ``message.data`` can never match the
``{meta, gist}`` binding, so nothing is recorded and the refusal states which
members exist.
"""

from __future__ import annotations

import pytest
from perdura.abi.json import JsonObject
from perdura.abi.tool.visible_handles import ConfirmationRequestHandle
from perdura.plugins.builtin.work.tools.work_handle import WorkItemHandle
from perdura.plugins.builtin.work.tools.work_handle_tools import wait
from perdura.primitive.identities import ContextId

_WORK_ITEM = WorkItemHandle(
    context_id=ContextId("context-registration"),
    work_item_id="work-item-registration",
    goal="await the timer notice",
)
_ANCHOR = ConfirmationRequestHandle(message_id="msg-anchor")


def _register(cel_condition: str) -> JsonObject:
    return wait.build_handle_method_data(
        _WORK_ITEM,
        {"target": _ANCHOR, "cel_condition": cel_condition},
    )


@pytest.mark.parametrize(
    "expression",
    (
        'message.name == "event.fired"',
        'message.data.subscription_id == "s"',
        'message.id == "m"',
    ),
)
def test_a_wait_reading_a_member_message_lacks_is_refused_naming_meta_and_gist(
    expression: str,
) -> None:
    with pytest.raises(ValueError) as refusal:
        _register(expression)

    assert "meta" in str(refusal.value)
    assert "gist" in str(refusal.value)
    assert expression in str(refusal.value)


@pytest.mark.parametrize(
    "expression",
    (
        'message.meta.name == "event.fired"',
        "has(message.gist.subscription_id)",
        'message.meta.name == "event.fired" && message.gist.subscription_id == "s"',
    ),
)
def test_a_wait_reading_meta_or_gist_is_registered_with_its_condition(
    expression: str,
) -> None:
    payload = _register(expression)
    match = payload["wait"]["matches"][0]

    assert payload["wait"]["kind"] == "message"
    assert match["reply_to"] == "msg-anchor"
    assert match["cel_condition"]["expression"] == expression
