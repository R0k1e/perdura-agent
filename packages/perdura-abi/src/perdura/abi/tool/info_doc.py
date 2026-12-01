"""Pure documentation values shared across independently loaded Tool runtimes."""

from __future__ import annotations

from perdura.abi.tool.specification import HandleAttributeSpec
from pydantic import BaseModel, ConfigDict, Field


class InfoMember(BaseModel):
    """One tool or Handle method in a structured ``man()`` result."""

    model_config = ConfigDict(frozen=True, extra="forbid")

    name: str = Field(min_length=1)
    signature: str = Field(min_length=1)
    summary: str = ""


class InfoHandle(BaseModel):
    """One reachable Handle type in a structured ``man()`` result."""

    model_config = ConfigDict(frozen=True, extra="forbid")

    name: str = Field(min_length=1)
    summary: str = ""
    methods: tuple[InfoMember, ...] = ()
    attributes: tuple[HandleAttributeSpec, ...] = ()


class InfoDoc(BaseModel):
    """Frozen ``man()`` result: addressable members plus a human ``str``.

    ``text`` is the human-readable rendering; ``str(doc)`` returns it. Tests
    and Agents that search the prose use ``in`` against that rendering.
    """

    model_config = ConfigDict(frozen=True, extra="forbid")

    target: str | None = None
    kind: str = Field(min_length=1)
    summary: str = ""
    tools: tuple[InfoMember, ...] = ()
    handles: tuple[InfoHandle, ...] = ()
    related: tuple[str, ...] = ()
    text: str

    def __str__(self) -> str:
        return self.text

    def __contains__(self, item: object) -> bool:
        return str(item) in self.text

    def splitlines(self, keepends: bool = False) -> list[str]:
        return self.text.splitlines(keepends)

    def count(self, sub: str, start: int = 0, end: int | None = None) -> int:
        if end is None:
            return self.text.count(sub, start)
        return self.text.count(sub, start, end)
