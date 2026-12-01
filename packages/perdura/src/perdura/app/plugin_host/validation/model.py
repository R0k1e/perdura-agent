"""Plugin validator public models.

The validator is a pure function over a plugin's source tree. It never raises;
every illegal condition is reported as a `Violation`. A `Violation` is the single
authoritative carrier of "what is wrong and how to fix it": its `Remediation`
states the concrete actual-vs-expected problem, an imperative fix, and a precise
location, so an agent reading it in a code-act step can apply the change.
"""

from __future__ import annotations

from enum import StrEnum
from pathlib import Path

from perdura.abi.plugin.declaration_document import PluginDeclarationDocument
from perdura.primitive.identities import PluginName, PluginVersion
from pydantic import BaseModel, ConfigDict


class RuleSeverity(StrEnum):
    """Severity of one validation finding.

    ERROR   -> the plugin is illegal; the loader gate must refuse it.
    WARNING -> the plugin is legal but should be fixed (e.g. optional dep gap).
    """

    ERROR = "error"
    WARNING = "warning"


class RuleId(StrEnum):
    """Stable identifier for every universal-contract rule.

    Grouped by validation stage. The string values are the public contract that
    agents and tests assert against.
    """

    # ── manifest (static) ─────────────────────────────────────────────────
    MANIFEST_SCHEMA = "PLG-MANIFEST-SCHEMA"
    MANIFEST_REQUIRED_FIELD = "PLG-MANIFEST-REQUIRED-FIELD"
    MANIFEST_ENTRYPOINT_SYNTAX = "PLG-MANIFEST-ENTRYPOINT-SYNTAX"
    MANIFEST_CONFIG_OVERLAP = "PLG-MANIFEST-CONFIG-OVERLAP"
    MANIFEST_FRONTEND_FORBIDDEN = "PLG-MANIFEST-FRONTEND-FORBIDDEN"
    MANIFEST_UNPARSABLE = "PLG-MANIFEST-UNPARSABLE"
    MANIFEST_UNKNOWN_FIELD = "PLG-MANIFEST-UNKNOWN-FIELD"
    MANIFEST_FOREIGN_COMPONENT_DROPPED = "PLG-MANIFEST-FOREIGN-COMPONENT-DROPPED"

    # ── layout (static) ───────────────────────────────────────────────────
    LAYOUT_ENTRYPOINT_MODULE_MISSING = "PLG-LAYOUT-ENTRYPOINT-MODULE-MISSING"
    LAYOUT_MANIFEST_LOCATION = "PLG-LAYOUT-MANIFEST-LOCATION"
    APP_PROFILE = "PLG-APP-PROFILE"

    # ── dependencies (resolve) ────────────────────────────────────────────
    DEPS_PYTHON_MISSING = "PLG-DEPS-PYTHON-MISSING"
    DEPS_PYTHON_OPTIONAL_MISSING = "PLG-DEPS-PYTHON-OPTIONAL-MISSING"
    DEPS_PLUGIN_MISSING = "PLG-DEPS-PLUGIN-MISSING"
    DEPS_PLUGIN_OPTIONAL_MISSING = "PLG-DEPS-PLUGIN-OPTIONAL-MISSING"
    DEPS_CYCLE = "PLG-DEPS-CYCLE"

    # ── surfaces (sandbox register) ───────────────────────────────────────
    SURFACE_ENTRYPOINT_NOT_CALLABLE = "PLG-SURFACE-ENTRYPOINT-NOT-CALLABLE"
    SURFACE_REGISTER_RAISED = "PLG-SURFACE-REGISTER-RAISED"
    SURFACE_DECLARATION_INVALID = "PLG-SURFACE-DECLARATION-INVALID"
    SURFACE_NOT_ALLOWED = "PLG-SURFACE-NOT-ALLOWED"

    # ── contracts (sandbox register) ──────────────────────────────────────
    CONTRACT_DANGLING_REF = "PLG-CONTRACT-DANGLING-REF"
    CONTRACT_NOTICE_CLOSURE = "PLG-CONTRACT-NOTICE-CLOSURE"
    CONTRACT_UI_PORTS = "PLG-CONTRACT-UI-PORTS"

    # ── enablement (sandbox register: can it actually be turned on) ────────
    ENABLE_TOOL_CONFLICT = "PLG-ENABLE-TOOL-CONFLICT"
    ENABLE_NO_SURFACE = "PLG-ENABLE-NO-SURFACE"


class Remediation(BaseModel):
    """The "where, why, and how to fix" payload of one violation.

    `problem` MUST contain both the actual value and the expected value/shape.
    For structural rules `fix` MUST contain the concrete target value or action.
    `location` MUST resolve to a concrete file:field or file:line.
    """

    model_config = ConfigDict(frozen=True)

    problem: str
    fix: str
    location: str


class Violation(BaseModel):
    """One universal-contract finding for a plugin.

    Fully JSON-serializable so a sandbox subprocess can return it across the
    process boundary unchanged.
    """

    model_config = ConfigDict(frozen=True)

    severity: RuleSeverity
    rule_id: RuleId
    remediation: Remediation


class PluginAppProfileRefused(ValueError):
    """The exact package cannot be admitted as a workspace App."""


class ValidationTarget(BaseModel):
    """Input to the validator: one plugin's source directory plus resolve context.

    `plugin_dir` is the directory containing `plugin.json`.
    `available_plugins` is the set of plugin names assumed present, used to decide
    whether declared plugin dependencies are satisfiable.
    `allowed_surfaces` is the surface grant; when None, surface-permission checks
    are skipped (no grant context to check against).
    `existing_tools` is the set of tool qualified names already registered by
    OTHER plugins; the sandbox flags a new plugin whose tools would collide with
    them. The caller must exclude this plugin's own already-loaded tools so a
    re-validation of an installed plugin does not self-conflict.
    """

    model_config = ConfigDict(frozen=True)

    plugin_dir: Path
    available_plugins: frozenset[tuple[PluginName, PluginVersion]] = frozenset()
    allowed_surfaces: frozenset[str] | None = None
    existing_tools: frozenset[str] = frozenset()

    @property
    def manifest_path(self) -> Path:
        return self.plugin_dir / "plugin.json"


class PluginValidationResult(BaseModel):
    """One admission attempt's findings and completed declaration artifact."""

    model_config = ConfigDict(frozen=True, extra="forbid")

    violations: tuple[Violation, ...] = ()
    declarations: PluginDeclarationDocument | None = None


__all__ = [
    "PluginValidationResult",
    "Remediation",
    "RuleId",
    "RuleSeverity",
    "ValidationTarget",
    "Violation",
]
