"""Minting an Agent-visible WorkItem public name from its goal."""

from __future__ import annotations

from perdura.kernel.execution.work_item_public_name import (
    FALLBACK_PUBLIC_NAME,
    mint_work_item_public_name,
    slug_from_work_item_goal,
)


def test_slug_from_a_plain_goal() -> None:
    assert slug_from_work_item_goal("Alpha task.") == "alpha_task"


def test_slug_rejects_a_goal_that_cannot_be_a_public_name() -> None:
    assert slug_from_work_item_goal("...") is None
    assert slug_from_work_item_goal("42 start") is None


def test_mint_prefers_the_goal_slug_when_free() -> None:
    assert mint_work_item_public_name("Alpha task.", set()) == "alpha_task"


def test_mint_skips_taken_and_kernel_names() -> None:
    taken = {"alpha_task", FALLBACK_PUBLIC_NAME}
    assert mint_work_item_public_name("Alpha task.", taken) == "work_2"


def test_mint_walks_work_n_when_fallback_is_taken() -> None:
    taken = {FALLBACK_PUBLIC_NAME, "work_2", "work_3"}
    assert mint_work_item_public_name("!!!", taken) == "work_4"
