"""Which held sessions a namespace's Handle bindings leave unreferenced."""

from __future__ import annotations

from perdura.abi.plugin.resource_driver import HeldResource
from perdura.kernel.execution.namespace_generation import NamespaceHandleBinding
from perdura.kernel.execution.unreferenced_resources import unreferenced_resources


def _held(handle_type: str, **identity: str) -> HeldResource:
    return HeldResource(handle_type=handle_type, identity=tuple(identity.items()))


def _binding(name: str, handle_type: str, **identity: str) -> NamespaceHandleBinding:
    return NamespaceHandleBinding(
        public_path=name,
        handle_type=handle_type,
        identity=tuple(identity.items()),
    )


def test_a_session_no_binding_names_is_unreferenced() -> None:
    kept = _held("ShellSessionHandle", session_id="kept")
    lost = _held("ShellSessionHandle", session_id="lost")

    unreferenced = unreferenced_resources(
        (kept, lost),
        (_binding("session", "ShellSessionHandle", session_id="kept"),),
    )

    assert unreferenced == (lost,)


def test_an_empty_namespace_references_nothing() -> None:
    held = (_held("ShellSessionHandle", session_id="one"),)

    assert unreferenced_resources(held, ()) == held


def test_identity_order_does_not_matter() -> None:
    held = _held("MCPHandle", server_name="docs", session_id="s1")
    binding = _binding("docs", "MCPHandle", session_id="s1", server_name="docs")

    assert unreferenced_resources((held,), (binding,)) == ()


def test_a_handle_of_another_type_carrying_the_same_ids_references_nothing() -> None:
    session = _held("BrowserSession", browser_id="b1")
    carrier = _binding("page", "PageHandle", browser_id="b1")

    assert unreferenced_resources((session,), (carrier,)) == (session,)
