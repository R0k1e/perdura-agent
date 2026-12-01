"""Python values cross child Context and Resource Handle boundaries without JSON coercion.

One root Context delegates three children in turn: a Python model value with a
typed return, a `list[str]` return, and a returned Resource Handle. Each root
Step that resumes on a child's result starts the next child, and the last one
writes the three reports the tests read.
"""

from __future__ import annotations

from pathlib import Path

import httpx
import pytest
from helpers.grounded_work_prelude import OBSERVE_INPUT_PROGRAM
from helpers.host_context_observation import wait_for_context_state
from helpers.host_state import host_server_state
from helpers.http_app import create_test_http_app, http_app_token
from helpers.queued_inference import (
    execute_python_turn,
    scripted_inference,
    written_report_return,
)
from helpers.tool_sandbox_lane_support import (
    observed_once,
    read_written_json_object,
)
from perdura.abi.json import JsonObject
from perdura.primitive.identities import ContextId
from perdura.sdk import (
    Client,
    ContextCreateRequest,
    ContextCreateSpec,
    ContextGoalStatus,
    IdempotencyKey,
)
from perdura.sdk import (
    ContextId as SDKContextId,
)
from returns.result import Success

_START_PYTHON_VALUE_CHILD = """from pydantic import BaseModel, ConfigDict

class Order(BaseModel):
    model_config = ConfigDict(frozen=True, extra="forbid")
    symbol: str
    usd: int

class Recommendation(BaseModel):
    model_config = ConfigDict(frozen=True, extra="forbid")
    approved: bool
    symbol: str

review_work = await work.create(
    "Receive the typed recommendation.",
    refs=[me.mailbox[0][0]],
    done_when=["the child result was received"],
)
await review_work.start()
review = await agents.create(
    "Review the Python Order and return a Recommendation.",
    args={"order": Order(symbol="BTC", usd=59900)},
    returns=Recommendation,
)
await review_work.wait(review)
await suspend()"""

_START_LIST_STR_CHILD = """paths_work = await work.create(
    "Receive the listed paths.",
    refs=[me.mailbox[0][0]],
    done_when=["the child result was received"],
)
await paths_work.start()
listed = await agents.create(
    "Return two markdown paths.",
    returns=list[str],
)
await paths_work.wait(listed)
await suspend()"""

_START_HANDLE_CHILD = """handle_work = await work.create(
    "Receive the child Context's Resource Handle.",
    refs=[me.mailbox[0][0]],
    done_when=["the child result was received"],
)
await handle_work.start()
handle_builder = await agents.create(
    "Start one shell.spawn and return its Handle.",
    returns=object,
)
await handle_work.wait(handle_builder)
await suspend()"""

_ROOT_START = execute_python_turn(
    "Delegating a Python model value.", _START_PYTHON_VALUE_CHILD
)

_PYTHON_VALUE_CHILD_DECIDE = execute_python_turn(
    "Deciding the review.",
    """recommendation = {
    "approved": me.context.args["order"].usd <= 60000,
    "symbol": me.context.args["order"].symbol,
}""",
)

# KEEP: child Context consumes this turn; the typed Recommendation is its return contract.
_PYTHON_VALUE_CHILD_RETURN = execute_python_turn(
    "Returning the declared recommendation.",
    """return recommendation""",
)

_ROOT_READ_PYTHON_VALUE = execute_python_turn(
    "Reading the materialized Python result and waiting on its completed child again.",
    """recommendation = await review.result()
recommendation_received = isinstance(recommendation, Recommendation)
recommendation_report = {
    "is_recommendation": recommendation_received,
    "approved": recommendation.approved,
    "symbol": recommendation.symbol,
}
await review_work.wait(review)
await suspend()
""",
)

_ROOT_READ_PYTHON_VALUE_AGAIN = execute_python_turn(
    "Reading the completed child's value again, then delegating a list of paths.",
    """again = await review.result()
recommendation_report["repeated_result"] = again == recommendation
await review_work.complete()
"""
    + _START_LIST_STR_CHILD,
)

# KEEP: child Context consumes this turn; list[str] is its return contract.
_LIST_STR_CHILD_RETURN = execute_python_turn(
    "Returning the declared paths.",
    """return ["a.md", "b.md"]""",
)

_ROOT_READ_LIST_STR = execute_python_turn(
    "Reading the materialized path list, then delegating a Resource Handle.",
    """paths = await listed.result()
await paths_work.complete()
path_report = {
    "paths": paths,
    "is_list": isinstance(paths, list),
}
"""
    + _START_HANDLE_CHILD,
)

_HANDLE_RESULT_CHILD = execute_python_turn(
    "Starting the shell invocation to hand back.",
    """session = await shell.new_session()
background = await session.spawn(["true"])""",
)

# KEEP: child Context consumes this turn; the Resource Handle is its return contract.
_HANDLE_RESULT_CHILD_RETURN = execute_python_turn(
    "Returning the started Resource Handle.",
    """return background""",
)

_ROOT_READ_HANDLE = execute_python_turn(
    "Reading through the returned Resource Handle.",
    """returned_handle = await handle_builder.result()
spawn_result = await returned_handle.get()
await handle_work.complete()
handle_report = {
    "is_shell_handle": type(returned_handle).__name__ == "ShellInvocationHandle",
    "exit_code": spawn_result["exit_code"],
}
local_session = await shell.new_session()
local_handle = await local_session.spawn(["true"])
local_result = await local_handle.get()
receiver_type_report = {
    "uses_callers_admitted_class": type(returned_handle) is type(local_handle),
    "local_exit_code": local_result["exit_code"],
}
await local_session.close()
child_reports = {
    "recommendation": recommendation_report,
    "paths": path_report,
    "handle": handle_report,
    "receiver_type": receiver_type_report,
}
"""
    + written_report_return("child_reports"),
)


async def _children_observation(
    root: Path, monkeypatch: pytest.MonkeyPatch
) -> JsonObject:
    root.mkdir(parents=True, exist_ok=True)
    store_root = root / "instance"
    responses = (
        OBSERVE_INPUT_PROGRAM,
        _ROOT_START,
        _PYTHON_VALUE_CHILD_DECIDE,
        _PYTHON_VALUE_CHILD_RETURN,
        _ROOT_READ_PYTHON_VALUE,
        _ROOT_READ_PYTHON_VALUE_AGAIN,
        _LIST_STR_CHILD_RETURN,
        _ROOT_READ_LIST_STR,
        _HANDLE_RESULT_CHILD,
        _HANDLE_RESULT_CHILD_RETURN,
        _ROOT_READ_HANDLE,
    )
    async with scripted_inference(store_root, monkeypatch, responses):
        app = create_test_http_app(store_root)
        async with app.router.lifespan_context(app):
            state = host_server_state(app)
            transport = httpx.ASGITransport(app=app)
            async with Client.connect(
                "http://perdura.test",
                transport=transport,
                token=http_app_token(app),
            ) as client:
                started_result = await client.contexts.create(
                    ContextCreateRequest(
                        goal=(
                            "delegate a Python model value, a list of paths and a "
                            "Resource Handle, and retrieve each typed result"
                        ),
                        spec=ContextCreateSpec(
                            model_id="fake-model",
                            mcp_servers=(),
                        ),
                    ),
                    idempotency_key=IdempotencyKey("run:agent-created-children"),
                )
                assert isinstance(started_result, Success), started_result
                started = started_result.unwrap()
                await wait_for_context_state(
                    state,
                    context_id=started.context_id,
                    predicate=lambda snapshot: snapshot.record.goal_outcome is not None,
                    what="the parent Context goal result",
                )
                result = await client.contexts.result(SDKContextId(started.context_id))
                assert isinstance(result, Success), result
                goal = result.unwrap()
            assert goal.status is ContextGoalStatus.RETURNED, goal.error
            return await read_written_json_object(
                store_root,
                ContextId(goal.context_id),
                context="child Context results output",
            )


async def _child_report(
    module_temp_root: Path, monkeypatch: pytest.MonkeyPatch, facet: str
) -> object:
    reports = await observed_once(
        module_temp_root,
        "agent-created-children",
        lambda attempt_root: _children_observation(attempt_root, monkeypatch),
    )
    return reports[facet]


@pytest.mark.anyio
async def test_child_context_python_values_survive_a_new_parent_execution(
    module_temp_root: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    assert await _child_report(module_temp_root, monkeypatch, "recommendation") == {
        "is_recommendation": True,
        "repeated_result": True,
        "approved": True,
        "symbol": "BTC",
    }


@pytest.mark.anyio
async def test_child_context_list_str_return_materializes_at_parent_result(
    module_temp_root: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    assert await _child_report(module_temp_root, monkeypatch, "paths") == {
        "paths": ["a.md", "b.md"],
        "is_list": True,
    }


@pytest.mark.anyio
async def test_context_result_rebuilds_a_resource_handle_from_its_typed_identity(
    module_temp_root: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    assert await _child_report(module_temp_root, monkeypatch, "handle") == {
        "is_shell_handle": True,
        "exit_code": 0,
    }


@pytest.mark.anyio
async def test_returned_resource_handle_uses_the_receivers_admitted_class(
    module_temp_root: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    assert await _child_report(module_temp_root, monkeypatch, "receiver_type") == {
        "uses_callers_admitted_class": True,
        "local_exit_code": 0,
    }


pytestmark = [
    pytest.mark.contract_family("runtime.execution"),
    pytest.mark.xdist_group("agent-created-children"),
]
