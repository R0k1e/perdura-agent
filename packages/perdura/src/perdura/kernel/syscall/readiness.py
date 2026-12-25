"""Readiness carried by the same-owner terminal that caused it."""

from perdura.abi.notice.message import Message, RuntimeMessageSource
from perdura.abi.tool.handle_ready import HandleReady
from perdura.kernel.messaging.projected_identity import projected_id
from perdura.kernel.operation.handle_ready import HANDLE_READY
from perdura.kernel.syscall.messages import OUTCOME_BY_END_NAME, SyscallEnded


def terminal_readiness(anchor: Message) -> Message | None:
    payload = anchor.data
    if not isinstance(payload, SyscallEnded):
        return None
    ready = payload.handle_ready
    source = anchor.meta.source
    if ready is None or not isinstance(source, RuntimeMessageSource):
        return None
    return Message(
        meta=anchor.meta.model_copy(
            update={
                "id": projected_id(anchor.meta.id, "handle_ready"),
                "name": HANDLE_READY,
                "source": source.model_copy(
                    update={"content_authority": ready.content_authority}
                ),
                "reply_to": None,
                "caused_by": anchor.meta.id,
            }
        ),
        data=HandleReady(
            operation_id=payload.operation_id,
            context_id=ready.context_id,
            owner_run_id=ready.owner_run_id,
            identity=ready.identity,
            operation=ready.operation,
            status=OUTCOME_BY_END_NAME[anchor.meta.name],
            error_summary=ready.error_summary,
        ),
    )
