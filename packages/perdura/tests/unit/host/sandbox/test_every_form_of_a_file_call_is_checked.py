"""The C module behind `io`, hard links and named pipes meet the file checks.

Each has a public or better known form that was always checked. The checks are
guidance inside one Python process; the OS sandbox is tested on its own.
"""

from __future__ import annotations

import _io
import io
import os
import threading
from collections.abc import Callable, Iterator
from pathlib import Path

import pytest
from helpers.file_surface import restore_file_surface, snapshot_file_surface
from perdura.abi.execution.sandbox import SandboxProfile
from perdura.infra.runtime.sandbox import patches, python_file_io
from perdura.infra.runtime.sandbox.code_run_protocol import CODE_RUN_FILENAME_PREFIX
from perdura.infra.runtime.sandbox.process_env import build_patch_config
from perdura.infra.runtime.sandbox.process_state import (
    CURRENT_SUBMISSION_SCOPE,
    SandboxProcessContext,
    SubmissionScope,
)
from perdura.kernel.config import SecurityConfig
from perdura.primitive.identities import ContextId, RunId, StepId

pytestmark = pytest.mark.contract_family("runtime.sandbox")

_AGENT = f"{CODE_RUN_FILENAME_PREFIX}checked>"
_LIBRARY = "/site-packages/library.py"
_CALLS = {
    "_io.open read": "_io.open(private).close()",
    "_io.open write": "_io.open(new, 'w').close()",
    "_io.FileIO read": "_io.FileIO(private).close()",
    "_io.FileIO write": "_io.FileIO(new, 'w').close()",
    "_io.FileIO subclass read": "Own(private).close()",
    "_io.FileIO subclass write": "Own(new, 'w').close()",
    "io.FileIO subclass write": "PublicOwn(new, 'w').close()",
    "_io.open_code": "_io.open_code(private).close()",
    "os.link out": "os.link(own, new)",
    "os.link in": "os.link(kept, own + '-2')",
    "os.link dir_fd": "os.link('kept', own + '-2', src_dir_fd=folder)",
    "os.mkfifo": "os.mkfifo(new)",
    "os.mkfifo dir_fd": "os.mkfifo('new', dir_fd=folder)",
}


class _Sandbox:
    """Installed file functions of a process, and code that calls them."""

    def __init__(self, root: Path) -> None:
        self.root = root
        self.workspace, self.outside = root / "workspace", root / "outside"
        self.private = root / "private"
        for folder in (self.workspace, self.outside, self.private):
            folder.mkdir()
        (self.workspace / "own").write_text("own")
        (self.outside / "kept").write_text("kept")
        (self.private / "secret").write_text("secret")
        self.context = SandboxProcessContext(
            patch={},
            workdir=str(self.workspace),
            context_id=ContextId("context"),
            run_id=RunId("run"),
            runtime_identity="lease",
        )

    def config(self, *writable: Path, private: bool = True) -> dict[str, object]:
        security = SecurityConfig()
        return build_patch_config(
            workdir=self.workspace,
            private_root=self.workspace / ".perdura",
            runtime_artifacts_root=self.root / "artifacts",
            environment_root=self.root / "environment",
            media_inputs_root=self.root / "media",
            security_config=security,
            compute_ceilings=patches.resolve_compute_ceilings(
                rlimit_as_mb=security.rlimit_as_mb,
                rlimit_cpu_seconds=security.rlimit_cpu_seconds,
            ),
            builtin_module_specs=(),
            top_level_tool_specs=(),
            sandbox_ctx_setter_spec=None,
            context_id=ContextId("context"),
            run_id=RunId("run"),
            timezone_name=None,
            tool_docs_snapshot=None,
            sandbox_profile=SandboxProfile(
                profile_id="every-form",
                file_read_roots=(str(self.root),),
                file_write_roots=tuple(str(item) for item in writable),
                file_excluded_roots=(str(self.private),) if private else (),
            ),
            process_boundary_guarantees=(),
        )

    def run(self, source: str, *, filename: str = _AGENT) -> None:
        class Own(_io.FileIO):
            pass

        class PublicOwn(io.FileIO):
            pass

        folder = os.open(self.outside, os.O_RDONLY)
        names = {
            "_io": _io,
            "io": io,
            "Own": Own,
            "PublicOwn": PublicOwn,
            "os": os,
            "own": str(self.workspace / "own"),
            "kept": str(self.outside / "kept"),
            "new": str(self.outside / "new"),
            "private": str(self.private / "secret"),
            "folder": folder,
        }
        code = compile(source, filename, "exec")
        self.context.in_agent_exec = True
        try:
            exec(code, names)  # noqa: S102 - the test runs code as the Agent does
        finally:
            self.context.in_agent_exec = False
            os.close(folder)

    def install(self, config: dict[str, object]) -> None:
        patches.install_patches(config, self.context)
        self.context.current_step_id = StepId("step")


@pytest.fixture
def sandbox(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Iterator[_Sandbox]:
    # The temporary folder of a sandbox stays writable and may hold tmp_path.
    monkeypatch.setattr(
        patches, "SANDBOX_TEMPORARY_DIRECTORY", str(tmp_path / "scratch")
    )

    def refused(_owner: object, action: object, path: str, **_: object) -> None:
        raise PermissionError(13, f"The Host refuses {action}", path)

    monkeypatch.setattr(python_file_io.PythonFileIO, "call", refused)
    originals = snapshot_file_surface()
    try:
        yield _Sandbox(tmp_path.resolve())
    finally:
        restore_file_surface(originals)


def _by_the_agent(sandbox: _Sandbox, source: str) -> None:
    sandbox.install(sandbox.config(sandbox.workspace))
    sandbox.run(source)


def _by_a_library_thread(sandbox: _Sandbox, source: str) -> None:
    sandbox.install(sandbox.config(sandbox.workspace))
    errors: list[BaseException] = []

    def work() -> None:
        try:
            sandbox.run(source, filename=_LIBRARY)
        except BaseException as error:
            errors.append(error)

    thread = threading.Thread(target=work)
    thread.start()
    thread.join()
    if errors:
        raise errors[0]


def _by_narrower_code(sandbox: _Sandbox, source: str) -> None:
    """The process may do everything; only the CodeRun's own limit refuses."""

    wide = sandbox.config(sandbox.root, private=False)
    sandbox.install(wide)
    limit = patches.code_run_file_check(
        wide, {**sandbox.config(sandbox.workspace), "reason": "Narrower."}
    )
    token = CURRENT_SUBMISSION_SCOPE.set(
        SubmissionScope(current_step_id=StepId("step"), file_limit=limit)
    )
    try:
        sandbox.run(source)
    finally:
        CURRENT_SUBMISSION_SCOPE.reset(token)


@pytest.mark.parametrize(
    "caller", [_by_the_agent, _by_a_library_thread, _by_narrower_code]
)
@pytest.mark.parametrize("call", _CALLS)
def test_a_refused_path_stays_out_of_reach(
    sandbox: _Sandbox, caller: Callable[[_Sandbox, str], None], call: str
) -> None:
    with pytest.raises(PermissionError):
        caller(sandbox, _CALLS[call])

    assert [item.name for item in sandbox.outside.iterdir()] == ["kept"]
    assert [item.name for item in sandbox.workspace.iterdir()] == ["own"]


def test_the_same_calls_work_inside_the_workspace(sandbox: _Sandbox) -> None:
    _by_the_agent(
        sandbox,
        "os.link(own, own + '-link'); os.mkfifo(own + '-pipe')\n"
        "with _io.open(own + '-text', 'w') as stream: stream.write('text')\n"
        "with _io.FileIO(own + '-text') as stream: assert stream.read() == b'text'\n",
    )

    assert sorted(item.name for item in sandbox.workspace.iterdir()) == [
        "own",
        "own-link",
        "own-pipe",
        "own-text",
    ]


def test_the_file_type_of_the_c_module_stays_a_type(sandbox: _Sandbox) -> None:
    _by_the_agent(
        sandbox,
        "with open(own, 'rb') as stream: raw = stream.raw\n"
        "assert isinstance(raw, _io.FileIO) and isinstance(raw, io.FileIO)\n"
        "assert not isinstance(stream, _io.FileIO)\n"
        "assert issubclass(Own, _io.FileIO) and not issubclass(int, _io.FileIO)\n"
        "with Own(own) as stream: assert stream.read() == b'own'\n"
        "assert type(stream) is Own and isinstance(stream, _io.FileIO)\n"
        "assert not isinstance(raw, Own)\n",
    )


def test_an_import_is_no_read_of_the_agent(sandbox: _Sandbox) -> None:
    (sandbox.workspace / "imported_by_the_agent.py").write_text("VALUE = 7\n")

    _by_the_agent(
        sandbox,
        "import importlib.machinery as machinery\n"
        "loader = machinery.SourceFileLoader('m', own.replace('own', 'imported_by_the_agent.py'))\n"
        "assert loader.get_data(loader.path) == b'VALUE = 7\\n'\n",
    )

    assert sandbox.context.resolved_step_file_reads() == []
