"""``WorkItemHandle.refs`` keeps every cited ref in its place.

Inside an Agent Step each ref resolves to the object its coordinate reads
(covered end to end by the integration test for citing the description).
Where no bound view holds a ref -- here, no sandbox at all -- the ref stays in
position as an ``UnlocatedWorkRef`` naming its id and role, never dropped.
"""

from __future__ import annotations

from perdura.plugins.builtin.work.tools.work_handle import (
    UnlocatedWorkRef,
    WorkItemHandle,
)


def test_a_ref_no_bound_view_holds_keeps_its_place() -> None:
    handle = WorkItemHandle(
        context_id="context-1",
        work_item_id="work-1",
        ref_records=(
            {"message_id": "msg-description"},
            {"message_id": "msg-observation"},
        ),
    )

    refs = handle.refs

    assert refs == (
        UnlocatedWorkRef(message_id="msg-description"),
        UnlocatedWorkRef(message_id="msg-observation"),
    )
    assert "no Mailbox bound in this Step holds it" in repr(refs[0])
