"""A Task installs into its own environment through me.packages."""

from __future__ import annotations

from pathlib import Path

import pytest
from helpers.context_completion import (
    RunOutcomeStatus,
    wait_for_store_completion,
)
from helpers.http_app import open_test_http_client
from helpers.queued_inference import (
    SCRIPTED_MODEL_ID,
    execute_python_turn,
    scripted_inference,
    written_report_return,
)
from helpers.tool_sandbox_lane_support import (
    read_written_json_object,
)
from perdura.sdk import (
    ContextCreateRequest,
    ContextCreateSpec,
    ContextId,
    IdempotencyKey,
)
from returns.result import Success

pytestmark = pytest.mark.contract_family("runtime.namespace")

_PACKAGE = "taskenvprobe"
_FIRST = "first"
_SECOND = "second"


def _install_reload_uninstall():
    return execute_python_turn(
        "Install a local wheel into this interpreter, reload an edit, then uninstall it.",
        """import base64
import hashlib
import importlib
import io
import sys
import zipfile
from pathlib import Path

PACKAGE = "taskenvprobe"
VERSION = "1.0.0"
FIRST = "VALUE = 'first'\\n"
SECOND = "VALUE = 'second'\\n"

def digest(data: bytes) -> str:
    encoded = base64.urlsafe_b64encode(hashlib.sha256(data).digest()).decode("ascii")
    return "sha256=" + encoded.rstrip("=")

def wheel_bytes(source: str) -> bytes:
    dist_info = f"{PACKAGE}-{VERSION}.dist-info"
    payload = source.encode("utf-8")
    metadata = (
        "Metadata-Version: 2.1\\n"
        f"Name: {PACKAGE}\\n"
        f"Version: {VERSION}\\n"
    ).encode("utf-8")
    wheel_meta = (
        "Wheel-Version: 1.0\\n"
        "Generator: taskenvprobe\\n"
        "Root-Is-Purelib: true\\n"
        "Tag: py3-none-any\\n"
    ).encode("utf-8")
    members = {
        f"{PACKAGE}/__init__.py": payload,
        f"{dist_info}/METADATA": metadata,
        f"{dist_info}/WHEEL": wheel_meta,
    }
    record = [f"{name},{digest(data)},{len(data)}" for name, data in members.items()]
    record.append(f"{dist_info}/RECORD,,")
    members[f"{dist_info}/RECORD"] = ("\\n".join(record) + "\\n").encode("utf-8")
    buffer = io.BytesIO()
    with zipfile.ZipFile(buffer, "w") as archive:
        for name, data in members.items():
            archive.writestr(name, data)
    return buffer.getvalue()

async def run(args):
    session = await shell.new_session()
    try:
        spawned = session.spawn(list(args))
        completed = await spawned
    finally:
        await session.close()
    return completed

wheel = Path(me.workspace) / f"{PACKAGE}-{VERSION}-py3-none-any.whl"
wheel.write_bytes(wheel_bytes(FIRST))
installation = me.packages.install(str(wheel))
await installation
imported = None
reloaded = None
import_error = None
copy_exit = None
copy_stderr = None
# get() raises when the install failed, so here the package is installed.
try:
    import taskenvprobe
    imported = taskenvprobe.VALUE
    draft = Path(me.workspace) / "taskenvprobe_edited.py"
    draft.write_text(SECOND, encoding="utf-8")
    copied = await run(["cp", str(draft), taskenvprobe.__file__])
    copy_exit = copied["exit_code"]
    copy_stderr = copied["stderr"]
    importlib.reload(taskenvprobe)
    reloaded = taskenvprobe.VALUE
except Exception as error:
    import_error = f"{type(error).__name__}: {error}"
removal = me.packages.remove(PACKAGE)
await removal
fresh = await run([sys.executable, "-c", "import taskenvprobe"])
report = {
    "imported": imported,
    "reloaded": reloaded,
    "import_error": import_error,
    "copy_exit": copy_exit,
    "copy_stderr": copy_stderr,
    "fresh_exit": fresh["exit_code"],
    "fresh_stderr": fresh["stderr"],
}
"""
        + written_report_return(),
    )


def _names_a_missing_module(stderr: str) -> bool:
    return "ModuleNotFoundError" in stderr or "ImportError" in stderr


@pytest.mark.environment_install
@pytest.mark.asyncio(loop_scope="session")
async def test_a_package_install_lands_in_this_interpreter_and_uninstall_leaves_the_next_process(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setenv("PERDURA_EXPERIMENTAL_ASYNC_RUNTIME", "1")
    store_root = tmp_path / "instance"
    async with scripted_inference(
        store_root, monkeypatch, (_install_reload_uninstall(),)
    ):
        async with open_test_http_client(store_root) as client:
            started = await client.contexts.create(
                ContextCreateRequest(
                    instructions="install into this interpreter",
                    spec=ContextCreateSpec(model_id=SCRIPTED_MODEL_ID, mcp_servers=()),
                ),
                idempotency_key=IdempotencyKey("run:task-environment"),
            )
            assert isinstance(started, Success), started
            receipt = started.unwrap()
            result = await wait_for_store_completion(
                store_root, ContextId(receipt.context_id)
            )
            assert isinstance(result, Success), result
            run = result.unwrap()
            assert run.status is RunOutcomeStatus.RETURNED, run.error
            report = await read_written_json_object(
                store_root,
                ContextId(run.context_id),
                context="task environment install",
            )
    assert report["imported"] == _FIRST
    assert report["import_error"] is None
    assert report["copy_exit"] == 0, report["copy_stderr"]
    assert report["reloaded"] == _SECOND
    assert report["fresh_exit"] != 0
    assert _names_a_missing_module(report["fresh_stderr"])
