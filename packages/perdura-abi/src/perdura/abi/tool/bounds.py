"""Declared Agent-facing bounds, filled from the constants that own them.

A text writes a bound as ``${name}``. ``DeclaredBound`` is the one row that
says which module attribute that name reads, and ``fill_bounds`` substitutes
the value that attribute has now. A placeholder no row declares, and a
declared name no text uses, are both refused.
"""

from __future__ import annotations

from collections.abc import Iterable, Sequence
from dataclasses import dataclass
from string import Template


@dataclass(frozen=True, slots=True)
class DeclaredBound:
    """One placeholder name and the constant it reads when filled."""

    name: str
    module: object
    attribute: str
    format: str = ""

    def rendered(self) -> str:
        """The owning constant's value as the Agent-facing text writes it."""

        value = getattr(self.module, self.attribute)
        return format(value, self.format) if self.format else str(value)


def fill_bounds(
    texts: Iterable[str],
    bounds: Sequence[DeclaredBound],
    *,
    owner: str,
) -> tuple[str, ...]:
    """``texts`` with every placeholder replaced by its declared value.

    A placeholder no name declares, and a declared name no text uses, are both
    refused: the first would reach the Agent unfilled, and the second is a
    bound the text stopped stating without the declaration saying so.
    """

    names = [bound.name for bound in bounds]
    if len(names) != len(set(names)):
        raise ValueError(f"{owner}: declared bound names are not unique")
    parameters = {bound.name: bound.rendered() for bound in bounds}
    templates = tuple(Template(item) for item in texts)
    invalid = sorted({item.template for item in templates if not item.is_valid()})
    if invalid:
        raise ValueError(
            f"{owner}: a text holds a malformed placeholder; count={len(invalid)}"
        )
    used = {name for item in templates for name in item.get_identifiers()}
    undeclared = sorted(used - parameters.keys())
    unused = sorted(parameters.keys() - used)
    if undeclared or unused:
        raise ValueError(
            f"{owner}: placeholders and declared bounds differ; "
            f"undeclared={undeclared!r} unused={unused!r}"
        )
    return tuple(item.substitute(parameters) for item in templates)


__all__ = ["DeclaredBound", "fill_bounds"]
