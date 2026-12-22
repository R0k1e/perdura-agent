"""The one list of the settings that exist.

Each declaration states a setting's name, its type, one line of description,
the scopes that may state it, and whether an Agent may write it. Everything
that lists settings projects this tuple: `workspace.settings.schema()`, the
fields `workspace.settings.read()` returns, the members of the Agent's settings
patch, the supported scopes of the Dashboard settings document and the
generated documentation table. A default value is not declared here; the
Instance settings state is the authority for one.
"""

from __future__ import annotations

from collections.abc import Mapping
from dataclasses import dataclass

from perdura.abi.context import ContextRevision
from perdura.abi.execution.scope_write import ScopeWriter
from perdura.abi.plugin.ownership import OwnerScopeKind
from pydantic import BaseModel, ConfigDict, JsonValue, model_validator

_INSTANCE = (OwnerScopeKind.INSTANCE,)
_ALL = (OwnerScopeKind.INSTANCE, OwnerScopeKind.CONTEXT)


@dataclass(frozen=True)
class SettingsField:
    """One setting.

    `agent_writable` is false for every field that decides what a later
    permission resolves to, and for every field only the operator configures.
    `bootstrap` says the Instance states the field in its restart-required
    configuration file, so no settings command writes it at Instance scope.
    `restart_required` says an Instance statement of the field takes effect
    when the Host next starts; a Context statement applies at its next admission.
    `depends_on` names the boolean field of the same scopes without which this
    one takes no effect.
    `person_only` says only the person writes the field at Instance scope, never
    Personal: it decides what a later permission resolves to, or it carries a
    credential.
    """

    name: str
    type: str
    description: str
    stated_at: tuple[OwnerScopeKind, ...]
    agent_writable: bool = False
    bootstrap: bool = False
    restart_required: bool = False
    depends_on: str | None = None
    person_only: bool = False

    @property
    def agent_write(self) -> Mapping[OwnerScopeKind, ScopeWriter]:
        """The least Agent identity that may write the field at each scope."""

        if not self.agent_writable:
            return {}
        return (
            {OwnerScopeKind.CONTEXT: ScopeWriter.CONTEXT}
            if OwnerScopeKind.CONTEXT in self.stated_at
            else {}
        )

    @property
    def settings_plane_scopes(self) -> tuple[OwnerScopeKind, ...]:
        """The scopes a settings command states the field at."""

        return tuple(
            scope
            for scope in self.stated_at
            if not (self.bootstrap and scope is OwnerScopeKind.INSTANCE)
        )


SETTINGS_FIELDS: tuple[SettingsField, ...] = (
    SettingsField(
        "trace_enabled",
        "bool",
        "Whether the Host captures local traces.",
        _INSTANCE,
        restart_required=True,
    ),
    SettingsField(
        "retention_max_diagnostics",
        "int",
        "Retention budget for the Host's recorded runtime diagnostics, twenty records per unit.",
        _INSTANCE,
        restart_required=True,
        depends_on="trace_enabled",
    ),
    SettingsField(
        "evaluation_preset",
        "bool",
        "Opt in to redacted completion text in inference traces.",
        _INSTANCE,
        restart_required=True,
        depends_on="trace_enabled",
    ),
    SettingsField(
        "default_model_id",
        "str",
        "The model this execution's inference uses.",
        _ALL,
        agent_writable=True,
    ),
    SettingsField(
        "user_timezone",
        "str",
        "The user's IANA time zone for rendered times.",
        _ALL,
        agent_writable=True,
    ),
    SettingsField(
        "operation_timeout",
        "float",
        "Seconds one external operation may run when its call states no timeout=.",
        (OwnerScopeKind.CONTEXT,),
        agent_writable=True,
    ),
    SettingsField(
        "progress_reminder",
        "float",
        "Seconds before the first reminder that a CodeRun still runs, when its code call states none; 0 turns it off.",
        (OwnerScopeKind.CONTEXT,),
        agent_writable=True,
    ),
    SettingsField(
        "sandbox",
        "SandboxMode",
        "The filesystem boundary of a run: read-only, workspace-write, or full-access.",
        _INSTANCE,
        person_only=True,
    ),
    SettingsField(
        "approval",
        "ApprovalPolicy",
        "Whether leaving the sandbox asks the person or is refused.",
        _INSTANCE,
        person_only=True,
    ),
    SettingsField(
        "network",
        "bool",
        "Whether network is inside the sandbox. Off makes network a leaving.",
        _INSTANCE,
        person_only=True,
    ),
    SettingsField(
        "interaction_mode",
        "RunInteractionMode",
        "Whether a human is expected to answer this Context's requests.",
        (OwnerScopeKind.CONTEXT,),
    ),
    SettingsField(
        "code_program_timeout_seconds",
        "float",
        "The deadline on this execution's own code.start programs.",
        _INSTANCE,
        bootstrap=True,
    ),
    SettingsField(
        "models",
        "list[str]",
        "The ids of the models that can be selected.",
        _INSTANCE,
        person_only=True,
    ),
    SettingsField("temperature", "float", "Sampling temperature.", _INSTANCE),
    SettingsField("seed", "int", "Sampling seed.", _INSTANCE),
    SettingsField(
        "context_budget_measured_factor",
        "float",
        "Share of the context window used when token counts are measured.",
        _INSTANCE,
    ),
    SettingsField(
        "context_budget_estimated_factor",
        "float",
        "Share of the context window used when token counts are estimated.",
        _INSTANCE,
    ),
    SettingsField(
        "code_context_keep_steps",
        "int",
        "Steps of Code History kept verbatim.",
        _INSTANCE,
    ),
    SettingsField(
        "observation_window", "int", "Retained turns in the window.", _INSTANCE
    ),
    SettingsField(
        "observation_window_ceiling",
        "int",
        "The most retained turns before a jump.",
        _INSTANCE,
    ),
    SettingsField("retry", "dict", "Inference retry policy.", _INSTANCE),
    SettingsField(
        "interaction_popup_enabled",
        "bool",
        "Whether the Dashboard pops up a pending interaction or an unread alert.",
        _INSTANCE,
    ),
    SettingsField(
        "interaction_sound_enabled",
        "bool",
        "Whether the Dashboard plays a sound for one.",
        _INSTANCE,
    ),
    SettingsField(
        "subagents_enabled",
        "bool",
        "Whether workers see the agents.create entrance and its creation teaching.",
        _ALL,
    ),
)

SETTINGS_FIELD_BY_NAME: Mapping[str, SettingsField] = {
    field.name: field for field in SETTINGS_FIELDS
}

if len(SETTINGS_FIELD_BY_NAME) != len(SETTINGS_FIELDS):
    raise ValueError("settings_fields.py: SETTINGS_FIELDS names must be unique")


def _require_declared_dependencies() -> None:
    for field in SETTINGS_FIELDS:
        if field.depends_on is None:
            continue
        prerequisite = SETTINGS_FIELD_BY_NAME.get(field.depends_on)
        if (
            prerequisite is None
            or prerequisite.type != "bool"
            or prerequisite.stated_at != field.stated_at
            or prerequisite.depends_on is not None
        ):
            raise ValueError(
                "settings_fields.py: depends_on names an independent boolean "
                f"field of the same scopes; field={field.name!r}"
            )


_require_declared_dependencies()

MODEL_CHOICE_FIELD = "default_model_id"
"""The field whose choices are the ids the `models` field lists."""


class SettingReading(BaseModel):
    """One setting in force: its value and the scope that states it.

    `scope` is None when no scope states the field, and the value is then the
    built-in or host-discovered default.
    """

    model_config = ConfigDict(frozen=True, extra="forbid")

    value: JsonValue
    scope: OwnerScopeKind | None
    origin: ContextRevision | None = None

    @model_validator(mode="after")
    def _require_exact_context_origin(self) -> SettingReading:
        if (self.scope is OwnerScopeKind.CONTEXT) != (self.origin is not None):
            raise ValueError("A Context settings reading requires its exact revision")
        return self


def settings_schema_fields(
    model_ids: tuple[str, ...],
) -> list[dict[str, JsonValue]]:
    """The field list as `workspace.settings.schema()` returns it."""

    rows: list[dict[str, JsonValue]] = []
    for field in SETTINGS_FIELDS:
        row: dict[str, JsonValue] = {
            "name": field.name,
            "type": field.type,
            "description": field.description,
            "stated_at": [scope.value for scope in field.stated_at],
            "agent_write": {
                scope.value: identity.value
                for scope, identity in field.agent_write.items()
            },
        }
        if field.name == MODEL_CHOICE_FIELD:
            row["choices"] = list(model_ids)
        rows.append(row)
    return rows


def settings_field_table() -> str:
    """The field list as one Markdown table, for every page that documents it."""

    lines = [
        "| name | type | description | stated at | an Agent writes it |",
        "| --- | --- | --- | --- | --- |",
    ]
    for field in SETTINGS_FIELDS:
        stated = ", ".join(
            f"{scope.value} (configuration file)"
            if field.bootstrap and scope is OwnerScopeKind.INSTANCE
            else scope.value
            for scope in field.stated_at
        )
        writers = (
            "; ".join(
                f"{scope.value}: {identity.value}"
                for scope, identity in field.agent_write.items()
            )
            or "no"
        )
        lines.append(
            f"| `{field.name}` | `{field.type}` | {field.description} "
            f"| {stated} | {writers} |"
        )
    return "\n".join(lines)


__all__ = [
    "MODEL_CHOICE_FIELD",
    "SETTINGS_FIELDS",
    "SETTINGS_FIELD_BY_NAME",
    "SettingReading",
    "SettingsField",
    "settings_field_table",
    "settings_schema_fields",
]
