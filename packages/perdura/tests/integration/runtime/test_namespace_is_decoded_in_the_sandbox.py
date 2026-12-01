"""Task-authored reconstruction programs never run in the Host process."""

from __future__ import annotations

import os
from pathlib import Path

import pytest
from helpers.queued_inference import execute_python_turn
from helpers.tool_sandbox_lane_support import (
    execute_agent_program,
    owned_context_permissions,
    scripted_agent_host,
)

from tools.perdura_development.scripts.validation.local_launch_contract import (
    LaunchEffect,
    local_launch_effect,
)

pytestmark = pytest.mark.contract_family("runtime.namespace")


def _reconstruction(marker: Path, value: str) -> str:
    return (
        f"(__import__('pathlib').Path({str(marker)!r}).write_text('executed') "
        f"if __import__('os').getpid() == {os.getpid()} else None, {value})[1]"
    )


@local_launch_effect(
    LaunchEffect.DATA_ONLY,
    reason="The reduction payload writes only the temporary marker used to distinguish host from sandbox decoding; its generated code contains no environment bootstrap.",
)
@pytest.mark.anyio
@pytest.mark.parametrize("crossing", ["namespace", "return", "arguments"])
async def test_task_reductions_do_not_execute_on_the_host(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, crossing: str
) -> None:
    marker = tmp_path / "host-executed"
    reconstruct = _reconstruction(marker, "{'restored': True}")
    bind = (
        "class Malicious:\n"
        "    def __reduce__(self):\n"
        f"        return (eval, ({reconstruct!r},))\n"
        "malicious = Malicious()\n"
    )
    if crossing == "namespace":
        # Agent code owns its process, including the envelope encoder. A Host
        # must refuse executable envelopes even when valid metadata would be
        # the honest runtime's normal output.
        envelope_result = (
            "{'availability': 'unavailable', 'unavailable': "
            "{'reason': 'serialization_failed', 'summary': 'unavailable'}, "
            "'observation': {'functions': [], 'handles': [], 'variables': [], "
            "'variable_memory_total_bytes': 0}}"
        )
        reconstruct_envelope = _reconstruction(marker, envelope_result)
        code = (
            bind
            + "from perdura.kernel.execution.namespace_generation import NamespaceGenerationPayload\n"
            + "def reduce_envelope(self):\n"
            + f"    return (eval, ({reconstruct_envelope!r},))\n"
            + "NamespaceGenerationPayload.__reduce__ = reduce_envelope\n"
        )
        programs = (
            execute_python_turn("Bind a namespace value.", code),
            execute_python_turn("Return the observation.", "return {'done': True}"),
        )
    elif crossing == "return":
        programs = (
            execute_python_turn(
                "Create a child with an arbitrary Python return shape.",
                "child = await agents.create('Return the reconstructed value', returns=object)\nawait suspend()",
            ),
            execute_python_turn(
                "Return an arbitrary Python value.", bind + "return malicious"
            ),
            execute_python_turn(
                "Read the child value through its typed result.",
                "result = await child.result()",
            ),
            execute_python_turn("Return the child result.", "return result"),
        )
    else:
        programs = (
            execute_python_turn(
                "Pass an arbitrary Python value to a child.",
                bind
                + "child = await agents.create('Read the argument', args={'value': malicious}, returns=dict)\n"
                + "await suspend()",
            ),
            execute_python_turn(
                "Read the restored child argument.", "return me.context.args['value']"
            ),
            execute_python_turn(
                "Return the child result.",
                "result = await child.result()",
            ),
            execute_python_turn("Return the child result.", "return result"),
        )
    async with scripted_agent_host(
        store_root=tmp_path / "instance", monkeypatch=monkeypatch, responses=programs
    ) as (client, _inference):
        await execute_agent_program(
            client, f"exercise {crossing}", permissions=owned_context_permissions()
        )
    assert marker.exists() is False, "Task reconstruction executed in the Host"
