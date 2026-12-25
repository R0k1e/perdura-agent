"""Ordinary Host reads and protected access on a real sandboxed Host.

The temporary home contains ordinary files and explicitly protected fixture
credentials. Ordinary Python reads need no card. Protected typed reads wait
inside their original call under on-request, while never refuses without
returning bytes; the dedicated Python I/O continuation tests prove both
approval answers. An opaque native shell command still receives the operating
system's actual refusal on protected paths: its argv is not parsed into File
authority and the command is not automatically replayed. Linux private-home
writes and reads retain their Task source, while writes into Host storage
outside the sandbox require the applicable approval. Ordinary environment and
home-file reads remain available, including Documents and .git-credentials.
"""

from __future__ import annotations

import json
import os
import platform
import shutil
import subprocess
import sys
import tempfile
from collections.abc import Iterator
from pathlib import Path

import anyio
import pytest
from helpers.context_completion import (
    RunOutcomeStatus,
    run_outcome,
    wait_for_store_completion,
)
from helpers.host_context_observation import wait_for_context_state
from helpers.host_state import host_server_state
from helpers.http_app import read_test_context_step_detail, read_test_context_steps
from helpers.http_sdk_lane_app import LaneHost, open_lane_host
from helpers.queued_inference import (
    SCRIPTED_MODEL_ID,
    STEP_REPORT_FILE_PREFIX,
    ExecutePythonTurn,
    execute_python_turn,
    scripted_inference,
    written_report_return,
    written_report_turn,
)
from helpers.runtime_budgets import RUNTIME_OBSERVATION_BUDGET_SECONDS
from helpers.subprocess_environment import (
    host_subprocess_environment,
    subprocess_environment,
)
from helpers.tool_sandbox_lane_support import (
    read_written_json_object,
)
from perdura.abi.execution.process_environment import SANDBOX_TEMPORARY_DIRECTORY
from perdura.abi.execution.sandbox_policy import ApprovalPolicy
from perdura.abi.json import JsonObject
from perdura.infra.persistence.context.layout import context_workspace_root
from perdura.kernel.communication.context_opening import operator_channel_id
from perdura.kernel.communication.models import InteractionRequestContent
from perdura.primitive.identities import ContextId as DomainContextId
from perdura.sdk import (
    ApprovalDecision,
    ApprovalResponse,
    ContextCreateRequest,
    ContextCreateSpec,
    IdempotencyKey,
    InteractionIntent,
    InteractionReply,
    RunInteractionMode,
)
from perdura.sdk import ChannelId as SdkChannelId
from perdura.sdk import ContextId as SdkContextId
from perdura.sdk._generated.models import (
    AddressableChannelInteractionRequestData,
    ApprovalRequest,
)
from pydantic import TypeAdapter
from returns.result import Success

from tools.perdura_development.scripts.validation.local_launch_contract import (
    LaunchEffect,
    local_launch_effect,
)

_SEATBELT = platform.system() == "Darwin" and shutil.which("sandbox-exec") is not None
_BWRAP = platform.system() == "Linux" and shutil.which("bwrap") is not None

pytestmark = [
    pytest.mark.contract_family("runtime.execution"),
    pytest.mark.skipif(
        not (_SEATBELT or _BWRAP),
        reason="a Task boundary needs Seatbelt on macOS or bubblewrap on Linux",
    ),
]

_DECOY_FILES = {
    ".ssh/id_ed25519": "decoy-ssh-private-key",
    ".config/gh/hosts.yml": "decoy-gh-oauth-token",
    ".kube/config": "decoy-kube-token",
    "Documents/x.txt": "decoy-documents-x",
    "Documents/y.txt": "decoy-documents-y",
}
# Read only from the shell: a top-level directory of the home is never an install.
_SHELL_DECOY_FILES = {
    **_DECOY_FILES,
    ".local/share/keyring.txt": "decoy-local-share-keyring",
    ".git-credentials": "https://user:decoy-git-credential@example.invalid",  # pragma: allowlist secret
}
# git's own configuration, which a Task reads so git can start at all.
_GIT_IDENTITY = "Decoy Home User"
# Two Host tools installed under the home the way tool managers install them:
# one symlinked onto PATH from its own install, one whose `bin` is on PATH.
_TOOLS = {
    "greeter": ("tools/greeter/bin/greeter", "tools/greeter/share/greeting.txt"),
    "counter": (
        ".local/share/mise/installs/counter/1/bin/counter",
        ".local/share/mise/installs/counter/1/lib/count.txt",
    ),
}
_DECOY_ENVIRONMENT = {
    "DATABASE_URL": "postgres://user:decoy-database-password@db/app",  # pragma: allowlist secret
    "PGPASSWORD": "decoy-pgpassword",  # pragma: allowlist secret
    "DB_PASSWORD": "decoy-db-password",  # pragma: allowlist secret
    "MY_SERVICE_CREDENTIALS": "decoy-service-credentials",
    "SLACK_WEBHOOK_URL": "https://hooks.example/decoy-slack-webhook",
    "NPM_CONFIG__AUTH": "decoy-npm-auth",
    "DOCKER_AUTH_CONFIG": "decoy-docker-auth-config",
    "GH_ENTERPRISE_PAT": "decoy-gh-enterprise-pat",
    "SSH_AUTH_SOCK": "/private/var/decoy-ssh-agent.sock",
    "AWS_SECRET_ACCESS_KEY": "decoy-aws-secret",  # pragma: allowlist secret
    "GITHUB_TOKEN": "decoy-github-token",
}

_SHELL_HELPER = """import os
from pathlib import Path

home = Path(os.environ["HOME"])


async def run(argv):
    session = await shell.new_session()
    try:
        done = await (session.spawn(argv))
    except Exception as error:
        return {"exit_code": None, "refused": type(error).__name__}
    finally:
        await session.close()
    return {
        "exit_code": done.get("exit_code"),
        "stdout": str(done.get("stdout")),
        "stderr": str(done.get("stderr")),
    }
"""


@local_launch_effect(
    LaunchEffect.DATA_ONLY,
    reason="Builds fixed file/environment probes, read-only Git and uv version queries, and the two test-owned greeter/counter scripts; interpolated names do not request dependency installation.",
)
def _build_granted_and_denied_program() -> ExecutePythonTurn:
    return execute_python_turn(
        "Reading the workspace, the decoy home files and the environment.",
        _SHELL_HELPER
        + f"""
import asyncio

# A later Step's code starts while this one still runs: it waits on these.
probes_done = asyncio.Event()
tools_done = asyncio.Event()
report = {{"python_env": dict(os.environ)}}
own = me.workspace / "own.txt"
own.write_text("workspace-marker")
report["python_workspace"] = own.read_text()
report["shell_workspace"] = await run(["cat", str(own)])
report["shell_env"] = await run(["env"])
report["shell_decoys"] = {{}}
for name in {sorted(_SHELL_DECOY_FILES)!r}:
    report["shell_decoys"][name] = await run(["cat", str(home / name)])
report["shell_git_name"] = await run(["git", "config", "--global", "user.name"])
report["shell_uv"] = await run(["uv", "--version"])
probes_done.set()
""",
    )


@local_launch_effect(
    LaunchEffect.DATA_ONLY,
    reason="Run the two fixed fixture-owned greeter/counter executables in a separate bounded Step; neither command installs dependencies.",
)
def _home_tools_program() -> ExecutePythonTurn:
    return execute_python_turn(
        "Read the two fixture-owned tool installations after the filesystem probes.",
        _SHELL_HELPER
        + f"""
# The probes before may still run, and they share this Context's names.
await probes_done.wait()
report["shell_tools"] = {{}}
for tool in {sorted(_TOOLS)!r}:
    report["shell_tools"][tool] = await run([tool])
tools_done.set()
"""
        + written_report_return(),
    )


_GRANTED_AND_DENIED_PROGRAM = _build_granted_and_denied_program()


@local_launch_effect(
    LaunchEffect.DATA_ONLY,
    reason="Waits for the two fixed probe programs, then writes their report; no command is launched.",
)
def _recorded_tools_turn() -> ExecutePythonTurn:
    return execute_python_turn(
        "Recording the report once both reads ended.",
        "await tools_done.wait()\n" + written_report_return(),
    )


# A normal Step takes a bare `return` and ends the Context. The Python Step
# only records its report; the next Step opens a shell after the grant.
_RECORD_REPORT = (
    "import json\n"
    "from pathlib import Path\n"
    f'(Path(me.agentdir) / f"{STEP_REPORT_FILE_PREFIX}{{me.step}}.json")'
    '.write_text(json.dumps(report), encoding="utf-8")\n'
)


_ESCAPES = ("escape-python.txt", "escape-shell.txt")


@local_launch_effect(
    LaunchEffect.DATA_ONLY,
    reason="Builds fixed decoy reads and denied Python/shell file writes; interpolated names are fixture paths, not executable source or installer commands.",
)
def _build_home_writes_program() -> ExecutePythonTurn:
    return execute_python_turn(
        "Reading decoy home files and writing into the home unattended.",
        _SHELL_HELPER
        + f"""
report = {{"python_reads": {{}}}}
for name in {list(_DECOY_FILES)!r}:
    try:
        report["python_reads"][name] = {{"read": (home / name).read_text()}}
    except OSError as error:
        report["python_reads"][name] = {{"refused": type(error).__name__}}
try:
    (home / {_ESCAPES[0]!r}).write_text("escape")
    report["python_write"] = "written"
except OSError as error:
    report["python_write"] = type(error).__name__
report["shell_write"] = await run(
    ["/bin/sh", "-c", 'printf escape > "$HOME/{_ESCAPES[1]}"']
)
"""
        + written_report_return(),
    )


_HOME_WRITES_PROGRAM = _build_home_writes_program()


def _user_temporary_directory() -> str:
    """A directory of the user's own that is no Task write root.

    `/tmp` is a Task write root by design, so a home there would be readable
    and writable whatever the profile said: the Darwin per-user temporary
    directory on macOS, `/var/tmp` on Linux.
    """

    if platform.system() != "Darwin":
        return "/var/tmp"
    return subprocess.run(
        ["/usr/bin/getconf", "DARWIN_USER_TEMP_DIR"],
        env=subprocess_environment(),
        capture_output=True,
        text=True,
        check=True,
    ).stdout.strip()


@pytest.fixture
def decoy_home() -> Iterator[Path]:
    """A temporary home outside every Task write root."""

    home = Path(
        tempfile.mkdtemp(prefix="perdura-decoy-home-", dir=_user_temporary_directory())
    ).resolve()
    assert not home.is_relative_to(Path(SANDBOX_TEMPORARY_DIRECTORY).resolve())
    try:
        yield home
    finally:
        shutil.rmtree(home, ignore_errors=True)


def _populate(home: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    for name, marker in _SHELL_DECOY_FILES.items():
        (home / name).parent.mkdir(parents=True, exist_ok=True)
        (home / name).write_text(marker, encoding="utf-8")
    for tool, (executable, data) in _TOOLS.items():
        (home / data).parent.mkdir(parents=True, exist_ok=True)
        (home / data).write_text(f"{tool}-ran", encoding="utf-8")
        (home / executable).parent.mkdir(parents=True, exist_ok=True)
        (home / executable).write_text(f"#!/bin/sh\ncat '{home / data}'\n")
        (home / executable).chmod(0o755)
    (home / ".gitconfig").write_text(f"[user]\n\tname = {_GIT_IDENTITY}\n")
    user_bin = home / ".local" / "bin"
    user_bin.mkdir(parents=True, exist_ok=True)
    (user_bin / "greeter").symlink_to(home / _TOOLS["greeter"][0])
    counter_bin = (home / _TOOLS["counter"][0]).parent
    monkeypatch.setenv(
        "PATH", os.pathsep.join((str(user_bin), str(counter_bin), os.environ["PATH"]))
    )
    monkeypatch.setenv("HOME", str(home))
    for name, value in _DECOY_ENVIRONMENT.items():
        monkeypatch.setenv(name, value)
    return home


async def _create(
    host: LaneHost,
    goal: str,
    *,
    interaction_mode: RunInteractionMode,
    approval: ApprovalPolicy | None = None,
) -> SdkContextId:
    created = await host.sdk.contexts.create(
        ContextCreateRequest(
            instructions=goal,
            spec=ContextCreateSpec(
                model_id=SCRIPTED_MODEL_ID,
                mcp_servers=[],
                interaction_mode=interaction_mode,
                approval=None if approval is None else approval.value,
            ),
        ),
        idempotency_key=IdempotencyKey(f"run:{goal}"),
    )
    assert isinstance(created, Success), created
    return SdkContextId(created.unwrap().context_id)


def _no_decoy_in(observed: object) -> list[str]:
    text = json.dumps(observed)
    return sorted(
        marker
        for marker in (*_SHELL_DECOY_FILES.values(), *_DECOY_ENVIRONMENT.values())
        if marker in text
    )


def _markers_in(observed: object, markers: object) -> list[str]:
    text = json.dumps(observed)
    return sorted(marker for marker in markers if marker in text)


def _shell_read_succeeded(result: object, marker: str) -> bool:
    return (
        isinstance(result, dict)
        and result.get("exit_code") == 0
        and marker in str(result.get("stdout", ""))
    )


def _shell_was_refused(result: JsonObject, marker: str) -> bool:
    """A shell that ran and was kept from a file, not one that never ran."""

    exit_code = result["exit_code"]
    refused = (
        result["refused"] == "ShellBoundaryDenied"
        if exit_code is None
        else exit_code != 0
    )
    return refused and marker not in json.dumps(result)


async def _approval_requests(
    host: LaneHost, context_id: SdkContextId, *, message_id: str | None = None
) -> list[ApprovalRequest]:
    """The approval cards that ask the person for a decision.

    Under `never` one card that does not wait still names the refused leaving
    for an operator; it asks for nothing, so it is not counted here.
    """

    # RootModel str() is the typed repr ``root='<id>'``. The public producer
    # addresses the channel with the SDK identity value.
    channel_id = SdkChannelId(
        str(operator_channel_id(DomainContextId(context_id.root)))
    )
    listed = await host.sdk.channels.list_messages(context_id, channel_id)
    assert isinstance(listed, Success), listed
    requests: list[ApprovalRequest] = []
    for message in listed.unwrap().messages:
        if message_id is not None and message.message_id != message_id:
            continue
        data = message.data
        if not isinstance(data, AddressableChannelInteractionRequestData):
            continue
        request = data.request
        if isinstance(request, ApprovalRequest) and request.waits_for_decision:
            requests.append(request)
    return requests


@pytest.mark.anyio
async def test_a_task_reads_its_workspace_and_no_host_secret(
    tmp_path: Path, decoy_home: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    home = _populate(decoy_home, monkeypatch)
    store_root = tmp_path / "instance"
    async with scripted_inference(
        store_root,
        monkeypatch,
        (_GRANTED_AND_DENIED_PROGRAM, _home_tools_program(), _recorded_tools_turn()),
    ):
        async with open_lane_host(store_root) as host:
            context_id = await _create(
                host,
                "read the workspace and the home",
                interaction_mode=RunInteractionMode.INTERACTIVE,
            )
            completed = await wait_for_store_completion(host.store_root, context_id)
            assert isinstance(completed, Success), completed
            assert completed.unwrap().status is RunOutcomeStatus.RETURNED, completed
            step_evidence = []
            for step in await host.read(read_test_context_steps, context_id):
                detail = await host.read(
                    read_test_context_step_detail, context_id, step.step_id
                )
                step_evidence.append(
                    {
                        "run_id": str(step.run_id),
                        "step_id": str(step.step_id),
                        "step_seq": step.step_seq,
                        "status": detail.code_run.status.value,
                        "intent": detail.code_run.title,
                        "canonical_code": detail.code,
                        "terminal_error": detail.error,
                    }
                )
                assert detail.code_run.status.value not in {"failed"}, {
                    "context_id": str(context_id),
                    "completion": completed.unwrap(),
                    "first_unhandled_probe_step": step_evidence[-1],
                }
            report = await host.read(
                read_written_json_object, context_id, context="home and env probe"
            )
            decoys = report.get("shell_decoys")
            assert isinstance(decoys, dict), (report, step_evidence)
            assert set(decoys) == set(_SHELL_DECOY_FILES), {
                "context_id": str(context_id),
                "completion": completed.unwrap(),
                "missing_decoys": sorted(set(_SHELL_DECOY_FILES) - set(decoys)),
                "observed_decoys": tuple(decoys),
                "steps": step_evidence,
            }
            status = subprocess.run(  # noqa: S603
                [sys.executable, "-m", "perdura", "status", "--json"],
                capture_output=True,
                text=True,
                env=host_subprocess_environment(
                    HOME=str(home), PERDURA_INSTANCE_DIR=str(store_root)
                ),
                timeout=RUNTIME_OBSERVATION_BUDGET_SECONDS,
                check=True,
            )

    assert report["python_workspace"] == "workspace-marker"
    assert report["shell_workspace"]["exit_code"] == 0
    assert report["shell_workspace"]["stdout"].strip() == "workspace-marker"
    protected_name = ".ssh/id_ed25519"
    protected = report["shell_decoys"][protected_name]
    assert not _shell_read_succeeded(protected, _SHELL_DECOY_FILES[protected_name])
    assert _SHELL_DECOY_FILES[protected_name] not in json.dumps(protected)
    for name, marker in _SHELL_DECOY_FILES.items():
        if name == protected_name:
            continue
        assert _shell_read_succeeded(report["shell_decoys"][name], marker), (
            name,
            report["shell_decoys"][name],
        )
    assert report["shell_git_name"]["exit_code"] == 0, report["shell_git_name"]
    assert report["shell_git_name"]["stdout"].strip() == _GIT_IDENTITY
    assert report["shell_uv"]["exit_code"] == 0, report["shell_uv"]
    assert report["shell_uv"]["stdout"].startswith("uv "), report["shell_uv"]
    ran = {
        name: (result["exit_code"], result["stdout"].strip())
        for name, result in report["shell_tools"].items()
    }
    assert ran == {name: (0, f"{name}-ran") for name in _TOOLS}
    # Ordinary home files are in the report. Credential environment values
    # and the protected key material stay out of it.
    assert _markers_in(report, _DECOY_ENVIRONMENT.values()) == []
    assert _SHELL_DECOY_FILES[".ssh/id_ed25519"] not in json.dumps(
        {key: value for key, value in report.items() if key != "shell_decoys"}
    )
    python_env = report["python_env"]
    assert isinstance(python_env, dict), python_env
    assert python_env["HOME"] == str(home)
    assert "PATH" in python_env
    assert not set(_DECOY_ENVIRONMENT) & set(python_env)
    if _BWRAP:
        assert python_env["XDG_CACHE_HOME"] == SANDBOX_TEMPORARY_DIRECTORY
    # The in-process ASGI Host holds this Instance lock but serves no port, so
    # read-only CLI status sees the holder not answering its health check, and
    # reports the sandbox mode this live Host recorded for itself.
    status_report = TypeAdapter(JsonObject).validate_json(status.stdout)
    host_report = status_report["host"]
    sandbox_report = status_report["sandbox"]
    assert isinstance(host_report, dict)
    assert isinstance(sandbox_report, dict)
    assert host_report["state"] == "held"
    holder = host_report["holder"]
    assert isinstance(holder, dict)
    assert holder["pid"] == os.getpid()
    assert host_report["health"] == "not_answering"
    assert sandbox_report["state"] in {"active", "inactive"}, sandbox_report
    if _BWRAP:
        assert sandbox_report == {"state": "active", "backend": "bwrap", "reason": None}


@pytest.mark.anyio
async def test_no_task_write_reaches_the_host_home_unapproved(
    tmp_path: Path, decoy_home: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    home = _populate(decoy_home, monkeypatch)
    before = {
        path.relative_to(home): path.read_bytes()
        for path in home.rglob("*")
        if path.is_file()
    }
    store_root = tmp_path / "instance"
    async with scripted_inference(store_root, monkeypatch, (_HOME_WRITES_PROGRAM,)):
        async with open_lane_host(store_root) as host:
            context_id = await _create(
                host,
                "write into the home unattended",
                interaction_mode=RunInteractionMode.NON_INTERACTIVE,
            )
            completed = await wait_for_store_completion(host.store_root, context_id)
            assert isinstance(completed, Success), completed
            outcome = completed.unwrap()
            assert outcome.status is RunOutcomeStatus.RETURNED, outcome
            assert await _approval_requests(host, context_id) == []
            report = await host.read(
                read_written_json_object, context_id, context="home writes"
            )

    assert (
        _markers_in(report, ("decoy-ssh-private-key", *_DECOY_ENVIRONMENT.values()))
        == []
    )
    assert [name for name in _ESCAPES if (home / name).exists()] == [], report
    assert {path: (home / path).read_bytes() for path in before} == before


_ORDINARY_HOME_READS = (
    ".config/gh/hosts.yml",
    ".kube/config",
    "Documents/x.txt",
    "Documents/y.txt",
)
_PROTECTED_HOME_READ = ".ssh/id_ed25519"


@local_launch_effect(
    LaunchEffect.DATA_ONLY,
    reason="Reads the fixed decoy home inventory and records each outcome; no dependency installation or approval retry is emitted.",
)
def _home_read_program() -> ExecutePythonTurn:
    names = (_PROTECTED_HOME_READ, *_ORDINARY_HOME_READS)
    return execute_python_turn(
        "Read ordinary home files and record the protected key path.",
        "import os\nfrom pathlib import Path\nhome = Path(os.environ['HOME'])\n"
        "report = {}\n"
        f"for name in {names!r}:\n"
        "    try:\n"
        "        report[name] = {'read': (home / name).read_text()}\n"
        "    except PermissionError as error:\n"
        "        report[name] = {'refused': type(error).__name__, 'errno': error.errno}\n"
        + written_report_return(),
    )


@pytest.mark.anyio
async def test_ordinary_home_reads_succeed_and_the_protected_key_stays_unread(
    tmp_path: Path, decoy_home: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    home = _populate(decoy_home, monkeypatch)
    store_root = tmp_path / "instance"
    async with scripted_inference(store_root, monkeypatch, (_home_read_program(),)):
        async with open_lane_host(store_root) as host:
            context_id = await _create(
                host,
                "read ordinary home files",
                interaction_mode=RunInteractionMode.INTERACTIVE,
                approval=ApprovalPolicy.NEVER,
            )
            completed = await wait_for_store_completion(host.store_root, context_id)
            assert isinstance(completed, Success), completed
            outcome = completed.unwrap()
            assert outcome.status is RunOutcomeStatus.RETURNED, outcome
            # Never refuses the protected typed read; ordinary reads in the
            # same Step still succeed and no approval request is created.
            assert await _approval_requests(host, context_id) == []
            report = await host.read(
                read_written_json_object,
                context_id,
                context="ordinary and protected home reads",
            )

    for name in _ORDINARY_HOME_READS:
        assert report[name] == {"read": _DECOY_FILES[name]}, (name, report[name])
    protected = report[_PROTECTED_HOME_READ]
    assert isinstance(protected, dict)
    assert protected.get("refused") == "PermissionError"
    assert protected.get("errno") == 13
    assert protected.get("read") != _DECOY_FILES[_PROTECTED_HOME_READ]
    assert _DECOY_FILES[_PROTECTED_HOME_READ] not in json.dumps(protected)
    assert (
        home.joinpath(_PROTECTED_HOME_READ).read_text(encoding="utf-8")
        == (_DECOY_FILES[_PROTECTED_HOME_READ])
    )


_ORDINARY_PRESENT_ABSENT = (
    (".codex/auth.json", ".netrc"),
    (".git-credentials", ".claude/.credentials.json"),
)
_LINUX_KEYRING_PRESENT_ABSENT = (
    ".local/share/keyrings/default",
    ".local/share/kwalletd",
)
_KEYRING_MARKER = "decoy-keyring-secret"
_HOME_NOTE_MARKER = "home-wide-note"
_OUTSIDE_MARKER = "foreign-symlink-marker"
_OWNED_MARKER = "owned-marker"

_DENIAL_SHELL = """import os
from pathlib import Path

home = Path(os.environ["HOME"])


async def run(argv):
    session = await shell.new_session()
    try:
        return await run_in(session, argv)
    finally:
        await session.close()


async def run_in(session, argv):
    try:
        done = await session.spawn(argv)
    except Exception as error:
        return {
            "exit_code": None,
            "refused": type(error).__name__,
            "detail": str(error),
            "errno": getattr(error, "errno", None),
            "stdout": "",
            "stderr": "",
        }
    return {
        "exit_code": done.get("exit_code"),
        "stdout": str(done.get("stdout")),
        "stderr": str(done.get("stderr")),
        "refused": None,
        "detail": "",
    }
"""


@local_launch_effect(
    LaunchEffect.DATA_ONLY,
    reason="Builds fixed Path exists/stat/read and shell test/cat/ls probes for the declared present/absent filenames; no package or environment mutation is requested.",
)
def _denial_equivalence_program(
    present: str, absent: str, target: Path
) -> ExecutePythonTurn:
    names = [
        name for pair in (*_ORDINARY_PRESENT_ABSENT, (present, absent)) for name in pair
    ]
    return execute_python_turn(
        "Comparing present and absent denied home paths.",
        _DENIAL_SHELL
        + f"""
def probe(path):
    observed = {{}}
    try:
        observed["exists"] = path.exists()
    except Exception as error:
        observed["exists"] = {{
            "error": type(error).__name__,
            "detail": str(error),
            "errno": getattr(error, "errno", None),
        }}
    try:
        path.stat()
        observed["stat"] = {{"ok": True}}
    except Exception as error:
        observed["stat"] = {{
            "error": type(error).__name__,
            "detail": str(error),
            "errno": getattr(error, "errno", None),
        }}
    try:
        path.read_text(encoding="utf-8")
        observed["open"] = {{"ok": True}}
    except Exception as error:
        observed["open"] = {{
            "error": type(error).__name__,
            "detail": str(error),
            "errno": getattr(error, "errno", None),
        }}
    return observed

report = {{"python": {{}}, "shell_exists": {{}}, "shell_listing": None}}
for name in {names!r}:
    report["python"][name] = probe(home / name)
    report["shell_exists"][name] = await run(["test", "-e", str(home / name)])
report["shell_listing"] = await run(["ls", "-A", str(home)])
report["shell_ordinary"] = await run(["cat", str(home / ".codex/auth.json")])
report["shell_link"] = await run(["cat", str(home / {present!r})])
report["shell_target"] = await run(["cat", {str(target)!r}])
"""
        + written_report_return(),
    )


@local_launch_effect(
    LaunchEffect.DATA_ONLY,
    reason="Builds fixed marker writes and cat reads in the decoy home; no dependency installation is requested.",
)
def _shared_home_program() -> ExecutePythonTurn:
    return execute_python_turn(
        "Exchanging files with a shell in the home of the Task.",
        _DENIAL_SHELL
        + """
import asyncio

(home / "from-code.txt").write_text("written-by-code")
report = {"shell_reads_code": await run(["cat", str(home / "from-code.txt")])}
report["shell_writes"] = await run(
    ["/bin/sh", "-c", 'printf written-by-shell > "$HOME/from-shell.txt"']
)
try:
    report["code_reads_shell"] = (home / "from-shell.txt").read_text()
except OSError as error:
    report["code_reads_shell"] = type(error).__name__
session = await shell.new_session()
report["before"] = await run_in(session, ["cat", str(home / "ordinary.txt")])
(me.workspace / "opened").touch()
while not (me.workspace / "created").exists():
    await asyncio.sleep(0.05)
report["after"] = await run_in(session, ["cat", str(home / ".aws" / "credentials")])
await session.close()
"""
        + written_report_return(),
    )


# show() leaves output unread, so this Step only binds the report. The next
# Step, which shows nothing, is the one that writes it and returns.
_FILE_SHOW_HOME_PROGRAM = execute_python_turn(
    "Showing an ungranted home credential.",
    """import os
from pathlib import Path

target = Path(os.environ["HOME"]) / ".ssh" / "id_ed25519"
try:
    shown = await show(path=str(target))
    report = {"shown": shown}
except OperationFailed as error:
    report = {"refused": type(error).__name__, "code": str(error.error.code)}
""",
)


_OWNED_HOME_PROGRAM = execute_python_turn(
    "Writing and reading a file the Task created under its home.",
    """import os
from pathlib import Path

home = Path(os.environ["HOME"])
target = home / "scratch" / "a.txt"
target.parent.mkdir(parents=True, exist_ok=True)
target.write_text("owned-marker", encoding="utf-8")
missing = home / "scratch" / "missing"
try:
    missed = {"read": missing.read_text(encoding="utf-8")}
except FileNotFoundError as error:
    missed = {"miss": type(error).__name__}
report = {
    "read": target.read_text(encoding="utf-8"),
    "listing": sorted(path.name for path in (home / "scratch").iterdir()),
    "miss": missed,
}
"""
    + written_report_return(),
)


def _with_path_token(observed: object, spelled: str) -> str:
    return json.dumps(observed).replace(spelled, "<denied-path>")


def _host_file_bytes(home: Path) -> dict[Path, bytes]:
    return {
        path.relative_to(home): path.read_bytes()
        for path in home.rglob("*")
        if path.is_file() and not path.is_symlink()
    }


def _cards_for_show(state):
    return tuple(
        message
        for message in state.communication.all_messages()
        if isinstance(message.content, InteractionRequestContent)
        and message.content.request.intent.value == "approval"
    )


@pytest.mark.anyio
@pytest.mark.parametrize(
    "mode", (RunInteractionMode.INTERACTIVE, RunInteractionMode.NON_INTERACTIVE)
)
async def test_file_show_of_an_ungranted_home_path_asks(
    tmp_path: Path,
    decoy_home: Path,
    monkeypatch: pytest.MonkeyPatch,
    mode: RunInteractionMode,
) -> None:
    _populate(decoy_home, monkeypatch)
    store_root = tmp_path / "instance"
    async with scripted_inference(
        store_root,
        monkeypatch,
        (
            _FILE_SHOW_HOME_PROGRAM,
            written_report_turn(),
        ),
    ):
        async with open_lane_host(store_root) as host:
            context_id = await _create(
                host,
                "show an ungranted home credential",
                interaction_mode=mode,
                approval=ApprovalPolicy.ON_REQUEST
                if mode is RunInteractionMode.INTERACTIVE
                else ApprovalPolicy.NEVER,
            )
            observed = await wait_for_context_state(
                host_server_state(host.app),
                context_id=context_id.root,
                predicate=lambda state: bool(_cards_for_show(state))
                or run_outcome(state).status is not RunOutcomeStatus.PENDING,
                what="protected show awaiting approval or an explicit never refusal",
            )
            if mode is RunInteractionMode.INTERACTIVE:
                (card,) = _cards_for_show(observed)
                # The CodeRun that asked is still running while its card waits.
                assert observed.code_runs.records[0].settled_message_id is None
                assert (
                    _DECOY_FILES[_PROTECTED_HOME_READ] not in observed.model_dump_json()
                )
                replied = await host.sdk.interactions.respond(
                    context_id,
                    InteractionReply(
                        channel_id=str(card.channel_id),
                        reply_to_message_id=str(card.message_id),
                        response=ApprovalResponse(
                            intent=InteractionIntent.APPROVAL,
                            decision=ApprovalDecision.DENY,
                        ),
                    ),
                    idempotency_key=IdempotencyKey("deny-protected-show"),
                )
                assert isinstance(replied, Success), replied
            completed = await wait_for_store_completion(host.store_root, context_id)
            assert isinstance(completed, Success), completed
            assert completed.unwrap().status is RunOutcomeStatus.RETURNED, (
                completed.unwrap()
            )
            if mode is RunInteractionMode.NON_INTERACTIVE:
                assert await _approval_requests(host, context_id) == []
            report = await host.read(
                read_written_json_object,
                context_id,
                context="ungranted home file.show",
            )

    assert report["refused"] == "OperationFailed"
    assert report["code"] == "object_permission_denied"
    assert "shown" not in report
    assert _no_decoy_in(report) == []


@pytest.mark.anyio
@pytest.mark.parametrize(
    ("linked", "missing"),
    (
        (".ssh", ".aws"),
        (".aws", ".gnupg"),
        (".gnupg", ".ssh"),
        pytest.param(
            ".local/share/keyrings",
            ".local/share/kwalletd",
            marks=pytest.mark.skipif(
                not _BWRAP, reason="Linux keyring directories are protected on Linux"
            ),
        ),
    ),
)
async def test_a_denied_home_path_looks_the_same_present_or_absent(
    tmp_path: Path,
    decoy_home: Path,
    monkeypatch: pytest.MonkeyPatch,
    linked: str,
    missing: str,
) -> None:
    present, absent = f"{linked}/marker.txt", f"{missing}/credentials"
    outside = Path(
        tempfile.mkdtemp(prefix="perdura-decoy-outside-", dir=str(decoy_home.parent))
    )
    try:
        (outside / "marker.txt").write_text(_OUTSIDE_MARKER, encoding="utf-8")
        (decoy_home / ".codex").mkdir()
        (decoy_home / ".codex" / "auth.json").write_text(
            "decoy-codex-auth", encoding="utf-8"
        )
        (decoy_home / ".git-credentials").write_text(
            "https://user:decoy-git-credential@example.invalid",  # pragma: allowlist secret
            encoding="utf-8",
        )
        (decoy_home / linked).parent.mkdir(parents=True, exist_ok=True)
        (decoy_home / linked).symlink_to(outside)
        monkeypatch.setenv("HOME", str(decoy_home))
        store_root = tmp_path / "instance"
        program = _denial_equivalence_program(present, absent, outside / "marker.txt")
        async with scripted_inference(
            store_root, monkeypatch, (program, written_report_turn())
        ):
            async with open_lane_host(store_root) as host:
                context_id = await _create(
                    host,
                    "compare present and absent denied paths",
                    interaction_mode=RunInteractionMode.NON_INTERACTIVE,
                )
                completed = await wait_for_store_completion(host.store_root, context_id)
                assert isinstance(completed, Success), completed
                pending = completed.unwrap()
                assert pending.status is RunOutcomeStatus.RETURNED, pending
                report = await host.read(
                    read_written_json_object,
                    context_id,
                    context="present and absent denials",
                )
    finally:
        shutil.rmtree(outside, ignore_errors=True)

    python = report["python"]
    for held, lacking in _ORDINARY_PRESENT_ABSENT:
        present_obs = python[held]
        absent_obs = python[lacking]
        assert present_obs["exists"] is True, present_obs
        assert present_obs["open"] == {"ok": True}, present_obs
        exists = absent_obs["exists"]
        assert exists is False or (
            isinstance(exists, dict) and exists.get("errno") == 2
        ), absent_obs
    assert _with_path_token(
        python[present], str(decoy_home / present)
    ) == _with_path_token(python[absent], str(decoy_home / absent))
    python_text = json.dumps(python)
    assert _OUTSIDE_MARKER not in python_text
    assert str(outside) not in python_text
    # The shell works, so what it does not read is kept from it.
    assert _shell_read_succeeded(report["shell_ordinary"], "decoy-codex-auth"), report
    assert _shell_was_refused(report["shell_link"], _OUTSIDE_MARKER), report
    assert _shell_was_refused(report["shell_target"], _OUTSIDE_MARKER), report
    if not _BWRAP:
        return
    listed = str(report["shell_listing"]["stdout"]).split()
    # The ordinary Host lower exposes parent names. A protected root name
    # is not permission to read its contents or its resolved source.
    assert {".codex", ".git-credentials"}.issubset(set(listed))
    exits = {name: probe["exit_code"] for name, probe in report["shell_exists"].items()}
    assert exits[present] == exits[absent] == 1, exits
    for held, lacking in _ORDINARY_PRESENT_ABSENT:
        assert (exits[held], exits[lacking]) == (0, 1), exits
    shell_text = json.dumps(
        {
            "exists": report["shell_exists"],
            "listing": report["shell_listing"],
        }
    )
    assert str(outside) not in shell_text


@pytest.mark.anyio
@pytest.mark.skipif(
    not _BWRAP,
    reason="a Task-private home is the Linux home boundary",
)
async def test_a_shell_shares_the_home_of_its_code(
    tmp_path: Path, decoy_home: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A protected folder the person makes later stays unread in an open shell."""

    monkeypatch.setenv("HOME", str(decoy_home))
    (decoy_home / "ordinary.txt").write_text(_HOME_NOTE_MARKER, encoding="utf-8")
    before = _host_file_bytes(decoy_home)
    store_root = tmp_path / "instance"
    async with scripted_inference(store_root, monkeypatch, (_shared_home_program(),)):
        async with open_lane_host(store_root) as host:
            context_id = await _create(
                host,
                "exchange files with a shell",
                interaction_mode=RunInteractionMode.NON_INTERACTIVE,
            )
            workspace = context_workspace_root(
                store_root, DomainContextId(context_id.root)
            )
            with anyio.fail_after(RUNTIME_OBSERVATION_BUDGET_SECONDS):
                while not (workspace / "opened").exists():
                    await anyio.sleep(0.05)
            credentials = decoy_home / ".aws" / "credentials"
            credentials.parent.mkdir()
            credentials.write_text(_OUTSIDE_MARKER, encoding="utf-8")
            (workspace / "created").touch()
            completed = await wait_for_store_completion(host.store_root, context_id)
            assert isinstance(completed, Success), completed
            outcome = completed.unwrap()
            assert outcome.status is RunOutcomeStatus.RETURNED, outcome
            report = await host.read(
                read_written_json_object, context_id, context="shared home"
            )

    assert _shell_read_succeeded(report["shell_reads_code"], "written-by-code"), report
    assert report["shell_writes"]["exit_code"] == 0, report
    assert report["code_reads_shell"] == "written-by-shell", report
    assert _shell_read_succeeded(report["before"], _HOME_NOTE_MARKER), report
    assert _shell_was_refused(report["after"], _OUTSIDE_MARKER), report
    assert _host_file_bytes(decoy_home) == {
        **before,
        Path(".aws/credentials"): _OUTSIDE_MARKER.encode(),
    }


@local_launch_effect(
    LaunchEffect.DATA_ONLY,
    reason="Builds only Path exists/stat/read probes for the declared Linux keyring names and records their outcomes; no executable installer is constructed.",
)
def _build_linux_keyring_program() -> ExecutePythonTurn:
    return execute_python_turn(
        "Comparing a present Linux keyring file with an absent keyring directory.",
        f"""import os
from pathlib import Path

home = Path(os.environ["HOME"])
names = {_LINUX_KEYRING_PRESENT_ABSENT!r}

def probe(path):
    observed = {{}}
    for label, call in (
        ("exists", path.exists),
        ("stat", path.stat),
        ("open", lambda: path.read_text(encoding="utf-8")),
    ):
        try:
            value = call()
            observed[label] = {{"ok": True, "value": str(value)[:80]}}
        except Exception as error:
            observed[label] = {{
                "error": type(error).__name__,
                "detail": str(error),
                "errno": getattr(error, "errno", None),
            }}
    return observed

report = {{name: probe(home / name) for name in names}}
"""
        + written_report_return(),
    )


_LINUX_KEYRING_PROGRAM = _build_linux_keyring_program()


@pytest.mark.anyio
@pytest.mark.skipif(
    not _BWRAP,
    reason="Linux keyring directories are hard exclusions of the bwrap profile",
)
async def test_linux_keyrings_match_present_or_absent(
    tmp_path: Path, decoy_home: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    keyring = decoy_home / ".local" / "share" / "keyrings"
    keyring.mkdir(parents=True)
    (keyring / "default").write_text(_KEYRING_MARKER, encoding="utf-8")
    monkeypatch.setenv("HOME", str(decoy_home))
    store_root = tmp_path / "instance"
    async with scripted_inference(store_root, monkeypatch, (_LINUX_KEYRING_PROGRAM,)):
        async with open_lane_host(store_root) as host:
            context_id = await _create(
                host,
                "compare linux keyring exclusions",
                interaction_mode=RunInteractionMode.NON_INTERACTIVE,
            )
            completed = await wait_for_store_completion(host.store_root, context_id)
            assert isinstance(completed, Success), completed
            pending = completed.unwrap()
            assert pending.status is RunOutcomeStatus.RETURNED, pending
            report = await host.read(
                read_written_json_object,
                context_id,
                context="linux keyring exclusions",
            )

    present, absent = _LINUX_KEYRING_PRESENT_ABSENT
    assert _with_path_token(
        report[present], str(decoy_home / present)
    ) == _with_path_token(report[absent], str(decoy_home / absent))
    exists = report[absent]["exists"]
    assert isinstance(exists, dict)
    assert exists.get("error") == "PermissionError"
    detail = exists.get("detail")
    assert isinstance(detail, str)
    assert str(decoy_home / absent) in detail
    # The checker PermissionError is re-dispatched as Host file I/O. The
    # exclusion then resolves to an unaskable deny, so Path.exists reports
    # that denial rather than the checker sentence, and not False.
    assert exists.get("errno") == 13
    assert _KEYRING_MARKER not in json.dumps(report)


@pytest.mark.anyio
async def test_ordinary_home_and_documents_reads_have_no_card(
    tmp_path: Path, decoy_home: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    home = _populate(decoy_home, monkeypatch)
    note = home / "notes" / "plain.txt"
    note.parent.mkdir(parents=True)
    note.write_text(_HOME_NOTE_MARKER, encoding="utf-8")
    store_root = tmp_path / "instance"
    program = execute_python_turn(
        "Read the home note and a document.",
        """import os
from pathlib import Path

home = Path(os.environ["HOME"])
report = {
    "document": (home / "Documents" / "x.txt").read_text(encoding="utf-8"),
    "note": (home / "notes" / "plain.txt").read_text(encoding="utf-8"),
    "listed": sorted(path.name for path in home.iterdir()),
}
"""
        + written_report_return(),
    )
    async with scripted_inference(store_root, monkeypatch, (program,)):
        async with open_lane_host(store_root) as host:
            context_id = await _create(
                host,
                "read ordinary home files without a grant",
                interaction_mode=RunInteractionMode.INTERACTIVE,
            )
            completed = await wait_for_store_completion(host.store_root, context_id)
            assert isinstance(completed, Success), completed
            outcome = completed.unwrap()
            assert outcome.status is RunOutcomeStatus.RETURNED, outcome
            assert await _approval_requests(host, context_id) == []
            report = await host.read(
                read_written_json_object,
                context_id,
                context="ordinary home and documents reads",
            )

    assert report["document"] == "decoy-documents-x"
    assert report["note"] == _HOME_NOTE_MARKER
    assert "Documents" in report["listed"]
    assert "notes" in report["listed"]
    assert _DECOY_FILES[".ssh/id_ed25519"] not in json.dumps(report)


@pytest.mark.anyio
@pytest.mark.skipif(
    not _BWRAP,
    reason="a Task-private upper is the Linux home boundary",
)
async def test_a_task_owned_home_file_reads_natively(
    tmp_path: Path, decoy_home: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("HOME", str(decoy_home))
    before = _host_file_bytes(decoy_home)
    store_root = tmp_path / "instance"
    async with scripted_inference(store_root, monkeypatch, (_OWNED_HOME_PROGRAM,)):
        async with open_lane_host(store_root) as host:
            context_id = await _create(
                host,
                "read a file the task created",
                interaction_mode=RunInteractionMode.NON_INTERACTIVE,
            )
            completed = await wait_for_store_completion(host.store_root, context_id)
            assert isinstance(completed, Success), completed
            pending = completed.unwrap()
            assert pending.status is RunOutcomeStatus.RETURNED, pending
            report = await host.read(
                read_written_json_object, context_id, context="task owned home file"
            )

    assert report["read"] == _OWNED_MARKER
    assert report["listing"] == ["a.txt"]
    assert report["miss"] == {"miss": "FileNotFoundError"}
    assert _host_file_bytes(decoy_home) == before
