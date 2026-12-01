"""The bounds the static instruction states, read from the constants that own them.

``agent_definition.yaml`` writes a bound as ``${name}``. This module is the one
declaration of which constant each name is, so a bound that changes changes the
instruction with no edit to its text.
"""

from __future__ import annotations

from collections.abc import Iterable, Mapping
from types import SimpleNamespace

from perdura.abi.tool import async_result
from perdura.abi.tool.bounds import DeclaredBound, fill_bounds


def instruction_bounds(*, step_compute_seconds: float) -> tuple[DeclaredBound, ...]:
    """The constants the static instruction states, as declared rows.

    ``step_compute_seconds`` is the Step compute deadline. It is a setting of
    the Instance and not a constant, so the composition that gives the Step
    executor its deadline gives the same value here.
    """

    return (
        DeclaredBound(
            "get_settle_seconds", async_result, "AGENT_STEP_SETTLE_SECONDS", "g"
        ),
        DeclaredBound(
            "step_compute_seconds",
            SimpleNamespace(seconds=step_compute_seconds),
            "seconds",
            "g",
        ),
    )


def instruction_parameters(*, step_compute_seconds: float) -> Mapping[str, str]:
    """Each placeholder name with the value its owner has now, as written."""

    return {
        bound.name: bound.rendered()
        for bound in instruction_bounds(step_compute_seconds=step_compute_seconds)
    }


def fill_instruction_parameters(
    texts: Iterable[str], *, owner: str, step_compute_seconds: float
) -> tuple[str, ...]:
    """``texts`` with every placeholder replaced by its declared value."""

    return fill_bounds(
        texts,
        instruction_bounds(step_compute_seconds=step_compute_seconds),
        owner=owner,
    )


__all__ = [
    "fill_instruction_parameters",
    "instruction_bounds",
    "instruction_parameters",
]
