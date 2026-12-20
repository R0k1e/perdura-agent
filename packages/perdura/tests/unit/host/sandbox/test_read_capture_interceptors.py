"""Every read-capable sandbox entry point ledgers a captured read.

Every read-capable entry point in `patches.py` -- `_sandboxed_open`,
`_sandboxed_os_open` -- must, once it resolves to a read, ledger a captured
read operation named in `_FILE_READ_OPS`. These are behavior tests over the
real, installed patches (not the private builder functions): each test
drives the actual patched `open`/`os.open` call an Agent's Python code would
make, then reads `SandboxProcessContext.resolved_step_file_reads()` -- the
same accessor `exec_flow.py` calls once per Step, at exec_result time.

Mirrors `test_write_capture_interceptors.py`'s harness exactly, over the read
direction.
"""

from __future__ import annotations

import builtins
import hashlib
import io
import os
from collections.abc import Iterator
from pathlib import Path

import pytest
from helpers.entropy_surface import preserved_entropy_surface
from helpers.file_surface import restore_file_surface, snapshot_file_surface
from perdura.abi.execution.file_read_capture import (
    CAPTURED_FILE_READ_OPS,
    FILE_READ_OP_OPEN_READ,
)
from perdura.abi.execution.sandbox import SandboxProfile
from perdura.infra.runtime.sandbox.patches import (
    install_patches,
    resolve_compute_ceilings,
)
from perdura.infra.runtime.sandbox.process_env import build_patch_config
from perdura.infra.runtime.sandbox.process_state import SandboxProcessContext
from perdura.kernel.config import SecurityConfig
from perdura.kernel.vfs.policy.access_policy import (
    FileOperationDirection,
    file_operation_direction,
)
from perdura.primitive.identities import ContextId, RunId, StepId, StepSeq

# Captured before any test in this module installs patches, so it is
# guaranteed to be the true built-in `open` regardless of test order.
_REAL_OPEN = builtins.open


def _patch_config(workdir: Path, task_id: str) -> dict[str, object]:
    security_config = SecurityConfig()
    return build_patch_config(
        workdir=workdir,
        private_root=workdir / ".perdura",
        runtime_artifacts_root=workdir / "runtime",
        environment_root=workdir / "runtime" / "environment",
        media_inputs_root=workdir / "runtime" / "media-inputs",
        security_config=security_config,
        compute_ceilings=resolve_compute_ceilings(
            rlimit_as_mb=security_config.rlimit_as_mb,
            rlimit_cpu_seconds=security_config.rlimit_cpu_seconds,
        ),
        high_water_mark=1000,
        builtin_module_specs=(),
        top_level_tool_specs=(),
        sandbox_ctx_setter_spec=None,
        context_id=ContextId("sandbox-context"),
        run_id=RunId(task_id),
        timezone_name=None,
        tool_docs_snapshot=None,
        sandbox_profile=SandboxProfile(
            profile_id="test-sandbox",
            file_read_roots=(str(workdir.resolve()),),
            file_write_roots=(str(workdir.resolve()),),
        ),
        process_boundary_guarantees=(),
    )


@pytest.fixture
def agent_ctx(tmp_path: Path) -> Iterator[SandboxProcessContext]:
    """A real installed patch surface. `in_agent_exec` starts False so a test's
    own fixture-file setup is not mistaken for the Agent read under test; each
    test flips it on right before the call it actually means to exercise.
    """
    ctx = SandboxProcessContext(
        patch={},
        workdir=str(tmp_path),
        context_id=ContextId("sandbox-context"),
        run_id=RunId("read-capture"),
        runtime_identity="sandbox-lease",
    )
    with preserved_entropy_surface():
        originals = snapshot_file_surface()
        # MANAGED_PROCESS-shaped config (no FILESYSTEM_ISOLATION guarantee) so
        # the Python confinement -- and therefore read capture -- installs.
        install_patches(_patch_config(tmp_path, "read-capture"), ctx)
        ctx.begin_step_identity(
            step_id=StepId("step-1"),
            step_index=StepSeq(0),
            first_operation_ordinal=2,
        )
        try:
            yield ctx
        finally:
            restore_file_surface(originals)


def _one_read(ctx: SandboxProcessContext) -> dict[str, object]:
    resolved = ctx.resolved_step_file_reads()
    assert len(resolved) == 1, resolved
    return resolved[0]


def _sha256_hex(data: bytes) -> str:
    return hashlib.sha256(data).hexdigest()


def test_sandboxed_open_ledgers_a_read(
    tmp_path: Path, agent_ctx: SandboxProcessContext
) -> None:
    path = tmp_path / "notes.txt"
    path.write_text("already here", encoding="utf-8")

    agent_ctx.in_agent_exec = True
    with builtins.open(path) as handle:
        handle.read()

    entry = _one_read(agent_ctx)
    assert entry["op_name"] == FILE_READ_OP_OPEN_READ
    assert file_operation_direction(entry["op_name"]) is FileOperationDirection.READ
    assert entry["path"] == str(path)
    assert entry["content_hash"] == _sha256_hex(b"already here")
    assert entry["byte_size"] == len(b"already here")


def test_sandboxed_open_binary_mode_ledgers_a_read(
    tmp_path: Path, agent_ctx: SandboxProcessContext
) -> None:
    """READ-CAPTURE-SCENARIO-002: a non-UTF-8 read produces one complete
    record, identical in shape to a text read -- there is no bounded-refusal
    class, unlike the write side's `NOT_UTF8`.
    """
    path = tmp_path / "binary.bin"
    binary_content = b"\xff\xfe\x00\x01not-utf8\xdead"
    path.write_bytes(binary_content)

    agent_ctx.in_agent_exec = True
    with builtins.open(path, "rb") as handle:
        handle.read()

    entry = _one_read(agent_ctx)
    assert entry["op_name"] == FILE_READ_OP_OPEN_READ
    assert entry["content_hash"] == _sha256_hex(binary_content)
    assert entry["byte_size"] == len(binary_content)


def test_sandboxed_open_write_mode_ledgers_no_read(
    tmp_path: Path, agent_ctx: SandboxProcessContext
) -> None:
    """A write-mode open must never also ledger as a read."""
    path = tmp_path / "report.txt"
    agent_ctx.in_agent_exec = True
    with builtins.open(path, "w") as handle:
        handle.write("hello")

    assert agent_ctx.resolved_step_file_reads() == []


def test_sandboxed_open_code_ledgers_a_read(
    tmp_path: Path, agent_ctx: SandboxProcessContext
) -> None:
    """WRITE-GROUNDING-004: `io.open_code` ledgers on the same terms as a
    read-mode `open`."""
    path = tmp_path / "module.py"
    path.write_text("print('hi')", encoding="utf-8")

    agent_ctx.in_agent_exec = True
    handle = io.open_code(str(path))
    try:
        handle.read()
    finally:
        handle.close()

    entry = _one_read(agent_ctx)
    assert entry["op_name"] == FILE_READ_OP_OPEN_READ
    assert entry["path"] == str(path)
    assert entry["content_hash"] == _sha256_hex(b"print('hi')")
    assert entry["byte_size"] == len(b"print('hi')")


def test_sandboxed_os_open_ledgers_a_read(
    tmp_path: Path, agent_ctx: SandboxProcessContext
) -> None:
    path = tmp_path / "raw.txt"
    path.write_text("raw content", encoding="utf-8")

    agent_ctx.in_agent_exec = True
    fd = os.open(str(path), os.O_RDONLY)
    try:
        os.read(fd, 4096)
    finally:
        os.close(fd)

    entry = _one_read(agent_ctx)
    assert entry["op_name"] == FILE_READ_OP_OPEN_READ
    assert entry["path"] == str(path)
    assert entry["content_hash"] == _sha256_hex(b"raw content")
    assert entry["byte_size"] == len(b"raw content")


def test_a_directory_opens_for_its_descriptor_and_ledgers_no_read(
    tmp_path: Path, agent_ctx: SandboxProcessContext
) -> None:
    """Opening a directory reads no content, so there is nothing to record."""
    (tmp_path / "notes.txt").write_text("already here", encoding="utf-8")

    agent_ctx.in_agent_exec = True
    descriptor = os.open(tmp_path, os.O_RDONLY | os.O_DIRECTORY)
    try:
        assert os.path.samestat(os.fstat(descriptor), os.stat(tmp_path))
        assert os.listdir(descriptor) == ["notes.txt"]
    finally:
        os.close(descriptor)

    assert agent_ctx.resolved_step_file_reads() == []


def test_a_directory_outside_the_permitted_roots_is_refused(
    tmp_path: Path, agent_ctx: SandboxProcessContext
) -> None:
    agent_ctx.in_agent_exec = True

    with pytest.raises(PermissionError):
        os.open(tmp_path.parent, os.O_RDONLY)


def test_sandboxed_os_open_write_flags_ledger_no_read(
    tmp_path: Path, agent_ctx: SandboxProcessContext
) -> None:
    path = tmp_path / "raw_write.txt"
    agent_ctx.in_agent_exec = True
    fd = os.open(str(path), os.O_WRONLY | os.O_CREAT)
    try:
        os.write(fd, b"content")
    finally:
        os.close(fd)

    assert agent_ctx.resolved_step_file_reads() == []


def test_reading_the_same_path_twice_produces_matching_hashes(
    tmp_path: Path, agent_ctx: SandboxProcessContext
) -> None:
    """READ-CAPTURE-SCENARIO-003: two reads with no intervening write get
    identical content hashes, so a consumer can tell "unchanged" from
    "changed" without opening either recorded moment's content.
    """
    path = tmp_path / "config.yaml"
    path.write_text("key: value", encoding="utf-8")

    agent_ctx.in_agent_exec = True
    with builtins.open(path) as handle:
        handle.read()
    with builtins.open(path) as handle:
        handle.read()

    resolved = agent_ctx.resolved_step_file_reads()
    assert len(resolved) == 2, resolved
    assert resolved[0]["content_hash"] == resolved[1]["content_hash"]


def test_reads_and_writes_to_distinct_paths_both_ledger_in_one_step(
    tmp_path: Path, agent_ctx: SandboxProcessContext
) -> None:
    """READ-CAPTURE-SCENARIO-005: N reads and M writes both land, discriminated
    by their own ledgers, in the same Step.
    """
    read_path = tmp_path / "config.yaml"
    write_path = tmp_path / "output.txt"
    read_path.write_text("key: value", encoding="utf-8")

    agent_ctx.in_agent_exec = True
    with builtins.open(read_path) as handle:
        handle.read()
    with builtins.open(write_path, "w") as handle:
        handle.write("new content")

    reads = agent_ctx.resolved_step_file_reads()
    writes = agent_ctx.resolved_step_file_writes()
    assert len(reads) == 1, reads
    assert len(writes) == 1, writes
    assert reads[0]["path"] == str(read_path)
    assert writes[0]["path"] == str(write_path)


def test_reading_a_secret_like_path_is_recorded_plainly(
    tmp_path: Path, agent_ctx: SandboxProcessContext
) -> None:
    """READ-CAPTURE-SCENARIO-006 / OPEN-POLICY-001 CANDIDATE-A: a read of a
    path matching a secret-like pattern (e.g. `.env`) is recorded identically
    to any other path -- no redaction, placeholder, or suppression.
    """
    path = tmp_path / ".env"
    path.write_text("API_KEY=super-secret-value", encoding="utf-8")

    agent_ctx.in_agent_exec = True
    with builtins.open(path) as handle:
        handle.read()

    entry = _one_read(agent_ctx)
    assert entry["path"] == str(path)
    assert entry["content_hash"] == _sha256_hex(b"API_KEY=super-secret-value")
    assert entry["byte_size"] == len(b"API_KEY=super-secret-value")


def test_infra_reads_outside_agent_exec_are_never_ledgered(
    tmp_path: Path, agent_ctx: SandboxProcessContext
) -> None:
    """The ledger is an Agent-visible audit surface, not an infra read log."""
    agent_ctx.in_agent_exec = False
    path = tmp_path / "infra_read.txt"
    path.write_text("infra content", encoding="utf-8")

    with builtins.open(path) as handle:
        handle.read()

    assert agent_ctx.resolved_step_file_reads() == []


def test_a_read_the_interception_layer_never_sees_is_not_ledgered(
    tmp_path: Path, agent_ctx: SandboxProcessContext
) -> None:
    """READ-CAPTURE-SCENARIO-004's boundary, simulated directly: a read
    performed through the *real*, unpatched `open` (standing in for a
    subprocess or C extension the interception layer cannot see) produces no
    read-operation record -- a stated boundary, not a silent gap.

    `_REAL_OPEN` is captured at module import time, before any test installs
    patches, so it is guaranteed to be the true built-in regardless of test
    order.
    """
    path = tmp_path / "bypassed.txt"
    path.write_text("never ledgered", encoding="utf-8")

    agent_ctx.in_agent_exec = True
    with _REAL_OPEN(path) as handle:
        handle.read()

    assert agent_ctx.resolved_step_file_reads() == []


@pytest.mark.parametrize("operation", sorted(CAPTURED_FILE_READ_OPS))
def test_captured_read_operations_have_an_audit_direction(operation: str) -> None:
    assert file_operation_direction(operation) is FileOperationDirection.READ
