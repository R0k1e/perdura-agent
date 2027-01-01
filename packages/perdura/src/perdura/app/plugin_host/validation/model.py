"""What admitting a Plugin package can find.

A `Violation` is the single
authoritative carrier of "what is wrong and how to fix it": its `Remediation`
states the concrete actual-vs-expected problem, an imperative fix, and a precise
location, so an agent reading it in a code-act step can apply the change.
"""

from __future__ import annotations

from enum import StrEnum

from perdura.abi.plugin.declaration_document import PluginDeclarationDocument
from pydantic import BaseModel, ConfigDict


class RuleSeverity(StrEnum):
    """Severity of one validation finding.

    ERROR   -> the plugin is illegal; admission refuses it.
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
    MANIFEST_UNKNOWN_FIELD = "PLG-MANIFEST-UNKNOWN-FIELD"
    MANIFEST_FOREIGN_COMPONENT_DROPPED = "PLG-MANIFEST-FOREIGN-COMPONENT-DROPPED"

    APP_PROFILE = "PLG-APP-PROFILE"

    # ── dependencies (resolve) ────────────────────────────────────────────
    DEPS_PYTHON_MISSING = "PLG-DEPS-PYTHON-MISSING"
    DEPS_PYTHON_OPTIONAL_MISSING = "PLG-DEPS-PYTHON-OPTIONAL-MISSING"
    DEPS_PLUGIN_MISSING = "PLG-DEPS-PLUGIN-MISSING"
    DEPS_PLUGIN_OPTIONAL_MISSING = "PLG-DEPS-PLUGIN-OPTIONAL-MISSING"

    # ── surfaces (sandbox register) ───────────────────────────────────────
    SURFACE_ENTRYPOINT_NOT_CALLABLE = "PLG-SURFACE-ENTRYPOINT-NOT-CALLABLE"
    SURFACE_REGISTER_RAISED = "PLG-SURFACE-REGISTER-RAISED"
    SURFACE_DECLARATION_INVALID = "PLG-SURFACE-DECLARATION-INVALID"
    SURFACE_GUIDE_NEVER_RUNS = "PLG-SURFACE-GUIDE-NEVER-RUNS"
    SURFACE_OPERATION_OF_PERDURA = "PLG-SURFACE-OPERATION-OF-PERDURA"
    SURFACE_HOOK_SELECTS_NO_CALL = "PLG-SURFACE-HOOK-SELECTS-NO-CALL"

    # ── contracts (sandbox register) ──────────────────────────────────────
    CONTRACT_DANGLING_REF = "PLG-CONTRACT-DANGLING-REF"
    CONTRACT_UI_PORTS = "PLG-CONTRACT-UI-PORTS"

    # ── enablement (sandbox register: can it actually be turned on) ────────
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
    "Violation",
]
