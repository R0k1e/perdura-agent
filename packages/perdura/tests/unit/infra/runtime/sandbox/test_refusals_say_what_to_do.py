"""A sandbox refusal names what to do instead, so no call is wasted guessing."""

from __future__ import annotations

import builtins
import errno
import json
import linecache
import os
import shutil
import sys
from pathlib import Path

import pytest
from helpers.lived_context import open_lived_context
from perdura.abi.execution.process_boundary import (
    ProcessBoundaryGuarantee,
    ProcessBoundaryKind,
    ResolvedProcessBoundary,
)
from perdura.abi.execution.sandbox import SandboxProfile
from perdura.app.code_run_submission import CodeSubmissionReceipt
from perdura.app.code_tool_loop import render_code_tool_result
from perdura.infra.runtime.sandbox import syscall_refusal
from perdura.infra.runtime.sandbox.code_run_flow import failure_detail
from perdura.infra.runtime.sandbox.isolation import (
    IsolationRequest,
    SeatbeltIsolation,
)
from perdura.infra.runtime.sandbox.patches import (
    PROCESS_CREATION_REFUSAL,
    code_run_file_check,
    resolve_compute_ceilings,
)
from perdura.infra.runtime.sandbox.process_env import build_patch_config
from perdura.kernel.config import SecurityConfig
from perdura.kernel.context.code_run_state import (
    CodeRunId,
    CodeRunOutcome,
    CodeRunSettlement,
)
from perdura.kernel.context.context_tail import settlement_text
from perdura.kernel.context.rows import CODE_RUN_SETTLEMENT
from perdura.primitive.identities import ContextId, MessageId, RunId

_FILENAME = "<code-run>"


def test_a_refused_process_names_the_shell_call() -> None:
    assert "await shell.spawn([" in PROCESS_CREATION_REFUSAL


@pytest.mark.parametrize("source", ("return 1", "if True:\n    return"))
def test_a_top_level_return_says_to_leave_the_value_last(source: str) -> None:
    with pytest.raises(SyntaxError) as refused:
        compile(source, _FILENAME, "exec")
    assert "last expression" in failure_detail(refused.value, _FILENAME, {})


def test_a_syntax_error_of_other_text_gets_no_remedy() -> None:
    with pytest.raises(SyntaxError) as refused:
        compile("return 1", "<generated>", "exec")
    assert "last expression" not in failure_detail(refused.value, _FILENAME, {})


def _patch_config(workdir: Path) -> dict[str, object]:
    security = SecurityConfig()
    return build_patch_config(
        workdir=workdir,
        private_root=workdir / ".perdura",
        runtime_artifacts_root=workdir / "runtime",
        environment_root=workdir / "runtime" / "environment",
        media_inputs_root=workdir / "runtime" / "media-inputs",
        security_config=security,
        compute_ceilings=resolve_compute_ceilings(
            rlimit_as_mb=security.rlimit_as_mb,
            rlimit_cpu_seconds=security.rlimit_cpu_seconds,
        ),
        builtin_module_specs=(),
        top_level_tool_specs=(),
        sandbox_ctx_setter_spec=None,
        context_id=ContextId("sandbox-context"),
        run_id=RunId("sandbox-run"),
        timezone_name=None,
        tool_docs_snapshot=None,
        sandbox_profile=SandboxProfile(
            profile_id="test-sandbox",
            file_read_roots=(str(workdir),),
            file_write_roots=(str(workdir),),
            file_excluded_roots=(str(workdir / "private"),),
            file_protected_write_roots=(str(workdir / "protected"),),
        ),
        process_boundary_guarantees=(),
    )


@pytest.mark.parametrize("is_write", (False, True), ids=("read", "write"))
def test_a_host_storage_refusal_says_no_path_reaches_it(
    tmp_path: Path, is_write: bool
) -> None:
    workdir = tmp_path.resolve()
    config = _patch_config(workdir)
    check = code_run_file_check(config, {**config, "reason": "A narrower request"})
    with pytest.raises(PermissionError) as private:
        check(workdir / "private" / "store.db", is_write=is_write)
    assert "No path or grant reaches it" in str(private.value)
    assert "me.history" in str(private.value)
    with pytest.raises(PermissionError) as protected:
        check(workdir / "protected" / "store.db", is_write=True)
    assert "No path or grant makes it writable" in str(protected.value)


@pytest.fixture
def no_importable_work(monkeypatch: pytest.MonkeyPatch) -> None:
    """A complete run puts the parent of the test folder `job/work` on the path."""

    monkeypatch.setattr(sys, "path", [])
    monkeypatch.delitem(sys.modules, "work", raising=False)


class _BoundRuntimeNamespace(dict[str, object]):
    def __init__(self, runtime_names: frozenset[str]) -> None:
        super().__init__()
        self._runtime_names = runtime_names

    def binds_kernel_name(self, name: str) -> bool:
        return name in self._runtime_names


def _exec_and_capture_detail(
    code: str, ns: dict[str, object], filename: str = "<coderun:test>"
) -> tuple[BaseException, str]:
    lines = code.splitlines(keepends=True)
    linecache.cache[filename] = (len(code), None, lines, filename)
    try:
        builtins.__dict__["exec"](compile(code, filename, "exec"), ns)
    except BaseException as error:
        return error, failure_detail(error, filename, ns)
    raise AssertionError("Expected code to raise")


def test_eperm_from_unadmitted_syscall_names_the_syscall(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    source = tmp_path / "source.txt"
    source.write_text("source", encoding="utf-8")
    destination = tmp_path / "dest.txt"

    def _refuse_utime(*_args: object, **_kwargs: object) -> None:
        raise PermissionError(errno.EPERM, "Operation not permitted", str(destination))

    without_timestamps = tuple(
        name
        for name in syscall_refusal.SECCOMP_ADMITTED_SYSCALLS
        if name not in {"utimensat", "utimes", "utime", "futimesat"}
    )
    monkeypatch.setattr(os, "utime", _refuse_utime)
    monkeypatch.setattr(sys, "platform", "linux")
    monkeypatch.setattr(
        syscall_refusal, "SECCOMP_ADMITTED_SYSCALLS", without_timestamps
    )

    _error, detail = _exec_and_capture_detail(
        "copy(source, destination)\n",
        {"copy": shutil.copy2, "source": str(source), "destination": str(destination)},
    )
    assert "utimensat" in detail

    # With timestamps admitted again, no syscall refusal sentence is added.
    monkeypatch.undo()
    monkeypatch.setattr(os, "utime", _refuse_utime)
    _error2, plain = _exec_and_capture_detail(
        "copy(source, destination)\n",
        {"copy": shutil.copy2, "source": str(source), "destination": str(destination)},
    )
    assert "utimensat" not in plain


def test_eperm_on_unadmitted_os_chroot_names_chroot_and_enoent_stays_plain(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    def _refuse_chroot(_path: object) -> None:
        raise PermissionError(errno.EPERM, "Operation not permitted", str(tmp_path))

    monkeypatch.setattr(os, "chroot", _refuse_chroot)
    _error, detail = _exec_and_capture_detail(
        "os.chroot(target)\n",
        {"os": os, "target": str(tmp_path)},
    )
    assert "chroot" in detail
    assert "syscall" in detail

    # A non-EPERM OSError on the same line gains no syscall refusal hint.
    def _missing_chroot(_path: object) -> None:
        raise FileNotFoundError(
            errno.ENOENT, "No such file or directory", str(tmp_path)
        )

    monkeypatch.setattr(os, "chroot", _missing_chroot)
    _enoent, enoent_detail = _exec_and_capture_detail(
        "os.chroot(target)\n",
        {"os": os, "target": str(tmp_path)},
    )
    assert "syscall" not in enoent_detail


@pytest.mark.parametrize(
    ("code", "call_name", "platform"),
    (
        ("os.chmod(target, 0o644)\n", "chmod", "linux"),
        ("os.utime(target, None)\n", "utime", "linux"),
        ("os.mkfifo(target)\n", "mkfifo", "linux"),
        ("os.chmod(target, 0o644)\n", "chmod", "darwin"),
        ("os.utime(target, None)\n", "utime", "darwin"),
        ("os.mkfifo(target)\n", "mkfifo", "darwin"),
        ('os.removexattr(target, "user.x")\n', "removexattr", "darwin"),
    ),
)
def test_eperm_on_admitted_call_gives_no_filter_hint_on_both_platform_rule_tables(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
    code: str,
    call_name: str,
    platform: str,
) -> None:
    target = tmp_path / "unowned.txt"
    target.write_text("owned by another user\n", encoding="utf-8")

    # Confirm both platform rule tables actually admit file metadata changes:
    # Linux seccomp admits chmod and utime syscalls directly; macOS Seatbelt
    # renders `(allow file-write* (subpath ...))` for writable roots.
    if platform == "linux":
        assert {"chmod", "fchmod", "fchmodat", "utimensat", "utime"}.issubset(
            syscall_refusal.SECCOMP_ADMITTED_SYSCALLS
        )
    else:
        seatbelt = SeatbeltIsolation(
            ResolvedProcessBoundary(
                kind=ProcessBoundaryKind.SEATBELT,
                executable=Path("/usr/bin/sandbox-exec"),
                guarantees=(
                    ProcessBoundaryGuarantee.FILESYSTEM_ISOLATION,
                    ProcessBoundaryGuarantee.SYSCALL_RESTRICTIONS,
                    ProcessBoundaryGuarantee.NETWORK_ISOLATION,
                ),
            )
        )
        argv = seatbelt.isolate(
            IsolationRequest(
                base_cmd=("/usr/bin/python3",),
                workdir=str(tmp_path),
                runtime_identity="test",
                sandbox_profile=SandboxProfile(
                    profile_id="test-seatbelt",
                    file_read_roots=(str(tmp_path.resolve()),),
                    file_write_roots=(str(tmp_path.resolve()),),
                ),
            )
        )
        profile_text = argv[2]
        assert f'(allow file-write* (subpath "{tmp_path.resolve()}"))' in profile_text

    def _refuse_eperm(*_args: object, **_kwargs: object) -> None:
        raise PermissionError(errno.EPERM, "Operation not permitted", str(target))

    monkeypatch.setattr(os, call_name, _refuse_eperm, raising=False)
    monkeypatch.setattr(sys, "platform", platform)
    lines = code.splitlines(keepends=True)
    filename = "<coderun:admitted>"
    linecache.cache[filename] = (len(code), None, lines, filename)
    with pytest.raises(PermissionError) as caught:
        builtins.__dict__["exec"](
            compile(code, filename, "exec"), {"os": os, "target": str(target)}
        )
    detail = failure_detail(caught.value, filename, {})
    assert "syscall filter" not in detail
    assert "does not admit" not in detail


@pytest.mark.parametrize(
    ("code", "call_name", "platform", "expected_syscall"),
    (
        ('os.removexattr(target, "user.x")\n', "removexattr", "linux", "removexattr"),
        ("os.chroot(target)\n", "chroot", "linux", "chroot"),
        ("os.chroot(target)\n", "chroot", "darwin", "chroot"),
    ),
)
def test_eperm_on_unadmitted_call_names_syscall_on_that_platform_rule_table(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
    code: str,
    call_name: str,
    platform: str,
    expected_syscall: str,
) -> None:
    def _refuse_eperm(*_args: object, **_kwargs: object) -> None:
        raise PermissionError(errno.EPERM, "Operation not permitted", str(tmp_path))

    monkeypatch.setattr(os, call_name, _refuse_eperm, raising=False)
    monkeypatch.setattr(sys, "platform", platform)
    lines = code.splitlines(keepends=True)
    filename = "<coderun:unadmitted>"
    linecache.cache[filename] = (len(code), None, lines, filename)
    with pytest.raises(PermissionError) as caught:
        builtins.__dict__["exec"](
            compile(code, filename, "exec"), {"os": os, "target": str(tmp_path)}
        )
    detail = failure_detail(caught.value, filename, {})
    assert expected_syscall in detail
    assert "does not admit" in detail


@pytest.mark.usefixtures("no_importable_work")
@pytest.mark.parametrize(
    ("code", "expected_name"),
    (
        ("import work\n", "work"),
        ("from shell import run\n", "shell"),
        ("shell\n", "shell"),
        ("def f():\n    return work\n    import work\nf()\n", "work"),
    ),
)
def test_failed_import_or_name_error_for_runtime_module_says_no_import_needed(
    code: str, expected_name: str
) -> None:
    ns = _BoundRuntimeNamespace(frozenset({"work", "shell"}))
    _error, detail = _exec_and_capture_detail(code, ns)
    assert expected_name in detail
    assert "without import" in detail


def test_unknown_import_or_name_error_gets_no_runtime_module_hint() -> None:
    ns = _BoundRuntimeNamespace(frozenset({"work", "shell"}))
    _err1, missing_mod = _exec_and_capture_detail(
        "import perdura_nonexistent_mod\n", ns
    )
    assert "without import" not in missing_mod
    _err2, missing_name = _exec_and_capture_detail("unknown_symbol + 1\n", ns)
    assert "without import" not in missing_name


@pytest.mark.anyio
@pytest.mark.usefixtures("no_importable_work")
async def test_failed_settlement_row_exposes_hint_beside_traceback(
    tmp_path: Path,
) -> None:
    context = await open_lived_context(tmp_path / "context.db")
    try:
        admission = await context.answers(await context.hears("Import work"))
        claim = await context.runs("r_import", admission, code="import work")
        ns = _BoundRuntimeNamespace(frozenset({"work"}))
        _error, detail = _exec_and_capture_detail("import work\n", ns)
        tb = (
            "Traceback (most recent call last):\n"
            '  File "<coderun:r_import>", line 1, in <module>\n'
            "ModuleNotFoundError: No module named 'work'\n"
        )
        await context.ends(
            claim,
            outcome=CodeRunOutcome.FAILED,
            detail=detail,
            traceback=tb,
            exception_type="ModuleNotFoundError",
        )
        stored = await context.store.read(
            lambda rows: rows.get(CODE_RUN_SETTLEMENT, "r_import")
        )
        assert isinstance(stored, CodeRunSettlement)
        tail = settlement_text(stored)
        assert "without import" in tail
        tool_result = render_code_tool_result(
            CodeSubmissionReceipt(
                code_run_id=CodeRunId("r_import"),
                message_id=MessageId("m-submit"),
                call_id="call-1",
                wait_seconds=30.0,
            ),
            stored,
        )
        assert isinstance(tool_result, str)
        payload = json.loads(tool_result)
        assert "without import" in payload["detail"]
    finally:
        await context.close()
