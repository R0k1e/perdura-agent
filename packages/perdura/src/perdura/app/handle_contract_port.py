"""Single narrow read capability for declared Handle contracts."""

from __future__ import annotations

from typing import Protocol

from perdura.abi.tool.specification import HandleSpec


class HandleContractReadPort(Protocol):
    """Resolve recorded handle type names to the contracts declared for them."""

    def declared_handle_contracts(
        self,
        handle_types: frozenset[str],
    ) -> tuple[HandleSpec, ...]:
        """Return one contract per requested type this instance declares.

        A type the instance does not declare is absent from the result rather
        than represented: a recorded observation always outlives the process
        that produced it, and a declaration is a fact about the running
        instance, so the join is a subset by construction.
        """
        ...


__all__ = ["HandleContractReadPort"]
