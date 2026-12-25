"""The current-state section: one entry per live fact, from the Context's snapshots.

Each element below reads one kind of current fact and returns its entries;
``CURRENT_STATE_ELEMENTS`` lists them in prompt order, and a new kind of
current fact is one more element there. Entry ids are stable names of the
fact they show (``work:w_…``, ``var:invoices``), so an Agent's hide or rewrite
of an entry, stored as a ``StateOverride``, holds until that fact's own text
changes.
"""

from __future__ import annotations

WORKSPACE_ENTRY_PREFIX = "workspace:"


__all__ = [
    "WORKSPACE_ENTRY_PREFIX",
]
