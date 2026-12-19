"""Which mailbox rows and context entries are protected from removal.

Each row declares its own protection (PROTECT-001..005). The
declaration is a pure function of one already-projected row -- its name, its
authority, its data and its guide -- so nothing about it is persisted and a
recorded snapshot renders and replays exactly as recorded. ``render_mailbox``
reads the answer; it holds no protection rule of its own. The tier decides
admission only: every row's gist is bounded by the one rule of
``agent_prompt_mailbox_fold``.
"""

from __future__ import annotations

from enum import StrEnum, unique

from perdura.abi.notice.message import MessageAuthority
from perdura.abi.notice.message_transform import (
    AgentVisibleMessage,
    MailboxItemKind,
    is_tool_result_envelope,
    mailbox_item_kind,
)
from perdura.kernel.execution.step_report import STEP_REPORT, StepReportOutcome

_TOOL_RESULT_SUFFIX = ".tool_result"


@unique
class MailboxRowProtection(StrEnum):
    """The closed set of admission tiers, highest first.

    ``CONTROL`` rows are admitted first and evicted last. ``ORDINARY`` rows
    share what is left.
    """

    CONTROL = "control"
    ORDINARY = "ordinary"

    @property
    def rank(self) -> int:
        """Admission order, ascending; eviction order is the reverse."""

        return _RANK[self]


_RANK = {
    MailboxRowProtection.CONTROL: 0,
    MailboxRowProtection.ORDINARY: 1,
}


def mailbox_row_protection(message: AgentVisibleMessage) -> MailboxRowProtection:
    """The tier one row declares, from what the row already carries.

    ``CONTROL``: a row that carries a contributed guide; a plugin tool result
    that carries an error; a failed ``step.report``; a user's own
    ``communication.message_posted``. Every other row is ``ORDINARY``.
    """

    if message.guide:
        return MailboxRowProtection.CONTROL
    name = message.meta.name
    data = message.data
    if mailbox_item_kind(name) is MailboxItemKind.MESSAGE:
        if message.meta.authority is MessageAuthority.USER:
            return MailboxRowProtection.CONTROL
        return MailboxRowProtection.ORDINARY
    if name == STEP_REPORT:
        if data.get("outcome") == StepReportOutcome.FAILED:
            return MailboxRowProtection.CONTROL
        return MailboxRowProtection.ORDINARY
    if str(name).endswith(_TOOL_RESULT_SUFFIX) and is_tool_result_envelope(data):
        error = data.get("error")
        if isinstance(error, str) and error:
            return MailboxRowProtection.CONTROL
    return MailboxRowProtection.ORDINARY


# The context entries an inference must always see. An Agent's edit that
# removes or rewrites one of them is undone at settlement, and the omission
# fallback never drops one: the same CONTROL tier, applied to context entries.
REQUIRED_CONTEXT_KINDS = frozenset(
    {
        "instructions",
        "work_item",
        "running_code",
        "card",
        "needs_decision",
    }
)


def context_entry_protection(kind: str) -> MailboxRowProtection:
    """The tier of one context entry: CONTROL for a required item."""

    if kind in REQUIRED_CONTEXT_KINDS:
        return MailboxRowProtection.CONTROL
    return MailboxRowProtection.ORDINARY
