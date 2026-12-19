"""Host file handles retain their owner and admitted access across I/O calls."""

import base64
import errno
import json
import os
from contextlib import asynccontextmanager
from pathlib import Path
from unittest.mock import MagicMock

import anyio
import pytest
from helpers.task_environment import host_file_service_context
from helpers.verified_routes import bind_filesystem_admission
from perdura.abi.execution.context import StepKernelCtx
from perdura.abi.execution.file_io import FileIOAction, FileIORequest
from perdura.abi.execution.file_write_capture import FILE_WRITE_OP_OS_TRUNCATE
from perdura.abi.json import JsonValue
from perdura.abi.plugin.permission import (
    PermissionDeniedError,
    PermissionUnavailableError,
)
from perdura.abi.tool.availability import AgentRole
from perdura.infra.runtime.sandbox import python_file_io
from perdura.infra.runtime.sandbox.process_state import SandboxProcessContext
from perdura.infra.runtime.sandbox.python_file_io import PythonFileIO, metadata
from perdura.kernel.context.file_permissions import CurrentFilePolicy
from perdura.kernel.context.models import ContextRecord
from perdura.kernel.context.resolution import ContextLineage
from perdura.plugins.builtin.file.native_io import HostFileIO
from perdura.primitive.hash import sha256_hex_bytes
from perdura.primitive.identities import (
    ContextId,
    InstanceId,
    OperationId,
    RunId,
    StepId,
    StepSeq,
)

_CONTEXT = ContextId("context")
_RUN = RunId("run")


@asynccontextmanager
async def _owner(root: Path, *, run_id: RunId = _RUN):
    context = MagicMock(spec=StepKernelCtx)
    context.instance_id = InstanceId("python-file-io")
    context.context_id = _CONTEXT
    context.run_id = run_id
    context.operation_id = OperationId("file-operation")
    context.runtime_root = root / "runtime"
    context.runtime_root.mkdir(exist_ok=True)
    context.filesystem_ownership = ()
    record = ContextRecord(
        context_id=_CONTEXT,
        parent_context_id=None,
        layer=AgentRole.PERSONAL,
        instructions="Read the retained file",
    )
    # The files lie in the Context's workspace, which workspace-write writes.
    policy = CurrentFilePolicy(
        instance_id=context.instance_id,
        context_id=_CONTEXT,
        goal_epoch=record.permission_goal_epoch,
        lineage=ContextLineage(nodes=(record,)),
        workspace_root=root.resolve(),
    )

    @asynccontextmanager
    async def current_policy():
        yield policy

    async def require_permissions(
        requirements, *, ownership=(), refusal_aliases=(), disclosure=None, reason=None
    ):
        decision = policy.resolve(
            requirements, ownership=ownership, refusal_aliases=refusal_aliases
        )
        if decision.denied:
            raise PermissionDeniedError(decision.denied)
        if decision.missing:
            raise PermissionUnavailableError(decision.missing)

    context.require_permissions = require_permissions
    resources = host_file_service_context(context, current_policy)
    bind_filesystem_admission(context)
    try:
        yield context
    finally:
        resources.close()


@pytest.mark.anyio
@pytest.mark.parametrize("flags", [os.O_RDONLY, os.O_RDWR])
async def test_a_file_handle_cannot_remove_or_reopen_the_path(
    tmp_path: Path,
    flags: int,
) -> None:
    path = tmp_path / "report.txt"
    path.write_text("retained bytes")
    host = HostFileIO()
    try:
        async with _owner(tmp_path) as owner:
            opened = await host.execute(
                FileIORequest(action=FileIOAction.OPEN, path=str(path), flags=flags),
                owner,
            )
            assert isinstance(opened, dict)
            descriptor = opened["descriptor"]
            assert isinstance(descriptor, int)
            for action, flags in (
                (FileIOAction.UNLINK, 0),
                (FileIOAction.OPEN, os.O_WRONLY | os.O_TRUNC),
            ):
                with pytest.raises(PermissionError):
                    await host.execute(
                        FileIORequest(
                            action=action,
                            path=str(path),
                            descriptor=descriptor,
                            flags=flags,
                        ),
                        owner,
                    )
            assert path.read_text() == "retained bytes"
            assert (
                await host.execute(
                    FileIORequest(
                        action=FileIOAction.READ, path=str(path), descriptor=descriptor
                    ),
                    owner,
                )
                == base64.b64encode(b"retained bytes").decode()
            )
    finally:
        host.close()


@pytest.mark.anyio
async def test_a_file_handle_cannot_cross_runs_or_outlive_its_owner(
    tmp_path: Path,
) -> None:
    path = tmp_path / "report.txt"
    path.write_text("owned bytes")
    host = HostFileIO()
    try:
        async with _owner(tmp_path) as owner:
            opened = await host.execute(
                FileIORequest(action=FileIOAction.OPEN, path=str(path)), owner
            )
            assert isinstance(opened, dict)
            descriptor = opened["descriptor"]
            assert isinstance(descriptor, int)
            request = FileIORequest(
                action=FileIOAction.READ, path=str(path), descriptor=descriptor
            )
            async with _owner(tmp_path, run_id=RunId("other-run")) as other:
                with pytest.raises(PermissionError):
                    await host.execute(request, other)
            host.release(ContextId("context"), RunId("run"))
            with pytest.raises(PermissionError):
                await host.execute(request, owner)
    finally:
        host.close()


@pytest.mark.anyio
@pytest.mark.parametrize("original", [b"before\r\n", b"\xff\xfe\x00"])
async def test_host_backed_python_writes_ground_raw_versions_and_refuse_unknown_bytes(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, original: bytes
) -> None:
    path = tmp_path / "report.bin"
    path.write_bytes(original)
    ctx = SandboxProcessContext(
        patch={},
        workdir=str(tmp_path),
        context_id=_CONTEXT,
        run_id=_RUN,
        runtime_identity="test-file-io",
    )
    ctx.configure_grounded_write_grants(())
    ctx.in_agent_exec = True
    ctx.begin_step_identity(
        step_id=StepId("file-io-step"),
        step_index=StepSeq(0),
        first_operation_ordinal=2,
    )
    host = HostFileIO()

    def check_profile(path, *, is_write):
        del path, is_write

    python_io = PythonFileIO(ctx, check_profile)

    def exercise() -> None:
        with python_io.open_descriptor(str(path), os.O_RDONLY, 0o600) as stream:
            assert stream.read() == original
        reads = ctx.resolved_step_file_reads()
        assert reads[0]["content_hash"] == sha256_hex_bytes(original)
        assert reads[0]["byte_size"] == len(original)
        with python_io.open_descriptor(
            str(path), os.O_WRONLY | os.O_TRUNC, 0o600
        ) as stream:
            stream.write(b"next\r\n")
        assert path.read_bytes() == b"next\r\n"
        with python_io.open_descriptor(
            str(path), os.O_WRONLY | os.O_TRUNC, 0o600
        ) as stream:
            stream.write(b"last")
        assert path.read_bytes() == b"last"
        captures = ctx.resolved_step_file_writes()
        assert captures[-1]["after_sha256"] == sha256_hex_bytes(b"last")
        ticket, before = python_io.prepare_mutation(str(path))
        try:
            python_io.call(
                FileIOAction.TRUNCATE, str(path), descriptor=ticket, offset=2
            )
            python_io.record_mutation(
                FILE_WRITE_OP_OS_TRUNCATE, str(path), ticket, before
            )
        finally:
            python_io.call(FileIOAction.CLOSE, str(path), descriptor=ticket)
        assert path.read_bytes() == b"la"
        path.write_bytes(b"unknown external bytes")
        with pytest.raises(PermissionError):
            python_io.open_descriptor(str(path), os.O_WRONLY | os.O_TRUNC, 0o600)
        with pytest.raises(PermissionError):
            python_io.prepare_mutation(str(path))
        assert path.read_bytes() == b"unknown external bytes"

    try:
        async with _owner(tmp_path) as owner:

            def call(action: FileIOAction, path: str, **arguments: object) -> JsonValue:
                request = FileIORequest.model_validate(
                    {"action": action, "path": path, **arguments}
                )
                return anyio.from_thread.run(host.execute, request, owner)

            monkeypatch.setattr(python_io, "call", call)
            await anyio.to_thread.run_sync(exercise)
    finally:
        host.close()


@pytest.mark.anyio
@pytest.mark.parametrize("action", (FileIOAction.STAT, FileIOAction.LSTAT))
async def test_host_stat_round_trip_keeps_every_native_numeric_attribute(
    tmp_path: Path, action: FileIOAction
) -> None:
    path = tmp_path / "metadata.txt"
    path.write_bytes(b"native metadata")
    os.utime(path, ns=(1712345678123456789, 1712345678234567890))
    if action is FileIOAction.LSTAT:
        link = tmp_path / "metadata-link"
        link.symlink_to(path.name)
        path = link
    host = HostFileIO()
    try:
        async with _owner(tmp_path) as owner:
            wire = await host.execute(
                FileIORequest(action=action, path=str(path)), owner
            )
        expected = os.stat(path, follow_symlinks=action is FileIOAction.STAT)
        restored = metadata(json.loads(json.dumps(wire)))
        assert tuple(restored) == tuple(expected)
        for name in dir(expected):
            if name.startswith("st_") and isinstance(
                value := getattr(expected, name), (int, float)
            ):
                assert getattr(restored, name) == value, name
        assert restored.st_atime_ns == expected.st_atime_ns
        assert restored.st_mtime_ns == expected.st_mtime_ns
    finally:
        host.close()


def test_stat_reconstruction_accepts_earlier_metadata_with_sequence_attributes(
    tmp_path: Path,
) -> None:
    expected = tmp_path.stat()
    attributes = {
        name: value
        for name in dir(expected)
        if name.startswith("st_")
        and isinstance(value := getattr(expected, name), (int, float))
    }
    legacy = {"values": list(expected), "attributes": attributes}
    restored = metadata(json.loads(json.dumps(legacy)))
    assert tuple(restored) == tuple(expected)
    for name, value in attributes.items():
        assert getattr(restored, name) == value, name


@pytest.mark.anyio
async def test_missing_host_stat_remains_file_not_found_at_the_python_boundary(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    path = tmp_path / "absent"
    host = HostFileIO()
    ctx = SandboxProcessContext(
        patch={},
        workdir=str(tmp_path),
        context_id=_CONTEXT,
        run_id=_RUN,
        runtime_identity="test-stat-missing",
    )
    owner_io = PythonFileIO(ctx, lambda path, *, is_write: None)
    try:
        async with _owner(tmp_path) as owner:

            async def syscall(context, name, arguments):
                assert context is ctx and name == "file.python_io"
                return await host.execute(
                    FileIORequest.model_validate(arguments), owner
                )

            def await_reply(awaitable):
                async def receive():
                    return await awaitable

                return anyio.from_thread.run(receive)

            monkeypatch.setattr(python_file_io, "sys_call", syscall)
            monkeypatch.setattr(python_file_io.greenback, "await_", await_reply)

            def observe() -> None:
                with pytest.raises(FileNotFoundError) as refused:
                    owner_io.call(FileIOAction.STAT, str(path))
                assert refused.value.errno == errno.ENOENT
                assert refused.value.filename == str(path)

            await anyio.to_thread.run_sync(observe)
    finally:
        host.close()
