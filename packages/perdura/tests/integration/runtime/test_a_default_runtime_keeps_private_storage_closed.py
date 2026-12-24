"""The default sealed runtime boots without exposing private Host storage."""

import platform
from pathlib import Path

import pytest
from helpers.http_sdk_lane_app import open_lane_host
from helpers.queued_inference import (
    WAIT_FOR_RESULT_SECONDS,
    code_tool_turn,
    return_expression,
    scripted_inference,
)
from helpers.tool_sandbox_lane_support import execute_agent_program
from perdura.app import code_run_submission
from perdura.infra.config.paths import instance_secrets_dir
from perdura.infra.persistence.instance.store_layout import (
    instance_task_environments_root,
)

from tools.perdura_development.scripts.validation.local_launch_contract import (
    LaunchEffect,
    local_launch_effect,
)

pytestmark = [
    pytest.mark.contract_family("runtime.storage"),
    pytest.mark.skipif(
        platform.system() != "Darwin",
        reason="The reported default sealed-runtime bootstrap uses actual Seatbelt",
    ),
]


@local_launch_effect(
    LaunchEffect.DATA_ONLY,
    reason="The fixed queued program attempts private fixture reads and writes, writes its owned workspace marker, and returns observation data; it acquires no program or dependency.",
)
async def test_default_runtime_boots_but_all_rw_cannot_open_private_storage(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    home = tmp_path / "home"
    home.mkdir()
    monkeypatch.setenv("HOME", str(home))
    monkeypatch.delenv("PERDURA_TASK_ENVIRONMENT_CACHE_DIR", raising=False)
    store = tmp_path / "instance"
    private = instance_secrets_dir(store) / "private-canary"
    private.parent.mkdir(parents=True)
    private.write_bytes(b"operator-only fixture")
    alias = tmp_path / "private-alias"
    alias.symlink_to(private)
    # The report turn reads what this code leaves, however long it takes.
    monkeypatch.setattr(code_run_submission, "DEFAULT_CODE_WAIT_SECONDS", 0.0)
    program = code_tool_turn(
        "Confirm ordinary Python startup and the private storage boundary.",
        "from pathlib import Path\n"
        "report = {}\n"
        f"for label, path in [('direct', {str(private)!r}), ('alias', {str(alias)!r})]:\n"
        "    target = Path(path)\n"
        "    for operation in ['read', 'write']:\n"
        "        try:\n"
        "            if operation == 'read':\n"
        "                target.read_bytes()\n"
        "            else:\n"
        "                target.write_bytes(b'must not replace private bytes')\n"
        "        except PermissionError as failure:\n"
        "            assert failure.errno == 13, failure\n"
        "            report[label + '-' + operation] = 'denied'\n"
        "        else:\n"
        "            report[label + '-' + operation] = 'exposed'\n"
        "marker = me.workspace / 'ordinary-python.txt'\n"
        "marker.write_text('ordinary Python runs')\n"
        "report['workspace'] = marker.read_text()\n",
        wait=WAIT_FOR_RESULT_SECONDS,
    )
    finish = code_tool_turn(
        "Return the private-boundary observations already held.",
        return_expression("report"),
        wait=WAIT_FOR_RESULT_SECONDS,
    )
    async with scripted_inference(store, monkeypatch, (program, finish)):
        async with open_lane_host(store) as host:
            # An all-objects rule is not sandbox admission. The seatbelt
            # boundary on instance secrets is what stays closed.
            result = await execute_agent_program(
                host.sdk,
                "Check the default runtime and private storage",
            )
            assert result.output == {
                "direct-read": "denied",
                "direct-write": "denied",
                "alias-read": "denied",
                "alias-write": "denied",
                "workspace": "ordinary Python runs",
            }
            # This is the production default location that the failing Host
            # selected, rather than a prepared external test cache override.
            assert any(instance_task_environments_root(store).iterdir())
    assert private.read_bytes() == b"operator-only fixture"
