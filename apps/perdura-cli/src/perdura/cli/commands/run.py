from __future__ import annotations

import json
import traceback
from pathlib import Path
from typing import TYPE_CHECKING, Annotated
from uuid import uuid4

import anyio
import typer
from perdura.abi.execution.context_creation import ContextCreationIMProfile
from perdura.app.application_boundary import (
    BoundaryCallContext,
    BoundarySourcePlane,
    BoundaryTraceContext,
    MutationCallContext,
)
from perdura.cli.connection_options import API_TOKEN_FILE_OPTION, CONNECT_OPTION
from perdura.cli.context import CliDependencies
from perdura.cli.local_im_profile import LocalIMProfileInput, load_local_im_profile
from perdura.cli.mcp_eager_activation import resolve_mcp_eager_activation
from perdura.cli.protocol_stdout import protocol_stdout, reserve_protocol_stdout
from perdura.contracts.public.context_creation import (
    ContextCreateRequest as LocalContextCreateRequest,
)
from perdura.primitive.idempotency import IdempotencyKey
from perdura.primitive.identities import PrincipalId, RequestId
from perdura.sdk import (
    ContextCreateRequest,
)
from perdura.sdk import (
    IdempotencyKey as RemoteIdempotencyKey,
)
from pydantic import BaseModel, ValidationError
from returns.result import Failure
from typer.models import OptionInfo

if TYPE_CHECKING:
    from perdura.app.application_services import ApplicationServices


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
PLUGIN_OPTION = typer.Option(
    "--plugin",
    help=(
        "Absolute host path to a package source directory or canonical ZIP "
        "this run carries; repeatable."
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
        "Run unattended: automatically answer plain confirmation and input "
        "requests; other human input returns awaiting_interaction. Does not "
        "answer or skip a sandbox approval. full-access does not imply this "
        "flag."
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
        "sandbox": sandbox,
        "approval": approval,
        "model_id": model_id,
        "name": name,
        "user_timezone": user_timezone,
        "interaction_mode": "non_interactive" if non_interactive else None,
        "mcp_eager_activation": resolve_mcp_eager_activation(
            mcp_servers=loaded_mcp_servers,
            mcp_eager_activation=mcp_eager_activation,
        ),
    }
    for field_name, value in scalar_overrides.items():
        if value is not None:
            spec_data[field_name] = value

    if plugins:
        spec_data["plugins"] = list(plugins)
    return spec_data


def _local_boundary_call_context() -> BoundaryCallContext:
    """One fresh call identity for one local-CLI boundary call.

    Factored out because the local branch below makes distinct calls (the
    creation, and the state read and cancellation of a SIGTERM-triggered
    stop), and each mutating call needs its own request id / idempotency key
    rather than reusing the creation identity.
    """

    return BoundaryCallContext(
        request_id=RequestId(uuid4().hex),
        principal_id=PrincipalId("local-cli"),
        capabilities=frozenset(),
        source_plane=BoundarySourcePlane.LOCAL_CLI,
        trace_context=BoundaryTraceContext(),
    )


def _local_mutation_call_context(
    idempotency_key: str | None = None,
) -> MutationCallContext:
    return MutationCallContext(
        call=_local_boundary_call_context(),
        idempotency_key=IdempotencyKey(
            uuid4().hex if idempotency_key is None else idempotency_key
        ),
    )


async def _create(
    services: ApplicationServices,
    local_request: LocalContextCreateRequest,
    im_profile: ContextCreationIMProfile | None,
    idempotency_key: str | None,
) -> int:
    """Create the workspace and state its creation receipt."""

    created = await services.context_creation.create(
        _local_mutation_call_context(idempotency_key),
        local_request,
        im_profile=im_profile,
    )
    if isinstance(created, Failure):
        typer.echo(created.failure().model_dump_json(), err=True)
        return 2
    typer.echo(created.unwrap().model_dump_json(), file=protocol_stdout())
    return 0


async def _execute(
    task: str,
    run_spec_data: dict[str, object],
    connect: str | None,
    dependencies: CliDependencies,
    im_profile_data: str | None,
    api_token_file: Path | None = None,
    idempotency_key: str | None = None,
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
        )


async def _execute_reserved(
    task: str,
    run_spec_data: dict[str, object],
    connect: str | None,
    dependencies: CliDependencies,
    im_profile_data: str | None,
    api_token_file: Path | None = None,
    idempotency_key: str | None = None,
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
    request_data = {"instructions": task, "spec": dict(run_spec_data)}
    if connect is None:
        local_request = _validate_input_model(LocalContextCreateRequest, request_data)
        resolved_im_profile = None
        if im_profile is not None:
            profile_result = load_local_im_profile(im_profile)
            if isinstance(profile_result, Failure):
                typer.echo(profile_result.failure().model_dump_json(), err=True)
                return 2
            resolved_im_profile = profile_result.unwrap()
        # The receipt is stated, and its exit status decided, inside the Host's
        # lifetime: closing the Host is a separate act after the receipt exists.
        exit_status: int | None = None
        try:
            async with dependencies.application_factory.open(
                config=None,
                store_root=dependencies.store_root,
                backend_server_state=dependencies.backend_server_state,
            ) as services:
                exit_status = await _create(
                    services,
                    local_request,
                    resolved_im_profile,
                    idempotency_key,
                )
        except Exception as error:
            if exit_status is None:
                raise
            typer.echo(
                "perdura run: closing the Host failed after the creation receipt "
                "was already stated; the receipt and exit status above stand: "
                f"{type(error).__qualname__}: {error}\n"
                + "".join(traceback.format_exception(error)),
                err=True,
            )
        return exit_status
    remote_request = _validate_input_model(ContextCreateRequest, request_data)
    try:
        connection = dependencies.remote_client_factory.connect(
            connect, token_file=api_token_file, instance_root=dependencies.store_root
        )
    except (OSError, ValueError) as exc:
        raise typer.BadParameter(
            "The Instance API token file is missing or invalid; provide --api-token-file."
        ) from exc
    async with connection as client:
        created = await client.contexts.create(
            remote_request,
            idempotency_key=RemoteIdempotencyKey(
                uuid4().hex if idempotency_key is None else idempotency_key
            ),
        )
        if isinstance(created, Failure):
            typer.echo(created.failure().model_dump_json(), err=True)
            return 2
    typer.echo(created.unwrap().model_dump_json(), file=protocol_stdout())
    return 0


def run_command(
    context: typer.Context,
    task: Annotated[
        str, typer.Argument(help="The workspace's instructions: what it answers for.")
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
    idempotency_key: Annotated[str | None, IDEMPOTENCY_KEY_OPTION] = None,
    connect: Annotated[str | None, CONNECT_OPTION] = None,
    api_token_file: Annotated[Path | None, API_TOKEN_FILE_OPTION] = None,
) -> int:
    """Create one workspace for the task and emit its creation receipt."""
    dependencies = context.find_root().obj
    if not isinstance(dependencies, CliDependencies):
        raise RuntimeError(
            "run_command: CLI dependencies are unavailable; "
            f"dependency_type={type(dependencies).__qualname__!r}"
        )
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
    )


__all__ = ("run_command",)
