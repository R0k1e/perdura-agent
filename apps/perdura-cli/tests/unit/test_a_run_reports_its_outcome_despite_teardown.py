"""`perdura run` states its result, whatever teardown does.

The Host's shutdown is a separate act from completion: it releases processes and
namespaces after the outcome exists. A failure there must not discard or alter
that outcome. `run_command` is driven here with the Host replaced at the one seam
`CliDependencies.application_factory` names; everything the CLI does with the
outcome is real.
"""

from __future__ import annotations

import json
from collections.abc import AsyncIterator
from contextlib import asynccontextmanager
from types import SimpleNamespace
from unittest.mock import MagicMock

import click
import pytest
import typer
from perdura.app.application_boundary import (
    BoundaryProblem,
    UnavailableBoundaryError,
)
from perdura.cli.commands.run import run_command
from perdura.cli.context import CliDependencies
from perdura.contracts.public.context_completion import (
    ContextCompletionView,
    ContextStop,
)
from perdura.primitive.identities import ContextId
from returns.result import Failure, Success

_COMPLETED = ContextCompletionView(
    context_id=ContextId("ctx-1"), stop=ContextStop.COMPLETED, error=None, question=None
)
_UNREADABLE = UnavailableBoundaryError(problem=BoundaryProblem(message="refused"))


class _TeardownFailed(Exception):
    pass


class _ContextBoundary:
    def __init__(self, completion: object) -> None:
        self._completion = completion

    async def create(self, *args: object, **kwargs: object) -> object:
        del args, kwargs
        return Success(SimpleNamespace(context_id="ctx-1", channel_id="ch-1"))

    async def observe(self, *args: object, **kwargs: object) -> object:
        del args, kwargs
        return self._completion

    async def list_messages(self, *args: object, **kwargs: object) -> object:
        del args, kwargs
        return Success(SimpleNamespace(messages=()))


class _Factory:
    """A Host whose open succeeds, whose Context reaches `completion`, and whose
    close raises `teardown_error`."""

    def __init__(self, completion: object, teardown_error: BaseException) -> None:
        self._completion = completion
        self._teardown_error = teardown_error

    @asynccontextmanager
    async def open(self, **kwargs: object) -> AsyncIterator[SimpleNamespace]:
        del kwargs
        print("Host dependency diagnostic")
        try:
            boundary = _ContextBoundary(self._completion)
            yield SimpleNamespace(
                context_creation=boundary,
                context_completion=boundary,
                channels=boundary,
            )
        finally:
            raise self._teardown_error


def _execute_against(completion: object, teardown_error: BaseException, root) -> int:
    dependencies = CliDependencies(
        instance_explicit=False,
        store_root=root,
        backend_server_state=MagicMock(),
        application_factory=_Factory(completion, teardown_error),
        build_provider_dependencies=MagicMock(),
        remote_client_factory=MagicMock(),
    )
    context = typer.Context(click.Command("run"), obj=dependencies)
    return run_command(context, "do the task", model_id="fake-model", mcp_servers="[]")


def test_a_teardown_failure_leaves_the_success_result_and_exit_status(
    capsys: pytest.CaptureFixture[str],
    tmp_path,
) -> None:
    exit_status = _execute_against(
        Success(_COMPLETED), _TeardownFailed("host stuck"), tmp_path
    )

    captured = capsys.readouterr()
    assert exit_status == 0
    (line,) = captured.out.splitlines()
    assert json.loads(line)["outcome"] == "completed"
    assert "Host dependency diagnostic" in captured.err
    assert "host stuck" in captured.err


def test_a_teardown_failure_leaves_a_failed_run_failed(
    capsys: pytest.CaptureFixture[str],
    tmp_path,
) -> None:
    exit_status = _execute_against(
        Failure(_UNREADABLE), _TeardownFailed("host stuck"), tmp_path
    )

    captured = capsys.readouterr()
    assert exit_status == 2
    assert captured.out == ""
    assert "Host dependency diagnostic" in captured.err
    failure = json.loads(
        next(line for line in captured.err.splitlines() if line.startswith("{"))
    )
    assert failure["problem"]["message"] == "refused"
    assert failure["context_id"] == "ctx-1"
    for name, wait in (("read", False), ("wait", True)):
        assert failure[name] == {
            "context_id": "ctx-1",
            "path": "/api/v1/contexts/ctx-1/completion",
            "wait_for_result": wait,
        }
    assert "host stuck" in captured.err
