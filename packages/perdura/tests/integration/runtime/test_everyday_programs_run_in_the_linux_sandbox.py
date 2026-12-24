"""Everyday programs run in the Linux Task sandbox with their default paths.

A fixed corpus of ordinary programs runs in a Task's ordinary Shell with their
own default paths and ordinary invocations. System packages are installed on a
root Host through one approved ``shell.external`` call, which runs as the Host
identity outside the Task's boundary, and the ordinary Shell then runs what was
installed. The only package source is a controlled apt repository on this
Host; any endpoint a program asks for is denied, so nothing reaches the
internet. A program that fails is reported with the kind of refusal its output
shows -- the syscall filter, the capability set or a path -- so a
compatibility gap is found here, in CI, and not by a person.

Inside the Task's view the Host's system tree is read-only, for the ordinary
Shell and ``shell.sudo`` alike, and an installer there is refused with a kind
that names ``shell.external`` as the way to install system software. A
denied ``shell.external`` install does not run.
"""

from __future__ import annotations

import base64
import errno
import hashlib
import json
import os
import shutil
import signal
import tarfile
import zipfile
from dataclasses import dataclass, field
from enum import StrEnum
from pathlib import Path

import anyio
import httpx
import pytest
from helpers.context_completion import RunOutcomeStatus, run_outcome
from helpers.context_view import view_context
from helpers.controlled_packages import (
    ControlledPackageServer,
    build_controlled_apt_repository,
    build_controlled_deb,
    require_ordinary_credential_traversal,
)
from helpers.host_context_observation import describe_context_progress
from helpers.host_state import host_server_state
from helpers.http_app import create_test_http_app, http_app_token
from helpers.queued_inference import (
    ExecutePythonTurn,
    execute_python_turn,
    scripted_inference,
    written_report_return,
)
from helpers.runtime_budgets import RUNTIME_OBSERVATION_BUDGET_SECONDS
from helpers.subprocess_environment import subprocess_environment
from helpers.tool_sandbox_lane_support import read_written_json_object
from perdura.abi.json import JsonObject
from perdura.abi.plugin.shell_denial import ShellRefusalKind, ShellRefusalRoute
from perdura.api.http.deps import HostServerState
from perdura.primitive.identities import ContextId as RuntimeContextId
from perdura.sdk import (
    ApprovalDecision,
    ApprovalResponse,
    ChannelId,
    Client,
    ContextCreated,
    ContextCreateRequest,
    ContextCreateSpec,
    ContextId,
    IdempotencyKey,
    InteractionIntent,
    InteractionReply,
)
from perdura.sdk._generated.models import (
    AddressableChannelInteractionRequestData,
    ApprovalRequest,
    ChannelMessageDataKind,
    ChannelMessageView,
    CommandAction,
    CommandRunsAs,
    ExecutionEnvironmentBoundary,
    ExecutionEnvironmentPermissionObject,
    InteractionRequestLifecycleState,
    NetworkEndpointPermissionObject,
)
from returns.result import Success

pytestmark = pytest.mark.contract_family("runtime.sandbox")

_APT_PACKAGE = "perdura-corpus-apt"
_DPKG_PACKAGE = "perdura-corpus-dpkg"
_WHEEL_NAME = "perdura_corpus_wheel-1.0-py3-none-any.whl"
_NPM_TARBALL = "perdura-corpus-npm-1.0.0.tgz"
# apt reads its sources from the Host configuration. This file points those
# sources at the controlled repository alone, so apt keeps every default path
# for its lists, archives and dpkg state and contacts no internet mirror. It
# keeps the Host's own package lists, which an update would otherwise clean up
# as lists of sources it no longer names.
_APT_CONFIGURATION = Path("/etc/apt/apt.conf.d/99perdura-corpus")

# Each program's script prints what it produced, so success is the program's
# own observable result and not only its exit status.
_COPY_SOURCE = """set -eu
work="$(basename "$0" .sh)-corpus"
mkdir -p "$work/source/sub"
cd "$work"
printf 'data\\n' > source/sub/file
chmod 0640 source/sub/file
ln -s sub/file source/link
touch -h -d '2001-02-03 04:05:06 UTC' source/sub/file
"""
_COPY_CHECK = """test "$(stat -c '%a %Y' "$copied/sub/file")" = "$(stat -c '%a %Y' source/sub/file)"
test "$(readlink "$copied/link")" = sub/file
echo preserved
"""
# Network is off and the corpus names no internet endpoint: pip's self-version
# check and npm's audit, funding and update requests are switched off through
# their own environment settings, as an offline CI does, and every path stays
# the program's default.
_ORDINARY_SCRIPTS: dict[str, str] = {
    "git": """set -eu
mkdir git-corpus
cd git-corpus
git config --global user.name Corpus
git config --global user.email corpus@example.invalid
git init -q origin
printf 'corpus\\n' > origin/file
git -C origin add file
git -C origin commit -q -m committed
git clone -q origin clone
git -C clone log -1 --format=%s
""",
    "sqlite3": """set -eu
sqlite3 sqlite-corpus.db "CREATE TABLE t(v TEXT); INSERT INTO t VALUES('stored');"
sqlite3 sqlite-corpus.db "SELECT v FROM t;"
""",
    "cp-a": _COPY_SOURCE + "cp -a source copy\ncopied=copy\n" + _COPY_CHECK,
    "tar-x": _COPY_SOURCE
    + "tar -cf tree.tar -C source .\nmkdir extracted\ntar -xf tree.tar -C extracted\n"
    + "copied=extracted\n"
    + _COPY_CHECK,
    "rsync-a": _COPY_SOURCE + "rsync -a source/ synced/\ncopied=synced\n" + _COPY_CHECK,
    "make-cc": """set -eu
mkdir c-corpus
cd c-corpus
printf '#include <stdio.h>\\nint main(void) { puts("built"); return 0; }\\n' > hello.c
printf 'hello: hello.c\\n\\tcc -o hello hello.c\\n' > Makefile
make -s
./hello
""",
    "pip": """set -eu
export PIP_DISABLE_PIP_VERSION_CHECK=1
python3 -m venv pip-corpus
pip-corpus/bin/pip install "$1/perdura_corpus_wheel-1.0-py3-none-any.whl"
pip-corpus/bin/python -c 'import perdura_corpus_wheel; print(perdura_corpus_wheel.VALUE)'
""",
    "npm": """set -eu
export npm_config_audit=false npm_config_fund=false npm_config_update_notifier=false
mkdir npm-corpus
cd npm-corpus
npm init -y >/dev/null
npm install "$1/perdura-corpus-npm-1.0.0.tgz"
node -e 'console.log(require("perdura-corpus-npm"))'
""",
    "apt-installed-program": f"set -eu\n{_APT_PACKAGE}\necho\n",
    "dpkg-installed-program": f"set -eu\n{_DPKG_PACKAGE}\necho\n",
}
# One approved external command runs every installer as the Host identity,
# each at its own default paths. Each step's combined output travels
# base64-encoded on one marked line.
_INSTALLERS_SCRIPT = f"""set -u
export DEBIAN_FRONTEND=noninteractive
step() {{
  name=$1
  shift
  output=$("$@" 2>&1)
  code=$?
  printf '@@corpus %s %s %s\\n' "$name" "$code" "$(printf '%s' "$output" | tail -c 8000 | base64 -w0)"
}}
step apt-get-update apt-get update
step apt-get-install apt-get install -y {_APT_PACKAGE}
step dpkg-install dpkg -i "$1/{_DPKG_PACKAGE}.deb"
"""

_EXPECTED_LAST_LINE: dict[str, str | None] = {
    "git": "committed",
    "sqlite3": "stored",
    "cp-a": "preserved",
    "tar-x": "preserved",
    "rsync-a": "preserved",
    "make-cc": "built",
    "pip": "wheel",
    "npm": "npm",
    "apt-get-update": None,
    "apt-get-install": None,
    "dpkg-install": None,
    "apt-installed-program": "installed",
    "dpkg-installed-program": "installed",
}
_REQUIRED_EXECUTABLES = (
    "git",
    "sqlite3",
    "cp",
    "tar",
    "rsync",
    "make",
    "cc",
    "python3",
    "npm",
    "node",
    "apt-get",
    "dpkg",
)

# A refused invocation raises, carrying what the command printed and its exit
# status; an outcome keeps both, and whether the Shell called it refused.
_CORPUS_OUTCOME = """async def corpus_outcome(job):
    try:
        result = await job
    except Exception as error:
        return {
            "exit_code": getattr(error, "exit_code", None),
            "stdout": getattr(error, "stdout", None) or "",
            "stderr": (getattr(error, "stderr", None) or "") + "\\n" + repr(error),
            "refused": type(error).__name__,
        }
    return {"exit_code": result["exit_code"], "stdout": result["stdout"], "stderr": result["stderr"], "refused": None}
"""
# Turns share these names: each Step opens its own session, runs its part of
# the corpus and records every outcome, refused or not, before the next. A
# Step awaits each program until its own timeout settles it.
_CORPUS_RUN = (
    _CORPUS_OUTCOME
    + """import json
inputs = str(json.loads(me.instructions.splitlines()[-1])["corpus-inputs"])
session = await shell.new_session()
async def corpus_run(name, timeout=120):
    job = session.spawn(["bash", f"{inputs}/{name}.sh", inputs], timeout=timeout)
    try:
        await job
    except Exception:
        pass
    outcome = await corpus_outcome(job)
    corpus_results[name] = {
        "exit_code": outcome["exit_code"],
        "refused": outcome["refused"],
        "output": (outcome["stdout"] + outcome["stderr"])[-8000:],
    }
"""
)


def _corpus_turns() -> tuple[ExecutePythonTurn, ...]:
    def ordinary(
        summary: str, names: tuple[str, ...], *, first: bool = False
    ) -> ExecutePythonTurn:
        calls = "".join(f"await corpus_run({name!r})\n" for name in names)
        prelude = "corpus_results = {}\n" if first else ""
        return execute_python_turn(
            summary, prelude + _CORPUS_RUN + calls + "await session.close()\n"
        )

    installers = execute_python_turn(
        "Install the corpus packages through one approved external call.",
        _CORPUS_OUTCOME
        + """import base64
import json
inputs = str(json.loads(me.instructions.splitlines()[-1])["corpus-inputs"])
external = shell.external(
    command=["bash", f"{inputs}/installers.sh", inputs],
    justification="Install the corpus system packages with apt and dpkg at their default paths.",
    timeout=300,
)
installed = await corpus_outcome(external)
corpus_results["external"] = {
    "exit_code": installed["exit_code"],
    "refused": installed["refused"],
    "output": installed["stderr"][-8000:],
}
for line in installed["stdout"].splitlines():
    if line.startswith("@@corpus "):
        _, name, code, payload = (line.split(" ", 3) + [""])[:4]
        corpus_results[name] = {
            "exit_code": int(code),
            "output": base64.b64decode(payload).decode("utf-8", "replace"),
        }
""",
    )
    return (
        ordinary(
            "Run the everyday programs that need no installer.",
            ("git", "sqlite3", "cp-a", "tar-x", "rsync-a", "make-cc"),
            first=True,
        ),
        ordinary("Install a local wheel with pip.", ("pip",)),
        ordinary("Install a local tarball with npm.", ("npm",)),
        installers,
        ordinary(
            "Run what the installers installed.",
            ("apt-installed-program", "dpkg-installed-program"),
        ),
        execute_python_turn(
            "Report every program's outcome.",
            "corpus_report = {'programs': corpus_results}\n"
            + written_report_return("corpus_report"),
        ),
    )


class RefusalKind(StrEnum):
    """What a failing program's own output says refused it."""

    SYSCALL = "syscall_refusal"
    CAPABILITY = "capability"
    PATH = "path"
    PROGRAM = "program"
    NOT_RUN = "not_run"


# The filter's default action is EPERM and a kill rule ends the process with
# SIGSYS; a capability the credential lacks is a DAC EACCES; a read-only or
# masked mount is EROFS. The errno is what the kernel returned, read through
# the C library's own name for it.
_ERRNO_KINDS = (
    (errno.EROFS, RefusalKind.PATH),
    (errno.EACCES, RefusalKind.CAPABILITY),
    (errno.EPERM, RefusalKind.SYSCALL),
)


def _classify(exit_code: object, output: str) -> tuple[RefusalKind, list[str]]:
    if exit_code in {128 + signal.SIGSYS, -signal.SIGSYS}:
        return RefusalKind.SYSCALL, [f"exit_code={exit_code}"]
    for number, kind in _ERRNO_KINDS:
        marker = os.strerror(number)
        evidence = [line for line in output.splitlines() if marker in line]
        if evidence:
            return kind, evidence[-5:]
    return RefusalKind.PROGRAM, output.splitlines()[-5:]


def _failures(programs: JsonObject) -> dict[str, JsonObject]:
    failures: dict[str, JsonObject] = {}
    for name, expected in _EXPECTED_LAST_LINE.items():
        result = programs.get(name)
        if not isinstance(result, dict):
            failures[name] = {"kind": RefusalKind.NOT_RUN.value}
            continue
        exit_code = result.get("exit_code")
        output = str(result.get("output", ""))
        produced = {line.strip() for line in output.splitlines()}
        refused = result.get("refused")
        if (
            refused is None
            and exit_code == 0
            and (expected is None or expected in produced)
        ):
            continue
        kind, evidence = _classify(exit_code, output)
        failures[name] = {
            "kind": kind.value,
            "exit_code": exit_code if isinstance(exit_code, int) else None,
            "refused": refused if isinstance(refused, str) else None,
            "evidence": list(evidence),
        }
    return failures


def _build_wheel(directory: Path) -> None:
    module = b'VALUE = "wheel"\n'
    info = "perdura_corpus_wheel-1.0.dist-info"
    files = {
        "perdura_corpus_wheel/__init__.py": module,
        f"{info}/METADATA": b"Metadata-Version: 2.1\nName: perdura-corpus-wheel\nVersion: 1.0\n",
        f"{info}/WHEEL": (
            b"Wheel-Version: 1.0\nGenerator: perdura-tests\n"
            b"Root-Is-Purelib: true\nTag: py3-none-any\n"
        ),
    }
    record = []
    for name, body in files.items():
        digest = base64.urlsafe_b64encode(hashlib.sha256(body).digest()).rstrip(b"=")
        record.append(f"{name},sha256={digest.decode('ascii')},{len(body)}")
    record.append(f"{info}/RECORD,,")
    files[f"{info}/RECORD"] = ("\n".join(record) + "\n").encode("utf-8")
    with zipfile.ZipFile(directory / _WHEEL_NAME, "w") as wheel:
        for name, body in files.items():
            wheel.writestr(name, body)


def _build_npm_tarball(directory: Path) -> None:
    package = directory / "npm-package" / "package"
    package.mkdir(parents=True)
    (package / "package.json").write_text(
        json.dumps(
            {"name": "perdura-corpus-npm", "version": "1.0.0", "main": "index.js"}
        ),
        encoding="utf-8",
    )
    (package / "index.js").write_text('module.exports = "npm";\n', encoding="utf-8")
    with tarfile.open(directory / _NPM_TARBALL, "w:gz") as archive:
        archive.add(package, arcname="package")


def _write_corpus_inputs(directory: Path) -> None:
    directory.mkdir(mode=0o755)
    _build_wheel(directory)
    _build_npm_tarball(directory)
    build_controlled_deb(directory, _DPKG_PACKAGE)
    for name, script in _ORDINARY_SCRIPTS.items():
        (directory / f"{name}.sh").write_text(script, encoding="utf-8")
    (directory / "installers.sh").write_text(_INSTALLERS_SCRIPT, encoding="utf-8")
    for path in (directory, *directory.rglob("*")):
        path.chmod(0o755 if path.is_dir() else 0o644)


@dataclass
class _Cards:
    commands: list[ExecutionEnvironmentBoundary] = field(default_factory=list)
    runs_as: list[CommandRunsAs] = field(default_factory=list)
    denied_endpoints: list[tuple[str, int]] = field(default_factory=list)
    other: list[str] = field(default_factory=list)


def _instructions_with_inputs(instructions: str, inputs: Path) -> str:
    """Instructions whose last line names the corpus the program reads."""

    return f"{instructions}\n{json.dumps({'corpus-inputs': str(inputs)})}"


def _runtime_id(started: ContextCreated) -> RuntimeContextId:
    return RuntimeContextId(str(started.context_id))


async def _settled(state: HostServerState, started: ContextCreated) -> bool:
    snapshot = await view_context(state.services.runtime, _runtime_id(started))
    return run_outcome(snapshot).status is not RunOutcomeStatus.PENDING


async def _answer(
    client: Client,
    started: ContextCreated,
    card: ChannelMessageView,
    decision: ApprovalDecision,
) -> None:
    response = await client.interactions.respond(
        ContextId(started.context_id),
        InteractionReply(
            channel_id=card.channel,
            reply_to_message_id=card.message_id,
            response=ApprovalResponse(
                intent=InteractionIntent.APPROVAL, decision=decision
            ),
        ),
        idempotency_key=IdempotencyKey(f"corpus:{card.message_id}"),
    )
    assert isinstance(response, Success), response


async def _answer_cards_until_settled(
    client: Client,
    state: HostServerState,
    started: ContextCreated,
    *,
    denied_commands: frozenset[ExecutionEnvironmentBoundary] = frozenset(),
) -> _Cards:
    """Approve each command card, except those denied, and deny every other leaving."""

    cards = _Cards()
    answered: set[str] = set()
    subscription = state.services.runtime.subscribe(_runtime_id(started))
    try:
        while True:
            with anyio.fail_after(RUNTIME_OBSERVATION_BUDGET_SECONDS):
                messages = await client.channels.list_messages(
                    ContextId(started.context_id),
                    ChannelId(started.channel_id),
                    kind=ChannelMessageDataKind.INTERACTION_REQUEST.value,
                )
                assert isinstance(messages, Success), messages
                for message in messages.unwrap().messages:
                    data = message.data
                    if (
                        not isinstance(data, AddressableChannelInteractionRequestData)
                        or not isinstance(data.request, ApprovalRequest)
                        or data.lifecycle.state
                        is not InteractionRequestLifecycleState.AWAITING_RESPONSE
                        or str(message.message_id) in answered
                    ):
                        continue
                    answered.add(str(message.message_id))
                    objects = [
                        requirement.object
                        for permission in data.request.permissions
                        for requirement in permission.requirements
                    ]
                    commands = [
                        item.boundary
                        for item in objects
                        if isinstance(item, ExecutionEnvironmentPermissionObject)
                    ]
                    if commands:
                        cards.commands.extend(commands)
                        cards.runs_as.extend(
                            permission.action.runs_as
                            for permission in data.request.permissions
                            if isinstance(permission.action, CommandAction)
                        )
                        await _answer(
                            client,
                            started,
                            message,
                            ApprovalDecision.DENY
                            if denied_commands.intersection(commands)
                            else ApprovalDecision.APPROVE,
                        )
                    elif objects and all(
                        isinstance(item, NetworkEndpointPermissionObject)
                        for item in objects
                    ):
                        cards.denied_endpoints.extend(
                            (item.host, item.port)
                            for item in objects
                            if isinstance(item, NetworkEndpointPermissionObject)
                        )
                        await _answer(client, started, message, ApprovalDecision.DENY)
                    else:
                        cards.other.append(repr(objects))
                        await _answer(client, started, message, ApprovalDecision.DENY)
                if await _settled(state, started):
                    return cards
                await subscription.receive()
    except TimeoutError as error:
        snapshot = await view_context(state.services.runtime, _runtime_id(started))
        raise AssertionError(
            f"the corpus Task did not settle; {describe_context_progress(snapshot)}"
        ) from error
    finally:
        await subscription.aclose()


@pytest.mark.platform_package_manager
@pytest.mark.environment_install
@pytest.mark.anyio
async def test_everyday_programs_run_with_default_paths_in_the_linux_sandbox(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    missing = [name for name in _REQUIRED_EXECUTABLES if shutil.which(name) is None]
    assert not missing, f"the corpus Host lacks everyday programs: {missing}"
    assert os.geteuid() == 0, "the corpus installs system packages on a root Host"
    assert not _APT_CONFIGURATION.exists()
    for package in (_APT_PACKAGE, _DPKG_PACKAGE):
        assert not (Path("/usr/bin") / package).exists()
    require_ordinary_credential_traversal(tmp_path)
    inputs = tmp_path / "corpus-inputs"
    _write_corpus_inputs(inputs)
    repository_root = tmp_path / "corpus-apt-repository"
    repository_root.mkdir()
    build_controlled_apt_repository(repository_root, _APT_PACKAGE)
    repository = ControlledPackageServer(repository_root)
    await repository.start()
    store_root = tmp_path / "corpus-instance"
    try:
        sources = inputs / "sources.list"
        sources.write_text(
            f"deb [trusted=yes] http://{repository.host}:{repository.port}/ ./\n",
            encoding="utf-8",
        )
        sources.chmod(0o644)
        source_parts = inputs / "sources.list.d"
        source_parts.mkdir(mode=0o755)
        _APT_CONFIGURATION.write_text(
            f'Dir::Etc::SourceList "{sources}";\n'
            f'Dir::Etc::SourceParts "{source_parts}";\n'
            'APT::Get::List-Cleanup "false";\n',
            encoding="utf-8",
        )
        async with scripted_inference(store_root, monkeypatch, _corpus_turns()):
            app = create_test_http_app(store_root)
            async with app.router.lifespan_context(app):
                state = host_server_state(app)
                transport = httpx.ASGITransport(app=app)
                async with httpx.AsyncClient(
                    base_url="http://perdura.test",
                    transport=transport,
                    headers={"Authorization": f"Bearer {http_app_token(app)}"},
                ) as dashboard:
                    # Network is off: the controlled repository is the one
                    # endpoint granted, and every other request asks.
                    configured = await dashboard.patch(
                        "/ui-api/v1/settings/instance",
                        headers={"Idempotency-Key": "corpus-network"},
                        json={
                            "execution": {
                                "network": False,
                                "approval": "on-request",
                                "always_allow": [
                                    {
                                        "kind": "network",
                                        "target": f"{repository.host}:{repository.port}",
                                    }
                                ],
                            }
                        },
                    )
                    assert configured.status_code == 200, configured.text
                    # The corpus proves the sandbox, so a Host that fell back to
                    # an unsandboxed process is a failure, not a pass.
                    section = await dashboard.get(
                        "/ui-api/v1/backend/section",
                        params={"surface_kind": "web-browser"},
                    )
                    assert section.status_code == 200, section.text
                    sandbox = section.json()["diagnostics"]["sandbox"]
                    assert sandbox["state"] == "available", sandbox
                async with Client.connect(
                    "http://perdura.test",
                    transport=transport,
                    token=http_app_token(app),
                ) as client:
                    created = await client.contexts.create(
                        ContextCreateRequest(
                            instructions=_instructions_with_inputs(
                                "run the everyday-program corpus", inputs
                            ),
                            spec=ContextCreateSpec(
                                model_id="fake-model", mcp_servers=[]
                            ),
                        ),
                        idempotency_key=IdempotencyKey("run:everyday-corpus"),
                    )
                    assert isinstance(created, Success), created
                    started = created.unwrap()
                    cards = await _answer_cards_until_settled(client, state, started)
                    report = await read_written_json_object(
                        store_root,
                        _runtime_id(started),
                        context="everyday-program corpus report",
                    )
    finally:
        _APT_CONFIGURATION.unlink(missing_ok=True)
        await repository.stop()
        # The external installers changed this Host's own system.
        await anyio.run_process(
            ["dpkg", "--purge", _APT_PACKAGE, _DPKG_PACKAGE],
            check=True,
            env=subprocess_environment(),
        )

    programs = report["programs"]
    assert isinstance(programs, dict), report
    assert _failures(programs) == {}, json.dumps(
        {"programs": programs, "denied_endpoints": cards.denied_endpoints}, indent=1
    )
    assert cards.commands == [ExecutionEnvironmentBoundary.HOST]
    # On a root Host the external command runs as root, and its card says so.
    assert cards.runs_as == [CommandRunsAs.ROOT]
    assert cards.other == []
    assert cards.denied_endpoints == []
    assert any(path.endswith(f"{_APT_PACKAGE}.deb") for path in repository.requests)


# Each refusal is read back by its structure: the exception type the Agent
# caught and the kind, route and path its failure carries.
_REFUSAL_PROGRAM = """import json
inputs = str(json.loads(me.instructions.splitlines()[-1])["corpus-inputs"])
async def refusal_of(job):
    try:
        result = await job
    except Exception as error:
        kind = getattr(error, "refusal_kind", None)
        route = getattr(error, "route", None)
        return {
            "refused": type(error).__name__,
            "refusal_kind": None if kind is None else str(kind),
            "route": None if route is None else str(route),
            "denied_path": getattr(error, "denied_path", None),
        }
    return {"refused": None, "exit_code": result["exit_code"], "stderr": result["stderr"][-4000:]}
session = await shell.new_session()
ordinary = await refusal_of(await session.spawn(["touch", "/usr/share/perdura-corpus-probe"]))
await session.close()
elevated = shell.sudo(
    command=["dpkg", "-i", f"{inputs}/perdura-corpus-dpkg.deb"],
    justification="Install a local package from inside the Task's view.",
    timeout=120,
)
installed = await refusal_of(elevated)
try:
    external = shell.external(
        command=["dpkg", "-i", f"{inputs}/perdura-corpus-dpkg.deb"],
        justification="Install a local package as the Host identity.",
        timeout=120,
    )
    unapproved = await refusal_of(external)
except Exception as error:
    unapproved = {"refused": type(error).__name__}
refusal_report = {"ordinary": ordinary, "sudo": installed, "unapproved_external": unapproved}
"""


@pytest.mark.platform_package_manager
@pytest.mark.environment_install
@pytest.mark.anyio
async def test_an_install_runs_only_through_an_approved_shell_external(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    assert os.geteuid() == 0, "shell.sudo runs elevated only on a root Host"
    assert not (Path("/usr/bin") / _DPKG_PACKAGE).exists()
    require_ordinary_credential_traversal(tmp_path)
    inputs = tmp_path / "corpus-inputs"
    _write_corpus_inputs(inputs)
    store_root = tmp_path / "refusal-instance"
    async with scripted_inference(
        store_root,
        monkeypatch,
        (
            execute_python_turn(
                "Install a package in the Task view, then through a denied external call.",
                _REFUSAL_PROGRAM,
            ),
            execute_python_turn(
                "Report both refusals.", written_report_return("refusal_report")
            ),
        ),
    ):
        app = create_test_http_app(store_root)
        async with app.router.lifespan_context(app):
            state = host_server_state(app)
            transport = httpx.ASGITransport(app=app)
            async with Client.connect(
                "http://perdura.test",
                transport=transport,
                token=http_app_token(app),
            ) as client:
                created = await client.contexts.create(
                    ContextCreateRequest(
                        instructions=_instructions_with_inputs(
                            "install a system package from the Task view", inputs
                        ),
                        spec=ContextCreateSpec(model_id="fake-model", mcp_servers=[]),
                    ),
                    idempotency_key=IdempotencyKey("run:read-only-system-refusal"),
                )
                assert isinstance(created, Success), created
                started = created.unwrap()
                cards = await _answer_cards_until_settled(
                    client,
                    state,
                    started,
                    denied_commands=frozenset({ExecutionEnvironmentBoundary.HOST}),
                )
                report = await read_written_json_object(
                    store_root,
                    _runtime_id(started),
                    context="read-only system refusal report",
                )

    # The sudo card is approved and refused by the view; the external card is
    # denied, so the install never runs.
    assert cards.commands == [
        ExecutionEnvironmentBoundary.ELEVATED,
        ExecutionEnvironmentBoundary.HOST,
    ]
    assert cards.runs_as == [CommandRunsAs.ROOT, CommandRunsAs.ROOT]
    unapproved = report["unapproved_external"]
    assert isinstance(unapproved, dict), report
    assert unapproved.get("refused") is not None, report
    expected = {
        "refused": "ShellBoundaryDenied",
        "refusal_kind": ShellRefusalKind.READ_ONLY_SYSTEM_PATH.value,
        "route": ShellRefusalRoute.SHELL_EXTERNAL.value,
    }
    for lane, system_root in (("ordinary", "/usr/share"), ("sudo", "/var/lib/dpkg")):
        refusal = report[lane]
        assert isinstance(refusal, dict), report
        assert {key: refusal.get(key) for key in expected} == expected, report
        denied_path = refusal.get("denied_path")
        assert isinstance(denied_path, str), report
        assert Path(denied_path).is_relative_to(system_root), report
    assert not (Path("/usr/bin") / _DPKG_PACKAGE).exists()
