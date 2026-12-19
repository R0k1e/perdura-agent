"""Context ancestry resolves the nearest Plugin declarations for a Run."""

from __future__ import annotations

from perdura.abi.context import ContextRevision
from perdura.abi.plugin.ownership import PluginBinding
from perdura.abi.tool.availability import AgentRole
from perdura.kernel.context.models import ContextDeclarations, ContextRecord
from perdura.kernel.context.resolution import ContextLineage, resolve_context
from perdura.primitive.identities import (
    ContextId,
    MessageId,
    PluginContentDigest,
    PluginName,
    PluginVersion,
)


def _binding(name: str) -> PluginBinding:
    return PluginBinding(
        name=PluginName(name),
        version=PluginVersion("1.0.0"),
        content_digest=PluginContentDigest("a" * 64),
        binding_message_id=MessageId(f"binding-{name}"),
    )


def _context(
    identity: str,
    parent: str | None,
    *,
    revision: int = 0,
    bindings: tuple[PluginBinding, ...] = (),
    disabled: tuple[PluginName, ...] = (),
) -> ContextRecord:
    return ContextRecord(
        context_id=ContextId(identity),
        parent_context_id=None if parent is None else ContextId(parent),
        layer=AgentRole.PERSONAL if parent is None else AgentRole.WORKSPACE,
        title=identity,
        instructions="Retain useful work",
        revision=revision,
        declarations=ContextDeclarations(
            plugin_bindings=bindings,
            disabled_plugins=disabled,
        ),
    )


def _resolved(*contexts: ContextRecord):
    return resolve_context(ContextLineage(nodes=contexts))


def _enabled_names(*contexts: ContextRecord) -> tuple[str, ...]:
    return tuple(
        str(plugin.name)
        for plugin in _resolved(*contexts).plugins
        if plugin.binding is not None
    )


def test_context_plugin_bindings_are_inherited_and_sorted() -> None:
    root = _context(
        "root",
        None,
        bindings=(_binding("llm-wiki"), _binding("plugin-ui")),
    )
    middle = _context("middle", "root", bindings=(_binding("report-writer"),))
    leaf = _context("leaf", "middle", bindings=(_binding("mine"),))

    assert _enabled_names(root, middle, leaf) == (
        "llm-wiki",
        "mine",
        "plugin-ui",
        "report-writer",
    )


def test_a_sibling_context_binding_is_not_effective_in_another_context() -> None:
    root = _context("root", None, bindings=(_binding("llm-wiki"),))
    peer = _context("peer", "root", bindings=(_binding("theirs"),))
    current = _context("current", "root")

    assert _enabled_names(root, peer) == ("llm-wiki", "theirs")
    assert _enabled_names(root, current) == ("llm-wiki",)


def test_a_context_disablement_masks_inheritance_and_release_restores_it() -> None:
    root = _context("root", None, bindings=(_binding("plugin-ui"),))
    disabled = _context(
        "child", "root", revision=1, disabled=(PluginName("plugin-ui"),)
    )

    masked = _resolved(root, disabled).plugins[0]
    assert masked.name == PluginName("plugin-ui")
    assert masked.binding is None
    assert masked.origin == ContextRevision(context_id=disabled.context_id, revision=1)
    assert _enabled_names(root, disabled) == ()

    released = _context("child", "root", revision=2)
    inherited = _resolved(root, released).plugins[0]
    assert inherited.binding == _binding("plugin-ui")
    assert inherited.origin == ContextRevision(context_id=root.context_id, revision=0)
    assert _enabled_names(root, released) == ("plugin-ui",)


def test_a_local_binding_overrides_an_ancestor_disablement() -> None:
    root = _context("root", None, disabled=(PluginName("plugin-ui"),))
    child = _context("child", "root", bindings=(_binding("plugin-ui"),))

    selected = _resolved(root, child).plugins[0]
    assert selected.binding == _binding("plugin-ui")
    assert selected.origin == ContextRevision(context_id=child.context_id, revision=0)


def test_no_context_declaration_produces_no_effective_plugin() -> None:
    root = _context("root", None)

    assert _resolved(root).plugins == ()
    assert _enabled_names(root) == ()
