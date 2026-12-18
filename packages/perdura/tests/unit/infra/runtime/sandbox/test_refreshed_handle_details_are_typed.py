"""Details an authority refreshes onto a bound Handle keep the Handle's types."""

from __future__ import annotations

import warnings
from pathlib import Path

import pytest
from perdura.abi.plugin.events import EventFunctionAction, TimerAtSource
from perdura.abi.tool.handle_status import HandleStates
from perdura.infra.runtime.sandbox.bootstrap import TaskExecutionNamespace
from perdura.infra.runtime.sandbox.process_state import SandboxProcessContext
from perdura.kernel.execution.execution_identity import derive_run_runtime_identity
from perdura.kernel.execution.namespace_generation import HandleStateAssignment
from perdura.plugins.builtin.events.events import EventSubscriptionHandle
from perdura.primitive.identities import ContextId, RunId

_CONTEXT_ID = ContextId("context-refresh")
_RUN_ID = RunId("run-0")


def _namespace_holding_a_subscription(root: Path) -> TaskExecutionNamespace:
    namespace = TaskExecutionNamespace(
        SandboxProcessContext(
            patch={},
            workdir=str(root),
            context_id=_CONTEXT_ID,
            run_id=_RUN_ID,
            runtime_identity=derive_run_runtime_identity(_CONTEXT_ID, _RUN_ID, 1),
        ),
    )
    namespace["subscription"] = EventSubscriptionHandle(
        subscription_id="subscription-1",
        source=TimerAtSource(fire_at=1794561242.0),
    )
    return namespace


def _refresh(details: dict[str, object]) -> HandleStateAssignment:
    return HandleStateAssignment(
        handle_type="EventSubscriptionHandle",
        identity={"subscription_id": "subscription-1"},
        states=HandleStates(),
        details=details,  # type: ignore[arg-type]
    )


def test_a_refreshed_timer_subscription_serializes_without_a_warning(
    tmp_path: Path,
) -> None:
    namespace = _namespace_holding_a_subscription(tmp_path)
    namespace.apply_handle_states(
        (
            _refresh(
                {
                    "status": "active",
                    "fire_count": 1,
                    "source": {
                        "kind": "timer",
                        "schedule": "at",
                        "fire_at": 1794561242.0,
                    },
                    "action": {
                        "name": "tick",
                        "code": "async def tick(event):\n    pass\n",
                    },
                }
            ),
        )
    )

    handle = namespace["subscription"]
    with warnings.catch_warnings():
        warnings.simplefilter("error")
        dumped = handle.model_dump(mode="json")

    assert dumped["fire_count"] == 1
    assert dumped["source"]["fire_at"] == 1794561242.0
    assert dumped["action"]["name"] == "tick"
    assert isinstance(handle.source, TimerAtSource)
    assert isinstance(handle.action, EventFunctionAction)


def test_refreshed_details_that_do_not_fit_the_field_are_refused(
    tmp_path: Path,
) -> None:
    namespace = _namespace_holding_a_subscription(tmp_path)

    with pytest.raises(ValueError):
        namespace.apply_handle_states((_refresh({"source": {"kind": "timer"}}),))
