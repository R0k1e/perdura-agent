"""A notice about a source's health starts no Run for an Agent that is done.

A connection that keeps failing states each failure to its Context. Were each
one a reason to run, an Agent that returned would make a model request per
failure for as long as the connection stayed broken.
"""

import pytest
from helpers.context_definitions import context_message_registry
from helpers.declared_waker_fixtures import (
    CONTEXT_ID,
    RUN_ID,
    project_context_batch,
    state_with_prior_run,
)
from perdura.abi.execution.run_phase import RunPhase
from perdura.abi.tool.availability import AgentRole
from perdura.kernel.context.events.source_failure import (
    RecordSourceFailure,
    SourceHandling,
    SourceIdentity,
    SourceKind,
    decide_record_source_failure,
)
from perdura.kernel.context.state import ContextState
from perdura.kernel.context.wake_decision import context_input_wakes
from perdura.primitive.identities import MessageId, OccurredAt

_NOTICE = MessageId("telegram-notice")


def _workspace() -> ContextState:
    state = state_with_prior_run()
    record = state.record.model_copy(update={"layer": AgentRole.WORKSPACE})
    return state.model_copy(update={"record": record})


def _settled(state: ContextState, phase: RunPhase) -> ContextState:
    return state.model_copy(
        update={
            "runs": tuple(
                run.model_copy(update={"phase": phase})
                if run.invocation.run_id == RUN_ID
                else run
                for run in state.runs
            )
        }
    )


def _notified(state: ContextState, handling: SourceHandling) -> ContextState:
    notices = decide_record_source_failure(
        RecordSourceFailure(
            owner_context_id=CONTEXT_ID,
            source=SourceIdentity(kind=SourceKind.IM, platform="telegram", name="main"),
            handling=handling,
            item="photo" if handling is SourceHandling.ITEM_REFUSED else "",
            reason="" if handling is SourceHandling.RESTORED else "the stream failed",
            message_id=_NOTICE,
            occurred_at=OccurredAt(7),
        )
    )
    return project_context_batch(state, notices, definitions=context_message_registry())


def _wakes(state: ContextState) -> bool:
    return context_input_wakes(state, _NOTICE, context_message_registry())


@pytest.mark.parametrize("handling", list(SourceHandling))
def test_a_notice_waits_for_the_next_input_once_the_steps_returned(
    handling: SourceHandling,
) -> None:
    during = _settled(_notified(_workspace(), handling), RunPhase.SUCCEEDED)
    after = _notified(_settled(_workspace(), RunPhase.SUCCEEDED), handling)

    assert not _wakes(during)
    assert not _wakes(after)
    for state in (during, after):
        assert any(item.message_id == _NOTICE for item in state.conversation_inputs)


@pytest.mark.parametrize("handling", list(SourceHandling))
def test_a_notice_wakes_an_agent_that_is_still_waiting(
    handling: SourceHandling,
) -> None:
    state = _settled(_notified(_workspace(), handling), RunPhase.WAITING)

    assert _wakes(state)
