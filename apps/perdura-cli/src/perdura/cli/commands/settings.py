"""Read committed Instance settings or submit a settings-only mutation.

Reads use the exact-current snapshot shared by provider inspection, including
while a resident Host owns the Instance. Writes validate one scoped patch and
submit the same ChangeInstanceSettings command as Dashboard Settings through
the settings-command composition, without opening execution residency.
"""

from __future__ import annotations

import json
from collections.abc import Mapping
from functools import partial
from uuid import uuid4

import anyio
import typer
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


DEFAULT_MODEL_ID_OPTION = typer.Option(
    None,
    "--default-model-id",
    help="The model inference uses when no Job or Task states one.",
)
MODELS_OPTION = typer.Option(
    None,
    "--models",
    help="The model registry, as a JSON list of model declarations; replaces the list.",
)
TEMPERATURE_OPTION = typer.Option(
    None,
    "--temperature",
    help="Sampling temperature.",
)
SEED_OPTION = typer.Option(
    None,
    "--seed",
    help="Sampling seed.",
)
CONTEXT_BUDGET_MEASURED_FACTOR_OPTION = typer.Option(
    None,
    "--context-budget-measured-factor",
    help="Measured-token budget as a fraction of the model context window.",
)
CONTEXT_BUDGET_ESTIMATED_FACTOR_OPTION = typer.Option(
    None,
    "--context-budget-estimated-factor",
    help="Estimated-token budget as a fraction of the model context window.",
)
CODE_CONTEXT_KEEP_STEPS_OPTION = typer.Option(
    None,
    "--code-context-keep-steps",
    help="Steps of Code History kept verbatim.",
)
OBSERVATION_WINDOW_OPTION = typer.Option(
    None,
    "--observation-window",
    help="Retained-turn window lower bound, in Steps.",
)
OBSERVATION_WINDOW_CEILING_OPTION = typer.Option(
    None,
    "--observation-window-ceiling",
    help="Retained-turn window ceiling, in Steps.",
)
RETRY_OPTION = typer.Option(
    None,
    "--retry",
    help="The inference retry policy, as a JSON object; replaces the policy.",
)
SANDBOX_OPTION = typer.Option(
    None,
    "--sandbox",
    help="Instance sandbox: read-only, workspace-write, or full-access.",
)
APPROVAL_OPTION = typer.Option(
    None,
    "--approval",
    help="Instance approval policy: on-request or never.",
)
NETWORK_OPTION = typer.Option(
    None,
    "--network/--no-network",
    help="Whether Tasks on this instance may use the network.",
)
ALWAYS_ALLOW_OPTION = typer.Option(
    None,
    "--always-allow",
    help=(
        "Stored always-allow entries, as a JSON list of kind and target; "
        "replaces the list."
    ),
)
USER_TIMEZONE_OPTION = typer.Option(
    None,
    "--user-timezone",
    help="The user's IANA time zone for rendered times.",
)
INTERACTION_POPUP_ENABLED_OPTION = typer.Option(
    None,
    "--interaction-popup-enabled/--no-interaction-popup-enabled",
    help="Whether the Dashboard pops up a pending interaction.",
)
INTERACTION_SOUND_ENABLED_OPTION = typer.Option(
    None,
    "--interaction-sound-enabled/--no-interaction-sound-enabled",
    help="Whether the Dashboard plays a sound for a pending interaction.",
)
SUBAGENTS_ENABLED_OPTION = typer.Option(
    None,
    "--subagents-enabled/--no-subagents-enabled",
    help=(
        "Whether workers see the agents.create entrance and its creation "
        "teaching. Applies at the next admission."
    ),
)

TRACE_ENABLED_OPTION = typer.Option(
    None,
    "--trace-enabled/--no-trace-enabled",
    help="Capture local traces after the next Host start.",
)
RETENTION_MAX_DIAGNOSTICS_OPTION = typer.Option(
    None,
    "--retention-max-diagnostics",
    help="Retention budget for recorded runtime diagnostics after the next Host start.",
)
EVALUATION_PRESET_OPTION = typer.Option(
    None,
    "--evaluation-preset/--no-evaluation-preset",
    help="Opt in to redacted completion capture after the next Host start.",
)

# The options whose value is a JSON document on the command line.
_JSON_VALUED_FIELDS = frozenset({"models", "retry", "always_allow"})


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


@settings_app.command("set")
def settings_set_command(
    context: typer.Context,
    default_model_id: str | None = DEFAULT_MODEL_ID_OPTION,
    models: str | None = MODELS_OPTION,
    temperature: float | None = TEMPERATURE_OPTION,
    seed: int | None = SEED_OPTION,
    context_budget_measured_factor: float
    | None = CONTEXT_BUDGET_MEASURED_FACTOR_OPTION,
    context_budget_estimated_factor: float
    | None = CONTEXT_BUDGET_ESTIMATED_FACTOR_OPTION,
    code_context_keep_steps: int | None = CODE_CONTEXT_KEEP_STEPS_OPTION,
    observation_window: int | None = OBSERVATION_WINDOW_OPTION,
    observation_window_ceiling: int | None = OBSERVATION_WINDOW_CEILING_OPTION,
    retry: str | None = RETRY_OPTION,
    sandbox: str | None = SANDBOX_OPTION,
    approval: str | None = APPROVAL_OPTION,
    network: bool | None = NETWORK_OPTION,
    always_allow: str | None = ALWAYS_ALLOW_OPTION,
    user_timezone: str | None = USER_TIMEZONE_OPTION,
    interaction_popup_enabled: bool | None = INTERACTION_POPUP_ENABLED_OPTION,
    interaction_sound_enabled: bool | None = INTERACTION_SOUND_ENABLED_OPTION,
    subagents_enabled: bool | None = SUBAGENTS_ENABLED_OPTION,
    trace_enabled: bool | None = TRACE_ENABLED_OPTION,
    retention_max_diagnostics: int | None = RETENTION_MAX_DIAGNOSTICS_OPTION,
    evaluation_preset: bool | None = EVALUATION_PRESET_OPTION,
) -> int:
    """Patch instance settings and print the settings as they stand afterwards."""
    return run_settings_set(
        {
            "default_model_id": default_model_id,
            "models": models,
            "temperature": temperature,
            "seed": seed,
            "context_budget_measured_factor": context_budget_measured_factor,
            "context_budget_estimated_factor": context_budget_estimated_factor,
            "code_context_keep_steps": code_context_keep_steps,
            "observation_window": observation_window,
            "observation_window_ceiling": observation_window_ceiling,
            "retry": retry,
            "sandbox": sandbox,
            "approval": approval,
            "network": network,
            "always_allow": always_allow,
            "user_timezone": user_timezone,
            "interaction_popup_enabled": interaction_popup_enabled,
            "interaction_sound_enabled": interaction_sound_enabled,
            "subagents_enabled": subagents_enabled,
            "trace_enabled": trace_enabled,
            "retention_max_diagnostics": retention_max_diagnostics,
            "evaluation_preset": evaluation_preset,
        },
        dependencies=_dependencies(context),
    )


__all__ = [
    "run_settings_get",
    "run_settings_set",
    "settings_app",
]
