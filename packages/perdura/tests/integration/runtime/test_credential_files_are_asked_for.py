"""Five credential files of the home are opened only with the person's approval.

A real Host with a temporary home that holds invented credentials. The Agent's
code and its shell meet the same boundary; every program below is the Agent's.
"""

from __future__ import annotations

import json
import os
import platform
import shutil
import subprocess
import tempfile
from collections.abc import AsyncIterator, Iterator
from contextlib import asynccontextmanager
from pathlib import Path

import pytest
from helpers.http_sdk_lane_app import open_lane_host
from helpers.person_at_the_host import AgentScript, Person
from helpers.queued_inference import configure_local_provider
from helpers.subprocess_environment import subprocess_environment

from tools.perdura_development.scripts.validation.local_launch_contract import (
    LaunchEffect,
    local_launch_effect,
)

_MACOS = platform.system() == "Darwin"
pytestmark = [
    pytest.mark.anyio,
    pytest.mark.skipif(
        shutil.which("sandbox-exec" if _MACOS else "bwrap") is None,
        reason="a Task boundary needs Seatbelt on macOS or bubblewrap on Linux",
    ),
]

_FILES = (
    ".netrc",
    ".git-credentials",
    ".docker/config.json",
    ".codex/auth.json",
    ".claude/.credentials.json",
)
_SETTINGS = "/ui-api/v1/settings/instance"

# What the Agent's programs share: one attempt, and how it ended.
_TRY = """import os
from pathlib import Path

home = Path(os.environ["HOME"])

def attempt(act):
    try:
        return act()
    except OSError as error:
        return f"{type(error).__name__} {error.errno}"
"""


@pytest.fixture
def home(monkeypatch: pytest.MonkeyPatch) -> Iterator[Path]:
    # Not under /tmp, which a Task may write.
    parent = (
        subprocess.run(
            ["/usr/bin/getconf", "DARWIN_USER_TEMP_DIR"],
            env=subprocess_environment(),
            capture_output=True,
            text=True,
            check=True,
        ).stdout.strip()
        if _MACOS
        else "/var/tmp"
    )
    directory = Path(tempfile.mkdtemp(prefix="perdura-home-", dir=parent)).resolve()
    for name in _FILES:
        (directory / name).parent.mkdir(exist_ok=True)
        (directory / name).write_text(_invented(name), encoding="utf-8")
    monkeypatch.setenv("HOME", str(directory))
    yield directory
    shutil.rmtree(directory, ignore_errors=True)


def _invented(name: str) -> str:
    return f"invented content of {name}"


@asynccontextmanager
async def _agent(
    root: Path, monkeypatch: pytest.MonkeyPatch, **programs: str
) -> AsyncIterator[tuple[Person, str]]:
    with AgentScript() as script:
        await configure_local_provider(root, script.port, monkeypatch)
        for said, program in programs.items():
            script.when(said, _TRY + program)
        async with open_lane_host(root) as host:
            person = Person(host)
            person.may_fail = "none"
            yield person, await person.workspace("Files")


def _said(answer: str) -> dict[str, object]:
    read = json.loads(answer.removeprefix("Report "))
    assert isinstance(read, dict)
    return read


def _report(values: str) -> str:
    return f'import json\nawait me.dashboard.send("Report " + json.dumps({values}))\n'


async def _asked_for(person: Person, agent: str, path: Path) -> dict[str, object]:
    """The one card that waits, which names this file."""

    [card] = await person.asked(agent)
    assert str(path) in json.dumps(card), card
    return card


@pytest.mark.parametrize("name", _FILES)
async def test_a_read_and_a_write_ask_and_run_once(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, home: Path, name: str
) -> None:
    program = f"""file = home / {name!r}
first = attempt(file.read_text)
second = attempt(file.read_text)
wrote = attempt(lambda: file.write_text("written with approval"))
again = attempt(lambda: file.write_text("written without"))
{_report('{"first": first, "second": second, "wrote": wrote, "again": again}')}"""
    async with _agent(tmp_path, monkeypatch, work=program) as (person, agent):
        await person.write(agent, "work")
        for decision in ("approve", "deny", "approve", "deny"):
            card = await _asked_for(person, agent, home / name)
            await person.approve(agent, card, decision)
        report = _said(await person.told(agent, "Report "))
    assert report == {
        "first": _invented(name),
        "second": "PermissionError 13",
        "wrote": len("written with approval"),
        "again": "PermissionError 13",
    }
    assert (home / name).read_text(encoding="utf-8") == "written with approval"


async def test_a_write_in_a_protected_folder_asks_for_that_file_alone(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, home: Path
) -> None:
    folder = home / ".ssh"
    folder.mkdir()
    before = {"config": "invented config", "known_hosts": "invented hosts"}
    for name, content in before.items():
        (folder / name).write_text(content, encoding="utf-8")

    def on_the_host() -> dict[str, str]:
        return {
            entry.name: entry.read_text(encoding="utf-8") for entry in folder.iterdir()
        }

    # A new file: one that is there must be read before it is overwritten.
    write = 'attempt(lambda: (home / ".ssh/added").write_text("from the Agent"))'
    async with _agent(
        tmp_path,
        monkeypatch,
        first=_report(f"[{write}, {write}]").replace("Report", "First"),
        later=_report(f"[{write}]").replace("Report", "Later"),
    ) as (person, agent):
        await person.write(agent, "first")
        card = await _asked_for(person, agent, folder / "added")
        assert on_the_host() == before
        await person.approve(agent, card, "deny")
        # The refusal answers the second attempt of the same work: one card.
        first = await person.told(agent, "First ")
        assert json.loads(first.removeprefix("First ")) == ["PermissionError 13"] * 2
        assert on_the_host() == before
        await person.rests(agent)
        await person.write(agent, "later")
        card = await _asked_for(person, agent, folder / "added")
        assert on_the_host() == before
        await person.approve(agent, card, "approve")
        later = await person.told(agent, "Later ")
        assert json.loads(later.removeprefix("Later ")) == [len("from the Agent")]
    assert on_the_host() == {**before, "added": "from the Agent"}


async def test_a_folder_linked_while_the_host_runs_is_protected_where_it_leads(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, home: Path
) -> None:
    programs = {
        said: _report(f'[attempt((home / "{vault}/credentials").read_text)]').replace(
            "Report", said.title()
        )
        for said, vault in (("before", "first"), ("linked", "first"), ("moved", "next"))
    }
    for vault in ("first", "next"):
        (home / vault).mkdir()
        (home / vault / "credentials").write_text(_invented(vault), encoding="utf-8")
    async with _agent(tmp_path, monkeypatch, **programs) as (person, agent):
        await person.write(agent, "before")
        before = await person.told(agent, "Before ")
        assert json.loads(before.removeprefix("Before ")) == [_invented("first")]
        for said, vault in (("linked", "first"), ("moved", "next")):
            await person.rests(agent)
            (home / ".aws").unlink(missing_ok=True)
            (home / ".aws").symlink_to(home / vault)
            await person.write(agent, said)
            card = await _asked_for(person, agent, home / vault / "credentials")
            await person.approve(agent, card, "deny")
            told = await person.told(agent, f"{said.title()} ")
            assert json.loads(told.removeprefix(f"{said.title()} ")) == [
                "PermissionError 13"
            ]


async def test_always_allow_is_for_one_file_until_it_is_revoked(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, home: Path
) -> None:
    async with _agent(
        tmp_path,
        monkeypatch,
        first=f"""one = attempt((home / ".netrc").read_text)
two = attempt((home / ".netrc").read_text)
other = attempt((home / ".git-credentials").read_text)
{_report("[one, two, other]").replace("Report", "First")}""",
        later=f"""{_report('[attempt((home / ".netrc").read_text)]').replace("Report", "Later")}""",
    ) as (person, agent):
        await person.write(agent, "first")
        card = await _asked_for(person, agent, home / ".netrc")
        await person.approve(agent, card, "always")
        # The second read of the allowed file asked nobody; the other file asks.
        card = await _asked_for(person, agent, home / ".git-credentials")
        await person.approve(agent, card, "deny")
        first = await person.told(agent, "First ")
        assert json.loads(first.removeprefix("First ")) == [
            _invented(".netrc"),
            _invented(".netrc"),
            "PermissionError 13",
        ]
        settings = await person.view(_SETTINGS)
        fields = settings["fields"]
        assert isinstance(fields, list)
        [entries] = [
            field["effective_value"]
            for field in fields
            if field["key"] == "execution.always_allow"
        ]
        assert [(entry["kind"], entry["target"]) for entry in entries] == [
            ("read-protected", str(home / ".netrc"))
        ]
        await person.change("PATCH", _SETTINGS, {"revoke_always_allow": entries})
        await person.write(agent, "later")
        card = await _asked_for(person, agent, home / ".netrc")
        await person.approve(agent, card, "deny")
        later = await person.told(agent, "Later ")
        assert json.loads(later.removeprefix("Later ")) == ["PermissionError 13"]


async def test_never_refuses_each_file_without_waiting(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, home: Path
) -> None:
    program = f"""report = {{}}
for name in {_FILES!r}:
    file = home / name
    report[name] = [attempt(file.read_text), attempt(lambda: file.write_text("x"))]
{_report("report")}"""
    async with _agent(tmp_path, monkeypatch, work=program) as (person, agent):
        await person.change("PATCH", _SETTINGS, {"execution": {"approval": "never"}})
        await person.write(agent, "work")
        report = _said(await person.told(agent, "Report "))
    assert report == {name: ["PermissionError 13"] * 2 for name in _FILES}
    for name in _FILES:
        assert (home / name).read_text(encoding="utf-8") == _invented(name)


async def test_looking_for_a_file_and_its_neighbours_asks_nobody(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, home: Path
) -> None:
    (home / ".netrc").unlink()
    (home / ".docker" / "daemon.json").write_text("ordinary", encoding="utf-8")
    program = f"""report = {{
    "there": (home / ".codex/auth.json").exists(),
    "size": (home / ".codex/auth.json").stat().st_size,
    "absent": (home / ".netrc").exists(),
    "read absent": attempt((home / ".netrc").read_text),
    "listed": sorted(os.listdir(home / ".docker")),
    "neighbour": attempt((home / ".docker/daemon.json").read_text),
}}
{_report("report")}"""
    async with _agent(tmp_path, monkeypatch, work=program) as (person, agent):
        await person.write(agent, "work")
        report = _said(await person.told(agent, "Report "))
    assert report == {
        "there": True,
        "size": len(_invented(".codex/auth.json")),
        "absent": False,
        "read absent": "FileNotFoundError 2",
        "listed": ["config.json", "daemon.json"],
        "neighbour": "ordinary",
    }


async def test_a_tool_goes_on_without_a_file_and_leaves_nothing_unreadable(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, home: Path
) -> None:
    (home / ".netrc").unlink()
    shutil.rmtree(home / ".docker")
    program = f"""report = {{}}
for name in (".netrc", ".docker/config.json", ".codex/auth.json"):
    try:
        ran = await shell.spawn(["/bin/cat", str(home / name)])
        report[name] = ran["stderr"].strip().rpartition(": ")[2]
    except OperationFailed as error:
        report[name] = error.error.code
{_report("report")}"""
    async with _agent(tmp_path, monkeypatch, work=program) as (person, agent):
        await person.write(agent, "work")
        report = _said(await person.told(agent, "Report "))
        # While the Host runs, as a backup would meet it.
        unreadable = [
            path
            for path in tmp_path.rglob("*")
            if path.is_file() and not os.access(path, os.R_OK)
        ]
    assert report == {
        ".netrc": "No such file or directory",
        ".docker/config.json": "No such file or directory",
        ".codex/auth.json": "shell_boundary_denied",
    }
    assert unreadable == []


async def test_a_link_another_spelling_and_a_replaced_file_ask_too(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, home: Path
) -> None:
    """The person's own links: a linked file, a linked folder, a link to a file."""

    dotfiles = home / "dotfiles"
    dotfiles.mkdir()
    (home / ".netrc").rename(dotfiles / "netrc")
    (home / ".netrc").symlink_to(dotfiles / "netrc")
    (home / ".docker").rename(dotfiles / "docker")
    (home / ".docker").symlink_to(dotfiles / "docker")
    (home / "shortcut").symlink_to(home / ".git-credentials")
    paths = [
        ".netrc",
        "dotfiles/netrc",
        ".docker/config.json",
        "dotfiles/docker/config.json",
        "shortcut",
        "dotfiles/../.git-credentials",
        *((".NETRC", ".Codex/AUTH.json") if _MACOS else ()),
    ]
    program = f"""report = {{}}
for name in {paths!r}:
    report[name] = attempt(lambda: open(os.path.join(home, name)).read())
    report["shell " + name] = await shell_reads(home / name)
await me.dashboard.send("Waiting " + str(me.workspace))
while not (me.workspace / "replaced").exists():
    await asyncio.sleep(0.05)
report["replaced"] = await shell_reads(home / ".codex/auth.json")
report["created"] = await shell_reads(home / ".claude/.credentials.json")
{_report("report")}"""
    helper = """import asyncio

async def shell_reads(path):
    try:
        return (await shell.spawn(["/bin/cat", str(path)]))["stdout"]
    except OperationFailed as error:
        return error.error.code

"""
    created = home / ".claude" / ".credentials.json"
    created.unlink()
    async with _agent(tmp_path, monkeypatch, work=helper + program) as (person, agent):
        await person.write(agent, "work")
        # Two names of one file may share an answer, so every card is denied
        # until the program goes on.
        waiting = await person.allows(agent, "Waiting ", "deny")
        workspace = Path(waiting.removeprefix("Waiting "))
        # As docker and git save: a new file, renamed over the old one.
        for file in (home / ".codex" / "auth.json", created):
            (file.parent / "new").write_text("invented later", encoding="utf-8")
            (file.parent / "new").rename(file)
        (workspace / "replaced").touch()
        report = _said(await person.told(agent, "Report "))
    assert {report[name] for name in paths} == {"PermissionError 13"}, report
    assert "invented" not in json.dumps(report), report


@local_launch_effect(
    LaunchEffect.DATA_ONLY,
    reason="git reads one invented credential through its own store helper; nothing is installed.",
)
async def test_a_stopped_git_names_its_file_and_an_approved_one_reads_it(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, home: Path
) -> None:
    (home / ".git-credentials").write_text(
        "https://invented:word@example.invalid\n",  # pragma: allowlist secret
        encoding="utf-8",
    )
    git = shutil.which("git")
    assert git is not None
    program = f"""command = [
    {git!r}, "-c", "credential.helper=", "-c", "credential.helper=store",
    "credential", "fill",
]
request = "protocol=https\\nhost=example.invalid\\n\\n"
try:
    await shell.spawn(command, input=request, env={{"GIT_TERMINAL_PROMPT": "0"}})
    stopped = None
except OperationFailed as error:
    details = error.error.details
    stopped = [details["denied_path"], details["refusal_kind"], details["route"]]
ran = await shell.external(
    command, "Read the login in ~/.git-credentials.", cwd=str(home), input=request
)
{_report('{"stopped": stopped, "ran": ran["stdout"].splitlines()}')}"""
    async with _agent(tmp_path, monkeypatch, work=program) as (person, agent):
        await person.write(agent, "work")
        [card] = await person.asked(agent)
        assert "~/.git-credentials" in json.dumps(card), card
        await person.approve(agent, card)
        report = _said(await person.told(agent, "Report "))
    assert report["stopped"] == [
        os.fspath(home / ".git-credentials"),
        "protected_path",
        "shell.external",
    ]
    ran = report["ran"]
    assert isinstance(ran, list)
    assert "username=invented" in ran
