"""Shared module-owned documentation contract.

Architecture boundary: docs/architecture/agent-visible-tool-surfaces.md.
ModuleDocs owns prose only; callable signatures and runtime projections have
separate owners.
"""

from __future__ import annotations

import re

from perdura.abi.execution.scope_write import ScopeWriteRow
from perdura.abi.tool.bounds import DeclaredBound
from pydantic import BaseModel, ConfigDict, Field


class ItemDoc(BaseModel):
    """One Mailbox item kind a module delivers, as ``man('<name>')`` states it.

    ``name`` is the item's ``meta['name']``, the name the Agent reads on the
    item itself, so the item it holds is the lookup it needs.
    """

    model_config = ConfigDict(frozen=True, extra="forbid")

    name: str = Field(min_length=1)
    text: str = Field(min_length=1)


class ModuleDocs(BaseModel):
    """Static prose for one module.

    The tool-doc system has exactly three layers:

    - static prompt: first hop only
    - guide: next hop only
    - man(): low-frequency fallback only

    ``ModuleDocs`` owns only the static prompt and fallback prose. Runtime
    next-step guidance does not belong here; it belongs to mailbox guides,
    result guides, and other runtime-owned guide surfaces.

    Signatures are NOT stored here. A module's callable reference is rendered
    from registered contracts by ``perdura.abi.tool.catalog`` so the
    callable surface has one authority.

    Public-signature design rules:

    - the first visible call shape must already be directly callable
    - local helper names such as ``InputField`` or ``ChoiceOption`` must not
      be a prerequisite for the first call
    - when those fragments participate in public payload construction, expand
      them inline in the signature surface instead of hiding them here
    """

    model_config = ConfigDict(frozen=True, arbitrary_types_allowed=True)

    prompt_summary: str
    """Static-prompt first-hop summary only.

    This field should tell the agent what the module is for, which first
    entrypoint to try, or when to open ``man(...)``. It must not carry runtime
    next-step logic, setup state machines, or hidden payload structure.
    """

    info_doc: str = ""
    """Low-frequency ``man()`` fallback prose only.

    Use this field for lifecycle notes, constraints, examples, and navigation
    that stay below the first-hop surface. ``info_doc`` must not become a
    hidden second authority for the callable signatures themselves.
    """

    items: tuple[ItemDoc, ...] = ()
    """The Mailbox item kinds this module delivers, each a ``man()`` target."""

    scope_writes: tuple[ScopeWriteRow, ...] = ()
    """The scoped statement writes this module registers, from their declarations.

    A module page renders one table from the rows of the module and of every
    module beneath it; no page writes that table by hand.
    """

    bounds: tuple[DeclaredBound, ...] = Field(default=(), exclude=True)
    """The constants this module's Agent-facing texts state as ``${name}``.

    ``build_tool_docs_snapshot`` fills those placeholders from these rows so a
    bound that changes changes the man page. Excluded from dump: a row holds a
    live module object, and the snapshot stores filled text.
    """


def display_signature(signature: str) -> str:
    """Return an authored signature exactly as it renders.

    The authored ``signature`` is written in the same notation it renders in,
    so this function performs no rewriting of either surviving call form:

    - a module-owned or top-level callable's own qualified call, kept verbatim
      (``await agents.create(goal: str, ...) -> AgentHandle``, or a synchronous
      ``some.path(...)`` for a pure constructor)
    - a Handle method's ``def``/``async def`` declaration, carrying no
      receiver (``async def send(text: str, ...) -> CommunicationMessageHandle``)

    Only a leading assignment target (``result = ...``), never present in
    either of the two forms above, is stripped, so an authored string that
    happens to open with one is still rendered as the bare call or
    declaration.
    """
    normalized = signature.strip()
    normalized = re.sub(r"^[A-Za-z_][A-Za-z0-9_]*\s*=\s*await\s+", "", normalized)
    normalized = re.sub(r"^[A-Za-z_][A-Za-z0-9_]*\s*=\s*", "", normalized)
    return normalized


__all__ = [
    "ItemDoc",
    "ModuleDocs",
    "display_signature",
]
