"""Which context entries are protected from removal.

Each entry's protection (PROTECT-001..005) is a pure function of its kind, so
nothing about it is persisted. The tier decides admission only: every entry is
bounded by the one rule of ``agent_prompt_mailbox_fold``.
"""

from __future__ import annotations

from enum import StrEnum, unique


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
