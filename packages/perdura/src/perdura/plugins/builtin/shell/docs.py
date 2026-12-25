"""Prose documentation for the shell module.

Signatures are rendered from the registered tool/handle contracts by
``perdura.abi.tool.catalog``; this file carries only prose.
"""

from __future__ import annotations

from perdura.abi.tool.module_documentation import ModuleDocs
from perdura.abi.tool.results import ShellCommandResult
from perdura.abi.tool.shape_documentation import ShapeDoc, shape_doc_from_model
from perdura.plugins.builtin.shell.driver import (
    ShellInvocationObservation,
    ShellOutputRecord,
    ShellSessionInvocationSummary,
)

SHELL_SESSION_SUMMARY = (
    "shell runs commands: result = await shell.spawn(['ls', '-la'])."
)


def get_module_docs() -> ModuleDocs:
    """Return module-owned shell documentation."""
    prompt_summary = SHELL_SESSION_SUMMARY
    info_doc = "Use sudo for one approved command in the sandbox, which runs as root only when the Host does, and external only for a command that must run outside it; both are one-shot calls requiring justification and approval. A builtin or shell function (cd, export, source) runs in the session's own bash: its timeout or cancel() cannot stop it, only closing the session does."
    return ModuleDocs(prompt_summary=prompt_summary, info_doc=info_doc)


def get_module_shape_docs() -> tuple[ShapeDoc, ...]:
    """Return named public shell shapes."""
    return (
        shape_doc_from_model(
            ShellCommandResult,
            name="ShellCommandResultDict",
            summary=(
                "Terminal command result returned by await shell_invocation; read it "
                'with result["exit_code"], '
                'result["stdout"], and result["stderr"].'
            ),
            descriptions={
                "exit_code": "Process exit status: 0 on success, non-zero on failure, null when no status was recorded.",
                "stdout": "Full standard output, with any injected secret value masked.",
                "stderr": "Full standard error, with any injected secret value masked.",
                "refusals": "Present only when the sandbox refused something while the command ran and it still exited 0: one sentence per refusal, naming what was refused.",
            },
            type_text={
                "exit_code": "int | None",
                "stdout": "str",
                "stderr": "str",
                "refusals": "list[str]",
            },
        ),
        shape_doc_from_model(
            ShellInvocationObservation,
            name="ShellInvocationObservationDict",
            summary="Non-blocking partial-output snapshot returned by await shell_invocation.observe().",
            descriptions={
                "status": "Whether this invocation's result has arrived: pending, completed, or cancelled. It follows the recorded outcome, as the [Handles] row does.",
                "outcome": "Once recorded, how the invocation ended: succeeded, failed, cancelled, timed_out or outcome_unknown. null while pending.",
                "exit_code": "Once recorded, the process exit status; a non-zero exit is a succeeded result. null while pending or when no status was recorded.",
                "running_as": "While pending, where the command is: not_started, process_group (its timeout or cancel method ends it alone), or session_shell (a builtin or shell function inside the session's own bash: its timeout settles the Handle without stopping it; only its return or await session.close() ends it). null once it is no longer pending.",
                "stdout_tail": "The end of what the command has written to stdout so far.",
                "stderr_tail": "The end of what the command has written to stderr so far.",
                "note": "What the status and running_as mean for the next call.",
            },
            type_text={
                "status": "str",
                "outcome": "str | None",
                "exit_code": "int | None",
                "running_as": "str | None",
                "stdout_tail": "str",
                "stderr_tail": "str",
                "note": "str",
            },
        ),
        shape_doc_from_model(
            ShellOutputRecord,
            name="ShellOutputDict",
            summary="One output line returned by await shell_invocation.history(), in the order Perdura received the lines of both streams.",
            descriptions={
                "sequence": "Position of this line in that order, from 0.",
                "stream": "Which stream this line was written to: stdout or stderr.",
                "text": "The line, without its newline.",
                "timestamp": "When Perdura received the line, in seconds since the epoch. The two streams are two pipes: lines of different streams that Perdura read in one pass are ordered by that read, not by when each was written.",
            },
            type_text={
                "sequence": "int",
                "stream": "str",
                "text": "str",
                "timestamp": "float",
            },
        ),
        shape_doc_from_model(
            ShellSessionInvocationSummary,
            name="ShellSessionInvocationSummaryDict",
            summary="One invocation summary returned by await shell_session.history().",
            descriptions={
                "invocation_id": "This invocation's identifier.",
                "command": "The argv this invocation was started with.",
                "status": "Invocation lifecycle status.",
                "exit_code": "Process exit status, once settled.",
            },
            type_text={
                "invocation_id": "str",
                "command": "list[str]",
                "status": "str",
                "exit_code": "int | None",
            },
        ),
    )
