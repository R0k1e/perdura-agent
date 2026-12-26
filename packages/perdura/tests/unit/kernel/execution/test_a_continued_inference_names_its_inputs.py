"""An Inference that ran full hands every input it left open to the next one."""

import json
from pathlib import Path
from typing import Any

from helpers.context_store import SOURCE
from helpers.conversation_rows import post
from helpers.damaged_rows import damaged_store_rows
from helpers.lived_context import LivedContext, open_lived_context
from perdura.abi.plugin.endpoint import context_endpoint_id
from perdura.kernel.communication.context_opening import operator_channel_id
from perdura.kernel.communication.message_commands import POST_MESSAGE
from perdura.kernel.context.code_run_definitions import (
    END_FULL_INFERENCE,
    EndFullInference,
)
from perdura.kernel.context.code_run_state import InferenceAdmission, InferenceExecution
from perdura.kernel.context.configuration_rows import kept_configuration
from perdura.kernel.context.rows import CODE_RUN_RECORD, INPUT
from perdura.kernel.execution.inference_prompt import render_inference_prompt
from perdura.primitive.identities import MessageId, OccurredAt


async def _input(
    context: LivedContext, admission: InferenceAdmission
) -> dict[str, Any]:
    rendered = await context.store.read(
        lambda rows: render_inference_prompt(
            rows,
            InferenceExecution(
                admission=admission,
                configuration=kept_configuration(rows, admission.configuration_ref),
            ),
            admission.origin,
        )
    )
    segments = rendered.snapshot.context_segments
    assert segments is not None
    line = segments.volatile.split("[Input]\n", 1)[1].splitlines()[0]
    return json.loads(line)


async def _runs_full(context: LivedContext, inference: InferenceAdmission) -> MessageId:
    """Its code ran, and the next model request does not fit."""

    name = f"r_{inference.origin.operation_id}"
    await context.ends(await context.runs(name, inference))
    full = MessageId(f"{inference.origin.operation_id}:full")
    await context.happens(
        END_FULL_INFERENCE,
        EndFullInference(
            context_id=context.store.context_id,
            inference_origin=inference.origin,
            reason="The request is too large",
            message_id=full,
            occurred_at=OccurredAt(context.time),
            source=SOURCE,
        ),
    )
    return full


async def _replies(context: LivedContext, to: MessageId) -> None:
    own = context.store.context_id
    await context.happens(
        POST_MESSAGE,
        post(
            f"reply to {to}",
            sender=context_endpoint_id(own),
            at=context.time,
            channel_id=operator_channel_id(own),
            reply_to=to,
        ),
    )


async def _settled_code(context: LivedContext, name: str) -> MessageId:
    """Code of an earlier turn settles after it, as an input of its own."""

    first = await context.answers(await context.hears(f"Start {name}"))
    claim = await context.runs(name, first)
    await context.concludes(first, turn=1)
    await context.ends(claim)
    record = await context.store.read(lambda rows: rows.get(CODE_RUN_RECORD, name))
    assert record is not None and record.settled_message_id is not None
    return record.settled_message_id


async def test_inputs_claimed_together_are_all_named(tmp_path: Path) -> None:
    context = await open_lived_context(tmp_path / "context.db")
    try:
        settled = await _settled_code(context, "r_early")
        first, second = await context.hears("first"), await context.hears("second")
        full = await _runs_full(
            context, await context.answers(first, claims=(second, settled))
        )
        named = await _input(context, await context.goes_on(full))
        assert named["continue"]["message_id"] == "first"
        also = named["continue_also"]
        # In the order they arrived.
        assert also[0]["code_run_settled"] == "r_early"
        assert also[1]["message_id"] == "second"
        assert "these inputs" in named["note"]
    finally:
        await context.close()


async def test_a_second_full_context_keeps_them(tmp_path: Path) -> None:
    context = await open_lived_context(tmp_path / "context.db")
    try:
        first, second = await context.hears("first"), await context.hears("second")
        full = await _runs_full(context, await context.answers(first, claims=(second,)))
        again = await _runs_full(context, await context.goes_on(full))
        named = await _input(context, await context.goes_on(again))
        assert named["continue"]["message_id"] == "first"
        assert [item["message_id"] for item in named["continue_also"]] == ["second"]
    finally:
        await context.close()


async def test_a_full_inference_claimed_beside_a_message_names_its_inputs(
    tmp_path: Path,
) -> None:
    context = await open_lived_context(tmp_path / "context.db")
    try:
        first, second = await context.hears("first"), await context.hears("second")
        full = await _runs_full(context, await context.answers(first, claims=(second,)))
        third = await context.hears("third")
        named = await _input(context, await context.answers(third, claims=(full,)))
        assert named["message_id"] == "third"
        (left,) = named["claimed"]
        assert left["continue"]["message_id"] == "first"
        assert [item["message_id"] for item in left["continue_also"]] == ["second"]
    finally:
        await context.close()


async def test_a_message_that_got_a_reply_is_handed_on_and_marked(
    tmp_path: Path,
) -> None:
    context = await open_lived_context(tmp_path / "context.db")
    try:
        first, second = await context.hears("first"), await context.hears("second")
        third = await context.hears("third")
        taken = await context.answers(first, claims=(second, third))
        await _replies(context, second)
        named = await _input(
            context, await context.goes_on(await _runs_full(context, taken))
        )
        assert "replied" not in named["continue"]
        marked = {
            item["message_id"]: item.get("replied", False)
            for item in named["continue_also"]
        }
        assert marked == {"second": True, "third": False}
    finally:
        await context.close()


async def test_a_damaged_input_is_handed_on_as_lost(tmp_path: Path) -> None:
    path = tmp_path / "context.db"
    context = await open_lived_context(path)
    try:
        settled = await _settled_code(context, "r_early")
        first, second = await context.hears("first"), await context.hears("second")
        full = await _runs_full(
            context, await context.answers(first, claims=(settled, second))
        )
        goes_on = await context.goes_on(full)
        with damaged_store_rows(path, INPUT.name, keys=(str(settled),)):
            named = await _input(context, goes_on)
        assert named["continue"]["message_id"] == "first"
        lost, other = named["continue_also"]
        assert lost["input"]["message_id"] == settled
        assert "unreadable" in lost["input"]
        assert other["message_id"] == "second"
    finally:
        await context.close()
