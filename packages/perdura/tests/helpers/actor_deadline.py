"""Explicit bounded Actor deadline for standalone test use cases."""

from __future__ import annotations

from perdura.kernel.operation.deadline import LocalDeadline, create_local_deadline

ACTOR_TEST_TIMEOUT_SECONDS = 30.0

# The budget a test PythonRuntimeActor gets for recording one Step outcome. It
# is generous on purpose: every test here expects settlement to succeed, so a
# tight value would only turn a slow machine into a flake.
ACTOR_TEST_SETTLEMENT_TIMEOUT_SECONDS = 30.0


def actor_test_deadline() -> LocalDeadline:
    return create_local_deadline(ACTOR_TEST_TIMEOUT_SECONDS)


__all__ = [
    "ACTOR_TEST_SETTLEMENT_TIMEOUT_SECONDS",
    "ACTOR_TEST_TIMEOUT_SECONDS",
    "actor_test_deadline",
]
