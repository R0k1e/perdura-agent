"""Recursive declarations resolve once with their exact admitted lineage."""

from __future__ import annotations

from hashlib import sha256

import pytest
from perdura.abi.context import ContextRevision
from perdura.abi.execution.context import ExecutionSettings
from perdura.abi.plugin.ownership import OwnerScopeKind, PluginBinding
from perdura.abi.tool.availability import AgentRole
from perdura.kernel.context.models import (
    ContextDeclarations,
    ContextPluginConfiguration,
    ContextRecord,
)
from perdura.kernel.context.resolution import (
    ContextLineage,
    ResolvedContext,
    resolve_context,
)
from perdura.kernel.context.unread_configuration import configuration_digest
from perdura.kernel.plugin_configuration import ValidatedPluginConfig
from perdura.primitive.identities import (
    ContextId,
    MessageId,
    PluginContentDigest,
    PluginName,
    PluginVersion,
)
from perdura.primitive.json import canonical_json

_EMPTY_DECLARATIONS = ContextDeclarations()


def _node(
    identity: str,
    parent: str | None,
    *,
    revision: int = 0,
    declarations: ContextDeclarations = _EMPTY_DECLARATIONS,
) -> ContextRecord:
    return ContextRecord(
        context_id=ContextId(identity),
        parent_context_id=None if parent is None else ContextId(parent),
        layer=AgentRole.PERSONAL if parent is None else AgentRole.WORKSPACE,
        title=identity,
        instructions="Retain useful work",
        revision=revision,
        declarations=declarations,
    )


def test_nearest_declaration_and_release_report_the_actual_source() -> None:
    root = _node(
        "root",
        None,
        revision=3,
        declarations=ContextDeclarations(
            settings=ExecutionSettings(default_model_id="root-model")
        ),
    )
    middle = _node("middle", "root", revision=7)
    leaf = _node(
        "leaf",
        "middle",
        revision=2,
        declarations=ContextDeclarations(
            settings=ExecutionSettings(default_model_id="leaf-model")
        ),
    )
    resolved = resolve_context(ContextLineage(nodes=(root, middle, leaf)))
    assert resolved.settings.default_model_id == "leaf-model"
    assert resolved.origin_for("default_model_id") == ContextRevision(
        context_id=leaf.context_id, revision=2
    )
    released = _node("leaf", "middle", revision=3)
    inherited = resolve_context(ContextLineage(nodes=(root, middle, released)))
    assert inherited.settings.default_model_id == "root-model"
    assert inherited.origin_for("default_model_id") == ContextRevision(
        context_id=root.context_id, revision=3
    )
    assert inherited.origin_for("user_timezone") is None


def test_a_lineage_is_complete_ordered_and_acyclic() -> None:
    root = _node("root", None)
    child = _node("child", "root")
    with pytest.raises(ValueError, match="root"):
        ContextLineage(nodes=(child,))
    with pytest.raises(ValueError, match="parent"):
        ContextLineage(nodes=(root, _node("leaf", "missing")))
    with pytest.raises(ValueError, match="unique"):
        ContextLineage(nodes=(root, child, root))


def test_plugin_disablement_stops_inheritance_and_release_restores_it() -> None:
    binding = PluginBinding(
        name=PluginName("research"),
        version=PluginVersion("1.0.0"),
        content_digest=PluginContentDigest("a" * 64),
        binding_message_id=MessageId("bound"),
    )
    root = _node(
        "root",
        None,
        declarations=ContextDeclarations(plugin_bindings=(binding,)),
    )
    disabled = _node(
        "child",
        "root",
        revision=1,
        declarations=ContextDeclarations(disabled_plugins=(binding.name,)),
    )
    decision = resolve_context(ContextLineage(nodes=(root, disabled))).plugins[0]
    assert decision.binding is None
    assert decision.origin.context_id == disabled.context_id
    released = _node("child", "root", revision=2)
    inherited = resolve_context(ContextLineage(nodes=(root, released))).plugins[0]
    assert inherited.binding == binding
    assert inherited.origin.context_id == root.context_id


def test_local_binding_and_disablement_cannot_state_conflicting_answers() -> None:
    binding = PluginBinding(
        name=PluginName("research"),
        version=PluginVersion("1.0.0"),
        content_digest=PluginContentDigest("a" * 64),
        binding_message_id=MessageId("bound"),
    )
    with pytest.raises(ValueError, match="bound and disabled"):
        ContextDeclarations(
            plugin_bindings=(binding,), disabled_plugins=(binding.name,)
        )


def test_frozen_configuration_keeps_exact_context_declarations_and_revisions():
    config = ContextPluginConfiguration(
        name=PluginName("mail"),
        config=ValidatedPluginConfig(
            content_digest=PluginContentDigest("a" * 64), values={"region": "eu"}
        ),
        configuration_message_id=MessageId("configuration"),
    )
    root = _node(
        "root",
        None,
        revision=3,
        declarations=ContextDeclarations(plugin_configurations=(config,)),
    )
    child = _node("child", "root", revision=7)
    frozen = resolve_context(ContextLineage(nodes=(root, child)))
    assert (
        tuple(scope.origin for scope in frozen.configuration_scopes) == frozen.lineage
    )
    assert frozen.configuration_scopes[0].configurations == (config,)
    assert frozen.configuration_scopes[1].configurations == ()


def _legacy_security_snapshot(mode, level):
    root = _node(
        "root",
        None,
        revision=3,
        declarations=ContextDeclarations(
            settings=ExecutionSettings(default_model_id="recorded-model")
        ),
    )
    child = _node("child", "root", revision=7)
    snapshot = resolve_context(ContextLineage(nodes=(root, child))).model_dump(
        mode="json"
    )
    settings = snapshot["settings"]
    for name in ("sandbox", "approval", "network"):
        settings.pop(name)
    settings.update(sandbox_mode=mode, access_level=level)
    snapshot["setting_origins"] = [
        item
        for item in snapshot["setting_origins"]
        if item["name"] not in {"sandbox", "approval", "network"}
    ] + [
        {
            "name": "sandbox_mode",
            "scope": "context",
            "origin": {"context_id": "root", "revision": 3},
        },
        {
            "name": "access_level",
            "scope": "context",
            "origin": {"context_id": "child", "revision": 7},
        },
    ]
    return snapshot


@pytest.mark.parametrize(
    ("mode", "level", "sandbox", "source", "approval", "approval_source"),
    [
        ("dangerous_skip", "read_only", "full-access", "root", "never", "root"),
        ("unsandboxed", "read_only", "full-access", "root", "on-request", None),
        ("managed_process", "read_only", "read-only", "child", "on-request", None),
        ("auto", "standard", "workspace-write", "child", "on-request", None),
        (None, "read_only", "read-only", "child", "on-request", None),
        ("auto", None, "workspace-write", "root", "on-request", None),
        (None, None, "workspace-write", None, "on-request", None),
    ],
)
def test_a_frozen_legacy_run_keeps_the_source_of_its_effective_controls(
    mode, level, sandbox, source, approval, approval_source
):
    frozen = ResolvedContext.model_validate(_legacy_security_snapshot(mode, level))
    assert frozen.settings.sandbox.value == sandbox
    assert frozen.settings.approval.value == approval
    assert frozen.settings.network is None
    for name, identity in (("sandbox", source), ("approval", approval_source)):
        origin = frozen.setting_origin_for(name)
        assert (
            None if origin.origin is None else str(origin.origin.context_id)
        ) == identity
        assert origin.scope == (None if identity is None else OwnerScopeKind.CONTEXT)
    assert frozen.setting_origin_for("network").origin is None
    assert frozen.setting_origin_for("network").scope is None
    assert frozen.settings.default_model_id == "recorded-model"
    assert frozen.setting_origin_for("default_model_id").origin == frozen.lineage[0]
    assert ResolvedContext.model_validate_json(frozen.model_dump_json()) == frozen


@pytest.mark.parametrize("damage", ["duplicate", "missing", "outside-lineage"])
def test_legacy_control_conversion_does_not_repair_invalid_provenance(damage):
    snapshot = _legacy_security_snapshot("dangerous_skip", "read_only")
    if damage == "duplicate":
        snapshot["setting_origins"].append(dict(snapshot["setting_origins"][-1]))
    elif damage == "missing":
        snapshot["setting_origins"].pop()
    else:
        snapshot["setting_origins"][-2]["origin"]["context_id"] = "unrelated"
    with pytest.raises(ValueError):
        ResolvedContext.model_validate(snapshot)


def test_a_snapshot_persisted_before_subagents_enabled_admits_unset() -> None:
    root = _node("root", None, revision=3)
    child = _node("child", "root", revision=7)
    snapshot = resolve_context(ContextLineage(nodes=(root, child))).model_dump(
        mode="json"
    )
    snapshot["settings"].pop("subagents_enabled")
    snapshot["setting_origins"] = [
        item
        for item in snapshot["setting_origins"]
        if item["name"] != "subagents_enabled"
    ]
    frozen = ResolvedContext.model_validate(snapshot)
    assert frozen.settings.subagents_enabled is None
    origin = frozen.setting_origin_for("subagents_enabled")
    assert origin.scope is None
    assert origin.origin is None
    assert ResolvedContext.model_validate_json(frozen.model_dump_json()) == frozen


def test_a_snapshot_persisted_before_the_code_limits_keeps_its_address() -> None:
    root = _node("root", None, revision=3)
    child = _node("child", "root", revision=7)
    current = resolve_context(ContextLineage(nodes=(root, child)))
    snapshot = current.model_dump(mode="json")
    later = {"operation_timeout", "progress_reminder"}
    for name in later:
        snapshot["settings"].pop(name)
    snapshot["setting_origins"] = [
        item for item in snapshot["setting_origins"] if item["name"] not in later
    ]
    recorded = sha256(canonical_json(snapshot).encode("utf-8")).hexdigest()
    frozen = ResolvedContext.model_validate(snapshot)
    for name in later:
        assert getattr(frozen.settings, name) is None
        origin = frozen.setting_origin_for(name)
        assert (origin.scope, origin.origin) == (None, None)
    assert configuration_digest(frozen) == recorded
    assert configuration_digest(current) == recorded
