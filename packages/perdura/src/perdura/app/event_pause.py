"""The code that tells an Agent why one of its subscriptions stopped."""

from __future__ import annotations

from perdura.abi.notice.message import MessageSource
from perdura.abi.plugin.events import SubscriptionId
from perdura.kernel.context.code_run_definitions import SUBMIT_CODE_RUN, SubmitCodeRun
from perdura.kernel.context.code_run_state import (
    CodeRunSubmission,
    UnreadableRow,
    code_run_id_of,
)
from perdura.kernel.context.events.registration import unreadable_row_program
from perdura.kernel.context.reads import ContextRows
from perdura.kernel.execution.namespace_generation import (
    dump_namespace,
)
from perdura.kernel.execution.namespace_state import CodeRuntimePreparation
from perdura.kernel.execution.python_value import PythonValueGraph
from perdura.kernel.inbox.claims import goal_revision
from perdura.kernel.messaging.command import Command
from perdura.kernel.messaging.idempotency import (
    derive_intent_digest,
    derive_message_id,
)
from perdura.kernel.messaging.message_log import StoredRowInvalid
from perdura.primitive.identities import CommandId, OccurredAt


def tell_damage(
    rows: ContextRows,
    subscription_id: SubscriptionId,
    name: str | None,
    damage: StoredRowInvalid,
    *,
    at: OccurredAt,
    source: MessageSource,
    episode: str,
) -> Command:
    """Tell the Agent of a damaged row its subscription needs, and pause that.

    The code says it, and fails, as the last failure of any paused subscription
    does. It is told once for each `episode` of the same row.
    """

    command_id = CommandId(
        derive_intent_digest(
            "event.record-unreadable",
            str(subscription_id),
            damage.kind,
            damage.key,
            episode,
        )
    )
    code_run_id = code_run_id_of(command_id)
    return Command(
        command_id=command_id,
        name=SUBMIT_CODE_RUN,
        data=SubmitCodeRun(
            message_id=derive_message_id(CommandId(str(code_run_id)), 0),
            occurred_at=at,
            source=source,
            submission=CodeRunSubmission(
                code_run_id=code_run_id,
                context_id=rows.context.context_id,
                canonical_code=unreadable_row_program(damage),
                inputs=CodeRuntimePreparation(
                    args=PythonValueGraph(payload=dump_namespace({}))
                ),
                goal_revision=goal_revision(rows),
                title=name,
                subscription_id=subscription_id,
                unreadable=UnreadableRow(kind=damage.kind, key=damage.key),
            ),
        ),
    )


__all__ = ["tell_damage"]
