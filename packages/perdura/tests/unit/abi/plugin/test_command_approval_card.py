"""A command card shows the script it runs and what approving it allows."""

from __future__ import annotations

import pytest
from perdura.abi.execution.sandbox_policy import (
    AlwaysAllowEntry,
    CommandSelector,
    EscalationKind,
    command_runs_any_code,
    inline_program,
    stdin_digest,
)
from perdura.abi.plugin.permission import (
    COMMAND_SCRIPT_SHOWN_CHARACTERS,
    CommandAction,
    CommandOperation,
    CommandRunsAs,
    CommandScript,
    CommandScriptSource,
)
from perdura.abi.plugin.permission_presentation import (
    SCRIPT_PREVIEW_LINES,
    leaving_title,
    permission_action_lines,
)
from perdura.primitive.identities import SecretName


def _action(
    *argv: str,
    script: str | None = None,
    runs_as: CommandRunsAs = CommandRunsAs.PERSON,
    operation: CommandOperation = CommandOperation.EXTERNAL,
) -> CommandAction:
    return CommandAction(
        operation=operation,
        argv=argv,
        cwd="/srv/repo",
        runs_as=runs_as,
        justification="Run the release check.",
        runs_any_code=command_runs_any_code(argv),
        script=None
        if script is None
        else CommandScript.of(CommandScriptSource.STDIN, script),
    )


def _item(*argv: str, script: str | None = None) -> AlwaysAllowEntry:
    return AlwaysAllowEntry(
        kind=EscalationKind.SHELL_EXTERNAL,
        target=" ".join(argv),
        command=CommandSelector(
            argv=argv,
            cwd="/srv/repo",
            input_digest=None if script is None else stdin_digest(script),
        ),
    )


def test_the_card_payload_carries_the_piped_script() -> None:
    script = "set -e\nmake check\n"
    action = _action("bash", script=script)
    dumped = action.model_dump(mode="json")
    assert dumped["script"] == {
        "source": "stdin",
        "text": script,
        "line_count": 2,
        "omitted_characters": 0,
    }
    assert dumped["runs_any_code"] is True
    body = permission_action_lines(action)
    assert "Command: bash" in body
    assert "Script on standard input (2 lines):\n  set -e\n  make check" in body
    assert "This program runs any code it is given." in body
    assert "only this exact command and script in this directory" in body


def test_the_title_names_the_script_and_its_length() -> None:
    action = _action("/bin/bash", script="echo one\n")
    item = _item("/bin/bash", script="echo one\n")
    assert leaving_title((item,), action) == (
        "Run a bash script outside the sandbox (1 line)"
    )
    root = _action("bash", script="a\nb\n", runs_as=CommandRunsAs.ROOT)
    assert leaving_title((item,), root) == (
        "Run a bash script as root outside the sandbox (2 lines)"
    )
    plain = _action("git", "status")
    assert leaving_title((_item("git", "status"),), plain) == (
        "Run a command outside the sandbox"
    )


@pytest.mark.parametrize(
    ("operation", "runs_as", "title"),
    [
        (
            CommandOperation.SUDO,
            CommandRunsAs.PERSON,
            "Run a command under the current sandbox setting",
        ),
        (
            CommandOperation.SUDO,
            CommandRunsAs.ROOT,
            "Run a command as root under the current sandbox setting",
        ),
        (
            CommandOperation.EXTERNAL,
            CommandRunsAs.ROOT,
            "Run a command as root outside the sandbox",
        ),
    ],
)
def test_the_title_says_where_the_command_runs(
    operation: CommandOperation, runs_as: CommandRunsAs, title: str
) -> None:
    action = _action("git", "status", operation=operation, runs_as=runs_as)
    assert leaving_title((_item("git", "status"),), action) == title


def test_a_sudo_card_names_no_choice_it_does_not_offer() -> None:
    script = "make check\n"
    sudo = _action("bash", script=script, operation=CommandOperation.SUDO)
    body = permission_action_lines(sudo)
    assert "Allow once runs it this one time." in body
    assert "for this task" not in body
    read = _action("wc", "-l", script=script, operation=CommandOperation.SUDO)
    assert "for this task" not in permission_action_lines(read)


def test_a_long_script_shows_its_first_lines_and_counts_the_rest() -> None:
    script = "".join(f"echo {index}\n" for index in range(SCRIPT_PREVIEW_LINES + 7))
    body = permission_action_lines(_action("bash", script=script))
    assert f"Script on standard input ({SCRIPT_PREVIEW_LINES + 7} lines):" in body
    assert f"  echo {SCRIPT_PREVIEW_LINES - 1}" in body
    assert f"  echo {SCRIPT_PREVIEW_LINES}\n" not in body
    assert "  … 7 more lines not shown" in body


def test_a_huge_script_keeps_its_beginning_and_counts_what_it_omits() -> None:
    text = "x" * (COMMAND_SCRIPT_SHOWN_CHARACTERS + 10)
    script = CommandScript.of(CommandScriptSource.STDIN, text)
    assert len(script.text) == COMMAND_SCRIPT_SHOWN_CHARACTERS
    assert script.omitted_characters == 10
    assert script.line_count == 1


def test_a_secret_on_stdin_is_named_never_shown() -> None:
    action = CommandAction(
        operation=CommandOperation.EXTERNAL,
        argv=("gh", "auth", "login", "--with-token"),
        cwd="/srv/repo",
        runs_as=CommandRunsAs.PERSON,
        justification="Sign in.",
        stdin_secret=SecretName("GITHUB_TOKEN"),
    )
    body = permission_action_lines(action)
    assert "Standard input: the secret GITHUB_TOKEN" in body
    assert "covers this exact command with this exact input" in body


@pytest.mark.parametrize(
    ("argv", "program"),
    [
        (("bash", "-lc", "make test"), "make test"),
        (("/bin/sh", "-c", "ls"), "ls"),
        (("zsh", "-ec", "print hi"), "print hi"),
        (("python3", "-c", "print(1)"), "print(1)"),
        (("node", "--eval", "1+1"), "1+1"),
        (("perl", "-e", "print 1"), "print 1"),
        (("bash", "deploy.sh", "-c", "x"), None),
        (("git", "-c", "user.name=x", "commit"), None),
    ],
)
def test_an_inline_program_is_read_from_the_interpreter_flag(
    argv: tuple[str, ...], program: str | None
) -> None:
    assert inline_program(argv) == program


@pytest.mark.parametrize(
    ("argv", "runs_code"),
    [
        (("bash",), True),
        (("/usr/bin/python3.12",), True),
        (("claude", "-p", "x"), True),
        (("npm", "run", "build"), True),
        (("npm", "view", "react"), False),
        (("git", "status"), False),
        (("gh", "pr", "view"), False),
    ],
)
def test_programs_that_run_any_code_are_recognised(
    argv: tuple[str, ...], runs_code: bool
) -> None:
    assert command_runs_any_code(argv) is runs_code
