from __future__ import annotations

import json
import signal
import traceback
from collections.abc import Sequence
from dataclasses import dataclass
from enum import StrEnum
from functools import partial
from pathlib import Path
from typing import Annotated
from uuid import uuid4

import anyio
import typer
from loguru import logger
from perdura.abi.execution.interaction_mode import RunInteractionMode
from perdura.abi.json import JsonObject
from perdura.abi.tool.availability import AgentRole
from perdura.cli.connection_options import API_TOKEN_FILE_OPTION, CONNECT_OPTION
from perdura.cli.context import CliDependencies, cli_dependencies
from perdura.cli.local_im_profile import LocalIMProfileInput
from perdura.cli.mcp_eager_activation import resolve_mcp_eager_activation
from perdura.cli.protocol_stdout import protocol_stdout, reserve_protocol_stdout
from perdura.cli.session_client import (
    CompletionReading,
    JsonView,
    LocalSessionClient,
    RemoteSessionClient,
    SessionClient,
    SessionFailure,
)
from perdura.contracts.public.context_completion import ContextStop
from perdura.contracts.public.context_creation import ContextCreateRequest
from perdura.primitive.idempotency import IdempotencyKey
from perdura.primitive.identities import ChannelId, ContextId
from pydantic import BaseModel, TypeAdapter, ValidationError
from returns.result import Failure, Result
from typer.models import OptionInfo

_JSON_OBJECT = TypeAdapter(JsonObject)


def _json_option(name: str, help_text: str) -> OptionInfo:
    return typer.Option(name, help=help_text)


MODEL_OPTION = typer.Option("--model", help="Required execution model id.")
NAME_OPTION = typer.Option("--name", help="Optional Context label.")
USER_TIMEZONE_OPTION = typer.Option(
    "--user-timezone", help="Optional IANA timezone for the Context execution settings."
)
SPEC_OPTION = _json_option(
    "--spec",
    "Context creation options as inline JSON or @file.json; explicit flags override it.",
)
SANDBOX_OPTION = typer.Option(
    "--sandbox",
    help=(
        "Sandbox for this run only: read-only, workspace-write, or "
        "full-access. Does not change the instance setting. full-access is "
        "an ordinary preset and does not imply --non-interactive."
    ),
)
APPROVAL_OPTION = typer.Option(
    "--approval",
    help=(
        "Approval policy for this run only: on-request or never. Does not "
        "change the instance setting. --non-interactive does not select it."
    ),
)
INITIAL_MESSAGES_OPTION = _json_option(
    "--initial-messages", "Initial user Messages as a JSON array or @file.json."
)
IM_PROFILE_OPTION = _json_option(
    "--im-profile",
    "Local IM profile descriptor as inline JSON or @file.json: "
    "{platform, name, descriptor_path}. Local operator execution only.",
)
MCP_SERVERS_OPTION = _json_option(
    "--mcp-servers",
    "Required exact MCP server set as a JSON array or @file.json, unless supplied "
    "as mcp_servers in --spec. Use [] for no servers. When this is passed "
    "and --mcp-eager-activation/--no-mcp-eager-activation is not, "
    "mcp_eager_activation defaults to true so the configured tools are "
    "visible on the Agent's first turn.",
)
MCP_EAGER_ACTIVATION_OPTION = typer.Option(
    "--mcp-eager-activation/--no-mcp-eager-activation",
    help=(
        "Connect and list every configured MCP server's tools eagerly at "
        "Context bootstrap instead of lazily after the Agent calls mcp.connect(). "
        "Unset defaults to true when --mcp-servers is also passed, otherwise "
        "leaves the existing/default value untouched; an explicit value here "
        "always wins."
    ),
)
WORKER_OPTION = typer.Option(
    "--worker",
    help="Run a child Agent in its own empty workspace. Equivalent to layer=child in --spec.",
)
PLUGIN_OPTION = typer.Option(
    "--plugin",
    help=(
        "Absolute host path to a package source directory or canonical ZIP "
        "this run carries; repeatable."
    ),
)


class RunTarget(StrEnum):
    PERSONAL = "personal"


IN_OPTION = typer.Option(
    "--in",
    help=(
        "Send the task to an existing Agent instead of creating a workspace: "
        "personal sends it to Personal as a message, the way the Dashboard does."
    ),
)
IDEMPOTENCY_KEY_OPTION = typer.Option(
    "--idempotency-key",
    help=(
        "Key naming this run's creation; repeating a run with the same key and "
        "input creates nothing new. Defaults to a fresh key."
    ),
)
NON_INTERACTIVE_OPTION = typer.Option(
    "--non-interactive",
    help=(
        "Run unattended: plain confirmations are answered automatically, and the "
        "Agent cannot ask for input or a choice. Does not answer or skip an "
        "approval: an open one ends the run with awaiting_answer. full-access "
        "does not imply this flag."
    ),
)


def _input_usage_error(error: ValueError) -> typer.BadParameter:
    if not isinstance(error, ValidationError):
        return typer.BadParameter(str(error))
    messages: list[str] = []
    for failure in error.errors(
        include_url=False, include_context=False, include_input=False
    ):
        location = ".".join(str(member) for member in failure["loc"])
        if failure["loc"] == ("spec", "mcp_servers") and failure["type"] == "missing":
            messages.append(
                "spec.mcp_servers is required: pass --mcp-servers '[]' for no "
                "servers, or supply mcp_servers in --spec"
            )
        else:
            messages.append(f"{location}: {failure['msg']}")
    return typer.BadParameter("; ".join(messages))


def _validate_input_model[InputModel: BaseModel](
    model: type[InputModel], data: object
) -> InputModel:
    try:
        return model.model_validate(data)
    except ValidationError as error:
        raise _input_usage_error(error) from error


def _load_json(value: str | None, *, option: str) -> object | None:
    if value is None:
        return None
    try:
        source = (
            Path(value[1:]).read_text(encoding="utf-8")
            if value.startswith("@")
            else value
        )
    except (OSError, UnicodeError) as error:
        raise typer.BadParameter(
            f"{option}: cannot read JSON input: {error}"
        ) from error
    try:
        return json.loads(source)
    except json.JSONDecodeError as error:
        raise typer.BadParameter(
            f"{option}: invalid JSON: {error.msg} "
            f"(line {error.lineno}, column {error.colno})"
        ) from error


def _build_run_spec_data(
    *,
    spec: str | None,
    sandbox: str | None,
    approval: str | None,
    initial_messages: str | None,
    plugins: list[str] | None,
    mcp_servers: str | None,
    mcp_eager_activation: bool | None,
    non_interactive: bool,
    model_id: str | None,
    name: str | None,
    user_timezone: str | None,
    target: RunTarget | None = None,
    worker: bool = False,
) -> dict[str, object]:
    raw_spec = _load_json(spec, option="--spec")
    spec_data: dict[str, object] = {}
    if raw_spec is not None:
        if not isinstance(raw_spec, dict):
            raise ValueError("--spec must be a JSON object")
        spec_data = {str(key): value for key, value in raw_spec.items()}

    loaded_mcp_servers = _load_json(mcp_servers, option="--mcp-servers")
    if loaded_mcp_servers is not None:
        spec_data["mcp_servers"] = loaded_mcp_servers

    raw_messages = _load_json(initial_messages, option="--initial-messages")
    if raw_messages is not None:
        if not isinstance(raw_messages, list):
            raise ValueError("--initial-messages must be a JSON array")
        spec_data["initial_messages"] = raw_messages

    scalar_overrides: dict[str, object | None] = {
        "layer": AgentRole.CHILD.value if worker else None,
        "sandbox": sandbox,
        "approval": approval,
        "model_id": model_id,
        "name": name,
        "user_timezone": user_timezone,
        "interaction_mode": "non_interactive" if non_interactive else None,
        "mcp_eager_activation": mcp_eager_activation
        if target is not None
        else resolve_mcp_eager_activation(
            mcp_servers=loaded_mcp_servers,
            mcp_eager_activation=mcp_eager_activation,
        ),
    }
    for field_name, value in scalar_overrides.items():
        if value is not None:
            spec_data[field_name] = value

    if plugins:
        spec_data["plugins"] = list(plugins)
    if target is not None:
        _require_no_declarations(spec_data)
    return spec_data


def _require_no_declarations(spec_data: dict[str, object]) -> None:
    """Personal runs a task under its own settings.

    The model and an empty server list are accepted, as scripts pass them to
    every run; they change nothing.
    """

    declared = sorted(
        name
        for name, value in spec_data.items()
        if name != "model_id" and not (name == "mcp_servers" and value == [])
    )
    if declared:
        raise ValueError(
            "A task sent to Personal runs under Personal's own settings; "
            f"remove {', '.join(declared)}"
        )


RUN_SUCCEEDED = 0
RUN_FAILED = 1
RUN_REFUSED = 2
RUN_PENDING = 3

_EXIT_STATUS = {
    ContextStop.COMPLETED: RUN_SUCCEEDED,
    ContextStop.FAILED: RUN_FAILED,
    ContextStop.CLOSED: RUN_FAILED,
    ContextStop.CANCELLED: RUN_PENDING,
    ContextStop.PAUSED: RUN_PENDING,
    ContextStop.AWAITING_ANSWER: RUN_PENDING,
}


# The outcome of a connected run that a signal ended while its work goes on.
_INTERRUPTED = "interrupted"


@dataclass(frozen=True)
class _Task:
    """What one run asks for, and of whom."""

    text: str
    spec: JsonObject
    target: RunTarget | None
    im_profile: LocalIMProfileInput | None
    idempotency_key: IdempotencyKey

    @property
    def unattended(self) -> bool:
        return (
            self.spec.get("interaction_mode")
            == RunInteractionMode.NON_INTERACTIVE.value
        )


@dataclass(frozen=True)
class _Started:
    context_id: ContextId
    channel_id: ChannelId
    # The task's own message, when it went to a Context that already existed.
    message_id: str | None = None


async def _start(client: SessionClient, task: _Task) -> Result[_Started, BaseModel]:
    if task.target is None:
        created = await client.start(
            task.text,
            task.spec,
            im_profile=task.im_profile,
            idempotency_key=task.idempotency_key,
        )
        return created.map(
            lambda started: _Started(
                context_id=ContextId(str(started.context_id)),
                channel_id=ChannelId(str(started.channel_id)),
            )
        )
    personal = await client.personal()
    if isinstance(personal, Failure):
        return Failure(personal.failure())
    attached = await client.attach(personal.unwrap())
    if isinstance(attached, Failure):
        return Failure(attached.failure())
    channel_id = ChannelId(str(attached.unwrap().channel_id))
    sent = await client.send_message(
        personal.unwrap(), channel_id, task.text, idempotency_key=task.idempotency_key
    )
    return sent.map(
        lambda receipt: _Started(
            context_id=personal.unwrap(),
            channel_id=channel_id,
            message_id=str(receipt.message_id),
        )
    )


class _CompletionRow(BaseModel):
    """What the result repeats of a completion read of either transport."""

    remaining: tuple[JsonObject, ...]


class _Sender(BaseModel):
    context_id: str | None = None


class _MessageMeta(BaseModel):
    sender_identity: _Sender


class _MessageText(BaseModel):
    text: str | None = None
    caption: str | None = None


class _MessageRow(BaseModel):
    """What the result reads of a Channel message of either transport."""

    message_id: str
    meta: _MessageMeta
    data: _MessageText


def _last_answer(messages: Sequence[JsonView], started: _Started) -> str | None:
    """The Agent's last message in the run's conversation, newest first."""

    for message in messages:
        view = _MessageRow.model_validate(message.model_dump())
        if view.message_id == started.message_id:
            return None
        if view.meta.sender_identity.context_id != started.context_id:
            continue
        text = view.data.text if view.data.text is not None else view.data.caption
        if text is not None:
            return text
    return None


def _note_wait(context_id: ContextId) -> None:
    typer.echo(
        json.dumps(
            {"context_id": context_id, "status": "working", "waiting": True},
            separators=(",", ":"),
        ),
        err=True,
    )


async def _end_on_signal(
    client: SessionClient,
    context_id: ContextId,
    waiting: anyio.CancelScope,
    *,
    owns_host: bool,
) -> None:
    """End the wait at Ctrl-C or SIGTERM.

    A run that opened its own Host takes the work down with it, so it cancels
    the work first. Work on a connected Host goes on.
    """

    with anyio.open_signal_receiver(signal.SIGINT, signal.SIGTERM) as signals:
        async for _signal_number in signals:
            if owns_host:
                cancelled = await client.cancel(
                    context_id, idempotency_key=IdempotencyKey(uuid4().hex)
                )
                if isinstance(cancelled, Failure):
                    logger.warning(
                        "perdura run: a signal could not cancel the Context; "
                        "context_id={} failure={}",
                        context_id,
                        cancelled.failure(),
                    )
            waiting.cancel()
            return


async def _observe(
    client: SessionClient, task: _Task, started: _Started, *, owns_host: bool
) -> Result[CompletionReading, SessionFailure]:
    read: Result[CompletionReading, SessionFailure] | None = None
    async with anyio.create_task_group() as watching:
        with anyio.CancelScope() as waiting:
            watching.start_soon(
                partial(
                    _end_on_signal,
                    client,
                    started.context_id,
                    waiting,
                    owns_host=owns_host,
                )
            )
            read = await client.until_stopped(
                started.context_id,
                until_question=task.unattended,
                message_id=started.message_id,
                on_timeout=_note_wait,
            )
        watching.cancel_scope.cancel()
    if read is not None:
        return read
    return await client.completion(
        started.context_id,
        wait=False,
        until_question=task.unattended,
        message_id=started.message_id,
    )


def _refuse(
    failure: BaseModel, started: _Started | None = None, *, connect: str | None = None
) -> int:
    """State a refusal, naming the Context whose work may still go on."""

    payload = failure.model_dump(mode="json")
    if started is not None:
        payload["context_id"] = started.context_id
        address = {
            "context_id": started.context_id,
            "path": f"/api/v1/contexts/{started.context_id}/completion",
        }
        if connect is not None:
            address["connect"] = connect
        payload["read"] = {**address, "wait_for_result": False}
        payload["wait"] = {**address, "wait_for_result": True}
    typer.echo(json.dumps(payload, separators=(",", ":")), err=True)
    return RUN_REFUSED


async def _run_to_outcome(
    client: SessionClient, task: _Task, *, connect: str | None
) -> int:
    """Hand the task over, wait until its Context stopped and state the result."""

    handed = await _start(client, task)
    if isinstance(handed, Failure):
        return _refuse(handed.failure())
    started = handed.unwrap()
    owns_host = connect is None
    read = await _observe(client, task, started, owns_host=owns_host)
    if isinstance(read, Failure):
        return _refuse(read.failure(), started, connect=connect)
    messages = await client.recent_messages(started.context_id, started.channel_id)
    if isinstance(messages, Failure):
        return _refuse(messages.failure(), started, connect=connect)
    completion = read.unwrap()
    if completion.stop is not None:
        outcome = ContextStop(completion.stop)
    else:
        # Only a signal ends the wait before the work has stopped.
        outcome = ContextStop.CANCELLED if owns_host else _INTERRUPTED
    report = completion.model_dump()
    view = _CompletionRow.model_validate(report)
    report.pop("stop")
    typer.echo(
        json.dumps(
            {
                **report,
                "outcome": str(outcome),
                "answer": _last_answer(messages.unwrap(), started),
                "remaining": [
                    {**trigger, "stops_with_run": owns_host}
                    for trigger in view.remaining
                ],
            },
            ensure_ascii=False,
            separators=(",", ":"),
        ),
        file=protocol_stdout(),
    )
    return _EXIT_STATUS.get(outcome, RUN_PENDING)


async def _execute(
    task: str,
    run_spec_data: dict[str, object],
    connect: str | None,
    dependencies: CliDependencies,
    im_profile_data: str | None,
    api_token_file: Path | None = None,
    idempotency_key: str | None = None,
    target: RunTarget | None = None,
) -> int:
    with reserve_protocol_stdout():
        return await _execute_reserved(
            task,
            run_spec_data,
            connect,
            dependencies,
            im_profile_data,
            api_token_file,
            idempotency_key,
            target,
        )


async def _execute_reserved(
    task: str,
    run_spec_data: dict[str, object],
    connect: str | None,
    dependencies: CliDependencies,
    im_profile_data: str | None,
    api_token_file: Path | None = None,
    idempotency_key: str | None = None,
    target: RunTarget | None = None,
) -> int:
    if idempotency_key is not None and not idempotency_key.strip():
        raise typer.BadParameter("--idempotency-key must be non-blank")
    if connect is not None and dependencies.instance_explicit:
        raise typer.BadParameter("--instance cannot be combined with --connect")
    if api_token_file is not None and connect is None:
        raise typer.BadParameter("--api-token-file requires --connect")
    raw_im_profile = _load_json(im_profile_data, option="--im-profile")
    if raw_im_profile is not None and connect is not None:
        raise typer.BadParameter(
            "--im-profile requires local operator execution; the remote CLI "
            "transport does not carry local descriptor paths"
        )
    im_profile = (
        None
        if raw_im_profile is None
        else _validate_input_model(LocalIMProfileInput, raw_im_profile)
    )
    if target is not None and im_profile is not None:
        raise typer.BadParameter("--im-profile creates a workspace; --in creates none")
    spec = _JSON_OBJECT.validate_python(run_spec_data)
    if target is not None and "model_id" in spec:
        typer.echo(
            "perdura run: Personal uses its configured model and ignores --model.",
            err=True,
        )
    if target is None:
        _validate_input_model(
            ContextCreateRequest, {"instructions": task, "spec": run_spec_data}
        )
    request = _Task(
        text=task,
        spec=spec,
        target=target,
        im_profile=im_profile,
        idempotency_key=IdempotencyKey(
            uuid4().hex if idempotency_key is None else idempotency_key
        ),
    )
    if connect is None:
        # The result is stated, and its exit status decided, inside the Host's
        # lifetime: closing the Host is a separate act after the result exists.
        exit_status: int | None = None
        try:
            async with dependencies.application_factory.open(
                config=None,
                store_root=dependencies.store_root,
                backend_server_state=dependencies.backend_server_state,
            ) as services:
                exit_status = await _run_to_outcome(
                    LocalSessionClient(services), request, connect=None
                )
        except Exception as error:
            if exit_status is None:
                raise
            typer.echo(
                "perdura run: closing the Host failed after the result was already "
                "stated; the result and exit status above stand: "
                f"{type(error).__qualname__}: {error}\n"
                + "".join(traceback.format_exception(error)),
                err=True,
            )
        return exit_status
    try:
        connection = dependencies.remote_client_factory.connect(
            connect, token_file=api_token_file, instance_root=dependencies.store_root
        )
    except (OSError, ValueError) as exc:
        raise typer.BadParameter(
            "The Instance API token file is missing or invalid; provide --api-token-file."
        ) from exc
    async with connection as client:
        return await _run_to_outcome(
            RemoteSessionClient(client), request, connect=connect
        )


def run_command(
    context: typer.Context,
    task: Annotated[
        str,
        typer.Argument(
            help="The task: the instructions of a new Agent, or with --in a message."
        ),
    ],
    model_id: Annotated[str | None, MODEL_OPTION] = None,
    name: Annotated[str | None, NAME_OPTION] = None,
    user_timezone: Annotated[str | None, USER_TIMEZONE_OPTION] = None,
    spec: Annotated[str | None, SPEC_OPTION] = None,
    sandbox: Annotated[str | None, SANDBOX_OPTION] = None,
    approval: Annotated[str | None, APPROVAL_OPTION] = None,
    initial_messages: Annotated[str | None, INITIAL_MESSAGES_OPTION] = None,
    im_profile: Annotated[str | None, IM_PROFILE_OPTION] = None,
    plugin: Annotated[list[str] | None, PLUGIN_OPTION] = None,
    mcp_servers: Annotated[str | None, MCP_SERVERS_OPTION] = None,
    mcp_eager_activation: Annotated[bool | None, MCP_EAGER_ACTIVATION_OPTION] = None,
    non_interactive: Annotated[bool, NON_INTERACTIVE_OPTION] = False,
    worker: Annotated[bool, WORKER_OPTION] = False,
    target: Annotated[RunTarget | None, IN_OPTION] = None,
    idempotency_key: Annotated[str | None, IDEMPOTENCY_KEY_OPTION] = None,
    connect: Annotated[str | None, CONNECT_OPTION] = None,
    api_token_file: Annotated[Path | None, API_TOKEN_FILE_OPTION] = None,
) -> int:
    """Run a task until its work has stopped and print one JSON result.

    A new workspace runs the task. With --worker its child runs it. The run ends when nothing runs in it and
    nothing it started, such as a timer, a background command or delegated
    work, can still bring it back. A trigger that repeats without an end does
    not hold the run; the result names it under remaining. The result holds
    context_id, outcome, answer (the Agent's last message), error, question
    and remaining, plus usage, counts, times, retries, changed files and
    the Context's summary.

    A command that never ends keeps the run waiting. Ctrl-C ends the run and
    prints the result with the answer so far; a local run stops its work, and
    with --connect the work goes on.

    Exit status: 0 completed; 1 failed or closed; 2 not created or not
    readable; 3 stopped before its end: awaiting_answer (--non-interactive
    only), paused, cancelled or interrupted.
    """
    dependencies = cli_dependencies(context)
    try:
        resolved_spec = _build_run_spec_data(
            spec=spec,
            sandbox=sandbox,
            approval=approval,
            initial_messages=initial_messages,
            plugins=plugin,
            mcp_servers=mcp_servers,
            mcp_eager_activation=mcp_eager_activation,
            non_interactive=non_interactive,
            model_id=model_id,
            name=name,
            user_timezone=user_timezone,
            worker=worker,
            target=target,
        )
    except ValueError as error:
        raise _input_usage_error(error) from error
    return anyio.run(
        _execute,
        task,
        resolved_spec,
        connect,
        dependencies,
        im_profile,
        api_token_file,
        idempotency_key,
        target,
    )


__all__ = ("run_command",)
