"""Code an Agent waits for stops being waited for when someone writes to it."""

from pathlib import Path

import pytest
from helpers.context_store import ContextStore, open_context_store
from helpers.conversation_rows import (
    AGENT,
    CONVERSATION_ROWS,
    post,
    running_code,
)
from helpers.work_rows import queued_inference
from perdura.kernel.communication.message_commands import POST_MESSAGE
from perdura.kernel.communication.message_rows import MESSAGE_COMMANDS
from perdura.kernel.context.code_run_state import CodeRunId
from perdura.kernel.inbox.waiting_rows import messages_ending_code_window
from perdura.primitive.identities import OccurredAt, OperationId


async def _waiting(store: ContextStore) -> tuple[str, ...]:
    return await store.read(
        lambda rows: messages_ending_code_window(rows, CodeRunId("run-build"))
    )


@pytest.mark.parametrize("maintenance", (False, True))
async def test_only_a_later_message_of_someone_else_ends_the_window(
    tmp_path: Path, maintenance: bool
) -> None:
    submission, claim, record = running_code("build")
    store = await open_context_store(
        tmp_path / "domain.db",
        *CONVERSATION_ROWS,
        queued_inference("turn", maintenance=maintenance),
        submission,
        claim,
        record.model_copy(
            update={
                "inference_id": OperationId("turn"),
                "submitted_at": OccurredAt(3.0),
            }
        ),
    )

    async def posted(name: str, **fields: object) -> None:
        await store.run(
            MESSAGE_COMMANDS, POST_MESSAGE, post(name, **fields), command_id=name
        )

    await posted("before", at=2.0)
    await posted("own", at=4.0, sender=AGENT)
    assert await _waiting(store) == ()
    await posted("later", at=5.0)
    assert await _waiting(store) == (() if maintenance else ("later",))
    await store.log.close()


async def test_a_message_an_inference_already_answers_does_not_wait(
    tmp_path: Path,
) -> None:
    submission, claim, record = running_code("build")
    store = await open_context_store(
        tmp_path / "domain.db",
        *CONVERSATION_ROWS,
        queued_inference("turn"),
        submission,
        claim,
        record.model_copy(update={"inference_id": OperationId("turn")}),
    )
    await store.run(
        MESSAGE_COMMANDS, POST_MESSAGE, post("asked", at=5.0), command_id="asked"
    )
    assert await _waiting(store) == ("asked",)
    await store.step(
        lambda tx: tx.put(
            queued_inference("answer").model_copy(
                update={
                    "origin": queued_inference("answer").origin.model_copy(
                        update={"input_message_id": "asked"}
                    )
                }
            )
        )
    )
    assert await _waiting(store) == ()
    await store.log.close()
