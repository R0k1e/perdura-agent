"""Literal token check for a done_when revision that drops a required path.

A revise(done_when) that drops a path-like token still present in the Task
goal (a literal substring that was in the old claim and in the goal) is
refused. This is not NLP; semantic weakening that does not drop such a
token remains a prompt rule.
"""

from __future__ import annotations

import re

_PATH_OR_REQUIRED_TOKEN = re.compile(
    r"(?:(?:me\.(?:workdir|private|shared)|~|\.{0,2}/)[^\s,;:'\"]+"
    r"|[A-Za-z0-9_.-]+\.[A-Za-z][A-Za-z0-9]{1,7})"
)


def dropped_required_goal_tokens(
    *,
    old_claim: str,
    new_claim: str,
    task_goal: str,
) -> tuple[str, ...]:
    """Path-like tokens in both the old claim and the Task goal, missing from the new claim."""

    required = frozenset(_PATH_OR_REQUIRED_TOKEN.findall(old_claim)) & frozenset(
        _PATH_OR_REQUIRED_TOKEN.findall(task_goal)
    )
    return tuple(sorted(token for token in required if token not in new_claim))


__all__ = ["dropped_required_goal_tokens"]
