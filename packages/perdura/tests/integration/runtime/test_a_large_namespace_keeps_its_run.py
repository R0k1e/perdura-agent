"""A namespace the checkpoint cannot hold whole does not end its Run.

Real Runs under a low `rlimit_fsize_mb` bind values whose namespace cannot be
handed over as one object within that limit. The sandbox's own file-size
ceiling is what a shared-memory segment obeys, so nothing here is observable
through a stand-in. A value that cannot be pickled at all costs only its own
name in the same way.
"""

from __future__ import annotations

from pathlib import Path

import pytest
import yaml
from helpers.package_cache import LocalDistributionWheels, install_wheels_and_wait_turn
from helpers.queued_inference import execute_python_turn
from helpers.recorded_run import RecordedRun, run_and_record
from helpers.tool_sandbox_lane_support import owned_context_permissions
from perdura.abi.notice.agent_context import (
    AgentDataPlaneBufferOverLimitOmission,
    AgentDataPlaneUnserializableOmission,
)
from perdura.infra.config.paths import instance_config_path
from perdura.infra.persistence.context.layout import context_namespace_root
from perdura.infra.runtime.sandbox.namespace_generation_store import (
    context_namespace_generations_root,
)
from perdura.kernel.execution.namespace_generation import (
    NAMESPACE_GENERATION_FORMAT_REVISION,
    NamespaceGenerationDiskManifest,
    NamespaceValueGraphUnavailableReason,
)
from perdura.sdk import ContextGoalErrorCode

from tools.perdura_development.scripts.validation.local_launch_contract import (
    LaunchEffect,
    local_launch_effect,
)

pytestmark = [
    pytest.mark.xdist_group("large-namespace-keeps-its-run"),
    pytest.mark.contract_family("runtime.namespace"),
]

_FILE_SIZE_LIMIT_MB = 4
_FILE_SIZE_LIMIT_BYTES = _FILE_SIZE_LIMIT_MB * 1024 * 1024
_FRAME_BYTES = 2 * 1024 * 1024
_FRAME_COUNT = 8
_BIG_BYTES = 2 * _FILE_SIZE_LIMIT_BYTES

_KILL_THE_SANDBOX = execute_python_turn(
    "Ending this sandbox so the namespace is restored.",
    "import os, signal\nos.kill(os.getpid(), signal.SIGKILL)",
)
_BIND_FRAMES = f"""import numpy
frames = [numpy.full({_FRAME_BYTES // 8}, float(index)) for index in range({_FRAME_COUNT})]
first = frames[0]
tiny = numpy.arange(2)
frozen = numpy.arange(4096.0)
frozen.flags.writeable = False
cycle = [frames]
cycle.append(cycle)
"""


def _limit_file_size(store_root: Path) -> None:
    store_root.mkdir(parents=True, exist_ok=True)
    instance_config_path(store_root).write_text(
        yaml.safe_dump(
            {"runtime": {"security": {"rlimit_fsize_mb": float(_FILE_SIZE_LIMIT_MB)}}},
            sort_keys=True,
        ),
        encoding="utf-8",
    )


def _manifests(
    run: RecordedRun,
) -> tuple[tuple[Path, NamespaceGenerationDiskManifest], ...]:
    roots = (
        context_namespace_root(run.store_root, run.context_id),
        context_namespace_generations_root(run.store_root, run.context_id),
    )
    return tuple(
        (
            path.parent,
            NamespaceGenerationDiskManifest.model_validate_json(path.read_bytes()),
        )
        for root in roots
        for path in sorted(root.glob("*/manifest.json"))
    )


@local_launch_effect(
    LaunchEffect.DATA_ONLY,
    reason="The local no-frame program interpolates only namespace sizes and process limits into bytearray operations; installed-frame coverage is separately CI-owned.",
)
@pytest.mark.anyio
async def test_a_value_larger_than_the_file_size_limit_costs_only_its_name(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    store_root = tmp_path / "instance"
    _limit_file_size(store_root)
    run = await run_and_record(
        store_root,
        monkeypatch,
        (
            execute_python_turn(
                "Binding a value twice the file-size limit beside a small one.",
                f'blob = bytearray({_BIG_BYTES})\nsmall = "kept"',
            ),
            execute_python_turn(
                "Failing so the generations stay readable.",
                'raise RunFailed("after the large binding")',
            ),
        ),
        task="bind a value larger than the file-size limit",
    )

    assert run.result.execution_error is not None
    assert run.result.execution_error.code is ContextGoalErrorCode.RUN_FAILURE, (
        run.result.execution_error
    )
    steps = run.steps()
    assert len(steps) == 2
    manifests = _manifests(run)
    assert manifests
    for _directory, manifest in manifests:
        assert manifest.format_revision == NAMESPACE_GENERATION_FORMAT_REVISION
        assert manifest.value_graph_unavailable is None
    bound = steps[0]
    assert bound.execution is not None
    observation = bound.execution.namespace_observation
    assert observation is not None
    rows = {variable.public_path: variable for variable in observation.variables}
    omission = rows["blob"].checkpoint_omission
    assert isinstance(omission, AgentDataPlaneBufferOverLimitOmission), rows["blob"]
    assert omission.buffer_bytes >= _BIG_BYTES
    assert omission.limit_bytes == _FILE_SIZE_LIMIT_BYTES
    assert rows["small"].checkpoint_omission is None


@local_launch_effect(
    LaunchEffect.DATA_ONLY,
    reason="The local no-frame program interpolates only namespace sizes and process limits into bytes operations; installed-frame coverage is separately CI-owned.",
)
@pytest.mark.anyio
async def test_a_skeleton_larger_than_the_file_size_limit_keeps_its_run(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    store_root = tmp_path / "instance"
    _limit_file_size(store_root)
    run = await run_and_record(
        store_root,
        monkeypatch,
        (
            execute_python_turn(
                "Binding many values each smaller than a page, over the limit together.",
                f"""import mmap
size = mmap.PAGESIZE // 2
for index in range({_BIG_BYTES} // size):
    globals()[f"part_{{index}}"] = bytes(size)""",
            ),
            execute_python_turn(
                "Failing so the generations stay readable.",
                'raise RunFailed("after the many bindings")',
            ),
        ),
        task="bind a namespace whose skeleton is larger than the file-size limit",
    )

    assert run.result.execution_error is not None
    assert run.result.execution_error.code is ContextGoalErrorCode.RUN_FAILURE, (
        run.result.execution_error
    )
    assert len(run.steps()) == 2
    manifests = _manifests(run)
    assert manifests
    for _directory, manifest in manifests:
        assert manifest.format_revision == NAMESPACE_GENERATION_FORMAT_REVISION
        unavailable = manifest.value_graph_unavailable
        assert unavailable is not None
        assert (
            unavailable.reason
            is NamespaceValueGraphUnavailableReason.OVER_FILE_SIZE_LIMIT
        )
        assert unavailable.limit_bytes == _FILE_SIZE_LIMIT_BYTES
        assert unavailable.contributors
        assert all(
            contributor.public_path.startswith("part_")
            for contributor in unavailable.contributors
        )


@pytest.mark.environment_install
@pytest.mark.anyio
async def test_large_buffers_cross_one_by_one_and_restore_as_bound(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    local_distribution_wheels: LocalDistributionWheels,
) -> None:
    store_root = tmp_path / "instance"
    # An Agent environment starts empty, so a Run installs numpy and parks on
    # the install before a Step imports it.
    install_numpy = install_wheels_and_wait_turn(
        local_distribution_wheels.closure("numpy")
    )
    _limit_file_size(store_root)
    run = await run_and_record(
        store_root,
        monkeypatch,
        (
            install_numpy,
            execute_python_turn(
                "Binding frames over the limit in total.", _BIND_FRAMES
            ),
            _KILL_THE_SANDBOX,
            execute_python_turn(
                "Checking the restored namespace.",
                f"""checks = {{
    "count": len(frames) == {_FRAME_COUNT},
    "values": all(float(frame[0]) == float(index) for index, frame in enumerate(frames)),
    "shared": first is frames[0],
    "cycle": cycle[1] is cycle and cycle[0] is frames,
    "frozen": not frozen.flags.writeable,
    "writable": frames[1].flags.writeable,
    "tiny": list(tiny) == [0, 1],
}}
first[0] = -1.0
checks["separate"] = float(frames[1][0]) == 1.0 and float(frames[0][0]) == -1.0
failed = sorted(name for name, passed in checks.items() if not passed)
if failed:
    raise RunFailed(f"restored namespace differs: {{failed}}")
raise RunFailed("restored namespace matches")""",
            ),
        ),
        task="restore frames handed over one by one",
        permissions=owned_context_permissions(),
    )

    assert run.result.execution_error is not None
    assert run.result.execution_error.code is ContextGoalErrorCode.RUN_FAILURE
    assert run.result.execution_error is not None
    bound = [
        (directory, manifest)
        for directory, manifest in _manifests(run)
        if len(manifest.value_graph_buffers) >= _FRAME_COUNT
    ]
    assert bound, _manifests(run)
    for directory, manifest in bound:
        assert manifest.value_graph_unavailable is None
        frame_buffers = [
            buffer
            for buffer in manifest.value_graph_buffers
            if buffer.payload_size == _FRAME_BYTES
        ]
        assert len(frame_buffers) == _FRAME_COUNT
        for buffer in manifest.value_graph_buffers:
            assert buffer.payload_size <= _FILE_SIZE_LIMIT_BYTES
            stored = directory / "buffers" / f"{buffer.ordinal}.bin"
            assert stored.stat().st_size == buffer.payload_size


@pytest.mark.environment_install
@pytest.mark.anyio
async def test_an_oversized_buffer_omits_only_the_names_that_reach_it(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    local_distribution_wheels: LocalDistributionWheels,
) -> None:
    store_root = tmp_path / "instance"
    # An Agent environment starts empty, so a Run installs numpy and parks on
    # the install before a Step imports it.
    install_numpy = install_wheels_and_wait_turn(
        local_distribution_wheels.closure("numpy")
    )
    _limit_file_size(store_root)
    run = await run_and_record(
        store_root,
        monkeypatch,
        (
            install_numpy,
            execute_python_turn(
                "Binding one array over the limit beside small values.",
                f"""import numpy
big = numpy.zeros({_BIG_BYTES // 8})
alias = [big]
small = "kept"
""",
            ),
            _KILL_THE_SANDBOX,
            execute_python_turn(
                "Checking which names survived and writing a file over the limit.",
                f"""names = set(globals())
checks = {{
    "small": small == "kept",
    "big": "big" not in names,
    "alias": "alias" not in names,
}}
try:
    with open("over-the-limit.bin", "wb") as stream:
        stream.write(bytes({_BIG_BYTES}))
    checks["limit"] = False
except OSError as error:
    checks["limit"] = error.errno == 27
failed = sorted(name for name, passed in checks.items() if not passed)
if failed:
    raise RunFailed(f"omission differs: {{failed}}")
raise RunFailed("omission matches")""",
            ),
        ),
        task="omit only the names that reach an oversized buffer",
        permissions=owned_context_permissions(),
    )

    assert run.result.execution_error is not None
    assert run.result.execution_error.code is ContextGoalErrorCode.RUN_FAILURE
    assert run.result.execution_error is not None
    assert "omission matches" in run.result.execution_error.message, (
        run.result.execution_error
    )
    bound = run.steps()[1]
    assert bound.execution is not None
    observation = bound.execution.namespace_observation
    assert observation is not None
    rows = {variable.public_path: variable for variable in observation.variables}
    for name in ("big", "alias"):
        omission = rows[name].checkpoint_omission
        assert isinstance(omission, AgentDataPlaneBufferOverLimitOmission), rows[name]
        assert omission.buffer_bytes == _BIG_BYTES
        assert omission.limit_bytes == _FILE_SIZE_LIMIT_BYTES
    assert rows["small"].checkpoint_omission is None


@pytest.mark.anyio
async def test_a_value_that_cannot_be_pickled_costs_only_its_name(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    store_root = tmp_path / "instance"
    run = await run_and_record(
        store_root,
        monkeypatch,
        (
            execute_python_turn(
                "Binding an open file beside an ordinary dict.",
                'stream = open("held.txt", "w")\nkept = {"answer": 42, "items": [1, 2]}',
            ),
            _KILL_THE_SANDBOX,
            execute_python_turn(
                "Checking which names survived the restore.",
                """names = set(globals())
checks = {
    "kept": kept == {"answer": 42, "items": [1, 2]},
    "stream": "stream" not in names,
}
failed = sorted(name for name, passed in checks.items() if not passed)
if failed:
    raise RunFailed(f"restore differs: {failed}")
raise RunFailed("restore matches")""",
            ),
        ),
        task="omit only the name of a value that cannot be pickled",
        permissions=owned_context_permissions(),
    )

    assert run.result.execution_error is not None
    assert run.result.execution_error.code is ContextGoalErrorCode.RUN_FAILURE
    assert "restore matches" in run.result.execution_error.message, (
        run.result.execution_error
    )
    steps = run.steps()
    bound = steps[0]
    assert bound.execution is not None
    observation = bound.execution.namespace_observation
    assert observation is not None
    rows = {variable.public_path: variable for variable in observation.variables}
    assert isinstance(
        rows["stream"].checkpoint_omission, AgentDataPlaneUnserializableOmission
    ), rows["stream"]
    assert rows["kept"].checkpoint_omission is None
    manifests = _manifests(run)
    assert manifests
    assert all(
        manifest.value_graph_unavailable is None for _directory, manifest in manifests
    )
    restored = await run.step_context(steps[-1].step_id)
    assert restored.live_variables is not None
    restored_names = {variable.public_path for variable in restored.live_variables}
    assert "stream" not in restored_names
    assert "kept" in restored_names
