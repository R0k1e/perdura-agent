from __future__ import annotations

import json
import os
import sys
from functools import partial
from uuid import uuid4

import anyio
import typer
from perdura.abi.plugin.provider import ReasoningEffort
from perdura.app.application_boundary import (
    BoundaryCallContext,
    BoundaryError,
    BoundarySourcePlane,
    BoundaryTraceContext,
    InternalBoundaryError,
    MutationCallContext,
)
from perdura.app.provider_configuration import ProviderSetRequest
from perdura.cli.context import CliDependencies, CliProviderDependencies
from perdura.cli.protocol_stdout import protocol_stdout
from perdura.contracts.config.models import ModelEntryPatch
from perdura.contracts.dashboard.setup import ProviderTestRequest
from perdura.primitive.idempotency import IdempotencyKey
from perdura.primitive.identities import PrincipalId, RequestId
from pydantic import TypeAdapter
from returns.result import Failure

provider_app = typer.Typer(
    add_completion=False,
)

PROTOCOL_UPDATE_OPTION = typer.Option(None, "--protocol", help="Protocol adapter name.")


def declare_protocol_names(names: tuple[str, ...]) -> None:
    """Name the valid protocols in the help of every command taking one.

    The catalog lives below the command layer's import boundary, so the
    composition root hands its names in before the CLI runs.
    """
    help_text = "Protocol adapter name: " + ", ".join(names) + "."
    PROTOCOL_UPDATE_OPTION.help = help_text


MODEL_UPDATE_OPTION = typer.Option(None, "--model", help="Provider model name.")
MODEL_ID_OPTION = typer.Option(
    "default", "--model-id", help="Local model ID written to config."
)
API_BASE_OPTION = typer.Option("", "--api-base", help="Provider API base URL.")
API_BASE_UPDATE_OPTION = typer.Option(None, "--api-base", help="Provider API base URL.")
API_KEY_ENV_OPTION = typer.Option(
    None,
    "--api-key-env",
    help="Read the API key from this environment variable.",
)
API_KEY_STDIN_OPTION = typer.Option(
    False,
    "--api-key-stdin",
    help="Read the API key from stdin.",
)
AUTH_FILE_OPTION = typer.Option(
    None,
    "--auth-file",
    help="Optional local subscription auth file path.",
)
DEFAULT_OPTION = typer.Option(
    None,
    "--default/--no-default",
    help="Make this model the default model for runs.",
)
EFFORT_OPTION = typer.Option(
    None,
    "--effort",
    help="Reasoning effort: default, low, medium, high, xhigh, or max.",
)
STREAM_OPTION = typer.Option(
    None,
    "--stream/--no-stream",
    help="Enable or disable streaming for this model.",
)
CONTEXT_WINDOW_OPTION = typer.Option(
    None,
    "--context-window",
    help="Model context window in tokens.",
)
INPUT_PRICE_OPTION = typer.Option(
    None,
    "--input-price-per-1m",
    help="Input-token price per one million tokens.",
)
OUTPUT_PRICE_OPTION = typer.Option(
    None,
    "--output-price-per-1m",
    help="Output-token price per one million tokens.",
)
ARGS_OPTION = typer.Option(
    None,
    "--args",
    help="Provider-specific JSON object.",
)


def _dependencies(context: typer.Context) -> CliDependencies:
    dependencies = context.find_root().obj
    if not isinstance(dependencies, CliDependencies):
        raise RuntimeError("provider CLI dependencies are unavailable")
    return dependencies


def _read_api_key(api_key_env: str | None, api_key_stdin: bool) -> str | None:
    if api_key_env is not None:
        value = os.environ.get(api_key_env, "").strip()
        if not value:
            raise ValueError(
                f"API key environment variable {api_key_env!r} is not set or empty"
            )
        return value
    if api_key_stdin:
        value = sys.stdin.read().strip()
        if not value:
            raise ValueError("stdin did not contain an API key")
        return value
    return None


def _print_error(exc: ValueError) -> int:
    print(
        json.dumps({"error": "PROVIDER_SETUP_ERROR", "message": str(exc)}, indent=2),
        file=protocol_stdout(),
    )
    return 2


def _print_boundary_error(error: BoundaryError) -> int:
    message = (
        error.message
        if isinstance(error, InternalBoundaryError)
        else error.problem.message
    )
    print(
        json.dumps({"error": error.kind.value, "message": message}, indent=2),
        file=protocol_stdout(),
    )
    return 2


def _query_call_context() -> BoundaryCallContext:
    return BoundaryCallContext(
        request_id=RequestId(uuid4().hex),
        principal_id=PrincipalId("local-cli"),
        capabilities=frozenset(),
        source_plane=BoundarySourcePlane.LOCAL_CLI,
        trace_context=BoundaryTraceContext(),
    )


def _mutation_call_context() -> MutationCallContext:
    return MutationCallContext(
        call=_query_call_context(),
        idempotency_key=IdempotencyKey(uuid4().hex),
    )


def run_provider_list(dependencies: CliProviderDependencies) -> int:
    print(
        json.dumps(dependencies.configuration.model_dump(mode="json"), indent=2),
        file=protocol_stdout(),
    )
    return 0


def _model_entry_patch(
    *,
    protocol: str | None,
    model: str | None,
    model_id: str,
    api_base: str | None,
    api_key: str | None,
    effort: str | None,
    stream: bool | None,
    context_window: int | None,
    input_price_per_1m: float | None,
    output_price_per_1m: float | None,
    args: str | None,
) -> ModelEntryPatch:
    payload: dict[str, object] = {"model_id": model_id}
    optional_fields: tuple[tuple[str, object | None], ...] = (
        ("protocol", protocol),
        ("model_name", model),
        ("api_base", api_base),
        ("api_key", api_key),
        ("stream", stream),
        ("context_window", context_window),
        ("input_price_per_1m", input_price_per_1m),
        ("output_price_per_1m", output_price_per_1m),
    )
    for field_name, value in optional_fields:
        if value is not None:
            payload[field_name] = value
    if effort is not None:
        normalized_effort = effort.strip().lower()
        if normalized_effort == "default":
            payload["reasoning_effort"] = None
        if normalized_effort != "default":
            try:
                payload["reasoning_effort"] = ReasoningEffort(normalized_effort)
            except ValueError as exc:
                accepted = ", ".join(
                    ("default", *(member.value for member in ReasoningEffort))
                )
                raise ValueError(
                    "provider set: invalid effort; "
                    f"value={effort!r} expected one of [{accepted}]"
                ) from exc
    if args is not None:
        payload["args"] = TypeAdapter(dict[str, object]).validate_json(args)
    return ModelEntryPatch.model_validate(payload)


async def _run_provider_set(
    *,
    protocol: str | None,
    model: str | None,
    model_id: str,
    api_base: str | None,
    api_key_env: str | None,
    api_key_stdin: bool,
    auth_file: str | None,
    make_default: bool | None,
    effort: str | None,
    stream: bool | None,
    context_window: int | None,
    input_price_per_1m: float | None,
    output_price_per_1m: float | None,
    args: str | None,
    dependencies: CliDependencies,
) -> int:
    try:
        api_key = _read_api_key(api_key_env, api_key_stdin)
        model_entry = _model_entry_patch(
            protocol=protocol,
            model=model,
            model_id=model_id,
            api_base=api_base,
            api_key=api_key,
            effort=effort,
            stream=stream,
            context_window=context_window,
            input_price_per_1m=input_price_per_1m,
            output_price_per_1m=output_price_per_1m,
            args=args,
        )
        request_payload: dict[str, object] = {"model_entry": model_entry}
        if auth_file is not None:
            request_payload["auth_file"] = auth_file
        if make_default is not None:
            request_payload["make_default"] = make_default
        request = ProviderSetRequest.model_validate(request_payload)
        async with dependencies.application_factory.open_settings_command(
            config=None,
            store_root=dependencies.store_root,
        ) as services:
            result = await services.provider_configuration.set_provider(
                _mutation_call_context(),
                request,
            )
    except ValueError as exc:
        return _print_error(exc)
    if isinstance(result, Failure):
        return _print_boundary_error(result.failure())
    print(
        json.dumps(result.unwrap().model_dump(mode="json"), indent=2),
        file=protocol_stdout(),
    )
    return 0


def run_provider_set(
    *,
    protocol: str | None,
    model: str | None,
    model_id: str,
    api_base: str | None,
    api_key_env: str | None,
    api_key_stdin: bool,
    auth_file: str | None,
    make_default: bool | None,
    effort: str | None,
    stream: bool | None,
    context_window: int | None,
    input_price_per_1m: float | None,
    output_price_per_1m: float | None,
    args: str | None,
    dependencies: CliDependencies,
) -> int:
    return anyio.run(
        partial(
            _run_provider_set,
            protocol=protocol,
            model=model,
            model_id=model_id,
            api_base=api_base,
            api_key_env=api_key_env,
            api_key_stdin=api_key_stdin,
            auth_file=auth_file,
            make_default=make_default,
            effort=effort,
            stream=stream,
            context_window=context_window,
            input_price_per_1m=input_price_per_1m,
            output_price_per_1m=output_price_per_1m,
            args=args,
            dependencies=dependencies,
        ),
    )


async def _run_provider_test(
    request: ProviderTestRequest | None,
    dependencies: CliProviderDependencies,
) -> int:
    response = (
        await dependencies.test_default_model()
        if request is None
        else await dependencies.smoke_tester.test_provider(request)
    )
    print(
        json.dumps(response.model_dump(mode="json"), indent=2),
        file=protocol_stdout(),
    )
    return 0 if response.ok else 2


def run_provider_test(
    *,
    protocol: str | None,
    model: str | None,
    api_base: str,
    api_key_env: str | None,
    api_key_stdin: bool,
    auth_file: str | None,
    stream: bool | None,
    effort: str | None,
    args: str | None,
    model_id: str,
    dependencies: CliProviderDependencies,
) -> int:
    if protocol is None and model is None:
        # No model named: test the configured default with its saved credential.
        return anyio.run(_run_provider_test, None, dependencies)
    if protocol is None or model is None:
        return _print_error(
            ValueError(
                "provider test: name both --protocol and --model, or neither "
                "to test the configured default model"
            )
        )
    try:
        api_key = _read_api_key(api_key_env, api_key_stdin)
    except ValueError as exc:
        return _print_error(exc)
    try:
        model_entry = _model_entry_patch(
            protocol=protocol,
            model=model,
            model_id=model_id,
            api_base=api_base,
            api_key=api_key,
            effort=effort,
            stream=stream,
            context_window=None,
            input_price_per_1m=None,
            output_price_per_1m=None,
            args=args,
        )
        if auth_file:
            model_args = dict(model_entry.args)
            model_args["auth_file"] = auth_file
            model_entry = model_entry.model_copy(update={"args": model_args})
        request = ProviderTestRequest(model_entry=model_entry)
    except ValueError as exc:
        return _print_error(exc)
    return anyio.run(_run_provider_test, request, dependencies)


@provider_app.command("list")
def provider_list_command(context: typer.Context) -> int:
    """List configured inference providers and models."""
    with _dependencies(context).build_provider_dependencies() as dependencies:
        return run_provider_list(dependencies)


@provider_app.command("set")
def provider_set_command(
    context: typer.Context,
    protocol: str | None = PROTOCOL_UPDATE_OPTION,
    model: str | None = MODEL_UPDATE_OPTION,
    model_id: str = MODEL_ID_OPTION,
    api_base: str | None = API_BASE_UPDATE_OPTION,
    api_key_env: str | None = API_KEY_ENV_OPTION,
    api_key_stdin: bool = API_KEY_STDIN_OPTION,
    auth_file: str | None = AUTH_FILE_OPTION,
    make_default: bool | None = DEFAULT_OPTION,
    effort: str | None = EFFORT_OPTION,
    stream: bool | None = STREAM_OPTION,
    context_window: int | None = CONTEXT_WINDOW_OPTION,
    input_price_per_1m: float | None = INPUT_PRICE_OPTION,
    output_price_per_1m: float | None = OUTPUT_PRICE_OPTION,
    args: str | None = ARGS_OPTION,
) -> int:
    """Create or update one provider-backed model configuration."""
    return run_provider_set(
        protocol=protocol,
        model=model,
        model_id=model_id,
        api_base=api_base,
        api_key_env=api_key_env,
        api_key_stdin=api_key_stdin,
        auth_file=auth_file,
        make_default=make_default,
        effort=effort,
        stream=stream,
        context_window=context_window,
        input_price_per_1m=input_price_per_1m,
        output_price_per_1m=output_price_per_1m,
        args=args,
        dependencies=_dependencies(context),
    )


@provider_app.command("test")
def provider_test_command(
    context: typer.Context,
    protocol: str | None = PROTOCOL_UPDATE_OPTION,
    model: str | None = MODEL_UPDATE_OPTION,
    api_base: str = API_BASE_OPTION,
    api_key_env: str | None = API_KEY_ENV_OPTION,
    api_key_stdin: bool = API_KEY_STDIN_OPTION,
    auth_file: str | None = AUTH_FILE_OPTION,
    model_id: str = typer.Option("provider-test", "--model-id"),
    stream: bool | None = STREAM_OPTION,
    effort: str | None = EFFORT_OPTION,
    args: str | None = ARGS_OPTION,
) -> int:
    """Validate provider credentials and model connectivity.

    With neither --protocol nor --model, test the configured default model.
    """
    with _dependencies(context).build_provider_dependencies() as dependencies:
        return run_provider_test(
            protocol=protocol,
            model=model,
            api_base=api_base,
            api_key_env=api_key_env,
            api_key_stdin=api_key_stdin,
            auth_file=auth_file,
            model_id=model_id,
            stream=stream,
            effort=effort,
            args=args,
            dependencies=dependencies,
        )


__all__ = [
    "CliProviderDependencies",
    "provider_app",
    "run_provider_list",
    "run_provider_set",
    "run_provider_test",
]
