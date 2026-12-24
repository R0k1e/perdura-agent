"""Read committed Instance settings or submit a settings-only mutation.

Reads use the exact-current snapshot shared by provider inspection, including
while a resident Host owns the Instance. Writes validate one scoped patch and
submit the same ChangeInstanceSettings command as Dashboard Settings through
the settings-command composition, without opening execution residency.
"""

from __future__ import annotations

import inspect
import json
from collections.abc import Mapping
from functools import partial
from uuid import uuid4

import anyio
import typer
from perdura.abi.execution.settings_fields import OPERATOR_FIELDS, SettingsField
from perdura.app.application_boundary import (
    BoundaryCallContext,
    BoundaryError,
    BoundarySourcePlane,
    BoundaryTraceContext,
    InternalBoundaryError,
    MutationCallContext,
)
from perdura.app.config.scoped_settings import (
    instance_settings_scoped_patch_from_fields,
)
from perdura.cli.compositions import READ_INSTANCE_SETTINGS
from perdura.cli.context import CliDependencies
from perdura.cli.protocol_stdout import protocol_stdout
from perdura.primitive.idempotency import IdempotencyKey
from perdura.primitive.identities import PrincipalId, RequestId
from pydantic import BaseModel
from returns.result import Failure

settings_app = typer.Typer(
    add_completion=False,
)


_OPTION_TYPES: Mapping[str, type] = {"bool": bool, "int": int, "float": float}

# The options whose value is a JSON document on the command line.
_JSON_VALUED_FIELDS = frozenset(
    field.name for field in OPERATOR_FIELDS if field.type.startswith(("dict", "list"))
)


def _option(field: SettingsField) -> inspect.Parameter:
    """The `settings set` option of one declared field."""

    name = field.name.replace("_", "-")
    flag = f"--{name}/--no-{name}" if field.type == "bool" else f"--{name}"
    return inspect.Parameter(
        field.name,
        inspect.Parameter.KEYWORD_ONLY,
        default=typer.Option(None, flag, help=field.help or field.description),
        annotation=_OPTION_TYPES.get(field.type, str) | None,
    )


def _dependencies(context: typer.Context) -> CliDependencies:
    dependencies = context.find_root().obj
    if not isinstance(dependencies, CliDependencies):
        raise RuntimeError("settings CLI dependencies are unavailable")
    return dependencies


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


def _print_error(message: str) -> int:
    typer.echo(
        json.dumps({"error": "SETTINGS_PATCH_ERROR", "message": message}),
        err=True,
    )
    return 2


def _print_boundary_error(error: BoundaryError) -> int:
    message = (
        error.message
        if isinstance(error, InternalBoundaryError)
        else error.problem.message
    )
    typer.echo(
        json.dumps({"error": error.kind.value, "message": message}),
        err=True,
    )
    return 2


def _print_settings(settings: BaseModel) -> None:
    typer.echo(
        json.dumps(settings.model_dump(mode="json"), indent=2),
        file=protocol_stdout(),
    )


def run_settings_get(dependencies: CliDependencies) -> int:
    return dependencies.compositions.resolve(READ_INSTANCE_SETTINGS)()


def _settings_patch_payload(fields: Mapping[str, object]) -> dict[str, object]:
    """The fields the caller gave an option for, JSON-valued ones decoded."""

    payload: dict[str, object] = {}
    for field_name, value in fields.items():
        if value is None:
            continue
        if field_name in _JSON_VALUED_FIELDS:
            if not isinstance(value, str):
                raise ValueError(f"--{field_name}: expected a JSON document")
            try:
                payload[field_name] = json.loads(value)
            except json.JSONDecodeError as error:
                raise ValueError(
                    f"--{field_name}: expected a JSON document; {error}"
                ) from error
            continue
        payload[field_name] = value
    return payload


async def _run_settings_set(
    fields: Mapping[str, object],
    *,
    dependencies: CliDependencies,
) -> int:
    try:
        # InstanceSettingsPatch's own model validator (Field bounds, and the
        # non-empty-change rule) is the sole authority here: this raises
        # exactly when that existing validator would refuse the patch, and
        # no bound, default, or emptiness check is duplicated in this
        # module.
        scoped_patch = instance_settings_scoped_patch_from_fields(
            _settings_patch_payload(fields)
        )
    except ValueError as exc:
        return _print_error(str(exc))
    async with dependencies.application_factory.open_settings_command(
        config=None,
        store_root=dependencies.store_root,
    ) as services:
        result = await services.settings.dashboard_patch_instance(
            _mutation_call_context(),
            services.runtime,
            scoped_patch,
        )
        if isinstance(result, Failure):
            return _print_boundary_error(result.failure())
        _print_settings(services.runtime.state.settings)
    return 0


def run_settings_set(
    fields: Mapping[str, object],
    *,
    dependencies: CliDependencies,
) -> int:
    """Patch the Instance settings fields `fields` names; None leaves one unstated."""

    return anyio.run(partial(_run_settings_set, fields, dependencies=dependencies))


@settings_app.command("get")
def settings_get_command(context: typer.Context) -> int:
    """Print the effective instance settings for the selected Instance."""
    return run_settings_get(_dependencies(context))


def settings_set_command(context: typer.Context, **fields: object) -> int:
    """Patch instance settings and print the settings as they stand afterwards."""
    return run_settings_set(fields, dependencies=_dependencies(context))


settings_set_command.__dict__["__signature__"] = inspect.Signature(
    [
        inspect.Parameter(
            "context", inspect.Parameter.POSITIONAL_OR_KEYWORD, annotation=typer.Context
        ),
        *(_option(field) for field in OPERATOR_FIELDS),
    ]
)
settings_app.command("set")(settings_set_command)


__all__ = [
    "run_settings_get",
    "run_settings_set",
    "settings_app",
]
