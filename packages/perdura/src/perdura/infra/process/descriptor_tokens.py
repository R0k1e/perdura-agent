"""How argv names a descriptor whose number belongs to another process.

A descriptor's number is meaningful only where it is open. A command rendered by
one process and launched by another therefore cannot carry the number: the
launcher holds the same descriptor under its own. Naming it instead, and letting
the launcher rewrite the reference, is what allows a child to be executed with
nothing running between fork and exec -- no callback has to restore someone
else's numbering.

Kept free of third-party imports: both the process broker, which must stay
small, and the namespace-entry child module, which runs as its own `python -m`
program, render or resolve these tokens.
"""

from __future__ import annotations

from collections.abc import Mapping, Sequence
from typing import Final

DESCRIPTOR_TOKEN_PREFIX: Final = "@fd:"


def descriptor_token(host_descriptor: int) -> str:
    """Render the argv reference that a launcher rewrites to its own numbering."""
    if host_descriptor < 0:
        raise ValueError(
            "descriptor_token: an absent descriptor is rendered as its literal "
            f"sentinel, never as a token; host_descriptor={host_descriptor!r}"
        )
    return f"{DESCRIPTOR_TOKEN_PREFIX}{host_descriptor}"


def substitute_descriptor_tokens(
    argv: Sequence[str],
    renumbering: Mapping[int, int],
) -> tuple[str, ...]:
    """Replace every descriptor token with the number it took in this process."""
    rendered: list[str] = []
    for element in argv:
        if not element.startswith(DESCRIPTOR_TOKEN_PREFIX):
            rendered.append(element)
            continue
        declared = element[len(DESCRIPTOR_TOKEN_PREFIX) :]
        try:
            host_descriptor = int(declared)
        except ValueError as error:
            raise ValueError(
                "substitute_descriptor_tokens: descriptor token does not name a "
                f"descriptor; element={element!r}"
            ) from error
        if host_descriptor not in renumbering:
            raise ValueError(
                "substitute_descriptor_tokens: argv references a descriptor the "
                f"request did not declare; element={element!r} "
                f"declared={tuple(sorted(renumbering))!r}"
            )
        rendered.append(str(renumbering[host_descriptor]))
    return tuple(rendered)


__all__ = [
    "DESCRIPTOR_TOKEN_PREFIX",
    "descriptor_token",
    "substitute_descriptor_tokens",
]
