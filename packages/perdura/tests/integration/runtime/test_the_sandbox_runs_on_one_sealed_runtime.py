"""Every sandbox runs on one sealed runtime over an empty Context environment.

Each Run is one real Agent run against a scripted provider in a new Context.
Its Step reports what the sandbox child sees: the distributions its Context
venv holds, where the runtime's `pydantic` was imported from, and the order of
the two import roots on `sys.path`.
"""

from __future__ import annotations

import dataclasses
from pathlib import Path

import anyio
import pydantic
import pytest
from helpers.context_completion import wait_for_context_completion
from helpers.http_app import open_test_http_client
from helpers.queued_inference import (
    SCRIPTED_MODEL_ID,
    execute_python_turn,
    return_expression,
    scripted_inference,
)
from helpers.runtime_budgets import RUNTIME_OBSERVATION_BUDGET_SECONDS
from helpers.tool_sandbox_lane_support import (
    execute_agent_program,
    owned_context_permissions,
)
from perdura.infra.runtime.execution.python_runtime_source import (
    PythonRuntimeSource,
)
from perdura.infra.runtime.execution.task_environment import SealedRuntime
from perdura.kernel.context.code_run_state import CodeRunOutcome
from perdura.sdk import (
    ContextCreateRequest,
    ContextCreateSpec,
    IdempotencyKey,
)
from perdura.sdk import ContextId as SDKContextId
from returns.result import Success

_REPORT_THE_ENVIRONMENT = execute_python_turn(
    "Report what this sandbox imports from where.",
    """import json
import sys
from pathlib import Path
import pydantic
listing = me.packages.list()
listed = json.loads((await listing)["stdout"])
runtime_root = str(Path(pydantic.__file__).resolve().parents[1])
context_root = next(
    entry for entry in sys.path
    if entry.startswith(sys.prefix) and entry.endswith("site-packages")
)
report = {
    "listed": listed,
    "runtime_root": runtime_root,
    "runtime_first": sys.path.index(runtime_root) < sys.path.index(context_root),
}""",
)


@pytest.mark.anyio
async def test_every_sandbox_of_two_hosts_imports_one_proven_runtime_over_an_empty_venv(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("PERDURA_EXPERIMENTAL_ASYNC_RUNTIME", "1")
    store_root = tmp_path / "instance"
    reports: list[object] = []
    async with scripted_inference(
        store_root,
        monkeypatch,
        (
            _REPORT_THE_ENVIRONMENT,
            execute_python_turn("Return the report.", return_expression("report")),
        )
        * 4,
    ) as inference:
        for host in range(2):
            async with open_test_http_client(store_root) as client:
                with anyio.fail_after(RUNTIME_OBSERVATION_BUDGET_SECONDS * 2):
                    for context in range(2):
                        requests_before = inference.request_count
                        run = await execute_agent_program(
                            client,
                            f"report the environment {host}.{context}",
                            permissions=owned_context_permissions(),
                        )
                        settlements = [
                            run.state.code_runs.settlement(record.code_run_id)
                            for record in run.state.code_runs.records
                        ]
                        assert settlements and all(
                            item is not None
                            and item.outcome is CodeRunOutcome.SUCCEEDED
                            for item in settlements
                        ), [item.detail if item else None for item in settlements]
                        reports.append(run.output)
                        # Two code calls and the final tool-result completion.
                        assert inference.request_count - requests_before == 3
        # Each native final expression is followed by a tool-result completion.
        assert inference.request_count == 12

    assert len(reports) == 4
    runtime_roots = set()
    for report in reports:
        assert isinstance(report, dict)
        assert report["listed"] == []
        assert report["runtime_first"] is True
        runtime_roots.add(report["runtime_root"])
    (runtime_root,) = runtime_roots
    assert not Path(runtime_root).is_relative_to(store_root.resolve())


_INSTALL_ANOTHER_PYDANTIC = execute_python_turn(
    "Install a different pydantic.",
    """installing = me.packages.install("pydantic-0.0.1-py3-none-any.whl")
installed = await installing""",
)
_READ_PYDANTIC = execute_python_turn(
    "Read which pydantic this Step imports.",
    """import pydantic
answer = {"warning": installed["warning"], "version": pydantic.VERSION}""",
)


@pytest.mark.anyio
@pytest.mark.environment_install
async def test_an_installed_runtime_distribution_warns_and_the_runtime_module_stays(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("PERDURA_EXPERIMENTAL_ASYNC_RUNTIME", "1")
    store_root = tmp_path / "instance"
    async with scripted_inference(
        store_root,
        monkeypatch,
        (
            execute_python_turn(
                "Write the wheel.",
                """import zipfile
with zipfile.ZipFile("pydantic-0.0.1-py3-none-any.whl", "w") as wheel:
    wheel.writestr("pydantic/__init__.py", "VERSION = '0.0.1'\\n")
    wheel.writestr("pydantic-0.0.1.dist-info/METADATA", "Metadata-Version: 2.1\\nName: pydantic\\nVersion: 0.0.1\\n")
    wheel.writestr("pydantic-0.0.1.dist-info/WHEEL", "Wheel-Version: 1.0\\nGenerator: probe\\nRoot-Is-Purelib: true\\nTag: py3-none-any\\n")
    wheel.writestr("pydantic-0.0.1.dist-info/RECORD", "")""",
            ),
            _INSTALL_ANOTHER_PYDANTIC,
            _READ_PYDANTIC,
            execute_python_turn("Return it.", return_expression("answer")),
        ),
    ):
        async with open_test_http_client(store_root) as client:
            with anyio.fail_after(RUNTIME_OBSERVATION_BUDGET_SECONDS):
                run = await execute_agent_program(
                    client, "install pydantic", permissions=owned_context_permissions()
                )

    assert isinstance(run.output, dict)
    assert run.output["version"] == pydantic.VERSION
    assert isinstance(run.output["warning"], str)
    assert run.output["warning"]


@pytest.mark.anyio
async def test_a_runtime_that_cannot_import_its_bootstrap_interrupts_its_code(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    unimportable = tmp_path / "no-runtime-here"
    unimportable.mkdir()
    select_source = SealedRuntime.require_python_runtime_source

    async def unimportable_source(self: SealedRuntime) -> PythonRuntimeSource:
        # The sandbox launches its bootstrap from the owner-selected source.
        source = await select_source(self)
        return dataclasses.replace(source, site_packages=unimportable)

    monkeypatch.setattr(
        SealedRuntime, "require_python_runtime_source", unimportable_source
    )
    store_root = tmp_path / "instance"
    # The model is asked first; the sandbox starts when its code runs. The
    # model then reads that its code was interrupted and ends the inference.
    async with scripted_inference(
        store_root,
        monkeypatch,
        (execute_python_turn("Run code.", "None"), "The code could not run."),
    ) as inference:
        async with open_test_http_client(store_root) as client:
            with anyio.fail_after(RUNTIME_OBSERVATION_BUDGET_SECONDS):
                created_result = await client.contexts.create(
                    ContextCreateRequest(
                        instructions="never runs its code",
                        spec=ContextCreateSpec(
                            model_id=SCRIPTED_MODEL_ID, mcp_servers=[]
                        ),
                    ),
                    idempotency_key=IdempotencyKey("unimportable-runtime"),
                )
                assert isinstance(created_result, Success), created_result
                result = await wait_for_context_completion(
                    client, SDKContextId(created_result.unwrap().context_id)
                )
        assert inference.request_count == 2
    assert isinstance(result, Success), result
    run = result.unwrap()
    (settlement,) = run.state.code_runs.settled
    assert settlement.outcome is CodeRunOutcome.INTERRUPTED
    assert settlement.detail == "The CodeRun process could not start"
    assert settlement.value_excerpt is None


pytestmark = pytest.mark.contract_family("runtime.namespace")
